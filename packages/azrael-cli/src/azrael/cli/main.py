"""Command-line entry point for Azrael.

Supports both a two-step human-in-the-loop approval workflow:
  1. ``azrael stage``: ingest events, evaluate rules, stage candidates, and
     export ``for_custodian_review.csv``.
  2. ``azrael treat``: execute purge/treatment for approved candidates and
     export ``treatment_header.csv`` and ``treatment_summary.csv``.

And a single-step automated ``azrael run`` (also the default when no
subcommand is specified).
"""

from __future__ import annotations

import argparse
import csv
import logging
from collections.abc import Sequence
from importlib import metadata, resources
from pathlib import Path
from typing import Any

from azrael.core.custodians import CustodianUpdateResult, export_custodians, update_custodians
from azrael.core.models import normalize_target_id
from azrael.core.pipeline import AzraelPipeline, PipelineResult, StageResult
from azrael.core.providers import discover_all_providers
from azrael.core.rules import Rule

from .backends import DEFAULT_STORAGE_BACKEND, STORAGE_BACKENDS, config_module, create_store
from .csv_exporter import (
    read_approved_candidates,
    write_for_custodian_review,
    write_treatment_header,
    write_treatment_summary,
)

logger = logging.getLogger(__name__)

RULES_ENTRY_POINT_GROUP = "azrael.rules"
DEFAULT_OUTPUT_DIR = Path("output")
DEFAULT_CONFIG_DIR = Path("config")
DEFAULT_DB_PATH = Path("output/azrael.db")

APP_CONFIG_FILENAME = "application_config.csv"
UDF_CONFIG_FILENAME = "user_defined_fields.csv"
EXCLUDES_FILENAME = "exclusion_config.csv"
AKA_FILENAME = "also_known_as_config.csv"
DATA_CUSTODIANS_FILENAME = "data_custodians.csv"

CONFIG_TEMPLATE_FILENAMES = (
    APP_CONFIG_FILENAME,
    UDF_CONFIG_FILENAME,
    EXCLUDES_FILENAME,
    AKA_FILENAME,
)

FOR_CUSTODIAN_REVIEW_FILENAME = "for_custodian_review.csv"
TREATMENT_HEADER_FILENAME = "treatment_header.csv"
TREATMENT_SUMMARY_FILENAME = "treatment_summary.csv"


def _available_rule_sets() -> list[str]:
    return sorted(
        entry_point.name
        for entry_point in metadata.entry_points(group=RULES_ENTRY_POINT_GROUP)
    )


def load_rules(rule_set: str | None = None) -> list[Rule]:
    """Resolve ``rule_set`` from the ``azrael.rules`` entry-point group."""
    entry_points = {
        entry_point.name: entry_point
        for entry_point in metadata.entry_points(group=RULES_ENTRY_POINT_GROUP)
    }

    if not entry_points:
        raise RuntimeError(
            f"No rule sets are installed: the '{RULES_ENTRY_POINT_GROUP}' entry-point "
            "group is empty. Install a package that provides rule sets."
        )

    if rule_set is None:
        if len(entry_points) > 1:
            raise RuntimeError(
                f"Multiple rule sets are installed ({', '.join(sorted(entry_points))}); "
                "specify which one to run with --rule-set."
            )
        rule_set = next(iter(entry_points))
        logger.info("Auto-selected sole installed rule set %r.", rule_set)

    entry_point = entry_points.get(rule_set)
    if entry_point is None:
        raise RuntimeError(
            f"Unknown rule set {rule_set!r}; available rule sets: "
            f"{', '.join(sorted(entry_points))}."
        )

    loaded: Any = entry_point.load()

    if isinstance(loaded, Rule):
        return [loaded]
    if callable(loaded):
        loaded = loaded()
    if isinstance(loaded, Rule):
        return [loaded]

    rules = list(loaded)
    if not rules:
        raise RuntimeError(
            f"Rule set {rule_set!r} provided no rules; aborting so eligibility is "
            "not silently empty."
        )

    logger.info("Loaded %d rule(s) from rule set %r.", len(rules), rule_set)
    return rules


