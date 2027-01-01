"""Tests for the data-custodian registry export/update utility.

Covers the pure core logic (:mod:`azrael.core.custodians`) and the CLI
wiring for the ``azrael custodians export|update`` subcommand.

The registry is keyed on the ``(CIID, CollectionName)`` pair: collections of
one repository may be approved by different custodians, so the same CIID may
legitimately map to different custodians across its collections.
"""

from __future__ import annotations

import csv
import logging
from pathlib import Path

import pytest
from azrael.cli.main import main, parse_args
from azrael.core.custodians import CUSTODIAN_FIELDS, export_custodians, update_custodians
from conftest import APP_CONFIG_CSV

MINIMAL_FIELDS = [
    "RealmName",
    "RepositoryName",
    "CIID",
    "DataCustodianID",
    "DataCustodianName",
    "CollectionName",
]


def _app_row(ciid: str, custodian_id: str, custodian_name: str, **overrides) -> dict:
    row = {
        "RealmName": "BILLING",
        "RepositoryName": "REPO",
        "CIID": ciid,
        "DataCustodianID": custodian_id,
        "DataCustodianName": custodian_name,
        "CollectionName": "coll",
    }
    row.update(overrides)
    return row


def _write_app_config(path: Path, rows: list[dict], fieldnames=MINIMAL_FIELDS) -> Path:
    with path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    return path


def _write_custodians(path: Path, rows: list[dict]) -> Path:
    with path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(CUSTODIAN_FIELDS))
        writer.writeheader()
        writer.writerows(rows)
    return path


def _read_rows(path: Path) -> list[dict]:
    with path.open(encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def _read_fieldnames(path: Path) -> list[str]:
    with path.open(encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f).fieldnames or [])


# ----------------------------------------------------------------------
# export
# ----------------------------------------------------------------------


def test_export_writes_one_row_per_distinct_key_in_first_appearance_order(tmp_path: Path):
    app_config = _write_app_config(
        tmp_path / "application_config.csv",
        [
            _app_row("1", "CUST-101", "Alex Custodian"),
            _app_row("2", "CUST-102", "Sam Custodian"),
            _app_row("1", "CUST-101", "Alex Custodian", CollectionName="coll2"),  # same CIID, other collection
            _app_row("1", "CUST-101", "Alex Custodian"),  # repeat of the first key
            _app_row("3", "CUST-103", "Casey Custodian"),
        ],
    )
    output = tmp_path / "data_custodians.csv"

    exported = export_custodians(app_config, output)

    assert exported == [
        {
            "CIID": "1",
            "CollectionName": "coll",
            "DataCustodianID": "CUST-101",
            "DataCustodianName": "Alex Custodian",
        },
        {
            "CIID": "2",
            "CollectionName": "coll",
            "DataCustodianID": "CUST-102",
            "DataCustodianName": "Sam Custodian",
        },
        {
            "CIID": "1",
            "CollectionName": "coll2",
            "DataCustodianID": "CUST-101",
            "DataCustodianName": "Alex Custodian",
        },
        {
            "CIID": "3",
            "CollectionName": "coll",
            "DataCustodianID": "CUST-103",
            "DataCustodianName": "Casey Custodian",
        },
    ]
    assert _read_fieldnames(output) == list(CUSTODIAN_FIELDS)
    assert _read_rows(output) == exported


def test_export_allows_same_ciid_with_different_custodians_per_collection(tmp_path: Path):
    """The whole point of the per-collection registry: one CIID, two custodians."""
    app_config = _write_app_config(
        tmp_path / "application_config.csv",
        [
            _app_row("1", "CUST-101", "Alex Custodian", CollectionName="coll_a"),
            _app_row("1", "CUST-102", "Sam Custodian", CollectionName="coll_b"),
        ],
    )
    output = tmp_path / "data_custodians.csv"

    exported = export_custodians(app_config, output)

    assert [r["CollectionName"] for r in exported] == ["coll_a", "coll_b"]
    assert [r["DataCustodianID"] for r in exported] == ["CUST-101", "CUST-102"]


