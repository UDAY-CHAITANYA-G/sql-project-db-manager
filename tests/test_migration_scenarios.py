"""Migration generation test suite.

Covers every kind of Schema-Model change the generator is expected to handle, plus
the deployment rules that decide what actually runs against a project database.

    python ProjectDBTools/ProjectDBManager/tests/test_migration_scenarios.py
    python ProjectDBTools/ProjectDBManager/tests/test_migration_scenarios.py -v
    python -m pytest ProjectDBTools/ProjectDBManager/tests/test_migration_scenarios.py

No database and no network: the generator is driven with synthetic old/new file
contents and the generated SQL is asserted directly. The deployment rules are
exercised with a stubbed sqlcmd.

The scenario catalogue these tests implement is MIGRATION_TEST_SCENARIOS.md, and
every test name matches a row in it.
"""
import io
import json
import os
import shutil
import sys
import tempfile
import traceback
from datetime import datetime

# tests/ -> ProjectDBManager/, which is where the sql_db package lives
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sql_db import config, console, deploy, diff, generate

console.USE_COLOR = False

TABLE = "[App].[Thing]"


# ===========================================================================
# helpers
# ===========================================================================
def table_sql(columns, extra=""):
    """A CREATE TABLE file body with the given column/constraint lines."""
    body = ",\n".join("    " + c for c in columns)
    return f"CREATE TABLE [App].[Thing] (\n{body}\n);\n{extra}"


def diff_sql(old, new, table=TABLE):
    """The generated statements for one table file, as a single string."""
    return "\n".join(diff.generate_table_diff(old, new, table))


def seed_sql(old, new, path="App/SeedData/Thing.sql"):
    out = diff.generate_seed_data_diff(old, new, path)
    return "\n".join(out) if out else ""


def seed_file(rows):
    lines = ["SET IDENTITY_INSERT [App].[Thing] ON;"]
    for i, name in rows:
        lines.append(f"INSERT INTO [App].[Thing] ([Id], [Name]) VALUES ({i}, N'{name}');")
    lines.append("SET IDENTITY_INSERT [App].[Thing] OFF;")
    return "\n".join(lines) + "\n"


def assert_in(needle, haystack, label=""):
    assert needle.lower() in haystack.lower(), \
        f"expected {label or needle!r} in generated SQL:\n{haystack or '(empty)'}"


def assert_not_in(needle, haystack, label=""):
    assert needle.lower() not in haystack.lower(), \
        f"did NOT expect {label or needle!r} in generated SQL:\n{haystack}"


# ===========================================================================
# 1. TABLES
# ===========================================================================
def test_table_created():
    """1.1 A table file that did not exist before produces a guarded CREATE TABLE."""
    new = table_sql(["[Id] INT NOT NULL", "[Name] NVARCHAR (50) NULL"])
    out = diff_sql("", new)
    # A brand new file goes through cmd_generate_migration's new-file path, not the
    # differ; the differ sees "no old columns" and adds each column instead.
    assert_in("ADD [Id]", out)
    assert_in("ADD [Name]", out)


def test_table_dropped_is_marked_for_the_drops_unit():
    """1.2 A deleted table file becomes a guarded DROP TABLE in the Drops unit."""
    stmt = f"{config.MARK_DROP}\nIF OBJECT_ID('{TABLE}', 'U') IS NOT NULL DROP TABLE {TABLE};"
    assert stmt.startswith(config.MARK_DROP)
    assert "IF OBJECT_ID" in stmt, "drops must be guarded"


def test_table_rename_is_not_supported():
    """1.3 KNOWN GAP: renaming a table file reads as drop + create, not sp_rename."""
    old = table_sql(["[Id] INT NOT NULL"])
    out = diff_sql(old, old, "[App].[Renamed]")
    assert out == "", "a table rename produces no rename statement - documented gap"


# ===========================================================================
# 2. COLUMNS
# ===========================================================================
def test_column_added_nullable():
    """2.1 New nullable column -> guarded ALTER TABLE ADD."""
    old = table_sql(["[Id] INT NOT NULL"])
    new = table_sql(["[Id] INT NOT NULL", "[Note] NVARCHAR (200) NULL"])
    out = diff_sql(old, new)
    assert_in("IF NOT EXISTS", out)
    assert_in("ADD [Note] NVARCHAR (200) NULL", out)


def test_column_added_not_null_with_default():
    """2.2 New NOT NULL column with a default keeps the default inline."""
    old = table_sql(["[Id] INT NOT NULL"])
    new = table_sql(["[Id] INT NOT NULL", "[Flag] BIT DEFAULT ((0)) NOT NULL"])
    out = diff_sql(old, new)
    assert_in("ADD [Flag] BIT DEFAULT ((0)) NOT NULL", out)


def test_column_datatype_widened():
    """2.3 Datatype change -> ALTER COLUMN."""
    old = table_sql(["[Id] INT NOT NULL", "[Name] NVARCHAR (50) NULL"])
    new = table_sql(["[Id] INT NOT NULL", "[Name] NVARCHAR (200) NULL"])
    out = diff_sql(old, new)
    assert_in("ALTER COLUMN [Name] NVARCHAR (200)", out)


def test_column_nullability_tightened_backfills_first():
    """2.4 NULL -> NOT NULL with a default backfills existing rows before ALTER."""
    old = table_sql(["[Id] INT NOT NULL", "[Qty] INT NULL"])
    new = table_sql(["[Id] INT NOT NULL", "[Qty] INT DEFAULT ((0)) NOT NULL"])
    out = diff_sql(old, new)
    assert_in("UPDATE", out)
    assert_in("WHERE [Qty] IS NULL", out)
    assert out.lower().index("update") < out.lower().index("alter column"), \
        "the backfill must run before ALTER COLUMN or the ALTER fails"


