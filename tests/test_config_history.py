"""Config versioning and CSV-driven reconciliation against a packaged store.

Seeding used to be driven by a patched ``db.core.DB_PATH`` and a lone
``application_config.csv``. It now takes an explicit store plus all four config
CSVs, so the fixtures write real files and assertions read back through the
store's own API (``get_event_contexts`` and ``get_candidate_contexts``) instead
of hand-rolled joins.
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest
from azrael.sqlite.config import (
    deactivate_removed_config_history,
    record_config_history,
    recreate_database,
    reload_configuration,
)
from azrael.sqlite.store import SqliteAzraelStore

CONFIG_COLUMNS = (
    "RealmName",
    "RealmHeaderScript",
    "RepositoryTypeName",
    "RepositoryName",
    "RepositoryDescription",
    "CIID",
    "DataCustodianID",
    "DataCustodianName",
    "CollectionName",
    "CollectionTypeName",
    "TreatmentTypeName",
    "JurisdictionName",
    "TreatmentCandidateScript",
    "TreatmentScript",
    "EventTypeName",
    "EventTypeDescription",
    "TargetEventScript",
)

CONFIG_HEADER = ",".join(CONFIG_COLUMNS) + "\n"

CONFIG_DEFAULTS = {
    "RealmName": "BILLING",
    "RealmHeaderScript": "find_billing_header",
    "RepositoryTypeName": "SOR",
    "RepositoryName": "INVSYS",
    "RepositoryDescription": "Legacy Invoicing System",
    "CIID": "1001",
    "DataCustodianID": "CUST-101",
    "DataCustodianName": "Alex Custodian",
    "CollectionName": "account_profile",
    "CollectionTypeName": "Master Data",
    "TreatmentTypeName": "Purge",
    "JurisdictionName": "AU",
    "TreatmentCandidateScript": "",
    "TreatmentScript": "",
    "EventTypeName": "",
    "EventTypeDescription": "",
    "TargetEventScript": "",
}

UDF_HEADER = "RealmName,UDFID,UDFName\n"
EXCLUSION_HEADER = (
    "TargetID,Name,Reason,DataCustodianID,DataCustodianName,CreatedDate\n"
)
AKA_HEADER = (
    "TargetID1,TargetName1,TargetID2,TargetName2,"
    "DataCustodianID,DataCustodianName,CreatedDate\n"
)


def config_entry(**overrides: str) -> dict[str, str]:
    return {**CONFIG_DEFAULTS, **overrides}


def config_line(**overrides: str) -> str:
    merged = config_entry(**overrides)
    return ",".join(merged[column] for column in CONFIG_COLUMNS)


def write_app_config(directory: Path, name: str, *lines: str) -> Path:
    path = directory / name
    body = "".join(f"{line}\n" for line in lines)
    path.write_text(CONFIG_HEADER + body, encoding="utf-8")
    return path


@pytest.fixture
def config_dir(tmp_path: Path) -> dict[str, Path]:
    """Paths for the four config CSVs, with the three non-app files empty."""
    paths = {
        "excludes": tmp_path / "exclusions.csv",
        "aka": tmp_path / "also_known_as.csv",
        "udf": tmp_path / "user_defined_fields.csv",
    }
    paths["excludes"].write_text(EXCLUSION_HEADER, encoding="utf-8")
    paths["aka"].write_text(AKA_HEADER, encoding="utf-8")
    paths["udf"].write_text(UDF_HEADER, encoding="utf-8")
    return paths


def seed(store: SqliteAzraelStore, config_dir: dict[str, Path], app_config: Path) -> None:
    """Rebuild schema and every config-driven table from the four CSVs."""
    recreate_database(
        store,
        app_config_csv=app_config,
        udf_csv=config_dir["udf"],
        excludes_csv=config_dir["excludes"],
        aka_csv=config_dir["aka"],
    )


def history_rows(store: SqliteAzraelStore) -> list[dict]:
    """All ConfigEntryHistory versions, oldest first."""
    with store.connect() as conn:
        return [
            dict(row)
            for row in conn.execute(
                "SELECT * FROM ConfigEntryHistory ORDER BY VersionID"
            )
        ]


def realm_id_by_name(store: SqliteAzraelStore, name: str) -> int | None:
    with store.connect() as conn:
        row = conn.execute(
            "SELECT RealmID FROM Realm WHERE RealmName = ?", (name,)
        ).fetchone()
    return row["RealmID"] if row is not None else None


def repository_id_by_name(store: SqliteAzraelStore, name: str, realm_name: str) -> int | None:
    """Resolve a repository by the pair the schema actually keys on."""
    with store.connect() as conn:
        row = conn.execute(
            """
            SELECT r.RepositoryID AS RepositoryID
            FROM Repository r
            INNER JOIN Realm rm ON r.RealmID = rm.RealmID
            WHERE r.RepositoryName = ? AND rm.RealmName = ?
            """,
            (name, realm_name),
        ).fetchone()
    return row["RepositoryID"] if row is not None else None


def event_scripts(store: SqliteAzraelStore) -> list[str]:
    """Event scripts the sync will run, via the store's own context API."""
    return [script for script, _context in store.get_event_contexts()]


