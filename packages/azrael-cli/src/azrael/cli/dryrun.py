"""Preflight dry-run validation for the Azrael CLI.

``--dryrun`` answers "is everything configured to actually work?" without
executing anything destructive: no treatment script runs, no staging or
ledger rows are written, and no report CSVs are exported.

* ``stage --dryrun`` seeds a throwaway database from the config CSVs so every
  config validator runs exactly as it would in a real run, then checks that
  each script name referenced by the configuration resolves against the
  provider registries and that the rule set loads.
* ``treat --dryrun`` reads the existing database with SELECT-only queries to
  confirm the approved CSV matches staged candidates for the given stage run
  and that the scripts those candidates need are registered.
* ``run --dryrun`` combines the stage checks with an approved-CSV parse check
  (candidate matching is skipped because no stage run is performed).

No provider ``fetch``/``execute`` method is ever called, so the stage check is
safe to run against production configuration.
"""

from __future__ import annotations

import argparse
import csv
import logging
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from azrael.core.models import (
    MISSING_TREATMENT_SCRIPT,
    normalize_collection_id,
    normalize_target_id,
)
from azrael.core.providers import (
    ProviderRegistry,
    candidate_registry,
    discover_all_providers,
    event_registry,
    header_registry,
    treatment_registry,
)
from azrael.sqlite.config import (
    seed_also_known_as_from_csv,
    seed_app_config_from_csv,
    seed_excludes_from_csv,
    seed_user_defined_fields,
)

from .backends import DEFAULT_STORAGE_BACKEND, create_store
from .csv_exporter import read_approved_candidates
from .main import _config_files, _resolve_approved_pairs, load_rules

logger = logging.getLogger(__name__)


@dataclass
class DryRunReport:
    """Findings collected by one dry-run phase, rendered for stdout."""

    title: str
    ok: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        """True when no failure was recorded."""
        return not self.failures

    def render(self) -> str:
        lines = [f"=== Azrael dry run: {self.title} ==="]
        for message in self.ok:
            lines.append(f"[OK]   {message}")
        for message in self.warnings:
            lines.append(f"[WARN] {message}")
        for message in self.failures:
            lines.append(f"[FAIL] {message}")
        lines.append("")
        if self.passed:
            lines.append("Dry run PASSED: nothing was executed or modified.")
        else:
            lines.append(f"Dry run FAILED: {len(self.failures)} problem(s) found.")
        return "\n".join(lines)

    def log(self) -> None:
        """Mirror the rendered report into the run log.

        The report is printed to stdout for the operator; the same findings
        are logged so a persistent run log (``--log-file``) or any log
        capture contains the dry-run outcome instead of only the exit code.
        """
        logger.info("=== Azrael dry run: %s ===", self.title)
        for message in self.ok:
            logger.info("[OK]   %s", message)
        for message in self.warnings:
            logger.warning("[WARN] %s", message)
        for message in self.failures:
            logger.error("[FAIL] %s", message)
        if self.passed:
            logger.info("Dry run PASSED: nothing was executed or modified.")
        else:
            logger.error("Dry run FAILED: %d problem(s) found.", len(self.failures))


def _build_validation_db(store: Any, files: dict[str, Path], backend: str) -> Any:
    """Seed a throwaway database from the config CSVs.

    Mirrors the backend's ``recreate_database`` so every config validator runs
    exactly as it would in a real run, while the operator's database is never
    touched.  For SQLite an in-memory connection is used; for DuckDB a
    temporary Parquet data directory is created, seeded, and an open session
    is returned for read-only queries.

    The caller must close the returned connection/session.
    """
    if backend == "duckdb":
        return _build_duckdb_validation_db(files)

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.executescript(store.schema_sql())
    conn.executescript(store.reference_seed_sql())
    seed_app_config_from_csv(conn, files["app_config"])
    seed_user_defined_fields(conn, files["udf"])
    seed_excludes_from_csv(conn, files["excludes"])
    seed_also_known_as_from_csv(conn, files["aka"])
    return conn