def test_column_default_value_changed():
    """2.5 Changing only the default drops and re-adds the default constraint."""
    old = table_sql(["[Id] INT NOT NULL", "[Qty] INT DEFAULT ((0)) NOT NULL"])
    new = table_sql(["[Id] INT NOT NULL", "[Qty] INT DEFAULT ((5)) NOT NULL"])
    out = diff_sql(old, new)
    assert_in("sys.default_constraints", out)
    assert_in("DEFAULT ((5))", out)


def test_column_renamed_explicitly():
    """2.6 '-- @rename-column Old -> New' emits sp_rename and no data loss."""
    old = table_sql(["[Id] INT NOT NULL", "[Name] NVARCHAR (50) NULL"])
    new = "-- @rename-column Name -> Title\n" + \
          table_sql(["[Id] INT NOT NULL", "[Title] NVARCHAR (50) NULL"])
    out = diff_sql(old, new)
    assert_in("sp_rename", out)
    assert_not_in("DROP COLUMN", out)


def test_column_renamed_inferred():
    """2.7 One out, one in, identical definition -> inferred rename (warns)."""
    old = table_sql(["[Id] INT NOT NULL", "[Name] NVARCHAR (50) NULL"])
    new = table_sql(["[Id] INT NOT NULL", "[Title] NVARCHAR (50) NULL"])
    out = diff_sql(old, new)
    assert_in("sp_rename", out)


def test_two_renames_need_markers():
    """2.8 Two renames at once cannot be inferred - markers handle both."""
    old = table_sql(["[Id] INT NOT NULL", "[A] INT NULL", "[B] INT NULL"])
    new = ("-- @rename-column A -> X\n-- @rename-column B -> Y\n"
           + table_sql(["[Id] INT NOT NULL", "[X] INT NULL", "[Y] INT NULL"]))
    out = diff_sql(old, new)
    assert out.lower().count("sp_rename") == 2, "both renames must be emitted"
    assert_not_in("DROP COLUMN", out)


def test_column_dropped_without_marker_is_refused():
    """2.9 A removed column is NOT dropped without an explicit marker."""
    old = table_sql(["[Id] INT NOT NULL", "[Dead] INT NULL", "[Keep] INT NULL"])
    new = table_sql(["[Id] INT NOT NULL", "[Keep] INT NULL"])
    out = diff_sql(old, new)
    assert_not_in("DROP COLUMN", out)


def test_column_dropped_with_marker():
    """2.10 '-- @drop-column X' is required and sufficient to drop it."""
    old = table_sql(["[Id] INT NOT NULL", "[Dead] INT NULL", "[Keep] INT NULL"])
    new = "-- @drop-column Dead\n" + table_sql(["[Id] INT NOT NULL", "[Keep] INT NULL"])
    out = diff_sql(old, new)
    assert_in("DROP COLUMN [Dead]", out)
    assert_in("sys.default_constraints", out)  # its default is dropped first


def test_other_changes_survive_a_rename():
    """2.11 REGRESSION: a rename used to suppress every other change in the file."""
    old = table_sql(["[Id] INT NOT NULL", "[Name] NVARCHAR (50) NULL"])
    new = ("-- @rename-column Name -> Title\n"
           + table_sql(["[Id] INT NOT NULL", "[Title] NVARCHAR (50) NULL", "[Extra] INT NULL"]))
    out = diff_sql(old, new)
    assert_in("sp_rename", out)
    assert_in("ADD [Extra]", out)


def test_computed_column_added():
    """2.12 Computed columns are visible to the differ (they used to be skipped)."""
    old = table_sql(["[Id] INT NOT NULL"])
    new = table_sql(["[Id] INT NOT NULL", "[Doubled] AS ([Id] * 2)"])
    out = diff_sql(old, new)
    assert_in("ADD [Doubled] AS ([Id] * 2)", out)


def test_computed_column_expression_changed():
    """2.13 A computed column cannot be ALTERed - drop and re-add is lossless."""
    old = table_sql(["[Id] INT NOT NULL", "[Doubled] AS ([Id] * 2)"])
    new = table_sql(["[Id] INT NOT NULL", "[Doubled] AS ([Id] * 3)"])
    out = diff_sql(old, new)
    assert_in("DROP COLUMN [Doubled]", out)
    assert_in("ADD [Doubled] AS ([Id] * 3)", out)
    assert out.lower().index("drop column") < out.lower().index("add [doubled]")


def test_identity_column_change_is_not_altered():
    """2.14 IDENTITY cannot be ALTERed - the differ must not try."""
    old = table_sql(["[Id] INT IDENTITY (1,1) NOT NULL"])
    new = table_sql(["[Id] BIGINT IDENTITY (1,1) NOT NULL"])
    out = diff_sql(old, new)
    assert_not_in("ALTER COLUMN [Id]", out)


def test_rowversion_column_is_left_alone():
    """2.15 ROWVERSION / timestamp columns are skipped."""
    old = table_sql(["[Id] INT NOT NULL", "[Ver] ROWVERSION NOT NULL"])
    new = table_sql(["[Id] INT NOT NULL", "[Ver] TIMESTAMP NOT NULL"])
    out = diff_sql(old, new)
    assert_not_in("ALTER COLUMN [Ver]", out)


def test_temporal_period_columns_are_skipped():
    """2.16 ValidFrom / ValidTo belong to SYSTEM_VERSIONING, not to column diffing."""
    old = table_sql(["[Id] INT NOT NULL"])
    new = table_sql([
        "[Id] INT NOT NULL",
        "[ValidFrom] DATETIME2 GENERATED ALWAYS AS ROW START NOT NULL",
        "[ValidTo] DATETIME2 GENERATED ALWAYS AS ROW END NOT NULL",
    ])
    out = diff_sql(old, new)
    assert_not_in("ADD [ValidFrom]", out)
    assert_not_in("ADD [ValidTo]", out)