def candidate_scripts(store: SqliteAzraelStore, realm_name: str) -> list[str]:
    """Candidate scripts configured for one realm, via the store's context API."""
    realm_id = realm_id_by_name(store, realm_name)
    if realm_id is None:
        return []
    return [
        script
        for script, _context in store.get_candidate_contexts(realm_id)
    ]


def live_collections(store: SqliteAzraelStore) -> list[tuple[str, str, str]]:
    with store.connect() as conn:
        rows = conn.execute(
            """
            SELECT rm.RealmName AS RealmName,
                   r.RepositoryName AS RepositoryName,
                   c.CollectionName AS CollectionName
            FROM Collection c
            INNER JOIN Repository r ON c.RepositoryID = r.RepositoryID
            INNER JOIN Realm rm ON r.RealmID = rm.RealmID
            ORDER BY c.CollectionID
            """
        ).fetchall()
    return [
        (row["RealmName"], row["RepositoryName"], row["CollectionName"])
        for row in rows
    ]


def collection_chain(store: SqliteAzraelStore, name: str) -> dict:
    """IDs needed to hang treatment history off one collection."""
    with store.connect() as conn:
        rows = conn.execute(
            """
            SELECT c.CollectionID,
                   r.RepositoryID,
                   c.JurisdictionID,
                   rm.RealmID
            FROM Collection c
            INNER JOIN Repository r ON c.RepositoryID = r.RepositoryID
            INNER JOIN Realm rm ON r.RealmID = rm.RealmID
            WHERE c.CollectionName = ?
            """,
            (name,),
        ).fetchall()
    assert len(rows) == 1, (
        f"collection name {name!r} matched {len(rows)} rows; "
        "pass a unique name or add a repository/realm discriminator"
    )
    return dict(rows[0])


# ----------------------------------------------------------------------
# ConfigEntryHistory versioning
# ----------------------------------------------------------------------


@pytest.fixture
def history_conn(store: SqliteAzraelStore) -> Iterator[sqlite3.Connection]:
    """One long-lived connection, so history writes and reads share state."""
    conn = sqlite3.connect(store.db_path)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
    finally:
        conn.commit()
        conn.close()


def versions(history_conn: sqlite3.Connection) -> list[dict]:
    return [
        dict(row)
        for row in history_conn.execute(
            "SELECT * FROM ConfigEntryHistory ORDER BY VersionID"
        )
    ]


def active(history_conn: sqlite3.Connection) -> list[dict]:
    return [
        dict(row)
        for row in history_conn.execute(
            "SELECT * FROM ConfigEntryHistory WHERE EntryStatus = 'A' ORDER BY VersionID"
        )
    ]


def statuses(history_conn: sqlite3.Connection) -> dict[int, str]:
    return {
        row["VersionID"]: row["EntryStatus"]
        for row in history_conn.execute(
            "SELECT VersionID, EntryStatus FROM ConfigEntryHistory"
        )
    }


