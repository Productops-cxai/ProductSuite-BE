"""Everything the inbox reads. Nothing here changes a conversation.

Access, the same for every method: an item outside the user's clients, portfolios or the
client's retention period does not exist for them (404); one they can see but may not use is 403.
"""

from __future__ import annotations

import math
from datetime import date, datetime, time, timedelta, timezone
from typing import Any

from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.orm import Query, Session, joinedload

from app.core.exceptions import ForbiddenError, NotFoundError
from app.infrastructure.database.models import (
    PayflowAccountModel,
    PayflowClientModel,
    PayflowCommunicationModel,
    PayflowConversationAttachmentModel,
    PayflowConversationAuditModel,
    PayflowConversationDraftModel,
    PayflowConversationMessageModel,
    PayflowConversationModel,
    PayflowConversationReadModel,
    PayflowInboundEmailModel,
    PayflowPaymentLinkModel,
    UserModel,
)
from app.modules.payflow.reply_schemas import ReplyError
from app.modules.payflow.services.access_context_service import AccessContextService
from app.modules.payflow.services.communication_export_service import (
    retention_cutoff,
    retention_days_of,
)
from app.modules.payflow.services.payment_link_service import public_url_for_token
from app.modules.payflow.services.payment_portal_service import PayflowPaymentPortalService
from app.modules.payflow.services.replies.state import (
    AWAITING,
    CLOSED,
    REPLIED,
    ConversationState,
    aware,
    utcnow,
)
from app.modules.payflow.services.workflow_hold_service import WorkflowHoldService
from app.shared.enums import PayflowCommStatus, PayflowPaymentLinkStatus

VIEW = "view_customer_replies"
HISTORY = "view_conversation_history"
SEND = "send_customer_responses"
REVIEW = "approve_human_reviews"

STATUSES = (AWAITING, REPLIED, CLOSED)
ACK_LABELS = {
    "pending": "Pending",
    "auto_acknowledged": "Auto-Acknowledged",
    "suppressed": "Suppressed",
    "blocked": "Blocked",
    "failed": "Failed",
    "not_applicable": "Not Applicable",
}
# ack_reason of a suppressed acknowledgment.
ACK_AGENT_REPLIED = "agent_replied"
ACK_CLOSED = "closed"
_SUPPRESSED_REASONS = {
    ACK_AGENT_REPLIED: "Auto-acknowledgment suppressed — Agent replied directly.",
    ACK_CLOSED: "Conversation closed before the waiting period ended.",
}
PREVIEW_LENGTH = 110
AUDIT = "view_ai_audit_trail"
_ACTIVITY = {
    "email_received": "Customer reply received",
    "email_unmatched": "Email could not be matched to an account",
    "email_linked": "Email linked to this account",
    "email_complaint": "Customer unsubscribed or reported an email as spam",
    "acknowledgment_scheduled": "Automated acknowledgment scheduled",
    "acknowledgment_sent": "Automated acknowledgment sent",
    "acknowledgment_suppressed": "Automated acknowledgment suppressed",
    "acknowledgment_blocked": "Automated acknowledgment blocked",
    "acknowledgment_failed": "Automated acknowledgment failed",
    "acknowledgment_stopped": "Automated acknowledgment stopped",
    "agent_reply_sent": "Agent reply sent",
    "agent_reply_blocked": "Agent reply blocked",
    "agent_reply_submitted": "Agent reply sent for compliance review",
    "agent_reply_approved": "Agent reply approved by reviewer",
    "agent_reply_rejected": "Agent reply rejected by reviewer",
    "agent_reply_withdrawn": "Agent reply withdrawn from review",
    "agent_reply_failed": "Agent reply failed",
    "agent_reply_unconfirmed": "Agent reply result unknown",
    "agent_reply_confirmed": "Agent reply result confirmed",
    "conversation_closed": "Conversation closed",
    "conversation_reopened": "Conversation reopened",
    "workflow_held": "Workflow placed on hold",
    "workflow_resumed": "Workflow resumed",
    "workflow_resume_refused": "Workflow resume refused",
}
MAX_CANDIDATES_SHOWN = 20

Conversation = PayflowConversationModel
Message = PayflowConversationMessageModel
Email = PayflowInboundEmailModel
Account = PayflowAccountModel


