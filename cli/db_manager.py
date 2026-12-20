"""App Unified DB Manager - the command line and interactive menu.

All of the actual work lives in modules that the GitHub workflows import directly,
so CI and a local run always execute the same code:

    sql_db/config.py      paths, run-time state and connection parsing
    sql_db/console.py     terminal colour
    sql_db/diff.py        the diff engine
    sql_db/generate.py    migration generation and release assets
    sql_db/deploy.py      inspect / baseline / apply / report

    generate_migration.py  entry point for the generation workflow
    sync_project_dbs.py    entry point for the DIT/SIT sync workflows
"""
import json
import os
import re
import subprocess
import sys
from datetime import datetime

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from sql_db import config
from sql_db.config import REPO_ROOT, DEFAULT_ENV, parse_connection_string
from sql_db.console import c_ok, c_fail, c_warn, c_info, c_dim, c_head
from sql_db.diff import get_all_sql_files
from sql_db.generate import (cmd_generate_migration, cmd_generate_full_script,
                              cmd_clean_other_environments, bootstrap_env_snapshot,
                              cmd_validate_syntax, cmd_migrate_snapshot_format)
from sql_db.deploy import (get_projects, apply_migrations,
                            apply_release_scripts, inspect_database, cmd_sync_environment,
                            build_master_conn_from_env, has_pending_migrations,
                            has_pending_release_scripts)


def generate_markdown_report(status_dir, env, run_url="", trigger_actor=""):
    import glob
    reports = []
    search_path = os.path.join(status_dir, "**/status.json")
    for file_path in glob.glob(search_path, recursive=True):
        try:
            with open(file_path, "r", encoding="utf-8") as f:
                reports.append(json.load(f))
        except Exception as e:
            print(f"Error reading status file {file_path}: {e}")

    md = []
    md.append(f"# App Database Deployment Report")
    md.append(f"**Environment:** `{env.upper()}`")
    md.append(f"**Triggered By:** @{trigger_actor or 'N/A'}")
    md.append(f"**Notification:** @maintainers")
    if run_url:
        md.append(f"**Pipeline Run:** [View Execution]({run_url})")
    md.append("")
    md.append("---")
    md.append("")

    if not reports:
        md.append("### Status: UP-TO-DATE")
        md.append("All tenant databases are currently up-to-date. No pending migrations or release scripts were found.")
        return "\n".join(md)

    total = len(reports)
    succeeded = sum(1 for r in reports if r.get("status") == "success")
    failed = total - succeeded

    status_text = "SUCCESS" if failed == 0 else "FAILED"

    md.append(f"### Overall Status: {status_text} ({succeeded}/{total} Succeeded)")
    md.append("")
    md.append("| Tenant Name | Database Catalog | Status | Details |")
    md.append("| --- | --- | --- | --- |")

    for r in reports:
        name = r.get("name", "N/A")
        catalog = r.get("catalog", "N/A")
        
        # Determine specific statuses (with fallback to overall status for backward compatibility)
        overall_status = r.get("status", "unknown").upper()
        mig_status = r.get("migrations_status", overall_status).upper()
        rel_status = r.get("release_status", overall_status).upper()
        
        status_str = f"**Mig:** {mig_status}<br>**Rel:** {rel_status}"
        
        error_msg = r.get("error", "")
        if r.get("status") != "success" and error_msg:
            # Format error message into a single line/summary and escape backticks
            error_summary = error_msg.replace("\n", " ").replace("\r", "").replace("`", "'")
            if len(error_summary) > 150:
                error_summary = error_summary[:147] + "..."
            details = f"`{error_summary}`"
        else:
            details = "*All migrations and release scripts applied successfully.*"

        md.append(f"| **{name}** | `{catalog}` | {status_str} | {details} |")

    return "\n".join(md)

