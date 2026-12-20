# SQL Project DB Manager

A Python CLI, modular core library (`sql_db`), and local Web UI for **SQL Server schema diffing**, **auto-migration generation**, **multi-tenant database synchronization**, **validation**, and **deployment auditing**.

---

## Table of Contents

- [Overview](#overview)
- [Repository Structure](#repository-structure)
- [Prerequisites](#prerequisites)
- [Quick Start](#quick-start)
- [CLI Reference (`cli/db_manager.py`)](#cli-reference-clidb_managerpy)
- [Core Package (`sql_db/`)](#core-package-sql_db)
- [Web UI & API Reference](#web-ui--api-reference)
- [Environment Variables & Config](#environment-variables--config)
- [Architecture](#architecture)
- [Testing](#testing)
- [CI/CD Example Workflow](#cicd-example-workflow)
- [Troubleshooting](#troubleshooting)

---

## Overview

When managing SQL Server databases across many tenant/project databases, manual schema scripts quickly drift and break. This toolkit automates the full lifecycle:

1. **Diff** the target schema model / snapshot against the current state (`sql_db/diff.py`).
2. **Generate** idempotent T-SQL migration scripts and full build scripts (`sql_db/generate.py`).
3. **Validate** syntax and migration rules prior to deployment.
4. **Sync & Deploy** across one tenant or all active tenants in parallel (`sql_db/deploy.py`), with reporting and audit history.
5. **Operate** via headless CLI (for CI/CD) or the browser-based Web UI (`web/pdb_manager_tool.py`).

---

## Repository Structure

```text
sql-project-db-manager/
├── README.md
├── config.example.json                        # Sample local configuration
├── .gitignore
├── cli/
│   ├── db_manager.py                          # Main headless CLI & UI launcher
│   ├── generate_migration.py                  # Convenience wrapper for migration generation
│   └── sync_project_dbs.py                    # Convenience wrapper for tenant sync
├── sql_db/
│   ├── __init__.py
│   ├── config.py                              # Paths, environments, promotion chain settings
│   ├── console.py                             # ANSI/color console helpers
│   ├── diff.py                                # Schema diff engine & syntax validation
│   ├── generate.py                            # T-SQL migration & snapshot generator
│   └── deploy.py                              # Multi-tenant deployment & reporting engine
├── web/
│   ├── pdb_manager_tool.py                    # Local HTTP server & job manager
│   ├── index.html                             # Single-page browser UI
│   └── README.md
├── tests/
│   ├── MIGRATION_TEST_SCENARIOS.md            # Documented test matrix
│   ├── test_migration_scenarios.py            # End-to-end migration generator tests
│   └── test_pdb_manager_tool.py               # Web manager API tests
└── examples/
    └── workflows/
        └── migration-generation.yml           # Example GitHub Actions generation workflow
```

---

## Prerequisites

- **Python 3.10+**
- **SQL Server (`sqlcmd` / ODBC Driver 17 or 18)** for live validation, sync, and deployment
- **pytest** *(optional)* for running the test suite

---

## Quick Start

```powershell
# Launch the local Web UI
python web/pdb_manager_tool.py

# Or via the unified CLI
python cli/db_manager.py --action ui

# Generate a migration script (headless)
python cli/db_manager.py --action generate

# Validate migrations without deploying
python cli/db_manager.py --action validate

# Run the migration scenario test suite
pytest tests/
```

---

## CLI Reference (`cli/db_manager.py`)

### Supported `--action` Values

| Action | Description |
| :--- | :--- |
| `generate` | Diff schema snapshot against target model and generate a new migration SQL script |
| `full-script` | Emit a complete consolidated database creation script |
| `sync` | Synchronize active tenant databases with pending migrations |
| `apply-all` | Apply pending migrations across all active tenants |
| `apply-tenant` | Apply pending migrations to a single tenant (`--tenant-name` / `--tenant-conn`) |
| `apply-release-scripts` | Execute release scripts in order against target databases |
| `get-tenants-json` | Output active tenants as JSON (supports `--only-pending`) for CI matrix jobs |
| `pending-report` | Generate a report of tenants with pending migrations |
| `send-report` | Email/dispatch deployment status report from `--status-dir` |
| `validate` | Validate migration scripts for SQL syntax and structural issues |
| `clean-migrations` | Clean up temporary/obsolete migration artifacts |
| `migrate-snapshot-format` | Upgrade legacy snapshot format to the current schema |
| `ui` | Start the local browser Web UI |

### Flags

| Flag | Default | Description |
| :--- | :--- | :--- |
| `--master-conn` | from env/config | Override Master DB connection string |
| `--tenant-name` | — | Target tenant name (with `--action apply-tenant`) |
| `--tenant-conn` | — | Target tenant connection string |
| `--skip-validate` | `false` | Skip SQL syntax pre-validation during `generate` |
| `--only-pending` | `false` | Return only active tenants with pending work in `get-tenants-json` |
| `--status-dir` | — | Directory containing downloaded tenant status artifacts |
| `--recipients` | — | Comma-separated email recipients for `--action send-report` |
| `--env` | `SQL_DB_ENV` | Target environment (e.g., `DIT`, `SIT`) |
| `--run-url` | `""` | CI workflow run URL recorded in reports/audit |
| `--trigger-actor` | `""` | Actor/user triggering the run |

---

## Core Package (`sql_db/`)

- **`config.py`** — Defines `REPO_ROOT`, `DB_PROJ_ROOT`, `SCHEMA_MODEL_DIR`, `MIGRATIONS_DIR`, `SNAPSHOT_FILE`, `RELEASE_SCRIPTS_DIR`, `MIGRATION_PROMOTION_CHAIN`, and `ENVIRONMENTS`.
- **`diff.py`** — Compares schema models/snapshots, detects table, column, index, constraint, and temporal table changes, and supports temp-file SQL validation.
- **`generate.py`** — Translates detected diffs into safe, repeatable T-SQL migration scripts (including temporal history handling and defensive object checks).
- **`deploy.py`** — Handles multi-tenant discovery, script execution, baseline skipping (`SQL_DB_SKIP_BASELINE`), error capture, and deployment reporting.
- **`console.py`** — Structured terminal logging with optional ANSI color output (`SQL_DB_COLOR=1`).

---

## Web UI & API Reference

Start the server with `python web/pdb_manager_tool.py`. Key HTTP endpoints:

| Endpoint | Purpose |
| :--- | :--- |
| `/api/ping` | Server liveness check |
| `/api/config` | Read/write local environment config |
| `/api/config/test` | Verify SQL Server connectivity |
| `/api/config/reset` | Reset local configuration |
| `/api/pdb-audit` | Query project database migration audit status |
| `/api/tools/projects` | List configured target projects |
| `/api/tools/run` | Trigger a CLI/migration action as a background job |
| `/api/tools/jobs` / `/api/tools/job` | Poll job history or live output |
| `/api/tools/cancel` | Cancel an active background job |

---

## Environment Variables & Config

| Variable | Default | Purpose |
| :--- | :--- | :--- |
| `SQL_DB_ENV` | `DIT` | Default environment (set `NONE` to prompt interactively) |
| `SQL_DB_COLOR` | unset | Set to `1` to force ANSI colors in console output |
| `SQL_DB_SKIP_BASELINE` | unset | Set to `1`/`true` to skip baseline step during deploy |
| `SQLCMDPASSWORD` | — | SQL Server password for SQL authentication |
| `PROJECTDB_SQL_PASSWORD` | — | Alternative SQL password variable for deployment |

Copy [config.example.json](config.example.json) for local configuration. Never commit credentials.

---

## Architecture

```mermaid
flowchart LR
    Model["Schema Model & Snapshot"] --> Diff["sql_db/diff.py"]
    Diff --> Gen["sql_db/generate.py"]
    Gen --> Script["Versioned Migration SQL"]
    Script --> Validate["Syntax Validation"]
    Validate --> Deploy["sql_db/deploy.py"]
    Master[("Master DB (Tenant Registry)")] --> Deploy
    Deploy --> T1[("Tenant DB 1")]
    Deploy --> T2[("Tenant DB 2")]
    Deploy --> TN[("Tenant DB N")]
```

---

## Testing

```powershell
# Run all tests
pytest tests/

# Run only migration scenario tests
pytest tests/test_migration_scenarios.py

# Run only Web UI API tests
pytest tests/test_pdb_manager_tool.py
```

See [tests/MIGRATION_TEST_SCENARIOS.md](tests/MIGRATION_TEST_SCENARIOS.md) for the full scenario matrix.

---

## CI/CD Example Workflow

See [examples/workflows/migration-generation.yml](examples/workflows/migration-generation.yml) for a GitHub Actions workflow template that auto-generates migrations on schema changes. Replace `<your-org>` and repo placeholders before enabling.

---

## Troubleshooting

- **Prompted unexpectedly for environment:** Set `SQL_DB_ENV=DIT` (or your env name) in the shell.
- **SQL auth failure in deploy:** Confirm `SQLCMDPASSWORD` or `PROJECTDB_SQL_PASSWORD` is exported.
- **Snapshot format mismatch:** Run `python cli/db_manager.py --action migrate-snapshot-format`.
- **More Web UI details:** See [web/README.md](web/README.md).
