"""Staging lifecycle tests against ``SqliteAzraelStore``.

Staging is now a store method rather than a set of free functions over a module
level connection, so the truncation, exclusion and realm-scoping guarantees are
exercised through :meth:`SqliteAzraelStore.stage_candidates` and
:meth:`SqliteAzraelStore.clear_stage`.
"""

import logging
import sqlite3

import pytest
from azrael.sqlite.store import SqliteAzraelStore
from conftest import candidate_row

REALM_SQL = (
    "INSERT INTO Realm (RealmID, RealmName, RealmHeaderScript) "
    "VALUES (1, 'SALES', 'find_sales_header')"
)
OTHER_REALM_SQL = (
    "INSERT INTO Realm (RealmID, RealmName, RealmHeaderScript) "
    "VALUES (2, 'BILLING', 'find_billing_header')"
)


def reference_ids(conn: sqlite3.Connection) -> dict[str, int]:
    """Resolve the packaged seed reference rows by name, so no ID is hardcoded."""
    return {
        "repository_type": conn.execute(
            "SELECT RepositoryTypeID FROM RepositoryType LIMIT 1"
        ).fetchone()[0],
        "collection_type": conn.execute(
            "SELECT CollectionTypeID FROM CollectionType LIMIT 1"
        ).fetchone()[0],
        "treatment_type": conn.execute(
            "SELECT TreatmentTypeID FROM TreatmentType LIMIT 1"
        ).fetchone()[0],
        "jurisdiction": conn.execute(
            "SELECT JurisdictionID FROM Jurisdiction WHERE JurisdictionName = 'AU'"
        ).fetchone()[0],
    }


def seed_reference_entities(conn: sqlite3.Connection) -> None:
    """Two repositories in realm 1 and three collections, plus realm 2."""
    ids = reference_ids(conn)
    repository_type = ids["repository_type"]
    collection_type = ids["collection_type"]
    treatment_type = ids["treatment_type"]
    jurisdiction = ids["jurisdiction"]

    conn.execute(
        "INSERT INTO Repository (RepositoryID, RepositoryName, RepositoryTypeID, RealmID, "
        "CIID) "
        "VALUES (1, 'CRMAU', ?, 1, '1001')",
        (repository_type,),
    )
    conn.execute(
        "INSERT INTO Repository (RepositoryID, RepositoryName, RepositoryTypeID, RealmID, "
        "CIID) "
        "VALUES (2, 'OTHER', ?, 1, '1002')",
        (repository_type,),
    )
    conn.execute(
        "INSERT INTO Repository (RepositoryID, RepositoryName, RepositoryTypeID, RealmID, "
        "CIID) "
        "VALUES (9, 'INVSYS', ?, 2, '2001')",
        (repository_type,),
    )

    for collection_id, repository_id, name, script, custodian_id, custodian_name in (
        (10, 1, "sales_order", "candidate_a", "CUST-101", "Alex Custodian"),
        (20, 2, "other_entry", "candidate_b", "CUST-101", "Alex Custodian"),
        (30, 1, "no_script", None, "CUST-201", "Taylor Custodian"),
        (50, 9, "invoice_history", "candidate_billing_inv", "CUST-201", "Taylor Custodian"),
    ):
        conn.execute(
            "INSERT INTO Collection (CollectionID, RepositoryID, CollectionName, "
            "CollectionTypeID, JurisdictionID, TreatmentTypeID, "
            "DataCustodianID, DataCustodianName, TreatmentCandidateScript) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (collection_id, repository_id, name, collection_type, jurisdiction,
             treatment_type, custodian_id, custodian_name, script),
        )


@pytest.fixture
def store(tmp_path):
    """An initialised store with realms, repositories, collections and targets."""
    store = SqliteAzraelStore(tmp_path / "stage.db")
    store.initialise()

    with store.connect() as conn:
        conn.execute(REALM_SQL)
        conn.execute(OTHER_REALM_SQL)
        seed_reference_entities(conn)
        conn.commit()
        for target_id in ("VALID_1", "EXCLUDED_1", "ACC-123456"):
            conn.execute(
                "INSERT OR IGNORE INTO Target (TargetID, Name) VALUES (?, ?)",
                (target_id, f"Name {target_id}"),
            )
        conn.execute(
            "INSERT OR IGNORE INTO ExcludedTargets ("
            "TargetID, Name, Reason, DataCustodianID, DataCustodianName, CreatedDate) "
            "VALUES ('EXCLUDED_1', 'Name EXCLUDED_1', 'Legal Hold', 'CUST-101', "
            "'Alex Custodian', '2026-01-01')"
        )
        conn.commit()

    return store


