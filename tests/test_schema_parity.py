"""Cross-engine schema and seed-data parity tests.

The SQLite and DuckDB DDL files are hand-maintained ports of one another
(``azrael.sqlite.sql.schema`` and ``azrael.duckdb.sql.schema``), and the
reference seed DML is a hand-maintained pair as well, so a column,
constraint, index, DROP statement, or seed row that drifts in one file
silently changes behaviour between storage backends.  These tests parse
the packaged DDL from both stores and compare table sets, column
definitions (including DEFAULT values and inline constraints), primary
keys, unique constraints, foreign keys (including referential actions),
CHECK constraints, indexes (including partial-index WHERE clauses), and
DROP statements.  The seed scripts are then applied through both real
engines and the seeded rows compared.

Only the divergences documented in the DuckDB schema header are allowed:

* no ``AUTOINCREMENT`` (surrogate IDs are allocated in Python; the test
  ties those columns to ``AUTO_INCREMENT_ID_COLUMNS`` in both DDLs),
* no ``PRAGMA`` statements,
* ``DATETIME`` declared as ``TIMESTAMP``,
* a different ``DROP TABLE`` order (required by DuckDB, conventional in
  SQLite), and
* ``Target.FK_Target_EventType`` omitted from the DuckDB DDL.

The parser is deliberately text-based rather than introspecting either
engine: it guards the hand-maintained DDL files themselves, which is where
drift would originate.  A text parser can silently skip syntax it does not
understand, so ``test_parser_coverage`` asserts that every CREATE TABLE,
CREATE INDEX, FOREIGN KEY, DROP TABLE, and CHECK occurrence in each file
was actually parsed, and ``test_packaged_ddl_executes_on_both_engines``
runs both DDL files through their real engines.
"""

import re
from typing import NamedTuple

import pytest
from azrael.duckdb.store import AUTO_INCREMENT_ID_COLUMNS, DuckDbParquetStore
from azrael.sqlite.store import SqliteAzraelStore

_COMMENT_RE = re.compile(r"--[^\n]*")
_CREATE_TABLE_RE = re.compile(r"CREATE TABLE (\w+) \((.*?)\n\);", re.DOTALL)
_CREATE_INDEX_RE = re.compile(
    r"CREATE (UNIQUE )?INDEX (\w+)\s+ON (\w+) \(([^)]*)\)(?:\s+WHERE\s+(.*?))?\s*;",
    re.DOTALL,
)
_DROP_TABLE_RE = re.compile(r"\bDROP TABLE (?:IF EXISTS )?(\w+)", re.IGNORECASE)
_FK_RE = re.compile(r"FOREIGN KEY \(([^)]*)\)\s*REFERENCES\s+(\w+)\s*\(([^)]*)\)")
_ON_DELETE_RE = re.compile(
    r"\bON\s+DELETE\s+(CASCADE|RESTRICT|NO\s+ACTION|SET\s+NULL|SET\s+DEFAULT)",
    re.IGNORECASE,
)
_ON_UPDATE_RE = re.compile(
    r"\bON\s+UPDATE\s+(CASCADE|RESTRICT|NO\s+ACTION|SET\s+NULL|SET\s+DEFAULT)",
    re.IGNORECASE,
)
_CHECK_RE = re.compile(r"\bCHECK\s*\(", re.IGNORECASE)
_NOT_NULL_RE = re.compile(r"\bNOT\s+NULL\b", re.IGNORECASE)
_PRIMARY_KEY_RE = re.compile(r"\bPRIMARY\s+KEY\b", re.IGNORECASE)
_AUTOINCREMENT_RE = re.compile(r"\bAUTOINCREMENT\b", re.IGNORECASE)
_UNIQUE_RE = re.compile(r"\bUNIQUE\b", re.IGNORECASE)
_DEFAULT_RE = re.compile(r"\bDEFAULT\s+('(?:[^']|'')*'|[^\s]+)", re.IGNORECASE)
_INSERT_INTO_RE = re.compile(r"\bINSERT\s+INTO\s+(\w+)", re.IGNORECASE)

