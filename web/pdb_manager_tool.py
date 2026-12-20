"""App DB Monitor Tool - Master-Detail Web UI for dbo.DbMaintenanceJobLog.

Automatically fetches the job run list from Master DB (dbo.DbMaintenanceJobLog),
displays the full dashboard, JSON report, and audit log for any selected record,
and also supports inspecting/uploading local db-cleaner-report.json / .log files.

Usage:
    python ProjectDBTools/DBMonitor/db_monitor.py
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

MONITOR_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.abspath(os.path.join(MONITOR_DIR, "..", ".."))
TOOLS_DIR = os.path.join(REPO_ROOT, "ProjectDBTools")
sys.path.insert(0, TOOLS_DIR)

from sql_db import config  # noqa: E402
from sql_db.config import parse_connection_string  # noqa: E402
from sql_db.deploy import build_master_conn_from_env, get_projects  # noqa: E402

STATIC_HTML_PATH = os.path.join(MONITOR_DIR, "index.html")
USER_CONFIG_PATH = os.path.join(os.path.expanduser("~"), ".app_db_monitor.json")
_INITIAL_MASTER_CONN = config.MASTER_CONN
_INITIAL_DEFAULT_ENV = config.DEFAULT_ENV or "DIT"
_INITIAL_WORKERS = 4


def _parse_conn_fields(conn_str):
    srv_m = re.search(r"(?:Server|Data\s+Source)\s*=\s*([^;]+)", conn_str or "", re.I)
    db_m = re.search(r"(?:Database|Initial\s+Catalog)\s*=\s*([^;]+)", conn_str or "", re.I)
    usr_m = re.search(r"(?:User\s+Id|UID|User_Id)\s*=\s*([^;]+)", conn_str or "", re.I)
    pwd_m = re.search(r"(?:Password|PWD)\s*=\s*([^;]+)", conn_str or "", re.I)
    integrated = bool(re.search(r"(?:Integrated\s+Security|Trusted_Connection)\s*=\s*(?:True|SSPI|Yes)", conn_str or "", re.I))
    trust_cert = bool(re.search(r"Trust\s*Server\s*Certificate\s*=\s*(?:True|Yes)", conn_str or "", re.I))
    encrypt = bool(re.search(r"Encrypt\s*=\s*(?:True|Yes)", conn_str or "", re.I))
    return {
        "sql_server": srv_m.group(1).strip() if srv_m else "",
        "master_db": db_m.group(1).strip() if db_m else "",
        "auth_mode": "windows" if integrated else "sql",
        "sql_user": usr_m.group(1).strip() if usr_m else "",
        "sql_password": pwd_m.group(1).strip() if pwd_m else "",
        "trust_cert": trust_cert,
        "encrypt": encrypt,
    }


def _mask_conn_password(conn_str):
    return re.sub(r"(?i)(Password|PWD)\s*=\s*[^;]+", r"\1=***", conn_str or "")


def _build_conn_from_fields(fields, fallback_conn=None):
    existing_conn = fallback_conn or _get_master_conn()
    existing = _parse_conn_fields(existing_conn)

    raw_conn = (fields.get("connection_string") or "").strip()
    if raw_conn:
        parsed_raw = _parse_conn_fields(raw_conn)
        if not parsed_raw["sql_server"] or not parsed_raw["master_db"]:
            raise ValueError("Connection string must include Server/Data Source and Database/Initial Catalog.")
        if parsed_raw["auth_mode"] == "sql" and parsed_raw["sql_password"] in ("", "***"):
            if existing["sql_password"]:
                if re.search(r"(?i)(Password|PWD)\s*=", raw_conn):
                    raw_conn = re.sub(r"(?i)((?:Password|PWD)\s*=)\s*\*\*\*", rf"\1{existing['sql_password']}", raw_conn)
                else:
                    raw_conn = raw_conn.rstrip(";") + f";Password={existing['sql_password']}"
            else:
                raise ValueError("Password is required in the connection string for SQL Server authentication.")
        return raw_conn

    sql_server = (fields.get("sql_server") or existing["sql_server"] or "").strip()
    master_db = (fields.get("master_db") or existing["master_db"] or "").strip()
    auth_mode = (fields.get("auth_mode") or existing["auth_mode"] or "sql").strip().lower()
    trust_cert = bool(fields.get("trust_cert", True))
    encrypt = bool(fields.get("encrypt", False))
    if not sql_server or not master_db:
        raise ValueError("SQL Server and Master DB Name are required.")
    parts = [f"Data Source={sql_server}", f"Initial Catalog={master_db}"]
    if trust_cert:
        parts.append("Trust Server Certificate=True")
    if encrypt:
        parts.append("Encrypt=True")
    if auth_mode == "windows":
        parts.append("Integrated Security=True")
    else:
        sql_user = (fields.get("sql_user") or existing["sql_user"] or "").strip()
        sql_password = fields.get("sql_password")
        if sql_password is None or str(sql_password) == "":
            sql_password = existing["sql_password"]
        if not sql_user or not sql_password:
            raise ValueError("SQL Username and Password are required for SQL Server authentication.")
        parts.append(f"User ID={sql_user}")
        parts.append(f"Password={sql_password}")
    return ";".join(parts)


def _apply_user_config_dict(cfg):
    conn_str = _build_conn_from_fields(cfg, fallback_conn=_INITIAL_MASTER_CONN)
    config.set_master_conn(conn_str)
    default_env = (cfg.get("default_env") or _INITIAL_DEFAULT_ENV or "DIT").strip().upper()
    if default_env in ("DIT", "SIT", "PROD"):
        config.DEFAULT_ENV = default_env
        config.set_environment(default_env)
    parsed = _parse_conn_fields(conn_str)
    if parsed["auth_mode"] == "sql":
        os.environ["PROJECTDB_SQL_SERVER"] = parsed["sql_server"]
        os.environ["PROJECTDB_MASTER_DB"] = parsed["master_db"]
        os.environ["PROJECTDB_SQL_USER"] = parsed["sql_user"]
        os.environ["SQLCMDPASSWORD"] = parsed["sql_password"]
    else:
        for k in ("PROJECTDB_SQL_SERVER", "PROJECTDB_MASTER_DB", "PROJECTDB_SQL_USER", "SQLCMDPASSWORD"):
            os.environ.pop(k, None)
    return conn_str


def _load_user_config():
    if not os.path.exists(USER_CONFIG_PATH):
        return None
    try:
        with open(USER_CONFIG_PATH, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return None


def _get_effective_config_public():
    saved = _load_user_config()
    raw_conn = _get_master_conn()
    fields = _parse_conn_fields(raw_conn)
    return {
        "connection_string_masked": _mask_conn_password(raw_conn),
        "sql_server": fields["sql_server"],
        "master_db": fields["master_db"],
        "auth_mode": fields["auth_mode"],
        "sql_user": fields["sql_user"],
        "has_password": bool(fields["sql_password"]),
        "trust_cert": fields["trust_cert"],
        "encrypt": fields["encrypt"],
        "default_env": (saved or {}).get("default_env") or config.DEFAULT_ENV or "DIT",
        "default_workers": int((saved or {}).get("default_workers") or _INITIAL_WORKERS),
        "using_custom_config": os.path.exists(USER_CONFIG_PATH),
        "config_path": USER_CONFIG_PATH,
    }


_startup_cfg = _load_user_config()
if _startup_cfg:
    try:
        _apply_user_config_dict(_startup_cfg)
    except Exception:
        pass


def _get_master_conn():
    mc = config.MASTER_CONN
    if _load_user_config() is None and (
        os.environ.get("PROJECTDB_SQL_SERVER") or os.environ.get("PROJECTDB_MASTER_DB") or os.environ.get("PROJECTDB_SQL_USER")
    ):
        try:
            return build_master_conn_from_env()
        except Exception:
            pass
    return mc[0] if isinstance(mc, (tuple, list)) else mc


def _run_sql_lines(conn_str, sql, timeout=20, sep="|"):
    conn_args = parse_connection_string(conn_str)
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".sql", delete=False, encoding="utf-8"
        ) as tf:
            tf.write(sql)
            tmp_path = tf.name
        res = subprocess.run(
            ["sqlcmd"] + conn_args + ["-b", "-f", "65001", "-i", tmp_path, "-W", "-s", sep, "-h", "-1"],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        if res.returncode != 0:
            raise RuntimeError((res.stderr or res.stdout or "sqlcmd failed").strip())
        return res.stdout.splitlines()
    finally:
        if tmp_path and os.path.exists(tmp_path):
            os.remove(tmp_path)


def _query_one_pdb_summary(proj):
    """Fetch migration & release summary counts for one project DB (safe for older schemas)."""
    sql = """
