"""Tests for the ``--dryrun`` preflight validation."""

from __future__ import annotations

import argparse
import csv
import logging
from pathlib import Path
from unittest.mock import patch

import pytest
from azrael.cli.dryrun import dryrun_run, dryrun_stage, dryrun_treat, run_dryrun
from azrael.cli.main import main, parse_args, run_stage
from azrael.core.providers import ProviderRegistry
from azrael.core.rules import Rule
from azrael.sqlite.store import SqliteAzraelStore
from conftest import candidate_row, synced_store
from fixtures.synthetic_paths import SYNTHETIC_CONFIG_DIR


class _FakeEventProvider:
    def fetch(self, script_name, context=None):
        return []


class _FakeCandidateProvider:
    def fetch(self, script_name, eligible_targets, context=None):
        return []


class _FakeHeaderProvider:
    def fetch(self, script_name, treated_targets):
        return []


class _FakeTreatmentProvider:
    def execute(self, script_name, candidates):
        return []


def _registries(
    *,
    event=(),
    candidate=(),
    header=(),
    treatment=(),
) -> dict[str, ProviderRegistry]:
    """Four fresh registries pre-populated with the given script names."""
    registries = {
        "event_reg": ProviderRegistry("event"),
        "candidate_reg": ProviderRegistry("candidate"),
        "header_reg": ProviderRegistry("header"),
        "treatment_reg": ProviderRegistry("treatment"),
    }
    for script_name in event:
        registries["event_reg"].register_class(script_name, _FakeEventProvider)
    for script_name in candidate:
        registries["candidate_reg"].register_class(script_name, _FakeCandidateProvider)
    for script_name in header:
        registries["header_reg"].register_class(script_name, _FakeHeaderProvider)
    for script_name in treatment:
        registries["treatment_reg"].register_class(script_name, _FakeTreatmentProvider)
    return registries


def _fake_rule() -> Rule:
    return Rule(
        name="sample_rule",
        outcome="ELIGIBLE",
        reason="Sample reason",
        matches=lambda _: True,
    )


APP_CONFIG_HEADER = (
    "RealmName,RealmHeaderScript,RepositoryTypeName,RepositoryName,"
    "RepositoryDescription,CIID,DataCustodianID,DataCustodianName,"
    "CollectionName,CollectionTypeName,TreatmentTypeName,JurisdictionName,"
    "TreatmentCandidateScript,TreatmentScript,EventTypeName,"
    "EventTypeDescription,TargetEventScript"
)


def _write_minimal_config(
    tmp_path: Path, *, treatment_script: str = "treat"
) -> Path:
    """A one-row config directory whose scripts are all fake-testable names."""
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "application_config.csv").write_text(
        APP_CONFIG_HEADER + "\n"
        "BILLING,hdr,SOR,TestRepo,Test repository,1001,CUST-101,Alex Custodian,"
        f"test_coll,Master Data,Purge,AU,cand,{treatment_script},"
        "last_invoice_date,When last invoiced,evt\n",
        encoding="utf-8",
    )
    (config_dir / "exclusion_config.csv").write_text(
        "TargetID,Name,Reason,DataCustodianID,DataCustodianName,CreatedDate\n",
        encoding="utf-8",
    )
    (config_dir / "also_known_as_config.csv").write_text(
        "TargetID1,TargetName1,TargetID2,TargetName2,DataCustodianID,"
        "DataCustodianName,CreatedDate\n",
        encoding="utf-8",
    )
    return config_dir


def _stage_args(config_dir: Path, db_path: Path) -> argparse.Namespace:
    return argparse.Namespace(config_dir=config_dir, db_path=db_path, rule_set=None)


def _treat_args(
    db_path: Path,
    approved_csv: Path,
    stage_run_id: str = "run-1",
    approve_all: bool = False,
    realm_id: int = 2,
) -> argparse.Namespace:
    return argparse.Namespace(
        realm_id=realm_id,
        db_path=db_path,
        approved_csv=approved_csv,
        stage_run_id=stage_run_id,
        approve_all=approve_all,
    )