_ALLOWED_COLUMN_TYPES = frozenset({"INTEGER", "TEXT", "DATETIME", "DATE"})

_DOCUMENTED_FK_OMISSIONS = {("Target", "FK_Target_EventType")}


class _Column(NamedTuple):
    name: str
    column_type: str
    not_null: bool
    default: str | None
    autoincrement: bool
    inline_unique: bool
    inline_check: str | None


class _ForeignKey(NamedTuple):
    name: str | None
    columns: tuple[str, ...]
    referenced_table: str
    referenced_columns: tuple[str, ...]
    on_delete: str | None
    on_update: str | None


def _column_list(text: str) -> tuple[str, ...]:
    return tuple(column.strip() for column in text.split(",") if column.strip())


def _paren_columns(text: str) -> tuple[str, ...]:
    match = re.search(r"\(([^)]*)\)", text)
    assert match, f"no parenthesised column list in: {text}"
    return _column_list(match.group(1))


def _extract_parenthesized(text: str, keyword: str) -> str:
    """Return the whitespace-normalised contents of ``keyword (...)``."""
    match = re.search(rf"\b{keyword}\s*\(", text, re.IGNORECASE)
    assert match, f"no {keyword} clause in: {text}"
    depth = 0
    for index in range(match.end() - 1, len(text)):
        if text[index] == "(":
            depth += 1
        elif text[index] == ")":
            depth -= 1
            if depth == 0:
                return " ".join(text[match.end() : index].split())
    raise AssertionError(f"unbalanced parentheses in {keyword} clause of: {text}")


def _parse_column(item: str) -> _Column:
    tokens = item.split()
    column_type = tokens[1].upper()
    if column_type == "TIMESTAMP":
        column_type = "DATETIME"
    default_match = _DEFAULT_RE.search(item)
    inline_check = _extract_parenthesized(item, "CHECK") if _CHECK_RE.search(item) else None
    return _Column(
        name=tokens[0],
        column_type=column_type,
        not_null=bool(_NOT_NULL_RE.search(item)),
        default=default_match.group(1) if default_match else None,
        autoincrement=bool(_AUTOINCREMENT_RE.search(item)),
        inline_unique=bool(_UNIQUE_RE.search(item)),
        inline_check=inline_check,
    )


def _normalised_action(match: re.Match | None) -> str | None:
    return " ".join(match.group(1).split()).upper() if match else None


def _parse_foreign_key(name: str | None, text: str) -> _ForeignKey:
    match = _FK_RE.search(text)
    assert match, f"unrecognised foreign key {name}: {text}"
    tail = text[match.end() :]
    return _ForeignKey(
        name=name,
        columns=_column_list(match.group(1)),
        referenced_table=match.group(2),
        referenced_columns=_column_list(match.group(3)),
        on_delete=_normalised_action(_ON_DELETE_RE.search(tail)),
        on_update=_normalised_action(_ON_UPDATE_RE.search(tail)),
    )


def _split_top_level(body: str) -> list[str]:
    items: list[str] = []
    current: list[str] = []
    depth = 0
    for char in body:
        if char == "(":
            depth += 1
            current.append(char)
        elif char == ")":
            depth -= 1
            current.append(char)
        elif char == "," and depth == 0:
            items.append("".join(current))
            current = []
        else:
            current.append(char)
    items.append("".join(current))
    return [" ".join(item.split()) for item in items if item.strip()]