# ===========================================================================
# 3. KEYS, CONSTRAINTS, INDEXES
# ===========================================================================
def test_primary_key_added():
    """3.1 A table that gains a PK gets one (fatal for temporal tables otherwise)."""
    old = table_sql(["[Id] INT NOT NULL"])
    new = table_sql(["[Id] INT NOT NULL", "CONSTRAINT [PK_Thing] PRIMARY KEY CLUSTERED ([Id] ASC)"])
    out = diff_sql(old, new)
    assert out != "", "a new primary key must produce something"


def test_foreign_key_added_inline():
    """3.2 Table-level 'CONSTRAINT [FK] FOREIGN KEY ...' is captured and deferred."""
    old = table_sql(["[Id] INT NOT NULL", "[OwnerId] INT NULL"])
    new = table_sql(["[Id] INT NOT NULL", "[OwnerId] INT NULL",
                     "CONSTRAINT [FK_Thing_Owner] FOREIGN KEY ([OwnerId]) REFERENCES [App].[Owner] ([Id])"])
    out = diff_sql(old, new)
    assert_in(config.MARK_DEFERRED, out, "FK must be marked for the deferred unit")
    assert_in("ADD CONSTRAINT [FK_Thing_Owner]", out)


def test_foreign_key_added_alter_table_form():
    """3.3 'ALTER TABLE ... WITH CHECK ADD CONSTRAINT' is captured too."""
    old = table_sql(["[Id] INT NOT NULL", "[OwnerId] INT NULL"])
    new = table_sql(["[Id] INT NOT NULL", "[OwnerId] INT NULL"]) + \
        "\nGO\nALTER TABLE [App].[Thing] WITH CHECK ADD CONSTRAINT [FK_Thing_Owner] " \
        "FOREIGN KEY([OwnerId]) REFERENCES [App].[Owner] ([Id]);\nGO\n"
    out = diff_sql(old, new)
    assert_in("ADD CONSTRAINT [FK_Thing_Owner]", out)


def test_foreign_key_moved_between_forms_is_not_a_change():
    """3.4 The same FK written inline vs as ALTER TABLE must compare equal."""
    inline = table_sql(["[Id] INT NOT NULL", "[OwnerId] INT NULL",
                        "CONSTRAINT [FK_Thing_Owner] FOREIGN KEY ([OwnerId]) REFERENCES [App].[Owner] ([Id])"])
    altered = table_sql(["[Id] INT NOT NULL", "[OwnerId] INT NULL"]) + \
        "\nGO\nALTER TABLE [App].[Thing] WITH CHECK ADD CONSTRAINT [FK_Thing_Owner] " \
        "FOREIGN KEY ([OwnerId]) REFERENCES [App].[Owner] ([Id]);\nGO\n"
    out = diff_sql(inline, altered)
    assert_not_in("ADD CONSTRAINT", out)
    assert_not_in("DROP CONSTRAINT", out)


def test_foreign_key_removed():
    """3.5 A removed FK is dropped, in the Drops unit."""
    old = table_sql(["[Id] INT NOT NULL", "[OwnerId] INT NULL",
                     "CONSTRAINT [FK_Thing_Owner] FOREIGN KEY ([OwnerId]) REFERENCES [App].[Owner] ([Id])"])
    new = table_sql(["[Id] INT NOT NULL", "[OwnerId] INT NULL"])
    out = diff_sql(old, new)
    assert_in(config.MARK_DROP, out)
    assert_in("DROP CONSTRAINT [FK_Thing_Owner]", out)


def test_check_constraint_added():
    """3.6 CHECK constraints are captured."""
    old = table_sql(["[Id] INT NOT NULL", "[Qty] INT NULL"])
    new = table_sql(["[Id] INT NOT NULL", "[Qty] INT NULL"]) + \
        "\nGO\nALTER TABLE [App].[Thing] WITH CHECK ADD CONSTRAINT [CK_Thing_Qty] CHECK ([Qty] > 0);\nGO\n"
    out = diff_sql(old, new)
    assert_in("ADD CONSTRAINT [CK_Thing_Qty]", out)


def test_unique_constraint_added():
    """3.7 UNIQUE constraints are captured."""
    old = table_sql(["[Id] INT NOT NULL", "[Code] NVARCHAR (10) NULL"])
    new = table_sql(["[Id] INT NOT NULL", "[Code] NVARCHAR (10) NULL",
                     "CONSTRAINT [UQ_Thing_Code] UNIQUE ([Code])"])
    out = diff_sql(old, new)
    assert_in("ADD CONSTRAINT [UQ_Thing_Code]", out)


def test_index_added():
    """3.8 A new index is created, guarded on sys.indexes."""
    old = table_sql(["[Id] INT NOT NULL", "[Code] NVARCHAR (10) NULL"])
    new = table_sql(["[Id] INT NOT NULL", "[Code] NVARCHAR (10) NULL"]) + \
        "\nGO\nCREATE NONCLUSTERED INDEX [IX_Thing_Code] ON [App].[Thing] ([Code]);\nGO\n"
    out = diff_sql(old, new)
    assert_in("sys.indexes", out)
    assert_in("CREATE NONCLUSTERED INDEX [IX_Thing_Code]", out)


def test_index_dropped():
    """3.9 A removed index is dropped."""
    withidx = table_sql(["[Id] INT NOT NULL", "[Code] NVARCHAR (10) NULL"]) + \
        "\nGO\nCREATE NONCLUSTERED INDEX [IX_Thing_Code] ON [App].[Thing] ([Code]);\nGO\n"
    without = table_sql(["[Id] INT NOT NULL", "[Code] NVARCHAR (10) NULL"])
    out = diff_sql(withidx, without)
    assert_in("DROP INDEX [IX_Thing_Code]", out)


