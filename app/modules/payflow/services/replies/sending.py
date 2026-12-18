"""Sending an agent's answer.

The message is saved as ``sending`` and committed before SendGrid is called. So whatever
happens next, PayFlow knows an email may be on its way and never sends it a second time:

sending -> sent          SendGrid accepted it
        -> failed        SendGrid refused it, or was never reached
        -> unconfirmed   no answer; a person or a delivery event settles it
"""

from __future__ import annotations

import logging
import re
from datetime import timedelta
from html import escape
from types import SimpleNamespace
from typing import Any, Literal
from uuid import uuid4

from sqlalchemy import true
from sqlalchemy.orm import Session

from app.core.exceptions import AppError, NotFoundError
from app.infrastructure.database.models import (
    PayflowConversationAttachmentModel,
    PayflowConversationAuditModel,
    PayflowConversationMessageModel,
    PayflowConversationModel,
    UserModel,
)
from app.infrastructure.email.collection_provider import (
    EmailAttachment,
    outcome_unknown,
    send_collection_email,
)
from app.infrastructure.storage.private_files import open_private
from app.modules.payflow.reply_schemas import ReplyError
from app.modules.payflow.services.replies.acknowledgment import AcknowledgmentService
from app.modules.payflow.services.replies.addresses import reply_to_for
from app.modules.payflow.services.replies.compose import (
    MAX_SUBJECT,
    DraftService,
    SenderOption,
    body_to_html,
    body_to_text,
    choose_sender,
    validate_reply,
)
from app.modules.payflow.services.replies.eligibility import check_reply_eligibility
from app.modules.payflow.services.replies.queries import CORRECT_INTENT, SEND, ReplyQueries
from app.modules.payflow.services.replies.state import CLOSED, ConversationState, utcnow
from app.modules.payflow.services.reply_assist.outcomes import check_choices, record_outcome

logger = logging.getLogger("app.payflow.replies.sending")

NOT_SENT = "The email provider did not accept the message. Your draft is kept; please try again."
_MESSAGE_ID = re.compile(r"<[^<>\s]{1,400}>")
_ARRIVED = {"processed", "delivered", "open", "opened", "click", "clicked"}
_LOST = {"bounce", "bounced", "dropped", "failed"}
_COMPLAINTS = {"spamreport", "spam", "unsubscribe", "group_unsubscribe"}

Message = PayflowConversationMessageModel
Conversation = PayflowConversationModel


def thread_headers(
    db: Session, conversation: Conversation, message_id: str, *, before: int | None = None
) -> dict[str, str]:
    """So the customer's mail app shows the answer under their own email."""
    earlier = (
        db.query(Message.kind, Message.message_id)
        .filter(
            Message.conversation_id == conversation.id,
            Message.send_status != "failed",
            Message.id < before if before else true(),
        )
        .order_by(Message.id.desc())
        .limit(10)
        .all()
    )
    known = [(kind, i) for kind, i in earlier if i and _MESSAGE_ID.fullmatch(i)]
    headers = {"Message-ID": message_id}
    answered = next((i for kind, i in known if kind == "customer"), None)
    if answered:
        headers["In-Reply-To"] = answered
        headers["References"] = " ".join(i for _, i in reversed(known))
    return headers


def new_message_id(from_email: str) -> str:
    return f"<pf-{uuid4().hex}@{from_email.rpartition('@')[2]}>"


