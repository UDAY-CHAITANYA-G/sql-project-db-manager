"""The diff engine: what changed in Schema-Model since the last snapshot.

Everything here is comparison and SQL generation in memory. Nothing in this module
writes a migration, touches a database or reads the CLI - sql_db_generate.py does
that with what these functions return.
"""
import hashlib
import os
import re
import subprocess
import sys

from . import config
from .config import (REPO_ROOT, SCHEMA_MODEL_DIR, MARK_DEFERRED, MARK_DROP,
                            parse_connection_string)
from .console import c_warn, c_fail


_ALL_SQL_FILES_CACHE = None


def _read_sql_file(abs_path):
    """Read a .sql file trying UTF-8 (with optional BOM) then UTF-16."""
    try:
        with open(abs_path, 'r', encoding='utf-8-sig') as f:
            return f.read()
    except Exception:
        try:
            with open(abs_path, 'r', encoding='utf-16') as f:
                return f.read()
        except Exception:
            return None


def _get_sqlproj_includes(sqlproj_path):
    """Return ordered unique Schema-Model .sql Include paths from Database.sqlproj."""
    with open(sqlproj_path, 'r', encoding='utf-8-sig') as f:
        proj_xml = f.read()

    seen = set()
    includes = []
    for match in re.finditer(r'<(?:Build|None)\s+Include="([^"]+\.sql)"', proj_xml, re.IGNORECASE):
        raw_inc = match.group(1).strip()
        norm_inc = raw_inc.replace('\\', '/')
        if not norm_inc.lower().startswith('schema-model/'):
            continue
        key = norm_inc.lower()
        if key in seen:
            continue
        seen.add(key)
        includes.append(norm_inc)
    return includes


def get_all_sql_files(sqlproj_path=None):
    """Load Schema-Model .sql files driven by Database.sqlproj.

    Both Project_DB.sql / migrations and Project_Db.dacpac (via MSBuild) read
    from Database.sqlproj as the single source of truth. Falls back to
    scanning Schema-Model/ only when no .sqlproj file exists.
    """
    global _ALL_SQL_FILES_CACHE
    if sqlproj_path is None and _ALL_SQL_FILES_CACHE is not None:
        return _ALL_SQL_FILES_CACHE

    db_proj_root = config.DB_PROJ_ROOT
    schema_model_dir = config.SCHEMA_MODEL_DIR
    proj_file = sqlproj_path or os.path.join(db_proj_root, "Database.sqlproj")

    sql_files = {}
    if os.path.exists(proj_file):
        proj_dir = os.path.dirname(os.path.abspath(proj_file))
        for norm_inc in _get_sqlproj_includes(proj_file):
            abs_path = os.path.join(proj_dir, *norm_inc.split('/'))
            if not os.path.exists(abs_path):
                print(c_warn(f"WARNING: File listed in {os.path.basename(proj_file)} not found on disk: {norm_inc}"))
                continue
            content = _read_sql_file(abs_path)
            if content is None:
                continue
            rel_path = os.path.relpath(abs_path, schema_model_dir)
            sql_files[rel_path] = content
    else:
        all_folders = [
            d for d in os.listdir(schema_model_dir)
            if os.path.isdir(os.path.join(schema_model_dir, d)) and d not in ["Migrations", "bin", "obj", ".git"]
        ]
        for folder in all_folders:
            folder_path = os.path.join(schema_model_dir, folder)
            for root, _, files in os.walk(folder_path):
                for file in files:
                    if file.endswith(".sql"):
                        abs_path = os.path.join(root, file)
                        content = _read_sql_file(abs_path)
                        if content is None:
                            continue
                        rel_path = os.path.relpath(abs_path, schema_model_dir)
                        sql_files[rel_path] = content

    if sqlproj_path is None:
        _ALL_SQL_FILES_CACHE = sql_files
    return sql_files

# ==========================================
# SNAPSHOT HASHING / GIT-BACKED CONTENT LOOKUP
# ==========================================
# The migration snapshot used to store every tracked file's FULL text
# (path -> content). For a repo where a handful of seed-data files
# (OFACSDNList.sql, WeekendList.sql, TransactionNetwork.sql, etc.) run into
# the tens of MB each, that pushed the snapshot itself past GitHub's 100MB
# per-file push limit - and it would keep doing so on every future edit to
# any large file, since the snapshot's size tracks the size of Schema-Model,
# not the size of any one change.
#
# Change detection only ever needs to know "did this file change since last
# time", which a content hash answers exactly as well as a full copy, at a
# few dozen bytes instead of megabytes. The snapshot now stores path -> sha256
# hash. Wherever the actual previous text of a changed file is still needed
# (row-level seed-data diffing, table diffing, working out the name of a
# dropped object) it's fetched on demand from git via _git_show() below,
# instead of being carried around for all ~1,600 tracked files on every run.
def _file_hash(content):
    return hashlib.sha256(content.encode('utf-8', errors='replace')).hexdigest()

