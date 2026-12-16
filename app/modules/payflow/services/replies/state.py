"""The only place that changes a conversation. Every method locks it and writes the audit.

Nothing here commits: the caller decides what belongs together.
"""

from __future__ import annotations

from datetime import datetime, timezone
from uuid import uuid4

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.infrastructure.database.models import (
    PayflowAccountModel,
    PayflowConversationAttachmentModel,
    PayflowConversationAuditModel,
    PayflowConversationMessageModel,
    PayflowConversationModel,
    PayflowInboundEmailModel,
    UserModel,
)
from app.modules.payflow.reply_schemas import ReplyError
from app.modules.payflow.services.replies.matching import Match

AWAITING = "Awaiting Agent Reply"
REPLIED = "Agent Replied"
CLOSED = "Closed"
# An agent's email that never left, or not yet: it answers nothing.
NOT_OUT = ("failed", "in_review", "rejected", "withdrawn")


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def aware(value: datetime | None) -> datetime | None:
    """Times from the database, also where it returns them without a time zone (UTC)."""
    if value is None or value.tzinfo is not None:
        return value
    return value.replace(tzinfo=timezone.utc)


class ConversationState:
    def __init__(self, db: Session):
        self.db = db

    # --- Customer ---------------------------------------------------------------------

    def receive(
        self,
        account: PayflowAccountModel,
        email: PayflowInboundEmailModel,
        match: Match,
        *,
        linked_by: UserModel | None = None,
    ) -> PayflowConversationMessageModel:
        """A customer's email joins the open conversation, reopens its own, or starts one."""
        conversation, created = self._conversation_for(account, email, match, linked_by)
        new_inquiry = created or conversation.status != AWAITING
        reopened = conversation.status == CLOSED
        if not created:
            conversation.version += 1
        if new_inquiry:
            conversation.pending_since = aware(email.received_at)
        if reopened:
            conversation.reopened_at, conversation.reopened_by_name = utcnow(), None
            self.audit(conversation, "conversation_reopened", reason="The customer wrote again")
        conversation.status = AWAITING
        received_at = aware(email.received_at)
        conversation.last_customer_message_at = max(
            received_at, aware(conversation.last_customer_message_at) or received_at
        )
        conversation.last_activity_at = utcnow()
        message = self._add_inbound(conversation, email, "customer", match.sender_differs)
        self.audit(
            conversation,
            "email_linked" if linked_by else "email_received",
            user=linked_by,
            details={"matched_by": match.method, "sender_differs": match.sender_differs},
            inbound_email_id=email.id,
        )
        self._changed(
            "received",
            conversation,
            message,
            new_inquiry=new_inquiry,
            reopened=reopened,
            linked=linked_by is not None,
        )
        return message

    def add_automatic(
        self, email: PayflowInboundEmailModel, match: Match
    ) -> PayflowConversationMessageModel | None:
        """An out-of-office or bounce: shown in an existing history, and nothing else."""
        conversation = None
        if match.thread_conversation_id:
            conversation = self.db.get(PayflowConversationModel, match.thread_conversation_id)
        if conversation is None and match.account is not None:
            conversation = (
                self.db.query(PayflowConversationModel)
                .filter_by(account_id=match.account.id)
                .order_by(PayflowConversationModel.id.desc())
                .first()
            )
        if conversation is None:
            return None
        return self._add_inbound(conversation, email, "auto_reply", match.sender_differs)

    # --- Agent ------------------------------------------------------------------------

    def mark_agent_replied(
        self, conversation: PayflowConversationModel, message: PayflowConversationMessageModel
    ) -> None:
        """SendGrid accepted the agent's email."""
        self.lock(conversation)
        sent_at = aware(message.dispatched_at) or utcnow()
        since = aware(conversation.pending_since)
        message.send_status, message.failure_reason = "sent", None
        if since is not None:
            message.response_minutes = max(0, int((sent_at - since).total_seconds() // 60))
        conversation.version += 1
        conversation.last_activity_at = utcnow()
        self.audit(
            conversation,
            "agent_reply_sent",
            user_id=message.agent_user_id,
            user_name=message.agent_name,
            details={"message_id": message.id},
        )
        if conversation.status == CLOSED:  # closed while the email was on its way
            return
        conversation.status, conversation.pending_since = REPLIED, None
        self._changed("agent_replied", conversation, message)
        newer = self._latest(conversation, "customer", after=message.id)
        if newer is not None:  # the customer wrote again before this answer was out
            conversation.status, conversation.pending_since = AWAITING, aware(newer.at)
            self._changed("received", conversation, newer, new_inquiry=True, reopened=False)

    def back_to_awaiting(
        self,
        conversation: PayflowConversationModel,
        message: PayflowConversationMessageModel,
        reason: str,
    ) -> None:
        """The agent's email did not arrive. It decides the status only when it had counted
        as the latest answer, or when nothing else answers the customer's last message."""
        from app.modules.payflow.services.replies.acknowledgment import AcknowledgmentService

        self.lock(conversation)
        had_counted = message.send_status == "sent"
        message.send_status, message.failure_reason = "failed", reason
        # The reason can quote the customer's address, so it stays with the message.
        self.audit(
            conversation,
            "agent_reply_failed",
            details={"message_id": message.id, "after_sending": had_counted},
        )
        question = self._latest(conversation, "customer", after=0)
        answer = self._latest(conversation, "agent", after=question.id if question else 0)
        was_latest = had_counted and (
            self._latest(conversation, "agent", after=message.id) is None
        )
        if conversation.status == REPLIED and (was_latest or answer is None):
            conversation.status = AWAITING
            conversation.pending_since = conversation.last_customer_message_at
            self._changed("reply_failed", conversation, message)
        elif conversation.status == CLOSED and was_latest:
            # Closed in the belief that the customer had been answered.
            if self._open_for(conversation.account_id) is None:
                conversation.status = AWAITING
                conversation.pending_since = conversation.last_customer_message_at
                conversation.version += 1
                conversation.reopened_at = conversation.last_activity_at = utcnow()
                conversation.reopened_by_name = None
                self.audit(
                    conversation,
                    "conversation_reopened",
                    reason="The last reply was not delivered.",
                    details={"message_id": message.id},
                )
            self._changed("reply_failed", conversation, message)
        AcknowledgmentService(self.db).recheck(conversation)

    def close(
        self,
        conversation: PayflowConversationModel,
        user: UserModel,
        expected_version: int | None = None,
    ) -> None:
        self.lock(conversation)
        if conversation.status == CLOSED:
            raise ReplyError(
                "conversation_closed", "This conversation is already closed.", status_code=409
            )
        self.assert_nothing_outgoing(conversation)
        self.assert_version(conversation, expected_version)
        conversation.status, conversation.pending_since = CLOSED, None
        conversation.version += 1
        conversation.closed_at = conversation.last_activity_at = utcnow()
        conversation.closed_by_user_id, conversation.closed_by_name = user.id, user.full_name
        self.audit(conversation, "conversation_closed", user=user)
        self._changed("closed", conversation)

    def reopen(self, conversation: PayflowConversationModel, user: UserModel) -> None:
        self.lock(conversation)
        if conversation.status != CLOSED:
            raise ReplyError(
                "conversation_open", "This conversation is already open.", status_code=409
            )
        if self._open_for(conversation.account_id) is not None:
            raise ReplyError(
                "other_conversation_open",
                "This customer has another open conversation. Please use that one.",
                status_code=409,
            )
        conversation.status, conversation.pending_since = AWAITING, utcnow()
        conversation.version += 1
        conversation.reopened_at = conversation.last_activity_at = utcnow()
        conversation.reopened_by_name = user.full_name
        self.audit(conversation, "conversation_reopened", user=user)
        self._changed("reopened", conversation)

    # --- Shared -----------------------------------------------------------------------

    def assert_version(self, conversation: PayflowConversationModel, expected: int | None) -> None:
        """Refuse to act on a conversation that moved on since the user loaded it."""
        if expected is not None and expected != conversation.version:
            raise ReplyError(
                "conversation_changed",
                "This conversation has changed. Please review the latest messages first.",
                status_code=409,
                errors=[
                    {
                        "current_version": conversation.version,
                        "last_agent_reply": self.last_agent_reply(conversation),
                    }
                ],
            )

    def last_agent_reply(self, conversation: PayflowConversationModel) -> dict | None:
        row = (
            self.db.query(PayflowConversationMessageModel)
            .filter_by(conversation_id=conversation.id, kind="agent", send_status="sent")
            .order_by(PayflowConversationMessageModel.id.desc())
            .first()
        )
        if row is None:
            return None
        return {"user_name": row.agent_name, "at": aware(row.dispatched_at or row.at).isoformat()}

    def outgoing(self, conversation: PayflowConversationModel) -> PayflowConversationMessageModel | None:
        """An agent's email that is being sent, or may have been sent."""
        return (
            self.db.query(PayflowConversationMessageModel)
            .filter(
                PayflowConversationMessageModel.conversation_id == conversation.id,
                PayflowConversationMessageModel.kind == "agent",
                PayflowConversationMessageModel.send_status.in_(("sending", "unconfirmed")),
            )
            .first()
        )

    def in_review(
        self, conversation: PayflowConversationModel
    ) -> PayflowConversationMessageModel | None:
        """An agent's answer that waits for a reviewer."""
        return (
            self.db.query(PayflowConversationMessageModel)
            .filter_by(conversation_id=conversation.id, kind="agent", send_status="in_review")
            .first()
        )

    def assert_nothing_in_review(
        self, conversation: PayflowConversationModel, *, of: UserModel | None = None
    ) -> None:
        """``of``: only that person's own answer counts."""
        waiting = self.in_review(conversation)
        if waiting is None or (of is not None and waiting.agent_user_id != of.id):
            return
        raise ReplyError(
            "reply_in_review",
            "A reply is waiting for review. It has to be decided or withdrawn first.",
            status_code=409,
            errors=[{"message_id": waiting.id, "user_name": waiting.agent_name}],
        )

    def assert_nothing_outgoing(self, conversation: PayflowConversationModel) -> None:
        """One answer at a time, and no closing before its result is known."""
        self.assert_nothing_in_review(conversation)
        going = self.outgoing(conversation)
        if going is None:
            return
        waiting = going.send_status == "unconfirmed"
        raise ReplyError(
            "reply_unconfirmed" if waiting else "reply_in_progress",
            "It is not known whether the last reply went out. Please confirm that first."
            if waiting
            else "Another reply is being sent right now.",
            status_code=409,
            errors=[{"message_id": going.id, "user_name": going.agent_name}],
        )

    def lock(self, conversation: PayflowConversationModel) -> None:
        """Wait for anyone else changing it, then continue from what they left."""
        self.db.flush()
        self.db.refresh(conversation, with_for_update={"of": PayflowConversationModel})

    def audit(
        self,
        conversation: PayflowConversationModel | None,
        action: str,
        *,
        user: UserModel | None = None,
        user_id=None,
        user_name: str | None = None,
        reason: str | None = None,
        details: dict | None = None,
        inbound_email_id: int | None = None,
        account_id: int | None = None,
    ) -> None:
        """No user means PayFlow itself. Never put message text or addresses in here."""
        self.db.add(
            PayflowConversationAuditModel(
                conversation_id=conversation.id if conversation else None,
                account_id=conversation.account_id if conversation else account_id,
                inbound_email_id=inbound_email_id,
                action=action,
                actor_user_id=user.id if user else user_id,
                actor_name=user.full_name if user else user_name,
                reason=reason,
                details=details,
                created_at=utcnow(),
            )
        )
        self.db.flush()

    def _changed(
        self,
        event: str,
        conversation: PayflowConversationModel,
        message: PayflowConversationMessageModel | None = None,
        **details,
    ) -> None:
        """received | agent_replied | reply_failed | closed | reopened"""
        from app.modules.payflow.services.replies import notifications
        from app.modules.payflow.services.replies.acknowledgment import AcknowledgmentService

        self.db.flush()
        AcknowledgmentService(self.db).on_change(event, conversation, message, details)
        notifications.on_change(self.db, event, conversation, message, details)

    def _open_for(self, account_id: int) -> PayflowConversationModel | None:
        return (
            self.db.query(PayflowConversationModel)
            .filter(
                PayflowConversationModel.account_id == account_id,
                PayflowConversationModel.status != CLOSED,
            )
            .populate_existing()
            .with_for_update(of=PayflowConversationModel)
            .first()
        )

    def _conversation_for(
        self,
        account: PayflowAccountModel,
        email: PayflowInboundEmailModel,
        match: Match,
        linked_by: UserModel | None,
    ) -> tuple[PayflowConversationModel, bool]:
        """(locked conversation, whether it is new)"""
        open_now = self._open_for(account.id)
        if open_now is not None:
            return open_now, False
        try:
            with self.db.begin_nested():
                thread = None
                if match.thread_conversation_id:
                    thread = self.db.get(PayflowConversationModel, match.thread_conversation_id)
                if thread is not None and thread.account_id == account.id:
                    self.lock(thread)
                    return thread, False
                # A person linked it: answer where the customer wrote from.
                own = (account.email or "").strip()
                address = email.from_email if linked_by or not own else own
                conversation = PayflowConversationModel(
                    code=f"CR-{uuid4().hex[:8].upper()}",
                    client_id=account.client_id,
                    account_id=account.id,
                    customer_email=address,
                    subject=email.subject,
                    original_communication_id=match.communication_id,
                    status=AWAITING,
                    version=1,
                    last_activity_at=utcnow(),
                )
                self.db.add(conversation)
                self.db.flush()
                return conversation, True
        except IntegrityError:  # another email of this customer was faster
            open_now = self._open_for(account.id)
            if open_now is None:
                raise
            return open_now, False

    def _add_inbound(
        self,
        conversation: PayflowConversationModel,
        email: PayflowInboundEmailModel,
        kind: str,
        sender_differs: bool,
    ) -> PayflowConversationMessageModel:
        message = PayflowConversationMessageModel(
            conversation_id=conversation.id,
            kind=kind,
            direction="inbound",
            from_email=email.from_email,
            from_name=email.from_name,
            to_email=next(iter(email.recipients or []), None),
            subject=email.subject,
            text=email.text,
            new_text=email.new_text,
            html=email.html,
            message_id=email.message_id,
            sender_differs=sender_differs,
            send_status="received",
            inbound_email_id=email.id,
            at=email.received_at,
        )
        self.db.add(message)
        self.db.flush()
        self.db.query(PayflowConversationAttachmentModel).filter_by(
            inbound_email_id=email.id
        ).update(
            {"conversation_id": conversation.id, "message_id": message.id},
            synchronize_session=False,
        )
        email.conversation_id = conversation.id
        return message

    def _latest(
        self, conversation: PayflowConversationModel, kind: str, *, after: int
    ) -> PayflowConversationMessageModel | None:
        """The newest message of this kind written after that one."""
        query = self.db.query(PayflowConversationMessageModel).filter(
            PayflowConversationMessageModel.conversation_id == conversation.id,
            PayflowConversationMessageModel.kind == kind,
            PayflowConversationMessageModel.id > after,
        )
        if kind == "agent":
            query = query.filter(PayflowConversationMessageModel.send_status.not_in(NOT_OUT))
        return query.order_by(PayflowConversationMessageModel.id.desc()).first()