def test_unchanged_row_does_not_append_a_new_version(
    history_conn: sqlite3.Connection,
) -> None:
    record_config_history(history_conn, config_entry())
    record_config_history(history_conn, config_entry())

    rows = versions(history_conn)
    assert len(rows) == 1
    assert rows[0]["EntryStatus"] == "A"


def test_changed_row_supersedes_previous_version(
    history_conn: sqlite3.Connection,
) -> None:
    key = record_config_history(history_conn, config_entry())
    same_key = record_config_history(
        history_conn, config_entry(DataCustodianName="Paul Custodian")
    )

    assert key == same_key

    rows = versions(history_conn)
    assert [row["EntryStatus"] for row in rows] == ["I", "A"]
    assert rows[1]["EntryRowJson"] != rows[0]["EntryRowJson"]
    assert len(active(history_conn)) == 1


def test_revert_to_previous_payload_reuses_original_version_id(
    history_conn: sqlite3.Connection,
) -> None:
    record_config_history(history_conn, config_entry())
    record_config_history(
        history_conn, config_entry(DataCustodianName="Paul Custodian")
    )
    record_config_history(history_conn, config_entry())

    assert len(versions(history_conn)) == 2
    assert statuses(history_conn) == {1: "A", 2: "I"}


def test_only_one_active_version_ever_per_key_tuple(
    history_conn: sqlite3.Connection,
) -> None:
    for custodian in ("Alex", "Sam", "Taylor", "Jordan"):
        record_config_history(
            history_conn, config_entry(DataCustodianName=custodian)
        )

    assert len(versions(history_conn)) == 4
    active_rows_ = active(history_conn)
    assert len(active_rows_) == 1
    assert '"DataCustodianName":"Jordan"' in active_rows_[0]["EntryRowJson"]


def test_duplicate_active_history_rows_are_collapsed_even_when_unchanged(
    history_conn: sqlite3.Connection,
) -> None:
    """Duplicate active rows must collapse even when the incoming hash matches."""
    entry = config_entry()
    record_config_history(history_conn, entry)
    first = versions(history_conn)[0]

    history_conn.execute(
        """
        INSERT INTO ConfigEntryHistory (
            RealmName, RepositoryName, CollectionName, JurisdictionName,
            EntryRowJson, EntryRowHash, EntryStatus, CreatedDateTimeUTC
        )
        VALUES (?, ?, ?, ?, ?, ?, 'A', '2026-01-01T00:00:00Z')
        """,
        (
            first["RealmName"],
            first["RepositoryName"],
            first["CollectionName"],
            first["JurisdictionName"],
            first["EntryRowJson"],
            first["EntryRowHash"],
        ),
    )
    assert len(active(history_conn)) == 2

    record_config_history(history_conn, entry)
    assert len(active(history_conn)) == 1


def test_history_is_versioned_per_realm_repository_collection_and_jurisdiction(
    history_conn: sqlite3.Connection,
) -> None:
    record_config_history(history_conn, config_entry())
    record_config_history(history_conn, config_entry(RealmName="SALES"))
    record_config_history(history_conn, config_entry(RepositoryName="CRMAU"))
    record_config_history(history_conn, config_entry(CollectionName="invoice_history"))
    record_config_history(history_conn, config_entry(JurisdictionName="NZ"))

    assert len(versions(history_conn)) == 5
    assert len(active(history_conn)) == 5


def test_history_payload_covers_the_whole_config_row(
    history_conn: sqlite3.Connection,
) -> None:
    """The snapshot is the config row verbatim, so any extra column is a change."""
    record_config_history(history_conn, config_entry())
    with_extra_column = record_config_history(
        history_conn,
        {
            **config_entry(),
            "Notes": "added later",
        },
    )

    assert with_extra_column == ("BILLING", "INVSYS", "account_profile", "AU")
    assert len(versions(history_conn)) == 2
    assert '"Notes":"added later"' in versions(history_conn)[-1]["EntryRowJson"]