class ReplySendService:
    def __init__(self, db: Session):
        self.db = db
        self.queries = ReplyQueries(db)
        self.state = ConversationState(db)
        self.drafts = DraftService(db)

    # --- Agent ------------------------------------------------------------------------

    def send(
        self,
        user: UserModel,
        conversation_id: int,
        *,
        subject: str,
        body: str,
        sender_identity_id: int | None,
        attachment_ids: list[int],
        include_payment_link: bool,
        expected_version: int,
        idempotency_key: str,
        ai_draft_id: int | None = None,
        intent: str | None = None,
    ) -> dict[str, Any]:
        """`ai_draft_id`: the AI draft the text started from; `intent`: what the customer's email is about,
        as the agent says (both kept for evaluating the AI, reply_assist/outcomes.py)."""
        row = self.queries.get(user, conversation_id, SEND)
        self.state.lock(row)
        earlier = (
            self.db.query(Message)
            .filter_by(conversation_id=row.id, idempotency_key=idempotency_key)
            .first()
        )
        if earlier is not None:
            return self._result(user, row, earlier)
        self._assert_free(row, expected_version)
        files = self._files(row, user, attachment_ids)
        sender, link = self._check(
            row, user, subject, body, sender_identity_id, include_payment_link,
            ai_draft_id=ai_draft_id, intent=intent,
        )  # fmt: skip

        text, html = body_to_text(body.strip()), body_to_html(body)
        stored = body.strip()
        if link:
            line = f"Pay securely: {link}"
            text, stored = f"{text}\n\n{line}", f"{stored}\n\n{line}"
            href = escape(link, quote=True)
            html += f'<p style="margin:0 0 14px; font-size:14px;">Pay securely: <a href="{href}">{href}</a></p>'
        subject = " ".join(subject.split())[:MAX_SUBJECT]
        now = utcnow()
        message_id = new_message_id(sender.email)
        headers = thread_headers(self.db, row, message_id)
        message = Message(
            conversation_id=row.id,
            kind="agent",
            direction="outbound",
            from_email=sender.email,
            from_name=sender.name,
            to_email=row.customer_email,
            subject=subject,
            text=stored,
            html=html,
            message_id=message_id,
            send_status="sending",
            sender_identity_id=sender.id,
            agent_user_id=user.id,
            agent_name=user.full_name,
            dispatched_at=now,
            idempotency_key=idempotency_key,
            at=now,
        )
        self.db.add(message)
        self.db.flush()
        for file, _ in files:
            file.message_id = message.id
        record_outcome(
            self.db, row, message, user, body=body.strip(), ai_draft_id=ai_draft_id, intent=intent
        )
        # Kept until the email is out, so a failure never costs the agent their text.
        self.drafts.save(
            row, user, subject=subject, body=body, sender_identity_id=sender_identity_id,
            ai_draft_id=ai_draft_id,
        )  # fmt: skip
        reply_to = reply_to_for(
            self.db, client=row.client, account=row.account, conversation_id=row.id
        )
        self.db.commit()

        sent = send_collection_email(
            self.db,
            to_email=message.to_email,
            subject=subject,
            body=text,
            html_body=html,
            email_type="conversation_reply",
            custom_args={"conversation_message_id": str(message.id)},
            from_email=sender.email,
            from_name=sender.name,
            api_key=sender.api_key,
            reply_to=reply_to,
            headers=headers,
            attachments=[a for _, a in files] or None,
            commit=False,
        )
        self._store_answer(row, message, sent)
        self.db.commit()
        return self._result(user, row, message)

    def confirm(
        self,
        user: UserModel,
        conversation_id: int,
        message_id: int,
        *,
        outcome: Literal["sent", "not_sent"],
    ) -> dict[str, Any]:
        """A person found out whether an unconfirmed email went out."""
        row = self.queries.get(user, conversation_id, SEND)
        self.state.lock(row)
        message = self.db.get(Message, message_id)
        if message is None or message.conversation_id != row.id or message.kind != "agent":
            raise NotFoundError("Message not found")
        self.db.refresh(message)
        if message.send_status != "unconfirmed":
            raise ReplyError(
                "already_settled", "The result of this email is already known.", status_code=409
            )
        self.state.audit(
            row, "agent_reply_confirmed", user=user,
            details={"message_id": message.id, "outcome": outcome},
        )  # fmt: skip
        if outcome == "sent":
            self._arrived(row, message)
        else:
            self._lost(row, message, f"{user.full_name} confirmed that it was not sent.")
        self.db.commit()
        return self._result(user, row, message, settled=True)

    # --- Worker and SendGrid ----------------------------------------------------------

    def mark_stuck(self, *, older_than_minutes: int = 10) -> int:
        """The process died while sending: nobody knows, so nothing is sent again."""
        limit = utcnow() - timedelta(minutes=older_than_minutes)
        ids = (
            self.db.query(Message.id, Message.conversation_id)
            .filter(
                Message.kind == "agent",
                Message.send_status == "sending",
                Message.dispatched_at < limit,
            )
            .all()
        )
        marked = 0
        for message_id, conversation_id in ids:
            row, message = self._locked(conversation_id, message_id)
            if message.send_status == "sending":
                self._unconfirmed(row, message)
                marked += 1
            self.db.commit()
        return marked

    def apply_delivery_event(self, message_id: int, event: str, reason: str | None) -> bool:
        """What SendGrid reports later. Repeated events change nothing. Does not commit."""
        found = self.db.get(Message, message_id)
        if found is None:
            return False
        row, message = self._locked(found.conversation_id, message_id)
        if event in _COMPLAINTS:
            self._complaint(row, message, event)
        reason = (reason or "The email could not be delivered.")[:500]
        if message.kind == "ack" and event in _ARRIVED | _COMPLAINTS | _LOST:
            AcknowledgmentService(self.db).apply_delivery_event(
                row, message, arrived=event not in _LOST, reason=reason
            )
        if message.kind != "agent":
            return True
        if event in _ARRIVED | _COMPLAINTS and message.send_status in ("sending", "unconfirmed"):
            self._arrived(row, message)
        elif event in _LOST and message.send_status != "failed":
            self._lost(row, message, reason)
        return True

    def _complaint(self, row: Conversation, message: Message, event: str) -> None:
        from app.modules.payflow.services.communication_service import PayflowCommunicationService

        details = {"message_id": message.id, "event": event}
        seen = self.db.query(PayflowConversationAuditModel).filter_by(
            conversation_id=row.id, action="email_complaint"
        )
        if any(a.details == details for a in seen):
            return
        self.state.audit(row, "email_complaint", details=details)
        # The same result as for a collection email: another From address, or no email at all.
        PayflowCommunicationService(self.db).react_to_complaint(
            row.account,
            SimpleNamespace(
                id=None,
                client_id=row.client_id,
                run_id=None,
                sender_identity_id=message.sender_identity_id,
                from_email=message.from_email,
                restriction_reason=None,
            ),
            event,
            reference=f"conversation-message-{message.id}",
        )

    # --- Parts ------------------------------------------------------------------------

    def _locked(self, conversation_id: int, message_id: int) -> tuple[Conversation, Message]:
        row = self.db.get(Conversation, conversation_id)
        self.state.lock(row)
        message = self.db.get(Message, message_id)
        self.db.refresh(message)
        return row, message

    def _assert_free(self, row: Conversation, expected_version: int) -> None:
        if row.status == CLOSED:
            raise ReplyError(
                "conversation_closed",
                "This conversation is closed. Reopen it before replying.",
                status_code=409,
            )
        self.state.assert_nothing_outgoing(row)
        self.state.assert_version(row, expected_version)

    def _files(
        self, row: Conversation, user: UserModel, ids: list[int]
    ) -> list[tuple[PayflowConversationAttachmentModel, EmailAttachment]]:
        own = {f.id: f for f in self.drafts.files(self.drafts.find(row.id, user))}
        if not set(ids) <= own.keys():
            raise NotFoundError("File not found")
        return [
            (file, EmailAttachment(file.file_name, file.content_type, open_private(file.path)))
            for file in (own[i] for i in dict.fromkeys(ids))
        ]

    def _check(
        self,
        row: Conversation,
        user: UserModel,
        subject: str,
        body: str,
        sender_identity_id: int | None,
        include_payment_link: bool,
        *,
        ai_draft_id: int | None = None,
        intent: str | None = None,
    ) -> tuple[SenderOption, str | None]:
        errors = validate_reply(
            self.db, row, subject=subject, body=body, sender_identity_id=sender_identity_id
        )
        may_correct = self.queries.access.can(user, CORRECT_INTENT, row.client_id)
        errors += check_choices(self.db, row, ai_draft_id, intent, may_correct=may_correct)
        link = None
        if include_payment_link:
            link = self._payment_link(row)
            if link is None:
                errors.append(
                    {
                        "field": "include_payment_link",
                        "code": "payment_link_unavailable",
                        "message": "A payment link is not available for this account.",
                    }
                )
        allowed = check_reply_eligibility(self.db, row.account, message_text=body, record=not errors)
        if errors:
            if not allowed.ok:
                errors.append(
                    {
                        "field": None,
                        "code": "restricted",
                        "message": f"Communication restriction: {allowed.reason}",
                    }
                )
            raise ReplyError("reply_invalid", errors[0]["message"], errors=errors)
        if not allowed.ok:
            self.state.audit(row, "agent_reply_blocked", user=user, reason=allowed.reason)
            self.db.commit()
            raise ReplyError(
                "reply_blocked",
                f"Reply blocked — not sent. {allowed.reason}",
                errors=[
                    {"next_at": allowed.next_at.isoformat() if allowed.next_at else None}
                ],
            )
        return choose_sender(self.db, row, sender_identity_id), link

    def _payment_link(self, row: Conversation) -> str | None:
        from app.modules.payflow.services.payment_link_service import PayflowPaymentLinkService

        if float(row.account.outstanding_balance or 0) <= 0:
            return None
        service = PayflowPaymentLinkService(self.db)
        try:
            return service.public_url(service.ensure_active_link(row.account, commit=False))
        except AppError:
            return None

    def _store_answer(self, row: Conversation, message: Message, sent: Any) -> None:
        row, message = self._locked(row.id, message.id)
        message.provider_message_id = sent.provider_message_id
        if message.send_status not in ("sending", "unconfirmed"):
            return  # a delivery event was faster
        if sent.status != "failed":
            self._arrived(row, message)
        elif outcome_unknown(sent.error):
            self._unconfirmed(row, message)
        else:
            logger.warning("reply %s refused: %s", message.id, (sent.error or "").split(":")[0])
            self._lost(row, message, NOT_SENT)

    def _arrived(self, row: Conversation, message: Message) -> None:
        self.state.mark_agent_replied(row, message)
        for file in self.db.query(PayflowConversationAttachmentModel).filter_by(
            message_id=message.id
        ):
            file.draft_id = None
        self.db.flush()
        writer = SimpleNamespace(id=message.agent_user_id)
        if writer.id is not None:
            self.drafts.discard(row.id, writer)

    def _lost(self, row: Conversation, message: Message, reason: str) -> None:
        self.state.back_to_awaiting(row, message, reason)
        # Files that are still in the draft go back to it.
        self.db.query(PayflowConversationAttachmentModel).filter(
            PayflowConversationAttachmentModel.message_id == message.id,
            PayflowConversationAttachmentModel.draft_id.is_not(None),
        ).update({"message_id": None}, synchronize_session="fetch")

    def _unconfirmed(self, row: Conversation, message: Message) -> None:
        message.send_status = "unconfirmed"
        message.failure_reason = "The email provider did not answer. This reply may have been sent."
        self.state.audit(row, "agent_reply_unconfirmed", details={"message_id": message.id})

    def _result(
        self, user: UserModel, row: Conversation, message: Message, *, settled: bool = False
    ) -> dict[str, Any]:
        if message.send_status == "failed" and not settled:
            raise ReplyError("reply_not_sent", NOT_SENT, status_code=502)
        item = next(i for i in self.queries.trail(row) if i["message_id"] == message.id)
        return {"message": item, "conversation": self.queries.detail(user, row)}
