"""Ordering safety for the header provider."""

from dataclasses import dataclass, field
from typing import ClassVar

import pytest
from azrael.core.models import TreatmentRecordingResult, normalize_target_id
from azrael.core.pipeline import AzraelPipeline
from azrael.core.providers import ProviderRegistry

CALL_LOG: list[str] = []


@dataclass
class StubStore:
    """Minimal AzraelStore stand-in: ingestion is inert, treatment is observable."""

    header_script: str | None = "find_sales_header"
    staged_ids: list[str] = field(default_factory=lambda: ["ACC-123456", "EXT-76661"])
    candidates: list[dict] = field(default_factory=list)

    recorded_header_ids: list[str] | None = None
    treated_keys: list[tuple[str, int]] | None = None
    recorded_stage_run_ids: list[str] = field(default_factory=list)
    saved_header_rows: list[dict] = field(default_factory=list)

    def clear_stage(self, realm_id: int | None = None) -> None:
        pass

    def get_event_contexts(self):
        return []

    def save_events(self, events) -> None:
        pass

    def get_target_events(self):
        return []

    def get_target_aka(self):
        return []

    def get_excluded_target_ids(self):
        return set()

    def get_candidate_contexts(self, realm_id):
        return []

    def stage_candidates(self, rows, realm_id, stage_run_id) -> None:
        pass

    def get_staged_target_ids(self, realm_id, stage_run_id) -> list[str]:
        return list(self.staged_ids)

    def get_realm_header_script(self, realm_id) -> str | None:
        return self.header_script

    def get_candidates_for_treatment(self, realm_id, stage_run_id) -> list[dict]:
        return list(self.candidates)

    def save_header_rows(self, realm_id, stage_run_id, header_rows) -> None:
        CALL_LOG.append("header_save")
        self.saved_header_rows.extend(header_rows)

    def record_treatment_batch(self, realm_id, header_udfs, treated_keys, stage_run_id):
        self.recorded_header_ids = [
            normalize_target_id(row["TargetID"]) for row in header_udfs
        ]
        self.treated_keys = list(treated_keys)
        self.recorded_stage_run_ids.append(stage_run_id)
        return TreatmentRecordingResult(
            recorded_target_ids=sorted({tid for tid, _ in treated_keys}),
            skipped_target_ids=[],
        )


class RecordingHeaderProvider:
    rows: ClassVar[list[dict]] = []

    def fetch(self, script_name: str, treated_targets: list[str]) -> list[dict]:
        CALL_LOG.append("header")
        return list(RecordingHeaderProvider.rows)


class RecordingTreatmentProvider:
    results: ClassVar[list[dict] | None] = None
    last_group: ClassVar[list[str] | None] = None

    def execute(self, script_name: str, candidates: list[dict]) -> list[dict]:
        CALL_LOG.append("treatment")
        RecordingTreatmentProvider.last_group = [
            normalize_target_id(c["TargetID"]) for c in candidates
        ]
        if RecordingTreatmentProvider.results is not None:
            return list(RecordingTreatmentProvider.results)
        return [
            {
                "TargetID": c["TargetID"],
                "CollectionID": c["CollectionID"],
                "status": "SUCCESS",
            }
            for c in candidates
        ]


@pytest.fixture(autouse=True)
def reset_recorders():
    CALL_LOG.clear()
    RecordingHeaderProvider.rows = []
    RecordingTreatmentProvider.results = None
    RecordingTreatmentProvider.last_group = None
    yield
    CALL_LOG.clear()


def build_pipeline(store, header_reg, treatment_reg) -> AzraelPipeline:
    return AzraelPipeline(
        store=store,
        rules=[],
        header_reg=header_reg,
        treatment_reg=treatment_reg,
    )


def header_registry() -> ProviderRegistry:
    reg: ProviderRegistry = ProviderRegistry("header")
    reg.register_class("find_sales_header", RecordingHeaderProvider)
    return reg


def treatment_registry() -> ProviderRegistry:
    reg: ProviderRegistry = ProviderRegistry("treatment")
    reg.register_class("purge_crmau_sales_order", RecordingTreatmentProvider)
    return reg


def order_candidate(target_id: str) -> dict:
    return {
        "TargetID": target_id,
        "CollectionID": 10,
        "TreatmentScript": "purge_crmau_sales_order",
    }


def test_missing_realm_header_script_raises_before_treatment():
    """A missing RealmHeaderScript must raise RuntimeError rather than purge data."""
    store = StubStore(header_script=None, candidates=[order_candidate("ACC-123456")])

    with pytest.raises(RuntimeError, match="No RealmHeaderScript configured"):
        build_pipeline(store, header_registry(), treatment_registry()).run(realm_id=1)

    assert "treatment" not in CALL_LOG


def test_unloadable_header_script_aborts_before_treatment_runs():
    """An unloadable header script must fail the run before anything is treated."""
    store = StubStore(
        header_script="no_such_header_provider",
        candidates=[order_candidate("ACC-123456")],
    )

    with pytest.raises(ValueError) as exc_info:
        build_pipeline(store, header_registry(), treatment_registry()).run(realm_id=1)

    assert "no_such_header_provider" in str(exc_info.value)
    assert "treatment" not in CALL_LOG


