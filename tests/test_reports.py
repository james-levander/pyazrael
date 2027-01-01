"""Report queries and CSV writing against the packaged store."""

from __future__ import annotations

import csv
import logging
from pathlib import Path
from typing import Any

import pytest
from azrael.cli.csv_exporter import (
    CUSTODIAN_FIELDNAMES,
    TREATMENT_SUMMARY_FIELDNAMES,
    write_for_custodian_review,
    write_treatment_header,
    write_treatment_summary,
)
from azrael.sqlite.store import SqliteAzraelStore

TARGET_ID = "ACC-123456"
OTHER_TARGET_ID = "ACC-654321"
REALM_NAME = "TestRealm"
STAGE_RUN_ID = "test-run"


class ReportScenario:
    """One realm/repository with a single staged candidate, plus helpers."""

    def __init__(self, store: SqliteAzraelStore, entities) -> None:
        self.store = store
        self.entities = entities
        self.realm_id = entities.realm(REALM_NAME)
        self.repository_id = entities.repository(
            realm_id=self.realm_id, name="Repo1"
        )
        self.jurisdiction_id = entities.reference_id("jurisdiction")
        self.collection_id = self.add_collection("Collection1")

    def add_collection(self, name: str) -> int:
        return self.entities.collection(
            repository_id=self.repository_id, name=name
        )

    def candidate(
        self, target_id: str, collection_id: int | None = None
    ) -> dict[str, Any]:
        """A row carrying every CandidateStage NOT NULL field."""
        return {
            "TargetID": target_id,
            "RepositoryID": self.repository_id,
            "CollectionID": (
                self.collection_id if collection_id is None else collection_id
            ),
            "JurisdictionID": self.jurisdiction_id,
            "SourceOfCollection": "Src1",
            "SourceQueryKey": "Key1",
            "SourceQueryStartDate": "2023-01-01",
            "SourceQueryEndDate": "2023-01-02",
            "NumberOfRecords": 100,
            "QueryDate": "2023-01-03",
        }

    def record(self, target_id: str = TARGET_ID) -> Any:
        """Persist one treated header plus its summary row for the default collection."""
        return self.store.record_treatment_batch(
            self.realm_id,
            [{"TargetID": target_id, "UDF_01": "V1"}],
            [(target_id, self.collection_id)],
            STAGE_RUN_ID,
        )

    def name_of(self, table: str, column: str, target_id: str = TARGET_ID) -> Any:
        with self.store.connect() as conn:
            row = conn.execute(
                f"SELECT {column} FROM {table} WHERE TargetID = ?", (target_id,)
            ).fetchone()
        return row[0] if row is not None else None


@pytest.fixture
def report(store: SqliteAzraelStore, entities) -> ReportScenario:
    """A store with a realm, repository, collection, target and one candidate."""
    scenario = ReportScenario(store, entities)
    scenario.entities.target(TARGET_ID, "Target1")
    store.stage_candidates([scenario.candidate(TARGET_ID)], scenario.realm_id, stage_run_id=STAGE_RUN_ID)
    return scenario


# ----------------------------------------------------------------------
# Custodian review
# ----------------------------------------------------------------------


def test_export_for_custodian_review_is_realm_scoped(report: ReportScenario) -> None:
    results = report.store.export_for_custodian_review(report.realm_id)

    assert len(results) > 0
    assert "RealmName" in results[0]
    assert "TargetName" in results[0]
    assert {row["RealmName"] for row in results} == {REALM_NAME}

    assert report.store.export_for_custodian_review(999) == []


def test_export_for_custodian_review_falls_back_to_target_id(
    report: ReportScenario,
) -> None:
    with report.store.connect() as conn:
        conn.execute("UPDATE Target SET Name = '   ' WHERE TargetID = ?", (TARGET_ID,))
        conn.commit()

    results = report.store.export_for_custodian_review(report.realm_id)

    assert results[0]["TargetName"] == TARGET_ID


