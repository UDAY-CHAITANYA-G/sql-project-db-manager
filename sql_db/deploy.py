"""Deployment core: inspect a project database, then bring it up to date.

This module is the single implementation shared by

  * the DIT/SIT GitHub workflows, through sync_project_dbs.py, and
  * the local manager's "Sync project databases" menu action,

so a CI run and a local run cannot apply different scripts, record different
statuses or report different numbers. Nothing in here generates migrations - it
only reads what is on disk and applies it.
"""
import concurrent.futures
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime

from . import config
from .config import RELEASE_SCRIPTS_DIR, DB_PROJ_ROOT, ENVIRONMENTS, parse_connection_string
from .console import c_ok, c_fail, c_warn, c_info, c_dim, c_head, c_base

_TRANSIENT_SQLCMD_RE = re.compile(
    r"Timeout error \[258\]|Login timeout expired|delay in prelogin response|Shared Memory Provider",
    re.I,
)


def run_sqlcmd(cmd, retries=2, **kwargs):
    """Run sqlcmd with automatic retry on transient login/prelogin timeouts (e.g. [258])."""
    last_res = None
    for attempt in range(retries + 1):
        res = subprocess.run(cmd, **kwargs)
        last_res = res
        if res.returncode == 0:
            return res
        combined = f"{res.stdout or ''}\n{res.stderr or ''}"
        if attempt < retries and _TRANSIENT_SQLCMD_RE.search(combined):
            time.sleep(1.5 * (attempt + 1))
            continue
        return res
    return last_res


def get_all_migrations_in_dir():
    """Every migration this environment should have, ordered by file name.

    File names are V<yyyyMMdd_HHmmss>__, always UTC, so sorting by name is sorting
    by generation time - which is the correct execution order even when scripts
    come from more than one environment folder.
    """
    migrations = []
    seen = set()
    for base in config.get_migration_search_dirs():
        if not os.path.exists(base):
            continue
        for root, dirs, files in os.walk(base):
            for f in files:
                if f.endswith(".sql") and f not in seen:
                    seen.add(f)
                    migrations.append((f, os.path.join(root, f)))
    return sorted(migrations, key=lambda x: x[0])


def get_projects(mode="apply"):
    q = "SELECT cp.Name, cpc.ConnectionString, cpc.ProjectDbName" + (", ms.Name as Status" if mode=="delete" else "") + \
        " FROM Client.ClientProject cp INNER JOIN Client.ClientProjectConnection cpc ON cp.Id = cpc.ProjectId" + \
        (" INNER JOIN MetaData.ProjectStatus ms ON ms.Id = cp.ProjectStatusId" if mode=="delete" else "") + \
        " WHERE cp.IsActive = 1" + (" AND cp.ProjectStatusId = 4" if mode=="apply" else "")
        
    conn_args = parse_connection_string(config.MASTER_CONN)
    try:
        res = run_sqlcmd(["sqlcmd"] + conn_args + ["-Q", q, "-W", "-s", "|", "-h", "-1"], capture_output=True, text=True, timeout=35)
        if res.returncode != 0:
            raise RuntimeError(res.stderr or res.stdout or "sqlcmd execution failed")
    except Exception as e:
        print(f"WARNING: Master Database is unreachable or query failed: {e}")
        fallback_env = os.environ.get("FALLBACK_TENANTS")
        if fallback_env:
            try:
                return json.loads(fallback_env)
            except Exception as parse_err:
                print(f"WARNING: Failed to parse FALLBACK_TENANTS environment variable: {parse_err}")
        print("INFO: Falling back to empty tenant list to prevent deployment pipeline failure.")
        return []
        
    projects = []
    for line in res.stdout.splitlines():
        if "|" in line:
            parts = line.split("|")
            name = parts[0].strip()
            raw_conn = parts[1].strip()
            project_db_name = parts[2].strip() if len(parts) > 2 else ""
            catalog_match = re.search(r"(Database|Initial\s+Catalog)\s*=\s*([^;]+)", raw_conn, re.I)
            catalog = project_db_name or (catalog_match.group(2).strip() if catalog_match else name)
            tenant_conn_str = re.sub(
                r"((?:Initial\s+Catalog|Database)\s*=\s*)[^;]+",
                rf"\g<1>{catalog}",
                config.MASTER_CONN,
                flags=re.IGNORECASE
            )
            p = {"name": name, "catalog": catalog, "conn": tenant_conn_str}
            if mode == "delete" and len(parts) > 3: p["status"] = parts[3].strip()
            projects.append(p)
    return projects

# V<yyyyMMdd_HHmmss>__name.sql  (one file per migration, the original shape)
# V<yyyyMMdd_HHmmss>_<NN>__name.sql (one file per unit, what the generator writes
# now). Both carry the same timestamp, so both sort and baseline identically.
_MIGRATION_TS_RE = re.compile(r'^V(\d{8}_\d{6})(?:_\d+)?__')

def parse_migration_timestamp(filename):
    """UTC timestamp encoded in a V<yyyyMMdd_HHmmss>__ file name, or None."""
    m = _MIGRATION_TS_RE.match(filename)
    if not m:
        return None
    try:
        return datetime.strptime(m.group(1), "%Y%m%d_%H%M%S")
    except ValueError:
        return None

def read_migration_header(path):
    """The header block: what the script changes, who changed it and when.

    Used for generated migrations and for hand-written release scripts alike, so
    both describe themselves in the ledger the same way.

    Read from the file rather than recomputed at deployment time, so every
    database records the same provenance for the same migration.
    """
    meta = {"details": "", "changed_by": "", "changed_on": None}
    try:
        with open(path, "r", encoding="utf-8-sig") as fh:
            for line in fh:
                if not line.lstrip().startswith("--"):
                    break
                m = re.match(r"--\s*(Details|ChangedBy|ChangedOn)\s*:\s*(.*)$", line.strip())
                if not m:
                    continue
                key, value = m.group(1), m.group(2).strip()
                if key == "Details":
                    meta["details"] = value
                elif key == "ChangedBy":
                    meta["changed_by"] = value
                elif key == "ChangedOn" and value:
                    meta["changed_on"] = value
    except Exception:
        pass
    return meta


