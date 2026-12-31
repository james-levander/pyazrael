import argparse
import csv
import logging
import shutil
from importlib import metadata
from pathlib import Path
from unittest.mock import patch

import pytest
from azrael.cli.csv_exporter import read_approved_candidates
from azrael.cli.main import (
    CONFIG_TEMPLATE_FILENAMES,
    load_rules,
    main,
    parse_args,
    run_flush_stage,
    run_treat,
)
from azrael.core.rules import Rule
from conftest import REFERENCE_CONFIG_DIR
from fixtures.synthetic_paths import SYNTHETIC_CONFIG_DIR


def _fake_rule(name: str = "sample_rule") -> Rule:
    return Rule(
        name=name,
        outcome="ELIGIBLE",
        reason="Sample reason",
        matches=lambda _: True,
    )


def _make_entry_point(name: str, obj: object) -> metadata.EntryPoint:
    ep = metadata.EntryPoint(name=name, value="fake_pkg:rules", group="azrael.rules")
    return ep


def test_parse_args_defaults_rule_set_to_none():
    assert (
        parse_args(["--approved-csv", "approved.csv"]).rule_set is None
    )
    assert (
        parse_args(["--rule-set", "finance", "--approved-csv", "approved.csv"]).rule_set
        == "finance"
    )


def test_load_rules_auto_selects_sole_installed_rule_set():
    rule = _fake_rule("retail_rule")
    ep = _make_entry_point("retail", [rule])

    with (
        patch("azrael.cli.main.metadata.entry_points", return_value=[ep]),
        patch.object(metadata.EntryPoint, "load", return_value=[rule]),
    ):
        loaded = load_rules(None)

    assert loaded == [rule]


def test_load_rules_raises_when_multiple_rule_sets_installed_and_none_specified():
    ep1 = _make_entry_point("retail", [_fake_rule("r1")])
    ep2 = _make_entry_point("finance", [_fake_rule("r2")])

    with (
        patch("azrael.cli.main.metadata.entry_points", return_value=[ep1, ep2]),
        pytest.raises(RuntimeError, match="Multiple rule sets are installed.*finance, retail"),
    ):
        load_rules(None)


def test_load_rules_selects_named_rule_set_when_multiple_installed():
    fin_rule = _fake_rule("fin_rule")
    ep1 = _make_entry_point("retail", [_fake_rule("retail_rule")])
    ep2 = _make_entry_point("finance", [fin_rule])

    with (
        patch("azrael.cli.main.metadata.entry_points", return_value=[ep1, ep2]),
        patch.object(metadata.EntryPoint, "load", return_value=[fin_rule]),
    ):
        loaded = load_rules("finance")

    assert loaded == [fin_rule]


def test_load_rules_raises_when_no_rule_sets_installed():
    with (
        patch("azrael.cli.main.metadata.entry_points", return_value=[]),
        pytest.raises(RuntimeError, match="No rule sets are installed"),
    ):
        load_rules(None)


def test_load_rules_raises_for_unknown_rule_set():
    ep = _make_entry_point("retail", [_fake_rule()])

    with (
        patch("azrael.cli.main.metadata.entry_points", return_value=[ep]),
        pytest.raises(RuntimeError, match="Unknown rule set 'legal'; available rule sets: retail"),
    ):
        load_rules("legal")

def test_cli_database_path_is_explicit_not_a_module_global():
    """The database path is a CLI argument; no module-level path is mutated."""
    from azrael.cli.main import parse_args

    assert (
        parse_args(["--approved-csv", "approved.csv"]).db_path
        == Path("output/azrael.db")
    )
    assert parse_args(
        ["--db-path", "/tmp/custom.db", "--approved-csv", "approved.csv"]
    ).db_path == Path("/tmp/custom.db")


def test_parse_args_requires_approved_csv_for_default_run_command():
    """Bare invocation (no subcommand defaults to run) must fail without --approved-csv."""
    with pytest.raises(SystemExit):
        parse_args([])


def test_parse_args_requires_approved_csv_for_explicit_run_command():
    with pytest.raises(SystemExit):
        parse_args(["run"])


def test_parse_args_requires_approved_csv_for_treat_command():
    with pytest.raises(SystemExit):
        parse_args(["treat", "--stage-run-id", "abc"])


def test_parse_args_approve_all_flag_defaults_to_false():
    args = parse_args(["treat", "--approved-csv", "a.csv", "--stage-run-id", "x"])
    assert args.approve_all is False

    args = parse_args(["run", "--approved-csv", "a.csv", "--approve-all"])
    assert args.approve_all is True


def test_parse_args_rejects_recreate_db_on_run_command():
    """'run --recreate-db' is refused at parse time: it would wipe the ledger."""
    with pytest.raises(SystemExit):
        parse_args(["run", "--recreate-db", "--approved-csv", "approved.csv"])


def test_stage_still_accepts_recreate_db():
    args = parse_args(["stage", "--config-dir", "cfg", "--recreate-db"])
    assert args.recreate_db is True