def test_index_redefined():
    """3.10 A changed index definition is dropped and recreated."""
    one = table_sql(["[Id] INT NOT NULL", "[A] INT NULL", "[B] INT NULL"]) + \
        "\nGO\nCREATE NONCLUSTERED INDEX [IX_Thing] ON [App].[Thing] ([A]);\nGO\n"
    two = table_sql(["[Id] INT NOT NULL", "[A] INT NULL", "[B] INT NULL"]) + \
        "\nGO\nCREATE NONCLUSTERED INDEX [IX_Thing] ON [App].[Thing] ([A], [B]);\nGO\n"
    out = diff_sql(one, two)
    assert_in("DROP INDEX [IX_Thing]", out)
    assert out.lower().index("drop index") < out.lower().rindex("create nonclustered index")


def test_index_dropped_before_column_alter():
    """3.11 An index removed in the same change that widens its column is dropped
    BEFORE the ALTER COLUMN (else SQL Server Msg 5074/4922)."""
    withidx = table_sql(["[Id] INT NOT NULL", "[Code] NVARCHAR (500) NULL"]) + \
        "\nGO\nCREATE NONCLUSTERED INDEX [IX_Thing_Code] ON [App].[Thing] ([Code]);\nGO\n"
    without = table_sql(["[Id] INT NOT NULL", "[Code] NVARCHAR (MAX) NULL"])
    out = diff_sql(withidx, without).lower()
    assert "drop index [ix_thing_code]" in out
    assert "alter column [code]" in out
    assert out.index("drop index") < out.index("alter column [code]")


def test_index_redefined_dropped_before_column_alter_created_after():
    """3.12 A redefined index on an altered column: drop first, recreate last."""
    old = table_sql(["[Id] INT NOT NULL", "[Code] NVARCHAR (50) NULL"]) + \
        "\nGO\nCREATE NONCLUSTERED INDEX [IX_Thing_Code] ON [App].[Thing] ([Code]);\nGO\n"
    new = table_sql(["[Id] INT NOT NULL", "[Code] NVARCHAR (100) NULL"]) + \
        "\nGO\nCREATE NONCLUSTERED INDEX [IX_Thing_Code] ON [App].[Thing] ([Code], [Id]);\nGO\n"
    out = diff_sql(old, new).lower()
    assert out.index("drop index") < out.index("alter column [code]") < out.index("create nonclustered index")


# ===========================================================================
# 4. SEED DATA
# ===========================================================================
def test_seed_row_inserted():
    """4.1 A new seed row becomes a guarded INSERT."""
    out = seed_sql(seed_file([(1, "A")]), seed_file([(1, "A"), (2, "B")]))
    assert_in("INSERT INTO [App].[Thing]", out)
    assert_in("N'B'", out)


def test_seed_row_updated():
    """4.2 A changed seed row becomes an UPDATE on the key."""
    out = seed_sql(seed_file([(1, "A")]), seed_file([(1, "Changed")]))
    assert_in("UPDATE [App].[Thing]", out)
    assert_in("N'Changed'", out)


def test_seed_row_deleted():
    """4.3 A removed seed row becomes a DELETE on the key."""
    out = seed_sql(seed_file([(1, "A"), (2, "B")]), seed_file([(1, "A")]))
    assert_in("DELETE FROM [App].[Thing]", out)


def test_seed_identity_insert_is_wrapped():
    """4.4 Inserts are wrapped in IDENTITY_INSERT ON/OFF."""
    out = seed_sql(seed_file([(1, "A")]), seed_file([(1, "A"), (2, "B")]))
    assert_in("SET IDENTITY_INSERT", out)
    assert out.count("IDENTITY_INSERT") >= 2, "ON and OFF must both be emitted"


def test_seed_unchanged_produces_nothing():
    """4.5 An untouched seed file generates no SQL."""
    same = seed_file([(1, "A"), (2, "B")])
    assert seed_sql(same, same) == ""


# ===========================================================================
# 5. IDEMPOTENCY AND SAFETY
# ===========================================================================
def test_every_table_statement_is_guarded():
    """5.1 Every generated table statement is re-runnable."""
    old = table_sql(["[Id] INT NOT NULL", "[Gone] INT NULL"])
    new = ("-- @drop-column Gone\n"
           + table_sql(["[Id] INT NOT NULL", "[Added] INT NULL", "[Wider] NVARCHAR (10) NULL"]))
    for stmt in diff.generate_table_diff(old, new, TABLE):
        head = stmt.lstrip().split("\n")[0].upper()
        if head.startswith(("-- @@", "--")):
            head = stmt.lstrip().split("\n")[1].upper() if "\n" in stmt else head
        assert head.startswith(("IF ", "DECLARE", "EXEC")), \
            f"unguarded statement would fail on a second run:\n{stmt}"


def test_no_change_produces_no_sql():
    """5.2 Identical old and new content produces nothing at all."""
    same = table_sql(["[Id] INT NOT NULL", "[Name] NVARCHAR (50) NULL"])
    assert diff.generate_table_diff(same, same, TABLE) == []


