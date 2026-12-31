"""Persistence seam for the pipeline.

`AzraelStore` is the only contract the pipeline holds against a database. It is
deliberately structural: implementations may be a real DB session, an in-memory
fake in tests, or a remote service client, as long as every method below exists
with the same shape. No driver, connection, or SQL knowledge belongs here.

Conventions:
* ``realm_id`` scopes every candidate/header/read operation so one run can be
  restricted to a single realm without changing the pipeline.
* Staged writes (``save_events``, ``stage_candidates``) are batched; callers
  decide transaction boundaries, the store never does.  The exceptions are
  :meth:`save_header_rows` and :meth:`record_treatment_batch`, which manage
  their own transactions to guarantee header-capture and ledger consistency.
* Target identifiers are returned exactly as canonicalised by
  :func:`azrael.core.models.normalize_target_id` -- callers must not re-normalise.
"""

from __future__ import annotations

from typing import Protocol, runtime_checkable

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
)


@runtime_checkable
class AzraelStore(Protocol):
    """Every database operation required by the ingestion -> rules -> treatment flow."""

    # ------------------------------------------------------------------
    # Staging lifecycle
    # ------------------------------------------------------------------

    def clear_stage(self, realm_id: int | None = None) -> None:
        """Truncate the staging tables, optionally scoped to a single realm.

        Called once at the start of a run so nothing staged by a previous run --
        or a previous realm -- can be read back.

        When *realm_id* is given, only staging rows belonging to that realm are
        removed, leaving other realms' staged data intact.  When *realm_id* is
        ``None``, all staging rows are truncated (legacy global behaviour).
        """
        ...

    # ------------------------------------------------------------------
    # Events
    # ------------------------------------------------------------------

    def get_event_contexts(self) -> list[tuple[str, EventContext]]:
        """Return ``(script_name, context)`` for every configured event provider.

        The script name is the registry key used when instantiating the provider;
        the context carries the repository/collection/jurisdiction/realm chain.
        """
        ...

    def save_events(self, events: list[EventRow]) -> None:
        """Persist raw event rows produced by event providers."""
        ...

    def get_target_events(self) -> list[TargetEvent]:
        """Return all persisted events, joined to their lookup names.

        Ordering is left to the implementation; the rules layer sorts by
        ``SourceCollectionDate`` itself.
        """
        ...

    # ------------------------------------------------------------------
    # Reference data
    # ------------------------------------------------------------------

    def get_target_aka(self) -> list[AkaRelationship]:
        """Return every known alias relationship, in both directions of storage."""
        ...

    def get_excluded_target_ids(self) -> set[str]:
        """Return canonical TargetIDs barred from treatment by upstream policy."""
        ...

    # ------------------------------------------------------------------
    # Candidates
    # ------------------------------------------------------------------

    def get_candidate_contexts(
        self, realm_id: int
    ) -> list[tuple[str, CandidateContext]]:
        """Return ``(script_name, context)`` for candidate providers in one realm."""
        ...

    def stage_candidates(
        self, rows: list[CandidateRow], realm_id: int, stage_run_id: str
    ) -> None:
        """Persist fetched candidate rows against the given realm.

        Every row is stamped with *stage_run_id* so that a subsequent
        :meth:`treat` call can verify it is operating on the current
        evaluation rather than stale data from a previous run.

        Targets named by the rows are created when they are not already known,
        mirroring :meth:`save_events`, so a candidate script that surfaces a
        brand-new target does not fail the whole staging batch.
        """
        ...

    def get_staged_target_ids(
        self, realm_id: int, stage_run_id: str
    ) -> list[str]:
        """Return distinct TargetIDs staged for the realm under *stage_run_id*.

        An empty list is a valid result, not an error: it means no staged rows
        carry the given *stage_run_id* (nothing was eligible this run, or the
        ID belongs to an earlier evaluation).  This method never raises --
        callers that must distinguish "no candidates this run" from a stale
        *stage_run_id* check for emptiness themselves.  Stale-run safety is
        owned by :meth:`~azrael.core.pipeline.AzraelPipeline.treat`, which
        requires a non-empty *stage_run_id* and treats an empty result as
        "nothing to treat", so a previous evaluation's candidates can never be
        purged.
        """
        ...

    # ------------------------------------------------------------------
    # Treatment
    # ------------------------------------------------------------------

    def get_realm_header_script(self, realm_id: int) -> str | None:
        """Return the header script name for the realm, or ``None`` if unconfigured."""
        ...

    def get_candidates_for_treatment(
        self, realm_id: int, stage_run_id: str
    ) -> list[TreatmentCandidate]:
        """Return staged candidates enriched with joined reference data.

        Only candidates stamped with *stage_run_id* are returned, ensuring
        treatment operates on the current evaluation.

        Providers receive this list and return header rows for the subset they
        are able to treat; the store does not filter eligibility.

        **Enrichment contract:** every returned dict **must** include a
        ``TreatmentScript`` key.  The value may be ``None`` (meaning the
        collection has no treatment script configured), but the key itself must
        be present so the pipeline can distinguish "no script configured" from
        "the store forgot to project the column".  A missing key is treated as
        a contract violation and the candidate is rejected.
        """
        ...

    def save_header_rows(
        self,
        realm_id: int,
        stage_run_id: str,
        header_rows: list[HeaderRow],
    ) -> None:
        """Persist header UDF rows as a durable audit capture before treatment runs.

        The pipeline calls this once the header rows are fetched and before any
        treatment script executes, so the capture survives even if
        :meth:`record_treatment_batch` later fails after the source data has
        been purged.  Rows are keyed by
        ``(realm_id, stage_run_id, TargetID)``; re-saving a key replaces the
        previous capture.  :meth:`clear_stage` truncates captures for the next
        staging cycle.

        Implementations manage their own transaction: a persistence failure
        must propagate so the caller can abort treatment before any data is
        purged.
        """
        ...

    def record_treatment_batch(
        self,
        realm_id: int,
        header_udfs: list[HeaderRow],
        treated_keys: list[tuple[str, int]],
        stage_run_id: str,
    ) -> TreatmentRecordingResult:
        """Persist one treatment batch within a single transaction.

        ``header_udfs`` are written to the realm header table; ``treated_keys``
        are ``(TargetID, CollectionID)`` pairs written to the treatment ledger so
        later runs can skip them.  Both writes share one transaction so they
        succeed or fail together.  The result reports which targets were recorded
        and which were skipped (already present).

        *stage_run_id* scopes every staging-table read to the current evaluation,
        mirroring :meth:`get_candidates_for_treatment`.  Recording must resolve
        only the staged rows produced by this run, so rows left behind by an
        earlier evaluation can never supply the provenance columns written into
        the treatment ledger.
        """
        ...


__all__ = ["AzraelStore"]