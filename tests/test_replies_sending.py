"""An agent's answer: sent once, shown truthfully, and settled by what really happened."""

import json
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import httpx
import pytest
from sqlalchemy.orm import sessionmaker

from app.infrastructure.database.models import (
    PayflowAccountSenderOverrideModel,
    PayflowClientSenderIdentityModel,
    PayflowCommunicationModel,
    PayflowComplianceEventModel,
    PayflowConversationAttachmentModel as Attachment,
    PayflowConversationAuditModel as Audit,
    PayflowConversationDraftModel as Draft,
    PayflowConversationMessageModel as Message,
    PayflowConversationModel as Conversation,
    PayflowEmailUnsubscribeEventModel,
    PayflowPaymentLinkModel,
)
from app.infrastructure.email import collection_provider
from app.modules.payflow.services.replies.sending import ReplySendService
from app.modules.payflow.services.replies.state import ConversationState
from tests.replies_support import (  # noqa: F401
    auth,
    login,
    make_first_party,
    make_user,
    receive,
    reply_world,
    sent_emails,
    verified_endpoint,
)

API = "/payflow/conversations"


@pytest.fixture()
def w(client, reply_world, sent_emails, monkeypatch):  # noqa: F811
    from app.core.config import settings

    monkeypatch.setattr(settings, "INBOUND_REPLY_DOMAIN", "reply.payflow.example")
    monkeypatch.setattr(settings, "SENDGRID_API_KEY", "platform-key")
    monkeypatch.setattr(settings, "SENDGRID_FROM_EMAIL", "collections@payflow.example")
    world = reply_world
    world.http, world.sent = client, sent_emails
    world.payflow = verified_endpoint(world.db, None, "reply.payflow.example")
    world.agent = make_user(world.db, "agent@example.com", "collection_agent", [world.x], "Agent One")
    world.agent2 = make_user(world.db, "agent2@example.com", "collection_agent", [world.x], "Agent Two")
    world.tokens, world.keys = {}, 0
    return world


def call(w, user, method, path, **kwargs):
    if user.id not in w.tokens:
        w.tokens[user.id] = login(w.http, user)
    return getattr(w.http, method)(API + path, headers=auth(w.tokens[user.id]), **kwargs)


def conv(w, account=None, **email) -> Conversation:
    account = account or w.acc_north
    email.setdefault("from_email", account.email)
    return w.db.get(Conversation, receive(w, **email).conversation_id)


def reply(w, row, user=None, **values):
    w.keys += 1
    body = {
        "subject": "Re: Payment reminder", "body": "We **checked** it.", "expected_version": row.version,
        "idempotency_key": f"key-{w.keys}", **values,
    }  # fmt: skip
    response = call(w, user or w.agent, "post", f"/{row.id}/reply", json=body)
    w.db.expire_all()
    return response


def code(response):
    return response.status_code, response.json()["detail"]["code"]


def last(w) -> Message:
    return w.db.query(Message).filter_by(kind="agent").order_by(Message.id.desc()).first()


def no_answer(w, monkeypatch):
    """SendGrid got the request, but its answer never came."""
    from tests import replies_support  # noqa: F401

    def send(**kwargs):
        w.sent.append(kwargs)
        return False, f"{collection_provider.NO_ANSWER}: timed out", None

    monkeypatch.setattr(collection_provider, "_send_via_sendgrid", send)


def event(w, message, name, reason=None):
    ReplySendService(w.db).apply_delivery_event(message.id, name, reason)
    w.db.commit()
    w.db.expire_all()


