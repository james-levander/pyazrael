"""Removals in the exclusion, AKA, and UDF CSVs must take effect on reload.

The legacy version patched ``db.core.DB_PATH`` and the module-level
``SEED_*_CSV_PATH`` globals. Every seeding function now takes an explicit store
plus a CSV path, so the fixtures here write real files and assert through the
store's own read API rather than raw SQL.

``recreate_database`` requires all four config CSVs, so the fixtures seed a
minimal SALES application config alongside them.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from azrael.sqlite.config import (
    recreate_database,
    reload_also_known_as,
    reload_excludes,
    reload_user_defined_fields,
)
from azrael.sqlite.store import SqliteAzraelStore

APP_CONFIG_HEADER = (
    "RealmName,RealmHeaderScript,RepositoryTypeName,RepositoryName,RepositoryDescription,"
    "CIID,DataCustodianID,DataCustodianName,CollectionName,CollectionTypeName,"
    "TreatmentTypeName,JurisdictionName,TreatmentCandidateScript,EventTypeName,"
    "EventTypeDescription,TargetEventScript\n"
)

APP_CONFIG_ROW = (
    "SALES,find_sales_header,SOR,CRMAU,Legacy CRM Australia,2001,CUST-201,Taylor Custodian,"
    "sales_order,Transaction Data,Purge,AU,"
    "find_candidate,last_order_date,"
    "Date customer last placed an order,find_last_event_crmau_order\n"
)

UDF_HEADER = "RealmName,UDFID,UDFName\n"
UDF_ROW = "SALES,UDF_01,CustomCol\n"

EXCLUSION_HEADER = (
    "TargetID,Name,Reason,DataCustodianID,DataCustodianName,CreatedDate\n"
)

AKA_HEADER = (
    "TargetID1,TargetName1,TargetID2,TargetName2,"
    "DataCustodianID,DataCustodianName,CreatedDate\n"
)

EXCLUSION_ROW = "ACC-777666,Acme Holdings,Legal Hold,CUST-202,Jordan Custodian,2026-09-05\n"
OTHER_EXCLUSION_ROW = (
    "ACC-123456,Globex Corporation,Data Quality,CUST-202,Jordan Custodian,2026-09-06\n"
)
AKA_ROW = (
    "ACC-777666,Acme Holdings,ACC-555555,Acme Holdings Ltd,"
    "CUST-202,Jordan Custodian,2026-09-06\n"
)


@pytest.fixture
def config_paths(tmp_path: Path) -> dict[str, Path]:
    """Paths for the four config CSVs a full seed needs.

    Nothing is written here: each test writes the bodies it cares about.
    """
    return {
        "app": tmp_path / "app_config.csv",
        "udf": tmp_path / "user_defined_fields.csv",
        "excludes": tmp_path / "exclusions.csv",
        "aka": tmp_path / "also_known_as.csv",
    }


def write_baseline(paths: dict[str, Path]) -> None:
    """Write one baseline row to each of the four config CSVs."""
    paths["app"].write_text(APP_CONFIG_HEADER + APP_CONFIG_ROW, encoding="utf-8")
    paths["udf"].write_text(UDF_HEADER + UDF_ROW, encoding="utf-8")
    paths["excludes"].write_text(EXCLUSION_HEADER + EXCLUSION_ROW, encoding="utf-8")
    paths["aka"].write_text(AKA_HEADER + AKA_ROW, encoding="utf-8")


def reseed(store: SqliteAzraelStore, paths: dict[str, Path]) -> None:
    """Apply all four CSVs, mirroring a full ``--recreate-db`` run."""
    recreate_database(
        store,
        app_config_csv=paths["app"],
        udf_csv=paths["udf"],
        excludes_csv=paths["excludes"],
        aka_csv=paths["aka"],
    )


@pytest.fixture
def seeded(store: SqliteAzraelStore, config_paths: dict[str, Path]) -> SqliteAzraelStore:
    """A store whose config-driven tables hold the baseline rows above."""
    write_baseline(config_paths)

    reseed(store, config_paths)
    return store


def excluded_ids(store: SqliteAzraelStore) -> set[str]:
    return store.get_excluded_target_ids()


def aka_pairs(store: SqliteAzraelStore) -> list[tuple[str, str]]:
    return [(link.TargetID1, link.TargetID2) for link in store.get_target_aka()]


def udf_rows(store: SqliteAzraelStore) -> list[tuple[str, str]]:
    with store.connect() as conn:
        rows = conn.execute(
            "SELECT UDFID, UDFName FROM UserDefinedField ORDER BY UDFID"
        ).fetchall()
    return [(row["UDFID"], row["UDFName"]) for row in rows]


def target_aka_names(store: SqliteAzraelStore, target_id: str) -> tuple[str, str] | None:
    """``TargetAka`` denormalises names, which ``get_target_aka`` does not expose."""
    with store.connect() as conn:
        row = conn.execute(
            "SELECT TargetName1, TargetName2 FROM TargetAka WHERE TargetID1 = ?",
            (target_id,),
        ).fetchone()
    return tuple(row) if row is not None else None


# ----------------------------------------------------------------------
# Exclusions
# ----------------------------------------------------------------------


def test_exclusion_added_on_seed_and_kept_on_identical_reload(
    seeded: SqliteAzraelStore, config_paths: dict[str, Path]
) -> None:
    """The baseline exclusion survives a no-op reload."""
    assert excluded_ids(seeded) == {"ACC-777666"}

    reload_excludes(seeded, config_paths["excludes"])

    assert excluded_ids(seeded) == {"ACC-777666"}


def test_removed_exclusion_stops_excluding(
    seeded: SqliteAzraelStore, config_paths: dict[str, Path]
) -> None:
    """A full-sync CSV is authoritative: a dropped row is no longer excluded."""
    config_paths["excludes"].write_text(EXCLUSION_HEADER, encoding="utf-8")

    reload_excludes(seeded, config_paths["excludes"])

    assert excluded_ids(seeded) == set()


def test_removing_one_exclusion_keeps_the_others(
    store: SqliteAzraelStore, config_paths: dict[str, Path]
) -> None:
    write_baseline(config_paths)
    config_paths["excludes"].write_text(
        EXCLUSION_HEADER + EXCLUSION_ROW + OTHER_EXCLUSION_ROW, encoding="utf-8"
    )
    reseed(store, config_paths)

    config_paths["excludes"].write_text(
        EXCLUSION_HEADER + OTHER_EXCLUSION_ROW, encoding="utf-8"
    )
    reload_excludes(store, config_paths["excludes"])

    assert excluded_ids(store) == {"ACC-123456"}


# ----------------------------------------------------------------------
# Also known as
# ----------------------------------------------------------------------


def test_aka_link_added_and_kept_on_identical_reload(
    seeded: SqliteAzraelStore, config_paths: dict[str, Path]
) -> None:
    assert aka_pairs(seeded) == [("ACC-777666", "ACC-555555")]

    reload_also_known_as(seeded, config_paths["aka"])

    assert aka_pairs(seeded) == [("ACC-777666", "ACC-555555")]


def test_removed_aka_link_stops_blocking(
    seeded: SqliteAzraelStore, config_paths: dict[str, Path]
) -> None:
    config_paths["aka"].write_text(AKA_HEADER, encoding="utf-8")

    reload_also_known_as(seeded, config_paths["aka"])

    assert aka_pairs(seeded) == []


def test_removed_aka_link_leaves_other_links_intact(
    seeded: SqliteAzraelStore, config_paths: dict[str, Path]
) -> None:
    good_link = (
        "ACC-123456,Globex Corporation,ACC-654321,Globex Corporation Ltd,"
        "CUST-202,Jordan Custodian,2026-09-07\n"
    )
    config_paths["aka"].write_text(AKA_HEADER + AKA_ROW + good_link, encoding="utf-8")
    reload_also_known_as(seeded, config_paths["aka"])

    config_paths["aka"].write_text(AKA_HEADER + good_link, encoding="utf-8")
    reload_also_known_as(seeded, config_paths["aka"])

    assert aka_pairs(seeded) == [("ACC-123456", "ACC-654321")]


def test_aka_reload_updates_target_names(
    seeded: SqliteAzraelStore, config_paths: dict[str, Path]
) -> None:
    updated_row = (
        "ACC-777666,Acme Holdings Group,ACC-555555,Acme Holdings Limited,"
        "CUST-202,Jordan Custodian,2026-09-06\n"
    )
    config_paths["aka"].write_text(AKA_HEADER + updated_row, encoding="utf-8")

    reload_also_known_as(seeded, config_paths["aka"])

    assert target_aka_names(seeded, "ACC-777666") == (
        "Acme Holdings Group",
        "Acme Holdings Limited",
    )


# ----------------------------------------------------------------------
# User defined fields
# ----------------------------------------------------------------------


def test_seed_user_defined_fields_raises_on_unknown_realm(
    store: SqliteAzraelStore, config_paths: dict[str, Path]
) -> None:
    """A realm that is not configured cannot host UDF columns."""
    write_baseline(config_paths)
    config_paths["udf"].write_text(
        "RealmName,UDFID,UDFName\nUNKNOWN_REALM,UDF_01,BadField\n", encoding="utf-8"
    )

    with pytest.raises(ValueError, match="does not exist in Realm"):
        reseed(store, config_paths)


def test_empty_or_missing_udf_csv_clears_stale_udfs(
    seeded: SqliteAzraelStore, config_paths: dict[str, Path]
) -> None:
    """Finding #6: emptying or deleting the UDF CSV clears UserDefinedField."""
    assert udf_rows(seeded) == [("UDF_01", "CustomCol")]

    config_paths["udf"].write_text(UDF_HEADER, encoding="utf-8")
    reload_user_defined_fields(seeded, config_paths["udf"])
    assert udf_rows(seeded) == []

    config_paths["udf"].write_text(UDF_HEADER + UDF_ROW, encoding="utf-8")
    reload_user_defined_fields(seeded, config_paths["udf"])
    assert udf_rows(seeded) == [("UDF_01", "CustomCol")]

    config_paths["udf"].unlink()
    reload_user_defined_fields(seeded, config_paths["udf"])
    assert udf_rows(seeded) == []