def test_run_recreate_db_guard_blocks_unconfirmed_direct_call(tmp_path: Path):
    """Direct Python callers of run() with recreate_db=True must confirm with --yes."""
    from azrael.cli.main import _guard_run_recreate_db

    args = argparse.Namespace(recreate_db=True, yes=False)
    with pytest.raises(SystemExit, match="Refusing to run"):
        _guard_run_recreate_db(args)

    # With --yes the guard passes through.
    args.yes = True
    _guard_run_recreate_db(args)  # does not raise


def test_run_guard_refuses_recreate_db_without_treating(tmp_path: Path):
    """run() invoked directly with recreate_db=True must abort before staging."""
    from azrael.cli.main import run

    args = argparse.Namespace(
        command="run",
        realm_id=1,
        db_path=tmp_path / "guard.db",
        output_dir=tmp_path / "out",
        log_level="INFO",
        config_dir=Path("nonexistent"),
        rule_set=None,
        recreate_db=True,
        yes=False,
        approved_csv=tmp_path / "approved.csv",
        stage_run_id="",
    )
    with pytest.raises(SystemExit, match="Refusing to run"):
        run(args)


def test_read_approved_candidates_supports_optional_approved_column(tmp_path: Path):
    review_csv = tmp_path / "review.csv"
    review_csv.write_text(
        "TargetID,RepositoryName,CollectionName,Approved\n"
        "ACC-123456,CRMAU,sales_order,Y\n"
        "ACC-123456,CRMAU,customer,N\n"
        "EXT-76661,INVSYS,invoice_history,yes\n",
        encoding="utf-8",
    )

    approved = read_approved_candidates(review_csv)
    assert approved == {
        ("ACC-123456", "CRMAU", "sales_order"),
        ("EXT-76661", "INVSYS", "invoice_history"),
    }


@pytest.mark.parametrize(
    "header",
    ["approved", "APPROVED", "Approved ", " Approvals", "Approvals"],
)
def test_read_approved_candidates_recognises_variant_approval_headers(tmp_path: Path, header: str):
    review_csv = tmp_path / "review.csv"
    review_csv.write_text(
        f"TargetID,RepositoryName,CollectionName,{header}\n"
        "ACC-123456,CRMAU,sales_order,Y\n"
        "ACC-123456,CRMAU,customer,N\n",
        encoding="utf-8",
    )

    approved = read_approved_candidates(review_csv)
    assert approved == {("ACC-123456", "CRMAU", "sales_order")}


def test_read_approved_candidates_without_approval_column_requires_opt_in(
    tmp_path: Path,
):
    """An unmarked export must not be read as blanket approval by default."""
    review_csv = tmp_path / "review.csv"
    review_csv.write_text(
        "TargetID,RepositoryName,CollectionName\nACC-123456,CRMAU,sales_order\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="No approval column"):
        read_approved_candidates(review_csv)


def test_read_approved_candidates_approve_all_flag_approves_rows_without_column(
    tmp_path: Path, caplog
):
    review_csv = tmp_path / "review.csv"
    review_csv.write_text(
        "TargetID,RepositoryName,CollectionName\nACC-123456,CRMAU,sales_order\nACC-123456,CRMAU,customer\n",
        encoding="utf-8",
    )

    with caplog.at_level(logging.WARNING, logger="azrael.cli.csv_exporter"):
        approved = read_approved_candidates(review_csv, approve_all=True)

    assert approved == {
        ("ACC-123456", "CRMAU", "sales_order"),
        ("ACC-123456", "CRMAU", "customer"),
    }
    assert "--approve-all" in caplog.text


def test_read_approved_candidates_approve_all_flag_ignored_when_column_present(
    tmp_path: Path,
):
    """With an approval column, per-row marking applies even if --approve-all is given."""
    review_csv = tmp_path / "review.csv"
    review_csv.write_text(
        "TargetID,RepositoryName,CollectionName,Approved\n"
        "ACC-123456,CRMAU,sales_order,Y\n"
        "ACC-123456,CRMAU,customer,N\n",
        encoding="utf-8",
    )

    approved = read_approved_candidates(review_csv, approve_all=True)
    assert approved == {("ACC-123456", "CRMAU", "sales_order")}


def test_read_approved_candidates_warns_on_marked_rows_with_blank_keys(
    tmp_path: Path, caplog
):
    """Marked-approved rows with blank key columns must not vanish silently."""
    review_csv = tmp_path / "review.csv"
    review_csv.write_text(
        "TargetID,RepositoryName,CollectionName,Approved\n"
        "ACC-123456,CRMAU,sales_order,Y\n"
        ",CRMAU,customer,Y\n"
        "ACC-123456,,sales_order,Y\n"
        "ACC-123456,CRMAU,,Y\n"
        ",,customer,N\n",
        encoding="utf-8",
    )

    with caplog.at_level(logging.WARNING, logger="azrael.cli.csv_exporter"):
        approved = read_approved_candidates(review_csv)

    assert approved == {("ACC-123456", "CRMAU", "sales_order")}
    assert "row 3" in caplog.text
    assert "'TargetID'" in caplog.text
    assert "row 4" in caplog.text
    assert "'RepositoryName'" in caplog.text
    assert "row 5" in caplog.text
    assert "'CollectionName'" in caplog.text
    # The unapproved row with blank keys must not produce a warning.
    assert caplog.text.count("will not be treated") == 3


def test_two_step_stage_and_treat_with_custodian_approval(
    tmp_path: Path, synthetic_cli_env
):
    from azrael.cli.main import run_stage

    config_dir = SYNTHETIC_CONFIG_DIR
    db_path = tmp_path / "two_step.db"
    out_dir = tmp_path / "out"

    # Step 1: Stage candidates and export review CSV
    stage_args = parse_args(
        [
            "stage",
            "--config-dir",
            str(config_dir),
            "--db-path",
            str(db_path),
            "--output-dir",
            str(out_dir),
            "--recreate-db",
        ]
    )
    stage_res = run_stage(stage_args)

    review_csv = out_dir / "for_custodian_review.csv"
    assert review_csv.exists()
    with review_csv.open(encoding="utf-8", newline="") as f:
        staged_rows = list(csv.DictReader(f))
    assert len(staged_rows) == 6
    assert not (out_dir / "treatment_summary.csv").exists()

    # Custodian approves T-100001's activity_records row (the scripted collection)
    approved_csv = tmp_path / "approved.csv"
    with approved_csv.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=staged_rows[0].keys())
        writer.writeheader()
        writer.writerows(
            r for r in staged_rows
            if r["TargetID"] == "T-100001"
            and r["CollectionName"] == "activity_records"
        )

    # Step 2: Treat only the approved row. The filtered list has no approval
    # column, so --approve-all opts into blanket approval of its rows.
    main(
        [
            "treat",
            "--db-path",
            str(db_path),
            "--output-dir",
            str(out_dir),
            "--approved-csv",
            str(approved_csv),
            "--stage-run-id",
            stage_res.stage_run_id,
            "--approve-all",
        ]
    )

    with (out_dir / "treatment_summary.csv").open(encoding="utf-8", newline="") as f:
        summary_rows = list(csv.DictReader(f))
    assert [(r["TargetID"], r["CollectionName"]) for r in summary_rows] == [
        ("T-100001", "activity_records")
    ]


