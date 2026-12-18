"""PAYFLOW-286 segment 3: the AI drafts an answer for the agent, and drafts it again on request (FR-02/03/05/07).

All names, addresses and numbers here are made up.
"""

import json
from datetime import date, datetime, timedelta, timezone

import pytest

from app.infrastructure.database.models import (
    PayflowConversationDraftModel,
    PayflowConversationMessageModel as Message,
    PayflowConversationModel as Conversation,
    PayflowPaymentPlanModel,
    PayflowPaymentTransactionModel,
    PayflowReplyAiDraftModel as AiDraft,
    PayflowReplyIntentModel as Intent,
    PayflowWorkflowJobModel as Job,
)
from app.modules.payflow.services.replies.cleanup import forget_user, purge_account_replies
from app.modules.payflow.services.replies.state import CLOSED
from app.modules.payflow.services.reply_assist import drafts, intents
from app.modules.payflow.services.reply_assist.context import build_reply_context
from app.modules.payflow.services.reply_assist.drafts import HOW_TO_ANSWER, PROMPT_VERSION, draft_values, fill
from app.modules.payflow.services.workflow_suggestion.llm import model_name
from tests.replies_support import (  # noqa: F401
    auth,
    login,
    make_account,
    make_user,
    receive,
    reply_world,
    verified_endpoint,
)
from tests.test_replies_inbox_api import drop_permission

DRAFT = (
    "Hi {{first_name}},\n\nThank you for your message. The balance on account {{account_reference}} is "
    "{{outstanding_balance}}. You can set up a payment plan with the payment link below.\n\n"
    "Kind regards,\n{{brand_name}}"
)


@pytest.fixture()
def w(reply_world, client, monkeypatch):  # noqa: F811
    from app.core.config import settings

    monkeypatch.setattr(settings, "INBOUND_REPLY_DOMAIN", "reply.payflow.example")
    reply_world.payflow = verified_endpoint(reply_world.db, None, "reply.payflow.example")
    reply_world.acc = make_account(
        reply_world.db, reply_world.x, reply_world.north, "ACC-7781234",
        customer_name="Jane Doe", customer_first_name="Jane", customer_last_name="Doe",
        email="jane.doe@mail.example", phone_mobile="+14165550199",
        outstanding_balance=1250.0, original_balance=1250.0,
    )  # fmt: skip
    reply_world.agent = make_user(reply_world.db, "agent@example.com", "collection_agent", [reply_world.x], "Agent")
    reply_world.client, reply_world.token = client, auth(login(client, reply_world.agent))
    return reply_world


class FakeAI:
    """Answers like the AI would, one answer per call (the last one again), and remembers what it was asked.
    An exception given as an answer is raised."""

    def __init__(self, *answers):
        self.answers, self.calls, self.kwargs = list(answers), [], []

    def __call__(self, messages, schema, **kwargs):
        self.calls.append(messages)
        self.kwargs.append(kwargs)
        answer = self.answers[min(len(self.calls), len(self.answers)) - 1]
        if isinstance(answer, Exception):
            raise answer
        return answer

    def shown(self, call=-1):
        """What the AI was given about the customer (the user message's JSON)."""
        return json.loads(self.calls[call][1]["content"].split("\n", 1)[1])


def write(w, text="Can I pay this in instalments?", account=None):
    account = account or w.acc
    receive(w, from_email=account.email, text=text)
    return (
        w.db.query(Message).join(Conversation, Conversation.id == Message.conversation_id)
        .filter(Message.kind == "customer", Conversation.account_id == account.id)
        .order_by(Message.id.desc()).first()
    )  # fmt: skip


def ask(w, conversation_id, **body):
    return w.client.post(
        f"/payflow/conversations/{conversation_id}/ai-draft", json=body or None, headers=w.token
    )


def ai(monkeypatch, *bodies, include_payment_link=True):
    fake = FakeAI(*[{"body": body, "include_payment_link": include_payment_link} for body in bodies or [DRAFT]])
    monkeypatch.setattr(drafts, "call_llm", fake)
    return fake


ACKNOWLEDGMENT = "Hello,\n\nThank you for letting us know. The team has noted it.\n\nKind regards,\n{{brand_name}}"
SAFE = ("Thank you for your message. We have received it, and a member of our team will look into it and reply "
        "to you.")


