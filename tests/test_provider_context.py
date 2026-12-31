"""Context injection and provider-dispatch tests against the packaged API.

Event/candidate contexts now live in ``azrael.core.models``, the registries in
``azrael.core.providers``, and persistence is an explicit
``SqliteAzraelStore`` rather than a module-level connection.
"""

from unittest.mock import MagicMock, patch

import pytest
from azrael.core.models import CandidateContext, EventContext
from azrael.core.pipeline import AzraelPipeline, get_candidates, get_events
from azrael.core.providers import candidate_registry, event_registry
from conftest import APP_CONFIG_CSV, candidate_row, synced_store


@pytest.fixture
def store(tmp_path):
    return synced_store(tmp_path, name="context_injection.db")


def test_fetch_event_contexts_resolves_natural_names_and_ids(store):
    contexts = dict(store.get_event_contexts())

    assert "find_last_event_crmau_order" in contexts
    ctx = contexts["find_last_event_crmau_order"]
    assert isinstance(ctx, EventContext)
    assert ctx.RealmName == "SALES"
    assert ctx.RepositoryName == "CRMAU"
    assert ctx.CollectionName == "sales_order"
    assert ctx.JurisdictionName == "AU"
    assert ctx.EventTypeName == "last_order_date"
    assert ctx.EventTypeID > 0


def test_get_treatment_candidate_contexts_scopes_by_realm(store):
    contexts = dict(store.get_candidate_contexts(2))

    assert "find_candidate_collections_crmau_sales_order" in contexts
    ctx = contexts["find_candidate_collections_crmau_sales_order"]
    assert isinstance(ctx, CandidateContext)
    assert ctx.RealmName == "SALES"
    assert ctx.RepositoryName == "CRMAU"
    assert ctx.CollectionName == "sales_order"
    assert ctx.JurisdictionName == "AU"
    assert ctx.RepositoryID > 0
    assert ctx.CollectionID > 0
    assert ctx.JurisdictionID > 0

    assert store.get_candidate_contexts(999) == []


def test_get_events_injects_context_and_stamps_event_type_id():
    received: list[EventContext | None] = []

    class ContextAwareEventProvider:
        def fetch(self, script_name: str, context: EventContext | None = None):
            received.append(context)
            return [
                {
                    "TargetID": "ACC-123456",
                    "Name": "Acme Corp",
                    "SourceOfCollection": (
                        f"{context.RepositoryName}.{context.CollectionName}"
                    ),
                    "SourceCollectionKey": "key-1",
                    "SourceCollectionDate": "2010-01-01",
                    "QueryDate": "2026-01-01",
                }
            ]

    ctx = EventContext(
        EventTypeID=42,
        EventTypeName="last_order_date",
        CollectionID=8,
        CollectionName="sales_order",
        RepositoryID=3,
        RepositoryName="CRMAU",
        JurisdictionID=1,
        JurisdictionName="AU",
        RealmID=2,
        RealmName="SALES",
    )

    with patch.object(event_registry, "get", return_value=ContextAwareEventProvider()):
        rows = get_events("custom_event", context=ctx)

    assert received == [ctx]
    assert len(rows) == 1
    assert rows[0]["EventTypeID"] == 42
    assert rows[0]["SourceOfCollection"] == "CRMAU.sales_order"


def test_get_events_preserves_legacy_one_arg_providers():
    class LegacyEventProvider:
        def fetch(self, script_name: str):
            return [{
                "TargetID": "ACC-123456",
                "EventTypeID": 7,
                "SourceOfCollection": "S1",
                "SourceCollectionKey": "K1",
                "SourceCollectionDate": "2023-01-01",
                "QueryDate": "2023-01-02",
            }]

    ctx = EventContext(
        EventTypeID=99,
        EventTypeName="last_order_date",
        CollectionID=8,
        CollectionName="sales_order",
        RepositoryID=3,
        RepositoryName="CRMAU",
        JurisdictionID=1,
        JurisdictionName="AU",
        RealmID=2,
        RealmName="SALES",
    )

    with patch.object(event_registry, "get", return_value=LegacyEventProvider()):
        rows = get_events("legacy_event", context=ctx)

    assert rows == [{
        "TargetID": "ACC-123456",
        "EventTypeID": 7,
        "SourceOfCollection": "S1",
        "SourceCollectionKey": "K1",
        "SourceCollectionDate": "2023-01-01",
        "QueryDate": "2023-01-02",
    }]


