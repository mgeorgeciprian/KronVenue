"""The PostgreSQL migrations (migrations/*.sql) must describe every table, column and named index the app creates in SQLite.

How it works:
  1. A fresh SQLite file gets everything the app can create: the core schema (`db.create_schema`, via the Engine), the app
     with every extension loaded, and the lazy schema of every module that has one (`SCHEMA` / `ensure_schema`, found by
     importing every module of the `kronvenue` package, sub-packages included). The source is also searched for
     `CREATE TABLE`: a table named there but missing from the file means a module this builder does not know about.
  2. migrations/*.sql are read in file order with a small parser (CREATE TABLE, ALTER TABLE ADD / DROP / ALTER / RENAME
     COLUMN, CREATE [UNIQUE] INDEX ... [WHERE], DROP TABLE). Nothing is executed: PostgreSQL is not installed here.
  3. Every SQLite table must exist in PostgreSQL with exactly the same column names; every named SQLite index must exist
     with the same name, table, uniqueness and partial-ness; and the PostgreSQL types must follow the conventions of
     migrations 001-009 (0/1 flags are boolean, *_at is timestamptz, *_bani an integer type, *_json jsonb).
When a module adds a table or a column, this test names it and the migration to write.
"""
import importlib
import inspect
import os
import pkgutil
import re
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import kronvenue  # noqa: E402
from kronvenue import api, db, payments  # noqa: E402
from kronvenue.engine import Engine  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
MIGRATIONS = ROOT / "migrations"
PKG = Path(kronvenue.__file__).resolve().parent

# Tables SQLite makes for itself, or a name that only lives inside one transaction.
SQLITE_ONLY = {"sqlite_sequence", "orders_rebuild"}

# Source folders being written by a change that runs in parallel with this test (path prefix -> reason). Their tables are
# left out of the checks until that change adds its own migration; test_in_progress_entries_are_still_needed fails as soon
# as every one of their tables is migrated, so an entry cannot outlive its reason. Keep this list empty when nothing is open.
IN_PROGRESS: dict = {}

INT_TYPES = {"int", "integer", "bigint", "smallint", "int2", "int4", "int8", "serial", "bigserial", "smallserial"}
TIMESTAMPTZ = {"timestamptz", "timestamp with time zone"}


# --------------------------------------------------------------------------- 1. what the app creates in SQLite

def _modules():
    """Every module of the kronvenue package (sub-packages too), imported."""
    names = ["kronvenue"]
    for info in pkgutil.walk_packages([str(PKG)], prefix="kronvenue."):
        names.append(info.name)
    out = []
    for name in sorted(set(names)):
        out.append(importlib.import_module(name))
    return out


def build_sqlite(path: str) -> sqlite3.Connection:
    eng = Engine(path, b"migrations-test-secret")
    try:
        api.create_app(eng, env={"KRONVENUE_ENV": "test"}, provider=payments.FakeProvider("x" * 20),
                       outbox_dir=os.path.join(os.path.dirname(path), "outbox"), base_url="http://test.local")
    finally:
        eng.close()
    conn = db.connect(path)
    for mod in _modules():
        schema = getattr(mod, "SCHEMA", None)
        if not isinstance(schema, str) or "CREATE TABLE" not in schema.upper():
            continue
        ensure = getattr(mod, "ensure_schema", None)
        if callable(ensure):
            first = next(iter(inspect.signature(ensure).parameters), "")
            ensure(path if "path" in first else conn)
        else:
            conn.executescript(schema)
    db.create_schema(conn)          # the core columns added by upgrade() land on every table
    return conn


def sqlite_tables(conn) -> dict:
    """{table: {column: (declared type, notnull)}}"""
    out = {}
    for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"):
        if name in SQLITE_ONLY or name.startswith("sqlite_"):
            continue
        out[name] = {r[1]: (r[2].upper(), bool(r[3])) for r in conn.execute(f'PRAGMA table_info("{name}")')}
    return out


def sqlite_sql(conn) -> dict:
    return {name: sql for name, sql in conn.execute("SELECT name, sql FROM sqlite_master WHERE type = 'table'")}


def sqlite_indexes(conn) -> dict:
    """{index name: (table, unique, partial)} for every index written in a schema (not SQLite's automatic ones)."""
    out = {}
    for name, table, sql in conn.execute("SELECT name, tbl_name, sql FROM sqlite_master WHERE type = 'index' "
                                         "AND sql IS NOT NULL"):
        if table in SQLITE_ONLY:
            continue
        flat = " ".join(sql.split()).upper()
        out[name] = (table, flat.startswith("CREATE UNIQUE"), " WHERE " in flat)
    return out