def _make_db_with_staged_candidate(
    tmp_path: Path, config_dir: Path, db_name: str = "run_e2e.db"
) -> Path:
    """Run the stage phase and return the resulting database path."""
    from azrael.cli.main import run_stage

    db_path = tmp_path / db_name
    stage_args = parse_args(
        [
            "stage",
            "--config-dir",
            str(config_dir),
            "--db-path",
            str(db_path),
            "--output-dir",
            str(tmp_path / "out"),
            "--recreate-db",
        ]
    )
    run_stage(stage_args)
    return db_path


def _write_approved_csv(
    review_csv: Path,
    approved_csv: Path,
    wanted: tuple[str, str, str],
) -> None:
    with review_csv.open(encoding="utf-8", newline="") as f:
        rows = list(csv.DictReader(f))
    with approved_csv.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=rows[0].keys())
        writer.writeheader()
        writer.writerows(
            r
            for r in rows
            if (r["TargetID"], r["RepositoryName"], r["CollectionName"]) == wanted
        )


def test_run_treat_raises_value_error_when_approved_csv_is_none(
    tmp_path: Path, synthetic_cli_env
):
    """Direct Python callers of run_treat() cannot bypass the approval requirement."""
    config_dir = SYNTHETIC_CONFIG_DIR
    db_path = _make_db_with_staged_candidate(tmp_path, config_dir)

    treat_args = parse_args(
        [
            "treat",
            "--db-path",
            str(db_path),
            "--output-dir",
            str(tmp_path / "out"),
            "--approved-csv",
            str(tmp_path / "approved.csv"),
            "--stage-run-id",
            "abc",
        ]
    )
    treat_args.approved_csv = None

    with pytest.raises(ValueError, match="--approved-csv is required"):
        run_treat(treat_args)


def test_run_treat_raises_file_not_found_when_approved_csv_is_missing(
    tmp_path: Path, synthetic_cli_env
):
    config_dir = SYNTHETIC_CONFIG_DIR
    db_path = _make_db_with_staged_candidate(tmp_path, config_dir)

    treat_args = parse_args(
        [
            "treat",
            "--db-path",
            str(db_path),
            "--output-dir",
            str(tmp_path / "out"),
            "--approved-csv",
            str(tmp_path / "does_not_exist.csv"),
            "--stage-run-id",
            "abc",
        ]
    )

    with pytest.raises(FileNotFoundError, match="Approved CSV not found"):
        run_treat(treat_args)


