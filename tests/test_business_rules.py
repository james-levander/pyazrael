import logging

import pytest
from azrael.core.models import AkaRelationship, TargetEvent
from azrael.core.rules import (
    Rule,
    determine_eligibility,
    evaluate_rules,
    is_more_than_years_ago,
)
from fixtures.synthetic_rules import SAMPLE_EVENT_NAME, SAMPLE_RULES


def apply_rules(
    events: list[TargetEvent],
    akas: list[AkaRelationship] | None = None,
    excluded_target_ids: set[str] | None = None,
) -> list:
    """Run the synthetic sample rule table through the domain-agnostic engine.

    ``azrael.core.rules`` no longer ships a built-in rule table, so every caller
    supplies the rule set explicitly.
    """
    return determine_eligibility(
        events,
        akas or [],
        SAMPLE_RULES,
        excluded_target_ids=excluded_target_ids,
    )


def make_event(
    target_id: str = "ACC-123456",
    jurisdiction_id: int = 1,
    jurisdiction_name: str = "AU",
    event_type_id: int = 3,
    event_type_name: str = SAMPLE_EVENT_NAME,
    source_date: str = "2010-01-01",
    query_date: str = "2026-01-01",
    name: str | None = "Globex Corporation",
) -> TargetEvent:
    """Helper factory to build TargetEvent instances with sensible defaults."""
    return TargetEvent(
        TargetID=target_id,
        Name=name,
        JurisdictionID=jurisdiction_id,
        JurisdictionName=jurisdiction_name,
        EventTypeID=event_type_id,
        EventTypeName=event_type_name,
        SourceOfCollection="test.source",
        SourceCollectionKey="key-1",
        SourceCollectionDate=source_date,
        QueryDate=query_date,
    )


def test_is_more_than_years_ago():
    assert is_more_than_years_ago(make_event(source_date="2015-12-31", query_date="2026-01-01"), 10) is True
    assert is_more_than_years_ago(make_event(source_date="2016-01-01", query_date="2026-01-01"), 10) is False
    assert is_more_than_years_ago(make_event(source_date="2016-02-29", query_date="2026-02-28"), 10) is False
    assert is_more_than_years_ago(make_event(source_date="2016-02-28", query_date="2026-02-28"), 10) is False
    assert is_more_than_years_ago(make_event(source_date="2016-02-27", query_date="2026-02-28"), 10) is True


@pytest.mark.parametrize("bad_date", ["", "   ", None, "01/01/2026", "not-a-date"])
def test_invalid_dates_do_not_crash_eligibility(bad_date, caplog):
    """Malformed or empty dates fail closed with an audit reason, without aborting."""
    bad_event = make_event(target_id="ACC-111111", source_date=bad_date)
    good_event = make_event(target_id="ACC-222222", source_date="2010-01-01")

    with caplog.at_level(logging.WARNING):
        results = {r.TargetID: r for r in apply_rules([bad_event, good_event], [])}

    assert results["ACC-111111"].eligible is False
    assert results["ACC-111111"].reason == (
        "Invalid date(s) in source record: "
        f"SourceCollectionDate={bad_date!r}, QueryDate='2026-01-01'"
    )
    assert [m.rule for m in results["ACC-111111"].matched_rules] == ["date_validation"]
    assert results["ACC-222222"].eligible is True
    assert "Skipping rule evaluation" in caplog.text


def test_valid_recent_date_evaluates_instead_of_skipping(caplog):
    """A well-formed but recent date must evaluate rules, not hit the invalid-date skip."""
    recent_event = make_event(target_id="ACC-333333", source_date="2025-06-01")

    with caplog.at_level(logging.WARNING):
        results = apply_rules([recent_event], [])

    assert results[0].eligible is False
    assert results[0].outcome == "NOT_ELIGIBLE"
    assert results[0].reason == "Sample activity found within 10 years"
    assert "Skipping rule evaluation" not in caplog.text


def test_boundary_exactly_10_years_is_not_eligible():
    """Exactly 10 calendar years ago must trigger the within-10-years NOT_ELIGIBLE rule."""
    event = make_event(
        jurisdiction_name="AU",
        source_date="2016-01-01",
        query_date="2026-01-01",
    )

    results = apply_rules([event], [])
    assert results[0].eligible is False
    assert results[0].outcome == "NOT_ELIGIBLE"