def staged_target_ids(store: SqliteAzraelStore) -> list[str]:
    with store.connect() as conn:
        rows = conn.execute(
            "SELECT TargetID FROM CandidateStage ORDER BY TargetID"
        ).fetchall()
    return [row[0] for row in rows]


def test_clear_stage_empties_both_stage_tables(store):
    """Both tables are populated first, so neither zero-count is trivially true."""
    with store.connect() as conn:
        event_type_id = conn.execute(
            """
            INSERT INTO EventType (CollectionID, EventTypeName)
            VALUES (10, 'OrderEvent')
            """
        ).lastrowid
        conn.commit()

    store.stage_candidates(
        [candidate_row("ACC-123456", collection_id=10)],
        realm_id=1,
        stage_run_id="test-run",
    )
    assert staged_target_ids(store) == ["ACC-123456"]

    store.save_events(
        [
            {
                "TargetID": "ACC-123456",
                "Name": "Name1",
                "EventTypeID": event_type_id,
                "SourceOfCollection": "S1",
                "SourceCollectionKey": "K1",
                "SourceCollectionDate": "2026-01-01",
                "QueryDate": "2026-01-02",
            }
        ]
    )

    with store.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM CandidateStage").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM EventStage").fetchone()[0] == 1

    store.clear_stage()

    with store.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM CandidateStage").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM EventStage").fetchone()[0] == 0


def test_stage_candidates_excludes_excluded_targets(store):
    store.stage_candidates(
        [
            candidate_row(" VALID_1 ", collection_id=10),
            candidate_row("EXCLUDED_1", collection_id=10),
        ],
        realm_id=1,
        stage_run_id="test-run",
    )

    assert staged_target_ids(store) == ["VALID_1"]


def test_stage_candidates_rejects_collection_from_other_repository(store):
    """Realm-scoped staging rejects mismatched RepositoryID/CollectionID pairs."""
    store.stage_candidates(
        [candidate_row("ACC-123456", repository_id=1, collection_id=20)],
        realm_id=1,
        stage_run_id="test-run",
    )

    assert staged_target_ids(store) == []


def test_stage_candidates_scopes_contexts_to_the_realm(store):
    """Candidate scripts are scoped by realm, and unscripted collections are skipped."""
    sales_scripts = [script for script, _ in store.get_candidate_contexts(1)]
    billing_scripts = [script for script, _ in store.get_candidate_contexts(2)]

    assert sorted(sales_scripts) == ["candidate_a", "candidate_b"]
    assert billing_scripts == ["candidate_billing_inv"]


def test_staged_target_ids_are_deduplicated_and_realm_scoped(store):
    store.stage_candidates(
        [
            candidate_row("ACC-123456", collection_id=10),
            candidate_row("ACC-123456", collection_id=30),
        ],
        realm_id=1,
        stage_run_id="test-run",
    )

    assert store.get_staged_target_ids(1, "test-run") == ["ACC-123456"]
    assert store.get_staged_target_ids(2, "test-run") == []


def test_stage_candidates_requires_a_live_collection_row(store):
    """Staging a collection that is not configured for the realm stages nothing."""
    store.stage_candidates(
        [candidate_row("ACC-123456", collection_id=999)],
        realm_id=1,
        stage_run_id="test-run",
    )

    assert staged_target_ids(store) == []


def test_treat_returns_empty_for_stale_stage_run_id(store):
    """A treat() call with a stage_run_id that doesn't match any staged rows returns empty results."""
    from azrael.core.pipeline import AzraelPipeline

    store.stage_candidates(
        [candidate_row("ACC-123456", collection_id=10)],
        realm_id=1,
        stage_run_id="run-a",
    )

    pipeline = AzraelPipeline(store, rules=[])

    ids = store.get_staged_target_ids(1, "run-b")
    assert ids == []

    recorded, skipped, not_treated, failed, _failed_scripts = pipeline.treat(
        realm_id=1, stage_run_id="run-b"
    )
    assert recorded == []
    assert skipped == []
    assert not_treated == []
    assert failed == []
    assert _failed_scripts == []


