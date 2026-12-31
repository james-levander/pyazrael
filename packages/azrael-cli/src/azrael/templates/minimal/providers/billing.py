"""BILLING realm (invoice system) source-system adapters.

One adapter per provider protocol in ``azrael.core.providers``:

* :class:`LastInvoiceDateProvider` -- event provider (activity dates)
* :class:`InvoiceCandidateProvider` -- candidate provider (records to purge)
* :class:`InvoiceHeaderProvider` -- header provider (audit UDFs)
* :class:`PurgeInvoicesProvider` -- treatment provider (the purge itself)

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
    "InvoiceCandidateProvider",
    "InvoiceHeaderProvider",
    "LastInvoiceDateProvider",
    "PurgeInvoicesProvider",
]

# Entry-point script names: each provider accepts exactly the name it is
# registered under in pyproject.toml.
EVENT_SCRIPT = "find_last_invoice_date"
CANDIDATE_SCRIPT = "find_candidate_collections_invoices"
HEADER_SCRIPT = "find_billing_header"
TREATMENT_SCRIPT = "purge_invoices"

# Header UDF fixtures keyed by TargetID (UDF_01 CustomerName, UDF_02
# FirstInvoiceDate, UDF_03 LastInvoiceDate). CUST-003 has no entry on
# purpose: see InvoiceHeaderProvider.
HEADER_FIXTURES = {
    "CUST-001": ("Acme Corp", "2010-01-15", "2015-03-10"),
    "CUST-002": ("Globex", "2024-06-01", "2026-06-01"),
}


class LastInvoiceDateProvider:
    """Event provider: the date each customer was last invoiced.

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
                "SourceOfCollection": "invoicing.last_invoice",
                "SourceCollectionKey": f"{target_id}-last-invoice",
                "SourceCollectionDate": last_invoice,
                "QueryDate": QUERY_DATE,
            }
            for target_id, name, last_invoice, *_ in CUSTOMER_FIXTURES
        ]


class InvoiceCandidateProvider:
    """Candidate provider: archived invoices belonging to eligible targets.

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
                "SourceOfCollection": "invoicing.invoice_archive",
                "SourceQueryKey": f"{target_id}-invoices",
                "SourceQueryStartDate": "2000-01-01",
                "SourceQueryEndDate": QUERY_DATE,
                "NumberOfRecords": record_count,
                "QueryDate": QUERY_DATE,
            }
            for target_id, _, _, record_count, *_ in CUSTOMER_FIXTURES
            if normalize_target_id(target_id) in eligible
        ]


class InvoiceHeaderProvider:
    """Header provider: audit UDFs captured before purge.

    CUST-003 (Initech) is deliberately absent from ``HEADER_FIXTURES``: a
    target with no header UDF data is never treated even with custodian
    approval (the evidence gate), so a stock run leaves it untouched. Add a
    CUST-003 entry to see it treated instead.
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
                "UDF_02": first_invoice,
                "UDF_03": last_invoice,
            }
            for target_id, (name, first_invoice, last_invoice) in (
                HEADER_FIXTURES.items()
            )
            if normalize_target_id(target_id) in treated
        ]


class PurgeInvoicesProvider:
    """Treatment provider: destroys archived invoices for approved targets.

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