def test_bool_target_id_is_skipped_by_the_rule_engine(caplog):
    """A bool TargetID normalises to "", so the engine skips it with a warning."""
    event = make_event(
        target_id=True,  # type: ignore[arg-type]
        source_date="2010-01-01",
    )

    with caplog.at_level(logging.WARNING):
        results = apply_rules([event], [])

    # No eligibility result at all: a blank TargetID is dropped before matching,
    # so it can never surface as an eligible customer for purging.
    assert results == []
    assert "Skipping rule evaluation for blank TargetID" in caplog.text


def test_padded_target_ids_normalize_consistently_across_exclusions_and_akas():
    """Whitespace-padded TargetIDs merge into canonical IDs and respect exclusions/AKAs."""
    events = [
        make_event(target_id=" ACC-123456 ", source_date="2010-01-01"),
        make_event(target_id="ACC-555555", source_date="2010-01-01"),
    ]
    akas = [AkaRelationship(TargetID1=" ACC-123456", TargetID2="ACC-555555 ")]

    results = {
        r.TargetID: r
        for r in apply_rules(events, akas, excluded_target_ids={"ACC-123456"})
    }

    assert set(results) == {"ACC-123456", "ACC-555555"}
    assert results["ACC-123456"].eligible is False
    assert "excluded" in results["ACC-123456"].reason
    assert results["ACC-555555"].eligible is False
    assert results["ACC-555555"].related_blocking_ids == ["ACC-123456"]
    assert "related id (ACC-123456) is excluded (e.g. Legal Hold)" in results["ACC-555555"].reason


def test_not_eligible_overrides_eligible_for_same_target():
    old_au_order = make_event(
        target_id="ACC-987654",
        jurisdiction_name="AU",
        source_date="2012-01-01",
        query_date="2026-01-01",
    )
    recent_nz_order = make_event(
        target_id="ACC-987654",
        jurisdiction_name="NZ",
        source_date="2025-01-01",
        query_date="2026-01-01",
    )

    results = apply_rules([old_au_order, recent_nz_order], [])

    assert len(results) == 1
    assert results[0].eligible is False
    assert results[0].outcome == "NOT_ELIGIBLE"
    assert len(results[0].matched_rules) == 2


def test_aka_blocks_eligible_target_when_linked_target_is_ineligible():
    eligible_event = make_event(
        target_id="ACC-111111",
        jurisdiction_name="AU",
        source_date="2010-01-01",
        query_date="2026-01-01",
    )
    ineligible_event = make_event(
        target_id="ACC-222222",
        jurisdiction_name="AU",
        source_date="2025-01-01",
        query_date="2026-01-01",
    )
    aka = [AkaRelationship(TargetID1="ACC-111111", TargetID2="ACC-222222")]

    results = {r.TargetID: r for r in apply_rules([eligible_event, ineligible_event], aka)}

    assert results["ACC-111111"].eligible is False
    assert results["ACC-111111"].related_blocking_ids == ["ACC-222222"]
    assert "related id (ACC-222222) is not eligible" in results["ACC-111111"].reason
    assert results["ACC-222222"].eligible is False
    assert results["ACC-222222"].related_blocking_ids is None


def test_aka_blocks_when_linked_target_has_no_activity():
    eligible_event = make_event(
        target_id="ACC-111111",
        jurisdiction_name="AU",
        source_date="2010-01-01",
        query_date="2026-01-01",
    )
    aka = [AkaRelationship(TargetID1="ACC-111111", TargetID2="ACC-999999")]

    results = {r.TargetID: r for r in apply_rules([eligible_event], aka)}

    assert results["ACC-111111"].eligible is False
    assert "related id (ACC-999999) has no activity/eligibility result" in results["ACC-111111"].reason
    assert results["ACC-111111"].related_blocking_ids == ["ACC-999999"]


def test_aka_multiple_blockers_listed_in_reason():
    events = [
        make_event(target_id="ACC-100001", source_date="2010-01-01", query_date="2026-01-01"),
        make_event(target_id="ACC-100002", source_date="2025-01-01", query_date="2026-01-01"),
    ]
    akas = [
        AkaRelationship(TargetID1="ACC-100001", TargetID2="ACC-100002"),
        AkaRelationship(TargetID1="ACC-100001", TargetID2="ACC-100003"),
    ]

    results = {r.TargetID: r for r in apply_rules(events, akas)}

    assert results["ACC-100001"].eligible is False
    assert results["ACC-100001"].related_blocking_ids == ["ACC-100002", "ACC-100003"]
    assert "related id (ACC-100002) is not eligible" in results["ACC-100001"].reason
    assert "related id (ACC-100003) has no activity/eligibility result" in results["ACC-100001"].reason


