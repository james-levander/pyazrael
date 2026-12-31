"""Resilience of the packaged store and pipeline to bad data and crashing providers.

The legacy module patched ``db.core.DB_PATH``, the module-level ``SEED_*_CSV_PATH``
globals, and the provider registries in place. Every seeding entry point now takes
an explicit store and CSV path, event persistence is
:meth:`SqliteAzraelStore.save_events`, and provider dispatch goes through the
injectable registries, so the tests below write real files and register fakes
explicitly.
"""

from __future__ import annotations

import logging
from pathlib import Path

import pytest
from azrael.core.models import CandidateContext, EventContext
from azrael.core.pipeline import AzraelPipeline
from azrael.core.providers import ProviderRegistry
from azrael.core.rules import Rule, has_valid_dates, is_more_than_years_ago
from azrael.sqlite.config import (
    recreate_database,
    reload_also_known_as,
    reload_configuration,
    reload_excludes,
    reload_user_defined_fields,
    validate_app_config,
)
from azrael.sqlite.store import SqliteAzraelStore

APP_CONFIG_HEADER = (
    "RealmName,RealmHeaderScript,RepositoryTypeName,RepositoryName,"
    "RepositoryDescription,CIID,DataCustodianID,DataCustodianName,CollectionName,"
    "CollectionTypeName,TreatmentTypeName,JurisdictionName,TreatmentCandidateScript,"
    "TreatmentScript,EventTypeName,EventTypeDescription,TargetEventScript\n"
)

EXCLUSION_HEADER = (
    "TargetID,Name,Reason,DataCustodianID,DataCustodianName,CreatedDate\n"
)
AKA_HEADER = (
    "TargetID1,TargetName1,TargetID2,TargetName2,"
    "DataCustodianID,DataCustodianName,CreatedDate\n"
)
UDF_HEADER = "RealmName,UDFID,UDFName\n"

ORDER_ROW = (
    "SALES,find_sales_header,SOR,CRMAU,Legacy CRM Australia,2001,CUST-201,Taylor Custodian,"
    "sales_order,Transaction Data,Purge,AU,find_sales_candidate,purge_crmau_sales_order,"
    "last_order_date,Date customer last placed an order,find_last_event_crmau_order\n"
)
CLOSE_ROW = (
    "SALES,find_sales_header,SOR,CRMAU,Legacy CRM Australia,2001,CUST-201,Taylor Custodian,"
    "customer,Master Data,Purge,AU,find_sales_candidate,,account_closed_date,"
    "Date customer account closed,find_last_event_crmau_close\n"
)
CAND_ORDER_ROW = (
    "SALES,find_sales_header,SOR,CRMAU,Legacy CRM Australia,2001,CUST-201,Taylor Custodian,"
    "sales_order,Transaction Data,Purge,AU,find_candidate_order,purge_crmau_sales_order,"
    "last_order_date,Date customer last placed an order,find_last_event_crmau_order\n"
)
CAND_CUST_ROW = (
    "SALES,find_sales_header,SOR,CRMAU,Legacy CRM Australia,2001,CUST-201,Taylor Custodian,"
    "customer,Master Data,Purge,AU,find_candidate_customer,,account_closed_date,"
    "Date customer account closed,find_last_event_crmau_close\n"
)


