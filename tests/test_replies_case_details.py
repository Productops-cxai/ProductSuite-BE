"""Case Details: the latest conversation, the hold, and who did what."""

from datetime import datetime, timedelta, timezone

import pytest

from app.infrastructure.database.models import (
    PayflowConversationModel as Conversation,
    PayflowPermissionModel,
    PayflowRolePermissionModel,
    PayflowStrategyModel,
    PayflowWorkflowRunModel,
)
from app.modules.payflow.services.replies.acknowledgment import AcknowledgmentService
from app.modules.payflow.services.replies.inbound import link_email
from app.modules.payflow.services.replies.sending import ReplySendService
from app.modules.payflow.services.replies.state import ConversationState
from tests.replies_support import (  # noqa: F401
    auth,
    grant_all,
    login,
    make_user,
    receive,
    reply_world,
    role_id,
    sent_emails,
    verified_endpoint,
)


@pytest.fixture()
def w(client, reply_world, sent_emails, monkeypatch):  # noqa: F811
    from app.core.config import settings

    monkeypatch.setattr(settings, "INBOUND_REPLY_DOMAIN", "reply.payflow.example")
    monkeypatch.setattr(settings, "SENDGRID_API_KEY", "platform-key")
    monkeypatch.setattr(settings, "SENDGRID_FROM_EMAIL", "collections@payflow.example")
    world = reply_world
    world.http, world.sent, world.tokens = client, sent_emails, {}
    world.payflow = verified_endpoint(world.db, None, "reply.payflow.example")
    world.agent = make_user(world.db, "agent@example.com", "collection_agent", [world.x], "Agent One")
    grant_all(world.db, "supervisor")
    world.sup = make_user(world.db, "sup@example.com", "supervisor", [world.x], "Sup One")
    return world


def call(w, path, user=None, method="get", **kwargs):
    user = user or w.agent
    if user.id not in w.tokens:
        w.tokens[user.id] = login(w.http, user)
    w.db.expire_all()
    return getattr(w.http, method)(f"/payflow{path}", headers=auth(w.tokens[user.id]), **kwargs)


def case(w, user=None, account=None):
    response = call(w, f"/accounts/{(account or w.acc_north).id}", user)
    assert response.status_code == 200, response.text
    return response.json()


def write(w, **email) -> Conversation:
    email.setdefault("from_email", w.acc_north.email)
    return w.db.get(Conversation, receive(w, **email).conversation_id)


def start_run(w):
    strategy = PayflowStrategyModel(code="wf", name="Early Stage", client_id=w.x.id, status="Active", steps=[])
    w.db.add(strategy)
    w.db.flush()
    w.db.add(PayflowWorkflowRunModel(account_id=w.acc_north.id, strategy_id=strategy.id,
                                     client_id=w.x.id, status="Active"))  # fmt: skip
    w.db.commit()


def drop_permission(w, role, name):
    permission = w.db.query(PayflowPermissionModel).filter_by(code=name).one()
    w.db.query(PayflowRolePermissionModel).filter_by(
        payflow_role_id=role_id(w.db, role), permission_id=permission.id
    ).delete()
    w.db.commit()


def test_case_shows_latest_conversation_and_count(w):
    none = case(w)["customer_replies"]
    assert (none["total"], none["conversation_id"], none["status"]) == (0, None, None)
    first = write(w)
    ConversationState(w.db).close(first, w.agent)
    first.closed_at = first.last_activity_at = datetime.now(timezone.utc) - timedelta(days=1)
    w.db.commit()
    second = write(w, subject="Another matter", text="Where  is\nmy receipt?")
    shown = case(w)["customer_replies"]
    assert (shown["total"], shown["conversation_id"], shown["code"]) == (2, second.id, second.code)
    assert (shown["latest_reply"], shown["status"]) == ("Where is my receipt?", "Awaiting Agent Reply")
    assert shown["latest_received_at"] and shown["intent"] is None
    assert shown["acknowledgment"]["label"] == "Not Applicable"
    assert case(w, account=w.acc_south)["customer_replies"]["total"] == 0