def post_github_comment(markdown_content):
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if not token:
        print("INFO: GITHUB_TOKEN/GH_TOKEN not set. Skipping GitHub comment posting.")
        return

    event_path = os.environ.get("GITHUB_EVENT_PATH")
    repo = os.environ.get("GITHUB_REPOSITORY")
    sha = os.environ.get("GITHUB_SHA")

    if not event_path or not repo or not sha:
        print("INFO: Not running in GitHub Actions context. Skipping GitHub comment.")
        return

    try:
        # Load event JSON to check for PR number
        with open(event_path, "r", encoding="utf-8") as f:
            event_data = json.load(f)

        pr_number = None
        if "pull_request" in event_data:
            pr_number = event_data["pull_request"].get("number")
        elif "number" in event_data:
            pr_number = event_data.get("number")

        # Fallback to search via gh CLI for open PR on the head branch
        if not pr_number:
            ref_name = os.environ.get("GITHUB_REF_NAME")
            if ref_name and ref_name not in ["main", "master", "DEV", "TEST"]:
                try:
                    res_pr = subprocess.run(
                        ["gh", "pr", "list", "--head", ref_name, "--json", "number", "--jq", ".[0].number"],
                        env=dict(os.environ, GH_TOKEN=token), capture_output=True, text=True
                    )
                    if res_pr.returncode == 0 and res_pr.stdout.strip():
                        pr_number = int(res_pr.stdout.strip())
                except Exception as pr_err:
                    print(f"DEBUG: gh pr list error: {pr_err}")

        # Write markdown to a temporary file
        import tempfile
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False) as tf:
            tf.write(markdown_content)
            temp_name = tf.name

        try:
            if pr_number:
                print(f"Posting comment to PR #{pr_number}...")
                subprocess.run([
                    "gh", "pr", "comment", str(pr_number),
                    "--body-file", temp_name,
                    "-R", repo
                ], env=dict(os.environ, GH_TOKEN=token), check=True)
                print("Successfully posted PR comment.")
            else:
                print(f"Posting comment to commit {sha}...")
                subprocess.run([
                    "gh", "api", f"repos/{repo}/commits/{sha}/comments",
                    "-F", f"body=@{temp_name}"
                ], env=dict(os.environ, GH_TOKEN=token), check=True)
                print("Successfully posted commit comment.")
        finally:
            if os.path.exists(temp_name):
                os.remove(temp_name)

    except Exception as e:
        print(f"WARNING: Failed to post GitHub comment: {e}")