def own_words(message: Message | Email) -> str:
    """Without the email they answered. Empty when they sent only that, or only files."""
    return (message.text if message.new_text is None else message.new_text) or ""


def preview_of(message: Message | Email | None) -> str:
    if message is None:
        return ""
    return " ".join(own_words(message).split())[:PREVIEW_LENGTH] or "(No text)"


def acknowledgment_view(
    conversation: Conversation, settings: dict[str, Any], now: datetime
) -> dict[str, Any]:
    status = conversation.ack_status or "not_applicable"
    label, reason = ACK_LABELS[status], conversation.ack_reason
    if status == "suppressed":
        if reason == ACK_AGENT_REPLIED:
            label = "Suppressed — Agent Replied"
        reason = _SUPPRESSED_REASONS.get(reason or "", reason)
    minutes, urgent = None, False
    due = aware(conversation.ack_due_at) if status == "pending" else None
    if due is not None:
        minutes = max(0, math.ceil((due - now).total_seconds() / 60))
        urgent = minutes <= max(5, round(int(settings.get("wait_minutes") or 30) / 5))
    return {
        "status": status,
        "label": label,
        "reason": reason,
        "due_at": due,
        "at": aware(conversation.ack_at),
        "minutes_left": minutes,
        "urgent": urgent,
    }


def workflow_view(workflow: dict[str, Any]) -> dict[str, Any]:
    """WorkflowHoldService.view() as the API shows it."""
    hold = None
    if workflow["on_hold"]:
        hold = {key: workflow[key] for key in ("reason", "remarks", "held_by")}
        hold["held_since"] = aware(workflow["held_since"])
    return {
        "workflow": {
            "name": workflow["workflow"],
            "status": workflow["workflow_status"],
            "next_scheduled": workflow["next_scheduled"],
            "next_scheduled_at": aware(workflow["next_scheduled_at"]),
        },
        "hold": hold,
    }


def delinquency_stage(days_past_due: int | None) -> str | None:
    if not days_past_due or days_past_due < 1:
        return None
    if days_past_due <= 30:
        return "Early stage (1–30 days past due)"
    if days_past_due <= 90:
        return "Mid stage (31–90 days past due)"
    return "Late stage (91+ days past due)"


def attachment_view(row: PayflowConversationAttachmentModel) -> dict[str, Any]:
    return {
        "id": row.id,
        "file_name": row.file_name,
        "content_type": row.content_type,
        "size": row.size,
        "status": row.status,
        "refused_reason": row.refused_reason,
    }


def _named(row) -> dict[str, Any] | None:
    return {"id": row.id, "name": row.name} if row is not None else None


def _moment(value: str | None, *, end: bool) -> datetime | None:
    """A day (the whole of it, UTC) or a full time with its zone."""
    if not value:
        return None
    try:
        if len(value) == 10:
            return datetime.combine(
                date.fromisoformat(value), time.max if end else time.min, timezone.utc
            )
        moment = datetime.fromisoformat(value.replace("Z", "+00:00").replace(" ", "+"))
        return aware(moment).astimezone(timezone.utc)
    except (ValueError, OverflowError):
        raise ReplyError("invalid_filter", "Please enter a valid received date.") from None


