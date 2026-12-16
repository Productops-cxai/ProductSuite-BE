"""Every customer email carries its own Reply-To address."""

import base64
import logging
import re
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.core.config import settings
from app.infrastructure.database.models import PayflowCommunicationModel, PayflowReplyAddressModel
from app.infrastructure.email import collection_provider
from app.infrastructure.email.collection_provider import EmailAttachment, send_collection_email
from app.infrastructure.email.service import send_email
from app.modules.payflow.services.communication_service import PayflowCommunicationService
from app.modules.payflow.services.replies import addresses
from app.modules.payflow.services.replies.addresses import find_token, reply_to_for
from tests.replies_support import make_user, reply_world, sent_emails, verified_endpoint  # noqa: F401

HOST = "reply.payflow.example"
ADDRESS = re.compile(rf"^r-[a-z0-9]{{26}}@{re.escape(HOST)}$")


@pytest.fixture()
def w(reply_world, monkeypatch, sent_emails):  # noqa: F811
    monkeypatch.setattr(settings, "SENDGRID_API_KEY", "platform-key")
    monkeypatch.setattr(settings, "SENDGRID_FROM_EMAIL", "no-reply@payflow.example")
    monkeypatch.setattr(settings, "INBOUND_REPLY_DOMAIN", HOST)
    reply_world.sent = sent_emails
    reply_world.ops = make_user(reply_world.db, "opsadmin@example.com", "operations_admin")
    with patch.object(
        PayflowCommunicationService, "evaluate_send_eligibility", return_value={"ok": True}
    ):
        yield reply_world


def manual(w, **extra):
    return PayflowCommunicationService(w.db).send_manual_email(
        w.ops, w.acc_north, subject="About your account", body="Hello", **extra
    )


def test_workflow_and_manual_emails_carry_reply_to(w):
    verified_endpoint(w.db, None, HOST)
    PayflowCommunicationService(w.db).send_workflow_step(
        account=w.acc_north,
        strategy=SimpleNamespace(id=None, name="Reminders"),
        channel="Email",
        purpose="Payment Reminder",
        subject="Reminder",
        body="Hello",
        client_id=w.x.id,
    )
    manual(w, purpose="General")
    first, second = (mail["reply_to"] for mail in w.sent)
    assert ADDRESS.match(first) and ADDRESS.match(second) and first != second
    rows = w.db.query(PayflowReplyAddressModel).order_by(PayflowReplyAddressModel.id).all()
    comms = w.db.query(PayflowCommunicationModel).order_by(PayflowCommunicationModel.id).all()
    assert [r.communication_id for r in rows] == [c.id for c in comms]
    assert {(r.client_id, r.account_id) for r in rows} == {(w.x.id, w.acc_north.id)}
    assert find_token([first]) == rows[0].token


def test_resend_gets_its_own_token(w):
    verified_endpoint(w.db, None, HOST)
    w.sent.fail = True
    failed = manual(w)
    w.sent.fail = False
    PayflowCommunicationService(w.db).resend_failed_communication(
        w.ops, failed["communication_id"]
    )
    tokens = {r.token: r.communication_id for r in w.db.query(PayflowReplyAddressModel)}
    assert len(tokens) == 2
    assert tokens[find_token([w.sent[0]["reply_to"]])] != failed["communication_id"]


def test_address_is_reused_for_the_same_email_or_conversation(w):
    verified_endpoint(w.db, None, HOST)
    ask = lambda **kw: reply_to_for(w.db, client=w.x, account=w.acc_north, **kw)  # noqa: E731
    assert ask(communication_id=5) == ask(communication_id=5)
    assert ask(conversation_id=5) == ask(conversation_id=5) != ask(communication_id=5)


def test_find_token_ignores_case_and_display_name():
    token = "a1" * 13
    for address in (
        f"r-{token}@{HOST}",
        f"R-{token.upper()}@Reply.PayFlow.Example",
        f'"CLIENT X" <r-{token}@{HOST}>',
    ):
        assert find_token(["someone@example.com", address]) == token
    for address in ("r-short@x.example", f"xr-{token}@{HOST}", f"r-{token}a@{HOST}", ""):
        assert find_token([address]) is None


