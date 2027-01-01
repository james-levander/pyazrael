import sqlite3
from pathlib import Path

import pytest
from azrael.sqlite.config import (
    get_collection_type,
    get_jurisdiction,
    get_or_create_collection,
    get_treatment_type,
)
from azrael.sqlite.store import SqliteAzraelStore

# IDs the fixture seeds at fixed positions, so tests name them instead of
# inventing IDs that the real schema's foreign keys would reject.
COLLECTION_TYPE_A = 1
COLLECTION_TYPE_B = 2
TREATMENT_TYPE_1 = 1
TREATMENT_TYPE_2 = 2
JURISDICTION_REGION_1 = 1
JURISDICTION_REGION_2 = 2
REPOSITORY_ONE = 1
REPOSITORY_TWO = 2


@pytest.fixture
def db_conn():
    """An in-memory database built from the *shipped* schema DDL.

    The schema is read from the package resource instead of being re-typed here:
    a hand-rolled copy dropped ``Collection.CollectionName``'s NOT NULL and let a
    test assert that a blank collection name is stored as NULL, which the real
    schema rejects. The store instance is only a handle on that resource (its
    path is never touched); foreign keys stay enforced, as the shipped script
    ends with ``PRAGMA foreign_keys = ON``, so the fixture also seeds the
    Realm/Repository rows the Collection foreign keys require.
    """
    store = SqliteAzraelStore(Path(":memory:"))
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(store.schema_sql())
    conn.execute("PRAGMA foreign_keys = ON;")

    # Seed Reference Data plus the Realm/Repository rows Collection FKs require.
    conn.executescript("""
    INSERT INTO CollectionType (CollectionTypeName) VALUES ('Type A'), ('Type B');

    INSERT INTO TreatmentType (TreatmentTypeName) VALUES ('Treatment 1'), ('Treatment 2');

    INSERT INTO Jurisdiction (JurisdictionName) VALUES ('Region 1'), ('Region 2');

    INSERT INTO RepositoryType (RepositoryTypeName) VALUES ('SOR');

    INSERT INTO Realm (RealmName, RealmHeaderScript)
    VALUES ('Test Realm', 'realm_header');

    INSERT INTO Repository (
        RepositoryID,
        RepositoryName,
        RepositoryTypeID,
        RealmID,
        CIID
    )
    VALUES
        (1, 'Repository 1', 1, 1, '744'),
        (2, 'Repository 2', 1, 1, '744');
    """)
    conn.commit()

    yield conn
    conn.close()


def test_get_collection_type_success(db_conn):
    result = get_collection_type(db_conn, "Type A")
    assert result == COLLECTION_TYPE_A


def test_get_collection_type_not_found(db_conn):
    result = get_collection_type(db_conn, "NonExistent")
    assert result is None


def test_get_treatment_type_success(db_conn):
    result = get_treatment_type(db_conn, "Treatment 1")
    assert result == TREATMENT_TYPE_1


def test_get_treatment_type_not_found(db_conn):
    result = get_treatment_type(db_conn, "NonExistent")
    assert result is None


def test_get_jurisdiction_success(db_conn):
    result = get_jurisdiction(db_conn, "Region 1")
    assert result == JURISDICTION_REGION_1


def test_get_jurisdiction_not_found(db_conn):
    result = get_jurisdiction(db_conn, "NonExistent")
    assert result is None


def test_get_or_create_collection_new(db_conn):
    # Test creating a new collection
    new_id = get_or_create_collection(
        conn=db_conn,
        repository_id=REPOSITORY_ONE,
        collection_name="New Collection",
        collection_type_id=COLLECTION_TYPE_A,
        treatment_type_id=TREATMENT_TYPE_1,
        jurisdiction_id=JURISDICTION_REGION_1,
        data_custodian_id="CUST-202",
        data_custodian_name="Jordan Custodian",
        treatment_candidate_script="echo 'hello'",
    )
    assert new_id == 1

    # Verify it was actually inserted
    cursor = db_conn.execute(
        "SELECT * FROM Collection WHERE CollectionName = 'New Collection'"
    )
    row = cursor.fetchone()
    assert row is not None
    assert row["RepositoryID"] == REPOSITORY_ONE
    assert row["TreatmentCandidateScript"] == "echo 'hello'"


def test_get_or_create_collection_existing(db_conn):
    # Create initial
    first_id = get_or_create_collection(
        conn=db_conn,
        repository_id=REPOSITORY_ONE,
        collection_name="Existing Collection",
        collection_type_id=COLLECTION_TYPE_A,
        treatment_type_id=TREATMENT_TYPE_1,
        jurisdiction_id=JURISDICTION_REGION_1,
        data_custodian_id="CUST-202",
        data_custodian_name="Jordan Custodian",
        treatment_candidate_script=None,
    )

    # Try to "create" again with same parameters
    second_id = get_or_create_collection(
        conn=db_conn,
        repository_id=REPOSITORY_ONE,
        collection_name="Existing Collection",
        collection_type_id=COLLECTION_TYPE_A,
        treatment_type_id=TREATMENT_TYPE_1,
        jurisdiction_id=JURISDICTION_REGION_1,
        data_custodian_id="CUST-202",
        data_custodian_name="Jordan Custodian",
        treatment_candidate_script=None,
    )

    assert first_id == second_id
    assert second_id == 1


