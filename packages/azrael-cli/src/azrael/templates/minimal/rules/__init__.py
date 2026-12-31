"""Retention rules for the minimal Azrael plugin example.

Two realms share one rule set: BILLING (``last_invoice_date``) and SALES
(``last_order_date``). Each realm's rules live in their own module --
``billing`` and ``sales`` -- and are combined here into the single ``RULES``
list advertised under the ``minimal_demo`` entry point. A record older than
:data:`RETENTION_YEARS` is ELIGIBLE for purge; anything newer is explicitly
NOT_ELIGIBLE so the run reports a reason instead of falling through to "no
rule matched". The rule primitives (``Rule``, ``has_valid_dates``,
``is_more_than_years_ago``) come from ``azrael.core.rules``; all domain
knowledge lives here.
"""

from __future__ import annotations

from azrael.core.rules import Rule

# Shared retention policy. Defined before the realm modules are imported so
# they can read it from the package namespace.
RETENTION_YEARS = 7

from .billing import BILLING_RULES
from .sales import SALES_RULES

__all__ = ["RETENTION_YEARS", "RULES"]

RULES: list[Rule] = [*BILLING_RULES, *SALES_RULES]