def _config_files(config_dir: Path) -> dict[str, Path]:
    return {
        "app_config": config_dir / APP_CONFIG_FILENAME,
        "udf": config_dir / UDF_CONFIG_FILENAME,
        "excludes": config_dir / EXCLUDES_FILENAME,
        "aka": config_dir / AKA_FILENAME,
    }


def sync_configuration(
    store: Any,
    config_dir: Path,
    recreate_db: bool,
    backend: str = DEFAULT_STORAGE_BACKEND,
) -> None:
    """Create or refresh the schema and every config-driven table."""
    config = config_module(backend)
    files = _config_files(config_dir)

    required = {name: path for name, path in files.items() if name != "udf"}
    missing = [path for path in required.values() if not path.exists()]
    if missing:
        raise FileNotFoundError(
            f"Missing config file(s) in {config_dir}: "
            + ", ".join(str(path) for path in missing)
        )

    if not files["udf"].exists():
        logger.warning(
            "user_defined_fields.csv not found in %s; UDF definitions will be "
            "cleared.",
            config_dir,
        )

    if recreate_db or not store.exists():
        logger.info("Recreating database at %s.", store.location)
        config.recreate_database(
            store,
            app_config_csv=files["app_config"],
            udf_csv=files["udf"],
            excludes_csv=files["excludes"],
            aka_csv=files["aka"],
        )
        return

    logger.info("Reloading configuration into %s.", store.location)
    config.reload_configuration(store, files["app_config"])
    config.reload_excludes(store, files["excludes"])
    config.reload_also_known_as(store, files["aka"])
    config.reload_user_defined_fields(store, files["udf"])


def _resolve_approved_pairs(
    store: Any,
    realm_id: int,
    approved_csv: Path,
    stage_run_id: str,
    *,
    approve_all: bool = False,
) -> set[tuple[str, int]]:
    """Map approved (TargetID, RepositoryName, CollectionName) rows to (TargetID, CollectionID).

    Matching is against *every* candidate staged for ``stage_run_id``, including
    pairs already recorded in the treatment ledger, so re-running treat (or the
    default run) with an already-applied approved CSV resolves to the same pair
    set: the treatment phase excludes ledger pairs itself, making a re-run a
    safe no-op instead of a fail-closed error.

    Approved triples that match no staged candidate for ``stage_run_id`` are
    logged (WARNING) so stale or mis-typed approvals are visible to the
    operator instead of being silently dropped. Three conditions fail closed:

    * The CSV has no approval column and ``approve_all`` was not given --
      :func:`~azrael.cli.csv_exporter.read_approved_candidates` raises so an
      unmarked export is never treated as blanket sign-off.
    * The CSV yields zero valid triples (malformed header, all rows invalid,
      or every row ``Approved=N``) -- refusing to treat with an empty pair
      set that is indistinguishable from a parsing failure.
    * The CSV contains triples but none of them match any staged candidate --
      treating the CSV as pointing at a stale/incorrect stage run.
    """
    approved_triples = read_approved_candidates(approved_csv, approve_all=approve_all)
    staged = store.get_staged_candidates_for_approval(realm_id, stage_run_id)

    pairs: set[tuple[str, int]] = set()
    matched_triples: set[tuple[str, str, str]] = set()
    for row in staged:
        triple = (
            normalize_target_id(row["TargetID"]),
            (row.get("RepositoryName") or "").strip(),
            (row.get("CollectionName") or "").strip(),
        )
        if triple in approved_triples:
            pairs.add((triple[0], int(row["CollectionID"])))
            matched_triples.add(triple)

    unmatched = approved_triples - matched_triples
    if unmatched:
        for target_id, repo_name, coll_name in sorted(unmatched):
            logger.warning(
                "Approved row (%s, %s, %s) from %s matches no staged candidate "
                "in stage_run_id=%r; it will not be treated.",
                target_id,
                repo_name,
                coll_name,
                approved_csv,
                stage_run_id,
            )
    if not approved_triples:
        raise ValueError(
            f"The approved CSV {approved_csv} yielded zero valid triples. "
            "The file may be malformed (missing TargetID, RepositoryName, or "
            "CollectionName columns), all rows may be invalid, or all rows may "
            "have Approved=N. Refusing to continue with zero approved pairs."
        )
    if not matched_triples:
        raise ValueError(
            f"None of the {len(approved_triples)} approved row(s) in {approved_csv} "
            f"match any staged candidate for stage_run_id={stage_run_id!r}. "
            "The approved CSV is likely stale (from an earlier stage run) or "
            "mis-typed; refusing to continue with zero matched pairs."
        )
    return pairs