def boolean_columns(sql: str) -> set:
    """Columns a SQLite CREATE TABLE restricts to 0 and 1: booleans in PostgreSQL."""
    return set(re.findall(r"CHECK\s*\(\s*(\w+)\s+IN\s*\(\s*0\s*,\s*1\s*\)\s*\)", sql, re.I))


def tables_named_in_source() -> dict:
    """{table: file} for every `CREATE TABLE` in the package's Python source."""
    out = {}
    for f in PKG.rglob("*.py"):
        for name in re.findall(r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?\"?(\w+)", f.read_text(encoding="utf-8"), re.I):
            out.setdefault(name, f.relative_to(ROOT).as_posix())
    return out


# --------------------------------------------------------------------------- 2. what the migrations create in PostgreSQL

def _strip_comments(sql: str) -> str:
    out, i, n, quote = [], 0, len(sql), False
    while i < n:
        ch = sql[i]
        if quote:
            out.append(ch)
            if ch == "'":
                quote = False
            i += 1
        elif ch == "'":
            quote = True
            out.append(ch)
            i += 1
        elif sql.startswith("--", i):
            j = sql.find("\n", i)
            i = n if j < 0 else j
        elif sql.startswith("/*", i):
            j = sql.find("*/", i + 2)
            i = n if j < 0 else j + 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def split_top(text: str, sep: str) -> list:
    """Split on `sep` outside parentheses and single-quoted strings."""
    parts, depth, quote, buf = [], 0, False, []
    for ch in text:
        if quote:
            buf.append(ch)
            quote = ch != "'"
            continue
        if ch == "'":
            quote = True
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif ch == sep and depth == 0:
            parts.append("".join(buf))
            buf = []
            continue
        buf.append(ch)
    parts.append("".join(buf))
    return [p.strip() for p in parts if p.strip()]


def balanced(sql: str) -> bool:
    depth, quote = 0, False
    for ch in sql:
        if quote:
            quote = ch != "'"
        elif ch == "'":
            quote = True
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth < 0:
                return False
    return depth == 0 and not quote


CONSTRAINT_WORDS = {"CHECK", "PRIMARY", "UNIQUE", "FOREIGN", "CONSTRAINT", "EXCLUDE"}
COLUMN_END = re.compile(r"\s+(?:NOT\s+NULL|NULL|DEFAULT|CHECK|PRIMARY\s+KEY|UNIQUE|REFERENCES|GENERATED|COLLATE|"
                        r"CONSTRAINT)\b.*$", re.I | re.S)


def _col_type(rest: str) -> str:
    return " ".join(COLUMN_END.sub("", rest).split()).lower()


def _ident(word: str) -> str:
    return word.strip('"').lower()