def test_export_for_custodian_review_hides_recorded_pairs(report: ReportScenario) -> None:
    """A candidate already recorded is no longer awaiting review."""
    other_collection = report.add_collection("Collection2")
    report.entities.target(OTHER_TARGET_ID, "Target2")
    report.store.stage_candidates(
        [report.candidate(OTHER_TARGET_ID, other_collection)], report.realm_id,
        stage_run_id=STAGE_RUN_ID,
    )

    assert len(report.store.export_for_custodian_review(report.realm_id)) == 2

    report.record()

    remaining = report.store.export_for_custodian_review(report.realm_id)
    assert [row["TargetID"] for row in remaining] == [OTHER_TARGET_ID]


# ----------------------------------------------------------------------
# Realm header script
# ----------------------------------------------------------------------


def test_get_realm_header_script(report: ReportScenario) -> None:
    assert report.store.get_realm_header_script(report.realm_id) == (
        "find_sales_header"
    )
    assert report.store.get_realm_header_script(999) is None


# ----------------------------------------------------------------------
# Treatment recording
# ----------------------------------------------------------------------


def test_record_treatment_batch_persists_header_and_summary(
    report: ReportScenario,
) -> None:
    report.record()

    with report.store.connect() as conn:
        row = conn.execute(
            "SELECT RealmID, TargetName, UDF_01 FROM TreatedTarget WHERE TargetID = ?",
            (TARGET_ID,),
        ).fetchone()

    assert row is not None
    assert tuple(row) == (report.realm_id, "Target1", "V1")

    summary = report.store.export_treated_data_summary(report.realm_id)
    assert len(summary) == 1
    assert summary[0]["CollectionName"] == "Collection1"


def test_record_treatment_batch_warns_on_unsupported_udf_keys(
    report: ReportScenario, caplog: pytest.LogCaptureFixture
) -> None:
    """UDF keys outside UDF_01..UDF_10 are reported rather than dropped silently."""
    with caplog.at_level(logging.WARNING):
        report.store.record_treatment_batch(
            report.realm_id,
            [{"TargetID": TARGET_ID, "UDF_01": "V1", "UDF_11": "Extra", "Other": "Ignored"}],
            [(TARGET_ID, report.collection_id)],
            STAGE_RUN_ID,
        )

    assert "unsupported UDF key(s)" in caplog.text
    assert "UDF_11" in caplog.text
    assert "Other" in caplog.text


def test_record_treatment_batch_filters_by_treated_keys(
    report: ReportScenario,
) -> None:
    """Only the treated (TargetID, CollectionID) pairs reach the ledger."""
    other_collection = report.add_collection("Collection2")
    report.entities.target(OTHER_TARGET_ID, "Target2")
    report.store.stage_candidates(
        [report.candidate(OTHER_TARGET_ID, other_collection)],
        report.realm_id,
        stage_run_id=STAGE_RUN_ID,
    )

    report.store.record_treatment_batch(
        report.realm_id,
        [
            {"TargetID": TARGET_ID, "UDF_01": "V1"},
            {"TargetID": OTHER_TARGET_ID, "UDF_01": "V3"},
        ],
        [(TARGET_ID, report.collection_id)],
        STAGE_RUN_ID,
    )

    with report.store.connect() as conn:
        treated = [row["TargetID"] for row in conn.execute("SELECT TargetID FROM TreatedTarget")]
    assert treated == [TARGET_ID]

    summary = report.store.export_treated_data_summary(report.realm_id)
    assert [row["CollectionName"] for row in summary] == ["Collection1"]


def test_record_treatment_falls_back_to_target_id_when_name_is_blank(
    report: ReportScenario,
) -> None:
    """A blank Target.Name must never be persisted as the treated header name."""
    with report.store.connect() as conn:
        conn.execute("UPDATE Target SET Name = '   ' WHERE TargetID = ?", (TARGET_ID,))
        conn.commit()

    result = report.record()

    assert result.recorded_target_ids == [TARGET_ID]
    assert report.name_of("TreatedTarget", "TargetName") == TARGET_ID


