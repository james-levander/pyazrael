"""SQLite implementation of :class:`azrael.core.storage.AzraelStore`.

All SQL lives here. The store owns its own connection factory (``self.db_path``
plus :meth:`SqliteAzraelStore.connect`), so nothing reads or mutates a module
level global database path.

Schema and reference data ship inside the package and are read through
:func:`importlib.resources.files`, which keeps them correct under wheel
installs and regardless of the current working directory.

The module-level helpers (:func:`null_if_blank`, :func:`upsert_target_id_name`
and the identifier-validated lookup primitives) are shared with
:mod:`azrael.sqlite.config`, which seeds entities through the same SQL contract
rather than duplicating it.
"""

from __future__ import annotations

import logging
import re
import sqlite3
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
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
    render_stage_candidate,
    render_update_latest_events,
)
from azrael.sqlite.dialect import SqliteDialect

logger = logging.getLogger(__name__)

SCHEMA_RESOURCE = "schema.sql"
REFERENCE_SEED_RESOURCE = "seed_ref_data.sql"
SQL_PACKAGE = "azrael.sqlite.sql"

UDF_SLOT_COUNT = 10
UDF_COLUMN_IDS = tuple(f"UDF_{index:02d}" for index in range(1, UDF_SLOT_COUNT + 1))
EXPECTED_UDF_KEYS = frozenset(UDF_COLUMN_IDS)

_TARGET_ID_CHUNK_SIZE = 900
_IDENTIFIER_RE = re.compile(r"[a-zA-Z_][a-zA-Z0-9_]*")

# Module-level dialect instance for rendering engine-specific SQL
_dialect = SqliteDialect()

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

# UPSERT_TARGET has engine-specific VALUES logic (COALESCE for Name column)
# that doesn't fit the simple UpsertSpec pattern, so we keep it as raw SQL.
_UPSERT_TARGET_SQL = """
INSERT INTO Target (
    TargetID,
    Name
)
VALUES (
    :TargetID,
    COALESCE(:Name, :TargetID)
)
ON CONFLICT(TargetID) DO UPDATE SET
    Name = CASE
        WHEN NULLIF(TRIM(:Name), '') IS NOT NULL THEN :Name
        ELSE COALESCE(NULLIF(TRIM(Target.Name), ''), :TargetID)
    END
"""


# ----------------------------------------------------------------------
# Shared persistence primitives
# ----------------------------------------------------------------------


