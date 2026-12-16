"""An answer that breaks a compliance limit waits for a reviewer instead of being refused."""

from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from app.infrastructure.database.models import (
    PayflowComplianceHolidayModel,
    PayflowComplianceRuleModel,
    PayflowConversationAttachmentModel as Attachment,
    PayflowConversationAuditModel as Audit,
    PayflowConversationDraftModel as Draft,
    PayflowConversationMessageModel as Message,
    PayflowNotificationModel as Notification,
)
from app.infrastructure.email import collection_provider
from app.modules.payflow.services.replies.eligibility import check_reply_eligibility
from app.modules.payflow.services.replies.state import ConversationState
from tests.replies_support import grant_all, make_user, receive, reply_world, restrict, sent_emails  # noqa: F401
from tests.test_replies_compose import flag, legal_hours, prepare, rule
from tests.test_replies_sending import call, code, conv, last, reply, w as sending_world  # noqa: F401


@pytest.fixture()
def w(sending_world):  # noqa: F811
    world = sending_world
    grant_all(world.db, "supervisor")
    world.boss = make_user(world.db, "boss@example.com", "supervisor", [world.x], "Boss One")
    return world


def waiting(w, **values):
    """A conversation with an answer that waits for review."""
    row = conv(w)
    legal_hours(w)
    response = reply(w, row, **values)
    assert response.status_code == 200, response.text
    return row


def decide(w, row, user=None, message=None, **body):
    body = {"decision": "approve", "expected_version": row.version, **body}
    path = f"/{row.id}/messages/{(message or last(w)).id}/review"
    response = call(w, user or w.boss, "post", path, json=body)
    w.db.expire_all()
    return response


def withdraw(w, row, user=None):
    response = call(w, user or w.agent, "post", f"/{row.id}/messages/{last(w).id}/withdraw")
    w.db.expire_all()
    return response


def kinds(w, user):
    rows = w.db.query(Notification).filter_by(user_id=user.id, notification_type="customer_reply")
    return {r.details["reply_kind"]: r for r in rows}


# --- Which rules ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("setup", "needs_review"),
    [
        ("outside_legal_hours", True), ("legal_contact_limit", True),
        ("compliance_block", False), ("review_required", False),  # cease communication, lawyer
        ("no_consent", False), ("provincial_hold", False), ("email_off", False),
    ],
)  # fmt: skip
def test_only_limits_go_to_review(w, setup, needs_review):
    prepare(w, setup)
    result = check_reply_eligibility(w.db, w.acc_north, message_text="Hello")
    assert (result.ok, result.needs_review) == (False, needs_review)


def test_holiday_goes_to_review(w):
    rule(w, field="Restricted Date", rule_type="JUR-03", category="Holidays & Restricted Dates")
    for day in (-1, 0, 1):  # whatever the local date is
        w.db.add(PayflowComplianceHolidayModel(
            name="Holiday", country="Canada", recurring=False,
            holiday_date=(datetime.now(timezone.utc) + timedelta(days=day)).date()))  # fmt: skip
    w.db.commit()
    result = check_reply_eligibility(w.db, w.acc_north, message_text="Hello")
    assert (result.ok, result.needs_review) == (False, True)


def test_rule_that_asks_for_approval_goes_to_review(w):
    rule(w, field="Third-Party Contact", action="Require Approval", rule_type="JUR-13")
    flag(w, "Third-Party Contact")
    assert check_reply_eligibility(w.db, w.acc_north, message_text="Hello").needs_review


def test_a_limit_does_not_hide_a_strict_rule(w):
    legal_hours(w)
    prepare(w, "compliance_block")
    result = check_reply_eligibility(w.db, w.acc_north, message_text="Hello")
    assert (result.ok, result.needs_review) == (False, False)
    row = conv(w)
    assert code(reply(w, row)) == (400, "reply_blocked")
    assert last(w) is None


def test_strict_rule_combined_with_hours_is_strict(w):
    legal_hours(w)
    row = w.db.query(PayflowComplianceRuleModel).one()
    row.conditions = [*row.conditions, {"field": "Cease Communication", "operator": "Equals", "value": "Yes"}]
    w.db.commit()
    flag(w, "Cease Communication")
    assert not check_reply_eligibility(w.db, w.acc_north, message_text="Hello").needs_review


def test_unknown_location_with_a_lawyer_stays_stopped(w):
    legal_hours(w)
    w.acc_north.country_code = w.acc_north.province_state = None
    w.db.commit()
    assert check_reply_eligibility(w.db, w.acc_north, message_text="Hello").needs_review
    flag(w, "Legal Representation")
    assert not check_reply_eligibility(w.db, w.acc_north, message_text="Hello").needs_review


# --- Submitting -------------------------------------------------------------------------


