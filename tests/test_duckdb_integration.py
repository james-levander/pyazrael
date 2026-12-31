"""Integration tests for the DuckDB+Parquet storage backend.

These tests exercise the DuckDB store through the same public surface as the
SQLite backend: config seeding, entity creation, candidate staging, treatment
recording, and config reload.  They validate that the DuckDB backend produces
equivalent results without requiring the full SQLite test suite to run twice.
"""

from __future__ import annotations

import csv
import logging
from pathlib import Path
from typing import Any

import pytest
from azrael.core.models import TargetEvent
from conftest import (
    AKA_CSV,
    APP_CONFIG_CSV,
    EXCLUDES_CSV,
    UDF_CSV,
    candidate_row,
    synced_duckdb_store,
    write_csv,
)
from fixtures.synthetic_paths import SYNTHETIC_CONFIG_DIR


def _collection_refs(store: Any) -> dict[str, Any]:
    """Resolve one seeded collection with its own repository and jurisdiction."""
    with store.connect() as conn:
        row = conn.execute(
            "SELECT CollectionID, RepositoryID, JurisdictionID "
            "FROM Collection LIMIT 1"
        ).fetchone()
    assert row is not None
    return {
        "CollectionID": row["CollectionID"],
        "RepositoryID": row["RepositoryID"],
        "JurisdictionID": row["JurisdictionID"],
    }


def _repository_id(store: Any, realm_name: str, repository_name: str) -> int:
    """Resolve one seeded repository's ID by realm and repository name."""
    with store.connect() as conn:
        row = conn.execute(
            "SELECT r.RepositoryID AS RepositoryID FROM Repository r "
            "INNER JOIN Realm rm ON r.RealmID = rm.RealmID "
            "WHERE rm.RealmName = ? AND r.RepositoryName = ?",
            [realm_name, repository_name],
        ).fetchone()
    assert row is not None
    return row["RepositoryID"]


