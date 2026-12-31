from dataclasses import dataclass, field
from typing import Any

from azrael.core.models import (
    AkaRelationship,
    CandidateContext,
    CandidateRow,
    EventContext,
    EventRow,
    HeaderRow,
    TargetEvent,
    TreatmentCandidate,
    TreatmentRecordingResult,
    normalize_target_id,
)
from azrael.core.pipeline import AzraelPipeline
from azrael.core.providers import ProviderRegistry
from azrael.core.rules import Rule, has_valid_dates, is_more_than_years_ago


@dataclass
class FakeAzraelStore:
    """In-memory AzraelStore implementation with zero SQLite dependencies."""

    event_contexts: list[tuple[str, EventContext]] = field(default_factory=list)
    candidate_contexts: list[tuple[str, CandidateContext]] = field(default_factory=list)
    aka_relationships: list[AkaRelationship] = field(default_factory=list)
    excluded_ids: set[str] = field(default_factory=set)
    header_scripts: dict[int, str] = field(default_factory=dict)
    treatment_scripts: dict[int, str | None] = field(default_factory=dict)

    staged_events: list[TargetEvent] = field(default_factory=list)
    staged_candidates: list[CandidateRow] = field(default_factory=list)
    saved_header_rows: list[tuple[int, str, HeaderRow]] = field(default_factory=list)
    recorded_headers: list[HeaderRow] = field(default_factory=list)
    recorded_summaries: list[tuple[int, str, int]] = field(default_factory=list)

    def clear_stage(self, realm_id: int | None = None) -> None:
        """Drop staged rows, scoped to *realm_id* when one is given.

        Mirrors :meth:`SqliteAzraelStore.clear_stage`: a realm-scoped call only
        removes the staging rows that belong to that realm (leaving other realms
        intact), while ``None`` truncates the whole stage (legacy global
        behaviour).
        """
        if realm_id is None:
            self.staged_events.clear()
            self.staged_candidates.clear()
            self.saved_header_rows.clear()
            return

        # EventStage rows carry no realm of their own, so resolve it through the
        # event context chain, exactly as the realm-scoped DELETE joins do.
        realm_by_event_type = {
            ctx.EventTypeID: ctx.RealmID for _, ctx in self.event_contexts
        }
        self.staged_events[:] = [
            event
            for event in self.staged_events
            if realm_by_event_type.get(event.EventTypeID) != realm_id
        ]
        self.staged_candidates[:] = [
            row
            for row in self.staged_candidates
            if row.get("_RealmID") != realm_id
        ]
        self.saved_header_rows[:] = [
            entry
            for entry in self.saved_header_rows
            if entry[0] != realm_id
        ]

    def get_event_contexts(self) -> list[tuple[str, EventContext]]:
        return list(self.event_contexts)

    def save_events(self, events: list[EventRow]) -> None:
        ctx_by_et = {ctx.EventTypeID: ctx for _, ctx in self.event_contexts}
        for row in events:
            et_id = row["EventTypeID"]
            ctx = ctx_by_et[et_id]
            self.staged_events.append(
                TargetEvent(
                    TargetID=normalize_target_id(row["TargetID"]),
                    Name=row.get("Name"),
                    JurisdictionID=ctx.JurisdictionID,
                    JurisdictionName=ctx.JurisdictionName,
                    EventTypeID=et_id,
                    EventTypeName=ctx.EventTypeName,
                    SourceOfCollection=row["SourceOfCollection"],
                    SourceCollectionKey=row["SourceCollectionKey"],
                    SourceCollectionDate=row["SourceCollectionDate"],
                    QueryDate=row["QueryDate"],
                )
            )

    def get_target_events(self) -> list[TargetEvent]:
        return list(self.staged_events)

    def get_target_aka(self) -> list[AkaRelationship]:
        return list(self.aka_relationships)

    def get_excluded_target_ids(self) -> set[str]:
        return {normalize_target_id(tid) for tid in self.excluded_ids}

    def get_candidate_contexts(self, realm_id: int) -> list[tuple[str, CandidateContext]]:
        return [
            (script, ctx)
            for script, ctx in self.candidate_contexts
            if ctx.RealmID == realm_id
        ]

    def stage_candidates(
        self, rows: list[CandidateRow], realm_id: int, stage_run_id: str
    ) -> None:
        excluded = self.get_excluded_target_ids()
        for row in rows:
            tid = normalize_target_id(row["TargetID"])
            if tid not in excluded:
                self.staged_candidates.append(
                    {
                        **row,
                        "TargetID": tid,
                        "_RealmID": realm_id,
                        "_StageRunID": stage_run_id,
                    }
                )

    def get_staged_target_ids(
        self, realm_id: int, stage_run_id: str
    ) -> list[str]:
        return sorted(
            {
                row["TargetID"]
                for row in self.staged_candidates
                if row.get("_StageRunID") == stage_run_id
                and row.get("_RealmID") == realm_id
            }
        )

    def get_realm_header_script(self, realm_id: int) -> str | None:
        return self.header_scripts.get(realm_id)

    def get_candidates_for_treatment(
        self, realm_id: int, stage_run_id: str
    ) -> list[TreatmentCandidate]:
        already_treated = {
            (tid, cid) for r_id, tid, cid in self.recorded_summaries if r_id == realm_id
        }
        return [
            {
                **row,
                "TreatmentScript": self.treatment_scripts.get(row["CollectionID"]),
            }
            for row in self.staged_candidates
            if row.get("_StageRunID") == stage_run_id
            and row.get("_RealmID") == realm_id
            and (row["TargetID"], row["CollectionID"]) not in already_treated
        ]

    def save_header_rows(
        self,
        realm_id: int,
        stage_run_id: str,
        header_rows: list[HeaderRow],
    ) -> None:
        for row in header_rows:
            self.saved_header_rows.append((realm_id, stage_run_id, row))

    def record_treatment_batch(
        self,
        realm_id: int,
        header_udfs: list[HeaderRow],
        treated_keys: list[tuple[str, int]],
        stage_run_id: str,
    ) -> TreatmentRecordingResult:
        udf_map = {normalize_target_id(h["TargetID"]): h for h in header_udfs}
        recorded: set[str] = set()
        skipped: set[str] = set()

        for target_id, collection_id in treated_keys:
            tid = normalize_target_id(target_id)
            if tid not in udf_map:
                skipped.add(tid)
                continue
            if not any(normalize_target_id(h["TargetID"]) == tid for h in self.recorded_headers):
                self.recorded_headers.append(udf_map[tid])
            self.recorded_summaries.append((realm_id, tid, collection_id))
            recorded.add(tid)

        return TreatmentRecordingResult(
            recorded_target_ids=sorted(recorded),
            skipped_target_ids=sorted(skipped),
        )