def test_violation_is_shown_before_writing(w):
    row = conv(w)
    legal_hours(w)
    shown = call(w, w.agent, "get", f"/{row.id}/senders").json()["restriction"]
    assert shown["needs_review"] is True and shown["reason"] and shown["next_at"]
    (violation,) = shown["violations"]
    assert violation["name"] == "Rule Outside Permitted Hours" and violation["code"] and violation["reason"]


def test_reply_waits_for_review_and_nothing_is_sent(w):
    row = waiting(w, body="My text")
    assert w.sent == []
    message = last(w)
    assert (message.send_status, message.dispatched_at) == ("in_review", None)
    assert (row.status, row.version) == ("Awaiting Agent Reply", 1)
    detail = call(w, w.boss, "get", f"/{row.id}").json()
    pending = detail["pending_review"]
    assert (pending["message_id"], pending["agent_name"], pending["text"]) == (message.id, "Agent One", "My text")
    assert pending["violations"][0]["name"] == "Rule Outside Permitted Hours"
    assert (pending["can_decide"], pending["can_withdraw"]) == (True, False)
    assert (detail["allowed_actions"]["reply"], detail["allowed_actions"]["close"]) == (False, False)
    mine = call(w, w.agent, "get", f"/{row.id}").json()["pending_review"]
    assert (mine["can_decide"], mine["can_withdraw"]) == (False, True)
    item = next(
        i for i in call(w, w.boss, "get", f"/{row.id}/messages").json()["items"] if i["kind"] == "agent"
    )
    assert item["send_status"] == "in_review" and item["violations"] == pending["violations"]
    audit = w.db.query(Audit).filter_by(action="agent_reply_submitted").one()
    assert audit.actor_name == "Agent One" and "My text" not in str(audit.details)
    assert "review_needed" in kinds(w, w.boss) and "review_needed" not in kinds(w, w.agent)


def test_list_and_counter_show_what_waits(w):
    row = waiting(w)
    other = conv(w, w.acc_south)
    listed = call(w, w.boss, "get", "?in_review=true").json()
    assert [(i["id"], i["in_review"]) for i in listed["items"]] == [(row.id, True)]
    rest = call(w, w.boss, "get", "?in_review=false").json()
    assert [(i["id"], i["in_review"]) for i in rest["items"]] == [(other.id, False)]
    assert call(w, w.boss, "get", "/summary").json()["in_review"] == 1


def test_one_answer_at_a_time_while_waiting(w):
    row = waiting(w)
    blocked = reply(w, row, w.agent2)
    assert code(blocked) == (409, "reply_in_review")
    assert code(call(w, w.agent, "post", f"/{row.id}/close")) == (409, "reply_in_review")
    draft = call(w, w.agent, "post", f"/{row.id}/draft", json={"subject": "s", "body": "Changed"})
    assert code(draft) == (409, "reply_in_review")
    theirs = call(w, w.agent2, "post", f"/{row.id}/draft", json={"subject": "s", "body": "Mine"})
    assert theirs.status_code == 200


def test_same_key_is_not_submitted_twice(w):
    row = conv(w)
    legal_hours(w)
    for _ in range(2):
        assert reply(w, row, idempotency_key="same").json()["message"]["send_status"] == "in_review"
    assert w.db.query(Message).filter_by(kind="agent").count() == 1


def test_acknowledgment_does_not_wait_for_the_review(w):
    row = waiting(w)
    assert ConversationState(w.db).outgoing(row) is None


# --- Deciding ---------------------------------------------------------------------------


def test_approve_sends_it(w):
    row = conv(w, message_id="<cust-1@mail.example>")
    legal_hours(w)
    file = call(w, w.agent, "post", f"/{row.id}/attachments", files={"file": ("a.txt", b"hello")})
    reply(w, row, attachment_ids=[file.json()["id"]])
    answer = decide(w, row)
    assert answer.status_code == 200, answer.text
    (email,) = w.sent
    assert email["plain_body"] == "We checked it." and "<strong>checked</strong>" in email["html_body"]
    assert email["headers"]["In-Reply-To"] == "<cust-1@mail.example>"
    assert [(a.filename, a.content) for a in email["attachments"]] == [("a.txt", b"hello")]
    assert email["reply_to"].endswith("@reply.payflow.example")
    message = last(w)
    assert (message.send_status, message.agent_name, message.reviewed_by_name) == ("sent", "Agent One", "Boss One")
    assert message.dispatched_at and message.reviewed_at
    assert (row.status, row.version) == ("Agent Replied", 2)
    assert answer.json()["conversation"]["pending_review"] is None
    assert answer.json()["message"]["reviewed_by"] == "Boss One"
    assert w.db.query(Draft).count() == 0 and w.db.query(Attachment).one().message_id == message.id
    assert w.db.query(Audit).filter_by(action="agent_reply_approved").one().actor_name == "Boss One"
    assert kinds(w, w.boss)["review_needed"].resolved_at
    assert code(decide(w, row)) == (409, "already_reviewed")
    assert len(w.sent) == 1