def test_record_treatment_persists_trimmed_canonical_name(
    report: ReportScenario,
) -> None:
    """A populated Target.Name wins and is stored trimmed."""
    with report.store.connect() as conn:
        conn.execute(
            "UPDATE Target SET Name = '  Canonical Name  ' WHERE TargetID = ?",
            (TARGET_ID,),
        )
        conn.commit()

    report.record()

    assert report.name_of("TreatedTarget", "TargetName") == "Canonical Name"


def test_record_treatment_creates_target_row_with_id_fallback(
    report: ReportScenario,
) -> None:
    """A staged target with no Target row is created and named by its ID."""
    with report.store.connect() as conn:
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute("DELETE FROM Target WHERE TargetID = ?", (TARGET_ID,))
        conn.commit()

    report.record()

    assert report.name_of("Target", "Name") == TARGET_ID
    assert report.name_of("TreatedTarget", "TargetName") == TARGET_ID


def test_record_treatment_does_not_refresh_existing_header(
    report: ReportScenario,
) -> None:
    """TargetName and UDF values stay write-once across re-runs."""
    report.record()
    with report.store.connect() as conn:
        conn.execute("UPDATE Target SET Name = 'Renamed' WHERE TargetID = ?", (TARGET_ID,))
        conn.commit()

    report.store.record_treatment_batch(
        report.realm_id,
        [{"TargetID": TARGET_ID, "UDF_01": "V9"}],
        [(TARGET_ID, report.collection_id)],
        STAGE_RUN_ID,
    )

    with report.store.connect() as conn:
        row = conn.execute(
            "SELECT TargetName, UDF_01 FROM TreatedTarget WHERE TargetID = ?",
            (TARGET_ID,),
        ).fetchone()

    assert tuple(row) == ("Target1", "V1")


def test_record_treatment_skips_targets_without_header_data(
    report: ReportScenario, caplog: pytest.LogCaptureFixture
) -> None:
    """A treated target with no header UDF row is skipped and reported."""
    with caplog.at_level(logging.WARNING):
        result = report.store.record_treatment_batch(
            report.realm_id,
            [{"TargetID": OTHER_TARGET_ID, "UDF_01": "V1"}],
            [(TARGET_ID, report.collection_id)],
            STAGE_RUN_ID,
        )

    assert result.recorded_target_ids == []
    assert result.skipped_target_ids == [TARGET_ID]
    assert "no header UDF data returned" in caplog.text


# ----------------------------------------------------------------------
# Treated header export
# ----------------------------------------------------------------------


def test_export_treated_header_records_uses_configured_udf_names(
    report: ReportScenario,
) -> None:
    with report.store.connect() as conn:
        conn.execute(
            "INSERT INTO UserDefinedField (UDFID, UDFName, RealmID) VALUES (?, ?, ?)",
            ("UDF_01", "TestField1", report.realm_id),
        )
        conn.commit()
    report.record()

    header, rows = report.store.export_treated_header_records(report.realm_id)

    assert "TestField1" in header
    assert len(rows) == 1
    assert rows[0]["TargetName"] == "Target1"
    assert rows[0]["RealmName"] == REALM_NAME


def test_export_treated_header_records_ignores_unsupported_udf_ids(
    report: ReportScenario, caplog: pytest.LogCaptureFixture
) -> None:
    with report.store.connect() as conn:
        conn.execute(
            "INSERT INTO UserDefinedField (UDFID, UDFName, RealmID) VALUES (?, ?, ?)",
            ("UDF_11", "Overflow", report.realm_id),
        )
        conn.commit()
    report.record()

    with caplog.at_level(logging.WARNING):
        header, _ = report.store.export_treated_header_records(report.realm_id)

    assert "Overflow" not in header
    assert "UDF_11" in caplog.text


# ----------------------------------------------------------------------
# Treatment summary export
# ----------------------------------------------------------------------


