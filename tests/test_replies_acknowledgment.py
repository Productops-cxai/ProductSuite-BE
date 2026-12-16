"""The one automatic answer: when it goes out, when it must not, and what is shown."""

from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from sqlalchemy.orm import sessionmaker

from app.infrastructure.database.models import (
    PayflowClientModel,
    PayflowConversationAuditModel as Audit,
    PayflowConversationMessageModel as Message,
    PayflowConversationModel as Conversation,
    PayflowWorkflowHoldModel,
    PayflowWorkflowJobModel as Job,
)
from app.infrastructure.email import collection_provider
from app.modules.payflow.services.replies.acknowledgment import AcknowledgmentService
from app.modules.payflow.services.replies.inbound import link_email
from app.modules.payflow.services.replies.queries import ReplyQueries
from app.modules.payflow.services.replies.sending import ReplySendService
from app.modules.payflow.services.replies.state import ConversationState, aware
from tests.replies_support import (  # noqa: F401
    auth,
    login,
    make_user,
    receive,
    reply_world,
    sent_emails,
    verified_endpoint,
)

TEXT = (
    "Thank you for contacting us. We have received your message, and our team will review "
    "your inquiry and respond as soon as possible."
)
JOB = "send_acknowledgment"


def now():
    return datetime.now(timezone.utc)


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
    world.ops = make_user(world.db, "opsadmin@example.com", "operations_admin", [], "Ops One")
    return world


@pytest.fixture()
def on(w):
    """CLIENT X switched the acknowledgment on."""
    w.x.inbound_reply_settings = {"enabled": True, "wait_minutes": 30, "template": TEXT}
    w.db.commit()
    return w


def write(w, account=None, **email) -> Conversation:
    account = account or w.acc_north
    email.setdefault("from_email", account.email)
    return w.db.get(Conversation, receive(w, **email).conversation_id)


def waited(w, row):
    """The waiting period is over."""
    row.ack_at -= timedelta(hours=2)
    row.ack_due_at = now() - timedelta(seconds=1)
    w.db.commit()


def run(w, row, cycle=None):
    AcknowledgmentService(w.db).send_due(row.id, cycle or row.ack_cycle)
    w.db.expire_all()


def view(w, row):
    return ReplyQueries(w.db).detail(w.agent, row)["acknowledgment"]


def status(w, row):
    shown = view(w, row)
    return shown["status"], shown["label"]


def jobs(w):
    return w.db.query(Job).filter_by(job_type=JOB).order_by(Job.id).all()


def agent_replies(w, row):
    w.keys += 1
    return ReplySendService(w.db).send(
        w.agent, row.id, subject="Re", body="Hello", sender_identity_id=None, attachment_ids=[],
        include_payment_link=False, expected_version=row.version, idempotency_key=f"k{w.keys}",
    )  # fmt: skip


def acks(w):
    return w.db.query(Message).filter_by(kind="ack").order_by(Message.id).all()


# --- Client settings --------------------------------------------------------------------


def client_call(w, method="get", path="", **kwargs):
    token = login(w.http, w.ops)
    response = getattr(w.http, method)(f"/payflow/clients/{w.x.id}{path}", headers=auth(token), **kwargs)
    w.db.expire_all()
    return response


def save(w, **section):
    return client_call(w, "post", "/update", json={"inbound_reply_settings": section})


def test_never_saved_client_sends_nothing_and_shows_off(w):
    section = client_call(w).json()["inbound_reply_settings"]
    assert section == {
        "enabled": False, "wait_minutes": 30, "template": TEXT, "approved_by": None, "approved_at": None,
    }  # fmt: skip
    row = write(w)
    assert status(w, row) == ("not_applicable", "Not Applicable")
    assert view(w, row)["reason"] == "Automated acknowledgment is turned off for this Client."
    assert jobs(w) == []


def test_full_client_save_without_touching_section_stays_off(w):
    section = client_call(w).json()["inbound_reply_settings"]
    assert save(w, **section).status_code == 200
    again = client_call(w).json()["inbound_reply_settings"]
    assert (again["enabled"], again["approved_by"]) == (False, None)


def test_enabling_records_approver(w):
    saved = save(w, enabled=True, wait_minutes=45, template="  We got it.  ")
    assert saved.status_code == 200, saved.text
    section = saved.json()["inbound_reply_settings"]
    assert (section["enabled"], section["wait_minutes"], section["template"]) == (True, 45, "We got it.")
    assert section["approved_by"] == "Ops One" and section["approved_at"]
    # Saving the form again without a change keeps the first approval.
    w.ops.full_name = "Ops Renamed"
    w.db.commit()
    assert save(w, **section).json()["inbound_reply_settings"] == section
    partly = save(w, wait_minutes=10).json()["inbound_reply_settings"]
    assert (partly["enabled"], partly["wait_minutes"], partly["approved_by"]) == (True, 10, "Ops Renamed")