def _build_duckdb_validation_db(files: dict[str, Path]) -> Any:
    """Seed a temp-dir DuckDB+Parquet store and return an open session.

    The session reads the committed Parquet state written by
    ``recreate_database``; no writes are made, so ``close()`` simply
    discards the transaction.  The temp directory is removed once the
    returned session is garbage-collected (the CLI drops it right after
    ``close()``); a failed seeding attempt removes it immediately.

    DuckDB errors are re-raised as :class:`ValueError` so the caller's
    existing exception handling covers both backends uniformly.
    """
    import shutil
    import tempfile
    import weakref

    import duckdb
    from azrael.duckdb.config import recreate_database
    from azrael.duckdb.store import DuckDbParquetStore, _ParquetSession

    tmp_dir = Path(tempfile.mkdtemp(prefix="azrael-dryrun-"))
    try:
        store = DuckDbParquetStore(tmp_dir)
        recreate_database(
            store,
            app_config_csv=files["app_config"],
            udf_csv=files["udf"],
            excludes_csv=files["excludes"],
            aka_csv=files["aka"],
        )
        session = _ParquetSession(tmp_dir)
        session.open()
    except duckdb.Error as exc:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise ValueError(str(exc)) from exc
    except Exception:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise

    # The directory must outlive the seeding phase (the session reads it),
    # so tie its removal to the session's lifetime: once the caller closes
    # the session and drops it, CPython's refcounting triggers this
    # finalizer and the temp dir disappears.
    weakref.finalize(session, shutil.rmtree, tmp_dir, ignore_errors=True)
    return session


def _resolve_script_names(
    conn: Any,
    registry: ProviderRegistry,
    sql: str,
    label: str,
    report: DryRunReport,
) -> None:
    """Check every script name returned by *sql* is registered in *registry*."""
    names = sorted({row[0] for row in conn.execute(sql) if row[0]})
    if not names:
        report.ok.append(f"No {label.lower()} scripts configured.")
        return
    unresolved = [name for name in names if name not in registry]
    if unresolved:
        report.failures.append(
            f"{label} script(s) not registered in the {registry.domain_name} "
            f"provider registry: {', '.join(unresolved)}."
        )
    else:
        report.ok.append(f"{label} script(s) resolved: {', '.join(names)}.")


def dryrun_stage(
    args: argparse.Namespace,
    *,
    event_reg: ProviderRegistry | None = None,
    candidate_reg: ProviderRegistry | None = None,
    header_reg: ProviderRegistry | None = None,
    treatment_reg: ProviderRegistry | None = None,
) -> DryRunReport:
    """Validate stage configuration: config CSVs, rules, and provider wiring."""
    # Explicit ``is None`` checks, not ``or``: an empty registry is a valid
    # deliberate choice (ProviderRegistry is falsy when empty via __len__).
    event_reg = event_registry if event_reg is None else event_reg
    candidate_reg = candidate_registry if candidate_reg is None else candidate_reg
    header_reg = header_registry if header_reg is None else header_reg
    treatment_reg = treatment_registry if treatment_reg is None else treatment_reg

    report = DryRunReport(title="stage")

    files = _config_files(args.config_dir)
    required = {name: path for name, path in files.items() if name != "udf"}
    missing = [path for path in required.values() if not path.exists()]
    if missing:
        report.failures.append(
            f"Missing config file(s) in {args.config_dir}: "
            + ", ".join(str(path) for path in missing)
        )
        return report

    backend = getattr(args, "storage", DEFAULT_STORAGE_BACKEND)
    store = create_store(backend, args.db_path)
    try:
        conn = _build_validation_db(store, files, backend)
    except (sqlite3.Error, ValueError, OSError, csv.Error) as exc:
        report.failures.append(f"Config validation failed: {exc}")
        return report

    seeded = [
        files[name].name
        for name in ("app_config", "udf", "excludes", "aka")
        if files[name].exists()
    ]
    report.ok.append(f"Config CSVs validated: {', '.join(seeded)}.")

    try:
        rules = load_rules(args.rule_set)
    except RuntimeError as exc:
        report.failures.append(f"Rule set could not be loaded: {exc}")
    else:
        detail = f" (rule set {args.rule_set!r})" if args.rule_set else ""
        report.ok.append(f"Rule set loaded with {len(rules)} rule(s){detail}.")

    _resolve_script_names(
        conn,
        event_reg,
        "SELECT DISTINCT TargetEventScript FROM EventType "
        "WHERE TargetEventScript IS NOT NULL",
        "Event",
        report,
    )
    _resolve_script_names(
        conn,
        candidate_reg,
        "SELECT DISTINCT TreatmentCandidateScript FROM Collection "
        "WHERE TreatmentCandidateScript IS NOT NULL",
        "Candidate",
        report,
    )
    _resolve_script_names(
        conn,
        header_reg,
        "SELECT DISTINCT RealmHeaderScript FROM Realm "
        "WHERE RealmHeaderScript IS NOT NULL",
        "Header",
        report,
    )
    _resolve_script_names(
        conn,
        treatment_reg,
        "SELECT DISTINCT TreatmentScript FROM Collection "
        "WHERE TreatmentScript IS NOT NULL",
        "Treatment",
        report,
    )

    unscripted = conn.execute(
        "SELECT COUNT(*) FROM Collection WHERE TreatmentScript IS NULL"
    ).fetchone()[0]
    if unscripted:
        report.warnings.append(
            f"{unscripted} collection(s) have no TreatmentScript (unscripted, "
            "e.g. external vendor purges); these are only recorded when "
            "explicitly approved via --approved-csv."
        )

    conn.close()
    return report