def test_removed_config_rows_are_deactivated(
    history_conn: sqlite3.Connection,
) -> None:
    record_config_history(history_conn, config_entry())
    record_config_history(history_conn, config_entry(RealmName="SALES"))

    deactivate_removed_config_history(
        history_conn, {("BILLING", "INVSYS", "account_profile", "AU")}
    )

    assert statuses(history_conn) == {1: "A", 2: "I"}
    assert active(history_conn)[0]["RealmName"] == "BILLING"


def test_deactivation_with_no_active_keys_deactivates_everything(
    history_conn: sqlite3.Connection,
) -> None:
    record_config_history(history_conn, config_entry())

    deactivate_removed_config_history(history_conn, set())

    assert statuses(history_conn) == {1: "I"}
    assert active(history_conn) == []


def test_deactivation_is_idempotent(history_conn: sqlite3.Connection) -> None:
    record_config_history(history_conn, config_entry())
    active_key = ("BILLING", "INVSYS", "account_profile", "AU")

    deactivate_removed_config_history(history_conn, {active_key})
    deactivate_removed_config_history(history_conn, {active_key})

    assert len(versions(history_conn)) == 1
    assert statuses(history_conn) == {1: "A"}


# ----------------------------------------------------------------------
# Versioning across recreate and reload
# ----------------------------------------------------------------------


def test_versions_survive_recreate_and_reload(
    store: SqliteAzraelStore, config_dir: dict[str, Path], tmp_path: Path
) -> None:
    v1 = write_app_config(tmp_path, "app_v1.csv", config_line())
    seed(store, config_dir, v1)

    rows = history_rows(store)
    assert len(rows) == 1
    assert rows[0]["EntryStatus"] == "A"
    first_version_id = rows[0]["VersionID"]

    reload_configuration(store, v1)
    assert history_rows(store) == rows

    v2 = write_app_config(
        tmp_path,
        "app_v2.csv",
        config_line(DataCustodianName="Paul Custodian"),
    )
    reload_configuration(store, v2)

    rows = history_rows(store)
    assert [(row["VersionID"], row["EntryStatus"]) for row in rows] == [
        (first_version_id, "I"),
        (first_version_id + 1, "A"),
    ]

    reload_configuration(store, v1)

    rows = history_rows(store)
    assert len(rows) == 2
    assert {row["VersionID"]: row["EntryStatus"] for row in rows} == {
        first_version_id: "A",
        first_version_id + 1: "I",
    }


def test_renamed_event_type_retires_old_target_event_script(
    store: SqliteAzraelStore, config_dir: dict[str, Path], tmp_path: Path
) -> None:
    """Renaming an EventTypeName must disable the old EventType's script."""
    v1 = write_app_config(
        tmp_path,
        "app_v1.csv",
        config_line(
            EventTypeName="old_event_name",
            TargetEventScript="find_last_event_erp_close",
        ),
    )
    v2 = write_app_config(
        tmp_path,
        "app_v2.csv",
        config_line(
            EventTypeName="new_event_name",
            TargetEventScript="find_last_event_paygw_tx",
        ),
    )

    seed(store, config_dir, v1)
    reload_configuration(store, v2)

    assert event_scripts(store) == ["find_last_event_paygw_tx"]


def test_removed_config_row_is_deactivated_end_to_end(
    store: SqliteAzraelStore, config_dir: dict[str, Path], tmp_path: Path
) -> None:
    two_rows = write_app_config(
        tmp_path,
        "app_two.csv",
        config_line(),
        config_line(
            RealmName="SALES",
            RealmHeaderScript="find_sales_header",
            CollectionName="vendor_master",
        ),
    )
    one_row = write_app_config(tmp_path, "app_one.csv", config_line())

    seed(store, config_dir, two_rows)
    reload_configuration(store, one_row)

    rows = history_rows(store)
    billing_rows = [row for row in rows if row["RealmName"] == "BILLING"]
    sales_rows = [row for row in rows if row["RealmName"] == "SALES"]

    assert {row["EntryStatus"] for row in billing_rows} == {"A"}
    assert {row["EntryStatus"] for row in sales_rows} == {"I"}


