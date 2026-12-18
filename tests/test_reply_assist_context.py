"""PAYFLOW-286 segment 1: what the AI may know about a customer reply, with the customer's identity hidden.

All names, addresses and numbers here are made up.
"""

import json
from datetime import date, datetime, timedelta, timezone

import pytest

from app.core.exceptions import NotFoundError
from app.infrastructure.database.models import (
    PayflowCommunicationModel,
    PayflowConversationMessageModel as Message,
    PayflowConversationModel as Conversation,
    PayflowPaymentPlanInstallmentModel,
    PayflowPaymentPlanModel,
    PayflowPaymentTransactionModel,
    PayflowWorkflowHoldModel,
)
from app.modules.payflow.services.reply_assist.context import build_reply_context
from app.modules.payflow.services.reply_assist.privacy import mask
from tests.replies_support import (  # noqa: F401
    make_account,
    receive,
    reply_world,
    verified_endpoint,
)

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)


@pytest.fixture()
def w(reply_world):  # noqa: F811
    reply_world.acc = make_account(
        reply_world.db,
        reply_world.x,
        reply_world.north,
        "ACC-7781234",
        customer_name="Jane Q Doe",
        customer_first_name="Jane",
        customer_last_name="Doe",
        case_reference="CASE-55120",
        email="jane.doe@mail.example",
        phone_mobile="+14165550199",
        address_line1="12 Maple Street",
        postal_code="M5V 2T6",
        date_of_birth=date(1980, 4, 2),
        outstanding_balance=1250.0,
        original_balance=1500.0,
        recovered_balance=250.0,
        days_past_due=45,
    )
    return reply_world


def conversation(w, *, original_communication_id=None) -> Conversation:
    row = Conversation(
        code="CR-TEST1",
        client_id=w.x.id,
        account_id=w.acc.id,
        customer_email=w.acc.email,
        subject="Re: Payment reminder",
        original_communication_id=original_communication_id,
        status="Awaiting Agent Reply",
        last_activity_at=NOW,
    )
    w.db.add(row)
    w.db.commit()
    return row


def message(w, row, kind, text, *, minutes=0, new_text=None, send_status=None) -> Message:
    item = Message(
        conversation_id=row.id,
        kind=kind,
        direction="inbound" if kind in {"customer", "auto_reply"} else "outbound",
        subject="Re: Payment reminder",
        text=text,
        new_text=new_text,
        send_status=send_status or ("received" if kind in {"customer", "auto_reply"} else "sent"),
        at=NOW + timedelta(minutes=minutes),
    )
    w.db.add(item)
    w.db.commit()
    return item


# --------------------------------------------------------------------------- masking


def test_mask_hides_what_payflow_knows_about_the_customer(w):
    text = (
        "Hi, this is JANE DOE (jane doe for short). My account ACC-7781234, case CASE-55120. "
        "Write to jane.doe@mail.example or call +14165550199. I live at 12 Maple Street, M5V 2T6, "
        "born 1980-04-02. Thanks, Jane"
    )
    masked = mask(text, w.acc)
    for secret in ("Jane", "JANE", "jane", "Doe", "ACC-7781234", "CASE-55120", "mail.example",
                   "4165550199", "Maple", "M5V", "1980-04-02"):  # fmt: skip
        assert secret not in masked, secret
    assert "[customer name]" in masked and "[account number]" in masked and "[email]" in masked
    assert "[number]" in masked and "[address]" in masked and "[date of birth]" in masked


def test_mask_hides_other_emails_links_and_long_numbers(w):
    text = (
        "My wife's email is someone.else@other.example. I tried https://pay.example/p/tok_SECRET123 "
        "and www.example.org. Call (416) 555-0123 or 416.555.0123. Card 4242 4242 4242 4242."
    )
    masked = mask(text, w.acc)
    assert "other.example" not in masked and "tok_SECRET123" not in masked and "example.org" not in masked
    assert "555" not in masked and "4242" not in masked
    assert masked.count("[link]") == 2 and masked.count("[number]") == 3 and "[email]" in masked


