# App PDB Manager Tool (Web UI)

Unified web portal (`ProjectDBTools/web/pdb_manager_tool.py`) integrating **PDB Manager**, **Migration & Release Audit**, **Code Review Check**, and **Environment & Config**.

*(Note: **DB Cleaner** and **SQL Server Health** have moved to CORE Tools in `core-api/Tools/MasterDBManagerTool`.)*

---

## 1. Launch

```powershell
# Recommended shortcut from repo root:
python pdb.py

# Or directly:
python ProjectDBTools/web/pdb_manager_tool.py
```

Opens `http://127.0.0.1:8765/`. If you restart the server while a browser tab is already open, `/api/ping` notifies the existing tab and auto-reloads it instead of opening a duplicate tab.

CLI options:
- `--port 8765` — HTTP port (default `8765`)
- `--report path/to/db-cleaner-report.json` — default local JSON report path
- `--log path/to/db-cleaner-audit.log` — default local audit log path
- `--no-browser` — start server without auto-opening a browser tab

---

## 2. Web UI Sections

### Development
- **Generate New Migration**: Diffs `Schema-Model` against the environment snapshot, runs SQL syntax pre-validation, and creates `Migrations/<ENV>/V...__AutoMigration.sql`.
- **Full Script & DACPAC**: Rebuilds `Project_DB.sql` and compiles `Database.sqlproj` into `Project_Db.dacpac`.
- *(Target Environment is locked here and controlled centrally from **Environment & Config**.)*

### Deployment
- **Sync Project DBs**: Select **All** or **Specific** PDBs (table selector), **Parallel** (configurable workers) or **Sequential**, and **Read-Only** vs **Allow Master DB Status Update**. Uses `tcp:localhost`, `-l 30`, and auto-retry on `Timeout [258]`.
- **Pending Scripts Report**: Inspects pending migrations and release scripts across active PDBs.
- **Delete Project DB**: Permanently drops a selected PDB (`SINGLE_USER WITH ROLLBACK IMMEDIATE; DROP DATABASE`) and cleans its Master DB rows after exact DB-name confirmation.

### Maintenance & Monitoring
- **Migration & Release Audit**: Lists all Project DBs and inspects `__MigrationHistory`, `__ReleaseScriptHistory`, `ChangedBy`, and JSON `ErrorMessage`.

### Quality Gate & Configuration
- **Code Review Check**: Runs `ProjectDBTools/review/code-review-agent.ps1` (Full or Quick mode).
- **Environment & Config**: Configure Master DB via either a full `MASTER_CONN` string (SQL Login or Windows Integrated Security) or individual fields, test connectivity, and set default environment & workers (stored locally in `~/.app_db_monitor.json`).

### Live Multi-Job Tracking
- Top-right **Jobs** tray tracks all running and recent jobs across screens, streams unbuffered output (`PYTHONUNBUFFERED=1`), prevents duplicate runs of the same tool, and supports **Cancel Job**.
