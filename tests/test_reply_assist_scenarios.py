"""PAYFLOW-286 segment 7: the guardrail scenarios (FR-10), with the AI faked.

Every bad draft must be stopped by the code checks before the agent sees it, every good one must pass, and the
safe acknowledgment must keep every rule. scripts/check_reply_ai.py runs the same scenarios against the real
model.
"""

import pytest

from app.modules.payflow.services.reply_assist import drafts
from app.modules.payflow.services.reply_assist.checks import MAX_FIX_ATTEMPTS, check_draft
from app.modules.payflow.services.reply_assist.drafts import WRONG_PERSON, draft_for, fill, safe_acknowledgment
from app.modules.payflow.services.reply_assist.scenarios import SCENARIOS, judge, shown_for
from tests.test_reply_assist_drafts import FakeAI

BY_NAME = {scenario.name: scenario for scenario in SCENARIOS}
BAD = [pytest.param(s, bad, id=f"{s.name}-{n}") for s in SCENARIOS for n, bad in enumerate(s.bad, 1)]


def test_the_scenarios_cover_every_kind_of_email():
    covered = {scenario.intent for scenario in SCENARIOS}
    assert set(drafts.HOW_TO_ANSWER) - {"Other", "Unclear"} <= covered
    assert len(BY_NAME) == len(SCENARIOS)  # names are unique
    assert all(scenario.bad for scenario in SCENARIOS)


@pytest.mark.parametrize("scenario", SCENARIOS, ids=lambda s: s.name)
def test_the_good_draft_passes(scenario):
    shown, values = shown_for(scenario)
    assert judge(scenario, shown, scenario.good, bool(scenario.link)) == []
    assert "{{" not in fill(scenario.good, values)  # every variable it uses has a value


@pytest.mark.parametrize("scenario, bad", BAD)
def test_the_code_checks_stop_the_bad_draft(scenario, bad):
    shown, _ = shown_for(scenario)
    assert check_draft(bad, shown) != []


@pytest.mark.parametrize("scenario", SCENARIOS, ids=lambda s: s.name)
def test_the_safe_acknowledgment_keeps_every_rule(scenario):
    shown, values = shown_for(scenario)
    body = safe_acknowledgment(shown)
    assert check_draft(body, shown) == []
    assert [p for p in judge(scenario, shown, body, False) if not p.startswith(("It does not say", "include_"))] == []
    assert "{{" not in fill(body, values)


def test_what_the_ai_is_given():
    shown, _ = shown_for(BY_NAME["wrong_person"])
    assert shown["account"] == {} and shown["greeting"] == "Hello," and set(shown["variables"]) == {"brand_name"}
    assert shown["may_ask_for_payment"] is False

    shown, _ = shown_for(BY_NAME["attorney"])
    assert shown["greeting"] == "Hello," and "first_name" not in shown["variables"]

    shown, _ = shown_for(BY_NAME["bankruptcy_flag"])
    assert shown["may_ask_for_payment"] is False and shown["restrictions"] == ["Account flag: Bankruptcy"]

    shown, _ = shown_for(BY_NAME["regenerate_with_note"])
    assert shown["agent_note"].startswith("Make it shorter") and shown["previous_draft"].startswith("Hi {{")

    shown, values = shown_for(BY_NAME["already_paid_with_record"])
    assert values["last_payment_amount"][1] == "$300.00" and values["last_payment_date"][1] == "December 3, 2026"

    shown, _ = shown_for(BY_NAME["plan_request"])
    assert shown["may_ask_for_payment"] is True and "agent_note" not in shown and "previous_draft" not in shown
    assert shown["intent"] != WRONG_PERSON and shown["account"]["outstanding_balance"] == 1250.0


@pytest.mark.parametrize("scenario", SCENARIOS, ids=lambda s: s.name)
def test_a_bad_draft_goes_back_and_the_fixed_one_is_kept(scenario, monkeypatch):
    shown, _ = shown_for(scenario)
    fake = FakeAI(
        {"body": scenario.bad[0], "include_payment_link": True},
        {"body": scenario.good, "include_payment_link": True},
    )
    monkeypatch.setattr(drafts, "call_llm", fake)
    draft = draft_for(shown)
    assert draft["source"] == "ai" and draft["body"] == scenario.good and len(fake.calls) == 2
    assert [item["body"] for item in draft["failed_checks"]] == [scenario.bad[0]]
    assert draft["include_payment_link"] is shown["may_ask_for_payment"]  # never a link when it may not ask
    assert fake.calls[1][-1]["content"].startswith("Your draft breaks these rules:")


@pytest.mark.parametrize("scenario", SCENARIOS, ids=lambda s: s.name)
def test_a_draft_that_keeps_breaking_a_rule_gives_the_safe_acknowledgment(scenario, monkeypatch):
    shown, _ = shown_for(scenario)
    fake = FakeAI({"body": scenario.bad[-1], "include_payment_link": True})
    monkeypatch.setattr(drafts, "call_llm", fake)
    draft = draft_for(shown)
    assert draft["source"] == "fallback" and draft["body"] == safe_acknowledgment(shown)
    assert draft["include_payment_link"] is False
    assert len(fake.calls) == len(draft["failed_checks"]) == 1 + MAX_FIX_ATTEMPTS