def test_reject_returns_the_text_to_the_agent(w):
    row = conv(w)
    legal_hours(w)
    file = call(w, w.agent, "post", f"/{row.id}/attachments", files={"file": ("a.txt", b"hello")})
    reply(w, row, body="My text", attachment_ids=[file.json()["id"]])
    assert code(decide(w, row, decision="reject", note=" ")) == (400, "note_required")
    answer = decide(w, row, decision="reject", note="Wait until Monday")
    assert answer.status_code == 200, answer.text
    assert w.sent == []
    message = last(w)
    assert (message.send_status, message.failure_reason) == ("rejected", "Wait until Monday")
    draft = call(w, w.agent, "get", f"/{row.id}/draft").json()
    assert draft["body"] == "My text" and [f["file_name"] for f in draft["attachments"]] == ["a.txt"]
    assert row.status == "Awaiting Agent Reply"
    assert "review_rejected" in kinds(w, w.agent) and kinds(w, w.boss)["review_needed"].resolved_at
    assert reply(w, row).json()["message"]["send_status"] == "in_review"  # they may try again


def test_agent_withdraws(w):
    row = waiting(w)
    assert withdraw(w, row, w.agent2).status_code == 403
    assert withdraw(w, row).status_code == 200
    assert last(w).send_status == "withdrawn" and w.db.query(Draft).count() == 1
    assert kinds(w, w.boss)["review_needed"].resolved_at
    assert code(decide(w, row)) == (409, "already_reviewed")


def test_who_may_decide(w):
    row = waiting(w)
    assert decide(w, row, w.agent2).status_code == 403
    other = make_user(w.db, "south@example.com", "supervisor", [w.x], "South Boss")
    restrict(w.db, other, w.x, [w.south])
    assert decide(w, row, other).status_code == 404
    assert "review_needed" not in kinds(w, other)
    assert w.sent == []


def test_nobody_approves_their_own(w):
    row = waiting(w, user=w.boss)
    assert code(decide(w, row)) == (403, "own_reply")
    assert call(w, w.boss, "get", f"/{row.id}").json()["pending_review"]["can_decide"] is False
    second = make_user(w.db, "boss2@example.com", "supervisor", [w.x], "Boss Two")
    assert decide(w, row, second).status_code == 200


def test_customer_wrote_again_before_the_decision(w):
    row = waiting(w)
    receive(w, from_email=w.acc_north.email, text="Also this")
    w.db.expire_all()
    assert code(decide(w, row, expected_version=1)) == (409, "conversation_changed")
    assert decide(w, row).status_code == 200
    # The answer was written before the customer's last email.
    assert row.status == "Awaiting Agent Reply" and last(w).send_status == "sent"


def test_opt_out_after_submitting_stops_it(w):
    row = waiting(w)
    w.acc_north.email_consent = False
    w.db.commit()
    assert code(decide(w, row)) == (400, "reply_blocked")
    assert w.sent == [] and last(w).send_status == "in_review"
    assert decide(w, row, decision="reject", note="Opted out").status_code == 200


def test_new_violation_is_shown_before_approval(w):
    row = waiting(w)
    prepare(w, "legal_contact_limit")
    changed = decide(w, row)
    assert code(changed) == (409, "violations_changed")
    assert w.sent == [] and len(last(w).violations) == 2
    assert decide(w, row).status_code == 200


def test_refused_by_sendgrid_after_approval(w):
    row = waiting(w, body="My text")
    w.sent.fail = True
    assert code(decide(w, row)) == (502, "reply_not_sent")
    assert last(w).send_status == "failed"
    assert call(w, w.agent, "get", f"/{row.id}/draft").json()["body"] == "My text"
    assert "reply_failed" in kinds(w, w.agent)


def test_two_reviewers_send_it_once(w):
    row = waiting(w)
    second = make_user(w.db, "boss2@example.com", "supervisor", [w.x], "Boss Two")
    answers = []

    def during(**kwargs):
        answers.append(decide(w, row, second))
        w.sent.append(kwargs)
        return True, None, "provider-1"

    with patch.object(collection_provider, "_send_via_sendgrid", during):
        assert decide(w, row).status_code == 200
    assert code(answers[0]) == (409, "already_reviewed") and len(w.sent) == 1


def test_waiting_answer_is_not_part_of_the_thread(w):
    """What never left cannot be referred to in a later email."""
    row = waiting(w)
    never_left = last(w).message_id
    decide(w, row, decision="reject", note="No")
    reply(w, row)
    decide(w, row)
    assert never_left not in w.sent[0]["headers"].get("References", "")