def _add_common_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--realm-id",
        type=int,
        default=1,
        help="RealmID to process for header and treatment recording (default: 1)",
    )
    parser.add_argument(
        "--storage",
        choices=STORAGE_BACKENDS,
        default=DEFAULT_STORAGE_BACKEND,
        help=(
            "Storage backend: 'sqlite' (single database file) or 'duckdb' "
            "(Parquet files in a data directory) "
            f"(default: {DEFAULT_STORAGE_BACKEND})"
        ),
    )
    parser.add_argument(
        "--db-path",
        type=Path,
        default=DEFAULT_DB_PATH,
        help=(
            "SQLite database file, or Parquet data directory when "
            f"--storage duckdb (default: {DEFAULT_DB_PATH})"
        ),
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=DEFAULT_OUTPUT_DIR,
        help=f"Directory for CSV reports (default: {DEFAULT_OUTPUT_DIR})",
    )
    parser.add_argument(
        "--log-level",
        choices=["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
        default="INFO",
        help="Logging level for the run (default: INFO)",
    )
    parser.add_argument(
        "--log-file",
        type=Path,
        default=None,
        help=(
            "Also write the run log to this file (in addition to stderr); "
            "useful for keeping a persistent record of a run"
        ),
    )
    parser.add_argument(
        "--dryrun",
        action="store_true",
        help=(
            "Validate configuration, provider wiring, and rules without "
            "executing treatments or modifying the database."
        ),
    )


def _add_stage_args(
    parser: argparse.ArgumentParser, *, allow_recreate_db: bool = True
) -> None:
    parser.add_argument(
        "--config-dir",
        type=Path,
        default=DEFAULT_CONFIG_DIR,
        help=f"Directory holding the Azrael config CSVs (default: {DEFAULT_CONFIG_DIR})",
    )
    available = _available_rule_sets()
    available_hint = f" (installed: {', '.join(available)})" if available else ""
    parser.add_argument(
        "--rule-set",
        default=None,
        help=(
            f"Name of the rule set to apply from '{RULES_ENTRY_POINT_GROUP}'. "
            f"Auto-selected if only one is installed{available_hint}."
        ),
    )
    if allow_recreate_db:
        parser.add_argument(
            "--recreate-db",
            action="store_true",
            help="Drop and recreate the database schema before running",
        )


def _guard_run_recreate_db(args: argparse.Namespace) -> None:
    """Refuse ``run --recreate-db`` unless the operator explicitly confirms with ``--yes``.

    ``--recreate-db`` combined with ``run`` wipes the treatment ledger
    (``TreatedTarget``/``TreatmentSummary`` — the only idempotency guard) and
    then immediately re-executes destructive treatments in the same invocation.
    That combination must never happen by accident, so it requires an explicit
    ``--yes`` confirmation flag. ``stage --recreate-db`` is unaffected.
    """
    if getattr(args, "recreate_db", False) and not getattr(args, "yes", False):
        raise SystemExit(
            "Refusing to run: --recreate-db combined with the 'run' command drops "
            "the treatment ledger (TreatedTarget/TreatmentSummary) and then "
            "re-executes destructive treatments in the same invocation. "
            "Re-run with --yes to explicitly confirm, or use 'azrael stage "
            "--recreate-db' followed by 'azrael treat' to keep the ledger intact."
    )


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    raw_argv = list(argv) if argv is not None else None
    commands = {
        "stage",
        "treat",
        "run",
        "custodians",
        "init-config",
        "init",
        "flush-stage",
    }

    parser = argparse.ArgumentParser(
        description="Run the Azrael ingestion, eligibility and treatment cycle."
    )
    subparsers = parser.add_subparsers(dest="command")

    # 1. azrael stage
    stage_parser = subparsers.add_parser(
        "stage",
        help="Ingest events, evaluate rules, stage candidates, and export custodian review CSV.",
    )
    _add_common_args(stage_parser)
    _add_stage_args(stage_parser)

    # 2. azrael treat
    treat_parser = subparsers.add_parser(
        "treat",
        help="Execute treatment for staged (and optionally custodian-approved) candidates.",
    )
    _add_common_args(treat_parser)
    treat_parser.add_argument(
        "--approved-csv",
        type=Path,
        required=True,
        help=(
            "Path to the custodian-approved CSV. An explicit "
            "custodian-approved CSV is always required before any treatment "
            "can run. Rows are filtered by the Approved column when present; "
            "a CSV without an approval column is rejected unless "
            "--approve-all is given."
        ),
    )
    treat_parser.add_argument(
        "--approve-all",
        action="store_true",
        help=(
            "Treat every row of --approved-csv as approved when the CSV has "
            "no approval column. Without this flag, a CSV lacking an "
            "'Approved' column is rejected. Ignored when an approval column "
            "is present (per-row marking applies)."
        ),
    )
    treat_parser.add_argument(
        "--stage-run-id",
        required=True,
        help=(
            "The stage_run_id printed by 'azrael stage'. Required to ensure "
            "treatment operates on the current eligibility evaluation."
        ),
    )

    # 3. azrael run (full cycle)
    run_parser = subparsers.add_parser(
        "run",
        help="Execute both stage and treat in a single automated pass.",
    )
    _add_common_args(run_parser)
    _add_stage_args(run_parser, allow_recreate_db=False)
    run_parser.add_argument(
        "--approved-csv",
        type=Path,
        required=True,
        help=(
            "Path to the custodian-approved CSV. An explicit "
            "custodian-approved CSV is always required before any scripted "
            "or unscripted treatment can run. Rows are filtered by the "
            "Approved column when present; a CSV without an approval column "
            "is rejected unless --approve-all is given. Unscripted "
            "candidates (external vendor purges) are only recorded when "
            "approved here."
        ),
    )
    run_parser.add_argument(
        "--approve-all",
        action="store_true",
        help=(
            "Treat every row of --approved-csv as approved when the CSV has "
            "no approval column. Without this flag, a CSV lacking an "
            "'Approved' column is rejected. Ignored when an approval column "
            "is present (per-row marking applies)."
        ),
    )
    # NOTE: --recreate-db is deliberately NOT exposed on 'run': combining it
    # with the full cycle drops the treatment ledger (TreatedTarget /
    # TreatmentSummary) and immediately re-executes destructive treatments in
    # the same invocation. Use 'azrael stage --recreate-db' (or pass
    # recreate_db=True programmatically with --yes) if a fresh DB is needed.
    run_parser.add_argument(
        "--yes",
        action="store_true",
        help=argparse.SUPPRESS,  # programmatic confirmation for run(recreate_db=True)
    )

    # 4. azrael custodians (export/update the data custodian registry)
    custodians_parser = subparsers.add_parser(
        "custodians",
        help="Export or update the data custodian registry (data_custodians.csv).",
    )
    custodians_subparsers = custodians_parser.add_subparsers(dest="custodians_command")

    custodians_export_parser = custodians_subparsers.add_parser(
        "export",
        help=(
            "Export the (CIID, CollectionName) -> custodian mapping to "
            "data_custodians.csv."
        ),
    )
    custodians_export_parser.add_argument(
        "--config-dir",
        type=Path,
        default=DEFAULT_CONFIG_DIR,
        help=f"Directory holding the Azrael config CSVs (default: {DEFAULT_CONFIG_DIR})",
    )
    custodians_export_parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help=(
            "Path for the exported data_custodians.csv "
            f"(default: <config-dir>/{DATA_CUSTODIANS_FILENAME})"
        ),
    )

    custodians_update_parser = custodians_subparsers.add_parser(
        "update",
        help="Apply an edited data_custodians.csv back to the application config.",
    )
    custodians_update_parser.add_argument(
        "--config-dir",
        type=Path,
        default=DEFAULT_CONFIG_DIR,
        help=f"Directory holding the Azrael config CSVs (default: {DEFAULT_CONFIG_DIR})",
    )
    custodians_update_parser.add_argument(
        "--custodians",
        type=Path,
        required=True,
        help="Path to the edited data_custodians.csv to apply.",
    )
    custodians_update_parser.add_argument(
        "--dryrun",
        action="store_true",
        help="Show the custodian changes without writing the application config.",
    )

    init_config_parser = subparsers.add_parser(
        "init-config",
        help="Write starter config CSVs into a directory for customization.",
    )
    init_config_parser.add_argument(
        "--config-dir",
        type=Path,
        default=DEFAULT_CONFIG_DIR,
        help=f"Directory to write the starter config CSVs into (default: {DEFAULT_CONFIG_DIR})",
    )
    init_config_parser.add_argument(
        "--force",
        action="store_true",
        help="Overwrite existing config CSVs instead of refusing.",
    )

    init_parser = subparsers.add_parser(
        "init",
        help="Copy the minimal demo template files into the current directory.",
    )
    init_parser.add_argument(
        "--force",
        action="store_true",
        help="Overwrite existing files instead of refusing.",
    )

    # azrael flush-stage (maintenance: clear residual staging rows)
    flush_stage_parser = subparsers.add_parser(
        "flush-stage",
        help=(
            "Truncate the staging tables (EventStage, CandidateStage, "
            "HeaderStage) for a realm."
        ),
    )
    flush_stage_parser.add_argument(
        "--realm-id",
        type=int,
        default=1,
        help="RealmID whose staging rows should be flushed (default: 1)",
    )
    flush_stage_parser.add_argument(
        "--storage",
        choices=STORAGE_BACKENDS,
        default=DEFAULT_STORAGE_BACKEND,
        help=(
            "Storage backend: 'sqlite' (single database file) or 'duckdb' "
            "(Parquet files in a data directory) "
            f"(default: {DEFAULT_STORAGE_BACKEND})"
        ),
    )
    flush_stage_parser.add_argument(
        "--db-path",
        type=Path,
        default=DEFAULT_DB_PATH,
        help=(
            "SQLite database file, or Parquet data directory when "
            f"--storage duckdb (default: {DEFAULT_DB_PATH})"
        ),
    )

    # Default to 'run' when no subcommand is passed (preserves `azrael --config-dir ...`)
    if raw_argv is not None:
        if not raw_argv or raw_argv[0] not in commands and raw_argv[0] not in {"-h", "--help"}:
            raw_argv = ["run", *raw_argv]
        return parser.parse_args(raw_argv)

    import sys

    sys_args = sys.argv[1:]
    if not sys_args or (sys_args[0] not in commands and sys_args[0] not in {"-h", "--help"}):
        sys_args = ["run", *sys_args]
    return parser.parse_args(sys_args)


