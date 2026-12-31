"""Treatment provider dispatch and staged-candidate queries."""

from __future__ import annotations

from typing import Any

import pytest
from azrael.core.models import (
    MISSING_TREATMENT_SCRIPT,
    normalize_collection_id,
    normalize_target_id,
)
from azrael.core.pipeline import AzraelPipeline, _normalize_approved_pairs
from azrael.core.providers import ProviderRegistry
from azrael.core.rules import Rule
from azrael.sqlite.store import SqliteAzraelStore

TARGET_IDS = ("ACC-123456", "ACC-654321")
BILLING_TARGET_ID = "ACC-999999"

EVENT_SCRIPT = "find_last_order"
ORDER_SCRIPT = "find_candidate_order"
CUSTOMER_SCRIPT = "find_candidate_customer"
BILLING_SCRIPT = "find_candidate_billing"
PURGE_SCRIPT = "purge_order"
HEADER_SCRIPT = "find_sales_header"

ORDER_COLLECTION = "sales_order"
CUSTOMER_COLLECTION = "customer_profile"
BILLING_COLLECTION = "invoice_record"

ANY_ACTIVITY = Rule(
    name="any_activity",
    outcome="ELIGIBLE",
    reason="Any activity found",
    matches=lambda event: True,
)


def _provider_class(provider: Any, method: str) -> type:
    """Adapt a pre-built instance so a registry can construct it with no arguments."""

    def invoke(self, *args, **kwargs):
        return getattr(provider, method)(*args, **kwargs)

    return type(f"Bound{method.title()}", (), {method: invoke})


class FakeEventProvider:
    """One event row per target, enough to make every target eligible."""

    def fetch(self, script_name: str, context: Any = None) -> list[dict[str, Any]]:
        return [
            {
                "TargetID": target_id,
                "Name": f"Name {target_id}",
                "SourceOfCollection": "test.order",
                "SourceCollectionKey": "key-1",
                "SourceCollectionDate": "2010-01-01",
                "QueryDate": "2026-01-01",
            }
            for target_id in TARGET_IDS
        ]


class FakeCandidateProvider:
    """Stages one candidate per eligible target into whatever collection is running."""

    def fetch(
        self,
        script_name: str,
        eligible_targets: list[str],
        context: Any = None,
    ) -> list[dict[str, Any]]:
        return [
            {
                "TargetID": target_id,
                "SourceOfCollection": f"test.{context.CollectionName}",
                "SourceQueryKey": target_id,
                "SourceQueryStartDate": "1950-01-01",
                "SourceQueryEndDate": "2100-12-31",
                "NumberOfRecords": 1,
                "QueryDate": "2026-01-01",
            }
            for target_id in eligible_targets
        ]


class FakeHeaderProvider:
    """Returns audit UDF data for the targets it was given."""

    def __init__(self, target_ids: tuple[str, ...] = TARGET_IDS) -> None:
        self.target_ids = list(target_ids)
        self.calls: list[list[str]] = []

    def fetch(
        self, script_name: str, treated_targets: list[str]
    ) -> list[dict[str, Any]]:
        self.calls.append(list(treated_targets))
        return [
            {"TargetID": target_id, "UDF_01": "audit"}
            for target_id in self.target_ids
        ]


