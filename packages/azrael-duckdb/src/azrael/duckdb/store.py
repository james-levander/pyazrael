"""DuckDB + Parquet implementation of :class:`azrael.core.storage.AzraelStore`.

The store keeps a single in-memory DuckDB database as the query engine and
persists every table as a Parquet file under ``self.data_dir``.  Opening a
session rebuilds the schema, loads the Parquet files, and fingerprints each
table; :meth:`_ParquetSession.commit` writes back only the tables whose
contents changed, so a rolled-back session never touches the on-disk state.

Dirty detection is two-layered.  Every statement that passes through the
session is classified by DuckDB's own parser (:func:`duckdb.extract_statements`)
and the tables it writes are recorded; a statement that cannot be classified
conservatively marks every table dirty, so a parser gap can only cost a
redundant scan, never a missed write-back.  Each dirty table is then
fingerprinted with DuckDB-native SQL -- no rows are materialized in Python --
and only tables whose fingerprint differs from the session baseline are
rewritten.  Fingerprinting is O(rows) per dirty table per commit; Azrael's
data-minimization design (target metadata and audit summaries rather than
full transactional records) keeps tables in the thousands of rows, where this
costs milliseconds.  A table expected to hold millions of rows would need
incremental change tracking instead.

Surrogate integer IDs are allocated in Python (see
:data:`AUTO_INCREMENT_ID_COLUMNS`) because DuckDB sequences cannot be restarted
when a Parquet-backed database is reopened.  The schema therefore declares plain
``INTEGER PRIMARY KEY`` columns and the allocator seeds itself from ``MAX(id)``.

The module-level helpers (:func:`null_if_blank`, :func:`upsert_target_id_name`
and the identifier-validated lookup primitives) mirror :mod:`azrael.sqlite.store`
so :mod:`azrael.duckdb.config` can seed entities through the same SQL contract.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import uuid
from collections.abc import Iterator, Sequence
from contextlib import contextmanager, suppress
from datetime import date
from importlib import resources
from pathlib import Path
from typing import Any

from azrael.core.models import (
    AkaRelationship,
    CandidateContext,
    CandidateRow,
    EventContext,
    EventRow,
    HeaderRow,
    TargetEvent,
    TreatmentCandidate,
    TreatmentRecordingResult,
    normalize_target_id,
)
from azrael.core.sql_primitives import (
    _candidate_dedup_value,
    get_by_lookup,
    get_key,
    null_if_blank,
    validate_identifiers,
)
from azrael.core.sql_queries import (
    CANDIDATE_CONTEXT_SQL,
    CUSTODIAN_REVIEW_SQL,
    EVENT_CONTEXT_SQL,
    LEDGER_EXCLUSION_SQL,
    STAGED_CANDIDATE_BASE_SQL,
    STAGED_CANDIDATE_ORDER_SQL,
    STAGED_CANDIDATE_SQL,
    TARGET_EVENT_SQL,
    TREATED_DATA_SUMMARY_SQL,
    TREATED_HEADER_SQL,
    TREATMENT_CANDIDATE_SQL,
    render_insert_event,
    render_stage_candidate,
    render_update_event,
    render_update_latest_events,
)
from azrael.duckdb.dialect import DuckDbDialect

import duckdb
from duckdb import StatementType

logger = logging.getLogger(__name__)

SCHEMA_RESOURCE = "schema.sql"
REFERENCE_SEED_RESOURCE = "seed_ref_data.sql"
SQL_PACKAGE = "azrael.duckdb.sql"

UDF_SLOT_COUNT = 10
UDF_COLUMN_IDS = tuple(f"UDF_{index:02d}" for index in range(1, UDF_SLOT_COUNT + 1))
EXPECTED_UDF_KEYS = frozenset(UDF_COLUMN_IDS)

_TARGET_ID_CHUNK_SIZE = 900
_IDENTIFIER_RE = re.compile(r"[a-zA-Z_][a-zA-Z0-9_]*")

# Module-level dialect instance for rendering engine-specific SQL
_dialect = DuckDbDialect()

MANIFEST_NAME = "manifest.json"
TEMP_DIR_NAME = ".tmp"

# Tables whose surrogate integer ID is allocated in Python (the DuckDB schema
# declares plain ``INTEGER PRIMARY KEY`` rather than AUTOINCREMENT).  Maps
# table name -> ID column.
AUTO_INCREMENT_ID_COLUMNS: dict[str, str] = {
    "ConfigEntryHistory": "VersionID",
    "Realm": "RealmID",
    "RepositoryType": "RepositoryTypeID",
    "Repository": "RepositoryID",
    "CollectionType": "CollectionTypeID",
    "Jurisdiction": "JurisdictionID",
    "TreatmentType": "TreatmentTypeID",
    "Collection": "CollectionID",
    "EventType": "EventTypeID",
    "TreatedTarget": "TreatedTargetID",
    "TreatmentSummary": "TreatmentSummaryID",
}

# Every table in the schema, in foreign-key topological order: a table's
# parents appear before it so Parquet files can be loaded (and foreign keys
# enforced) without violating referential integrity.
TABLE_LOAD_ORDER: tuple[str, ...] = (
    "Realm",
    "RepositoryType",
    "CollectionType",
    "Jurisdiction",
    "TreatmentType",
    "Repository",
    "Collection",
    "EventType",
    "Target",
    "TargetAka",
    "ExcludedTargets",
    "UserDefinedField",
    "ConfigEntryHistory",
    "EventStage",
    "CandidateStage",
    "HeaderStage",
    "TreatedTarget",
    "TreatmentSummary",
)

# ----------------------------------------------------------------------
# SQL (imported from azrael.core.sql_queries)
# ----------------------------------------------------------------------

_EVENT_CONTEXT_SQL = EVENT_CONTEXT_SQL
_CANDIDATE_CONTEXT_SQL = CANDIDATE_CONTEXT_SQL
_TARGET_EVENT_SQL = TARGET_EVENT_SQL
_STAGED_CANDIDATE_BASE_SQL = STAGED_CANDIDATE_BASE_SQL
_LEDGER_EXCLUSION_SQL = LEDGER_EXCLUSION_SQL
_STAGED_CANDIDATE_ORDER_SQL = STAGED_CANDIDATE_ORDER_SQL
_TREATMENT_CANDIDATE_SQL = TREATMENT_CANDIDATE_SQL
_STAGED_CANDIDATE_SQL = STAGED_CANDIDATE_SQL
_CUSTODIAN_REVIEW_SQL = CUSTODIAN_REVIEW_SQL
_TREATED_HEADER_SQL = TREATED_HEADER_SQL
_TREATED_DATA_SUMMARY_SQL = TREATED_DATA_SUMMARY_SQL
_UPDATE_LATEST_EVENTS_SQL = render_update_latest_events(_dialect)
_STAGE_CANDIDATE_SQL = render_stage_candidate(_dialect)
_INSERT_EVENT_SQL = render_insert_event(_dialect)
_UPDATE_EVENT_SQL = render_update_event(_dialect)

_UPSERT_TARGET_SQL = """
INSERT INTO Target (
    TargetID,
    Name
)
VALUES (
    $TargetID,
    COALESCE($Name, $TargetID)
)
ON CONFLICT(TargetID) DO UPDATE SET
    Name = CASE
        WHEN NULLIF(TRIM($Name), '') IS NOT NULL THEN $Name
        ELSE COALESCE(NULLIF(TRIM(Target.Name), ''), $TargetID)
    END