def test_core_pipeline_runs_with_fake_store_and_custom_rules():
    """Verify pyazrael-core operates without SQLite or domain-specific rules."""
    finance_rules = [
        Rule(
            name="finance_invoice_over_7_years",
            outcome="ELIGIBLE",
            reason="Invoice older than 7 years",
            matches=lambda r: (
                r.EventTypeName == "last_invoice_date"
                and has_valid_dates(r)
                and is_more_than_years_ago(r, 7)
            ),
        ),
        Rule(
            name="finance_invoice_within_7_years",
            outcome="NOT_ELIGIBLE",
            reason="Invoice within 7 years",
            matches=lambda r: (
                r.EventTypeName == "last_invoice_date"
                and has_valid_dates(r)
                and not is_more_than_years_ago(r, 7)
            ),
        ),
    ]

    store = FakeAzraelStore(
        event_contexts=[
            (
                "fetch_invoices",
                EventContext(
                    EventTypeID=1,
                    EventTypeName="last_invoice_date",
                    CollectionID=10,
                    CollectionName="invoices",
                    RepositoryID=100,
                    RepositoryName="ERP",
                    JurisdictionID=1,
                    JurisdictionName="GLOBAL",
                    RealmID=2,
                    RealmName="FINANCE",
                ),
            )
        ],
        candidate_contexts=[
            (
                "find_invoice_rows",
                CandidateContext(
                    RepositoryID=100,
                    RepositoryName="ERP",
                    CollectionID=10,
                    CollectionName="invoices",
                    JurisdictionID=1,
                    JurisdictionName="GLOBAL",
                    RealmID=2,
                    RealmName="FINANCE",
                ),
            )
        ],
        header_scripts={2: "fetch_vendor_header"},
        treatment_scripts={10: "purge_invoices"},
    )

    event_reg: ProviderRegistry[Any] = ProviderRegistry("event")
    candidate_reg: ProviderRegistry[Any] = ProviderRegistry("candidate")
    header_reg: ProviderRegistry[Any] = ProviderRegistry("header")
    treatment_reg: ProviderRegistry[Any] = ProviderRegistry("treatment")

    class PurgeInvoicesProvider:
        def execute(self, script_name: str, candidates: list):
            return [
                {
                    "TargetID": c["TargetID"],
                    "CollectionID": c["CollectionID"],
                    "status": "SUCCESS",
                }
                for c in candidates
            ]

    class InvoiceEventProvider:
        def fetch(self, script_name: str, context: EventContext | None = None):
            return [
                {
                    "TargetID": "VEND-001",
                    "Name": "Acme Corp",
                    "SourceOfCollection": "erp.invoices",
                    "SourceCollectionKey": "INV-100",
                    "SourceCollectionDate": "2015-01-01",
                    "QueryDate": "2026-01-01",
                },
                {
                    "TargetID": "VEND-002",
                    "Name": "Beta Ltd",
                    "SourceOfCollection": "erp.invoices",
                    "SourceCollectionKey": "INV-200",
                    "SourceCollectionDate": "2024-01-01",
                    "QueryDate": "2026-01-01",
                },
            ]

    class InvoiceCandidateProvider:
        def fetch(
            self,
            script_name: str,
            eligible_targets: list[str],
            context: CandidateContext | None = None,
        ):
            return [
                {
                    "TargetID": tid,
                    "SourceOfCollection": "erp.invoices",
                    "SourceQueryKey": tid,
                    "SourceQueryStartDate": "2000-01-01",
                    "SourceQueryEndDate": "2026-01-01",
                    "NumberOfRecords": 12,
                    "QueryDate": "2026-01-01",
                }
                for tid in eligible_targets
            ]

    class VendorHeaderProvider:
        def fetch(self, script_name: str, treated_targets: list[str]):
            return [{"TargetID": "VEND-001", "UDF_01": "TAX-999"}]

    event_reg.register_class("fetch_invoices", InvoiceEventProvider)
    candidate_reg.register_class("find_invoice_rows", InvoiceCandidateProvider)
    header_reg.register_class("fetch_vendor_header", VendorHeaderProvider)
    treatment_reg.register_class("purge_invoices", PurgeInvoicesProvider)

    pipeline = AzraelPipeline(
        store=store,
        rules=finance_rules,
        event_reg=event_reg,
        candidate_reg=candidate_reg,
        header_reg=header_reg,
        treatment_reg=treatment_reg,
    )

    result = pipeline.run(realm_id=2)

    assert result.eligible_targets == ["VEND-001"]
    assert result.recorded_target_ids == ["VEND-001"]
    assert store.recorded_summaries == [(2, "VEND-001", 10)]