def test_mask_keeps_amounts_dates_and_short_numbers(w):
    text = "I paid $1,250.00 and 12450.00 on 2026-11-15 (or 15/11/2026). I can do 3 payments of 500."
    assert mask(text, w.acc) == text


def test_mask_without_an_account_still_hides_patterns():
    assert mask("mail me at a.b@c.example", None) == "mail me at [email]"
    assert mask(None, None) == "" and mask("", None) == ""


def test_a_name_that_is_also_a_word_is_hidden_too(w):
    w.acc.customer_first_name = "Will"
    assert mask("I will pay, Will", w.acc) == "I [customer name] pay, [customer name]"


def test_a_label_put_in_is_never_masked_again(w):
    # Name words that are also words of the labels ("[customer name]", "[link]", "[account number]").
    w.acc.customer_name, w.acc.customer_first_name, w.acc.customer_last_name = "Customer Name Link", None, None
    w.acc.account_reference = "Account"
    text = "Customer Name Link here, see https://pay.example/x?name=Link, account Account."
    assert mask(text, w.acc) == "[customer name] here, see [link] [account number] [account number]."


# --------------------------------------------------------------------------- context


def test_context_has_the_conversation_masked_oldest_first(w):
    comm = PayflowCommunicationModel(
        code="COM-9", client_id=w.x.id, account_id=w.acc.id, channel="Email", purpose="Payment Reminder",
        status="Sent", subject="Your balance, Jane",
        body_lines=["Hi Jane,", "Pay here: https://pay.example/p/tok_SECRET999"], sent_at=NOW - timedelta(days=2),
    )  # fmt: skip
    w.db.add(comm)
    w.db.commit()
    row = conversation(w, original_communication_id=comm.id)
    message(w, row, "customer", "Can I pay later?\n> quoted reminder", new_text="Can I pay later?")
    message(w, row, "ack", "We received your message.", minutes=1)
    message(w, row, "auto_reply", "I am out of office", minutes=2)
    message(w, row, "agent", "Hi Jane, yes you can.", minutes=3)
    message(w, row, "agent", "Lost answer", minutes=4, send_status="failed")
    latest = message(w, row, "customer", "Thanks. I am Jane Doe, ACC-7781234.", minutes=5)

    context = build_reply_context(w.db, row)

    assert context["customer_message"]["id"] == latest.id
    assert context["customer_message"]["text"] == "Thanks. I am [customer name], [account number]."
    assert [(m["from"], m["text"]) for m in context["conversation"]] == [
        ("Customer", "Can I pay later?"),  # without the quoted history
        ("Automatic acknowledgment", "We received your message."),
        ("Agent", "Hi [customer name], yes you can."),
    ]
    assert context["original_email"] == {
        "purpose": "Payment Reminder",
        "sent_at": context["original_email"]["sent_at"],
        "subject": "Your balance, [customer name]",
        "text": "Hi [customer name],\nPay here: [link]",
    }
    everything = json.dumps(context)
    for secret in ("Jane", "Doe", "ACC-7781234", "jane.doe", "tok_SECRET", "4165550199", "Maple"):
        assert secret not in everything, secret


def test_context_for_an_earlier_email_leaves_later_messages_out(w):
    row = conversation(w)
    first = message(w, row, "customer", "First question")
    message(w, row, "agent", "First answer", minutes=1)
    message(w, row, "customer", "Second question", minutes=2)
    context = build_reply_context(w.db, row, message=first)
    assert context["customer_message"]["text"] == "First question"
    assert context["conversation"] == []


