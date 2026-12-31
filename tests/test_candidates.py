import logging
from unittest.mock import MagicMock, patch

from azrael.core.pipeline import get_candidates, get_events
from conftest import candidate_row


def test_get_candidates_normalizes_target_id_whitespace(caplog):
    mock_provider = MagicMock()
    mock_provider.fetch.return_value = [
        candidate_row(TargetID=" ACC-123456 ", QueryDate=" 2026-01-01 "),
        {"TargetID": "ACC-999999", "CollectionID": 1},
    ]

    with (
        patch("azrael.core.pipeline.candidate_registry.get", return_value=mock_provider),
        caplog.at_level(logging.WARNING),
    ):
        rows = get_candidates("dummy_script", ["ACC-123456"])

    assert rows == [
        {
            "TargetID": "ACC-123456",
            "RepositoryID": 1,
            "CollectionID": 1,
            "JurisdictionID": 1,
            "SourceOfCollection": "crm.sales_order",
            "SourceQueryKey": "ACC-123456",
            "SourceQueryStartDate": "1950-01-01",
            "SourceQueryEndDate": "2100-12-31",
            "NumberOfRecords": 5,
            "QueryDate": "2026-01-01",
        }
    ]


def test_get_candidates_skips_rows_missing_required_fields(caplog):
    """Sparse provider rows are skipped with a named diagnostic, never staged as NULLs."""
    mock_provider = MagicMock()
    mock_provider.fetch.return_value = [
        {"TargetID": "ACC-123456", "CollectionID": 1},
        candidate_row(TargetID="ACC-654321", SourceOfCollection=None),
        candidate_row(TargetID="ACC-111111"),
    ]

    with (
        patch("azrael.core.pipeline.candidate_registry.get", return_value=mock_provider),
        caplog.at_level(logging.WARNING),
    ):
        rows = get_candidates("dummy_script", ["ACC-123456", "ACC-654321", "ACC-111111"])

    # Only the fully-populated row survives; both bad rows are reported by field name.
    assert [row["TargetID"] for row in rows] == ["ACC-111111"]
    assert (
        "Skipping candidate row for TargetID='ACC-123456' from script 'dummy_script'"
        in caplog.text
    )
    assert "required field 'RepositoryID' is missing or invalid (value=None)" in caplog.text
    assert (
        "required field 'SourceOfCollection' is missing or invalid (value=None)"
        in caplog.text
    )


def test_get_candidates_skips_rows_with_invalid_dates_or_counts(caplog):
    mock_provider = MagicMock()
    mock_provider.fetch.return_value = [
        candidate_row(SourceQueryStartDate="01/01/1950"),
        candidate_row(TargetID="ACC-654321", NumberOfRecords=-3),
    ]

    with (
        patch("azrael.core.pipeline.candidate_registry.get", return_value=mock_provider),
        caplog.at_level(logging.WARNING),
    ):
        rows = get_candidates("dummy_script", ["ACC-123456", "ACC-654321"])

    assert rows == []
    assert "'SourceQueryStartDate' is missing or invalid" in caplog.text
    assert "'NumberOfRecords' is missing or invalid" in caplog.text


def test_accepts_context_handles_optional_args_and_kwargs():
    class LegacyWithExtraOptionalArg:
        def fetch(self, script_name: str, eligible_targets: list[str], extra=None):
            return [{**candidate_row(), "extra": extra}]

    class KwargsCandidateProvider:
        def fetch(self, script_name: str, eligible_targets: list[str], **kwargs):
            return [{**candidate_row(), "has_ctx": "context" in kwargs}]

    class KwargsEventProvider:
        def fetch(self, script_name: str, **kwargs):
            return [{
                "TargetID": "ACC-123456",
                "EventTypeID": 1,
                "SourceOfCollection": "S1",
                "SourceCollectionKey": "K1",
                "SourceCollectionDate": "2023-01-01",
                "QueryDate": "2023-01-02",
                "has_ctx": "context" in kwargs,
            }]

    with patch("azrael.core.pipeline.candidate_registry.get", return_value=LegacyWithExtraOptionalArg()):
        rows = get_candidates("legacy", ["ACC-123456"], context=MagicMock())
    assert rows[0]["extra"] is None

    with patch("azrael.core.pipeline.candidate_registry.get", return_value=KwargsCandidateProvider()):
        rows = get_candidates("kwargs", ["ACC-123456"], context=MagicMock())
    assert rows[0]["has_ctx"] is True

    with patch("azrael.core.pipeline.event_registry.get", return_value=KwargsEventProvider()):
        ev_rows = get_events("kwargs_ev", context=MagicMock())
    assert ev_rows[0]["has_ctx"] is True
