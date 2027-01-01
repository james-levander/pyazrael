"""Configuration seeding, reconciliation and versioning for Azrael DuckDB.

Every entry point takes a :class:`~azrael.duckdb.store.DuckDbParquetStore` (or a
raw :class:`~azrael.duckdb.store._ParquetSession`) and explicit CSV paths, so
nothing here resolves a path from the current working directory or from a
sibling source tree.

DuckDB-specific adaptations over the SQLite port:

* ``IS ?`` null-safe equality becomes ``IS NOT DISTINCT FROM ?``.
* No SAVEPOINTs: atomicity is owned by the session transaction (commit/rollback).
* ``ConfigEntryHistory.VersionID`` is allocated in Python because DuckDB has no
  AUTOINCREMENT.
"""

from __future__ import annotations

import csv
import hashlib
import json
import logging
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from azrael.core.config_base import get_collection_type as _get_collection_type
from azrael.core.config_base import get_jurisdiction as _get_jurisdiction
from azrael.core.config_base import get_repository_type as _get_repository_type
from azrael.core.config_base import get_treatment_type as _get_treatment_type
from azrael.core.config_csv import normalize_csv_row as _normalize_csv_row
from azrael.core.config_csv import read_config_csv as _read_config_csv
from azrael.core.config_csv import read_udf_rows as _read_udf_rows
from azrael.core.config_csv import validate_aka_rows as _validate_aka_rows
from azrael.core.config_csv import validate_app_config_file
from azrael.core.config_csv import validate_exclusion_rows as _validate_exclusion_rows
from azrael.core.models import normalize_target_id
from azrael.duckdb.dialect import DuckDbDialect
from azrael.duckdb.store import (
    EXPECTED_UDF_KEYS,
    create_and_get_key,
    null_if_blank,
    upsert_target_id_name,
)

# Module-level dialect instance for rendering engine-specific SQL
_dialect = DuckDbDialect()

if TYPE_CHECKING:
    from azrael.duckdb.store import DuckDbParquetStore, _ParquetSession

ConfigHistoryKey = tuple[str | None, str | None, str | None, str | None]

logger = logging.getLogger(__name__)

# ----------------------------------------------------------------------
# CSV helpers (shared with azrael.core.config_csv)
# ----------------------------------------------------------------------


# ----------------------------------------------------------------------
# Application config validation
# ----------------------------------------------------------------------


def validate_app_config(conn: _ParquetSession, file_path: Path) -> None:
    """Eagerly validate the application configuration CSV.

    Raises ``ValueError`` with row-scoped messages for any integrity issue.

    Script file presence is deliberately *not* checked here: script names are
    resolved by the pipeline's provider registry, which may live in a different
    distribution (or be remote) from the config CSV, so a filesystem probe in
    this layer would both duplicate that registry and reject valid configs.
    """
    valid_repo_types = {
        row[0] for row in conn.execute("SELECT RepositoryTypeName FROM RepositoryType").fetchall()
    }
    valid_coll_types = {
        row[0]
        for row in conn.execute("SELECT CollectionTypeName FROM CollectionType").fetchall()
    }
    valid_treat_types = {
        row[0] for row in conn.execute("SELECT TreatmentTypeName FROM TreatmentType").fetchall()
    }
    valid_jurisdictions = {
        row[0] for row in conn.execute("SELECT JurisdictionName FROM Jurisdiction").fetchall()
    }

    validate_app_config_file(
        file_path,
        valid_repo_types,
        valid_coll_types,
        valid_treat_types,
        valid_jurisdictions,
    )


# ----------------------------------------------------------------------
# Config history versioning
# ----------------------------------------------------------------------