def test_run_treat_warns_on_unmatched_approved_rows(
    tmp_path: Path, caplog, synthetic_cli_env
):
    """Approved rows matching no staged candidate are logged, not silently dropped."""
    import logging

    from azrael.cli.main import run_stage

    config_dir = SYNTHETIC_CONFIG_DIR
    db_path = tmp_path / "warn.db"
    out_dir = tmp_path / "out"

    stage_args = parse_args(
        [
            "stage",
            "--config-dir",
            str(config_dir),
            "--db-path",
            str(db_path),
            "--output-dir",
            str(out_dir),
            "--recreate-db",
        ]
    )
    stage_res = run_stage(stage_args)

    review_csv = out_dir / "for_custodian_review.csv"
    with review_csv.open(encoding="utf-8", newline="") as f:
        staged_rows = list(csv.DictReader(f))

    # Approve one real staged row plus one row that matches nothing staged.
    approved_csv = tmp_path / "approved.csv"
    with approved_csv.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=staged_rows[0].keys())
        writer.writeheader()
        writer.writerow(
            next(
                r
                for r in staged_rows
                if r["TargetID"] == "T-100001"
                and r["CollectionName"] == "activity_records"
            )
        )
        writer.writerow(
            {
                "TargetID": "ACC-999999",
                "RepositoryName": "NOPE",
                "CollectionName": "ghost",
            }
        )

    treat_args = parse_args(
        [
            "treat",
            "--db-path",
            str(db_path),
            "--output-dir",
            str(out_dir),
            "--approved-csv",
            str(approved_csv),
            "--stage-run-id",
            stage_res.stage_run_id,
            "--approve-all",
        ]
    )
    with caplog.at_level(logging.WARNING, logger="azrael.cli.main"):
        run_treat(treat_args)

    assert "ACC-999999" in caplog.text
    assert "matches no staged candidate" in caplog.text
    # The matching row is still treated despite the unmatched sibling.
    with (out_dir / "treatment_summary.csv").open(encoding="utf-8", newline="") as f:
        summary_rows = list(csv.DictReader(f))
    assert [(r["TargetID"], r["CollectionName"]) for r in summary_rows] == [
        ("T-100001", "activity_records")
    ]


def test_run_treat_summary_labels_headerless_targets_accurately(
    tmp_path: Path, caplog, synthetic_cli_env
):
    """The treatment summary must not call header-less targets "never eligible".

    T-100003 is eligible and staged (the stage summary counts them among the
    eligible targets), but the header provider returns no UDF row for them, so
    they land in the not-treated bucket.  The summary must describe that
    accurately instead of claiming they were never eligible, which contradicts
    the stage summary and the "no header UDF data" warning.
    """
    from azrael.cli.main import run_stage

    config_dir = SYNTHETIC_CONFIG_DIR
    db_path = tmp_path / "label.db"
    out_dir = tmp_path / "out"

    stage_args = parse_args(
        [
            "stage",
            "--config-dir",
            str(config_dir),
            "--db-path",
            str(db_path),
            "--output-dir",
            str(out_dir),
            "--recreate-db",
        ]
    )
    stage_res = run_stage(stage_args)

    review_csv = out_dir / "for_custodian_review.csv"
    with review_csv.open(encoding="utf-8", newline="") as f:
        staged_rows = list(csv.DictReader(f))

    # T-100003 is staged but has no header UDF data; approve their rows so they
    # reach the treatment phase and land in the not-treated bucket.
    t100003_rows = [r for r in staged_rows if r["TargetID"] == "T-100003"]
    assert t100003_rows, "expected T-100003 to be staged in the synthetic config"

    approved_csv = tmp_path / "approved.csv"
    with approved_csv.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=staged_rows[0].keys())
        writer.writeheader()
        writer.writerows(t100003_rows)

    treat_args = parse_args(
        [
            "treat",
            "--db-path",
            str(db_path),
            "--output-dir",
            str(out_dir),
            "--approved-csv",
            str(approved_csv),
            "--stage-run-id",
            stage_res.stage_run_id,
            "--approve-all",
        ]
    )
    with caplog.at_level(logging.INFO, logger="azrael.cli.main"):
        run_treat(treat_args)

    # They are the only approved target and have no header data: nothing is
    # recorded and exactly one target is not treated — described accurately.
    assert "0 recorded" in caplog.text
    assert "1 not treated (provider returned no header UDF data)" in caplog.text
    assert "never eligible" not in caplog.text


def test_run_stage_warns_when_event_sync_fails(
    tmp_path: Path, caplog, synthetic_cli_env
):
    """A failed event sync during staging is surfaced, not silently degraded."""
    from azrael.cli.main import run_stage

    config_dir = SYNTHETIC_CONFIG_DIR

    stage_args = parse_args(
        [
            "stage",
            "--config-dir",
            str(config_dir),
            "--db-path",
            str(tmp_path / "sync_warn.db"),
            "--output-dir",
            str(tmp_path / "out"),
            "--recreate-db",
        ]
    )

    with caplog.at_level(logging.WARNING), patch(
        "azrael.core.pipeline.get_events", side_effect=ConnectionError("upstream down")
    ):
        stage_res = run_stage(stage_args)

    assert stage_res.failed_sync_scripts
    assert "possibly stale event data" in caplog.text


def test_run_stage_warns_when_candidate_fetch_fails(
    tmp_path: Path, caplog, synthetic_cli_env
):
    """A failed candidate fetch during staging is surfaced, not silently degraded."""
    from azrael.cli.main import run_stage

    config_dir = SYNTHETIC_CONFIG_DIR

    stage_args = parse_args(
        [
            "stage",
            "--config-dir",
            str(config_dir),
            "--db-path",
            str(tmp_path / "cand_warn.db"),
            "--output-dir",
            str(tmp_path / "out"),
            "--recreate-db",
        ]
    )

    with caplog.at_level(logging.WARNING), patch(
        "azrael.core.pipeline.get_candidates",
        side_effect=ConnectionError("upstream down"),
    ):
        stage_res = run_stage(stage_args)

    assert stage_res.failed_candidate_scripts
    assert "contributed no candidates" in caplog.text