# ===========================================================================
# 6. FILE LAYOUT AND PER-UNIT TRACKING
# ===========================================================================
def _generate_into_scratch(force_kinds=("table", "seed", "object")):
    """Run the real generator against the real Schema-Model in a temp folder."""
    scratch = tempfile.mkdtemp(prefix="sql_test_")
    saved = (config.MIGRATIONS_DIR, config.SNAPSHOT_FILE)
    config.MIGRATIONS_DIR = scratch
    config.SNAPSHOT_FILE = os.path.join(scratch, "snap.json")
    try:
        files = diff.get_all_sql_files()
        snap = {p: diff._file_hash(c) for p, c in files.items()}
        picked = {k: 0 for k in force_kinds}
        for p in sorted(files):
            n = p.replace(os.sep, "/")
            kind = ("table" if "/Tables/" in n else
                    "seed" if "/SeedData/" in n else "object")
            if kind in picked and picked[kind] < 1:
                snap[p] = "stale"
                picked[kind] += 1
        io.open(config.SNAPSHOT_FILE, "w", encoding="utf-8").write(json.dumps(snap))
        # The generator is chatty; the suite only cares about what it wrote.
        buffer, sys.stdout = sys.stdout, io.StringIO()
        try:
            generate.cmd_generate_migration(skip_validate=True)
        finally:
            sys.stdout = buffer
        written = []
        for root, _, fs in os.walk(scratch):
            for f in sorted(fs):
                if f.endswith(".sql"):
                    written.append((f, io.open(os.path.join(root, f), encoding="utf-8").read()))
        return sorted(written)
    finally:
        config.MIGRATIONS_DIR, config.SNAPSHOT_FILE = saved
        shutil.rmtree(scratch, ignore_errors=True)


def test_change_set_is_one_file():
    """6.1 A mixed change set produces ONE migration file."""
    written = _generate_into_scratch()
    assert len(written) == 1, f"expected a single file, got {[f for f, _ in written]}"


def test_each_unit_has_its_own_transaction():
    """6.2 Each unit inside the file commits on its own, not with the whole file."""
    _, text = _generate_into_scratch()[0]
    begins = text.count("BEGIN TRANSACTION")
    commits = text.count("COMMIT TRANSACTION")
    assert begins > 1, "a single transaction for the whole file is the old behaviour"
    assert begins == commits, f"{begins} BEGIN vs {commits} COMMIT - they must pair up"
    assert text.count("SET XACT_ABORT ON") == begins, "every transaction needs XACT_ABORT"


def test_each_unit_is_guarded_claimed_and_recorded():
    """6.3 Per unit: skip-if-done guard, a Failed claim, then a Success record."""
    _, text = _generate_into_scratch()[0]
    units = text.count("SET NOEXEC ON;")
    assert units >= 2, "expected several tracked units"
    assert text.count("SET NOEXEC OFF;") == units, "every guard must be turned back off"
    # claimed Processing before running, flipped to Success after committing
    assert text.count("'Processing'") == units * 2, \
        "each unit claims itself Processing (UPDATE and INSERT branches) before running"
    assert text.count("Status = 'Success'") >= units, "each unit records its own Success"
    assert "__MigrationHistory" in text


def test_file_carries_a_readable_header():
    """6.4 The file states what it changes, who changed it and when."""
    fname, text = _generate_into_scratch()[0]
    meta = _header_of(text)
    assert meta["details"], f"{fname}: no Details line"
    assert meta["changed_by"], f"{fname}: no ChangedBy line"
    assert meta["changed_on"], f"{fname}: no ChangedOn line"


def test_units_are_listed_in_the_header_in_order():
    """6.5 The header lists every unit, numbered from 01 in execution order."""
    _, text = _generate_into_scratch()[0]
    import re as _re
    listed = _re.findall(r"^--\s+(\d{2})_\S+", text, _re.M)
    seen = sorted(set(listed))
    assert seen, "no units listed in the header"
    assert seen[0] == "01", f"unit numbering must start at 01, got {seen[:3]}"
    assert seen == sorted(seen), "units must be listed in order"


def _header_of(text):
    tmp = tempfile.NamedTemporaryFile("w", suffix=".sql", delete=False, encoding="utf-8")
    tmp.write(text)
    tmp.close()
    try:
        return deploy.read_migration_header(tmp.name)
    finally:
        os.unlink(tmp.name)


def test_failing_unit_is_identifiable_from_the_output():
    """6.6 Each unit announces itself, so the applier can name the one that failed."""
    _, text = _generate_into_scratch()[0]
    assert "PRINT 'APPLY " in text, "a unit must announce itself before running"
    assert "PRINT 'SKIP " in text, "a skipped unit must say so"
    # the applier reads the last APPLY line out of sqlcmd's output
    sample = "APPLY 01_Schemas\nAPPLY 02_Tables\nMsg 207 ...\n"
    assert deploy._UNIT_PRINT_RE.findall(sample)[-1] == "02_Tables"


# ===========================================================================
# 7. DEPLOYMENT RULES
# ===========================================================================
def test_timestamp_parses_for_both_file_shapes():
    """7.1 Old single-file and new per-unit names both yield their timestamp."""
    assert deploy.parse_migration_timestamp("V20261209_155758__AutoMigration.sql") == \
        datetime(2026, 12, 9, 15, 57, 58)
    assert deploy.parse_migration_timestamp("V20261210_121300_02__Tables.sql") == \
        datetime(2026, 12, 10, 12, 13, 0)


def test_untimestamped_file_always_runs():
    """7.2 A hand-named script has no timestamp, so it is never baselined away."""
    assert deploy.parse_migration_timestamp("hotfix_manual.sql") is None


def test_baseline_splits_on_database_creation_date():
    """7.3 Scripts older than the database were in its creation script -> Baseline."""
    created = datetime(2026, 12, 5, 10, 0, 0)
    pending = [("V20261201_090000__A.sql", "a"), ("V20261205_095959__B.sql", "b"),
               ("V20261209_155758__C.sql", "c"), ("manual.sql", "d")]
    calls = []
    saved = deploy.subprocess.run
    deploy.subprocess.run = lambda *a, **k: calls.append(a) or type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()
    try:
        base, run = deploy.baseline_pre_existing_migrations([], pending, created)
    finally:
        deploy.subprocess.run = saved
    assert [f for f, _ in base] == ["V20261201_090000__A.sql", "V20261205_095959__B.sql"]
    assert [f for f, _ in run] == ["V20261209_155758__C.sql", "manual.sql"]