def _stage_one_candidate(store: SqliteAzraelStore) -> None:
    """Stage one candidate for the CRMAU sales_order collection (scripted)."""
    with store.connect() as conn:
        repo_id = conn.execute(
            "SELECT RepositoryID FROM Repository WHERE RepositoryName = 'CRMAU'"
        ).fetchone()[0]
        coll_id = conn.execute(
            "SELECT CollectionID FROM Collection "
            "WHERE CollectionName = 'sales_order' AND RepositoryID = ?",
            (repo_id,),
        ).fetchone()[0]
        jur_id = conn.execute(
            "SELECT JurisdictionID FROM Jurisdiction WHERE JurisdictionName = 'AU'"
        ).fetchone()[0]
    store.stage_candidates(
        [
            candidate_row(
                "ACC-123456",
                RepositoryID=repo_id,
                CollectionID=coll_id,
                JurisdictionID=jur_id,
            )
        ],
        realm_id=2,
        stage_run_id="run-1",
    )


def _write_approved_csv(path: Path, triples: list[tuple[str, str, str]]) -> Path:
    with path.open("w", encoding="utf-8", newline="") as csvfile:
        writer = csv.writer(csvfile)
        writer.writerow(["TargetID", "RepositoryName", "CollectionName", "Approved"])
        for target_id, repo_name, coll_name in triples:
            writer.writerow([target_id, repo_name, coll_name, "Y"])
    return path


def test_provider_registry_membership():
    registry = ProviderRegistry("event")
    registry.register_class("a", _FakeEventProvider)
    assert "a" in registry
    assert "b" not in registry


def test_dryrun_stage_passes_with_registered_scripts(tmp_path: Path):
    config_dir = _write_minimal_config(tmp_path)
    db_path = tmp_path / "never_created.db"
    regs = _registries(
        event={"evt"}, candidate={"cand"}, header={"hdr"}, treatment={"treat"}
    )

    with patch("azrael.cli.dryrun.load_rules", return_value=[_fake_rule()]):
        report = dryrun_stage(_stage_args(config_dir, db_path), **regs)

    assert report.passed
    assert any("evt" in message for message in report.ok)
    assert not report.warnings, "a fully scripted config should not warn"
    assert not db_path.exists(), "dry run must not create the database file"


def test_dryrun_stage_fails_on_unregistered_treatment_script(tmp_path: Path):
    config_dir = _write_minimal_config(tmp_path)
    regs = _registries(
        event={"evt"}, candidate={"cand"}, header={"hdr"}, treatment=set()
    )

    with patch("azrael.cli.dryrun.load_rules", return_value=[_fake_rule()]):
        report = dryrun_stage(_stage_args(config_dir, tmp_path / "x.db"), **regs)

    assert not report.passed
    assert any(
        "treat" in failure and "treatment provider registry" in failure
        for failure in report.failures
    )


def test_dryrun_stage_fails_on_invalid_config_value(tmp_path: Path):
    config_dir = _write_minimal_config(tmp_path)
    app_config = config_dir / "application_config.csv"
    app_config.write_text(
        app_config.read_text(encoding="utf-8").replace("SOR", "NOPE"),
        encoding="utf-8",
    )
    regs = _registries(
        event={"evt"}, candidate={"cand"}, header={"hdr"}, treatment={"treat"}
    )

    with patch("azrael.cli.dryrun.load_rules", return_value=[_fake_rule()]):
        report = dryrun_stage(_stage_args(config_dir, tmp_path / "x.db"), **regs)

    assert not report.passed
    assert any("Config validation failed" in failure for failure in report.failures)


def test_dryrun_stage_fails_on_missing_config_files(tmp_path: Path):
    regs = _registries()

    report = dryrun_stage(_stage_args(tmp_path / "empty", tmp_path / "x.db"), **regs)

    assert not report.passed
    assert any("Missing config file" in failure for failure in report.failures)