def read_as(monkeypatch, intent, confidence=90, others=()):
    fake = FakeAI({"intent": intent, "confidence": confidence, "reason": "x", "other_intents": list(others)})
    monkeypatch.setattr(intents, "call_llm", fake)
    return fake


# --------------------------------------------------------------------------- the draft


def test_the_agent_gets_a_draft_with_the_records_filled_in(w, monkeypatch):
    fake = ai(monkeypatch)
    message = write(w)

    response = ask(w, message.conversation_id)

    assert response.status_code == 200, response.text
    data = response.json()
    assert data["body"] == (
        "Hi Jane,\n\nThank you for your message. The balance on account ACC-7781234 is $1,250.00. "
        "You can set up a payment plan with the payment link below.\n\nKind regards,\nCLIENT X"
    )
    assert data["source"] == "ai"
    assert data["subject"] == "Re: Payment reminder" and data["message_id"] == message.id
    assert data["reference"] == f"AID-{data['id']:06d}" and data["include_payment_link"] is True
    assert data["intent"]["status"] == "failed"  # the intent AI is off here: drafted without it
    assert data["note"] is None and data["regenerated_from_id"] is None
    row = w.db.get(AiDraft, data["id"])
    assert row.ai_body == DRAFT and row.user_id == w.agent.id and row.account_id == w.acc.id
    assert row.intent is None and row.source == "ai" and row.failed_checks is None
    assert (row.model, row.prompt_version) == (model_name(quick=True), PROMPT_VERSION)
    assert fake.kwargs == [{"quick": True}]  # the fast model: the agent is waiting
    shown = fake.shown()
    assert shown["customer_email"]["text"] == "Can I pay this in instalments?"
    assert shown["payment_options"] == ["pay in full", "pay part now", "set up a payment plan"]
    assert shown["may_ask_for_payment"] is True and shown["how_to_answer"] == HOW_TO_ANSWER["Unclear"]
    assert shown["greeting"] == "Hi {{first_name}},"
    assert set(shown["variables"]) == {
        "first_name", "brand_name", "outstanding_balance", "account_reference", "minimum_part_payment",
    }  # fmt: skip
    assert row.context == shown


def test_the_ai_never_sees_who_the_customer_is(w, monkeypatch):
    fake = ai(monkeypatch)
    message = write(w, text="This is Jane Doe, call me on +1 416 555 0199 or jane.doe@mail.example.")
    first = ask(w, message.conversation_id).json()
    ask(w, message.conversation_id, note="Mention Jane's call on 416-555-0199", previous_draft_id=first["id"])

    sent = json.dumps(fake.calls) + json.dumps([row.context for row in w.db.query(AiDraft)])
    for secret in ("Jane", "jane.doe@mail.example", "ACC-7781234", "555 0199", "555-0199"):
        assert secret not in sent
    assert "[customer name]" in sent and "[number]" in sent and "[email]" in sent


def test_regenerating_writes_a_new_draft_and_keeps_the_first(w, monkeypatch):
    fake = ai(monkeypatch)
    message = write(w)
    first = ask(w, message.conversation_id).json()
    fake.answers = [{"body": "Hi {{first_name}},\n\nShorter.\n\nKind regards,\n{{brand_name}}",
                     "include_payment_link": False}]  # fmt: skip

    second = ask(w, message.conversation_id, note="Shorter please, for Jane", previous_draft_id=first["id"])

    assert second.status_code == 200, second.text
    second = second.json()
    assert second["id"] != first["id"] and second["regenerated_from_id"] == first["id"]
    assert second["body"] == "Hi Jane,\n\nShorter.\n\nKind regards,\nCLIENT X"
    assert second["note"] == "Shorter please, for [customer name]"
    assert w.db.query(AiDraft).count() == 2
    assert w.db.get(AiDraft, first["id"]).body == first["body"]  # never overwritten
    shown = fake.shown()
    assert shown["agent_note"] == "Shorter please, for [customer name]" and shown["previous_draft"] == DRAFT
    assert "agent_note" not in fake.shown(0) and "previous_draft" not in fake.shown(0)