def test_export_from_packaged_demo_config(tmp_path: Path):
    output = tmp_path / "data_custodians.csv"

    export_custodians(APP_CONFIG_CSV, output)

    rows = _read_rows(output)
    # One row per distinct (CIID, CollectionName), in first-appearance order.
    assert [(r["CIID"], r["CollectionName"]) for r in rows] == [
        ("1001", "account_profile"),
        ("1001", "archive_bundle"),
        ("1001", "invoice_history"),
        ("1002", "quote_template"),
        ("1002", "prospect"),
        ("1002", "quote_request"),
        ("2001", "customer"),
        ("2001", "sales_order"),
        ("2002", "sales_order"),
        ("3001", "erp_customer"),
        ("3002", "payment_tx"),
        ("2002", "customer"),
    ]
    assert rows[0] == {
        "CIID": "1001",
        "CollectionName": "account_profile",
        "DataCustodianID": "CUST-101",
        "DataCustodianName": "Alex Custodian",
    }
    # CIID 2002 (CRMNZ) carries two collections approved by different custodians.
    crmnz = {(r["CollectionName"]): r["DataCustodianID"] for r in rows if r["CIID"] == "2002"}
    assert crmnz == {"sales_order": "CUST-202", "customer": "CUST-203"}


def test_export_raises_on_conflicting_custodian_for_same_key(tmp_path: Path):
    app_config = _write_app_config(
        tmp_path / "application_config.csv",
        [
            _app_row("1", "CUST-101", "Alex Custodian"),
            _app_row("1", "CUST-102", "Sam Custodian"),  # same key, different custodian
        ],
    )

    with pytest.raises(ValueError, match="Conflicting custodian"):
        export_custodians(app_config, tmp_path / "data_custodians.csv")


def test_export_raises_when_required_column_missing(tmp_path: Path):
    app_config = _write_app_config(
        tmp_path / "application_config.csv",
        [_app_row("1", "CUST-101", "Alex Custodian")],
        fieldnames=["RealmName", "CIID", "DataCustodianID"],  # no DataCustodianName
    )

    with pytest.raises(ValueError, match="missing required column"):
        export_custodians(app_config, tmp_path / "data_custodians.csv")


def test_export_raises_on_empty_ciid(tmp_path: Path):
    app_config = _write_app_config(
        tmp_path / "application_config.csv",
        [_app_row("", "CUST-101", "Alex Custodian")],
    )

    with pytest.raises(ValueError, match="CIID"):
        export_custodians(app_config, tmp_path / "data_custodians.csv")


def test_export_raises_on_empty_collection_name(tmp_path: Path):
    app_config = _write_app_config(
        tmp_path / "application_config.csv",
        [_app_row("1", "CUST-101", "Alex Custodian", CollectionName="  ")],
    )

    with pytest.raises(ValueError, match="CollectionName"):
        export_custodians(app_config, tmp_path / "data_custodians.csv")


def test_export_raises_on_empty_custodian_fields(tmp_path: Path):
    """Blank custodian columns fail closed: the update path would reject them."""
    app_config = _write_app_config(
        tmp_path / "application_config.csv",
        [_app_row("1", "", "Alex Custodian")],
    )

    with pytest.raises(ValueError, match="DataCustodianID"):
        export_custodians(app_config, tmp_path / "data_custodians.csv")


def test_export_raises_on_empty_custodian_name(tmp_path: Path):
    app_config = _write_app_config(
        tmp_path / "application_config.csv",
        [_app_row("1", "CUST-101", "   ")],
    )

    with pytest.raises(ValueError, match="DataCustodianName"):
        export_custodians(app_config, tmp_path / "data_custodians.csv")