def test_get_candidates_injects_context_and_stamps_database_ids():
    received: list[CandidateContext | None] = []

    class ContextAwareCandidateProvider:
        def fetch(
            self,
            script_name: str,
            eligible_targets: list[str],
            context: CandidateContext | None = None,
        ):
            received.append(context)
            return [
                {
                    "TargetID": " ACC-123456 ",
                    "SourceOfCollection": (
                        f"{context.RepositoryName}.{context.CollectionName}"
                    ),
                    "SourceQueryKey": "ACC-123456",
                    "SourceQueryStartDate": "1950-01-01",
                    "SourceQueryEndDate": "2100-12-31",
                    "NumberOfRecords": 5,
                    "QueryDate": "2026-01-01",
                }
            ]

    ctx = CandidateContext(
        RepositoryID=11,
        RepositoryName="CRMAU",
        CollectionID=22,
        CollectionName="sales_order",
        JurisdictionID=33,
        JurisdictionName="AU",
        RealmID=2,
        RealmName="SALES",
    )

    with patch.object(
        candidate_registry, "get", return_value=ContextAwareCandidateProvider()
    ):
        rows = get_candidates("custom_candidate", ["ACC-123456"], context=ctx)

    assert received == [ctx]
    assert len(rows) == 1
    assert rows[0]["TargetID"] == "ACC-123456"
    assert rows[0]["RepositoryID"] == 11
    assert rows[0]["CollectionID"] == 22
    assert rows[0]["JurisdictionID"] == 33
    assert rows[0]["SourceOfCollection"] == "CRMAU.sales_order"


def test_get_candidates_supports_kwargs_and_ignores_extra_optional_positional_args():
    """_accepts_context inspects parameter names/kwargs rather than counting args."""

    class LegacyWithExtraOptionalArg:
        def fetch(self, script_name: str, eligible_targets: list[str], debug=False):
            return [{**candidate_row(), "debug": debug}]

    class KwargsProvider:
        def fetch(self, script_name: str, eligible_targets: list[str], **kwargs):
            return [{**candidate_row(), "has_context": "context" in kwargs}]

    with patch.object(
        candidate_registry, "get", return_value=LegacyWithExtraOptionalArg()
    ):
        legacy_rows = get_candidates("legacy_extra", ["ACC-123456"], context=MagicMock())
    assert legacy_rows[0]["debug"] is False

    with patch.object(candidate_registry, "get", return_value=KwargsProvider()):
        kwargs_rows = get_candidates(
            "kwargs_provider", ["ACC-123456"], context=MagicMock()
        )
    assert kwargs_rows[0]["has_context"] is True


def test_event_sync_survives_reordered_config_without_hardcoded_ids(tmp_path):
    """Shifting AUTOINCREMENT EventTypeIDs via config order still syncs events accurately."""
    lines = APP_CONFIG_CSV.read_text(encoding="utf-8-sig").splitlines()
    # Reverse data rows so every surrogate AUTOINCREMENT ID shifts
    reordered_config = tmp_path / "reordered_config.csv"
    reordered_config.write_text(
        "\n".join([lines[0], *reversed(lines[1:])]) + "\n",
        encoding="utf-8",
    )

    store = synced_store(tmp_path, name="reordered.db", app_config_csv=reordered_config)

    class DynamicEventProvider:
        def fetch(self, script_name: str, context: EventContext | None = None):
            assert context is not None
            return [
                {
                    "TargetID": "ACC-123456",
                    "Name": "Acme Corp",
                    "SourceOfCollection": (
                        f"{context.RepositoryName}.{context.CollectionName}"
                    ),
                    "SourceCollectionKey": "key-reordered",
                    "SourceCollectionDate": "2012-06-15",
                    "QueryDate": "2026-12-17",
                }
            ]

    with store.connect() as conn:
        expected_id = conn.execute(
            "SELECT EventTypeID FROM EventType "
            "WHERE EventTypeName = 'last_order_date' "
            "AND TargetEventScript = 'find_last_event_crmau_order'"
        ).fetchone()[0]
        # Confirm the ID actually shifted from its default position (3)
        assert expected_id != 3

    with patch.object(event_registry, "get", return_value=DynamicEventProvider()):
        AzraelPipeline(store, [])._sync_events()

    with store.connect() as conn:
        staged_ids = {
            row[0]
            for row in conn.execute(
                "SELECT DISTINCT EventTypeID FROM EventStage WHERE TargetID = 'ACC-123456'"
            ).fetchall()
        }

    assert expected_id in staged_ids
