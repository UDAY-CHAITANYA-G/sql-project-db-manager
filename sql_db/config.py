"""Paths, environment and other state shared by every part of the DB manager.

Four values change at run time - the active environment's migrations folder, its
snapshot, the folders a sync reads, and the master connection. They live here and
are always referenced as ``config.NAME`` so the CLI, the generator and the
deployment core all see the same value.
"""
import os

# ProjectDBTools/sql_db/config.py -> two levels up is the repo
REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
DATABASE_MANAGER_DIR = os.path.join(REPO_ROOT, "ProjectDBTools", "cli")
DB_PROJ_ROOT = os.path.join(REPO_ROOT, "MyApp.Database")
SCHEMA_MODEL_DIR = os.path.join(DB_PROJ_ROOT, "Schema-Model")
BUILD_OUTPUT_DIR = os.path.join(DB_PROJ_ROOT, "ProjectDBScript")
RELEASE_SCRIPTS_DIR = os.path.join(DB_PROJ_ROOT, "ReleaseScripts")

# --- run-time state --------------------------------------------------------
MIGRATIONS_DIR = os.path.join(DB_PROJ_ROOT, "Migrations")
SNAPSHOT_FILE = os.path.join(MIGRATIONS_DIR, ".ProjectDBMigrationSnapshot.json")
MASTER_CONN = "Data Source=localhost;Initial Catalog=App_Master;Integrated Security=True;Trust Server Certificate=True"

# Environment used by an interactive run when --env is not given. Local work
# happens on DEV/DIT, so the tool just uses it instead of asking every time.
# Set this to None (or SQL_DB_ENV=NONE) to be prompted for the environment.
DEFAULT_ENV = os.environ.get("SQL_DB_ENV", "DIT").strip().upper() or None
if DEFAULT_ENV in ("NONE", "ASK", "PROMPT"):
    DEFAULT_ENV = None

# Routing markers. generate_table_diff tags a statement with one of these as
# its first line; cmd_generate_migration hoists tagged statements out of the
# Tables section into the Deferred Constraints / Drops sections. They are SQL
# comments, so a tag that is never hoisted still produces valid SQL.
MARK_DEFERRED = "-- @@DEFERRED_CONSTRAINT@@"
MARK_DROP = "-- @@DROP@@"

# ==========================================
# UTILITIES
# ==========================================
# Environment-specific migration folders. Each environment (DIT, SIT, PROD)
# reads and writes strictly within its own Migrations/<ENV> folder and diffs
# against its own .ProjectDBMigrationSnapshot_<ENV>.json snapshot.
MIGRATION_PROMOTION_CHAIN = {
    "DIT": ["DIT"],
    "SIT": ["SIT"],
    "PROD": ["PROD"],
}

# Folders the apply/report side reads. main() sets this from the chain once the
# environment is known; it defaults to whatever MIGRATIONS_DIR points at.
MIGRATION_SEARCH_DIRS = None


# The environments this tooling knows about.
ENVIRONMENTS = ("DIT", "SIT", "PROD")

# The environment the current run is for. Release scripts filed under an
# environment folder are limited to it; everything else runs everywhere.
ACTIVE_ENV = None


def set_environment(env):
    """Point the migrations folder, snapshot and search path at one environment."""
    global MIGRATIONS_DIR, SNAPSHOT_FILE, MIGRATION_SEARCH_DIRS, ACTIVE_ENV
    env_upper = env.upper()
    ACTIVE_ENV = env_upper
    MIGRATIONS_DIR = os.path.join(DB_PROJ_ROOT, "Migrations", env_upper)
    SNAPSHOT_FILE = os.path.join(MIGRATIONS_DIR, f".ProjectDBMigrationSnapshot_{env_upper}.json")
    MIGRATION_SEARCH_DIRS = [os.path.join(DB_PROJ_ROOT, "Migrations", e)
                             for e in MIGRATION_PROMOTION_CHAIN.get(env_upper, [env_upper])]
    return env_upper


def set_master_conn(conn_str):
    global MASTER_CONN
    MASTER_CONN = conn_str


def get_migration_search_dirs():
    return MIGRATION_SEARCH_DIRS if MIGRATION_SEARCH_DIRS else [MIGRATIONS_DIR]


# ==========================================
# CONNECTION HELPERS
# ==========================================
# Lives here, the lowest layer, so the diff engine and the deployment core can
# both use it without importing each other.
import re  # noqa: E402  (kept next to the helper that needs it)
def parse_connection_string(conn_str, login_timeout=30):
    args = []
    server_match = re.search(r"(Server|Data\s+Source)\s*=\s*([^;]+)", conn_str, re.I)
    if server_match:
        srv = server_match.group(2).strip()
        # Force TCP/IP for bare localhost (avoid ODBC 18 Shared Memory Provider Timeout [258] under parallel load).
        if srv.lower() == "localhost" or srv.lower().startswith("localhost,"):
            srv = f"tcp:{srv}"
        args.extend(["-S", srv])
    db_match = re.search(r"(Database|Initial\s+Catalog)\s*=\s*([^;]+)", conn_str, re.I)
    if db_match: args.extend(["-d", db_match.group(2).strip()])
    if "Integrated Security=True" in conn_str or "Trusted_Connection=True" in conn_str:
        args.append("-E")
    else:
        u_m = re.search(r"(User\s+Id|UID|User_Id)\s*=\s*([^;]+)", conn_str, re.I)
        p_m = re.search(r"(Password|PWD)\s*=\s*([^;]+)", conn_str, re.I)
        if u_m: args.extend(["-U", u_m.group(2).strip()])
        if p_m: args.extend(["-P", p_m.group(2).strip()])
    
    # Enable secure encryption (-N) if Encrypt=True or Encrypt=yes is specified (required by Azure SQL)
    if re.search(r"Encrypt\s*=\s*(True|Yes)", conn_str, re.I):
        args.append("-N")
        
    args.append("-C")
    # QUOTED_IDENTIFIER ON (-I). sqlcmd defaults it to OFF, and SQL Server stores the setting with every
    # procedure, function and view a script creates. Objects created with it OFF fail at run time on
    # SELECT INTO / DML against tables with filtered indexes or indexed views (Model.RiskRanking stage swap).
    args.append("-I")
    if login_timeout is not None:
        args.extend(["-l", str(int(login_timeout))])
    return args
