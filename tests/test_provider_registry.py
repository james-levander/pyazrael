"""Tests for ProviderRegistry protocol enforcement and load_entry_points.

Covers M8: register_class rejects classes that don't satisfy the domain
protocol, and load_entry_points gracefully skips protocol-violating entry
points rather than crashing at runtime.
"""

from __future__ import annotations

import logging
from types import ModuleType
from unittest.mock import MagicMock, patch

import pytest
from azrael.core.providers import (
    EVENT_GROUP,
    TREATMENT_GROUP,
    ProviderRegistry,
    discover_all_providers,
)

# ---------------------------------------------------------------------------
# Helpers: valid and invalid provider classes for each domain
# ---------------------------------------------------------------------------


class ValidEventProvider:
    def fetch(self, script_name: str, context=None):
        return []


class ValidCandidateProvider:
    def fetch(self, script_name: str, eligible_targets: list, context=None):
        return []


class ValidHeaderProvider:
    def fetch(self, script_name: str, treated_targets: list):
        return []


class ValidTreatmentProvider:
    def execute(self, script_name: str, candidates: list):
        return []


class CompletelyWrongProvider:
    """Has neither fetch nor execute."""
    def do_something(self):
        pass


class HasExecuteOnly:
    """Has execute but not fetch — valid for treatment, invalid for others."""
    def execute(self, script_name: str, candidates: list):
        return []


class HasFetchOnly:
    """Has fetch but not execute — valid for event/candidate/header, invalid for treatment."""
    def fetch(self, script_name: str, *args, **kwargs):
        return []


# ---------------------------------------------------------------------------
# Protocol enforcement in register_class
# ---------------------------------------------------------------------------


class TestRegisterClassProtocolEnforcement:
    """register_class rejects classes that don't satisfy the domain protocol."""

    def test_valid_event_provider_accepted(self):
        reg = ProviderRegistry("event")
        reg.register_class("test_script", ValidEventProvider)
        # Should not raise; verify it's registered.
        assert reg.get("test_script") is not None

    def test_valid_candidate_provider_accepted(self):
        reg = ProviderRegistry("candidate")
        reg.register_class("test_script", ValidCandidateProvider)
        assert reg.get("test_script") is not None

    def test_valid_header_provider_accepted(self):
        reg = ProviderRegistry("header")
        reg.register_class("test_script", ValidHeaderProvider)
        assert reg.get("test_script") is not None

    def test_valid_treatment_provider_accepted(self):
        reg = ProviderRegistry("treatment")
        reg.register_class("test_script", ValidTreatmentProvider)
        assert reg.get("test_script") is not None

    def test_event_registry_rejects_class_without_fetch(self):
        reg = ProviderRegistry("event")
        with pytest.raises(TypeError, match="does not satisfy.*event.*provider protocol"):
            reg.register_class("bad_script", CompletelyWrongProvider)

    def test_candidate_registry_rejects_class_without_fetch(self):
        reg = ProviderRegistry("candidate")
        with pytest.raises(TypeError, match="does not satisfy.*candidate.*provider protocol"):
            reg.register_class("bad_script", CompletelyWrongProvider)

    def test_header_registry_rejects_class_without_fetch(self):
        reg = ProviderRegistry("header")
        with pytest.raises(TypeError, match="does not satisfy.*header.*provider protocol"):
            reg.register_class("bad_script", CompletelyWrongProvider)

    def test_treatment_registry_rejects_class_without_execute(self):
        reg = ProviderRegistry("treatment")
        with pytest.raises(TypeError, match="does not satisfy.*treatment.*provider protocol"):
            reg.register_class("bad_script", CompletelyWrongProvider)

    def test_treatment_registry_rejects_fetch_only_class(self):
        """A class with fetch but not execute is rejected by the treatment registry."""
        reg = ProviderRegistry("treatment")
        with pytest.raises(TypeError, match="does not satisfy.*treatment.*provider protocol"):
            reg.register_class("bad_script", HasFetchOnly)

    def test_event_registry_rejects_execute_only_class(self):
        """A class with execute but not fetch is rejected by the event registry."""
        reg = ProviderRegistry("event")
        with pytest.raises(TypeError, match="does not satisfy.*event.*provider protocol"):
            reg.register_class("bad_script", HasExecuteOnly)

    def test_error_message_lists_missing_methods(self):
        """The TypeError message names the specific missing methods."""
        reg = ProviderRegistry("treatment")
        with pytest.raises(TypeError, match="execute"):
            reg.register_class("bad_script", HasFetchOnly)

    def test_unknown_domain_name_skips_protocol_check(self):
        """A registry with an unrecognised domain name does not enforce any protocol."""
        reg = ProviderRegistry("custom_domain")
        # Should not raise, even though CompletelyWrongProvider has no fetch/execute.
        reg.register_class("test_script", CompletelyWrongProvider)
        assert reg.get("test_script") is not None

    def test_duplicate_still_raises_value_error(self):
        """Duplicate registration raises ValueError before protocol check matters."""
        reg = ProviderRegistry("event")
        reg.register_class("test_script", ValidEventProvider)
        with pytest.raises(ValueError, match="Duplicate"):
            reg.register_class("test_script", ValidEventProvider)

    def test_decorator_form_enforces_protocol(self):
        """The @register decorator also enforces protocol compliance."""
        reg = ProviderRegistry("event")
        with pytest.raises(TypeError, match="does not satisfy"):

            @reg.register("bad_script")
            class BadProvider:
                def do_wrong_thing(self):
                    pass

    def test_decorator_form_accepts_valid_provider(self):
        """The @register decorator accepts a protocol-compliant class."""
        reg = ProviderRegistry("event")

        @reg.register("good_script")
        class GoodProvider:
            def fetch(self, script_name: str, context=None):
                return []

        assert reg.get("good_script") is not None