def test_get_or_create_collection_rejects_blank_name(db_conn):
    """A blank collection name is a config error, never a storable value.

    ``Collection.CollectionName`` is NOT NULL in the shipped schema, so
    ``null_if_blank`` cannot turn a missing name into a row: the insert raises.
    Nothing reaches this point from config seeding, because
    ``validate_app_config`` treats ``CollectionName`` as mandatory; this test
    pins the schema-level contract so the helper is never relied on to invent a
    name for an unnamed collection.
    """
    with pytest.raises(sqlite3.IntegrityError, match="Collection.CollectionName"):
        get_or_create_collection(
            conn=db_conn,
            repository_id=REPOSITORY_ONE,
            collection_name="   ",
            collection_type_id=COLLECTION_TYPE_A,
            treatment_type_id=TREATMENT_TYPE_1,
            jurisdiction_id=JURISDICTION_REGION_1,
            data_custodian_id="CUST-202",
            data_custodian_name="Jordan Custodian",
            treatment_candidate_script="echo 'hello'",
        )

    assert db_conn.execute("SELECT COUNT(*) AS N FROM Collection").fetchone()["N"] == 0


def test_get_or_create_collection_stores_blank_scripts_as_null(db_conn):
    """The nullable script columns normalise blanks; the name column may not."""
    new_id = get_or_create_collection(
        conn=db_conn,
        repository_id=REPOSITORY_ONE,
        collection_name="Scripts Optional",
        collection_type_id=COLLECTION_TYPE_A,
        treatment_type_id=TREATMENT_TYPE_1,
        jurisdiction_id=JURISDICTION_REGION_1,
        data_custodian_id="CUST-202",
        data_custodian_name="Jordan Custodian",
        treatment_candidate_script=" ",
        treatment_script="",
    )

    row = db_conn.execute(
        "SELECT * FROM Collection WHERE CollectionID = ?", (new_id,)
    ).fetchone()
    assert row["CollectionName"] == "Scripts Optional"
    assert row["TreatmentCandidateScript"] is None
    assert row["TreatmentScript"] is None


def test_get_or_create_collection_updates_config_on_reload(db_conn):
    """Edits to a collection's config must take effect without --recreate-db."""
    first_id = get_or_create_collection(
        conn=db_conn,
        repository_id=REPOSITORY_ONE,
        collection_name="sales_order",
        collection_type_id=COLLECTION_TYPE_A,
        treatment_type_id=TREATMENT_TYPE_1,
        jurisdiction_id=JURISDICTION_REGION_1,
        data_custodian_id="CUST-202",
        data_custodian_name="Jordan Custodian",
        treatment_candidate_script="old_candidate",
        treatment_script=None,
    )

    same_id = get_or_create_collection(
        conn=db_conn,
        repository_id=REPOSITORY_ONE,
        collection_name="sales_order",
        collection_type_id=COLLECTION_TYPE_B,
        treatment_type_id=TREATMENT_TYPE_2,
        jurisdiction_id=JURISDICTION_REGION_2,
        data_custodian_id="CUST-202",
        data_custodian_name="Jordan Custodian",
        treatment_candidate_script="new_candidate",
        treatment_script="purge_crmau_sales_order",
    )

    assert same_id == first_id

    row = db_conn.execute(
        "SELECT * FROM Collection WHERE CollectionID = ?", (same_id,)
    ).fetchone()
    assert row["CollectionTypeID"] == COLLECTION_TYPE_B
    assert row["TreatmentTypeID"] == TREATMENT_TYPE_2
    assert row["JurisdictionID"] == JURISDICTION_REGION_2
    assert row["TreatmentCandidateScript"] == "new_candidate"
    assert row["TreatmentScript"] == "purge_crmau_sales_order"


def test_get_or_create_collection_blank_custodian_is_rejected(db_conn):
    """The custodian moved to Collection and stays NOT NULL: blanks must not store."""
    for blank_field in ("data_custodian_id", "data_custodian_name"):
        kwargs = {
            "conn": db_conn,
            "repository_id": REPOSITORY_ONE,
            "collection_name": f"coll_{blank_field}",
            "collection_type_id": COLLECTION_TYPE_A,
            "treatment_type_id": TREATMENT_TYPE_1,
            "jurisdiction_id": JURISDICTION_REGION_1,
            "data_custodian_id": "CUST-202",
            "data_custodian_name": "Jordan Custodian",
            "treatment_candidate_script": "echo 'hello'",
            blank_field: " ",
        }
        with pytest.raises(sqlite3.IntegrityError):
            get_or_create_collection(**kwargs)

    assert db_conn.execute("SELECT COUNT(*) AS N FROM Collection").fetchone()["N"] == 0