def test_accepted_reply_updates_everything(w):
    row = conv(w, message_id="<cust-1@mail.example>")
    call(w, w.agent, "post", f"/{row.id}/draft", json={"subject": "Re", "body": "Half"})
    file = call(w, w.agent, "post", f"/{row.id}/attachments", files={"file": ("a.txt", b"hello")})
    response = reply(w, row, attachment_ids=[file.json()["id"]])
    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["message"]["send_status"], body["message"]["agent_name"]) == ("sent", "Agent One")
    assert body["message"]["attachments"][0]["file_name"] == "a.txt"
    assert (body["conversation"]["status"], body["conversation"]["version"]) == ("Agent Replied", 2)
    assert body["conversation"]["last_agent_reply"]["user_name"] == "Agent One"
    (email,) = w.sent
    assert (email["to_email"], email["from_email"]) == (row.customer_email, "collections@payflow.example")
    assert email["plain_body"] == "We checked it." and "<strong>checked</strong>" in email["html_body"]
    assert email["custom_args"] == {"conversation_message_id": str(last(w).id)}
    assert email["reply_to"].endswith("@reply.payflow.example")
    assert email["headers"]["In-Reply-To"] == "<cust-1@mail.example>"
    assert "<cust-1@mail.example>" in email["headers"]["References"]
    assert email["headers"]["Message-ID"] == last(w).message_id
    assert [(a.filename, a.content) for a in email["attachments"]] == [("a.txt", b"hello")]
    message = last(w)
    assert message.agent_user_id == w.agent.id and message.dispatched_at
    assert (message.provider_message_id, message.response_minutes) == ("provider-1", 0)
    assert w.db.query(Draft).count() == 0
    stored = w.db.query(Attachment).one()
    assert (stored.message_id, stored.draft_id) == (message.id, None)
    audit = w.db.query(Audit).filter_by(action="agent_reply_sent").one()
    assert audit.actor_name == "Agent One"


def test_customer_answers_the_agents_email(w):
    row = conv(w)
    reply(w, row)
    again = receive(w, to=w.sent[0]["reply_to"], from_email=w.acc_north.email, text="Thanks")
    w.db.expire_all()
    assert again.conversation_id == row.id and again.match_method == "token"
    assert (row.status, row.version) == ("Awaiting Agent Reply", 3)


def test_old_version_409_and_draft_kept(w):
    row = conv(w)
    call(w, w.agent, "post", f"/{row.id}/draft", json={"subject": "Re", "body": "Mine"})
    assert reply(w, row, w.agent2).status_code == 200
    stale = reply(w, row, expected_version=1)
    assert code(stale) == (409, "conversation_changed")
    (detail,) = stale.json()["detail"]["errors"]
    assert detail["current_version"] == 2 and detail["last_agent_reply"]["user_name"] == "Agent Two"
    assert len(w.sent) == 1
    assert call(w, w.agent, "get", f"/{row.id}/draft").json()["body"] == "Mine"


def test_same_idempotency_key_sends_once(w):
    row = conv(w)
    first = reply(w, row, idempotency_key="same", expected_version=1)
    second = reply(w, row, idempotency_key="same", expected_version=1)
    assert first.status_code == second.status_code == 200
    assert first.json()["message"] == second.json()["message"]
    assert len(w.sent) == 1


def test_second_send_while_sending_409(w):
    row = conv(w)
    answers = []

    def during(**kwargs):
        answers.append(reply(w, row, w.agent2, expected_version=1))
        w.sent.append(kwargs)
        return True, None, "provider-1"

    with patch.object(collection_provider, "_send_via_sendgrid", during):
        assert reply(w, row).status_code == 200
    assert code(answers[0]) == (409, "reply_in_progress")
    assert len(w.sent) == 1 and row.status == "Agent Replied"


def test_provider_refusal_keeps_status_and_draft(w):
    row = conv(w)
    w.sent.fail = True
    w.sent.error = "sendgrid_http_400: jane@example.com refused"
    refused = reply(w, row, body="My text", idempotency_key="one")
    assert code(refused) == (502, "reply_not_sent")
    assert (row.status, row.version) == ("Awaiting Agent Reply", 1)
    assert (last(w).send_status, bool(last(w).failure_reason)) == ("failed", True)
    draft = call(w, w.agent, "get", f"/{row.id}/draft").json()
    assert draft["body"] == "My text"  # kept, also when it was never saved as a draft
    audit = w.db.query(Audit).filter_by(action="agent_reply_failed").one()
    assert "jane@" not in f"{audit.reason} {audit.details}"
    w.sent.fail = False
    assert code(reply(w, row, idempotency_key="one")) == (502, "reply_not_sent")  # the same request
    assert reply(w, row, body="My text").status_code == 200