def test_run_treat_fails_closed_when_no_approved_rows_match_stage_run(
    tmp_path: Path, synthetic_cli_env
):
    """An approved CSV pointing at a stale stage run must not silently under-treat."""
    config_dir = SYNTHETIC_CONFIG_DIR
    db_path = tmp_path / "fail_closed.db"
    out_dir = tmp_path / "out"

    _make_db_with_staged_candidate(tmp_path, config_dir, db_name="fail_closed.db")

    approved_csv = tmp_path / "stale_approved.csv"
    approved_csv.write_text(
        "TargetID,RepositoryName,CollectionName\n"
        "ACC-999999,NOPE,ghost\n",
        encoding="utf-8",
    )

    treat_args = parse_args(
        [
            "treat",
            "--db-path",
            str(db_path),
            "--output-dir",
            str(out_dir),
            "--approved-csv",
            str(approved_csv),
            "--stage-run-id",
            "abc",
            "--approve-all",
        ]
    )

    with pytest.raises(ValueError, match="None of the 1 approved row"):
        run_treat(treat_args)


@pytest.mark.parametrize(
    "csv_content",
    [
        pytest.param(
            "TargetID,Approved\nT-100001,Y\n",
            id="malformed-header",
        ),
        pytest.param(
            "TargetID,RepositoryName,CollectionName,Approved\n"
            "T-100001,SYNTHREPO,activity_records,N\n",
            id="all-rows-rejected",
        ),
    ],
)
def test_run_treat_fails_closed_when_approved_csv_yields_zero_triples(
    tmp_path: Path, csv_content: str, synthetic_cli_env
):
    """A CSV parsing to zero valid triples must not silently treat nothing."""
    config_dir = SYNTHETIC_CONFIG_DIR
    db_path = tmp_path / "zero_triples.db"
    out_dir = tmp_path / "out"

    _make_db_with_staged_candidate(tmp_path, config_dir, db_name="zero_triples.db")

    approved_csv = tmp_path / "zero_triples_approved.csv"
    approved_csv.write_text(csv_content, encoding="utf-8")

    treat_args = parse_args(
        [
            "treat",
            "--db-path",
            str(db_path),
            "--output-dir",
            str(out_dir),
            "--approved-csv",
            str(approved_csv),
            "--stage-run-id",
            "abc",
        ]
    )

    with pytest.raises(ValueError, match="zero valid triples"):
        run_treat(treat_args)


def test_run_treat_fails_closed_when_approved_csv_lacks_approval_column(
    tmp_path: Path, synthetic_cli_env
):
    """An unmarked export must not be treated as blanket approval without --approve-all."""
    config_dir = SYNTHETIC_CONFIG_DIR
    db_path = tmp_path / "no_column.db"
    out_dir = tmp_path / "out"

    _make_db_with_staged_candidate(tmp_path, config_dir, db_name="no_column.db")
    review_csv = out_dir / "for_custodian_review.csv"

    treat_args = parse_args(
        [
            "treat",
            "--db-path",
            str(db_path),
            "--output-dir",
            str(out_dir),
            "--approved-csv",
            str(review_csv),
            "--stage-run-id",
            "abc",
        ]
    )

    with pytest.raises(ValueError, match="No approval column"):
        run_treat(treat_args)


def test_run_treat_rerun_with_same_approved_csv_is_idempotent(
    tmp_path: Path, synthetic_cli_env
):
    """Re-running treat with an already-applied CSV is a safe no-op, not a stale-CSV error."""
    from azrael.cli.main import run_stage

    config_dir = SYNTHETIC_CONFIG_DIR
    db_path = tmp_path / "rerun.db"
    out_dir = tmp_path / "out"

    stage_args = parse_args(
        [
            "stage",
            "--config-dir",
            str(config_dir),
            "--db-path",
            str(db_path),
            "--output-dir",
            str(out_dir),
            "--recreate-db",
        ]
    )
    stage_res = run_stage(stage_args)

    review_csv = out_dir / "for_custodian_review.csv"
    with review_csv.open(encoding="utf-8", newline="") as f:
        staged_rows = list(csv.DictReader(f))

    approved_csv = tmp_path / "approved.csv"
    with approved_csv.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=staged_rows[0].keys())
        writer.writeheader()
        writer.writerow(
            next(
                r
                for r in staged_rows
                if r["TargetID"] == "T-100001"
                and r["CollectionName"] == "activity_records"
            )
        )

    treat_argv = [
        "treat",
        "--db-path",
        str(db_path),
        "--output-dir",
        str(out_dir),
        "--approved-csv",
        str(approved_csv),
        "--stage-run-id",
        stage_res.stage_run_id,
        "--approve-all",
    ]

    main(treat_argv)
    with (out_dir / "treatment_summary.csv").open(encoding="utf-8", newline="") as f:
        first_summary = list(csv.DictReader(f))
    assert [(r["TargetID"], r["CollectionName"]) for r in first_summary] == [
        ("T-100001", "activity_records")
    ]

    # Second pass with the same CSV and stage_run_id: every approved pair is
    # already in the ledger, so the run must succeed as a no-op instead of
    # raising a misleading "stale or mis-typed CSV" error.
    main(treat_argv)
    with (out_dir / "treatment_summary.csv").open(encoding="utf-8", newline="") as f:
        second_summary = list(csv.DictReader(f))
    assert [(r["TargetID"], r["CollectionName"]) for r in second_summary] == [
        ("T-100001", "activity_records")
    ]