# ---------------------------------------------------------------------------
# load_entry_points with protocol violations
# ---------------------------------------------------------------------------


class TestLoadEntryPointsProtocolViolation:
    """load_entry_points gracefully skips protocol-violating entry points."""

    def _make_entry_point(self, name: str, loaded_obj):
        """Create a mock entry point that resolves to *loaded_obj*."""
        ep = MagicMock()
        ep.name = name
        ep.load.return_value = loaded_obj
        return ep

    def test_load_entry_points_catches_type_error_from_protocol_check(self, caplog):
        """load_entry_points catches TypeError from register_class and logs a warning."""
        reg = ProviderRegistry("event")

        bad_ep = self._make_entry_point("bad_provider", CompletelyWrongProvider)

        with caplog.at_level(logging.WARNING, logger="azrael.core.providers"), patch(
            "importlib.metadata.entry_points", return_value=[bad_ep]
        ):
            reg.load_entry_points("azrael.providers.event")

        assert "Skipping event provider entry point bad_provider" in caplog.text
        assert "CompletelyWrongProvider" in caplog.text
        # The bad provider should NOT be registered.
        with pytest.raises(ValueError, match="No event provider"):
            reg.get("bad_provider")

    def test_load_entry_points_accepts_valid_provider(self, caplog):
        """A protocol-compliant class is registered successfully."""
        reg = ProviderRegistry("event")

        good_ep = self._make_entry_point("good_provider", ValidEventProvider)

        with (
            caplog.at_level(logging.DEBUG, logger="azrael.core.providers"),
            patch("importlib.metadata.entry_points", return_value=[good_ep]),
        ):
            reg.load_entry_points("azrael.providers.event")

        assert reg.get("good_provider") is not None

    def test_load_entry_points_skips_duplicate_with_warning(self, caplog):
        """A duplicate entry point is logged and skipped, not crashed."""
        reg = ProviderRegistry("event")
        reg.register_class("dup_provider", ValidEventProvider)

        dup_ep = self._make_entry_point("dup_provider", ValidEventProvider)

        with (
            caplog.at_level(logging.WARNING, logger="azrael.core.providers"),
            patch("importlib.metadata.entry_points", return_value=[dup_ep]),
        ):
            reg.load_entry_points("azrael.providers.event")

        assert "Skipping duplicate event provider entry point: dup_provider" in caplog.text

    def test_load_entry_points_skips_non_class_with_warning(self, caplog):
        """An entry point resolving to a non-class is logged and skipped."""
        reg = ProviderRegistry("event")

        not_a_class = self._make_entry_point("not_class", "just a string")

        with (
            caplog.at_level(logging.WARNING, logger="azrael.core.providers"),
            patch("importlib.metadata.entry_points", return_value=[not_a_class]),
        ):
            reg.load_entry_points("azrael.providers.event")

        assert "expected a provider class" in caplog.text

    def test_load_entry_points_handles_module_with_provider_attr(self, caplog):
        """An entry point resolving to a module with a Provider attribute works."""
        reg = ProviderRegistry("event")

        mod = ModuleType("fake_module")
        mod.Provider = ValidEventProvider  # type: ignore[attr-defined]

        mod_ep = self._make_entry_point("module_provider", mod)

        with (
            caplog.at_level(logging.DEBUG, logger="azrael.core.providers"),
            patch("importlib.metadata.entry_points", return_value=[mod_ep]),
        ):
            reg.load_entry_points("azrael.providers.event")

        assert reg.get("module_provider") is not None

    def test_load_entry_points_handles_module_without_provider_attr(self, caplog):
        """An entry point resolving to a module without Provider is skipped."""
        reg = ProviderRegistry("event")

        mod = ModuleType("empty_module")

        mod_ep = self._make_entry_point("empty_module", mod)

        with (
            caplog.at_level(logging.WARNING, logger="azrael.core.providers"),
            patch("importlib.metadata.entry_points", return_value=[mod_ep]),
        ):
            reg.load_entry_points("azrael.providers.event")

        assert "expected a provider class" in caplog.text

    def test_load_entry_points_handles_import_failure(self, caplog):
        """An entry point that fails to import is logged and skipped."""
        reg = ProviderRegistry("event")

        bad_ep = MagicMock()
        bad_ep.name = "broken_import"
        bad_ep.load.side_effect = ImportError("No module named 'broken'")

        with (
            caplog.at_level(logging.ERROR, logger="azrael.core.providers"),
            patch("importlib.metadata.entry_points", return_value=[bad_ep]),
        ):
            reg.load_entry_points("azrael.providers.event")

        assert "Failed to import" in caplog.text

    def test_load_entry_points_mixed_valid_and_invalid(self, caplog):
        """Valid and invalid entry points in the same group: valid ones register, invalid are skipped."""
        reg = ProviderRegistry("event")

        good_ep = self._make_entry_point("good", ValidEventProvider)
        bad_ep = self._make_entry_point("bad", CompletelyWrongProvider)

        with (
            caplog.at_level(logging.WARNING, logger="azrael.core.providers"),
            patch("importlib.metadata.entry_points", return_value=[good_ep, bad_ep]),
        ):
            reg.load_entry_points("azrael.providers.event")

        # Good provider should be registered.
        assert reg.get("good") is not None
        # Bad provider should not be registered.
        with pytest.raises(ValueError, match="No event provider"):
            reg.get("bad")

    def test_treatment_registry_load_entry_points_rejects_fetch_only(self, caplog):
        """Treatment registry rejects a class that has fetch but not execute."""
        reg = ProviderRegistry("treatment")

        ep = self._make_entry_point("wrong_method", HasFetchOnly)

        with (
            caplog.at_level(logging.WARNING, logger="azrael.core.providers"),
            patch("importlib.metadata.entry_points", return_value=[ep]),
        ):
            reg.load_entry_points("azrael.providers.treatment")

        assert "Skipping treatment provider entry point wrong_method" in caplog.text
        with pytest.raises(ValueError, match="No treatment provider"):
            reg.get("wrong_method")


