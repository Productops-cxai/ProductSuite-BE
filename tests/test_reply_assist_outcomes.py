"""PAYFLOW-286 segment 5: each agent reply is labelled Accepted without changes / Modified / Manual, with the AI's
intent and the agent's next to it (FR-08)."""

import pytest

from app.infrastructure.database.models import (
    PayflowConversationDraftModel as Draft,
    PayflowConversationMessageModel as Message,
    PayflowConversationModel as Conversation,
    PayflowReplyAiDraftModel as AiDraft,
    PayflowReplyIntentModel as Intent,
    PayflowReplyOutcomeModel as Outcome,
)
from app.infrastructure.email import collection_provider
from app.modules.payflow.services.replies.cleanup import forget_user, purge_account_replies
from app.modules.payflow.services.reply_assist import drafts
from app.modules.payflow.services.reply_assist.outcomes import ACCEPTED, MANUAL, MODIFIED, label_for
from tests.test_replies_inbox_api import drop_permission
from tests.replies_support import (  # noqa: F401
    auth,
    login,
    make_user,
    receive,
    reply_world,
    sent_emails,
    verified_endpoint,
)

API = "/payflow/conversations"
TEXT = "Hi there,\n\nThank you, we will check your account.\n\nKind regards,\nCLIENT X"


@pytest.fixture()
def w(client, reply_world, sent_emails, monkeypatch):  # noqa: F811
    from app.core.config import settings

    monkeypatch.setattr(settings, "INBOUND_REPLY_DOMAIN", "reply.payflow.example")
    monkeypatch.setattr(settings, "SENDGRID_API_KEY", "platform-key")
    monkeypatch.setattr(settings, "SENDGRID_FROM_EMAIL", "collections@payflow.example")
    world = reply_world
    world.http, world.sent, world.keys = client, sent_emails, 0
    world.payflow = verified_endpoint(world.db, None, "reply.payflow.example")
    world.agent = make_user(world.db, "agent@example.com", "collection_agent", [world.x], "Agent One")
    world.token = auth(login(client, world.agent))
    return world


def conv(w, account=None) -> Conversation:
    account = account or w.acc_north
    return w.db.get(Conversation, receive(w, from_email=account.email).conversation_id)


def customer_email(w, row) -> Message:
    return w.db.query(Message).filter_by(conversation_id=row.id, kind="customer").one()


def ai_draft(w, row, body=TEXT) -> AiDraft:
    """An AI draft as POST .../ai-draft saves it (the AI itself is not needed here)."""
    draft = AiDraft(
        conversation_id=row.id, message_id=customer_email(w, row).id, client_id=row.client_id,
        account_id=row.account_id, user_id=w.agent.id, subject="Re: Payment reminder", body=body, ai_body=body,
        include_payment_link=False, source="ai",
    )  # fmt: skip
    w.db.add(draft)
    w.db.commit()
    return draft


def reply(w, row, key=None, **values):
    w.keys += 1
    body = {
        "subject": "Re: Payment reminder", "body": TEXT, "expected_version": row.version,
        "idempotency_key": key or f"key-{w.keys}", **values,
    }  # fmt: skip
    response = w.http.post(f"{API}/{row.id}/reply", json=body, headers=w.token)
    w.db.expire_all()
    return response


def outcome(w) -> Outcome:
    return w.db.query(Outcome).one()


# --------------------------------------------------------------------------- the label


def test_a_reply_without_an_ai_draft_is_manual(w):
    row = conv(w)
    assert reply(w, row).status_code == 200

    saved = outcome(w)
    sent = w.db.query(Message).filter_by(kind="agent").one()
    assert (saved.label, saved.ai_draft_id, saved.agent_intent, saved.ai_intent) == (MANUAL, None, None, None)
    assert (saved.message_id, saved.answered_message_id) == (sent.id, customer_email(w, row).id)
    assert (saved.user_id, saved.account_id, saved.client_id) == (w.agent.id, row.account_id, row.client_id)


def test_the_ai_draft_sent_as_it_was_is_accepted(w):
    row = conv(w)
    draft = ai_draft(w, row)
    # Only the spacing differs (the editor may change line breaks).
    sent = TEXT.replace("\n\nThank you,", "\nThank you, ").replace("Kind regards,\n", "Kind  regards,\n") + "\n"
    assert reply(w, row, body=sent, ai_draft_id=draft.id).status_code == 200
    assert (outcome(w).label, outcome(w).ai_draft_id) == (ACCEPTED, draft.id)


def test_a_changed_ai_draft_is_modified(w):
    row = conv(w)
    draft = ai_draft(w, row)
    assert reply(w, row, body=TEXT.replace("check", "look at"), ai_draft_id=draft.id).status_code == 200
    assert outcome(w).label == MODIFIED
    assert w.db.get(AiDraft, draft.id).body == TEXT  # the AI draft itself is kept as it was


def test_label_for():
    draft = AiDraft(body="Hello  there.\n")
    assert (label_for(None, "x"), label_for(draft, "Hello there."), label_for(draft, "Hello there!")) == (
        MANUAL, ACCEPTED, MODIFIED,
    )  # fmt: skip


def test_the_agents_intent_is_kept_next_to_the_ais(w):
    row = conv(w)
    w.db.add(Intent(conversation_id=row.id, message_id=customer_email(w, row).id, client_id=row.client_id,
                    account_id=row.account_id, status="done", intent="Payment Plan Request", confidence=80))
    w.db.commit()
    assert reply(w, row, intent="Financial Hardship").status_code == 200
    assert (outcome(w).ai_intent, outcome(w).agent_intent) == ("Payment Plan Request", "Financial Hardship")