def run_stage(args: argparse.Namespace) -> StageResult:
    """Phase 1: Sync config, discover candidates, and write for_custodian_review.csv."""
    store = create_store(args.storage, args.db_path)
    # 'run' does not expose --recreate-db; fall back to False for run parsers
    # that never defined the flag.
    sync_configuration(
        store,
        args.config_dir,
        recreate_db=getattr(args, "recreate_db", False),
        backend=args.storage,
    )

    discover_all_providers()
    rules = load_rules(args.rule_set)

    stage_res = AzraelPipeline(store, rules).stage(realm_id=args.realm_id)
    if stage_res.failed_sync_scripts:
        logger.warning(
            "Event sync failed for %d script(s) during staging: %s. Eligibility "
            "was evaluated against possibly stale event data; review the errors "
            "above before treating these candidates.",
            len(stage_res.failed_sync_scripts),
            ", ".join(stage_res.failed_sync_scripts),
        )
    if stage_res.failed_candidate_scripts:
        logger.warning(
            "Candidate fetch failed for %d script(s) during staging: %s. Those "
            "collections contributed no candidates this run; review the errors "
            "above before treating these candidates.",
            len(stage_res.failed_candidate_scripts),
            ", ".join(stage_res.failed_candidate_scripts),
        )
    write_for_custodian_review(
        store.export_for_custodian_review(args.realm_id),
        args.output_dir / FOR_CUSTODIAN_REVIEW_FILENAME,
    )
    logger.info(
        "Stage complete for RealmID=%s: %d eligible, %d staged for review. "
        "stage_run_id=%s",
        args.realm_id,
        len(stage_res.eligible_targets),
        len(stage_res.staged_target_ids),
        stage_res.stage_run_id,
    )
    # Printed to stdout (not just logged) so operators running with
    # --log-level WARNING, or scripts chaining `azrael stage` -> `azrael treat`,
    # can capture the stage_run_id.
    print(f"stage_run_id={stage_res.stage_run_id}")
    return stage_res