def test_header_data_is_fetched_before_treatment():
    """Header UDF data is resolved up front, ahead of any treatment call."""
    RecordingHeaderProvider.rows = [
        {"TargetID": "ACC-123456", "UDF_01": "[{}]"},
        {"TargetID": "EXT-76661", "UDF_01": "[{}]"},
    ]
    store = StubStore(
        candidates=[order_candidate("ACC-123456"), order_candidate("EXT-76661")]
    )

    build_pipeline(store, header_registry(), treatment_registry()).run(realm_id=1)

    assert CALL_LOG == ["header", "header_save", "treatment"]
    assert store.recorded_header_ids == ["ACC-123456", "EXT-76661"]


def test_header_capture_is_persisted_before_treatment_runs():
    """The durable header capture must exist before any treatment script purges data."""
    RecordingHeaderProvider.rows = [{"TargetID": "ACC-123456", "UDF_01": "[{}]"}]
    store = StubStore(candidates=[order_candidate("ACC-123456")])

    build_pipeline(store, header_registry(), treatment_registry()).run(realm_id=1)

    assert CALL_LOG == ["header", "header_save", "treatment"]
    assert [row["TargetID"] for row in store.saved_header_rows] == ["ACC-123456"]


def test_header_capture_failure_aborts_before_treatment_runs():
    """A failed durable capture must abort treatment before anything is purged."""

    class UnwritableStubStore(StubStore):
        def save_header_rows(self, realm_id, stage_run_id, header_rows) -> None:
            raise OSError("disk full")

    RecordingHeaderProvider.rows = [{"TargetID": "ACC-123456", "UDF_01": "[{}]"}]
    store = UnwritableStubStore(candidates=[order_candidate("ACC-123456")])

    with pytest.raises(OSError, match="disk full"):
        build_pipeline(store, header_registry(), treatment_registry()).run(realm_id=1)

    assert "treatment" not in CALL_LOG


def test_missing_header_rows_skips_treatment_for_unmatched_targets():
    """Targets with no header UDF record must not reach the treatment provider."""
    RecordingHeaderProvider.rows = [{"TargetID": "EXT-76661", "UDF_01": "[{}]"}]
    store = StubStore(
        candidates=[order_candidate("ACC-123456"), order_candidate("EXT-76661")]
    )

    build_pipeline(store, header_registry(), treatment_registry()).run(realm_id=1)

    assert RecordingTreatmentProvider.last_group == ["EXT-76661"]
    assert store.treated_keys == [("EXT-76661", 10)]


def test_header_target_ids_with_whitespace_are_normalized():
    """Whitespace-padded TargetIDs from header providers still match staged targets."""
    RecordingHeaderProvider.rows = [{"TargetID": " EXT-76661 ", "UDF_01": "[{}]"}]
    store = StubStore(
        candidates=[order_candidate("ACC-123456"), order_candidate("EXT-76661")]
    )

    build_pipeline(store, header_registry(), treatment_registry()).run(realm_id=1)

    assert RecordingTreatmentProvider.last_group == ["EXT-76661"]


def test_failed_treatment_is_not_recorded():
    """A FAILED treatment result yields no treated key for its candidate."""
    RecordingHeaderProvider.rows = [
        {"TargetID": "ACC-123456", "UDF_01": "[{}]"},
        {"TargetID": "ACC-654321", "UDF_01": "[{}]"},
    ]
    RecordingTreatmentProvider.results = [
        {"TargetID": "ACC-123456", "CollectionID": 10, "status": "SUCCESS"},
        {
            "TargetID": "ACC-654321",
            "CollectionID": 10,
            "status": "FAILED",
            "error": "Database lock timeout",
        },
    ]
    store = StubStore(
        candidates=[order_candidate("ACC-123456"), order_candidate("ACC-654321")]
    )

    build_pipeline(store, header_registry(), treatment_registry()).run(realm_id=1)

    assert store.treated_keys == [("ACC-123456", 10)]


def test_record_treatment_batch_receives_the_stage_run_id():
    """The run ID is forwarded so recording scopes to this evaluation's staged rows."""
    RecordingHeaderProvider.rows = [{"TargetID": "ACC-123456", "UDF_01": "[{}]"}]
    store = StubStore(candidates=[order_candidate("ACC-123456")])

    result = build_pipeline(store, header_registry(), treatment_registry()).run(realm_id=1)

    assert store.recorded_stage_run_ids == [result.stage_run_id]
    assert result.stage_run_id


def test_run_treatments_requires_a_stage_run_id():
    """Recording without a run ID would write ledger rows unbacked by staged candidates."""
    store = StubStore(candidates=[order_candidate("ACC-123456")])
    pipeline = build_pipeline(store, header_registry(), treatment_registry())

    with pytest.raises(ValueError, match="stage_run_id is required for _run_treatments"):
        pipeline._run_treatments(
            realm_id=1,
            header_rows=[{"TargetID": "ACC-123456", "UDF_01": "[{}]"}],
            allowed_target_ids={"ACC-123456"},
        )