def test_export_treated_data_summary(report: ReportScenario) -> None:
    report.record()

    results = report.store.export_treated_data_summary(report.realm_id)

    assert len(results) == 1
    assert results[0]["RealmName"] == REALM_NAME
    assert results[0]["TargetName"] == "Target1"
    assert results[0]["CollectionName"] == "Collection1"
    assert "TreatmentDate" in results[0]

    assert report.store.export_treated_data_summary(999) == []


def test_export_treated_data_summary_preserves_history_when_lookups_missing(
    report: ReportScenario,
) -> None:
    """Dangling reference IDs must not hide summary history (LEFT JOIN semantics)."""
    with report.store.connect() as conn:
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute(
            "INSERT INTO Collection (CollectionID, RepositoryID, CollectionName, "
            "CollectionTypeID, JurisdictionID, TreatmentTypeID, "
            "DataCustodianID, DataCustodianName) "
            "VALUES (900, ?, 'orphan_entry', 999, 888, 999, 'CUST-101', 'Alex')",
            (report.repository_id,),
        )
        conn.execute(
            "INSERT INTO TreatedTarget (TargetID, RealmID, TargetName) VALUES (?, ?, ?)",
            (TARGET_ID, report.realm_id, "Target1"),
        )
        conn.execute(
            "INSERT INTO TreatmentSummary (TreatedTargetID, CollectionID, "
            "SourceOfCollection, SourceQueryKey, SourceQueryStartDate, "
            "SourceQueryEndDate, NumberOfRecords, QueryDate, TreatmentDate, "
            "DataCustodianID, DataCustodianName) "
            "SELECT TreatedTargetID, 900, 'src', 'key', '2020-01-01', '2020-12-31', "
            "5, '2026-01-01', '2026-01-02', 'CUST-101', 'Alex' "
            "FROM TreatedTarget WHERE TargetID = ?",
            (TARGET_ID,),
        )
        conn.commit()

    results = report.store.export_treated_data_summary(report.realm_id)

    assert len(results) == 1
    assert results[0]["TargetID"] == TARGET_ID
    assert results[0]["CollectionName"] == "orphan_entry"
    assert results[0]["CollectionJurisdiction"] is None
    assert results[0]["TreatmentTypeName"] is None


def test_export_treated_data_summary_falls_back_to_treated_target_id(
    report: ReportScenario,
) -> None:
    """Blank Target.Name and blank stored TargetName both fall back to TargetID."""
    with report.store.connect() as conn:
        conn.execute("UPDATE Target SET Name = '' WHERE TargetID = ?", (TARGET_ID,))
        conn.execute(
            "INSERT INTO TreatedTarget (TargetID, RealmID, TargetName) VALUES (?, ?, '')",
            (TARGET_ID, report.realm_id),
        )
        conn.commit()

    report.record()

    results = report.store.export_treated_data_summary(report.realm_id)

    assert results[0]["TargetName"] == TARGET_ID


# ----------------------------------------------------------------------
# CSV writers
# ----------------------------------------------------------------------


def test_write_for_custodian_review_uses_the_store_export(
    report: ReportScenario, tmp_path: Path
) -> None:
    rows = report.store.export_for_custodian_review(report.realm_id)
    output = tmp_path / "for_custodian_review.csv"

    write_for_custodian_review(rows, output)

    with output.open(encoding="utf-8", newline="") as handle:
        written = list(csv.DictReader(handle))

    assert list(written[0]) == list(CUSTODIAN_FIELDNAMES)
    assert written[0]["TargetID"] == TARGET_ID
    assert written[0]["RealmName"] == REALM_NAME


def test_write_treatment_summary_appends_treatment_date(
    report: ReportScenario, tmp_path: Path
) -> None:
    report.record()
    rows = report.store.export_treated_data_summary(report.realm_id)
    output = tmp_path / "treatment_summary.csv"

    write_treatment_summary(rows, output)

    with output.open(encoding="utf-8", newline="") as handle:
        written = list(csv.DictReader(handle))

    assert list(written[0]) == list(TREATMENT_SUMMARY_FIELDNAMES)
    assert written[0]["CollectionName"] == "Collection1"
    assert written[0]["TreatmentDate"]


