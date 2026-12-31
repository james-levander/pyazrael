"""Domain-agnostic pipeline orchestration.

The pipeline owns ordering, per-script isolation, and row validation. Every
side effect -- source-system access, persistence, reporting -- is expressed
through the :class:`~azrael.core.storage.AzraelStore` protocol and the provider
registries, so this module never touches a connection, driver, filesystem, or
serialisation format. Reporting/export belongs to the caller.
"""

from __future__ import annotations

import inspect
import logging
import re
import uuid
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

from .models import (
    MISSING_TREATMENT_SCRIPT,
    CandidateContext,
    CandidateRow,
    EligibilityResult,
    EventContext,
    EventRow,
    HeaderRow,
    TreatmentCandidate,
    normalize_collection_id,
    normalize_target_id,
)
from .providers import (
    CANDIDATE_HEADER,
    CandidateProvider,
    EventProvider,
    HeaderProvider,
    ProviderRegistry,
    TreatmentProvider,
    candidate_registry,
    event_registry,
    format_header_rows,
    header_registry,
    treatment_registry,
)
from .rules import Rule, determine_eligibility
from .storage import AzraelStore

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Provider invocation helpers
# ---------------------------------------------------------------------------


def _accepts_context(func: Any) -> bool:
    """True when ``func`` can be handed a ``context`` keyword argument."""
    try:
        sig = inspect.signature(func)
    except (TypeError, ValueError):
        return False

    return "context" in sig.parameters or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
    )


def get_events(
    script_name: str,
    context: EventContext | None = None,
    registry: ProviderRegistry[EventProvider] = event_registry,
) -> list[EventRow]:
    """Fetch one script's event rows, backfilling ``EventTypeID`` from context.

    Each row is validated through :func:`validate_event_fields` so that a short
    tuple (silently truncated by ``zip``) or a sparse dict is skipped with a
    per-row named diagnostic instead of crashing the entire batch with a
    ``KeyError`` at persistence time.
    """
    provider = registry.get(script_name)
    if _accepts_context(provider.fetch):
        raw_rows = provider.fetch(script_name, context=context)
    else:
        raw_rows = provider.fetch(script_name)

    rows: list[EventRow] = []
    for raw in raw_rows:
        item: EventRow = dict(raw)
        if context is not None and item.get("EventTypeID") is None:
            item["EventTypeID"] = context.EventTypeID

        # Validate after context backfill so provider-supplied rows inherit the
        # resolved EventTypeID rather than being rejected as incomplete.
        cleaned_row, invalid_key = validate_event_fields(item)
        if cleaned_row is None:
            logger.warning(
                "Skipping event row for TargetID=%r from script %r: required "
                "field %r is missing or invalid (value=%r).",
                item.get("TargetID"),
                script_name,
                invalid_key,
                item.get(invalid_key),
            )
            continue

        rows.append(cleaned_row)
    return rows


# ---------------------------------------------------------------------------
# Candidate validation
# ---------------------------------------------------------------------------

# CandidateStage declares every non-script column NOT NULL, so a sparse provider
# row must be skipped with a diagnostic rather than staged as NULLs or rejected by
# an opaque constraint error at write time.
_REQUIRED_CANDIDATE_KEYS = tuple(
    column for column in CANDIDATE_HEADER if column != "ScriptName"
)
_REQUIRED_ID_KEYS = ("RepositoryID", "CollectionID", "JurisdictionID")
_REQUIRED_TEXT_KEYS = ("SourceOfCollection", "SourceQueryKey")
_REQUIRED_DATE_KEYS = ("SourceQueryStartDate", "SourceQueryEndDate", "QueryDate")
_COUNT_KEY = "NumberOfRecords"

_ISO_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
_UNSIGNED_INT_RE = re.compile(r"\d+")


def _coerce_positive_id(value: Any) -> int | None:
    """Accept an int (or digit string) greater than zero; reject bools and junk."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str) and _UNSIGNED_INT_RE.fullmatch(value.strip()):
        parsed = int(value.strip())
        return parsed if parsed > 0 else None
    return None


def _coerce_count(value: Any) -> int | None:
    """Accept a non-negative record count; bools and negative values are invalid."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, str) and _UNSIGNED_INT_RE.fullmatch(value.strip()):
        return int(value.strip())
    return None


def _coerce_iso_date(value: Any) -> str | None:
    """Return the trimmed ISO date, or None for blank, padded-format, or invalid dates."""
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if not isinstance(value, str):
        return None
    candidate = value.strip()
    if not _ISO_DATE_RE.fullmatch(candidate):
        return None
    try:
        date.fromisoformat(candidate)
    except ValueError:
        return None
    return candidate