def test_refused_second_answer_does_not_undo_the_first(w):
    row = conv(w)
    reply(w, row)
    w.sent.fail = True
    assert code(reply(w, row)) == (502, "reply_not_sent")
    assert row.status == "Agent Replied"


def test_refused_files_stay_in_the_draft(w):
    row = conv(w)
    file = call(w, w.agent, "post", f"/{row.id}/attachments", files={"file": ("a.txt", b"hello")})
    w.sent.fail = True
    reply(w, row, attachment_ids=[file.json()["id"]])
    draft = call(w, w.agent, "get", f"/{row.id}/draft").json()
    assert [f["file_name"] for f in draft["attachments"]] == ["a.txt"]
    assert call(w, w.agent2, "get", f"/{row.id}/attachments/{file.json()['id']}").status_code == 404
    theirs = reply(w, row, w.agent2, attachment_ids=[file.json()["id"]])
    assert code(theirs) == (404, "not_found")


def test_timeout_is_unconfirmed_not_resent(w, monkeypatch):
    row = conv(w)
    no_answer(w, monkeypatch)
    response = reply(w, row)
    assert response.status_code == 200
    assert response.json()["message"]["send_status"] == "unconfirmed"
    assert (row.status, row.version, len(w.sent)) == ("Awaiting Agent Reply", 1, 1)


@pytest.mark.parametrize(
    ("error", "unknown"),
    [
        (httpx.ConnectError("no route"), False), (httpx.ConnectTimeout("slow"), False),
        (httpx.ReadTimeout("slow"), True), (httpx.RemoteProtocolError("closed"), True),
    ],
)  # fmt: skip
def test_no_answer_is_told_apart_from_not_reached(monkeypatch, error, unknown):
    class Client:
        def __init__(self, **_):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def post(self, *_, **__):
            raise error

    monkeypatch.setattr(collection_provider.httpx, "Client", Client)
    ok, text, _ = collection_provider._send_via_sendgrid(
        to_email="jane@example.com", subject="s", plain_body="p", html_body="h",
        from_email="a@b.example", from_name="A", custom_args=None, api_key="k",
    )  # fmt: skip
    assert not ok and collection_provider.outcome_unknown(text) is unknown


def stuck(w, row, minutes):
    """The process died after saving the message and before SendGrid's answer was stored."""
    with patch(
        "app.modules.payflow.services.replies.sending.send_collection_email",
        side_effect=KeyboardInterrupt,
    ):
        with pytest.raises(KeyboardInterrupt):
            ReplySendService(w.db).send(
                w.agent, row.id, subject="Re", body="Hi", sender_identity_id=None,
                attachment_ids=[], include_payment_link=False, expected_version=row.version,
                idempotency_key="crash",
            )  # fmt: skip
    w.db.rollback()
    message = last(w)
    message.dispatched_at = datetime.now(timezone.utc) - timedelta(minutes=minutes)
    w.db.commit()
    return message


def test_crash_after_commit_becomes_unconfirmed_after_10_minutes(w):
    row = conv(w)
    message = stuck(w, row, 9)
    assert message.send_status == "sending"
    assert ReplySendService(w.db).mark_stuck() == 0
    message.dispatched_at -= timedelta(minutes=2)
    w.db.commit()
    assert ReplySendService(w.db).mark_stuck() == 1
    w.db.expire_all()
    assert (message.send_status, row.status) == ("unconfirmed", "Awaiting Agent Reply")


def test_unconfirmed_blocks_second_reply_until_settled(w, monkeypatch):
    row = conv(w)
    no_answer(w, monkeypatch)
    reply(w, row)
    blocked = reply(w, row, w.agent2)
    assert code(blocked) == (409, "reply_unconfirmed")
    path = f"/{row.id}/messages/{last(w).id}/confirm"
    assert call(w, w.agent2, "post", path, json={"outcome": "maybe"}).status_code == 422
    settled = call(w, w.agent2, "post", path, json={"outcome": "sent"})
    assert settled.status_code == 200, settled.text
    w.db.expire_all()
    assert (row.status, row.version, last(w).send_status) == ("Agent Replied", 2, "sent")
    assert w.db.query(Draft).count() == 0
    assert w.db.query(Audit).filter_by(action="agent_reply_confirmed").one().actor_name == "Agent Two"
    assert code(call(w, w.agent2, "post", path, json={"outcome": "sent"})) == (409, "already_settled")