def test_repository_name_reused_across_realms_keeps_distinct_rows(
    store: SqliteAzraelStore, config_dir: dict[str, Path], tmp_path: Path
) -> None:
    """RepositoryName is only unique per realm, so one name yields two rows."""
    config = write_app_config(
        tmp_path,
        "app_realms.csv",
        config_line(),
        config_line(
            RealmName="SALES",
            RealmHeaderScript="find_sales_header",
            CollectionName="vendor_master",
        ),
    )

    seed(store, config_dir, config)
    reload_configuration(store, config)

    with store.connect() as conn:
        repositories = [
            (row["RepositoryName"], row["RealmName"])
            for row in conn.execute(
                """
                SELECT r.RepositoryName AS RepositoryName, rm.RealmName AS RealmName
                FROM Repository r
                INNER JOIN Realm rm ON r.RealmID = rm.RealmID
                ORDER BY r.RepositoryID
                """
            )
        ]
        active_keys = {
            (row["RealmName"], row["RepositoryName"], row["CollectionName"])
            for row in conn.execute(
                """
                SELECT RealmName, RepositoryName, CollectionName
                FROM ConfigEntryHistory
                WHERE EntryStatus = 'A'
                """
            )
        }

    assert sorted(repositories) == [("INVSYS", "BILLING"), ("INVSYS", "SALES")]
    assert realm_id_by_name(store, "BILLING") != realm_id_by_name(store, "SALES")
    assert live_collections(store) == [
        ("BILLING", "INVSYS", "account_profile"),
        ("SALES", "INVSYS", "vendor_master"),
    ]
    assert active_keys == {
        ("BILLING", "INVSYS", "account_profile"),
        ("SALES", "INVSYS", "vendor_master"),
    }


# ----------------------------------------------------------------------
# Retirement of removed config rows
# ----------------------------------------------------------------------


def test_removed_config_row_stops_event_sync_and_treatment(
    store: SqliteAzraelStore, config_dir: dict[str, Path], tmp_path: Path
) -> None:
    retained = config_line(
        TreatmentCandidateScript="find_candidate_collections_quotesys_prospect",
        EventTypeName="InvoiceEvent",
        TargetEventScript="find_last_event_paygw_tx",
    )
    removed = config_line(
        RealmName="SALES",
        RealmHeaderScript="find_sales_header",
        RepositoryName="ORSRC",
        CollectionName="vendor_master",
        TreatmentCandidateScript="find_candidate_collections_invsys",
        EventTypeName="VendorEvent",
        TargetEventScript="find_last_event_invsys",
    )

    seed(
        store,
        config_dir,
        write_app_config(tmp_path, "app_two.csv", retained, removed),
    )
    assert candidate_scripts(
        store, "SALES"
    ) == ["find_candidate_collections_invsys"]
    assert set(event_scripts(store)) == {
        "find_last_event_paygw_tx",
        "find_last_event_invsys",
    }

    reload_configuration(
        store, write_app_config(tmp_path, "app_one.csv", retained)
    )

    assert candidate_scripts(store, "BILLING") == [
        "find_candidate_collections_quotesys_prospect"
    ]
    assert candidate_scripts(store, "SALES") == []
    assert event_scripts(store) == ["find_last_event_paygw_tx"]
    assert live_collections(store) == [("BILLING", "INVSYS", "account_profile")]


def test_jurisdiction_change_does_not_retire_the_live_collection(
    store: SqliteAzraelStore, config_dir: dict[str, Path], tmp_path: Path
) -> None:
    script = "find_candidate_collections_quotesys_prospect"

    seed(
        store,
        config_dir,
        write_app_config(
            tmp_path, "app_au.csv", config_line(TreatmentCandidateScript=script)
        ),
    )
    reload_configuration(
        store,
        write_app_config(
            tmp_path,
            "app_nz.csv",
            config_line(JurisdictionName="NZ", TreatmentCandidateScript=script),
        ),
    )

    assert candidate_scripts(store, "BILLING") == [script]
    assert live_collections(store) == [("BILLING", "INVSYS", "account_profile")]

    with store.connect() as conn:
        row = conn.execute(
            """
            SELECT j.JurisdictionName AS JurisdictionName
            FROM Collection c
            INNER JOIN Jurisdiction j ON c.JurisdictionID = j.JurisdictionID
            """
        ).fetchone()

    assert row is not None, "the live collection has no jurisdiction row"
    assert row["JurisdictionName"] == "NZ"


