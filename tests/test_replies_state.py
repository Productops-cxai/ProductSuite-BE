"""Conversations: created, joined, closed and reopened; nothing twice, nothing leaked."""

import logging
from unittest.mock import patch

import pytest
from sqlalchemy.orm import sessionmaker

from app.core.exceptions import NotFoundError
from app.infrastructure.database.models import (
    PayflowCommunicationModel,
    PayflowConversationAttachmentModel as Attachment,
    PayflowConversationAuditModel as Audit,
    PayflowConversationMessageModel as Message,
    PayflowConversationModel as Conversation,
    PayflowInboundEmailModel as InboundEmail,
    PayflowNotificationModel as Notification,
    PayflowWorkflowJobModel as Job,
)
from app.infrastructure.storage.private_files import open_private
from app.modules.payflow.reply_schemas import ReplyError
from app.modules.payflow.services.replies import inbound, state
from app.modules.payflow.services.replies.addresses import reply_to_for
from app.modules.payflow.services.replies.inbound import process_inbound_email
from app.modules.payflow.services.replies.state import ConversationState
from app.worker import handlers
from tests.replies_support import (  # noqa: F401
    make_email,
    make_user,
    receive,
    reply_world,
    save_inbound,
    verified_endpoint,
)


@pytest.fixture()
def w(reply_world, monkeypatch):  # noqa: F811
    from app.core.config import settings

    monkeypatch.setattr(settings, "INBOUND_REPLY_DOMAIN", "reply.payflow.example")
    reply_world.payflow = verified_endpoint(reply_world.db, None, "reply.payflow.example")
    reply_world.user = make_user(
        reply_world.db, "sup@example.com", "supervisor", [reply_world.x], name="Sup One"
    )
    return reply_world


def write(w, **kwargs):
    kwargs.setdefault("from_email", w.acc_north.email)
    return receive(w, **kwargs)


def conversation(w, email=None):
    w.db.expire_all()
    if email is not None:
        return w.db.get(Conversation, email.conversation_id)
    return w.db.query(Conversation).one()


def test_first_reply_creates_awaiting_conversation(w):
    comm = PayflowCommunicationModel(
        code="COM-1", client_id=w.x.id, account_id=w.acc_north.id, channel="Email",
        purpose="Payment Reminder", status="Sent",
    )  # fmt: skip
    w.db.add(comm)
    w.db.commit()
    to = reply_to_for(w.db, client=w.x, account=w.acc_north, communication_id=comm.id)
    email = write(w, to=to, message_id="<a@x>")
    row = conversation(w)
    assert (row.status, row.version) == ("Awaiting Agent Reply", 1)
    assert row.code.startswith("CR-") and row.pending_since == row.last_customer_message_at
    assert (row.client_id, row.account_id) == (w.x.id, w.acc_north.id)
    assert (row.customer_email, row.subject) == (w.acc_north.email, "Re: Payment reminder")
    assert row.original_communication_id == comm.id
    message = w.db.query(Message).one()
    assert (message.kind, message.direction, message.send_status) == ("customer", "inbound", "received")
    assert (message.text, message.message_id) == ("I already paid this.", "<a@x>")
    assert message.inbound_email_id == email.id
    audit = w.db.query(Audit).one()
    assert (audit.action, audit.actor_name, audit.account_id) == ("email_received", None, w.acc_north.id)


def test_next_reply_joins_open_conversation(w):
    write(w)
    first = conversation(w)
    since = first.pending_since
    write(w, text="Second")
    row = conversation(w)
    assert (row.version, w.db.query(Message).count()) == (2, 2)
    assert row.pending_since == since  # still the same unanswered inquiry
    assert row.last_customer_message_at >= since