def run_treat(
    args: argparse.Namespace,
) -> tuple[list[str], list[str], list[str], list[str], list[str]]:
    """Phase 2: Execute treatments for approved candidates and write treatment reports."""
    store = create_store(args.storage, args.db_path)
    if not store.exists():
        raise FileNotFoundError(
            f"Database not found at {store.location}. Run 'azrael stage' first."
        )

    stage_run_id: str = getattr(args, "stage_run_id", "")
    if not stage_run_id:
        raise ValueError(
            "--stage-run-id is required for 'azrael treat'. Run 'azrael stage' "
            "first and use the stage_run_id it prints."
        )

    # Defensive guard for direct Python callers of run_treat(): the CLI enforces
    # --approved-csv via argparse, but every treatment path requires an explicit
    # custodian approval CSV.
    if args.approved_csv is None:
        raise ValueError(
            "--approved-csv is required for 'azrael treat'. An explicit "
            "custodian-approved CSV must be provided before any scripted or "
            "unscripted treatment can run."
        )
    if not args.approved_csv.exists():
        raise FileNotFoundError(
            f"Approved CSV not found: {args.approved_csv}. Provide the "
            "custodian-approved CSV via --approved-csv."
        )

    discover_all_providers()
    approved_pairs = _resolve_approved_pairs(
        store,
        args.realm_id,
        args.approved_csv,
        stage_run_id,
        approve_all=getattr(args, "approve_all", False),
    )
    logger.info(
        "Loaded %d approved target/collection pair(s) from %s.",
        len(approved_pairs),
        args.approved_csv,
    )

    # Rules are not needed during the treatment phase
    (
        recorded_ids,
        skipped_ids,
        not_treated_ids,
        failed_ids,
        failed_scripts,
    ) = AzraelPipeline(store, rules=[]).treat(
        realm_id=args.realm_id,
        approved_pairs=approved_pairs,
        stage_run_id=stage_run_id,
    )
    if failed_scripts:
        logger.warning(
            "Treatment script execution failed for %d script(s): %s. Those "
            "candidates were not treated this run and remain in the custodian "
            "review backlog; review the errors above.",
            len(failed_scripts),
            ", ".join(failed_scripts),
        )
    write_treatment_header(
        store.export_treated_header_records(args.realm_id),
        args.output_dir / TREATMENT_HEADER_FILENAME,
    )
    write_treatment_summary(
        store.export_treated_data_summary(args.realm_id),
        args.output_dir / TREATMENT_SUMMARY_FILENAME,
    )
    logger.info(
        "Treatment complete for RealmID=%s: %d recorded, %d skipped at record "
        "time (store rejected: no header UDF data), %d not treated (provider "
        "returned no header UDF data), %d failed to persist.",
        args.realm_id,
        len(recorded_ids),
        len(skipped_ids),
        len(not_treated_ids),
        len(failed_ids),
    )
    return recorded_ids, skipped_ids, not_treated_ids, failed_ids, failed_scripts