def test_aka_transitive_chain_blocks_all_connected_targets():
    events = [
        make_event(target_id="ACC-100001", source_date="2010-01-01", query_date="2026-01-01"),
        make_event(target_id="ACC-100002", source_date="2010-01-01", query_date="2026-01-01"),
        make_event(target_id="ACC-100003", source_date="2025-01-01", query_date="2026-01-01"),
    ]
    akas = [
        AkaRelationship(TargetID1="ACC-100001", TargetID2="ACC-100002"),
        AkaRelationship(TargetID1="ACC-100002", TargetID2="ACC-100003"),
    ]

    results = {r.TargetID: r for r in apply_rules(events, akas)}

    assert results["ACC-100001"].eligible is False
    assert results["ACC-100001"].related_blocking_ids == ["ACC-100003"]
    assert results["ACC-100002"].eligible is False
    assert results["ACC-100002"].related_blocking_ids == ["ACC-100003"]


def test_excluded_target_is_ineligible_and_blocks_aka():
    events = [
        make_event(target_id="ACC-777666", source_date="2010-01-01", query_date="2026-01-01"),
        make_event(target_id="ACC-555555", source_date="2010-01-01", query_date="2026-01-01"),
    ]
    akas = [AkaRelationship(TargetID1="ACC-777666", TargetID2="ACC-555555")]

    results = {
        r.TargetID: r
        for r in apply_rules(events, akas, excluded_target_ids={"ACC-777666"})
    }

    assert results["ACC-777666"].eligible is False
    assert "excluded" in results["ACC-777666"].reason
    assert results["ACC-555555"].eligible is False
    assert results["ACC-555555"].related_blocking_ids == ["ACC-777666"]
    assert (
        "related id (ACC-777666) is excluded (e.g. Legal Hold)"
        in results["ACC-555555"].reason
    )


def test_aka_blocking_reason_distinguishes_excluded_and_missing_activity():
    events = [
        make_event(target_id="ACC-100001", source_date="2010-01-01"),
        make_event(target_id="ACC-100002", source_date="2010-01-01"),
    ]
    akas = [
        AkaRelationship(TargetID1="ACC-100001", TargetID2="ACC-100002"),
        AkaRelationship(TargetID1="ACC-100001", TargetID2="ACC-100003"),
    ]
    results = {
        r.TargetID: r
        for r in apply_rules(events, akas, excluded_target_ids={"ACC-100002"})
    }

    reason = results["ACC-100001"].reason
    assert "ACC-100002" in reason
    assert "excluded" in reason
    assert "ACC-100003" in reason
    assert "no activity/eligibility result" in reason
    assert "ACC-100002) is not eligible" not in reason


# ---------------------------------------------------------------------------
# Rule outcome validation at construction time
# ---------------------------------------------------------------------------


def test_rule_rejects_invalid_outcome_at_construction():
    """A Rule with an outcome outside {ELIGIBLE, NOT_ELIGIBLE} raises ValueError."""
    with pytest.raises(ValueError, match="invalid outcome 'MAYBE'"):
        Rule(
            name="bad_rule",
            outcome="MAYBE",
            reason="Should not be constructed",
            matches=lambda r: True,
        )


def test_rule_rejects_empty_outcome_at_construction():
    """An empty-string outcome is rejected."""
    with pytest.raises(ValueError, match="invalid outcome ''"):
        Rule(
            name="empty_outcome",
            outcome="",
            reason="Should not be constructed",
            matches=lambda r: True,
        )


def test_rule_accepts_valid_outcomes():
    """Both ELIGIBLE and NOT_ELIGIBLE are accepted without error."""
    r1 = Rule(name="ok_eligible", outcome="ELIGIBLE", reason="ok", matches=lambda r: True)
    r2 = Rule(name="ok_not_eligible", outcome="NOT_ELIGIBLE", reason="ok", matches=lambda r: True)
    assert r1.outcome == "ELIGIBLE"
    assert r2.outcome == "NOT_ELIGIBLE"


# ---------------------------------------------------------------------------
# Per-rule exception isolation and fail-closed behaviour in evaluate_rules
# ---------------------------------------------------------------------------