def parse_migrations(files) -> tuple:
    """({table: {column: type}}, {index: (table, unique, partial)}, [problems])"""
    tables, indexes, problems = {}, {}, []
    for f in files:
        text = _strip_comments(f.read_text(encoding="utf-8"))
        if not balanced(text):
            problems.append(f"{f.name}: unbalanced parentheses or quotes")
        for stmt in split_top(text, ";"):
            flat = " ".join(stmt.split())
            where = f"{f.name}: {flat[:70]}"
            m = re.match(r"CREATE TABLE (?:IF NOT EXISTS )?(\"?\w+\"?) \((.*)\)$", flat, re.I | re.S)
            if m:
                name = _ident(m.group(1))
                if name in tables and "IF NOT EXISTS" not in flat.upper():
                    problems.append(f"{where}: table created twice")
                cols = tables.setdefault(name, {})
                for item in split_top(m.group(2), ","):
                    word, _, rest = item.partition(" ")
                    if word.upper() in CONSTRAINT_WORDS:
                        continue
                    if not rest.strip():
                        problems.append(f"{where}: column {word} has no type")
                    cols[_ident(word)] = _col_type(rest)
                continue
            m = re.match(r"ALTER TABLE (?:IF EXISTS )?(?:ONLY )?(\"?\w+\"?) (.*)$", flat, re.I | re.S)
            if m:
                name = _ident(m.group(1))
                if name not in tables:
                    problems.append(f"{where}: ALTER of a table no earlier migration creates")
                    continue
                cols = tables[name]
                for action in split_top(m.group(2), ","):
                    a = re.match(r"ADD (?:COLUMN )?(?:IF NOT EXISTS )?(\"?\w+\"?) (.+)$", action, re.I | re.S)
                    if a and a.group(1).upper() not in CONSTRAINT_WORDS:
                        cols[_ident(a.group(1))] = _col_type(a.group(2))
                        continue
                    a = re.match(r"DROP COLUMN (?:IF EXISTS )?(\"?\w+\"?)", action, re.I)
                    if a:
                        cols.pop(_ident(a.group(1)), None)
                        continue
                    a = re.match(r"ALTER (?:COLUMN )?(\"?\w+\"?) (?:SET DATA )?TYPE (.+?)(?: USING .*)?$", action, re.I | re.S)
                    if a:
                        cols[_ident(a.group(1))] = _col_type(a.group(2))
                        continue
                    a = re.match(r"RENAME (?:COLUMN )?(\"?\w+\"?) TO (\"?\w+\"?)$", action, re.I)
                    if a and a.group(1).upper() != "TO":
                        cols[_ident(a.group(2))] = cols.pop(_ident(a.group(1)), "")
                        continue
                    a = re.match(r"RENAME TO (\"?\w+\"?)$", action, re.I)
                    if a:
                        tables[_ident(a.group(1))] = tables.pop(name)
                        continue
                    if not re.match(r"(ADD CONSTRAINT|DROP CONSTRAINT|ALTER (COLUMN )?\"?\w+\"? (SET|DROP) )", action, re.I):
                        problems.append(f"{where}: ALTER action this test does not understand: {action[:50]}")
                continue
            m = re.match(r"CREATE (UNIQUE )?INDEX (?:CONCURRENTLY )?(?:IF NOT EXISTS )?(\"?\w+\"?) ON (?:ONLY )?(\"?\w+\"?)"
                         r"(?: USING \w+)? \((.*?)\)( WHERE .*)?$", flat, re.I | re.S)
            if m:
                indexes[_ident(m.group(2))] = (_ident(m.group(3)), bool(m.group(1)), bool(m.group(5)))
                continue
            m = re.match(r"DROP TABLE (?:IF EXISTS )?(\"?\w+\"?)", flat, re.I)
            if m:
                tables.pop(_ident(m.group(1)), None)
                continue
            if not re.match(r"(CREATE (EXTENSION|TYPE|VIEW|OR REPLACE VIEW)|ALTER TYPE|DROP INDEX|COMMENT ON|UPDATE |"
                            r"INSERT |DELETE |DO |BEGIN|COMMIT)", flat, re.I):
                problems.append(f"{where}: statement this test does not understand")
    return tables, indexes, problems


def migration_files() -> list:
    files = sorted(MIGRATIONS.glob("*.sql"))
    return files


# --------------------------------------------------------------------------- 3. the checks