def test_hold_is_the_same_in_case_and_conversation(w):
    row = write(w)
    assert case(w)["workflow_hold"]["can_hold"] is False  # nothing to hold
    start_run(w)
    before = case(w)["workflow_hold"]
    assert (before["hold"], before["can_hold"], before["can_resume"]) == (None, True, False)
    assert before["workflow"]["name"] == "Early Stage"
    body = {"reason": "Balance Dispute", "remarks": "Asked for proof"}
    call(w, f"/accounts/{w.acc_north.id}/workflow-hold", method="post", json=body)
    shown, detail = case(w)["workflow_hold"], call(w, f"/conversations/{row.id}").json()
    since = [datetime.fromisoformat(x["hold"].pop("held_since")) for x in (shown, detail)]
    assert since[0] == since[1]
    assert shown["hold"] == detail["hold"] and shown["workflow"] == detail["workflow"]
    assert shown["hold"]["remarks"] == "Asked for proof"
    assert (shown["can_hold"], shown["can_resume"]) == (False, True)
    drop_permission(w, "collection_agent", "resume_workflows")
    assert case(w)["workflow_hold"]["can_resume"] is False


def test_user_without_reply_permission_gets_null_but_sees_hold(w):
    write(w)
    start_run(w)
    drop_permission(w, "supervisor", "view_customer_replies")
    shown = case(w, w.sup)
    assert shown["customer_replies"] is None
    assert shown["workflow_hold"]["workflow"]["status"] == "Active"


def test_existing_case_fields_unchanged(w):
    from app.modules.payflow.services.account_service import PayflowAccountService

    service = PayflowAccountService(w.db)
    before = service._serialize(w.acc_north)
    after = service.get_account(w.sup, w.acc_north.id)
    assert {key: after[key] for key in before} == before
    assert after.keys() - before.keys() == {"customer_replies", "workflow_hold"}


def test_activity_needs_audit_permission(w):
    row = write(w)
    path = f"/conversations/{row.id}/activity"
    assert call(w, path).status_code == 403
    assert call(w, path, w.sup).status_code == 200
    other = make_user(w.db, "y@example.com", "supervisor", [w.y])
    assert call(w, path, other).status_code == 404


def test_activity_has_every_event_in_section_12_without_message_text(w):
    w.x.inbound_reply_settings = {"enabled": True, "wait_minutes": 30, "template": "Thanks"}
    w.db.commit()
    start_run(w)
    secret = "my secret text"
    email = receive(w, from_email="stranger@example.com", text=secret)
    link_email(w.db, email, w.acc_north, w.agent)
    row = w.db.query(Conversation).one()
    hold = f"/accounts/{w.acc_north.id}/workflow-"
    call(w, hold + "hold", method="post", json={"reason": "Already Paid", "remarks": secret})
    w.acc_north.provincial_hold = True
    w.db.commit()
    call(w, hold + "resume", method="post")
    w.acc_north.provincial_hold = False
    w.db.commit()
    call(w, hold + "resume", method="post")

    def send(key, **values):
        try:
            ReplySendService(w.db).send(
                w.agent, row.id, subject="Re", body=secret, sender_identity_id=None, attachment_ids=[],
                include_payment_link=False, expected_version=row.version, idempotency_key=key,
            )  # fmt: skip
        except Exception:  # noqa: BLE001
            w.db.rollback()
        w.db.expire_all()

    w.acc_north.email_consent = False
    w.db.commit()
    send("blocked")
    w.acc_north.email_consent = True
    w.db.commit()
    w.sent.fail = True
    send("failed")
    w.sent.fail = False
    send("sent")
    ConversationState(w.db).close(row, w.agent)
    ConversationState(w.db).reopen(row, w.agent)
    w.db.commit()
    write(w, text=secret)
    row.ack_due_at = datetime.now(timezone.utc)
    w.db.commit()
    AcknowledgmentService(w.db).send_due(row.id, row.ack_cycle)

    body = call(w, f"/conversations/{row.id}/activity", w.sup).json()
    items = body["items"]
    assert [i["action"] for i in items] == [
        "email_unmatched", "email_linked", "acknowledgment_scheduled", "workflow_held",
        "workflow_resume_refused", "workflow_resumed", "agent_reply_blocked", "agent_reply_failed",
        "agent_reply_sent", "acknowledgment_suppressed", "conversation_closed",
        "conversation_reopened", "email_received", "acknowledgment_scheduled", "acknowledgment_sent",
    ]  # fmt: skip
    assert all(i["label"] and i["at"] for i in items)
    by_action = {i["action"]: i for i in items}
    assert by_action["workflow_held"]["actor"] == "Agent One"
    assert by_action["workflow_held"]["reason"] == "Already Paid"
    assert by_action["workflow_held"]["label"] == "Workflow placed on hold"
    assert by_action["acknowledgment_sent"]["actor"] == "System"
    assert by_action["acknowledgment_suppressed"]["reason"] == (
        "Auto-acknowledgment suppressed — Agent replied directly."
    )
    for private in (secret, w.acc_north.email, "stranger@", w.acc_north.customer_name):
        assert private not in str(body)