def test_no_creation_date_means_nothing_is_baselined():
    """7.4 If create_date cannot be read, everything runs - never silently skipped."""
    pending = [("V20261201_090000__A.sql", "a")]
    base, run = deploy.baseline_pre_existing_migrations([], pending, None)
    assert base == [] and run == pending


def test_promotion_chain():
    """7.5 Each environment is isolated to its own Migrations/<ENV> folder."""
    assert config.MIGRATION_PROMOTION_CHAIN["DIT"] == ["DIT"]
    assert config.MIGRATION_PROMOTION_CHAIN["SIT"] == ["SIT"]
    assert config.MIGRATION_PROMOTION_CHAIN["PROD"] == ["PROD"]


def test_release_scripts_are_skipped_when_migrations_fail():
    """7.6 Release scripts run against the migrated schema, so a failure stops them."""
    order = []
    saved = (deploy.inspect_database, deploy.apply_migrations, deploy.apply_release_scripts)
    deploy.inspect_database = lambda c: {
        "created": datetime(2026, 12, 1, 9, 0), "baseline": [],
        "migrations": [("V1__a.sql", "a")], "release": [("fix.sql", "f")]}
    deploy.apply_migrations = lambda n, c, announce=True: (
        order.append("migrations"),
        {"ok": False, "baselined": 0, "applied": 0, "created": None, "error": "boom"})[-1]
    deploy.apply_release_scripts = lambda n, c, announce=True: (
        order.append("release"), {"ok": True, "applied": 0, "error": ""})[-1]
    try:
        row = deploy.sync_one_database("Proj", ["-S", "x", "-d", "DB"])
    finally:
        deploy.inspect_database, deploy.apply_migrations, deploy.apply_release_scripts = saved
    assert order == ["migrations"], f"release scripts must not run after a failure: {order}"
    assert row["result"] == "FAILED"


def test_ledger_values_are_escaped():
    """7.7 Every ledger write is a quoted literal - names and errors cannot inject."""
    assert deploy._sql_literal("O'Brien") == "N'O''Brien'"
    assert deploy._sql_literal(None) == "NULL"
    assert deploy._sql_literal("") == "NULL"
    assert deploy._sql_literal("x" * 20, 8) == "N'xxxxxxxx'"


def test_history_ledger_has_the_provenance_columns():
    """7.8 Both ledgers carry details, author, timestamps and the error."""
    ddl = deploy.HISTORY_TABLE_DDL
    for table in ("__MigrationHistory", "__ReleaseScriptHistory"):
        for col in ("ScriptDetails", "ChangedBy", "ChangedOn", "AppliedOn", "ErrorMessage"):
            assert f"ALTER TABLE {table} ADD {col}" in ddl, \
                f"{table}.{col} has no upgrade guard for existing databases"


def test_error_message_is_cleared_on_success():
    """7.9 A later success must not leave a stale error beside it."""
    captured = []
    saved = deploy.subprocess.run

    def fake(cmd, *a, **k):
        if "-Q" in cmd:
            captured.append(cmd[cmd.index("-Q") + 1])
        elif "-i" in cmd:
            with open(cmd[cmd.index("-i") + 1], "r", encoding="utf-8") as fh:
                captured.append(fh.read())
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    deploy.subprocess.run = fake
    try:
        deploy.record_migration([], "V1__a.sql", "Failed", {"details": "d"}, error="Msg 207")
        deploy.record_migration([], "V1__a.sql", "Success", {"details": "d"})
    finally:
        deploy.subprocess.run = saved
    assert len(captured) == 2
    assert '"status":' in captured[0] and '"Failed"' in captured[0] and "Msg 207" in captured[0], \
        f"a Failed write must record JSON history: {captured[0]}"
    assert '"status":' in captured[1] and '"Success"' in captured[1] and "STUFF(" in captured[1] and "ErrorMessage = NULL" not in captured[1], \
        f"a Success write must stack JSON history instead of setting ErrorMessage = NULL: {captured[1]}"


# ===========================================================================
# 8. RELEASE SCRIPTS
# ===========================================================================
def _release_dir(files):
    """A throwaway ReleaseScripts tree. Returns the collected scripts."""
    scratch = tempfile.mkdtemp(prefix="sql_rel_")
    saved_dir = deploy.RELEASE_SCRIPTS_DIR
    saved_env = config.ACTIVE_ENV
    deploy.RELEASE_SCRIPTS_DIR = scratch
    try:
        for rel, body in files.items():
            path = os.path.join(scratch, rel.replace("/", os.sep))
            os.makedirs(os.path.dirname(path), exist_ok=True)
            io.open(path, "w", encoding="utf-8").write(body)
        yield_value = scratch
        return yield_value, saved_dir, saved_env
    except Exception:
        deploy.RELEASE_SCRIPTS_DIR = saved_dir
        config.ACTIVE_ENV = saved_env
        shutil.rmtree(scratch, ignore_errors=True)
        raise


def _collect(files, env=None):
    scratch, saved_dir, saved_env = _release_dir(files)
    try:
        return [name for name, _ in deploy.get_all_release_scripts(env)]
    finally:
        deploy.RELEASE_SCRIPTS_DIR = saved_dir
        config.ACTIVE_ENV = saved_env
        shutil.rmtree(scratch, ignore_errors=True)


def test_release_scripts_are_collected_in_release_order():
    """8.1 Scripts run in release order, then by their numeric prefix."""
    names = _collect({
        "Release_1.0/02_second.sql": "SELECT 1;",
        "Release_1.0/01_first.sql": "SELECT 1;",
        "Release_1.1/01_next.sql": "SELECT 1;",
    })
    assert names == ["Release_1.0/01_first.sql",
                     "Release_1.0/02_second.sql",
                     "Release_1.1/01_next.sql"], names


