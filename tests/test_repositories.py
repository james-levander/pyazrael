"""Tests for the Realm/Repository/RepositoryType config seeding helpers."""

import sqlite3
from collections.abc import Iterator

import pytest
from azrael.sqlite.config import (
    get_or_create_realm,
    get_or_create_repository,
    get_repository_type,
)
from azrael.sqlite.store import SqliteAzraelStore


@pytest.fixture
def db_conn(tmp_path) -> Iterator[sqlite3.Connection]:
    """An in-memory connection with the packaged schema and reference seed applied."""
    store = SqliteAzraelStore(tmp_path / "unused.db")
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.executescript(store.schema_sql())
    conn.executescript(store.reference_seed_sql())
    try:
        yield conn
    finally:
        conn.close()


def test_get_or_create_realm(db_conn):
    realm_id = get_or_create_realm(db_conn, "BILLING", "find_billing_header")
    assert realm_id == 1

    row = db_conn.execute(
        "SELECT RealmName, RealmHeaderScript FROM Realm WHERE RealmID = ?",
        (realm_id,),
    ).fetchone()
    assert row["RealmName"] == "BILLING"
    assert row["RealmHeaderScript"] == "find_billing_header"

    same_id = get_or_create_realm(db_conn, "  BILLING  ", "updated_billing_header")
    assert same_id == 1

    updated_row = db_conn.execute(
        "SELECT RealmHeaderScript FROM Realm WHERE RealmID = ?",
        (realm_id,),
    ).fetchone()
    assert updated_row["RealmHeaderScript"] == "updated_billing_header"

    with pytest.raises(sqlite3.IntegrityError):
        get_or_create_realm(db_conn, "BILLING", "   ")


def test_get_repository_type(db_conn):
    type_id = get_repository_type(db_conn, "SOR")
    assert type_id is not None
    assert type_id == 1

    assert get_repository_type(db_conn, "Build") is None


def test_get_or_create_repository(db_conn):
    realm_id = get_or_create_realm(db_conn, "Prod", "find_prod_header")
    repository_type_id = get_repository_type(db_conn, "SOR")

    repo_id = get_or_create_repository(
        db_conn,
        repository_name="Repo1",
        repository_description="Desc1",
        realm_id=realm_id,
        repository_type_id=repository_type_id,
        ciid="CI-001",
        data_custodian_id="DC-001",
        data_custodian_name="Custodian1",
    )
    assert repo_id == 1

    repo_id_again = get_or_create_repository(
        db_conn,
        repository_name="Repo1",
        repository_description="Different Description",
        realm_id=realm_id,
        repository_type_id=repository_type_id,
        ciid="CI-002",
        data_custodian_id="DC-002",
        data_custodian_name="Custodian2",
    )
    assert repo_id_again == 1

    row = db_conn.execute(
        "SELECT RepositoryDescription, CIID, DataCustodianID, DataCustodianName FROM Repository WHERE RepositoryID=1"
    ).fetchone()
    assert row["RepositoryDescription"] == "Different Description"
    assert row["CIID"] == "CI-002"
    assert row["DataCustodianID"] == "DC-002"
    assert row["DataCustodianName"] == "Custodian2"


def test_get_or_create_repository_blank_optional_field_normalises_to_null(db_conn):
    """A blank RepositoryDescription (a nullable column) normalises to NULL."""
    realm_id = get_or_create_realm(db_conn, "Prod", "find_prod_header")
    repository_type_id = get_repository_type(db_conn, "SOR")

    repo_id = get_or_create_repository(
        db_conn,
        repository_name="Repo1",
        repository_description="",
        realm_id=realm_id,
        repository_type_id=repository_type_id,
        ciid="CI-001",
        data_custodian_id="DC-001",
        data_custodian_name="Custodian1",
    )

    assert repo_id == 1
    row = db_conn.execute("SELECT * FROM Repository WHERE RepositoryID=1").fetchone()
    assert row["RepositoryName"] == "Repo1"
    assert row["RepositoryDescription"] is None
    assert row["CIID"] == "CI-001"
    assert row["DataCustodianID"] == "DC-001"
    assert row["DataCustodianName"] == "Custodian1"


