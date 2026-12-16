"""What an agent needs to write an answer: senders, checks, a private draft and files."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from html import escape
from pathlib import PureWindowsPath
from typing import Any

from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.exceptions import NotFoundError
from app.infrastructure.database.models import (
    PayflowClientSenderIdentityModel,
    PayflowCommunicationModel,
    PayflowConversationAttachmentModel,
    PayflowConversationDraftModel,
    PayflowConversationModel,
    UserModel,
)
from app.infrastructure.email.collection_provider import _resolve_from
from app.infrastructure.storage.private_files import (
    delete_after_commit,
    delete_private,
    save_private,
)
from app.modules.payflow.reply_schemas import ReplyError
from app.modules.payflow.services.payment_portal_service import PayflowPaymentPortalService
from app.modules.payflow.services.replies.parser import (
    MAX_FILES_TOTAL,
    check_file,
    content_type_of,
)
from app.modules.payflow.services.replies.state import ConversationState, aware, utcnow
from app.modules.payflow.services.sender_identity_service import PayflowSenderIdentityService

MAX_SUBJECT = 998

# --- Senders ----------------------------------------------------------------------------


@dataclass
class SenderOption:
    id: int | None  # None: PayFlow's own address
    email: str
    name: str | None
    is_default: bool = False
    api_key: str | None = field(default=None, repr=False)


def eligible_senders(db: Session, conversation: PayflowConversationModel) -> list[SenderOption]:
    """Addresses the answer may come from. The default: the one the customer answered to."""
    service = PayflowSenderIdentityService(db)
    client, account = conversation.client, conversation.account
    usual = service.resolve_for_account(client=client, account=account)
    if usual.source in ("platform", "legacy_email_from"):
        email, name = _resolve_from(from_email=usual.from_email, from_name=usual.from_name)
        return [SenderOption(None, email, name, True, usual.api_key)]
    if not usual.api_key:
        return []
    override = service.get_active_override(account.id)
    # The override's address counts even when switched off, as for every other email.
    preferred = usual.identity_id if usual.source == "account_override" else None
    rejected = override.blocked_identity_id if override else None
    Identity = PayflowClientSenderIdentityModel
    rows = [
        row
        for row in db.query(Identity)
        .filter(Identity.client_id == client.id, Identity.verification_status == "verified")
        .order_by(Identity.is_primary.desc(), Identity.failover_order, Identity.id)
        if row.id != rejected and (row.is_enabled or row.id == preferred)
    ]
    ids = {row.id for row in rows}
    if preferred is None and conversation.original_communication_id:
        original = db.get(PayflowCommunicationModel, conversation.original_communication_id)
        preferred = original.sender_identity_id if original else None
    if preferred not in ids:
        preferred = usual.identity_id if usual.identity_id in ids else next(iter(ids), None)
    fallback_name = client.sender_name or client.brand_name or client.name
    return [
        SenderOption(
            row.id, row.email, row.display_name or fallback_name, row.id == preferred, usual.api_key
        )
        for row in rows
    ]


def choose_sender(
    db: Session, conversation: PayflowConversationModel, sender_identity_id: int | None
) -> SenderOption | None:
    """The chosen one, or the default when none is chosen."""
    for option in eligible_senders(db, conversation):
        if option.id == sender_identity_id or (sender_identity_id is None and option.is_default):
            return option
    return None


# --- Checks -----------------------------------------------------------------------------

_PLAN = re.compile(r"payment plan|instal+ments?", re.IGNORECASE)
_PARTIAL = re.compile(r"partial payment", re.IGNORECASE)


def validate_reply(
    db: Session,
    conversation: PayflowConversationModel,
    *,
    subject: str | None,
    body: str | None,
    sender_identity_id: int | None,
) -> list[dict[str, Any]]:
    """Everything the agent has to correct, all at once."""
    errors: list[dict[str, Any]] = []

    def add(where: str, code: str, message: str) -> None:
        errors.append({"field": where, "code": code, "message": message})

    text = (body or "").strip()
    if not (subject or "").strip() or not text:
        add("body" if not text else "subject", "empty_message",
            "Add a subject and a message before sending.")  # fmt: skip
    if not eligible_senders(db, conversation):
        add("sender_identity_id", "no_sender",
            "This Client has no verified, enabled sender identity. "
            "Replies cannot be sent until one is available.")  # fmt: skip
    elif choose_sender(db, conversation, sender_identity_id) is None:
        add("sender_identity_id", "sender_not_eligible",
            "The selected sender identity is not eligible. "
            "Choose a verified, enabled sender for this Client.")  # fmt: skip
    options = PayflowPaymentPortalService(db)._client_settings(conversation.client)
    if _PLAN.search(text) and not options.get("allow_payment_plan"):
        add("body", "plans_not_enabled",
            "Payment plans are not enabled for this Client. "
            "Please update the response before sending.")  # fmt: skip
    if _PARTIAL.search(text) and not options.get("allow_partial"):
        add("body", "partial_not_enabled",
            "Partial payments are not enabled for this Client. "
            "Please update the response before sending.")  # fmt: skip
    return errors


# --- Text -------------------------------------------------------------------------------

_BOLD = re.compile(r"\*\*(?=\S)(.+?)(?<=\S)\*\*")
_ITALIC = re.compile(r"(?<!\w)_(?=\S)(.+?)(?<=\S)_(?!\w)")
_P = '<p style="margin:0 0 14px; font-size:14px; line-height:1.55; color:#1f2937;">'
_UL = '<ul style="margin:0 0 14px; padding-left:20px; font-size:14px; line-height:1.55; color:#1f2937;">'


def body_to_html(text: str) -> str:
    """The editor's light formatting (**bold**, _italic_, "- " lists). All else is plain text."""
    out: list[str] = []
    for block in re.split(r"\n[ \t]*\n", (text or "").replace("\r\n", "\n").strip()):
        lines: list[str] = []
        items: list[str] = []

        def flush() -> None:
            if lines:
                out.append(f"{_P}{'<br>\n'.join(lines)}</p>")
                lines.clear()
            if items:
                out.append(f"{_UL}{''.join(f'<li>{i}</li>' for i in items)}</ul>")
                items.clear()

        for line in block.split("\n"):
            line = line.strip()
            is_item = line.startswith("- ")
            if (is_item and lines) or (not is_item and items):
                flush()
            content = escape(line[2:] if is_item else line, quote=False)
            content = _ITALIC.sub(r"<em>\1</em>", _BOLD.sub(r"<strong>\1</strong>", content))
            (items if is_item else lines).append(content)
        flush()
    return "".join(out)


