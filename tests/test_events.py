"""Event-type configuration and event staging against the packaged store.

``db.events`` split across two layers. :func:`get_or_create_event_type` stayed a
``(conn, ...)`` helper in ``azrael.sqlite.config``. ``fetch_event_scripts``,
``save_events_batch``, ``insert_events`` and ``update_latest_events`` collapsed
into one :meth:`SqliteAzraelStore.save_events` step, with context discovery via
:meth:`SqliteAzraelStore.get_event_contexts`.

The packaged ``EventStage`` declares every column ``NOT NULL`` except ``Name``,
and ``save_events`` validates ``EventTypeID`` and ISO dates before writing. So
the legacy "missing optional keys and None dates are staged as NULL" behaviour
is now fail-closed: such rows are dropped with a named diagnostic instead.
"""

from __future__ import annotations

import logging

import pytest
from azrael.core.models import TargetEvent
from azrael.sqlite.config import get_or_create_event_type
from azrael.sqlite.store import SqliteAzraelStore


def event_row(target_id: str, event_type_id: int, **overrides) -> dict:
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


def staged_rows(store: SqliteAzraelStore) -> list[dict]:
    with store.connect() as conn:
        rows = conn.execute(
            "SELECT TargetID, EventTypeID, SourceCollectionKey "
            "FROM EventStage ORDER BY TargetID, EventTypeID"
        ).fetchall()
    return [dict(row) for row in rows]


def target_row(store: SqliteAzraelStore, target_id: str) -> dict | None:
    with store.connect() as conn:
        row = conn.execute(
            "SELECT * FROM Target WHERE TargetID = ?", (target_id,)
        ).fetchone()
    return dict(row) if row is not None else None


def event_type_row(store: SqliteAzraelStore, event_type_id: int) -> dict | None:
    with store.connect() as conn:
        row = conn.execute(
            "SELECT * FROM EventType WHERE EventTypeID = ?", (event_type_id,)
        ).fetchone()
    return dict(row) if row is not None else None


# ----------------------------------------------------------------------
# Event type configuration
# ----------------------------------------------------------------------


def test_get_or_create_event_type_new(store: SqliteAzraelStore, entities) -> None:
    collection_id = entities.collection()

    with store.connect() as conn:
        event_type_id = get_or_create_event_type(
            conn,
            collection_id=collection_id,
            event_type_name="TestEvent",
            event_type_description="Desc",
            target_event_script="print('hi')",
        )
        conn.commit()

    assert event_type_id > 0

    row = event_type_row(store, event_type_id)
    assert row is not None
    assert row["CollectionID"] == collection_id
    assert row["EventTypeName"] == "TestEvent"
    assert row["EventTypeDescription"] == "Desc"
    assert row["TargetEventScript"] == "print('hi')"


def test_get_or_create_event_type_existing_returns_same_id(
    store: SqliteAzraelStore, entities
) -> None:
    collection_id = entities.collection()

    with store.connect() as conn:
        first = get_or_create_event_type(
            conn, collection_id, "Existing", "Desc", "script"
        )
        second = get_or_create_event_type(
            conn, collection_id, "Existing", "Desc", "script"
        )
        conn.commit()

    assert first == second
    assert event_type_row(store, first)["TargetEventScript"] == "script"


def test_get_or_create_event_type_updates_config_on_reload(
    store: SqliteAzraelStore, entities
) -> None:
    """A changed description or script must take effect without ``--recreate-db``."""
    collection_id = entities.collection()

    with store.connect() as conn:
        first = get_or_create_event_type(conn, collection_id, "OrderEvent", "Old", "old")
        same = get_or_create_event_type(conn, collection_id, "OrderEvent", "New", "new")
        get_or_create_event_type(conn, collection_id, "OrderEvent", "   ", "new")
        conn.commit()

    assert same == first

    row = event_type_row(store, same)
    assert row is not None
    assert row["EventTypeDescription"] is None
    assert row["TargetEventScript"] == "new"


# ----------------------------------------------------------------------
# Event contexts
# ----------------------------------------------------------------------


def test_get_event_contexts_lists_only_scripted_event_types(
    store: SqliteAzraelStore, entities
) -> None:
    """EventTypes without a TargetEventScript are not sync targets."""
    ctx = entities.event_context(event_type_name="Type1", script="script1")

    with store.connect() as conn:
        get_or_create_event_type(conn, ctx.collection_id, "Type2", None, None)
        conn.commit()

    contexts = store.get_event_contexts()

    assert [script for script, _ in contexts] == ["script1"]

    context = contexts[0][1]
    assert context.EventTypeID == ctx.event_type_id
    assert context.EventTypeName == "Type1"
    assert context.RealmName == "SALES"
    assert context.RepositoryName == "Sales Repository"
    assert context.CollectionName == "Sales Collection"
    assert context.JurisdictionName == "AU"


# ----------------------------------------------------------------------
# Staging and read-back
# ----------------------------------------------------------------------


def test_save_events_then_get_target_events_round_trips(
    store: SqliteAzraelStore, entities
) -> None:
    ctx = entities.event_context()

    store.save_events([event_row("ACC-123456", ctx.event_type_id)])

    events = store.get_target_events()

    assert len(events) == 1
    event = events[0]
    assert isinstance(event, TargetEvent)
    assert event.TargetID == "ACC-123456"
    assert event.Name == "Name1"
    assert event.EventTypeID == ctx.event_type_id
    assert event.EventTypeName == "last_order_date"
    assert event.JurisdictionName == "AU"
    assert event.SourceOfCollection == "S1"
    assert event.SourceCollectionKey == "K1"
    assert event.SourceCollectionDate == "2023-01-01"
    assert event.QueryDate == "2023-01-02"