def test_confirm_not_sent_frees_the_conversation(w, monkeypatch):
    row = conv(w)
    with monkeypatch.context() as patched:
        no_answer(w, patched)
        reply(w, row)
    path = f"/{row.id}/messages/{last(w).id}/confirm"
    assert call(w, w.agent, "post", path, json={"outcome": "not_sent"}).status_code == 200
    w.db.expire_all()
    assert (row.status, last(w).send_status) == ("Awaiting Agent Reply", "failed")
    assert w.db.query(Draft).count() == 1
    assert reply(w, row).status_code == 200


def test_delivered_event_settles_unconfirmed(w, monkeypatch):
    row = conv(w)
    no_answer(w, monkeypatch)
    reply(w, row)
    event(w, last(w), "delivered")
    assert (row.status, row.version, last(w).send_status) == ("Agent Replied", 2, "sent")
    event(w, last(w), "delivered")  # SendGrid repeats events
    assert row.version == 2


def test_bounce_of_latest_reply_returns_to_awaiting(w):
    row = conv(w)
    reply(w, row)
    event(w, last(w), "bounce", "550 mailbox full")
    assert row.status == "Awaiting Agent Reply"
    assert (last(w).send_status, last(w).failure_reason) == ("failed", "550 mailbox full")
    assert row.pending_since is not None
    items = call(w, w.agent, "get", f"/{row.id}/messages").json()["items"]
    assert items[-1]["failure_reason"] == "550 mailbox full"


def test_bounce_of_older_reply_only_marks_that_message(w):
    row = conv(w)
    reply(w, row)
    first = last(w)
    reply(w, row)
    event(w, first, "dropped", "x")
    assert (row.status, first.send_status, last(w).send_status) == ("Agent Replied", "failed", "sent")
    event(w, last(w), "bounce", "x")
    assert row.status == "Awaiting Agent Reply"


def test_spam_report_follows_existing_sender_failover(w, monkeypatch):
    primary = make_first_party(w.db, w.x, monkeypatch)
    second = PayflowClientSenderIdentityModel(
        client_id=w.x.id, email="billing@client-x.example", domain="client-x.example",
        is_enabled=True, verification_status="verified", failover_order=20,
    )  # fmt: skip
    w.db.add(second)
    w.db.commit()
    row = conv(w)
    reply(w, row)
    assert w.sent[0]["from_email"] == primary.email and w.sent[0]["api_key"] == "client-key"
    event(w, last(w), "spamreport")
    override = w.db.query(PayflowAccountSenderOverrideModel).one()
    assert (override.blocked_identity_id, override.active_identity_id) == (primary.id, second.id)
    assert w.acc_north.email_consent is True
    event(w, last(w), "unsubscribe")  # nothing left to switch to


def test_spam_report_without_another_address_stops_email(w):
    row = conv(w)
    reply(w, row)
    event(w, last(w), "spamreport")
    event(w, last(w), "spamreport")  # SendGrid repeats events
    assert w.acc_north.email_consent is False
    assert w.db.query(PayflowEmailUnsubscribeEventModel).count() == 1
    assert code(reply(w, row)) == (400, "reply_blocked")


def test_events_arrive_through_the_webhook(w):
    row = conv(w)
    reply(w, row)
    payload = [{"event": "bounce", "reason": "no such user", "sg_event_id": "e1",
                "conversation_message_id": str(last(w).id)}]  # fmt: skip
    with patch("app.modules.payflow.sendgrid_webhook.SessionLocal", sessionmaker(bind=w.db.get_bind())):
        response = w.http.post("/webhooks/sendgrid", content=json.dumps(payload))
    assert response.status_code == 200 and response.json()["processed"] == 1
    w.db.expire_all()
    assert (row.status, last(w).failure_reason) == ("Awaiting Agent Reply", "no such user")