def test_answers_sent_after_the_email_are_given_apart(w):
    row = conversation(w)
    message(w, row, "customer", "Can I pay in instalments?")
    message(w, row, "ack", "We received your message.", minutes=1)
    message(w, row, "agent", "Yes Jane, use the payment link.", minutes=2)
    message(w, row, "agent", "Not delivered", minutes=3, send_status="failed")
    context = build_reply_context(w.db, row)
    assert context["conversation"] == []
    # So a new draft does not say again what the agent already answered (masked like everything else).
    assert [(m["from"], m["text"]) for m in context["answers_since"]] == [
        ("Agent", "Yes [customer name], use the payment link.")
    ]


def test_context_keeps_only_the_latest_messages(w):
    row = conversation(w)
    for i in range(14):
        message(w, row, "customer" if i % 2 == 0 else "agent", f"Message {i}", minutes=i)
    context = build_reply_context(w.db, row)
    assert context["customer_message"]["text"] == "Message 12"
    # The 10 messages before it; the agent's later answer (Message 13) is not part of it.
    assert [m["text"] for m in context["conversation"]] == [f"Message {i}" for i in range(2, 12)]


def test_no_customer_email_to_answer(w):
    row = conversation(w)
    message(w, row, "agent", "Hello")
    with pytest.raises(NotFoundError):
        build_reply_context(w.db, row)


def test_facts_come_from_payflow_records(w):
    db = w.db
    db.add(
        PayflowPaymentTransactionModel(
            public_id="txn_1", client_id=w.x.id, account_id=w.acc.id, direction="payment", status="Succeeded",
            amount=250.0, currency_code="CAD", completed_at=NOW - timedelta(days=3),
        )  # fmt: skip
    )
    w.acc.currency_code = "CAD"
    w.acc.ptp_amount, w.acc.ptp_due_date = 300.0, date(2099, 1, 31)
    db.commit()
    row = conversation(w)
    message(w, row, "customer", "Hello")

    facts = build_reply_context(db, row)["account"]

    assert facts["currency"] == "CAD"
    assert (facts["outstanding_balance"], facts["original_balance"], facts["paid_so_far"]) == (1250.0, 1500.0, 250.0)
    assert facts["days_past_due"] == 45 and facts["collection_status"] == "Active"
    assert facts["payment_status"] == "Partial Payment"
    assert facts["last_payment"]["amount"] == 250.0
    assert facts["promise_to_pay"] == {"amount": 300.0, "date": "2099-01-31", "status": "Created"}
    assert facts["payment_plan"] is None
    for name in ("Jane", "ACC-7781234", "mail.example"):
        assert name not in json.dumps(facts)


def test_last_payment_prefers_payflow_over_the_clients_file(w):
    w.acc.last_payment_amount, w.acc.last_payment_date = 99.0, date(2026, 1, 1)
    w.db.commit()
    row = conversation(w)
    message(w, row, "customer", "Hello")
    assert build_reply_context(w.db, row)["account"]["last_payment"] == {"amount": 99.0, "date": "2026-01-01"}
    w.db.add(
        PayflowPaymentTransactionModel(
            public_id="txn_2", client_id=w.x.id, account_id=w.acc.id, direction="payment", status="Succeeded",
            amount=250.0, currency_code="USD", completed_at=NOW,
        )  # fmt: skip
    )
    w.db.commit()
    assert build_reply_context(w.db, row)["account"]["last_payment"]["amount"] == 250.0


def test_a_promise_is_kept_only_when_the_clients_file_says_so(w):
    # The shared status calls any payment before the due date "Kept", even one made before the promise.
    w.acc.ptp_amount, w.acc.ptp_due_date = 300.0, date(2099, 1, 31)
    w.acc.last_payment_amount, w.acc.last_payment_date = 99.0, date(2026, 1, 1)
    w.db.commit()
    row = conversation(w)
    message(w, row, "customer", "Hello")
    assert build_reply_context(w.db, row)["account"]["promise_to_pay"]["status"] == "Not confirmed"
    w.acc.last_payment_is_ptp = True
    w.db.commit()
    assert build_reply_context(w.db, row)["account"]["promise_to_pay"]["status"] == "Kept"


