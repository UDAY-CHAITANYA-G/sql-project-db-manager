"""Entry point the migration-generation workflow runs.

    python ProjectDBTools/ProjectDBManager/generate_migration.py --env DIT
    python ProjectDBTools/ProjectDBManager/generate_migration.py --full-script

Like sync_project_dbs.py it holds no logic: everything lives in sql_db_generate,
which the local manager's menu calls too.
"""
import argparse
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from sql_db import config
from sql_db.console import c_dim, c_fail
from sql_db.generate import cmd_generate_migration, cmd_generate_full_script, bootstrap_env_snapshot


def main():
    parser = argparse.ArgumentParser(description="Generate migration scripts and release assets")
    parser.add_argument("--env", choices=["DIT", "SIT", "PROD"],
                        help="Target environment - required unless --full-script is used alone")
    parser.add_argument("--skip-validate", action="store_true",
                        help="Skip the sqlcmd syntax pre-check (CI does, code review covers it)")
    parser.add_argument("--full-script", action="store_true",
                        help="Rebuild Project_DB.sql and Project_Db.dacpac instead of generating a migration")
    args = parser.parse_args()

    if args.full_script:
        # The consolidated script is built from Schema-Model, so it needs no environment.
        cmd_generate_full_script(fail_on_dacpac_error=True)
        return 0

    if not args.env:
        print(c_fail("ERROR: --env is required (DIT, SIT or PROD)."))
        print(c_fail("       Without it a migration would be written to Migrations/ instead of"))
        print(c_fail("       Migrations/<ENV>, where no pipeline or sync workflow reads it."))
        return 1

    env = config.set_environment(args.env)
    print(c_dim(f"Environment : {env}"))
    print(c_dim(f"Migrations  : {config.MIGRATIONS_DIR}"))
    print(c_dim(f"Snapshot    : {config.SNAPSHOT_FILE}"))

    bootstrap_env_snapshot(env)
    cmd_generate_migration(skip_validate=args.skip_validate)
    return 0


if __name__ == "__main__":
    sys.exit(main())