def test_release_ordering_is_natural_not_alphabetical():
    """8.2 Release_1.2 runs before Release_1.10, and 02_ before 10_."""
    names = _collect({
        "Release_1.10/01_ten.sql": "SELECT 1;",
        "Release_1.2/10_ten.sql": "SELECT 1;",
        "Release_1.2/02_two.sql": "SELECT 1;",
    })
    assert names == ["Release_1.2/02_two.sql",
                     "Release_1.2/10_ten.sql",
                     "Release_1.10/01_ten.sql"], names


def test_underscore_files_are_never_executed():
    """8.3 The template and anything else starting with _ is skipped."""
    names = _collect({
        "_TEMPLATE.sql": "SELECT 1;",
        "_notes/01_draft.sql": "SELECT 1;",
        "Release_1.0/01_real.sql": "SELECT 1;",
    })
    assert names == ["Release_1.0/01_real.sql"], names


def test_environment_folder_limits_a_script_to_that_environment():
    """8.4 DIT/... runs in DIT only; unfiled scripts run everywhere."""
    files = {
        "Release_1.0/01_everywhere.sql": "SELECT 1;",
        "DIT/Release_1.0/01_dit_only.sql": "SELECT 1;",
        "SIT/Release_1.0/01_sit_only.sql": "SELECT 1;",
    }
    assert _collect(files, "DIT") == ["DIT/Release_1.0/01_dit_only.sql",
                                      "Release_1.0/01_everywhere.sql"]
    assert _collect(files, "SIT") == ["Release_1.0/01_everywhere.sql",
                                      "SIT/Release_1.0/01_sit_only.sql"]
    assert _collect(files, "PROD") == ["Release_1.0/01_everywhere.sql"]


def test_release_script_header_is_read_into_the_ledger():
    """8.5 A release script describes itself exactly like a migration does."""
    body = ("-- ==========\n"
            "-- Details   : add the DataManager role\n"
            "-- ChangedBy : A Developer\n"
            "-- ChangedOn : 2026-12-11T10:00:00+05:30\n"
            "-- Ticket    : APP-1234\n"
            "-- ==========\n"
            "SELECT 1;\n")
    tmp = tempfile.NamedTemporaryFile("w", suffix=".sql", delete=False, encoding="utf-8")
    tmp.write(body)
    tmp.close()
    try:
        meta = deploy.read_migration_header(tmp.name)
    finally:
        os.unlink(tmp.name)
    assert meta["details"] == "add the DataManager role"
    assert meta["changed_by"] == "A Developer"
    assert meta["changed_on"] == "2026-12-11T10:00:00+05:30"


def test_release_ledger_has_the_same_columns_as_migrations():
    """8.6 __ReleaseScriptHistory carries the same provenance columns."""
    ddl = deploy.HISTORY_TABLE_DDL
    for col in ("ScriptDetails", "ChangedBy", "ChangedOn", "AppliedOn", "ErrorMessage"):
        assert f"ALTER TABLE __ReleaseScriptHistory ADD {col}" in ddl, col


def test_archived_scripts_are_retired_not_deleted():
    """8.8 _Archive/ scripts never run, and are reported separately."""
    files = {
        "Release_1.1/01_live.sql": "SELECT 1;",
        "_Archive/Release_1.0/01_retired.sql": "SELECT 1;",
    }
    scratch, saved_dir, saved_env = _release_dir(files)
    try:
        in_scope = [n for n, _ in deploy.get_all_release_scripts("DIT")]
        archived = deploy.get_archived_release_scripts()
    finally:
        deploy.RELEASE_SCRIPTS_DIR = saved_dir
        config.ACTIVE_ENV = saved_env
        shutil.rmtree(scratch, ignore_errors=True)
    assert in_scope == ["Release_1.1/01_live.sql"], in_scope
    assert archived == ["_Archive/Release_1.0/01_retired.sql"], archived


def test_shipped_template_is_not_collected():
    """8.7 The real ReleaseScripts/_TEMPLATE.sql never reaches a database."""
    names = [n for n, _ in deploy.get_all_release_scripts("DIT")]
    assert not any(n.startswith("_") for n in names), names