def main():
    import argparse
    parser = argparse.ArgumentParser(description="App Unified DB Manager")
    parser.add_argument("--action", choices=["generate", "full-script", "sync", "apply-all", "apply-tenant", "apply-release-scripts", "get-tenants-json", "pending-report", "send-report", "validate", "clean-migrations", "migrate-snapshot-format", "ui"], help="Headless action to run")
    parser.add_argument("--master-conn", help="Override Master DB Connection String")
    parser.add_argument("--tenant-name", help="Name of the specific tenant to deploy to")
    parser.add_argument("--tenant-conn", help="Connection string of the specific tenant to deploy to")
    parser.add_argument("--skip-validate", action="store_true", help="Skip SQL syntax pre-validation during generate (use when validation is handled by code review)")
    parser.add_argument("--only-pending", action="store_true", help="Only get active tenants with pending migrations or release scripts")
    parser.add_argument("--status-dir", help="Directory containing downloaded tenant status artifacts")
    parser.add_argument("--recipients", help="Comma-separated recipient emails")
    parser.add_argument("--env", help="Target deployment environment (e.g. DIT, SIT)")
    parser.add_argument("--run-url", default="", help="GitHub run URL")
    parser.add_argument("--trigger-actor", default="", help="GitHub actor who triggered the run")
    args_cli = parser.parse_args()
    if args_cli.master_conn:
        config.MASTER_CONN = args_cli.master_conn
        print(c_dim("Master connection overridden by --master-conn."))
    elif os.environ.get("PROJECTDB_SQL_SERVER") or os.environ.get("PROJECTDB_MASTER_DB") \
            or os.environ.get("PROJECTDB_SQL_USER"):
        try:
            config.MASTER_CONN = build_master_conn_from_env()
            print(c_dim("Master connection built from PROJECTDB_* environment settings."))
        except RuntimeError as e:
            print(c_fail(f"ERROR: {e}"))
            sys.exit(1)

    env = args_cli.env
    if not args_cli.action and not env and DEFAULT_ENV:
        # Normal case: no question, just use the default environment.
        env = DEFAULT_ENV
        print(f"Target Environment: {env} (default). Override with --env SIT|PROD, "
              f"or set SQL_DB_ENV=NONE to be asked.")

    if not args_cli.action and not env:
        # Only reached when there is no default (SQL_DB_ENV=NONE / DEFAULT_ENV = None).
        #
        # There is deliberately no "base folder" option any more. Writing to
        # Migrations/ instead of Migrations/<ENV> produced scripts that nothing
        # picks up: the generation pipeline is environment scoped, and so are the
        # DIT/SIT sync workflows, which only read Migrations/<ENV>. Those orphan
        # folders sat in the repo looking deployed while no database ever ran them.
        env_map = {"1": "DIT", "2": "SIT", "3": "PROD"}
        while True:
            print("")
            print("Target Environment (migrations are written to Migrations/<ENV>):")
            print(" [1] DIT   (DEV branch)")
            print(" [2] SIT   (TEST branch)")
            print(" [3] PROD  (main branch)")
            print(" [0] Exit")
            env_choice = input("Select Target Environment: ").strip()
            if env_choice == "0":
                print("Nothing to do.")
                sys.exit(0)
            if env_choice in env_map:
                env = env_map[env_choice]
                break
            print("Please choose 1, 2, 3 or 0.")

    if env:
        # One helper sets the folder, the snapshot and the promotion search path,
        # so the CLI and sync_project_dbs.py cannot configure them differently.
        env_upper = config.set_environment(env)
        print("Active Environment   : " + c_info(env_upper))
        print(c_dim(f"Migrations Directory : {config.MIGRATIONS_DIR}  (generated here)"))
        if len(config.MIGRATION_SEARCH_DIRS) > 1:
            applied_from = ", ".join(os.path.basename(d) for d in config.MIGRATION_SEARCH_DIRS)
            print(c_dim(f"Applies Migrations   : {applied_from}  (promoted from upstream environments)"))
        print(c_dim(f"Snapshot File        : {config.SNAPSHOT_FILE}"))
        if args_cli.action in ("generate", "validate"):
            bootstrap_env_snapshot(env_upper)

    if args_cli.action:
        print(f"Running headless action: {args_cli.action}")
        if args_cli.action in ("generate", "validate") and not env:
            print(f"ERROR: --env is required for the '{args_cli.action}' action (DIT, SIT or PROD).")
            print("       Without it, migrations are written to Migrations/ instead of")
            print("       Migrations/<ENV>, where no pipeline or sync workflow reads them.")
            sys.exit(1)
        if args_cli.action == "clean-migrations":
            if not env:
                print("ERROR: --env is required for clean-migrations action.")
                sys.exit(1)
            cmd_clean_other_environments(env)
        elif args_cli.action == "generate":
            # NOTE: migration scripts are never deleted. Each environment owns its
            # folder under Migrations/<ENV> and generation only ever adds to the
            # folder of the environment it was invoked for. Use the explicit
            # "clean-migrations" action if a folder really has to be removed.
            cmd_generate_migration(skip_validate=args_cli.skip_validate)
        elif args_cli.action == "validate":
            cmd_validate_syntax()
        elif args_cli.action == "migrate-snapshot-format":
            cmd_migrate_snapshot_format()
        elif args_cli.action == "full-script":
            cmd_generate_full_script()
        elif args_cli.action == "sync":
            if not env:
                print(c_fail("ERROR: --env is required for the 'sync' action (DIT, SIT or PROD)."))
                sys.exit(1)
            sys.exit(cmd_sync_environment(env.upper()))
        elif args_cli.action == "apply-all":
            # Kept as an alias so existing callers do not break: "sync" is the
            # one implementation, and it also baselines and runs release scripts.
            if not env:
                print(c_fail("ERROR: --env is required for 'apply-all' (DIT, SIT or PROD)."))
                sys.exit(1)
            print(c_warn("NOTE: 'apply-all' now runs the same job as '--action sync'."))
            sys.exit(cmd_sync_environment(env.upper()))
        elif args_cli.action == "apply-release-scripts":
            if args_cli.tenant_name and args_cli.tenant_conn:
                outcome = apply_release_scripts(args_cli.tenant_name, parse_connection_string(args_cli.tenant_conn))
                if not outcome["ok"]:
                    sys.exit(1)
            else:
                if not env:
                    print(c_fail("ERROR: --env is required when no --tenant-name is given."))
                    sys.exit(1)
                print(c_warn("NOTE: fleet-wide release scripts now run as part of '--action sync'."))
                sys.exit(cmd_sync_environment(env.upper()))
        elif args_cli.action == "apply-tenant":
            if not args_cli.tenant_name or not args_cli.tenant_conn:
                print("ERROR: --tenant-name and --tenant-conn are required for apply-tenant action.")
                sys.exit(1)
            outcome = apply_migrations(args_cli.tenant_name, parse_connection_string(args_cli.tenant_conn))
            if not outcome["ok"]:
                sys.exit(1)
        elif args_cli.action == "get-tenants-json":
            projs = get_projects("apply")
            
            if args_cli.only_pending:
                print(f"Filtering active tenants to only those with pending migrations or release scripts...", flush=True)
                filtered = []
                for p in projs:
                    print(f"Checking pending migrations/release scripts for tenant '{p['name']}'...", end=" ", flush=True)
                    has_m = has_pending_migrations(p['conn'])
                    has_r = has_pending_release_scripts(p['conn'])
                    if has_m or has_r:
                        reasons = []
                        if has_m: reasons.append("migrations")
                        if has_r: reasons.append("release scripts")
                        print(f"PENDING DETECTED ({', '.join(reasons)})")
                        filtered.append(p)
                    else:
                        print("UP-TO-DATE")
                projs = filtered
            
            clean_projs = []
            for p in projs:
                clean_projs.append({
                    "name": p["name"],
                    "catalog": p["catalog"]
                })
            
            output_json = json.dumps({"include": clean_projs})
            
            tenant_names = [p["name"] for p in clean_projs]
            print(f"SUCCESS: Retrieved {len(tenant_names)} active client tenants: {tenant_names}")
            
            if "GITHUB_OUTPUT" in os.environ:
                with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as go:
                    go.write(f"matrix={output_json}\n")
                    run_dep = "true" if len(clean_projs) > 0 else "false"
                    go.write(f"run_deployment={run_dep}\n")
        elif args_cli.action == "pending-report":
            # inspect_database is the one answer to "what does this database still
            # need", shared with the sync and the interactive report.
            projs = get_projects("delete")
            print("")
            print(f"{'Project':<30} {'Status':<16} {'Created':<17} {'Base':>5} {'Mig':>5} {'Rel':>5}")
            print("-" * 82)
            outstanding = 0
            for pr in projs:
                try:
                    info = inspect_database(parse_connection_string(pr["conn"]))
                except Exception as e:
                    print(f"{pr['name'][:29]:<30} {pr['status'][:15]:<16} unreachable - {str(e)[:40]}")
                    continue
                created = info["created"].strftime("%Y-%m-%d %H:%M") if info["created"] else "-"
                if info["migrations"] or info["release"]:
                    outstanding += 1
                print(f"{pr['name'][:29]:<30} {pr['status'][:15]:<16} {created:<17} "
                      f"{len(info['baseline']):>5} {len(info['migrations']):>5} {len(info['release']):>5}")
            print("-" * 82)
            print(f"{outstanding} database(s) have something pending.")
        elif args_cli.action == "send-report":
            if not args_cli.status_dir or not args_cli.env:
                print("ERROR: --status-dir and --env are required for send-report action.")
                sys.exit(1)
            
            # 1. Publish GitHub notifications first (Job Summary & PR/Commit comment)
            markdown_content = generate_markdown_report(
                status_dir=args_cli.status_dir,
                env=args_cli.env,
                run_url=args_cli.run_url,
                trigger_actor=args_cli.trigger_actor
            )
            
            # Publish to Job Summary
            summary_file = os.environ.get("GITHUB_STEP_SUMMARY")
            if summary_file:
                try:
                    with open(summary_file, "a", encoding="utf-8") as sf:
                        sf.write("\n" + markdown_content + "\n")
                    print("Successfully published Job Summary to GitHub.")
                except Exception as e:
                    print(f"Failed to write to GITHUB_STEP_SUMMARY: {e}")
                    
            # Post PR/Commit Comment
            post_github_comment(markdown_content)
        elif args_cli.action == "ui":
            monitor_py = os.path.join(REPO_ROOT, "ProjectDBTools", "web", "pdb_manager_tool.py")
            sys.exit(subprocess.call([sys.executable, monitor_py]))
        return

    while True:
        print("")
        print(c_head("="*64))
        print(c_head("app-AI UNIFIED DB MANAGER"))
        print(c_head("="*64))
        print("Environment : " + c_info(str(env)))
        print("Migrations  : " + c_dim(os.path.relpath(config.MIGRATIONS_DIR, REPO_ROOT)))
        print(c_dim("-"*64))
        print(c_head("[A] DEVELOPMENT TOOLS"))
        print(" 1. Generate New Migration")
        print(" 2. Generate Full Database Script and DACPAC (Project_DB.sql / Project_Db.dacpac)")
        print("")
        print(c_head("[B] DEPLOYMENT & OPS") + c_warn("  (local / ad-hoc only)"))
        print(c_warn("     Routine deployment to DIT and SIT project databases is owned by the"))
        print(c_warn("     'Sync DIT/SIT Project DBs' workflows. Use these against a local or"))
        print(c_warn("     personal database, not to push a release into a shared environment."))
        print(" 3. Sync project databases  " + c_dim("(baseline + migrations + release scripts; all or selected)"))
        print(" 4. Pending Scripts Report  " + c_dim("(migrations & release scripts per project)"))
        print(" 5. Delete Project Database")
        print(" 6. Open Web UI             " + c_dim("(App PDB Manager Tool: Manager + Migration Audit + Code Review)"))
        print("\n 0. Exit")

        choice = input("\nAction: ")
        if choice == "1":
            if env:
                bootstrap_env_snapshot(env.upper())
            cmd_generate_migration()
        elif choice == "2":
            cmd_generate_full_script()
        elif choice == "3":
            # One action for the whole job. This used to be three overlapping
            # ones - "Apply Migrations to ALL", "Select Projects to Update" and
            # "Execute Release Scripts" - which each did part of it, with their
            # own logging and no baselining, so a local run and a CI run could
            # leave a database in different states. This calls exactly the
            # function the DIT/SIT sync workflows call.
            projs = get_projects("apply")
            if not projs:
                print(c_warn("No active project databases returned by the Master DB."))
                continue
            print("")
            for i, pr in enumerate(projs):
                print(f"  [{i}] {pr['name']}  " + c_dim(f"({pr['catalog']})"))
            raw = input("\nIndices to sync (eg 0,2), blank = ALL, 'c' = cancel: ").strip()
            if raw.lower() == 'c':
                continue
            selected = projs
            if raw:
                try:
                    picks = [int(x.strip()) for x in raw.split(",") if x.strip()]
                    selected = [projs[i] for i in picks]
                except (ValueError, IndexError):
                    print(c_fail("Invalid selection."))
                    continue
            label = f"ALL {len(selected)}" if selected is projs else str(len(selected))
            if input(f"Sync {label} {env} project database(s)? (y/N): ").strip().lower() != 'y':
                continue
            cmd_sync_environment(str(env).upper(), projects=selected)
        elif choice == "4":
            # Same inspection the sync runs, so the counts here are exactly what
            # option 3 would act on - no second implementation to drift.
            projs = get_projects("delete")
            print("")
            print(c_head(f"{'Project':<30} {'Status':<16} {'Created':<17} {'Base':>5} {'Mig':>5} {'Rel':>5}"))
            print(c_dim("-" * 82))
            for pr in projs:
                try:
                    info = inspect_database(parse_connection_string(pr["conn"]))
                except Exception as e:
                    print(f"{pr['name'][:29]:<30} {pr['status'][:15]:<16} " + c_warn(f"unreachable - {str(e)[:40]}"))
                    continue
                created = info["created"].strftime("%Y-%m-%d %H:%M") if info["created"] else "-"
                counts = f"{len(info['baseline']):>5} {len(info['migrations']):>5} {len(info['release']):>5}"
                up_to_date = not (info["migrations"] or info["release"])
                line = f"{pr['name'][:29]:<30} {pr['status'][:15]:<16} {created:<17} {counts}"
                print(c_dim(line) if up_to_date else line)
            print(c_dim("-" * 82))
            print(c_dim("Base = already in the database at creation (never executed)  "
                        "Mig / Rel = still to apply"))
        elif choice == "5":
            # Dropping a project database is irreversible and takes the data with
            # it, so nothing here happens by accident: the index is validated, the
            # target is shown in full, the exact database name has to be typed back,
            # and there is a final y/N. Any blank or unexpected answer cancels.
            projs = get_projects("delete")
            if not projs:
                print(c_warn("No projects returned by the Master DB."))
                continue
            print("")
            for i, pr in enumerate(projs):
                catalog = pr.get("catalog") or "?"
                print(f"  [{i}] {pr['name']:<28} " + c_dim(f"{catalog:<26} {pr['status']}"))

            raw = input("\nIndex to DELETE (blank or 'c' = cancel): ").strip()
            if not raw or raw.lower() == 'c':
                print(c_dim("Cancelled - nothing was deleted."))
                continue
            if not raw.isdigit() or int(raw) >= len(projs):
                print(c_fail(f"'{raw}' is not one of the listed indices (0-{len(projs) - 1}). Cancelled."))
                continue

            target = projs[int(raw)]
            args = parse_connection_string(target["conn"])
            db = args[args.index("-d") + 1] if "-d" in args else ""
            server = args[args.index("-S") + 1] if "-S" in args else "?"
            if not db:
                print(c_fail("Could not work out the database name from that project's "
                             "connection string. Cancelled."))
                continue

            print("")
            print(c_fail("!! PERMANENT DELETE - this drops the database and all of its data."))
            print(c_fail("!! There is no undo. Make sure a backup exists if you need one."))
            print("")
            print(f"    Project  : {c_head(target['name'])}")
            print(f"    Database : {c_head(db)}")
            print(f"    Server   : {server}")
            print(f"    Status   : {target['status']}")
            print("")

            typed = input(f"Type the database name exactly to confirm ({db}): ").strip()
            if typed != db:
                print(c_dim("Name did not match - cancelled. Nothing was deleted."))
                continue
            if input(c_fail(f"Really DROP [{db}]? This cannot be undone. (y/N): ")).strip().lower() != 'y':
                print(c_dim("Cancelled - nothing was deleted."))
                continue

            master_args = [a for a in args]
            master_args[master_args.index("-d") + 1] = "master"
            drop = (f"IF DB_ID('{db}') IS NULL BEGIN RAISERROR('Database does not exist', 16, 1); END "
                    f"ELSE BEGIN ALTER DATABASE [{db}] SET SINGLE_USER WITH ROLLBACK IMMEDIATE; "
                    f"DROP DATABASE [{db}]; END")
            print(c_dim(f"Dropping [{db}] ..."))
            result = subprocess.run(["sqlcmd"] + master_args + ["-Q", drop, "-b"],
                                    capture_output=True, text=True)
            if result.returncode != 0:
                print(c_fail(f"DROP FAILED - the database was NOT deleted:"))
                print(c_fail("  " + (result.stderr or result.stdout or "unknown error").strip()[:500]))
                continue

            safe_name = target["name"].replace("'", "''")
            cleanup_sql = (
                "SET XACT_ABORT ON; "
                "BEGIN TRANSACTION; "
                f"DECLARE @ProjectId BIGINT; "
                f"SELECT @ProjectId = Id FROM Client.ClientProject WHERE Name = '{safe_name}'; "
                "IF @ProjectId IS NOT NULL BEGIN "
                "DELETE FROM Client.ClientProjectJob WHERE ProjectId = @ProjectId; "
                "DELETE FROM Client.ClientProjectConnection WHERE ProjectId = @ProjectId; "
                "DELETE FROM Client.ClientProject WHERE Id = @ProjectId; "
                "END; "
                "COMMIT TRANSACTION;"
            )
            mark = subprocess.run(["sqlcmd"] + parse_connection_string(config.MASTER_CONN) +
                                  ["-Q", cleanup_sql, "-b"],
                                  capture_output=True, text=True)
            print(c_ok(f"Deleted [{db}]."))
            if mark.returncode != 0:
                print(c_warn("  WARNING: the database is gone but Master DB records could not be "
                             "deleted - remove them from ClientProjectJob / ClientProjectConnection / ClientProject manually."))
                print(c_warn("  " + (mark.stderr or mark.stdout or "").strip()[:300]))
            else:
                print(c_dim("  Removed records from Client.ClientProjectJob, Client.ClientProjectConnection, and Client.ClientProject."))
        elif choice == "6":
            monitor_py = os.path.join(REPO_ROOT, "ProjectDBTools", "web", "pdb_manager_tool.py")
            subprocess.call([sys.executable, monitor_py])
        elif choice == "0": break

if __name__ == "__main__": main()