@pytest.mark.parametrize(
    "section",
    [
        {"enabled": True, "wait_minutes": 0}, {"enabled": True, "wait_minutes": 1441},
        {"enabled": True, "wait_minutes": "soon"}, {"enabled": True, "wait_minutes": 1.5},
        {"enabled": True, "template": "  "}, {"enabled": "yes"},
        {"enabled": True, "template": "a" * 5001},
    ],
)  # fmt: skip
def test_wait_and_template_validation(w, section):
    assert save(w, **section).status_code == 400
    assert w.db.get(PayflowClientModel, w.x.id).inbound_reply_settings is None


# --- Sending ----------------------------------------------------------------------------


def test_sent_after_wait_keeps_awaiting_and_notification(on):
    w = on
    row = write(w)
    since = aware(row.last_customer_message_at)
    shown = view(w, row)
    assert (shown["status"], shown["due_at"]) == ("pending", since + timedelta(minutes=30))
    (job,) = jobs(w)
    assert aware(job.scheduled_at) == since + timedelta(minutes=30)
    assert job.payload == {"conversation_id": row.id, "cycle": row.ack_cycle}
    run(w, row)  # too early
    assert w.sent == [] and status(w, row)[0] == "pending"
    waited(w, row)
    version, since = row.version, row.pending_since
    run(w, row)
    run(w, row)
    assert status(w, row) == ("auto_acknowledged", "Auto-Acknowledged")
    assert view(w, row)["at"] and view(w, row)["due_at"] is None
    assert (row.status, row.version, row.pending_since) == ("Awaiting Agent Reply", version, since)
    (email,) = w.sent
    assert email["plain_body"] == TEXT and email["to_email"] == w.acc_north.email
    actions = [a.action for a in w.db.query(Audit).order_by(Audit.id)]
    assert actions.count("acknowledgment_scheduled") == actions.count("acknowledgment_sent") == 1


def test_the_worker_runs_the_job(on):
    from app.worker import handlers

    w = on
    row = write(w)
    waited(w, row)
    (job,) = jobs(w)
    job.status = "running"
    w.db.commit()
    with patch.object(handlers, "SessionLocal", sessionmaker(bind=w.db.get_bind())):
        handlers.process_job(job.id)
    w.db.expire_all()
    assert (len(w.sent), status(w, row)[0]) == (1, "auto_acknowledged")


def test_three_replies_one_acknowledgment(on):
    w = on
    row = write(w)
    due = row.ack_due_at
    write(w, text="Second")
    write(w, text="Third")
    assert row.ack_due_at == due and len(jobs(w)) == 1
    waited(w, row)
    run(w, row)
    write(w, text="Fourth")
    assert status(w, row)[0] == "auto_acknowledged" and len(jobs(w)) == 1


def test_new_inquiry_after_agent_reply_gets_new_one(on):
    w = on
    row = write(w)
    first = row.ack_cycle
    agent_replies(w, row)
    write(w, text="One more thing")
    assert status(w, row)[0] == "pending" and row.ack_cycle == first + 1
    waited(w, row)
    sent = len(w.sent)
    run(w, row, cycle=first)  # the job of the answered inquiry
    assert len(w.sent) == sent
    run(w, row)
    assert len(w.sent) == sent + 1


def test_agent_reply_suppresses(on):
    w = on
    row = write(w)
    agent_replies(w, row)
    assert status(w, row) == ("suppressed", "Suppressed — Agent Replied")
    assert view(w, row)["reason"] == "Auto-acknowledgment suppressed — Agent replied directly."
    run(w, row)
    assert len(w.sent) == 1


def test_agent_reply_after_acknowledgment_keeps_it(on):
    w = on
    row = write(w)
    waited(w, row)
    run(w, row)
    agent_replies(w, row)
    assert status(w, row)[0] == "auto_acknowledged"


def test_close_suppresses(on):
    w = on
    row = write(w)
    ConversationState(w.db).close(row, w.agent)
    w.db.commit()
    assert status(w, row) == ("suppressed", "Suppressed")
    assert view(w, row)["reason"] == "Conversation closed before the waiting period ended."


def test_reopened_by_agent_starts_no_timer_until_the_customer_writes(on):
    w = on
    row = write(w)
    ConversationState(w.db).close(row, w.agent)
    ConversationState(w.db).reopen(row, w.agent)
    w.db.commit()
    assert status(w, row)[0] == "not_applicable" and len(jobs(w)) == 1
    write(w, text="Hello?")
    assert status(w, row)[0] == "pending"


