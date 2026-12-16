"""The bell: who hears about a customer's reply, and when it is dealt with."""

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import event

from app.infrastructure.database.models import (
    PayflowConversationMessageModel as Message,
    PayflowConversationModel as Conversation,
    PayflowNotificationModel as Notification,
    PayflowUserClientAssignmentModel,
    PayflowUserMembershipModel,
)
from app.modules.payflow.services.notification_service import PayflowNotificationService
from app.modules.payflow.services.replies.acknowledgment import AcknowledgmentService
from app.modules.payflow.services.replies.inbound import link_email, process_inbound_email
from app.modules.payflow.services.replies.sending import ReplySendService
from app.modules.payflow.services.replies.state import ConversationState
from tests.replies_support import (  # noqa: F401
    auth,
    login,
    make_email,
    make_user,
    receive,
    reply_world,
    restrict,
    save_inbound,
    sent_emails,
    verified_endpoint,
)

REPLY = "customer_reply"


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
    world.sup = make_user(world.db, "sup@example.com", "supervisor", [world.x], "Sup One")
    return world


def write(w, account=None, **email) -> Conversation:
    account = account or w.acc_north
    email.setdefault("from_email", account.email)
    return w.db.get(Conversation, receive(w, **email).conversation_id)


def rows(w, user=None):
    query = w.db.query(Notification).filter_by(notification_type=REPLY)
    if user is not None:
        query = query.filter_by(user_id=user.id)
    return query.order_by(Notification.id).all()


def names(w):
    return sorted(n.user.full_name for n in rows(w))


def bell(w, user=None):
    """What the user sees, newest first."""
    w.db.expire_all()
    body = w.http.get("/payflow/notifications", headers=auth(login(w.http, user or w.agent)))
    assert body.status_code == 200, body.text
    body = body.json()
    body["replies"] = sorted(
        (n for n in body["notifications"] if n["notification_type"] == REPLY), key=lambda n: -n["id"]
    )
    return body


def first(w, user=None):
    return bell(w, user)["replies"][0]


def agent_replies(w, row):
    w.keys += 1
    ReplySendService(w.db).send(
        w.agent, row.id, subject="Re", body="Hello", sender_identity_id=None, attachment_ids=[],
        include_payment_link=False, expected_version=row.version, idempotency_key=f"k{w.keys}",
    )  # fmt: skip
    return w.db.query(Message).filter_by(kind="agent").order_by(Message.id.desc()).first()


def test_agents_and_supervisors_of_client_notified_once(w):
    row = write(w, text="I already   paid\nthis. " + "x" * 200)
    assert names(w) == ["Agent One", "Sup One"]
    body = bell(w)
    (item,) = body["replies"]
    assert body["unread_count"] == 1 and body["server_time"]
    assert item["link"] == f"/payflow/comms/replies/{row.id}" and item["read"] is False
    assert w.acc_north.customer_name in item["title"]
    reply = item["customer_reply"]
    assert reply["preview"].startswith("I already paid this. x") and len(reply["preview"]) == 110
    assert (reply["conversation_id"], reply["conversation_code"]) == (row.id, row.code)
    assert (reply["customer_name"], reply["account_reference"]) == (w.acc_north.customer_name, "XN-1")
    assert (reply["client_name"], reply["portfolio_name"]) == (w.x.name, w.north.name)
    assert (reply["reply_kind"], reply["conversation_status"]) == ("new", "Awaiting Agent Reply")
    assert reply["received_at"] and reply["acknowledgment"]["status"] == "not_applicable"
    assert (reply["resolved"], reply["resolved_by"]) == (False, None)


def test_other_client_other_portfolio_disabled_user_and_ops_admin_not_notified(w):
    make_user(w.db, "y@example.com", "collection_agent", [w.y])
    south = make_user(w.db, "south@example.com", "collection_agent", [w.x])
    restrict(w.db, south, w.x, [w.south])
    make_user(w.db, "opsadmin@example.com", "operations_admin")
    make_user(w.db, "off@example.com", "collection_agent", [w.x]).status = "inactive"
    w.db.commit()
    write(w)
    assert names(w) == ["Agent One", "Sup One"]


def test_job_retry_creates_no_second_one(w):
    row = write(w)
    email_id = w.db.query(Message).one().inbound_email_id
    process_inbound_email(w.db, email_id)
    ConversationState(w.db)._changed(
        "received", row, w.db.query(Message).one(), new_inquiry=True, reopened=False
    )
    w.db.commit()
    assert len(rows(w)) == 2


def test_rollback_leaves_no_notification(w, monkeypatch):
    from app.modules.payflow.services.replies import inbound

    def broken(*_):
        raise RuntimeError("disk full")

    monkeypatch.setattr(inbound, "delete_after_commit", broken)
    email = save_inbound(w.db, w.payflow, make_email(from_email=w.acc_north.email))
    with pytest.raises(inbound.InboundEmailFailed):
        process_inbound_email(w.db, email.id)
    assert rows(w) == []


def test_second_reply_is_further_and_reopen_is_reopened(w):
    from app.modules.payflow.services.replies.addresses import reply_to_for

    row = write(w)
    write(w, text="Second")
    assert first(w)["customer_reply"]["reply_kind"] == "further"
    ConversationState(w.db).close(row, w.agent)
    to = reply_to_for(w.db, client=w.x, account=w.acc_north, conversation_id=row.id)
    w.db.commit()
    write(w, to=to, text="Third")
    assert first(w)["customer_reply"]["reply_kind"] == "reopened"
    assert len(rows(w, w.agent)) == 3