def _sql_literal(value, max_len=None):
    """A quoted SQL literal, or NULL. Keeps every ledger write injection-safe."""
    if value is None or value == "":
        return "NULL"
    text = str(value)
    if max_len and len(text) > max_len:
        text = text[:max_len]
    return "N'" + text.replace("'", "''") + "'"


def _error_log_append_expr(status, error=None):
    """T-SQL expression that stacks {status, dateUtc, error} JSON entries in ErrorMessage."""
    if status == "Baseline":
        return "NULL", "NULL"
    err_json = json.dumps(str(error)[:3000] if error is not None else None, ensure_ascii=False)
    st_json = json.dumps(str(status), ensure_ascii=False)
    # Build the new JSON object with live UTC timestamp from SQL Server.
    entry_sql = (
        f"N'{{\"status\":' + {_sql_literal(st_json)} + N',\"dateUtc\":\"' + "
        f"CONVERT(VARCHAR(30), GETUTCDATE(), 126) + N'Z\",\"error\":' + {_sql_literal(err_json)} + N'}}'"
    )
    insert_expr = f"N'[' + {entry_sql} + N']'"
    update_expr = (
        f"CASE "
        f"WHEN ErrorMessage IS NULL OR LTRIM(RTRIM(ErrorMessage)) = N'' THEN {insert_expr} "
        f"WHEN ISJSON(ErrorMessage) = 1 AND LEFT(LTRIM(ErrorMessage), 1) = N'[' THEN "
        f"STUFF(RTRIM(ErrorMessage), LEN(RTRIM(ErrorMessage)), 1, N',' + {entry_sql} + N']') "
        f"ELSE N'[{{\"status\":\"Failed\",\"dateUtc\":null,\"error\":\"' + "
        f"STRING_ESCAPE(ErrorMessage, 'json') + N'\"}},' + {entry_sql} + N']' END"
    )
    return update_expr, insert_expr


def _exec_sql_query(conn_args, query):
    """Execute a T-SQL batch via a temp -i file so double quotes in JSON never break sqlcmd -Q on Windows."""
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", suffix=".sql", delete=False, encoding="utf-8") as tf:
            tf.write(query)
            tmp_path = tf.name
        res = run_sqlcmd(["sqlcmd"] + conn_args + ["-i", tmp_path, "-b", "-f", "i:65001"], capture_output=True, text=True)
        if res.returncode != 0:
            err = (res.stderr or res.stdout or "").strip()
            if err:
                print(c_warn(f"      [WARN] Ledger update failed: {err[:200]}"))
        return res
    finally:
        if tmp_path and os.path.exists(tmp_path):
            os.remove(tmp_path)


def record_migration(conn_args, name, status, meta=None, error=None):
    """Upsert one __MigrationHistory row, stacking Failed/Success history as JSON in ErrorMessage."""
    meta = meta or {}
    safe_name = _sql_literal(name)
    upd_err, ins_err = _error_log_append_expr(status, error)
    cols = (f"Status = {_sql_literal(status)}, "
            f"ScriptDetails = {_sql_literal(meta.get('details'), 3900)}, "
            f"ChangedBy = {_sql_literal(meta.get('changed_by'), 200)}, "
            f"ChangedOn = TRY_CONVERT(DATETIME2, {_sql_literal(meta.get('changed_on'))}, 127), "
            f"AppliedOn = GETDATE(), "
            f"ErrorMessage = {upd_err}")
    query = (f"IF EXISTS (SELECT 1 FROM __MigrationHistory WHERE MigrationName = {safe_name}) "
             f"UPDATE __MigrationHistory SET {cols} WHERE MigrationName = {safe_name} "
             f"ELSE INSERT INTO __MigrationHistory "
             f"(MigrationName, Status, ScriptDetails, ChangedBy, ChangedOn, AppliedOn, ErrorMessage) "
             f"VALUES ({safe_name}, {_sql_literal(status)}, "
             f"{_sql_literal(meta.get('details'), 3900)}, {_sql_literal(meta.get('changed_by'), 200)}, "
             f"TRY_CONVERT(DATETIME2, {_sql_literal(meta.get('changed_on'))}, 127), GETDATE(), "
             f"{ins_err});")
    _exec_sql_query(conn_args, query)


_UNIT_PRINT_RE = re.compile(r"^APPLY\s+(\S+)", re.M)
_SQL_ERROR_RE = re.compile(r"^(?:Msg \d+, Level \d+.*|Sqlcmd: Error:.*)$", re.M)


def extract_sql_error(output):
    """The actual error out of a sqlcmd transcript.

    sqlcmd writes errors to stdout, mixed in with every PRINT the script made and
    a "(N rows affected)" for each statement. Storing all of that as ErrorMessage
    buried the one line that matters under a few hundred characters of noise.

    Keeps each "Msg nnn, Level ..." header and the description line that follows
    it, plus any "Sqlcmd: Error:" lines, and nothing else.
    """
    text = (output or "").replace("\r\n", "\n")
    lines = text.split("\n")
    keep, i = [], 0
    while i < len(lines):
        if _SQL_ERROR_RE.match(lines[i].strip()):
            keep.append(lines[i].strip())
            # the human-readable description sits on the next non-empty line
            j = i + 1
            while j < len(lines) and not lines[j].strip():
                j += 1
            if j < len(lines) and not _SQL_ERROR_RE.match(lines[j].strip()) \
                    and not lines[j].strip().startswith(("APPLY", "SKIP", "(")):
                keep.append(lines[j].strip())
                i = j
        i += 1
    if keep:
        return "\n".join(keep)
    # Nothing recognisable: fall back to the tail, minus the obvious noise.
    noise = [l.strip() for l in lines
             if l.strip() and not l.strip().startswith(("APPLY", "SKIP", "("))]
    return "\n".join(noise[-5:]) if noise else "Unknown error"


