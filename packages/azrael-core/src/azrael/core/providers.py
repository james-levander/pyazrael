"""Provider contracts, registry, and entry-point discovery.

The four protocols below are the only interface the pipeline has against
source-system adapters. The row-formatting helpers live here so every adapter
emits the same dictionary shape without adapters importing one another.

Nothing in this module is domain-aware: no jurisdiction names, event
catalogues, or ID-shape heuristics belong here.
"""

from __future__ import annotations

import importlib.metadata
import logging
from collections.abc import Callable
from types import ModuleType
from typing import ClassVar, Protocol, runtime_checkable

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

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Row shapes
# ---------------------------------------------------------------------------

EVENT_HEADER = [
    "ScriptName",
    "TargetID",
    "Name",
    "EventTypeID",
    "SourceOfCollection",
    "SourceCollectionKey",
    "SourceCollectionDate",
    "QueryDate",
]

CANDIDATE_HEADER = [
    "ScriptName",
    "TargetID",
    "RepositoryID",
    "CollectionID",
    "JurisdictionID",
    "SourceOfCollection",
    "SourceQueryKey",
    "SourceQueryStartDate",
    "SourceQueryEndDate",
    "NumberOfRecords",
    "QueryDate",
]

HEADER_HEADER = [
    "ScriptName",
    "TargetID",
    "UDF_01",
    "UDF_02",
    "UDF_03",
    "UDF_04",
    "UDF_05",
    "UDF_06",
    "UDF_07",
    "UDF_08",
    "UDF_09",
    "UDF_10",
]

# ---------------------------------------------------------------------------
# Provider protocols
# ---------------------------------------------------------------------------


@runtime_checkable
class EventProvider(Protocol):
    def fetch(
        self, script_name: str, context: EventContext | None = None
    ) -> list[EventRow]: ...


@runtime_checkable
class CandidateProvider(Protocol):
    def fetch(
        self,
        script_name: str,
        eligible_targets: list[str],
        context: CandidateContext | None = None,
    ) -> list[CandidateRow]: ...


@runtime_checkable
class HeaderProvider(Protocol):
    def fetch(
        self, script_name: str, treated_targets: list[str]
    ) -> list[HeaderRow]: ...


@runtime_checkable
class TreatmentProvider(Protocol):
    def execute(
        self, script_name: str, candidates: list[TreatmentCandidate]
    ) -> list[TreatmentResult]: ...


# ---------------------------------------------------------------------------
# Row formatting helpers
# ---------------------------------------------------------------------------


def format_event_rows(raw_rows: list[tuple], script_name: str) -> list[EventRow]:
    """Shared helper to convert raw event tuples into dictionaries."""
    formatted: list[EventRow] = []
    for row in raw_rows:
        if not isinstance(row, (tuple, list)):
            logger.warning(
                "format_event_rows: expected tuple/list row, got %s; skipping.",
                type(row).__name__,
            )
            continue
        if len(row) < 1:
            logger.warning(
                "format_event_rows: row has %d element(s), need at least 1 "
                "(ScriptName); skipping: %r",
                len(row),
                row,
            )
            continue
        if row[0] != script_name:
            continue
        formatted.append(
            {col: val for col, val in zip(EVENT_HEADER, row) if col != "ScriptName"}
        )
    return formatted


def format_candidate_rows(
    raw_rows: list[tuple], script_name: str
) -> list[CandidateRow]:
    """Shared helper to convert raw candidate tuples into dictionaries."""
    formatted: list[CandidateRow] = []
    for row in raw_rows:
        if not isinstance(row, (tuple, list)):
            logger.warning(
                "format_candidate_rows: expected tuple/list row, got %s; skipping.",
                type(row).__name__,
            )
            continue
        if len(row) < 1:
            logger.warning(
                "format_candidate_rows: row has %d element(s), need at least 1 "
                "(ScriptName); skipping: %r",
                len(row),
                row,
            )
            continue
        if row[0] != script_name:
            continue
        formatted.append(
            {col: val for col, val in zip(CANDIDATE_HEADER, row) if col != "ScriptName"}
        )
    return formatted