def test_run_rerun_with_same_approved_csv_is_idempotent(
    tmp_path: Path, synthetic_cli_env
):
    """The default 'run' command re-run with an already-applied CSV is a safe no-op."""
    config_dir = SYNTHETIC_CONFIG_DIR
    db_path = tmp_path / "run_rerun.db"
    out_dir = tmp_path / "out"

    _make_db_with_staged_candidate(tmp_path, config_dir, db_name="run_rerun.db")
    review_csv = out_dir / "for_custodian_review.csv"

    approved_csv = tmp_path / "approved.csv"
    _write_approved_csv(
        review_csv,
        approved_csv,
        ("T-100001", "SYNTHREPO", "activity_records"),
    )

    run_argv = [
        "run",
        "--config-dir",
        str(config_dir),
        "--db-path",
        str(db_path),
        "--output-dir",
        str(out_dir),
        "--approved-csv",
        str(approved_csv),
        "--approve-all",
    ]

    main(run_argv)
    with (out_dir / "treatment_summary.csv").open(encoding="utf-8", newline="") as f:
        first_summary = list(csv.DictReader(f))
    assert [(r["TargetID"], r["CollectionName"]) for r in first_summary] == [
        ("T-100001", "activity_records")
    ]

    # 'run' re-stages under a fresh stage_run_id; the already-applied approved
    # CSV must still match the re-staged rows and treat nothing a second time.
    main(run_argv)
    with (out_dir / "treatment_summary.csv").open(encoding="utf-8", newline="") as f:
        second_summary = list(csv.DictReader(f))
    assert [(r["TargetID"], r["CollectionName"]) for r in second_summary] == [
        ("T-100001", "activity_records")
    ]


def test_run_end_to_end_treats_only_csv_approved_rows(
    tmp_path: Path, synthetic_cli_env
):
    """main(['run', ...]) stages and treats using only the CSV-approved rows."""
    config_dir = SYNTHETIC_CONFIG_DIR
    db_path = tmp_path / "run_e2e.db"
    out_dir = tmp_path / "out"
    review_csv = out_dir / "for_custodian_review.csv"

    # First pass: stage only, to discover which rows will be staged for review.
    _make_db_with_staged_candidate(tmp_path, config_dir)
    with review_csv.open(encoding="utf-8", newline="") as f:
        staged_rows = list(csv.DictReader(f))

    # The staged set includes T-100002's SYNTHREPO/reference_records row, which
    # is unscripted (no TreatmentScript configured): it can only be recorded
    # when the custodian approves it via the CSV.
    assert ("T-100002", "SYNTHREPO", "reference_records") in {
        (r["TargetID"], r["RepositoryName"], r["CollectionName"]) for r in staged_rows
    }

    # Custodian approves only T-100002/reference_records (unscripted).
    approved_csv = tmp_path / "approved_ext.csv"
    _write_approved_csv(
        review_csv,
        approved_csv,
        ("T-100002", "SYNTHREPO", "reference_records"),
    )

    # Single-step run: re-stages and treats using only the CSV-approved row.
    main(
        [
            "run",
            "--config-dir",
            str(config_dir),
            "--db-path",
            str(db_path),
            "--output-dir",
            str(out_dir),
            "--approved-csv",
            str(approved_csv),
            "--approve-all",
        ]
    )

    with (out_dir / "treatment_summary.csv").open(encoding="utf-8", newline="") as f:
        summary_rows = list(csv.DictReader(f))
    assert [(r["TargetID"], r["CollectionName"]) for r in summary_rows] == [
        ("T-100002", "reference_records")
    ]


def test_main_returns_1_and_logs_error_for_missing_config_files(
    tmp_path: Path, caplog
):
    """Expected operator errors exit 1 with a clean log line, not a traceback."""
    with caplog.at_level(logging.ERROR, logger="azrael.cli.main"):
        rc = main(
            [
                "stage",
                "--config-dir",
                str(tmp_path / "missing-config"),
                "--db-path",
                str(tmp_path / "op_error.db"),
                "--output-dir",
                str(tmp_path / "out"),
            ]
        )
    assert rc == 1
    assert "Missing config file(s)" in caplog.text


