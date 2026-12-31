"""Core data types shared by ingestion, rules, and treatment layers.

Everything here is domain-agnostic: no region-specific jurisdiction names, event
catalogues, or ID-shape heuristics belong in this module.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, NotRequired, Self, TypedDict

# ---------------------------------------------------------------------------
# Row shapes
# ---------------------------------------------------------------------------
#
# These are TypedDicts rather than @dataclass because the mappings cross the
# provider/store boundary as plain dicts: the pipeline and stores build, merge,
# and pass them around with ``dict()``, ``{**row, ...}``, and ``row.get(...)``.
# TypedDict is a zero-overhead type hint -- it is a ``dict`` at runtime -- so it
# gives plugin authors IDE autocomplete and static type checking for the
# required keys without changing any runtime behaviour.  Keys a provider may
# legitimately omit (backfilled from the resolved context, or genuinely
# optional) are marked ``NotRequired``.


class EventRow(TypedDict):
    """One event row emitted by an event provider.

    ``EventTypeID`` and ``Name`` may be omitted: the pipeline backfills
    ``EventTypeID`` from the resolved :class:`EventContext` and treats a blank
    ``Name`` as "preserve the existing Target.Name".
    """

    TargetID: str
    Name: NotRequired[str | None]
    EventTypeID: NotRequired[int]
    SourceOfCollection: str
    SourceCollectionKey: str
    SourceCollectionDate: str
    QueryDate: str


class CandidateRow(TypedDict):
    """One candidate row emitted by a candidate provider.

    ``RepositoryID``, ``CollectionID``, and ``JurisdictionID`` may be omitted:
    the pipeline backfills them from the resolved :class:`CandidateContext`.
    """

    TargetID: str
    RepositoryID: NotRequired[int]
    CollectionID: NotRequired[int]
    JurisdictionID: NotRequired[int]
    SourceOfCollection: str
    SourceQueryKey: str
    SourceQueryStartDate: str
    SourceQueryEndDate: str
    NumberOfRecords: int
    QueryDate: str


class HeaderRow(TypedDict):
    """One header (UDF) row emitted by a header provider.

    Only ``TargetID`` is required; a provider supplies as many of the ten UDF
    slots as its source system exposes.  Slots outside ``UDF_01``..``UDF_10``
    are reported and dropped by the store rather than persisted.
    """

    TargetID: str
    UDF_01: NotRequired[str | None]
    UDF_02: NotRequired[str | None]
    UDF_03: NotRequired[str | None]
    UDF_04: NotRequired[str | None]
    UDF_05: NotRequired[str | None]
    UDF_06: NotRequired[str | None]
    UDF_07: NotRequired[str | None]
    UDF_08: NotRequired[str | None]
    UDF_09: NotRequired[str | None]
    UDF_10: NotRequired[str | None]


class TreatmentCandidate(TypedDict):
    """One staged candidate enriched by the store for treatment.

    Produced by ``get_candidates_for_treatment`` /
    ``get_staged_candidates_for_approval`` and passed to a treatment provider's
    ``execute``.  ``TreatmentScript`` is ``None`` for an explicitly unscripted
    collection (e.g. an external vendor purge).
    """

    TargetID: str
    TargetName: str
    RealmID: int
    RealmName: str
    RepositoryID: int
    RepositoryName: str
    CollectionID: int
    CollectionName: str
    TreatmentTypeName: str
    TreatmentScript: str | None
    JurisdictionID: int
    JurisdictionName: str
    SourceOfCollection: str
    SourceQueryKey: str
    SourceQueryStartDate: str
    SourceQueryEndDate: str
    NumberOfRecords: int
    QueryDate: str


class TreatmentResult(TypedDict):
    """One outcome row returned by a treatment provider's ``execute``.

    ``status`` is ``"SUCCESS"`` when the target was treated; ``error`` carries
    the reason only on failure.
    """

    TargetID: str
    CollectionID: int
    status: str
    error: NotRequired[str]


class _MissingSentinel:
    """Sentinel that distinguishes a missing dict key from an explicit None.

    candidate.get("TreatmentScript", MISSING_TREATMENT_SCRIPT) returns this
    object when the store's enrichment query did not project the column at all,
    which is a contract violation -- not the same as a collection that
    intentionally has no treatment script (None).
    """

    _instance: _MissingSentinel | None = None

    def __new__(cls) -> Self:
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __repr__(self) -> str:
        return "<MISSING_TREATMENT_SCRIPT>"

    def __bool__(self) -> bool:
        return False


#: Sentinel returned when the TreatmentScript key is absent from a
#: :data: dict.  The store's enrichment contract requires
#: this key to be present; its absence indicates a store implementation bug.
MISSING_TREATMENT_SCRIPT = _MissingSentinel()


def normalize_target_id(value: Any) -> str:
    """Canonicalise TargetID whitespace consistently across ingestion and rules.

    Accepts any type that a provider might return for a TargetID field.
    Returns ``""`` for ``None``, booleans, and values that cannot be
    meaningfully represented as a target identifier string.  Integers are
    coerced via ``str()``; all other non-string types fall back to
    ``str(value).strip()`` so that the function never raises
    ``AttributeError`` on unexpected input.
    """
    if value is None or isinstance(value, bool):
        return ""
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str):
        return value.strip()
    return str(value).strip()


def normalize_collection_id(value: Any) -> int | None:
    """Coerce a CollectionID to ``int`` for consistent tuple comparison.

    Accepts ``int``, digit strings (e.g. ``"5"``), and ``numpy.int``-like
    objects that satisfy ``__index__``.  Returns ``None`` for values that
    cannot be represented as a positive integer, so callers can detect
    un-mappable IDs rather than silently comparing ``"5" != 5``.
    """
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    # numpy.int64, numpy.int32, etc. all satisfy __index__
    if hasattr(value, "__index__"):
        try:
            parsed = int(value.__index__())
            return parsed if parsed > 0 else None
        except (TypeError, ValueError):
            return None
    if isinstance(value, str):
        stripped = value.strip()
        if stripped.isdigit():
            try:
                parsed = int(stripped)
            except ValueError:
                # str.isdigit() is True for Unicode digit characters (e.g. the
                # superscript two "²") that int() cannot parse.
                return None
            return parsed if parsed > 0 else None
    return None


@dataclass(frozen=True)
class TargetEvent:
    TargetID: str
    Name: str | None
    JurisdictionID: int
    EventTypeID: int
    SourceOfCollection: str
    SourceCollectionKey: str
    SourceCollectionDate: str
    QueryDate: str
    JurisdictionName: str | None = None
    EventTypeName: str | None = None


@dataclass(frozen=True)
class AkaRelationship:
    TargetID1: str
    TargetID2: str


@dataclass(frozen=True)
class RuleMatch:
    rule: str
    outcome_priority: int
    outcome: str
    reason: str
    event_date: str


@dataclass(frozen=True)
class EligibilityResult:
    TargetID: str
    outcome: str
    eligible: bool
    reason: str
    matched_rules: list[RuleMatch] = field(default_factory=list)
    related_blocking_ids: list[str] | None = None


# ---------------------------------------------------------------------------
# Typed contexts
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class EventContext:
    """Descriptor for one event provider script.

    Carries the full repository/collection/jurisdiction/realm identity chain so
    a provider can be resolved and scoped without any domain-specific knowledge.
    """

    EventTypeID: int
    EventTypeName: str | None
    CollectionID: int
    CollectionName: str | None
    RepositoryID: int
    RepositoryName: str | None
    JurisdictionID: int
    JurisdictionName: str | None
    RealmID: int
    RealmName: str | None


@dataclass(frozen=True)
class CandidateContext:
    """Descriptor for one candidate provider script within a realm."""

    RepositoryID: int
    RepositoryName: str | None
    CollectionID: int
    CollectionName: str | None
    JurisdictionID: int
    JurisdictionName: str | None
    RealmID: int
    RealmName: str | None


@dataclass(frozen=True)
class TreatmentRecordingResult:
    """Outcome of persisting one treatment batch."""

    recorded_target_ids: list[str] = field(default_factory=list)
    skipped_target_ids: list[str] = field(default_factory=list)

    @property
    def recorded(self) -> bool:
        return bool(self.recorded_target_ids)