def test_dryrun_stage_warns_on_unscripted_collection(tmp_path: Path):
    config_dir = _write_minimal_config(tmp_path, treatment_script="")
    regs = _registries(
        event={"evt"}, candidate={"cand"}, header={"hdr"}, treatment=set()
    )

    with patch("azrael.cli.dryrun.load_rules", return_value=[_fake_rule()]):
        report = dryrun_stage(_stage_args(config_dir, tmp_path / "x.db"), **regs)

    assert report.passed
    assert any("unscripted" in warning for warning in report.warnings)


def test_dryrun_stage_fails_when_rule_set_cannot_load(tmp_path: Path):
    config_dir = _write_minimal_config(tmp_path)
    regs = _registries(
        event={"evt"}, candidate={"cand"}, header={"hdr"}, treatment={"treat"}
    )

    with patch(
        "azrael.cli.dryrun.load_rules",
        side_effect=RuntimeError("No rule sets are installed"),
    ):
        report = dryrun_stage(_stage_args(config_dir, tmp_path / "x.db"), **regs)

    assert not report.passed
    assert any("Rule set could not be loaded" in failure for failure in report.failures)


def test_dryrun_treat_passes_with_registered_scripts(tmp_path: Path):
    store = synced_store(tmp_path)
    _stage_one_candidate(store)
    approved_csv = _write_approved_csv(
        tmp_path / "approved.csv", [("ACC-123456", "CRMAU", "sales_order")]
    )
    regs = _registries(header={"find_sales_header"}, treatment={"purge_crmau_sales_order"})

    report = dryrun_treat(
        _treat_args(store.db_path, approved_csv),
        header_reg=regs["header_reg"],
        treatment_reg=regs["treatment_reg"],
    )

    assert report.passed
    assert any("purge_crmau_sales_order" in message for message in report.ok)
    with store.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM TreatmentSummary").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM TreatedTarget").fetchone()[0] == 0


def test_dryrun_treat_fails_on_unregistered_treatment_script(tmp_path: Path):
    store = synced_store(tmp_path)
    _stage_one_candidate(store)
    approved_csv = _write_approved_csv(
        tmp_path / "approved.csv", [("ACC-123456", "CRMAU", "sales_order")]
    )
    regs = _registries(header={"find_sales_header"}, treatment=set())

    report = dryrun_treat(
        _treat_args(store.db_path, approved_csv),
        header_reg=regs["header_reg"],
        treatment_reg=regs["treatment_reg"],
    )

    assert not report.passed
    assert any(
        "purge_crmau_sales_order" in failure and "treatment provider registry" in failure
        for failure in report.failures
    )


def test_dryrun_treat_fails_when_database_missing(tmp_path: Path):
    approved_csv = _write_approved_csv(
        tmp_path / "approved.csv", [("ACC-123456", "CRMAU", "sales_order")]
    )

    report = dryrun_treat(_treat_args(tmp_path / "missing.db", approved_csv))

    assert not report.passed
    assert any("Database not found" in failure for failure in report.failures)


def test_dryrun_treat_fails_on_stale_approved_csv(tmp_path: Path):
    store = synced_store(tmp_path)
    approved_csv = _write_approved_csv(
        tmp_path / "approved.csv", [("ACC-123456", "CRMAU", "sales_order")]
    )

    report = dryrun_treat(_treat_args(store.db_path, approved_csv))

    assert not report.passed
    assert any("match any staged candidate" in failure for failure in report.failures)


def test_dryrun_treat_fails_when_approved_csv_lacks_approval_column(tmp_path: Path):
    store = synced_store(tmp_path)
    _stage_one_candidate(store)
    approved_csv = tmp_path / "approved.csv"
    approved_csv.write_text(
        "TargetID,RepositoryName,CollectionName\nACC-123456,CRMAU,sales_order\n",
        encoding="utf-8",
    )

    report = dryrun_treat(_treat_args(store.db_path, approved_csv))

    assert not report.passed
    assert any("No approval column" in failure for failure in report.failures)