# ----------------------------------------------------------------------
# Validation happens before any destructive delete
# ----------------------------------------------------------------------


def test_exclusion_and_aka_validation_rejects_blank_and_duplicate_keys_before_mutating(
    seeded: SqliteAzraelStore, config_paths: dict[str, Path]
) -> None:
    """Invalid or duplicate rows raise ValueError up front without partial writes."""
    # Blank TargetID
    config_paths["excludes"].write_text(
        EXCLUSION_HEADER
        + OTHER_EXCLUSION_ROW
        + ",No ID,Legal Hold,CUST-202,Jordan Custodian,2026-09-07\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="Exclusion CSV row 3"):
        reload_excludes(seeded, config_paths["excludes"])
    assert excluded_ids(seeded) == {"ACC-777666"}

    # Duplicate TargetID, including a whitespace-padded variant
    config_paths["excludes"].write_text(
        EXCLUSION_HEADER
        + OTHER_EXCLUSION_ROW
        + " ACC-123456 ,Globex Corporation,Legal Hold,CUST-202,Jordan Custodian,2026-09-07\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="duplicate TargetID 'ACC-123456'"):
        reload_excludes(seeded, config_paths["excludes"])
    assert excluded_ids(seeded) == {"ACC-777666"}

    # Blank TargetID2
    config_paths["aka"].write_text(
        AKA_HEADER
        + "ACC-123456,Globex Corporation,,Missing ID2,CUST-202,Jordan Custodian,2026-09-07\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="AKA CSV row 2"):
        reload_also_known_as(seeded, config_paths["aka"])
    assert aka_pairs(seeded) == [("ACC-777666", "ACC-555555")]

    # Duplicate TargetID pair, including a whitespace-padded variant
    config_paths["aka"].write_text(
        AKA_HEADER
        + AKA_ROW
        + " ACC-777666 ,Acme Holdings,ACC-555555,Acme Holdings Ltd,"
        "CUST-202,Jordan Custodian,2026-09-07\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="duplicate TargetID pair"):
        reload_also_known_as(seeded, config_paths["aka"])
    assert aka_pairs(seeded) == [("ACC-777666", "ACC-555555")]