def test_reading_is_per_user_and_resolves_nothing(w):
    write(w)
    path = f"/payflow/notifications/{first(w)['id']}/read"
    item = w.http.post(path, headers=auth(login(w.http, w.agent))).json()
    assert item["read"] is True and item["customer_reply"]["resolved"] is False
    assert first(w, w.sup)["read"] is False
    assert bell(w)["unread_count"] == 0


def test_agent_reply_resolves_for_everyone_with_name(w):
    row = write(w)
    agent_replies(w, row)
    for user in (w.agent, w.sup):
        reply = first(w, user)["customer_reply"]
        assert (reply["resolved"], reply["resolved_reason"]) == (True, "agent_replied")
        assert reply["resolved_by"] == "Agent One" and reply["resolved_at"]
        assert reply["conversation_status"] == "Agent Replied"
    write(w, text="One more")
    assert [n["customer_reply"]["resolved"] for n in bell(w)["replies"]] == [False, True]


def test_close_resolves_and_acknowledgment_does_not(w):
    w.x.inbound_reply_settings = {"enabled": True, "wait_minutes": 30, "template": "Thanks"}
    w.db.commit()
    row = write(w)
    row.ack_due_at = datetime.now(timezone.utc)
    w.db.commit()
    AcknowledgmentService(w.db).send_due(row.id, row.ack_cycle)
    reply = first(w)["customer_reply"]
    assert reply["acknowledgment"]["status"] == "auto_acknowledged" and reply["resolved"] is False
    ConversationState(w.db).close(row, w.sup)
    w.db.commit()
    reply = first(w)["customer_reply"]
    assert (reply["resolved_reason"], reply["resolved_by"]) == ("closed", "Sup One")


def test_bounced_reply_notifies_again(w):
    row = write(w)
    message = agent_replies(w, row)
    for _ in range(2):
        ReplySendService(w.db).apply_delivery_event(message.id, "bounce", "jane@example.com unknown")
        w.db.commit()
    item = first(w, w.sup)
    reply = item["customer_reply"]
    assert (reply["reply_kind"], reply["resolved"]) == ("reply_failed", False)
    assert "jane@" not in str(item)
    assert len(rows(w, w.sup)) == 2


def test_customer_writing_during_the_send_stays_open(w):
    row = write(w)
    message = Message(
        conversation_id=row.id, kind="agent", direction="outbound", send_status="sending",
        agent_user_id=w.agent.id, agent_name="Agent One", at=datetime.now(timezone.utc),
        dispatched_at=datetime.now(timezone.utc),
    )  # fmt: skip
    w.db.add(message)
    w.db.commit()
    write(w, text="One more thing")
    ConversationState(w.db).mark_agent_replied(row, message)
    w.db.commit()
    assert [n["customer_reply"]["resolved"] for n in bell(w)["replies"]] == [False, True]
    assert len(rows(w, w.agent)) == 2


@pytest.mark.parametrize(("minutes", "urgent"), [(6, True), (7, False)])
def test_countdown_is_live_and_urgent_near_deadline(w, minutes, urgent):
    w.x.inbound_reply_settings = {"enabled": True, "wait_minutes": 30, "template": "Thanks"}
    w.db.commit()
    row = write(w)
    row.ack_due_at = datetime.now(timezone.utc) + timedelta(minutes=minutes)
    w.db.commit()
    ack = first(w)["customer_reply"]["acknowledgment"]
    assert (ack["status"], ack["minutes_left"], ack["urgent"]) == ("pending", minutes, urgent)


def test_user_removed_from_client_no_longer_sees_it(w):
    write(w)
    assert len(bell(w)["replies"]) == 1
    w.db.query(PayflowUserClientAssignmentModel).filter(
        PayflowUserClientAssignmentModel.membership_id.in_(
            w.db.query(PayflowUserMembershipModel.id).filter_by(user_id=w.agent.id)
        )
    ).delete(synchronize_session=False)
    w.db.commit()
    body = bell(w)
    assert (body["replies"], body["unread_count"]) == ([], 0)


def test_unmatched_notifies_only_after_linking(w):
    email = receive(w, from_email="stranger@example.com")
    assert rows(w) == []
    link_email(w.db, email, w.acc_north, w.agent)
    assert names(w) == ["Agent One", "Sup One"]


def test_automatic_email_notifies_nobody(w):
    write(w)
    write(w, headers={"Auto-Submitted": "auto-replied"})
    assert len(rows(w)) == 2


def test_other_notification_types_unchanged(w):
    PayflowNotificationService(w.db).notify_client_activated(client_id=w.x.id, client_name=w.x.name)
    (item,) = bell(w, w.sup)["notifications"]
    assert item["notification_type"] == "client_activated" and item["customer_reply"] is None
    assert item["link"] == f"/payflow/clients/{w.x.id}"
    write(w)  # recipients of the other types stay the same: no agents
    assert [n["notification_type"] for n in bell(w)["notifications"]] == [REPLY]


@contextmanager
def counted(w):
    statements = []

    def note(conn, cursor, statement, *_):
        statements.append(statement)

    engine = w.db.get_bind()
    event.listen(engine, "before_cursor_execute", note)
    yield statements
    event.remove(engine, "before_cursor_execute", note)


def test_list_of_100_uses_few_queries(w):
    write(w)
    service = PayflowNotificationService(w.db)

    def queries():
        w.db.expire_all()
        user = w.db.merge(w.agent)
        user.email  # noqa: B018  (loaded before counting)
        with counted(w) as statements:
            shown = service.list_for_user(user)["notifications"]
        return len(shown), len(statements)

    one = queries()
    for n in range(99):
        write(w, w.acc_south if n % 2 else w.acc_north, text=f"Message {n}")
    many = queries()
    assert (one[0], many[0]) == (1, 100) and many[1] <= one[1] + 3