def test_fake_store_clear_stage_is_realm_scoped():
    """``clear_stage(realm_id)`` only drops that realm's staging rows, and
    staged lookups stay realm-scoped even when realms share a stage_run_id."""
    store = FakeAzraelStore(
        event_contexts=[
            (
                "fetch_sales",
                EventContext(
                    EventTypeID=1,
                    EventTypeName="last_order_date",
                    CollectionID=10,
                    CollectionName="sales_order",
                    RepositoryID=100,
                    RepositoryName="CRMAU",
                    JurisdictionID=1,
                    JurisdictionName="AU",
                    RealmID=1,
                    RealmName="SALES",
                ),
            ),
            (
                "fetch_finance",
                EventContext(
                    EventTypeID=2,
                    EventTypeName="last_invoice_date",
                    CollectionID=20,
                    CollectionName="invoices",
                    RepositoryID=200,
                    RepositoryName="ERP",
                    JurisdictionID=1,
                    JurisdictionName="GLOBAL",
                    RealmID=2,
                    RealmName="FINANCE",
                ),
            ),
        ],
    )

    store.save_events(
        [
            {
                "TargetID": "T-CRM",
                "Name": "Acme Holdings",
                "EventTypeID": 1,
                "SourceOfCollection": "crm.sales_order",
                "SourceCollectionKey": "KEY-1",
                "SourceCollectionDate": "2010-01-01",
                "QueryDate": "2026-01-01",
            },
            {
                "TargetID": "T-FIN",
                "Name": "Acme Corp",
                "EventTypeID": 2,
                "SourceOfCollection": "erp.invoices",
                "SourceCollectionKey": "KEY-2",
                "SourceCollectionDate": "2010-01-01",
                "QueryDate": "2026-01-01",
            },
        ]
    )
    store.stage_candidates(
        [{"TargetID": "T-CRM", "CollectionID": 10}], realm_id=1, stage_run_id="run-1"
    )
    store.stage_candidates(
        [{"TargetID": "T-FIN", "CollectionID": 20}], realm_id=2, stage_run_id="run-1"
    )

    assert store.get_staged_target_ids(1, "run-1") == ["T-CRM"]
    assert store.get_staged_target_ids(2, "run-1") == ["T-FIN"]
    assert [c["TargetID"] for c in store.get_candidates_for_treatment(1, "run-1")] == [
        "T-CRM"
    ]
    assert [c["TargetID"] for c in store.get_candidates_for_treatment(2, "run-1")] == [
        "T-FIN"
    ]

    store.clear_stage(1)

    assert [event.TargetID for event in store.get_target_events()] == ["T-FIN"]
    assert store.get_staged_target_ids(1, "run-1") == []
    assert store.get_staged_target_ids(2, "run-1") == ["T-FIN"]
    assert store.get_candidates_for_treatment(1, "run-1") == []

    store.clear_stage()

    assert store.get_target_events() == []
    assert store.staged_candidates == []