def _coerce_text(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    return value.strip() or None


def validate_candidate_fields(
    row: dict[str, Any],
) -> tuple[dict[str, Any] | None, str | None]:
    """Validate and trim every required staging field.

    Returns ``(normalised_row, None)`` when the row is safe to stage, otherwise
    ``(None, offending_key)`` so the caller can log and skip the row.

    ``TargetID`` is normalised through the canonical helper (mirroring
    :func:`validate_event_fields`) because CandidateStage.TargetID is NOT NULL:
    a blank or unnormalisable id must be skipped with a named diagnostic rather
    than staged as NULL.
    """
    normalised = dict(row)

    for key in _REQUIRED_ID_KEYS:
        value = _coerce_positive_id(row.get(key))
        if value is None:
            return None, key
        normalised[key] = value

    target_id = normalize_target_id(row.get("TargetID"))
    if not target_id:
        return None, "TargetID"
    normalised["TargetID"] = target_id

    for key in _REQUIRED_TEXT_KEYS:
        value = _coerce_text(row.get(key))
        if value is None:
            return None, key
        normalised[key] = value

    for key in _REQUIRED_DATE_KEYS:
        value = _coerce_iso_date(row.get(key))
        if value is None:
            return None, key
        normalised[key] = value

    count = _coerce_count(row.get(_COUNT_KEY))
    if count is None:
        return None, _COUNT_KEY
    normalised[_COUNT_KEY] = count

    return normalised, None


# ---------------------------------------------------------------------------
# Event validation
# ---------------------------------------------------------------------------

_REQUIRED_EVENT_ID_KEYS = ("EventTypeID",)
_REQUIRED_EVENT_TEXT_KEYS = ("SourceOfCollection", "SourceCollectionKey")
_REQUIRED_EVENT_DATE_KEYS = ("SourceCollectionDate", "QueryDate")


def validate_event_fields(
    row: dict[str, Any],
) -> tuple[dict[str, Any] | None, str | None]:
    """Validate and trim every required event staging field.

    Returns ``(normalised_row, None)`` when the row is safe to stage, otherwise
    ``(None, offending_key)`` so the caller can log and skip the row.

    Mirrors :func:`validate_candidate_fields` so that both ingestion paths
    produce per-row named diagnostics instead of opaque batch failures.
    """
    normalised = dict(row)

    for key in _REQUIRED_EVENT_ID_KEYS:
        value = _coerce_positive_id(row.get(key))
        if value is None:
            return None, key
        normalised[key] = value

    # TargetID is normalised through the canonical helper so that event
    # validation stays coupled to the same rules used by candidate and
    # header ingestion paths (e.g. future case-folding or format changes).
    target_id = normalize_target_id(row.get("TargetID"))
    if not target_id:
        return None, "TargetID"
    normalised["TargetID"] = target_id

    for key in _REQUIRED_EVENT_TEXT_KEYS:
        value = _coerce_text(row.get(key))
        if value is None:
            return None, key
        normalised[key] = value

    for key in _REQUIRED_EVENT_DATE_KEYS:
        value = _coerce_iso_date(row.get(key))
        if value is None:
            return None, key
        normalised[key] = value

    # Name is optional: blank/missing names are allowed (the store preserves
    # existing Target.Name values), so no validation is needed here.

    return normalised, None


def get_candidates(
    script_name: str,
    eligible_targets: list[str],
    context: CandidateContext | None = None,
    registry: ProviderRegistry[CandidateProvider] = candidate_registry,
) -> list[CandidateRow]:
    """Fetch one script's candidates, keeping only eligible, storable rows."""
    if not eligible_targets:
        return []

    provider = registry.get(script_name)
    if _accepts_context(provider.fetch):
        all_data = provider.fetch(script_name, eligible_targets, context=context)
    else:
        all_data = provider.fetch(script_name, eligible_targets)

    # Belt-and-braces filter to guarantee only eligible targets are returned.
    eligible_set = {
        normalize_target_id(target_id)
        for target_id in eligible_targets
        if normalize_target_id(target_id)
    }

    normalized_rows: list[CandidateRow] = []
    for row in all_data:
        target_id = normalize_target_id(row.get("TargetID"))
        if target_id not in eligible_set:
            continue

        normalized_row: CandidateRow = {
            **{key: None for key in _REQUIRED_CANDIDATE_KEYS},
            **row,
            "TargetID": target_id,
        }
        if context is not None:
            if normalized_row.get("RepositoryID") is None:
                normalized_row["RepositoryID"] = context.RepositoryID
            if normalized_row.get("CollectionID") is None:
                normalized_row["CollectionID"] = context.CollectionID
            if normalized_row.get("JurisdictionID") is None:
                normalized_row["JurisdictionID"] = context.JurisdictionID

        # Validate after context backfill so provider-supplied rows inherit the
        # resolved IDs rather than being rejected as incomplete.
        cleaned_row, invalid_key = validate_candidate_fields(normalized_row)
        if cleaned_row is None:
            logger.warning(
                "Skipping candidate row for TargetID=%r from script %r: required field "
                "%r is missing or invalid (value=%r).",
                target_id,
                script_name,
                invalid_key,
                normalized_row.get(invalid_key),
            )
            continue

        normalized_rows.append(cleaned_row)

    return normalized_rows


# ---------------------------------------------------------------------------
# Header helpers
# ---------------------------------------------------------------------------


def get_header_rows(
    script_name: str,
    treated_targets: Sequence[str],
    registry: ProviderRegistry[HeaderProvider] = header_registry,
) -> list[HeaderRow]:
    """Fetch header UDF rows and canonicalise their TargetIDs for the ledger.

    Rows whose TargetID is absent from *treated_targets* are dropped, so a
    provider cannot pass UDF data for targets outside this run's treated set:
    tuple/list rows via :func:`format_header_rows`, dict rows via the
    membership filter below (dict rows carry no positional ScriptName
    contract, so the script-name filter cannot be mirrored for them).
    """
    provider = registry.get(script_name)
    raw_rows = provider.fetch(script_name, list(treated_targets))

    # Normalise row-by-row: tuple/list rows go through format_header_rows;
    # dict rows are filtered by treated-target membership. Mixed dict/tuple
    # shapes are rejected rather than silently re-packed by insertion order.
    # Other row types (strings, ints, ...) are left untouched for
    # format_header_rows, which skips them with a warning -- coercing them
    # here would raise TypeError for non-iterables or silently explode
    # strings into per-character tuples.
    dict_rows = [raw for raw in raw_rows if isinstance(raw, dict)]
    tuple_rows = [raw for raw in raw_rows if isinstance(raw, (tuple, list))]
    other_rows = [raw for raw in raw_rows if not isinstance(raw, (dict, tuple, list))]

    if dict_rows and tuple_rows:
        raise TypeError(
            f"Header provider for script {script_name!r} returned a mix of "
            f"{len(dict_rows)} dict row(s) and {len(tuple_rows)} tuple/list row(s). "
            "All rows must be the same shape: either all dicts or all tuples."
        )

    if tuple_rows or other_rows:
        raw_rows = format_header_rows(
            [*tuple_rows, *other_rows], script_name, list(treated_targets)
        )
    else:
        target_set = {
            normalize_target_id(target_id)
            for target_id in treated_targets
            if normalize_target_id(target_id)
        }
        filtered_dict_rows: list[HeaderRow] = []
        for row in dict_rows:
            row_target_id = normalize_target_id(row.get("TargetID"))
            if row_target_id and row_target_id not in target_set:
                logger.warning(
                    "Dropping header UDF row from script %r for TargetID=%r: "
                    "not in the treated-target set for this run.",
                    script_name,
                    row_target_id,
                )
                continue
            filtered_dict_rows.append(row)
        raw_rows = filtered_dict_rows

    header_rows: list[HeaderRow] = []
    for row in raw_rows:
        target_id = normalize_target_id(row.get("TargetID"))
        if not target_id:
            logger.warning(
                "Dropping header UDF row from script %r with a blank TargetID: %r",
                script_name,
                row,
            )
            continue
        header_rows.append({**row, "TargetID": target_id})

    return header_rows


# ---------------------------------------------------------------------------
# Pipeline
# ---------------------------------------------------------------------------

@dataclass
class StageResult:
    """Output of the discovery and candidate-staging phase."""

    eligible_targets: list[str]
    eligibility_results: list[EligibilityResult]
    staged_target_ids: list[str]
    stage_run_id: str
    failed_sync_scripts: list[str] = field(default_factory=list)
    failed_candidate_scripts: list[str] = field(default_factory=list)


@dataclass
class PipelineResult:
    """Everything a caller needs to report on a completed run."""

    eligible_targets: list[str]
    eligibility_results: list[EligibilityResult]
    recorded_target_ids: list[str]
    skipped_target_ids: list[str]
    not_treated_target_ids: list[str] = field(default_factory=list)
    failed_target_ids: list[str] = field(default_factory=list)
    stage_run_id: str = ""
    failed_sync_scripts: list[str] = field(default_factory=list)
    failed_candidate_scripts: list[str] = field(default_factory=list)
    failed_treatment_scripts: list[str] = field(default_factory=list)


def _normalize_approved_pairs(
    pairs: set[tuple[str, Any]],
) -> set[tuple[str, int]]:
    """Normalise both components of every ``(TargetID, CollectionID)`` pair.

    TargetIDs are whitespace-stripped via :func:`normalize_target_id`;
    CollectionIDs are coerced to ``int`` via :func:`normalize_collection_id`.
    Pairs whose CollectionID cannot be coerced are dropped with a warning.
    """
    result: set[tuple[str, int]] = set()
    for tid, cid in pairs:
        norm_tid = normalize_target_id(tid)
        norm_cid = normalize_collection_id(cid)
        if norm_cid is None:
            logger.warning(
                "Dropping approved pair (%r, %r): CollectionID could not be "
                "coerced to a positive integer.",
                tid,
                cid,
            )
            continue
        result.add((norm_tid, norm_cid))
    return result


class AzraelPipeline:
    """Runs one ingestion -> rules -> treatment cycle against a store.

    Provider registries are injected so a run can be scoped to a subset of
    installed providers (or a fake in tests) without global registry mutation.
    """

    def __init__(
        self,
        store: AzraelStore,
        rules: list[Rule],
        event_reg: ProviderRegistry[EventProvider] = event_registry,
        candidate_reg: ProviderRegistry[CandidateProvider] = candidate_registry,
        header_reg: ProviderRegistry[HeaderProvider] = header_registry,
        treatment_reg: ProviderRegistry[TreatmentProvider] = treatment_registry,
    ) -> None:
        self.store = store
        self.rules = list(rules)
        self.event_reg = event_reg
        self.candidate_reg = candidate_reg
        self.header_reg = header_reg
        self.treatment_reg = treatment_reg

    def stage(self, realm_id: int = 1) -> StageResult:
        """Phase 1: Sync events, evaluate rules, and stage candidates for review."""
        self.store.clear_stage(realm_id)
        failed_sync_scripts = self._sync_events()

        stage_run_id = uuid.uuid4().hex
        logger.info("Stage run ID: %s", stage_run_id)

        eligibility_results = self._resolve_eligibility()
        eligible_targets = [
            result.TargetID for result in eligibility_results if result.eligible
        ]
        logger.info(
            "Eligibility evaluated %d target(s): %d eligible, %d not eligible.",
            len(eligibility_results),
            len(eligible_targets),
            len(eligibility_results) - len(eligible_targets),
        )
        logger.debug("Eligible target IDs: %s", eligible_targets)

        failed_candidate_scripts = self._stage_candidates(
            realm_id, eligible_targets, stage_run_id
        )
        staged_target_ids = self.store.get_staged_target_ids(
            realm_id, stage_run_id
        )

        return StageResult(
            eligible_targets=eligible_targets,
            eligibility_results=eligibility_results,
            staged_target_ids=staged_target_ids,
            stage_run_id=stage_run_id,
            failed_sync_scripts=failed_sync_scripts,
            failed_candidate_scripts=failed_candidate_scripts,
        )

    def treat(
        self,
        realm_id: int = 1,
        approved_pairs: set[tuple[str, int]] | None = None,
        stage_run_id: str = "",
    ) -> tuple[list[str], list[str], list[str], list[str], list[str]]:
        """Phase 2: Fetch header UDFs and execute treatments for approved candidates.

        Returns ``(recorded_target_ids, skipped_target_ids, not_treated_target_ids,
        failed_target_ids, failed_treatment_scripts)`` where *recorded* covers
        newly recorded targets and idempotent re-records of targets already
        present in the treatment ledger, *skipped* is reserved for targets the
        store could not record because header UDF data was missing at record
        time (the pipeline pre-filters those into *not_treated*), *not_treated*
        means the target was staged and approved but the header provider
        returned no UDF data for it, so treatment was skipped before any
        script ran, *failed* means a persistence error prevented the batch from
        being written, and *failed_treatment_scripts* names the scripts whose
        execution raised — their candidates were not treated this run and remain
        in the custodian review backlog.

        *stage_run_id* must match the identifier produced by the most recent
        :meth:`stage` call.  An empty string is accepted only when called from
        :meth:`run` (which passes the value through automatically).

        *approved_pairs* semantics:

        - ``None`` (default): all staged candidates are treated (subject to
          script availability).
        - ``set()`` (empty set): **no** candidates are treated — the empty
          set is a valid "approve nothing" signal, not a no-op.
        - Non-empty set: only candidates whose ``(TargetID, CollectionID)``
          pair is present in the set are treated.  Both components are
          normalised (TargetID whitespace-stripped, CollectionID coerced to
          ``int``) so that string/Decimal/numpy variants still match.
        """
        if not stage_run_id:
            raise ValueError(
                "stage_run_id is required for treat(); pass the value returned by "
                "stage().stage_run_id to ensure treatment operates on the current "
                "eligibility evaluation."
            )

        staged_target_ids = self.store.get_staged_target_ids(
            realm_id, stage_run_id
        )
        if approved_pairs is not None:
            # Normalise both components so that a string/Decimal/numpy CollectionID
            # in approved_pairs still matches the int from the store.
            approved_pairs = _normalize_approved_pairs(approved_pairs)
            if not approved_pairs:
                logger.warning(
                    "approved_pairs was provided but contains no valid "
                    "(TargetID, CollectionID) pairs after normalisation; "
                    "no targets will be treated."
                )
            approved_target_ids = {
                normalize_target_id(tid) for tid, _ in approved_pairs
            }
            staged_target_ids = [
                tid for tid in staged_target_ids if tid in approved_target_ids
            ]
        elif staged_target_ids:
            logger.warning(
                "No approved pairs supplied for RealmID=%s: treating all %d "
                "staged candidate(s) without custodian approval filtering.",
                realm_id,
                len(staged_target_ids),
            )

        header_rows = self._fetch_header_rows(realm_id, staged_target_ids)
        targets_with_header = {
            normalize_target_id(row["TargetID"]) for row in header_rows
        }

        not_treated_target_ids = sorted(set(staged_target_ids) - targets_with_header)
        if not_treated_target_ids:
            logger.warning(
                "Skipping treatment for %d target(s) in RealmID=%s with no header UDF "
                "data: %s",
                len(not_treated_target_ids),
                realm_id,
                ", ".join(not_treated_target_ids),
            )

        recorded_target_ids: list[str] = []
        skipped_target_ids: list[str] = []
        failed_target_ids: list[str] = []
        failed_treatment_scripts: list[str] = []

        if targets_with_header:
            # Persist the header capture before any treatment script runs, so
            # the audit evidence survives a failed ledger write after the
            # source data has been purged.  A persistence failure here
            # propagates and aborts treatment before anything is purged.
            self.store.save_header_rows(realm_id, stage_run_id, header_rows)
            (
                recorded_target_ids,
                skipped_target_ids,
                failed_target_ids,
                failed_treatment_scripts,
            ) = self._run_treatments(
                realm_id=realm_id,
                header_rows=header_rows,
                allowed_target_ids=targets_with_header,
                approved_pairs=approved_pairs,
                stage_run_id=stage_run_id,
            )
        elif staged_target_ids:
            logger.info(
                "No staged targets in RealmID=%s resolved header UDF data; "
                "skipping treatment.",
                realm_id,
            )

        recorded_target_ids = sorted(set(recorded_target_ids))
        skipped_target_ids = sorted(set(skipped_target_ids))
        failed_target_ids = sorted(set(failed_target_ids))
        failed_treatment_scripts = sorted(set(failed_treatment_scripts))

        if skipped_target_ids:
            logger.info(
                "Recorded %d target(s) for RealmID=%s; %d target(s) skipped at "
                "record time (no header UDF data): %s",
                len(recorded_target_ids),
                realm_id,
                len(skipped_target_ids),
                ", ".join(skipped_target_ids),
            )

        if failed_target_ids:
            logger.error(
                "%d target(s) failed to persist for RealmID=%s: %s",
                len(failed_target_ids),
                realm_id,
                ", ".join(failed_target_ids),
            )

        return (
            recorded_target_ids,
            skipped_target_ids,
            not_treated_target_ids,
            failed_target_ids,
            failed_treatment_scripts,
        )

    def run(self, realm_id: int = 1) -> PipelineResult:
        """Execute both staging and treatment in a single automated cycle.

        Warning: this calls :meth:`treat` with ``approved_pairs=None``, which
        treats **every** staged candidate without custodian approval.  The CLI
        gates automated runs behind an explicit approval CSV; direct library
        callers of ``run()`` bypass that gate.  Use :meth:`stage` followed by
        :meth:`treat` with an explicit ``approved_pairs`` set when approval
        gating is required.
        """
        stage_res = self.stage(realm_id=realm_id)
        (
            recorded_target_ids,
            skipped_target_ids,
            not_treated_target_ids,
            failed_target_ids,
            failed_treatment_scripts,
        ) = self.treat(
            realm_id=realm_id,
            stage_run_id=stage_res.stage_run_id,
        )

        return PipelineResult(
            eligible_targets=stage_res.eligible_targets,
            eligibility_results=stage_res.eligibility_results,
            recorded_target_ids=recorded_target_ids,
            skipped_target_ids=skipped_target_ids,
            not_treated_target_ids=not_treated_target_ids,
            failed_target_ids=failed_target_ids,
            stage_run_id=stage_res.stage_run_id,
            failed_sync_scripts=stage_res.failed_sync_scripts,
            failed_candidate_scripts=stage_res.failed_candidate_scripts,
            failed_treatment_scripts=failed_treatment_scripts,
        )

    # ------------------------------------------------------------------
    # Stages
    # ------------------------------------------------------------------

    def _sync_events(self) -> list[str]:
        """Fetch and persist events per script; one failure never aborts the run.

        Returns the names of scripts whose fetch or persist step failed, so
        callers can surface the degradation instead of silently evaluating
        eligibility against stale event data.
        """
        failed_scripts: list[str] = []
        for script_name, context in self.store.get_event_contexts():
            try:
                rows = get_events(
                    script_name, context=context, registry=self.event_reg
                )
            except Exception:
                logger.exception(
                    "Event sync failed for script %s (EventTypeID=%s); continuing "
                    "with remaining scripts.",
                    script_name,
                    context.EventTypeName,
                )
                failed_scripts.append(script_name)
                continue

            try:
                self.store.save_events(rows)
            except Exception:
                logger.exception(
                    "Failed to persist events for script %s (EventTypeID=%s); "
                    "continuing with remaining scripts.",
                    script_name,
                    context.EventTypeName,
                )
                failed_scripts.append(script_name)

        return failed_scripts

    def _resolve_eligibility(self) -> list[EligibilityResult]:
        results = determine_eligibility(
            self.store.get_target_events(),
            self.store.get_target_aka(),
            self.rules,
            excluded_target_ids=self.store.get_excluded_target_ids(),
        )
        for result in results:
            logger.debug("%s", result)
        return results

    def _stage_candidates(
        self, realm_id: int, eligible_targets: list[str], stage_run_id: str
    ) -> list[str]:
        """Collect candidates from every realm script, then stage them in one batch.

        Returns the names of scripts whose candidate fetch failed, mirroring
        :meth:`_sync_events`, so callers can surface the under-staging instead
        of silently reviewing an incomplete candidate set.
        """
        staged: list[CandidateRow] = []
        failed_scripts: list[str] = []
        for script_name, context in self.store.get_candidate_contexts(realm_id):
            try:
                staged.extend(
                    get_candidates(
                        script_name,
                        eligible_targets,
                        context=context,
                        registry=self.candidate_reg,
                    )
                )
            except Exception:
                logger.exception(
                    "Candidate fetch failed for script %s in RealmID=%s; continuing "
                    "with remaining scripts.",
                    script_name,
                    realm_id,
                )
                failed_scripts.append(script_name)

        self.store.stage_candidates(staged, realm_id, stage_run_id)
        return failed_scripts

    def _fetch_header_rows(
        self, realm_id: int, staged_target_ids: Sequence[str]
    ) -> list[HeaderRow]:
        """Fetch header UDF rows for staged targets.

        A missing RealmHeaderScript is only fatal when there is something to
        fetch: with no staged targets nothing would be purged, so the
        empty-staging short-circuit is checked before the script requirement.
        """
        if not staged_target_ids:
            return []
        script_name = self.store.get_realm_header_script(realm_id)
        if not script_name:
            raise RuntimeError(
                f"No RealmHeaderScript configured for RealmID={realm_id}; aborting "
                "treatment so data is not purged without a header audit record."
            )
        return get_header_rows(
            script_name, staged_target_ids, registry=self.header_reg
        )

    def _run_treatments(
        self,
        realm_id: int,
        header_rows: list[HeaderRow],
        allowed_target_ids: set[str],
        approved_pairs: set[tuple[str, int]] | None = None,
        stage_run_id: str = "",
    ) -> tuple[list[str], list[str], list[str]]:
        """Treat in per-script batches, recording each batch before the next runs.

        Returns ``(recorded_target_ids, skipped_target_ids, failed_target_ids,
        failed_treatment_scripts)`` where *skipped* is reserved for targets the
        store could not record because header UDF data was missing at record
        time, *failed* means a persistence error prevented the batch from being
        written, and *failed_treatment_scripts* names the scripts whose
        execution raised.

        *stage_run_id* is threaded into :meth:`~azrael.core.storage.AzraelStore.record_treatment_batch`
        so the ledger rows carry provenance from this run's staged rows only.
        """
        if not stage_run_id:
            raise ValueError(
                "stage_run_id is required for _run_treatments(); without it the "
                "store cannot scope the ledger rows to this evaluation's staged "
                "candidates."
            )

        candidates = self.store.get_candidates_for_treatment(realm_id, stage_run_id)
        if allowed_target_ids is not None:
            candidates = [
                candidate
                for candidate in candidates
                if normalize_target_id(candidate.get("TargetID")) in allowed_target_ids
            ]
        if approved_pairs is not None:
            candidates = [
                candidate
                for candidate in candidates
                if (
                    normalize_target_id(candidate.get("TargetID")),
                    normalize_collection_id(candidate.get("CollectionID")),
                )
                in approved_pairs
            ]

        by_script: dict[str, list[TreatmentCandidate]] = defaultdict(list)
        unscripted_keys: list[tuple[str, int]] = []
        for candidate in candidates:
            raw_script = candidate.get("TreatmentScript", MISSING_TREATMENT_SCRIPT)

            if raw_script is MISSING_TREATMENT_SCRIPT:
                logger.error(
                    "Store enrichment contract violation: candidate for "
                    "TargetID=%s, CollectionID=%s is missing the "
                    "'TreatmentScript' key entirely.  This indicates the "
                    "store's get_candidates_for_treatment() query does not "
                    "project the column.  Candidate skipped.",
                    candidate.get("TargetID"),
                    candidate.get("CollectionID"),
                )
                continue

            if raw_script is None:
                # Explicitly unscripted (e.g. external vendor purge).
                # Only allowed when the custodian has approved via --approved-csv.
                if approved_pairs is not None:
                    norm_cid = normalize_collection_id(candidate.get("CollectionID"))
                    if norm_cid is None:
                        logger.error(
                            "Candidate for TargetID=%s, CollectionID=%s is "
                            "unscripted (external vendor purge) and approved "
                            "by the custodian, but its CollectionID is "
                            "missing or invalid.  Cannot record without a "
                            "mappable collection.  Candidate skipped.",
                            candidate.get("TargetID"),
                            candidate.get("CollectionID"),
                        )
                        continue
                    unscripted_keys.append(
                        (
                            normalize_target_id(candidate.get("TargetID")),
                            norm_cid,
                        )
                    )
                    logger.info(
                        "Candidate for TargetID=%s, CollectionID=%s is "
                        "unscripted (external vendor purge) and has been "
                        "approved by the custodian; recording without a "
                        "provider call.",
                        candidate.get("TargetID"),
                        candidate.get("CollectionID"),
                    )
                else:
                    logger.error(
                        "Candidate for TargetID=%s, CollectionID=%s has "
                        "TreatmentScript=None (no script configured).  "
                        "Cannot record as treated without custodian "
                        "approval.  Re-run with --approved-csv to approve "
                        "external vendor purges.  Candidate skipped.",
                        candidate.get("TargetID"),
                        candidate.get("CollectionID"),
                    )
                continue

            script = raw_script.strip() if isinstance(raw_script, str) else raw_script
            if not script:
                logger.error(
                    "Candidate for TargetID=%s, CollectionID=%s has an empty or "
                    "blank TreatmentScript (%r).  Cannot record as treated "
                    "without a provider call.  Candidate skipped.",
                    candidate.get("TargetID"),
                    candidate.get("CollectionID"),
                    raw_script,
                )
                continue

            by_script[script].append(candidate)

        recorded_target_ids: list[str] = []
        skipped_target_ids: list[str] = []
        failed_target_ids: list[str] = []
        failed_treatment_scripts: list[str] = []

        for script_name, group in by_script.items():
            batch_keys, script_failed = self._treat_group(
                realm_id, script_name, group
            )
            if script_failed:
                failed_treatment_scripts.append(script_name)
            if not batch_keys:
                continue

            try:
                batch_result = self.store.record_treatment_batch(
                    realm_id,
                    header_rows,
                    treated_keys=batch_keys,
                    stage_run_id=stage_run_id,
                )
            except Exception:
                failed_ids = [tid for tid, _ in batch_keys]
                logger.exception(
                    "Failed to record treatment batch for script %r in "
                    "RealmID=%s (%d target(s)); targets treated but NOT "
                    "persisted: %s",
                    script_name,
                    realm_id,
                    len(failed_ids),
                    ", ".join(failed_ids),
                )
                failed_target_ids.extend(failed_ids)
                continue

            recorded_target_ids.extend(batch_result.recorded_target_ids)
            skipped_target_ids.extend(batch_result.skipped_target_ids)

        # Record custodian-approved unscripted candidates (external vendor purges).
        # These bypass the provider call because the purge was performed externally
        # and confirmed by the custodian via --approved-csv.
        if unscripted_keys:
            logger.info(
                "Recording %d custodian-approved unscripted candidate(s) "
                "(external vendor purge) for RealmID=%s.",
                len(unscripted_keys),
                realm_id,
            )
            try:
                batch_result = self.store.record_treatment_batch(
                    realm_id,
                    header_rows,
                    treated_keys=unscripted_keys,
                    stage_run_id=stage_run_id,
                )
                recorded_target_ids.extend(batch_result.recorded_target_ids)
                skipped_target_ids.extend(batch_result.skipped_target_ids)
            except Exception:
                failed_ids = [tid for tid, _ in unscripted_keys]
                logger.exception(
                    "Failed to record custodian-approved unscripted batch in "
                    "RealmID=%s (%d target(s)); targets approved but NOT "
                    "persisted: %s",
                    realm_id,
                    len(failed_ids),
                    ", ".join(failed_ids),
                )
                failed_target_ids.extend(failed_ids)

        return (
            recorded_target_ids,
            skipped_target_ids,
            failed_target_ids,
            failed_treatment_scripts,
        )

    def _treat_group(
        self,
        realm_id: int,
        script_name: str,
        group: list[TreatmentCandidate],
    ) -> tuple[list[tuple[str, int]], bool]:
        """Execute one script's batch.

        Returns ``(batch_keys, script_failed)`` where *batch_keys* are the
        ``(TargetID, CollectionID)`` keys to record and *script_failed* is True
        when the provider's ``execute()`` raised, so the caller can surface the
        script instead of silently dropping its group from every result list.
        """
        batch_keys: list[tuple[str, int]] = []

        # Build the authoritative set of keys from the input group so that
        # provider-returned keys can be validated before recording.
        valid_keys: set[tuple[str, int]] = set()
        for c in group:
            norm_tid = normalize_target_id(c.get("TargetID"))
            norm_cid = normalize_collection_id(c.get("CollectionID"))
            if norm_tid and norm_cid is not None:
                valid_keys.add((norm_tid, norm_cid))

        try:
            provider = self.treatment_reg.get(script_name)
            results = provider.execute(script_name, group)
        except Exception:
            logger.exception(
                "Treatment script %s raised an exception for RealmID=%s (%d "
                "candidate(s)); continuing with remaining scripts.",
                script_name,
                realm_id,
                len(group),
            )
            return batch_keys, True

        try:
            for res in results:
                if not isinstance(res, dict):
                    logger.warning(
                        "Treatment script %s returned non-dict result %r; skipping.",
                        script_name,
                        res,
                    )
                    continue
                if res.get("status") == "SUCCESS":
                    target_id = normalize_target_id(res.get("TargetID"))
                    collection_id = normalize_collection_id(res.get("CollectionID"))
                    if not target_id or collection_id is None:
                        logger.warning(
                            "SUCCESS result from script %s missing or invalid "
                            "TargetID or CollectionID: %r",
                            script_name,
                            res,
                        )
                        continue
                    key = (target_id, collection_id)
                    if key not in valid_keys:
                        logger.warning(
                            "SUCCESS result from script %s contains key %r not "
                            "present in the input group; skipping to prevent "
                            "recording a foreign treatment.",
                            script_name,
                            key,
                        )
                        continue
                    batch_keys.append(key)
                else:
                    logger.error(
                        "Treatment failed for TargetID=%s, CollectionID=%s via %s: %s",
                        res.get("TargetID"),
                        res.get("CollectionID"),
                        script_name,
                        res.get("error", "Unknown error"),
                    )
        except Exception:
            logger.exception(
                "Unexpected error while processing results from script %s for "
                "RealmID=%s; returning %d successfully parsed key(s).",
                script_name,
                realm_id,
                len(batch_keys),
            )

        return batch_keys, False


__all__ = [
    "AzraelPipeline",
    "PipelineResult",
    "StageResult",
    "get_candidates",
    "get_events",
    "get_header_rows",
    "validate_candidate_fields",
    "validate_event_fields",
]