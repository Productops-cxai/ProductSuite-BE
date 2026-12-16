"""Which account an incoming email belongs to."""

from __future__ import annotations

from dataclasses import dataclass, field

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.infrastructure.database.models import (
    PayflowAccountModel,
    PayflowConversationMessageModel,
    PayflowConversationModel,
    PayflowInboundEmailModel,
    PayflowInboundEndpointModel,
    PayflowReplyAddressModel,
)
from app.modules.payflow.services.replies.addresses import find_token

MAX_CANDIDATES = 50


@dataclass
class Match:
    account: PayflowAccountModel | None = None
    method: str = "none"  # token | thread | sender | manual | none
    sender_differs: bool = False  # written from an address that is not the account's
    candidate_account_ids: list[int] = field(default_factory=list)
    client_id: int | None = None  # whose users may see it; None = Operations Admins only
    thread_conversation_id: int | None = None
    communication_id: int | None = None


def match_email(
    db: Session, endpoint: PayflowInboundEndpointModel, email: PayflowInboundEmailModel
) -> Match:
    """First hit wins: our token, then the thread, then a sender only one account has."""
    return (
        _by_token(db, endpoint, email)
        or _by_thread(db, endpoint, email)
        or _by_sender(db, endpoint, email)
    )


def _in_scope(endpoint: PayflowInboundEndpointModel, client_id: int) -> bool:
    """A client's own hostname is for that client only; PayFlow's takes every client's."""
    return endpoint.client_id is None or endpoint.client_id == client_id


def _by_token(
    db: Session, endpoint: PayflowInboundEndpointModel, email: PayflowInboundEmailModel
) -> Match | None:
    token = find_token(email.recipients or [])
    address = token and db.query(PayflowReplyAddressModel).filter_by(token=token).first()
    if not address or not _in_scope(endpoint, address.client_id):
        return None
    thread_id = address.conversation_id
    if thread_id is None:
        thread = (
            db.query(PayflowConversationModel.id)
            .filter_by(original_communication_id=address.communication_id)
            .order_by(PayflowConversationModel.id.desc())
            .first()
        )
        thread_id = thread[0] if thread else None
    return _matched(
        db, "token", address.account_id, email, thread_id, address.communication_id
    )


def _by_thread(
    db: Session, endpoint: PayflowInboundEndpointModel, email: PayflowInboundEmailModel
) -> Match | None:
    earlier = [i for i in (email.in_reply_to, *(email.references or [])) if i]
    if not earlier:
        return None
    query = (
        db.query(PayflowConversationModel)
        .join(
            PayflowConversationMessageModel,
            PayflowConversationMessageModel.conversation_id == PayflowConversationModel.id,
        )
        .filter(PayflowConversationMessageModel.message_id.in_(earlier))
    )
    if endpoint.client_id is not None:
        query = query.filter(PayflowConversationModel.client_id == endpoint.client_id)
    thread = query.order_by(PayflowConversationMessageModel.id.desc()).first()
    return thread and _matched(db, "thread", thread.account_id, email, thread.id, None)


def _by_sender(
    db: Session, endpoint: PayflowInboundEndpointModel, email: PayflowInboundEmailModel
) -> Match:
    accounts: list[PayflowAccountModel] = []
    if email.from_email:
        query = db.query(PayflowAccountModel).filter(
            func.lower(func.trim(PayflowAccountModel.email)) == email.from_email
        )
        if endpoint.client_id is not None:
            query = query.filter(PayflowAccountModel.client_id == endpoint.client_id)
        accounts = query.order_by(PayflowAccountModel.id).limit(MAX_CANDIDATES + 1).all()
    if len(accounts) == 1:
        return Match(account=accounts[0], method="sender", client_id=accounts[0].client_id)
    clients = {a.client_id for a in accounts}
    return Match(
        candidate_account_ids=[a.id for a in accounts],
        client_id=endpoint.client_id or (clients.pop() if len(clients) == 1 else None),
    )


def _matched(
    db: Session,
    method: str,
    account_id: int,
    email: PayflowInboundEmailModel,
    thread_id: int | None,
    communication_id: int | None,
) -> Match | None:
    account = db.get(PayflowAccountModel, account_id)
    if account is None:
        return None
    thread = db.get(PayflowConversationModel, thread_id) if thread_id else None
    known = {(account.email or "").strip().lower()}
    if thread is not None:
        known.add(thread.customer_email.strip().lower())
    return Match(
        account=account,
        method=method,
        sender_differs=(email.from_email or "") not in known,
        client_id=account.client_id,
        thread_conversation_id=thread.id if thread else None,
        communication_id=communication_id,
    )