def test_agent_reply_in_progress_waits_one_minute(on):
    w = on
    row = write(w)
    waited(w, row)
    w.db.add(Message(conversation_id=row.id, kind="agent", direction="outbound",
                     send_status="sending", at=now(), dispatched_at=now()))  # fmt: skip
    w.db.commit()
    run(w, row)
    assert w.sent == [] and status(w, row)[0] == "pending"
    again = aware(jobs(w)[-1].scheduled_at)
    assert len(jobs(w)) == 2 and timedelta(seconds=50) < again - now() <= timedelta(seconds=60)


def test_unconfirmed_reply_stops_acknowledgment(on, monkeypatch):
    w = on
    row = write(w)
    with monkeypatch.context() as patched:
        patched.setattr(
            collection_provider, "_send_via_sendgrid",
            lambda **_: (False, f"{collection_provider.NO_ANSWER}: x", None),
        )  # fmt: skip
        agent_replies(w, row)
    waited(w, row)
    run(w, row)
    assert w.sent == [] and len(jobs(w)) == 1
    agent = w.db.query(Message).filter_by(kind="agent").one()
    ReplySendService(w.db).confirm(w.agent, row.id, agent.id, outcome="not_sent")
    w.db.expire_all()
    assert len(jobs(w)) == 2  # nobody answered after all
    run(w, row)
    assert len(w.sent) == 1 and status(w, row)[0] == "auto_acknowledged"


def test_opted_out_customer_blocked_at_once(on):
    w = on
    w.acc_north.email_consent = False
    w.db.commit()
    row = write(w)
    assert status(w, row) == ("blocked", "Blocked")
    assert "opted out" in view(w, row)["reason"] and jobs(w) == []


def test_opted_out_while_waiting_is_blocked(on):
    w = on
    row = write(w)
    waited(w, row)
    w.acc_north.provincial_hold = True
    w.db.commit()
    run(w, row)
    assert w.sent == [] and status(w, row)[0] == "blocked"


def test_outside_hours_moves_due_time(on):
    w = on
    hour = now().hour
    w.x.communication_settings = {
        "send_window_start_hour": (hour + 2) % 24, "send_window_end_hour": (hour + 3) % 24,
        "timezone": "UTC",
    }  # fmt: skip
    w.db.commit()
    row = write(w)
    waited(w, row)
    run(w, row)
    shown = view(w, row)
    assert w.sent == [] and shown["status"] == "pending" and shown["due_at"] > now()
    assert "send window" in shown["reason"]
    assert aware(jobs(w)[-1].scheduled_at) == shown["due_at"]


def test_shorter_wait_moves_due_earlier_and_off_stops(on):
    w = on
    row = write(w)
    since = aware(row.last_customer_message_at)
    assert save(w, enabled=True, wait_minutes=10).status_code == 200
    assert aware(row.ack_due_at) == since + timedelta(minutes=10)
    assert aware(jobs(w)[-1].scheduled_at) == since + timedelta(minutes=10)
    save(w, enabled=True, wait_minutes=60)
    assert aware(row.ack_due_at) == since + timedelta(minutes=60)
    save(w, enabled=False)
    assert status(w, row)[0] == "not_applicable"
    assert view(w, row)["reason"] == "Automated acknowledgment is turned off for this Client."
    run(w, row)
    assert w.sent == []


def test_job_crash_after_provider_call_marks_failed_not_resent(on):
    w = on
    row = write(w)
    waited(w, row)
    with patch(
        "app.modules.payflow.services.replies.acknowledgment.send_collection_email",
        side_effect=KeyboardInterrupt,
    ):
        with pytest.raises(KeyboardInterrupt):
            AcknowledgmentService(w.db).send_due(row.id, row.ack_cycle)
    w.db.rollback()
    (ack,) = acks(w)
    assert ack.send_status == "sending"
    run(w, row)  # another worker may still be busy with it
    assert status(w, row)[0] == "pending" and len(jobs(w)) == 2
    ack.dispatched_at = now() - timedelta(minutes=3)
    w.db.commit()
    run(w, row)
    assert status(w, row) == ("failed", "Failed") and w.sent == []


def test_no_answer_is_failed_not_retried(on, monkeypatch):
    w = on
    row = write(w)
    waited(w, row)
    monkeypatch.setattr(
        collection_provider, "_send_via_sendgrid",
        lambda **_: (False, f"{collection_provider.NO_ANSWER}: x", None),
    )  # fmt: skip
    run(w, row)
    assert status(w, row)[0] == "failed"
    # SendGrid later reports that it did arrive.
    ReplySendService(w.db).apply_delivery_event(acks(w)[0].id, "delivered", None)
    w.db.commit()
    assert status(w, row)[0] == "auto_acknowledged" and row.status == "Awaiting Agent Reply"