def test_treat_requires_stage_run_id(store):
    """A treat() call without a stage_run_id raises ValueError."""
    from azrael.core.pipeline import AzraelPipeline

    pipeline = AzraelPipeline(store, rules=[])

    with pytest.raises(ValueError, match="stage_run_id is required"):
        pipeline.treat(realm_id=1, stage_run_id="")


def test_stage_run_id_is_unique_per_stage_call(store):
    """Different stage_run_ids produce isolated candidate sets."""
    store.stage_candidates(
        [candidate_row("ACC-123456", collection_id=10)],
        realm_id=1,
        stage_run_id="run-1",
    )
    store.stage_candidates(
        [candidate_row("VALID_1", collection_id=10)],
        realm_id=1,
        stage_run_id="run-2",
    )
    assert store.get_staged_target_ids(1, "run-1") == ["ACC-123456"]
    assert store.get_staged_target_ids(1, "run-2") == ["VALID_1"]
    assert store.get_staged_target_ids(1, "run-3") == []


# ----------------------------------------------------------------------
# Target rows implied by candidate batches (FK_CandidateStage_Target)
# ----------------------------------------------------------------------


def target_names(store: SqliteAzraelStore) -> dict[str, str]:
    with store.connect() as conn:
        rows = conn.execute("SELECT TargetID, Name FROM Target ORDER BY TargetID").fetchall()
    return {row[0]: row[1] for row in rows}


def test_stage_candidates_creates_targets_it_has_not_seen(store):
    """A brand-new TargetID is upserted, so staging never dies on the FK."""
    store.stage_candidates(
        [candidate_row("NEW_TARGET", collection_id=10)],
        realm_id=1,
        stage_run_id="test-run",
    )

    assert staged_target_ids(store) == ["NEW_TARGET"]
    assert target_names(store)["NEW_TARGET"] == "NEW_TARGET"


def test_stage_candidates_surfaces_new_targets_beyond_the_eligible_set(store):
    """One unknown TargetID no longer aborts the whole staging batch."""
    store.stage_candidates(
        [
            candidate_row("ACC-123456", collection_id=10),
            candidate_row("ANOTHER_NEW", collection_id=10),
            candidate_row(" VALID_1 ", collection_id=10),
        ],
        realm_id=1,
        stage_run_id="test-run",
    )

    assert staged_target_ids(store) == ["ACC-123456", "ANOTHER_NEW", "VALID_1"]


def test_stage_candidates_keeps_known_target_names(store):
    """Candidate rows carrying no Name must not clobber a known Target.Name."""
    known = target_names(store)["ACC-123456"]

    store.stage_candidates(
        [candidate_row("ACC-123456", collection_id=10)],
        realm_id=1,
        stage_run_id="test-run",
    )

    assert target_names(store)["ACC-123456"] == known


def test_stage_candidates_uses_a_supplied_name(store):
    """A candidate row that carries a Name persists it as the Target name."""
    store.stage_candidates(
        [candidate_row("NEW_NAMED", collection_id=10, Name="  New Name ")],
        realm_id=1,
        stage_run_id="test-run",
    )

    assert target_names(store)["NEW_NAMED"] == "New Name"


def test_stage_candidates_skips_blank_target_ids(store, caplog):
    """A blank TargetID is dropped, so no empty-string Target row is created."""
    with caplog.at_level(logging.WARNING):
        store.stage_candidates(
            [candidate_row("   ", collection_id=10)],
            realm_id=1,
            stage_run_id="test-run",
        )

    assert staged_target_ids(store) == []
    assert "" not in target_names(store)
    assert "blank TargetID" in caplog.text


def test_stage_candidates_drops_duplicate_pk_quadruples(store, caplog):
    """A repeated PK quadruple is dropped with a warning instead of killing the batch."""
    rows = [
        candidate_row("ACC-123456", collection_id=10, SourceQueryKey="first"),
        candidate_row("ACC-123456", collection_id=10, SourceQueryKey="second"),
        candidate_row("VALID_1", collection_id=10),
    ]
    with caplog.at_level(logging.WARNING):
        store.stage_candidates(rows, realm_id=1, stage_run_id="test-run")

    assert staged_target_ids(store) == ["ACC-123456", "VALID_1"]
    assert "duplicate" in caplog.text
    with store.connect() as conn:
        key = conn.execute(
            "SELECT SourceQueryKey FROM CandidateStage WHERE TargetID = 'ACC-123456'"
        ).fetchone()[0]
    assert key == "first"