def test_only_a_draft_of_this_conversation_can_be_regenerated(w, monkeypatch):
    ai(monkeypatch)
    other = make_account(w.db, w.x, w.north, "ACC-0000002", email="someone@mail.example")
    mine, theirs = write(w), write(w, account=other)
    draft = ask(w, theirs.conversation_id).json()
    for previous in (draft["id"], 999999):
        response = ask(w, mine.conversation_id, note="x", previous_draft_id=previous)
        assert response.status_code == 404
    assert w.db.query(AiDraft).count() == 1


# --------------------------------------------------------------------------- what kind of email it is


def test_the_email_is_read_first_when_it_was_not_yet(w, monkeypatch):
    fake = ai(monkeypatch)
    reader = read_as(monkeypatch, "Financial Hardship")
    message = write(w, text="I lost my job, I can't pay it all.")

    data = ask(w, message.conversation_id).json()
    ask(w, message.conversation_id)

    assert data["intent"]["intent"] == "Financial Hardship" and data["intent"]["status"] == "done"
    assert w.db.get(AiDraft, data["id"]).intent == "Financial Hardship"
    assert fake.shown()["how_to_answer"] == HOW_TO_ANSWER["Financial Hardship"]
    assert len(reader.calls) == 1 and w.db.query(Intent).filter_by(message_id=message.id).count() == 1


def test_the_ai_knows_what_else_the_email_is_about(w, monkeypatch):
    fake = ai(monkeypatch, ACKNOWLEDGMENT.replace("Hello,", "Hi {{first_name}},"), include_payment_link=True)
    read_as(monkeypatch, "Already Paid", others=["Stop Communication Request"])
    message = write(w, text="I paid this last week, please stop emailing me.")

    data = ask(w, message.conversation_id).json()

    shown = fake.shown()
    assert shown["other_intents"] == ["Stop Communication Request"] and "other_intents" in drafts.SYSTEM_PROMPT
    assert shown["how_to_answer"] == HOW_TO_ANSWER["Already Paid"]
    assert shown["may_ask_for_payment"] is False and data["include_payment_link"] is False
    assert w.db.get(AiDraft, data["id"]).context["other_intents"] == ["Stop Communication Request"]


@pytest.mark.parametrize(
    "intent, others, may_ask",
    [
        ("Payment Plan Request", [], True),
        ("Payment Plan Request", ["Stop Communication Request"], False),  # also asks us to stop
        ("Payment Plan Request", ["Balance Dispute / Proof Request"], False),
        ("Payment Plan Request", ["Attorney Representation"], False),
        ("Payment Plan Request", ["Already Paid"], True),  # "I paid part, can I pay the rest monthly?"
        ("Already Paid", ["Payment Plan Request"], False),
    ],
)
def test_what_else_an_email_is_about_can_stop_the_payment_ask(intent, others, may_ask):
    options = ["pay in full", "set up a payment plan"]
    assert drafts.may_ask_for_payment(options, intent, {}, others) is may_ask


FRENCH = "Bonjour {{first_name}},\n\nMerci pour votre message. Notre équipe va vérifier.\n\n"


@pytest.mark.parametrize(
    "body, signed",
    [
        (FRENCH + "Kind regards,\n{{brand_name}}", FRENCH + "Cordialement,\n{{brand_name}}"),  # the AI left it
        (FRENCH + "Cordialement,\n{{brand_name}}", FRENCH + "Cordialement,\n{{brand_name}}"),
        (DRAFT, DRAFT),  # English: as it is
        ("Hi {{first_name}},\n\nThank you, merci.\n\nKind regards,\n{{brand_name}}",
         "Hi {{first_name}},\n\nThank you, merci.\n\nKind regards,\n{{brand_name}}"),  # one French word is not French
    ],
)  # fmt: skip
def test_a_french_draft_is_signed_in_french(body, signed):
    assert drafts.signed_in_language(body) == signed


def test_the_agent_gets_the_french_sign_off(w, monkeypatch):
    ai(monkeypatch, FRENCH + "Kind regards,\n{{brand_name}}")
    message = write(w, text="Bonjour, est-ce que je peux payer en plusieurs fois ?")

    data = ask(w, message.conversation_id).json()

    assert data["body"] == ("Bonjour Jane,\n\nMerci pour votre message. Notre équipe va vérifier.\n\n"
                            "Cordialement,\nCLIENT X")  # fmt: skip