def test_export_neutralises_formula_like_values_in_written_file(tmp_path: Path):
    """data_custodians.csv is opened in spreadsheet apps: formula-like values
    are written with a leading apostrophe, while the returned rows stay raw."""
    app_config = _write_app_config(
        tmp_path / "application_config.csv",
        [
            _app_row("1", "CUST-101", "=SUM(A1,A2)"),
            _app_row("2", "@malicious", "-collection"),
        ],
    )
    output = tmp_path / "data_custodians.csv"

    exported = export_custodians(app_config, output)

    assert exported[0]["DataCustodianName"] == "=SUM(A1,A2)"  # returned rows stay raw
    file_rows = _read_rows(output)
    assert file_rows[0]["DataCustodianName"] == "'=SUM(A1,A2)"
    assert file_rows[1]["DataCustodianID"] == "'@malicious"
    assert file_rows[1]["CollectionName"] == "coll"


# ----------------------------------------------------------------------
# update
# ----------------------------------------------------------------------


def test_update_applies_changes_and_preserves_other_columns(tmp_path: Path):
    app_config = _write_app_config(
        tmp_path / "application_config.csv",
        [
            _app_row("1", "CUST-101", "Alex Custodian", CollectionName="coll_a"),
            _app_row("2", "CUST-102", "Sam Custodian", CollectionName="coll_b"),
            _app_row("1", "CUST-101", "Alex Custodian", CollectionName="coll_c"),
        ],
    )
    custodians = _write_custodians(
        tmp_path / "data_custodians.csv",
        [
            {"CIID": "1", "CollectionName": "coll_a", "DataCustodianID": "CUST-109", "DataCustodianName": "Nora Custodian"},
            {"CIID": "1", "CollectionName": "coll_c", "DataCustodianID": "CUST-101", "DataCustodianName": "Alex Custodian"},  # unchanged
            {"CIID": "2", "CollectionName": "coll_b", "DataCustodianID": "CUST-102", "DataCustodianName": "Sam Custodian"},  # unchanged
        ],
    )

    result = update_custodians(app_config, custodians)

    assert result.dryrun is False
    assert result.rows_updated == 1  # only the coll_a row
    assert len(result.changes) == 1
    change = result.changes[0]
    assert change.ciid == "1"
    assert change.collection_name == "coll_a"
    assert (change.old_custodian_id, change.old_custodian_name) == ("CUST-101", "Alex Custodian")
    assert (change.new_custodian_id, change.new_custodian_name) == ("CUST-109", "Nora Custodian")
    assert result.unchanged_collections == [("1", "coll_c"), ("2", "coll_b")]

    rows = _read_rows(app_config)
    assert _read_fieldnames(app_config) == MINIMAL_FIELDS  # column order preserved
    assert rows[0]["DataCustodianID"] == "CUST-109"
    assert rows[0]["DataCustodianName"] == "Nora Custodian"
    assert rows[0]["CollectionName"] == "coll_a"  # unrelated column untouched
    assert rows[1]["DataCustodianID"] == "CUST-102"  # unchanged key kept
    assert rows[2]["DataCustodianName"] == "Alex Custodian"  # same CIID, other collection kept


def test_update_dryrun_does_not_write(tmp_path: Path):
    app_config = _write_app_config(
        tmp_path / "application_config.csv",
        [_app_row("1", "CUST-101", "Alex Custodian")],
    )
    before = app_config.read_text(encoding="utf-8")
    custodians = _write_custodians(
        tmp_path / "data_custodians.csv",
        [{"CIID": "1", "CollectionName": "coll", "DataCustodianID": "CUST-109", "DataCustodianName": "Nora Custodian"}],
    )

    result = update_custodians(app_config, custodians, dryrun=True)

    assert result.dryrun is True
    assert result.rows_updated == 1
    assert len(result.changes) == 1
    assert app_config.read_text(encoding="utf-8") == before  # file untouched


