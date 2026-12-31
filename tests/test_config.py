"""Application config validation, seeding and UDF reconciliation.

The legacy version of this file asserted on ``MagicMock`` call sequences from a
patched ``open_db``. Since every entry point now takes an explicit store and CSV
path, the same guarantees are checked against a real database instead.
"""

import sqlite3
from pathlib import Path

import pytest
from azrael.sqlite.config import (
    _run_in_chunks,
    recreate_database,
    reload_configuration,
    reload_user_defined_fields,
    validate_app_config,
)
from azrael.sqlite.store import SqliteAzraelStore
from conftest import write_csv

APP_CONFIG_HEADER = (
    "RealmName,RealmHeaderScript,RepositoryTypeName,RepositoryName,RepositoryDescription,"
    "CIID,DataCustodianID,DataCustodianName,CollectionName,CollectionTypeName,"
    "TreatmentTypeName,JurisdictionName,TreatmentCandidateScript,EventTypeName,"
    "EventTypeDescription,TargetEventScript\n"
)

UDF_HEADER = "RealmName,UDFID,UDFName\n"

EXCLUDES_HEADER = (
    "TargetID,Name,Reason,DataCustodianID,DataCustodianName,CreatedDate\n"
)

AKA_HEADER = (
    "TargetID1,TargetName1,TargetID2,TargetName2,"
    "DataCustodianID,DataCustodianName,CreatedDate\n"
)


def app_config_line(
    *,
    collection_name: str = "sales_order",
    collection_type_name: str = "Transaction Data",
    event_type_name: str = "last_order_date",
    target_event_script: str = "find_last_event_crmau_order",
) -> str:
    """Build one application config row matching ``APP_CONFIG_HEADER``."""
    return (
        "SALES,find_sales_header,SOR,CRMAU,Legacy CRM Australia,2001,CUST-201,Taylor Custodian,"
        f"{collection_name},{collection_type_name},Purge,AU,"
        f"find_candidate,{event_type_name},"
        "Date customer last placed an order,"
        f"{target_event_script}\n"
    )


def _query(store: SqliteAzraelStore, sql: str) -> list[dict]:
    with store.connect() as conn:
        return [dict(row) for row in conn.execute(sql).fetchall()]


def _udf_rows(store: SqliteAzraelStore) -> list[tuple[str, str]]:
    """Persisted UDF columns, ordered by UDFID for a deterministic comparison."""
    rows = _query(store, "SELECT UDFID, UDFName FROM UserDefinedField ORDER BY UDFID")
    return [(row["UDFID"], row["UDFName"]) for row in rows]


# ----------------------------------------------------------------------
# Reloading configuration
# ----------------------------------------------------------------------


def test_reload_configuration_creates_the_configured_entities(
    store: SqliteAzraelStore, tmp_path: Path
) -> None:
    """Seeding the app config CSV creates realm, repository, collection and event type."""
    csv_path = write_csv(tmp_path, "app_config.csv", APP_CONFIG_HEADER, app_config_line())

    reload_configuration(store, csv_path)

    assert [r["RealmName"] for r in _query(store, "SELECT RealmName FROM Realm")] == ["SALES"]
    assert [
        r["RepositoryName"] for r in _query(store, "SELECT RepositoryName FROM Repository")
    ] == ["CRMAU"]
    assert [
        r["CollectionName"] for r in _query(store, "SELECT CollectionName FROM Collection")
    ] == ["sales_order"]
    assert [
        (r["EventTypeName"], r["TargetEventScript"])
        for r in _query(store, "SELECT EventTypeName, TargetEventScript FROM EventType")
    ] == [("last_order_date", "find_last_event_crmau_order")]


def test_reload_configuration_is_idempotent(store: SqliteAzraelStore, tmp_path: Path) -> None:
    """Re-applying the same config does not duplicate entities."""
    csv_path = write_csv(tmp_path, "app_config.csv", APP_CONFIG_HEADER, app_config_line())

    reload_configuration(store, csv_path)
    reload_configuration(store, csv_path)

    assert _query(store, "SELECT EventTypeID FROM EventType")
    assert len(_query(store, "SELECT EventTypeID FROM EventType")) == 1


# ----------------------------------------------------------------------
# Validation
# ----------------------------------------------------------------------


def test_script_names_are_not_validated_against_the_filesystem(
    store: SqliteAzraelStore, tmp_path: Path
) -> None:
    """Script names resolve via the provider registry, so no filesystem probe happens.

    The legacy ``check_scripts`` flag was removed deliberately: the script may live
    in another distribution, so a path check here would reject valid configs.
    """
    csv_path = write_csv(
        tmp_path,
        "app_config.csv",
        APP_CONFIG_HEADER,
        app_config_line(target_event_script="definitely_not_on_disk"),
    )

    with store.connect() as conn:
        validate_app_config(conn, csv_path)  # must not raise


def test_validate_app_config_requires_event_type_name(
    store: SqliteAzraelStore, tmp_path: Path
) -> None:
    """A TargetEventScript with no EventTypeName would be validated then discarded."""
    csv_path = write_csv(
        tmp_path,
        "orphan_script.csv",
        APP_CONFIG_HEADER,
        app_config_line(event_type_name=""),
    )

    with store.connect() as conn, pytest.raises(ValueError, match="'EventTypeName' is missing"):
        validate_app_config(conn, csv_path)