def _looks_like_hash(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None

def _git_show(rel_to_schema_model, ref="HEAD"):
    """Return a tracked file's content as of `ref`, read straight from git
    history instead of from a cached copy in the snapshot. Returns None if
    the file didn't exist at that ref (new file) or git/the ref isn't
    available (e.g. a local scratch run outside a real git checkout) -
    callers should treat None the same as "no prior version"."""
    git_path = os.path.relpath(
        os.path.join(SCHEMA_MODEL_DIR, rel_to_schema_model), REPO_ROOT
    ).replace(os.sep, '/')
    try:
        res = subprocess.run(
            ["git", "show", f"{ref}:{git_path}"],
            cwd=REPO_ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace"
        )
    except Exception:
        return None
    if res.returncode != 0:
        return None
    return res.stdout

_GIT_BASELINE_CACHE = {}

def _git_content_for_hash(rel_to_schema_model, expected_hash, max_revs=250):
    """Return the tracked content of a file whose sha256 matches `expected_hash`.

    The snapshot records the hash of the content that was last migrated, which
    is NOT necessarily the content at HEAD. The usual flow is to commit the
    Schema-Model change first and generate the migration afterwards - by then
    HEAD already carries the NEW text, so diffing against `_git_show(path)`
    produces an empty diff. An empty diff is silently dropped for seed data and
    tables (only objects are emitted wholesale), and the snapshot is then
    rewritten with the new hash, so those changes are lost for good.

    Walking the file's own history for the recorded version fixes that. Falls
    back to HEAD when the recorded version can't be found (file renamed,
    history squashed, or running outside a git checkout), which is the old
    behaviour.
    """
    if not expected_hash:
        return _git_show(rel_to_schema_model)

    cache_key = (rel_to_schema_model, expected_hash)
    if cache_key in _GIT_BASELINE_CACHE:
        return _GIT_BASELINE_CACHE[cache_key]

    git_path = os.path.relpath(
        os.path.join(SCHEMA_MODEL_DIR, rel_to_schema_model), REPO_ROOT
    ).replace(os.sep, '/')

    result = None
    try:
        revs = subprocess.run(
            ["git", "log", f"-{max_revs}", "--format=%H", "--", git_path],
            cwd=REPO_ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace"
        )
        seen_blobs = set()
        for commit in (revs.stdout.split() if revs.returncode == 0 else []):
            blob = subprocess.run(
                ["git", "rev-parse", f"{commit}:{git_path}"],
                cwd=REPO_ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace"
            )
            if blob.returncode != 0:
                continue
            blob_id = blob.stdout.strip()
            if blob_id in seen_blobs:
                continue
            seen_blobs.add(blob_id)
            content = subprocess.run(
                ["git", "cat-file", "blob", blob_id],
                cwd=REPO_ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace"
            )
            if content.returncode != 0:
                continue
            text = content.stdout.lstrip('﻿')  # get_all_sql_files() reads utf-8-sig
            if _file_hash(text) == expected_hash:
                result = text
                break
    except Exception:
        result = None

    if result is None:
        result = _git_show(rel_to_schema_model)

    _GIT_BASELINE_CACHE[cache_key] = result
    return result
def get_table_name(content):
    match = re.search(r"CREATE\s+TABLE\s+\[(?P<schema>[\w]+)\]\.\[(?P<name>[\w]+)\]", content, re.IGNORECASE)
    return f"[{match.group('schema')}].[{match.group('name')}]" if match else None

def get_history_tables():
    history_tables = set()
    sql_files = get_all_sql_files()
    for p, c in sql_files.items():
        if "/Tables/" in p.replace('\\', '/'):
            m_hist = re.search(r"SYSTEM_VERSIONING\s*=\s*ON\s*\(\s*HISTORY_TABLE\s*=\s*(?P<hist>\[?[\w]+\]?\.\[?[\w]+\]?)\s*\)", c, re.IGNORECASE)
            if m_hist:
                hist_raw = m_hist.group('hist')
                parts = re.findall(r"\[?([\w]+)\]?", hist_raw)
                if len(parts) == 2:
                    hist_name = f"[{parts[0]}].[{parts[1]}]"
                else:
                    hist_name = hist_raw
                history_tables.add(hist_name.upper())
    return history_tables

# PART 1: GENERATION ENGINE
# ==========================================
def validate_sql_syntax(path, content):
    import uuid
    import tempfile
    temp_file = os.path.join(tempfile.gettempdir(), f"sql_val_temp_{uuid.uuid4().hex}.sql")
    try:
        with open(temp_file, 'w', encoding='utf-8') as f:
            f.write("SET PARSEONLY ON;\nGO\n" + content)
            
        # Validation only parses (SET PARSEONLY ON), but it still needs a real
        # connection. Build it from the configured master connection, which carries
        # -C (trust server certificate) and -I: ODBC Driver 18 encrypts by default,
        # so without -C a local SQL Server with a self-signed certificate is
        # refused and every file looks like a syntax error.
        conn_args = parse_connection_string(config.MASTER_CONN)
        
        res = subprocess.run(["sqlcmd"] + conn_args + ["-i", temp_file, "-b", "-f", "i:65001"], capture_output=True, text=True)
        if res.returncode != 0:
            err_output = (res.stderr or res.stdout or "").strip()
            
            # Detect if the failure was a network/connection failure rather than a syntax error
            connection_keywords = [
                "Named pipes provider",
                "Login timeout expired",
                "network-related or instance-specific error",
                "Could not open a connection",
                "Server is not found",
                "not accessible",
                "Login failed",
                # Encryption and certificate failures are connection problems too.
                # They used to be reported as syntax errors, which sent you looking
                # at the SQL instead of at the connection.
                "SSL Provider",
                "certificate chain",
                "Client unable to establish connection",
                "TCP Provider",
                "encryption errors",
            ]
            if any(k.lower() in err_output.lower() for k in connection_keywords):
                print(c_warn(f"WARNING: Skipping syntax validation for {path} - the database is "
                             f"unreachable (connection, login or certificate problem), not a SQL error."))
                print(c_warn(f"         {err_output.splitlines()[0][:160] if err_output else ''}"))
                print(c_warn("         Use --skip-validate to skip validation entirely."))
                return True
                
            print(c_fail(f"ERROR: Syntax failure in {path}"))
            print(c_fail(err_output))
            return False
        return True
    finally:
        try:
            if os.path.exists(temp_file): os.remove(temp_file)
        except:
            pass

def generate_table_diff(old_content, new_content, table_name):
    SQL_DATATYPES = {
        'BIGINT', 'BINARY', 'BIT', 'CHAR', 'DATE', 'DATETIME', 'DATETIME2', 'DATETIMEOFFSET',
        'DECIMAL', 'FLOAT', 'GEOGRAPHY', 'GEOMETRY', 'HIERARCHYID', 'IMAGE', 'INT', 'MONEY',
        'NCHAR', 'NTEXT', 'NUMERIC', 'NVARCHAR', 'REAL', 'SMALLDATETIME', 'SMALLINT', 'SMALLMONEY',
        'SQL_VARIANT', 'SYSNAME', 'TEXT', 'TIME', 'TIMESTAMP', 'TINYINT', 'UNIQUEIDENTIFIER',
        'VARBINARY', 'VARCHAR', 'XML'
    }

    def parse_cols(c):
        cols = {}
        for line in c.splitlines():
            line_str = line.strip()
            if not line_str or line_str.startswith('--'):
                continue
            if re.match(r"^(?:CONSTRAINT\b|PRIMARY\s+KEY\b|FOREIGN\s+KEY\b|UNIQUE\b|CHECK\b|PERIOD\s+FOR\s+SYSTEM_TIME\b|\))", line_str, re.IGNORECASE):
                continue
            m = re.search(r"^\s*\[(?P<col>[^\]]+)\]\s+(?P<def>.*)", line_str)
            if m:
                col_name = m.group('col')
                col_def = m.group('def').strip().rstrip(',')
                first_token = re.split(r'[\s(\[]+', col_def.strip('[]'))[0].upper()
                # A computed column ("[Total] AS ([a] + [b]) PERSISTED") has no
                # datatype token. It used to be invisible to the differ, so it was
                # never added to an existing table - only to newly created ones.
                if first_token in SQL_DATATYPES or first_token == 'AS':
                    cols[col_name] = col_def
        return cols

    def is_computed(col_def):
        return bool(re.match(r'^\s*AS\b', col_def or '', re.IGNORECASE))

    def parse_indexes(c):
        indexes = {}
        batches = re.split(r"^\s*GO\b", c, flags=re.I | re.M)
        for b in batches:
            m = re.search(r"CREATE\s+(?:UNIQUE\s+)?(?:CLUSTERED\s+|NONCLUSTERED\s+)?INDEX\s+(?P<name>\[?\w+\]?)\s+ON\s+(?P<table>\S+)\s*\((?P<cols>[^)]+)\)(?P<opts>.*)", b.strip(), re.I | re.S)
            if m:
                name = m.group("name").strip("[]")
                stmt = m.group(0).strip().rstrip(";")
                indexes[name] = stmt
        return indexes

    def parse_constraints(c):
        """Named FOREIGN KEY / CHECK / UNIQUE constraints -> {name: canonical ALTER TABLE}.

        Column, default, index and PK diffing covered everything except these, so
        adding a foreign key to an existing table's file produced NO migration at
        all - the generator reported "no changes" and the constraint never reached
        any database.

        Both shapes used in Schema-Model are recognised and normalised to the same
        canonical statement, so moving a constraint between them is not a change:
            CREATE TABLE (... , CONSTRAINT [FK_x] FOREIGN KEY ([a]) REFERENCES ...)
            ALTER TABLE [s].[t] WITH CHECK ADD CONSTRAINT [FK_x] FOREIGN KEY ...
        """
        found = {}
        if not c:
            return found
        # PRIMARY KEY is included: it used to be covered only by the temporal
        # branch, so an ordinary table gaining a PK generated nothing.

        # ALTER TABLE ... [WITH [NO]CHECK] ADD CONSTRAINT [name] <body>
        for m in re.finditer(
                r"ALTER\s+TABLE\s+(?P<tbl>\[?\w+\]?\.\[?\w+\]?)\s+"
                r"(?:WITH\s+(?:NO)?CHECK\s+)?ADD\s+CONSTRAINT\s+\[?(?P<name>[\w\-]+)\]?\s+"
                r"(?P<body>(?:FOREIGN\s+KEY|PRIMARY\s+KEY|CHECK|UNIQUE)[\s\S]*?)"
                r"(?=;|^\s*GO\s*$|\Z)", c, re.I | re.M):
            body = re.sub(r'\s+', ' ', m.group('body')).strip().rstrip(';').strip()
            found[m.group('name')] = body

        # Table-level inline: CONSTRAINT [name] FOREIGN KEY|UNIQUE|CHECK (...)
        for m in re.finditer(
                r"^\s*CONSTRAINT\s+\[?(?P<name>[\w\-]+)\]?\s+"
                r"(?P<body>(?:FOREIGN\s+KEY|PRIMARY\s+KEY|UNIQUE|CHECK)"
                r"(?:\s+CLUSTERED|\s+NONCLUSTERED)?\s*\(.*?)\s*,?\s*$",
                c, re.I | re.M):
            name = m.group('name')
            if name in found:
                continue
            body = re.sub(r'\s+', ' ', m.group('body')).strip().rstrip(',').strip()
            found[name] = body
        return found

    def parse_pk(c):
        """Table-level PRIMARY KEY -> (name_or_None, 'CLUSTERED'|'NONCLUSTERED', [cols]).

        Column/default/index diffing never covered primary keys, so a table that gains a PK
        in Schema-Model never got one in the database. That is fatal for a system-versioned
        table: SET (SYSTEM_VERSIONING = ON) then fails with Msg 13553.
        """
        m = re.search(
            r"(?:CONSTRAINT\s+\[?(?P<name>\w+)\]?\s+)?PRIMARY\s+KEY\s*"
            r"(?P<kind>CLUSTERED|NONCLUSTERED)?\s*\(\s*(?P<cols>[^)]+?)\s*\)",
            c, re.I | re.S)
        if not m:
            return None
        cols = []
        for part in m.group("cols").split(","):
            tok = part.strip().split()
            if tok:
                cols.append(tok[0].strip("[]"))
        if not cols:
            return None
        return (m.group("name"), (m.group("kind") or "CLUSTERED").upper(), cols)

    def extract_default_constraint(def_str):
        m = re.search(r"CONSTRAINT\s+\[?(\w+)\]?\s+DEFAULT\s*(.*?)(?=\s+(?:NULL|NOT\s+NULL|GENERATED\s+ALWAYS)|$)", def_str, re.IGNORECASE)
        if m:
            constraint_name = m.group(1)
            default_expr = m.group(2).strip()
            clean_def = def_str.replace(m.group(0), "").strip()
            clean_def = re.sub(r'\s+DEFAULT\s*(?:\([^)]*\)|[^\s;]+)', '', clean_def, flags=re.IGNORECASE)
            clean_def = re.sub(r'\s+IDENTITY\s*(?:\([^)]*\)|[^\s;]+)', '', clean_def, flags=re.IGNORECASE)
            clean_def = re.sub(r'\s+', ' ', clean_def)
            return clean_def, constraint_name, default_expr
        
        m2 = re.search(r"DEFAULT\s*(.*?)(?=\s+(?:NULL|NOT\s+NULL|GENERATED\s+ALWAYS)|$)", def_str, re.IGNORECASE)
        if m2:
            default_expr = m2.group(1).strip()
            clean_def = def_str.replace(m2.group(0), "").strip()
            clean_def = re.sub(r'\s+DEFAULT\s*(?:\([^)]*\)|[^\s;]+)', '', clean_def, flags=re.IGNORECASE)
            clean_def = re.sub(r'\s+IDENTITY\s*(?:\([^)]*\)|[^\s;]+)', '', clean_def, flags=re.IGNORECASE)
            clean_def = re.sub(r'\s+', ' ', clean_def)
            return clean_def, None, default_expr
            
        return def_str, None, None

    def normalize_def(s):
        if not s:
            return ""
        return re.sub(r'\s+', ' ', s.strip().lower())

    def make_history_diff(d, main_table, history_table):
        if "UPDATE " in d or "ALTER COLUMN" in d or "sp_rename" in d:
            return None
        if any(x in d for x in ("sys.indexes", "DROP INDEX", "CREATE INDEX", "CREATE UNIQUE INDEX", "CLUSTERED INDEX")):
            return None
        if "DROP CONSTRAINT" in d and "ADD [" not in d:
            return None
        if "sys.default_constraints" in d:
            return None
        hist_d = d.replace(main_table, history_table)
        if " ADD [" in hist_d:
            m = re.search(r"ALTER TABLE \S+ ADD \[([^\]]+)\] (.*);?$", hist_d, re.IGNORECASE)
            if m:
                c = m.group(1).strip()
                if c.lower() in ('validfrom', 'validto'):
                    return None
                full_def = m.group(2).strip()
                clean_def = re.sub(r'\s+GENERATED\s+ALWAYS\s+AS\s+ROW\s+(?:START|END)(?:\s+HIDDEN)?', '', full_def, flags=re.IGNORECASE)
                clean_def, constraint_name, default_expr = extract_default_constraint(clean_def)
                clean_def = clean_def.rstrip(';').strip()
                clean_c = re.sub(r'\W+', '_', c)
                clean_table_name = history_table.replace('[', '').replace(']', '').replace('.', '_')
                if default_expr:
                    hist_d = (
                        f"IF EXISTS (SELECT 1 FROM sys.tables WHERE object_id = OBJECT_ID('{history_table}')) AND NOT EXISTS (SELECT * FROM sys.columns WHERE object_id = OBJECT_ID('{history_table}') AND name = '{c}')\n"
                        f"BEGIN\n"
                        f"    ALTER TABLE {history_table} ADD [{c}] {clean_def} DEFAULT {default_expr};\n"
                        f"    DECLARE @ConstraintName_Hist_{clean_table_name}_{clean_c} NVARCHAR(256);\n"
                        f"    SELECT @ConstraintName_Hist_{clean_table_name}_{clean_c} = name FROM sys.default_constraints "
                        f"WHERE parent_object_id = OBJECT_ID('{history_table}') AND parent_column_id = COLUMNPROPERTY(OBJECT_ID('{history_table}'), '{c}', 'ColumnId');\n"
                        f"    IF @ConstraintName_Hist_{clean_table_name}_{clean_c} IS NOT NULL EXEC('ALTER TABLE {history_table} DROP CONSTRAINT [' + @ConstraintName_Hist_{clean_table_name}_{clean_c} + ']');\n"
                        f"END"
                    )
                else:
                    hist_d = f"IF EXISTS (SELECT 1 FROM sys.tables WHERE object_id = OBJECT_ID('{history_table}')) AND NOT EXISTS (SELECT * FROM sys.columns WHERE object_id = OBJECT_ID('{history_table}') AND name = '{c}') ALTER TABLE {history_table} ADD [{c}] {clean_def};"
        return hist_d

    old_cols, new_cols = parse_cols(old_content), parse_cols(new_content)
    
    # Map lowercase column names to their original casing
    old_cols_lower = {k.lower(): k for k in old_cols}
    new_cols_lower = {k.lower(): k for k in new_cols}
    
    # Case-insensitive removed and added lists
    removed_lower = [cl for cl in old_cols_lower if cl not in new_cols_lower]
    added_lower = [cl for cl in new_cols_lower if cl not in old_cols_lower]
    
    removed = [old_cols_lower[cl] for cl in removed_lower]
    added = [new_cols_lower[cl] for cl in added_lower]
    
    diffs = []

    # Indexes that are removed or redefined must be dropped BEFORE any column
    # change: SQL Server rejects ALTER COLUMN / DROP COLUMN on a column that an
    # index still depends on (Msg 5074 / 4922). The (re)creates stay after the
    # column section so they see the final column definitions.
    old_idx, new_idx = parse_indexes(old_content), parse_indexes(new_content)
    for name in old_idx:
        if name not in new_idx or old_idx[name] != new_idx[name]:
            diffs.append(f"IF EXISTS (SELECT * FROM sys.indexes WHERE name = '{name}' AND object_id = OBJECT_ID('{table_name}')) DROP INDEX [{name}] ON {table_name};")

    # Markers a developer can put in the table's .sql file to state intent:
    #   -- @rename-column OldName -> NewName
    #   -- @drop-column   DeadColumn
    explicit_renames = {}
    for mk in re.finditer(r"--\s*@rename[-_]?column\s+\[?(\w+)\]?\s*(?:->|=>|\bto\b)\s*\[?(\w+)\]?",
                          new_content or "", re.IGNORECASE):
        explicit_renames[mk.group(1).lower()] = mk.group(2)
    allowed_drops = set(mk.group(1).lower() for mk in
                        re.finditer(r"--\s*@drop[-_]?column\s+\[?(\w+)\]?", new_content or "", re.IGNORECASE))

    handled_removed, handled_added = set(), set()

    # 1. Explicit renames first - any number of them, unambiguous.
    for old_lc, new_name in explicit_renames.items():
        if old_lc in removed_lower and new_name.lower() in added_lower:
            old_name = old_cols_lower[old_lc]
            diffs.append(f"IF EXISTS (SELECT * FROM sys.columns WHERE object_id = OBJECT_ID('{table_name}') AND name = '{old_name}') EXEC sp_rename '{table_name}.[{old_name}]', '{new_name}', 'COLUMN';")
            handled_removed.add(old_lc)
            handled_added.add(new_name.lower())

    # 2. Fall back to the old 1-in/1-out heuristic only when nothing was declared.
    if (not explicit_renames and len(removed) == 1 and len(added) == 1
            and normalize_def(old_cols[removed[0]]) == normalize_def(new_cols[added[0]])):
        print(c_warn(f"  INFERRED RENAME on {table_name}: [{removed[0]}] -> [{added[0]}] "
                     f"(identical definition). Add '-- @rename-column {removed[0]} -> {added[0]}' "
                     f"to the table file to make this explicit."))
        diffs.append(f"IF EXISTS (SELECT * FROM sys.columns WHERE object_id = OBJECT_ID('{table_name}') AND name = '{removed[0]}') EXEC sp_rename '{table_name}.[{removed[0]}]', '{added[0]}', 'COLUMN';")
        handled_removed.add(removed[0].lower())
        handled_added.add(added[0].lower())

    # 3. Everything else is emitted regardless of whether a rename was found.
    #    (The previous version returned ONLY the rename, silently dropping any
    #    other column change made in the same commit.)
    if True:
        for cl in added_lower:
            if cl in handled_added:
                continue
            if cl in ('validfrom', 'validto'):
                continue
            c = new_cols_lower[cl]
            d = new_cols[c]
            diffs.append(f"IF NOT EXISTS (SELECT * FROM sys.columns WHERE object_id = OBJECT_ID('{table_name}') AND name = '{c}') ALTER TABLE {table_name} ADD [{c}] {d};")
            
        for cl in new_cols_lower:
            if cl in old_cols_lower:
                c = new_cols_lower[cl]
                clean_c = re.sub(r'\W+', '_', c)
                old_c = old_cols_lower[cl]
                d = new_cols[c]
                old_d = old_cols[old_c]
                
                if old_c.lower() != c.lower():
                    diffs.append(f"IF EXISTS (SELECT * FROM sys.columns WHERE object_id = OBJECT_ID('{table_name}') AND name = '{old_c}') EXEC sp_rename '{table_name}.[{old_c}]', '{c}', 'COLUMN';")
                
                if normalize_def(old_d) != normalize_def(d):
                    if cl in ('validfrom', 'validto'):
                        continue
                    if "identity" in old_d.lower() or "identity" in d.lower():
                        continue
                    if any(x in old_d.lower() or x in d.lower() for x in ('timestamp', 'rowversion')):
                        continue
                    if is_computed(d) or is_computed(old_d):
                        # A computed column's expression cannot be ALTERed. It stores
                        # no data, so dropping and re-adding it is lossless.
                        diffs.append(f"IF EXISTS (SELECT * FROM sys.columns WHERE object_id = OBJECT_ID('{table_name}') AND name = '{c}') ALTER TABLE {table_name} DROP COLUMN [{c}];")
                        diffs.append(f"IF NOT EXISTS (SELECT * FROM sys.columns WHERE object_id = OBJECT_ID('{table_name}') AND name = '{c}') ALTER TABLE {table_name} ADD [{c}] {d};")
                        continue
                    clean_def, constraint_name, default_expr = extract_default_constraint(d)
                    old_clean_def, old_constraint_name, old_default_expr = extract_default_constraint(old_d)
                    
                    clean_table_name = table_name.replace('[', '').replace(']', '').replace('.', '_')
                    if default_expr and not constraint_name:
                        constraint_name = f"DF_{clean_table_name}_{clean_c}"
                    
                    drop_constraint_sql = (
                        f"IF EXISTS (SELECT 1 FROM sys.objects WHERE object_id = OBJECT_ID('{table_name}', 'U'))\n"
                        f"BEGIN\n"
                        f"    DECLARE @ConstraintName_{clean_table_name}_{clean_c} NVARCHAR(256);\n"
                        f"    SELECT @ConstraintName_{clean_table_name}_{clean_c} = name FROM sys.default_constraints "
                        f"WHERE parent_object_id = OBJECT_ID('{table_name}') AND parent_column_id = COLUMNPROPERTY(OBJECT_ID('{table_name}'), '{c}', 'ColumnId');\n"
                        f"    IF @ConstraintName_{clean_table_name}_{clean_c} IS NOT NULL EXEC('ALTER TABLE {table_name} DROP CONSTRAINT [' + @ConstraintName_{clean_table_name}_{clean_c} + ']');\n"
                        f"END"
                    )

                    if default_expr:
                        if normalize_def(old_clean_def) != normalize_def(clean_def):
                            diffs.append(drop_constraint_sql)
                            if "NOT NULL" in clean_def:
                                diffs.append(f"IF EXISTS (SELECT 1 FROM sys.objects WHERE object_id = OBJECT_ID('{table_name}', 'U')) BEGIN UPDATE {table_name} SET [{c}] = {default_expr} WHERE [{c}] IS NULL; END")
                            diffs.append(f"IF EXISTS (SELECT 1 FROM sys.objects WHERE object_id = OBJECT_ID('{table_name}', 'U')) ALTER TABLE {table_name} ALTER COLUMN [{c}] {clean_def};")
                            diffs.append(f"IF EXISTS (SELECT 1 FROM sys.objects WHERE object_id = OBJECT_ID('{table_name}', 'U')) BEGIN IF NOT EXISTS (SELECT 1 FROM sys.default_constraints WHERE name = '{constraint_name}') ALTER TABLE {table_name} ADD CONSTRAINT [{constraint_name}] DEFAULT {default_expr} FOR [{c}]; END")
                        elif normalize_def(old_default_expr) != normalize_def(default_expr):
                            diffs.append(drop_constraint_sql)
                            diffs.append(f"IF EXISTS (SELECT 1 FROM sys.objects WHERE object_id = OBJECT_ID('{table_name}', 'U')) BEGIN IF NOT EXISTS (SELECT 1 FROM sys.default_constraints WHERE name = '{constraint_name}') ALTER TABLE {table_name} ADD CONSTRAINT [{constraint_name}] DEFAULT {default_expr} FOR [{c}]; END")
                    else:
                        diffs.append(drop_constraint_sql)
                        if normalize_def(old_clean_def) != normalize_def(clean_def):
                            diffs.append(f"IF EXISTS (SELECT 1 FROM sys.objects WHERE object_id = OBJECT_ID('{table_name}', 'U')) ALTER TABLE {table_name} ALTER COLUMN [{c}] {clean_def};")
                            
        for cl in removed_lower:
            if cl in handled_removed:
                continue
            c = old_cols_lower[cl]
            # Dropping a column destroys data and cannot be undone, so it is never
            # inferred. The table file has to say so with '-- @drop-column <name>'.
            # Computed columns hold no data and are exempt.
            if cl not in allowed_drops and not is_computed(old_cols[c]):
                print(c_warn(f"  SKIPPED COLUMN DROP on {table_name}: [{c}] was removed from "
                             f"Schema-Model but no '-- @drop-column {c}' marker is present. "
                             f"Add the marker to drop it, or restore the column."))
                continue
            clean_c = re.sub(r'\W+', '_', c)
            clean_table_name = table_name.replace('[', '').replace(']', '').replace('.', '_')
            drop_constraint_sql = (
                f"IF EXISTS (SELECT 1 FROM sys.objects WHERE object_id = OBJECT_ID('{table_name}', 'U'))\n"
                f"BEGIN\n"
                f"    DECLARE @ConstraintName_{clean_table_name}_{clean_c} NVARCHAR(256);\n"
                f"    SELECT @ConstraintName_{clean_table_name}_{clean_c} = name FROM sys.default_constraints "
                f"WHERE parent_object_id = OBJECT_ID('{table_name}') AND parent_column_id = COLUMNPROPERTY(OBJECT_ID('{table_name}'), '{c}', 'ColumnId');\n"
                f"    IF @ConstraintName_{clean_table_name}_{clean_c} IS NOT NULL EXEC('ALTER TABLE {table_name} DROP CONSTRAINT [' + @ConstraintName_{clean_table_name}_{clean_c} + ']');\n"
                f"END"
            )
            diffs.append(drop_constraint_sql)
            diffs.append(f"IF EXISTS (SELECT * FROM sys.columns WHERE object_id = OBJECT_ID('{table_name}') AND name = '{c}') ALTER TABLE {table_name} DROP COLUMN [{c}];")

    # Index drops were emitted above, before the column changes.
    for name, stmt in new_idx.items():
        if name not in old_idx:
            diffs.append(f"IF NOT EXISTS (SELECT * FROM sys.indexes WHERE name = '{name}' AND object_id = OBJECT_ID('{table_name}'))\nBEGIN\n    {stmt};\nEND")
        elif old_idx[name] != stmt:
            diffs.append(f"{stmt};")

    # --- FOREIGN KEY / CHECK / UNIQUE constraints -------------------------
    # Marked with MARK_DEFERRED / MARK_DROP so cmd_generate_migration can hoist
    # them into their own sections: constraints last (every referenced table
    # exists by then), drops after that.
    old_cons, new_cons = parse_constraints(old_content), parse_constraints(new_content)
    for name, body in old_cons.items():
        if name not in new_cons or new_cons[name] != body:
            diffs.append(f"{MARK_DROP}\nIF EXISTS (SELECT 1 FROM sys.objects WHERE name = '{name}' AND parent_object_id = OBJECT_ID('{table_name}')) ALTER TABLE {table_name} DROP CONSTRAINT [{name}];")
    for name, body in new_cons.items():
        if name not in old_cons or old_cons[name] != body:
            diffs.append(f"{MARK_DEFERRED}\nIF NOT EXISTS (SELECT 1 FROM sys.objects WHERE name = '{name}' AND parent_object_id = OBJECT_ID('{table_name}')) ALTER TABLE {table_name} WITH CHECK ADD CONSTRAINT [{name}] {body};")

    main_to_history = {}
    history_to_main = {}
    raw_names = {}
    
    sql_files = get_all_sql_files()
    for p, c in sql_files.items():
        if "/Tables/" in p.replace('\\', '/'):
            m_table = re.search(r"CREATE\s+TABLE\s+\[(?P<schema>[\w]+)\]\.\[(?P<name>[\w]+)\]", c, re.IGNORECASE)
            if m_table:
                t_name = f"[{m_table.group('schema')}].[{m_table.group('name')}]"
                t_name_upper = t_name.upper()
                raw_names[t_name_upper] = t_name
                
                m_hist = re.search(r"SYSTEM_VERSIONING\s*=\s*ON\s*\(\s*HISTORY_TABLE\s*=\s*(?P<hist>\[?[\w]+\]?\.\[?[\w]+\]?)\s*\)", c, re.IGNORECASE)
                if m_hist:
                    hist_raw = m_hist.group('hist')
                    parts = re.findall(r"\[?([\w]+)\]?", hist_raw)
                    if len(parts) == 2:
                        hist_name = f"[{parts[0]}].[{parts[1]}]"
                    else:
                        hist_name = hist_raw
                    hist_name_upper = hist_name.upper()
                    raw_names[hist_name_upper] = hist_name
                    
                    main_to_history[t_name_upper] = hist_name_upper
                    history_to_main[hist_name_upper] = t_name_upper

    target_upper = table_name.upper() if table_name else ""
    is_temporal = (target_upper in main_to_history) or (target_upper in history_to_main)
    
    if diffs and is_temporal:
        if target_upper in main_to_history:
            main_table = raw_names.get(target_upper, table_name)
            history_table = raw_names.get(main_to_history[target_upper], table_name + "History")
        else:
            main_table = raw_names.get(history_to_main[target_upper], table_name)
            history_table = raw_names.get(target_upper, table_name)
            
        wrapped_diffs = []
        wrapped_diffs.append(f"-- Temporarily disable system versioning to allow altering the table schemas\nIF EXISTS (SELECT 1 FROM sys.tables WHERE object_id = OBJECT_ID('{main_table}') AND temporal_type = 2)\nBEGIN\n    ALTER TABLE {main_table} SET (SYSTEM_VERSIONING = OFF);\nEND\nGO")
        
        clean_main_table = main_table.replace('[', '').replace(']', '').replace('.', '_')
        if any(cl in ('validfrom', 'validto') for cl in added_lower):
            # Temporal DDL MUST go through EXEC(). ALTER TABLE ... ADD PERIOD FOR SYSTEM_TIME
            # and ADD <col> GENERATED ALWAYS are validated when the *batch* is compiled, before
            # any IF guard executes -- so bare DDL inside IF NOT EXISTS still raises
            # Msg 4924 / 13509 / 13597. EXEC() defers compilation to run time, which is the same
            # trick already used for the DROP CONSTRAINT statements above.
            add_temporal_cols = (
                f"ALTER TABLE {main_table} ADD "
                f"[ValidFrom] DATETIME2(7) GENERATED ALWAYS AS ROW START HIDDEN CONSTRAINT [DF_{clean_main_table}_ValidFrom] DEFAULT (sysutcdatetime()) NOT NULL, "
                f"[ValidTo] DATETIME2(7) GENERATED ALWAYS AS ROW END HIDDEN CONSTRAINT [DF_{clean_main_table}_ValidTo] DEFAULT (CONVERT([datetime2](7),''9999-12-31 23:59:59.9999999'')) NOT NULL, "
                f"PERIOD FOR SYSTEM_TIME ([ValidFrom], [ValidTo]);"
            )
            wrapped_diffs.append(
                f"-- Repair: an earlier failed run can leave ValidFrom/ValidTo behind as PLAIN columns\n"
                f"-- (generated_always_type = 0). Those cannot be converted in place, and ADD PERIOD over\n"
                f"-- them fails with Msg 4924. They carry no business data, so drop them (with their\n"
                f"-- defaults) and let the block below re-add them correctly alongside the period.\n"
                f"IF NOT EXISTS (SELECT 1 FROM sys.periods WHERE object_id = OBJECT_ID('{main_table}'))\n"
                f"   AND EXISTS (SELECT 1 FROM sys.columns WHERE object_id = OBJECT_ID('{main_table}')\n"
                f"               AND name IN ('ValidFrom','ValidTo') AND generated_always_type = 0)\n"
                f"BEGIN\n"
                f"    DECLARE @TemporalRepair_{clean_main_table} NVARCHAR(MAX) = N'';\n"
                f"    SELECT @TemporalRepair_{clean_main_table} = @TemporalRepair_{clean_main_table}\n"
                f"         + N'ALTER TABLE {main_table} DROP CONSTRAINT [' + dc.name + N'];'\n"
                f"    FROM sys.default_constraints dc\n"
                f"    JOIN sys.columns c ON c.object_id = dc.parent_object_id AND c.column_id = dc.parent_column_id\n"
                f"    WHERE dc.parent_object_id = OBJECT_ID('{main_table}') AND c.name IN ('ValidFrom','ValidTo');\n"
                f"    SELECT @TemporalRepair_{clean_main_table} = @TemporalRepair_{clean_main_table}\n"
                f"         + N'ALTER TABLE {main_table} DROP COLUMN [' + c.name + N'];'\n"
                f"    FROM sys.columns c\n"
                f"    WHERE c.object_id = OBJECT_ID('{main_table}') AND c.name IN ('ValidFrom','ValidTo');\n"
                f"    IF @TemporalRepair_{clean_main_table} <> N'' EXEC sp_executesql @TemporalRepair_{clean_main_table};\n"
                f"END\nGO\n\n"
                f"IF NOT EXISTS (SELECT 1 FROM sys.columns WHERE object_id = OBJECT_ID('{main_table}') AND name = 'ValidFrom')\n"
                f"BEGIN\n"
                f"    EXEC('{add_temporal_cols}');\n"
                f"END\n"
                f"ELSE IF NOT EXISTS (SELECT 1 FROM sys.periods WHERE object_id = OBJECT_ID('{main_table}'))\n"
                f"BEGIN\n"
                f"    EXEC('ALTER TABLE {main_table} ADD PERIOD FOR SYSTEM_TIME ([ValidFrom], [ValidTo]);');\n"
                f"END\nGO"
            )

        for d in diffs:
            wrapped_diffs.append(f"{d}\nGO")
            
        wrapped_diffs.append(f"-- Apply changes to history table to keep schemas aligned")
        for d in diffs:
            hist_d = make_history_diff(d, main_table, history_table)
            if hist_d:
                wrapped_diffs.append(f"{hist_d}\nGO")
            
        clean_table_name = main_table.replace('[', '').replace(']', '').replace('.', '_')
        realignment_sql = (
            f"-- Verify and realign history table column ordinals with main table if mismatched\n"
            f"IF EXISTS (SELECT 1 FROM sys.tables WHERE object_id = OBJECT_ID('{main_table}')) AND EXISTS (SELECT 1 FROM sys.tables WHERE object_id = OBJECT_ID('{history_table}'))\n"
            f"BEGIN\n"
            f"    IF EXISTS (\n"
            f"        SELECT 1 \n"
            f"        FROM sys.columns mc\n"
            f"        FULL OUTER JOIN sys.columns hc \n"
            f"            ON mc.object_id = OBJECT_ID('{main_table}') \n"
            f"           AND hc.object_id = OBJECT_ID('{history_table}') \n"
            f"           AND mc.column_id = hc.column_id\n"
            f"        WHERE mc.name COLLATE Latin1_General_BIN <> hc.name COLLATE Latin1_General_BIN OR mc.name IS NULL OR hc.name IS NULL OR hc.is_identity = 1 OR mc.is_nullable <> hc.is_nullable\n"
            f"    )\n"
            f"    BEGIN\n"
            f"        EXEC('\n"
            f"            IF OBJECT_ID(''tempdb..#HistBackup_{clean_table_name}'') IS NOT NULL DROP TABLE #HistBackup_{clean_table_name};\n"
            f"            SELECT * INTO #HistBackup_{clean_table_name} FROM {history_table};\n"
            f"            DROP TABLE {history_table};\n"
            f"            DECLARE @select_cols_{clean_table_name} NVARCHAR(MAX) = '''';\n"
            f"            SELECT @select_cols_{clean_table_name} = STRING_AGG(\n"
            f"                CAST(\n"
            f"                    CASE \n"
            f"                        WHEN c.is_identity = 1 THEN ''ISNULL(CAST('' + QUOTENAME(c.name) + '' AS '' + t.name + CASE WHEN t.name IN (''varchar'', ''nvarchar'', ''char'', ''nchar'', ''binary'', ''varbinary'') THEN ''('' + CASE WHEN c.max_length = -1 THEN ''MAX'' ELSE CAST(c.max_length AS VARCHAR) END + '')'' ELSE '''' END + ''), 0) AS '' + QUOTENAME(c.name)\n"
            f"                        ELSE QUOTENAME(c.name)\n"
            f"                    END AS NVARCHAR(MAX)\n"
            f"                ), '', ''\n"
            f"            ) WITHIN GROUP (ORDER BY c.column_id)\n"
            f"            FROM sys.columns c\n"
            f"            JOIN sys.types t ON c.user_type_id = t.user_type_id\n"
            f"            WHERE c.object_id = OBJECT_ID(''{main_table}'');\n"
            f"            EXEC(''SELECT TOP 0 '' + @select_cols_{clean_table_name} + '' INTO {history_table} FROM {main_table}'');\n"
            f"            DECLARE @alter_nulls_{clean_table_name} NVARCHAR(MAX) = '''';\n"
            f"            SELECT @alter_nulls_{clean_table_name} = STRING_AGG(\n"
            f"                CAST(\n"
            f"                    ''ALTER TABLE '' + QUOTENAME(s.name) + ''.'' + QUOTENAME(hc_tab.name) + \n"
            f"                    '' ALTER COLUMN '' + QUOTENAME(hc.name) + '' '' + \n"
            f"                    t.name + CASE \n"
            f"                        WHEN t.name IN (''varchar'', ''nvarchar'', ''char'', ''nchar'', ''binary'', ''varbinary'') \n"
            f"                            THEN ''('' + CASE WHEN hc.max_length = -1 THEN ''MAX'' ELSE CAST(CASE WHEN t.name IN (''nvarchar'', ''nchar'') THEN hc.max_length/2 ELSE hc.max_length END AS VARCHAR) END + '')''\n"
            f"                        WHEN t.name IN (''decimal'', ''numeric'') \n"
            f"                            THEN ''('' + CAST(hc.precision AS VARCHAR) + '','' + CAST(hc.scale AS VARCHAR) + '')''\n"
            f"                        ELSE '''' \n"
            f"                    END + '' '' + CASE WHEN mc.is_nullable = 0 THEN ''NOT NULL'' ELSE ''NULL'' END\n"
            f"                AS NVARCHAR(MAX)), '';''\n"
            f"            )\n"
            f"            FROM sys.columns mc\n"
            f"            JOIN sys.columns hc ON mc.name = hc.name\n"
            f"            JOIN sys.tables mc_tab ON mc.object_id = mc_tab.object_id\n"
            f"            JOIN sys.tables hc_tab ON hc.object_id = hc_tab.object_id\n"
            f"            JOIN sys.schemas s ON hc_tab.schema_id = s.schema_id\n"
            f"            JOIN sys.types t ON hc.user_type_id = t.user_type_id\n"
            f"            WHERE mc_tab.object_id = OBJECT_ID(''{main_table}'')\n"
            f"              AND hc_tab.object_id = OBJECT_ID(''{history_table}'')\n"
            f"              AND mc.is_nullable <> hc.is_nullable;\n"
            f"            IF @alter_nulls_{clean_table_name} IS NOT NULL AND @alter_nulls_{clean_table_name} <> '''' EXEC(@alter_nulls_{clean_table_name});\n"
            f"            DECLARE @common_cols_{clean_table_name} NVARCHAR(MAX);\n"
            f"            SELECT @common_cols_{clean_table_name} = STRING_AGG(CAST(QUOTENAME(c1.name) AS NVARCHAR(MAX)), '', '')\n"
            f"            FROM sys.columns c1\n"
            f"            JOIN tempdb.sys.columns c2 ON c1.name = c2.name\n"
            f"            WHERE c1.object_id = OBJECT_ID(''{main_table}'')\n"
            f"              AND c2.object_id = OBJECT_ID(''tempdb..#HistBackup_{clean_table_name}'');\n"
            f"            IF @common_cols_{clean_table_name} IS NOT NULL AND EXISTS (SELECT 1 FROM #HistBackup_{clean_table_name})\n"
            f"            BEGIN\n"
            f"                EXEC(''INSERT INTO {history_table} ('' + @common_cols_{clean_table_name} + '') SELECT '' + @common_cols_{clean_table_name} + '' FROM #HistBackup_{clean_table_name}'');\n"
            f"            END;\n"
            f"            IF OBJECT_ID(''tempdb..#HistBackup_{clean_table_name}'') IS NOT NULL DROP TABLE #HistBackup_{clean_table_name};\n"
            f"        ');\n"
            f"    END\n"
            f"END\nGO"
        )
        wrapped_diffs.append(realignment_sql)
            
        # A system-versioned table must have a primary key (Msg 13553). The column/default/index
        # diff never emits one, so create it here -- before versioning is switched back on.
        pk_info = parse_pk(new_content)
        if pk_info:
            pk_name, pk_kind, pk_cols = pk_info
            if not pk_name:
                pk_name = f"PK_{clean_main_table}"
            pk_col_list = ", ".join(f"[{c}] ASC" for c in pk_cols)
            wrapped_diffs.append(
                f"-- Ensure the primary key exists before re-enabling system versioning\n"
                f"IF NOT EXISTS (SELECT 1 FROM sys.key_constraints\n"
                f"               WHERE parent_object_id = OBJECT_ID('{main_table}') AND type = 'PK')\n"
                f"BEGIN\n"
                f"    EXEC('ALTER TABLE {main_table} ADD CONSTRAINT [{pk_name}] PRIMARY KEY {pk_kind} ({pk_col_list});');\n"
                f"END\nGO"
            )

        # As above: every statement here is EXEC()-wrapped so it compiles only if its guard
        # passes. Note SET (SYSTEM_VERSIONING = OFF) leaves the PERIOD in place, so on a table
        # we just disabled, sys.periods is still populated and the inner block is skipped --
        # previously the bare ADD PERIOD was compiled anyway and raised Msg 13597.
        # ValidFrom/ValidTo/PERIOD are added in ONE statement; adding a GENERATED ALWAYS column
        # on its own is invalid while no period exists (Msg 13509).
        readd_temporal = (
            f"ALTER TABLE {main_table} ADD "
            f"[ValidFrom] DATETIME2(7) GENERATED ALWAYS AS ROW START HIDDEN CONSTRAINT [DF_{clean_main_table}_ValidFrom] DEFAULT (sysutcdatetime()) NOT NULL, "
            f"[ValidTo] DATETIME2(7) GENERATED ALWAYS AS ROW END HIDDEN CONSTRAINT [DF_{clean_main_table}_ValidTo] DEFAULT (CONVERT([datetime2](7),''9999-12-31 23:59:59.9999999'')) NOT NULL, "
            f"PERIOD FOR SYSTEM_TIME ([ValidFrom], [ValidTo]);"
        )
        wrapped_diffs.append(
            f"-- Re-enable system versioning with temporal integrity check\n"
            f"IF EXISTS (SELECT 1 FROM sys.tables WHERE object_id = OBJECT_ID('{main_table}') AND temporal_type = 0)\n"
            f"BEGIN\n"
            f"    IF NOT EXISTS (SELECT 1 FROM sys.periods WHERE object_id = OBJECT_ID('{main_table}'))\n"
            f"    BEGIN\n"
            f"        IF NOT EXISTS (SELECT 1 FROM sys.columns WHERE object_id = OBJECT_ID('{main_table}') AND name = 'ValidFrom')\n"
            f"            EXEC('{readd_temporal}');\n"
            f"        ELSE\n"
            f"            EXEC('ALTER TABLE {main_table} ADD PERIOD FOR SYSTEM_TIME ([ValidFrom], [ValidTo]);');\n"
            f"    END\n"
            f"    EXEC('ALTER TABLE {main_table} SET (SYSTEM_VERSIONING = ON (HISTORY_TABLE = {history_table}, DATA_CONSISTENCY_CHECK = ON));');\n"
            f"END\nGO"
        )
        
        return ["\n\n".join(wrapped_diffs)]

    return diffs

def split_sql_values(vals_str):
    parts = []
    current = []
    in_quotes = False
    paren_depth = 0
    i = 0
    n = len(vals_str)
    while i < n:
        char = vals_str[i]
        if char == "'":
            if in_quotes:
                if i + 1 < n and vals_str[i+1] == "'":
                    current.append("''")
                    i += 2
                    continue
                else:
                    in_quotes = False
            else:
                in_quotes = True
            current.append(char)
            i += 1
        elif not in_quotes:
            if char == "(":
                paren_depth += 1
            elif char == ")":
                paren_depth -= 1
            elif char == "," and paren_depth == 0:
                parts.append("".join(current).strip())
                current = []
                i += 1
                continue
            current.append(char)
            i += 1
        else:
            current.append(char)
            i += 1
            
    if current:
        parts.append("".join(current).strip())
    return parts

def generate_seed_data_diff(old_content, new_content, path):
    _INSERT_PATTERN = re.compile(
        r"^\s*INSERT\s+(?:INTO\s+)?(?P<table>\[?\w+\]?\.\[?\w+\]?)\s*\((?P<cols>[^)]+)\)\s*VALUES\s*\((?P<vals>.*)\)\s*;?\s*$",
        re.IGNORECASE,
    )

    # 1. Resolve table name and key column from the table definition schema
    table_name = None
    m_table = re.search(r"^\s*INSERT\s+(?:INTO\s+)?(?P<table>\[?\w+\]?\.\[?\w+\]?)\s*\(", old_content or new_content, re.IGNORECASE | re.MULTILINE)
    if m_table:
        table_name = m_table.group("table")
    else:
        m_table = re.search(r"^\s*INSERT\s+(?:INTO\s+)?(?P<table>\[?\w+\]?\.\[?\w+\]?)\s*\(", new_content, re.IGNORECASE | re.MULTILINE)
        if m_table:
            table_name = m_table.group("table")

    resolved_key_col = None
    try:
        sql_files = get_all_sql_files()
    except Exception:
        sql_files = {}

    if table_name and table_name != "UnknownTable" and sql_files:
        table_normalized = table_name.replace('[', '').replace(']', '').upper()
        for rel_path, file_content in sql_files.items():
            if "tables" in rel_path.lower():
                tbl = get_table_name(file_content)
                if tbl and tbl.replace('[', '').replace(']', '').upper() == table_normalized:
                    # Check for IDENTITY
                    for line in file_content.splitlines():
                        if "IDENTITY" in line.upper():
                            m_col = re.search(r"\[([^\]]+)\]", line)
                            if m_col:
                                resolved_key_col = m_col.group(1)
                                break
                    if not resolved_key_col:
                        # Check inline PRIMARY KEY
                        for line in file_content.splitlines():
                            if "PRIMARY KEY" in line.upper():
                                m_col = re.search(r"\[([^\]]+)\]", line)
                                if m_col:
                                    resolved_key_col = m_col.group(1)
                                    break
                    if not resolved_key_col:
                        # Check table constraint PRIMARY KEY
                        m_pk = re.search(r"PRIMARY\s+KEY\s+(?:CLUSTERED|NONCLUSTERED)?\s*\(\s*\[?([^\])\s]+)\]?", file_content, re.IGNORECASE)
                        if m_pk:
                            resolved_key_col = m_pk.group(1)
                    break

    def parse_rows(content, validate=False):
        rows       = {}
        row_order  = []
        curr_table_name = None
        has_identity   = False
        duplicate_keys = []

        for line_idx, line in enumerate(content.splitlines(), 1):
            line_str = line.strip()
            if not line_str:
                continue
            if "IDENTITY_INSERT" in line_str.upper():
                has_identity = True

            m = _INSERT_PATTERN.match(line_str)
            if not m:
                continue

            table    = m.group("table")
            cols_str = m.group("cols")
            vals_str = m.group("vals")

            if not curr_table_name:
                curr_table_name = table

            cols_list = [c.strip() for c in cols_str.split(",")]
            vals_list = split_sql_values(vals_str)

            if len(cols_list) != len(vals_list):
                if validate:
                    print(f"\n\nERROR: Column/value count mismatch in {path} (Line {line_idx})")
                    print(f"       Columns ({len(cols_list)}): {cols_list}")
                    print(f"       Values  ({len(vals_list)}): {vals_list[:5]}...")
                    print(f"       Statement: {line_str[:120]}...")
                    return None, None, None, None
                continue

            # Identify the key column index
            key_idx = 0
            if resolved_key_col:
                res_col_lower = resolved_key_col.lower().strip(" []")
                for i, col in enumerate(cols_list):
                    if col.lower().strip(" []") == res_col_lower:
                        key_idx = i
                        break

            key_col = cols_list[key_idx]
            key_val = vals_list[key_idx]

            if key_val in rows:
                duplicate_keys.append((line_idx, key_val))

            rows[key_val] = {
                "table"       : table,
                "key_col"     : key_col,
                "cols"        : cols_list,
                "vals"        : vals_list,
                "vals_by_col" : {c.strip(" []").lower(): v for c, v in zip(cols_list, vals_list)},
                "line"        : line_str,
            }
            row_order.append(key_val)

        if duplicate_keys and validate:
            for ln, kv in duplicate_keys:
                msg = f"\nWARNING [{path}]: Duplicate key {kv} at line {ln} - last value wins."
                try:
                    print(msg)
                except UnicodeEncodeError:
                    try:
                        print(msg.encode(sys.stdout.encoding or 'utf-8', errors='replace').decode(sys.stdout.encoding or 'utf-8'))
                    except:
                        print(msg.encode('ascii', errors='replace').decode('ascii'))

        return rows, curr_table_name, has_identity, row_order

    old_rows, old_table, old_ident, _old_order = parse_rows(old_content, validate=False)
    new_rows, new_table, new_ident, new_order  = parse_rows(new_content, validate=True)

    if new_rows is None:
        return None

    table_name   = new_table or old_table or table_name or "UnknownTable"
    has_identity = new_ident or old_ident

    identity_col = None
    if table_name and table_name != "UnknownTable" and sql_files:
        table_normalized = table_name.replace('[', '').replace(']', '').upper()
        try:
            for rel_path, file_content in sql_files.items():
                if "tables" in rel_path.lower():
                    tbl = get_table_name(file_content)
                    if tbl and tbl.replace('[', '').replace(']', '').upper() == table_normalized:
                        for line in file_content.splitlines():
                            if "IDENTITY" in line.upper():
                                m_col = re.search(r"\[([^\]]+)\]", line)
                                if m_col:
                                    identity_col = m_col.group(1)
                                    break
                        if identity_col:
                            break
        except Exception as e:
            pass

    deleted_stmts  = []
    updated_stmts  = []
    inserted_stmts = []

    for key in [k for k in old_rows if k not in new_rows]:
        row     = old_rows[key]
        key_col = row["key_col"]
        bk      = f"[{key_col.strip('[]')}]"
        stmt = (
            f"IF EXISTS (SELECT 1 FROM {table_name} WHERE {bk} = {key})\n"
            f"    DELETE FROM {table_name} WHERE {bk} = {key};"
        )
        deleted_stmts.append(stmt)

    for key in new_order:
        new_row = new_rows[key]
        key_col = new_row["key_col"]
        bk      = f"[{key_col.strip('[]')}]"

        if key not in old_rows:
            cols_str = ", ".join(new_row["cols"])
            vals_str = ", ".join(new_row["vals"])
            stmt = (
                f"IF NOT EXISTS (SELECT 1 FROM {table_name} WHERE {bk} = {key})\n"
                f"    INSERT INTO {table_name} ({cols_str}) VALUES ({vals_str});"
            )
            inserted_stmts.append(stmt)
        else:
            old_by_col = old_rows[key]["vals_by_col"]
            new_by_col = new_row["vals_by_col"]

            set_clauses = []
            for col in new_row["cols"]:
                col_clean = col.strip('[]').lower()
                is_ident = (col_clean == "id")
                if identity_col and col_clean == identity_col.lower():
                    is_ident = True
                # Check if it's the key column
                is_key = (col_clean == key_col.strip('[]').lower())
                if is_key or is_ident:
                    continue
                bc      = f"[{col.strip(' []')}]"
                new_val = new_by_col.get(col_clean)
                old_val = old_by_col.get(col_clean)
                if old_val is None and (new_val or "").strip().upper() == "NULL":
                    # Column is new to this seed file (the matching ALTER TABLE
                    # ... ADD is emitted in the Tables section of this same
                    # migration), and the row seeds it as NULL - which is what
                    # the freshly added column already holds. Emitting an
                    # UPDATE ... SET [col] = NULL per existing row here is a
                    # pure no-op and would add thousands of lines.
                    continue
                if old_val != new_val:
                    set_clauses.append(f"{bc} = {new_val}")

            if set_clauses:
                set_str = ", ".join(set_clauses)
                stmt = (
                    f"IF EXISTS (SELECT 1 FROM {table_name} WHERE {bk} = {key})\n"
                    f"    UPDATE {table_name} SET {set_str} WHERE {bk} = {key};"
                )
                updated_stmts.append(stmt)

    final_diff = []
    final_diff.extend(deleted_stmts)
    final_diff.extend(updated_stmts)

    if inserted_stmts:
        if has_identity:
            final_diff.append(f"SET IDENTITY_INSERT {table_name} ON;")
            final_diff.extend(inserted_stmts)
            final_diff.append(f"SET IDENTITY_INSERT {table_name} OFF;")
        else:
            final_diff.extend(inserted_stmts)

    return final_diff

# PART 2: CONSOLIDATION TOOL
# ==========================================
def _extract_table_refs(sql_content):
    refs = set()
    for m in re.finditer(r"REFERENCES\s+\[?([\w]+)\]?\.\[?([\w]+)\]?", sql_content, re.I):
        refs.add(f"[{m.group(1)}].[{m.group(2)}]".upper())
    return refs

def _topo_sort_view_scripts(view_entries):
    def get_view_name(sql_content):
        match = re.search(r"CREATE\s+(?:OR\s+ALTER\s+)?VIEW\s+\[?(?P<schema>[\w]+)\]?\.\[?(?P<name>[\w]+)\]?", sql_content, re.IGNORECASE)
        return f"[{match.group('schema')}].[{match.group('name')}]" if match else None

    name_to_idx = {}
    for i, content in enumerate(view_entries):
        vn = get_view_name(content)
        if vn:
            name_to_idx[vn.upper()] = i

    n = len(view_entries)
    in_degree = [0] * n
    adj = [[] for _ in range(n)]

    for i, content in enumerate(view_entries):
        refs = set()
        for m in re.finditer(r"\[?([\w]+)\]?\.\[?([\w]+)\]?", content):
            refs.add(f"[{m.group(1)}].[{m.group(2)}]".upper())
            
        for ref in refs:
            if ref in name_to_idx and name_to_idx[ref] != i:
                dep_idx = name_to_idx[ref]
                adj[dep_idx].append(i)
                in_degree[i] += 1

    from collections import deque
    queue = deque(idx for idx in range(n) if in_degree[idx] == 0)
    result = []
    while queue:
        idx = queue.popleft()
        result.append(idx)
        for neighbor in adj[idx]:
            in_degree[neighbor] -= 1
            if in_degree[neighbor] == 0:
                queue.append(neighbor)

    visited = set(result)
    for i in range(n):
        if i not in visited:
            result.append(i)

    return [view_entries[i] for i in result]

def _topo_sort_table_scripts(table_entries):
    name_to_idx = {}
    for i, (header, body, full_content) in enumerate(table_entries):
        tn = get_table_name(body)
        if tn:
            name_to_idx[tn.upper()] = i

    n = len(table_entries)
    in_degree = [0] * n
    adj = [[] for _ in range(n)]

    for i, (header, body, full_content) in enumerate(table_entries):
        refs = _extract_table_refs(full_content)
        for ref in refs:
            if ref in name_to_idx and name_to_idx[ref] != i:
                dep_idx = name_to_idx[ref]
                adj[dep_idx].append(i)
                in_degree[i] += 1

    from collections import deque
    queue = deque(idx for idx in range(n) if in_degree[idx] == 0)
    result = []
    while queue:
        idx = queue.popleft()
        result.append(idx)
        for neighbor in adj[idx]:
            in_degree[neighbor] -= 1
            if in_degree[neighbor] == 0:
                queue.append(neighbor)

    visited = set(result)
    for i in range(n):
        if i not in visited:
            result.append(i)

    return [table_entries[i] for i in result]

_SEED_SCHEMA_PRIORITY = {
    'REF': 0,
    'SECURITY': 1,
    'METADATA': 2,
    'DM': 3,
    'MODEL': 4,
    'PATTERN': 5,
    'APP': 6,
    'ANALYTICS': 7,
    'PM': 8,
    'ML': 9,
}

def _seed_sort_key(entry_tuple):
    path = entry_tuple[0]
    m = re.search(r'([A-Za-z]+)[/\\]SeedData', path)
    schema_key = m.group(1).upper() if m else 'ZZZ'
    priority = _SEED_SCHEMA_PRIORITY.get(schema_key, 99)
    return (priority, path)

_SEED_INSERT_LINE = re.compile(
    r'^\s*(INSERT\s+(?:INTO\s+)?\[[^\]]+\]\.\[[^\]]+\]\s*\([^()]*\)\s*VALUES)\s*(\(.*\))\s*;?\s*$',
    re.IGNORECASE)

def _single_values_tuple(s):
    """True when `s` is exactly one parenthesised tuple: quotes closed and the
    outer '(' only closes at the final character."""
    depth = 0
    in_quotes = False
    for i, ch in enumerate(s):
        if ch == "'":
            in_quotes = not in_quotes  # '' escapes toggle twice, which is a no-op
        elif not in_quotes:
            if ch == '(':
                depth += 1
            elif ch == ')':
                depth -= 1
                if depth == 0 and i != len(s) - 1:
                    return False
    return depth == 0 and not in_quotes

def _seed_value_kind(v):
    """Literal kind used to decide which rows may share one VALUES list.

    A multi-row VALUES list is typed column-by-column across all rows before it
    is converted to the target column (data type precedence), so 0 and N'abc' in
    the same column fail there although they succeed as separate INSERTs. Rows
    are only merged while every column keeps the same kind; NULL fits any kind."""
    u = v.strip()
    if u.upper() == 'NULL':
        return None
    if u[:2].upper() == "N'":
        return 'N'
    if u.startswith("'"):
        return 'S'
    if re.fullmatch(r'[-+]?\d+', u):
        return 'I'
    m = re.fullmatch(r'[-+]?\d*\.(\d*)', u)
    if m:
        return 'D' + str(len(m.group(1)))
    if re.fullmatch(r'0x[0-9A-Fa-f]*', u):
        return 'B'
    m = re.match(r'(?is)^CAST\s*\(.*\bAS\s+([\w\s(),]+)\)$', u)
    if m:
        return 'C:' + re.sub(r'\s+', '', m.group(1)).lower()
    return 'X:' + u

def _compact_seed_inserts(sql_text, max_rows=1000):
    """Collapse consecutive single-line INSERT ... VALUES (...) statements for the
    same table and column list into multi-row INSERTs (at most `max_rows` rows,
    SQL Server's VALUES limit). Repeating the column list on every seed row is
    what pushes Project_DB.sql past GitHub's 100 MB file limit. Anything that is
    not a plain one-row INSERT line (GO, IDENTITY_INSERT, multi-line values) is
    copied through unchanged and ends the current group."""
    out = []
    prefix = None
    rows = []
    kinds = []

    def flush():
        if rows:
            out.append(prefix)
            out.append(',\n'.join(rows) + ';')
        rows.clear()
        kinds.clear()

    for line in sql_text.split('\n'):
        m = _SEED_INSERT_LINE.match(line)
        if not m or not _single_values_tuple(m.group(2)):
            flush()
            prefix = None
            out.append(line)
            continue
        line_prefix = re.sub(r'\s+', ' ', m.group(1).strip())
        values = m.group(2)
        row_kinds = [_seed_value_kind(v) for v in split_sql_values(values[1:-1])]
        compatible = (
            line_prefix == prefix
            and len(rows) < max_rows
            and len(row_kinds) == len(kinds)
            and all(a is None or b is None or a == b for a, b in zip(kinds, row_kinds))
        )
        if not compatible:
            flush()
            prefix = line_prefix
            kinds.extend(row_kinds)
        else:
            for i, k in enumerate(row_kinds):
                if kinds[i] is None:
                    kinds[i] = k
        rows.append(values)
    flush()
    return '\n'.join(out)