def test_dryrun_treat_approve_all_accepts_unmarked_csv(tmp_path: Path):
    store = synced_store(tmp_path)
    _stage_one_candidate(store)
    approved_csv = tmp_path / "approved.csv"
    approved_csv.write_text(
        "TargetID,RepositoryName,CollectionName\nACC-123456,CRMAU,sales_order\n",
        encoding="utf-8",
    )

    report = dryrun_treat(
        _treat_args(store.db_path, approved_csv, approve_all=True)
    )

    assert any("Approved CSV parsed" in message for message in report.ok)


def test_dryrun_run_passes_with_valid_inputs(tmp_path: Path):
    config_dir = _write_minimal_config(tmp_path)
    approved_csv = _write_approved_csv(
        tmp_path / "approved.csv", [("ACC-123456", "TestRepo", "test_coll")]
    )
    args = _stage_args(config_dir, tmp_path / "never.db")
    args.approved_csv = approved_csv
    regs = _registries(
        event={"evt"}, candidate={"cand"}, header={"hdr"}, treatment={"treat"}
    )

    with patch("azrael.cli.dryrun.load_rules", return_value=[_fake_rule()]):
        report = dryrun_run(args, **regs)

    assert report.passed
    assert any("Approved CSV parsed" in message for message in report.ok)


def test_dryrun_run_fails_on_empty_approved_csv(tmp_path: Path):
    config_dir = _write_minimal_config(tmp_path)
    approved_csv = _write_approved_csv(tmp_path / "approved.csv", [])
    args = _stage_args(config_dir, tmp_path / "never.db")
    args.approved_csv = approved_csv
    regs = _registries(
        event={"evt"}, candidate={"cand"}, header={"hdr"}, treatment={"treat"}
    )

    with patch("azrael.cli.dryrun.load_rules", return_value=[_fake_rule()]):
        report = dryrun_run(args, **regs)

    assert not report.passed
    assert any("zero valid triples" in failure for failure in report.failures)


def test_dryrun_run_fails_when_approved_csv_lacks_approval_column(tmp_path: Path):
    config_dir = _write_minimal_config(tmp_path)
    approved_csv = tmp_path / "approved.csv"
    approved_csv.write_text(
        "TargetID,RepositoryName,CollectionName\nACC-123456,TestRepo,test_coll\n",
        encoding="utf-8",
    )
    args = _stage_args(config_dir, tmp_path / "never.db")
    args.approved_csv = approved_csv
    regs = _registries(
        event={"evt"}, candidate={"cand"}, header={"hdr"}, treatment={"treat"}
    )

    with patch("azrael.cli.dryrun.load_rules", return_value=[_fake_rule()]):
        report = dryrun_run(args, **regs)

    assert not report.passed
    assert any("No approval column" in failure for failure in report.failures)


def test_dryrun_run_includes_stage_failures(tmp_path: Path):
    config_dir = _write_minimal_config(tmp_path)
    approved_csv = _write_approved_csv(
        tmp_path / "approved.csv", [("ACC-123456", "TestRepo", "test_coll")]
    )
    args = _stage_args(config_dir, tmp_path / "never.db")
    args.approved_csv = approved_csv
    regs = _registries(
        event={"evt"}, candidate={"cand"}, header={"hdr"}, treatment=set()
    )

    with patch("azrael.cli.dryrun.load_rules", return_value=[_fake_rule()]):
        report = dryrun_run(args, **regs)

    assert not report.passed
    assert any("treat" in failure for failure in report.failures)
    assert any("Approved CSV parsed" in message for message in report.ok)


def _patched_dryrun_registries(**script_names):
    regs = _registries(**script_names)
    return (
        patch("azrael.cli.dryrun.event_registry", regs["event_reg"]),
        patch("azrael.cli.dryrun.candidate_registry", regs["candidate_reg"]),
        patch("azrael.cli.dryrun.header_registry", regs["header_reg"]),
        patch("azrael.cli.dryrun.treatment_registry", regs["treatment_reg"]),
    )