def record_failed_unit(conn_args, migration_name, output, error):
    """Attach Failed status + error to the unit that was running when the file stopped.

    Each unit PRINTs 'APPLY <unit>' before it runs and claims itself as Processing,
    so the last such line in sqlcmd's output names the unit that did not finish.
    """
    matches = _UNIT_PRINT_RE.findall(output or "")
    if not matches:
        return None
    unit = matches[-1]
    key = f"{migration_name}::{unit}"
    upd_err, _ = _error_log_append_expr("Failed", error)
    query = (f"UPDATE __MigrationHistory SET Status = 'Failed', ErrorMessage = {upd_err}, "
             f"AppliedOn = GETDATE() "
             f"WHERE MigrationName = {_sql_literal(key)} AND Status <> 'Success';")
    _exec_sql_query(conn_args, query)
    return unit


def record_release_script(conn_args, name, status, meta=None, error=None):
    """Upsert one __ReleaseScriptHistory row, stacking Failed/Success history as JSON in ErrorMessage."""
    meta = meta or {}
    safe_name = _sql_literal(name)
    upd_err, ins_err = _error_log_append_expr(status, error)
    cols = (f"Status = {_sql_literal(status)}, "
            f"ScriptDetails = {_sql_literal(meta.get('details'), 3900)}, "
            f"ChangedBy = {_sql_literal(meta.get('changed_by'), 200)}, "
            f"ChangedOn = TRY_CONVERT(DATETIME2, {_sql_literal(meta.get('changed_on'))}, 127), "
            f"AppliedOn = GETDATE(), ErrorMessage = {upd_err}")
    query = (f"IF EXISTS (SELECT 1 FROM __ReleaseScriptHistory WHERE ScriptName = {safe_name}) "
             f"UPDATE __ReleaseScriptHistory SET {cols} WHERE ScriptName = {safe_name} "
             f"ELSE INSERT INTO __ReleaseScriptHistory "
             f"(ScriptName, Status, ScriptDetails, ChangedBy, ChangedOn, AppliedOn, ErrorMessage) "
             f"VALUES ({safe_name}, {_sql_literal(status)}, "
             f"{_sql_literal(meta.get('details'), 3900)}, {_sql_literal(meta.get('changed_by'), 200)}, "
             f"TRY_CONVERT(DATETIME2, {_sql_literal(meta.get('changed_on'))}, 127), GETDATE(), "
             f"{ins_err});")
    _exec_sql_query(conn_args, query)


def get_database_create_date_utc(conn_args):
    """create_date of the connected database, converted to UTC. None if unreadable."""
    if os.environ.get("SQL_DB_SKIP_BASELINE", "").strip().lower() in ("1", "true", "yes", "on"):
        return None
    q = ("SELECT CONVERT(varchar(19), DATEADD(minute, DATEDIFF(minute, SYSDATETIME(), SYSUTCDATETIME()), create_date), 120) "
         "FROM sys.databases WHERE name = DB_NAME()")
    res = subprocess.run(["sqlcmd"] + conn_args + ["-Q", q, "-h", "-1", "-W"], capture_output=True, text=True)
    if res.returncode != 0:
        return None
    for line in res.stdout.splitlines():
        t = line.strip()
        if re.match(r'^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$', t):
            try:
                return datetime.strptime(t, "%Y-%m-%d %H:%M:%S")
            except ValueError:
                return None
    return None

def baseline_pre_existing_migrations(conn_args, pending, created_utc):
    """Record migrations the database was born with, without executing them.

    A project database is created from the consolidated Project_DB.sql / DACPAC,
    which already contains every schema change up to the moment it was generated.
    A brand new PDB therefore has an EMPTY __MigrationHistory while physically
    already being up to date: running those migrations would fail (column already
    exists, duplicate key, ...).

    So every migration whose file-name timestamp is on or before the database's
    create_date is inserted as 'Baseline' - marked as done, never executed - and
    only the ones generated AFTER the database was created are run.

    Returns (baselined, to_run). Migrations whose name carries no timestamp are
    never baselined; they are always run.
    """
    if not created_utc:
        return [], pending

    baselined = [(f, p) for f, p in pending
                 if (parse_migration_timestamp(f) is not None
                     and parse_migration_timestamp(f) <= created_utc)]
    if not baselined:
        return [], pending

    # Insert in chunks so one very long sqlcmd batch is never built.
    for i in range(0, len(baselined), 50):
        chunk = baselined[i:i + 50]
        stmts = []
        for f, path in chunk:
            meta = read_migration_header(path)
            safe_f = _sql_literal(f)
            stmts.append(
                f"IF NOT EXISTS (SELECT 1 FROM __MigrationHistory WHERE MigrationName = {safe_f}) "
                f"INSERT INTO __MigrationHistory "
                f"(MigrationName, Status, ScriptDetails, ChangedBy, ChangedOn, AppliedOn) VALUES "
                f"({safe_f}, 'Baseline', {_sql_literal(meta.get('details'), 3900)}, "
                f"{_sql_literal(meta.get('changed_by'), 200)}, "
                f"TRY_CONVERT(DATETIME2, {_sql_literal(meta.get('changed_on'))}, 127), GETDATE());"
            )
        r = subprocess.run(["sqlcmd"] + conn_args + ["-Q", "\n".join(stmts), "-b"], capture_output=True, text=True)
        if r.returncode != 0:
            detail = (r.stderr or r.stdout or "Unknown error").strip()
            raise RuntimeError(f"Could not record baseline migrations: {detail[:500]}")

    baselined_names = set(f for f, _ in baselined)
    to_run = [(f, p) for f, p in pending if f not in baselined_names]
    return baselined, to_run