def dryrun_treat(
    args: argparse.Namespace,
    *,
    header_reg: ProviderRegistry | None = None,
    treatment_reg: ProviderRegistry | None = None,
) -> DryRunReport:
    """Validate treat configuration against the existing database, read-only."""
    # Explicit ``is None`` checks, not ``or``: an empty registry is a valid
    # deliberate choice (ProviderRegistry is falsy when empty via __len__).
    header_reg = header_registry if header_reg is None else header_reg
    treatment_reg = treatment_registry if treatment_reg is None else treatment_reg

    report = DryRunReport(title="treat")

    backend = getattr(args, "storage", DEFAULT_STORAGE_BACKEND)
    store = create_store(backend, args.db_path)
    if not store.exists():
        report.failures.append(
            f"Database not found at {store.location}. Run 'azrael stage' first."
        )
        return report

    stage_run_id = getattr(args, "stage_run_id", "")
    if not stage_run_id:
        report.failures.append(
            "--stage-run-id is required for 'azrael treat'. Run 'azrael stage' "
            "first and use the stage_run_id it prints."
        )
        return report

    approved_csv = getattr(args, "approved_csv", None)
    if approved_csv is None:
        report.failures.append("--approved-csv is required for 'azrael treat'.")
        return report
    if not Path(approved_csv).exists():
        report.failures.append(
            f"Approved CSV not found: {approved_csv}. Provide the "
            "custodian-approved CSV via --approved-csv."
        )
        return report

    try:
        approved_pairs = _resolve_approved_pairs(
            store,
            args.realm_id,
            Path(approved_csv),
            stage_run_id,
            approve_all=getattr(args, "approve_all", False),
        )
    except (ValueError, OSError, csv.Error) as exc:
        report.failures.append(str(exc))
        return report
    report.ok.append(
        f"Approved CSV parsed: {len(approved_pairs)} (TargetID, CollectionID) "
        "pair(s) matched staged candidates."
    )

    header_script = store.get_realm_header_script(args.realm_id)
    if not header_script:
        report.failures.append(
            f"No RealmHeaderScript configured for RealmID={args.realm_id} "
            "(realm missing or script blank); treatment would abort."
        )
    elif header_script not in header_reg:
        report.failures.append(
            f"Header script {header_script!r} is not registered in the header "
            "provider registry."
        )
    else:
        report.ok.append(f"Header script resolved: {header_script}.")

    candidates = store.get_candidates_for_treatment(args.realm_id, stage_run_id)
    candidates = [
        candidate
        for candidate in candidates
        if (
            normalize_target_id(candidate.get("TargetID")),
            normalize_collection_id(candidate.get("CollectionID")),
        )
        in approved_pairs
    ]

    unscripted_count = 0
    resolved_scripts: list[str] = []
    unresolved_scripts: list[str] = []
    for candidate in candidates:
        raw_script = candidate.get("TreatmentScript", MISSING_TREATMENT_SCRIPT)
        if raw_script is MISSING_TREATMENT_SCRIPT:
            report.failures.append(
                f"Candidate TargetID={candidate.get('TargetID')} is missing the "
                "'TreatmentScript' key (store contract violation)."
            )
            continue
        if raw_script is None:
            unscripted_count += 1
            continue
        script = raw_script.strip() if isinstance(raw_script, str) else raw_script
        if not script:
            report.failures.append(
                f"Candidate TargetID={candidate.get('TargetID')} has an empty "
                "or blank TreatmentScript."
            )
            continue
        if script not in treatment_reg:
            unresolved_scripts.append(script)
        else:
            resolved_scripts.append(script)

    if resolved_scripts:
        report.ok.append(
            f"Treatment script(s) resolved: "
            f"{', '.join(sorted(set(resolved_scripts)))}."
        )
    if unresolved_scripts:
        report.failures.append(
            "Treatment script(s) not registered in the treatment provider "
            f"registry: {', '.join(sorted(set(unresolved_scripts)))}."
        )

    if candidates:
        report.ok.append(
            f"{len(candidates)} approved candidate(s) would be treated "
            f"({unscripted_count} unscripted, recorded without a provider call)."
        )
    else:
        report.warnings.append(
            "No candidates remain to treat for the approved pairs (all already "
            "recorded in the treatment ledger, or none staged for this run)."
        )

    return report