def _parse_table_body(body: str) -> dict:
    parsed: dict = {
        "columns": [],
        "primary_key": (None, ()),
        "unique": [],
        "foreign_keys": [],
        "checks": [],
    }
    for item in _split_top_level(body):
        tokens = item.split(maxsplit=2)
        head = tokens[0].upper()
        if head == "CONSTRAINT" and len(tokens) == 3:
            name, rest = tokens[1], tokens[2]
            rest_head = rest.split(maxsplit=1)[0].upper()
            if rest_head == "PRIMARY":
                parsed["primary_key"] = (name, _paren_columns(rest))
            elif rest_head == "UNIQUE":
                parsed["unique"].append((name, _paren_columns(rest)))
            elif rest_head == "CHECK":
                parsed["checks"].append((name, _extract_parenthesized(rest, "CHECK")))
            elif rest_head == "FOREIGN":
                parsed["foreign_keys"].append(_parse_foreign_key(name, rest))
            else:
                raise AssertionError(f"unrecognised constraint {name}: {item}")
        elif head == "UNIQUE":
            parsed["unique"].append((None, _paren_columns(item)))
        elif head == "CHECK":
            parsed["checks"].append((None, _extract_parenthesized(item, "CHECK")))
        elif head == "PRIMARY":
            parsed["primary_key"] = (None, _paren_columns(item))
        elif head == "FOREIGN":
            parsed["foreign_keys"].append(_parse_foreign_key(None, item))
        else:
            column = _parse_column(item)
            parsed["columns"].append(column)
            if _PRIMARY_KEY_RE.search(item):
                parsed["primary_key"] = (None, (column.name,))
    return parsed


def _parse_schema(ddl: str) -> dict:
    text = _COMMENT_RE.sub("", ddl)
    tables = {
        match.group(1): _parse_table_body(match.group(2))
        for match in _CREATE_TABLE_RE.finditer(text)
    }
    indexes = {
        match.group(2): (
            match.group(3),
            _column_list(match.group(4)),
            match.group(1) is not None,
            " ".join(match.group(5).split()) if match.group(5) else None,
        )
        for match in _CREATE_INDEX_RE.finditer(text)
    }
    drops = [match.group(1) for match in _DROP_TABLE_RE.finditer(text)]
    return {"tables": tables, "indexes": indexes, "drops": drops}


def _seeded_tables(seed_sql: str) -> set[str]:
    return set(_INSERT_INTO_RE.findall(_COMMENT_RE.sub("", seed_sql)))


def _portable_column(column: _Column) -> tuple:
    """Column fields that must match across engines.

    ``autoincrement`` is excluded: it is a documented divergence (DuckDB
    allocates surrogate IDs in Python) with its own two-directional test.
    """
    return (
        column.name,
        column.column_type,
        column.not_null,
        column.default,
        column.inline_unique,
        column.inline_check,
    )


@pytest.fixture(scope="module")
def engine_schemas(tmp_path_factory):
    """Raw DDL text and parsed table/index/drop structures for both stores."""
    workdir = tmp_path_factory.mktemp("schema_parity")
    sqlite_ddl = SqliteAzraelStore(workdir / "sqlite.db").schema_sql()
    duckdb_ddl = DuckDbParquetStore(workdir / "duckdb").schema_sql()
    return {
        "sqlite": {"ddl": sqlite_ddl, **_parse_schema(sqlite_ddl)},
        "duckdb": {"ddl": duckdb_ddl, **_parse_schema(duckdb_ddl)},
    }


@pytest.fixture(scope="module")
def seeded_stores(tmp_path_factory):
    """Both stores initialised through their real engines.

    ``initialise()`` applies the packaged schema and seed DML, so building
    this fixture is itself an execution smoke test for both DDL files: a
    statement either engine would reject fails here rather than hiding
    behind the text-based parser.
    """
    workdir = tmp_path_factory.mktemp("schema_parity")
    sqlite_store = SqliteAzraelStore(workdir / "seeded.db")
    sqlite_store.initialise()
    duckdb_store = DuckDbParquetStore(workdir / "seeded.duckdb")
    duckdb_store.initialise()
    return sqlite_store, duckdb_store


def test_table_sets_match(engine_schemas):
    sqlite_tables = engine_schemas["sqlite"]["tables"]
    duckdb_tables = engine_schemas["duckdb"]["tables"]
    assert sqlite_tables and duckdb_tables, "DDL parsing found no tables"
    assert set(sqlite_tables) == set(duckdb_tables)