def test_validate_app_config_rejects_unknown_reference_names(
    store: SqliteAzraelStore, tmp_path: Path
) -> None:
    """A RepositoryTypeName outside the seeded reference data is rejected."""
    csv_path = write_csv(
        tmp_path,
        "bad_type.csv",
        APP_CONFIG_HEADER,
        app_config_line().replace(",SOR,CRMAU,", ",NOT_A_TYPE,CRMAU,"),
    )

    with store.connect() as conn, pytest.raises(
        ValueError, match="does not exist in reference data"
    ):
        validate_app_config(conn, csv_path)


def test_validate_app_config_requires_mandatory_fields(
    store: SqliteAzraelStore, tmp_path: Path
) -> None:
    """A row missing RealmHeaderScript fails with a row-scoped message."""
    csv_path = write_csv(
        tmp_path,
        "missing_header.csv",
        APP_CONFIG_HEADER,
        app_config_line().replace("SALES,find_sales_header,", "SALES,,"),
    )

    with store.connect() as conn, pytest.raises(
        ValueError, match="Mandatory field 'RealmHeaderScript'"
    ):
        validate_app_config(conn, csv_path)


# ----------------------------------------------------------------------
# Full rebuild
# ----------------------------------------------------------------------


def test_recreate_database_seeds_every_config_csv(
    store: SqliteAzraelStore, tmp_path: Path
) -> None:
    """A rebuild applies the schema, reference data and all four config CSVs."""
    app_csv = write_csv(tmp_path, "app_config.csv", APP_CONFIG_HEADER, app_config_line())
    udf_csv = write_csv(tmp_path, "udf.csv", UDF_HEADER, "SALES,UDF_01,ValidCol\n")
    excludes_csv = write_csv(
        tmp_path,
        "excludes.csv",
        EXCLUDES_HEADER,
        "ACC-777666,Acme Holdings,Legal Hold,CUST-202,Jordan Custodian,2026-09-05\n",
    )
    aka_csv = write_csv(
        tmp_path,
        "aka.csv",
        AKA_HEADER,
        "ACC-777666,Acme Holdings,ACC-555555,Acme Holdings Ltd,"
        "CUST-202,Jordan Custodian,2026-09-06\n",
    )

    recreate_database(store, app_csv, udf_csv, excludes_csv, aka_csv)

    assert "ACC-777666" in store.get_excluded_target_ids()
    assert [(r.TargetID1, r.TargetID2) for r in store.get_target_aka()] == [
        ("ACC-777666", "ACC-555555")
    ]
    assert _udf_rows(store) == [("UDF_01", "ValidCol")]
    collections = _query(store, "SELECT CollectionName FROM Collection")
    assert [row["CollectionName"] for row in collections] == ["sales_order"]


# ----------------------------------------------------------------------
# User defined fields
# ----------------------------------------------------------------------


def test_seed_user_defined_fields_rejects_blank_realm_and_unsupported_udf_id(
    store: SqliteAzraelStore, entities, tmp_path: Path
) -> None:
    """UDF validation fails closed, and valid rows survive a rejected reload."""
    entities.realm("SALES")
    udf_path = tmp_path / "udf.csv"

    udf_path.write_text("RealmName,UDFID,UDFName\nSALES,UDF_01,ValidCol\n", encoding="utf-8")
    reload_user_defined_fields(store, udf_path)

    # Blank RealmName must fail closed rather than silently dropping the row
    udf_path.write_text("RealmName,UDFID,UDFName\n,UDF_01,DroppedCol\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Mandatory field 'RealmName' is missing"):
        reload_user_defined_fields(store, udf_path)

    # A realm that is not configured cannot host UDF columns either
    udf_path.write_text("RealmName,UDFID,UDFName\nNOPE,UDF_01,OrphanCol\n", encoding="utf-8")
    with pytest.raises(ValueError, match="does not exist in Realm"):
        reload_user_defined_fields(store, udf_path)

    # UDF_11 outside UDF_01..UDF_10 must fail validation up front
    udf_path.write_text("RealmName,UDFID,UDFName\nSALES,UDF_11,OverflowCol\n", encoding="utf-8")
    with pytest.raises(ValueError, match="UDFID 'UDF_11' is unsupported"):
        reload_user_defined_fields(store, udf_path)

    # Validation happens before the full-sync delete, so the good row is untouched.
    assert _udf_rows(store) == [("UDF_01", "ValidCol")]


# ----------------------------------------------------------------------
# Retirement IN-list chunking
# ----------------------------------------------------------------------


def test_run_in_chunks_rebuilds_placeholders_per_chunk():
    """IN lists are chunked, and every ``{placeholders}`` slot is filled per chunk."""
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE Item (ItemID INTEGER PRIMARY KEY)")
    conn.executemany("INSERT INTO Item (ItemID) VALUES (?)", [(i,) for i in range(10)])
    conn.commit()

    deleted = _run_in_chunks(
        conn,
        "DELETE FROM Item WHERE ItemID IN ({placeholders})",
        list(range(10)),
        chunk_size=3,
    )
    assert deleted == []
    assert conn.execute("SELECT COUNT(*) FROM Item").fetchone()[0] == 0

    conn.executemany("INSERT INTO Item (ItemID) VALUES (?)", [(7,), (2,), (9,)])
    conn.commit()
    found = _run_in_chunks(
        conn,
        "SELECT ItemID FROM Item WHERE ItemID IN ({placeholders}) "
        "OR ItemID IN ({placeholders})",
        [9, 2, 7],
        chunk_size=2,
    )
    assert sorted(row[0] for row in found) == [2, 7, 9]
    conn.close()