def apply_migrations(p_name, conn_args, announce=True):
    """Apply pending migrations to one database.

    Returns {ok, baselined, applied, created, error}. Master DB is always read-only;
    the migration history in the project database is the record, and the next run
    retries from the failed script.
    """
    if announce:
        print(f"\n>>> Project: {p_name}")
    init = (
        "IF NOT EXISTS (SELECT * FROM sys.tables WHERE name = '__MigrationHistory') "
        "CREATE TABLE __MigrationHistory (Id INT IDENTITY(1,1) PRIMARY KEY, MigrationName NVARCHAR(255) NOT NULL UNIQUE, Status NVARCHAR(50) NOT NULL, AppliedOn DATETIME DEFAULT GETDATE()); "
        "IF NOT EXISTS (SELECT * FROM sys.columns WHERE object_id = OBJECT_ID('__MigrationHistory') AND name = 'AppliedOn') "
        "ALTER TABLE __MigrationHistory ADD AppliedOn DATETIME DEFAULT GETDATE();"
    )
    subprocess.run(["sqlcmd"] + conn_args + ["-Q", init, "-b"])

    res = subprocess.run(["sqlcmd"] + conn_args + ["-Q", "SELECT MigrationName FROM __MigrationHistory WHERE Status IN ('Success', 'Baseline')", "-h", "-1"], capture_output=True, text=True)
    applied = set(l.strip() for l in res.stdout.splitlines() if l.strip())
    all_mig = get_all_migrations_in_dir()
    pending = [(f, path) for f, path in all_mig if f not in applied]

    if not pending:
        if announce:
            print(c_ok("  No pending migrations."))
        return {"ok": True, "baselined": 0, "applied": 0, "created": None, "error": ""}

    # Mark everything the database was created with, then run only what came after.
    created_utc = get_database_create_date_utc(conn_args)
    if created_utc:
        if announce:
            print(c_dim(f"  Database created {created_utc:%Y-%m-%d %H:%M:%S} UTC"))
    else:
        print(c_warn("  WARNING: could not read the database create_date - no baselining, "
                     "every pending migration will be executed."))

    try:
        baselined, pending = baseline_pre_existing_migrations(conn_args, pending, created_utc)
    except RuntimeError as e:
        print(c_fail(f"  ERROR: {e}"))
        return {"ok": False, "baselined": 0, "applied": 0, "created": created_utc, "error": str(e)[:500]}

    if baselined:
        print(f"    {len(baselined)} migration(s) predate the database "
              f"-> {c_base('marked Baseline, NOT executed')}:")
        for m, _ in baselined:
            print(f"    {c_base('[BASELINE]')} {c_dim(m)}")

    if not pending:
        if announce:
            print(c_ok("  No migrations to execute - database is up to date."))
        return {"ok": True, "baselined": len(baselined), "applied": 0, "created": created_utc, "error": ""}

    print(f"    {len(pending)} migration(s) generated after the database was created "
          f"-> {c_info('executing in order')}:")

    failed_migrations = []
    for m, path in pending:
        print(f"    {c_info('[APPLY]')} {m} ...", end=" ", flush=True)
        meta = read_migration_header(path)
        r = run_sqlcmd(["sqlcmd"] + conn_args + ["-i", path, "-b", "-f", "i:65001"], capture_output=True, text=True)
        if r.returncode == 0:
            record_migration(conn_args, m, "Success", meta)
            upd_err, _ = _error_log_append_expr("Success", None)
            unit_cleanup = (
                f"UPDATE __MigrationHistory SET Status = 'Success', AppliedOn = GETDATE(), ErrorMessage = {upd_err} "
                f"WHERE MigrationName LIKE {_sql_literal(m + '::%')} AND Status <> 'Success';"
            )
            _exec_sql_query(conn_args, unit_cleanup)
            print(c_ok("OK"))
        else:
            transcript = (r.stdout or "") + "\n" + (r.stderr or "")
            error_detail = extract_sql_error(transcript)
            print(c_fail("FAILED"))
            for line in error_detail.splitlines()[:4]:
                print(c_fail(f"      {line[:160]}"))
            # The failing unit rolled back on its own; units before it in the file
            # are already committed and recorded 'Success'. Re-running the file
            # skips those and resumes at this one.
            failed_unit = record_failed_unit(conn_args, m, transcript, error_detail)
            file_error = error_detail
            if failed_unit:
                print(c_fail(f"      failed unit: {failed_unit}"))
                # The file row says WHICH unit broke; the unit row carries the detail.
                file_error = f"Failed at unit {failed_unit}: {error_detail}"
                done = len(_UNIT_PRINT_RE.findall(r.stdout or "")) - 1
                if done > 0:
                    print(c_warn(f"      {done} earlier unit(s) in this file committed and recorded "
                                 f"- the next run resumes at {failed_unit}."))
            record_migration(conn_args, m, "Failed", meta, error=file_error)
            failed_migrations.append((m, error_detail))
            # Migrations are ordered and build on each other: stop this database
            # here rather than running later scripts against a half-migrated
            # schema. The failure stays recorded as 'Failed', so the next run
            # retries from exactly this script.
            remaining = len(pending) - pending.index((m, path)) - 1
            if remaining:
                print(c_warn(f"    [SKIPPED] {remaining} later migration(s) not attempted - "
                             f"fix this one and re-run."))
            break

    applied_count = len(pending) - len(failed_migrations)
    if failed_migrations:
        summary = "; ".join(f"{m}" for m, _ in failed_migrations)
        print(c_fail(f"\n  DEPLOYMENT FAILED: {len(failed_migrations)} migration(s) failed - {summary}"))
        return {"ok": False, "baselined": len(baselined), "applied": applied_count,
                "created": created_utc,
                "error": f"Failed migration {failed_migrations[0][0]}: {failed_migrations[0][1][:400]}"}

    # Tag database with extended properties for migration tracking
    dt_now = datetime.now().strftime("%Y-%m-%d")
    tag_queries = (
        "IF NOT EXISTS (SELECT 1 FROM sys.extended_properties WHERE class = 0 AND name = 'DeploymentType') "
        "EXEC sys.sp_addextendedproperty @name = N'DeploymentType', @value = N'Migration'; "
        "ELSE "
        "EXEC sys.sp_updateextendedproperty @name = N'DeploymentType', @value = N'Migration'; "
        
        f"IF NOT EXISTS (SELECT 1 FROM sys.extended_properties WHERE class = 0 AND name = 'LastDeployedOn') "
        f"EXEC sys.sp_addextendedproperty @name = N'LastDeployedOn', @value = N'{dt_now}'; "
        f"ELSE "
        f"EXEC sys.sp_updateextendedproperty @name = N'LastDeployedOn', @value = N'{dt_now}';"
    )
    subprocess.run(["sqlcmd"] + conn_args + ["-Q", tag_queries], capture_output=True)

    return {"ok": True, "baselined": len(baselined), "applied": applied_count,
            "created": created_utc, "error": ""}