def test_column_definitions_match(engine_schemas):
    sqlite_tables = engine_schemas["sqlite"]["tables"]
    duckdb_tables = engine_schemas["duckdb"]["tables"]
    for table in sorted(set(sqlite_tables) & set(duckdb_tables)):
        sqlite_columns = [_portable_column(column) for column in sqlite_tables[table]["columns"]]
        duckdb_columns = [_portable_column(column) for column in duckdb_tables[table]["columns"]]
        assert sqlite_columns == duckdb_columns, table


def test_primary_keys_match(engine_schemas):
    sqlite_tables = engine_schemas["sqlite"]["tables"]
    duckdb_tables = engine_schemas["duckdb"]["tables"]
    for table in sorted(set(sqlite_tables) & set(duckdb_tables)):
        assert sqlite_tables[table]["primary_key"] == duckdb_tables[table]["primary_key"], table


def test_unique_constraints_match(engine_schemas):
    sqlite_tables = engine_schemas["sqlite"]["tables"]
    duckdb_tables = engine_schemas["duckdb"]["tables"]
    for table in sorted(set(sqlite_tables) & set(duckdb_tables)):
        assert frozenset(sqlite_tables[table]["unique"]) == frozenset(
            duckdb_tables[table]["unique"]
        ), table


def test_foreign_keys_match(engine_schemas):
    sqlite_tables = engine_schemas["sqlite"]["tables"]
    duckdb_tables = engine_schemas["duckdb"]["tables"]
    for table in sorted(set(sqlite_tables) & set(duckdb_tables)):
        sqlite_fks = {
            fk
            for fk in sqlite_tables[table]["foreign_keys"]
            if (table, fk.name) not in _DOCUMENTED_FK_OMISSIONS
        }
        assert sqlite_fks == set(duckdb_tables[table]["foreign_keys"]), table


def test_documented_fk_omissions_exist_in_sqlite(engine_schemas):
    sqlite_tables = engine_schemas["sqlite"]["tables"]
    for table, name in sorted(_DOCUMENTED_FK_OMISSIONS):
        assert any(fk.name == name for fk in sqlite_tables[table]["foreign_keys"]), (
            f"{table}.{name} is allowlisted but no longer declared in the SQLite DDL"
        )


def test_check_constraints_match(engine_schemas):
    sqlite_tables = engine_schemas["sqlite"]["tables"]
    duckdb_tables = engine_schemas["duckdb"]["tables"]
    for table in sorted(set(sqlite_tables) & set(duckdb_tables)):
        assert frozenset(sqlite_tables[table]["checks"]) == frozenset(
            duckdb_tables[table]["checks"]
        ), table


def test_indexes_match(engine_schemas):
    assert engine_schemas["sqlite"]["indexes"] == engine_schemas["duckdb"]["indexes"]