class MigrationsCoverTheSqliteSchema(unittest.TestCase):
    maxDiff = None

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        conn = build_sqlite(os.path.join(cls._tmp.name, "kv.db"))
        try:
            all_tables = sqlite_tables(conn)
            cls.sql = sqlite_sql(conn)
            all_indexes = sqlite_indexes(conn)
        finally:
            conn.close()
        cls.source = tables_named_in_source()
        cls.open_tables = {t for t, f in cls.source.items() if any(f.startswith(p) for p in IN_PROGRESS)}
        cls.all_tables = all_tables
        cls.tables = {t: c for t, c in all_tables.items() if t not in cls.open_tables}
        cls.indexes = {n: s for n, s in all_indexes.items() if s[0] not in cls.open_tables}
        cls.pg_tables, cls.pg_indexes, cls.problems = parse_migrations(migration_files())

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def test_the_builder_sees_every_table_named_in_the_source(self):
        missing = {t: f for t, f in self.source.items() if t not in self.all_tables and t not in SQLITE_ONLY}
        self.assertEqual(missing, {}, "tables named in the source that the test's SQLite file lacks: teach build_sqlite "
                                      "how that module creates them")
        self.assertGreater(len(self.tables), 50)

    def test_in_progress_entries_are_still_needed(self):
        for prefix, why in IN_PROGRESS.items():
            self.assertTrue(why.strip(), prefix)
            mine = {t for t, f in self.source.items() if f.startswith(prefix)}
            if mine and mine <= set(self.pg_tables):
                self.fail(f"every table of {prefix} has a migration now: remove it from IN_PROGRESS")

    def test_migration_files_are_numbered_in_order_and_parse(self):
        files = migration_files()
        nums = [int(re.match(r"(\d{3})_", f.name).group(1)) for f in files]
        self.assertEqual(nums, sorted(set(nums)), "migrations must have unique three-digit prefixes")
        self.assertEqual(nums[0], 1)
        self.assertEqual(self.problems, [])

    def test_every_sqlite_table_has_a_postgres_table(self):
        missing = sorted(set(self.tables) - set(self.pg_tables))
        self.assertEqual(missing, [], "tables with no CREATE TABLE in migrations/*.sql")

    def test_every_table_has_the_same_column_names(self):
        diffs = {}
        for table, cols in sorted(self.tables.items()):
            pg = self.pg_tables.get(table)
            if pg is None:
                continue
            only_sqlite = sorted(set(cols) - set(pg))
            only_pg = sorted(set(pg) - set(cols))
            if only_sqlite or only_pg:
                diffs[table] = {"missing in PostgreSQL": only_sqlite, "only in PostgreSQL": only_pg}
        self.assertEqual(diffs, {})

    def test_every_named_sqlite_index_exists_with_the_same_shape(self):
        diffs = {}
        for name, shape in sorted(self.indexes.items()):
            pg = self.pg_indexes.get(name)
            if pg != shape:
                diffs[name] = {"sqlite (table, unique, partial)": shape, "postgres": pg}
        self.assertEqual(diffs, {})

    def test_postgres_types_follow_the_conventions(self):
        bad = []
        for table, cols in sorted(self.tables.items()):
            pg = self.pg_tables.get(table) or {}
            flags = boolean_columns(self.sql.get(table) or "")
            for col, (decl, _notnull) in cols.items():
                t = pg.get(col)
                if t is None:
                    continue
                base = t.split("(")[0].strip()
                if col in flags and base != "boolean":
                    bad.append(f"{table}.{col}: a 0/1 flag in SQLite, so boolean in PostgreSQL (is {t})")
                elif col.endswith("_bani") and base not in INT_TYPES:
                    bad.append(f"{table}.{col}: money is an integer type (is {t})")
                elif col.endswith("_at") and base not in TIMESTAMPTZ:
                    bad.append(f"{table}.{col}: a point in time is timestamptz (is {t})")
                elif col.endswith("_json") and base != "jsonb":
                    bad.append(f"{table}.{col}: JSON text is jsonb (is {t})")
                elif decl == "REAL" and base not in {"real", "double precision", "numeric"}:
                    bad.append(f"{table}.{col}: REAL in SQLite (is {t})")
                elif decl == "INTEGER" and col not in flags and base not in INT_TYPES:
                    bad.append(f"{table}.{col}: INTEGER in SQLite (is {t})")
                elif not base:
                    bad.append(f"{table}.{col}: no type")
        self.assertEqual(bad, [])


class ParserSelfTest(unittest.TestCase):
    def test_parser_reads_what_it_must(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        p = Path(tmp.name) / "001_x.sql"
        p.write_text("""
-- a comment; with a semicolon
CREATE TABLE IF NOT EXISTS a (
  id uuid PRIMARY KEY,
  note text NOT NULL DEFAULT 'x, y; z',  -- comma and semicolon in a string
  n int CHECK (n IN (1, 2)),
  UNIQUE (id, n)
);
ALTER TABLE a ADD COLUMN IF NOT EXISTS flag boolean NOT NULL DEFAULT false, DROP COLUMN n;
ALTER TABLE a ALTER COLUMN note TYPE varchar(10) USING left(note, 10);
CREATE UNIQUE INDEX IF NOT EXISTS a_flag ON a (id) WHERE flag;
CREATE INDEX a_note ON a (note);
""", encoding="utf-8")
        tables, idx, problems = parse_migrations([p])
        self.assertEqual(problems, [])
        self.assertEqual(tables, {"a": {"id": "uuid", "note": "varchar(10)", "flag": "boolean"}})
        self.assertEqual(idx, {"a_flag": ("a", True, True), "a_note": ("a", False, False)})
        p.write_text("CREATE TABLE b (id int;\nALTER TABLE nope ADD COLUMN x int;\nGRANT ALL ON b TO x;\n",
                     encoding="utf-8")
        _t, _i, problems = parse_migrations([p])
        self.assertTrue(problems)


if __name__ == "__main__":
    unittest.main()
