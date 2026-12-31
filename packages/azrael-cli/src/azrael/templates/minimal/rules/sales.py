"""SALES (order) retention rules.

A ``last_order_date`` record older than the shared ``RETENTION_YEARS`` is
ELIGIBLE for purge; anything newer is explicitly NOT_ELIGIBLE so the run
reports a reason instead of falling through to "no rule matched".
"""

from __future__ import annotations

from azrael.core.rules import Rule, has_valid_dates, is_more_than_years_ago

from . import RETENTION_YEARS

__all__ = ["SALES_RULES"]

SALES_RULES: list[Rule] = [
    Rule(
        name="sales_order_older_than_7_years",
        outcome="ELIGIBLE",
        reason="Sales order record is older than 7 years",
        matches=lambda event: (
            event.EventTypeName == "last_order_date"
            and has_valid_dates(event)
            and is_more_than_years_ago(event, RETENTION_YEARS)
        ),
    ),
    Rule(
        name="sales_order_within_7_years",
        outcome="NOT_ELIGIBLE",
        reason="Sales order record is within 7 years",
        matches=lambda event: (
            event.EventTypeName == "last_order_date"
            and has_valid_dates(event)
            and not is_more_than_years_ago(event, RETENTION_YEARS)
        ),
    ),
]