"""Target-name preservation, event staging, and exclusion/AKA config reconciliation."""

import logging
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from azrael.sqlite.config import reload_also_known_as, reload_excludes
from azrael.sqlite.store import SqliteAzraelStore, upsert_target_id_name
from conftest import EventChain, write_csv

EXCLUDES_CSV_HEADER = "TargetID,Name,Reason,DataCustodianID,DataCustodianName,CreatedDate\n"

AKA_CSV_HEADER = (
    "TargetID1,TargetName1,TargetID2,TargetName2,"
    "DataCustodianID,DataCustodianName,CreatedDate\n"
)


def _target_name(conn: sqlite3.Connection, target_id: str) -> str:
    row = conn.execute("SELECT Name FROM Target WHERE TargetID = ?", (target_id,)).fetchone()
    assert row is not None
    return row["Name"]


def _staged_event_count(conn: sqlite3.Connection) -> int:
    return conn.execute("SELECT COUNT(*) AS n FROM EventStage").fetchone()["n"]


def _staged_candidate(target_id: str, ctx: EventChain) -> dict[str, Any]:
    """A row carrying every CandidateStage NOT NULL field."""
    return {
        "TargetID": target_id,
        "RepositoryID": ctx.repository_id,
        "CollectionID": ctx.collection_id,
        "JurisdictionID": ctx.jurisdiction_id,
        "SourceOfCollection": "test.source",
        "SourceQueryKey": "key-1",
        "SourceQueryStartDate": "2010-01-01",
        "SourceQueryEndDate": "2010-01-31",
        "NumberOfRecords": 1,
        "QueryDate": "2026-01-01",
    }


def _event_row(target_id: str, name: str | None, ctx: EventChain) -> dict[str, Any]:
    return {
        "TargetID": target_id,
        "Name": name,
        "EventTypeID": ctx.event_type_id,
        "SourceOfCollection": "test.source",
        "SourceCollectionKey": "key-1",
        "SourceCollectionDate": "2010-01-01",
        "QueryDate": "2026-01-01",
    }


# ----------------------------------------------------------------------
# Config reconciliation
# ----------------------------------------------------------------------


def test_reload_excludes_seeds_exclusion_and_drops_staged_candidates(
    store: SqliteAzraelStore,
    entities,
    tmp_path: Path,
) -> None:
    """Excluded targets are recorded, and their staged candidates are dropped."""
    ctx = entities.event_context()
    entities.target("ACC-777666", "Acme Holdings")

    store.stage_candidates([_staged_candidate("ACC-777666", ctx)], ctx.realm_id, stage_run_id="test-run")
    assert store.get_candidates_for_treatment(ctx.realm_id, "test-run"), "expected a staged candidate"

    csv_path = write_csv(
        tmp_path,
        "excludes.csv",
        EXCLUDES_CSV_HEADER,
        "ACC-777666,Acme Holdings,Legal Hold,CUST-202,Jordan Custodian,2026-09-05\n",
    )

    reload_excludes(store, csv_path)

    assert "ACC-777666" in store.get_excluded_target_ids()
    assert store.get_candidates_for_treatment(ctx.realm_id, "test-run") == []


def test_reload_excludes_lifts_ids_no_longer_in_config(
    store: SqliteAzraelStore, tmp_path: Path
) -> None:
    """A full-sync CSV is authoritative: rows it omits are un-excluded."""
    first = write_csv(
        tmp_path,
        "excludes_one.csv",
        EXCLUDES_CSV_HEADER,
        "ACC-777666,Acme Holdings,Legal Hold,CUST-202,Jordan Custodian,2026-09-05\n",
    )
    second = write_csv(tmp_path, "excludes_empty.csv", EXCLUDES_CSV_HEADER, "")

    reload_excludes(store, first)
    assert "ACC-777666" in store.get_excluded_target_ids()

    reload_excludes(store, second)
    assert store.get_excluded_target_ids() == set()


def test_reload_excludes_refreshes_mutable_attributes(
    store: SqliteAzraelStore, tmp_path: Path
) -> None:
    """Re-loading an exclusion CSV updates its attributes instead of dropping edits."""
    first = write_csv(
        tmp_path,
        "excludes_v1.csv",
        EXCLUDES_CSV_HEADER,
        "ACC-777666,Acme Holdings,Legal Hold,CUST-202,Jordan Custodian,2026-09-05\n",
    )
    second = write_csv(
        tmp_path,
        "excludes_v2.csv",
        EXCLUDES_CSV_HEADER,
        "ACC-777666,Acme Holdings,Regulatory Request,CUST-301,Morgan Custodian,2026-09-06\n",
    )

    reload_excludes(store, first)
    reload_excludes(store, second)

    with store.connect() as conn:
        row = conn.execute(
            "SELECT Reason, DataCustodianID, DataCustodianName, CreatedDate "
            "FROM ExcludedTargets WHERE TargetID = ?",
            ("ACC-777666",),
        ).fetchone()

    assert row is not None
    assert row["Reason"] == "Regulatory Request"
    assert row["DataCustodianID"] == "CUST-301"
    assert row["DataCustodianName"] == "Morgan Custodian"
    assert row["CreatedDate"] == "2026-09-06"