class TestDuckDbConfigSeeding:
    """Config CSV seeding produces the expected reference and config rows."""

    def test_recreate_database_seeds_all_tables(self, tmp_path: Path) -> None:
        store = synced_duckdb_store(tmp_path)
        with store.connect() as conn:
            repos = conn.execute("SELECT COUNT(*) AS n FROM Repository").fetchone()["n"]
            colls = conn.execute("SELECT COUNT(*) AS n FROM Collection").fetchone()["n"]
            events = conn.execute("SELECT COUNT(*) AS n FROM EventType").fetchone()["n"]
        assert repos > 0
        assert colls > 0
        assert events > 0

    def test_recreate_database_is_idempotent(self, tmp_path: Path) -> None:
        store = synced_duckdb_store(tmp_path)
        with store.connect() as conn:
            first_count = conn.execute("SELECT COUNT(*) AS n FROM Collection").fetchone()["n"]
        from azrael.duckdb.config import recreate_database

        recreate_database(
            store,
            app_config_csv=APP_CONFIG_CSV,
            udf_csv=UDF_CSV,
            excludes_csv=EXCLUDES_CSV,
            aka_csv=AKA_CSV,
        )
        with store.connect() as conn:
            second_count = conn.execute("SELECT COUNT(*) AS n FROM Collection").fetchone()["n"]
        assert first_count == second_count

    def test_parquet_files_are_written(self, tmp_path: Path) -> None:
        store = synced_duckdb_store(tmp_path)
        data_dir = store.data_dir
        parquet_files = list(data_dir.glob("*.parquet"))
        assert len(parquet_files) > 0
        assert (data_dir / "manifest.json").exists()

    def test_store_persistence_across_sessions(self, tmp_path: Path) -> None:
        store = synced_duckdb_store(tmp_path)
        with store.connect() as conn:
            count_before = conn.execute("SELECT COUNT(*) AS n FROM Collection").fetchone()["n"]
        with store.connect() as conn:
            count_after = conn.execute("SELECT COUNT(*) AS n FROM Collection").fetchone()["n"]
        assert count_before == count_after

    def test_write_back_failure_leaves_on_disk_state_untouched(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A staging failure during write-back must not rename any table file."""
        from azrael.duckdb import store as duckdb_store

        store = synced_duckdb_store(tmp_path)
        refs = _collection_refs(store)
        real_sql_path = duckdb_store._sql_path

        def failing_sql_path(path: Path) -> str:
            if path.name.startswith("EventType.parquet."):
                raise RuntimeError("simulated COPY failure")
            return real_sql_path(path)

        with store.connect() as conn:
            conn.execute(
                "INSERT INTO Realm (RealmID, RealmName, RealmHeaderScript) "
                "VALUES (?, ?, ?)",
                [999, "Crash Realm", "crash"],
            )
            conn.execute(
                "INSERT INTO EventType (EventTypeID, CollectionID, EventTypeName) "
                "VALUES (?, ?, ?)",
                [9999, refs["CollectionID"], "Crash Event"],
            )
            monkeypatch.setattr(duckdb_store, "_sql_path", failing_sql_path)
            with pytest.raises(RuntimeError, match="simulated COPY failure"):
                conn.commit()

        with store.connect() as conn:
            realm_count = conn.execute(
                "SELECT COUNT(*) AS n FROM Realm WHERE RealmID = 999"
            ).fetchone()["n"]
            event_count = conn.execute(
                "SELECT COUNT(*) AS n FROM EventType WHERE EventTypeID = 9999"
            ).fetchone()["n"]
        assert realm_count == 0
        assert event_count == 0

        tmp_dir = store.data_dir / duckdb_store.TEMP_DIR_NAME
        assert list(tmp_dir.glob("*.parquet.*")) == []


class TestDuckDbEntityFactory:
    """EntityFactory works correctly with the DuckDB backend."""

    def test_create_full_chain(self, duckdb_entities: Any) -> None:
        chain = duckdb_entities.event_context()
        assert chain.realm_id > 0
        assert chain.repository_id > 0
        assert chain.collection_id > 0
        assert chain.event_type_id > 0
        assert chain.jurisdiction_id > 0

    def test_target_upsert(self, duckdb_entities: Any) -> None:
        duckdb_entities.target("ACC-123456", "Acme Corp")
        with duckdb_entities.store.connect() as conn:
            row = conn.execute(
                "SELECT Name FROM Target WHERE TargetID = ?", ("ACC-123456",)
            ).fetchone()
        assert row is not None
        assert row["Name"] == "Acme Corp"

    def test_reference_ids_resolve(self, duckdb_entities: Any) -> None:
        refs = duckdb_entities.reference_ids()
        assert refs.repository_type > 0
        assert refs.collection_type > 0
        assert refs.jurisdiction > 0
        assert refs.treatment_type > 0


class TestDuckDbStaging:
    """Candidate staging and retrieval work with the DuckDB backend."""

    def test_stage_and_retrieve_candidates(self, tmp_path: Path) -> None:
        store = synced_duckdb_store(tmp_path)
        refs = _collection_refs(store)

        rows = [candidate_row("ACC-123456", **refs)]
        store.stage_candidates(rows, realm_id=1, stage_run_id="test-run-1")

        staged = store.get_staged_target_ids(realm_id=1, stage_run_id="test-run-1")
        assert "ACC-123456" in staged

    def test_clear_stage_removes_candidates(self, tmp_path: Path) -> None:
        store = synced_duckdb_store(tmp_path)
        refs = _collection_refs(store)

        store.stage_candidates(
            [candidate_row("ACC-123456", **refs)],
            realm_id=1,
            stage_run_id="test-run-1",
        )
        store.clear_stage(realm_id=1)
        staged = store.get_staged_target_ids(realm_id=1, stage_run_id="test-run-1")
        assert staged == []

    def test_stage_candidates_drops_duplicate_pk_quadruples(self, tmp_path: Path) -> None:
        store = synced_duckdb_store(tmp_path)
        refs = _collection_refs(store)

        store.stage_candidates(
            [
                candidate_row("ACC-123456", SourceQueryKey="first", **refs),
                candidate_row("ACC-123456", SourceQueryKey="second", **refs),
            ],
            realm_id=1,
            stage_run_id="test-run-1",
        )

        with store.connect() as conn:
            count = conn.execute(
                "SELECT COUNT(*) AS n FROM CandidateStage "
                "WHERE StageRunID = 'test-run-1'"
            ).fetchone()["n"]
            first_key = conn.execute(
                "SELECT SourceQueryKey AS k FROM CandidateStage "
                "WHERE TargetID = 'ACC-123456'"
            ).fetchone()["k"]
        assert count == 1
        assert first_key == "first"

    def test_stage_candidates_skips_jurisdiction_mismatch(self, tmp_path: Path) -> None:
        store = synced_duckdb_store(tmp_path)
        refs = _collection_refs(store)
        with store.connect() as conn:
            other = conn.execute(
                "SELECT JurisdictionID AS j FROM Jurisdiction "
                "WHERE JurisdictionID <> ? LIMIT 1",
                (refs["JurisdictionID"],),
            ).fetchone()["j"]
        mismatched = {**refs, "JurisdictionID": other}

        store.stage_candidates(
            [
                candidate_row("ACC-123456", **refs),
                candidate_row("ACC-654321", **mismatched),
            ],
            realm_id=1,
            stage_run_id="test-run-1",
        )

        staged = store.get_staged_target_ids(realm_id=1, stage_run_id="test-run-1")
        assert staged == ["ACC-123456"]

    def test_stage_candidates_names_config_mismatched_rows(
        self, tmp_path: Path, caplog
    ) -> None:
        """A row whose IDs do not match config is dropped with a named warning."""
        store = synced_duckdb_store(tmp_path)
        refs = _collection_refs(store)
        with store.connect() as conn:
            other = conn.execute(
                "SELECT c.CollectionID AS c FROM Collection c "
                "INNER JOIN Repository r ON c.RepositoryID = r.RepositoryID "
                "WHERE r.RepositoryID <> ? LIMIT 1",
                (refs["RepositoryID"],),
            ).fetchone()["c"]
        mismatched = {**refs, "CollectionID": other}

        with caplog.at_level(logging.WARNING, logger="azrael.duckdb.store"):
            store.stage_candidates(
                [
                    candidate_row("ACC-123456", **refs),
                    candidate_row("ACC-654321", **mismatched),
                ],
                realm_id=1,
                stage_run_id="test-run-1",
            )

        staged = store.get_staged_target_ids(realm_id=1, stage_run_id="test-run-1")
        assert staged == ["ACC-123456"]
        assert "do not match config" in caplog.text
        assert "ACC-654321" in caplog.text

    def test_clear_stage_logs_what_was_cleared(self, tmp_path: Path, caplog) -> None:
        """Truncation is announced at INFO so the run log records it."""
        store = synced_duckdb_store(tmp_path)

        with caplog.at_level(logging.INFO, logger="azrael.duckdb.store"):
            store.clear_stage(realm_id=1)

        assert "Cleared staging tables" in caplog.text
        assert "RealmID=1" in caplog.text


class TestDuckDbTreatment:
    """Treatment recording works with the DuckDB backend."""

    def test_record_treatment_batch(self, tmp_path: Path) -> None:
        store = synced_duckdb_store(tmp_path)
        refs = _collection_refs(store)

        store.stage_candidates(
            [candidate_row("ACC-123456", **refs)],
            realm_id=1,
            stage_run_id="treat-run-1",
        )

        result = store.record_treatment_batch(
            realm_id=1,
            header_udfs=[{"TargetID": "ACC-123456", "UDF_01": "audit"}],
            treated_keys=[("ACC-123456", refs["CollectionID"])],
            stage_run_id="treat-run-1",
        )
        assert "ACC-123456" in result.recorded_target_ids

    def test_record_treatment_batch_ignores_wrong_stage_run(self, tmp_path: Path) -> None:
        store = synced_duckdb_store(tmp_path)
        refs = _collection_refs(store)

        store.stage_candidates(
            [candidate_row("ACC-123456", **refs)],
            realm_id=1,
            stage_run_id="stale-run",
        )

        result = store.record_treatment_batch(
            realm_id=1,
            header_udfs=[{"TargetID": "ACC-123456", "UDF_01": "audit"}],
            treated_keys=[("ACC-123456", refs["CollectionID"])],
            stage_run_id="current-run",
        )
        assert result.recorded_target_ids == []

    def test_save_header_rows_round_trips_and_clear_stage_truncates(
        self, tmp_path: Path
    ) -> None:
        store = synced_duckdb_store(tmp_path)

        with store.connect():
            store.save_header_rows(
                realm_id=1,
                stage_run_id="test-run-1",
                header_rows=[
                    {"TargetID": "ACC-123456", "UDF_01": "audit"},
                    {"TargetID": " ACC-654321 ", "UDF_01": "audit2"},
                ],
            )
            store.save_header_rows(
                realm_id=1,
                stage_run_id="test-run-1",
                header_rows=[{"TargetID": "ACC-123456", "UDF_01": "replaced"}],
            )

        with store.connect() as conn:
            rows = conn.execute(
                "SELECT TargetID, UDF_01 FROM HeaderStage "
                "WHERE RealmID = 1 AND StageRunID = 'test-run-1' ORDER BY TargetID"
            ).fetchall()

        assert [(row["TargetID"], row["UDF_01"]) for row in rows] == [
            ("ACC-123456", "replaced"),
            ("ACC-654321", "audit2"),
        ]

        with store.connect():
            store.clear_stage(realm_id=1)

        with store.connect() as conn:
            count = conn.execute(
                "SELECT COUNT(*) AS n FROM HeaderStage WHERE RealmID = 1"
            ).fetchone()["n"]
        assert count == 0


class TestDuckDbConfigReload:
    """Config reload operations work with the DuckDB backend."""

    def test_reload_configuration_with_empty_csv(self, tmp_path: Path) -> None:
        store = synced_duckdb_store(tmp_path)
        empty_config = write_csv(
            tmp_path,
            "empty_config.csv",
            "RealmName,RealmHeaderScript,RepositoryTypeName,RepositoryName,"
            "RepositoryDescription,CIID,DataCustodianID,DataCustodianName,"
            "CollectionName,CollectionTypeName,TreatmentTypeName,JurisdictionName,"
            "TreatmentCandidateScript,TreatmentScript,EventTypeName,"
            "EventTypeDescription,TargetEventScript\n",
        )
        from azrael.duckdb.config import reload_configuration

        reload_configuration(store, empty_config)
        with store.connect() as conn:
            count = conn.execute("SELECT COUNT(*) AS n FROM Collection").fetchone()["n"]
        assert count == 0

    def test_reload_removes_repository_orphaned_by_interrupted_retirement(
        self, tmp_path: Path
    ) -> None:
        """A repository left without collections by a crash is removed on reload."""
        from azrael.duckdb.config import reload_configuration

        header = (
            "RealmName,RealmHeaderScript,RepositoryTypeName,RepositoryName,"
            "RepositoryDescription,CIID,DataCustodianID,DataCustodianName,"
            "CollectionName,CollectionTypeName,TreatmentTypeName,JurisdictionName,"
            "TreatmentCandidateScript,TreatmentScript,EventTypeName,"
            "EventTypeDescription,TargetEventScript\n"
        )
        v1 = write_csv(
            tmp_path,
            "app_v1.csv",
            header,
            "BILLING,find_billing_header,SOR,INVSYS,Legacy Invoicing,1001,CUST-101,Alex,"
            "archive_bundle,Master Data,Purge,AUNZ,,,,,\n",
        )
        udf = write_csv(
            tmp_path,
            "udf.csv",
            "RealmName,UDFID,UDFName\n",
            "BILLING,UDF_01,AccountTier\n",
        )
        store = synced_duckdb_store(tmp_path, app_config_csv=v1, udf_csv=udf)

        with store.connect() as conn:
            collection_id = conn.execute(
                "SELECT CollectionID FROM Collection LIMIT 1"
            ).fetchone()["CollectionID"]
            conn.execute("DELETE FROM Collection WHERE CollectionID = ?", [collection_id])
            conn.commit()

        empty_config = write_csv(tmp_path, "app_v2.csv", header)
        reload_configuration(store, empty_config)

        with store.connect() as conn:
            repo_count = conn.execute("SELECT COUNT(*) AS n FROM Repository").fetchone()["n"]
        assert repo_count == 0

    def test_reload_excludes(self, tmp_path: Path) -> None:
        store = synced_duckdb_store(tmp_path)
        empty_excludes = write_csv(
            tmp_path,
            "empty_excludes.csv",
            "TargetID,Name,Reason,DataCustodianID,DataCustodianName,CreatedDate\n",
        )
        from azrael.duckdb.config import reload_excludes

        reload_excludes(store, empty_excludes)
        with store.connect() as conn:
            count = conn.execute("SELECT COUNT(*) AS n FROM ExcludedTargets").fetchone()["n"]
        assert count == 0

    def test_reload_excludes_refreshes_mutable_attributes(
        self, tmp_path: Path
    ) -> None:
        """Re-loading an exclusion CSV updates its attributes instead of dropping edits."""
        store = synced_duckdb_store(tmp_path)
        from azrael.duckdb.config import reload_excludes

        header = "TargetID,Name,Reason,DataCustodianID,DataCustodianName,CreatedDate\n"
        first = write_csv(
            tmp_path,
            "excludes_v1.csv",
            header,
            "ACC-777666,Acme Holdings,Legal Hold,CUST-202,Jordan Custodian,2026-09-05\n",
        )
        second = write_csv(
            tmp_path,
            "excludes_v2.csv",
            header,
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
        assert str(row["CreatedDate"]) == "2026-09-06"

    def test_reload_retains_child_repository_and_reports_it(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A child repository whose only collection was removed must be kept and named."""
        from azrael.duckdb.config import seed_app_config_from_csv

        header = (
            "RealmName,RealmHeaderScript,RepositoryTypeName,RepositoryName,"
            "RepositoryDescription,CIID,DataCustodianID,DataCustodianName,"
            "CollectionName,CollectionTypeName,TreatmentTypeName,JurisdictionName,"
            "TreatmentCandidateScript,TreatmentScript,EventTypeName,"
            "EventTypeDescription,TargetEventScript\n"
        )
        parent_line = (
            "BILLING,find_billing_header,SOR,INVSYS,Legacy Invoicing,1001,CUST-101,Alex,"
            "account_profile,Master Data,Purge,AUNZ,,,,,\n"
        )
        child_line = (
            "SALES,find_sales_header,SOR,ORSRC,Finance,1002,CUST-102,Sam,"
            "vendor_master,Master Data,Purge,AUNZ,,,,,\n"
        )
        app_two = write_csv(tmp_path, "app_two.csv", header, parent_line + child_line)
        app_one = write_csv(tmp_path, "app_one.csv", header, parent_line)
        store = synced_duckdb_store(tmp_path, app_config_csv=app_two)

        parent_id = _repository_id(store, "BILLING", "INVSYS")
        child_id = _repository_id(store, "SALES", "ORSRC")

        with store.connect() as conn:
            child_collection_id = conn.execute(
                "SELECT c.CollectionID AS CollectionID FROM Collection c "
                "INNER JOIN Repository r ON c.RepositoryID = r.RepositoryID "
                "INNER JOIN Realm rm ON r.RealmID = rm.RealmID "
                "WHERE rm.RealmName = 'SALES' AND r.RepositoryName = 'ORSRC'",
            ).fetchone()["CollectionID"]
            conn.execute(
                "DELETE FROM Collection WHERE CollectionID = ?", [child_collection_id]
            )
            conn.commit()
            conn.execute(
                "UPDATE Repository SET ParentRepositoryID = ? WHERE RepositoryID = ?",
                [parent_id, child_id],
            )
            conn.commit()

            seed_app_config_from_csv(conn, app_two)

            with caplog.at_level(logging.WARNING, logger="azrael.duckdb.config"):
                seed_app_config_from_csv(conn, app_one)

            assert (
                conn.execute(
                    "SELECT COUNT(*) AS n FROM Repository WHERE RepositoryID = ?",
                    [child_id],
                ).fetchone()["n"]
                == 1
            )
            collections = conn.execute(
                "SELECT rm.RealmName AS RealmName, r.RepositoryName AS RepositoryName, "
                "c.CollectionName AS CollectionName FROM Collection c "
                "INNER JOIN Repository r ON c.RepositoryID = r.RepositoryID "
                "INNER JOIN Realm rm ON r.RealmID = rm.RealmID"
            ).fetchall()
        assert sorted(
            (row["RealmName"], row["RepositoryName"], row["CollectionName"])
            for row in collections
        ) == [("BILLING", "INVSYS", "account_profile")]
        assert "child repositories" in caplog.text

    def test_reload_retains_orphaned_child_repository_and_reports_it(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """An orphaned repository that is itself a child is kept and named."""
        from azrael.duckdb.config import seed_app_config_from_csv

        header = (
            "RealmName,RealmHeaderScript,RepositoryTypeName,RepositoryName,"
            "RepositoryDescription,CIID,DataCustodianID,DataCustodianName,"
            "CollectionName,CollectionTypeName,TreatmentTypeName,JurisdictionName,"
            "TreatmentCandidateScript,TreatmentScript,EventTypeName,"
            "EventTypeDescription,TargetEventScript\n"
        )
        parent_line = (
            "BILLING,find_billing_header,SOR,INVSYS,Legacy Invoicing,1001,CUST-101,Alex,"
            "account_profile,Master Data,Purge,AUNZ,,,,,\n"
        )
        child_line = (
            "SALES,find_sales_header,SOR,ORSRC,Finance,1002,CUST-102,Sam,"
            "vendor_master,Master Data,Purge,AUNZ,,,,,\n"
        )
        app_two = write_csv(tmp_path, "app_two.csv", header, parent_line + child_line)
        app_one = write_csv(tmp_path, "app_one.csv", header, parent_line)
        store = synced_duckdb_store(tmp_path, app_config_csv=app_two)

        parent_id = _repository_id(store, "BILLING", "INVSYS")
        child_id = _repository_id(store, "SALES", "ORSRC")

        with store.connect() as conn:
            child_collection_id = conn.execute(
                "SELECT c.CollectionID AS CollectionID FROM Collection c "
                "INNER JOIN Repository r ON c.RepositoryID = r.RepositoryID "
                "INNER JOIN Realm rm ON r.RealmID = rm.RealmID "
                "WHERE rm.RealmName = 'SALES' AND r.RepositoryName = 'ORSRC'",
            ).fetchone()["CollectionID"]
            conn.execute(
                "DELETE FROM Collection WHERE CollectionID = ?", [child_collection_id]
            )
            conn.commit()
            conn.execute(
                "UPDATE Repository SET ParentRepositoryID = ? WHERE RepositoryID = ?",
                [parent_id, child_id],
            )
            conn.commit()

            with caplog.at_level(logging.WARNING, logger="azrael.duckdb.config"):
                seed_app_config_from_csv(conn, app_one)

            assert (
                conn.execute(
                    "SELECT COUNT(*) AS n FROM Repository WHERE RepositoryID = ?",
                    [child_id],
                ).fetchone()["n"]
                == 1
            )
        assert "child repositories" in caplog.text


# ----------------------------------------------------------------------
# Retirement IN-list chunking
# ----------------------------------------------------------------------


def test_run_in_chunks_rebuilds_placeholders_per_chunk(tmp_path: Path) -> None:
    """IN lists are chunked, and every ``{placeholders}`` slot is filled per chunk."""
    from azrael.duckdb.config import _run_in_chunks

    store = synced_duckdb_store(tmp_path)
    with store.connect() as conn:
        conn.execute("CREATE TABLE Item (ItemID INTEGER)")
        conn.executemany(
            "INSERT INTO Item (ItemID) VALUES (?)", [(i,) for i in range(10)]
        )
        conn.commit()

        _run_in_chunks(
            conn,
            "DELETE FROM Item WHERE ItemID IN ({placeholders})",
            list(range(10)),
            chunk_size=3,
        )
        assert conn.execute("SELECT COUNT(*) AS n FROM Item").fetchone()["n"] == 0

        conn.executemany("INSERT INTO Item (ItemID) VALUES (?)", [(7,), (2,), (9,)])
        conn.commit()
        found = _run_in_chunks(
            conn,
            "SELECT ItemID FROM Item WHERE ItemID IN ({placeholders}) "
            "OR ItemID IN ({placeholders})",
            [9, 2, 7],
            chunk_size=2,
        )
        assert sorted(row["ItemID"] for row in found) == [2, 7, 9]


# ----------------------------------------------------------------------
# Event staging helpers
# ----------------------------------------------------------------------


def _event_row(target_id: str, event_type_id: int, **overrides) -> dict:
    """A row carrying every EventStage NOT NULL field."""
    row = {
        "TargetID": target_id,
        "Name": "Name1",
        "EventTypeID": event_type_id,
        "SourceOfCollection": "S1",
        "SourceCollectionKey": "K1",
        "SourceCollectionDate": "2023-01-01",
        "QueryDate": "2023-01-02",
    }
    return {**row, **overrides}


def _staged_event_rows(store: Any) -> list[dict]:
    with store.connect() as conn:
        rows = conn.execute(
            "SELECT TargetID, EventTypeID, SourceCollectionKey "
            "FROM EventStage ORDER BY TargetID, EventTypeID"
        ).fetchall()
    return [dict(row) for row in rows]


def _first_scripted_event_type(store: Any) -> dict:
    """The lowest-ID event type carrying a TargetEventScript in the seeded config."""
    with store.connect() as conn:
        row = conn.execute(
            "SELECT et.EventTypeID, et.EventTypeName, j.JurisdictionName "
            "FROM EventType et "
            "INNER JOIN Collection c ON c.CollectionID = et.CollectionID "
            "INNER JOIN Jurisdiction j ON j.JurisdictionID = c.JurisdictionID "
            "WHERE et.TargetEventScript IS NOT NULL "
            "ORDER BY et.EventTypeID LIMIT 1"
        ).fetchone()
    assert row is not None
    return dict(row)


def _write_review_subset(
    review_csv: Path, approved_csv: Path, wanted: tuple[str, str, str]
) -> None:
    with review_csv.open(encoding="utf-8", newline="") as f:
        rows = list(csv.DictReader(f))
    with approved_csv.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=rows[0].keys())
        writer.writeheader()
        writer.writerows(
            r
            for r in rows
            if (r["TargetID"], r["RepositoryName"], r["CollectionName"]) == wanted
        )


class TestDuckDbEventStaging:
    """The event-staging layer mirrors the SQLite backend's guarantees."""

    def test_get_event_contexts_lists_only_scripted_event_types(
        self, tmp_path: Path
    ) -> None:
        """EventTypes without a TargetEventScript are not sync targets."""
        from azrael.duckdb.config import get_or_create_event_type

        store = synced_duckdb_store(tmp_path)
        with store.connect() as conn:
            collection_id = conn.execute(
                "SELECT CollectionID FROM Collection ORDER BY CollectionID LIMIT 1"
            ).fetchone()["CollectionID"]
            get_or_create_event_type(conn, collection_id, "UnscriptedType", None, None)
            conn.commit()

        contexts = store.get_event_contexts()

        assert contexts, "the packaged config seeds scripted event types"
        assert all(script for script, _ in contexts)
        assert "UnscriptedType" not in {ctx.EventTypeName for _, ctx in contexts}
        assert contexts[0][1].RealmName == "BILLING"

    def test_save_events_then_get_target_events_round_trips(
        self, tmp_path: Path
    ) -> None:
        store = synced_duckdb_store(tmp_path)
        event_type = _first_scripted_event_type(store)

        store.save_events([_event_row("ACC-123456", event_type["EventTypeID"])])

        events = store.get_target_events()

        assert len(events) == 1
        event = events[0]
        assert isinstance(event, TargetEvent)
        assert event.TargetID == "ACC-123456"
        assert event.Name == "Name1"
        assert event.EventTypeID == event_type["EventTypeID"]
        assert event.EventTypeName == event_type["EventTypeName"]
        assert event.JurisdictionName == event_type["JurisdictionName"]
        assert event.SourceOfCollection == "S1"
        assert event.SourceCollectionKey == "K1"
        assert event.SourceCollectionDate == "2023-01-01"
        assert event.QueryDate == "2023-01-02"

    def test_newer_event_replaces_and_older_does_not_clobber(
        self, tmp_path: Path
    ) -> None:
        """One row per (TargetID, EventTypeID); only a later source date wins."""
        store = synced_duckdb_store(tmp_path)
        event_type_id = _first_scripted_event_type(store)["EventTypeID"]

        store.save_events(
            [
                _event_row(
                    "ACC-123456",
                    event_type_id,
                    SourceCollectionKey="K_NEW",
                    SourceCollectionDate="2024-01-01",
                )
            ]
        )
        store.save_events(
            [
                _event_row(
                    "ACC-123456",
                    event_type_id,
                    SourceCollectionKey="K_OLD",
                    SourceCollectionDate="2010-01-01",
                )
            ]
        )

        rows = _staged_event_rows(store)
        assert len(rows) == 1
        assert rows[0]["SourceCollectionKey"] == "K_NEW"

        with store.connect() as conn:
            target = conn.execute(
                "SELECT * FROM Target WHERE TargetID = ?", ("ACC-123456",)
            ).fetchone()
        assert target is not None
        assert target["LatestSourceCollectionDate"] == "2024-01-01"
        assert target["LatestSourceCollectionKey"] == "K_NEW"
        assert target["LatestEventTypeID"] == event_type_id

        store.clear_stage()
        store.save_events(
            [
                _event_row(
                    "ACC-123456",
                    event_type_id,
                    SourceCollectionKey="K1",
                    SourceCollectionDate="2010-01-01",
                )
            ]
        )
        store.save_events(
            [
                _event_row(
                    "ACC-123456",
                    event_type_id,
                    SourceCollectionKey="K2",
                    SourceCollectionDate="2024-01-01",
                )
            ]
        )

        rows = _staged_event_rows(store)
        assert len(rows) == 1
        assert rows[0]["SourceCollectionKey"] == "K2"

    def test_save_events_drops_invalid_rows_and_warns(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        store = synced_duckdb_store(tmp_path)
        event_type_id = _first_scripted_event_type(store)["EventTypeID"]

        with caplog.at_level(logging.WARNING):
            store.save_events(
                [
                    _event_row(
                        "ACC-111111", event_type_id, SourceCollectionDate="01/01/2010"
                    ),
                    _event_row("ACC-222222", event_type_id, QueryDate="not-a-date"),
                    _event_row("ACC-123456", 999999),
                    _event_row("   ", event_type_id),
                ]
            )

        assert _staged_event_rows(store) == []
        assert caplog.text.count("Skipping event row") == 4
        assert "unknown or invalid EventTypeID=999999" in caplog.text
        assert "blank TargetID" in caplog.text

    def test_save_events_drops_rows_missing_required_columns(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """``EventStage.SourceCollectionKey`` is NOT NULL, so a None key must not stage."""
        store = synced_duckdb_store(tmp_path)
        event_type_id = _first_scripted_event_type(store)["EventTypeID"]

        with caplog.at_level(logging.WARNING):
            store.save_events(
                [_event_row("ACC-123456", event_type_id, SourceCollectionKey=None)]
            )

        assert _staged_event_rows(store) == []
        assert "SourceCollectionKey are missing or blank" in caplog.text

    def test_rows_omitting_required_keys_are_reported_not_bound_as_nulls(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Omitted keys never raise; the date guard names them and the row drops."""
        store = synced_duckdb_store(tmp_path)
        event_type_id = _first_scripted_event_type(store)["EventTypeID"]

        with caplog.at_level(logging.WARNING):
            store.save_events([{"TargetID": "ACC-123456", "EventTypeID": event_type_id}])

        assert _staged_event_rows(store) == []
        assert (
            "invalid date(s): SourceCollectionDate=None, QueryDate=None"
            in caplog.text
        )

    def test_get_target_aka_and_excluded_ids_from_seeded_config(
        self, tmp_path: Path
    ) -> None:
        store = synced_duckdb_store(tmp_path)

        pairs = {(aka.TargetID1, aka.TargetID2) for aka in store.get_target_aka()}
        assert ("ACC-777666", "ACC-555555") in pairs
        assert store.get_excluded_target_ids() == {"ACC-777666"}


class TestDuckDbCliEndToEnd:
    """The full CLI cycle works against the DuckDB backend with the synthetic config."""

    def test_two_step_stage_and_treat_with_custodian_approval(
        self, tmp_path: Path, synthetic_cli_env
    ) -> None:
        from azrael.cli.main import main, parse_args, run_stage

        config_dir = SYNTHETIC_CONFIG_DIR
        data_dir = tmp_path / "duckdb-data"
        out_dir = tmp_path / "out"

        stage_res = run_stage(
            parse_args(
                [
                    "stage",
                    "--config-dir",
                    str(config_dir),
                    "--storage",
                    "duckdb",
                    "--db-path",
                    str(data_dir),
                    "--output-dir",
                    str(out_dir),
                    "--recreate-db",
                ]
            )
        )

        review_csv = out_dir / "for_custodian_review.csv"
        assert review_csv.exists()
        with review_csv.open(encoding="utf-8", newline="") as f:
            staged_rows = list(csv.DictReader(f))
        assert len(staged_rows) == 6
        assert not (out_dir / "treatment_summary.csv").exists()

        approved_csv = tmp_path / "approved.csv"
        _write_review_subset(
            review_csv, approved_csv, ("T-100001", "SYNTHREPO", "activity_records")
        )

        main(
            [
                "treat",
                "--storage",
                "duckdb",
                "--db-path",
                str(data_dir),
                "--output-dir",
                str(out_dir),
                "--approved-csv",
                str(approved_csv),
                "--stage-run-id",
                stage_res.stage_run_id,
                "--approve-all",
            ]
        )

        with (out_dir / "treatment_summary.csv").open(
            encoding="utf-8", newline=""
        ) as f:
            summary_rows = list(csv.DictReader(f))
        assert [(r["TargetID"], r["CollectionName"]) for r in summary_rows] == [
            ("T-100001", "activity_records")
        ]

    def test_run_end_to_end_treats_only_csv_approved_rows(
        self, tmp_path: Path, synthetic_cli_env
    ) -> None:
        """main(['run', ...]) stages and treats using only the CSV-approved rows."""
        from azrael.cli.main import main, parse_args, run_stage

        config_dir = SYNTHETIC_CONFIG_DIR
        data_dir = tmp_path / "duckdb-run"
        out_dir = tmp_path / "out"
        review_csv = out_dir / "for_custodian_review.csv"

        run_stage(
            parse_args(
                [
                    "stage",
                    "--config-dir",
                    str(config_dir),
                    "--storage",
                    "duckdb",
                    "--db-path",
                    str(data_dir),
                    "--output-dir",
                    str(out_dir),
                    "--recreate-db",
                ]
            )
        )
        with review_csv.open(encoding="utf-8", newline="") as f:
            staged_rows = list(csv.DictReader(f))

        assert ("T-100002", "SYNTHREPO", "reference_records") in {
            (r["TargetID"], r["RepositoryName"], r["CollectionName"])
            for r in staged_rows
        }

        approved_csv = tmp_path / "approved_ext.csv"
        _write_review_subset(
            review_csv, approved_csv, ("T-100002", "SYNTHREPO", "reference_records")
        )

        main(
            [
                "run",
                "--config-dir",
                str(config_dir),
                "--storage",
                "duckdb",
                "--db-path",
                str(data_dir),
                "--output-dir",
                str(out_dir),
                "--approved-csv",
                str(approved_csv),
                "--approve-all",
            ]
        )

        with (out_dir / "treatment_summary.csv").open(
            encoding="utf-8", newline=""
        ) as f:
            summary_rows = list(csv.DictReader(f))
        assert [(r["TargetID"], r["CollectionName"]) for r in summary_rows] == [
            ("T-100002", "reference_records")
        ]