SET NOCOUNT ON;
SELECT '@@MIG@@';
IF OBJECT_ID(N'[dbo].[__MigrationHistory]', N'U') IS NOT NULL
BEGIN
    SELECT
        COUNT(*),
        ISNULL(SUM(CASE WHEN Status = 'Failed' THEN 1 ELSE 0 END), 0),
        ISNULL((SELECT TOP (1) MigrationName + '|' + Status + '|' + ISNULL(CONVERT(VARCHAR(30), AppliedOn, 127), '')
                FROM [dbo].[__MigrationHistory] ORDER BY Id DESC), '||')
    FROM [dbo].[__MigrationHistory];
END
ELSE
    SELECT 0, 0, '||';

SELECT '@@REL@@';
IF OBJECT_ID(N'[dbo].[__ReleaseScriptHistory]', N'U') IS NOT NULL
BEGIN
    SELECT
        COUNT(*),
        ISNULL(SUM(CASE WHEN Status = 'Failed' THEN 1 ELSE 0 END), 0),
        ISNULL((SELECT TOP (1) ScriptName + '|' + Status + '|' + ISNULL(CONVERT(VARCHAR(30), AppliedOn, 127), '')
                FROM [dbo].[__ReleaseScriptHistory] ORDER BY Id DESC), '||')
    FROM [dbo].[__ReleaseScriptHistory];