def upsert_target_id_name(
    conn: sqlite3.Connection,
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
    conn.executemany(_UPSERT_TARGET_SQL, normalized)


def create_and_get_key(
    conn: sqlite3.Connection,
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

    placeholders = ", ".join("?" for _ in values)
    column_list = ", ".join(columns)

    cursor = conn.execute(
        f"""
        INSERT INTO {table} ({column_list})
        VALUES ({placeholders})
        """,
        values,
    )

    if key_columns is None:
        return cursor.lastrowid

    if all(column in columns for column in key_columns):
        key = tuple(values[columns.index(column)] for column in key_columns)
        return key[0] if len(key) == 1 else key

    if len(key_columns) == 1:
        row = conn.execute(
            f"SELECT {key_columns[0]} FROM {table} WHERE rowid = ?",
            (cursor.lastrowid,),
        ).fetchone()
        if row is not None and row[0] is not None:
            return row[0]

    raise ValueError(
        f"Cannot resolve key_columns {key_columns!r} for table {table!r} "
        f"from inserted columns {columns!r}."
    )


def get_or_create_by_lookup(
    conn: sqlite3.Connection,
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


def _resource_text(resource_name: str) -> str:
    return resources.files(SQL_PACKAGE).joinpath(resource_name).read_text(encoding="utf-8")


def _chunk(values: Sequence[str], size: int = _TARGET_ID_CHUNK_SIZE) -> Iterator[Sequence[str]]:
    for start in range(0, len(values), size):
        yield values[start : start + size]


def _canonical_target_names(
    conn: sqlite3.Connection,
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


def _stage_required_columns(conn: sqlite3.Connection) -> set[str]:
    """Return the EventStage columns the live schema declares NOT NULL.

    Reading the contract from the table (rather than duplicating it here) keeps
    the guard aligned with the schema, so a row that cannot satisfy NOT NULL is
    dropped up front with a named diagnostic instead of aborting the whole
    executemany with an opaque sqlite3.IntegrityError.
    """
    return {row[1] for row in conn.execute("PRAGMA table_info(EventStage)") if row[3]}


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
    conn: sqlite3.Connection,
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


def _insert_events(conn: sqlite3.Connection, data: list[EventRow]) -> None:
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
        conn.executemany(
            """
            INSERT INTO EventStage (
                TargetID,
                Name,
                EventTypeID,
                SourceOfCollection,
                SourceCollectionKey,
                SourceCollectionDate,
                QueryDate
            )
            VALUES (
                :TargetID,
                :Name,
                :EventTypeID,
                :SourceOfCollection,
                :SourceCollectionKey,
                :SourceCollectionDate,
                :QueryDate
            )
            """,
            to_insert,
        )

    if to_update:
        conn.executemany(
            """
            UPDATE EventStage
            SET Name = COALESCE(NULLIF(TRIM(:Name), ''), Name),
                SourceOfCollection = :SourceOfCollection,
                SourceCollectionKey = :SourceCollectionKey,
                SourceCollectionDate = :SourceCollectionDate,
                QueryDate = :QueryDate
            WHERE TargetID = :TargetID
              AND EventTypeID = :EventTypeID
            """,
            to_update,
        )


def _update_latest_events(conn: sqlite3.Connection) -> None:
    conn.execute(_UPDATE_LATEST_EVENTS_SQL)


# ----------------------------------------------------------------------
# Store
# ----------------------------------------------------------------------


class SqliteAzraelStore:
    """SQLite :class:`~azrael.core.storage.AzraelStore` implementation."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)

    @property
    def location(self) -> Path:
        """Filesystem path the store persists to (the SQLite database file)."""
        return self.db_path

    def exists(self) -> bool:
        """True when the SQLite database file exists on disk."""
        return self.db_path.exists()

    # ------------------------------------------------------------------
    # Connection / schema
    # ------------------------------------------------------------------

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        """Yield a connection with ``Row`` rows and foreign keys enforced.

        The caller owns the transaction: this context manager never commits or
        rolls back, so batching and transaction boundaries stay with the caller.
        """
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.db_path)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON;")
            yield conn
        finally:
            conn.close()

    def schema_sql(self) -> str:
        """DDL for the bundled schema, read from package resources."""
        return _resource_text(SCHEMA_RESOURCE)

    def reference_seed_sql(self) -> str:
        """Reference-data DML (repository/collection/treatment/jurisdiction types)."""
        return _resource_text(REFERENCE_SEED_RESOURCE)

    def initialise(self) -> None:
        """Apply schema + reference seed data. Use once on a fresh database."""
        with self.connect() as conn:
            conn.executescript(self.schema_sql())
            conn.executescript(self.reference_seed_sql())
            conn.commit()

    # ------------------------------------------------------------------
    # Staging lifecycle
    # ------------------------------------------------------------------

    def clear_stage(self, realm_id: int | None = None) -> None:
        with self.connect() as conn:
            if realm_id is not None:
                conn.execute(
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
                conn.execute(
                    """
                    DELETE FROM CandidateStage
                    WHERE RepositoryID IN (
                        SELECT RepositoryID FROM Repository WHERE RealmID = ?
                    )
                    """,
                    (realm_id,),
                )
                conn.execute(
                    "DELETE FROM HeaderStage WHERE RealmID = ?",
                    (realm_id,),
                )
            else:
                conn.execute("DELETE FROM EventStage")
                conn.execute("DELETE FROM CandidateStage")
                conn.execute("DELETE FROM HeaderStage")
            conn.commit()

        logger.info(
            "Cleared staging tables (EventStage, CandidateStage, HeaderStage) %s.",
            f"for RealmID={realm_id}" if realm_id is not None else "for all realms",
        )

    # ------------------------------------------------------------------
    # Events
    # ------------------------------------------------------------------

    def get_event_contexts(self) -> list[tuple[str, EventContext]]:
        with self.connect() as conn:
            rows = conn.execute(_EVENT_CONTEXT_SQL).fetchall()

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

        with self.connect() as conn:
            accepted = _filter_event_rows(conn, events)
            if not accepted:
                return
            upsert_target_id_name(conn, accepted)
            _insert_events(conn, accepted)
            _update_latest_events(conn)
            conn.commit()

        logger.debug("Saved %d event row(s).", len(accepted))

    def get_target_events(self) -> list[TargetEvent]:
        with self.connect() as conn:
            rows = conn.execute(_TARGET_EVENT_SQL).fetchall()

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
        with self.connect() as conn:
            rows = conn.execute(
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
        with self.connect() as conn:
            rows = conn.execute("SELECT TargetID FROM ExcludedTargets").fetchall()

        return {normalize_target_id(row["TargetID"]) for row in rows}

    # ------------------------------------------------------------------
    # Candidates
    # ------------------------------------------------------------------

    def get_candidate_contexts(
        self, realm_id: int
    ) -> list[tuple[str, CandidateContext]]:
        with self.connect() as conn:
            rows = conn.execute(_CANDIDATE_CONTEXT_SQL, (realm_id,)).fetchall()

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
        an opaque ``sqlite3.IntegrityError``.

        A row repeating the ``(TargetID, RepositoryID, CollectionID,
        JurisdictionID)`` quadruple of an earlier row in the same batch is
        dropped with a warning (the first occurrence wins), so a duplicate can
        never abort the batch on the primary key.  A row whose
        ``RepositoryID`` / ``CollectionID`` / ``JurisdictionID`` do not match the
        realm's configured collections is dropped with a warning too, mirroring
        the staging ``EXISTS`` guard (which remains as a backstop) so a provider
        bug returning wrong-but-valid IDs is named instead of silently lost, and
        mismatched rows can never poison the treatment summary later.
        """
        payload: list[CandidateRow] = []
        target_names: dict[str, str | None] = {}
        seen_keys: set[tuple[Any, ...]] = set()

        with self.connect() as conn:
            valid_config_keys = {
                (row["RepositoryID"], row["CollectionID"], row["JurisdictionID"])
                for row in conn.execute(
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

            try:
                upsert_target_id_name(
                    conn,
                    [
                        {"TargetID": target_id, "Name": name}
                        for target_id, name in target_names.items()
                    ],
                )
                conn.executemany(_STAGE_CANDIDATE_SQL, payload)
                conn.commit()
            except Exception:
                conn.rollback()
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

        The header UDF fetch runs before treatment because a header script that
        fails to load must be discovered before any data is purged. It is passed
        a superset of the target IDs treatment will report, and recording filters
        by the treated keys, so the extra IDs are harmless.

        Returns an empty list when nothing is staged under *stage_run_id* (an
        unmatched realm, or a stale run ID); this method never raises. Callers
        that must tell "no candidates this run" apart from a stale run ID check
        for emptiness themselves.
        """
        with self.connect() as conn:
            rows = conn.execute(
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
        with self.connect() as conn:
            row = conn.execute(
                "SELECT RealmHeaderScript FROM Realm WHERE RealmID = ?",
                (realm_id,),
            ).fetchone()

        return row[0] if row and row[0] else None

    def get_candidates_for_treatment(
        self, realm_id: int, stage_run_id: str
    ) -> list[TreatmentCandidate]:
        """Staged candidates enriched with joined reference data.

        Only candidates stamped with *stage_run_id* are returned, ensuring
        treatment operates on the current evaluation.

        Excludes (TargetID, CollectionID) pairs already recorded in
        ``TreatmentSummary`` for the realm so a re-run never invokes a
        destructive treatment script twice on the same collection.
        """
        with self.connect() as conn:
            rows = conn.execute(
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

        Unlike :meth:`get_candidates_for_treatment`, this does not exclude
        ``(TargetID, CollectionID)`` pairs already present in
        ``TreatmentSummary``: matching custodian-approved CSV rows must answer
        "did this run stage the approved rows?", not "what is left to treat?".
        Re-running treat with an already-applied approved CSV therefore
        resolves to the same pair set -- a safe no-op, because the treatment
        query still excludes ledger pairs -- instead of failing closed with a
        stale-CSV diagnosis.
        """
        with self.connect() as conn:
            rows = conn.execute(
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

        with self.connect() as conn:
            captured = 0
            try:
                for row in header_rows:
                    target_id = normalize_target_id(row.get("TargetID"))
                    if not target_id:
                        continue
                    conn.execute(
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
                conn.commit()
            except Exception:
                conn.rollback()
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

        with self.connect() as conn:
            try:
                staged_rows = conn.execute(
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
                    conn, sorted(treated_target_ids)
                )
                recorded_target_ids: set[str] = set()
                skipped_target_ids: set[str] = set()

                for target_id in sorted(treated_target_ids):
                    existing = conn.execute(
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

                    conn.execute(
                        """
                        INSERT OR IGNORE INTO Target (TargetID, Name)
                        VALUES (?, ?)
                        """,
                        (target_id, target_name),
                    )

                    udf_cols_sql = ", ".join(UDF_COLUMN_IDS)
                    placeholders_sql = ", ".join(["?"] * (3 + len(UDF_COLUMN_IDS)))
                    conn.execute(
                        f"""
                        INSERT OR IGNORE INTO TreatedTarget (
                            TargetID,
                            TargetName,
                            RealmID,
                            {udf_cols_sql}
                        )
                        VALUES ({placeholders_sql})
                        """,
                        (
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
                    conn.execute(
                        """
                        INSERT INTO TreatmentSummary (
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
                            thr.TreatedTargetID,
                            tc.CollectionID,
                            tc.SourceOfCollection,
                            tc.SourceQueryKey,
                            tc.SourceQueryStartDate,
                            tc.SourceQueryEndDate,
                            tc.NumberOfRecords,
                            tc.QueryDate,
                            date('now'),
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
                        (realm_id, stage_run_id, target_id, collection_id),
                    )

                conn.commit()
            except Exception:
                conn.rollback()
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
        with self.connect() as conn:
            rows = conn.execute(_CUSTODIAN_REVIEW_SQL, (realm_id,)).fetchall()

        return [dict(row) for row in rows]

    def export_treated_header_records(
        self, realm_id: int
    ) -> tuple[list[str], list[sqlite3.Row]]:
        header = [
            "TreatedTargetID",
            "RealmName",
            "TargetID",
            "TargetName",
        ]

        with self.connect() as conn:
            udf_rows = conn.execute(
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

            rows = conn.execute(
                _TREATED_HEADER_SQL.format(udf_columns=", ".join(UDF_COLUMN_IDS)),
                (realm_id,),
            ).fetchall()

        return header, list(rows)

    def export_treated_data_summary(self, realm_id: int) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(_TREATED_DATA_SUMMARY_SQL, (realm_id,)).fetchall()

        return [dict(row) for row in rows]


__all__ = [
    "EXPECTED_UDF_KEYS",
    "UDF_COLUMN_IDS",
    "UDF_SLOT_COUNT",
    "SqliteAzraelStore",
    "create_and_get_key",
    "get_by_lookup",
    "get_key",
    "get_or_create_by_lookup",
    "null_if_blank",
    "upsert_target_id_name",
    "validate_identifiers",
]