def run(args: argparse.Namespace) -> PipelineResult:
    """Execute one full cycle (stage -> export review -> treat -> export summaries).

    The stage phase writes the custodian review CSV; treatment then requires an
    explicit custodian-approved CSV, so the caller must supply ``--approved-csv``.
    """
    # Guard for direct Python callers as well: argparse rejects the
    # unconfirmed combination above, but run() can also be invoked directly.
    _guard_run_recreate_db(args)

    stage_res = run_stage(args)

    treat_args = argparse.Namespace(
        realm_id=args.realm_id,
        db_path=args.db_path,
        storage=args.storage,
        output_dir=args.output_dir,
        approved_csv=args.approved_csv,
        stage_run_id=stage_res.stage_run_id,
        approve_all=getattr(args, "approve_all", False),
    )
    (
        recorded_ids,
        skipped_ids,
        not_treated_ids,
        failed_ids,
        failed_scripts,
    ) = run_treat(treat_args)
    return PipelineResult(
        eligible_targets=stage_res.eligible_targets,
        eligibility_results=stage_res.eligibility_results,
        recorded_target_ids=recorded_ids,
        skipped_target_ids=skipped_ids,
        not_treated_target_ids=not_treated_ids,
        failed_target_ids=failed_ids,
        stage_run_id=stage_res.stage_run_id,
        failed_sync_scripts=stage_res.failed_sync_scripts,
        failed_candidate_scripts=stage_res.failed_candidate_scripts,
        failed_treatment_scripts=failed_scripts,
    )