END
ELSE
    SELECT 0, 0, '||';
"""
    item = {
        "name": proj["name"],
        "catalog": proj["catalog"],
        "online": True,
        "error": "",
        "migration_count": 0,
        "failed_migrations": 0,
        "last_migration": "",
        "last_migration_status": "",
        "last_migration_on": "",
        "release_count": 0,
        "failed_releases": 0,
        "last_release": "",
        "last_release_status": "",
        "last_release_on": "",
    }
    def _safe_int(v):
        try:
            s = str(v or "").strip()
            if not s or s.upper() == "NULL":
                return 0
            return int(float(s))
        except Exception:
            return 0

    try:
        sep = "\x1f"
        lines = _run_sql_lines(proj["conn"], sql, timeout=12, sep=sep)
        sec = None
        for ln in lines:
            st = ln.strip()
            if st in ("@@MIG@@", "@@REL@@"):
                sec = st
                continue
            if sep not in ln:
                continue
            p = [x.strip() for x in ln.split(sep)]
            if sec == "@@MIG@@" and len(p) >= 3:
                sub = p[2].split("|") if "|" in p[2] else [p[2], "", ""]
                item["migration_count"] = _safe_int(p[0])
                item["failed_migrations"] = _safe_int(p[1])
                item["last_migration"] = sub[0] if len(sub) > 0 else ""
                item["last_migration_status"] = sub[1] if len(sub) > 1 else ""
                item["last_migration_on"] = sub[2] if len(sub) > 2 else ""
            elif sec == "@@REL@@" and len(p) >= 3:
                sub = p[2].split("|") if "|" in p[2] else [p[2], "", ""]
                item["release_count"] = _safe_int(p[0])
                item["failed_releases"] = _safe_int(p[1])
                item["last_release"] = sub[0] if len(sub) > 0 else ""
                item["last_release_status"] = sub[1] if len(sub) > 1 else ""
                item["last_release_on"] = sub[2] if len(sub) > 2 else ""
    except Exception as exc:
        item["online"] = False
        item["error"] = str(exc)
    return item


def fetch_pdb_audit_list(master_conn):
    """Return all active PDBs from Master DB with __MigrationHistory & __ReleaseScriptHistory summaries."""
    projects = discover_target_databases(master_conn)
    if not projects:
        return []
    workers = min(8, max(1, len(projects)))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(_query_one_pdb_summary, projects))


def fetch_pdb_audit_detail(master_conn, target_db, limit=250):
    """Fetch complete __MigrationHistory and __ReleaseScriptHistory rows for one PDB."""
    projects = discover_target_databases(master_conn)
    proj = next((p for p in projects if p["catalog"].lower() == target_db.lower() or p["name"].lower() == target_db.lower()), None)
    if not proj:
        raise ValueError(f"Project database '{target_db}' not found in active Master DB projects.")

    sql = f"""
