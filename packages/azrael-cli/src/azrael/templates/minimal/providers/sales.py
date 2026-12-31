"""SALES realm (CRM system) source-system adapters.

One adapter per provider protocol in ``azrael.core.providers``:

* :class:`SalesOrderEventProvider` -- event provider (activity dates)
* :class:`SalesOrderCandidateProvider` -- candidate provider (records to purge)
* :class:`SalesHeaderProvider` -- header provider (audit UDFs)
* :class:`PurgeCustAndSalesOrdersProvider` -- treatment provider (the purge itself)

Each class accepts exactly the script name it is registered under in
``pyproject.toml``; a mismatch is an error rather than a silent fallback.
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

from . import CUSTOMER_FIXTURES, QUERY_DATE, _require_script

__all__ = [
    "PurgeCustAndSalesOrdersProvider",
    "SalesHeaderProvider",
    "SalesOrderCandidateProvider",
    "SalesOrderEventProvider",
]

# Entry-point script names: each provider accepts exactly the name it is
# registered under in pyproject.toml.
EVENT_SCRIPT = "find_last_order_date"
CANDIDATE_SCRIPT = "find_candidate_collections_sales_orders"
HEADER_SCRIPT = "find_sales_header"
TREATMENT_SCRIPT = "purge_cust_and_sales_orders"

# Header UDF fixtures keyed by TargetID (UDF_01 CustomerName, UDF_02
# AccountOpenDate, UDF_03 AccountCloseDate). CUST-003 has no entry on
# purpose, mirroring the BILLING evidence gate.
HEADER_FIXTURES = {
    "CUST-001": ("Acme Corp", "2005-03-14", "2015-08-22"),
    "CUST-002": ("Globex", "2020-07-01", "2026-09-15"),
}


class SalesOrderEventProvider:
    """Event provider: the date each customer last placed an order.

    ``context`` is accepted and ignored: the mock adapter is not scoped by
    event context, but the protocol signature is honoured so a real adapter
    can drop in without call-site changes.
    """

    def fetch(
        self, script_name: str, context: EventContext | None = None
    ) -> list[EventRow]:
        _require_script(script_name, EVENT_SCRIPT)
        # You would put your actual data fetching logic here.
        return [
            {
                "TargetID": target_id,
                "Name": name,
                "SourceOfCollection": "crm.last_order",
                "SourceCollectionKey": f"{target_id}-last-order",
                "SourceCollectionDate": last_order,
                "QueryDate": QUERY_DATE,
            }
            for target_id, name, _, _, last_order, _ in CUSTOMER_FIXTURES
        ]


class SalesOrderCandidateProvider:
    """Candidate provider: archived sales orders belonging to eligible targets.

    Real source systems scope their query to the resolved eligible targets,
    so this adapter narrows the fixtures to them. The pipeline also filters
    (belt-and-braces), so this is not load-bearing for correctness -- it
    keeps the mock modelling real behaviour.
    """

    def fetch(
        self,
        script_name: str,
        eligible_targets: list[str],
        context: CandidateContext | None = None,
    ) -> list[CandidateRow]:
        _require_script(script_name, CANDIDATE_SCRIPT)
        eligible = {
            normalize_target_id(target_id)
            for target_id in eligible_targets
            if normalize_target_id(target_id)
        }
        # You would put your actual data fetching logic here.
        return [
            {
                "TargetID": target_id,
                "SourceOfCollection": "crm.sales_order_archive",
                "SourceQueryKey": f"{target_id}-sales-orders",
                "SourceQueryStartDate": "2000-01-01",
                "SourceQueryEndDate": QUERY_DATE,
                "NumberOfRecords": order_count,
                "QueryDate": QUERY_DATE,
            }
            for target_id, _, _, _, _, order_count in CUSTOMER_FIXTURES
            if normalize_target_id(target_id) in eligible
        ]


class SalesHeaderProvider:
    """Header provider: SALES audit UDFs captured before purge.

    CUST-003 (Initech) is deliberately absent from ``HEADER_FIXTURES``,
    mirroring the BILLING evidence gate: a target with no header UDF data is
    never treated even with custodian approval.
    """

    def fetch(self, script_name: str, treated_targets: list[str]) -> list[HeaderRow]:
        _require_script(script_name, HEADER_SCRIPT)
        treated = {
            normalize_target_id(target_id)
            for target_id in treated_targets
            if normalize_target_id(target_id)
        }
        # You would put your actual data fetching logic here.
        return [
            {
                "TargetID": target_id,
                "UDF_01": name,
                "UDF_02": account_open,
                "UDF_03": account_close,
            }
            for target_id, (name, account_open, account_close) in (
                HEADER_FIXTURES.items()
            )
            if normalize_target_id(target_id) in treated
        ]


class PurgeCustAndSalesOrdersProvider:
    """Treatment provider: removes approved customers and their archived
    sales orders from the CRM.

    Irreversible: this is the one adapter that cannot be undone, so the
    caller must have already resolved eligibility and applied exclusions.
    """

    def execute(
        self, script_name: str, candidates: list[TreatmentCandidate]
    ) -> list[TreatmentResult]:
        _require_script(script_name, TREATMENT_SCRIPT)

        results: list[TreatmentResult] = []
        for candidate in candidates:
            # Place actual purge/de-identification logic here using:
            # candidate["SourceOfCollection"], candidate["SourceQueryKey"], etc.
            results.append(
                {
                    "TargetID": candidate["TargetID"],
                    "CollectionID": candidate["CollectionID"],
                    "status": "SUCCESS",
                }
            )
        return results