def test_crashing_rule_does_not_abort_other_rules(caplog):
    """A third-party rule that raises fails closed; healthy rules still match."""

    def crashing_rule(record):
        raise RuntimeError("Simulated third-party rule bug")

    rules = [
        Rule(
            name="crasher",
            outcome="ELIGIBLE",
            reason="This rule crashes",
            matches=crashing_rule,
        ),
        Rule(
            name="healthy",
            outcome="ELIGIBLE",
            reason="This rule works",
            matches=lambda r: r.JurisdictionName == "AU",
        ),
    ]

    event = make_event(jurisdiction_name="AU", source_date="2010-01-01")

    with caplog.at_level(logging.ERROR):
        matches = evaluate_rules([event], rules)

    assert "ACC-123456" in matches
    matched_rules = [m.rule for m in matches["ACC-123456"]]
    # The crasher fails closed with a synthetic NOT_ELIGIBLE match...
    assert "crasher" in matched_rules
    crasher_match = next(m for m in matches["ACC-123456"] if m.rule == "crasher")
    assert crasher_match.outcome == "NOT_ELIGIBLE"
    assert crasher_match.reason == "Rule evaluation error: crasher"
    # ...and the healthy rule is still evaluated.
    assert "healthy" in matched_rules
    assert "Rule 'crasher' raised an exception" in caplog.text


def test_crashing_rule_does_not_abort_other_records(caplog):
    """A rule that crashes on one record still evaluates on subsequent records."""

    def sometimes_crash(record):
        if record.TargetID == "ACC-111111":
            raise ValueError("Bad data for this record")
        return True

    rules = [
        Rule(
            name="flaky",
            outcome="ELIGIBLE",
            reason="Flaky rule",
            matches=sometimes_crash,
        ),
    ]

    events = [
        make_event(target_id="ACC-111111", source_date="2010-01-01"),
        make_event(target_id="ACC-222222", source_date="2010-01-01"),
    ]

    with caplog.at_level(logging.ERROR):
        matches = evaluate_rules(events, rules)

    assert "ACC-111111" in matches
    # The crash produces a synthetic fail-closed match, not an empty list.
    assert len(matches["ACC-111111"]) == 1
    assert matches["ACC-111111"][0].rule == "flaky"
    assert matches["ACC-111111"][0].outcome == "NOT_ELIGIBLE"
    assert matches["ACC-111111"][0].reason == "Rule evaluation error: flaky"
    assert "ACC-222222" in matches
    assert len(matches["ACC-222222"]) == 1
    assert matches["ACC-222222"][0].rule == "flaky"
    assert matches["ACC-222222"][0].outcome == "ELIGIBLE"
    assert "Rule 'flaky' raised an exception" in caplog.text


def test_all_rules_crash_still_produces_results(caplog):
    """When every rule crashes for a record, each crash fails closed."""

    rules = [
        Rule(
            name="crash1",
            outcome="ELIGIBLE",
            reason="crash",
            matches=lambda r: 1 / 0,
        ),
        Rule(
            name="crash2",
            outcome="NOT_ELIGIBLE",
            reason="crash",
            matches=lambda r: (_ for _ in ()).throw(RuntimeError("boom")),
        ),
    ]

    events = [make_event(target_id="ACC-123456", source_date="2010-01-01")]

    with caplog.at_level(logging.ERROR):
        matches = evaluate_rules(events, rules)

    assert "ACC-123456" in matches
    assert {m.rule for m in matches["ACC-123456"]} == {"crash1", "crash2"}
    assert all(m.outcome == "NOT_ELIGIBLE" for m in matches["ACC-123456"])
    assert "Rule 'crash1' raised an exception" in caplog.text
    assert "Rule 'crash2' raised an exception" in caplog.text


def test_crashing_rule_blocks_target_even_when_another_rule_matches():
    """A rule crash fails the target closed at resolve level, fail-safe."""

    def crashing_rule(record):
        raise RuntimeError("boom")

    rules = [
        Rule(
            name="crasher",
            outcome="NOT_ELIGIBLE",
            reason="Protective rule that crashes",
            matches=crashing_rule,
        ),
        Rule(
            name="healthy",
            outcome="ELIGIBLE",
            reason="Permissive rule that matches",
            matches=lambda r: True,
        ),
    ]

    results = {r.TargetID: r for r in determine_eligibility([make_event()], [], rules)}

    assert results["ACC-123456"].eligible is False
    assert results["ACC-123456"].reason == "Rule evaluation error: crasher"
