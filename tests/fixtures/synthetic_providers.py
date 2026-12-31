"""Domain-agnostic synthetic provider stubs for the core test suite.

The stubs use tuple rows aligned positionally to the ``azrael.core.providers``
headers, with surrogate IDs left as ``None`` for the pipeline to backfill from
the resolved config context -- and carry no domain-specific data.  The
script-name constants declared here
are referenced by the ``synthetic_config/`` CSVs so the config and the
registry wiring stay in sync.
"""

from __future__ import annotations

from azrael.core.models import (
    CandidateContext,
    CandidateRow,
    EventContext,
    EventRow,
    HeaderRow,
    TreatmentCandidate,
    TreatmentResult,
    normalize_target_id,
)
from azrael.core.providers import (
    format_candidate_rows,
    format_event_rows,
    format_header_rows,
)

__all__ = [
    "FIND_CANDIDATE_SYNTH_ACTIVITY",
    "FIND_CANDIDATE_SYNTH_REFERENCE",
    "FIND_LAST_EVENT_SYNTH",
    "FIND_SYNTH_HEADER",
    "PURGE_SYNTH_ACTIVITY",
    "PURGE_SYNTH_REFERENCE",
    "SYNTH_CANDIDATE_ROWS",
    "SYNTH_EVENT_ROWS",
    "SYNTH_HEADER_ROWS",
    "SyntheticCandidateProvider",
    "SyntheticEventProvider",
    "SyntheticFailingTreatmentProvider",
    "SyntheticHeaderProvider",
    "SyntheticTreatmentProvider",
]

FIND_SYNTH_HEADER = "find_synth_header"
FIND_LAST_EVENT_SYNTH = "find_last_event_synth"
FIND_CANDIDATE_SYNTH_ACTIVITY = "find_candidate_synth_activity"
FIND_CANDIDATE_SYNTH_REFERENCE = "find_candidate_synth_reference"
PURGE_SYNTH_ACTIVITY = "purge_synth_activity"
PURGE_SYNTH_REFERENCE = "purge_synth_reference"

# T-100001/T-100002/T-100003 carry 2010 events (over the 10-year retention
# window against the 2026-01-01 query date); T-200001 carries a 2025 event
# and is therefore ineligible.
SYNTH_EVENT_ROWS = [
    (
        FIND_LAST_EVENT_SYNTH,
        "T-100001",
        "Ann Old",
        None,
        "synth.activity",
        "T-100001-old",
        "2010-01-01",
        "2026-01-01",
    ),
    (
        FIND_LAST_EVENT_SYNTH,
        "T-100002",
        "Bob Old",
        None,
        "synth.activity",
        "T-100002-old",
        "2010-01-01",
        "2026-01-01",
    ),
    (
        FIND_LAST_EVENT_SYNTH,
        "T-100003",
        "Cat Old",
        None,
        "synth.activity",
        "T-100003-old",
        "2010-01-01",
        "2026-01-01",
    ),
    (
        FIND_LAST_EVENT_SYNTH,
        "T-200001",
        "Dan Recent",
        None,
        "synth.activity",
        "T-200001-recent",
        "2025-06-01",
        "2026-01-01",
    ),
]

# One row per eligible target per collection; T-200001 (ineligible) has none.
SYNTH_CANDIDATE_ROWS = [
    (
        FIND_CANDIDATE_SYNTH_ACTIVITY,
        "T-100001",
        None,
        None,
        None,
        "synth.activity",
        "T-100001",
        "1950-01-01",
        "2100-12-31",
        212,
        "2026-01-01",
    ),
    (
        FIND_CANDIDATE_SYNTH_ACTIVITY,
        "T-100002",
        None,
        None,
        None,
        "synth.activity",
        "T-100002",
        "1950-01-01",
        "2100-12-31",
        187,
        "2026-01-01",
    ),
    (
        FIND_CANDIDATE_SYNTH_ACTIVITY,
        "T-100003",
        None,
        None,
        None,
        "synth.activity",
        "T-100003",
        "1950-01-01",
        "2100-12-31",
        95,
        "2026-01-01",
    ),
    (
        FIND_CANDIDATE_SYNTH_REFERENCE,
        "T-100001",
        None,
        None,
        None,
        "synth.reference",
        "T-100001",
        "1950-01-01",
        "2100-12-31",
        14,
        "2026-01-01",
    ),
    (
        FIND_CANDIDATE_SYNTH_REFERENCE,
        "T-100002",
        None,
        None,
        None,
        "synth.reference",
        "T-100002",
        "1950-01-01",
        "2100-12-31",
        9,
        "2026-01-01",
    ),
    (
        FIND_CANDIDATE_SYNTH_REFERENCE,
        "T-100003",
        None,
        None,
        None,
        "synth.reference",
        "T-100003",
        "1950-01-01",
        "2100-12-31",
        23,
        "2026-01-01",
    ),
]


def _header_row(target_id: str) -> tuple:
    return (
        FIND_SYNTH_HEADER,
        target_id,
        *(f"{target_id}-udf{i:02d}" for i in range(1, 11)),
    )


# T-100003 deliberately has no header row: it is staged and approved but the
# header provider returns no UDF data for it, so it lands in the not-treated
# set instead of being purged.
SYNTH_HEADER_ROWS = [
    _header_row("T-100001"),
    _header_row("T-100002"),
]


class SyntheticEventProvider:
    """Emits the synthetic event rows for the configured event script."""

    def fetch(
        self, script_name: str, context: EventContext | None = None
    ) -> list[EventRow]:
        return format_event_rows(SYNTH_EVENT_ROWS, script_name)


class SyntheticCandidateProvider:
    """Emits synthetic candidate rows scoped to the eligible targets."""

    def fetch(
        self,
        script_name: str,
        eligible_targets: list[str],
        context: CandidateContext | None = None,
    ) -> list[CandidateRow]:
        eligible_set = {
            normalize_target_id(target_id)
            for target_id in eligible_targets
            if normalize_target_id(target_id)
        }
        rows = [
            row
            for row in SYNTH_CANDIDATE_ROWS
            if normalize_target_id(row[1]) in eligible_set
        ]
        return format_candidate_rows(rows, script_name)


class SyntheticHeaderProvider:
    """Emits the synthetic header (UDF) rows for treated targets."""

    def fetch(
        self, script_name: str, treated_targets: list[str]
    ) -> list[HeaderRow]:
        return format_header_rows(SYNTH_HEADER_ROWS, script_name, treated_targets)


class SyntheticTreatmentProvider:
    """Reports every candidate as successfully treated."""

    def execute(
        self, script_name: str, candidates: list[TreatmentCandidate]
    ) -> list[TreatmentResult]:
        return [
            {
                "TargetID": candidate["TargetID"],
                "CollectionID": candidate["CollectionID"],
                "status": "SUCCESS",
            }
            for candidate in candidates
        ]


class SyntheticFailingTreatmentProvider:
    """Reports every candidate as failed, simulating a purge error."""

    def execute(
        self, script_name: str, candidates: list[TreatmentCandidate]
    ) -> list[TreatmentResult]:
        return [
            {
                "TargetID": candidate["TargetID"],
                "CollectionID": candidate["CollectionID"],
                "status": "FAILED",
                "error": "Simulated purge failure",
            }
            for candidate in candidates
        ]