SET NOCOUNT ON;
SELECT '@@MIG@@';
IF OBJECT_ID(N'[dbo].[__MigrationHistory]', N'U') IS NOT NULL
BEGIN
    DECLARE @mExtra BIT = CASE
        WHEN COL_LENGTH(N'[dbo].[__MigrationHistory]', N'ScriptDetails') IS NOT NULL
         AND COL_LENGTH(N'[dbo].[__MigrationHistory]', N'ChangedBy') IS NOT NULL
         AND COL_LENGTH(N'[dbo].[__MigrationHistory]', N'ChangedOn') IS NOT NULL
         AND COL_LENGTH(N'[dbo].[__MigrationHistory]', N'ErrorMessage') IS NOT NULL
        THEN 1 ELSE 0 END;
    IF @mExtra = 1
        EXEC sp_executesql N'
            SELECT TOP ({int(limit)})
                MigrationName,
                Status,
                ISNULL(CONVERT(VARCHAR(30), AppliedOn, 127), ''''),
                ISNULL(REPLACE(REPLACE(LEFT(ScriptDetails, 4000), CHAR(13), '' ''), CHAR(10), '' ''), ''''),
                ISNULL(ChangedBy, ''''),
                ISNULL(CONVERT(VARCHAR(30), ChangedOn, 127), ''''),
                ISNULL(REPLACE(REPLACE(ErrorMessage, CHAR(13), '' ''), CHAR(10), '' ''), '''')
            FROM [dbo].[__MigrationHistory]
            ORDER BY Id DESC;';
    ELSE
        SELECT TOP ({int(limit)})
            MigrationName,
            Status,
            ISNULL(CONVERT(VARCHAR(30), AppliedOn, 127), ''),
            '', '', '', ''
        FROM [dbo].[__MigrationHistory]
        ORDER BY Id DESC;
END

SELECT '@@REL@@';
IF OBJECT_ID(N'[dbo].[__ReleaseScriptHistory]', N'U') IS NOT NULL
BEGIN
    DECLARE @rExtra BIT = CASE
        WHEN COL_LENGTH(N'[dbo].[__ReleaseScriptHistory]', N'ScriptDetails') IS NOT NULL
         AND COL_LENGTH(N'[dbo].[__ReleaseScriptHistory]', N'ChangedBy') IS NOT NULL
         AND COL_LENGTH(N'[dbo].[__ReleaseScriptHistory]', N'ChangedOn') IS NOT NULL
         AND COL_LENGTH(N'[dbo].[__ReleaseScriptHistory]', N'ErrorMessage') IS NOT NULL
        THEN 1 ELSE 0 END;
    IF @rExtra = 1
        EXEC sp_executesql N'
            SELECT TOP ({int(limit)})
                ScriptName,
                Status,
                ISNULL(CONVERT(VARCHAR(30), AppliedOn, 127), ''''),
                ISNULL(REPLACE(REPLACE(LEFT(ScriptDetails, 4000), CHAR(13), '' ''), CHAR(10), '' ''), ''''),
                ISNULL(ChangedBy, ''''),
                ISNULL(CONVERT(VARCHAR(30), ChangedOn, 127), ''''),
                ISNULL(REPLACE(REPLACE(ErrorMessage, CHAR(13), '' ''), CHAR(10), '' ''), '''')
            FROM [dbo].[__ReleaseScriptHistory]
            ORDER BY Id DESC;';
    ELSE
        SELECT TOP ({int(limit)})
            ScriptName,
            Status,
            ISNULL(CONVERT(VARCHAR(30), AppliedOn, 127), ''),
            '', '', '', ''
        FROM [dbo].[__ReleaseScriptHistory]
        ORDER BY Id DESC;
END
"""
    sep = "\x1f"
    lines = _run_sql_lines(proj["conn"], sql, timeout=25, sep=sep)
    migrations = []
    releases = []
    sec = None
    for ln in lines:
        st = ln.strip()
        if st in ("@@MIG@@", "@@REL@@"):
            sec = st
            continue
        if sep not in ln:
            continue
        p = [x.strip() for x in ln.split(sep)]
        if len(p) < 7:
            continue
        row = {
            "name": p[0],
            "status": p[1] or "Success",
            "applied_on": p[2],
            "script_details": p[3],
            "changed_by": p[4],
            "changed_on": p[5],
            "error_message": p[6],
        }
        if sec == "@@MIG@@":
            migrations.append(row)
        elif sec == "@@REL@@":
            releases.append(row)
    return {
        "project": {"name": proj["name"], "catalog": proj["catalog"]},
        "migrations": migrations,
        "releases": releases,
    }


def make_handler(default_report, default_log, server_token=None, on_client_ping=None):
    manager_script = os.path.join(TOOLS_DIR, "cli", "db_manager.py")
    sync_script = os.path.join(TOOLS_DIR, "cli", "sync_project_dbs.py")
    code_review_script = os.path.join(TOOLS_DIR, "review", "code-review-agent.ps1")
    ansi_re = re.compile(r"\x1b\[[0-9;]*m")
    jobs_lock = threading.Lock()
    jobs_store = {}
    server_token = server_token or str(uuid.uuid4())[:8]

    def _strip_ansi(text):
        return ansi_re.sub("", text or "")

    _ERROR_LINE_RE = re.compile(
        r"(?:\[(?:error|fail|failed)\]|^(?:error|fatal|traceback)\b|\b(?:error|fatal|exception|failed)\s*:|"
        r"\bdeployment failed\b|\bmsg\s+\d+,\s*level\s+\d+|\bsqlcmd:\s*error:)",
        re.I,
    )

    def _is_error_line(ln):
        if re.match(r"^\s*\[\d+/\d+\]\s*\(\d+%\)\s*Validating:", ln):
            return False
        return bool(_ERROR_LINE_RE.search(ln or ""))

    def _is_warn_line(ln):
        low = ln.lower()
        return "warning" in low or "[warn]" in low

    def _start_async_job(action, env_name, cmd=None, cleaner_kwargs=None):
        job_id = str(uuid.uuid4())[:8]
        job = {
            "job_id": job_id,
            "action": action,
            "env": env_name,
            "status": "Running",
            "exit_code": None,
            "started_epoch": time.time(),
            "elapsed_seconds": 0.0,
            "lines": [],
            "errors": [],
            "warnings": [],
            "report": None,
            "proc": None,
            "cancel_requested": False,
        }
        with jobs_lock:
            jobs_store[job_id] = job

        def _worker():
            try:
                if action == "delete-db" and cleaner_kwargs is not None:
                    target_db = cleaner_kwargs["target_db"]
                    m_conn = cleaner_kwargs["master_conn"]
                    with jobs_lock:
                        job["lines"].append(f"[START] Delete Project DB ({env_name}): target={target_db}")
                    projs = get_projects("delete")
                    target = next((p for p in projs if (p.get("catalog") or "").lower() == target_db.lower()), None)
                    if not target:
                        raise RuntimeError(f"Project database '{target_db}' not found in Master DB.")
                    p_args = parse_connection_string(target["conn"])
                    db_name = p_args[p_args.index("-d") + 1] if "-d" in p_args else ""
                    if not db_name:
                        raise RuntimeError("Could not determine database name from project connection string.")
                    master_args = list(p_args)
                    master_args[master_args.index("-d") + 1] = "master"
                    drop_sql = (
                        f"IF DB_ID('{db_name}') IS NULL BEGIN RAISERROR('Database does not exist', 16, 1); END "
                        f"ELSE BEGIN ALTER DATABASE [{db_name}] SET SINGLE_USER WITH ROLLBACK IMMEDIATE; "
                        f"DROP DATABASE [{db_name}]; END"
                    )
                    with jobs_lock:
                        job["lines"].append(f"[DROP] Dropping database [{db_name}] ...")
                    res_drop = subprocess.run(["sqlcmd"] + master_args + ["-Q", drop_sql, "-b"], capture_output=True, text=True)
                    if res_drop.returncode != 0:
                        err = (res_drop.stderr or res_drop.stdout or "DROP DATABASE failed").strip()
                        raise RuntimeError(f"DROP FAILED: {err}")
                    with jobs_lock:
                        job["lines"].append(f"[OK] Dropped database [{db_name}].")
                    safe_name = target["name"].replace("'", "''")
                    cleanup_sql = (
                        "SET XACT_ABORT ON; "
                        "BEGIN TRANSACTION; "
                        "DECLARE @ProjectId BIGINT; "
                        f"SELECT @ProjectId = Id FROM Client.ClientProject WHERE Name = '{safe_name}'; "
                        "IF @ProjectId IS NOT NULL BEGIN "
                        "DELETE FROM Client.ClientProjectJob WHERE ProjectId = @ProjectId; "
                        "DELETE FROM Client.ClientProjectConnection WHERE ProjectId = @ProjectId; "
                        "DELETE FROM Client.ClientProject WHERE Id = @ProjectId; "
                        "END; "
                        "COMMIT TRANSACTION;"
                    )
                    res_mark = subprocess.run(["sqlcmd"] + parse_connection_string(m_conn) + ["-Q", cleanup_sql, "-b"], capture_output=True, text=True)
                    if res_mark.returncode != 0:
                        warn_txt = (res_mark.stderr or res_mark.stdout or "").strip()
                        with jobs_lock:
                            job["warnings"].append(f"Database dropped, but Master DB cleanup failed: {warn_txt}")
                            job["lines"].append(f"[WARN] Database dropped, but Master DB cleanup failed: {warn_txt}")
                    else:
                        with jobs_lock:
                            job["lines"].append("[OK] Removed Master DB records (ClientProjectJob, ClientProjectConnection, ClientProject).")
                    with jobs_lock:
                        job["exit_code"] = 0
                        job["status"] = "Success"
                else:
                    env_vars = os.environ.copy()
                    env_vars["PYTHONUTF8"] = "1"
                    env_vars["PYTHONIOENCODING"] = "utf-8"
                    env_vars["PYTHONUNBUFFERED"] = "1"
                    run_cmd = list(cmd)
                    if run_cmd and run_cmd[0] == sys.executable and "-u" not in run_cmd[1:3]:
                        run_cmd.insert(1, "-u")
                    with jobs_lock:
                        job["lines"].append(f"[START] Running {action} ({env_name})...")
                    proc = subprocess.Popen(
                        run_cmd,
                        cwd=REPO_ROOT,
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        env=env_vars,
                        bufsize=1,
                    )
                    with jobs_lock:
                        job["proc"] = proc
                    for raw_ln in iter(proc.stdout.readline, ""):
                        clean_ln = _strip_ansi(raw_ln.rstrip("\r\n"))
                        if not clean_ln:
                            continue
                        with jobs_lock:
                            job["lines"].append(clean_ln)
                            if _is_error_line(clean_ln):
                                job["errors"].append(clean_ln)
                            elif _is_warn_line(clean_ln):
                                job["warnings"].append(clean_ln)
                    proc.stdout.close()
                    rc = proc.wait()
                    with jobs_lock:
                        if not job["cancel_requested"]:
                            job["exit_code"] = rc
                            job["status"] = "Success" if rc == 0 else "Failed"
            except Exception as exc:
                with jobs_lock:
                    if not job["cancel_requested"]:
                        job["errors"].append(str(exc))
                        job["lines"].append(f"[ERROR] {exc}")
                        job["exit_code"] = 1
                        job["status"] = "Failed"
            finally:
                with jobs_lock:
                    job["proc"] = None
                    job["elapsed_seconds"] = round(time.time() - job["started_epoch"], 2)

        threading.Thread(target=_worker, daemon=True).start()
        return job_id

    class MonitorHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def _send_json(self, payload, status=200):
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            parsed = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(parsed.query)

            if parsed.path in ("/", "/index.html"):
                with open(STATIC_HTML_PATH, "rb") as fh:
                    content = fh.read()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)
                return

            if parsed.path == "/api/pdb-audit":
                target_db = qs.get("db", [""])[0].strip()
                master_conn = _get_master_conn()
                try:
                    if target_db:
                        detail = fetch_pdb_audit_detail(master_conn, target_db)
                        self._send_json({"connected": True, **detail})
                    else:
                        projects = fetch_pdb_audit_list(master_conn)
                        self._send_json({"connected": True, "projects": projects})
                except Exception as exc:
                    self._send_json({"connected": False, "error": str(exc), "projects": [], "migrations": [], "releases": []}, status=500 if target_db else 200)
                return

            if parsed.path == "/api/tools/projects":
                env_name = (qs.get("env", ["DIT"])[0] or "DIT").upper()
                mode = (qs.get("mode", ["apply"])[0] or "apply").strip().lower()
                config.set_environment(env_name)
                master_conn = _get_master_conn()
                config.set_master_conn(master_conn)
                try:
                    if mode == "delete":
                        projects = get_projects("delete")
                        self._send_json({
                            "connected": True,
                            "env": env_name,
                            "projects": [{"name": p["name"], "catalog": p["catalog"], "status": p.get("status", "")} for p in projects],
                        })
                    else:
                        projects = get_projects("apply")
                        self._send_json({
                            "connected": True,
                            "env": env_name,
                            "projects": [{"name": p["name"], "catalog": p["catalog"]} for p in projects],
                        })
                except Exception as exc:
                    self._send_json({"connected": False, "error": str(exc), "projects": []})
                return

            if parsed.path == "/api/ping":
                if on_client_ping:
                    on_client_ping()
                self._send_json({"ok": True, "server_token": server_token})
                return

            if parsed.path == "/api/config":
                self._send_json({"ok": True, "config": _get_effective_config_public()})
                return

            if parsed.path == "/api/tools/jobs":
                with jobs_lock:
                    items = []
                    for j in reversed(list(jobs_store.values())):
                        elapsed = j["elapsed_seconds"] if j["status"] != "Running" else round(time.time() - j["started_epoch"], 2)
                        items.append({
                            "job_id": j["job_id"],
                            "action": j["action"],
                            "env": j["env"],
                            "status": j["status"],
                            "exit_code": j["exit_code"],
                            "elapsed_seconds": elapsed,
                            "line_count": len(j["lines"]),
                            "error_count": len(j["errors"]),
                            "warning_count": len(j["warnings"]),
                        })
                self._send_json({"jobs": items})
                return

            if parsed.path == "/api/tools/job":
                job_id = qs.get("id", [""])[0]
                with jobs_lock:
                    job = jobs_store.get(job_id)
                    if not job:
                        self._send_json({"error": "Job not found"}, status=404)
                        return
                    elapsed = job["elapsed_seconds"] if job["status"] != "Running" else round(time.time() - job["started_epoch"], 2)
                    payload = {
                        "job_id": job["job_id"],
                        "action": job["action"],
                        "env": job["env"],
                        "status": job["status"],
                        "exit_code": job["exit_code"],
                        "elapsed_seconds": elapsed,
                        "line_count": len(job["lines"]),
                        "error_count": len(job["errors"]),
                        "warning_count": len(job["warnings"]),
                        "lines": list(job["lines"]),
                        "errors": list(job["errors"]),
                        "warnings": list(job["warnings"]),
                        "report": job["report"],
                    }
                self._send_json(payload)
                return

            self.send_response(404)
            self.end_headers()

        def do_POST(self):
            parsed = urllib.parse.urlparse(self.path)
            length = int(self.headers.get("Content-Length", "0") or "0")
            raw_body = self.rfile.read(length).decode("utf-8") if length > 0 else "{}"
            try:
                body = json.loads(raw_body)
            except Exception as exc:
                self._send_json({"error": f"Invalid JSON: {exc}"}, status=400)
                return

            if parsed.path == "/api/config/test":
                try:
                    test_conn = _build_conn_from_fields(body)
                    t0 = time.time()
                    conn_args = parse_connection_string(test_conn, login_timeout=8)
                    q = "SET NOCOUNT ON; SELECT @@SERVERNAME + '|' + DB_NAME() + '|' + SUSER_SNAME();"
                    res = subprocess.run(
                        ["sqlcmd"] + conn_args + ["-b", "-Q", q, "-h", "-1", "-W"],
                        capture_output=True, text=True, timeout=12,
                    )
                    latency_ms = round((time.time() - t0) * 1000, 1)
                    if res.returncode != 0:
                        err = (res.stderr or res.stdout or "Connection test failed").strip()
                        self._send_json({"ok": False, "error": err, "latency_ms": latency_ms})
                        return
                    row = next((ln.strip() for ln in res.stdout.splitlines() if "|" in ln), "")
                    parts = row.split("|") if row else ["", "", ""]
                    self._send_json({
                        "ok": True,
                        "server_name": parts[0].strip() if len(parts) > 0 else "",
                        "db_name": parts[1].strip() if len(parts) > 1 else "",
                        "login_name": parts[2].strip() if len(parts) > 2 else "",
                        "latency_ms": latency_ms,
                    })
                except Exception as exc:
                    self._send_json({"ok": False, "error": str(exc)})
                return

            if parsed.path == "/api/config/reset":
                try:
                    if os.path.exists(USER_CONFIG_PATH):
                        os.remove(USER_CONFIG_PATH)
                    config.set_master_conn(_INITIAL_MASTER_CONN)
                    config.DEFAULT_ENV = _INITIAL_DEFAULT_ENV
                    config.set_environment(_INITIAL_DEFAULT_ENV)
                    for k in ("PROJECTDB_SQL_SERVER", "PROJECTDB_MASTER_DB", "PROJECTDB_SQL_USER", "SQLCMDPASSWORD"):
                        os.environ.pop(k, None)
                    self._send_json({"ok": True, "config": _get_effective_config_public()})
                except Exception as exc:
                    self._send_json({"ok": False, "error": str(exc)}, status=500)
                return

            if parsed.path == "/api/config":
                try:
                    resolved_conn = _build_conn_from_fields(body)
                    parsed_resolved = _parse_conn_fields(resolved_conn)
                    to_save = {
                        "sql_server": parsed_resolved["sql_server"],
                        "master_db": parsed_resolved["master_db"],
                        "auth_mode": parsed_resolved["auth_mode"],
                        "sql_user": parsed_resolved["sql_user"],
                        "sql_password": parsed_resolved["sql_password"],
                        "trust_cert": parsed_resolved["trust_cert"],
                        "encrypt": parsed_resolved["encrypt"],
                        "default_env": (body.get("default_env") or "DIT").strip().upper(),
                        "default_workers": max(1, min(8, int(body.get("default_workers") or 4))),
                    }
                    _apply_user_config_dict(to_save)
                    with open(USER_CONFIG_PATH, "w", encoding="utf-8") as fh:
                        json.dump(to_save, fh, indent=2)
                    self._send_json({"ok": True, "config": _get_effective_config_public()})
                except Exception as exc:
                    self._send_json({"ok": False, "error": str(exc)}, status=400)
                return

            if parsed.path == "/api/tools/cancel":
                jid = (body.get("job_id") or "").strip()
                with jobs_lock:
                    job = jobs_store.get(jid)
                    if not job:
                        self._send_json({"ok": False, "error": "Job not found"}, status=404)
                        return
                    if job["status"] != "Running":
                        self._send_json({"ok": False, "error": f"Job #{jid} is already {job['status']}."}, status=400)
                        return
                    job["cancel_requested"] = True
                    job["status"] = "Cancelled"
                    job["exit_code"] = -1
                    job["elapsed_seconds"] = round(time.time() - job["started_epoch"], 2)
                    job["lines"].append("[CANCELLED] Job cancelled by user.")
                    job["warnings"].append("Job cancelled by user.")
                    proc = job.get("proc")
                if proc is not None and proc.poll() is None:
                    try:
                        if os.name == "nt":
                            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True, timeout=8)
                        else:
                            proc.terminate()
                    except Exception:
                        try:
                            proc.kill()
                        except Exception:
                            pass
                self._send_json({"ok": True, "job_id": jid, "status": "Cancelled"})
                return

            if parsed.path != "/api/tools/run":
                self.send_response(404)
                self.end_headers()
                return

            action = (body.get("action") or "").strip()
            with jobs_lock:
                running_same = next(
                    (j for j in jobs_store.values() if j["action"] == action and j["status"] == "Running"),
                    None,
                )
            if running_same:
                self._send_json({
                    "error": f"'{action}' is already running (Job #{running_same['job_id']}). Wait for it to finish or cancel it first.",
                    "running_job_id": running_same["job_id"],
                }, status=409)
                return

            env_name = (body.get("env") or "DIT").upper()
            master_conn = _get_master_conn()
            config.set_environment(env_name)
            config.set_master_conn(master_conn)

            try:
                if action == "generate":
                    cmd = [sys.executable, manager_script, "--action", "generate", "--env", env_name]
                    if body.get("skip_validate"):
                        cmd.append("--skip-validate")
                    jid = _start_async_job(action, env_name, cmd=cmd)
                    self._send_json({"job_id": jid, "status": "Running", "action": action})
                    return

                if action == "full-script":
                    cmd = [sys.executable, manager_script, "--action", "full-script", "--env", env_name]
                    jid = _start_async_job(action, env_name, cmd=cmd)
                    self._send_json({"job_id": jid, "status": "Running", "action": action})
                    return

                if action == "sync":
                    deploy_mode = (body.get("deploy_mode") or "parallel").strip().lower()
                    workers = "1" if deploy_mode == "sequential" else str(max(1, int(body.get("workers") or 4)))
                    cmd = [sys.executable, sync_script, "--env", env_name, "--workers", workers, "--master-conn", master_conn]
                    dbs = body.get("databases") or []
                    if dbs:
                        cmd.extend(["--projects", ",".join(str(x).strip() for x in dbs if str(x).strip())])
                    jid = _start_async_job(action, env_name, cmd=cmd)
                    self._send_json({"job_id": jid, "status": "Running", "action": action})
                    return

                if action == "pending-report":
                    cmd = [sys.executable, manager_script, "--action", "pending-report", "--env", env_name]
                    jid = _start_async_job(action, env_name, cmd=cmd)
                    self._send_json({"job_id": jid, "status": "Running", "action": action})
                    return

                if action == "delete-db":
                    target_db = (body.get("target_db") or "").strip()
                    confirm_db = (body.get("confirm_db") or "").strip()
                    if not target_db or confirm_db != target_db:
                        self._send_json({"error": "Confirmation failed: typed database name does not match target database."}, status=400)
                        return
                    jid = _start_async_job(
                        action,
                        env_name,
                        cleaner_kwargs={"target_db": target_db, "master_conn": master_conn},
                    )
                    self._send_json({"job_id": jid, "status": "Running", "action": action})
                    return

                if action == "code-review":
                    ps_args = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", code_review_script, "-Env", env_name]
                    if body.get("quick_only"):
                        ps_args.append("-QuickOnly")
                    if body.get("verbose"):
                        ps_args.append("-VerboseOutput")
                    for flag_key, sw in (
                        ("run_jira", "-RunJira"),
                        ("run_lint", "-RunLint"),
                        ("run_format", "-RunFormat"),
                        ("run_seed", "-RunSeedAudit"),
                        ("run_build", "-RunBuild"),
                        ("run_validate", "-RunValidate"),
                    ):
                        if body.get(flag_key):
                            ps_args.append(sw)
                    jid = _start_async_job(action, env_name, cmd=ps_args)
                    self._send_json({"job_id": jid, "status": "Running", "action": action})
                    return

                self._send_json({"error": f"Unsupported action: {action}"}, status=400)
            except Exception as exc:
                self._send_json({"error": str(exc)}, status=500)

    return MonitorHandler


def main():
    parser = argparse.ArgumentParser(description="App DB Cleaner Monitor UI")
    parser.add_argument("--port", type=int, default=8765, help="HTTP server port (default: 8765)")
    parser.add_argument("--report", default="db-cleaner-report.json", help="Default local JSON report path")
    parser.add_argument("--log", default="db-cleaner-audit.log", help="Default local audit log path")
    parser.add_argument("--no-browser", action="store_true", help="Do not auto-open the browser")
    args = parser.parse_args()

    url = f"http://127.0.0.1:{args.port}/"
    client_reconnected = threading.Event()
    server_token = str(uuid.uuid4())[:8]
    try:
        server = ThreadingHTTPServer(
            ("127.0.0.1", args.port),
            make_handler(args.report, args.log, server_token=server_token, on_client_ping=client_reconnected.set),
        )
    except OSError as exc:
        print(f"App PDB Manager Tool is already running (or port {args.port} is in use): {url}")
        print(f"Details: {exc}")
        return

    print(f"App PDB Manager Tool running at {url}")
    print(f"  Default JSON report : {os.path.abspath(args.report)}")
    print(f"  Default Audit log   : {os.path.abspath(args.log)}")
    print("Press Ctrl+C to stop.")

    if not args.no_browser:
        def _open_if_no_existing_tab():
            # Give any already-open browser tab 1.8s to detect the new server_token and auto-reload.
            if not client_reconnected.wait(timeout=1.8):
                webbrowser.open(url)
            else:
                print("Existing browser tab reconnected and reloaded (skipped opening a new tab).")
        threading.Thread(target=_open_if_no_existing_tab, daemon=True).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
        server.server_close()


if __name__ == "__main__":
    main()