def test_run_dryrun_returns_zero_and_warns_on_recreate_db(
    tmp_path: Path, capsys
):
    config_dir = _write_minimal_config(tmp_path)
    args = parse_args(
        [
            "stage",
            "--dryrun",
            "--recreate-db",
            "--config-dir",
            str(config_dir),
            "--db-path",
            str(tmp_path / "never.db"),
        ]
    )
    patches = _patched_dryrun_registries(
        event={"evt"}, candidate={"cand"}, header={"hdr"}, treatment={"treat"}
    )

    with (
        patch("azrael.cli.dryrun.discover_all_providers"),
        patch("azrael.cli.dryrun.load_rules", return_value=[_fake_rule()]),
        patches[0],
        patches[1],
        patches[2],
        patches[3],
    ):
        exit_code = run_dryrun(args)

    assert exit_code == 0
    out = capsys.readouterr().out
    assert "PASSED" in out
    assert "--recreate-db is ignored" in out
    assert not (tmp_path / "never.db").exists()


def test_run_dryrun_logs_report(tmp_path: Path, caplog):
    """The rendered report is mirrored into the run log, not just stdout."""
    config_dir = _write_minimal_config(tmp_path)
    args = parse_args(
        [
            "stage",
            "--dryrun",
            "--config-dir",
            str(config_dir),
            "--db-path",
            str(tmp_path / "never.db"),
        ]
    )
    patches = _patched_dryrun_registries(
        event={"evt"}, candidate={"cand"}, header={"hdr"}, treatment={"treat"}
    )

    with (
        caplog.at_level(logging.INFO, logger="azrael.cli.dryrun"),
        patch("azrael.cli.dryrun.discover_all_providers"),
        patch("azrael.cli.dryrun.load_rules", return_value=[_fake_rule()]),
        patches[0],
        patches[1],
        patches[2],
        patches[3],
    ):
        exit_code = run_dryrun(args)

    assert exit_code == 0
    assert "=== Azrael dry run: stage ===" in caplog.text
    assert "[OK]" in caplog.text
    assert "Dry run PASSED" in caplog.text


def test_run_dryrun_logs_failures_at_error_level(tmp_path: Path, caplog):
    """A failing dry run records its findings at ERROR in the run log."""
    config_dir = _write_minimal_config(tmp_path)
    args = parse_args(
        [
            "stage",
            "--dryrun",
            "--config-dir",
            str(config_dir),
            "--db-path",
            str(tmp_path / "never.db"),
        ]
    )
    patches = _patched_dryrun_registries(
        event={"evt"}, candidate={"cand"}, header={"hdr"}, treatment=set()
    )

    with (
        caplog.at_level(logging.INFO, logger="azrael.cli.dryrun"),
        patch("azrael.cli.dryrun.discover_all_providers"),
        patch("azrael.cli.dryrun.load_rules", return_value=[_fake_rule()]),
        patches[0],
        patches[1],
        patches[2],
        patches[3],
    ):
        exit_code = run_dryrun(args)

    assert exit_code == 1
    assert "[FAIL]" in caplog.text
    assert "Dry run FAILED" in caplog.text


def test_dryrun_treat_honours_explicitly_empty_registry(tmp_path: Path):
    """An explicitly passed empty registry is not replaced by the global one.

    ``ProviderRegistry`` defines ``__len__``, so an empty registry is falsy;
    the default-registry fallback must key off ``is None``, not truthiness.
    """
    store = synced_store(tmp_path)
    _stage_one_candidate(store)
    approved_csv = _write_approved_csv(
        tmp_path / "approved.csv", [("ACC-123456", "CRMAU", "sales_order")]
    )
    regs = _registries(header={"find_sales_header"})
    populated = _registries(treatment={"purge_crmau_sales_order"})["treatment_reg"]

    with patch("azrael.cli.dryrun.treatment_registry", populated):
        report = dryrun_treat(
            _treat_args(store.db_path, approved_csv),
            header_reg=regs["header_reg"],
            treatment_reg=regs["treatment_reg"],
        )

    assert not report.passed
    assert any(
        "purge_crmau_sales_order" in failure and "treatment provider registry" in failure
        for failure in report.failures
    )