def body_to_text(text: str) -> str:
    """The same message for mail apps without HTML."""
    return _ITALIC.sub(r"\1", _BOLD.sub(r"\1", text or ""))


def reply_subject(conversation: PayflowConversationModel) -> str:
    subject = " ".join((conversation.subject or "Your message").split())
    if not re.match(r"re\s*:", subject, re.IGNORECASE):
        subject = f"Re: {subject}"
    return subject[:MAX_SUBJECT]


# --- Draft and its files ----------------------------------------------------------------

Attachment = PayflowConversationAttachmentModel
Draft = PayflowConversationDraftModel


class DraftService:
    """One draft per person and conversation; nobody else sees it."""

    def __init__(self, db: Session):
        self.db = db

    def find(self, conversation_id: int, user: UserModel) -> Draft | None:
        return (
            self.db.query(Draft)
            .filter_by(conversation_id=conversation_id, user_id=user.id)
            .first()
        )

    def files(self, draft: Draft | None) -> list[Attachment]:
        if draft is None:
            return []
        return self.db.query(Attachment).filter_by(draft_id=draft.id).order_by(Attachment.id).all()

    def save(self, conversation: PayflowConversationModel, user: UserModel, **values) -> Draft:
        """Create or change it. Does not commit."""
        self.db.flush()
        draft = self.find(conversation.id, user)
        if draft is None:
            try:
                with self.db.begin_nested():
                    draft = Draft(conversation_id=conversation.id, user_id=user.id)
                    self.db.add(draft)
                    self.db.flush()
            except IntegrityError:  # their other tab was faster
                draft = self.find(conversation.id, user)
        for name, value in values.items():
            setattr(draft, name, value)
        draft.based_on_version = conversation.version
        draft.updated_at = utcnow()
        self.db.flush()
        return draft

    def change(self, conversation: PayflowConversationModel, user: UserModel, **values) -> Draft:
        """What the writer types. Not while the same text waits for a reviewer."""
        self._assert_not_in_review(conversation, user)
        return self.save(conversation, user, **values)

    def _assert_not_in_review(
        self, conversation: PayflowConversationModel, user: UserModel
    ) -> None:
        ConversationState(self.db).assert_nothing_in_review(conversation, of=user)

    def discard(self, conversation_id: int, user: UserModel) -> None:
        draft = self.find(conversation_id, user)
        if draft is None:
            return
        for file in self.files(draft):
            self._remove(file)
        self.db.flush()
        self.db.delete(draft)
        self.db.flush()

    def add_file(
        self, conversation: PayflowConversationModel, user: UserModel, name: str, content: bytes
    ) -> Attachment:
        name = "".join(c for c in PureWindowsPath(name or "").name if c.isprintable())[-255:]
        self._assert_not_in_review(conversation, user)
        refused = check_file(name, content)
        draft = self.find(conversation.id, user)
        if refused is None and draft is not None:
            self.db.refresh(draft, with_for_update=True)  # two uploads at once: count both
            stored = (
                self.db.query(func.coalesce(func.sum(Attachment.size), 0))
                .filter_by(draft_id=draft.id)
                .scalar()
            )
            if stored + len(content) > MAX_FILES_TOTAL:
                refused = "Attachments are larger than 20 MB together"
        if refused:
            raise ReplyError("file_refused", f"{refused}.")
        if draft is None:
            draft = self.save(conversation, user)
        path = save_private("attachments", content)
        try:
            file = Attachment(
                conversation_id=conversation.id,
                draft_id=draft.id,
                file_name=name,
                content_type=content_type_of(name),
                size=len(content),
                path=path,
                status="not_scanned",
            )
            self.db.add(file)
            self.db.commit()
        except Exception:
            self.db.rollback()
            delete_private(path)
            raise
        return file

    def delete_file(self, conversation_id: int, user: UserModel, attachment_id: int) -> None:
        draft = self.find(conversation_id, user)
        file = self.db.get(Attachment, attachment_id)
        if draft is None or file is None or file.draft_id != draft.id:
            raise NotFoundError("File not found")
        self._assert_not_sending(file)
        self._remove(file)
        self.db.flush()

    def _remove(self, file: Attachment) -> None:
        if file.message_id is not None:  # already part of an email
            file.draft_id = None
            return
        delete_after_commit(self.db, file.path)
        self.db.delete(file)

    @staticmethod
    def _assert_not_sending(file: Attachment) -> None:
        if file.message_id is not None:
            raise ReplyError(
                "reply_in_progress", "This file is being sent with your reply.", status_code=409
            )

    def view(self, conversation: PayflowConversationModel, user: UserModel) -> dict[str, Any]:
        from app.modules.payflow.services.replies.queries import attachment_view

        draft = self.find(conversation.id, user)
        return {
            "sender_identity_id": draft.sender_identity_id if draft else None,
            "subject": draft.subject
            if draft and draft.subject is not None
            else reply_subject(conversation),
            "body": (draft.body or "") if draft else "",
            "attachments": [attachment_view(f) for f in self.files(draft)],
            "based_on_version": draft.based_on_version if draft else None,
            "updated_at": aware(draft.updated_at) if draft else None,
        }
