"""The automated acknowledgment: one fixed, approved text when nobody answered in time.

A job per timer checks everything again when it runs. Whenever the due time changes a new job is
added; an old one then finds that it is too early, or that the inquiry (``cycle``) is over.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.exceptions import ValidationAppError
from app.infrastructure.database.models import (
    PayflowClientModel,
    PayflowConversationMessageModel,
    PayflowConversationModel,
    UserModel,
)
from app.infrastructure.email.collection_provider import outcome_unknown, send_collection_email
from app.modules.payflow.services.replies.addresses import reply_to_for
from app.modules.payflow.services.replies.compose import (
    body_to_html,
    body_to_text,
    choose_sender,
    reply_subject,
)
from app.modules.payflow.services.replies.eligibility import check_reply_eligibility
from app.modules.payflow.services.replies.queries import ACK_CLOSED
from app.modules.payflow.services.replies.state import AWAITING, ConversationState, aware, utcnow
from app.modules.payflow.services.workflow_queue import enqueue_job
from app.shared.enums import PayflowWorkflowJobType

DEFAULT_TEMPLATE = (
    "Thank you for contacting us. We have received your message, and our team will review "
    "your inquiry and respond as soon as possible."
)
DEFAULT_WAIT = 30
MAX_WAIT = 1440
MAX_TEMPLATE = 5000
MAX_PER_DAY = 5

PENDING = "pending"
OFF = "Automated acknowledgment is turned off for this Client."
SENDER_DIFFERS = "The email came from an address that is not on the account."
REOPENED = "An agent reopened this conversation."
REFUSED = "The email provider did not accept the acknowledgment."
NO_ANSWER = "The email provider did not answer. The acknowledgment was not sent again."
NO_SENDER = "This Client has no verified, enabled sender identity."
# A "being sent" message younger than this may still be in another worker's hands.
_BUSY = timedelta(minutes=2)

Conversation = PayflowConversationModel
Message = PayflowConversationMessageModel


class AcknowledgmentNotSent(Exception):
    """Makes the worker try again. Carries no customer data."""


# --- Client settings --------------------------------------------------------------------


def reply_settings(client: PayflowClientModel | None) -> dict[str, Any]:
    """Off until someone saves it on. The text is filled in, so that they can approve it."""
    return {
        "enabled": False,
        "wait_minutes": DEFAULT_WAIT,
        "template": DEFAULT_TEMPLATE,
        "approved_by": None,
        "approved_at": None,
        **((client.inbound_reply_settings if client else None) or {}),
    }


def save_reply_settings(
    db: Session, client: PayflowClientModel, values: Any, actor: UserModel | None
) -> None:
    """Saving a change is the approval. Does not commit."""
    if not isinstance(values, dict):
        raise ValidationAppError("inbound_reply_settings must be an object")
    old = reply_settings(client)
    new = {
        name: values[name] if values.get(name) is not None else old[name]
        for name in ("enabled", "wait_minutes", "template")
    }
    if not isinstance(new["enabled"], bool):
        raise ValidationAppError("Automated acknowledgment must be on or off.")
    wait = new["wait_minutes"]
    if type(wait) is not int or not 1 <= wait <= MAX_WAIT:
        raise ValidationAppError(
            f"The acknowledgment waiting period must be a whole number from 1 to {MAX_WAIT} minutes."
        )
    if not isinstance(new["template"], str) or len(new["template"]) > MAX_TEMPLATE:
        raise ValidationAppError(
            f"The acknowledgment text can have at most {MAX_TEMPLATE} characters."
        )
    new["template"] = new["template"].strip()
    if new["enabled"] and not new["template"]:
        raise ValidationAppError("Add the acknowledgment text before turning it on.")
    if all(new[name] == old[name] for name in new):
        return
    client.inbound_reply_settings = {
        **new,
        "approved_by": actor.full_name if actor else None,
        "approved_at": utcnow().isoformat(),
    }
    db.flush()
    AcknowledgmentService(db).settings_changed(client)


# --- The timer --------------------------------------------------------------------------


class AcknowledgmentService:
    def __init__(self, db: Session):
        self.db = db
        self.state = ConversationState(db)

    def on_change(
        self, event: str, conversation: Conversation, message: Message | None, details: dict
    ) -> None:
        """Called for every change of a conversation, while it is locked."""
        if event == "received":
            # One per inquiry. An inquiry that had no timer gets one with the next email.
            if details.get("new_inquiry") or conversation.ack_status == "not_applicable":
                self.start(conversation, message, linked=details.get("linked", False))
        elif event == "agent_replied":
            self.suppress(conversation, "agent_replied")
        elif event == "closed":
            self.suppress(conversation, ACK_CLOSED)
        elif event == "reopened":
            self._set(conversation, "not_applicable", REOPENED)

    def start(self, conversation: Conversation, message: Message, *, linked: bool = False) -> None:
        settings = reply_settings(conversation.client)
        conversation.ack_cycle += 1
        if not settings["enabled"]:
            return self._set(conversation, "not_applicable", OFF)
        if message.sender_differs:
            return self._set(conversation, "not_applicable", SENDER_DIFFERS)
        allowed = check_reply_eligibility(
            self.db, conversation.account, message_text=settings["template"]
        )
        if not allowed.ok and not allowed.temporary:
            return self._set(conversation, "blocked", allowed.reason)
        # While pending, ack_at is the moment the waiting period started.
        since = utcnow() if linked else aware(message.at)
        conversation.ack_status, conversation.ack_reason = PENDING, None
        conversation.ack_at = since
        self.state.audit(conversation, "acknowledgment_scheduled")
        self._due(conversation, since + timedelta(minutes=settings["wait_minutes"]))

    def suppress(self, conversation: Conversation, reason: str) -> None:
        if conversation.ack_status == PENDING:
            self._set(conversation, "suppressed", reason)

    def recheck(self, conversation: Conversation) -> None:
        """An agent's reply that held it up was not sent after all."""
        if conversation.ack_status == PENDING:
            self._enqueue(conversation, max(utcnow(), aware(conversation.ack_due_at)))

    def settings_changed(self, client: PayflowClientModel) -> None:
        """Running timers follow the new settings."""
        settings = reply_settings(client)
        waiting = (
            self.db.query(Conversation)
            .filter_by(client_id=client.id, ack_status=PENDING)
            .order_by(Conversation.id)
            .populate_existing()
            .with_for_update(of=Conversation)
        )
        for conversation in waiting.all():
            if not settings["enabled"]:
                self._set(conversation, "not_applicable", OFF)
                self.state.audit(conversation, "acknowledgment_stopped", reason=OFF)
                continue
            due = aware(conversation.ack_at) + timedelta(minutes=settings["wait_minutes"])
            if due != aware(conversation.ack_due_at):
                self._due(conversation, due)

    # --- Worker -----------------------------------------------------------------------

    def send_due(self, conversation_id: int, cycle: int) -> None:
        conversation = self.db.get(Conversation, conversation_id)
        if conversation is None:
            return
        self.state.lock(conversation)
        message = None
        if conversation.ack_status == PENDING and conversation.ack_cycle == cycle:
            message = self._prepare(conversation)
        self.db.commit()  # "being sent" is on record before SendGrid is asked
        if message is not None:
            self._send(conversation, message)

    def give_up(self, conversation_id: int, cycle: int) -> None:
        """No retries left."""
        conversation = self.db.get(Conversation, conversation_id)
        if conversation is None:
            return
        self.state.lock(conversation)
        if conversation.ack_status == PENDING and conversation.ack_cycle == cycle:
            self._set(conversation, "failed", REFUSED)
        self.db.commit()

    def apply_delivery_event(
        self, conversation: Conversation, message: Message, *, arrived: bool, reason: str | None
    ) -> None:
        """SendGrid's later report about an acknowledgment. The conversation is locked."""
        if arrived and message.send_status == "unconfirmed":
            self._sent(conversation, message)
        elif not arrived and message.send_status != "failed":
            message.send_status, message.failure_reason = "failed", reason
            if self._is_current(conversation, message):
                self._set(conversation, "failed", "The acknowledgment could not be delivered.")

    # --- Parts ------------------------------------------------------------------------

    def _prepare(self, conversation: Conversation) -> Message | None:
        """The message to send now, or None when it must not or not yet be sent."""
        now = utcnow()
        key = f"ack-{conversation.ack_cycle}"
        message = (
            self.db.query(Message)
            .filter_by(conversation_id=conversation.id, idempotency_key=key)
            .first()
        )
        if message is not None and message.send_status == "sending":
            if aware(message.dispatched_at) > now - _BUSY:
                self._enqueue(conversation, now + _BUSY)
            else:  # the process died: it may have gone out, so it is never repeated
                self._unknown(conversation, message)
            return None
        if aware(conversation.ack_due_at) > now + timedelta(seconds=30):
            return None
        settings = reply_settings(conversation.client)
        if conversation.status != AWAITING:
            return self.suppress(conversation, ACK_CLOSED)
        if not settings["enabled"]:
            return self._set(conversation, "not_applicable", OFF)
        agents_reply = self.state.outgoing(conversation)
        if agents_reply is not None:
            # Unconfirmed: a person or SendGrid settles it, and then this continues (recheck).
            if agents_reply.send_status == "sending":
                self._enqueue(conversation, now + timedelta(minutes=1))
            return None
        if self._sent_today(conversation, now) >= MAX_PER_DAY:
            return self._set(
                conversation,
                "blocked",
                f"This address already received {MAX_PER_DAY} automatic messages in 24 hours.",
            )
        allowed = check_reply_eligibility(
            self.db,
            conversation.account,
            message_text=settings["template"],
            respect_client_hours=True,
            record=True,
        )
        if not allowed.ok:
            if not allowed.temporary or allowed.next_at is None:
                return self._set(conversation, "blocked", allowed.reason)
            conversation.ack_reason = allowed.reason
            return self._due(
                conversation, max(aware(allowed.next_at), now + timedelta(minutes=1))
            )
        sender = choose_sender(self.db, conversation, None)
        if sender is None:
            return self._set(conversation, "failed", NO_SENDER)

        conversation.ack_reason = None
        if message is None:
            message = Message(
                conversation_id=conversation.id,
                kind="ack",
                direction="outbound",
                idempotency_key=key,
                at=now,
            )
            self.db.add(message)
        message.from_email, message.from_name = sender.email, sender.name
        message.sender_identity_id = sender.id
        message.to_email = conversation.customer_email
        message.subject = reply_subject(conversation)
        message.text, message.html = settings["template"], body_to_html(settings["template"])
        message.send_status, message.failure_reason = "sending", None
        message.at = message.dispatched_at = now
        self.db.flush()
        return message

    def _send(self, conversation: Conversation, message: Message) -> None:
        from app.modules.payflow.services.replies.sending import new_message_id, thread_headers

        sender = choose_sender(self.db, conversation, message.sender_identity_id)
        message.message_id = new_message_id(message.from_email)
        headers = {
            **thread_headers(self.db, conversation, message.message_id, before=message.id),
            # Other mail systems do not answer automatically to this.
            "Auto-Submitted": "auto-replied",
            "X-Auto-Response-Suppress": "All",
        }
        reply_to = reply_to_for(
            self.db,
            client=conversation.client,
            account=conversation.account,
            conversation_id=conversation.id,
        )
        self.db.commit()
        answer = send_collection_email(
            self.db,
            to_email=message.to_email,
            subject=message.subject,
            body=body_to_text(message.text),
            html_body=message.html,
            email_type="conversation_acknowledgment",
            custom_args={"conversation_message_id": str(message.id)},
            from_email=message.from_email,
            from_name=message.from_name,
            api_key=sender.api_key if sender else None,
            reply_to=reply_to,
            headers=headers,
            commit=False,
        )
        self.state.lock(conversation)
        self.db.refresh(message)
        message.provider_message_id = answer.provider_message_id
        if answer.status != "failed":
            self._sent(conversation, message)
        elif outcome_unknown(answer.error):
            self._unknown(conversation, message)
        else:
            message.send_status, message.failure_reason = "failed", REFUSED
            self.db.commit()
            raise AcknowledgmentNotSent(f"acknowledgment {message.id} was not accepted")
        self.db.commit()

    def _sent(self, conversation: Conversation, message: Message) -> None:
        message.send_status, message.failure_reason = "sent", None
        # Also when an agent was faster in the meantime: the customer did get it.
        if self._is_current(conversation, message):
            self._set(conversation, "auto_acknowledged", None)

    def _unknown(self, conversation: Conversation, message: Message) -> None:
        message.send_status, message.failure_reason = "unconfirmed", NO_ANSWER
        if conversation.ack_status == PENDING and self._is_current(conversation, message):
            self._set(conversation, "failed", NO_ANSWER)

    @staticmethod
    def _is_current(conversation: Conversation, message: Message) -> bool:
        return message.idempotency_key == f"ack-{conversation.ack_cycle}"

    def _sent_today(self, conversation: Conversation, now: datetime) -> int:
        return (
            self.db.query(func.count(Message.id))
            .filter(
                Message.kind == "ack",
                func.lower(Message.to_email) == conversation.customer_email.lower(),
                Message.send_status.in_(("sending", "sent", "unconfirmed")),
                Message.at > now - timedelta(hours=24),
            )
            .scalar()
        )

    def _set(self, conversation: Conversation, status: str, reason: str | None) -> None:
        conversation.ack_status, conversation.ack_reason = status, reason
        conversation.ack_at, conversation.ack_due_at = utcnow(), None
        action = {"auto_acknowledged": "sent"}.get(status, status)
        if status != "not_applicable":
            self.state.audit(conversation, f"acknowledgment_{action}", reason=reason)

    def _due(self, conversation: Conversation, due: datetime) -> None:
        conversation.ack_due_at = due
        self._enqueue(conversation, due)

    def _enqueue(self, conversation: Conversation, at: datetime) -> None:
        enqueue_job(
            self.db,
            job_type=PayflowWorkflowJobType.SEND_ACKNOWLEDGMENT.value,
            account_id=conversation.account_id,
            scheduled_at=at,
            payload={"conversation_id": conversation.id, "cycle": conversation.ack_cycle},
        )