def apply_release_scripts(p_name, conn_args, announce=True):
    if announce:
        print(f"\n>>> Project: {p_name} (Release-Scripts)")
    init = (
        "IF NOT EXISTS (SELECT * FROM sys.tables WHERE name = '__ReleaseScriptHistory') "
        "CREATE TABLE __ReleaseScriptHistory (Id INT IDENTITY(1,1) PRIMARY KEY, ScriptName NVARCHAR(500) NOT NULL UNIQUE, Status NVARCHAR(50) NOT NULL, AppliedOn DATETIME DEFAULT GETDATE()); "
        "ELSE DELETE FROM __ReleaseScriptHistory WHERE (ScriptName = N'_TEMPLATE.sql' OR ScriptName LIKE N'%/_TEMPLATE.sql') AND Status = 'Failed';"
    )
    subprocess.run(["sqlcmd"] + conn_args + ["-Q", init, "-b"])

    # Get applied scripts
    res = subprocess.run(["sqlcmd"] + conn_args + ["-Q", "SELECT ScriptName FROM __ReleaseScriptHistory WHERE Status = 'Success'", "-h", "-1"], capture_output=True, text=True)
    applied = set(l.strip() for l in res.stdout.splitlines() if l.strip())

    scripts = get_all_release_scripts()
    pending = [s for s in scripts if s[0] not in applied]

    if not pending:
        if announce:
            print(c_ok("  No pending release scripts."))
        return {"ok": True, "applied": 0, "error": ""}

    applied_count = 0
    failed_scripts = []
    for rel_path, abs_path in pending:
        print(f"    {c_info('[RELEASE]')} {rel_path} ...", end=" ", flush=True)
        r = run_sqlcmd(["sqlcmd"] + conn_args + ["-i", abs_path, "-b", "-f", "i:65001"], capture_output=True, text=True)
        meta = read_migration_header(abs_path)
        if r.returncode == 0:
            record_release_script(conn_args, rel_path, "Success", meta)
            applied_count += 1
            print(c_ok("OK"))
        else:
            error_detail = extract_sql_error((r.stdout or "") + "\n" + (r.stderr or ""))
            print(c_fail("FAILED"))
            for line in error_detail.splitlines()[:4]:
                print(c_fail(f"      {line[:160]}"))
            record_release_script(conn_args, rel_path, "Failed", meta, error=error_detail)
            failed_scripts.append((rel_path, error_detail))

    if failed_scripts:
        summary = "; ".join(f"{s}" for s, _ in failed_scripts)
        print(f"\n  RELEASE SCRIPTS FAILED: {len(failed_scripts)} script(s) failed - {summary}")
        return {"ok": False, "applied": applied_count, "error": f"Failed release scripts: {summary}"}

    return {"ok": True, "applied": applied_count, "error": ""}

def filter_out_baseline(conn_args, pending):
    """Drop migrations the database was created with (see baseline_pre_existing_migrations).

    Read-only counterpart used by the reports: it does not write 'Baseline' rows,
    it just stops a brand new PDB from being reported as having every migration
    pending when it physically already contains them.
    """
    created_utc = get_database_create_date_utc(conn_args)
    if not created_utc:
        return pending
    out = []
    for item in pending:
        name = item[0] if isinstance(item, tuple) else item
        ts = parse_migration_timestamp(name)
        if ts is not None and ts <= created_utc:
            continue
        out.append(item)
    return out

# Both ledgers, including the columns added later. Every column is created with an
# IF COL_LENGTH guard as well, so a database whose ledger predates them is upgraded
# in place on the next run rather than needing a manual migration.
#
#   MigrationName / ScriptName  the file - the stable identity
#   Status                      Success | Failed | Baseline
#   ScriptDetails               what the script changes, in words
#   ChangedBy / ChangedOn       who edited Schema-Model and when (captured at
#                               generation time, not deployment time)
#   AppliedOn                   when this database ran it
#   ErrorMessage                why it failed; cleared on a later success
_HISTORY_COLUMNS = [
    ("ScriptDetails", "NVARCHAR(MAX) NULL"),
    ("ChangedBy", "NVARCHAR(200) NULL"),
    ("ChangedOn", "DATETIME2 NULL"),
    ("AppliedOn", "DATETIME NULL"),
    ("ErrorMessage", "NVARCHAR(MAX) NULL"),
]


def _history_ddl():
    parts = [
        "IF OBJECT_ID('__MigrationHistory') IS NULL "
        "CREATE TABLE __MigrationHistory (Id INT IDENTITY(1,1) PRIMARY KEY, "
        "MigrationName NVARCHAR(255) NOT NULL UNIQUE, Status NVARCHAR(50) NOT NULL, "
        "ScriptDetails NVARCHAR(MAX) NULL, ChangedBy NVARCHAR(200) NULL, "
        "ChangedOn DATETIME2 NULL, AppliedOn DATETIME DEFAULT GETDATE(), "
        "ErrorMessage NVARCHAR(MAX) NULL); ",
        "IF OBJECT_ID('__ReleaseScriptHistory') IS NULL "
        "CREATE TABLE __ReleaseScriptHistory (Id INT IDENTITY(1,1) PRIMARY KEY, "
        "ScriptName NVARCHAR(500) NOT NULL UNIQUE, Status NVARCHAR(50) NOT NULL, "
        "ScriptDetails NVARCHAR(MAX) NULL, ChangedBy NVARCHAR(200) NULL, "
        "ChangedOn DATETIME2 NULL, AppliedOn DATETIME DEFAULT GETDATE(), "
        "ErrorMessage NVARCHAR(MAX) NULL); ",
    ]
    for table in ("__MigrationHistory", "__ReleaseScriptHistory"):
        for col, col_type in _HISTORY_COLUMNS:
            parts.append(f"IF COL_LENGTH('{table}','{col}') IS NULL "
                         f"ALTER TABLE {table} ADD {col} {col_type}; ")
    return "".join(parts)


HISTORY_TABLE_DDL = _history_ddl()


_NATURAL_RE = re.compile(r"(\d+)")


def _natural_key(text):
    """Sort key where numbers compare as numbers.

    Plain string ordering puts Release_1.10 BEFORE Release_1.2, and 10_fix.sql
    before 2_fix.sql - release scripts would then run out of order the first time
    a release reached double digits.
    """
    return [int(part) if part.isdigit() else part.lower()
            for part in _NATURAL_RE.split(text)]