def test_get_or_create_repository_blank_mandatory_field_is_rejected(db_conn):
    """CIID, DataCustodianID and DataCustodianName are NOT NULL in production."""
    realm_id = get_or_create_realm(db_conn, "Prod", "find_prod_header")
    repository_type_id = get_repository_type(db_conn, "SOR")

    for blank_field in ("ciid", "data_custodian_id", "data_custodian_name"):
        kwargs = {
            "repository_name": "Repo1",
            "repository_description": "Desc1",
            "realm_id": realm_id,
            "repository_type_id": repository_type_id,
            "ciid": "CI-001",
            "data_custodian_id": "DC-001",
            "data_custodian_name": "Custodian1",
            blank_field: " ",
        }
        with pytest.raises(sqlite3.IntegrityError):
            get_or_create_repository(db_conn, **kwargs)

    assert db_conn.execute("SELECT COUNT(*) FROM Repository").fetchone()[0] == 0


def test_get_or_create_repository_rejects_blank_name(db_conn):
    """RepositoryName is NOT NULL in production, so a blank name must not create a row."""
    realm_id = get_or_create_realm(db_conn, "Prod", "find_prod_header")
    repository_type_id = get_repository_type(db_conn, "SOR")

    with pytest.raises(sqlite3.IntegrityError):
        get_or_create_repository(
            db_conn,
            repository_name=" ",
            repository_description="Desc1",
            realm_id=realm_id,
            repository_type_id=repository_type_id,
            ciid="CI-001",
            data_custodian_id="DC-001",
            data_custodian_name="Custodian1",
        )

    assert db_conn.execute("SELECT COUNT(*) FROM Repository").fetchone()[0] == 0


def test_same_repository_name_in_different_realms_creates_two_rows(db_conn):
    """A repository name may exist once per realm; the second realm must not steal the row."""
    billing_realm_id = get_or_create_realm(db_conn, "BILLING", "find_billing_header")
    sales_realm_id = get_or_create_realm(db_conn, "SALES", "find_sales_header")
    repository_type_id = get_repository_type(db_conn, "SOR")

    billing_repo_id = get_or_create_repository(
        db_conn,
        repository_name="INVSYS",
        repository_description="Legacy Invoicing System",
        realm_id=billing_realm_id,
        repository_type_id=repository_type_id,
        ciid="1001",
        data_custodian_id="CUST-101",
        data_custodian_name="Alex Custodian",
    )
    sales_repo_id = get_or_create_repository(
        db_conn,
        repository_name="INVSYS",
        repository_description="Legacy Invoicing System",
        realm_id=sales_realm_id,
        repository_type_id=repository_type_id,
        ciid="2001",
        data_custodian_id="CUST-201",
        data_custodian_name="Taylor Custodian",
    )

    assert billing_repo_id != sales_repo_id

    get_or_create_repository(
        db_conn,
        repository_name="INVSYS",
        repository_description="Renamed for BILLING",
        realm_id=billing_realm_id,
        repository_type_id=repository_type_id,
        ciid="1001",
        data_custodian_id="CUST-101",
        data_custodian_name="Alex Custodian",
    )

    by_realm = {
        row["RealmID"]: dict(row)
        for row in db_conn.execute("SELECT * FROM Repository")
    }
    assert set(by_realm) == {billing_realm_id, sales_realm_id}
    assert by_realm[billing_realm_id]["RepositoryDescription"] == "Renamed for BILLING"
    assert by_realm[sales_realm_id]["RepositoryDescription"] == "Legacy Invoicing System"
    assert by_realm[sales_realm_id]["DataCustodianName"] == "Taylor Custodian"