"""

_UPSERT_TARGET_PARAMS = ("TargetID", "Name")

_STAGE_CANDIDATE_PARAMS = (
    "TargetID",
    "RepositoryID",
    "CollectionID",
    "JurisdictionID",
    "SourceOfCollection",
    "SourceQueryKey",
    "SourceQueryStartDate",
    "SourceQueryEndDate",
    "NumberOfRecords",
    "QueryDate",
    "_StageRunID",
    "_RealmID",
)

_EVENT_PARAMS = (
    "TargetID",
    "Name",
    "EventTypeID",
    "SourceOfCollection",
    "SourceCollectionKey",
    "SourceCollectionDate",
    "QueryDate",
)


# ----------------------------------------------------------------------
# Row / result wrappers
# ----------------------------------------------------------------------


class _Row:
    """Tuple row with positional and name access, mirroring :class:`sqlite3.Row`.

    Supports ``row[i]``, ``row["name"]``, ``len(row)``, iteration over values,
    ``keys()``, and ``dict(row)`` (via the mapping protocol), which is what the
    store's row-to-dict conversions and the CSV exporter rely on.
    """

    __slots__ = ("_columns", "_values")

    def __init__(self, columns: tuple[str, ...], values: tuple[Any, ...]) -> None:
        self._columns = columns
        self._values = values

    def __getitem__(self, key: Any) -> Any:
        if isinstance(key, str):
            return self._values[self._columns.index(key)]
        return self._values[key]

    def keys(self) -> tuple[str, ...]:
        return self._columns

    def __iter__(self) -> Iterator[Any]:
        return iter(self._values)

    def __len__(self) -> int:
        return len(self._values)

    def __repr__(self) -> str:
        return f"_Row({dict(zip(self._columns, self._values))!r})"


class _SessionResult:
    """Fetch interface over the session's last result, yielding :class:`_Row`.

    DuckDB keeps a single pending result per connection, so the wrapper reads
    through to the connection immediately; this matches every call site in the
    store, which chains ``execute(...).fetchone()`` / ``.fetchall()``.
    """

    __slots__ = ("_columns", "_description", "_session")

    def __init__(
        self,
        session: _ParquetSession,
        columns: tuple[str, ...],
        description: Any,
    ) -> None:
        self._session = session
        self._columns = columns
        self._description = description

    def fetchone(self) -> _Row | None:
        row = self._session._conn.fetchone()
        return _Row(self._columns, row) if row is not None else None

    def fetchall(self) -> list[_Row]:
        return [_Row(self._columns, row) for row in self._session._conn.fetchall()]

    def fetchmany(self, size: int | None = None) -> list[_Row]:
        rows = (
            self._session._conn.fetchmany(size)
            if size is not None
            else self._session._conn.fetchmany()
        )
        return [_Row(self._columns, row) for row in rows]

    def __iter__(self) -> Iterator[_Row]:
        return iter(self.fetchall())

    @property
    def description(self) -> Any:
        return self._description


# ----------------------------------------------------------------------
# Parquet-backed session
# ----------------------------------------------------------------------


def _resource_text(resource_name: str) -> str:
    return resources.files(SQL_PACKAGE).joinpath(resource_name).read_text(encoding="utf-8")


# ----------------------------------------------------------------------
# Dirty-table tracking
# ----------------------------------------------------------------------

# DuckDB's own parser splits and classifies statements (``extract_statements``
# handles string literals, comments, and multi-statement scripts), so dirty
# detection never depends on hand-rolled SQL splitting.  Write statement types
# map to the tables they touch; a write whose target cannot be extracted, or a
# statement type that cannot be classified, conservatively marks every table
# dirty, so a parser gap can only cost a redundant fingerprint scan, never a
# missed write-back.
_WRITE_STATEMENT_TYPES = frozenset(
    {
        StatementType.INSERT,
        StatementType.UPDATE,
        StatementType.DELETE,
        StatementType.CREATE,
        StatementType.DROP,
        StatementType.ALTER,
        StatementType.MERGE_INTO,
    }
)

# Statement types that never modify table data.  Anything outside both sets
# (e.g. PREPARE/EXECUTE of an unknown statement, INVALID, MULTI) is treated
# conservatively.
_READ_ONLY_STATEMENT_TYPES = frozenset(
    {
        StatementType.SELECT,
        StatementType.EXPLAIN,
        StatementType.TRANSACTION,
        StatementType.PRAGMA,
        StatementType.SET,
        StatementType.VARIABLE_SET,
        StatementType.EXPORT,
        StatementType.VACUUM,
        StatementType.ANALYZE,
        StatementType.LOAD,
        StatementType.RELATION,
        StatementType.EXTENSION,
        StatementType.LOGICAL_PLAN,
        StatementType.ATTACH,
        StatementType.DETACH,
        StatementType.COPY_DATABASE,
        StatementType.CALL,
    }
)

# Target extraction per write statement type.  ``findall`` over the whole
# statement is deliberately a superset: a keyword inside a string literal or
# comment can only add a spurious (harmless) dirty table, never hide a real
# one.  DuckDB classifies ``TRUNCATE`` as DELETE.
_INSERT_TARGET_RE = re.compile(
    r"\bINSERT\s+(?:OR\s+(?:ROLLBACK|ABORT|REPLACE|IGNORE)\s+)?"
    r"INTO\s+(?:IF\s+NOT\s+EXISTS\s+)?([A-Za-z_][A-Za-z0-9_]*)",
    re.IGNORECASE,
)
_UPDATE_TARGET_RE = re.compile(r"\bUPDATE\s+([A-Za-z_][A-Za-z0-9_]*)", re.IGNORECASE)
_DELETE_TARGET_RE = re.compile(
    r"\bDELETE\s+FROM\s+(?:IF\s+EXISTS\s+)?([A-Za-z_][A-Za-z0-9_]*)", re.IGNORECASE
)
_TRUNCATE_TARGET_RE = re.compile(
    r"\bTRUNCATE\s+(?:TABLE\s+)?([A-Za-z_][A-Za-z0-9_]*)", re.IGNORECASE
)
_CREATE_TABLE_RE = re.compile(
    r"\bCREATE\s+(?:OR\s+REPLACE\s+)?(?:TEMP|TEMPORARY\s+)?"
    r"TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?([A-Za-z_][A-Za-z0-9_]*)",
    re.IGNORECASE,
)
_DROP_TABLE_RE = re.compile(
    r"\bDROP\s+TABLE\s+(?:IF\s+EXISTS\s+)?([A-Za-z_][A-Za-z0-9_]*)", re.IGNORECASE
)
_ALTER_TABLE_RE = re.compile(
    r"\bALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?([A-Za-z_][A-Za-z0-9_]*)", re.IGNORECASE
)
_MERGE_TARGET_RE = re.compile(
    r"\bMERGE\s+INTO\s+([A-Za-z_][A-Za-z0-9_]*)", re.IGNORECASE
)

# ``COPY <table> FROM`` writes; ``COPY ... TO`` reads.  COPY never reaches the
# session wrapper today (write-back stages via the raw connection), so this is
# defensive only; an unrecognised COPY shape marks every table dirty.
_COPY_FROM_RE = re.compile(
    r"^COPY\s+([A-Za-z_][A-Za-z0-9_]*)\s+FROM\b", re.IGNORECASE
)
_COPY_TO_RE = re.compile(r"^COPY\s+\S+\s+TO\b", re.IGNORECASE)


def _write_targets(statement_type: StatementType, query: str) -> tuple[str, ...]:
    """Table names touched by a write statement, or ``()`` if extraction fails."""
    if statement_type is StatementType.INSERT:
        return tuple(_INSERT_TARGET_RE.findall(query))
    if statement_type is StatementType.UPDATE:
        return tuple(_UPDATE_TARGET_RE.findall(query))
    if statement_type is StatementType.DELETE:
        return tuple(_DELETE_TARGET_RE.findall(query)) + tuple(
            _TRUNCATE_TARGET_RE.findall(query)
        )
    if statement_type is StatementType.CREATE:
        return tuple(_CREATE_TABLE_RE.findall(query))
    if statement_type is StatementType.DROP:
        return tuple(_DROP_TABLE_RE.findall(query))
    if statement_type is StatementType.ALTER:
        return tuple(_ALTER_TABLE_RE.findall(query))
    if statement_type is StatementType.MERGE_INTO:
        return tuple(_MERGE_TARGET_RE.findall(query))
    return ()


def _sql_path(path: Path) -> str:
    """Quote a filesystem path for interpolation into a DuckDB SQL string."""
    return str(path).replace("'", "''")


class _ParquetSession:
    """A DuckDB session over an in-memory database backed by Parquet files.

    :meth:`open` rebuilds the schema, loads every ``*.parquet`` file in foreign
    key order, snapshots each table for dirty detection, and begins an explicit
    transaction so the caller owns commit/rollback.  :meth:`commit` commits the
    transaction and then rewrites the Parquet file for every table whose
    contents changed (via a ``.tmp`` file and an atomic rename), followed by the
    manifest.  :meth:`rollback` -- or :meth:`close` without a commit -- discards
    the transaction and leaves the on-disk state untouched.
    """

    def __init__(self, data_dir: Path) -> None:
        self._data_dir = Path(data_dir)
        self._conn: duckdb.DuckDBPyConnection | None = None
        self._allocators: dict[str, int] = {}
        self._snapshots: dict[str, tuple[int, str]] = {}
        self._row_counts: dict[str, int] = {}
        self._dirty: set[str] = set()
        self._fingerprint_sql: dict[str, str] = {}
        self._in_transaction = False
        self._closed = False

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def open(self) -> _ParquetSession:
        self._data_dir.mkdir(parents=True, exist_ok=True)
        self._conn = duckdb.connect()
        self._conn.execute(_resource_text(SCHEMA_RESOURCE))
        self._load_parquet()
        self._snapshot()
        self._conn.execute("BEGIN TRANSACTION")
        self._in_transaction = True
        return self

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._conn is None:
            return
        try:
            if self._in_transaction:
                self._conn.execute("ROLLBACK")
                self._in_transaction = False
        finally:
            self._conn.close()
            self._conn = None

    # ------------------------------------------------------------------
    # Query interface (mirrors the slice of sqlite3.Connection the store uses)
    # ------------------------------------------------------------------

    def execute(self, sql: str, params: Any = None) -> _SessionResult:
        assert self._conn is not None, "session is closed"
        self._note_writes(sql)
        if params is None:
            self._conn.execute(sql)
        else:
            self._conn.execute(sql, params)
        description = self._conn.description
        columns = tuple(entry[0] for entry in description) if description else ()
        return _SessionResult(self, columns, description)

    def executescript(self, sql: str) -> None:
        assert self._conn is not None, "session is closed"
        self._note_writes(sql)
        self._conn.execute(sql)

    def executemany(self, sql: str, rows: Sequence[Any]) -> None:
        assert self._conn is not None, "session is closed"
        self._note_writes(sql)
        self._conn.executemany(sql, rows)

    def commit(self) -> None:
        assert self._conn is not None, "session is closed"
        if self._in_transaction:
            self._conn.execute("COMMIT")
            self._in_transaction = False
        # Write Parquet only after the transaction has committed: a failed
        # COMMIT must leave the on-disk state untouched so the next session
        # never loads changes that were rolled back.
        self._write_back()
        # Begin a fresh commit cycle so callers may commit more than once per
        # session (e.g. recreate_database runs several seed functions and each
        # one commits). _write_back refreshed the dirty tables' snapshots and
        # cleared the dirty set, so dirty detection stays accurate for every
        # subsequent cycle without rescanning untouched tables.
        self._conn.execute("BEGIN TRANSACTION")
        self._in_transaction = True

    def rollback(self) -> None:
        assert self._conn is not None, "session is closed"
        if self._in_transaction:
            self._conn.execute("ROLLBACK")
            self._in_transaction = False
        self._dirty.clear()

    # ------------------------------------------------------------------
    # Surrogate ID allocation
    # ------------------------------------------------------------------

    def allocate(self, table: str) -> int:
        """Return the next surrogate ID for *table*, seeding from ``MAX(id)``."""
        assert self._conn is not None, "session is closed"
        if table not in self._allocators:
            id_column = AUTO_INCREMENT_ID_COLUMNS[table]
            row = self._conn.execute(
                f"SELECT COALESCE(MAX({id_column}), 0) FROM {table}"
            ).fetchone()
            self._allocators[table] = int(row[0]) + 1
        value = self._allocators[table]
        self._allocators[table] = value + 1
        return value

    # ------------------------------------------------------------------
    # Parquet load / write-back
    # ------------------------------------------------------------------

    def _load_parquet(self) -> None:
        assert self._conn is not None
        for table in TABLE_LOAD_ORDER:
            path = self._data_dir / f"{table}.parquet"
            if not path.exists():
                continue
            self._conn.execute(
                f"INSERT INTO {table} BY NAME "
                f"SELECT * FROM read_parquet('{_sql_path(path)}')"
            )

    def _snapshot(self) -> None:
        assert self._conn is not None
        self._snapshots = {}
        self._row_counts = {}
        self._dirty.clear()
        for table in TABLE_LOAD_ORDER:
            fingerprint = self._table_fingerprint(table)
            self._snapshots[table] = fingerprint
            self._row_counts[table] = fingerprint[0]

    def _table_fingerprint(self, table: str) -> tuple[int, str]:
        """Order-independent content fingerprint of *table*, computed in DuckDB.

        The fingerprint is the pair ``(row_count, sha256)`` where the hash
        covers the sorted, length-prefixed encoding of every row.  Each row is
        encoded as ``length(row_text)::VARCHAR || ':' || row_text`` and each
        column as ``length(value)::VARCHAR || ':' || value`` (``'-1'`` for
        NULL), so the mapping from row multiset to hash is injective: NULL and
        the empty string stay distinct, and values containing the separators
        cannot forge another column's or row's boundary.  Two sessions that
        load and re-commit identical data produce identical fingerprints,
        which is what lets :meth:`commit` skip unchanged tables.

        All work happens inside DuckDB -- no rows are materialized in Python
        -- and the per-table SQL is built once per session and cached.  Cost
        is O(rows) per dirty table per commit; see the module docstring for
        the data-minimization assumption this relies on.
        """
        assert self._conn is not None
        sql = self._fingerprint_sql.get(table)
        if sql is None:
            columns = tuple(
                row[0]
                for row in self._conn.execute(
                    "SELECT column_name FROM duckdb_columns() "
                    "WHERE table_name = ? AND schema_name = 'main' "
                    "ORDER BY column_index",
                    [table],
                ).fetchall()
            )
            column_exprs = ", '|', ".join(
                f"""coalesce(length("{column}"::VARCHAR)::VARCHAR, '-1')"""
                f""" || ':' || coalesce("{column}"::VARCHAR, '')"""
                for column in columns
            )
            sql = (
                "SELECT count(*), "
                "coalesce(sha256(string_agg(encoded, '' ORDER BY encoded)), '') "
                "FROM (SELECT length(row_text)::VARCHAR || ':' || row_text AS encoded "
                f"FROM (SELECT concat({column_exprs}) AS row_text FROM {table}))"
            )
            self._fingerprint_sql[table] = sql
        row = self._conn.execute(sql).fetchone()
        return (int(row[0]), row[1] or "")

    def _note_writes(self, sql: str) -> None:
        """Record the tables *sql* writes so commit can skip untouched tables.

        DuckDB's own parser splits and classifies the statement(s).  A write
        whose target cannot be extracted, or a statement type that cannot be
        classified, marks every table dirty: a parser gap can only cost a
        redundant fingerprint scan, never a missed write-back.
        """
        try:
            statements = duckdb.extract_statements(sql)
        except duckdb.Error:
            self._dirty.update(TABLE_LOAD_ORDER)
            return
        for statement in statements:
            kind = statement.type
            if kind in _WRITE_STATEMENT_TYPES:
                targets = _write_targets(kind, statement.query)
                self._dirty.update(targets or TABLE_LOAD_ORDER)
            elif kind is StatementType.COPY:
                match = _COPY_FROM_RE.match(statement.query)
                if match:
                    self._dirty.add(match.group(1))
                elif not _COPY_TO_RE.match(statement.query):
                    self._dirty.update(TABLE_LOAD_ORDER)
            elif kind not in _READ_ONLY_STATEMENT_TYPES:
                self._dirty.update(TABLE_LOAD_ORDER)

    def _write_back(self) -> None:
        assert self._conn is not None
        tmp_dir = self._data_dir / TEMP_DIR_NAME
        tmp_dir.mkdir(parents=True, exist_ok=True)

        # Two-phase write-back: stage every dirty table to a temp file before
        # renaming any of them into place, so a staging failure (disk full,
        # I/O error, OOM) leaves the on-disk state untouched instead of mixing
        # new and old table files. Each rename is atomic per file; a crash
        # between renames is the residual window. Staged temp files are
        # discarded on any failure.  Tables that were never written are
        # skipped entirely -- their loaded Parquet file and snapshot baseline
        # already agree.
        staged: list[tuple[Path, Path]] = []
        fingerprints: dict[str, tuple[int, str]] = {}
        try:
            for table in TABLE_LOAD_ORDER:
                if table not in self._dirty:
                    continue
                fingerprint = self._table_fingerprint(table)
                fingerprints[table] = fingerprint
                self._row_counts[table] = fingerprint[0]
                if fingerprint == self._snapshots.get(table):
                    continue
                tmp_path = tmp_dir / f"{table}.parquet.{uuid.uuid4().hex}"
                self._conn.execute(
                    f"COPY {table} TO '{_sql_path(tmp_path)}' (FORMAT PARQUET)"
                )
                staged.append((tmp_path, self._data_dir / f"{table}.parquet"))
            for tmp_path, final_path in staged:
                os.replace(tmp_path, final_path)
        except BaseException:
            for tmp_path, _ in staged:
                with suppress(OSError):
                    tmp_path.unlink(missing_ok=True)
            raise

        # Refresh the dirty tables' baselines: written tables now match disk
        # and net-zero tables (e.g. insert-then-delete) keep an equal
        # snapshot.  Untouched tables keep the baseline taken when their
        # Parquet file was loaded.
        self._snapshots.update(fingerprints)
        self._dirty.clear()

        self._write_manifest()

    def _write_manifest(self) -> None:
        assert self._conn is not None
        tmp_dir = self._data_dir / TEMP_DIR_NAME
        tmp_dir.mkdir(parents=True, exist_ok=True)
        manifest = {
            "committed_at": date.today().isoformat(),
            "tables": {
                table: {
                    "rows": self._row_counts.get(table, 0),
                    "file": f"{table}.parquet",
                }
                for table in TABLE_LOAD_ORDER
            },
        }
        tmp_path = tmp_dir / f"{MANIFEST_NAME}.{uuid.uuid4().hex}"
        tmp_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        os.replace(tmp_path, self._data_dir / MANIFEST_NAME)


# ----------------------------------------------------------------------
# Shared persistence primitives
# ----------------------------------------------------------------------


def _named_params(
    rows: Sequence[dict[str, Any]],
    param_names: tuple[str, ...],
) -> list[dict[str, Any]]:
    """Project each row dict onto exactly *param_names*.

    DuckDB rejects named-parameter bindings whose dict carries extra keys (SQLite
    silently ignores them), and the store hands whole provider rows to
    ``executemany``.  Projecting onto the SQL's parameters keeps the batch
    bindings valid while preserving the defensive ``row.get`` semantics.
    """
    return [{name: row.get(name) for name in param_names} for row in rows]


def upsert_target_id_name(
    conn: _ParquetSession,
    data: list[dict[str, Any]],
) -> None:
    """Insert or refresh ``Target`` rows.

    Blank/missing names become ``NULL`` so they can never clobber a known
    ``Target.Name``. ``Target.Name`` is NOT NULL, so a brand-new target with no
    usable name falls back to its TargetID (matching the downstream
    ``COALESCE(name, TargetID)`` header behaviour).
    """
    normalized = [
        {
            **row,
            "TargetID": normalize_target_id(row["TargetID"]),
            "Name": null_if_blank(row.get("Name")),
        }
        for row in data
    ]
    conn.executemany(_UPSERT_TARGET_SQL, _named_params(normalized, _UPSERT_TARGET_PARAMS))


def create_and_get_key(
    conn: _ParquetSession,
    table: str,
    columns: tuple[str, ...],
    values: tuple[Any, ...],
    key_columns: tuple[str, ...] | None = None,
) -> Any:
    validate_identifiers(table, columns + (key_columns if key_columns else ()))

    if len(values) != len(columns):
        raise ValueError(
            f"Insert into {table!r} got {len(values)} value(s) for {len(columns)} column(s)."
        )

    # DuckDB has no AUTOINCREMENT/rowid: when the table owns a surrogate ID and
    # the caller did not supply it, allocate one in Python and prepend it.
    id_column = AUTO_INCREMENT_ID_COLUMNS.get(table)
    allocated_id: int | None = None
    if id_column is not None and id_column not in columns:
        allocated_id = conn.allocate(table)
        columns = (id_column,) + tuple(columns)
        values = (allocated_id,) + tuple(values)

    placeholders = ", ".join("?" for _ in values)
    column_list = ", ".join(columns)

    conn.execute(
        f"""
        INSERT INTO {table} ({column_list})
        VALUES ({placeholders})
        """,
        values,
    )

    if key_columns is None:
        if allocated_id is not None:
            return allocated_id
        raise ValueError(
            f"Cannot resolve a key for table {table!r} without key_columns: "
            f"DuckDB has no rowid to fall back on."
        )

    if all(column in columns for column in key_columns):
        key = tuple(values[columns.index(column)] for column in key_columns)
        return key[0] if len(key) == 1 else key

    raise ValueError(
        f"Cannot resolve key_columns {key_columns!r} for table {table!r} "
        f"from inserted columns {columns!r}."
    )


def get_or_create_by_lookup(
    conn: _ParquetSession,
    table: str,
    key_columns: tuple[str, ...],
    lookup_columns: tuple[str, ...],
    lookup_values: tuple[Any, ...],
    insert_columns: tuple[str, ...],
    insert_values: tuple[Any, ...],
) -> Any:
    existing_key = get_by_lookup(
        conn,
        _dialect,
        table,
        key_columns,
        lookup_columns,
        lookup_values,
    )

    if existing_key is not None:
        return existing_key

    return create_and_get_key(
        conn,
        table,
        insert_columns,
        insert_values,
        key_columns=key_columns,
    )


# ----------------------------------------------------------------------
# Event helpers
# ----------------------------------------------------------------------


def _chunk(values: Sequence[str], size: int = _TARGET_ID_CHUNK_SIZE) -> Iterator[Sequence[str]]:
    for start in range(0, len(values), size):
        yield values[start : start + size]


def _canonical_target_names(
    conn: _ParquetSession,
    target_ids: Sequence[str],
) -> dict[str, str]:
    """Resolve TargetID -> trimmed Target.Name, omitting blank/missing names.

    Mirrors the blank-guard used by :func:`upsert_target_id_name` so callers can
    distinguish a real name from a blank one that must fall back to the TargetID.
    """
    unique_ids = sorted({target_id for target_id in target_ids if target_id})
    names: dict[str, str] = {}

    for chunk in _chunk(unique_ids):
        placeholders = ",".join("?" * len(chunk))
        rows = conn.execute(
            f"""
            SELECT TargetID, TRIM(Name) AS Name
            FROM Target
            WHERE TargetID IN ({placeholders})
              AND NULLIF(TRIM(Name), '') IS NOT NULL
            """,
            chunk,
        ).fetchall()
        names.update({row["TargetID"]: row["Name"] for row in rows})

    return names


def _is_valid_iso_date(value: Any) -> bool:
    if not isinstance(value, str) or not value.strip():
        return False
    try:
        date.fromisoformat(value.strip())
        return True
    except ValueError:
        return False


def _parse_valid_event_type_id(value: Any, valid_ids: set[int]) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed in valid_ids else None


def _is_populated(value: Any) -> bool:
    if value is None:
        return False
    return bool(value.strip()) if isinstance(value, str) else True


def _stage_required_columns(conn: _ParquetSession) -> set[str]:
    """Return the EventStage columns the live schema declares NOT NULL.

    Reading the contract from the table (rather than duplicating it here) keeps
    the guard aligned with the schema, so a row that cannot satisfy NOT NULL is
    dropped up front with a named diagnostic instead of aborting the whole
    executemany with an opaque constraint error.  DuckDB exposes the nullability
    flag through ``DESCRIBE`` (column 2 is ``'NO'`` for NOT NULL columns).
    """
    return {row[0] for row in conn.execute("DESCRIBE EventStage").fetchall() if row[2] == "NO"}


def _missing_required_columns(
    row: dict[str, Any],
    required_columns: set[str],
) -> list[str]:
    return [
        column
        for column in sorted(required_columns)
        if not _is_populated(row.get(column))
    ]


def _filter_event_rows(
    conn: _ParquetSession,
    results: list[EventRow],
) -> list[EventRow]:
    """Validate raw provider rows, dropping any that cannot be staged."""
    valid_event_type_ids = {
        row[0] for row in conn.execute("SELECT EventTypeID FROM EventType").fetchall()
    }

    valid_results: list[EventRow] = []
    blank_name_ids: list[str] = []
    for row in results:
        target_id = normalize_target_id(row.get("TargetID"))
        if not target_id:
            logger.warning("Skipping event row with blank TargetID: %r", row)
            continue

        event_type_id = _parse_valid_event_type_id(
            row.get("EventTypeID"), valid_event_type_ids
        )
        if event_type_id is None:
            logger.warning(
                "Skipping event row for TargetID=%r with unknown or invalid EventTypeID=%r",
                target_id,
                row.get("EventTypeID"),
            )
            continue

        if not _is_valid_iso_date(row.get("SourceCollectionDate")) or not _is_valid_iso_date(
            row.get("QueryDate")
        ):
            logger.warning(
                "Skipping event row for TargetID=%r with invalid date(s): "
                "SourceCollectionDate=%r, QueryDate=%r",
                target_id,
                row.get("SourceCollectionDate"),
                row.get("QueryDate"),
            )
            continue

        if not null_if_blank(row.get("Name")):
            blank_name_ids.append(target_id)

        valid_results.append(
            {
                **row,
                "TargetID": target_id,
                "Name": null_if_blank(row.get("Name")),
                "EventTypeID": event_type_id,
                "SourceOfCollection": row.get("SourceOfCollection"),
                "SourceCollectionKey": row.get("SourceCollectionKey"),
                "SourceCollectionDate": row.get("SourceCollectionDate"),
                "QueryDate": row.get("QueryDate"),
            }
        )

    if blank_name_ids:
        logger.warning(
            "Event batch contained %d row(s) without a usable Name; existing "
            "Target.Name values preserved: %s",
            len(blank_name_ids),
            ", ".join(blank_name_ids[:20]),
        )

    return valid_results


def _insert_events(conn: _ParquetSession, data: list[EventRow]) -> None:
    required_columns = _stage_required_columns(conn)

    deduped: dict[tuple[str, Any], dict[str, Any]] = {}
    for row in data:
        target_id = normalize_target_id(row.get("TargetID"))
        event_type_id = row.get("EventTypeID")

        missing_columns = _missing_required_columns(
            {**row, "TargetID": target_id},
            required_columns,
        )
        if missing_columns:
            logger.warning(
                "Skipping event row for TargetID=%r with EventTypeID=%r: required "
                "EventStage column(s) %s are missing or blank.",
                target_id,
                event_type_id,
                ", ".join(missing_columns),
            )
            continue

        key = (target_id or "", event_type_id)
        normalized_row = {
            **row,
            "TargetID": target_id,
            "Name": null_if_blank(row.get("Name")),
            "SourceOfCollection": row.get("SourceOfCollection"),
            "SourceCollectionKey": row.get("SourceCollectionKey"),
            "SourceCollectionDate": row.get("SourceCollectionDate"),
            "QueryDate": row.get("QueryDate"),
        }
        existing = deduped.get(key)
        if existing is None or (
            normalized_row["SourceCollectionDate"] or "",
            str(normalized_row.get("SourceCollectionKey") or ""),
        ) >= (
            existing["SourceCollectionDate"] or "",
            str(existing.get("SourceCollectionKey") or ""),
        ):
            deduped[key] = normalized_row

    to_insert: list[dict[str, Any]] = []
    to_update: list[dict[str, Any]] = []

    for (target_id, event_type_id), row in deduped.items():
        existing_row = conn.execute(
            """
            SELECT SourceCollectionDate, SourceCollectionKey
            FROM EventStage
            WHERE TargetID = ? AND EventTypeID = ?
            """,
            (target_id, event_type_id),
        ).fetchone()

        if existing_row is None:
            to_insert.append(row)
            continue

        existing_key = (
            existing_row["SourceCollectionDate"] or "",
            str(existing_row["SourceCollectionKey"] or ""),
        )
        incoming_key = (
            row["SourceCollectionDate"] or "",
            str(row.get("SourceCollectionKey") or ""),
        )
        if incoming_key >= existing_key:
            to_update.append(row)

    if to_insert:
        conn.executemany(_INSERT_EVENT_SQL, _named_params(to_insert, _EVENT_PARAMS))

    if to_update:
        conn.executemany(_UPDATE_EVENT_SQL, _named_params(to_update, _EVENT_PARAMS))


def _update_latest_events(conn: _ParquetSession) -> None:
    conn.execute(_UPDATE_LATEST_EVENTS_SQL)


# ----------------------------------------------------------------------
# Store
# ----------------------------------------------------------------------


class DuckDbParquetStore:
    """DuckDB + Parquet :class:`~azrael.core.storage.AzraelStore` implementation.

    The data directory holds one Parquet file per table plus a ``manifest.json``
    describing the last committed state.  Every operation opens a fresh
    in-memory DuckDB session (see :meth:`connect`), so the store is safe to use
    from short-lived scripts; persistence happens only on :meth:`commit`.
    """

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = Path(data_dir)

    @property
    def location(self) -> Path:
        """Filesystem path the store persists to (the Parquet data directory)."""
        return self.data_dir

    def exists(self) -> bool:
        """True when at least one committed Parquet table exists in the data dir."""
        return self.data_dir.exists() and any(self.data_dir.glob("*.parquet"))

    # ------------------------------------------------------------------
    # Connection / schema
    # ------------------------------------------------------------------

    @contextmanager
    def connect(self) -> Iterator[_ParquetSession]:
        """Yield an open :class:`_ParquetSession`; the caller owns the transaction.

        Mirrors :meth:`SqliteAzraelStore.connect`: this context manager never
        commits or rolls back on the caller's behalf, so batching and
        transaction boundaries stay with the caller.  Closing a session without
        a commit discards its transaction and leaves the Parquet files alone.
        """
        session = _ParquetSession(self.data_dir)
        session.open()
        try:
            yield session
        finally:
            session.close()

    def schema_sql(self) -> str:
        """DDL for the bundled schema, read from package resources."""
        return _resource_text(SCHEMA_RESOURCE)

    def reference_seed_sql(self) -> str:
        """Reference-data DML (repository/collection/treatment/jurisdiction types)."""
        return _resource_text(REFERENCE_SEED_RESOURCE)

    def initialise(self) -> None:
        """Wipe any committed Parquet state, then apply schema + reference seed data.

        Use once on a fresh data directory.  The schema is rebuilt in-memory by
        :meth:`connect`; wiping the Parquet files first guarantees the seed data
        lands on an empty database rather than colliding with a previous run.
        """
        self._wipe()
        with self.connect() as session:
            session.executescript(self.reference_seed_sql())
            session.commit()

    def _wipe(self) -> None:
        """Remove committed Parquet files, the manifest, and any temp artifacts."""
        if self.data_dir.exists():
            for path in self.data_dir.glob("*.parquet"):
                path.unlink()
            manifest = self.data_dir / MANIFEST_NAME
            if manifest.exists():
                manifest.unlink()
        tmp_dir = self.data_dir / TEMP_DIR_NAME
        if tmp_dir.exists():
            shutil.rmtree(tmp_dir)

    # ------------------------------------------------------------------
    # Staging lifecycle
    # ------------------------------------------------------------------

    def clear_stage(self, realm_id: int | None = None) -> None:
        with self.connect() as session:
            if realm_id is not None:
                session.execute(
                    """
                    DELETE FROM EventStage
                    WHERE EventTypeID IN (
                        SELECT et.EventTypeID
                        FROM EventType et
                        INNER JOIN Collection c ON et.CollectionID = c.CollectionID
                        INNER JOIN Repository r ON c.RepositoryID = r.RepositoryID
                        WHERE r.RealmID = ?
                    )
                    """,
                    (realm_id,),
                )
                session.execute(
                    """
                    DELETE FROM CandidateStage
                    WHERE RepositoryID IN (
                        SELECT RepositoryID FROM Repository WHERE RealmID = ?
                    )
                    """,
                    (realm_id,),
                )
                session.execute(
                    "DELETE FROM HeaderStage WHERE RealmID = ?",
                    (realm_id,),
                )
            else:
                session.execute("DELETE FROM EventStage")
                session.execute("DELETE FROM CandidateStage")
                session.execute("DELETE FROM HeaderStage")
            session.commit()

        logger.info(
            "Cleared staging tables (EventStage, CandidateStage, HeaderStage) %s.",
            f"for RealmID={realm_id}" if realm_id is not None else "for all realms",
        )

    # ------------------------------------------------------------------
    # Events
    # ------------------------------------------------------------------

    def get_event_contexts(self) -> list[tuple[str, EventContext]]:
        with self.connect() as session:
            rows = session.execute(_EVENT_CONTEXT_SQL).fetchall()

        return [
            (
                row["TargetEventScript"],
                EventContext(
                    EventTypeID=row["EventTypeID"],
                    EventTypeName=row["EventTypeName"],
                    CollectionID=row["CollectionID"],
                    CollectionName=row["CollectionName"],
                    RepositoryID=row["RepositoryID"],
                    RepositoryName=row["RepositoryName"],
                    JurisdictionID=row["JurisdictionID"],
                    JurisdictionName=row["JurisdictionName"],
                    RealmID=row["RealmID"],
                    RealmName=row["RealmName"],
                ),
            )
            for row in rows
        ]

    def save_events(self, events: list[EventRow]) -> None:
        if not events:
            return

        with self.connect() as session:
            accepted = _filter_event_rows(session, events)
            if not accepted:
                return
            upsert_target_id_name(session, accepted)
            _insert_events(session, accepted)
            _update_latest_events(session)
            session.commit()

        logger.debug("Saved %d event row(s).", len(accepted))

    def get_target_events(self) -> list[TargetEvent]:
        with self.connect() as session:
            rows = session.execute(_TARGET_EVENT_SQL).fetchall()

        return [
            TargetEvent(
                **{**dict(row), "TargetID": normalize_target_id(row["TargetID"])},
            )
            for row in rows
        ]

    # ------------------------------------------------------------------
    # Reference data
    # ------------------------------------------------------------------

    def get_target_aka(self) -> list[AkaRelationship]:
        with self.connect() as session:
            rows = session.execute(
                "SELECT TargetID1, TargetID2 FROM TargetAka"
            ).fetchall()

        return [
            AkaRelationship(
                TargetID1=normalize_target_id(row["TargetID1"]),
                TargetID2=normalize_target_id(row["TargetID2"]),
            )
            for row in rows
        ]

    def get_excluded_target_ids(self) -> set[str]:
        with self.connect() as session:
            rows = session.execute("SELECT TargetID FROM ExcludedTargets").fetchall()

        return {normalize_target_id(row["TargetID"]) for row in rows}

    # ------------------------------------------------------------------
    # Candidates
    # ------------------------------------------------------------------

    def get_candidate_contexts(
        self, realm_id: int
    ) -> list[tuple[str, CandidateContext]]:
        with self.connect() as session:
            rows = session.execute(_CANDIDATE_CONTEXT_SQL, (realm_id,)).fetchall()

        return [
            (
                row["TreatmentCandidateScript"],
                CandidateContext(
                    RepositoryID=row["RepositoryID"],
                    RepositoryName=row["RepositoryName"],
                    CollectionID=row["CollectionID"],
                    CollectionName=row["CollectionName"],
                    JurisdictionID=row["JurisdictionID"],
                    JurisdictionName=row["JurisdictionName"],
                    RealmID=row["RealmID"],
                    RealmName=row["RealmName"],
                ),
            )
            for row in rows
            if row["TreatmentCandidateScript"]
        ]

    def stage_candidates(
        self, rows: list[CandidateRow], realm_id: int, stage_run_id: str
    ) -> None:
        """Stage candidate rows for review, creating any ``Target`` they name.

        ``CandidateStage.TargetID`` carries a foreign key to ``Target``, so every
        staged target must already exist.  Mirroring :meth:`save_events`, the
        batch's target IDs are upserted first: a candidate script that surfaces a
        brand-new target stages normally instead of aborting the whole batch with
        an opaque constraint error.

        A row repeating the ``(TargetID, RepositoryID, CollectionID,
        JurisdictionID)`` quadruple of an earlier row in the same batch is
        dropped with a warning (the first occurrence wins), so a duplicate can
        never abort the batch on the primary key.  A row whose
        ``RepositoryID`` / ``CollectionID`` / ``JurisdictionID`` do not match
        the realm's configured collections is dropped with a warning too,
        mirroring the staging ``EXISTS`` guard (which remains as a backstop)
        so a provider bug returning wrong-but-valid IDs is named instead of
        silently lost, and mismatched rows can never poison the treatment
        summary later.
        """
        payload: list[CandidateRow] = []
        target_names: dict[str, str | None] = {}
        seen_keys: set[tuple[Any, ...]] = set()

        with self.connect() as session:
            valid_config_keys = {
                (row["RepositoryID"], row["CollectionID"], row["JurisdictionID"])
                for row in session.execute(
                    """
                    SELECT c.RepositoryID, c.CollectionID, c.JurisdictionID
                    FROM Collection c
                    INNER JOIN Repository r ON c.RepositoryID = r.RepositoryID
                    WHERE r.RealmID = ?
                    """,
                    (realm_id,),
                ).fetchall()
            }

        for row in rows:
            target_id = normalize_target_id(row.get("TargetID"))
            if not target_id:
                logger.warning(
                    "Skipping candidate row for RealmID=%s with a blank TargetID: %r",
                    realm_id,
                    row,
                )
                continue

            config_key = (
                _candidate_dedup_value(row.get("RepositoryID")),
                _candidate_dedup_value(row.get("CollectionID")),
                _candidate_dedup_value(row.get("JurisdictionID")),
            )
            if config_key not in valid_config_keys:
                logger.warning(
                    "Skipping candidate row for RealmID=%s whose "
                    "RepositoryID/CollectionID/JurisdictionID do not match "
                    "config: TargetID=%s RepositoryID=%r CollectionID=%r "
                    "JurisdictionID=%r",
                    realm_id,
                    target_id,
                    row.get("RepositoryID"),
                    row.get("CollectionID"),
                    row.get("JurisdictionID"),
                )
                continue

            dedup_key = (target_id, *config_key)
            if dedup_key in seen_keys:
                logger.warning(
                    "Skipping duplicate candidate row for RealmID=%s: TargetID=%s "
                    "RepositoryID=%r CollectionID=%r JurisdictionID=%r",
                    realm_id,
                    target_id,
                    row.get("RepositoryID"),
                    row.get("CollectionID"),
                    row.get("JurisdictionID"),
                )
                continue
            seen_keys.add(dedup_key)

            # One target can surface in several collections within a single
            # batch, so the Target upsert only needs one row per ID: the first
            # usable Name wins and a blank Name never clobbers a known
            # Target.Name (see :func:`upsert_target_id_name`).
            raw_name = row.get("Name")
            name = null_if_blank(raw_name if isinstance(raw_name, str) else None)
            if name is not None or target_id not in target_names:
                target_names[target_id] = name

            payload.append(
                {
                    **row,
                    "TargetID": target_id,
                    "_RealmID": realm_id,
                    "_StageRunID": stage_run_id,
                }
            )

        if not payload:
            return

        with self.connect() as session:
            try:
                upsert_target_id_name(
                    session,
                    [
                        {"TargetID": target_id, "Name": name}
                        for target_id, name in target_names.items()
                    ],
                )
                session.executemany(
                    _STAGE_CANDIDATE_SQL,
                    _named_params(payload, _STAGE_CANDIDATE_PARAMS),
                )
                session.commit()
            except Exception:
                session.rollback()
                raise

        logger.debug(
            "Staged %d candidate row(s) for RealmID=%s stage_run_id=%s.",
            len(payload),
            realm_id,
            stage_run_id,
        )

    def get_staged_target_ids(
        self, realm_id: int, stage_run_id: str
    ) -> list[str]:
        """TargetIDs staged for treatment in the realm under *stage_run_id*.

        Returns an empty list when nothing is staged under *stage_run_id* (an
        unmatched realm, or a stale run ID); this method never raises.
        """
        with self.connect() as session:
            rows = session.execute(
                """
                SELECT DISTINCT tc.TargetID
                FROM CandidateStage tc
                INNER JOIN Repository r
                    ON tc.RepositoryID = r.RepositoryID
                WHERE r.RealmID = ?
                  AND tc.StageRunID = ?
                """,
                (realm_id, stage_run_id),
            ).fetchall()

        return [row["TargetID"] for row in rows]

    # ------------------------------------------------------------------
    # Treatment
    # ------------------------------------------------------------------

    def get_realm_header_script(self, realm_id: int) -> str | None:
        with self.connect() as session:
            row = session.execute(
                "SELECT RealmHeaderScript FROM Realm WHERE RealmID = ?",
                (realm_id,),
            ).fetchone()

        return row[0] if row and row[0] else None

    def get_candidates_for_treatment(
        self, realm_id: int, stage_run_id: str
    ) -> list[TreatmentCandidate]:
        """Staged candidates enriched with joined reference data.

        Excludes (TargetID, CollectionID) pairs already recorded in
        ``TreatmentSummary`` for the realm so a re-run never invokes a
        destructive treatment script twice on the same collection.
        """
        with self.connect() as session:
            rows = session.execute(
                _TREATMENT_CANDIDATE_SQL, (realm_id, stage_run_id)
            ).fetchall()

        return [
            {**dict(row), "TargetID": normalize_target_id(row["TargetID"])}
            for row in rows
        ]

    def get_staged_candidates_for_approval(
        self, realm_id: int, stage_run_id: str
    ) -> list[TreatmentCandidate]:
        """Staged candidates for *stage_run_id*, ledger-recorded pairs included.

        Unlike :meth:`get_candidates_for_treatment`, this does not exclude pairs
        already present in ``TreatmentSummary``: matching custodian-approved CSV
        rows must answer "did this run stage the approved rows?".
        """
        with self.connect() as session:
            rows = session.execute(
                _STAGED_CANDIDATE_SQL, (realm_id, stage_run_id)
            ).fetchall()

        return [
            {**dict(row), "TargetID": normalize_target_id(row["TargetID"])}
            for row in rows
        ]

    def save_header_rows(
        self,
        realm_id: int,
        stage_run_id: str,
        header_rows: list[HeaderRow],
    ) -> None:
        """Persist header UDF rows as a durable audit capture (see protocol).

        Rows are keyed by ``(RealmID, StageRunID, TargetID)``; re-saving a key
        replaces the previous capture so a partial re-fetch cannot wipe an
        earlier one.  Rows without a usable TargetID are skipped.
        """
        if not header_rows:
            return

        udf_cols_sql = ", ".join(UDF_COLUMN_IDS)
        placeholders_sql = ", ".join(["?"] * (3 + len(UDF_COLUMN_IDS)))

        with self.connect() as session:
            captured = 0
            try:
                for row in header_rows:
                    target_id = normalize_target_id(row.get("TargetID"))
                    if not target_id:
                        continue
                    session.execute(
                        f"""
                        INSERT OR REPLACE INTO HeaderStage (
                            RealmID,
                            StageRunID,
                            TargetID,
                            {udf_cols_sql}
                        )
                        VALUES ({placeholders_sql})
                        """,
                        (
                            realm_id,
                            stage_run_id,
                            target_id,
                            *(row.get(col_id) for col_id in UDF_COLUMN_IDS),
                        ),
                    )
                    captured += 1
                session.commit()
            except Exception:
                session.rollback()
                raise

        logger.info(
            "Captured %d header UDF row(s) into HeaderStage for RealmID=%s "
            "stage_run_id=%s.",
            captured,
            realm_id,
            stage_run_id,
        )

    def record_treatment_batch(
        self,
        realm_id: int,
        header_udfs: list[HeaderRow],
        treated_keys: list[tuple[str, int]],
        stage_run_id: str,
    ) -> TreatmentRecordingResult:
        """Record one treated batch for *realm_id* under *stage_run_id*.

        Every ``CandidateStage`` read is scoped to *stage_run_id*, exactly as
        :meth:`get_candidates_for_treatment` scopes its candidate read, so the
        provenance columns copied into ``TreatmentSummary`` always come from the
        staged rows this run produced.

        DuckDB has no AUTOINCREMENT, so ``TreatedTargetID`` and
        ``TreatmentSummaryID`` are allocated in Python (see
        :meth:`_ParquetSession.allocate`).  IDs consumed by an ``OR IGNORE`` /
        ``NOT EXISTS`` no-op are simply skipped, leaving harmless gaps.
        """
        udf_by_target_id: dict[str, dict[str, Any]] = {}
        for item in header_udfs:
            normalized_id = normalize_target_id(item.get("TargetID"))
            if normalized_id:
                udf_by_target_id[normalized_id] = dict(item)

        treated_set = {
            (normalize_target_id(target_id), collection_id)
            for target_id, collection_id in treated_keys
        }

        with self.connect() as session:
            try:
                staged_rows = session.execute(
                    """
                    SELECT DISTINCT
                        tc.TargetID,
                        tc.CollectionID
                    FROM CandidateStage tc
                    INNER JOIN Repository a
                        ON tc.RepositoryID = a.RepositoryID
                    WHERE a.RealmID = ?
                      AND tc.StageRunID = ?
                    """,
                    (realm_id, stage_run_id),
                ).fetchall()

                staged_rows = [
                    row
                    for row in staged_rows
                    if (normalize_target_id(row["TargetID"]), row["CollectionID"])
                    in treated_set
                ]

                treated_target_ids = {
                    normalize_target_id(row["TargetID"]) for row in staged_rows
                }
                canonical_names = _canonical_target_names(
                    session, sorted(treated_target_ids)
                )
                recorded_target_ids: set[str] = set()
                skipped_target_ids: set[str] = set()

                for target_id in sorted(treated_target_ids):
                    existing = session.execute(
                        "SELECT 1 FROM TreatedTarget WHERE TargetID = ? AND RealmID = ?",
                        (target_id, realm_id),
                    ).fetchone()

                    if existing:
                        # Already treated in an earlier run: idempotent re-record.
                        recorded_target_ids.add(target_id)
                        continue

                    target_name = canonical_names.get(target_id) or target_id
                    udf = udf_by_target_id.get(target_id)

                    if udf is None:
                        logger.warning(
                            "Skipping TargetID=%s (RealmID=%s): no header UDF data returned",
                            target_id,
                            realm_id,
                        )
                        skipped_target_ids.add(target_id)
                        continue

                    extra_keys = sorted(
                        key
                        for key in udf
                        if key != "TargetID" and key not in EXPECTED_UDF_KEYS
                    )
                    if extra_keys:
                        logger.warning(
                            "TargetID=%s returned unsupported UDF key(s) %s; only %s..%s are persisted.",
                            target_id,
                            ", ".join(extra_keys),
                            UDF_COLUMN_IDS[0],
                            UDF_COLUMN_IDS[-1],
                        )

                    session.execute(
                        """
                        INSERT OR IGNORE INTO Target (TargetID, Name)
                        VALUES (?, ?)
                        """,
                        (target_id, target_name),
                    )

                    treated_target_id = session.allocate("TreatedTarget")
                    udf_cols_sql = ", ".join(UDF_COLUMN_IDS)
                    placeholders_sql = ", ".join(
                        ["?"] * (4 + len(UDF_COLUMN_IDS))
                    )
                    session.execute(
                        f"""
                        INSERT OR IGNORE INTO TreatedTarget (
                            TreatedTargetID,
                            TargetID,
                            TargetName,
                            RealmID,
                            {udf_cols_sql}
                        )
                        VALUES ({placeholders_sql})
                        """,
                        (
                            treated_target_id,
                            target_id,
                            target_name,
                            realm_id,
                            *(udf.get(col_id) for col_id in UDF_COLUMN_IDS),
                        ),
                    )

                    recorded_target_ids.add(target_id)

                summary_pairs = sorted(
                    {
                        (normalize_target_id(row["TargetID"]), row["CollectionID"])
                        for row in staged_rows
                        if normalize_target_id(row["TargetID"]) in recorded_target_ids
                    }
                )

                for target_id, collection_id in summary_pairs:
                    summary_id = session.allocate("TreatmentSummary")
                    session.execute(
                        """
                        INSERT INTO TreatmentSummary (
                            TreatmentSummaryID,
                            TreatedTargetID,
                            CollectionID,
                            SourceOfCollection,
                            SourceQueryKey,
                            SourceQueryStartDate,
                            SourceQueryEndDate,
                            NumberOfRecords,
                            QueryDate,
                            TreatmentDate,
                            DataCustodianID,
                            DataCustodianName
                        )
                        SELECT
                            ?,
                            thr.TreatedTargetID,
                            tc.CollectionID,
                            tc.SourceOfCollection,
                            tc.SourceQueryKey,
                            tc.SourceQueryStartDate,
                            tc.SourceQueryEndDate,
                            tc.NumberOfRecords,
                            tc.QueryDate,
                            CAST(current_date AS VARCHAR),
                            c.DataCustodianID,
                            c.DataCustodianName
                        FROM CandidateStage tc
                        INNER JOIN Collection c
                            ON tc.CollectionID = c.CollectionID
                        INNER JOIN Repository a
                            ON tc.RepositoryID = a.RepositoryID
                        INNER JOIN TreatedTarget thr
                            ON thr.TargetID = tc.TargetID
                           AND thr.RealmID = a.RealmID
                        WHERE a.RealmID = ?
                          AND tc.StageRunID = ?
                          AND tc.TargetID = ?
                          AND tc.CollectionID = ?
                          AND NOT EXISTS (
                              SELECT 1
                              FROM TreatmentSummary ts
                              WHERE ts.TreatedTargetID = thr.TreatedTargetID
                                AND ts.CollectionID = tc.CollectionID
                          )
                        """,
                        (summary_id, realm_id, stage_run_id, target_id, collection_id),
                    )

                session.commit()
            except Exception:
                session.rollback()
                raise

        logger.debug(
            "Recorded treatment batch for RealmID=%s stage_run_id=%s: %d recorded, "
            "%d skipped.",
            realm_id,
            stage_run_id,
            len(recorded_target_ids),
            len(skipped_target_ids),
        )

        return TreatmentRecordingResult(
            recorded_target_ids=sorted(recorded_target_ids),
            skipped_target_ids=sorted(skipped_target_ids),
        )

    # ------------------------------------------------------------------
    # Reports
    # ------------------------------------------------------------------

    def export_for_custodian_review(self, realm_id: int) -> list[dict[str, Any]]:
        with self.connect() as session:
            rows = session.execute(_CUSTODIAN_REVIEW_SQL, (realm_id,)).fetchall()

        return [dict(row) for row in rows]

    def export_treated_header_records(
        self, realm_id: int
    ) -> tuple[list[str], list[_Row]]:
        header = [
            "TreatedTargetID",
            "RealmName",
            "TargetID",
            "TargetName",
        ]

        with self.connect() as session:
            udf_rows = session.execute(
                """
                SELECT UDFID, UDFName
                FROM UserDefinedField
                WHERE RealmID = ?
                """,
                (realm_id,),
            ).fetchall()

            udf_header_map = {col_id: col_id for col_id in UDF_COLUMN_IDS}

            for row in udf_rows:
                udf_id = row["UDFID"]
                if udf_id not in EXPECTED_UDF_KEYS:
                    logger.warning(
                        "Ignoring unsupported UserDefinedField.UDFID=%r for RealmID=%s; "
                        "expected one of %s.",
                        udf_id,
                        realm_id,
                        sorted(EXPECTED_UDF_KEYS),
                    )
                    continue
                udf_header_map[udf_id] = row["UDFName"]

            header.extend(udf_header_map[col_id] for col_id in UDF_COLUMN_IDS)

            rows = session.execute(
                _TREATED_HEADER_SQL.format(udf_columns=", ".join(UDF_COLUMN_IDS)),
                (realm_id,),
            ).fetchall()

        return header, list(rows)

    def export_treated_data_summary(self, realm_id: int) -> list[dict[str, Any]]:
        with self.connect() as session:
            rows = session.execute(_TREATED_DATA_SUMMARY_SQL, (realm_id,)).fetchall()

        return [dict(row) for row in rows]


__all__ = [
    "AUTO_INCREMENT_ID_COLUMNS",
    "EXPECTED_UDF_KEYS",
    "TABLE_LOAD_ORDER",
    "UDF_COLUMN_IDS",
    "UDF_SLOT_COUNT",
    "DuckDbParquetStore",
    "create_and_get_key",
    "get_by_lookup",
    "get_key",
    "get_or_create_by_lookup",
    "null_if_blank",
    "upsert_target_id_name",
    "validate_identifiers",
]