def test_retired_collection_with_treatment_history_is_made_inert(
    store: SqliteAzraelStore, config_dir: dict[str, Path], tmp_path: Path
) -> None:
    """History protects a removed collection from deletion, but it goes inert."""
    candidate_script = "find_candidate_collections_invsys_invoice_history"

    seed(
        store,
        config_dir,
        write_app_config(
            tmp_path,
            "app.csv",
            config_line(),
            config_line(
                RealmName="SALES",
                RealmHeaderScript="find_sales_header",
                RepositoryName="ORSRC",
                CollectionName="vendor_master",
                TreatmentCandidateScript=candidate_script,
            ),
        ),
    )

    retired = collection_chain(store, "vendor_master")
    with store.connect() as conn:
        conn.execute(
            "INSERT INTO Target (TargetID, Name) VALUES ('ACC-1', 'Test Name')"
        )
        conn.execute(
            "INSERT INTO TreatedTarget (TargetID, TargetName, RealmID) "
            "VALUES ('ACC-1', 'Test Name', ?)",
            (retired["RealmID"],),
        )
        treated_id = conn.execute(
            "SELECT TreatedTargetID FROM TreatedTarget WHERE TargetID = 'ACC-1'"
        ).fetchone()["TreatedTargetID"]
        conn.execute(
            """
            INSERT INTO TreatmentSummary (
                TreatedTargetID, CollectionID, SourceOfCollection, SourceQueryKey,
                SourceQueryStartDate, SourceQueryEndDate, NumberOfRecords, QueryDate,
                TreatmentDate, DataCustodianID, DataCustodianName
            )
            VALUES (?, ?, 'src', 'key', '2026-01-01', '2026-01-02', 1, '2026-01-03',
                    '2026-01-04', 'CUST-101', 'Alex')
            """,
            (treated_id, retired["CollectionID"]),
        )
        conn.execute(
            """
            INSERT INTO CandidateStage (
                TargetID, RepositoryID, CollectionID, JurisdictionID, SourceOfCollection,
                SourceQueryKey, SourceQueryStartDate, SourceQueryEndDate,
                NumberOfRecords, QueryDate
            )
            VALUES ('ACC-1', ?, ?, ?, 'src', 'key', '2026-01-01', '2026-01-02', 1,
                    '2026-01-03')
            """,
            (
                retired["RepositoryID"],
                retired["CollectionID"],
                retired["JurisdictionID"],
            ),
        )
        conn.commit()

    reload_configuration(
        store, write_app_config(tmp_path, "app_one.csv", config_line())
    )

    assert candidate_scripts(store, "BILLING") == []
    assert candidate_scripts(store, "SALES") == []

    with store.connect() as conn:
        retired_row = conn.execute(
            """
            SELECT CollectionName, TreatmentCandidateScript, TreatmentScript
            FROM Collection
            WHERE CollectionID = ?
            """,
            (retired["CollectionID"],),
        ).fetchone()
        staged = conn.execute(
            "SELECT COUNT(*) AS Count FROM CandidateStage"
        ).fetchone()["Count"]
        summaries = conn.execute(
            "SELECT COUNT(*) AS Count FROM TreatmentSummary"
        ).fetchone()["Count"]

    assert retired_row["CollectionName"] == "vendor_master"
    assert retired_row["TreatmentCandidateScript"] is None
    assert retired_row["TreatmentScript"] is None
    assert staged == 0
    assert summaries == 1


