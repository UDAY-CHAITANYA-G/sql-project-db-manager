# Project DB Migration — Test Scenario Catalogue

Every kind of Schema-Model change the generator is expected to handle, and every
deployment rule that decides what actually runs against a project database.

Each row maps 1:1 to a test in [test_migration_scenarios.py](test_migration_scenarios.py).
The suite needs no database and no network — the generator is driven with synthetic
old/new file contents and the generated SQL is asserted directly; deployment rules
run against a stubbed `sqlcmd`.

```powershell
cd <repo root>
python ProjectDBTools/ProjectDBManager/tests/test_migration_scenarios.py        # summary
python ProjectDBTools/ProjectDBManager/tests/test_migration_scenarios.py -v     # per test
python -m pytest ProjectDBTools/ProjectDBManager/tests/test_migration_scenarios.py
```

Exit code is non-zero if anything fails. **Nothing runs it automatically** - run it
after changing the generator, and before raising a PR that touches it. The non-zero
exit means it can be added to a workflow or a pre-commit hook whenever you want it
enforced.

**Status: 59 scenarios, 59 passing.**

---

## 1. Tables

| # | Scenario | Expected |
| :-- | :--- | :--- |
| 1.1 | A table file is added | Guarded `CREATE TABLE` / column adds — nothing fails on a re-run |
| 1.2 | A table file is deleted | `IF OBJECT_ID(...) IS NOT NULL DROP TABLE`, routed to the **Drops** unit |
| 1.3 | A table is renamed | **Known gap** — reads as drop + create, no `sp_rename`. Rename the file *and* the object in two steps, or write a release script |

## 2. Columns

| # | Scenario | Expected |
| :-- | :--- | :--- |
| 2.1 | Nullable column added | `IF NOT EXISTS ... ALTER TABLE ADD` |
| 2.2 | `NOT NULL` column with a default added | Default stays inline so existing rows are satisfied |
| 2.3 | Datatype widened | `ALTER COLUMN` |
| 2.4 | `NULL` → `NOT NULL` with a default | Backfill `UPDATE` emitted **before** `ALTER COLUMN`, or the alter fails |
| 2.5 | Default value changed | Existing default constraint dropped by lookup, then re-added |
| 2.6 | Column renamed, marker present | `sp_rename`, no `DROP COLUMN` |
| 2.7 | Column renamed, inferred (1 out / 1 in, identical definition) | `sp_rename` plus a warning telling you to add the marker |
| 2.8 | Two columns renamed at once | Needs `-- @rename-column` markers; both emitted, no drops |
| 2.9 | Column removed, **no** marker | **Skipped** with a warning naming the column — data is never destroyed by inference |
| 2.10 | Column removed, `-- @drop-column X` present | Default constraint dropped first, then `DROP COLUMN` |
| 2.11 | A rename plus an unrelated change in the same commit | Both emitted (regression: the rename used to suppress everything else) |
| 2.12 | Computed column added | `ADD [Col] AS (expr)` — computed columns used to be invisible to the differ |
| 2.13 | Computed column expression changed | Drop + re-add (a computed column cannot be `ALTER`ed; it holds no data) |
| 2.14 | `IDENTITY` specification changed | Not altered — SQL Server cannot `ALTER` it |
| 2.15 | `ROWVERSION` / `TIMESTAMP` column | Left alone |
| 2.16 | Temporal `ValidFrom` / `ValidTo` added | Skipped by column diffing; owned by the system-versioning path |

## 3. Keys, constraints and indexes

| # | Scenario | Expected |
| :-- | :--- | :--- |
| 3.1 | Primary key added to an existing table | `ADD CONSTRAINT ... PRIMARY KEY`, guarded. **Found by this suite** — previously only temporal tables got one |
| 3.2 | Foreign key added, inline in `CREATE TABLE` | Captured and routed to the **Deferred Constraints** unit |
| 3.3 | Foreign key added as `ALTER TABLE ... WITH CHECK ADD` | Same treatment |
| 3.4 | The same FK moved between those two forms | **No change** — both forms normalise to one canonical statement |
| 3.5 | Foreign key removed | `DROP CONSTRAINT`, routed to the **Drops** unit |
| 3.6 | `CHECK` constraint added | Captured and deferred |
| 3.7 | `UNIQUE` constraint added | Captured and deferred |
| 3.8 | Index added | `CREATE INDEX` guarded on `sys.indexes` |
| 3.9 | Index removed | `DROP INDEX` |
| 3.10 | Index redefined | Dropped, then recreated — in that order |
| 3.11 | Index removed while its column is altered | `DROP INDEX` comes before `ALTER COLUMN` |
| 3.12 | Index redefined while its column is altered | Drop, then `ALTER COLUMN`, then create |

## 4. Seed data