def run_flush_stage(args: argparse.Namespace) -> int:
    """Truncate the staging tables for ``args.realm_id``.

    Removes residual rows from ``EventStage``, ``CandidateStage``, and
    ``HeaderStage`` so no staged data remains on disk after a run. This is a
    maintenance/cleanup operation: it does not touch the treatment ledger
    (``TreatedTarget``/``TreatmentSummary``) or any persistent identity tables.
    """
    store = create_store(args.storage, args.db_path)
    if not store.exists():
        raise FileNotFoundError(
            f"Database not found at {store.location}. Nothing to flush; run "
            "'azrael stage' first to create it."
        )
    store.clear_stage(args.realm_id)
    return 0


def _resolve_app_config(config_dir: Path) -> Path:
    """Return the application config path within *config_dir*, validating it exists."""
    app_config = config_dir / APP_CONFIG_FILENAME
    if not app_config.exists():
        raise FileNotFoundError(
            f"Application config not found: {app_config}. Point --config-dir at "
            "a directory containing application_config.csv."
        )
    return app_config


def run_custodian_export(args: argparse.Namespace) -> list[dict[str, str]]:
    """Export the (CIID, CollectionName) -> custodian mapping to a CSV."""
    app_config = _resolve_app_config(args.config_dir)
    output = args.output or (args.config_dir / DATA_CUSTODIANS_FILENAME)
    return export_custodians(app_config, output)


def run_custodian_update(args: argparse.Namespace) -> CustodianUpdateResult:
    """Apply an edited data_custodians.csv back to the app config."""
    app_config = _resolve_app_config(args.config_dir)
    if not args.custodians.exists():
        raise FileNotFoundError(
            f"Custodians CSV not found: {args.custodians}. Provide the edited "
            "data_custodians.csv via --custodians."
        )
    return update_custodians(app_config, args.custodians, dryrun=args.dryrun)


def _run_custodians(args: argparse.Namespace) -> int:
    """Dispatch the 'azrael custodians' subcommand (export/update)."""
    if args.custodians_command == "export":
        run_custodian_export(args)
        return 0
    if args.custodians_command == "update":
        run_custodian_update(args)
        return 0
    raise SystemExit(
        "Specify an action: 'azrael custodians export' or 'azrael custodians update'."
    )


def _load_config_template(filename: str) -> str:
    """Read one bundled starter config template shipped with the CLI."""
    return (
        resources.files(__package__)
        .joinpath("templates", filename)
        .read_text(encoding="utf-8")
    )


def run_init_config(args: argparse.Namespace) -> list[Path]:
    """Write the bundled starter config CSVs into ``args.config_dir``.

    Returns the paths written. Refuses to overwrite existing config CSVs
    unless ``args.force`` is set.
    """
    config_dir: Path = args.config_dir
    existing = [
        config_dir / name
        for name in CONFIG_TEMPLATE_FILENAMES
        if (config_dir / name).exists()
    ]
    if existing and not args.force:
        raise SystemExit(
            "Refusing to overwrite existing config file(s) in "
            f"{config_dir}: {', '.join(str(path) for path in existing)}. "
            "Re-run with --force to overwrite them."
        )
    config_dir.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    for name in CONFIG_TEMPLATE_FILENAMES:
        target = config_dir / name
        target.write_text(_load_config_template(name), encoding="utf-8")
        written.append(target)
    return written


def _run_init_config(args: argparse.Namespace) -> int:
    """Dispatch the 'azrael init-config' subcommand."""
    for path in run_init_config(args):
        logger.info("Wrote starter config: %s", path)
    logger.info(
        "Edit the CSVs in %s to match your realms and provider scripts, "
        "then run 'azrael stage --config-dir %s'.",
        args.config_dir,
        args.config_dir,
    )
    return 0