class RecordingTreatmentProvider:
    """Records every invocation; optionally fails or returns canned results."""

    def __init__(
        self,
        results: list[dict[str, Any]] | None = None,
        error: Exception | None = None,
    ) -> None:
        self.results = results
        self.error = error
        self.calls: list[tuple[str, list[str]]] = []

    def execute(
        self, script_name: str, candidates: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        self.calls.append(
            (script_name, [normalize_target_id(c["TargetID"]) for c in candidates])
        )
        if self.error is not None:
            raise self.error
        if self.results is not None:
            return list(self.results)
        return [
            {
                "TargetID": candidate["TargetID"],
                "CollectionID": candidate["CollectionID"],
                "status": "SUCCESS",
            }
            for candidate in candidates
        ]


def _candidate_row(
    target_id: str,
    repository_id: int,
    collection_id: int,
    jurisdiction_id: int,
) -> dict[str, Any]:
    """A row carrying every CandidateStage NOT NULL field."""
    return {
        "TargetID": target_id,
        "RepositoryID": repository_id,
        "CollectionID": collection_id,
        "JurisdictionID": jurisdiction_id,
        "SourceOfCollection": "test.source",
        "SourceQueryKey": normalize_target_id(target_id),
        "SourceQueryStartDate": "1950-01-01",
        "SourceQueryEndDate": "2100-12-31",
        "NumberOfRecords": 1,
        "QueryDate": "2026-01-01",
    }


def _summary_pairs(store: SqliteAzraelStore, realm_id: int) -> set[tuple[str, str]]:
    with store.connect() as conn:
        rows = conn.execute(
            """
            SELECT thr.TargetID, r.CollectionName
            FROM TreatmentSummary ts
            INNER JOIN TreatedTarget thr
                ON ts.TreatedTargetID = thr.TreatedTargetID
            INNER JOIN Collection r
                ON ts.CollectionID = r.CollectionID
            WHERE thr.RealmID = ?
            """,
            (realm_id,),
        ).fetchall()
    return {(row["TargetID"], row["CollectionName"]) for row in rows}


class Scenario:
    """An initialised store wired to injected providers."""

    def __init__(
        self,
        store: SqliteAzraelStore,
        realm_id: int,
        billing_realm_id: int,
        repository_id: int,
        billing_repository_id: int,
        jurisdiction_id: int,
        order_collection: int,
        customer_collection: int,
        billing_collection: int,
    ) -> None:
        self.store = store
        self.realm_id = realm_id
        self.billing_realm_id = billing_realm_id
        self.repository_id = repository_id
        self.billing_repository_id = billing_repository_id
        self.jurisdiction_id = jurisdiction_id
        self.order_collection = order_collection
        self.customer_collection = customer_collection
        self.billing_collection = billing_collection
        self.header = FakeHeaderProvider()
        self.treatment = RecordingTreatmentProvider()

    def candidate(self, target_id: str, collection_id: int) -> dict[str, Any]:
        return _candidate_row(
            target_id,
            self.repository_id,
            collection_id,
            self.jurisdiction_id,
        )

    def _build_pipeline(self) -> AzraelPipeline:
        event_reg = ProviderRegistry("event")
        event_reg.register_class(EVENT_SCRIPT, _provider_class(FakeEventProvider(), "fetch"))

        candidate_reg = ProviderRegistry("candidate")
        for script in (ORDER_SCRIPT, CUSTOMER_SCRIPT, BILLING_SCRIPT):
            candidate_reg.register_class(
                script, _provider_class(FakeCandidateProvider(), "fetch")
            )

        header_reg = ProviderRegistry("header")
        header_reg.register_class(HEADER_SCRIPT, _provider_class(self.header, "fetch"))

        treatment_reg = ProviderRegistry("treatment")
        treatment_reg.register_class(PURGE_SCRIPT, _provider_class(self.treatment, "execute"))

        return AzraelPipeline(
            self.store,
            [ANY_ACTIVITY],
            event_reg=event_reg,
            candidate_reg=candidate_reg,
            header_reg=header_reg,
            treatment_reg=treatment_reg,
        )

    def run(self, realm_id: int | None = None) -> Any:
        return self._build_pipeline().run(
            realm_id=self.realm_id if realm_id is None else realm_id
        )

    def stage(self, realm_id: int | None = None) -> Any:
        return self._build_pipeline().stage(
            realm_id=self.realm_id if realm_id is None else realm_id
        )

    def treat(
        self,
        approved_pairs: set[tuple[str, int]] | None = None,
        realm_id: int | None = None,
        stage_run_id: str = "",
    ) -> Any:
        return self._build_pipeline().treat(
            realm_id=self.realm_id if realm_id is None else realm_id,
            approved_pairs=approved_pairs,
            stage_run_id=stage_run_id,
        )


@pytest.fixture
def scenario(store: SqliteAzraelStore, entities) -> Scenario:
    """Realm 1 carries a scripted and an unscripted collection; realm 2 is separate."""
    realm_id = entities.realm("SALES")
    repository_id = entities.repository(realm_id=realm_id)
    order_collection = entities.collection(
        repository_id=repository_id,
        name=ORDER_COLLECTION,
        candidate_script=ORDER_SCRIPT,
        treatment_script=PURGE_SCRIPT,
    )
    customer_collection = entities.collection(
        repository_id=repository_id,
        name=CUSTOMER_COLLECTION,
        candidate_script=CUSTOMER_SCRIPT,
        treatment_script=None,
    )
    entities.event_type(
        collection_id=order_collection, name="last_order_date", script=EVENT_SCRIPT
    )

    billing_realm_id = entities.realm("BILLING", header_script="find_billing_header")
    billing_repository_id = entities.repository(
        name="BILLING_SYS", realm_id=billing_realm_id, ciid="1001"
    )
    billing_collection = entities.collection(
        repository_id=billing_repository_id,
        name=BILLING_COLLECTION,
        candidate_script=BILLING_SCRIPT,
        treatment_script="purge_billing",
    )

    for target_id in (*TARGET_IDS, BILLING_TARGET_ID):
        entities.target(target_id, f"Name {target_id}")

    return Scenario(
        store=store,
        realm_id=realm_id,
        billing_realm_id=billing_realm_id,
        repository_id=repository_id,
        billing_repository_id=billing_repository_id,
        jurisdiction_id=entities.reference_id("jurisdiction"),
        order_collection=order_collection,
        customer_collection=customer_collection,
        billing_collection=billing_collection,
    )


# ----------------------------------------------------------------------
# Staged candidate queries
# ----------------------------------------------------------------------


def test_candidates_for_treatment_are_realm_scoped_and_enriched(scenario: Scenario) -> None:
    """Enrichment supplies the script/type/realm a treatment run needs, scoped to one realm."""
    scenario.store.stage_candidates(
        [
            scenario.candidate("ACC-123456", scenario.order_collection),
            scenario.candidate("ACC-654321", scenario.customer_collection),
        ],
        realm_id=scenario.realm_id,
        stage_run_id="test-run",
    )
    scenario.store.stage_candidates(
        [
            _candidate_row(
                BILLING_TARGET_ID,
                scenario.billing_repository_id,
                scenario.billing_collection,
                scenario.jurisdiction_id,
            )
        ],
        realm_id=scenario.billing_realm_id,
        stage_run_id="test-run",
    )

    candidates = scenario.store.get_candidates_for_treatment(scenario.realm_id, "test-run")
    pairs = {(row["TargetID"], row["CollectionName"]) for row in candidates}
    assert pairs == {("ACC-123456", ORDER_COLLECTION), ("ACC-654321", CUSTOMER_COLLECTION)}

    order = next(row for row in candidates if row["CollectionName"] == ORDER_COLLECTION)
    assert order["TreatmentScript"] == PURGE_SCRIPT
    assert order["TreatmentTypeName"] == "Purge"
    assert order["RepositoryName"] == "Sales Repository"
    assert order["RealmName"] == "SALES"
    assert order["TargetName"] == "Name ACC-123456"

    assert [row["TargetID"] for row in
            scenario.store.get_candidates_for_treatment(scenario.billing_realm_id, "test-run")] == [
        BILLING_TARGET_ID
    ]


def test_candidates_for_treatment_normalize_padded_target_ids(scenario: Scenario) -> None:
    """Whitespace-padded TargetIDs read back canonical, matching staging output."""
    scenario.store.stage_candidates(
        [
            _candidate_row(
                " ACC-123456 ",
                scenario.repository_id,
                scenario.order_collection,
                scenario.jurisdiction_id,
            )
        ],
        realm_id=scenario.realm_id,
        stage_run_id="test-run",
    )

    candidates = scenario.store.get_candidates_for_treatment(scenario.realm_id, "test-run")

    assert [row["TargetID"] for row in candidates] == ["ACC-123456"]


def test_record_treatment_batch_ignores_staged_rows_from_another_stage_run(
    scenario: Scenario,
) -> None:
    """A leftover stage row is not enough to record: the run ID must match."""
    scenario.store.stage_candidates(
        [scenario.candidate("ACC-123456", scenario.order_collection)],
        realm_id=scenario.realm_id,
        stage_run_id="stale-run",
    )

    result = scenario.store.record_treatment_batch(
        scenario.realm_id,
        [{"TargetID": "ACC-123456", "UDF_01": "audit"}],
        [("ACC-123456", scenario.order_collection)],
        "current-run",
    )

    assert result.recorded_target_ids == []
    assert result.skipped_target_ids == []
    assert _summary_pairs(scenario.store, scenario.realm_id) == set()
    with scenario.store.connect() as conn:
        assert conn.execute("SELECT COUNT(*) AS n FROM TreatedTarget").fetchone()["n"] == 0


def test_record_treatment_batch_records_pairs_staged_in_the_current_stage_run(
    scenario: Scenario,
) -> None:
    """Positive control: the identical call records once the run ID matches."""
    scenario.store.stage_candidates(
        [scenario.candidate("ACC-123456", scenario.order_collection)],
        realm_id=scenario.realm_id,
        stage_run_id="current-run",
    )

    result = scenario.store.record_treatment_batch(
        scenario.realm_id,
        [{"TargetID": "ACC-123456", "UDF_01": "audit"}],
        [("ACC-123456", scenario.order_collection)],
        "current-run",
    )

    assert result.recorded_target_ids == ["ACC-123456"]
    assert _summary_pairs(scenario.store, scenario.realm_id) == {
        ("ACC-123456", ORDER_COLLECTION)
    }


def test_scripted_candidates_reach_provider_unscripted_are_rejected(
    scenario: Scenario, caplog: pytest.LogCaptureFixture
) -> None:
    """Scripted candidates reach the provider; unscripted ones are rejected, not silently recorded."""
    with caplog.at_level("ERROR"):
        scenario.run()

    assert scenario.treatment.calls == [(PURGE_SCRIPT, ["ACC-123456", "ACC-654321"])]
    assert _summary_pairs(scenario.store, scenario.realm_id) == {
        ("ACC-123456", ORDER_COLLECTION),
        ("ACC-654321", ORDER_COLLECTION),
    }
    assert "TreatmentScript=None (no script configured)" in caplog.text


def test_failed_treatment_results_are_not_recorded(
    scenario: Scenario, caplog: pytest.LogCaptureFixture
) -> None:
    """A FAILED result yields no treated key, so no header or summary row is written."""
    scenario.treatment = RecordingTreatmentProvider(
        results=[
            {"TargetID": "ACC-123456", "CollectionID": scenario.order_collection, "status": "SUCCESS"},
            {
                "TargetID": "ACC-654321",
                "CollectionID": scenario.order_collection,
                "status": "FAILED",
                "error": "Database lock timeout",
            },
        ]
    )

    with caplog.at_level("ERROR"):
        scenario.run()

    assert ("ACC-123456", ORDER_COLLECTION) in _summary_pairs(scenario.store, scenario.realm_id)
    assert ("ACC-654321", ORDER_COLLECTION) not in _summary_pairs(scenario.store, scenario.realm_id)
    assert "Database lock timeout" in caplog.text
    assert ("ACC-654321", CUSTOMER_COLLECTION) not in _summary_pairs(scenario.store, scenario.realm_id)


def test_treatment_script_exception_does_not_abort_the_batch(
    scenario: Scenario, caplog: pytest.LogCaptureFixture
) -> None:
    """A raising script is logged, surfaced, and skipped; no candidates are recorded."""
    scenario.treatment = RecordingTreatmentProvider(error=RuntimeError("connection refused"))

    with caplog.at_level("ERROR"):
        result = scenario.run()

    assert scenario.treatment.calls == [(PURGE_SCRIPT, ["ACC-123456", "ACC-654321"])]
    assert _summary_pairs(scenario.store, scenario.realm_id) == set()
    assert "connection refused" in caplog.text
    assert result.failed_treatment_scripts == [PURGE_SCRIPT]


def test_targets_without_header_udf_data_are_never_treated(scenario: Scenario) -> None:
    """Header data is resolved first, so a target without it is never purged."""
    scenario.header = FakeHeaderProvider(target_ids=("ACC-123456",))

    scenario.run()

    assert scenario.treatment.calls == [(PURGE_SCRIPT, ["ACC-123456"])]
    assert _summary_pairs(scenario.store, scenario.realm_id) == {
        ("ACC-123456", ORDER_COLLECTION),
    }


def test_recording_a_second_run_does_not_duplicate_summaries(scenario: Scenario) -> None:
    """Re-running the same realm is idempotent: one summary row per target and collection."""
    scenario.run()
    first = _summary_pairs(scenario.store, scenario.realm_id)

    scenario.run()
    second = _summary_pairs(scenario.store, scenario.realm_id)

    assert first == second
    with scenario.store.connect() as conn:
        assert conn.execute("SELECT COUNT(*) AS n FROM TreatmentSummary").fetchone()["n"] == 2


def test_already_treated_collections_are_not_re_executed_on_rerun(scenario: Scenario) -> None:
    """A re-run must not invoke TreatmentProvider.execute() for already-recorded pairs."""
    scenario.run()
    assert scenario.treatment.calls == [(PURGE_SCRIPT, ["ACC-123456", "ACC-654321"])]

    scenario.treatment.calls.clear()
    scenario.run()

    assert scenario.treatment.calls == []


# ----------------------------------------------------------------------
# SUCCESS result payload validation
# ----------------------------------------------------------------------
#
# A treatment script reports success by returning ``{"status": "SUCCESS", ...}``
# dicts, and the pipeline keys each result on ``(TargetID, CollectionID)``.
# A result whose CollectionID is missing or unusable cannot be keyed, so it is
# dropped with a diagnostic instead of being persisted under a guess — recording
# the wrong collection would purge the wrong data.


def test_success_result_missing_collection_id_key_is_not_recorded(
    scenario: Scenario, caplog: pytest.LogCaptureFixture
) -> None:
    """A SUCCESS dict with no CollectionID key is dropped, not recorded under None."""
    scenario.treatment = RecordingTreatmentProvider(
        results=[{"TargetID": "ACC-123456", "status": "SUCCESS"}]
    )

    with caplog.at_level("WARNING"):
        scenario.run()

    # Nothing can be keyed, so no header or summary row is written at all.
    assert _summary_pairs(scenario.store, scenario.realm_id) == set()
    assert "missing or invalid TargetID or CollectionID" in caplog.text
    # The diagnostic names the offending payload so a provider bug is traceable.
    assert "ACC-123456" in caplog.text
    # The batch really ran and reported SUCCESS: nothing was recorded *because*
    # the payload was unkeyable, not because the script was skipped.
    assert scenario.treatment.calls == [(PURGE_SCRIPT, ["ACC-123456", "ACC-654321"])]


@pytest.mark.parametrize(
    "collection_id",
    [
        pytest.param(None, id="none"),
        pytest.param(0, id="zero"),
        pytest.param(-1, id="negative"),
        pytest.param("", id="empty-string"),
        pytest.param("abc", id="non-numeric-string"),
        pytest.param("0", id="zero-string"),
        pytest.param(True, id="bool"),
        pytest.param([1], id="list"),
    ],
)
def test_success_result_with_unusable_collection_id_is_not_recorded(
    scenario: Scenario,
    caplog: pytest.LogCaptureFixture,
    collection_id: Any,
) -> None:
    """Any CollectionID that cannot be coerced to a positive int is rejected."""
    scenario.treatment = RecordingTreatmentProvider(
        results=[
            {
                "TargetID": "ACC-123456",
                "CollectionID": collection_id,
                "status": "SUCCESS",
            }
        ]
    )

    with caplog.at_level("WARNING"):
        scenario.run()

    assert _summary_pairs(scenario.store, scenario.realm_id) == set()
    assert "missing or invalid TargetID or CollectionID" in caplog.text
    # Guard against a vacuous pass: the provider ran and returned SUCCESS, so the
    # empty ledger is caused by the unkeyable CollectionID alone.
    assert scenario.treatment.calls == [(PURGE_SCRIPT, ["ACC-123456", "ACC-654321"])]


def test_success_result_missing_target_id_is_not_recorded(
    scenario: Scenario, caplog: pytest.LogCaptureFixture
) -> None:
    """The same guard covers a SUCCESS dict with no usable TargetID."""
    scenario.treatment = RecordingTreatmentProvider(
        results=[{"CollectionID": scenario.order_collection, "status": "SUCCESS"}]
    )

    with caplog.at_level("WARNING"):
        scenario.run()

    assert _summary_pairs(scenario.store, scenario.realm_id) == set()
    assert "missing or invalid TargetID or CollectionID" in caplog.text


def test_well_formed_success_is_recorded_alongside_malformed_results(
    scenario: Scenario, caplog: pytest.LogCaptureFixture
) -> None:
    """One malformed result must not discard the valid keys in the same batch."""
    scenario.treatment = RecordingTreatmentProvider(
        results=[
            {
                "TargetID": "ACC-123456",
                "CollectionID": scenario.order_collection,
                "status": "SUCCESS",
            },
            # CollectionID key absent entirely.
            {"TargetID": "ACC-654321", "status": "SUCCESS"},
            # Present but unusable.
            {
                "TargetID": "ACC-654321",
                "CollectionID": "not-a-number",
                "status": "SUCCESS",
            },
        ]
    )

    with caplog.at_level("WARNING"):
        scenario.run()

    pairs = _summary_pairs(scenario.store, scenario.realm_id)
    # Exactly one pair is recorded; the malformed results are dropped.
    assert pairs == {("ACC-123456", ORDER_COLLECTION)}
    assert "missing or invalid TargetID or CollectionID" in caplog.text


def test_treat_group_returns_only_keys_of_well_formed_results(
    scenario: Scenario, caplog: pytest.LogCaptureFixture
) -> None:
    """``_treat_group`` persists only the keys it could actually resolve.

    Asserts the return-value contract directly: the malformed results contribute
    no ``(TargetID, CollectionID)`` key, so the store never sees one for them.
    """
    group = [
        {"TargetID": "ACC-123456", "CollectionID": scenario.order_collection},
        {"TargetID": "ACC-654321", "CollectionID": scenario.customer_collection},
    ]
    scenario.treatment = RecordingTreatmentProvider(
        results=[
            {
                "TargetID": "ACC-123456",
                "CollectionID": scenario.order_collection,
                "status": "SUCCESS",
            },
            {"TargetID": "ACC-654321", "status": "SUCCESS"},
        ]
    )
    pipeline = scenario._build_pipeline()

    with caplog.at_level("WARNING"):
        keys, script_failed = pipeline._treat_group(scenario.realm_id, PURGE_SCRIPT, group)

    assert keys == [("ACC-123456", scenario.order_collection)]
    assert script_failed is False
    assert "missing or invalid TargetID or CollectionID" in caplog.text


def test_treat_group_coerces_string_collection_id_in_success_result(
    scenario: Scenario,
) -> None:
    """A digit-string CollectionID is coerced to int so it still matches the group."""
    group = [{"TargetID": "ACC-123456", "CollectionID": scenario.order_collection}]
    scenario.treatment = RecordingTreatmentProvider(
        results=[
            {
                "TargetID": "ACC-123456",
                "CollectionID": str(scenario.order_collection),
                "status": "SUCCESS",
            }
        ]
    )
    pipeline = scenario._build_pipeline()

    keys, script_failed = pipeline._treat_group(scenario.realm_id, PURGE_SCRIPT, group)

    assert keys == [("ACC-123456", scenario.order_collection)]
    assert script_failed is False


def test_treat_group_returns_no_keys_for_a_failed_result(
    scenario: Scenario,
) -> None:
    """A non-SUCCESS status contributes no key, even with both IDs present."""
    group = [{"TargetID": "ACC-123456", "CollectionID": scenario.order_collection}]
    scenario.treatment = RecordingTreatmentProvider(
        results=[
            {
                "TargetID": "ACC-123456",
                "CollectionID": scenario.order_collection,
                "status": "FAILED",
                "error": "purge aborted",
            }
        ]
    )
    pipeline = scenario._build_pipeline()

    keys, script_failed = pipeline._treat_group(scenario.realm_id, PURGE_SCRIPT, group)

    assert keys == []
    assert script_failed is False


# ----------------------------------------------------------------------
# TreatmentScript validation
# ----------------------------------------------------------------------


def test_missing_treatment_script_key_is_rejected(
    scenario: Scenario, caplog: pytest.LogCaptureFixture
) -> None:
    """A candidate missing the TreatmentScript key entirely is a store contract violation."""
    # Simulate a store that forgot to project the TreatmentScript column by
    # removing the key from the enrichment output.
    original_get = scenario.store.get_candidates_for_treatment

    def broken_enrichment(realm_id: int, stage_run_id: str) -> list[dict[str, Any]]:
        candidates = original_get(realm_id, stage_run_id)
        return [{k: v for k, v in c.items() if k != "TreatmentScript"} for c in candidates]

    scenario.store.get_candidates_for_treatment = broken_enrichment

    with caplog.at_level("ERROR"):
        scenario.run()

    assert "Store enrichment contract violation" in caplog.text
    assert "missing the 'TreatmentScript' key entirely" in caplog.text
    # Nothing is recorded because all candidates were rejected.
    assert _summary_pairs(scenario.store, scenario.realm_id) == set()


def test_empty_string_treatment_script_is_rejected(
    scenario: Scenario, caplog: pytest.LogCaptureFixture
) -> None:
    """An empty string TreatmentScript is not a valid script name and is rejected."""
    original_get = scenario.store.get_candidates_for_treatment

    def empty_script_enrichment(realm_id: int, stage_run_id: str) -> list[dict[str, Any]]:
        candidates = original_get(realm_id, stage_run_id)
        return [{**c, "TreatmentScript": ""} for c in candidates]

    scenario.store.get_candidates_for_treatment = empty_script_enrichment

    with caplog.at_level("ERROR"):
        scenario.run()

    assert "empty or blank TreatmentScript" in caplog.text
    assert _summary_pairs(scenario.store, scenario.realm_id) == set()


def test_none_treatment_script_is_rejected_without_approval(
    scenario: Scenario, caplog: pytest.LogCaptureFixture
) -> None:
    """An explicit None TreatmentScript is rejected when no --approved-csv is provided."""
    with caplog.at_level("ERROR"):
        scenario.run()

    # The customer_profile collection has TreatmentScript=None, so its candidates
    # are rejected.  The error message should mention custodian approval.
    assert "TreatmentScript=None (no script configured)" in caplog.text
    assert "--approved-csv" in caplog.text
    # Only the scripted sales_order candidates are recorded; the unscripted
    # customer_profile candidates are rejected.  Exact set equality guards against
    # a vacuous pass on an empty result set.
    pairs = _summary_pairs(scenario.store, scenario.realm_id)
    assert pairs == {
        ("ACC-123456", ORDER_COLLECTION),
        ("ACC-654321", ORDER_COLLECTION),
    }


def test_missing_sentinel_is_falsy_but_not_none() -> None:
    """MISSING_TREATMENT_SCRIPT is falsy but distinct from None and empty string."""
    assert not MISSING_TREATMENT_SCRIPT
    assert MISSING_TREATMENT_SCRIPT is not None
    assert MISSING_TREATMENT_SCRIPT != ""
    assert repr(MISSING_TREATMENT_SCRIPT) == "<MISSING_TREATMENT_SCRIPT>"
    # Singleton: constructing again returns the same object.
    from azrael.core.models import _MissingSentinel
    assert _MissingSentinel() is MISSING_TREATMENT_SCRIPT


# ----------------------------------------------------------------------
# Custodian-approved unscripted (external vendor purge) path
# ----------------------------------------------------------------------


def test_unscripted_candidates_recorded_with_custodian_approval(
    scenario: Scenario, caplog: pytest.LogCaptureFixture
) -> None:
    """Unscripted candidates are recorded when the custodian approves via --approved-csv."""
    # Stage candidates first (run does stage + treat, but we need to stage only).
    scenario.store.clear_stage()
    pipeline = scenario._build_pipeline()
    stage_res = pipeline.stage(realm_id=scenario.realm_id)

    # Build approved_pairs that include both scripted and unscripted candidates.
    # The unscripted collection is customer_collection (TreatmentScript=None).
    approved_pairs: set[tuple[str, int]] = {
        ("ACC-123456", scenario.order_collection),
        ("ACC-123456", scenario.customer_collection),
        ("ACC-654321", scenario.order_collection),
        ("ACC-654321", scenario.customer_collection),
    }

    with caplog.at_level("INFO"):
        _recorded, _skipped, _not_treated, _failed, _failed_scripts = scenario.treat(
            approved_pairs=approved_pairs, stage_run_id=stage_res.stage_run_id
        )

    # Both scripted and unscripted candidates should be recorded.
    pairs = _summary_pairs(scenario.store, scenario.realm_id)
    assert ("ACC-123456", ORDER_COLLECTION) in pairs
    assert ("ACC-123456", CUSTOMER_COLLECTION) in pairs
    assert ("ACC-654321", ORDER_COLLECTION) in pairs
    assert ("ACC-654321", CUSTOMER_COLLECTION) in pairs

    # The INFO log should mention the external vendor purge approval.
    assert "external vendor purge" in caplog.text
    assert "approved by the custodian" in caplog.text

    # The treatment provider should only have been called for scripted candidates.
    assert scenario.treatment.calls == [(PURGE_SCRIPT, ["ACC-123456", "ACC-654321"])]


def test_unscripted_candidates_not_recorded_without_approval(
    scenario: Scenario,
) -> None:
    """Unscripted candidates are NOT recorded when no approved_pairs are provided."""
    scenario.store.clear_stage()
    pipeline = scenario._build_pipeline()
    stage_res = pipeline.stage(realm_id=scenario.realm_id)

    # Call treat without approved_pairs (simulates automated run).
    _recorded, _skipped, _not_treated, _failed, _failed_scripts = scenario.treat(
        approved_pairs=None, stage_run_id=stage_res.stage_run_id
    )

    pairs = _summary_pairs(scenario.store, scenario.realm_id)
    # Only scripted (sales_order) candidates are recorded.
    assert ("ACC-123456", ORDER_COLLECTION) in pairs
    assert ("ACC-654321", ORDER_COLLECTION) in pairs
    # Unscripted (customer_profile) candidates are NOT recorded.
    assert ("ACC-123456", CUSTOMER_COLLECTION) not in pairs
    assert ("ACC-654321", CUSTOMER_COLLECTION) not in pairs


def test_partial_approval_records_only_approved_unscripted(
    scenario: Scenario,
) -> None:
    """When only some unscripted candidates are approved, only those are recorded."""
    scenario.store.clear_stage()
    pipeline = scenario._build_pipeline()
    stage_res = pipeline.stage(realm_id=scenario.realm_id)

    # Approve only ACC-123456's unscripted candidate, not ACC-654321's.
    approved_pairs: set[tuple[str, int]] = {
        ("ACC-123456", scenario.customer_collection),
    }

    scenario.treat(approved_pairs=approved_pairs, stage_run_id=stage_res.stage_run_id)

    pairs = _summary_pairs(scenario.store, scenario.realm_id)
    # Only the approved unscripted candidate is recorded.
    assert ("ACC-123456", CUSTOMER_COLLECTION) in pairs
    # ACC-654321's unscripted candidate is not approved, so not recorded.
    assert ("ACC-654321", CUSTOMER_COLLECTION) not in pairs
    # Scripted candidates are not in approved_pairs, so not processed.
    assert ("ACC-123456", ORDER_COLLECTION) not in pairs


# ----------------------------------------------------------------------
# Cross-realm staging isolation
# ----------------------------------------------------------------------


def test_clear_stage_realm_scoped_preserves_other_realm_candidates(
    scenario: Scenario,
) -> None:
    """clear_stage(realm_id) only removes staging rows for that realm."""
    # Stage candidates for both realms.
    scenario.store.stage_candidates(
        [
            scenario.candidate("ACC-123456", scenario.order_collection),
            scenario.candidate("ACC-654321", scenario.customer_collection),
        ],
        realm_id=scenario.realm_id,
        stage_run_id="sales-run",
    )
    scenario.store.stage_candidates(
        [
            _candidate_row(
                BILLING_TARGET_ID,
                scenario.billing_repository_id,
                scenario.billing_collection,
                scenario.jurisdiction_id,
            )
        ],
        realm_id=scenario.billing_realm_id,
        stage_run_id="billing-run",
    )

    # Clear only the SALES realm's staging data.
    scenario.store.clear_stage(scenario.realm_id)

    # SALES realm candidates should be gone.
    sales_ids = scenario.store.get_staged_target_ids(scenario.realm_id, "sales-run")
    assert sales_ids == []

    # BILLING realm candidates should still be intact.
    billing_ids = scenario.store.get_staged_target_ids(
        scenario.billing_realm_id, "billing-run"
    )
    assert billing_ids == [BILLING_TARGET_ID]


def test_clear_stage_global_still_wipes_all_realms(
    scenario: Scenario,
) -> None:
    """clear_stage() with no realm_id still truncates everything (legacy behaviour)."""
    scenario.store.stage_candidates(
        [scenario.candidate("ACC-123456", scenario.order_collection)],
        realm_id=scenario.realm_id,
        stage_run_id="sales-run",
    )
    scenario.store.stage_candidates(
        [
            _candidate_row(
                BILLING_TARGET_ID,
                scenario.billing_repository_id,
                scenario.billing_collection,
                scenario.jurisdiction_id,
            )
        ],
        realm_id=scenario.billing_realm_id,
        stage_run_id="billing-run",
    )

    scenario.store.clear_stage()

    assert scenario.store.get_staged_target_ids(scenario.realm_id, "sales-run") == []
    assert scenario.store.get_staged_target_ids(scenario.billing_realm_id, "billing-run") == []


def test_stage_one_realm_does_not_destroy_other_realm_staging(
    scenario: Scenario,
) -> None:
    """pipeline.stage(realm_id=SALES) must not wipe BILLING realm's staged candidates."""
    # Pre-stage BILLING realm candidates directly.
    scenario.store.stage_candidates(
        [
            _candidate_row(
                BILLING_TARGET_ID,
                scenario.billing_repository_id,
                scenario.billing_collection,
                scenario.jurisdiction_id,
            )
        ],
        realm_id=scenario.billing_realm_id,
        stage_run_id="billing-pre-run",
    )

    # Run the pipeline for the SALES realm only.
    stage_res = scenario.stage(realm_id=scenario.realm_id)

    # BILLING realm's pre-staged candidates must survive.
    billing_ids = scenario.store.get_staged_target_ids(
        scenario.billing_realm_id, "billing-pre-run"
    )
    assert billing_ids == [BILLING_TARGET_ID]

    # SALES realm should have its own freshly staged candidates.
    sales_ids = scenario.store.get_staged_target_ids(
        scenario.realm_id, stage_res.stage_run_id
    )
    assert len(sales_ids) > 0


# ----------------------------------------------------------------------
# Approved_pairs CollectionID normalisation and empty-set semantics
# ----------------------------------------------------------------------


class TestNormalizeCollectionId:
    """Unit tests for normalize_collection_id."""

    def test_int_passthrough(self) -> None:
        assert normalize_collection_id(5) == 5

    def test_string_digit_coercion(self) -> None:
        assert normalize_collection_id("5") == 5
        assert normalize_collection_id(" 42 ") == 42

    def test_zero_rejected(self) -> None:
        assert normalize_collection_id(0) is None
        assert normalize_collection_id("0") is None

    def test_negative_rejected(self) -> None:
        assert normalize_collection_id(-1) is None
        assert normalize_collection_id("-3") is None

    def test_none_rejected(self) -> None:
        assert normalize_collection_id(None) is None

    def test_bool_rejected(self) -> None:
        assert normalize_collection_id(True) is None
        assert normalize_collection_id(False) is None

    def test_non_digit_string_rejected(self) -> None:
        assert normalize_collection_id("abc") is None
        assert normalize_collection_id("") is None

    def test_unicode_digit_string_rejected(self) -> None:
        """str.isdigit() accepts Unicode digits that int() cannot parse."""
        # Superscript two and circled five pass str.isdigit() but raise
        # ValueError from int(); they must be rejected, not crash the caller.
        assert normalize_collection_id("²") is None
        assert normalize_collection_id("⑤") is None

    def test_numpy_int_like_coercion(self) -> None:
        """Objects with __index__ (e.g. numpy.int64) are coerced."""

        class NumpyLikeInt:
            def __init__(self, val: int) -> None:
                self._val = val

            def __index__(self) -> int:
                return self._val

        assert normalize_collection_id(NumpyLikeInt(7)) == 7
        assert normalize_collection_id(NumpyLikeInt(0)) is None


class TestNormalizeApprovedPairs:
    """Unit tests for _normalize_approved_pairs."""

    def test_both_components_normalised(self) -> None:
        pairs: set[tuple[str, Any]] = {
            (" ACC-123456 ", "5"),
            ("ACC-654321", 7),
        }
        result = _normalize_approved_pairs(pairs)
        assert result == {("ACC-123456", 5), ("ACC-654321", 7)}

    def test_invalid_collection_id_dropped_with_warning(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        pairs: set[tuple[str, Any]] = {
            ("ACC-123456", "not_a_number"),
            ("ACC-654321", 7),
        }
        with caplog.at_level("WARNING"):
            result = _normalize_approved_pairs(pairs)
        assert result == {("ACC-654321", 7)}
        assert "could not be coerced" in caplog.text

    def test_empty_set_returns_empty_set(self) -> None:
        assert _normalize_approved_pairs(set()) == set()


def test_approved_pairs_with_string_collection_id_matches_int(
    scenario: Scenario,
) -> None:
    """A string CollectionID in approved_pairs matches the int from the store."""
    scenario.store.clear_stage()
    pipeline = scenario._build_pipeline()
    stage_res = pipeline.stage(realm_id=scenario.realm_id)

    # Use string CollectionIDs — these should be coerced to int and match.
    approved_pairs: set[tuple[str, Any]] = {
        ("ACC-123456", str(scenario.order_collection)),
        ("ACC-654321", str(scenario.order_collection)),
    }

    _recorded, _skipped, _not_treated, _failed, _failed_scripts = scenario.treat(
        approved_pairs=approved_pairs, stage_run_id=stage_res.stage_run_id
    )

    pairs = _summary_pairs(scenario.store, scenario.realm_id)
    assert ("ACC-123456", ORDER_COLLECTION) in pairs
    assert ("ACC-654321", ORDER_COLLECTION) in pairs


def test_approved_pairs_with_padded_target_id_matches(
    scenario: Scenario,
) -> None:
    """Whitespace-padded TargetIDs in approved_pairs are stripped before matching."""
    scenario.store.clear_stage()
    pipeline = scenario._build_pipeline()
    stage_res = pipeline.stage(realm_id=scenario.realm_id)

    approved_pairs: set[tuple[str, Any]] = {
        (" ACC-123456 ", scenario.order_collection),
        ("ACC-654321 ", scenario.order_collection),
    }

    _recorded, _skipped, _not_treated, _failed, _failed_scripts = scenario.treat(
        approved_pairs=approved_pairs, stage_run_id=stage_res.stage_run_id
    )

    pairs = _summary_pairs(scenario.store, scenario.realm_id)
    assert ("ACC-123456", ORDER_COLLECTION) in pairs
    assert ("ACC-654321", ORDER_COLLECTION) in pairs


def test_empty_approved_pairs_treats_nothing(
    scenario: Scenario,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """approved_pairs=set() is a valid 'approve nothing' signal, not a no-op."""
    scenario.store.clear_stage()
    pipeline = scenario._build_pipeline()
    stage_res = pipeline.stage(realm_id=scenario.realm_id)

    with caplog.at_level("WARNING"):
        recorded, skipped, _not_treated, _failed, _failed_scripts = scenario.treat(
            approved_pairs=set(), stage_run_id=stage_res.stage_run_id
        )

    assert recorded == []
    assert skipped == []
    assert _summary_pairs(scenario.store, scenario.realm_id) == set()
    assert "no valid" in caplog.text


def test_approved_pairs_with_invalid_collection_id_logs_warning(
    scenario: Scenario,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Pairs with non-integer CollectionIDs are dropped with a diagnostic."""
    scenario.store.clear_stage()
    pipeline = scenario._build_pipeline()
    stage_res = pipeline.stage(realm_id=scenario.realm_id)

    approved_pairs: set[tuple[str, Any]] = {
        ("ACC-123456", "not_a_number"),
    }

    with caplog.at_level("WARNING"):
        recorded, _skipped, _not_treated, _failed, _failed_scripts = scenario.treat(
            approved_pairs=approved_pairs, stage_run_id=stage_res.stage_run_id
        )

    assert recorded == []
    assert "could not be coerced" in caplog.text


def test_approved_pairs_none_treats_all_scripted(
    scenario: Scenario,
) -> None:
    """approved_pairs=None (default) treats all scripted candidates."""
    scenario.store.clear_stage()
    pipeline = scenario._build_pipeline()
    stage_res = pipeline.stage(realm_id=scenario.realm_id)

    _recorded, _skipped, _not_treated, _failed, _failed_scripts = scenario.treat(
        approved_pairs=None, stage_run_id=stage_res.stage_run_id
    )

    pairs = _summary_pairs(scenario.store, scenario.realm_id)
    # Scripted (sales_order) candidates are recorded; unscripted are rejected.
    assert ("ACC-123456", ORDER_COLLECTION) in pairs
    assert ("ACC-654321", ORDER_COLLECTION) in pairs


# ----------------------------------------------------------------------
# Durable header capture
# ----------------------------------------------------------------------


def test_header_capture_survives_a_failed_ledger_write(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BR-12: a ledger write failure after purge must not lose the header capture."""
    scenario.store.stage_candidates(
        [scenario.candidate("ACC-123456", scenario.order_collection)],
        realm_id=scenario.realm_id,
        stage_run_id="test-run",
    )

    def fail_record(*args: Any, **kwargs: Any) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(scenario.store, "record_treatment_batch", fail_record)

    recorded, _skipped, _not_treated, failed, _failed_scripts = scenario.treat(
        approved_pairs={("ACC-123456", scenario.order_collection)},
        stage_run_id="test-run",
    )

    assert recorded == []
    assert failed == ["ACC-123456"]

    with scenario.store.connect() as conn:
        rows = conn.execute(
            "SELECT TargetID, UDF_01 FROM HeaderStage "
            "WHERE RealmID = ? AND StageRunID = ?",
            (scenario.realm_id, "test-run"),
        ).fetchall()

    assert [(row["TargetID"], row["UDF_01"]) for row in rows] == [
        ("ACC-123456", "audit")
    ]


def test_save_header_rows_replaces_and_clear_stage_truncates(
    scenario: Scenario,
) -> None:
    """Re-saving a key replaces the capture; clear_stage truncates it per realm."""
    scenario.store.save_header_rows(
        scenario.realm_id,
        "run-1",
        [
            {"TargetID": " ACC-123456 ", "UDF_01": "first"},
            {"TargetID": "ACC-654321", "UDF_01": "second"},
        ],
    )
    scenario.store.save_header_rows(
        scenario.realm_id,
        "run-1",
        [{"TargetID": "ACC-123456", "UDF_01": "replaced"}],
    )

    with scenario.store.connect() as conn:
        rows = conn.execute(
            "SELECT TargetID, UDF_01 FROM HeaderStage "
            "WHERE RealmID = ? AND StageRunID = 'run-1' ORDER BY TargetID",
            (scenario.realm_id,),
        ).fetchall()

    assert [(row["TargetID"], row["UDF_01"]) for row in rows] == [
        ("ACC-123456", "replaced"),
        ("ACC-654321", "second"),
    ]

    scenario.store.clear_stage(scenario.realm_id)

    with scenario.store.connect() as conn:
        count = conn.execute(
            "SELECT COUNT(*) AS n FROM HeaderStage WHERE RealmID = ?",
            (scenario.realm_id,),
        ).fetchone()["n"]
    assert count == 0