def test_main_returns_1_and_logs_unexpected_errors(tmp_path: Path, caplog):
    """Unexpected internal errors exit 1 with a logged traceback, not a crash."""
    with caplog.at_level(logging.ERROR, logger="azrael.cli.main"), patch(
        "azrael.cli.main.run_stage", side_effect=RuntimeError("boom")
    ):
        rc = main(
            [
                "stage",
                "--config-dir",
                str(tmp_path / "cfg"),
                "--db-path",
                str(tmp_path / "unexpected.db"),
                "--output-dir",
                str(tmp_path / "out"),
            ]
        )
    assert rc == 1
    assert "Unexpected error during the run" in caplog.text


def test_parse_args_log_level_rejects_unknown_level():
    """--log-level is constrained to the logging module's level names."""
    with pytest.raises(SystemExit):
        parse_args(["stage", "--log-level", "VERBOSE"])


def test_parse_args_log_defaults():
    args = parse_args(["stage"])
    assert args.log_level == "INFO"
    assert args.log_file is None


def test_main_log_file_writes_persistent_run_log(tmp_path: Path):
    """--log-file keeps a durable record of the run beyond stderr.

    The root logger's handlers are cleared for the duration of the call so
    ``logging.basicConfig`` actually attaches the handlers (it is a no-op when
    the root logger already has handlers, as under pytest's log capture).
    """
    log_file = tmp_path / "logs" / "run.log"
    root = logging.getLogger()
    saved_handlers = root.handlers[:]
    saved_level = root.level
    root.handlers.clear()
    try:
        rc = main(
            [
                "stage",
                "--config-dir",
                str(tmp_path / "missing-config"),
                "--db-path",
                str(tmp_path / "log_file.db"),
                "--output-dir",
                str(tmp_path / "out"),
                "--log-file",
                str(log_file),
            ]
        )
    finally:
        root.handlers[:] = saved_handlers
        root.setLevel(saved_level)

    assert rc == 1
    assert log_file.exists()
    contents = log_file.read_text(encoding="utf-8")
    assert "Missing config file(s)" in contents
    # The richer format carries the logger name, not just the message.
    assert "azrael.cli.main" in contents


def test_sync_configuration_warns_when_udf_file_missing(tmp_path: Path, caplog):
    """A missing user_defined_fields.csv is surfaced before UDFs are cleared."""
    from azrael.cli.backends import DEFAULT_STORAGE_BACKEND, create_store
    from azrael.cli.main import (
        AKA_FILENAME,
        APP_CONFIG_FILENAME,
        EXCLUDES_FILENAME,
        sync_configuration,
    )

    demo_config = REFERENCE_CONFIG_DIR
    store = create_store(DEFAULT_STORAGE_BACKEND, tmp_path / "udf_warn.db")
    sync_configuration(store, demo_config, recreate_db=True)

    with store.connect() as conn:
        seeded = conn.execute("SELECT COUNT(*) FROM UserDefinedField").fetchone()[0]
    assert seeded > 0

    partial_config = tmp_path / "partial-config"
    partial_config.mkdir()
    for name in (APP_CONFIG_FILENAME, EXCLUDES_FILENAME, AKA_FILENAME):
        shutil.copy(demo_config / name, partial_config / name)

    with caplog.at_level(logging.WARNING, logger="azrael.cli.main"):
        sync_configuration(store, partial_config, recreate_db=False)

    assert "user_defined_fields.csv not found" in caplog.text
    with store.connect() as conn:
        remaining = conn.execute("SELECT COUNT(*) FROM UserDefinedField").fetchone()[0]
    assert remaining == 0


def test_parse_args_init_config_defaults():
    args = parse_args(["init-config"])
    assert args.config_dir == Path("config")
    assert args.force is False


def test_init_config_writes_starter_csvs(tmp_path: Path):
    config_dir = tmp_path / "starter"
    assert main(["init-config", "--config-dir", str(config_dir)]) == 0

    for name in CONFIG_TEMPLATE_FILENAMES:
        path = config_dir / name
        assert path.exists(), name
        assert path.read_text(encoding="utf-8").strip(), name

    header = (config_dir / "application_config.csv").read_text(encoding="utf-8").splitlines()[0]
    for field in ("RealmName", "RepositoryTypeName", "CollectionName", "TreatmentTypeName", "JurisdictionName"):
        assert field in header, field


def test_init_config_refuses_to_overwrite_existing_files(tmp_path: Path):
    config_dir = tmp_path / "starter"
    assert main(["init-config", "--config-dir", str(config_dir)]) == 0

    edited = config_dir / "application_config.csv"
    edited.write_text("custom content\n", encoding="utf-8")

    with pytest.raises(SystemExit, match="Refusing to overwrite"):
        main(["init-config", "--config-dir", str(config_dir)])

    assert edited.read_text(encoding="utf-8") == "custom content\n"


def test_init_config_force_overwrites_existing_files(tmp_path: Path):
    config_dir = tmp_path / "starter"
    assert main(["init-config", "--config-dir", str(config_dir)]) == 0

    edited = config_dir / "application_config.csv"
    edited.write_text("custom content\n", encoding="utf-8")

    assert main(["init-config", "--config-dir", str(config_dir), "--force"]) == 0

    content = edited.read_text(encoding="utf-8")
    assert content != "custom content\n"
    assert content.startswith("RealmName,")


