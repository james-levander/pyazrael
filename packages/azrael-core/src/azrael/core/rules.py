"""Domain-agnostic eligibility rule engine.

Jurisdiction/event catalogues, ID-shape heuristics, and concrete rule tables
are domain concerns and must live outside this module.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import date

from .models import (
    AkaRelationship,
    EligibilityResult,
    RuleMatch,
    TargetEvent,
    normalize_target_id,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Rule:
    """A single eligibility rule evaluated against each staged ``TargetEvent``.

    ``matches`` receives only the fixed :class:`~azrael.core.models.TargetEvent`
    fields; any extra attributes a provider supplies are discarded before
    persistence, so sensitive values (e.g. date of birth) never reach a rule
    unless they are explicitly mapped into a ``TargetEvent`` field.
    """

    name: str
    outcome: str
    reason: str
    matches: Callable[[TargetEvent], bool]

    def __post_init__(self) -> None:
        if self.outcome not in _VALID_OUTCOMES:
            raise ValueError(
                f"Rule {self.name!r} has invalid outcome {self.outcome!r}; "
                f"must be one of {sorted(_VALID_OUTCOMES)}"
            )


OUTCOME_PRIORITY = {
    "NOT_ELIGIBLE": 1,
    "ELIGIBLE": 2,
}

_VALID_OUTCOMES = frozenset(OUTCOME_PRIORITY)

#: Synthetic rule name for the fail-closed date-validation match.  It is not
#: part of any configured rule table; it appears in audit trails only when a
#: record's dates are malformed.
_DATE_VALIDATION_RULE = "date_validation"


def _parse_iso_date(value: str | None) -> date | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return date.fromisoformat(value.strip())
    except ValueError:
        return None


def is_more_than_years_ago(record: TargetEvent, years: int = 10) -> bool:
    """Return True if SourceCollectionDate is strictly more than `years` calendar years before QueryDate."""
    source_date = _parse_iso_date(record.SourceCollectionDate)
    query_date = _parse_iso_date(record.QueryDate)
    if source_date is None or query_date is None:
        raise ValueError(
            f"Invalid ISO date(s) for TargetID={record.TargetID!r}: "
            f"SourceCollectionDate={record.SourceCollectionDate!r}, QueryDate={record.QueryDate!r}"
        )
    try:
        cutoff = query_date.replace(year=query_date.year - years)
    except ValueError:
        # Handle Feb 29 on a leap year when target year is not a leap year
        cutoff = query_date.replace(year=query_date.year - years, day=28)
    return source_date < cutoff


def has_valid_dates(record: TargetEvent) -> bool:
    return (
        _parse_iso_date(record.SourceCollectionDate) is not None
        and _parse_iso_date(record.QueryDate) is not None
    )


def evaluate_rules(
    records: Sequence[TargetEvent],
    rules: Sequence[Rule],
) -> dict[str, list[RuleMatch]]:
    """Evaluate every row and group rule matches by normalised TargetID."""
    matches_by_target: dict[str, list[RuleMatch]] = {}

    for record in records:
        target_id = normalize_target_id(record.TargetID)
        if not target_id:
            logger.warning("Skipping rule evaluation for blank TargetID: %r", record)
            continue

        matches_by_target.setdefault(target_id, [])

        if not has_valid_dates(record):
            logger.warning(
                "Skipping rule evaluation for TargetID=%r due to invalid date(s): "
                "SourceCollectionDate=%r, QueryDate=%r",
                target_id,
                record.SourceCollectionDate,
                record.QueryDate,
            )
            # Fail closed with an accurate audit reason.  Without this match the
            # target would resolve to the generic "No eligibility rule matched"
            # reason, and one malformed record could not block a target whose
            # other records look eligible.
            matches_by_target[target_id].append(
                RuleMatch(
                    rule=_DATE_VALIDATION_RULE,
                    outcome_priority=OUTCOME_PRIORITY["NOT_ELIGIBLE"],
                    outcome="NOT_ELIGIBLE",
                    reason=(
                        "Invalid date(s) in source record: "
                        f"SourceCollectionDate={record.SourceCollectionDate!r}, "
                        f"QueryDate={record.QueryDate!r}"
                    ),
                    event_date=record.SourceCollectionDate,
                )
            )
            continue

        for rule in rules:
            try:
                matched = rule.matches(record)
            except Exception:
                logger.exception(
                    "Rule %r raised an exception while evaluating TargetID=%r; "
                    "failing closed for this record.",
                    rule.name,
                    target_id,
                )
                # A crash in a protective (NOT_ELIGIBLE) rule must not silently
                # leave only an ELIGIBLE match behind, so record a synthetic
                # NOT_ELIGIBLE match and keep evaluating the remaining rules.
                matches_by_target[target_id].append(
                    RuleMatch(
                        rule=rule.name,
                        outcome_priority=OUTCOME_PRIORITY["NOT_ELIGIBLE"],
                        outcome="NOT_ELIGIBLE",
                        reason=f"Rule evaluation error: {rule.name}",
                        event_date=record.SourceCollectionDate,
                    )
                )
                continue

            if matched:
                priority = OUTCOME_PRIORITY.get(rule.outcome)
                if priority is None:
                    logger.error(
                        "Rule %r has unrecognised outcome %r; skipping match "
                        "for TargetID=%r.",
                        rule.name,
                        rule.outcome,
                        target_id,
                    )
                    continue

                matches_by_target[target_id].append(
                    RuleMatch(
                        rule=rule.name,
                        outcome_priority=priority,
                        outcome=rule.outcome,
                        reason=rule.reason,
                        event_date=record.SourceCollectionDate,
                    )
                )

    return matches_by_target


def _format_aka_blocking_reason(
    blocking_ids: list[str],
    excluded: set[str],
    original_outcomes: dict[str, str],
) -> str:
    """Build an accurate, non-contradictory audit reason across distinct blocker causes."""
    excluded_blockers = [tid for tid in blocking_ids if tid in excluded]
    ineligible_blockers = [
        tid for tid in blocking_ids if tid not in excluded and tid in original_outcomes
    ]
    missing_activity_blockers = [
        tid for tid in blocking_ids if tid not in excluded and tid not in original_outcomes
    ]

    clauses: list[str] = []

    if excluded_blockers:
        joined = ", ".join(excluded_blockers)
        if len(excluded_blockers) == 1:
            clauses.append(f"related id ({joined}) is excluded (e.g. Legal Hold)")
        else:
            clauses.append(f"related ids ({joined}) are excluded (e.g. Legal Hold)")

    if ineligible_blockers:
        joined = ", ".join(ineligible_blockers)
        if len(ineligible_blockers) == 1:
            clauses.append(f"related id ({joined}) is not eligible")
        else:
            clauses.append(f"related ids ({joined}) are not eligible")

    if missing_activity_blockers:
        joined = ", ".join(missing_activity_blockers)
        if len(missing_activity_blockers) == 1:
            clauses.append(f"related id ({joined}) has no activity/eligibility result")
        else:
            clauses.append(f"related ids ({joined}) have no activity/eligibility result")

    return f"Not eligible via TargetAka because {'; and '.join(clauses)}"


def resolve_eligibility(
    matches_by_target: dict[str, list[RuleMatch]],
    aka_relationships: Sequence[AkaRelationship],
    excluded_target_ids: set[str] | None = None,
) -> list[EligibilityResult]:
    """Resolve individual eligibility, then apply exclusions and related-ID restrictions."""
    excluded = {
        normalize_target_id(tid)
        for tid in (excluded_target_ids or set())
        if normalize_target_id(tid)
    }
    results_by_target: dict[str, EligibilityResult] = {}

    for raw_target_id, matches in matches_by_target.items():
        target_id = normalize_target_id(raw_target_id)
        if target_id in excluded:
            outcome = "NOT_ELIGIBLE"
            reason = "Target is excluded (e.g. Legal Hold)"
        elif not matches:
            outcome = "NOT_ELIGIBLE"
            reason = "No eligibility rule matched"
        else:
            selected_match = min(matches, key=lambda match: match.outcome_priority)
            outcome = selected_match.outcome
            reason = selected_match.reason

        results_by_target[target_id] = EligibilityResult(
            TargetID=target_id,
            outcome=outcome,
            eligible=(outcome == "ELIGIBLE"),
            reason=reason,
            matched_rules=matches,
        )

    original_outcomes = {
        target_id: result.outcome for target_id, result in results_by_target.items()
    }

    related_ids: dict[str, set[str]] = {}

    for relationship in aka_relationships:
        first_id = normalize_target_id(relationship.TargetID1)
        second_id = normalize_target_id(relationship.TargetID2)
        if not first_id or not second_id:
            continue

        related_ids.setdefault(first_id, set()).add(second_id)
        related_ids.setdefault(second_id, set()).add(first_id)

    visited: set[str] = set()

    for starting_id in list(related_ids.keys()):
        if starting_id in visited:
            continue

        group: set[str] = set()
        pending = [starting_id]

        while pending:
            target_id = pending.pop()
            if target_id in visited:
                continue
            visited.add(target_id)
            group.add(target_id)
            pending.extend(related_ids[target_id] - visited)

        blocking_ids = sorted(
            target_id
            for target_id in group
            if original_outcomes.get(target_id) != "ELIGIBLE" or target_id in excluded
        )

        if not blocking_ids:
            continue

        reason = _format_aka_blocking_reason(
            blocking_ids=blocking_ids,
            excluded=excluded,
            original_outcomes=original_outcomes,
        )

        for target_id in group:
            result = results_by_target.get(target_id)

            if result is None or not result.eligible:
                continue

            results_by_target[target_id] = replace(
                result,
                outcome="NOT_ELIGIBLE",
                eligible=False,
                reason=reason,
                related_blocking_ids=blocking_ids.copy(),
            )

    return list(results_by_target.values())


def determine_eligibility(
    activity_data: Sequence[TargetEvent],
    aka_relationships: Sequence[AkaRelationship],
    rules: Sequence[Rule],
    excluded_target_ids: set[str] | None = None,
) -> list[EligibilityResult]:
    """Evaluate the supplied rule table against activity data and resolve eligibility."""
    matches = evaluate_rules(activity_data, rules)
    return resolve_eligibility(matches, aka_relationships, excluded_target_ids)