def test_clients_own_webhook_key_is_used_for_its_replies(w):
    from app.modules.payflow.sendgrid_webhook import _resolve_client_webhook_keys

    row = conv(w)
    reply(w, row)
    with patch(
        "app.modules.payflow.sendgrid_webhook.PayflowEmailProviderService.decrypt_webhook_key",
        lambda self, client_id: f"key-of-{client_id}",
    ):
        events = [{"conversation_message_id": str(last(w).id)}]
        assert _resolve_client_webhook_keys(w.db, events) == [f"key-of-{w.x.id}"]


def test_compliance_limit_blocks_the_reply(w):
    from tests.test_replies_compose import legal_hours

    row = conv(w)
    legal_hours(w)
    blocked = reply(w, row)
    assert code(blocked) == (400, "reply_blocked")
    assert blocked.json()["detail"]["errors"][0]["next_at"]
    assert last(w) is None and w.sent == []


def test_blocked_reply_audited_and_not_sent(w):
    row = conv(w)
    w.acc_north.email_consent = False
    w.db.commit()
    blocked = reply(w, row)
    assert code(blocked) == (400, "reply_blocked") and "opted out" in blocked.text
    assert w.sent == [] and last(w) is None
    audit = w.db.query(Audit).filter_by(action="agent_reply_blocked").one()
    assert (audit.actor_name, bool(audit.reason)) == ("Agent One", True)


def test_invalid_reply_lists_every_problem(w):
    row = conv(w)
    w.acc_north.email_consent = False
    w.db.commit()
    response = reply(w, row, subject="", sender_identity_id=9)
    assert code(response) == (400, "reply_invalid")
    assert {e["code"] for e in response.json()["detail"]["errors"]} == {
        "empty_message", "sender_not_eligible", "restricted",
    }  # fmt: skip
    assert w.sent == []


def test_closed_conversation_takes_no_reply(w):
    row = conv(w)
    ConversationState(w.db).close(row, w.agent)
    w.db.commit()
    assert code(reply(w, row)) == (409, "conversation_closed")


def test_payment_link_goes_into_the_text(w):
    row = conv(w)
    assert reply(w, row, include_payment_link=True).status_code == 200
    link = w.db.query(PayflowPaymentLinkModel).one()
    assert f"/pay/{link.token}" in w.sent[0]["plain_body"]
    assert f"/pay/{link.token}" in w.sent[0]["html_body"]
    assert f"/pay/{link.token}" in last(w).text
    w.acc_north.outstanding_balance = 0
    w.db.commit()
    nothing_owed = reply(w, row, include_payment_link=True)
    assert code(nothing_owed) == (400, "reply_invalid")
    assert nothing_owed.json()["detail"]["errors"][0]["code"] == "payment_link_unavailable"


def test_reply_not_counted_as_collection_contact(w):
    row = conv(w)
    reply(w, row)
    assert w.db.query(PayflowCommunicationModel).count() == 0
    assert w.db.query(PayflowComplianceEventModel).count() == 0
    assert not w.acc_north.last_contact_date


def test_strange_message_ids_never_reach_the_headers(w):
    row = conv(w)
    message = w.db.query(Message).one()
    message.message_id = "<a@b>\r\nBcc: x@example.com"
    w.db.commit()
    assert reply(w, row, subject="Re:\r\nBcc: x@example.com").status_code == 200
    assert "In-Reply-To" not in w.sent[0]["headers"]
    assert "\n" not in w.sent[0]["subject"]


def test_no_send_permission_403_and_other_client_404(w):
    from app.infrastructure.database.models import (
        PayflowPermissionModel,
        PayflowRolePermissionModel,
    )

    mine, other = conv(w), conv(w, w.acc_y)
    assert code(reply(w, other)) == (404, "not_found")
    permission = w.db.query(PayflowPermissionModel).filter_by(code="send_customer_responses").one()
    w.db.query(PayflowRolePermissionModel).filter_by(permission_id=permission.id).delete()
    w.db.commit()
    assert code(reply(w, mine)) == (403, "forbidden")
    assert w.sent == []


def test_addresses_stay_out_of_the_server_log(w, caplog):
    row = conv(w)
    with caplog.at_level("DEBUG", logger="app"):
        reply(w, row, body="my secret text")
    assert row.customer_email not in caplog.text and "my secret text" not in caplog.text
