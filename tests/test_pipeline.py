"""End-to-end runs of the pipeline over a temporary SQLite database.

The legacy module patched ``control.CUSTODIAN_FOR_REVIEW_PATH`` and the module
level ``SEED_*_CSV_PATH`` globals. Reporting now belongs to the caller, so these
tests run :class:`AzraelPipeline` against a store and read back through the
store's export API plus :mod:`azrael.cli.csv_exporter` for the CSV files.
"""

from __future__ import annotations

import csv
import logging
from collections.abc import Callable, Iterator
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
from azrael.core.pipeline import AzraelPipeline, get_header_rows
from azrael.core.providers import (
    ProviderRegistry,
    candidate_registry,
    event_registry,
    format_header_rows,
    header_registry,
    treatment_registry,
)
from azrael.sqlite.store import SqliteAzraelStore
from conftest import synced_store
from fixtures.synthetic_paths import (
    SYNTHETIC_AKA_CSV,
    SYNTHETIC_APP_CONFIG_CSV,
    SYNTHETIC_EXCLUDES_CSV,
    SYNTHETIC_UDF_CSV,
)
from fixtures.synthetic_providers import (
    FIND_CANDIDATE_SYNTH_ACTIVITY,
    FIND_CANDIDATE_SYNTH_REFERENCE,
    FIND_LAST_EVENT_SYNTH,
    FIND_SYNTH_HEADER,
    PURGE_SYNTH_ACTIVITY,
    PURGE_SYNTH_REFERENCE,
    SyntheticCandidateProvider,
    SyntheticEventProvider,
    SyntheticFailingTreatmentProvider,
    SyntheticHeaderProvider,
    SyntheticTreatmentProvider,
)
from fixtures.synthetic_rules import SAMPLE_RULES

TREATMENT_CSV_HEADER = (
    "TargetID,Name,Reason,DataCustodianID,DataCustodianName,CreatedDate\n"
)


@pytest.fixture(autouse=True)
def installed_providers() -> Iterator[None]:
    """Install the synthetic provider stubs into the module registries.

    Every registry is cleared before and after the test, so a run is
    reproducible regardless of what an earlier test registered.
    """
    for registry in (
        event_registry,
        candidate_registry,
        header_registry,
        treatment_registry,
    ):
        registry.clear()

    event_registry.register_class(FIND_LAST_EVENT_SYNTH, SyntheticEventProvider)
    candidate_registry.register_class(
        FIND_CANDIDATE_SYNTH_ACTIVITY, SyntheticCandidateProvider
    )
    candidate_registry.register_class(
        FIND_CANDIDATE_SYNTH_REFERENCE, SyntheticCandidateProvider
    )
    header_registry.register_class(FIND_SYNTH_HEADER, SyntheticHeaderProvider)
    treatment_registry.register_class(
        PURGE_SYNTH_ACTIVITY, SyntheticTreatmentProvider
    )

    yield

    for registry in (
        event_registry,
        candidate_registry,
        header_registry,
        treatment_registry,
    ):
        registry.clear()


def synthetic_store(
    tmp_path: Path, name: str = "synthetic.sqlite3", **kwargs: Any
) -> SqliteAzraelStore:
    """A store seeded from the synthetic config CSVs.

    ``synced_store`` defaults to the reference (SALES/BILLING-domain) config
    files, so every CSV argument is overridden here before delegating.  The UDF
    override is mandatory: the synthetic realm is ``SYNTH`` and the reference
    UDF rows would raise ``ValueError`` against it.
    """
    kwargs.setdefault("app_config_csv", SYNTHETIC_APP_CONFIG_CSV)
    kwargs.setdefault("udf_csv", SYNTHETIC_UDF_CSV)
    kwargs.setdefault("excludes_csv", SYNTHETIC_EXCLUDES_CSV)
    kwargs.setdefault("aka_csv", SYNTHETIC_AKA_CSV)
    return synced_store(tmp_path, name=name, **kwargs)