def test_newer_event_replaces_the_staged_row_for_the_same_target_and_type(
    store: SqliteAzraelStore, entities
) -> None:
    """One row per (TargetID, EventTypeID); a later source date wins."""
    ctx = entities.event_context()

    store.save_events(
        [
            event_row(
                "ACC-123456",
                ctx.event_type_id,
                SourceCollectionKey="K1",
                SourceCollectionDate="2010-01-01",
            )
        ]
    )
    store.save_events(
        [
            event_row(
                "ACC-123456",
                ctx.event_type_id,
                SourceCollectionKey="K2",
                SourceCollectionDate="2024-01-01",
            )
        ]
    )

    rows = staged_rows(store)

    assert len(rows) == 1
    assert rows[0]["SourceCollectionKey"] == "K2"


def test_older_event_does_not_clobber_the_newer_staged_row(
    store: SqliteAzraelStore, entities
) -> None:
    """An older re-ingest must not roll the staged row or the summary back."""
    ctx = entities.event_context()

    store.save_events(
        [
            event_row(
                "ACC-123456",
                ctx.event_type_id,
                SourceCollectionKey="K_NEW",
                SourceCollectionDate="2024-01-01",
            )
        ]
    )
    store.save_events(
        [
            event_row(
                "ACC-123456",
                ctx.event_type_id,
                SourceCollectionKey="K_OLD",
                SourceCollectionDate="2010-01-01",
            )
        ]
    )

    assert staged_rows(store)[0]["SourceCollectionKey"] == "K_NEW"

    target = target_row(store, "ACC-123456")
    assert target is not None
    assert target["LatestSourceCollectionDate"] == "2024-01-01"
    assert target["LatestSourceCollectionKey"] == "K_NEW"
    assert target["LatestEventTypeID"] == ctx.event_type_id


def test_target_latest_event_summary_names_the_newest_staged_date(
    store: SqliteAzraelStore, entities
) -> None:
    """The ranking query picks by date, not by insertion order."""
    first = entities.event_context(event_type_name="first", script="script_first")
    second = entities.event_context(event_type_name="second", script="script_second")

    store.save_events(
        [
            event_row(
                "ACC-123456",
                second.event_type_id,
                SourceCollectionDate="2024-01-01",
            )
        ]
    )
    store.save_events([event_row("ACC-123456", first.event_type_id)])

    target = target_row(store, "ACC-123456")
    assert target is not None
    assert target["LatestEventTypeID"] == second.event_type_id
    assert target["LatestSourceCollectionDate"] == "2024-01-01"


# ----------------------------------------------------------------------
# Fail-closed validation
# ----------------------------------------------------------------------


def test_save_events_drops_rows_with_invalid_dates_and_warns(
    store: SqliteAzraelStore,
    entities,
    caplog: pytest.LogCaptureFixture,
) -> None:
    ctx = entities.event_context()

    with caplog.at_level(logging.WARNING):
        store.save_events(
            [
                event_row("ACC-111111", ctx.event_type_id, SourceCollectionDate="01/01/2010"),
                event_row("ACC-222222", ctx.event_type_id, QueryDate="not-a-date"),
            ]
        )

    assert staged_rows(store) == []
    assert caplog.text.count("Skipping event row") == 2


def test_save_events_drops_rows_with_unknown_event_type_id(
    store: SqliteAzraelStore,
    entities,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An EventTypeID outside the catalog fails the FK, so it never reaches SQL."""
    entities.event_context()

    with caplog.at_level(logging.WARNING):
        store.save_events([event_row("ACC-123456", 999999)])

    assert staged_rows(store) == []
    assert "unknown or invalid EventTypeID=999999" in caplog.text


def test_save_events_drops_rows_with_blank_target_id(
    store: SqliteAzraelStore,
    entities,
    caplog: pytest.LogCaptureFixture,
) -> None:
    ctx = entities.event_context()

    with caplog.at_level(logging.WARNING):
        store.save_events([event_row("   ", ctx.event_type_id)])

    assert staged_rows(store) == []
    assert "blank TargetID" in caplog.text


def test_save_events_drops_rows_missing_required_not_null_columns(
    store: SqliteAzraelStore,
    entities,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """``EventStage.SourceCollectionKey`` is NOT NULL, so a None key must not stage."""
    ctx = entities.event_context()

    with caplog.at_level(logging.WARNING):
        store.save_events(
            [event_row("ACC-123456", ctx.event_type_id, SourceCollectionKey=None)]
        )

    assert staged_rows(store) == []
    assert "SourceCollectionKey are missing or blank" in caplog.text


def test_rows_omitting_optional_keys_are_reported_not_bound_as_nulls(
    store: SqliteAzraelStore,
    entities,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Finding #4: omitted keys never raise ProgrammingError; unsatisfiable rows drop."""
    ctx = entities.event_context()

    with caplog.at_level(logging.WARNING):
        store.save_events([{"TargetID": "ACC-123456", "EventTypeID": ctx.event_type_id}])

    assert staged_rows(store) == []
    assert "invalid date(s): SourceCollectionDate=None, QueryDate=None" in caplog.text