def test_retired_repository_still_referenced_as_a_parent_is_retained(
    store: SqliteAzraelStore,
    config_dir: dict[str, Path],
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A repository another repository points at must survive its own retirement."""
    retained = config_line(
        RealmName="SALES",
        RealmHeaderScript="find_sales_header",
        RepositoryName="ORSRC",
        CollectionName="vendor_master",
    )
    removed = config_line(
        RealmName="BILLING",
        RepositoryName="INVSYS",
        CollectionName="account_profile",
    )

    seed(
        store,
        config_dir,
        write_app_config(tmp_path, "app_two.csv", removed, retained),
    )

    parent_id = repository_id_by_name(store, "INVSYS", "BILLING")
    child_id = repository_id_by_name(store, "ORSRC", "SALES")
    assert parent_id is not None and child_id is not None

    with store.connect() as conn:
        conn.execute(
            "UPDATE Repository SET ParentRepositoryID = ? WHERE RepositoryID = ?",
            (parent_id, child_id),
        )
        conn.commit()

    with caplog.at_level(logging.WARNING, logger="azrael.sqlite.config"):
        reload_configuration(store, write_app_config(tmp_path, "app_one.csv", retained))

    assert live_collections(store) == [("SALES", "ORSRC", "vendor_master")]
    with store.connect() as conn:
        assert conn.execute(
            "SELECT COUNT(*) AS Count FROM Repository WHERE RepositoryID = ?",
            (parent_id,),
        ).fetchone()["Count"] == 1
        assert conn.execute(
            "SELECT ParentRepositoryID AS ParentRepositoryID FROM Repository "
            "WHERE RepositoryID = ?",
            (child_id,),
        ).fetchone()["ParentRepositoryID"] == parent_id
    assert "still referenced" in caplog.text


def test_retired_child_repository_is_reported_as_retained(
    store: SqliteAzraelStore,
    config_dir: dict[str, Path],
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A child repository whose only collection was removed must be kept and named."""
    parent = config_line(
        RealmName="BILLING",
        RepositoryName="INVSYS",
        CollectionName="account_profile",
    )
    child = config_line(
        RealmName="SALES",
        RealmHeaderScript="find_sales_header",
        RepositoryName="ORSRC",
        CollectionName="vendor_master",
    )

    seed(
        store,
        config_dir,
        write_app_config(tmp_path, "app_two.csv", parent, child),
    )

    parent_id = repository_id_by_name(store, "INVSYS", "BILLING")
    child_id = repository_id_by_name(store, "ORSRC", "SALES")
    assert parent_id is not None and child_id is not None

    with store.connect() as conn:
        conn.execute(
            "UPDATE Repository SET ParentRepositoryID = ? WHERE RepositoryID = ?",
            (parent_id, child_id),
        )
        conn.commit()

    with caplog.at_level(logging.WARNING, logger="azrael.sqlite.config"):
        reload_configuration(store, write_app_config(tmp_path, "app_one.csv", parent))

    with store.connect() as conn:
        assert conn.execute(
            "SELECT COUNT(*) AS Count FROM Repository WHERE RepositoryID = ?",
            (child_id,),
        ).fetchone()["Count"] == 1
    assert live_collections(store) == [("BILLING", "INVSYS", "account_profile")]
    assert "child repositories" in caplog.text


def test_retired_repository_without_remaining_references_is_deleted(
    store: SqliteAzraelStore, config_dir: dict[str, Path], tmp_path: Path
) -> None:
    """The parent guard must not over-retain: an unreferenced repo still goes."""
    retained = config_line(
        RealmName="SALES",
        RealmHeaderScript="find_sales_header",
        RepositoryName="ORSRC",
        CollectionName="vendor_master",
    )
    removed = config_line(
        RealmName="BILLING",
        RepositoryName="INVSYS",
        CollectionName="account_profile",
    )

    seed(
        store,
        config_dir,
        write_app_config(tmp_path, "app_two.csv", removed, retained),
    )
    removed_repo_id = repository_id_by_name(store, "INVSYS", "BILLING")
    assert removed_repo_id is not None

    reload_configuration(store, write_app_config(tmp_path, "app_one.csv", retained))

    with store.connect() as conn:
        assert conn.execute(
            "SELECT COUNT(*) AS Count FROM Repository"
        ).fetchone()["Count"] == 1
    assert live_collections(store) == [("SALES", "ORSRC", "vendor_master")]