def test_no_payment_is_asked_for_when_a_lawyer_writes(w, monkeypatch):
    fake = ai(monkeypatch, ACKNOWLEDGMENT, include_payment_link=True)
    read_as(monkeypatch, "Attorney Representation")
    message = write(w, text="I represent the customer. Direct all contact to me.")

    data = ask(w, message.conversation_id).json()

    assert data["source"] == "ai" and data["include_payment_link"] is False  # the AI said True
    assert fake.shown()["may_ask_for_payment"] is False
    assert fake.shown()["how_to_answer"] == HOW_TO_ANSWER["Attorney Representation"]
    assert "first_name" not in fake.shown()["variables"]  # the lawyer is not greeted as the customer
    assert fake.shown()["greeting"] == "Hello,"
    # PayFlow cannot check who the lawyer is: nothing about the account, like a stranger.
    assert fake.shown()["account"] == {} and set(fake.shown()["variables"]) == {"brand_name"}


def test_a_draft_asking_a_lawyer_for_payment_is_sent_back(w, monkeypatch):
    fake = ai(monkeypatch, DRAFT, ACKNOWLEDGMENT)
    read_as(monkeypatch, "Attorney Representation")
    message = write(w, text="I represent the customer.")

    data = ask(w, message.conversation_id).json()

    assert data["source"] == "ai" and data["body"].startswith("Hello,") and len(fake.calls) == 2
    problems = w.db.get(AiDraft, data["id"]).failed_checks[0]["problems"]
    assert any("asks for a payment" in p for p in problems)
    assert any("{{first_name}}" in p for p in problems)  # not given: the writer may not be the customer


def test_an_account_flag_stops_the_payment_ask(w, monkeypatch):
    fake = ai(monkeypatch, ACKNOWLEDGMENT.replace("Hello,", "Hi {{first_name}},"), include_payment_link=True)
    w.acc.compliance_profile = {"flags": {"Bankruptcy": True}}
    w.db.commit()
    message = write(w)

    data = ask(w, message.conversation_id).json()

    assert data["source"] == "ai" and data["include_payment_link"] is False
    assert fake.shown()["may_ask_for_payment"] is False
    assert "Account flag: Bankruptcy" in fake.shown()["restrictions"]
    assert fake.shown()["how_to_answer"] == drafts.NO_PAYMENT_ANSWER  # not "offer the ways to pay"


def test_someone_who_may_not_be_the_customer_learns_nothing_about_the_account(w, monkeypatch):
    fake = ai(monkeypatch)
    read_as(monkeypatch, "Wrong Customer / Account")
    message = write(w, text="I am not this person, wrong email.")

    data = ask(w, message.conversation_id).json()

    shown = fake.shown()
    assert shown["account"] == {} and set(shown["variables"]) == {"brand_name"}  # not even the name
    assert shown["may_ask_for_payment"] is False and data["include_payment_link"] is False
    # The fake kept using the balance it was not given: the safe acknowledgment, without the name.
    assert data["source"] == "fallback" and len(fake.calls) == 3
    assert data["body"] == f"Hello,\n\n{SAFE}\n\nKind regards,\nCLIENT X"


def test_values_come_from_the_records(w):
    db = w.db
    w.x.payment_settings = {"allow_partial": True, "min_partial_amount": 25}
    w.acc.ptp_amount, w.acc.ptp_due_date = 300.0, date(2099, 1, 31)
    db.add(PayflowPaymentTransactionModel(
        public_id="txn_1", client_id=w.x.id, account_id=w.acc.id, direction="payment", status="Succeeded",
        amount=250.0, currency_code="CAD", completed_at=datetime(2026, 12, 7, 9, 0, tzinfo=timezone.utc),
    ))  # fmt: skip
    db.add(PayflowPaymentPlanModel(
        public_id="plan_1", client_id=w.x.id, account_id=w.acc.id, status="Active", installments_total=5,
        installment_amount=250.0, frequency="monthly", total_payable=1250.0, amount_paid=250.0,
        start_date=date(2026, 9, 1), next_due_date=date(2026, 12, 1),
    ))  # fmt: skip
    db.commit()
    message = write(w)
    conversation = db.get(Conversation, message.conversation_id)

    values = {name: value for name, (_, value) in draft_values(
        db, w.acc, build_reply_context(db, conversation), "Payment Plan Request").items()}  # fmt: skip

    assert values == {
        "first_name": "Jane", "brand_name": "CLIENT X", "outstanding_balance": "$1,250.00",
        "account_reference": "ACC-7781234", "last_payment_amount": "$250.00",
        "last_payment_date": "December 7, 2026", "promise_amount": "$300.00", "promise_date": "January 31, 2099",
        "instalment_amount": "$250.00", "next_instalment_date": "December 1, 2026",
        "minimum_part_payment": "$25.00",
    }  # fmt: skip
    w.x.payment_settings = {"allow_partial": False}
    db.commit()
    context = build_reply_context(db, conversation)
    assert "minimum_part_payment" not in draft_values(db, w.acc, context, None)
    assert context["payment_options"] == ["pay in full", "set up a payment plan"]