def dryrun_run(
    args: argparse.Namespace,
    *,
    event_reg: ProviderRegistry | None = None,
    candidate_reg: ProviderRegistry | None = None,
    header_reg: ProviderRegistry | None = None,
    treatment_reg: ProviderRegistry | None = None,
) -> DryRunReport:
    """Validate the full cycle: stage configuration plus approved-CSV parsing."""
    report = DryRunReport(title="run")

    stage_report = dryrun_stage(
        args,
        event_reg=event_reg,
        candidate_reg=candidate_reg,
        header_reg=header_reg,
        treatment_reg=treatment_reg,
    )
    report.ok.extend(stage_report.ok)
    report.warnings.extend(stage_report.warnings)
    report.failures.extend(stage_report.failures)

    approved_csv = getattr(args, "approved_csv", None)
    if approved_csv is None:
        report.failures.append("--approved-csv is required for 'azrael run'.")
        return report
    if not Path(approved_csv).exists():
        report.failures.append(f"Approved CSV not found: {approved_csv}.")
        return report
    try:
        triples = read_approved_candidates(
            Path(approved_csv),
            approve_all=getattr(args, "approve_all", False),
        )
    except ValueError as exc:
        report.failures.append(str(exc))
        return report
    except (OSError, csv.Error) as exc:
        report.failures.append(f"Approved CSV could not be parsed: {exc}")
        return report
    if not triples:
        report.failures.append(
            f"The approved CSV {approved_csv} yielded zero valid triples; a "
            "real run would refuse to continue."
        )
    else:
        report.ok.append(
            f"Approved CSV parsed: {len(triples)} valid triple(s). Candidate "
            "matching is skipped in dry run because no stage run is performed."
        )
    return report


def run_dryrun(args: argparse.Namespace) -> int:
    """Validate configuration for *args* without side effects; return exit code."""
    discover_all_providers()

    if args.command == "stage":
        report = dryrun_stage(args)
    elif args.command == "treat":
        report = dryrun_treat(args)
    else:
        report = dryrun_run(args)

    if getattr(args, "recreate_db", False):
        report.warnings.insert(
            0,
            "--recreate-db is ignored in dry-run mode; the database is not "
            "modified.",
        )

    report.log()
    print(report.render())
    return 0 if report.passed else 1


__all__ = [
    "DryRunReport",
    "dryrun_run",
    "dryrun_stage",
    "dryrun_treat",
    "run_dryrun",
]