"""Domain-agnostic synthetic rule table for the core test suite.

The sample rules gate on a single synthetic event type name and the
date-age window only -- no jurisdiction names, ID-shape heuristics, or
other domain knowledge -- so the core tests can exercise the rule
engine and the full pipeline without any example plugin.
"""

from __future__ import annotations

from azrael.core.rules import Rule, has_valid_dates, is_more_than_years_ago

__all__ = ["SAMPLE_EVENT_NAME", "SAMPLE_RULES"]

SAMPLE_EVENT_NAME = "sample_activity"

SAMPLE_RULES: list[Rule] = [
    Rule(
        name="sample_activity_more_than_10_years",
        outcome="ELIGIBLE",
        reason="Sample activity found more than 10 years ago",
        matches=lambda record: (
            record.EventTypeName == SAMPLE_EVENT_NAME
            and has_valid_dates(record)
            and is_more_than_years_ago(record, 10)
        ),
    ),
    Rule(
        name="sample_activity_within_10_years",
        outcome="NOT_ELIGIBLE",
        reason="Sample activity found within 10 years",
        matches=lambda record: (
            record.EventTypeName == SAMPLE_EVENT_NAME
            and has_valid_dates(record)
            and not is_more_than_years_ago(record, 10)
        ),
    ),
]