"""PAYFLOW-286 segment 6: the evaluation export - one masked row per agent reply, for people to judge the AI (FR-09).

All names, addresses and numbers here are made up.
"""

import csv
import io
import json
from datetime import datetime, timedelta, timezone

import pytest

from app.infrastructure.database.models import (
    PayflowConversationMessageModel as Message,
    PayflowConversationModel as Conversation,
    PayflowReplyAiDraftModel as AiDraft,
    PayflowReplyIntentModel as Intent,
)
from app.infrastructure.email import collection_provider
from app.modules.payflow.services.reply_assist.evaluation import COLUMNS, USE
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
EXPORT = "/payflow/reports/reply-ai/export"
AI_TEXT = (
    "Hi {{first_name}},\n\nYou can set up a payment plan with the payment link below.\n\nKind regards,\n{{brand_name}}"
)
FILLED = "Hi Customer,\n\nYou can set up a payment plan with the payment link below.\n\nKind regards,\nCLIENT X"


@pytest.fixture()
def w(client, reply_world, sent_emails, monkeypatch):  # noqa: F811
    from app.core.config import settings

    monkeypatch.setattr(settings, "INBOUND_REPLY_DOMAIN", "reply.payflow.example")
    monkeypatch.setattr(settings, "SENDGRID_API_KEY", "platform-key")
    monkeypatch.setattr(settings, "SENDGRID_FROM_EMAIL", "collections@payflow.example")
    world = reply_world
    world.http, world.sent, world.keys = client, sent_emails, 0
    world.payflow = verified_endpoint(world.db, None, "reply.payflow.example")
    world.agent = make_user(world.db, "agent@example.com", "collection_agent", [world.x, world.y], "Agent One")
    world.sup = make_user(world.db, "sup@example.com", "supervisor", [world.x, world.y], "Sup One")
    world.tokens = {}
    return world


def token(w, user):
    if user.id not in w.tokens:
        w.tokens[user.id] = auth(login(w.http, user))
    return w.tokens[user.id]


def conv(w, account, text="I lost my job. Customer XN-1 here, can I pay monthly?") -> Conversation:
    return w.db.get(Conversation, receive(w, from_email=account.email, text=text).conversation_id)


def customer_email(w, row) -> Message:
    return w.db.query(Message).filter_by(conversation_id=row.id, kind="customer").one()


def ai_draft(w, row, **extra) -> AiDraft:
    draft = AiDraft(
        conversation_id=row.id, message_id=customer_email(w, row).id, client_id=row.client_id,
        account_id=row.account_id, user_id=w.agent.id, subject="Re: Payment reminder", body=FILLED,
        ai_body=AI_TEXT, include_payment_link=True, model="together/zai-org/GLM-5.3-Flash",
        prompt_version="reply-draft-v2", **{"source": "ai", **extra},
    )  # fmt: skip
    w.db.add(draft)
    w.db.commit()
    return draft


def read_as(w, row, intent, confidence=85):
    w.db.add(Intent(conversation_id=row.id, message_id=customer_email(w, row).id, client_id=row.client_id,
                    account_id=row.account_id, status="done", intent=intent, confidence=confidence))
    w.db.commit()


def reply(w, row, body=FILLED, **values):
    w.keys += 1
    payload = {"subject": "Re: Payment reminder", "body": body, "expected_version": row.version,
               "idempotency_key": f"key-{w.keys}", **values}  # fmt: skip
    response = w.http.post(f"{API}/{row.id}/reply", json=payload, headers=token(w, w.agent))
    w.db.expire_all()
    return response


def export(w, user=None, **params):
    return w.http.get(EXPORT, params={"format": "json", **params}, headers=token(w, user or w.sup))


def two_replies(w):
    """North: the AI draft, changed, and the agent corrected the intent. South: written by hand."""
    north = conv(w, w.acc_north)
    read_as(w, north, "Payment Plan Request")
    draft = ai_draft(w, north)
    assert reply(w, north, body=FILLED.replace("Hi Customer", "Hi Customer XN-1"), ai_draft_id=draft.id,
                 intent="Financial Hardship").status_code == 200  # fmt: skip
    south = conv(w, w.acc_south, text="What is this about?")
    assert reply(w, south, body="Hello, this is about your account.").status_code == 200
    return north, south, draft