def test_reply_to_closed_thread_reopens_it(w):
    write(w, message_id="<a@x>")
    row = conversation(w)
    ConversationState(w.db).close(row, w.user)
    w.db.commit()
    write(w, in_reply_to="<a@x>")
    row = conversation(w)  # one conversation only
    assert row.status == "Awaiting Agent Reply" and row.reopened_at and row.version == 3
    assert row.reopened_by_name is None
    assert w.db.query(Audit).filter_by(action="conversation_reopened").count() == 1


def test_reply_to_other_thread_after_close_starts_new(w):
    write(w)
    ConversationState(w.db).close(conversation(w), w.user)
    w.db.commit()
    email = write(w, subject="Something new")
    assert w.db.query(Conversation).count() == 2
    assert conversation(w, email).subject == "Something new"


def test_two_replies_at_same_moment_make_one_conversation(w):
    write(w)
    real, calls = ConversationState._open_for, []

    def too_early(self, account_id):
        calls.append(1)
        return None if len(calls) == 1 else real(self, account_id)

    with patch.object(ConversationState, "_open_for", too_early):
        write(w, text="Second")
    assert conversation(w).version == 2
    assert w.db.query(Message).count() == 2


def test_automatic_email_added_without_status_change(w):
    auto = {"Auto-Submitted": "auto-replied"}
    email = write(w, headers=auto)
    assert (email.match_status, email.conversation_id) == ("automatic", None)
    assert w.db.query(Conversation).count() == 0
    write(w)
    ConversationState(w.db).close(conversation(w), w.user)
    w.db.commit()
    before = conversation(w)
    values = (before.status, before.version, before.last_customer_message_at, before.ack_status)
    email = write(w, headers=auto, text="I am away")
    row = conversation(w, email)
    assert (row.status, row.version, row.last_customer_message_at, row.ack_status) == values
    assert [m.kind for m in w.db.query(Message).order_by(Message.id)] == ["customer", "auto_reply"]


def test_job_run_twice_adds_one_message(w):
    email = write(w)
    process_inbound_email(w.db, email.id)
    assert (w.db.query(Message).count(), conversation(w).version) == (1, 1)
    process_inbound_email(w.db, 999)  # deleted meanwhile


def test_raw_file_deleted_and_attachments_kept_after_processing(w):
    row = save_inbound(
        w.db,
        w.payflow,
        make_email(from_email=w.acc_north.email, files=[("a.pdf", b"%PDF-1"), ("b.exe", b"MZ")]),
    )
    path = row.raw_path
    process_inbound_email(w.db, row.id)
    with pytest.raises(NotFoundError):
        open_private(path)
    good, bad = w.db.query(Attachment).order_by(Attachment.id)
    assert open_private(good.path) == b"%PDF-1"
    assert (good.file_name, good.status, good.size) == ("a.pdf", "not_scanned", 6)
    assert good.message_id == w.db.query(Message).one().id
    assert (bad.path, bad.status) == (None, "refused") and bad.refused_reason


def test_failed_processing_changes_nothing_and_can_be_repeated(w, tmp_path):
    row = save_inbound(
        w.db, w.payflow, make_email(from_email=w.acc_north.email, files=[("a.pdf", b"%PDF-1")])
    )
    with patch.object(ConversationState, "receive", side_effect=RuntimeError("boom")):
        with pytest.raises(inbound.InboundEmailFailed):
            process_inbound_email(w.db, row.id)
    w.db.expire_all()
    assert (w.db.get(InboundEmail, row.id).match_status, w.db.query(Attachment).count()) == ("pending", 0)
    assert len([p for p in (tmp_path / "private").rglob("*") if p.is_file()]) == 1  # the raw email
    process_inbound_email(w.db, row.id)
    assert w.db.query(Message).count() == 1