def test_update_raises_when_pair_missing_from_custodians_csv(tmp_path: Path):
    app_config = _write_app_config(
        tmp_path / "application_config.csv",
        [_app_row("1", "CUST-101", "Alex Custodian"), _app_row("999", "CUST-102", "Sam Custodian")],
    )
    custodians = _write_custodians(
        tmp_path / "data_custodians.csv",
        [{"CIID": "1", "CollectionName": "coll", "DataCustodianID": "CUST-101", "DataCustodianName": "Alex Custodian"}],
    )

    with pytest.raises(ValueError, match="missing CIID/Collection"):
        update_custodians(app_config, custodians)


def test_update_ignores_extra_pairs_in_custodians_csv(tmp_path: Path):
    app_config = _write_app_config(
        tmp_path / "application_config.csv",
        [_app_row("1", "CUST-101", "Alex Custodian")],
    )
    custodians = _write_custodians(
        tmp_path / "data_custodians.csv",
        [
            {"CIID": "1", "CollectionName": "coll", "DataCustodianID": "CUST-109", "DataCustodianName": "Nora Custodian"},
            {"CIID": "777", "CollectionName": "coll", "DataCustodianID": "CUST-107", "DataCustodianName": "Riley Custodian"},  # extra
        ],
    )

    result = update_custodians(app_config, custodians)

    assert result.rows_updated == 1
    assert _read_rows(app_config)[0]["DataCustodianID"] == "CUST-109"


def test_update_raises_when_custodians_csv_missing_column(tmp_path: Path):
    app_config = _write_app_config(
        tmp_path / "application_config.csv",
        [_app_row("1", "CUST-101", "Alex Custodian")],
    )
    custodians = tmp_path / "data_custodians.csv"
    custodians.write_text(
        "CIID,DataCustodianID\n1,CUST-109\n",  # no CollectionName / DataCustodianName
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="missing required column"):
        update_custodians(app_config, custodians)


def test_update_raises_on_empty_custodian_fields(tmp_path: Path):
    app_config = _write_app_config(
        tmp_path / "application_config.csv",
        [_app_row("1", "CUST-101", "Alex Custodian")],
    )
    custodians = _write_custodians(
        tmp_path / "data_custodians.csv",
        [{"CIID": "1", "CollectionName": "coll", "DataCustodianID": "", "DataCustodianName": "Nora Custodian"}],
    )

    with pytest.raises(ValueError, match="empty"):
        update_custodians(app_config, custodians)


def test_update_raises_on_empty_collection_name_in_custodians_csv(tmp_path: Path):
    app_config = _write_app_config(
        tmp_path / "application_config.csv",
        [_app_row("1", "CUST-101", "Alex Custodian")],
    )
    custodians = _write_custodians(
        tmp_path / "data_custodians.csv",
        [{"CIID": "1", "CollectionName": "", "DataCustodianID": "CUST-109", "DataCustodianName": "Nora Custodian"}],
    )

    with pytest.raises(ValueError, match="CollectionName"):
        update_custodians(app_config, custodians)


def test_update_raises_on_empty_custodian_fields_in_app_config(tmp_path: Path):
    """The update path fails closed on the same app-config rule as export."""
    app_config = _write_app_config(
        tmp_path / "application_config.csv",
        [_app_row("1", "", "Alex Custodian")],
    )
    custodians = _write_custodians(
        tmp_path / "data_custodians.csv",
        [{"CIID": "1", "CollectionName": "coll", "DataCustodianID": "CUST-109", "DataCustodianName": "Nora Custodian"}],
    )

    with pytest.raises(ValueError, match="DataCustodianID"):
        update_custodians(app_config, custodians)


def test_update_raises_on_duplicate_key_with_conflict(tmp_path: Path):
    app_config = _write_app_config(
        tmp_path / "application_config.csv",
        [_app_row("1", "CUST-101", "Alex Custodian")],
    )
    custodians = _write_custodians(
        tmp_path / "data_custodians.csv",
        [
            {"CIID": "1", "CollectionName": "coll", "DataCustodianID": "CUST-109", "DataCustodianName": "Nora Custodian"},
            {"CIID": "1", "CollectionName": "coll", "DataCustodianID": "CUST-108", "DataCustodianName": "Quinn Custodian"},
        ],
    )

    with pytest.raises(ValueError, match="duplicate CIID"):
        update_custodians(app_config, custodians)