# --------------------------------------------------------------------------- what is refused


def test_an_ai_draft_of_another_conversation_or_an_unknown_intent_is_refused(w):
    row, other = conv(w), conv(w, w.acc_south)
    theirs = ai_draft(w, other)

    response = reply(w, row, ai_draft_id=theirs.id, intent="Wants a refund")

    assert response.status_code == 400 and response.json()["detail"]["code"] == "reply_invalid"
    assert [(e["field"], e["code"]) for e in response.json()["detail"]["errors"]] == [
        ("ai_draft_id", "ai_draft_not_found"), ("intent", "unknown_intent"),
    ]  # fmt: skip
    assert w.sent == [] and w.db.query(Outcome).count() == 0
    assert w.db.query(Message).filter_by(kind="agent").count() == 0


def test_changing_the_ais_intent_needs_its_permission(w):
    row = conv(w)
    w.db.add(Intent(conversation_id=row.id, message_id=customer_email(w, row).id, client_id=row.client_id,
                    account_id=row.account_id, status="done", intent="Payment Plan Request", confidence=80))
    drop_permission(w, "collection_agent", "correct_customer_intent")
    detail = w.http.get(f"{API}/{row.id}", headers=w.token).json()
    assert detail["allowed_actions"]["correct_intent"] is False

    refused = reply(w, row, intent="Financial Hardship")

    assert refused.status_code == 400
    assert [e["code"] for e in refused.json()["detail"]["errors"]] == ["intent_not_allowed"]
    assert reply(w, row, intent="Payment Plan Request").status_code == 200  # confirming it is allowed
    assert outcome(w).agent_intent == "Payment Plan Request"


def test_a_retried_send_is_counted_once(w):
    row = conv(w)
    draft = ai_draft(w, row)
    first = reply(w, row, key="same-key", ai_draft_id=draft.id)
    again = reply(w, row, key="same-key", ai_draft_id=draft.id)
    assert first.status_code == again.status_code == 200
    assert len(w.sent) == 1 and w.db.query(Outcome).count() == 1


# --------------------------------------------------------------------------- the agent's draft


def test_the_agents_draft_keeps_the_ai_draft_it_started_from(w):
    row, other = conv(w), conv(w, w.acc_south)
    draft, theirs = ai_draft(w, row), ai_draft(w, other)
    def save(**values):
        return w.http.post(f"{API}/{row.id}/draft", json={"body": "x", **values}, headers=w.token)

    assert save(ai_draft_id=draft.id).json()["ai_draft_id"] == draft.id
    assert w.http.get(f"{API}/{row.id}/draft", headers=w.token).json()["ai_draft_id"] == draft.id
    assert save().json()["ai_draft_id"] is None  # written by hand again
    assert save(ai_draft_id=theirs.id).status_code == 404


def test_a_failed_send_keeps_the_ai_draft_in_the_agents_draft(w, monkeypatch):
    def refused(**kwargs):
        w.sent.append(kwargs)
        return False, "Bad request: refused", None

    monkeypatch.setattr(collection_provider, "_send_via_sendgrid", refused)
    row = conv(w)
    draft = ai_draft(w, row)

    assert reply(w, row, ai_draft_id=draft.id).status_code == 502
    assert w.db.query(Draft).filter_by(conversation_id=row.id).one().ai_draft_id == draft.id
    # Labelled with the message it belongs to; the message shows it was never sent.
    assert w.db.get(Message, outcome(w).message_id).send_status == "failed"


def test_from_ai_draft_to_accepted_reply(w, monkeypatch):
    class FakeAI:
        def __call__(self, messages, schema, **kwargs):
            return {"body": "Hi {{first_name}},\n\nThank you, the team will look into it.\n\nKind regards,\n"
                            "{{brand_name}}", "include_payment_link": False}  # fmt: skip

    monkeypatch.setattr(drafts, "call_llm", FakeAI())
    row = conv(w)
    made = w.http.post(f"{API}/{row.id}/ai-draft", headers=w.token).json()
    w.http.post(f"{API}/{row.id}/draft", json={"body": made["body"], "ai_draft_id": made["id"]}, headers=w.token)
    saved = w.http.get(f"{API}/{row.id}/draft", headers=w.token).json()

    response = reply(w, row, body=saved["body"], ai_draft_id=saved["ai_draft_id"], intent="General Inquiry")

    assert response.status_code == 200, response.text
    assert (outcome(w).label, outcome(w).ai_draft_id, outcome(w).agent_intent) == (
        ACCEPTED, made["id"], "General Inquiry",
    )  # fmt: skip
    assert w.db.query(Draft).count() == 0  # sent: the agent's draft is gone, the AI draft stays
    assert w.db.query(AiDraft).count() == 1


# --------------------------------------------------------------------------- deleting


def test_outcomes_go_with_their_account_and_forget_the_agent(w):
    row = conv(w)
    reply(w, row, ai_draft_id=ai_draft(w, row).id)

    forget_user(w.db, w.agent)
    w.db.commit()
    assert outcome(w).user_id is None

    purge_account_replies(w.db, row.account_id)
    w.db.commit()
    assert w.db.query(Outcome).count() == 0 and w.db.query(AiDraft).count() == 0