def test_no_endpoint_sends_without_reply_to_and_warns(w, caplog):
    with caplog.at_level(logging.WARNING, logger="app.payflow.replies"):
        manual(w)
    assert len(w.sent) == 1 and w.sent[0]["reply_to"] is None
    (record,) = [r for r in caplog.records if r.name.startswith("app.payflow.replies")]
    assert "@" not in record.getMessage()


def test_token_failure_never_stops_the_email(w):
    verified_endpoint(w.db, None, HOST)
    with patch.object(addresses, "random_token", side_effect=RuntimeError("no luck")):
        result = manual(w)
    assert w.sent[0]["reply_to"] is None
    assert w.db.get(PayflowCommunicationModel, result["communication_id"]).status == "Sent"


def test_activation_email_has_no_reply_to(w):
    verified_endpoint(w.db, None, HOST)
    send_email(
        w.db, to_email="new@example.com", subject="Hi", body="Hi", email_type="activation"
    )
    assert w.sent[0]["reply_to"] is None


FILE = EmailAttachment(filename="plan.pdf", content_type="application/pdf", content=b"%PDF-1")
EXTRAS = dict(
    reply_to="r-x@reply.example",
    headers={"In-Reply-To": "<a@b>", "Auto-Submitted": "auto-replied"},
    attachments=[FILE],
    list_unsubscribe_url="https://example.com/u",
)
MESSAGE = dict(to_email="jane@example.com", subject="Re: Hi", body="Hello")


def test_attachments_and_headers_reach_sendgrid(reply_world, monkeypatch):  # noqa: F811
    posted = {}

    class FakeClient:
        def __init__(self, **_):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def post(self, url, headers, json):
            posted.update(json)
            return SimpleNamespace(status_code=202, headers={"X-Message-Id": "m1"}, text="")

    monkeypatch.setattr(collection_provider.httpx, "Client", FakeClient)
    send_collection_email(reply_world.db, api_key="k", **MESSAGE, **EXTRAS)
    assert posted["reply_to"] == {"email": "r-x@reply.example"}
    assert posted["headers"]["In-Reply-To"] == "<a@b>"
    assert posted["headers"]["List-Unsubscribe"] == "<https://example.com/u>"
    (file,) = posted["attachments"]
    assert base64.b64decode(file["content"]) == b"%PDF-1"
    assert (file["filename"], file["type"]) == ("plan.pdf", "application/pdf")


def test_attachments_and_headers_reach_smtp(reply_world, monkeypatch):  # noqa: F811
    sent = []

    class FakeSMTP:
        def __init__(self, *_, **__):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def starttls(self):
            pass

        def login(self, *_):
            pass

        def send_message(self, message):
            sent.append(message)

    monkeypatch.setattr(settings, "SENDGRID_API_KEY", "")
    monkeypatch.setattr(settings, "SMTP_HOST", "smtp.example")
    monkeypatch.setattr(collection_provider.smtplib, "SMTP", FakeSMTP)
    send_collection_email(reply_world.db, **MESSAGE, **EXTRAS)
    (message,) = sent
    assert message["Reply-To"] == "r-x@reply.example"
    assert message["Auto-Submitted"] == "auto-replied"
    (file,) = message.iter_attachments()
    assert (file.get_filename(), file.get_content()) == ("plan.pdf", b"%PDF-1")


@pytest.mark.parametrize("email_type", ["conversation_reply", "conversation_ack"])
def test_conversation_email_has_no_balance_or_pay_button(w, email_type):
    send_collection_email(
        w.db,
        **MESSAGE | {"body": "Pay at https://pay.example/pay/abc"},
        email_type=email_type,
        html_body='<p>Pay <a href="https://pay.example/pay/abc">here</a></p>',
        balance=500.0,
    )
    (mail,) = w.sent
    assert "Outstanding Balance" not in mail["html_body"] and "Pay Now" not in mail["html_body"]
    assert '<a href="https://pay.example/pay/abc">here</a>' in mail["html_body"]
    assert mail["plain_body"] == "Pay at https://pay.example/pay/abc"