def run_init(args: argparse.Namespace) -> list[Path]:
    """Copy the bundled minimal demo template files into the current directory.

    Returns the paths written. Refuses to overwrite existing files unless
    ``args.force`` is set.
    """
    template_root = resources.files("azrael").joinpath("templates/minimal")
    if not template_root.is_dir():
        raise FileNotFoundError(
            "Bundled minimal template not found. The pyazrael-cli distribution "
            "may be incomplete or corrupted."
        )

    targets: list[tuple[Path, Path]] = []
    
    # Copy pyproject.toml
    pyproject_source = template_root.joinpath("pyproject.toml")
    if pyproject_source.is_file():
        targets.append((pyproject_source, Path("pyproject.toml")))

    for config_file in template_root.joinpath("config").iterdir():
        targets.append((config_file, Path("config") / config_file.name))

    for provider_file in template_root.joinpath("providers").iterdir():
        if provider_file.name.endswith(".py"):
            targets.append((provider_file, Path("src/providers") / provider_file.name))

    for rule_file in template_root.joinpath("rules").iterdir():
        if rule_file.name.endswith(".py"):
            targets.append((rule_file, Path("src/rules") / rule_file.name))

    existing = [target for _, target in targets if target.exists()]
    if existing and not args.force:
        raise SystemExit(
            "Refusing to overwrite existing file(s): "
            f"{', '.join(str(path) for path in existing)}. "
            "Re-run with --force to overwrite them."
        )

    written: list[Path] = []
    for source, target in targets:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(source.read_text(encoding="utf-8"), encoding="utf-8")
        written.append(target)

    return written


def _run_init(args: argparse.Namespace) -> int:
    """Dispatch the 'azrael init' subcommand."""
    written = run_init(args)
    for path in written:
        logger.info("Wrote template file: %s", path)
    logger.info(
        "Minimal demo template files copied to config/ and src/. "
        "Install the project ('pip install -e .') so its rules and "
        "providers are registered, then run 'azrael stage' to get started.",
    )
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point. Returns 0 on success, 1 when any target failed to
    persist, a ``--dryrun`` validation found problems, or an operator error
    (a missing/malformed config or approval CSV, a missing optional backend,
    or any other unexpected error) was logged instead of surfacing as a raw
    traceback."""
    args = parse_args(argv)
    log_level = getattr(args, "log_level", "INFO")
    handlers: list[logging.Handler] = [logging.StreamHandler()]
    log_file = getattr(args, "log_file", None)
    if log_file is not None:
        log_file = Path(log_file)
        log_file.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(logging.FileHandler(log_file, encoding="utf-8"))
    logging.basicConfig(
        level=getattr(logging, str(log_level).upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=handlers,
    )
    try:
        if args.command == "custodians":
            return _run_custodians(args)
        if args.command == "init-config":
            return _run_init_config(args)
        if args.command == "init":
            return _run_init(args)
        if args.command == "flush-stage":
            return run_flush_stage(args)
        if getattr(args, "dryrun", False):
            from .dryrun import run_dryrun

            return run_dryrun(args)

        failed_target_ids: list[str] = []
        if args.command == "stage":
            run_stage(args)
        elif args.command == "treat":
            _, _, _, failed_ids, _ = run_treat(args)
            failed_target_ids = failed_ids
        else:
            result = run(args)
            failed_target_ids = result.failed_target_ids
        if failed_target_ids:
            logger.error(
                "Completed with %d target(s) that failed to persist: %s",
                len(failed_target_ids),
                ", ".join(sorted(failed_target_ids)),
            )
            return 1
        return 0
    except (FileNotFoundError, ValueError, csv.Error, ImportError) as exc:
        logger.error("%s", exc)
        return 1
    except Exception:
        logger.exception("Unexpected error during the run; aborting.")
        return 1


__all__ = [
    "_guard_run_recreate_db",
    "load_rules",
    "main",
    "parse_args",
    "run",
    "run_custodian_export",
    "run_custodian_update",
    "run_flush_stage",
    "run_init",
    "run_init_config",
    "run_stage",
    "run_treat",
    "sync_configuration",
]