def test_write_treatment_header_uses_the_dynamic_udf_header(
    report: ReportScenario, tmp_path: Path
) -> None:
    with report.store.connect() as conn:
        conn.execute(
            "INSERT INTO UserDefinedField (UDFID, UDFName, RealmID) VALUES (?, ?, ?)",
            ("UDF_01", "TestField1", report.realm_id),
        )
        conn.commit()
    report.record()

    header, rows = report.store.export_treated_header_records(report.realm_id)
    output = tmp_path / "treatment_header.csv"

    write_treatment_header((header, rows), output)

    with output.open(encoding="utf-8", newline="") as handle:
        written = list(csv.reader(handle))

    assert written[0] == header
    assert len(written) == 2
    assert TARGET_ID in written[1]


# ----------------------------------------------------------------------
# CSV formula injection neutralisation
# ----------------------------------------------------------------------


def test_write_for_custodian_review_neutralises_formula_like_values(
    tmp_path: Path,
) -> None:
    """Values starting with a formula character are prefixed with an apostrophe."""
    rows = [
        {
            "RealmName": "=cmd|'/C calc'!A0",
            "DataCustodianID": "CUST-101",
            "DataCustodianName": "Alex Custodian",
            "CIID": "1",
            "TreatmentTypeName": "+type",
            "TargetID": "@target",
            "TargetName": "-name",
            "RepositoryName": "Repo",
            "CollectionName": "Coll",
            "CollectionJurisdiction": "AU",
            "SourceOfCollection": "src",
            "SourceQueryKey": "key",
            "SourceQueryStartDate": "2020-01-01",
            "SourceQueryEndDate": "2026-01-01",
            "NumberOfRecords": 1,
            "ReportDate": "2026-12-26",
        }
    ]
    output = tmp_path / "review.csv"

    write_for_custodian_review(rows, output)

    with output.open(encoding="utf-8", newline="") as handle:
        written = list(csv.DictReader(handle))

    assert written[0]["RealmName"] == "'=cmd|'/C calc'!A0"
    assert written[0]["TreatmentTypeName"] == "'+type"
    assert written[0]["TargetID"] == "'@target"
    assert written[0]["TargetName"] == "'-name"
    assert written[0]["RepositoryName"] == "Repo"
    assert written[0]["NumberOfRecords"] == "1"


def test_write_treatment_header_neutralises_formula_like_cells(
    tmp_path: Path,
) -> None:
    """Header names and record cells are neutralised; the shape contract holds."""
    header = ["TargetID", "=Danger", "Normal"]
    records = [["ACC-123456", "=1+1", "+9"]]
    output = tmp_path / "header.csv"

    write_treatment_header((header, records), output)

    with output.open(encoding="utf-8", newline="") as handle:
        written = list(csv.reader(handle))

    assert written[0] == ["TargetID", "'=Danger", "Normal"]
    assert written[1] == ["ACC-123456", "'=1+1", "'+9"]


def test_read_approved_candidates_de_neutralises_round_trip(tmp_path: Path) -> None:
    """Exported apostrophe markers are stripped so identifiers round-trip."""
    from azrael.cli.csv_exporter import read_approved_candidates

    review = tmp_path / "review.csv"
    review.write_text(
        "TargetID,RepositoryName,CollectionName,Approved\n"
        "'=ACC-123456,Repo,Coll,Y\n"
        "ACC-654321,Repo,Coll,Y\n"
        "'O'Brien,Repo,Coll,Y\n",
        encoding="utf-8",
    )

    approved = read_approved_candidates(review)

    assert ("=ACC-123456", "Repo", "Coll") in approved
    assert ("ACC-654321", "Repo", "Coll") in approved
    assert ("'O'Brien", "Repo", "Coll") in approved