def test_update_raises_on_conflicting_custodian_in_app_config(tmp_path: Path):
    """The update path fails closed on the same app-config inconsistency as export."""
    app_config = _write_app_config(
        tmp_path / "application_config.csv",
        [
            _app_row("1", "CUST-101", "Alex Custodian"),
            _app_row("1", "CUST-102", "Sam Custodian"),  # same key, different custodian
        ],
    )
    custodians = _write_custodians(
        tmp_path / "data_custodians.csv",
        [{"CIID": "1", "CollectionName": "coll", "DataCustodianID": "CUST-109", "DataCustodianName": "Nora Custodian"}],
    )

    with pytest.raises(ValueError, match="Conflicting custodian"):
        update_custodians(app_config, custodians)


def test_update_raises_on_conflicting_custodian_even_in_dryrun(tmp_path: Path):
    """The conflict check runs before the dry-run short-circuit."""
    app_config = _write_app_config(
        tmp_path / "application_config.csv",
        [
            _app_row("1", "CUST-101", "Alex Custodian"),
            _app_row("1", "CUST-102", "Sam Custodian"),
        ],
    )
    custodians = _write_custodians(
        tmp_path / "data_custodians.csv",
        [{"CIID": "1", "CollectionName": "coll", "DataCustodianID": "CUST-109", "DataCustodianName": "Nora Custodian"}],
    )

    with pytest.raises(ValueError, match="Conflicting custodian"):
        update_custodians(app_config, custodians, dryrun=True)


def test_update_with_no_changes_reports_zero(tmp_path: Path):
    app_config = _write_app_config(
        tmp_path / "application_config.csv",
        [_app_row("1", "CUST-101", "Alex Custodian")],
    )
    custodians = _write_custodians(
        tmp_path / "data_custodians.csv",
        [{"CIID": "1", "CollectionName": "coll", "DataCustodianID": "CUST-101", "DataCustodianName": "Alex Custodian"}],
    )

    result = update_custodians(app_config, custodians)

    assert result.changes == []
    assert result.rows_updated == 0
    assert result.unchanged_collections == [("1", "coll")]


def test_update_round_trips_neutralised_values(tmp_path: Path):
    """De-neutralising on read keeps the write-back into the app config clean."""
    app_config = _write_app_config(
        tmp_path / "application_config.csv",
        [_app_row("1", "CUST-101", "Alex Custodian")],
    )
    custodians = _write_custodians(
        tmp_path / "data_custodians.csv",
        [
            {
                "CIID": "1",
                "CollectionName": "coll",
                "DataCustodianID": "CUST-109",
                "DataCustodianName": "'=NORA(A1)",
            }
        ],
    )

    result = update_custodians(app_config, custodians)

    assert result.rows_updated == 1
    assert result.changes[0].new_custodian_name == "=NORA(A1)"
    assert _read_rows(app_config)[0]["DataCustodianName"] == "=NORA(A1)"


def test_update_preserves_legitimate_leading_apostrophes(tmp_path: Path):
    """An apostrophe not followed by a formula prefix is part of the value."""
    app_config = _write_app_config(
        tmp_path / "application_config.csv",
        [_app_row("1", "CUST-101", "Alex Custodian")],
    )
    custodians = _write_custodians(
        tmp_path / "data_custodians.csv",
        [
            {
                "CIID": "1",
                "CollectionName": "coll",
                "DataCustodianID": "CUST-109",
                "DataCustodianName": "'O'Brien Custodian",
            }
        ],
    )

    result = update_custodians(app_config, custodians)

    assert result.rows_updated == 1
    assert _read_rows(app_config)[0]["DataCustodianName"] == "'O'Brien Custodian"