def run(
    store: SqliteAzraelStore,
    treatment_reg: ProviderRegistry[object] | None = None,
) -> list[str]:
    """Run one full pipeline cycle and report the eligible targets.

    ``treatment_reg=None`` means "use the registries installed by the
    ``installed_providers`` fixture", so the argument is forwarded only when a
    test supplies one; passing ``None`` through would replace the default with
    a literal ``None``.
    """
    pipeline = (
        AzraelPipeline(store, SAMPLE_RULES)
        if treatment_reg is None
        else AzraelPipeline(store, SAMPLE_RULES, treatment_reg=treatment_reg)
    )
    return pipeline.run(realm_id=1).eligible_targets


def _review_collections(store: SqliteAzraelStore) -> set[tuple[str, str, str]]:
    """The (TargetID, RepositoryName, CollectionName) pairs in the review backlog.

    RepositoryName is included alongside CollectionName because collection
    names are not unique across repositories, so the pair alone could mask a
    candidate staged into the wrong repository.
    """
    return {
        (row["TargetID"], row["RepositoryName"], row["CollectionName"])
        for row in store.export_for_custodian_review(1)
    }


def write_csv_body(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    return path


def read_rows(path: Path) -> list[dict[str, str]]:
    with path.open(encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


def _rewrite_app_config(
    tmp_path: Path,
    filename: str,
    update_row: Callable[[dict[str, str]], dict[str, str]],
) -> Path:
    """Write a copy of the synthetic config with ``update_row`` applied per row.

    The synthetic config deliberately ships a single ``TreatmentScript``
    (``purge_synth_activity`` on ``activity_records``), so scenarios that need
    more than one treatment script patch a copy instead of the base file.
    """
    target = tmp_path / filename

    with SYNTHETIC_APP_CONFIG_CSV.open(encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        fieldnames = reader.fieldnames
        rows = [update_row(dict(row)) for row in reader]

    with target.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)

    return target


def all_scripted_config(tmp_path: Path) -> Path:
    """A copy of the synthetic config where every candidate script also treats.

    Only ``activity_records`` ships with a ``TreatmentScript``; the other
    collection is unscripted and its candidates are rejected by the pipeline.
    A run in which *everything* therefore fails needs every staged candidate
    routed through a script.
    """

    def scripted(row: dict[str, str]) -> dict[str, str]:
        if row["TreatmentCandidateScript"]:
            row["TreatmentScript"] = PURGE_SYNTH_ACTIVITY
        return row

    return _rewrite_app_config(
        tmp_path, "all_scripted_config.csv", scripted
    )


def two_scripted_collections_config(tmp_path: Path) -> Path:
    """A copy of the config with two independently scripted collections.

    ``activity_records`` keeps its ``purge_synth_activity`` treatment script,
    and ``reference_records`` gains :data:`PURGE_SYNTH_REFERENCE`. Registering
    a different provider for each script name yields a real mixed-outcome run:
    the two collections resolve to different ``TreatmentScript`` values, so
    the pipeline splits them into separate batches with independent results.
    """

    def scripted(row: dict[str, str]) -> dict[str, str]:
        if (
            row["CollectionName"] == "reference_records"
            and row["TreatmentCandidateScript"]
        ):
            row["TreatmentScript"] = PURGE_SYNTH_REFERENCE
        return row

    return _rewrite_app_config(
        tmp_path, "two_scripted_collections_config.csv", scripted
    )


def reversed_app_config(tmp_path: Path) -> Path:
    """A copy of the synthetic config with its data rows in reverse order.

    Surrogate IDs (Repository/Collection/EventType/Jurisdiction) are assigned
    by AUTOINCREMENT in CSV row order, so reversing the rows reassigns every
    ID while preserving each row's field values. The synthetic provider stubs
    deliberately leave those IDs ``None`` and let the pipeline backfill them
    from the resolved context, so the run's outcomes must not depend on the
    row order.
    """
    target = tmp_path / "reversed_config.csv"

    with SYNTHETIC_APP_CONFIG_CSV.open(encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        fieldnames = reader.fieldnames
        rows = list(reader)

    rows.reverse()

    with target.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)

    return target


def write_reports(store: SqliteAzraelStore, tmp_path: Path) -> dict[str, Path]:
    """Write the three CSV reports through the CLI exporter layer."""
    review_path = tmp_path / "for_custodian_review.csv"
    header_path = tmp_path / "treatment_header.csv"
    summary_path = tmp_path / "treatment_summary.csv"

    write_for_custodian_review(
        store.export_for_custodian_review(1), review_path
    )
    write_treatment_header(store.export_treated_header_records(1), header_path)
    write_treatment_summary(store.export_treated_data_summary(1), summary_path)

    return {
        "review": review_path,
        "header": header_path,
        "summary": summary_path,
    }


# ----------------------------------------------------------------------
# Full cycle
# ----------------------------------------------------------------------


def test_full_pipeline_end_to_end(tmp_path: Path) -> None:
    """A complete run reports eligible targets and populates all three CSVs.

    Only collections with a configured ``TreatmentScript`` are recorded as
    treated; unscripted candidates remain in the review backlog.
    """
    store = synthetic_store(tmp_path)

    eligible_targets = run(store)

    # T-100001/T-100002/T-100003 carry 2010 events (over the retention window
    # against the 2026-01-01 query date); T-200001 has a 2025 event and is
    # ineligible.
    assert set(eligible_targets) == {"T-100001", "T-100002", "T-100003"}

    paths = write_reports(store, tmp_path)
    for path in paths.values():
        assert path.exists()

    header_rows = read_rows(paths["header"])
    # T-100003 has no header UDF row, so it is never treated; the recorded
    # activity_records purges for the other two targets drive the header
    # export.
    assert {row["TargetID"] for row in header_rows} == {"T-100001", "T-100002"}

    summary_rows = read_rows(paths["summary"])
    assert summary_rows
    assert list(summary_rows[0]) == list(TREATMENT_SUMMARY_FIELDNAMES)
    assert {row["TargetID"] for row in summary_rows} <= {"T-100001", "T-100002"}

    # The unscripted reference_records candidates remain in the review backlog
    # because they cannot be recorded as treated without a provider call, and
    # T-100003's activity_records candidate was never dispatched.
    review_rows = read_rows(paths["review"])
    review_pairs = {(row["TargetID"], row["CollectionName"]) for row in review_rows}
    assert review_pairs == {
        ("T-100001", "reference_records"),
        ("T-100002", "reference_records"),
        ("T-100003", "activity_records"),
        ("T-100003", "reference_records"),
    }


def test_stage_logs_eligibility_summary(tmp_path: Path, caplog) -> None:
    """The stage phase summarises evaluated/eligible counts at INFO."""
    store = synthetic_store(tmp_path)
    pipeline = AzraelPipeline(store, SAMPLE_RULES)

    with caplog.at_level(logging.INFO, logger="azrael.core.pipeline"):
        pipeline.stage(realm_id=1)

    # Four targets carry events under the synthetic config; T-200001 (2025
    # event) is within the retention window and the other three are not.
    assert (
        "Eligibility evaluated 4 target(s): 3 eligible, 1 not eligible."
        in caplog.text
    )


def test_run_warns_when_treating_without_approved_pairs(
    tmp_path: Path, caplog
) -> None:
    """run() treats every staged candidate without approval filtering, and
    says so at WARNING (the CLI gates this behind an approval CSV; library
    callers of run() bypass that gate)."""
    store = synthetic_store(tmp_path)
    pipeline = AzraelPipeline(store, SAMPLE_RULES)

    with caplog.at_level(logging.WARNING, logger="azrael.core.pipeline"):
        pipeline.run(realm_id=1)

    assert "No approved pairs supplied" in caplog.text
    assert "treating all" in caplog.text


def test_pipeline_applies_aka_blocking_and_exclusions(tmp_path: Path) -> None:
    """An AKA link to an ineligible target blocks, and exclusions filter candidates."""
    aka_path = write_csv_body(
        tmp_path / "also_known_as.csv",
        "TargetID1,TargetName1,TargetID2,TargetName2,"
        "DataCustodianID,DataCustodianName,CreatedDate\n"
        "T-100001,Ann Old,T-200001,Dan Recent,"
        "CUST-901,Sam Custodian,2026-09-06\n",
    )
    excludes_path = write_csv_body(
        tmp_path / "exclusions.csv",
        TREATMENT_CSV_HEADER
        + "T-100002,Bob Old,Legal Hold,"
        "CUST-901,Sam Custodian,2026-09-05\n",
    )

    store = synthetic_store(
        tmp_path,
        aka_csv=aka_path,
        excludes_csv=excludes_path,
        name="blocking.db",
    )

    # T-100001 is blocked by its ineligible AKA T-200001, and T-100002 is on
    # Legal Hold, so neither is eligible.  Only T-100003 remains: its event is
    # over 10 years old and this config neither excludes nor links it.
    assert set(run(store)) == {"T-100003"}

    paths = write_reports(store, tmp_path)
    # T-100003 has no header UDF row, so nothing is treated and all candidate
    # collections stay in the review backlog.
    review_pairs = {
        (row["TargetID"], row["CollectionName"]) for row in read_rows(paths["review"])
    }
    assert review_pairs == {
        ("T-100003", "activity_records"),
        ("T-100003", "reference_records"),
    }
    assert read_rows(paths["header"]) == []
    assert read_rows(paths["summary"]) == []


def test_stage_outcomes_are_independent_of_config_row_order(
    tmp_path: Path,
) -> None:
    """Eligibility and staging must not depend on application_config.csv row order.

    Surrogate IDs (Repository/Collection/EventType/Jurisdiction) are assigned
    by AUTOINCREMENT in CSV row order, so reversing the synthetic config's data
    rows reassigns every ID while preserving each row's field values. The
    synthetic provider stubs deliberately leave those IDs ``None`` and let the
    pipeline backfill them from the resolved context, so a reordered config
    must produce the same eligible targets and the same staged candidate
    collections.
    """
    baseline_store = synthetic_store(tmp_path, name="order_baseline.db")
    baseline_eligible = set(run(baseline_store))
    baseline_collections = _review_collections(baseline_store)

    reordered_store = synthetic_store(
        tmp_path,
        app_config_csv=reversed_app_config(tmp_path),
        name="order_reversed.db",
    )

    assert set(run(reordered_store)) == baseline_eligible
    assert _review_collections(reordered_store) == baseline_collections


# ----------------------------------------------------------------------
# Treatment script dispatch
# ----------------------------------------------------------------------


def test_pipeline_executes_treatment_scripts_and_filters_failed_summaries(
    tmp_path: Path,
) -> None:
    """Configured TreatmentScripts run per batch, and FAILED items stay out of the ledger.

    Two collections are scripted to *different* treatment scripts, so one batch
    fails and one succeeds in the same run. Only the successful batch may reach
    the ledger, and success for one pair must not record the failed one.
    """
    store = synthetic_store(
        tmp_path,
        app_config_csv=two_scripted_collections_config(tmp_path),
        name="treatment.db",
    )

    registry = ProviderRegistry[object]("treatment")
    registry.register_class(PURGE_SYNTH_ACTIVITY, SyntheticFailingTreatmentProvider)
    registry.register_class(PURGE_SYNTH_REFERENCE, SyntheticTreatmentProvider)

    eligible_targets = run(store, treatment_reg=registry)
    # All three old-event targets are eligible; T-100003 has no header UDF
    # row, so it is never dispatched.
    assert set(eligible_targets) == {"T-100001", "T-100002", "T-100003"}

    paths = write_reports(store, tmp_path)
    summary_rows = read_rows(paths["summary"])
    summary_pairs = {(row["TargetID"], row["CollectionName"]) for row in summary_rows}

    # Positive inclusion: the succeeding reference_records purge is recorded.
    assert summary_pairs == {
        ("T-100001", "reference_records"),
        ("T-100002", "reference_records"),
    }

    # Negative exclusion: the failing activity_records purge never reaches the
    # ledger, even though the same run recorded a successful treatment for the
    # reference_records pairs.
    assert ("T-100001", "activity_records") not in summary_pairs
    assert ("T-100002", "activity_records") not in summary_pairs

    header_rows = read_rows(paths["header"])
    assert {row["TargetID"] for row in header_rows} == {"T-100001", "T-100002"}

    review_pairs = {
        (row["TargetID"], row["CollectionName"])
        for row in read_rows(paths["review"])
    }
    # The failed candidates stay in the review backlog...
    assert ("T-100001", "activity_records") in review_pairs
    assert ("T-100002", "activity_records") in review_pairs
    # ...while the recorded pairs leave it, so they are not treated twice.
    assert ("T-100001", "reference_records") not in review_pairs
    assert ("T-100002", "reference_records") not in review_pairs
    # T-100003 was never dispatched (no header row); its candidates remain queued.
    assert ("T-100003", "activity_records") in review_pairs
    assert ("T-100003", "reference_records") in review_pairs


def test_pipeline_skips_header_when_all_treatments_fail(tmp_path: Path) -> None:
    """If every candidate fails, no header or summary rows are written at all."""
    store = synthetic_store(
        tmp_path,
        app_config_csv=all_scripted_config(tmp_path),
        name="all_fail.db",
    )

    registry = ProviderRegistry[object]("treatment")
    registry.register_class(PURGE_SYNTH_ACTIVITY, SyntheticFailingTreatmentProvider)

    run(store, treatment_reg=registry)

    paths = write_reports(store, tmp_path)

    # Nothing was recorded, so the whole backlog remains awaiting review.
    review_rows = read_rows(paths["review"])
    assert review_rows
    assert list(review_rows[0]) == list(CUSTODIAN_FIELDNAMES)
    review_pairs = {
        (row["TargetID"], row["CollectionName"]) for row in review_rows
    }
    assert review_pairs == {
        ("T-100001", "activity_records"),
        ("T-100001", "reference_records"),
        ("T-100002", "activity_records"),
        ("T-100002", "reference_records"),
        ("T-100003", "activity_records"),
        ("T-100003", "reference_records"),
    }
    assert read_rows(paths["header"]) == []
    assert read_rows(paths["summary"]) == []


# ----------------------------------------------------------------------
# Header row shape normalisation
# ----------------------------------------------------------------------


class _TupleHeaderProvider:
    """Returns raw tuples aligned to HEADER_HEADER order."""

    def fetch(self, script_name: str, treated_targets: list[str]) -> list:
        return [
            (
                script_name,
                "ACC-123456",
                "udf01",
                "udf02",
                "udf03",
                "udf04",
                "udf05",
                "udf06",
                "udf07",
                "udf08",
                "udf09",
                "udf10",
            ),
        ]


class _DictHeaderProvider:
    """Returns dicts keyed by HEADER_HEADER names."""

    def fetch(self, script_name: str, treated_targets: list[str]) -> list[dict]:
        return [
            {
                "TargetID": "ACC-123456",
                "UDF_01": "udf01",
                "UDF_02": "udf02",
                "UDF_03": "udf03",
                "UDF_04": "udf04",
                "UDF_05": "udf05",
                "UDF_06": "udf06",
                "UDF_07": "udf07",
                "UDF_08": "udf08",
                "UDF_09": "udf09",
                "UDF_10": "udf10",
            },
        ]


class _MixedHeaderProvider:
    """Returns a mix of dict and tuple rows — should be rejected."""

    def fetch(self, script_name: str, treated_targets: list[str]) -> list:
        return [
            {"TargetID": "ACC-123456", "UDF_01": "dict_val"},
            (script_name, "ACC-654321", "tuple_val"),
        ]


def test_get_header_rows_tuple_provider_maps_udfs_correctly() -> None:
    """Tuple rows are zipped against HEADER_HEADER, not insertion order."""
    reg = ProviderRegistry("header")
    reg.register_class("test_script", _TupleHeaderProvider)

    rows = get_header_rows("test_script", ["ACC-123456"], registry=reg)

    assert len(rows) == 1
    row = rows[0]
    assert row["TargetID"] == "ACC-123456"
    # Each UDF column must map to the correct positional value.
    for i in range(1, 11):
        expected = f"udf{i:02d}"
        assert row[f"UDF_{i:02d}"] == expected, (
            f"UDF_{i:02d} expected {expected!r}, got {row[f'UDF_{i:02d}']!r}"
        )


def test_get_header_rows_dict_provider_passes_through() -> None:
    """Dict rows are returned as-is (no re-ordering)."""
    reg = ProviderRegistry("header")
    reg.register_class("test_script", _DictHeaderProvider)

    rows = get_header_rows("test_script", ["ACC-123456"], registry=reg)

    assert len(rows) == 1
    assert rows[0]["TargetID"] == "ACC-123456"
    assert rows[0]["UDF_01"] == "udf01"
    assert rows[0]["UDF_10"] == "udf10"


def test_get_header_rows_mixed_shapes_raises_type_error() -> None:
    """A provider returning both dicts and tuples is rejected, not silently re-packed."""
    reg = ProviderRegistry("header")
    reg.register_class("test_script", _MixedHeaderProvider)

    with pytest.raises(TypeError, match="mix of"):
        get_header_rows("test_script", ["ACC-123456"], registry=reg)


class _LeakyDictHeaderProvider:
    """Returns dict rows for in-set, out-of-set, and blank-TargetID targets."""

    def fetch(self, script_name: str, treated_targets: list[str]) -> list[dict]:
        return [
            {"TargetID": "ACC-123456", "UDF_01": "in_set"},
            {"TargetID": "ACC-999999", "UDF_01": "out_of_set"},
            {"TargetID": "  ", "UDF_01": "blank_id"},
        ]


def test_get_header_rows_dict_provider_drops_out_of_set_targets(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Dict rows for targets outside the treated set are dropped with a warning."""
    reg = ProviderRegistry("header")
    reg.register_class("test_script", _LeakyDictHeaderProvider)

    with caplog.at_level(logging.WARNING):
        rows = get_header_rows("test_script", ["ACC-123456"], registry=reg)

    assert [row["TargetID"] for row in rows] == ["ACC-123456"]
    assert "not in the treated-target set for this run" in caplog.text
    assert "ACC-999999" in caplog.text
    # The blank-TargetID row passes the membership filter and is dropped by
    # the existing blank-ID guard instead.
    assert "blank TargetID" in caplog.text


class _GarbageHeaderProvider:
    """Returns valid tuples interleaved with non-tuple junk rows."""

    def fetch(self, script_name: str, treated_targets: list[str]) -> list:
        return [
            "not_a_tuple",
            42,
            (script_name, "ACC-123456", "udf01"),
            None,
        ]


def test_get_header_rows_garbage_rows_are_skipped_not_coerced(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Non-dict, non-tuple rows are skipped with a warning, never tuple()-coerced.

    A string would otherwise explode into per-character tuples and a non-iterable
    would raise TypeError from tuple(); both must be skipped instead.
    """
    reg = ProviderRegistry("header")
    reg.register_class("test_script", _GarbageHeaderProvider)

    with caplog.at_level(logging.WARNING):
        rows = get_header_rows("test_script", ["ACC-123456"], registry=reg)

    assert len(rows) == 1
    assert rows[0]["TargetID"] == "ACC-123456"
    assert rows[0]["UDF_01"] == "udf01"
    assert caplog.text.count("expected tuple/list row") == 3


def test_format_header_rows_short_tuple_does_not_raise() -> None:
    """A tuple with fewer than 2 elements is skipped with a warning, not IndexError."""
    # A 1-element tuple should be skipped, not raise IndexError.
    rows = format_header_rows(
        [("only_script_name",)], "test_script", ["ACC-123456"]
    )
    assert rows == []


def test_format_header_rows_empty_tuple_does_not_raise() -> None:
    """An empty tuple is skipped gracefully."""
    rows = format_header_rows([()], "test_script", ["ACC-123456"])
    assert rows == []


def test_format_header_rows_non_tuple_row_is_skipped() -> None:
    """A non-tuple/list row (e.g. a string) is skipped with a warning."""
    rows = format_header_rows(["not_a_tuple"], "test_script", ["ACC-123456"])
    assert rows == []


def test_format_header_rows_short_tuple_omits_missing_udfs() -> None:
    """A tuple shorter than HEADER_HEADER still maps the columns it has."""
    # Only 4 elements: ScriptName, TargetID, UDF_01, UDF_02
    rows = format_header_rows(
        [("test_script", "ACC-123456", "val1", "val2")],
        "test_script",
        ["ACC-123456"],
    )
    assert len(rows) == 1
    assert rows[0]["TargetID"] == "ACC-123456"
    assert rows[0]["UDF_01"] == "val1"
    assert rows[0]["UDF_02"] == "val2"
    # zip truncates, so the absent UDFs are simply not present in the row.
    assert "UDF_03" not in rows[0]