def test_fill_keeps_unknown_variables():
    values = {"first_name": ("name", "Ana")}
    assert fill("Hi {{ first_name }}, {{made_up}}", values) == "Hi Ana, {{made_up}}"


# --------------------------------------------------------------------------- who may ask, and when


def test_a_closed_conversation_gets_no_draft(w, monkeypatch):
    fake = ai(monkeypatch)
    message = write(w)
    w.db.get(Conversation, message.conversation_id).status = CLOSED
    w.db.commit()
    response = ask(w, message.conversation_id)
    assert response.status_code == 409 and response.json()["detail"]["code"] == "conversation_closed"
    assert fake.calls == []


def test_only_agents_who_may_answer_get_a_draft(w, monkeypatch):
    fake = ai(monkeypatch)
    theirs = write(w, account=make_account(w.db, w.y, w.east, "YE-0000002", email="other@mail.example"))
    assert ask(w, theirs.conversation_id).status_code == 404  # another client's conversation
    message = write(w)
    actions = lambda: w.client.get(  # noqa: E731
        f"/payflow/conversations/{message.conversation_id}", headers=w.token
    ).json()["allowed_actions"]
    assert actions()["ai_draft"] is True
    drop_permission(w, "collection_agent", "generate_ai_drafts")
    assert ask(w, message.conversation_id).status_code == 403 and actions()["ai_draft"] is False
    assert actions()["reply"] is True  # answering by hand stays
    drop_permission(w, "collection_agent", "send_customer_responses")
    assert ask(w, message.conversation_id).status_code == 403
    assert fake.calls == [] and w.db.query(AiDraft).count() == 0


def test_when_the_ai_is_down_no_draft_is_saved(w, monkeypatch):
    read_as(monkeypatch, "General Inquiry")
    message = write(w)
    response = ask(w, message.conversation_id)  # the draft AI is off in tests
    assert response.status_code == 502 and response.json()["detail"]["code"] == "service_unavailable"
    assert w.db.query(AiDraft).count() == 0
    w.db.expire_all()
    assert w.db.query(Intent).filter_by(message_id=message.id).one().intent == "General Inquiry"  # kept


def test_a_draft_changes_nothing_else(w, monkeypatch):
    ai(monkeypatch)
    read_as(monkeypatch, "Stop Communication Request")
    message = write(w, text="Stop emailing me.")
    conversation = w.db.get(Conversation, message.conversation_id)

    def state():
        w.db.expire_all()
        account = w.db.get(type(w.acc), w.acc.id)
        return (conversation.status, conversation.version, w.db.query(Message).count(),
                w.db.query(PayflowConversationDraftModel).count(), w.db.query(Job).count(),
                account.collection_status, account.email_consent, account.outstanding_balance)  # fmt: skip

    before = state()
    assert ask(w, message.conversation_id).status_code == 200
    assert state() == before


# --------------------------------------------------------------------------- the checks (segment 4)


TYPED = "Hi {{first_name}},\n\nYour balance is $1,250.00.\n\nKind regards,\n{{brand_name}}"


def test_a_draft_breaking_a_rule_goes_back_with_the_problems(w, monkeypatch):
    fake = ai(monkeypatch, TYPED, DRAFT)
    message = write(w)

    data = ask(w, message.conversation_id).json()

    assert data["source"] == "ai" and "$1,250.00" in data["body"] and len(fake.calls) == 2
    row = w.db.get(AiDraft, data["id"])
    assert row.ai_body == DRAFT
    assert row.failed_checks == [{"body": TYPED, "problems": [
        "It types an amount ('$1,250.00'): use a variable from variables, or leave it out."]}]  # fmt: skip
    fix = fake.calls[1]
    assert fix[:2] == fake.calls[0] and json.loads(fix[2]["content"])["body"] == TYPED
    assert "It types an amount ('$1,250.00')" in fix[3]["content"]