def test_stage_candidates_dedup_collapses_int_equivalent_ids(store):
    """Numeric-affinity equivalents (1, 1.0 and "1") are one key, so the repeat is dropped."""
    store.stage_candidates(
        [
            candidate_row("ACC-123456", collection_id=10),
            candidate_row("ACC-123456", collection_id="10", JurisdictionID=1.0),
        ],
        realm_id=1,
        stage_run_id="test-run",
    )

    assert staged_target_ids(store) == ["ACC-123456"]


def test_stage_candidates_skips_jurisdiction_mismatch(store):
    """A row whose JurisdictionID is not the collection's own is skipped, not staged."""
    with store.connect() as conn:
        nz_id = conn.execute(
            "SELECT JurisdictionID FROM Jurisdiction WHERE JurisdictionName = 'NZ'"
        ).fetchone()[0]

    store.stage_candidates(
        [
            candidate_row("ACC-123456", collection_id=10),
            candidate_row("VALID_1", collection_id=10, JurisdictionID=nz_id),
        ],
        realm_id=1,
        stage_run_id="test-run",
    )

    assert staged_target_ids(store) == ["ACC-123456"]


def test_stage_candidates_names_config_mismatched_rows(store, caplog):
    """A row whose IDs do not match config is dropped with a named warning."""
    with caplog.at_level(logging.WARNING):
        store.stage_candidates(
            [candidate_row("ACC-123456", repository_id=1, collection_id=20)],
            realm_id=1,
            stage_run_id="test-run",
        )

    assert staged_target_ids(store) == []
    assert "do not match config" in caplog.text
    assert "CollectionID=20" in caplog.text


def test_clear_stage_logs_what_was_cleared(store, caplog):
    """Truncation is announced at INFO so the run log records it."""
    with caplog.at_level(logging.INFO, logger="azrael.sqlite.store"):
        store.clear_stage(realm_id=1)

    assert "Cleared staging tables" in caplog.text
    assert "RealmID=1" in caplog.text


def test_stage_candidates_logs_success_count(store, caplog):
    """A successful staging batch reports its row count at DEBUG."""
    with caplog.at_level(logging.DEBUG, logger="azrael.sqlite.store"):
        store.stage_candidates(
            [candidate_row("ACC-123456", collection_id=10)],
            realm_id=1,
            stage_run_id="test-run",
        )

    assert (
        "Staged 1 candidate row(s) for RealmID=1 stage_run_id=test-run."
        in caplog.text
    )


def test_save_header_rows_logs_capture_size(store, caplog):
    """The header UDF capture size is logged at INFO (BR-12 audit trail)."""
    with caplog.at_level(logging.INFO, logger="azrael.sqlite.store"):
        store.save_header_rows(
            1,
            "test-run",
            [
                {"TargetID": "ACC-123456", "UDF_01": "audit"},
                {"TargetID": "  ", "UDF_01": "skipped"},
            ],
        )

    assert "Captured 1 header UDF row(s)" in caplog.text
    assert "RealmID=1" in caplog.text


def test_record_treatment_batch_logs_counts(store, caplog):
    """The recorded/skipped split of a treatment batch is logged at DEBUG."""
    store.stage_candidates(
        [candidate_row("ACC-123456", collection_id=10)],
        realm_id=1,
        stage_run_id="test-run",
    )

    with caplog.at_level(logging.DEBUG, logger="azrael.sqlite.store"):
        result = store.record_treatment_batch(
            realm_id=1,
            header_udfs=[{"TargetID": "ACC-123456", "UDF_01": "audit"}],
            treated_keys=[("ACC-123456", 10)],
            stage_run_id="test-run",
        )

    assert result.recorded_target_ids == ["ACC-123456"]
    assert (
        "Recorded treatment batch for RealmID=1 stage_run_id=test-run: "
        "1 recorded, 0 skipped." in caplog.text
    )