def test_init_config_scaffold_syncs_into_fresh_database(tmp_path: Path):
    """The scaffolded CSVs pass the full configuration validation chain."""
    from azrael.cli.backends import DEFAULT_STORAGE_BACKEND, create_store
    from azrael.cli.main import sync_configuration

    config_dir = tmp_path / "starter"
    assert main(["init-config", "--config-dir", str(config_dir)]) == 0

    store = create_store(DEFAULT_STORAGE_BACKEND, tmp_path / "scaffold.db")
    sync_configuration(store, config_dir, recreate_db=True)

    with store.connect() as conn:
        realms = conn.execute("SELECT COUNT(*) FROM Realm").fetchone()[0]
        udfs = conn.execute("SELECT COUNT(*) FROM UserDefinedField").fetchone()[0]
    assert realms == 1
    assert udfs == 2


MINIMAL_TEMPLATE_CONFIG_FILENAMES = (
    "also_known_as_config.csv",
    "application_config.csv",
    "exclusion_config.csv",
    "user_defined_fields.csv",
)

MINIMAL_TEMPLATE_MODULE_FILENAMES = ("__init__.py", "billing.py", "sales.py")


def test_parse_args_init_defaults():
    args = parse_args(["init"])
    assert args.force is False


def test_init_writes_minimal_template_files(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert main(["init"]) == 0

    pyproject = tmp_path / "pyproject.toml"
    assert pyproject.exists()
    pyproject_text = pyproject.read_text(encoding="utf-8")
    for group in ("azrael.rules", "azrael.providers.event", "azrael.providers.treatment"):
        assert group in pyproject_text, group

    for name in MINIMAL_TEMPLATE_CONFIG_FILENAMES:
        path = tmp_path / "config" / name
        assert path.exists(), name
        assert path.read_text(encoding="utf-8").strip(), name

    for package in ("providers", "rules"):
        for name in MINIMAL_TEMPLATE_MODULE_FILENAMES:
            path = tmp_path / "src" / package / name
            assert path.exists(), path


def test_init_refuses_to_overwrite_existing_files(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert main(["init"]) == 0

    edited = tmp_path / "config" / "application_config.csv"
    edited.write_text("custom content\n", encoding="utf-8")

    with pytest.raises(SystemExit, match="Refusing to overwrite"):
        main(["init"])

    assert edited.read_text(encoding="utf-8") == "custom content\n"


def test_init_force_overwrites_existing_files(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert main(["init"]) == 0

    edited = tmp_path / "config" / "application_config.csv"
    edited.write_text("custom content\n", encoding="utf-8")

    assert main(["init", "--force"]) == 0

    content = edited.read_text(encoding="utf-8")
    assert content != "custom content\n"
    assert content.startswith("RealmName,")


def test_parse_args_flush_stage_defaults():
    """``flush-stage`` parses with its own defaults and is not rewritten to ``run``."""
    args = parse_args(["flush-stage"])
    assert args.command == "flush-stage"
    assert args.realm_id == 1
    assert args.storage == "sqlite"
    assert args.db_path == Path("output/azrael.db")


def test_run_flush_stage_clears_staging_tables(tmp_path: Path, synthetic_cli_env):
    """``run_flush_stage`` empties EventStage, CandidateStage, and HeaderStage."""
    from azrael.cli.main import run_stage
    from azrael.sqlite.store import SqliteAzraelStore

    db_path = tmp_path / "flush_stage.db"
    run_stage(
        parse_args(
            [
                "stage",
                "--config-dir",
                str(SYNTHETIC_CONFIG_DIR),
                "--db-path",
                str(db_path),
                "--output-dir",
                str(tmp_path / "out"),
                "--recreate-db",
            ]
        )
    )

    store = SqliteAzraelStore(db_path)
    with store.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM CandidateStage").fetchone()[0] > 0

    assert run_flush_stage(parse_args(["flush-stage", "--db-path", str(db_path)])) == 0

    with store.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM EventStage").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM CandidateStage").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM HeaderStage").fetchone()[0] == 0


def test_run_flush_stage_raises_when_database_missing(tmp_path: Path):
    """Flushing a non-existent database fails loudly instead of silently no-oping."""
    flush_args = parse_args(
        ["flush-stage", "--db-path", str(tmp_path / "missing.db")]
    )
    with pytest.raises(FileNotFoundError, match="Nothing to flush"):
        run_flush_stage(flush_args)


def test_main_flush_stage_clears_staging_end_to_end(
    tmp_path: Path, synthetic_cli_env
):
    """``main(['flush-stage', ...])`` dispatches and empties the staging tables."""
    from azrael.cli.main import run_stage
    from azrael.sqlite.store import SqliteAzraelStore

    db_path = tmp_path / "flush_main.db"
    run_stage(
        parse_args(
            [
                "stage",
                "--config-dir",
                str(SYNTHETIC_CONFIG_DIR),
                "--db-path",
                str(db_path),
                "--output-dir",
                str(tmp_path / "out"),
                "--recreate-db",
            ]
        )
    )

    assert main(["flush-stage", "--db-path", str(db_path)]) == 0

    store = SqliteAzraelStore(db_path)
    with store.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM CandidateStage").fetchone()[0] == 0