# ---------------------------------------------------------------------------
# clear()
# ---------------------------------------------------------------------------


class TestProviderRegistryClear:
    """``clear()`` empties the registry so discovery and reloads can converge.

    ``discover_all_providers()`` clears all four registries before re-reading
    entry points, which is what makes repeated discovery idempotent instead of
    raising "Duplicate ... provider registered for".
    """

    def test_clear_removes_every_registered_provider(self):
        reg = ProviderRegistry("event")
        reg.register_class("script_a", ValidEventProvider)
        reg.register_class("script_b", ValidEventProvider)

        reg.clear()

        with pytest.raises(ValueError, match="No event provider"):
            reg.get("script_a")
        with pytest.raises(ValueError, match="No event provider"):
            reg.get("script_b")

    def test_clear_allows_reregistering_the_same_script_name(self):
        """A cleared registry no longer trips the duplicate-name guard."""
        reg = ProviderRegistry("event")
        reg.register_class("script_a", ValidEventProvider)
        with pytest.raises(ValueError, match="Duplicate"):
            reg.register_class("script_a", ValidEventProvider)

        reg.clear()
        reg.register_class("script_a", ValidEventProvider)

        assert reg.get("script_a") is not None

    def test_clear_reregistration_still_enforces_the_protocol(self):
        """Re-registering after clear() is not a free pass past the protocol check."""
        reg = ProviderRegistry("treatment")
        reg.register_class("script_a", ValidTreatmentProvider)

        reg.clear()

        with pytest.raises(TypeError, match="does not satisfy.*treatment.*protocol"):
            reg.register_class("script_a", HasFetchOnly)

    def test_clear_on_empty_registry_is_a_noop(self):
        """Clearing a registry that was never populated must not raise."""
        reg = ProviderRegistry("event")

        reg.clear()

        with pytest.raises(ValueError, match="No event provider"):
            reg.get("never_registered")

    def test_clear_is_idempotent(self):
        reg = ProviderRegistry("treatment")
        reg.register_class("script_a", ValidTreatmentProvider)

        reg.clear()
        reg.clear()

        with pytest.raises(ValueError, match="No treatment provider"):
            reg.get("script_a")

    def test_clear_preserves_domain_name(self):
        """clear() resets registrations only — the domain identity survives."""
        reg = ProviderRegistry("header")
        reg.register_class("script_a", ValidHeaderProvider)

        reg.clear()

        assert reg.domain_name == "header"
        with pytest.raises(ValueError, match="No header provider"):
            reg.get("script_a")

    def test_clear_is_scoped_to_one_registry_instance(self):
        """Registries are independent: clearing one leaves the others untouched."""
        event_reg = ProviderRegistry("event")
        treatment_reg = ProviderRegistry("treatment")
        event_reg.register_class("shared_script", ValidEventProvider)
        treatment_reg.register_class("shared_script", ValidTreatmentProvider)

        event_reg.clear()

        with pytest.raises(ValueError, match="No event provider"):
            event_reg.get("shared_script")
        assert treatment_reg.get("shared_script") is not None

    def test_discover_all_providers_clears_before_reloading(self, monkeypatch):
        """Repeated discovery converges instead of raising on a duplicate name.

        ``PROVIDER_GROUPS`` is patched with throwaway registries so the real
        :func:`discover_all_providers` is exercised without mutating the
        module-level registries the rest of the suite relies on.
        """
        stale_reg = ProviderRegistry("event")
        stale_reg.register_class("stale_provider", ValidEventProvider)
        monkeypatch.setattr(
            "azrael.core.providers.PROVIDER_GROUPS",
            {EVENT_GROUP: stale_reg, TREATMENT_GROUP: ProviderRegistry("treatment")},
        )

        good_ep = MagicMock()
        good_ep.name = "stale_provider"
        good_ep.load.return_value = ValidEventProvider

        # First pass: no entry points at all, so the pre-existing registration
        # must have been cleared rather than left behind.
        with patch("importlib.metadata.entry_points", return_value=[]):
            discover_all_providers()

        with pytest.raises(ValueError, match="No event provider"):
            stale_reg.get("stale_provider")

        # Second pass: the same entry point registers cleanly, with no
        # "Duplicate event provider" ValueError.
        with patch("importlib.metadata.entry_points", return_value=[good_ep]):
            discover_all_providers()

        assert stale_reg.get("stale_provider") is not None