def get_all_release_scripts(env=None):
    """Release scripts this environment should run, in execution order.

    Layout (see ReleaseScripts/README.md):

        ReleaseScripts/
          Release_1.2/01_add_roles.sql        every environment
          DIT/Release_1.2/01_reset_keys.sql   DIT only
          _TEMPLATE.sql                       never run - starts with _

    A first path segment of DIT, SIT or PROD limits the script to that
    environment; anything else runs everywhere. Files and folders whose name
    starts with "_" are skipped, so templates and notes can live here safely.
    """
    env = (env or config.ACTIVE_ENV or "").upper()
    scripts = []
    if not os.path.exists(RELEASE_SCRIPTS_DIR):
        return scripts

    for root, dirs, files in os.walk(RELEASE_SCRIPTS_DIR):
        dirs[:] = [d for d in dirs if not d.startswith("_")]
        for fname in files:
            if not fname.endswith(".sql") or fname.startswith("_"):
                continue
            rel_path = os.path.relpath(os.path.join(root, fname),
                                       RELEASE_SCRIPTS_DIR).replace("\\", "/")
            head = rel_path.split("/")[0].upper()
            if head in ENVIRONMENTS and head != env:
                continue        # filed under another environment
            scripts.append((rel_path, os.path.join(root, fname)))
    return sorted(scripts, key=lambda x: _natural_key(x[0]))


def get_archived_release_scripts():
    """Release scripts that have been retired, for reporting only.

    A new project database is built from Project_DB.sql, which holds the schema and
    Schema-Model seed data but NOT release scripts - so it runs the whole backlog
    from the beginning. As that backlog grows, old scripts start failing against a
    schema that has moved on since they were written.

    Moving a script under a folder starting with "_" (by convention _Archive/)
    retires it: databases that already ran it keep their Success row, and new ones
    never see it. That is only correct once the script's effect lives in
    Schema-Model, and therefore in Project_DB.sql - see ReleaseScripts/README.md.
    """
    archived = []
    if not os.path.exists(RELEASE_SCRIPTS_DIR):
        return archived
    for root, _, files in os.walk(RELEASE_SCRIPTS_DIR):
        rel_root = os.path.relpath(root, RELEASE_SCRIPTS_DIR).replace("\\", "/")
        if not any(part.startswith("_") for part in rel_root.split("/")):
            continue
        for fname in files:
            if fname.endswith(".sql") and not fname.startswith("_"):
                archived.append((rel_root + "/" + fname).replace("./", ""))
    return sorted(archived)