def test_export_then_update_round_trips_formula_like_values(tmp_path: Path):
    """An unedited export/update cycle must be a no-op: the de-neutralised
    registry value has to match the raw application-config value again."""
    app_config = _write_app_config(
        tmp_path / "application_config.csv",
        [_app_row("1", "CUST-101", "=SUM(A1,A2)")],
    )
    custodians = tmp_path / "data_custodians.csv"
    export_custodians(app_config, custodians)

    result = update_custodians(app_config, custodians)

    assert result.rows_updated == 0
    assert _read_rows(app_config)[0]["DataCustodianName"] == "=SUM(A1,A2)"


def test_update_logs_summary(tmp_path: Path, caplog):
    app_config = _write_app_config(
        tmp_path / "application_config.csv",
        [_app_row("1", "CUST-101", "Alex Custodian")],
    )
    custodians = _write_custodians(
        tmp_path / "data_custodians.csv",
        [{"CIID": "1", "CollectionName": "coll", "DataCustodianID": "CUST-109", "DataCustodianName": "Nora Custodian"}],
    )

    with caplog.at_level(logging.INFO, logger="azrael.core.custodians"):
        update_custodians(app_config, custodians)

    assert "Updated custodian for 1 collection" in caplog.text
    assert "CIID '1' collection 'coll'" in caplog.text
    assert "'Alex Custodian' (CUST-101)" in caplog.text
    assert "'Nora Custodian' (CUST-109)" in caplog.text


# ----------------------------------------------------------------------
# CLI wiring
# ----------------------------------------------------------------------


def test_parse_args_custodians_export():
    args = parse_args(["custodians", "export", "--config-dir", "cfg"])
    assert args.command == "custodians"
    assert args.custodians_command == "export"
    assert args.config_dir == Path("cfg")
    assert args.output is None


def test_parse_args_custodians_export_custom_output():
    args = parse_args(["custodians", "export", "--output", "out.csv"])
    assert args.custodians_command == "export"
    assert args.output == Path("out.csv")


def test_parse_args_custodians_update_requires_custodians():
    with pytest.raises(SystemExit):
        parse_args(["custodians", "update"])


def test_parse_args_custodians_update_dryrun():
    args = parse_args(["custodians", "update", "--custodians", "c.csv", "--dryrun"])
    assert args.custodians_command == "update"
    assert args.custodians == Path("c.csv")
    assert args.dryrun is True


def test_parse_args_custodians_without_subcommand_is_not_run():
    """'custodians' alone must not be swallowed by the default-to-run logic."""
    args = parse_args(["custodians"])
    assert args.command == "custodians"
    assert args.custodians_command is None


def test_main_custodians_export_writes_default_output(tmp_path: Path):
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    _write_app_config(
        config_dir / "application_config.csv",
        [_app_row("1", "CUST-101", "Alex Custodian")],
    )

    rc = main(["custodians", "export", "--config-dir", str(config_dir)])

    assert rc == 0
    assert (config_dir / "data_custodians.csv").exists()
    assert _read_rows(config_dir / "data_custodians.csv") == [
        {
            "CIID": "1",
            "CollectionName": "coll",
            "DataCustodianID": "CUST-101",
            "DataCustodianName": "Alex Custodian",
        }
    ]


def test_main_custodians_update_dryrun_leaves_config_untouched(tmp_path: Path):
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    app_config = _write_app_config(
        config_dir / "application_config.csv",
        [_app_row("1", "CUST-101", "Alex Custodian")],
    )
    before = app_config.read_text(encoding="utf-8")
    custodians = _write_custodians(
        tmp_path / "data_custodians.csv",
        [{"CIID": "1", "CollectionName": "coll", "DataCustodianID": "CUST-109", "DataCustodianName": "Nora Custodian"}],
    )

    rc = main(
        [
            "custodians",
            "update",
            "--config-dir",
            str(config_dir),
            "--custodians",
            str(custodians),
            "--dryrun",
        ]
    )

    assert rc == 0
    assert app_config.read_text(encoding="utf-8") == before