class ReplyQueries:
    def __init__(self, db: Session):
        self.db = db
        self.access = AccessContextService(db)

    # --- Access -----------------------------------------------------------------------

    def get(self, user: UserModel, conversation_id: int, permission: str = VIEW) -> Conversation:
        row = self._conversations(user).filter(Conversation.id == conversation_id).first()
        if row is None:
            raise NotFoundError("Conversation not found")
        for code in {VIEW, permission}:
            if not self.access.can(user, code, row.client_id):
                raise ForbiddenError(f"Permission required: {code}")
        return row

    def get_email(self, user: UserModel, email_id: int, permission: str = VIEW) -> Email:
        row = (
            self._emails(user, ("unmatched", "linked")).filter(Email.id == email_id).first()
        )
        if row is None:
            raise NotFoundError("Email not found")
        for code in {VIEW, permission}:
            if not self.access.can(user, code, row.client_id):
                raise ForbiddenError(f"Permission required: {code}")
        return row

    def _client_ids(self, user: UserModel, permission: str | None = None) -> list[int] | None:
        """None: every client."""
        if self.access.is_operations_admin(user):
            return None
        context = self.access.build_context(user)
        if permission is None:
            return list(context["client_ids"])
        held = context["permissions_by_client"]
        return [c for c in context["client_ids"] if permission in held.get(str(c), [])]

    def _require_inbox(self, user: UserModel) -> None:
        if not self.access.can(user, VIEW):
            raise ForbiddenError(f"Permission required: {VIEW}")

    def _conversations(self, user: UserModel, permission: str | None = None) -> Query:
        """Conversations that exist for this user."""
        clients = self._client_ids(user, permission)
        query = (
            self.db.query(Conversation)
            .join(Account, Account.id == Conversation.account_id)
            .options(
                joinedload(Conversation.client),
                joinedload(Conversation.account).joinedload(Account.portfolio),
            )
            .filter(
                self.access.portfolio_scope(user).clause(Account.client_id, Account.portfolio_id),
                self._kept(clients),
            )
        )
        return query if clients is None else query.filter(Conversation.client_id.in_(clients))

    def _kept(self, clients: list[int] | None):
        """Open ones stay; closed ones follow the client's retention period."""
        query = self.db.query(PayflowClientModel)
        if clients is not None:
            query = query.filter(PayflowClientModel.id.in_(clients))
        by_days: dict[int, list[int]] = {}
        for client in query:
            by_days.setdefault(retention_days_of(client), []).append(client.id)
        return or_(
            Conversation.status != CLOSED,
            *(
                and_(
                    Conversation.client_id.in_(ids),
                    Conversation.last_activity_at >= retention_cutoff(days),
                )
                for days, ids in by_days.items()
            ),
        )

    def _emails(self, user: UserModel, statuses: tuple[str, ...], permission: str | None = None):
        """Emails a person has to place, or has placed."""
        query = self.db.query(Email).filter(Email.match_status.in_(statuses))
        clients = self._client_ids(user, permission)
        if clients is None:
            return query
        query = query.filter(Email.client_id.in_(clients))
        scope = self.access.portfolio_scope(user)
        for client_id in scope.restricted_clients:
            allowed = self._emails_in_portfolios(client_id, scope.portfolio_ids(client_id), statuses)
            query = query.filter(or_(Email.client_id != client_id, Email.id.in_(allowed)))
        return query

    def _emails_in_portfolios(
        self, client_id: int, portfolio_ids: list[int], statuses: tuple[str, ...]
    ) -> list[int]:
        """Only where every possible account (or the one it was linked to) is theirs."""
        mine = {
            row[0]
            for row in self.db.query(Account.id).filter(
                Account.client_id == client_id, Account.portfolio_id.in_(portfolio_ids)
            )
        }
        rows = (
            self.db.query(Email.id, Email.candidate_account_ids, Conversation.account_id)
            .outerjoin(Conversation, Conversation.id == Email.conversation_id)
            .filter(Email.client_id == client_id, Email.match_status.in_(statuses))
        )
        result = []
        for email_id, candidates, linked_account in rows:
            possible = {linked_account} if linked_account else set(candidates or [])
            if possible and possible <= mine:
                result.append(email_id)
        return result

    # --- List and counts --------------------------------------------------------------

    def inbox(self, user: UserModel, *, page: int, page_size: int, **filters) -> dict[str, Any]:
        query = self._filtered(user, **filters)
        total = query.order_by(None).count()
        rows = (
            query.order_by(Conversation.last_customer_message_at.desc(), Conversation.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
            .all()
        )
        now = utcnow()
        latest = self._latest_customer_messages([r.id for r in rows])
        unread = self._unread_counts(user, [r.id for r in rows])
        waiting = {
            conversation_id
            for (conversation_id,) in self.db.query(Message.conversation_id).filter(
                Message.conversation_id.in_([r.id for r in rows]),
                Message.send_status == "in_review",
            )
        }
        return {
            "items": [
                {
                    **self._row(r, latest.get(r.id), unread.get(r.id, 0), now),
                    "in_review": r.id in waiting,
                }
                for r in rows
            ],
            "total": total,
            "page": page,
            "page_size": page_size,
            "server_time": now,
        }

    def summary(self, user: UserModel, **filters) -> dict[str, Any]:
        found = self._filtered(user, **filters)
        by_status = dict(
            found.with_entities(Conversation.status, func.count(Conversation.id))
            .group_by(Conversation.status)
            .all()
        )
        unmatched = self._emails(user, ("unmatched",), VIEW)
        if filters.get("client_id"):
            unmatched = unmatched.filter(Email.client_id == filters["client_id"])
        return {
            "total": sum(by_status.values()),
            "awaiting_agent_reply": by_status.get(AWAITING, 0),
            "agent_replied": by_status.get(REPLIED, 0),
            "closed": by_status.get(CLOSED, 0),
            "unread": found.filter(self._is_unread(user)).count(),
            "in_review": found.filter(self._is_in_review()).count(),
            "unmatched": unmatched.count(),
            "server_time": utcnow(),
        }

    def _filtered(
        self,
        user: UserModel,
        *,
        q: str | None = None,
        client_id: int | None = None,
        portfolio_id: int | None = None,
        status: str | None = None,
        ack_status: str | None = None,
        unread: bool | None = None,
        in_review: bool | None = None,
        received_from: str | None = None,
        received_to: str | None = None,
    ) -> Query:
        self._require_inbox(user)
        query = self._conversations(user, VIEW)
        if q and q.strip():
            fields = (
                Account.customer_name,
                Account.account_reference,
                Account.case_reference,
                Conversation.customer_email,
                Conversation.subject,
                Conversation.code,
            )
            query = query.filter(or_(*(f.icontains(q.strip(), autoescape=True) for f in fields)))
        if client_id:
            query = query.filter(Conversation.client_id == client_id)
        if portfolio_id:
            query = query.filter(Account.portfolio_id == portfolio_id)
        if status:
            if status not in STATUSES:
                raise ReplyError("invalid_filter", f"Status must be one of: {', '.join(STATUSES)}")
            query = query.filter(Conversation.status == status)
        if ack_status:
            if ack_status not in ACK_LABELS:
                raise ReplyError(
                    "invalid_filter", f"Acknowledgment must be one of: {', '.join(ACK_LABELS)}"
                )
            query = query.filter(Conversation.ack_status == ack_status)
        if unread is not None:
            query = query.filter(self._is_unread(user) if unread else ~self._is_unread(user))
        if in_review is not None:
            query = query.filter(self._is_in_review() if in_review else ~self._is_in_review())
        start, end = _moment(received_from, end=False), _moment(received_to, end=True)
        if start:
            query = query.filter(Conversation.last_customer_message_at >= start)
        if end:
            query = query.filter(Conversation.last_customer_message_at <= end)
        return query

    def _read_up_to(self, user: UserModel):
        return func.coalesce(
            select(PayflowConversationReadModel.last_message_id)
            .where(
                PayflowConversationReadModel.conversation_id == Message.conversation_id,
                PayflowConversationReadModel.user_id == user.id,
            )
            .correlate(Message)
            .scalar_subquery(),
            0,
        )

    def _is_unread(self, user: UserModel):
        return (
            select(Message.id)
            .where(
                Message.conversation_id == Conversation.id,
                Message.kind == "customer",
                Message.id > self._read_up_to(user),
            )
            .correlate(Conversation)
            .exists()
        )

    @staticmethod
    def _is_in_review():
        return (
            select(Message.id)
            .where(Message.conversation_id == Conversation.id, Message.send_status == "in_review")
            .correlate(Conversation)
            .exists()
        )

    def _unread_counts(self, user: UserModel, ids: list[int]) -> dict[int, int]:
        return dict(
            self.db.query(Message.conversation_id, func.count(Message.id))
            .filter(
                Message.conversation_id.in_(ids),
                Message.kind == "customer",
                Message.id > self._read_up_to(user),
            )
            .group_by(Message.conversation_id)
            .all()
        )

    def _latest_customer_messages(self, ids: list[int]) -> dict[int, Message]:
        order = func.row_number().over(
            partition_by=Message.conversation_id, order_by=(Message.at.desc(), Message.id.desc())
        )
        ranked = (
            select(Message.id, order.label("place"))
            .where(Message.conversation_id.in_(ids), Message.kind == "customer")
            .subquery()
        )
        rows = self.db.query(Message).join(ranked, ranked.c.id == Message.id)
        return {m.conversation_id: m for m in rows.filter(ranked.c.place == 1)}

    def _row(
        self, row: Conversation, latest: Message | None, unread: int, now: datetime
    ) -> dict[str, Any]:
        account = row.account
        return {
            "id": row.id,
            "code": row.code,
            "customer_name": account.customer_name,
            "customer_email": row.customer_email,
            "account_id": account.id,
            "account_reference": account.account_reference,
            "client": _named(row.client),
            "portfolio": _named(account.portfolio),
            "subject": row.subject,
            "preview": preview_of(latest),
            "latest_received_at": aware(row.last_customer_message_at),
            "unread_count": unread,
            "status": row.status,
            "acknowledgment": acknowledgment_view(
                row, row.client.inbound_reply_settings or {}, now
            ),
            "channel": "Email",
        }

    # --- One conversation -------------------------------------------------------------

    def detail(self, user: UserModel, row: Conversation) -> dict[str, Any]:
        now = utcnow()
        latest = self._latest_customer_messages([row.id]).get(row.id)
        unread = self._unread_counts(user, [row.id]).get(row.id, 0)
        workflow = WorkflowHoldService(self.db).view(row.account_id)
        closed = row.status == CLOSED
        waiting = ConversationState(self.db).in_review(row)
        return {
            **self._row(row, latest, unread, now),
            "in_review": waiting is not None,
            "pending_review": waiting and self._pending_review(user, row, waiting),
            "version": row.version,
            "last_agent_reply": ConversationState(self.db).last_agent_reply(row),
            "closed_by": row.closed_by_name if closed else None,
            "closed_at": aware(row.closed_at) if closed else None,
            "reopened_at": aware(row.reopened_at),
            "reopened_by": row.reopened_by_name,
            "intent": None,  # filled by the AI work that follows
            "account": self._account(row.account, row.client),
            **workflow_view(workflow),
            "allowed_actions": self._allowed(user, row, workflow, waiting is not None),
            "server_time": now,
        }

    def _pending_review(
        self, user: UserModel, row: Conversation, message: Message
    ) -> dict[str, Any]:
        """The whole answer, so that a reviewer can decide from the detail alone."""
        files = (
            self.db.query(PayflowConversationAttachmentModel)
            .filter_by(message_id=message.id)
            .order_by(PayflowConversationAttachmentModel.id)
        )
        own = message.agent_user_id == user.id
        return {
            "message_id": message.id,
            "agent_name": message.agent_name,
            "submitted_at": aware(message.at),
            "from": message.from_email,
            "to": message.to_email,
            "subject": message.subject,
            "text": message.text or "",
            "html": message.html,
            "attachments": [attachment_view(f) for f in files],
            "violations": message.violations or [],
            "can_decide": not own and self.access.can(user, REVIEW, row.client_id),
            "can_withdraw": own and self.access.can(user, SEND, row.client_id),
        }

    def _account(self, account: Account, client: PayflowClientModel) -> dict[str, Any]:
        options = PayflowPaymentPortalService(self.db)._client_settings(client)
        return {
            "id": account.id,
            "customer_name": account.customer_name,
            "account_reference": account.account_reference,
            "case_reference": account.case_reference,
            "outstanding_balance": float(account.outstanding_balance or 0),
            "currency": account.currency_code or client.currency_code,
            "days_past_due": account.days_past_due,
            "delinquency_stage": delinquency_stage(account.days_past_due),
            "collection_status": account.collection_status,
            "payment_options": [
                {"label": "Pay in Full", "enabled": bool(options.get("allow_pay_in_full"))},
                {"label": "Partial Payment", "enabled": bool(options.get("allow_partial"))},
                {"label": "Payment Plan", "enabled": bool(options.get("allow_payment_plan"))},
            ],
            "payment_link": self._payment_link(account),
        }

    def _payment_link(self, account: Account) -> dict[str, Any] | None:
        """The link the customer already has. Looking never creates one."""
        if float(account.outstanding_balance or 0) <= 0:
            return None
        link = (
            self.db.query(PayflowPaymentLinkModel)
            .filter(
                PayflowPaymentLinkModel.account_id == account.id,
                PayflowPaymentLinkModel.status == PayflowPaymentLinkStatus.ACTIVE.value,
                PayflowPaymentLinkModel.expires_at > utcnow(),
            )
            .order_by(PayflowPaymentLinkModel.id.desc())
            .first()
        )
        prefix = PayflowPaymentPortalService._PREVIEW_TOKEN_PREFIX
        return link and {
            "url": public_url_for_token(link.token),
            # For staff: not counted as a visit by the customer, and cannot pay.
            "preview_url": public_url_for_token(f"{prefix}{link.token}"),
            "expires_at": aware(link.expires_at),
        }

    def _allowed(
        self, user: UserModel, row: Conversation, workflow: dict[str, Any], in_review: bool
    ) -> dict[str, bool]:
        def can(code: str) -> bool:
            return self.access.can(user, code, row.client_id)

        is_open, held = row.status != CLOSED, workflow["on_hold"]
        return {
            "reply": is_open and not in_review and can(SEND),
            "close": is_open and not in_review and can("close_conversations"),
            "reopen": not is_open and can("close_conversations"),
            "hold": not held and bool(workflow["workflow"]) and can("hold_workflows"),
            "resume": held and can("resume_workflows"),
            "associate": can(SEND),
            "view_history": can(HISTORY),
            "view_audit": can("view_ai_audit_trail"),
        }

    def mark_read(
        self, user: UserModel, row: Conversation, last_message_id: int | None = None
    ) -> int:
        """Returns how many stay unread (arrived after what the user saw)."""
        newest = (
            self.db.query(func.max(Message.id)).filter_by(conversation_id=row.id).scalar() or 0
        )
        seen = min(newest, last_message_id) if last_message_id else newest
        key = {"conversation_id": row.id, "user_id": user.id}
        values = {"last_message_id": seen}
        # Two tabs at the same moment, and an older tab never moves the mark back.
        dialect = postgresql if self.db.get_bind().dialect.name == "postgresql" else sqlite
        insert = dialect.insert(PayflowConversationReadModel).values(**key, **values)
        self.db.execute(
            insert.on_conflict_do_update(
                index_elements=list(key),
                set_=values,
                where=PayflowConversationReadModel.last_message_id < seen,
            )
        )
        return self._unread_counts(user, [row.id]).get(row.id, 0)

    # --- Trail ------------------------------------------------------------------------

    # --- Case Details and activity ----------------------------------------------------

    def case_fields(self, user: UserModel, account: Account) -> dict[str, Any]:
        """What Case Details adds. The caller has checked that the user may see the case."""

        def can(code: str) -> bool:
            return self.access.can(user, code, account.client_id)

        workflow = WorkflowHoldService(self.db).view(account.id)
        held = workflow["on_hold"]
        return {
            "customer_replies": self._case_replies(user, account) if can(VIEW) else None,
            "workflow_hold": {
                **workflow_view(workflow),
                "can_hold": not held and bool(workflow["workflow"]) and can("hold_workflows"),
                "can_resume": held and can("resume_workflows"),
            },
        }

    def _case_replies(self, user: UserModel, account: Account) -> dict[str, Any]:
        mine = self._conversations(user).filter(Conversation.account_id == account.id)
        row = mine.order_by(
            case((Conversation.status == CLOSED, 1), else_=0),
            Conversation.last_activity_at.desc(),
            Conversation.id.desc(),
        ).first()
        latest = self._latest_customer_messages([row.id]).get(row.id) if row else None
        return {
            "total": mine.count(),
            "conversation_id": row.id if row else None,
            "code": row.code if row else None,
            "latest_reply": preview_of(latest) or None,
            "latest_received_at": aware(row.last_customer_message_at) if row else None,
            "status": row.status if row else None,
            "acknowledgment": acknowledgment_view(
                row, row.client.inbound_reply_settings or {}, utcnow()
            )
            if row
            else None,
            "intent": None,  # filled by the AI work that follows
        }

    def activity(self, row: Conversation) -> list[dict[str, Any]]:
        """Who did what, oldest first, with the account's holds. Never any message text."""
        Audit = PayflowConversationAuditModel
        emails = select(Email.id).where(Email.conversation_id == row.id)
        entries = self.db.query(Audit).filter(
            or_(
                Audit.conversation_id == row.id,
                and_(Audit.conversation_id.is_(None), Audit.inbound_email_id.in_(emails)),
                and_(
                    Audit.conversation_id.is_(None),
                    Audit.inbound_email_id.is_(None),
                    Audit.account_id == row.account_id,
                ),
            )
        )
        return [
            {
                "action": entry.action,
                "label": _ACTIVITY.get(entry.action, entry.action),
                "actor": entry.actor_name or "System",
                "at": aware(entry.created_at),
                "reason": _SUPPRESSED_REASONS.get(entry.reason or "", entry.reason),
            }
            for entry in entries.order_by(Audit.id)
        ]

    def trail(self, row: Conversation) -> list[dict[str, Any]]:
        messages = (
            self.db.query(Message)
            .filter_by(conversation_id=row.id)
            .order_by(Message.at, Message.id)
            .all()
        )
        files: dict[int, list] = {}
        for file in (
            self.db.query(PayflowConversationAttachmentModel)
            .filter(PayflowConversationAttachmentModel.message_id.in_([m.id for m in messages]))
            .order_by(PayflowConversationAttachmentModel.id)
        ):
            files.setdefault(file.message_id, []).append(attachment_view(file))
        items = [self._message(row, m, files.get(m.id, [])) for m in messages]
        items += [self._collection_email(c) for c in self._collection_emails(row, messages)]
        return sorted(items, key=lambda item: item["at"])

    def _message(self, row: Conversation, m: Message, files: list) -> dict[str, Any]:
        label = {
            "customer": f"Customer — {row.account.customer_name}",
            "auto_reply": f"Automatic reply — {row.account.customer_name}",
            "ack": "PayFlow — Automated Acknowledgment",
            "agent": f"Agent — {m.agent_name or 'Agent'}",
        }[m.kind]
        return {
            "id": f"m-{m.id}",
            "message_id": m.id,
            "kind": m.kind,
            "sender_label": label,
            "agent_name": m.agent_name,
            "from": m.from_email,
            "to": m.to_email,
            "subject": m.subject,
            "text": own_words(m),
            "full_text": m.text or "",
            "html": m.html,
            "at": aware(m.at),
            "send_status": m.send_status,
            "failure_reason": m.failure_reason,
            "sender_differs": bool(m.sender_differs),
            "response_minutes": m.response_minutes,
            "violations": m.violations or [],
            "reviewed_by": m.reviewed_by_name,
            "reviewed_at": aware(m.reviewed_at),
            "attachments": files,
        }

    def _collection_emails(
        self, row: Conversation, messages: list[Message]
    ) -> list[PayflowCommunicationModel]:
        """The account's collection emails, from the one the customer answered onward."""
        Comm = PayflowCommunicationModel
        sent = self.db.query(Comm).filter(
            Comm.account_id == row.account_id, Comm.channel == "Email", Comm.sent_at.is_not(None)
        )
        original = row.original_communication_id and self.db.get(Comm, row.original_communication_id)
        if not original and messages:  # unknown: the last email before they wrote
            original = (
                sent.filter(Comm.sent_at <= messages[0].at).order_by(Comm.sent_at.desc()).first()
            )
        start = (original and original.sent_at) or (messages[0].at if messages else row.created_at)
        sent = sent.filter(Comm.sent_at >= start)
        if row.status == CLOSED and row.closed_at:
            sent = sent.filter(Comm.sent_at <= row.closed_at)
        return sent.order_by(Comm.sent_at, Comm.id).all()

    def _collection_email(self, c: PayflowCommunicationModel) -> dict[str, Any]:
        failed = c.status == PayflowCommStatus.FAILED.value
        text = "\n".join(str(line) for line in (c.body_lines or []))
        return {
            "id": f"c-{c.id}",
            "message_id": None,
            "kind": "workflow",
            "sender_label": "PayFlow — Collection Email"
            if c.is_manual
            else "PayFlow — Workflow Communication",
            "agent_name": None,
            "from": c.from_email,
            "to": c.recipient,
            "subject": c.subject,
            "text": text,
            "full_text": text,
            "html": None,
            "at": aware(c.sent_at),
            "send_status": "failed" if failed else "sent",
            "failure_reason": c.provider_error if failed else None,
            "sender_differs": False,
            "response_minutes": None,
            "attachments": [],
        }

    def attachment(
        self, user: UserModel, row: Conversation, attachment_id: int
    ) -> PayflowConversationAttachmentModel:
        file = self.db.get(PayflowConversationAttachmentModel, attachment_id)
        if file is None or file.conversation_id != row.id or not file.path:
            raise NotFoundError("File not found")
        if file.message_id is None:  # still in a draft: only its writer
            draft = self.db.get(PayflowConversationDraftModel, file.draft_id or 0)
            if draft is None or draft.user_id != user.id:
                raise NotFoundError("File not found")
        return file

    # --- Unmatched emails -------------------------------------------------------------

    def unmatched(
        self,
        user: UserModel,
        *,
        page: int,
        page_size: int,
        q: str | None = None,
        client_id: int | None = None,
    ) -> dict[str, Any]:
        self._require_inbox(user)
        query = self._emails(user, ("unmatched",), VIEW)
        if client_id:
            query = query.filter(Email.client_id == client_id)
        if q and q.strip():
            fields = (Email.from_email, Email.from_name, Email.subject)
            query = query.filter(or_(*(f.icontains(q.strip(), autoescape=True) for f in fields)))
        total = query.count()
        rows = (
            query.order_by(Email.received_at.desc(), Email.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
            .all()
        )
        return {
            "items": [self._email_row(user, r) for r in rows],
            "total": total,
            "page": page,
            "page_size": page_size,
            "server_time": utcnow(),
        }

    def _email_row(self, user: UserModel, row: Email) -> dict[str, Any]:
        client = self.db.get(PayflowClientModel, row.client_id) if row.client_id else None
        return {
            "id": row.id,
            "from_email": row.from_email,
            "from_name": row.from_name,
            "to_email": next(iter(row.recipients or row.envelope_to or []), None),
            "client": _named(client),
            "subject": row.subject,
            "preview": preview_of(row),
            "received_at": aware(row.received_at),
            "possible_accounts": len(row.candidate_account_ids or []),
            "note": row.error,
            "can_link": row.match_status == "unmatched"
            and self.access.can(user, SEND, row.client_id),
        }

    def email_detail(self, user: UserModel, row: Email) -> dict[str, Any]:
        files = (
            self.db.query(PayflowConversationAttachmentModel)
            .filter_by(inbound_email_id=row.id)
            .order_by(PayflowConversationAttachmentModel.id)
        )
        return {
            **self._email_row(user, row),
            "status": row.match_status,
            "text": own_words(row),
            "full_text": row.text or "",
            "html": row.html,
            "attachments": [attachment_view(f) for f in files],
            "conversation_id": row.conversation_id,
            "linked_by": row.linked_by_name,
            "linked_at": aware(row.linked_at),
            "server_time": utcnow(),
        }

    def linkable_accounts(self, user: UserModel, email: Email) -> Query:
        """Accounts this email may belong to: same client, and the user's own portfolios."""
        query = (
            self.db.query(Account)
            .options(joinedload(Account.client), joinedload(Account.portfolio))
            .filter(
                self.access.portfolio_scope(user).clause(Account.client_id, Account.portfolio_id)
            )
        )
        if email.client_id is not None:
            query = query.filter(Account.client_id == email.client_id)
        return query

    def candidates(self, user: UserModel, email: Email, q: str | None = None) -> dict[str, Any]:
        query = self.linkable_accounts(user, email)
        if q and q.strip():
            fields = (Account.customer_name, Account.account_reference, Account.case_reference)
            query = query.filter(or_(*(f.icontains(q.strip(), autoescape=True) for f in fields)))
        suggested = set(email.candidate_account_ids or [])
        if suggested:
            query = query.order_by(case((Account.id.in_(suggested), 0), else_=1))
        rows = query.order_by(Account.customer_name, Account.id).limit(MAX_CANDIDATES_SHOWN)
        return {
            "items": [
                {
                    "account_id": a.id,
                    "customer_name": a.customer_name,
                    "account_reference": a.account_reference,
                    "case_reference": a.case_reference,
                    "client": _named(a.client),
                    "portfolio": _named(a.portfolio),
                    "suggested": a.id in suggested,
                }
                for a in rows
            ]
        }