class TestRegistryLenAndDiscoverySummary:
    """``__len__`` counts registrations; discovery ends with an INFO summary."""

    def test_len_counts_registered_providers(self):
        reg = ProviderRegistry("event")
        assert len(reg) == 0

        reg.register_class("script_a", ValidEventProvider)
        reg.register_class("script_b", ValidEventProvider)

        assert len(reg) == 2

    def test_empty_registry_is_falsy(self):
        """``__len__`` makes an empty registry falsy; callers must not read
        truthiness as "not provided" (see the dryrun default-registry tests)."""
        assert not ProviderRegistry("event")

        reg = ProviderRegistry("event")
        reg.register_class("script_a", ValidEventProvider)
        assert reg

    def test_discover_all_providers_logs_summary(self, monkeypatch, caplog):
        """Discovery ends with an INFO summary of what each registry holds."""
        event_reg = ProviderRegistry("event")
        event_reg.register_class("evt", ValidEventProvider)
        monkeypatch.setattr(
            "azrael.core.providers.PROVIDER_GROUPS",
            {EVENT_GROUP: event_reg, TREATMENT_GROUP: ProviderRegistry("treatment")},
        )

        good_ep = MagicMock()
        good_ep.name = "evt"
        good_ep.load.return_value = ValidEventProvider

        with (
            caplog.at_level(logging.INFO, logger="azrael.core.providers"),
            patch("importlib.metadata.entry_points", return_value=[good_ep]),
        ):
            discover_all_providers()

        assert "Provider discovery complete" in caplog.text
        assert "1 event" in caplog.text
        assert "0 treatment" in caplog.text