def test_run_dryrun_returns_one_on_failure(tmp_path: Path, capsys):
    config_dir = _write_minimal_config(tmp_path)
    args = parse_args(
        [
            "stage",
            "--dryrun",
            "--config-dir",
            str(config_dir),
            "--db-path",
            str(tmp_path / "never.db"),
        ]
    )
    patches = _patched_dryrun_registries(
        event={"evt"}, candidate={"cand"}, header={"hdr"}, treatment=set()
    )

    with (
        patch("azrael.cli.dryrun.discover_all_providers"),
        patch("azrael.cli.dryrun.load_rules", return_value=[_fake_rule()]),
        patches[0],
        patches[1],
        patches[2],
        patches[3],
    ):
        exit_code = run_dryrun(args)

    assert exit_code == 1
    out = capsys.readouterr().out
    assert "FAILED" in out
    assert "treat" in out


def test_main_dryrun_flag_dispatches_without_touching_database(
    tmp_path: Path, capsys
):
    config_dir = _write_minimal_config(tmp_path)
    patches = _patched_dryrun_registries(
        event={"evt"}, candidate={"cand"}, header={"hdr"}, treatment={"treat"}
    )

    with (
        patch("azrael.cli.dryrun.discover_all_providers"),
        patch("azrael.cli.dryrun.load_rules", return_value=[_fake_rule()]),
        patches[0],
        patches[1],
        patches[2],
        patches[3],
    ):
        exit_code = main(
            [
                "stage",
                "--dryrun",
                "--config-dir",
                str(config_dir),
                "--db-path",
                str(tmp_path / "never.db"),
                "--output-dir",
                str(tmp_path / "out"),
            ]
        )

    assert exit_code == 0
    assert "PASSED" in capsys.readouterr().out
    assert not (tmp_path / "never.db").exists()
    assert not (tmp_path / "out").exists()


def test_dryrun_stage_passes_for_synthetic_config(
    tmp_path: Path, synthetic_cli_env
):
    """The synthetic config must pass preflight with the registered stubs."""
    args = parse_args(
        [
            "stage",
            "--dryrun",
            "--config-dir",
            str(SYNTHETIC_CONFIG_DIR),
            "--db-path",
            str(tmp_path / "never.db"),
        ]
    )

    with patch("azrael.cli.dryrun.load_rules", return_value=[_fake_rule()]):
        exit_code = run_dryrun(args)

    assert exit_code == 0
    assert not (tmp_path / "never.db").exists()


def test_treat_dryrun_via_main_after_real_stage(
    tmp_path: Path, capsys, synthetic_cli_env
):
    """A real stage followed by a dry-run treat leaves the ledger untouched."""
    db_path = tmp_path / "e2e.db"
    out_dir = tmp_path / "out"
    stage_args = parse_args(
        [
            "stage",
            "--config-dir",
            str(SYNTHETIC_CONFIG_DIR),
            "--db-path",
            str(db_path),
            "--output-dir",
            str(out_dir),
            "--recreate-db",
        ]
    )
    stage_res = run_stage(stage_args)

    review_csv = out_dir / "for_custodian_review.csv"
    with review_csv.open(encoding="utf-8", newline="") as csvfile:
        rows = list(csv.DictReader(csvfile))
    approved_csv = tmp_path / "approved.csv"
    with approved_csv.open("w", encoding="utf-8", newline="") as csvfile:
        writer = csv.DictWriter(csvfile, fieldnames=rows[0].keys())
        writer.writeheader()
        writer.writerows(
            row
            for row in rows
            if row["TargetID"] == "T-100001"
            and row["CollectionName"] == "activity_records"
        )

    exit_code = main(
        [
            "treat",
            "--dryrun",
            "--db-path",
            str(db_path),
            "--approved-csv",
            str(approved_csv),
            "--stage-run-id",
            stage_res.stage_run_id,
            "--approve-all",
            "--log-level",
            "WARNING",
        ]
    )

    assert exit_code == 0
    out = capsys.readouterr().out
    assert "PASSED" in out
    assert "purge_synth_activity" in out

    store = SqliteAzraelStore(db_path)
    with store.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM TreatmentSummary").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM TreatedTarget").fetchone()[0] == 0


