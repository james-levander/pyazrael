"""Tests for the data-custodian registry export/update utility.

Covers the pure core logic (:mod:`azrael.core.custodians`) and the CLI
wiring for the ``azrael custodians export|update`` subcommand.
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


def test_export_writes_one_row_per_distinct_ciid_in_first_appearance_order(tmp_path: Path):
    app_config = _write_app_config(
        tmp_path / "application_config.csv",
        [
            _app_row("1", "CUST-101", "Alex Custodian"),
            _app_row("2", "CUST-102", "Sam Custodian"),
            _app_row("1", "CUST-101", "Alex Custodian", CollectionName="coll2"),  # repeat CIID 1
            _app_row("3", "CUST-103", "Casey Custodian"),
        ],
    )
    output = tmp_path / "data_custodians.csv"

    exported = export_custodians(app_config, output)

    assert exported == [
        {"CIID": "1", "DataCustodianID": "CUST-101", "DataCustodianName": "Alex Custodian"},
        {"CIID": "2", "DataCustodianID": "CUST-102", "DataCustodianName": "Sam Custodian"},
        {"CIID": "3", "DataCustodianID": "CUST-103", "DataCustodianName": "Casey Custodian"},
    ]
    assert _read_fieldnames(output) == list(CUSTODIAN_FIELDS)
    assert _read_rows(output) == exported


def test_export_from_packaged_demo_config(tmp_path: Path):
    output = tmp_path / "data_custodians.csv"

    export_custodians(APP_CONFIG_CSV, output)

    rows = _read_rows(output)
    # First-appearance order of the reference config's distinct CIIDs.
    assert [r["CIID"] for r in rows] == ["1001", "1002", "2001", "2002", "3001", "3002"]
    assert rows[0] == {
        "CIID": "1001",
        "DataCustodianID": "CUST-101",
        "DataCustodianName": "Alex Custodian",
    }


def test_export_raises_on_conflicting_custodian_for_same_ciid(tmp_path: Path):
    app_config = _write_app_config(
        tmp_path / "application_config.csv",
        [
            _app_row("1", "CUST-101", "Alex Custodian"),
            _app_row("1", "CUST-102", "Sam Custodian"),  # same CIID, different custodian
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
            {"CIID": "1", "DataCustodianID": "CUST-109", "DataCustodianName": "Nora Custodian"},
            {"CIID": "2", "DataCustodianID": "CUST-102", "DataCustodianName": "Sam Custodian"},  # unchanged
        ],
    )

    result = update_custodians(app_config, custodians)

    assert result.dryrun is False
    assert result.rows_updated == 2  # both CIID-1 rows
    assert len(result.changes) == 1
    change = result.changes[0]
    assert change.ciid == "1"
    assert (change.old_custodian_id, change.old_custodian_name) == ("CUST-101", "Alex Custodian")
    assert (change.new_custodian_id, change.new_custodian_name) == ("CUST-109", "Nora Custodian")
    assert result.unchanged_ciids == ["2"]

    rows = _read_rows(app_config)
    assert _read_fieldnames(app_config) == MINIMAL_FIELDS  # column order preserved
    assert rows[0]["DataCustodianID"] == "CUST-109"
    assert rows[0]["DataCustodianName"] == "Nora Custodian"
    assert rows[0]["CollectionName"] == "coll_a"  # unrelated column untouched
    assert rows[1]["DataCustodianID"] == "CUST-102"  # unchanged CIID kept
    assert rows[2]["DataCustodianName"] == "Nora Custodian"


def test_update_dryrun_does_not_write(tmp_path: Path):
    app_config = _write_app_config(
        tmp_path / "application_config.csv",
        [_app_row("1", "CUST-101", "Alex Custodian")],
    )
    before = app_config.read_text(encoding="utf-8")
    custodians = _write_custodians(
        tmp_path / "data_custodians.csv",
        [{"CIID": "1", "DataCustodianID": "CUST-109", "DataCustodianName": "Nora Custodian"}],
    )

    result = update_custodians(app_config, custodians, dryrun=True)

    assert result.dryrun is True
    assert result.rows_updated == 1
    assert len(result.changes) == 1
    assert app_config.read_text(encoding="utf-8") == before  # file untouched


def test_update_raises_when_ciid_missing_from_custodians_csv(tmp_path: Path):
    app_config = _write_app_config(
        tmp_path / "application_config.csv",
        [_app_row("1", "CUST-101", "Alex Custodian"), _app_row("999", "CUST-102", "Sam Custodian")],
    )
    custodians = _write_custodians(
        tmp_path / "data_custodians.csv",
        [{"CIID": "1", "DataCustodianID": "CUST-101", "DataCustodianName": "Alex Custodian"}],
    )

    with pytest.raises(ValueError, match="missing CIID"):
        update_custodians(app_config, custodians)


def test_update_ignores_extra_ciids_in_custodians_csv(tmp_path: Path):
    app_config = _write_app_config(
        tmp_path / "application_config.csv",
        [_app_row("1", "CUST-101", "Alex Custodian")],
    )
    custodians = _write_custodians(
        tmp_path / "data_custodians.csv",
        [
            {"CIID": "1", "DataCustodianID": "CUST-109", "DataCustodianName": "Nora Custodian"},
            {"CIID": "777", "DataCustodianID": "CUST-107", "DataCustodianName": "Riley Custodian"},  # extra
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
        "CIID,DataCustodianID\n1,CUST-109\n",  # no DataCustodianName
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
        [{"CIID": "1", "DataCustodianID": "", "DataCustodianName": "Nora Custodian"}],
    )

    with pytest.raises(ValueError, match="empty"):
        update_custodians(app_config, custodians)


def test_update_raises_on_empty_custodian_fields_in_app_config(tmp_path: Path):
    """The update path fails closed on the same app-config rule as export."""
    app_config = _write_app_config(
        tmp_path / "application_config.csv",
        [_app_row("1", "", "Alex Custodian")],
    )
    custodians = _write_custodians(
        tmp_path / "data_custodians.csv",
        [{"CIID": "1", "DataCustodianID": "CUST-109", "DataCustodianName": "Nora Custodian"}],
    )

    with pytest.raises(ValueError, match="DataCustodianID"):
        update_custodians(app_config, custodians)


def test_update_raises_on_duplicate_ciid_with_conflict(tmp_path: Path):
    app_config = _write_app_config(
        tmp_path / "application_config.csv",
        [_app_row("1", "CUST-101", "Alex Custodian")],
    )
    custodians = _write_custodians(
        tmp_path / "data_custodians.csv",
        [
            {"CIID": "1", "DataCustodianID": "CUST-109", "DataCustodianName": "Nora Custodian"},
            {"CIID": "1", "DataCustodianID": "CUST-108", "DataCustodianName": "Quinn Custodian"},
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
            _app_row("1", "CUST-102", "Sam Custodian"),  # same CIID, different custodian
        ],
    )
    custodians = _write_custodians(
        tmp_path / "data_custodians.csv",
        [{"CIID": "1", "DataCustodianID": "CUST-109", "DataCustodianName": "Nora Custodian"}],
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
        [{"CIID": "1", "DataCustodianID": "CUST-109", "DataCustodianName": "Nora Custodian"}],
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
        [{"CIID": "1", "DataCustodianID": "CUST-101", "DataCustodianName": "Alex Custodian"}],
    )

    result = update_custodians(app_config, custodians)

    assert result.changes == []
    assert result.rows_updated == 0
    assert result.unchanged_ciids == ["1"]


def test_update_logs_summary(tmp_path: Path, caplog):
    app_config = _write_app_config(
        tmp_path / "application_config.csv",
        [_app_row("1", "CUST-101", "Alex Custodian")],
    )
    custodians = _write_custodians(
        tmp_path / "data_custodians.csv",
        [{"CIID": "1", "DataCustodianID": "CUST-109", "DataCustodianName": "Nora Custodian"}],
    )

    with caplog.at_level(logging.INFO, logger="azrael.core.custodians"):
        update_custodians(app_config, custodians)

    assert "Updated custodian for 1 CIID" in caplog.text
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
        {"CIID": "1", "DataCustodianID": "CUST-101", "DataCustodianName": "Alex Custodian"}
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
        [{"CIID": "1", "DataCustodianID": "CUST-109", "DataCustodianName": "Nora Custodian"}],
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