def write(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    return path


@pytest.fixture
def config_paths(tmp_path: Path) -> dict[str, Path]:
    """Paths for the four config CSVs a full seed needs."""
    return {
        "app": tmp_path / "application_config.csv",
        "udf": tmp_path / "user_defined_fields.csv",
        "excludes": tmp_path / "exclusions.csv",
        "aka": tmp_path / "also_known_as.csv",
    }


@pytest.fixture
def seeded_store(
    store: SqliteAzraelStore, config_paths: dict[str, Path]
) -> SqliteAzraelStore:
    """A store seeded with one realm carrying two event and candidate scripts."""
    write(config_paths["app"], APP_CONFIG_HEADER + ORDER_ROW + CLOSE_ROW)
    write(config_paths["udf"], UDF_HEADER)
    write(config_paths["excludes"], EXCLUSION_HEADER)
    write(config_paths["aka"], AKA_HEADER)

    recreate_database(
        store,
        app_config_csv=config_paths["app"],
        udf_csv=config_paths["udf"],
        excludes_csv=config_paths["excludes"],
        aka_csv=config_paths["aka"],
    )
    return store


def first_event_type_id(store: SqliteAzraelStore) -> int:
    with store.connect() as conn:
        row = conn.execute("SELECT MIN(EventTypeID) AS ID FROM EventType").fetchone()
    return row["ID"]


def event_rows(store: SqliteAzraelStore) -> list[tuple]:
    with store.connect() as conn:
        return [
            tuple(row)
            for row in conn.execute(
                "SELECT TargetID, SourceCollectionKey, SourceCollectionDate, QueryDate, Name "
                "FROM EventStage ORDER BY TargetID"
            )
        ]


# ----------------------------------------------------------------------
# Per-script isolation in event sync
# ----------------------------------------------------------------------


class BrokenEventProvider:
    def fetch(self, script_name: str, context: EventContext | None = None) -> list:
        raise ConnectionError("Upstream CRM API unreachable")


class HealthyEventProvider:
    def fetch(self, script_name: str, context: EventContext | None = None) -> list:
        return [
            {
                "TargetID": "ACC-123456",
                "Name": "Acme Corp",
                "SourceOfCollection": "CRMAU.sales_order",
                "SourceCollectionKey": "key-healthy",
                "SourceCollectionDate": "2014-08-25",
                "QueryDate": "2026-12-17",
            }
        ]


class BrokenCandidateProvider:
    def fetch(
        self,
        script_name: str,
        eligible_targets: list[str],
        context: CandidateContext | None = None,
    ) -> list:
        raise ConnectionError("Upstream candidate API unreachable")


class HealthyCandidateProvider:
    def fetch(
        self,
        script_name: str,
        eligible_targets: list[str],
        context: CandidateContext | None = None,
    ) -> list:
        return []


def test_event_sync_isolates_crashing_script_from_healthy_scripts(
    seeded_store: SqliteAzraelStore, caplog: pytest.LogCaptureFixture
) -> None:
    """A broken event script rolls back only its own work; healthy scripts commit."""
    registry = ProviderRegistry[object]("event")
    registry.register_class("find_last_event_crmau_close", BrokenEventProvider)
    registry.register_class("find_last_event_crmau_order", HealthyEventProvider)

    with caplog.at_level(logging.ERROR):
        failed = AzraelPipeline(seeded_store, [], event_reg=registry)._sync_events()

    assert failed == ["find_last_event_crmau_close"]
    assert "Event sync failed for script find_last_event_crmau_close" in caplog.text
    assert event_rows(seeded_store) == [
        ("ACC-123456", "key-healthy", "2014-08-25", "2026-12-17", "Acme Corp")
    ]


def test_stage_reports_failed_sync_scripts(
    seeded_store: SqliteAzraelStore, caplog: pytest.LogCaptureFixture
) -> None:
    """stage() surfaces per-script sync failures instead of hiding the degradation."""
    registry = ProviderRegistry[object]("event")
    registry.register_class("find_last_event_crmau_close", BrokenEventProvider)
    registry.register_class("find_last_event_crmau_order", HealthyEventProvider)

    with caplog.at_level(logging.ERROR):
        result = AzraelPipeline(seeded_store, [], event_reg=registry).stage()

    assert result.failed_sync_scripts == ["find_last_event_crmau_close"]


def test_stage_reports_failed_candidate_scripts(
    store: SqliteAzraelStore,
    config_paths: dict[str, Path],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """stage() surfaces per-script candidate fetch failures instead of silently under-staging."""
    write(config_paths["app"], APP_CONFIG_HEADER + CAND_ORDER_ROW + CAND_CUST_ROW)
    write(config_paths["udf"], UDF_HEADER)
    write(config_paths["excludes"], EXCLUSION_HEADER)
    write(config_paths["aka"], AKA_HEADER)

    recreate_database(
        store,
        app_config_csv=config_paths["app"],
        udf_csv=config_paths["udf"],
        excludes_csv=config_paths["excludes"],
        aka_csv=config_paths["aka"],
    )

    event_reg = ProviderRegistry[object]("event")
    event_reg.register_class("find_last_event_crmau_order", HealthyEventProvider)
    event_reg.register_class("find_last_event_crmau_close", HealthyEventProvider)

    candidate_reg = ProviderRegistry[object]("candidate")
    candidate_reg.register_class("find_candidate_order", BrokenCandidateProvider)
    candidate_reg.register_class("find_candidate_customer", HealthyCandidateProvider)

    rules = [
        Rule(
            name="order_older_than_7_years",
            outcome="ELIGIBLE",
            reason="Last order more than 7 years ago",
            matches=lambda r: (
                r.EventTypeName == "last_order_date"
                and has_valid_dates(r)
                and is_more_than_years_ago(r, 7)
            ),
        )
    ]

    with caplog.at_level(logging.ERROR):
        result = AzraelPipeline(
            store, rules, event_reg=event_reg, candidate_reg=candidate_reg
        ).stage()

    assert result.failed_candidate_scripts == ["find_candidate_order"]
    assert "Candidate fetch failed for script find_candidate_order" in caplog.text


# ----------------------------------------------------------------------
# Event staging validation
# ----------------------------------------------------------------------


def test_save_events_deduplicates_and_skips_invalid_event_type_ids(
    seeded_store: SqliteAzraelStore, caplog: pytest.LogCaptureFixture
) -> None:
    """Duplicate (TargetID, EventTypeID) rows keep the latest date; bad IDs are skipped."""
    event_type_id = first_event_type_id(seeded_store)

    def row(**overrides) -> dict:
        return {
            "TargetID": "ACC-123456",
            "Name": "Acme Corp",
            "EventTypeID": event_type_id,
            "SourceOfCollection": "src",
            "SourceCollectionKey": "key",
            "SourceCollectionDate": "2014-05-01",
            "QueryDate": "2026-12-17",
            **overrides,
        }

    with caplog.at_level(logging.WARNING):
        seeded_store.save_events(
            [
                row(SourceCollectionKey="older-key", SourceCollectionDate="2010-01-01"),
                row(SourceCollectionKey="newer-key"),
                row(SourceCollectionKey="bad-et", EventTypeID=999999),
                row(SourceCollectionKey="newest-key", SourceCollectionDate="2015-06-01"),
            ]
        )

    assert "unknown or invalid EventTypeID=999999" in caplog.text
    staged = event_rows(seeded_store)
    assert len(staged) == 1
    assert staged[0][:3] == ("ACC-123456", "newest-key", "2015-06-01")


def test_save_events_drops_none_dated_row_and_keeps_the_healthy_one(
    seeded_store: SqliteAzraelStore, caplog: pytest.LogCaptureFixture
) -> None:
    """A ragged row is dropped with a named diagnostic, never staged as NULL."""
    event_type_id = first_event_type_id(seeded_store)

    with caplog.at_level(logging.WARNING):
        seeded_store.save_events(
            [
                {
                    "TargetID": "ACC-123456",
                    "EventTypeID": event_type_id,
                    "SourceOfCollection": "src",
                    "SourceCollectionKey": "key-1",
                    "SourceCollectionDate": "2014-01-01",
                    "QueryDate": "2026-12-17",
                },
                {
                    "TargetID": "ACC-123456",
                    "EventTypeID": event_type_id,
                    "SourceOfCollection": "src",
                    "SourceCollectionDate": None,
                    "QueryDate": None,
                },
            ]
        )

    assert "Skipping event row for TargetID='ACC-123456'" in caplog.text
    assert "invalid date(s): SourceCollectionDate=None, QueryDate=None" in caplog.text

    assert event_rows(seeded_store) == [
        ("ACC-123456", "key-1", "2014-01-01", "2026-12-17", None)
    ]

    with seeded_store.connect() as conn:
        null_staged = conn.execute(
            """
            SELECT COUNT(*) AS N FROM EventStage
            WHERE SourceCollectionKey IS NULL
               OR SourceCollectionDate IS NULL
               OR QueryDate IS NULL
            """
        ).fetchone()["N"]

        target = conn.execute(
            """
            SELECT LatestSourceCollectionKey, LatestSourceCollectionDate
            FROM Target WHERE TargetID = 'ACC-123456'
            """
        ).fetchone()

    assert null_staged == 0
    assert (
        target["LatestSourceCollectionKey"],
        target["LatestSourceCollectionDate"],
    ) == ("key-1", "2014-01-01")


def test_save_events_skips_rows_that_cannot_satisfy_not_null(
    seeded_store: SqliteAzraelStore, caplog: pytest.LogCaptureFixture
) -> None:
    """A partial row is skipped with a named diagnostic instead of aborting the batch."""
    event_type_id = first_event_type_id(seeded_store)

    complete = {
        "TargetID": "ACC-123456",
        "Name": "Acme Corp",
        "EventTypeID": event_type_id,
        "SourceOfCollection": "src",
        "SourceCollectionKey": "k1",
        "SourceCollectionDate": "2010-01-01",
        "QueryDate": "2026-12-17",
    }
    partial_newer = {
        **complete,
        "SourceCollectionDate": "2014-01-01",
        "SourceCollectionKey": None,
        "QueryDate": None,
        "Name": None,
    }

    with caplog.at_level(logging.WARNING):
        seeded_store.save_events([complete, partial_newer])

    assert event_rows(seeded_store) == [
        ("ACC-123456", "k1", "2010-01-01", "2026-12-17", "Acme Corp")
    ]
    assert "Skipping event row for TargetID='ACC-123456'" in caplog.text
    assert "QueryDate=None" in caplog.text


# ----------------------------------------------------------------------
# Ragged CSV rejection
# ----------------------------------------------------------------------


def test_ragged_application_config_csv_is_rejected(
    seeded_store: SqliteAzraelStore, tmp_path: Path
) -> None:
    """An unescaped extra comma in application_config.csv raises ValueError."""
    lines = (APP_CONFIG_HEADER + ORDER_ROW).splitlines()
    lines[1] = f"{lines[1]},unexpected_extra_column"
    ragged_app = write(tmp_path / "ragged_app.csv", "\n".join(lines) + "\n")

    with (
        seeded_store.connect() as conn,
        pytest.raises(ValueError, match="ragged_app.csv row 2: Ragged CSV row detected"),
    ):
        validate_app_config(conn, ragged_app)

    with pytest.raises(ValueError, match="ragged_app.csv row 2: Ragged CSV row detected"):
        reload_configuration(seeded_store, ragged_app)


def test_ragged_exclusion_csv_is_rejected(
    seeded_store: SqliteAzraelStore, tmp_path: Path
) -> None:
    bad_excl = write(
        tmp_path / "ragged_excl.csv",
        EXCLUSION_HEADER
        + "ACC-777666,Acme Holdings,Legal Hold, Reason with comma,"
        "CUST-202,Jordan Custodian,2026-09-05\n",
    )

    with pytest.raises(ValueError, match="ragged_excl.csv row 2: Ragged CSV row detected"):
        reload_excludes(seeded_store, bad_excl)


def test_ragged_aka_csv_is_rejected(
    seeded_store: SqliteAzraelStore, tmp_path: Path
) -> None:
    bad_aka = write(
        tmp_path / "ragged_aka.csv",
        AKA_HEADER
        + "ACC-777666,Acme, Holdings,ACC-555555,Acme Holdings Ltd,"
        "CUST-202,Jordan Custodian,2026-09-06\n",
    )

    with pytest.raises(ValueError, match="ragged_aka.csv row 2: Ragged CSV row detected"):
        reload_also_known_as(seeded_store, bad_aka)


def test_ragged_udf_csv_is_rejected(seeded_store: SqliteAzraelStore, tmp_path: Path) -> None:
    bad_udf = write(
        tmp_path / "ragged_udf.csv",
        UDF_HEADER + "SALES,UDF_01,CustomerSegment,ExtraCol\n",
    )

    with pytest.raises(ValueError, match="UDF CSV row 2: Ragged CSV row detected"):
        reload_user_defined_fields(seeded_store, bad_udf)


# ----------------------------------------------------------------------
# Per-script isolation in treatment
# ----------------------------------------------------------------------


class SucceedingTreatmentProvider:
    def execute(self, script_name: str, candidates: list) -> list:
        return [
            {
                "TargetID": candidate["TargetID"],
                "CollectionID": candidate["CollectionID"],
                "status": "SUCCESS",
            }
            for candidate in candidates
        ]


class CrashingTreatmentProvider:
    def execute(self, script_name: str, candidates: list) -> list:
        raise RuntimeError("Simulated database outage during purge")


class FailingTreatmentProvider:
    def execute(self, script_name: str, candidates: list) -> list:
        return [
            {
                "TargetID": candidate["TargetID"],
                "CollectionID": candidate["CollectionID"],
                "status": "FAILED",
                "error": "Simulated purge failure",
            }
            for candidate in candidates
        ]


def seeded_realm_id(store: SqliteAzraelStore) -> int:
    """Resolve the seeded realm's ID by name."""
    with store.connect() as conn:
        row = conn.execute(
            "SELECT RealmID FROM Realm WHERE RealmName = ?", ("SALES",)
        ).fetchone()
    assert row is not None, "seeded_store did not create the 'SALES' realm"
    return row["RealmID"]


def candidate_row(
    store: SqliteAzraelStore, target_id: str = "ACC-123456", collection: str = "sales_order"
) -> dict:
    """Build a CandidateStage row for one seeded collection."""
    with store.connect() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO Target (TargetID, Name) VALUES (?, ?)",
            (target_id, "Acme Corp"),
        )
        conn.commit()
        rows = conn.execute(
            """
            SELECT r.RepositoryID AS RepositoryID,
                   c.CollectionID AS CollectionID,
                   c.JurisdictionID AS JurisdictionID
            FROM Collection c
            INNER JOIN Repository r ON c.RepositoryID = r.RepositoryID
            WHERE c.CollectionName = ?
            """,
            (collection,),
        ).fetchone()
    return {
        "TargetID": target_id,
        "RepositoryID": rows["RepositoryID"],
        "CollectionID": rows["CollectionID"],
        "JurisdictionID": rows["JurisdictionID"],
        "SourceOfCollection": f"CRMAU.{collection}",
        "SourceQueryKey": target_id,
        "SourceQueryStartDate": "1950-01-01",
        "SourceQueryEndDate": "2100-12-31",
        "NumberOfRecords": 1,
        "QueryDate": "2026-12-17",
    }


def treat(
    store: SqliteAzraelStore, registry: ProviderRegistry
) -> tuple[list[str], list[str], list[str], list[str]]:
    """Run one treatment cycle, mirroring AzraelPipeline._run_treatments."""
    pipeline = AzraelPipeline(store, [], treatment_reg=registry)
    realm_id = seeded_realm_id(store)
    staged_ids = store.get_staged_target_ids(realm_id, "test-run")
    assert staged_ids, (
        "no candidates staged for the seeded realm; the test would pass "
        "vacuously without exercising any provider"
    )
    return pipeline._run_treatments(
        realm_id=realm_id,
        header_rows=[
            {"TargetID": target_id, "UDF_01": "V1"} for target_id in staged_ids
        ],
        allowed_target_ids=set(staged_ids),
        stage_run_id="test-run",
    )


def recorded_pairs(store: SqliteAzraelStore) -> set[tuple[str, str]]:
    """(TargetID, CollectionName) pairs that reached the treatment ledger."""
    with store.connect() as conn:
        return {
            (row["TargetID"], row["CollectionName"])
            for row in conn.execute(
                """
                SELECT thr.TargetID AS TargetID, c.CollectionName AS CollectionName
                FROM TreatmentSummary ts
                INNER JOIN TreatedTarget thr
                    ON ts.TreatedTargetID = thr.TreatedTargetID
                INNER JOIN Collection c ON ts.CollectionID = c.CollectionID
                """
            )
        }


def test_treatment_script_crash_does_not_lose_the_rest_of_the_audit_trail(
    seeded_store: SqliteAzraelStore, caplog: pytest.LogCaptureFixture
) -> None:
    """If one script raises, the other scripts still execute and are recorded."""
    seeded_store.stage_candidates(
        [
            candidate_row(seeded_store, target_id="ACC-123456"),
            candidate_row(seeded_store, target_id="ACC-654321", collection="customer"),
        ],
        realm_id=seeded_realm_id(seeded_store),
        stage_run_id="test-run",
    )

    registry = ProviderRegistry[object]("treatment")
    registry.register_class("purge_crmau_sales_order", CrashingTreatmentProvider)
    registry.register_class("treat_customer", SucceedingTreatmentProvider)
    with seeded_store.connect() as conn:
        conn.execute(
            "UPDATE Collection SET TreatmentScript = 'treat_customer' "
            "WHERE CollectionName = 'customer'"
        )
        conn.commit()

    with caplog.at_level(logging.ERROR):
        treat(seeded_store, registry)

    assert "purge_crmau_sales_order raised an exception" in caplog.text
    assert recorded_pairs(seeded_store) == {("ACC-654321", "customer")}


def test_failed_treatment_results_are_excluded_from_the_summary(
    seeded_store: SqliteAzraelStore, caplog: pytest.LogCaptureFixture
) -> None:
    """A FAILED result is excluded from the ledger but reported by name at ERROR."""
    seeded_store.stage_candidates(
        [candidate_row(seeded_store)],
        realm_id=seeded_realm_id(seeded_store),
        stage_run_id="test-run",
    )

    registry = ProviderRegistry[object]("treatment")
    registry.register_class("purge_crmau_sales_order", FailingTreatmentProvider)

    with caplog.at_level(logging.ERROR):
        recorded, skipped, failed, failed_scripts = treat(seeded_store, registry)

    assert recorded == []
    assert skipped == []
    assert failed == []
    assert failed_scripts == []
    assert recorded_pairs(seeded_store) == set()

    assert "Treatment failed for TargetID=ACC-123456" in caplog.text
    assert "Simulated purge failure" in caplog.text