def test_parser_coverage(engine_schemas):
    """The text parser must not silently skip DDL it does not understand.

    Every CREATE TABLE, CREATE [UNIQUE] INDEX, FOREIGN KEY, DROP TABLE, and
    CHECK keyword occurrence in each file must correspond to exactly one
    parsed construct.  If someone introduces syntax the regexes miss, this
    fails instead of the parity tests quietly comparing nothing.
    """
    for engine in ("sqlite", "duckdb"):
        schema = engine_schemas[engine]
        text = _COMMENT_RE.sub("", schema["ddl"])
        tables = schema["tables"]

        create_tables = len(re.findall(r"\bCREATE TABLE\b", text, re.IGNORECASE))
        assert create_tables == len(tables), (
            f"{engine}: {create_tables} CREATE TABLE statements but {len(tables)} parsed"
        )

        create_indexes = len(re.findall(r"\bCREATE (?:UNIQUE )?INDEX\b", text, re.IGNORECASE))
        assert create_indexes == len(schema["indexes"]), (
            f"{engine}: {create_indexes} CREATE INDEX statements but "
            f"{len(schema['indexes'])} parsed"
        )

        fk_statements = len(re.findall(r"\bFOREIGN KEY\b", text, re.IGNORECASE))
        parsed_fks = sum(len(parsed["foreign_keys"]) for parsed in tables.values())
        assert fk_statements == parsed_fks, (
            f"{engine}: {fk_statements} FOREIGN KEY clauses but {parsed_fks} parsed"
        )

        drop_statements = len(re.findall(r"\bDROP TABLE\b", text, re.IGNORECASE))
        assert drop_statements == len(schema["drops"]), (
            f"{engine}: {drop_statements} DROP TABLE statements but {len(schema['drops'])} parsed"
        )

        check_statements = len(re.findall(r"\bCHECK\b", text, re.IGNORECASE))
        parsed_checks = sum(len(parsed["checks"]) for parsed in tables.values()) + sum(
            1 for parsed in tables.values() for column in parsed["columns"] if column.inline_check
        )
        assert check_statements == parsed_checks, (
            f"{engine}: {check_statements} CHECK clauses but {parsed_checks} parsed"
        )


def test_column_types_use_allowed_vocabulary(engine_schemas):
    for engine in ("sqlite", "duckdb"):
        for table, parsed in engine_schemas[engine]["tables"].items():
            for column in parsed["columns"]:
                assert column.column_type in _ALLOWED_COLUMN_TYPES, (
                    f"{engine}: {table}.{column.name} declares {column.column_type!r}"
                )
    # The parser normalises DuckDB's TIMESTAMP to DATETIME, so a TIMESTAMP
    # declared in the SQLite DDL would pass parity while silently changing
    # SQLite's column affinity; the raw SQLite DDL must not contain one.
    sqlite_text = _COMMENT_RE.sub("", engine_schemas["sqlite"]["ddl"])
    assert not re.search(r"\bTIMESTAMP\b", sqlite_text, re.IGNORECASE), (
        "SQLite DDL declares TIMESTAMP; SQLite has no such type and would "
        "give the column NUMERIC affinity"
    )


def test_autoincrement_divergence_matches_the_python_allocator(engine_schemas):
    """The documented AUTOINCREMENT divergence, checked in both directions.

    SQLite declares AUTOINCREMENT on every surrogate ID column; DuckDB
    declares none and allocates those IDs in Python instead.  The
    allocator's table -> column map (``AUTO_INCREMENT_ID_COLUMNS``) is the
    runtime contract behind that divergence, so all three must agree: a
    table given AUTOINCREMENT in SQLite but missing from the allocator
    would break DuckDB inserts, and vice versa.
    """
    sqlite_tables = engine_schemas["sqlite"]["tables"]
    duckdb_tables = engine_schemas["duckdb"]["tables"]

    for table, parsed in duckdb_tables.items():
        for column in parsed["columns"]:
            assert not column.autoincrement, (
                f"{table}.{column.name} declares AUTOINCREMENT in the DuckDB DDL"
            )

    sqlite_autoincrement = {
        (table, column.name)
        for table, parsed in sqlite_tables.items()
        for column in parsed["columns"]
        if column.autoincrement
    }
    for table, column_name in sorted(sqlite_autoincrement):
        column_type = next(
            column.column_type
            for column in sqlite_tables[table]["columns"]
            if column.name == column_name
        )
        assert column_type == "INTEGER", (
            f"{table}.{column_name} declares AUTOINCREMENT on a {column_type} column"
        )

    allocator_pairs = set(AUTO_INCREMENT_ID_COLUMNS.items())
    assert sqlite_autoincrement == allocator_pairs, (
        "SQLite AUTOINCREMENT columns and the DuckDB Python ID allocator "
        f"disagree: {sorted(sqlite_autoincrement ^ allocator_pairs)}"
    )

    duckdb_integer_surrogates = set()
    for table, parsed in duckdb_tables.items():
        _, pk_columns = parsed["primary_key"]
        if len(pk_columns) != 1:
            continue
        column_type = next(
            column.column_type for column in parsed["columns"] if column.name == pk_columns[0]
        )
        if column_type == "INTEGER":
            duckdb_integer_surrogates.add((table, pk_columns[0]))
    assert duckdb_integer_surrogates == allocator_pairs, (
        "DuckDB single-column INTEGER primary keys and the DuckDB Python "
        f"ID allocator disagree: {sorted(duckdb_integer_surrogates ^ allocator_pairs)}"
    )