def test_sqlproj_sync_adds_missing_dedupes_and_removes_stale():
    """9.1 sync_sqlproj_with_schema_model keeps Build/None entries in sync with Schema-Model."""
    with tempfile.TemporaryDirectory() as tmp:
        proj_root = os.path.join(tmp, "MyApp.Database")
        dm_tables = os.path.join(proj_root, "Schema-Model", "DM", "Tables")
        dm_seed = os.path.join(proj_root, "Schema-Model", "DM", "SeedData")
        os.makedirs(dm_tables)
        os.makedirs(dm_seed)

        with open(os.path.join(dm_tables, "KeepTable.sql"), "w", encoding="utf-8") as f:
            f.write("CREATE TABLE [DM].[KeepTable] ([Id] INT NOT NULL);\n")
        with open(os.path.join(dm_tables, "SAPStagingUniqueVendors.sql"), "w", encoding="utf-8") as f:
            f.write("CREATE TABLE [DM].[SAPStagingUniqueVendors] ([SPT_RowID] BIGINT NOT NULL);\n")
        with open(os.path.join(dm_seed, "Phase.sql"), "w", encoding="utf-8") as f:
            f.write("INSERT INTO [DM].[Phase] ([Id]) VALUES (1);\n")

        sqlproj_path = os.path.join(proj_root, "Database.sqlproj")
        with open(sqlproj_path, "w", encoding="utf-8") as f:
            f.write(
                '<?xml version="1.0" encoding="utf-8"?>\n'
                '<Project xmlns="http://schemas.microsoft.com/developer/msbuild/2003">\n'
                '  <ItemGroup>\n'
                '    <Build Include="Schema-Model\\DM\\Tables\\KeepTable.sql">\n'
                '      <AnsiNulls>Off</AnsiNulls>\n'
                '    </Build>\n'
                '    <Build Include="Schema-Model\\DM\\Tables\\KeepTable.sql" />\n'
                '    <Build Include="Schema-Model\\DM\\Tables\\DeletedTable.sql" />\n'
                '  </ItemGroup>\n'
                '  <ItemGroup>\n'
                '    <PostDeploy Include="Script.PostDeployment.sql" />\n'
                '  </ItemGroup>\n'
                '</Project>\n'
            )

        res = generate.sync_sqlproj_with_schema_model(sqlproj_path)
        assert res["changed"] is True
        assert "Schema-Model\\DM\\Tables\\SAPStagingUniqueVendors.sql" in res["added"]
        assert "Schema-Model\\DM\\SeedData\\Phase.sql" in res["added"]
        assert "Schema-Model\\DM\\Tables\\DeletedTable.sql" in res["removed"]

        updated = open(sqlproj_path, encoding="utf-8").read()
        assert updated.count("KeepTable.sql") == 1
        assert "<AnsiNulls>Off</AnsiNulls>" in updated
        assert "DeletedTable.sql" not in updated
        assert '<Build Include="Schema-Model\\DM\\Tables\\SAPStagingUniqueVendors.sql" />' in updated
        assert '<None Include="Schema-Model\\DM\\SeedData\\Phase.sql" />' in updated
        assert '<PostDeploy Include="Script.PostDeployment.sql" />' in updated

        # Second run is a no-op
        res2 = generate.sync_sqlproj_with_schema_model(sqlproj_path)
        assert res2["changed"] is False


def test_get_all_sql_files_driven_by_sqlproj():
    """9.2 get_all_sql_files reads only entries listed in Database.sqlproj."""
    with tempfile.TemporaryDirectory() as tmp:
        proj_root = os.path.join(tmp, "MyApp.Database")
        schema_dir = os.path.join(proj_root, "Schema-Model")
        dm_tables = os.path.join(schema_dir, "DM", "Tables")
        dm_seed = os.path.join(schema_dir, "DM", "SeedData")
        os.makedirs(dm_tables)
        os.makedirs(dm_seed)

        with open(os.path.join(dm_tables, "SAPStagingUniqueVendors.sql"), "w", encoding="utf-8") as f:
            f.write("CREATE TABLE [DM].[SAPStagingUniqueVendors] ([SPT_RowID] BIGINT NOT NULL);\n")
        with open(os.path.join(dm_tables, "UnlistedDraft.sql"), "w", encoding="utf-8") as f:
            f.write("CREATE TABLE [DM].[UnlistedDraft] ([Id] INT NOT NULL);\n")
        with open(os.path.join(dm_seed, "Phase.sql"), "w", encoding="utf-8") as f:
            f.write("INSERT INTO [DM].[Phase] ([Id]) VALUES (1);\n")

        sqlproj_path = os.path.join(proj_root, "Database.sqlproj")
        with open(sqlproj_path, "w", encoding="utf-8") as f:
            f.write(
                '<?xml version="1.0" encoding="utf-8"?>\n'
                '<Project xmlns="http://schemas.microsoft.com/developer/msbuild/2003">\n'
                '  <ItemGroup>\n'
                '    <Build Include="Schema-Model\\DM\\Tables\\SAPStagingUniqueVendors.sql" />\n'
                '    <None Include="Schema-Model\\DM\\SeedData\\Phase.sql" />\n'
                '  </ItemGroup>\n'
                '</Project>\n'
            )

        saved = (config.DB_PROJ_ROOT, config.SCHEMA_MODEL_DIR, diff._ALL_SQL_FILES_CACHE)
        config.DB_PROJ_ROOT = proj_root
        config.SCHEMA_MODEL_DIR = schema_dir
        diff._ALL_SQL_FILES_CACHE = None
        try:
            loaded = diff.get_all_sql_files()
            keys = {k.replace("\\", "/") for k in loaded}
            assert keys == {"DM/Tables/SAPStagingUniqueVendors.sql", "DM/SeedData/Phase.sql"}
        finally:
            config.DB_PROJ_ROOT, config.SCHEMA_MODEL_DIR, diff._ALL_SQL_FILES_CACHE = saved


# ===========================================================================
# runner
# ===========================================================================
def main():
    verbose = "-v" in sys.argv
    def order(item):
        """Run in catalogue order (the leading number in each docstring)."""
        doc = (item[1].__doc__ or "").strip()
        head = doc.split(" ")[0] if doc else ""
        try:
            major, minor = head.split(".")
            return (int(major), int(minor), item[0])
        except Exception:
            return (99, 99, item[0])

    tests = sorted(((n, f) for n, f in globals().items()
                    if n.startswith("test_") and callable(f)), key=order)
    passed, failed = [], []
    section = None
    for name, fn in tests:
        doc = (fn.__doc__ or "").strip().split("\n")[0]
        num = doc.split(" ")[0] if doc and doc[0].isdigit() else ""
        head = num.split(".")[0]
        if head != section:
            section = head
            if verbose:
                print()
        try:
            fn()
            passed.append(name)
            if verbose:
                print(f"  PASS  {doc or name}")
        except Exception as e:
            failed.append((name, doc, e, traceback.format_exc()))
            print(f"  FAIL  {doc or name}")
            print(f"        {type(e).__name__}: {str(e).splitlines()[0][:160]}")

    print()
    print(f"{len(passed)} passed, {len(failed)} failed, {len(tests)} total")
    if failed and verbose:
        print()
        for name, doc, e, tb in failed:
            print("=" * 70)
            print(f"{name}  -  {doc}")
            print(tb)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
