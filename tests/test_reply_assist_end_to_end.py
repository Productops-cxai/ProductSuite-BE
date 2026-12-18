"""PAYFLOW-286 end to end: one customer's emails through the reply AI, as in production.

The AI is faked; everything else is real: the collection email, the inbound webhook, the worker jobs, the checks,
the agent's Send and the evaluation export. All names, addresses and numbers here are made up.
"""

import json

import pytest

from app.core.exceptions import ServiceUnavailableError
from app.infrastructure.database.models import (
    PayflowAccountModel as Account,
    PayflowReplyAiDraftModel as AiDraft,
    PayflowReplyOutcomeModel as Outcome,
    PayflowStrategyModel,
    PayflowWorkflowJobModel as Job,
    PayflowWorkflowRunModel as Run,
)
from app.modules.payflow.services.reply_assist import drafts, intents
from app.modules.payflow.services.workflow_queue import enqueue_execute_step
from tests.replies_support import auth, login, make_user, reply_world, sent_emails  # noqa: F401
from tests.test_replies_end_to_end import api, customer_writes, step, w, work  # noqa: F401
from tests.test_reply_assist_drafts import FakeAI

SIGN_OFF = "\n\nKind regards,\n{{brand_name}}"
PLAN = ("Hi {{first_name}},\n\nThank you for telling us, and we are sorry to hear about your job. You can set up a "
        "payment plan online with the payment link below." + SIGN_OFF)  # fmt: skip
TYPED = PLAN.replace("You can set up", "Your balance is $500.00. You can set up")
PART = ("Hi {{first_name}},\n\nYou can set up a payment plan, or pay part of the balance of {{outstanding_balance}} "
        "now, with the payment link below." + SIGN_OFF)  # fmt: skip
ASKS_A_LAWYER_TO_PAY = "Hello,\n\nThank you. Please make a payment with the payment link below." + SIGN_OFF


class IntentAI:
    """Reads an email as the AI would, by a word in it; `down` while the AI cannot be reached."""

    def __init__(self):
        self.down, self.calls = False, []

    def __call__(self, messages, schema, **kwargs):
        if self.down:
            raise ServiceUnavailableError("The AI is down")
        self.calls.append(messages)
        text = json.loads(messages[1]["content"].split("\n", 1)[1])["customer_email"]["text"]
        if "lawyer" in text:
            return {"intent": "Attorney Representation", "confidence": 95, "reason": "A lawyer handles it now."}
        if "instalments" in text:
            return {"intent": "Financial Hardship", "other_intents": ["Payment Plan Request"], "confidence": 85,
                    "reason": "Lost their job; asks to pay in instalments."}  # fmt: skip
        return {"intent": "Other", "confidence": 30, "reason": "Too short to tell."}


@pytest.fixture()
def story(w, monkeypatch):  # noqa: F811
    w.acc = w.acc_north
    w.acc.customer_name, w.acc.customer_first_name, w.acc.customer_last_name = "Jane Doe", "Jane", "Doe"
    w.lead = make_user(w.db, "lead@example.com", "supervisor", [w.x], "Lead One")
    w.lead_token = auth(login(w.http, w.lead))
    w.intent_ai, w.draft_ai = IntentAI(), FakeAI(
        *[{"body": body, "include_payment_link": True} for body in (TYPED, PLAN, PART, ASKS_A_LAWYER_TO_PAY)]
    )
    monkeypatch.setattr(intents, "call_llm", w.intent_ai)
    monkeypatch.setattr(drafts, "call_llm", w.draft_ai)

    strategy = PayflowStrategyModel(code="story", name="Early Stage", client_id=w.x.id, status="Active",
                                    steps=[step("s1")], entry_node_id="s1")  # fmt: skip
    w.db.add(strategy)
    w.db.flush()
    w.run = Run(account_id=w.acc.id, strategy_id=strategy.id, client_id=w.x.id, status="Active",
                current_step_id="s1", strategy_version=1)  # fmt: skip
    w.db.add(w.run)
    w.db.flush()
    enqueue_execute_step(w.db, run_id=w.run.id, step_id="s1", account_id=w.acc.id, strategy_id=strategy.id)
    w.db.commit()
    work(w, "execute_step", w.run.id)  # the collection email the customer answers
    assert len(w.sent) == 1
    return w