| # | Scenario | Expected |
| :-- | :--- | :--- |
| 4.1 | Row added | `INSERT` for that row only, not a reload of the file |
| 4.2 | Row changed | `UPDATE ... WHERE <key>` |
| 4.3 | Row removed | `DELETE ... WHERE <key>` |
| 4.4 | Any insert | Wrapped in `SET IDENTITY_INSERT ON` / `OFF`, in its own batch |
| 4.5 | Seed file untouched | Nothing generated |

## 5. Idempotency and safety

| # | Scenario | Expected |
| :-- | :--- | :--- |
| 5.1 | Every generated table statement | Starts with `IF` / `DECLARE` / `EXEC` — safe to run twice |
| 5.2 | Identical old and new content | Nothing generated at all |

## 6. File layout and per-unit tracking

| # | Scenario | Expected |
| :-- | :--- | :--- |
| 6.1 | A change set touching tables, seed data and objects | **One** migration file |
| 6.2 | Each unit inside it | Its own `BEGIN`/`COMMIT` pair with `SET XACT_ABORT ON` — not one transaction for the whole file |
| 6.3 | Each unit | A skip-if-done guard, a `Failed` claim before it runs, a `Success` record after it commits |
| 6.4 | File header | `Details`, `ChangedBy` and `ChangedOn` present and parseable by the deployer |
| 6.5 | Header unit list | Every unit listed, numbered from 01, in execution order |
| 6.6 | Unit announcements | `PRINT 'APPLY <unit>'` / `'SKIP <unit>'`, so the applier can name the unit that failed |

## 7. Deployment rules

| # | Scenario | Expected |
| :-- | :--- | :--- |
| 7.1 | Both file-name shapes | `V<ts>__name.sql` and `V<ts>_<NN>__name.sql` both yield the same timestamp |
| 7.2 | Hand-named script (`hotfix_manual.sql`) | No timestamp → never baselined away, always runs |
| 7.3 | Scripts older than the database's `create_date` | Recorded `Baseline`, **not executed** — they were in the script the DB was built from |
| 7.4 | `create_date` unreadable | Nothing is baselined; everything runs rather than being silently skipped |
| 7.5 | Promotion chain | DIT applies `{DIT}`, SIT `{DIT, SIT}`, PROD `{DIT, SIT, PROD}` |
| 7.6 | Migrations fail on a database | Release scripts are **not** attempted on it; other databases continue |
| 7.7 | Ledger writes | Quoted literals — a name or error containing `'` cannot inject SQL |
| 7.8 | `__MigrationHistory` / `__ReleaseScriptHistory` | Every provenance column has an `ALTER TABLE ADD` guard so old databases upgrade in place |
| 7.9 | A migration that failed, then succeeds | `ErrorMessage` is set back to `NULL` — no stale error beside a `Success` |

## 8. Release scripts

Hand-written scripts in `MyApp.Database/ReleaseScripts/`, applied after
every migration succeeds. See that folder's
[README](../../../MyApp.Database/ReleaseScripts/README.md).

| # | Scenario | Expected |
| :-- | :--- | :--- |
| 8.1 | `Release_1.0/01_`, `02_`, then `Release_1.1/01_` | Release order, then numeric prefix |
| 8.2 | `Release_1.2` vs `Release_1.10`, `02_` vs `10_` | **Natural** ordering — numbers compare as numbers, not as text |
| 8.3 | `_TEMPLATE.sql`, `_notes/` | Never executed — anything starting with `_` is skipped |
| 8.4 | `DIT/Release_1.0/...` | Runs in DIT only; scripts outside an environment folder run everywhere |
| 8.5 | Header block in a release script | `Details` / `ChangedBy` / `ChangedOn` read into the ledger, same as a migration |
| 8.6 | `__ReleaseScriptHistory` | Same provenance columns as `__MigrationHistory`, with the same upgrade guards |
| 8.7 | The shipped `_TEMPLATE.sql` | Never collected for any environment |
| 8.8 | `_Archive/Release_1.0/01_retired.sql` | Never run, and reported separately as archived — the supported way to retire a script |

---

## Not covered here

These need a live SQL Server and are handled by the `verify_migration` job in the
generation workflow, which builds scratch databases on LocalDB and compares them
against a DACPAC compiled from Schema-Model:

- the generated SQL actually executes
- the migration reproduces Schema-Model exactly (nothing missed)
- every migration is idempotent against a real database
- `Project_DB.sql` creates a database matching Schema-Model

## Known gaps, deliberately not asserted as working

Changes the generator does not model. The `verify_migration` job reports these as
drift rather than letting them pass silently:

- table rename (1.3)
- sequences, synonyms
- permissions and role membership
- extended properties
- partition schemes and filegroups
- table options such as `DATA_COMPRESSION`
- collation changes