def test_job_out_of_retries_shows_email_as_unmatched(w):
    row = save_inbound(w.db, w.payflow, make_email("Please call", from_email=w.acc_north.email))
    job = Job(
        job_type="process_inbound_email", payload={"inbound_email_id": row.id}, status="running",
        attempts=5, max_attempts=5, scheduled_at=row.received_at,
    )  # fmt: skip
    w.db.add(job)
    w.db.commit()
    factory = sessionmaker(autoflush=False, bind=w.db.get_bind())
    with patch.object(handlers, "SessionLocal", factory), patch.object(
        ConversationState, "receive", side_effect=RuntimeError("boom")
    ):
        handlers.process_job(job.id)
    w.db.expire_all()
    row = w.db.get(InboundEmail, row.id)
    assert (row.match_status, row.text, row.client_id) == ("unmatched", "Please call", w.x.id)
    assert row.candidate_account_ids == [w.acc_north.id]
    assert row.error and row.processed_at
    assert w.db.get(Job, job.id).status == "failed"


def test_worker_runs_the_job(w):
    row = save_inbound(w.db, w.payflow, make_email(from_email=w.acc_north.email))
    job = Job(
        job_type="process_inbound_email", payload={"inbound_email_id": row.id},
        status="running", attempts=1, scheduled_at=row.received_at,
    )  # fmt: skip
    w.db.add(job)
    w.db.commit()
    factory = sessionmaker(autoflush=False, bind=w.db.get_bind())
    with patch.object(handlers, "SessionLocal", factory):
        handlers.process_job(job.id)
    w.db.expire_all()
    assert w.db.get(Job, job.id).status == "done"
    assert w.db.query(Conversation).count() == 1


def test_closed_then_manual_reopen_is_awaiting(w):
    write(w)
    service = ConversationState(w.db)
    row = conversation(w)
    service.close(row, w.user)
    assert (row.status, row.closed_by_name, row.version) == ("Closed", "Sup One", 2)
    with pytest.raises(ReplyError) as error:
        service.close(row, w.user)
    assert (error.value.code, error.value.status_code) == ("conversation_closed", 409)
    service.reopen(row, w.user)
    assert (row.status, row.reopened_by_name, row.version) == ("Awaiting Agent Reply", "Sup One", 3)
    with pytest.raises(ReplyError) as error:
        service.reopen(row, w.user)
    assert error.value.code == "conversation_open"


def test_reopen_refused_while_another_is_open(w):
    first = write(w)
    ConversationState(w.db).close(conversation(w), w.user)
    w.db.commit()
    write(w, subject="New")
    with pytest.raises(ReplyError) as error:
        ConversationState(w.db).reopen(conversation(w, first), w.user)
    assert error.value.code == "other_conversation_open"


def agent_message(w, row):
    message = Message(
        conversation_id=row.id, kind="agent", direction="outbound", send_status="sending",
        agent_user_id=w.user.id, agent_name="Sup One", at=state.utcnow(), dispatched_at=state.utcnow(),
    )  # fmt: skip
    w.db.add(message)
    w.db.flush()
    return message


def test_agent_reply_and_later_bounce(w):
    write(w)
    service, row = ConversationState(w.db), conversation(w)
    message = agent_message(w, row)
    service.mark_agent_replied(row, message)
    assert (row.status, row.version, row.pending_since) == ("Agent Replied", 2, None)
    assert (message.send_status, message.response_minutes) == ("sent", 0)
    service.back_to_awaiting(row, message, "Mailbox full")
    assert row.status == "Awaiting Agent Reply"
    assert state.aware(row.pending_since) == state.aware(row.last_customer_message_at)
    assert (message.send_status, message.failure_reason) == ("failed", "Mailbox full")


def test_bounce_of_an_older_reply_keeps_the_status(w):
    write(w)
    service, row = ConversationState(w.db), conversation(w)
    first, second = agent_message(w, row), agent_message(w, row)
    service.mark_agent_replied(row, first)
    service.mark_agent_replied(row, second)
    service.back_to_awaiting(row, first, "Mailbox full")
    assert (row.status, first.send_status) == ("Agent Replied", "failed")