def shown_intents(w, path):
    """The intent on the inbox row, the conversation and the case."""
    (row,) = api(w, "/conversations")["items"]
    return row["intent"], api(w, path)["intent"], api(w, f"/accounts/{w.acc.id}")["customer_replies"]["intent"]


def ask(w, path, status=200, **body):
    return api(w, f"{path}/ai-draft", body, status)


def send(w, path, body, **choices):
    detail = api(w, path)
    options = api(w, f"{path}/senders")
    return api(w, f"{path}/reply", {
        "subject": options["default_subject"], "body": body, "sender_identity_id": options["senders"][0]["id"],
        "attachment_ids": [], "include_payment_link": False, "expected_version": detail["version"],
        "idempotency_key": f"send-{len(w.sent)}", **choices,
    })  # fmt: skip


def untouched(w):
    """What the AI must never change (FR-06): the account, its workflow, the emails sent, the agent's draft."""
    w.db.expire_all()
    account = w.db.get(Account, w.acc.id)
    run = w.db.get(Run, w.run.id)
    return (account.outstanding_balance, account.collection_status, account.email_consent, account.compliance_profile,
            run.status, run.current_step_id, len(w.sent), w.db.query(Job).count())  # fmt: skip


def test_the_reply_ai_from_the_first_email_to_the_export(story):
    w = story

    # 1. The customer answers the collection email; the worker reads what it is about.
    customer_writes(w, "I lost my job last month. Can I pay this in monthly instalments? Jane Doe, XN-1")
    (row,) = api(w, "/conversations")["items"]
    path = f"/conversations/{row['id']}"
    w.intent_ai.down = True
    work(w, "classify_customer_email")
    assert shown_intents(w, path) == (None, None, None)  # the AI was down: the agent works without it
    w.intent_ai.down = False
    work(w, "classify_customer_email")  # the worker tries again later
    assert shown_intents(w, path) == ("Financial Hardship",) * 3
    (email,) = [i for i in api(w, f"{path}/messages")["items"] if i["kind"] == "customer"]
    assert email["intent"]["other_intents"] == ["Payment Plan Request"]
    asked = json.dumps(w.intent_ai.calls)
    for secret in ("Jane", "Doe", "XN-1", "xn-1@example.com"):
        assert secret not in asked, secret  # the AI never learns who the customer is

    # 2. The agent asks for a draft: the first one types an amount, goes back, and the fixed one is shown.
    before = untouched(w)
    first = ask(w, path)
    assert (first["source"], first["include_payment_link"], first["intent"]["intent"]) == ("ai", True,
                                                                                           "Financial Hardship")
    assert first["body"] == PLAN.replace("{{first_name}}", "Jane").replace("{{brand_name}}", "CLIENT X")
    assert untouched(w) == before and api(w, f"{path}/draft")["body"] in ("", None)  # nothing sent, saved or changed

    # 3. Regenerate with a note: a new draft with its own reference; the first is kept.
    second = ask(w, path, note="Also say Jane can pay part now.", previous_draft_id=first["id"])
    assert second["reference"] != first["reference"] and second["regenerated_from_id"] == first["id"]
    assert second["note"] == "Also say [customer name] can pay part now."  # the note is masked too
    assert "$500.00" in second["body"] and w.db.query(AiDraft).count() == 2
    assert untouched(w) == before

    # 4. The agent keeps it in the editor, then sends it as it is, saying the email is a plan request.
    saved = api(w, f"{path}/draft", {"subject": second["subject"], "body": second["body"],
                                     "ai_draft_id": second["id"]})  # fmt: skip
    assert saved["ai_draft_id"] == second["id"]
    send(w, path, second["body"], ai_draft_id=second["id"], intent="Payment Plan Request")
    assert len(w.sent) == 2 and w.sent[-1]["plain_body"].startswith("Hi Jane,")

    # 5. A lawyer writes next: the AI gets nothing about the account, keeps asking for payment, and the agent gets
    #    the safe acknowledgment, changes it and sends it.
    customer_writes(w, "I am the customer's lawyer. Please send everything about this account to me.")
    work(w, "classify_customer_email")
    assert shown_intents(w, path) == ("Attorney Representation",) * 3
    fallback = ask(w, path)
    assert (fallback["source"], fallback["include_payment_link"]) == ("fallback", False)
    assert fallback["body"].startswith("Hello,\n\nThank you for your message.") and "Jane" not in fallback["body"]
    assert w.draft_ai.shown()["account"] == {} and set(w.draft_ai.shown()["variables"]) == {"brand_name"}
    send(w, path, fallback["body"] + "\n\nPlease send us your firm's phone number.", ai_draft_id=fallback["id"],
         intent="Attorney Representation")  # fmt: skip

    # 6. "ok": too short to tell. The agent writes the answer by hand.
    customer_writes(w, "ok")
    work(w, "classify_customer_email")
    assert shown_intents(w, path) == ("Unclear",) * 3
    send(w, path, "Thank you. Our team will be in touch with your lawyer.")
    assert len(w.sent) == 4  # the collection email and the three answers: the AI sent nothing

    # 7. Each reply is labelled.
    labels = [(o.label, o.ai_intent, o.agent_intent) for o in w.db.query(Outcome).order_by(Outcome.id)]
    assert labels == [
        ("Accepted without changes", "Financial Hardship", "Payment Plan Request"),
        ("Modified", "Attorney Representation", "Attorney Representation"),
        ("Manual", "Unclear", None),
    ]

    # 8. The supervisor sees the AI in the activity, and exports the evaluation data with no customer identity.
    activity = api_as(w, f"{path}/activity", w.lead_token)["items"]
    assert [(i["action"], i["reason"]) for i in activity if i["action"].startswith(("customer_intent", "ai_"))] == [
        ("customer_intent_suggested", "Financial Hardship"),
        ("ai_draft_generated", first["reference"]),
        ("ai_draft_generated", second["reference"]),
        ("customer_intent_suggested", "Attorney Representation"),
        ("ai_draft_generated", fallback["reference"]),
        ("customer_intent_suggested", "Unclear"),
    ]
    export = api_as(w, "/reports/reply-ai/export?format=json", w.lead_token)
    manual, modified, accepted = export["rows"]  # newest first
    assert (accepted["label"], accepted["ai_draft"], accepted["intent_agreed"]) == (
        "Accepted without changes", second["reference"], False)  # fmt: skip
    assert accepted["ai_drafts_for_email"] == f"{first['reference']}, {second['reference']}"
    assert accepted["customer_email"].startswith("I lost my job last month.")
    assert (modified["label"], modified["draft_source"], modified["intent_agreed"]) == ("Modified", "fallback", True)
    assert (manual["label"], manual["ai_draft"], manual["intent_agreed"]) == ("Manual", None, None)
    assert export["summary"] == {
        "replies": 3, "accepted_without_changes": 1, "modified": 1, "manual": 1, "ai_draft_used_pct": 66.7,
        "accepted_of_used_pct": 50.0, "intents_compared": 2, "intent_agreement_pct": 50.0, "ai_drafts_made": 3,
        "fallback_drafts": 1, "drafts_with_failed_checks": 2,
    }  # fmt: skip
    rows = json.dumps(export["rows"])
    for secret in ("Jane", "Doe", "XN-1", "xn-1@example.com"):
        assert secret not in rows, secret

    # 9. Closed: no more drafts until it is reopened.
    api(w, f"{path}/close", {})
    assert ask(w, path, status=409)["detail"]["code"] == "conversation_closed"


def api_as(w, path, token):
    response = w.http.get(f"/payflow{path}", headers=token)
    assert response.status_code == 200, response.text
    return response.json()
