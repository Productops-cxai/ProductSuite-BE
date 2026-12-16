"""Bell entries for customer replies. Nothing here commits: they belong to the change they report.

Reading one is personal. It is resolved for everyone when an agent answers or closes.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import String, cast, select
from sqlalchemy.orm import Session, joinedload

from app.infrastructure.database.models import (
    PayflowAccountModel,
    PayflowConversationMessageModel,
    PayflowConversationModel,
    PayflowNotificationModel,
    PayflowPermissionModel,
    PayflowRoleModel,
    PayflowRolePermissionModel,
    PayflowUserClientAssignmentModel,
    PayflowUserMembershipModel,
    UserModel,
)
from app.modules.payflow.services.access_context_service import AccessContextService
from app.modules.payflow.services.replies.acknowledgment import reply_settings
from app.modules.payflow.services.replies.queries import VIEW, acknowledgment_view, preview_of
from app.modules.payflow.services.replies.state import aware, utcnow
from app.modules.platform.services.entitlement_service import has_product_access
from app.shared.enums import PayflowNotificationType, PayflowRoleScope, PersonStatus

TYPE = PayflowNotificationType.CUSTOMER_REPLY.value
ENTITY = "conversation_message"

_TITLES = {
    "new": "New customer reply",
    "further": "Further customer reply",
    "reopened": "Customer replied again",
    "reply_failed": "Your team's reply was not delivered",
}

Notification = PayflowNotificationModel
Conversation = PayflowConversationModel
Message = PayflowConversationMessageModel


def on_change(
    db: Session, event: str, conversation: Conversation, message: Message | None, details: dict
) -> None:
    """Called for every change of a conversation."""
    if event == "received":
        kind = "reopened" if details.get("reopened") else "new"
        if kind == "new" and _wrote_before(db, message):
            kind = "further"
        notify_reply(db, conversation, message, kind)
    elif event == "reply_failed":
        notify_reply(db, conversation, message, "reply_failed")
    elif event == "agent_replied":
        resolve(db, conversation, "agent_replied", message.agent_name)
    elif event == "closed":
        resolve(db, conversation, "closed", conversation.closed_by_name)


def recipients(db: Session, account: PayflowAccountModel) -> list[UserModel]:
    """Client-scoped users who may see replies of this account."""
    users = (
        db.query(UserModel)
        .join(PayflowUserMembershipModel, PayflowUserMembershipModel.user_id == UserModel.id)
        .join(PayflowRoleModel, PayflowRoleModel.id == PayflowUserMembershipModel.payflow_role_id)
        .join(
            PayflowUserClientAssignmentModel,
            PayflowUserClientAssignmentModel.membership_id == PayflowUserMembershipModel.id,
        )
        .join(
            PayflowRolePermissionModel,
            PayflowRolePermissionModel.payflow_role_id == PayflowRoleModel.id,
        )
        .join(
            PayflowPermissionModel,
            PayflowPermissionModel.id == PayflowRolePermissionModel.permission_id,
        )
        .filter(
            UserModel.status == PersonStatus.ACTIVE.value,
            PayflowRoleModel.scope != PayflowRoleScope.PLATFORM_WIDE.value,
            PayflowUserClientAssignmentModel.client_id == account.client_id,
            PayflowPermissionModel.code == VIEW,
        )
        .order_by(UserModel.created_at)
        .all()
    )
    outside = AccessContextService(db).user_ids_outside_portfolio(
        account.client_id, account.portfolio_id
    )
    return [u for u in users if u.id not in outside and has_product_access(db, u, "PAYFLOW")]


def notify_reply(
    db: Session, conversation: Conversation, message: Message, reply_kind: str
) -> None:
    """One per user and message. A repeated call opens the same one again."""
    db.flush()
    account = conversation.account
    existing = {
        row.user_id: row
        for row in db.query(Notification).filter_by(
            notification_type=TYPE, entity_type=ENTITY, entity_id=str(message.id)
        )
    }
    for row in existing.values():
        row.resolved_at = row.resolved_reason = None
    # A failed answer is our own text; what the customer wrote is what people look for.
    preview = "" if reply_kind == "reply_failed" else preview_of(message)
    for user in recipients(db, account):
        if user.id in existing:
            continue
        db.add(
            Notification(
                user_id=user.id,
                notification_type=TYPE,
                title=f"{_TITLES[reply_kind]} · {account.customer_name}"[:255],
                body=preview or None,
                link=f"/payflow/comms/replies/{conversation.id}",
                client_id=conversation.client_id,
                account_id=account.id,
                entity_type=ENTITY,
                entity_id=str(message.id),
                details={
                    "conversation_id": conversation.id,
                    "reply_kind": reply_kind,
                    "received_at": aware(message.at).isoformat(),
                },
            )
        )
    db.flush()


def resolve(db: Session, conversation: Conversation, reason: str, by: str | None) -> None:
    """Dealt with, for everyone."""
    messages = select(cast(Message.id, String)).where(Message.conversation_id == conversation.id)
    now = utcnow()
    for row in db.query(Notification).filter(
        Notification.notification_type == TYPE,
        Notification.entity_type == ENTITY,
        Notification.entity_id.in_(messages),
        Notification.resolved_at.is_(None),
    ):
        row.resolved_at, row.resolved_reason = now, reason
        row.details = {**(row.details or {}), "resolved_by": by}
    db.flush()


def reply_details(db: Session, rows: list[Notification]) -> dict[int, dict[str, Any]]:
    """notification id -> its live ``customer_reply`` part, for the whole list at once."""
    rows = [r for r in rows if r.notification_type == TYPE]
    ids = {(r.details or {}).get("conversation_id") for r in rows}
    conversations = {
        c.id: c
        for c in db.query(Conversation)
        .options(
            joinedload(Conversation.client),
            joinedload(Conversation.account).joinedload(PayflowAccountModel.portfolio),
        )
        .filter(Conversation.id.in_(ids))
    } if ids else {}
    now = utcnow()
    result = {}
    for row in rows:
        details = row.details or {}
        conversation = conversations.get(details.get("conversation_id"))
        if conversation is None:
            continue
        account = conversation.account
        result[row.id] = {
            "conversation_id": conversation.id,
            "conversation_code": conversation.code,
            "customer_name": account.customer_name,
            "account_reference": account.account_reference,
            "client_name": conversation.client.name,
            "portfolio_name": account.portfolio.name if account.portfolio else None,
            "preview": row.body or "",
            "received_at": details.get("received_at"),
            "reply_kind": details.get("reply_kind"),
            "acknowledgment": acknowledgment_view(
                conversation, reply_settings(conversation.client), now
            ),
            "conversation_status": conversation.status,
            "resolved": row.resolved_at is not None,
            "resolved_at": aware(row.resolved_at),
            "resolved_reason": row.resolved_reason,
            "resolved_by": details.get("resolved_by") if row.resolved_at else None,
        }
    return result


def _wrote_before(db: Session, message: Message) -> bool:
    return (
        db.query(Message.id)
        .filter(
            Message.conversation_id == message.conversation_id,
            Message.kind == "customer",
            Message.id < message.id,
        )
        .first()
        is not None
    )
