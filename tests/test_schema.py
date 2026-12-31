"""Schema and reference-data smoke tests.

The DDL and seed DML are packaged resources read through
``SqliteAzraelStore.schema_sql()`` / ``reference_seed_sql()``, so these
assertions exercise exactly what a wheel install would apply.
"""

import sqlite3

import pytest
from azrael.sqlite.store import SqliteAzraelStore

EXPECTED_TABLES = [
    "ConfigEntryHistory",
    "Realm",
    "UserDefinedField",
    "RepositoryType",
    "Repository",
    "CollectionType",
    "Jurisdiction",
    "TreatmentType",
    "Collection",
    "EventType",
    "Target",
    "EventStage",
    "TargetAka",
    "ExcludedTargets",
    "TreatedTarget",
    "TreatmentSummary",
    "CandidateStage",
    "HeaderStage",
]


@pytest.fixture
def db_conn(tmp_path):
    """An in-memory connection with the packaged schema and reference data applied.

    The store is never connected to (only its packaged resources are read), and
    foreign keys are enabled explicitly so this fixture enforces the same FK
    contract as ``SqliteAzraelStore.connect`` and the other test fixtures,
    rather than silently differing from them.
    """
    store = SqliteAzraelStore(tmp_path / "schema_test.db")
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.executescript(store.schema_sql())
        conn.executescript(store.reference_seed_sql())
        conn.commit()
        yield conn
    finally:
        conn.close()


def test_schema_creation(db_conn):
    """Every table in the packaged DDL exists, and the expected list is complete.

    The membership check below verifies each expected table was created; the
    exhaustiveness check verifies no table was added to the DDL without being
    listed here. ``sqlite_sequence`` is auto-created for AUTOINCREMENT tables
    and is filtered out of the comparison.
    """
    cursor = db_conn.cursor()
    cursor.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name != 'sqlite_sequence';"
    )
    existing_tables = [row[0] for row in cursor.fetchall()]

    for table in EXPECTED_TABLES:
        assert table in existing_tables, f"Table '{table}' was not found in the database."

    missing_from_list = set(existing_tables) - set(EXPECTED_TABLES)
    assert not missing_from_list, (
        f"Schema defines tables not in EXPECTED_TABLES: {sorted(missing_from_list)}"
    )


def test_repository_ciid_has_text_affinity(db_conn):
    """CIID must not carry INTEGER affinity: it is seeded verbatim from the CSV.

    ``get_or_create_repository(ciid: str | None)`` writes the config CSV value
    through ``null_if_blank``, so an INTEGER column would coerce numeric-looking
    CIIDs ("2001") to ints while storing non-numeric ones ("CI-001") as TEXT in
    the very same column.
    """
    columns = {row[1]: row for row in db_conn.execute("PRAGMA table_info(Repository)")}
    ciid_type, ciid_notnull = columns["CIID"][2], columns["CIID"][3]

    assert ciid_type.upper() == "TEXT"
    assert ciid_notnull == 1, "CIID is a mandatory application-config field"

    db_conn.execute(
        """
        INSERT INTO Realm (RealmID, RealmName, RealmHeaderScript)
        VALUES (1, 'SALES', 'find_sales_header')
        """
    )
    db_conn.execute(
        """
        INSERT INTO Repository (
            RepositoryID, RepositoryName, RealmID, RepositoryTypeID, CIID,
            DataCustodianID, DataCustodianName
        )
        VALUES
            (1, 'CRMAU', 1, 1, '2001', 'CUST-201', 'Taylor Custodian'),
            (2, 'OTHER', 1, 1, 'CI-001', 'CUST-201', 'Taylor Custodian')
        """
    )

    stored = db_conn.execute(
        "SELECT CIID, typeof(CIID) FROM Repository ORDER BY RepositoryID"
    ).fetchall()

    assert stored == [("2001", "text"), ("CI-001", "text")]


def test_reference_data_exists(db_conn):
    """Basic reference data (jurisdictions) is loaded by the packaged seed data."""
    cursor = db_conn.cursor()
    cursor.execute("SELECT JurisdictionName FROM Jurisdiction")
    jurisdictions = [row[0] for row in cursor.fetchall()]

    assert "AU" in jurisdictions
    assert "NZ" in jurisdictions


def test_schema_sql_resolves_independently_of_cwd(tmp_path, monkeypatch):
    """Resources resolve regardless of working directory, as under a wheel install."""
    monkeypatch.chdir(tmp_path)
    store = SqliteAzraelStore(tmp_path / "cwd_independent.db")

    schema_sql = store.schema_sql()
    seed_sql = store.reference_seed_sql()

    assert "CREATE TABLE" in schema_sql
    assert "Jurisdiction" in seed_sql