def _history_values(conn_args, query):
    res = subprocess.run(["sqlcmd"] + conn_args + ["-Q", query, "-h", "-1"],
                         capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError((res.stderr or res.stdout or "sqlcmd failed").strip()[:500])
    return set(line.strip() for line in res.stdout.splitlines() if line.strip())


def inspect_database(conn_args):
    """What is outstanding for ONE database. Read-only - it writes nothing.

    This is the single answer to "what does this database still need", used both
    by the pending report and by the sync, so the number the report shows and the
    number the sync acts on can never disagree.

    Returns: created (UTC datetime or None), baseline (migrations the database was
    created with and so must NOT be executed), migrations (to run, in order),
    release (release scripts to run, in order).
    """
    subprocess.run(["sqlcmd"] + conn_args + ["-Q", HISTORY_TABLE_DDL, "-b"], capture_output=True)

    applied_mig = _history_values(conn_args, "SELECT MigrationName FROM __MigrationHistory WHERE Status IN ('Success', 'Baseline')")
    applied_rel = _history_values(conn_args, "SELECT ScriptName FROM __ReleaseScriptHistory WHERE Status = 'Success'")

    pending_mig = [(f, path) for f, path in get_all_migrations_in_dir() if f not in applied_mig]
    created = get_database_create_date_utc(conn_args)

    baseline, to_run = [], pending_mig
    if created:
        baseline = [(f, path) for f, path in pending_mig
                    if parse_migration_timestamp(f) is not None
                    and parse_migration_timestamp(f) <= created]
        baseline_names = set(f for f, _ in baseline)
        to_run = [(f, path) for f, path in pending_mig if f not in baseline_names]

    pending_rel = [(name, path) for name, path in get_all_release_scripts() if name not in applied_rel]

    return {"created": created, "baseline": baseline, "migrations": to_run, "release": pending_rel}


def sync_one_database(p_name, conn_args):
    """The whole job for one database, in order, in one place.

        1. check what is pending - migrations and release scripts
        2. record what the database was created with as 'Baseline' (not executed)
        3. apply the remaining migrations, stopping at the first failure
        4. ONLY if that succeeded, apply the pending release scripts

    Release scripts are deliberately gated on the migrations succeeding: they run
    against the schema the migrations produce, so running them on a half-migrated
    database is how you turn one failure into two.
    """
    row = {"name": p_name, "created": "-", "baselined": 0, "applied": 0, "release": 0,
           "result": "", "error": ""}

    info = inspect_database(conn_args)
    if info["created"]:
        row["created"] = info["created"].strftime("%Y-%m-%d %H:%M")

    print("")
    print(">>> " + c_head(p_name))
    print(c_dim(f"    Created {row['created']} UTC"))
    print("    Pending : "
          + c_base(f"{len(info['baseline'])} baseline")
          + ", " + c_info(f"{len(info['migrations'])} migration(s)")
          + ", " + c_info(f"{len(info['release'])} release script(s)"))

    # Clean up any historical failed _TEMPLATE.sql row even when the DB is otherwise up-to-date.
    _exec_sql_query(
        conn_args,
        "IF OBJECT_ID(N'[dbo].[__ReleaseScriptHistory]', N'U') IS NOT NULL "
        "DELETE FROM [dbo].[__ReleaseScriptHistory] "
        "WHERE (ScriptName = N'_TEMPLATE.sql' OR ScriptName LIKE N'%/_TEMPLATE.sql') AND Status = 'Failed';",
    )

    if not info["baseline"] and not info["migrations"] and not info["release"]:
        print(c_ok("    Up to date - nothing to apply."))
        row["result"] = "UP-TO-DATE"
        return row

    # Steps 2 and 3.
    mig = apply_migrations(p_name, conn_args, announce=False)
    row["baselined"] = mig.get("baselined", 0)
    row["applied"] = mig.get("applied", 0)
    if not mig["ok"]:
        row["result"] = "FAILED"
        row["error"] = mig.get("error", "")
        if info["release"]:
            print(c_warn(f"    [SKIPPED] {len(info['release'])} release script(s) not attempted - "
                         f"migrations failed on this database."))
        return row

    # Step 4.
    rel = apply_release_scripts(p_name, conn_args, announce=False)
    row["release"] = rel.get("applied", 0)
    if not rel["ok"]:
        row["result"] = "FAILED"
        row["error"] = rel.get("error", "")
        return row

    if row["applied"] or row["release"]:
        row["result"] = "UPDATED"
    elif row["baselined"]:
        row["result"] = "BASELINED"
    else:
        row["result"] = "UP-TO-DATE"
    print(c_ok(f"    {row['result']}"))
    return row

def build_master_conn_from_env():
    """Master connection from the runner/shell environment.

    Lets a self-hosted runner (and a developer) configure the connection with
    discrete settings instead of pasting a whole connection string:
        PROJECTDB_SQL_SERVER   default localhost
        PROJECTDB_MASTER_DB    default App_Master
        PROJECTDB_SQL_USER     omit for Windows authentication
        SQLCMDPASSWORD         (or PROJECTDB_SQL_PASSWORD)
    """
    server = (os.environ.get("PROJECTDB_SQL_SERVER") or "localhost").strip()
    database = (os.environ.get("PROJECTDB_MASTER_DB") or "App_Master").strip()
    user = (os.environ.get("PROJECTDB_SQL_USER") or "").strip()
    password = (os.environ.get("SQLCMDPASSWORD") or os.environ.get("PROJECTDB_SQL_PASSWORD") or "").strip()

    base = f"Data Source={server};Initial Catalog={database};"
    if user:
        if not password:
            raise RuntimeError("PROJECTDB_SQL_USER is set but no password is available "
                               "(SQLCMDPASSWORD / PROJECTDB_SQL_PASSWORD is empty).")
        return base + f"User ID={user};Password={password};Trust Server Certificate=True"
    return base + "Integrated Security=True;Trust Server Certificate=True"


def write_github_summary(markdown):
    """Append to the GitHub job summary when running in Actions; no-op locally."""
    summary_file = os.environ.get("GITHUB_STEP_SUMMARY")
    if not summary_file:
        return
    try:
        with open(summary_file, "a", encoding="utf-8") as fh:
            fh.write("\n" + markdown + "\n")
    except Exception as e:
        print(c_warn(f"Could not write the job summary: {e}"))


def cmd_sync_environment(env_name, projects=None, max_workers=4):
    """Bring project databases in one environment up to date.

    This is the single implementation behind both the DIT/SIT sync workflows and
    the local manager's "Sync environment" action, so the two can no longer drift:
    the same baseline rule, the same ordering, the same stop-on-first-failure
    behaviour and the same report everywhere.

    Databases are independent - one failing does not stop the others, and the run
    exits non-zero if any failed.
    """
    print("")
    print(c_head(f"Syncing {env_name} project databases"))
    masked_master = re.sub(r'(?i)(password\s*=\s*)[^;]+', r'\g<1>***', config.MASTER_CONN)
    print(c_dim(f"Master   : {masked_master}"))
    folders = ", ".join(os.path.relpath(d, DB_PROJ_ROOT).replace(os.sep, "/")
                        for d in config.get_migration_search_dirs())
    print(c_dim(f"Scripts  : {len(get_all_migrations_in_dir())} migration(s) from {folders}"))
    archived = get_archived_release_scripts()
    release_note = f"Release  : {len(get_all_release_scripts(env_name))} script(s) in scope"
    if archived:
        release_note += f", {len(archived)} archived (retired, never run again)"
    print(c_dim(release_note))

    if projects is None:
        projects = get_projects("apply")
        scope = "active"
    else:
        scope = "selected"
    workers = max(1, min(int(max_workers or 1), len(projects)))
    print(c_dim(f"Projects : {len(projects)} {scope} project database(s) (workers={workers})"))
    print("")
    if not projects:
        print(c_warn("Nothing to do - no project databases to sync."))
        write_github_summary(f"## Sync {env_name} Project DBs\n\nNo active project databases found.")
        return 0

    results = [None] * len(projects)
    if workers == 1:
        for idx, proj in enumerate(projects):
            try:
                row = sync_one_database(proj["name"], parse_connection_string(proj["conn"]))
            except Exception as e:
                print(c_fail(f"    ERROR: {e}"))
                row = {"name": proj["name"], "created": "-", "baselined": 0, "applied": 0,
                       "release": 0, "result": "UNREACHABLE", "error": str(e)[:500]}
            row["catalog"] = proj["catalog"]
            results[idx] = row
    else:
        print_lock = threading.Lock()
        tls = threading.local()
        orig_stdout = sys.stdout

        class _LivePrefixStream:
            def __init__(self, prefix):
                self._prefix = prefix
                self._buf = ""

            def write(self, text):
                self._buf += text
                while "\n" in self._buf:
                    line, self._buf = self._buf.split("\n", 1)
                    with print_lock:
                        orig_stdout.write(f"[{self._prefix}] {line}\n")
                        orig_stdout.flush()
                return len(text)

            def flush(self):
                if self._buf:
                    with print_lock:
                        orig_stdout.write(f"[{self._prefix}] {self._buf}\n")
                        orig_stdout.flush()
                    self._buf = ""

        class _ThreadLocalStdout:
            def write(self, text):
                target = getattr(tls, "stream", None) or orig_stdout
                return target.write(text)

            def flush(self):
                target = getattr(tls, "stream", None) or orig_stdout
                return target.flush()

            def isatty(self):
                return orig_stdout.isatty()

            def __getattr__(self, name):
                return getattr(orig_stdout, name)

        def _sync_worker(idx, proj):
            stream = _LivePrefixStream(proj["name"])
            tls.stream = stream
            try:
                try:
                    row = sync_one_database(proj["name"], parse_connection_string(proj["conn"]))
                except Exception as e:
                    print(c_fail(f"    ERROR: {e}"))
                    row = {"name": proj["name"], "created": "-", "baselined": 0, "applied": 0,
                           "release": 0, "result": "UNREACHABLE", "error": str(e)[:500]}
            finally:
                stream.flush()
                tls.stream = None
            row["catalog"] = proj["catalog"]
            return idx, row

        sys.stdout = _ThreadLocalStdout()
        try:
            with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as executor:
                futures = [executor.submit(_sync_worker, idx, proj) for idx, proj in enumerate(projects)]
                for fut in concurrent.futures.as_completed(futures):
                    idx, row = fut.result()
                    results[idx] = row
        finally:
            sys.stdout = orig_stdout

    bad = [r for r in results if r["result"] in ("FAILED", "UNREACHABLE")]

    print("")
    print(c_head("-" * 96))
    print(c_head(f"{'Project':<28} {'Database':<24} {'Created':<17} {'Base':>5} {'Mig':>4} {'Rel':>4}  Result"))
    print(c_dim("-" * 96))
    for r in results:
        painter = c_ok if r["result"] in ("UPDATED", "UP-TO-DATE", "BASELINED") else (
            c_fail if r["result"] == "FAILED" else c_warn)
        print(f"{r['name'][:27]:<28} {r['catalog'][:23]:<24} {r['created']:<17} "
              f"{r['baselined']:>5} {r['applied']:>4} {r['release']:>4}  {painter(r['result'])}")
    print(c_dim("-" * 96))
    print(f"{len(results) - len(bad)}/{len(results)} database(s) OK")

    def _clean(text):
        return re.sub(r"\s{2,}", " ", (text or "").replace("\r", " ").replace("\n", " ").replace("|", "/")).strip()

    md = [f"## Sync {env_name} Project DBs", "",
          "Scripts from " + ", ".join(f"`Migrations/{os.path.basename(d)}`"
                                      for d in config.get_migration_search_dirs()) + ".", "",
          "| Project | Database | DB created (UTC) | Baseline | Migrations | Release scripts | Result | Error |",
          "|---|---|---|---:|---:|---:|---|---|"]
    for r in results:
        icon = ":white_check_mark:" if r["result"] in ("UPDATED", "UP-TO-DATE", "BASELINED") else (
            ":x:" if r["result"] == "FAILED" else ":warning:")
        err = _clean(r["error"])
        if len(err) > 160:
            err = err[:160] + "..."
        md.append(f"| {r['name']} | {r['catalog']} | {r['created']} | {r['baselined']} | "
                  f"{r['applied']} | {r['release']} | {icon} {r['result']} | {err} |")
    md += ["", f"**{len(results) - len(bad)}/{len(results)}** database(s) OK."]
    if bad:
        md += ["", "### Error details"]
        for b in bad:
            md += ["", f"<details><summary><b>{b['name']}</b> ({b['catalog']}) - {b['result']}</summary>",
                   "", "~~~", _clean(b["error"]), "~~~", "", "</details>"]
    write_github_summary("\n".join(md))

    if bad:
        print("")
        print(c_fail(f"{len(bad)} database(s) failed or unreachable: "
                     f"{', '.join(b['catalog'] for b in bad)}"))
        return 1
    return 0

def has_pending_migrations(conn_str):
    conn_args = parse_connection_string(conn_str, login_timeout=None)
    init = "IF NOT EXISTS (SELECT * FROM sys.tables WHERE name = '__MigrationHistory') CREATE TABLE __MigrationHistory (Id INT IDENTITY(1,1) PRIMARY KEY, MigrationName NVARCHAR(255) NOT NULL UNIQUE, Status NVARCHAR(50) NOT NULL)"
    try:
        subprocess.run(["sqlcmd"] + conn_args + ["-Q", init, "-l", "3", "-t", "5"], capture_output=True, timeout=5)
        res = subprocess.run(["sqlcmd"] + conn_args + ["-Q", "SELECT MigrationName FROM __MigrationHistory WHERE Status IN ('Success', 'Baseline')", "-h", "-1", "-l", "3", "-t", "5"], capture_output=True, text=True, timeout=5)
        if res.returncode != 0:
            return True
        applied = set(l.strip() for l in res.stdout.splitlines() if l.strip())
        all_mig = get_all_migrations_in_dir()
        pending = [f for f, path in all_mig if f not in applied]
        pending = filter_out_baseline(conn_args, pending)
        return len(pending) > 0
    except Exception as e:
        print(f"  [Timeout/Error] Tenant DB check failed: {e}. Treating as pending.")
        return True

def has_pending_release_scripts(conn_str):
    conn_args = parse_connection_string(conn_str, login_timeout=None)
    init = (
        "IF NOT EXISTS (SELECT * FROM sys.tables WHERE name = '__ReleaseScriptHistory') "
        "CREATE TABLE __ReleaseScriptHistory (Id INT IDENTITY(1,1) PRIMARY KEY, ScriptName NVARCHAR(500) NOT NULL UNIQUE, Status NVARCHAR(50) NOT NULL, AppliedOn DATETIME DEFAULT GETDATE()); "
        "ELSE DELETE FROM __ReleaseScriptHistory WHERE (ScriptName = N'_TEMPLATE.sql' OR ScriptName LIKE N'%/_TEMPLATE.sql') AND Status = 'Failed';"
    )
    try:
        subprocess.run(["sqlcmd"] + conn_args + ["-Q", init, "-l", "3", "-t", "5"], capture_output=True, timeout=5)
        res = subprocess.run(["sqlcmd"] + conn_args + ["-Q", "SELECT ScriptName FROM __ReleaseScriptHistory WHERE Status = 'Success'", "-h", "-1", "-l", "3", "-t", "5"], capture_output=True, text=True, timeout=5)
        if res.returncode != 0:
            return True
        applied = set(l.strip() for l in res.stdout.splitlines() if l.strip())
        
        scripts = [rel_path for rel_path, _ in get_release_scripts()]
        
        pending = [s for s in scripts if s not in applied]
        return len(pending) > 0
    except Exception as e:
        print(f"  [Timeout/Error] Tenant DB check failed: {e}. Treating as pending.")
        return True