def format_header_rows(
    raw_rows: list[tuple], script_name: str, treated_targets: list[str]
) -> list[HeaderRow]:
    """Shared helper to convert raw tuples into the expected dictionary format.

    Rows whose TargetID is absent from ``treated_targets`` are dropped, and the
    surviving ``TargetID`` is normalised so it matches ingestion output.

    Each tuple must have at least 2 elements (ScriptName, TargetID).  Rows that
    are too short are skipped with a warning rather than raising ``IndexError``.
    """
    target_set = {
        normalize_target_id(target_id)
        for target_id in treated_targets
        if normalize_target_id(target_id)
    }
    formatted: list[HeaderRow] = []
    for row in raw_rows:
        if not isinstance(row, (tuple, list)):
            logger.warning(
                "format_header_rows: expected tuple/list row, got %s; skipping.",
                type(row).__name__,
            )
            continue
        if len(row) < 2:
            logger.warning(
                "format_header_rows: row has %d element(s), need at least 2 "
                "(ScriptName, TargetID); skipping: %r",
                len(row),
                row,
            )
            continue
        if row[0] != script_name:
            continue
        target_id = normalize_target_id(row[1])
        if target_id in target_set:
            record = {
                col: val for col, val in zip(HEADER_HEADER, row) if col != "ScriptName"
            }
            record["TargetID"] = target_id
            formatted.append(record)
    return formatted


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------


class ProviderRegistry[T]:
    """Name-to-class mapping for one provider domain.

    Populated either explicitly (``register`` / ``register_class``) or from
    installed package metadata (``load_entry_points``).
    """

    # Maps domain_name -> the protocol class whose required methods must be
    # present on any registered provider.  ``None`` means no protocol check
    # (used by test registries that pass an arbitrary domain name).
    _PROTOCOL_MAP: ClassVar[dict[str, type]] = {
        "event": EventProvider,
        "candidate": CandidateProvider,
        "header": HeaderProvider,
        "treatment": TreatmentProvider,
    }

    def __init__(self, domain_name: str):
        self.domain_name = domain_name
        self._items: dict[str, type[T]] = {}

    def register(self, script_name: str) -> Callable[[type[T]], type[T]]:
        """Class decorator form, for providers declared inside the process."""

        def decorator(cls: type[T]) -> type[T]:
            self.register_class(script_name, cls)
            return cls

        return decorator

    def _check_protocol(self, cls: type[T]) -> None:
        """Raise ``TypeError`` when *cls* lacks the methods required by the domain protocol.

        Uses ``issubclass`` against the ``@runtime_checkable`` protocol, which
        verifies method *existence* (not signatures).  This catches broken
        distributions at registration time rather than deep inside a run.
        """
        protocol = self._PROTOCOL_MAP.get(self.domain_name)
        if protocol is None:
            return
        if not issubclass(cls, protocol):
            missing = sorted(
                attr for attr in protocol.__protocol_attrs__
                if not hasattr(cls, attr)
            )
            raise TypeError(
                f"{cls.__name__} does not satisfy the {self.domain_name!r} "
                f"provider protocol ({protocol.__name__}).  "
                f"Missing required method(s): {', '.join(missing)}."
            )

    def register_class(self, script_name: str, cls: type[T]) -> None:
        """Explicitly register a class with a script name."""
        if script_name in self._items:
            raise ValueError(
                f"Duplicate {self.domain_name} provider registered for: {script_name}"
            )
        self._check_protocol(cls)
        self._items[script_name] = cls

    def clear(self) -> None:
        """Clear all registered providers (useful for reloading or tests)."""
        self._items.clear()

    def __contains__(self, script_name: str) -> bool:
        """True when a provider is registered under ``script_name``.

        Membership checks registration without instantiating the provider,
        which keeps preflight validation side-effect free.
        """
        return script_name in self._items

    def __len__(self) -> int:
        """Number of providers registered under this domain."""
        return len(self._items)

    def get(self, script_name: str, **kwargs) -> T:
        """Instantiate the provider registered under ``script_name``."""
        provider_cls = self._items.get(script_name)
        if provider_cls is None:
            raise ValueError(
                f"No {self.domain_name} provider registered for script: {script_name}"
            )

        return provider_cls(**kwargs)

    def load_entry_points(self, group: str) -> None:
        """Register every installed provider advertised under ``group``.

        An entry point may resolve to a provider class directly, or to a module
        exposing ``Provider`` -- the latter keeps the existing script convention
        working unchanged.

        Registration is additive and this method never clears the registry. A
        broken or duplicate entry point is logged and skipped rather than
        aborting discovery, since one bad distribution should not take the run
        down.
        """
        for entry_point in importlib.metadata.entry_points(group=group):
            try:
                loaded = entry_point.load()
            except Exception:
                logger.exception(
                    "Failed to import %s entry point: %s",
                    group,
                    entry_point.name,
                )
                continue

            provider_cls = (
                getattr(loaded, "Provider", None)
                if isinstance(loaded, ModuleType)
                else loaded
            )
            if not isinstance(provider_cls, type):
                logger.warning(
                    "Entry point %s (%s) resolved to %r, expected a provider class.",
                    entry_point.name,
                    group,
                    loaded,
                )
                continue

            try:
                self.register_class(entry_point.name, provider_cls)
            except ValueError:
                logger.warning(
                    "Skipping duplicate %s provider entry point: %s",
                    self.domain_name,
                    entry_point.name,
                )
            except TypeError:
                logger.warning(
                    "Skipping %s provider entry point %s: %s",
                    self.domain_name,
                    entry_point.name,
                    provider_cls.__name__,
                )
            else:
                logger.debug(
                    "Registered %s provider from entry point %s",
                    self.domain_name,
                    entry_point.name,
                )