def test_get_or_create_collection_updates_custodian_on_reload(db_conn):
    """The custodian is a mutable collection attribute, updated like the scripts."""
    first_id = get_or_create_collection(
        conn=db_conn,
        repository_id=REPOSITORY_ONE,
        collection_name="sales_order",
        collection_type_id=COLLECTION_TYPE_A,
        treatment_type_id=TREATMENT_TYPE_1,
        jurisdiction_id=JURISDICTION_REGION_1,
        data_custodian_id="CUST-202",
        data_custodian_name="Jordan Custodian",
        treatment_candidate_script="old_candidate",
    )

    same_id = get_or_create_collection(
        conn=db_conn,
        repository_id=REPOSITORY_ONE,
        collection_name="sales_order",
        collection_type_id=COLLECTION_TYPE_A,
        treatment_type_id=TREATMENT_TYPE_1,
        jurisdiction_id=JURISDICTION_REGION_1,
        data_custodian_id="CUST-101",
        data_custodian_name="Alex Custodian",
        treatment_candidate_script="old_candidate",
    )

    assert same_id == first_id
    row = db_conn.execute(
        "SELECT * FROM Collection WHERE CollectionID = ?", (same_id,)
    ).fetchone()
    assert row["DataCustodianID"] == "CUST-101"
    assert row["DataCustodianName"] == "Alex Custodian"


def test_same_repository_collections_may_have_different_custodians(db_conn):
    """The feature this refactor exists for: one repository, two custodians."""
    first_id = get_or_create_collection(
        conn=db_conn,
        repository_id=REPOSITORY_ONE,
        collection_name="approved_by_alex",
        collection_type_id=COLLECTION_TYPE_A,
        treatment_type_id=TREATMENT_TYPE_1,
        jurisdiction_id=JURISDICTION_REGION_1,
        data_custodian_id="CUST-101",
        data_custodian_name="Alex Custodian",
        treatment_candidate_script="a",
    )
    second_id = get_or_create_collection(
        conn=db_conn,
        repository_id=REPOSITORY_ONE,
        collection_name="approved_by_sam",
        collection_type_id=COLLECTION_TYPE_A,
        treatment_type_id=TREATMENT_TYPE_1,
        jurisdiction_id=JURISDICTION_REGION_1,
        data_custodian_id="CUST-102",
        data_custodian_name="Sam Custodian",
        treatment_candidate_script="b",
    )

    rows = db_conn.execute(
        "SELECT CollectionName, DataCustodianID FROM Collection ORDER BY CollectionID"
    ).fetchall()
    assert [(r["CollectionName"], r["DataCustodianID"]) for r in rows] == [
        ("approved_by_alex", "CUST-101"),
        ("approved_by_sam", "CUST-102"),
    ]
    assert (first_id, second_id) == (1, 2)


def test_get_or_create_collection_blank_script_clears_value(db_conn):
    """Blank script columns in config clear the stored value (full-sync semantics)."""
    collection_id = get_or_create_collection(
        conn=db_conn,
        repository_id=REPOSITORY_ONE,
        collection_name="sales_order",
        collection_type_id=COLLECTION_TYPE_A,
        treatment_type_id=TREATMENT_TYPE_1,
        jurisdiction_id=JURISDICTION_REGION_1,
        data_custodian_id="CUST-202",
        data_custodian_name="Jordan Custodian",
        treatment_candidate_script="old_candidate",
        treatment_script="purge_crmau_sales_order",
    )

    get_or_create_collection(
        conn=db_conn,
        repository_id=REPOSITORY_ONE,
        collection_name="sales_order",
        collection_type_id=COLLECTION_TYPE_A,
        treatment_type_id=TREATMENT_TYPE_1,
        jurisdiction_id=JURISDICTION_REGION_1,
        data_custodian_id="CUST-202",
        data_custodian_name="Jordan Custodian",
        treatment_candidate_script="   ",
        treatment_script="",
    )

    row = db_conn.execute(
        "SELECT * FROM Collection WHERE CollectionID = ?", (collection_id,)
    ).fetchone()
    assert row["TreatmentCandidateScript"] is None
    assert row["TreatmentScript"] is None


def test_get_or_create_collection_same_name_different_repository(db_conn):
    """Collection lookup is scoped by RepositoryID, so names must not collide."""
    repo_one = get_or_create_collection(
        conn=db_conn,
        repository_id=REPOSITORY_ONE,
        collection_name="shared_name",
        collection_type_id=COLLECTION_TYPE_A,
        treatment_type_id=TREATMENT_TYPE_1,
        jurisdiction_id=JURISDICTION_REGION_1,
        data_custodian_id="CUST-202",
        data_custodian_name="Jordan Custodian",
        treatment_candidate_script="a",
    )
    repo_two = get_or_create_collection(
        conn=db_conn,
        repository_id=REPOSITORY_TWO,
        collection_name="shared_name",
        collection_type_id=COLLECTION_TYPE_A,
        treatment_type_id=TREATMENT_TYPE_1,
        jurisdiction_id=JURISDICTION_REGION_1,
        data_custodian_id="CUST-202",
        data_custodian_name="Jordan Custodian",
        treatment_candidate_script="b",
    )

    assert repo_one == 1
    assert repo_two == 2