def test_customer_writing_while_the_reply_is_sent_is_still_waiting(w):
    write(w)
    message = agent_message(w, conversation(w))
    w.db.commit()
    write(w, text="One more thing")
    row = conversation(w)
    ConversationState(w.db).mark_agent_replied(row, message)
    assert row.status == "Awaiting Agent Reply"
    assert state.aware(row.pending_since) == state.aware(row.last_customer_message_at)


def test_no_communication_row_or_timeline_entry_written(w):
    write(w)
    w.db.refresh(w.acc_north)
    assert w.db.query(PayflowCommunicationModel).count() == 0
    assert not w.acc_north.last_contact_date


def test_logs_contain_no_address_or_text(w, caplog):
    with caplog.at_level(logging.DEBUG, logger="app"):
        write(w, text="my secret text")
        row = save_inbound(w.db, w.payflow, make_email("my secret text", from_email=w.acc_north.email))
        with patch.object(
            ConversationState, "receive", side_effect=RuntimeError("my secret text a@example.com")
        ), pytest.raises(inbound.InboundEmailFailed) as error:
            process_inbound_email(w.db, row.id)
        inbound.give_up(w.db, row.id)
    for text in (caplog.text, str(error.value)):
        assert "secret" not in text and "@example.com" not in text
    for audit in w.db.query(Audit):
        assert "@" not in str(audit.details) and "secret" not in str(audit.details)


def closed_after_answer(w):
    write(w)
    service, row = ConversationState(w.db), conversation(w)
    message = agent_message(w, row)
    service.mark_agent_replied(row, message)
    service.close(row, w.user)
    w.db.commit()
    return service, row, message


def replies_open(w):
    return w.db.query(Notification).filter_by(notification_type="customer_reply", resolved_at=None).count()


def test_bounce_after_closing_reopens_and_tells_the_team(w):
    service, row, message = closed_after_answer(w)
    assert replies_open(w) == 0
    service.back_to_awaiting(row, message, "Mailbox full")
    assert (row.status, row.reopened_by_name) == ("Awaiting Agent Reply", None)
    assert row.reopened_at is not None and row.version == 4
    assert replies_open(w) == 1
    assert w.db.query(Audit).order_by(Audit.id.desc()).first().action == "conversation_reopened"


def test_bounce_after_closing_with_a_newer_conversation_only_tells(w):
    service, row, message = closed_after_answer(w)
    write(w, subject="Another matter")
    before = replies_open(w)
    service.back_to_awaiting(row, message, "Mailbox full")
    assert row.status == "Closed"
    assert replies_open(w) == before + 1


@pytest.mark.parametrize(
    ("status", "code"), [("sending", "reply_in_progress"), ("unconfirmed", "reply_unconfirmed")]
)
def test_close_waits_for_an_answer_on_its_way(w, status, code):
    write(w)
    row = conversation(w)
    message = agent_message(w, row)
    message.send_status = status
    with pytest.raises(ReplyError) as error:
        ConversationState(w.db).close(row, w.user)
    assert (error.value.code, error.value.status_code) == (code, 409)
    assert error.value.errors == [{"message_id": message.id, "user_name": "Sup One"}]
    assert row.status == "Awaiting Agent Reply"


def test_automatic_email_outside_a_conversation_keeps_no_content(w, tmp_path):
    """Nobody can see it, and deleting the account could not find it."""
    email = write(w, headers={"Auto-Submitted": "auto-replied"}, text="I am away", files=[("a.txt", b"x")])
    assert (email.match_status, email.processed_at is not None) == ("automatic", True)
    assert [email.from_email, email.from_name, email.subject, email.text, email.new_text, email.html,
            email.recipients, email.envelope_from, email.envelope_to] == [None] * 9  # fmt: skip
    assert w.db.query(Attachment).count() == 0
    assert [p for p in (tmp_path / "private").rglob("*") if p.is_file()] == []