# ---------------------------------------------------------------------------
# Default registries and discovery
# ---------------------------------------------------------------------------

event_registry = ProviderRegistry[EventProvider]("event")
candidate_registry = ProviderRegistry[CandidateProvider]("candidate")
header_registry = ProviderRegistry[HeaderProvider]("header")
treatment_registry = ProviderRegistry[TreatmentProvider]("treatment")

EVENT_GROUP = "azrael.providers.event"
CANDIDATE_GROUP = "azrael.providers.candidate"
HEADER_GROUP = "azrael.providers.header"
TREATMENT_GROUP = "azrael.providers.treatment"

#: Entry-point group -> the registry it feeds.
PROVIDER_GROUPS: dict[str, ProviderRegistry] = {
    EVENT_GROUP: event_registry,
    CANDIDATE_GROUP: candidate_registry,
    HEADER_GROUP: header_registry,
    TREATMENT_GROUP: treatment_registry,
}


def discover_all_providers() -> None:
    """Populate every default registry from installed entry points.

    All four registries are cleared first, so repeated calls converge on the
    same state instead of raising on duplicate script names.
    """
    for registry in PROVIDER_GROUPS.values():
        registry.clear()

    for group, registry in PROVIDER_GROUPS.items():
        registry.load_entry_points(group)

    logger.info(
        "Provider discovery complete: %s.",
        ", ".join(
            f"{len(registry)} {registry.domain_name}"
            for registry in PROVIDER_GROUPS.values()
        ),
    )


__all__ = [
    "CANDIDATE_GROUP",
    "CANDIDATE_HEADER",
    "EVENT_GROUP",
    "EVENT_HEADER",
    "HEADER_GROUP",
    "HEADER_HEADER",
    "PROVIDER_GROUPS",
    "TREATMENT_GROUP",
    "CandidateProvider",
    "EventProvider",
    "HeaderProvider",
    "ProviderRegistry",
    "TreatmentProvider",
    "candidate_registry",
    "discover_all_providers",
    "event_registry",
    "format_candidate_rows",
    "format_event_rows",
    "format_header_rows",
    "header_registry",
    "treatment_registry",
]