def test_provider_refusal_retried_then_failed(on):
    from app.worker import handlers

    w = on
    row = write(w)
    waited(w, row)
    (job,) = jobs(w)
    w.sent.fail = True
    with patch.object(handlers, "SessionLocal", sessionmaker(bind=w.db.get_bind())):
        for attempt in (1, 5):
            job.status, job.attempts = "running", attempt
            w.db.commit()
            handlers.process_job(job.id)
            w.db.expire_all()
            assert status(w, row)[0] == ("pending" if attempt == 1 else "failed")
            assert w.acc_north.email not in (job.last_error or "")
    assert view(w, row)["reason"] == "The email provider did not accept the acknowledgment."
    assert len(acks(w)) == 1


def test_refusal_then_success(on):
    w = on
    row = write(w)
    waited(w, row)
    w.sent.fail = True
    with pytest.raises(Exception, match="acknowledgment"):
        run(w, row)
    w.sent.fail = False
    run(w, row)
    (ack,) = acks(w)
    assert (ack.send_status, ack.failure_reason, status(w, row)[0]) == ("sent", None, "auto_acknowledged")


def test_bounced_acknowledgment_is_failed(on):
    w = on
    row = write(w)
    waited(w, row)
    run(w, row)
    ReplySendService(w.db).apply_delivery_event(acks(w)[0].id, "bounce", "no such user")
    w.db.commit()
    assert status(w, row)[0] == "failed" and row.status == "Awaiting Agent Reply"
    assert acks(w)[0].failure_reason == "no such user"


def test_unmatched_different_sender_and_automatic_not_applicable(on):
    from app.modules.payflow.services.replies.addresses import reply_to_for

    w = on
    assert receive(w, from_email="stranger@example.com").match_status == "unmatched"
    row = write(w)
    agent_replies(w, row)
    to = reply_to_for(w.db, client=w.x, account=w.acc_north, conversation_id=row.id)
    w.db.commit()
    before = len(jobs(w))
    write(w, to=to, headers={"Auto-Submitted": "auto-replied"})
    assert status(w, row)[0] == "suppressed"
    write(w, to=to, from_email="partner@example.com")
    assert status(w, row) == ("not_applicable", "Not Applicable")
    assert "not on the account" in view(w, row)["reason"] and len(jobs(w)) == before
    write(w)  # now from their own address
    assert status(w, row)[0] == "pending"


def test_linking_starts_timer_from_link_time(on):
    w = on
    email = receive(w, from_email="stranger@example.com")
    email.received_at = now() - timedelta(days=1)
    w.db.commit()
    link_email(w.db, email, w.acc_north, w.agent)
    row = w.db.query(Conversation).one()
    left = aware(row.ack_due_at) - now()
    assert timedelta(minutes=29) < left <= timedelta(minutes=30)
    waited(w, row)
    run(w, row)
    assert w.sent[0]["to_email"] == "stranger@example.com"


def test_ack_email_has_auto_submitted_header(on):
    w = on
    row = write(w, message_id="<cust-1@mail.example>")
    waited(w, row)
    run(w, row)
    (email,) = w.sent
    assert email["headers"]["Auto-Submitted"] == "auto-replied"
    assert email["headers"]["In-Reply-To"] == "<cust-1@mail.example>"
    assert email["reply_to"].endswith("@reply.payflow.example")
    assert email["subject"] == "Re: Payment reminder"
    assert email["custom_args"] == {"conversation_message_id": str(acks(w)[0].id)}


def test_max_five_per_address_per_day(on):
    w = on
    row = write(w)
    for n in range(5):
        w.db.add(Message(conversation_id=row.id, kind="ack", direction="outbound",
                         send_status="sent", to_email=row.customer_email.upper(), at=now()))  # fmt: skip
    waited(w, row)
    run(w, row)
    assert w.sent == [] and status(w, row)[0] == "blocked" and "5" in view(w, row)["reason"]
    w.db.query(Message).filter_by(kind="ack").update({"at": now() - timedelta(hours=25)})
    row.ack_status, row.ack_due_at = "pending", now()
    w.db.commit()
    run(w, row)
    assert len(w.sent) == 1


def test_hold_does_not_stop_it(on):
    w = on
    row = write(w)
    w.db.add(
        PayflowWorkflowHoldModel(
            account_id=w.acc_north.id, client_id=w.x.id, reason="Already Paid", held_at=now()
        )
    )
    waited(w, row)
    run(w, row)
    assert len(w.sent) == 1