def test_drop_table_sets_match(engine_schemas):
    assert set(engine_schemas["sqlite"]["drops"]) == set(engine_schemas["duckdb"]["drops"])


def test_drops_cover_exactly_the_created_tables(engine_schemas):
    for engine in ("sqlite", "duckdb"):
        schema = engine_schemas[engine]
        assert len(schema["drops"]) == len(set(schema["drops"])), (
            f"{engine}: duplicate DROP TABLE statement"
        )
        assert set(schema["drops"]) == set(schema["tables"]), (
            f"{engine}: DROP TABLE statements and CREATE TABLE statements disagree"
        )


def test_duckdb_drop_order_respects_fk_dependencies(engine_schemas):
    """DuckDB rejects dropping a table still referenced by another table, so
    the DuckDB DROP order is required, not conventional: every table must be
    dropped before every table that references it (self-references excepted).
    """
    schema = engine_schemas["duckdb"]
    position = {name: index for index, name in enumerate(schema["drops"])}
    assert set(position) == set(schema["tables"]), (
        "drop-order check requires every created table to be dropped"
    )
    for table, parsed in schema["tables"].items():
        for fk in parsed["foreign_keys"]:
            if fk.referenced_table == table:
                continue
            assert position[table] < position[fk.referenced_table], (
                f"{table} references {fk.referenced_table} but is dropped after it"
            )


def test_packaged_ddl_executes_on_both_engines(tmp_path):
    """The parity tests parse DDL as text; this executes it through each real
    engine so a statement an engine would reject cannot hide behind a
    regex-tolerant parser."""
    sqlite_store = SqliteAzraelStore(tmp_path / "ddl_smoke.db")
    with sqlite_store.connect() as conn:
        conn.executescript(sqlite_store.schema_sql())

    duckdb_store = DuckDbParquetStore(tmp_path / "ddl_smoke.duckdb")
    # _ParquetSession.open() executes the packaged DuckDB DDL on every
    # connect; closing without a commit leaves the (empty) store untouched.
    with duckdb_store.connect():
        pass


def test_seed_data_targets_the_same_tables(seeded_stores):
    sqlite_store, duckdb_store = seeded_stores
    sqlite_tables = _seeded_tables(sqlite_store.reference_seed_sql())
    duckdb_tables = _seeded_tables(duckdb_store.reference_seed_sql())
    assert sqlite_tables and duckdb_tables, "no INSERT statements parsed from the seed DML"
    assert sqlite_tables == duckdb_tables


def test_seeded_reference_rows_match(seeded_stores):
    """The seed scripts are hand-maintained ports like the DDL: the rows they
    produce must be identical, surrogate IDs included (the DuckDB seed
    supplies explicit IDs that mirror SQLite's AUTOINCREMENT assignment)."""
    sqlite_store, duckdb_store = seeded_stores
    tables = sorted(_seeded_tables(sqlite_store.reference_seed_sql()))
    with sqlite_store.connect() as conn:
        sqlite_rows = {
            table: sorted(tuple(row) for row in conn.execute(f"SELECT * FROM {table}"))
            for table in tables
        }
    with duckdb_store.connect() as session:
        duckdb_rows = {
            table: sorted(
                tuple(row) for row in session.execute(f"SELECT * FROM {table}").fetchall()
            )
            for table in tables
        }
    assert sqlite_rows == duckdb_rows