def insert_config_history_row(
    conn: _ParquetSession,
    history_key: ConfigHistoryKey,
    entry_row_json: str,
    entry_row_hash: str,
) -> None:
    """Keep at most one active history row per config key and entry hash."""
    active_count = conn.execute(
        """
        SELECT COUNT(*) AS ActiveCount
        FROM ConfigEntryHistory
        WHERE RealmName IS NOT DISTINCT FROM ?
          AND RepositoryName IS NOT DISTINCT FROM ?
          AND CollectionName IS NOT DISTINCT FROM ?
          AND JurisdictionName IS NOT DISTINCT FROM ?
          AND EntryStatus = 'A'
        """,
        history_key,
    ).fetchone()["ActiveCount"]

    existing_row = conn.execute(
        """
        SELECT VersionID, EntryStatus
        FROM ConfigEntryHistory
        WHERE RealmName IS NOT DISTINCT FROM ?
          AND RepositoryName IS NOT DISTINCT FROM ?
          AND CollectionName IS NOT DISTINCT FROM ?
          AND JurisdictionName IS NOT DISTINCT FROM ?
          AND EntryRowHash = ?
        ORDER BY VersionID ASC
        """,
        (*history_key, entry_row_hash),
    ).fetchone()

    if existing_row is not None and existing_row["EntryStatus"] == "A":
        if active_count > 1:
            logger.warning(
                "Found %d active ConfigEntryHistory rows for key %s; "
                "collapsing to VersionID=%s.",
                active_count,
                history_key,
                existing_row["VersionID"],
            )
            conn.execute(
                """
                UPDATE ConfigEntryHistory
                SET EntryStatus = 'I'
                WHERE RealmName IS NOT DISTINCT FROM ?
                  AND RepositoryName IS NOT DISTINCT FROM ?
                  AND CollectionName IS NOT DISTINCT FROM ?
                  AND JurisdictionName IS NOT DISTINCT FROM ?
                  AND EntryStatus = 'A'
                  AND VersionID != ?
                """,
                (*history_key, existing_row["VersionID"]),
            )
        return

    if active_count > 1:
        logger.warning(
            "Found %d active ConfigEntryHistory rows for key %s; collapsing to one.",
            active_count,
            history_key,
        )

    conn.execute(
        """
        UPDATE ConfigEntryHistory
        SET EntryStatus = 'I'
        WHERE RealmName IS NOT DISTINCT FROM ?
          AND RepositoryName IS NOT DISTINCT FROM ?
          AND CollectionName IS NOT DISTINCT FROM ?
          AND JurisdictionName IS NOT DISTINCT FROM ?
          AND EntryStatus = 'A'
          AND VersionID IS DISTINCT FROM ?
        """,
        (*history_key, existing_row["VersionID"] if existing_row else None),
    )

    if existing_row is not None:
        conn.execute(
            """
            UPDATE ConfigEntryHistory
            SET EntryStatus = 'A'
            WHERE VersionID = ?
            """,
            (existing_row["VersionID"],),
        )
    else:
        version_id = conn.allocate("ConfigEntryHistory")
        conn.execute(
            """
            INSERT INTO ConfigEntryHistory (
                VersionID,
                RealmName,
                RepositoryName,
                CollectionName,
                JurisdictionName,
                EntryRowJson,
                EntryRowHash,
                EntryStatus,
                CreatedDateTimeUTC
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                version_id,
                *history_key,
                entry_row_json,
                entry_row_hash,
                "A",
                datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            ),
        )


def record_config_history(
    conn: _ParquetSession,
    row: dict[str, Any],
) -> ConfigHistoryKey:
    """Version one config row, returning the history key it belongs to."""
    normalized_row = _normalize_csv_row(row)
    # The row is an application-config CSV row, so every column belongs in the
    # snapshot: no filtering, the hash covers the whole row.
    entry_row_json = json.dumps(
        normalized_row,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    entry_row_hash = hashlib.sha256(entry_row_json.encode("utf-8")).hexdigest()

    history_key = (
        normalized_row["RealmName"],
        normalized_row["RepositoryName"],
        normalized_row["CollectionName"],
        normalized_row["JurisdictionName"],
    )

    insert_config_history_row(
        conn=conn,
        history_key=history_key,
        entry_row_json=entry_row_json,
        entry_row_hash=entry_row_hash,
    )

    return history_key


def deactivate_removed_config_history(
    conn: _ParquetSession,
    active_keys: set[ConfigHistoryKey],
) -> None:
    """Mark active history entries whose config row is no longer in the CSV as inactive."""
    active_rows = conn.execute(
        """
        SELECT VersionID, RealmName, RepositoryName, CollectionName, JurisdictionName
        FROM ConfigEntryHistory
        WHERE EntryStatus = 'A'
        """
    ).fetchall()

    stale_version_ids = [
        row["VersionID"]
        for row in active_rows
        if (
            row["RealmName"],
            row["RepositoryName"],
            row["CollectionName"],
            row["JurisdictionName"],
        )
        not in active_keys
    ]

    if not stale_version_ids:
        return

    conn.executemany(
        "UPDATE ConfigEntryHistory SET EntryStatus = 'I' WHERE VersionID = ?",
        [(version_id,) for version_id in stale_version_ids],
    )


# ----------------------------------------------------------------------
# Entity seeding primitives
# ----------------------------------------------------------------------


def get_or_create_realm(
    conn: _ParquetSession,
    realm_name: str,
    realm_header_script: str | None,
) -> int:
    lookup_name = null_if_blank(realm_name)
    script = null_if_blank(realm_header_script)

    row = conn.execute(
        "SELECT RealmID FROM Realm WHERE RealmName IS NOT DISTINCT FROM ?",
        (lookup_name,),
    ).fetchone()

    if row:
        realm_id = row["RealmID"]
        # Config reload semantics: refresh the mutable script so CSV edits take
        # effect without rebuilding the database.
        conn.execute(
            "UPDATE Realm SET RealmHeaderScript = ? WHERE RealmID = ?",
            (script, realm_id),
        )
        return realm_id

    return create_and_get_key(
        conn=conn,
        table="Realm",
        columns=("RealmName", "RealmHeaderScript"),
        values=(lookup_name, script),
        key_columns=("RealmID",),
    )


def get_repository_type(
    conn: _ParquetSession,
    repository_type_name: str,
) -> int | None:
    return _get_repository_type(conn, _dialect, repository_type_name)


def get_collection_type(
    conn: _ParquetSession,
    collection_type_name: str,
) -> int | None:
    return _get_collection_type(conn, _dialect, collection_type_name)


def get_treatment_type(
    conn: _ParquetSession,
    treatment_type_name: str,
) -> int | None:
    return _get_treatment_type(conn, _dialect, treatment_type_name)


def get_jurisdiction(
    conn: _ParquetSession,
    jurisdiction_name: str,
) -> int | None:
    return _get_jurisdiction(conn, _dialect, jurisdiction_name)


def get_or_create_repository(
    conn: _ParquetSession,
    repository_name: str,
    repository_description: str | None,
    realm_id: int,
    repository_type_id: int | None,
    ciid: str | None,
) -> int:
    lookup_name = null_if_blank(repository_name)

    # RepositoryName alone is NOT unique: the schema enforces
    # UNIQUE (RepositoryName, RealmID), so one source system may legitimately
    # exist once per realm. Matching on name alone would move the single row to
    # the last realm seen and silently repoint that realm's collections.
    row = conn.execute(
        """
        SELECT RepositoryID, RepositoryDescription, RepositoryTypeID, CIID
        FROM Repository
        WHERE RepositoryName IS NOT DISTINCT FROM ? AND RealmID IS NOT DISTINCT FROM ?
        """,
        (lookup_name, realm_id),
    ).fetchone()

    if row:
        repository_id = row["RepositoryID"]
        # NOTE: the UPDATE below only sets columns whose value actually
        # changed.  RealmID is part of the lookup key so it can never differ
        # here, and DuckDB rejects *any* update touching an outgoing FK column
        # (RepositoryTypeID, RealmID) on a row that an incoming FK references
        # (Collection, CandidateStage) -- even when the value is unchanged.
        # Skipping unchanged columns keeps config reloads working without
        # dropping those FKs; a genuine RepositoryTypeID change on a referenced
        # repository still requires recreate_database() instead of a reload.
        desired = {
            "RepositoryDescription": null_if_blank(repository_description),
            "RepositoryTypeID": repository_type_id,
            "CIID": null_if_blank(ciid),
        }
        changed = {
            column: value for column, value in desired.items() if row[column] != value
        }
        if changed:
            assignments = ", ".join(f"{column} = ?" for column in changed)
            conn.execute(
                f"UPDATE Repository SET {assignments} WHERE RepositoryID = ?",
                (*changed.values(), repository_id),
            )
        return repository_id

    return create_and_get_key(
        conn=conn,
        table="Repository",
        columns=(
            "RepositoryName",
            "RepositoryDescription",
            "RealmID",
            "RepositoryTypeID",
            "CIID",
        ),
        values=(
            lookup_name,
            null_if_blank(repository_description),
            realm_id,
            repository_type_id,
            null_if_blank(ciid),
        ),
        key_columns=("RepositoryID",),
    )


def get_or_create_collection(
    conn: _ParquetSession,
    repository_id: int,
    collection_name: str,
    collection_type_id: int | None,
    treatment_type_id: int | None,
    jurisdiction_id: int | None,
    data_custodian_id: str | None,
    data_custodian_name: str | None,
    treatment_candidate_script: str | None,
    treatment_script: str | None = None,
) -> int:
    lookup_name = null_if_blank(collection_name)

    row = conn.execute(
        """
        SELECT CollectionID, CollectionTypeID, TreatmentTypeID, JurisdictionID,
               TreatmentCandidateScript, TreatmentScript,
               DataCustodianID, DataCustodianName
        FROM Collection
        WHERE RepositoryID = ? AND CollectionName IS NOT DISTINCT FROM ?
        """,
        (repository_id, lookup_name),
    ).fetchone()

    if row:
        collection_id = row["CollectionID"]
        # Config reload semantics: refresh the mutable attributes (scripts,
        # reference assignments and the approving custodian) so config edits
        # take effect without a rebuild.
        # NOTE: only columns whose value actually changed are set.  DuckDB
        # rejects any update touching an outgoing FK column (CollectionTypeID,
        # TreatmentTypeID, JurisdictionID) on a row that an incoming FK
        # references (EventType, TreatmentSummary, CandidateStage) -- even when
        # the value is unchanged.  Skipping unchanged columns keeps reloads
        # working without dropping those FKs; a genuine type change on a
        # referenced collection still requires recreate_database().
        desired = {
            "CollectionTypeID": collection_type_id,
            "TreatmentTypeID": treatment_type_id,
            "JurisdictionID": jurisdiction_id,
            "TreatmentCandidateScript": null_if_blank(treatment_candidate_script),
            "TreatmentScript": null_if_blank(treatment_script),
            "DataCustodianID": null_if_blank(data_custodian_id),
            "DataCustodianName": null_if_blank(data_custodian_name),
        }
        changed = {
            column: value for column, value in desired.items() if row[column] != value
        }
        if changed:
            assignments = ", ".join(f"{column} = ?" for column in changed)
            conn.execute(
                f"UPDATE Collection SET {assignments} WHERE CollectionID = ?",
                (*changed.values(), collection_id),
            )
        return collection_id

    return create_and_get_key(
        conn=conn,
        table="Collection",
        columns=(
            "RepositoryID",
            "CollectionName",
            "CollectionTypeID",
            "TreatmentTypeID",
            "JurisdictionID",
            "TreatmentCandidateScript",
            "TreatmentScript",
            "DataCustodianID",
            "DataCustodianName",
        ),
        values=(
            repository_id,
            lookup_name,
            collection_type_id,
            treatment_type_id,
            jurisdiction_id,
            null_if_blank(treatment_candidate_script),
            null_if_blank(treatment_script),
            null_if_blank(data_custodian_id),
            null_if_blank(data_custodian_name),
        ),
        key_columns=("CollectionID",),
    )


def get_or_create_event_type(
    conn: _ParquetSession,
    collection_id: int,
    event_type_name: str | None,
    event_type_description: str | None,
    target_event_script: str | None,
) -> int:
    lookup_name = null_if_blank(event_type_name)

    row = conn.execute(
        """
        SELECT EventTypeID
        FROM EventType
        WHERE CollectionID = ? AND EventTypeName IS NOT DISTINCT FROM ?
        """,
        (collection_id, lookup_name),
    ).fetchone()

    if row:
        event_type_id = row["EventTypeID"]
        conn.execute(
            """
            UPDATE EventType
            SET EventTypeDescription = ?,
                TargetEventScript = ?
            WHERE EventTypeID = ?
            """,
            (
                null_if_blank(event_type_description),
                null_if_blank(target_event_script),
                event_type_id,
            ),
        )
        return event_type_id

    return create_and_get_key(
        conn=conn,
        table="EventType",
        columns=(
            "CollectionID",
            "EventTypeName",
            "EventTypeDescription",
            "TargetEventScript",
        ),
        values=(
            collection_id,
            lookup_name,
            null_if_blank(event_type_description),
            null_if_blank(target_event_script),
        ),
        key_columns=("EventTypeID",),
    )


def retire_stale_event_types(
    conn: _ParquetSession,
    active_event_types_by_collection: dict[int, set[str]],
) -> None:
    """Disable TargetEventScript on EventTypes removed or renamed in config."""
    rows = conn.execute(
        """
        SELECT EventTypeID, CollectionID, EventTypeName
        FROM EventType
        WHERE TargetEventScript IS NOT NULL
        """
    ).fetchall()

    stale_ids = [
        row["EventTypeID"]
        for row in rows
        if row["EventTypeName"]
        not in active_event_types_by_collection.get(row["CollectionID"], set())
    ]

    if not stale_ids:
        return

    logger.warning(
        "Disabling TargetEventScript for %d stale EventType(s): %s",
        len(stale_ids),
        ", ".join(str(event_type_id) for event_type_id in stale_ids),
    )
    conn.executemany(
        "UPDATE EventType SET TargetEventScript = NULL WHERE EventTypeID = ?",
        [(event_type_id,) for event_type_id in stale_ids],
    )


def get_or_create_excluded_targets(
    conn: _ParquetSession,
    target_id: str,
    name: str,
    reason: str,
    data_custodian_id: str,
    data_custodian_name: str,
    created_date: str,
) -> str:
    normalized_id = normalize_target_id(target_id)
    # Config reload semantics: refresh the mutable attributes so CSV edits take
    # effect without rebuilding the database (mirrors get_or_create_also_known_as).
    conn.execute(
        """
        INSERT INTO ExcludedTargets (
            TargetID,
            Name,
            Reason,
            DataCustodianID,
            DataCustodianName,
            CreatedDate
        )
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(TargetID) DO UPDATE SET
            Name = excluded.Name,
            Reason = excluded.Reason,
            DataCustodianID = excluded.DataCustodianID,
            DataCustodianName = excluded.DataCustodianName,
            CreatedDate = excluded.CreatedDate
        """,
        (
            normalized_id,
            null_if_blank(name),
            null_if_blank(reason),
            null_if_blank(data_custodian_id),
            null_if_blank(data_custodian_name),
            null_if_blank(created_date),
        ),
    )
    return normalized_id


def get_or_create_also_known_as(
    conn: _ParquetSession,
    target_id_1: str,
    target_name_1: str,
    target_id_2: str,
    target_name_2: str,
    data_custodian_id: str,
    data_custodian_name: str,
    created_date: str,
) -> tuple[str, str]:
    norm_id_1 = normalize_target_id(target_id_1)
    norm_id_2 = normalize_target_id(target_id_2)
    conn.execute(
        """
        INSERT INTO TargetAka (
            TargetID1,
            TargetName1,
            TargetID2,
            TargetName2,
            DataCustodianID,
            DataCustodianName,
            CreatedDate
        )
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(TargetID1, TargetID2) DO UPDATE SET
            TargetName1 = excluded.TargetName1,
            TargetName2 = excluded.TargetName2,
            DataCustodianID = excluded.DataCustodianID,
            DataCustodianName = excluded.DataCustodianName,
            CreatedDate = excluded.CreatedDate
        """,
        (
            norm_id_1,
            target_name_1,
            norm_id_2,
            target_name_2,
            null_if_blank(data_custodian_id),
            null_if_blank(data_custodian_name),
            null_if_blank(created_date),
        ),
    )
    return (norm_id_1, norm_id_2)


# ----------------------------------------------------------------------
# Stale config retirement
# ----------------------------------------------------------------------

_IN_CHUNK_SIZE = 900


def _run_in_chunks(
    conn: _ParquetSession,
    sql: str,
    ids: Sequence[int],
    chunk_size: int = _IN_CHUNK_SIZE,
) -> list[Any]:
    """Run *sql* over chunks of *ids*, returning the concatenated rows.

    *sql* must contain one or more ``{placeholders}`` slots, each filled with
    the chunk's placeholder list.  DuckDB has no host-parameter ceiling, so
    unlike the SQLite port this bounds statement size for performance rather
    than correctness, mirroring the chunking convention in
    :mod:`azrael.sqlite.store`.
    """
    rows: list[Any] = []
    slots = sql.count("{placeholders}")
    for start in range(0, len(ids), chunk_size):
        chunk = ids[start : start + chunk_size]
        placeholders = ", ".join("?" for _ in chunk)
        rows.extend(
            conn.execute(
                sql.format(placeholders=placeholders), list(chunk) * slots
            ).fetchall()
        )
    return rows


def retire_removed_config_rows(
    conn: _ParquetSession,
    active_keys: set[ConfigHistoryKey],
) -> None:
    """Retire live entities whose config row is no longer present in the CSV.

    DuckDB's foreign-key check on a parent DELETE consults a snapshot taken
    before any child DELETEs issued earlier in the same transaction, so it
    cannot see those deletes and rejects the parent delete as still referenced
    (there is no way to disable foreign-key checking for the session).  The
    retirement therefore cannot run as a single transaction: it is split into
    four committed levels -- grandchildren (CandidateStage/EventStage) ->
    EventType -> Collection -> Repository -- and each level is committed
    before the next one deletes the rows that reference them, so every
    parent-delete FK check observes its children already gone.

    A crash between levels leaves a partially retired configuration.  Every
    step is idempotent; in particular, repositories orphaned by a crash
    between the Collection and Repository levels are detected and removed at
    the start of the next reload, so the retirement always completes.
    """
    still_configured = {
        (realm_name, repository_name, collection_name)
        for realm_name, repository_name, collection_name, _jurisdiction in active_keys
    }

    stale_collections = [
        row
        for row in conn.execute(
            """
            SELECT c.CollectionID, c.RepositoryID, rm.RealmName, r.RepositoryName, c.CollectionName
            FROM Collection c
            INNER JOIN Repository r ON c.RepositoryID = r.RepositoryID
            INNER JOIN Realm rm ON r.RealmID = rm.RealmID
            """
        ).fetchall()
        if (row["RealmName"], row["RepositoryName"], row["CollectionName"])
        not in still_configured
    ]

    # Crash recovery: a crash between the Collection and Repository levels
    # leaves repositories with no collections that are no longer in the
    # config.  stale_collections is empty in that state (the collections are
    # already gone), so the early return below would skip them forever.
    # Detect and remove them here -- with the same guards as level 4 -- so
    # the next reload completes the retirement.  This runs before the normal
    # levels, which only ever touch repositories that still have collections.
    active_repositories = {
        (realm_name, repository_name)
        for realm_name, repository_name, _collection_name, _jurisdiction
        in active_keys
    }
    orphaned_rows = [
        row
        for row in conn.execute(
            """
            SELECT r.RepositoryID, rm.RealmName, r.RepositoryName
            FROM Repository r
            INNER JOIN Realm rm ON r.RealmID = rm.RealmID
            WHERE NOT EXISTS (
                SELECT 1 FROM Collection c WHERE c.RepositoryID = r.RepositoryID
            )
            """
        ).fetchall()
        if (row["RealmName"], row["RepositoryName"]) not in active_repositories
    ]
    if orphaned_rows:
        orphaned_ids = [row["RepositoryID"] for row in orphaned_rows]
        orphaned_labels = {
            row["RepositoryID"]: f"{row['RealmName']}/{row['RepositoryName']}"
            for row in orphaned_rows
        }
        referenced_as_parent = {
            row["ParentRepositoryID"]
            for row in _run_in_chunks(
                conn,
                """
                SELECT DISTINCT ParentRepositoryID
                FROM Repository
                WHERE ParentRepositoryID IN ({placeholders})
                """,
                orphaned_ids,
            )
        }
        orphaned_with_parent = {
            row["RepositoryID"]
            for row in _run_in_chunks(
                conn,
                """
                SELECT RepositoryID
                FROM Repository
                WHERE ParentRepositoryID IS NOT NULL
                  AND RepositoryID IN ({placeholders})
                """,
                orphaned_ids,
            )
        }
        deletable_orphaned_ids = [
            row["RepositoryID"]
            for row in orphaned_rows
            if row["RepositoryID"] not in referenced_as_parent
            and row["RepositoryID"] not in orphaned_with_parent
        ]
        retained_orphaned_ids = sorted(set(orphaned_ids) - set(deletable_orphaned_ids))
        if retained_orphaned_ids:
            logger.warning(
                "Keeping %d orphaned repository(ies) left by an interrupted "
                "retirement but still referenced or are child repositories: %s",
                len(retained_orphaned_ids),
                ", ".join(
                    f"{orphaned_labels[repo_id]} (RepositoryID={repo_id})"
                    for repo_id in retained_orphaned_ids
                ),
            )
        if deletable_orphaned_ids:
            logger.warning(
                "Removing %d orphaned repository(ies) left by an interrupted "
                "retirement: %s",
                len(deletable_orphaned_ids),
                ", ".join(
                    f"{orphaned_labels[repo_id]} (RepositoryID={repo_id})"
                    for repo_id in deletable_orphaned_ids
                ),
            )
            _run_in_chunks(
                conn,
                """
                DELETE FROM Repository
                WHERE RepositoryID IN ({placeholders})
                  AND ParentRepositoryID IS NULL
                """,
                deletable_orphaned_ids,
            )
            conn.commit()

    if not stale_collections:
        return

    logger.warning(
        "Retiring %d collection(s) removed from config: %s",
        len(stale_collections),
        ", ".join(
            f"{row['RealmName']}/{row['RepositoryName']}/{row['CollectionName']}"
            for row in stale_collections
        ),
    )

    collection_ids = [row["CollectionID"] for row in stale_collections]
    touched_repo_ids = sorted({row["RepositoryID"] for row in stale_collections})
    # Readable labels for the retention warning, reusing names already read above.
    repo_labels = {
        row["RepositoryID"]: f"{row['RealmName']}/{row['RepositoryName']}"
        for row in stale_collections
    }

    # Level 1: detach the retiring subtrees without deleting any parent row.
    # Clearing scripts, dropping stage rows and detaching targets first means
    # the later parent deletes only have to satisfy foreign keys whose child
    # rows are already committed-gone.
    _run_in_chunks(
        conn,
        """
        UPDATE Collection
        SET TreatmentCandidateScript = NULL,
            TreatmentScript = NULL
        WHERE CollectionID IN ({placeholders})
        """,
        collection_ids,
    )
    _run_in_chunks(
        conn,
        """
        UPDATE EventType
        SET TargetEventScript = NULL
        WHERE CollectionID IN ({placeholders})
        """,
        collection_ids,
    )

    _run_in_chunks(
        conn,
        "DELETE FROM CandidateStage WHERE CollectionID IN ({placeholders})",
        collection_ids,
    )
    _run_in_chunks(
        conn,
        """
        DELETE FROM EventStage
        WHERE EventTypeID IN (
            SELECT EventTypeID FROM EventType WHERE CollectionID IN ({placeholders})
        )
        """,
        collection_ids,
    )

    _run_in_chunks(
        conn,
        """
        UPDATE Target
        SET LatestEventTypeID = NULL
        WHERE LatestEventTypeID IN (
            SELECT EventTypeID FROM EventType WHERE CollectionID IN ({placeholders})
        )
        """,
        collection_ids,
    )
    conn.commit()

    removable_ids = [
        row["CollectionID"]
        for row in _run_in_chunks(
            conn,
            """
            SELECT c.CollectionID
            FROM Collection c
            WHERE c.CollectionID IN ({placeholders})
              AND NOT EXISTS (
                  SELECT 1
                  FROM TreatmentSummary ts
                  WHERE ts.CollectionID = c.CollectionID
              )
            """,
            collection_ids,
        )
    ]

    if removable_ids:
        # Level 2: drop the event types whose collections are being removed.
        # Their EventStage children were deleted and committed in level 1, so
        # this parent-delete FK check can see them gone.
        _run_in_chunks(
            conn,
            "DELETE FROM EventType WHERE CollectionID IN ({placeholders})",
            removable_ids,
        )
        conn.commit()

        # Level 3: drop the collections themselves.  EventType and
        # CandidateStage children are already committed-deleted, and removable
        # collections have no TreatmentSummary rows, so no FK still points here.
        _run_in_chunks(
            conn,
            "DELETE FROM Collection WHERE CollectionID IN ({placeholders})",
            removable_ids,
        )
        conn.commit()

    # Removability is resolved in Python rather than inline in the DELETE so
    # that a repository which is still referenced is retained and reported
    # instead of aborting the whole retirement: ``ParentRepositoryID IS NULL``
    # only narrows which rows are candidates, it never checks whether another
    # repository still points at one, and FK_Repository_ParentRepository would
    # otherwise reject the delete. Both queries run after the collection
    # deletions above, so they see the post-retirement state.
    repositories_with_collections = {
        row["RepositoryID"]
        for row in _run_in_chunks(
            conn,
            """
            SELECT DISTINCT RepositoryID
            FROM Collection
            WHERE RepositoryID IN ({placeholders})
            """,
            touched_repo_ids,
        )
    }
    repositories_referenced_as_parent = {
        row["ParentRepositoryID"]
        for row in _run_in_chunks(
            conn,
            """
            SELECT DISTINCT ParentRepositoryID
            FROM Repository
            WHERE ParentRepositoryID IN ({placeholders})
            """,
            touched_repo_ids,
        )
    }
    repositories_with_parent = {
        row["RepositoryID"]
        for row in _run_in_chunks(
            conn,
            """
            SELECT RepositoryID
            FROM Repository
            WHERE ParentRepositoryID IS NOT NULL
              AND RepositoryID IN ({placeholders})
            """,
            touched_repo_ids,
        )
    }

    deletable_repo_ids = [
        repository_id
        for repository_id in touched_repo_ids
        if repository_id not in repositories_with_collections
        and repository_id not in repositories_referenced_as_parent
        and repository_id not in repositories_with_parent
    ]
    retained_repo_ids = sorted(set(touched_repo_ids) - set(deletable_repo_ids))
    if retained_repo_ids:
        logger.warning(
            "Keeping %d repository(ies) that are no longer configured but still "
            "referenced or are child repositories: %s",
            len(retained_repo_ids),
            ", ".join(
                f"{repo_labels[repository_id]} (RepositoryID={repository_id})"
                for repository_id in retained_repo_ids
            ),
        )

    if deletable_repo_ids:
        # Level 4: drop the now-orphaned repositories.  Collection and
        # CandidateStage children are already committed-deleted, and the Python
        # analysis above guarantees no surviving collection or child repository
        # still references these rows.
        _run_in_chunks(
            conn,
            """
            DELETE FROM Repository
            WHERE RepositoryID IN ({placeholders})
              AND ParentRepositoryID IS NULL
            """,
            deletable_repo_ids,
        )
        conn.commit()


# ----------------------------------------------------------------------
# Seeding entry points
# ----------------------------------------------------------------------


def seed_app_config_from_csv(
    conn: _ParquetSession,
    config_path: Path,
) -> None:
    validate_app_config(conn, config_path)

    seen_history_keys: set[ConfigHistoryKey] = set()
    active_event_types_by_collection: dict[int, set[str]] = {}

    with config_path.open(encoding="utf-8-sig", newline="") as file:
        reader = csv.DictReader(file)

        for raw_row in reader:
            row = _normalize_csv_row(raw_row)
            seen_history_keys.add(record_config_history(conn, row))

            realm_id = get_or_create_realm(
                conn,
                row["RealmName"],
                row.get("RealmHeaderScript"),
            )
            repository_type_id = get_repository_type(conn, row["RepositoryTypeName"])
            repository_id = get_or_create_repository(
                conn,
                row["RepositoryName"],
                row.get("RepositoryDescription"),
                realm_id,
                repository_type_id,
                row.get("CIID"),
            )
            collection_type_id = get_collection_type(conn, row["CollectionTypeName"])
            treatment_type_id = get_treatment_type(conn, row["TreatmentTypeName"])
            jurisdiction_id = get_jurisdiction(conn, row["JurisdictionName"])

            collection_id = get_or_create_collection(
                conn,
                repository_id=repository_id,
                collection_name=row["CollectionName"],
                collection_type_id=collection_type_id,
                treatment_type_id=treatment_type_id,
                jurisdiction_id=jurisdiction_id,
                data_custodian_id=row.get("DataCustodianID"),
                data_custodian_name=row.get("DataCustodianName"),
                treatment_candidate_script=row.get("TreatmentCandidateScript"),
                treatment_script=row.get("TreatmentScript"),
            )

            active_event_types_by_collection.setdefault(collection_id, set())

            event_type_name = row.get("EventTypeName") or ""
            if event_type_name:
                active_event_types_by_collection[collection_id].add(event_type_name)
                get_or_create_event_type(
                    conn,
                    collection_id=collection_id,
                    event_type_name=event_type_name,
                    event_type_description=row.get("EventTypeDescription"),
                    target_event_script=row.get("TargetEventScript"),
                )

    retire_stale_event_types(conn, active_event_types_by_collection)
    deactivate_removed_config_history(conn, seen_history_keys)
    retire_removed_config_rows(conn, seen_history_keys)

    conn.commit()


def seed_excludes_from_csv(conn: _ParquetSession, csv_path: Path) -> None:
    rows = _validate_exclusion_rows(_read_config_csv(csv_path))

    active_ids = {row["TargetID"] for row in rows}

    lifted_ids = [
        row["TargetID"]
        for row in conn.execute("SELECT TargetID FROM ExcludedTargets").fetchall()
        if row["TargetID"] not in active_ids
    ]

    if lifted_ids:
        logger.warning(
            "Lifting %d exclusion(s) no longer in config: %s",
            len(lifted_ids),
            ", ".join(lifted_ids),
        )
        conn.executemany(
            "DELETE FROM ExcludedTargets WHERE TargetID = ?",
            [(target_id,) for target_id in lifted_ids],
        )

    for row in rows:
        upsert_target_id_name(
            conn,
            [{"TargetID": row["TargetID"], "Name": row["Name"]}],
        )
        get_or_create_excluded_targets(
            conn,
            target_id=row["TargetID"],
            name=row["Name"],
            reason=row["Reason"],
            data_custodian_id=row["DataCustodianID"],
            data_custodian_name=row["DataCustodianName"],
            created_date=row["CreatedDate"],
        )

    conn.execute(
        """
        DELETE FROM CandidateStage
        WHERE TargetID IN (
            SELECT TargetID FROM ExcludedTargets
        )
        """
    )
    conn.commit()


def seed_also_known_as_from_csv(conn: _ParquetSession, csv_path: Path) -> None:
    rows = _validate_aka_rows(_read_config_csv(csv_path))

    active_keys = {(row["TargetID1"], row["TargetID2"]) for row in rows}

    stale_keys = [
        (row["TargetID1"], row["TargetID2"])
        for row in conn.execute("SELECT TargetID1, TargetID2 FROM TargetAka").fetchall()
        if (row["TargetID1"], row["TargetID2"]) not in active_keys
    ]

    if stale_keys:
        logger.warning(
            "Removing %d AKA link(s) no longer in config: %s",
            len(stale_keys),
            ", ".join(f"{first}~{second}" for first, second in stale_keys),
        )
        conn.executemany(
            "DELETE FROM TargetAka WHERE TargetID1 IS NOT DISTINCT FROM ? "
            "AND TargetID2 IS NOT DISTINCT FROM ?",
            stale_keys,
        )

    for row in rows:
        upsert_target_id_name(
            conn,
            [
                {"TargetID": row["TargetID1"], "Name": row["TargetName1"]},
                {"TargetID": row["TargetID2"], "Name": row["TargetName2"]},
            ],
        )
        get_or_create_also_known_as(
            conn,
            target_id_1=row["TargetID1"],
            target_name_1=row["TargetName1"],
            target_id_2=row["TargetID2"],
            target_name_2=row["TargetName2"],
            data_custodian_id=row["DataCustodianID"],
            data_custodian_name=row["DataCustodianName"],
            created_date=row["CreatedDate"],
        )

    conn.commit()


def seed_user_defined_fields(conn: _ParquetSession, csv_path: Path) -> None:
    # Full-sync semantics: deleting or emptying the UDF CSV clears stale UDF
    # column definitions so they no longer drive header exports.
    if not csv_path.exists():
        conn.execute("DELETE FROM UserDefinedField")
        conn.commit()
        return

    rows = _read_udf_rows(csv_path)

    if not rows:
        conn.execute("DELETE FROM UserDefinedField")
        conn.commit()
        return

    realms_by_name = {
        row["RealmName"]: row["RealmID"]
        for row in conn.execute("SELECT RealmID, RealmName FROM Realm").fetchall()
    }

    seen_pairs: set[tuple[str, str]] = set()
    validated_rows: list[tuple[str, int, str]] = []

    for i, row in rows:
        realm_name = (row.get("RealmName") or "").strip()
        udf_id = (row.get("UDFID") or "").strip()
        udf_name = (row.get("UDFName") or "").strip()

        if not realm_name:
            raise ValueError(
                f"UDF CSV row {i}: Mandatory field 'RealmName' is missing or empty."
            )
        if realm_name not in realms_by_name:
            raise ValueError(
                f"UDF CSV row {i}: RealmName '{realm_name}' does not exist in Realm."
            )
        if not udf_id or not udf_name:
            raise ValueError(f"UDF CSV row {i}: UDFID and UDFName are mandatory.")
        if udf_id not in EXPECTED_UDF_KEYS:
            raise ValueError(
                f"UDF CSV row {i}: UDFID '{udf_id}' is unsupported; must be one of "
                f"{sorted(EXPECTED_UDF_KEYS)}."
            )
        if (realm_name, udf_id) in seen_pairs:
            raise ValueError(
                f"UDF CSV row {i}: duplicate UDFID '{udf_id}' for realm '{realm_name}'."
            )

        seen_pairs.add((realm_name, udf_id))
        validated_rows.append((udf_id, realms_by_name[realm_name], udf_name))

    conn.execute("DELETE FROM UserDefinedField")
    conn.executemany(
        "INSERT INTO UserDefinedField (UDFID, RealmID, UDFName) VALUES (?, ?, ?)",
        validated_rows,
    )
    conn.commit()


# ----------------------------------------------------------------------
# Store-level sync API
# ----------------------------------------------------------------------


def recreate_database(
    store: DuckDbParquetStore,
    app_config_csv: Path,
    udf_csv: Path,
    excludes_csv: Path,
    aka_csv: Path,
) -> None:
    """Rebuild schema, reference data and every config-driven table."""
    # initialise() wipes committed Parquet state, then applies the schema DDL
    # (open() rebuilds the schema on every connect) plus reference seed data.
    store.initialise()
    with store.connect() as conn:
        seed_app_config_from_csv(conn, app_config_csv)
        seed_user_defined_fields(conn, udf_csv)
        seed_excludes_from_csv(conn, excludes_csv)
        seed_also_known_as_from_csv(conn, aka_csv)


def reload_configuration(store: DuckDbParquetStore, app_config_csv: Path) -> None:
    with store.connect() as conn:
        seed_app_config_from_csv(conn, app_config_csv)


def reload_excludes(store: DuckDbParquetStore, excludes_csv: Path) -> None:
    with store.connect() as conn:
        seed_excludes_from_csv(conn, excludes_csv)


def reload_user_defined_fields(store: DuckDbParquetStore, udf_csv: Path) -> None:
    """Reload UDF definitions so CSV updates take effect on existing databases."""
    with store.connect() as conn:
        seed_user_defined_fields(conn, udf_csv)


def reload_also_known_as(store: DuckDbParquetStore, aka_csv: Path) -> None:
    with store.connect() as conn:
        seed_also_known_as_from_csv(conn, aka_csv)


__all__ = [
    "ConfigHistoryKey",
    "deactivate_removed_config_history",
    "get_collection_type",
    "get_jurisdiction",
    "get_or_create_also_known_as",
    "get_or_create_collection",
    "get_or_create_event_type",
    "get_or_create_excluded_targets",
    "get_or_create_realm",
    "get_or_create_repository",
    "get_repository_type",
    "get_treatment_type",
    "insert_config_history_row",
    "record_config_history",
    "recreate_database",
    "reload_also_known_as",
    "reload_configuration",
    "reload_excludes",
    "reload_user_defined_fields",
    "retire_removed_config_rows",
    "retire_stale_event_types",
    "seed_also_known_as_from_csv",
    "seed_app_config_from_csv",
    "seed_excludes_from_csv",
    "seed_user_defined_fields",
    "validate_app_config",
]