def test_one_masked_row_per_reply_with_a_summary(w):
    north, south, draft = two_replies(w)

    response = export(w)

    assert response.status_code == 200, response.text
    assert response.headers["content-disposition"].endswith('.json"')
    data = response.json()
    assert data["use"] == USE and data["export_reference"].startswith("REPLYAI-")
    first, second = data["rows"]  # newest first
    assert (first["conversation"], second["conversation"]) == (south.code, north.code)
    assert first["label"] == "Manual" and first["ai_draft"] is None and first["intent_agreed"] is None
    assert second == {
        **second,
        "client_code": "client-x", "agent": "Agent One", "label": "Modified",
        "ai_intent": "Payment Plan Request", "ai_confidence": 85, "agent_intent": "Financial Hardship",
        "intent_agreed": False, "ai_draft": f"AID-{draft.id:06d}", "ai_drafts_for_email": f"AID-{draft.id:06d}",
        "draft_source": "ai", "regenerated": False,
        "failed_checks": None, "ai_draft_text": AI_TEXT, "send_status": "sent",
        "model": "together/zai-org/GLM-5.3-Flash", "prompt_version": "reply-draft-v2", "use": USE,
        "export_reference": data["export_reference"],
    }  # fmt: skip
    # The customer's identity is masked in every text.
    assert second["customer_email"] == "I lost my job. [customer name] here, can I pay monthly?"
    assert second["sent_text"].startswith("Hi [customer name],")
    assert "XN-1" not in json.dumps(data["rows"])
    assert data["summary"] == {
        "replies": 2, "accepted_without_changes": 0, "modified": 1, "manual": 1, "ai_draft_used_pct": 50.0,
        "accepted_of_used_pct": 0.0, "intents_compared": 1, "intent_agreement_pct": 0.0, "ai_drafts_made": 1,
        "fallback_drafts": 0, "drafts_with_failed_checks": 0,
    }  # fmt: skip


def test_the_csv_has_the_same_rows(w):
    two_replies(w)
    response = w.http.get(EXPORT, headers=token(w, w.sup))  # CSV by default
    assert response.status_code == 200 and response.headers["content-type"].startswith("text/csv")
    rows = list(csv.DictReader(io.StringIO(response.content.decode("utf-8-sig"))))
    assert list(rows[0]) == COLUMNS
    assert [r["label"] for r in rows] == ["Manual", "Modified"] and rows[1]["intent_agreed"] == "False"


def test_what_the_ai_got_wrong_is_in_the_row(w):
    row = conv(w, w.acc_north)
    first = ai_draft(w, row)
    fallback = ai_draft(w, row, source="fallback", regenerated_from_id=first.id, failed_checks=[
        {"body": "x", "problems": ["It types an amount ('$1,250.00')"]},
        {"body": "y", "problems": ["It mentions 'discount'", "'approved' promises"]},
    ])  # fmt: skip
    reply(w, row, body=FILLED, ai_draft_id=fallback.id)

    data = export(w).json()

    (only,) = data["rows"]
    assert (only["label"], only["draft_source"], only["regenerated"]) == ("Accepted without changes", "fallback", True)
    # Every draft made for the email keeps its reference; ai_draft is the one the reply started from (FR-08).
    assert only["ai_draft"] == f"AID-{fallback.id:06d}"
    assert only["ai_drafts_for_email"] == f"AID-{first.id:06d}, AID-{fallback.id:06d}"
    assert only["failed_checks"] == "It types an amount ('$1,250.00') | It mentions 'discount' | 'approved' promises"
    summary = data["summary"]
    assert (summary["ai_drafts_made"], summary["fallback_drafts"], summary["drafts_with_failed_checks"]) == (2, 1, 1)
    assert (summary["accepted_without_changes"], summary["accepted_of_used_pct"]) == (1, 100.0)


def test_agents_cannot_export(w):
    response = export(w, w.agent)
    assert response.status_code == 403 and response.json()["detail"]["code"] == "forbidden"


def test_only_the_clients_the_user_may_audit(w):
    two_replies(w)
    west = conv(w, w.acc_y, text="Hello")  # CLIENT Y
    reply(w, west, body="Hello, we will check.")
    only_x = make_user(w.db, "supx@example.com", "supervisor", [w.x], "Sup X")

    assert {r["client_code"] for r in export(w, only_x).json()["rows"]} == {"client-x"}
    assert {r["client_code"] for r in export(w).json()["rows"]} == {"client-x", "client-y"}
    assert {r["client_code"] for r in export(w, client_id=w.y.id).json()["rows"]} == {"client-y"}


def test_dates_and_failed_sends(w, monkeypatch):
    two_replies(w)
    now = datetime.now(timezone.utc)
    assert len(export(w, date_from=(now - timedelta(hours=1)).isoformat()).json()["rows"]) == 2
    assert export(w, date_to=(now - timedelta(hours=1)).isoformat()).json()["rows"] == []
    # A day means all of it, as the inbox's received dates.
    assert len(export(w, date_from=now.date().isoformat(), date_to=now.date().isoformat()).json()["rows"]) == 2
    assert export(w, date_from=(now + timedelta(days=1)).date().isoformat()).json()["rows"] == []
    response = export(w, date_to="17/12/2026")
    assert response.status_code == 400 and response.json()["detail"]["code"] == "invalid_filter"

    monkeypatch.setattr(collection_provider, "_send_via_sendgrid", lambda **kwargs: (False, "Bad request", None))
    third = conv(w, w.acc_none, text="Hi")
    assert reply(w, third, body="Hello.").status_code == 502  # never reached the customer: not exported
    assert len(export(w).json()["rows"]) == 2
