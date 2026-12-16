"""The worker's part of receiving: read the saved email, find its account, tell the conversation."""

from __future__ import annotations

import logging
import traceback

from sqlalchemy.orm import Session

from app.infrastructure.database.models import (
    PayflowAccountModel,
    PayflowConversationAttachmentModel,
    PayflowConversationMessageModel,
    PayflowInboundEmailModel,
    PayflowInboundEndpointModel,
    UserModel,
)
from app.infrastructure.storage.private_files import (
    delete_after_commit,
    delete_private,
    open_private,
    save_private,
)
from app.modules.payflow.reply_schemas import ReplyError
from app.modules.payflow.services.replies.matching import Match, match_email
from app.modules.payflow.services.replies.parser import ParsedEmail, parse_email
from app.modules.payflow.services.replies.state import ConversationState, utcnow

logger = logging.getLogger("app.payflow.replies.inbound")


class InboundEmailFailed(Exception):
    """Carries no customer data: the worker writes it to its log."""


def process_inbound_email(db: Session, inbound_email_id: int) -> None:
    """All or nothing, so a repeated job can neither lose nor double an email."""
    files: list[str] = []
    try:
        email = _locked(db, inbound_email_id)
        if email is None or email.processed_at is not None:
            return
        parsed = _read(email)
        _store_files(db, email, parsed, files)
        _handle(db, email, parsed)
        email.processed_at = utcnow()
        delete_after_commit(db, email.raw_path)
        email.raw_path = None
        db.commit()
    except Exception as exc:  # noqa: BLE001
        db.rollback()
        for path in files:
            delete_private(path)
        # The error text may quote the email, so only its kind and place are logged.
        place = "".join(traceback.format_tb(exc.__traceback__)[-3:])
        logger.error("inbound email %s failed: %s\n%s", inbound_email_id, type(exc).__name__, place)
        raise InboundEmailFailed(
            f"inbound email {inbound_email_id}: {type(exc).__name__}"
        ) from None


def give_up(db: Session, inbound_email_id: int) -> None:
    """No retries left: show it as unmatched, so a person can still deal with it."""
    email = _locked(db, inbound_email_id)
    if email is None or email.processed_at is not None:
        return
    endpoint = db.get(PayflowInboundEndpointModel, email.endpoint_id)
    email.client_id = endpoint.client_id if endpoint else None
    try:
        with db.begin_nested():
            _read(email)
            match = match_email(db, endpoint, email)
            email.client_id = match.client_id
            email.candidate_account_ids = match.candidate_account_ids
            if match.account is not None:
                email.candidate_account_ids = [match.account.id]
    except Exception:  # noqa: BLE001
        logger.error("inbound email %s could not be read", inbound_email_id)
    email.match_status, email.processed_at = "unmatched", utcnow()
    email.error = "PayFlow could not process this email automatically. Please link it by hand."
    ConversationState(db).audit(None, "email_unmatched", reason="error", inbound_email_id=email.id)
    db.commit()


def link_email(
    db: Session, email: PayflowInboundEmailModel, account: PayflowAccountModel, user: UserModel
) -> PayflowConversationMessageModel:
    """A person says whose email this is. The caller has checked what they may see."""
    email = _locked(db, email.id)
    if email.match_status != "unmatched":
        raise ReplyError(
            "already_linked", "This email is already linked to an account.", status_code=409
        )
    email.match_status, email.match_method = "linked", "manual"
    email.client_id = account.client_id
    email.linked_by_user_id, email.linked_by_name = user.id, user.full_name
    email.linked_at = utcnow()
    match = Match(account=account, method="manual", client_id=account.client_id)
    message = ConversationState(db).receive(account, email, match, linked_by=user)
    db.commit()
    return message


def _locked(db: Session, inbound_email_id: int) -> PayflowInboundEmailModel | None:
    return (
        db.query(PayflowInboundEmailModel)
        .filter_by(id=inbound_email_id)
        .populate_existing()
        .with_for_update()
        .first()
    )


def _read(email: PayflowInboundEmailModel) -> ParsedEmail:
    parsed = parse_email(
        open_private(email.raw_path or ""),
        email.envelope_to or [],
        envelope_from=email.envelope_from,
    )
    for name in (
        "from_email", "from_name", "recipients", "subject", "text", "new_text", "html",
        "message_id", "in_reply_to", "references", "is_automatic",
    ):  # fmt: skip
        setattr(email, name, getattr(parsed, name))
    return parsed


def _store_files(
    db: Session, email: PayflowInboundEmailModel, parsed: ParsedEmail, saved: list[str]
) -> None:
    for file in parsed.files:
        path = None
        if file.content is not None:
            path = save_private("attachments", file.content)
            saved.append(path)
        db.add(
            PayflowConversationAttachmentModel(
                inbound_email_id=email.id,
                file_name=file.name,
                content_type=file.content_type,
                size=file.size,
                path=path,
                status="refused" if file.refused_reason else "not_scanned",
                refused_reason=file.refused_reason,
            )
        )
    db.flush()


def _forget_content(db: Session, email: PayflowInboundEmailModel) -> None:
    """An automatic email outside any conversation: nobody sees it, so nothing is kept."""
    for name in (
        "from_email", "from_name", "recipients", "subject", "text", "new_text", "html",
        "envelope_from", "envelope_to",
    ):  # fmt: skip
        setattr(email, name, None)
    for file in db.query(PayflowConversationAttachmentModel).filter_by(inbound_email_id=email.id):
        if file.path:
            delete_after_commit(db, file.path)
        db.delete(file)


def _handle(db: Session, email: PayflowInboundEmailModel, parsed: ParsedEmail) -> None:
    endpoint = db.get(PayflowInboundEndpointModel, email.endpoint_id)
    match = match_email(db, endpoint, email)
    email.match_method, email.client_id = match.method, match.client_id
    state = ConversationState(db)
    if parsed.is_automatic:
        email.match_status = "automatic"
        if state.add_automatic(email, match) is None:
            _forget_content(db, email)
    elif match.account is not None:
        email.match_status = "matched"
        state.receive(match.account, email, match)
    else:
        email.match_status = "unmatched"
        email.candidate_account_ids = match.candidate_account_ids
        state.audit(
            None,
            "email_unmatched",
            reason="Several accounts" if match.candidate_account_ids else "Unknown sender",
            inbound_email_id=email.id,
        )
