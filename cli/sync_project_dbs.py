"""Entry point the DIT/SIT sync workflows run.

    python ProjectDBTools/ProjectDBManager/sync_project_dbs.py --env DIT

It is deliberately tiny: everything it does lives in sql_db_deploy, which the
local manager's menu calls too. Connection settings come from --master-conn or
from PROJECTDB_SQL_SERVER / PROJECTDB_MASTER_DB / PROJECTDB_SQL_USER /
SQLCMDPASSWORD. Exits non-zero if any database failed.
"""
import argparse
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from sql_db import config
from sql_db.console import c_fail, c_dim
from sql_db.deploy import build_master_conn_from_env, cmd_sync_environment, get_projects


def main():
    parser = argparse.ArgumentParser(description="Sync an environment's project databases")
    parser.add_argument("--env", required=True, choices=["DIT", "SIT", "PROD"],
                        help="Target environment")
    parser.add_argument("--master-conn", help="Master DB connection string "
                                              "(otherwise built from PROJECTDB_* settings)")
    parser.add_argument("--workers", type=int, default=4,
                        help="Max number of project databases to sync in parallel (default: 4)")
    parser.add_argument("--projects", help="Comma-separated project names or DB catalog names to sync (default: all active)")
    args = parser.parse_args()

    env = config.set_environment(args.env)

    if args.master_conn:
        config.set_master_conn(args.master_conn)
        print(c_dim("Master connection from --master-conn."))
    else:
        try:
            config.set_master_conn(build_master_conn_from_env())
            print(c_dim("Master connection built from PROJECTDB_* environment settings."))
        except RuntimeError as e:
            print(c_fail(f"ERROR: {e}"))
            return 1

    selected_projects = None
    if args.projects:
        wanted = {x.strip().lower() for x in args.projects.split(",") if x.strip()}
        if wanted:
            all_projects = get_projects("apply")
            selected_projects = [
                p for p in all_projects
                if (p.get("catalog") or "").lower() in wanted or (p.get("name") or "").lower() in wanted
            ]
            if not selected_projects:
                print(c_fail(f"ERROR: None of the requested projects matched active DBs: {args.projects}"))
                return 1

    return cmd_sync_environment(
        env,
        projects=selected_projects,
        max_workers=args.workers,
    )


if __name__ == "__main__":
    sys.exit(main())