def test_what_the_customer_claims_is_not_a_fact(w):
    w.acc.recovered_balance, w.acc.original_balance = 0.0, 1250.0  # nothing paid yet
    w.db.commit()
    row = conversation(w)
    message(w, row, "customer", "I already paid all of it last week.")
    facts = build_reply_context(w.db, row)["account"]
    assert facts["payment_status"] == "Unpaid" and facts["last_payment"] is None
    assert facts["outstanding_balance"] == 1250.0


def test_payment_plan_with_a_missed_instalment(w):
    db = w.db
    plan = PayflowPaymentPlanModel(
        public_id="plan_1", client_id=w.x.id, account_id=w.acc.id, status="Active", installments_total=5,
        installment_amount=250.0, frequency="monthly", total_payable=1250.0, amount_paid=250.0,
        start_date=date(2026, 9, 1), next_due_date=date(2026, 12, 1),
    )  # fmt: skip
    db.add(plan)
    db.flush()
    db.add_all([
        PayflowPaymentPlanInstallmentModel(plan_id=plan.id, sequence=1, amount=250.0, due_date=date(2026, 10, 1),
                                           status="Paid"),
        PayflowPaymentPlanInstallmentModel(plan_id=plan.id, sequence=2, amount=250.0, due_date=date(2026, 11, 1),
                                           status="Overdue"),
    ])  # fmt: skip
    w.acc.collection_status = "Payment Plan"
    db.commit()
    row = conversation(w)
    message(w, row, "customer", "I missed one, sorry")

    facts = build_reply_context(db, row)["account"]

    assert facts["payment_status"] == "Unpaid"  # behind on the plan
    assert facts["payment_plan"] == {
        "status": "Active", "instalment_amount": 250.0, "frequency": "monthly", "instalments_total": 5,
        "amount_paid": 250.0, "next_due_date": "2026-12-01", "missed_instalments": 1,
    }  # fmt: skip


def test_payment_options_follow_the_client_settings(w):
    row = conversation(w)
    message(w, row, "customer", "Can I pay monthly?")
    assert build_reply_context(w.db, row)["payment_options"] == [
        "pay in full", "pay part now", "set up a payment plan",
    ]  # fmt: skip
    w.x.payment_settings = {"allow_payment_plan": False, "allow_partial": False}
    w.db.commit()
    assert build_reply_context(w.db, row)["payment_options"] == ["pay in full"]


def test_restrictions_and_brand_name(w):
    w.acc.compliance_profile = {"flags": {"Legal Representation": True, "Hardship": False, "Disputed Debt": True}}
    w.acc.email_consent = False
    w.x.brand_name = "Maple Energy"
    w.db.add(
        PayflowWorkflowHoldModel(
            account_id=w.acc.id, client_id=w.x.id, reason="Balance Dispute", remarks="Jane says she paid",
            held_at=NOW,
        )  # fmt: skip
    )
    w.db.commit()
    row = conversation(w)
    message(w, row, "customer", "Talk to my lawyer")

    context = build_reply_context(w.db, row)

    assert context["restrictions"] == [
        "Account flag: Legal Representation",
        "Account flag: Disputed Debt",
        "Customer opted out of email",
        "Automated messages are on hold: Balance Dispute",
    ]
    assert "Jane" not in json.dumps(context["restrictions"])  # a hold's remarks are free text: left out
    assert context["brand_name"] == "Maple Energy"
    assert context["required_wording"] == []


def test_context_from_an_email_received_the_real_way(w, monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "INBOUND_REPLY_DOMAIN", "reply.payflow.example")
    w.payflow = verified_endpoint(w.db, None, "reply.payflow.example")
    receive(w, from_email=w.acc.email, text="Hello, Jane Doe here. My card 4242 4242 4242 4242 failed.")

    row = w.db.query(Conversation).one()
    context = build_reply_context(w.db, row)

    assert context["customer_message"]["text"] == "Hello, [customer name] here. My card [number] failed."
    assert context["conversation"] == [] and context["original_email"] is None