def test_dryrun_duckdb_validation_temp_dir_is_cleaned_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The duckdb validation temp dir is removed once the session is dropped."""
    import gc
    import tempfile

    from azrael.cli.dryrun import _build_duckdb_validation_db
    from conftest import AKA_CSV, APP_CONFIG_CSV, EXCLUDES_CSV, UDF_CSV

    real_mkdtemp = tempfile.mkdtemp
    created: list[str] = []

    def capture_mkdtemp(*args, **kwargs):
        path = real_mkdtemp(*args, **kwargs)
        created.append(path)
        return path

    monkeypatch.setattr(tempfile, "mkdtemp", capture_mkdtemp)

    files = {
        "app_config": APP_CONFIG_CSV,
        "udf": UDF_CSV,
        "excludes": EXCLUDES_CSV,
        "aka": AKA_CSV,
    }
    session = _build_duckdb_validation_db(files)
    assert created, "expected a temp dir to be created"
    tmp_dir = Path(created[0])
    assert tmp_dir.exists()

    session.close()
    del session
    gc.collect()

    assert not tmp_dir.exists()


def test_dryrun_stage_catches_malformed_config_csv(tmp_path: Path):
    """A config CSV that trips csv.Error is reported as a failure, not raised."""
    config_dir = _write_minimal_config(tmp_path)
    regs = _registries(
        event={"evt"}, candidate={"cand"}, header={"hdr"}, treatment={"treat"}
    )
    old_limit = csv.field_size_limit()
    csv.field_size_limit(5)
    try:
        with patch("azrael.cli.dryrun.load_rules", return_value=[_fake_rule()]):
            report = dryrun_stage(_stage_args(config_dir, tmp_path / "x.db"), **regs)
    finally:
        csv.field_size_limit(old_limit)

    assert not report.passed
    assert any("Config validation failed" in failure for failure in report.failures)


def test_dryrun_stage_catches_directory_config_csv(tmp_path: Path):
    """A config path that is a directory (OSError) is reported, not raised."""
    config_dir = _write_minimal_config(tmp_path)
    app_config = config_dir / "application_config.csv"
    app_config.unlink()
    app_config.mkdir()
    regs = _registries(
        event={"evt"}, candidate={"cand"}, header={"hdr"}, treatment={"treat"}
    )

    report = dryrun_stage(_stage_args(config_dir, tmp_path / "x.db"), **regs)

    assert not report.passed
    assert any("Config validation failed" in failure for failure in report.failures)


def test_dryrun_treat_catches_malformed_approved_csv(tmp_path: Path):
    """An approved CSV that trips csv.Error is reported as a failure, not raised."""
    store = synced_store(tmp_path)
    _stage_one_candidate(store)
    approved_csv = _write_approved_csv(
        tmp_path / "approved.csv", [("ACC-123456", "CRMAU", "sales_order")]
    )
    old_limit = csv.field_size_limit()
    csv.field_size_limit(5)
    try:
        report = dryrun_treat(_treat_args(store.db_path, approved_csv))
    finally:
        csv.field_size_limit(old_limit)

    assert not report.passed
    assert report.failures


def test_dryrun_treat_catches_directory_approved_csv(tmp_path: Path):
    """An approved CSV path that is a directory (OSError) is reported, not raised."""
    store = synced_store(tmp_path)
    _stage_one_candidate(store)
    approved_dir = tmp_path / "approved_dir"
    approved_dir.mkdir()

    report = dryrun_treat(_treat_args(store.db_path, approved_dir))

    assert not report.passed
    assert any("directory" in failure.lower() for failure in report.failures)
