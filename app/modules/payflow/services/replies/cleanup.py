"""Removing reply data together with its account, client or user."""

from __future__ import annotations

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.infrastructure.database.models import (
    PayflowConversationAttachmentModel as Attachment,
    PayflowConversationAuditModel as Audit,
    PayflowConversationDraftModel as Draft,
    PayflowConversationMessageModel as Message,
    PayflowConversationModel as Conversation,
    PayflowConversationReadModel as Read,
    PayflowInboundEmailModel as InboundEmail,
    PayflowInboundEndpointModel as Endpoint,
    PayflowNotificationModel as Notification,
    PayflowReplyAddressModel as Address,
    PayflowReplyAiDraftModel as AiDraft,
    PayflowReplyDomainAuditModel as DomainAudit,
    PayflowReplyIntentModel as Intent,
    PayflowReplyOutcomeModel as Outcome,
    PayflowWorkflowHoldModel as Hold,
    UserModel,
)
from app.infrastructure.storage.private_files import delete_after_commit


def _delete(db: Session, model, *where) -> None:
    db.query(model).filter(*where).delete(synchronize_session=False)


def _purge(db: Session, conversations: list[int], emails: list[int]) -> None:
    files = or_(
        Attachment.conversation_id.in_(conversations), Attachment.inbound_email_id.in_(emails)
    )
    delete_after_commit(
        db,
        *db.scalars(select(Attachment.path).where(files)),
        *db.scalars(select(InboundEmail.raw_path).where(InboundEmail.id.in_(emails))),
    )
    _delete(db, Attachment, files)
    for model in (Draft, Read, Address, Outcome, AiDraft, Intent, Message):
        _delete(db, model, model.conversation_id.in_(conversations))
    _delete(
        db,
        Audit,
        or_(Audit.conversation_id.in_(conversations), Audit.inbound_email_id.in_(emails)),
    )
    _delete(db, InboundEmail, InboundEmail.id.in_(emails))
    _delete(db, Conversation, Conversation.id.in_(conversations))


def purge_account_replies(db: Session, account_id: int) -> None:
    conversations = list(
        db.scalars(select(Conversation.id).where(Conversation.account_id == account_id))
    )
    emails = list(
        db.scalars(
            select(InboundEmail.id).where(InboundEmail.conversation_id.in_(conversations))
        )
    )
    _purge(db, conversations, emails)
    for model in (Address, Audit, Hold, Notification):
        _delete(db, model, model.account_id == account_id)


def purge_client_replies(db: Session, client_id: int) -> None:
    """The client's reply domain and the emails nobody linked. Accounts go through the above."""
    endpoints = select(Endpoint.id).where(Endpoint.client_id == client_id)
    emails = list(
        db.scalars(
            select(InboundEmail.id).where(
                or_(InboundEmail.client_id == client_id, InboundEmail.endpoint_id.in_(endpoints))
            )
        )
    )
    _purge(db, [], emails)
    _delete(db, Endpoint, Endpoint.client_id == client_id)
    _delete(db, DomainAudit, DomainAudit.client_id == client_id)


def forget_user(db: Session, user: UserModel) -> None:
    """Drafts and read marks go; history keeps the name written next to it (AI drafts: who asked is forgotten)."""
    drafts = Attachment.draft_id.in_(select(Draft.id).where(Draft.user_id == user.id))
    delete_after_commit(db, *db.scalars(select(Attachment.path).where(drafts)))
    _delete(db, Attachment, drafts)
    _delete(db, Draft, Draft.user_id == user.id)
    _delete(db, Read, Read.user_id == user.id)
    for model, column in (
        (Message, "agent_user_id"),
        (Conversation, "closed_by_user_id"),
        (InboundEmail, "linked_by_user_id"),
        (Audit, "actor_user_id"),
        (DomainAudit, "actor_user_id"),
        (Hold, "held_by_user_id"),
        (Hold, "released_by_user_id"),
        (AiDraft, "user_id"),
        (Outcome, "user_id"),
    ):
        db.query(model).filter(getattr(model, column) == user.id).update(
            {column: None}, synchronize_session=False
        )