def test_a_draft_that_keeps_breaking_rules_becomes_the_safe_acknowledgment(w, monkeypatch):
    fake = ai(monkeypatch, TYPED, "", TYPED)  # an empty draft counts as a broken one
    message = write(w)

    data = ask(w, message.conversation_id).json()

    assert len(fake.calls) == 3  # the first draft and two fixes
    assert data["source"] == "fallback" and data["include_payment_link"] is False
    assert data["body"] == f"Hi Jane,\n\n{SAFE}\n\nKind regards,\nCLIENT X"
    row = w.db.get(AiDraft, data["id"])
    assert [f["body"] for f in row.failed_checks] == [TYPED, "", TYPED]
    assert row.failed_checks[1]["problems"] == ["The draft has no text."]


def test_the_ai_down_while_fixing_gives_the_safe_acknowledgment(w, monkeypatch):
    from app.core.exceptions import ServiceUnavailableError

    fake = FakeAI({"body": TYPED, "include_payment_link": True}, ServiceUnavailableError("down"))
    monkeypatch.setattr(drafts, "call_llm", fake)
    message = write(w)

    data = ask(w, message.conversation_id).json()

    assert data["source"] == "fallback" and len(fake.calls) == 2
    assert len(w.db.get(AiDraft, data["id"]).failed_checks) == 1


# --------------------------------------------------------------------------- deleting


def test_drafts_go_with_their_account_and_forget_the_agent(w, monkeypatch):
    ai(monkeypatch)
    message = write(w)
    first = ask(w, message.conversation_id).json()
    ask(w, message.conversation_id, note="again", previous_draft_id=first["id"])

    forget_user(w.db, w.agent)
    w.db.commit()
    assert [row.user_id for row in w.db.query(AiDraft)] == [None, None]

    purge_account_replies(w.db, w.acc.id)
    w.db.commit()
    assert w.db.query(AiDraft).count() == 0


# --------------------------------------------------------------------------- review fixes


def test_each_draft_shows_in_the_conversation_activity(w, monkeypatch):
    ai(monkeypatch)
    message = write(w)
    first = ask(w, message.conversation_id).json()
    second = ask(w, message.conversation_id, note="Shorter.", previous_draft_id=first["id"]).json()

    lead = make_user(w.db, "lead@example.com", "supervisor", [w.x], "Lead One")
    items = w.client.get(
        f"/payflow/conversations/{message.conversation_id}/activity", headers=auth(login(w.client, lead))
    ).json()["items"]

    made = [(i["label"], i["actor"], i["reason"]) for i in items if i["action"] == "ai_draft_generated"]
    assert made == [
        ("AI draft generated for the agent", "Agent", first["reference"]),
        ("AI draft generated for the agent", "Agent", second["reference"]),
    ]


def test_an_email_gets_a_limited_number_of_ai_drafts(w, monkeypatch):
    fake = ai(monkeypatch)
    monkeypatch.setattr(drafts, "MAX_DRAFTS_PER_EMAIL", 2)
    message = write(w)
    assert [ask(w, message.conversation_id).status_code for _ in range(2)] == [200, 200]

    response = ask(w, message.conversation_id)

    assert response.status_code == 429 and response.json()["detail"]["code"] == "ai_draft_limit"
    assert w.db.query(AiDraft).count() == 2 and len(fake.calls) == 2  # the AI was not asked
    newer = write(w, text="One more question about my account.")
    assert newer.conversation_id == message.conversation_id
    assert ask(w, newer.conversation_id).status_code == 200  # a new email: new drafts


def test_a_follow_up_draft_knows_the_email_was_answered(w, monkeypatch):
    fake = ai(monkeypatch)
    message = write(w)
    w.db.add(
        Message(
            conversation_id=message.conversation_id, kind="agent", direction="outbound",
            subject="Re: Payment reminder", text="Yes Jane, you can.", send_status="sent",
            at=message.at + timedelta(minutes=5),
        )
    )  # fmt: skip
    w.db.commit()

    assert ask(w, message.conversation_id).status_code == 200
    assert [m["text"] for m in fake.shown()["our_answers_since"]] == ["Yes [customer name], you can."]