def test_reload_also_known_as_seeds_both_targets_and_the_pair(
    store: SqliteAzraelStore, tmp_path: Path
) -> None:
    """An AKA row records the pair and gives both targets a name."""
    csv_path = write_csv(
        tmp_path,
        "aka.csv",
        AKA_CSV_HEADER,
        "ACC-777666,Acme Holdings,ACC-555555,Acme Holdings Ltd,"
        "CUST-202,Jordan Custodian,2026-09-06\n",
    )

    reload_also_known_as(store, csv_path)

    relationships = store.get_target_aka()
    assert [(r.TargetID1, r.TargetID2) for r in relationships] == [("ACC-777666", "ACC-555555")]

    with store.connect() as conn:
        assert _target_name(conn, "ACC-777666") == "Acme Holdings"
        assert _target_name(conn, "ACC-555555") == "Acme Holdings Ltd"


# ----------------------------------------------------------------------
# Target name preservation
# ----------------------------------------------------------------------


@pytest.mark.parametrize("blank", [None, "", "   ", "\t"])
def test_blank_name_never_overwrites_known_target_name(store: SqliteAzraelStore, blank) -> None:
    """A provider row without a usable Name must not wipe a known name."""
    with store.connect() as conn:
        conn.execute("INSERT INTO Target (TargetID, Name) VALUES ('ACC-123456', 'Original Name')")
        conn.commit()

        upsert_target_id_name(conn, [{"TargetID": "ACC-123456", "Name": blank}])
        conn.commit()

        assert _target_name(conn, "ACC-123456") == "Original Name"


def test_row_missing_name_key_entirely_is_preserved(store: SqliteAzraelStore) -> None:
    """Scripts that omit the field altogether must not crash or blank the name."""
    with store.connect() as conn:
        conn.execute("INSERT INTO Target (TargetID, Name) VALUES ('ACC-123456', 'Original Name')")
        conn.commit()

        upsert_target_id_name(conn, [{"TargetID": "ACC-123456"}])
        conn.commit()

        assert _target_name(conn, "ACC-123456") == "Original Name"


@pytest.mark.parametrize("blank", [None, "", "   "])
def test_new_target_without_name_falls_back_to_target_id(store: SqliteAzraelStore, blank) -> None:
    """Target.Name is NOT NULL, so a nameless new target falls back to its ID."""
    with store.connect() as conn:
        upsert_target_id_name(conn, [{"TargetID": "ACC-123456", "Name": blank}])
        conn.commit()

        assert _target_name(conn, "ACC-123456") == "ACC-123456"


def test_supplied_name_still_overwrites_and_is_trimmed(store: SqliteAzraelStore) -> None:
    """A genuinely corrected name must win, and blank padding is normalised."""
    with store.connect() as conn:
        conn.execute("INSERT INTO Target (TargetID, Name) VALUES ('ACC-123456', 'Original Name')")
        conn.commit()

        upsert_target_id_name(conn, [{"TargetID": "ACC-123456", "Name": "  New Name "}])
        conn.commit()

        assert _target_name(conn, "ACC-123456") == "New Name"


def test_legacy_empty_name_is_healed_on_blank_input(store: SqliteAzraelStore) -> None:
    """Pre-existing blank names are backfilled instead of degrading reports."""
    with store.connect() as conn:
        conn.execute("INSERT INTO Target (TargetID, Name) VALUES ('ACC-123456', '')")
        conn.commit()

        upsert_target_id_name(conn, [{"TargetID": "ACC-123456", "Name": None}])
        conn.commit()

        assert _target_name(conn, "ACC-123456") == "ACC-123456"


# ----------------------------------------------------------------------
# Event staging
# ----------------------------------------------------------------------


def test_save_events_keeps_rows_and_warns_on_blank_name(
    store: SqliteAzraelStore,
    entities,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Blank names must not drop event rows (they drive eligibility) nor crash."""
    ctx = entities.event_context()

    with caplog.at_level(logging.WARNING):
        store.save_events([_event_row("ACC-123456", None, ctx)])

    with store.connect() as conn:
        assert _target_name(conn, "ACC-123456") == "ACC-123456"
        assert _staged_event_count(conn) == 1

    assert "without a usable Name" in caplog.text


def test_save_events_preserves_known_name_and_stages_event(
    store: SqliteAzraelStore, entities
) -> None:
    """Re-ingesting without a name keeps the known name but still stages the event."""
    ctx = entities.event_context()
    entities.target("ACC-123456", "Original Name")

    store.save_events([_event_row("ACC-123456", "", ctx)])

    with store.connect() as conn:
        assert _target_name(conn, "ACC-123456") == "Original Name"
        assert _staged_event_count(conn) == 1


def test_save_events_deduplicates_repeated_target_and_event_type(
    store: SqliteAzraelStore, entities
) -> None:
    """A (TargetID, EventTypeID) pair is staged once, not once per provider row."""
    ctx = entities.event_context()

    store.save_events([_event_row("ACC-123456", "Acme Holdings", ctx)] * 2)

    with store.connect() as conn:
        assert _staged_event_count(conn) == 1


def test_save_events_updates_latest_event_columns(store: SqliteAzraelStore, entities) -> None:
    """The most recent SourceCollectionDate drives Target's latest-event summary."""
    ctx = entities.event_context()

    store.save_events([_event_row("ACC-123456", "Acme Holdings", ctx)])

    with store.connect() as conn:
        row = conn.execute(
            "SELECT LatestSourceCollectionDate FROM Target WHERE TargetID = ?", ("ACC-123456",)
        ).fetchone()

    assert row["LatestSourceCollectionDate"] == "2010-01-01"
