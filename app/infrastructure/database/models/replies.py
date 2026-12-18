"""Customer replies: portfolio access, inbound email, conversations and workflow holds.

Every table here is new, so unique rules live in the table itself (schema_sync cannot
add them to a table that already exists).
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.infrastructure.database.session import Base


class PayflowUserPortfolioAssignmentModel(Base):
    """A portfolio a restricted user may work in (see ``portfolio_restricted``)."""

    __tablename__ = "payflow_user_portfolio_assignments"
    __table_args__ = (
        UniqueConstraint("assignment_id", "portfolio_id", name="uq_payflow_assignment_portfolio"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    assignment_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("payflow_user_client_assignments.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    portfolio_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("payflow_portfolios.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    assignment = relationship("PayflowUserClientAssignmentModel", back_populates="portfolios")


def _user_fk(ondelete: str = "SET NULL", *, nullable: bool = True):
    """People can be deleted; history keeps their name next to the id."""
    return mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete=ondelete),
        nullable=nullable,
        index=True,
    )


def _created_at():
    return mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


def _when():
    return mapped_column(DateTime(timezone=True), nullable=True)


def _fk(target: str, ondelete: str = "CASCADE", *, nullable: bool = False, **kwargs):
    return mapped_column(
        Integer, ForeignKey(target, ondelete=ondelete), nullable=nullable, index=True, **kwargs
    )


class PayflowInboundEndpointModel(Base):
    """A hostname that receives customer replies. No client: PayFlow's own.

    ``status`` is about the latest setup or test. ``verified_at`` says whether the hostname
    works: new emails use the one verified last, whatever happened to a later attempt.
    A client that changes its domain gets a second row; the first keeps receiving.
    """

    __tablename__ = "payflow_inbound_endpoints"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    client_id: Mapped[int | None] = _fk("payflow_clients.id", nullable=True)
    hostname: Mapped[str] = mapped_column(String(255), nullable=False, unique=True)
    # Random part of the webhook URL; never shown to users.
    endpoint_key: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    provider_policy_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    public_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    # The key that worked before this one, accepted as well.
    previous_public_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    # dns_pending | testing | verified | failed
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="dns_pending")
    verify_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    test_started_at: Mapped[datetime | None] = _when()
    last_test_at: Mapped[datetime | None] = _when()
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    verified_at: Mapped[datetime | None] = _when()
    setup_at: Mapped[datetime | None] = _when()  # the settings screen shows the latest
    created_at: Mapped[datetime] = _created_at()


class PayflowReplyDomainAuditModel(Base):
    """Who set up, tested or changed a reply domain, and how it ended."""

    __tablename__ = "payflow_reply_domain_audit"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    client_id: Mapped[int | None] = _fk("payflow_clients.id", nullable=True)  # empty: PayFlow's
    hostname: Mapped[str | None] = mapped_column(String(255), nullable=True)
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    actor_user_id: Mapped[uuid.UUID | None] = _user_fk()
    actor_name: Mapped[str | None] = mapped_column(String(255), nullable=True)  # empty: PayFlow
    reason: Mapped[str | None] = mapped_column(String(64), nullable=True)  # an error code
    created_at: Mapped[datetime] = _created_at()


class PayflowReplyAddressModel(Base):
    """The token in a Reply-To address, and what it stands for."""

    __tablename__ = "payflow_reply_addresses"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    token: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    client_id: Mapped[int] = _fk("payflow_clients.id")
    account_id: Mapped[int] = _fk("payflow_accounts.id")
    communication_id: Mapped[int | None] = _fk("payflow_communications.id", nullable=True)
    conversation_id: Mapped[int | None] = _fk("payflow_conversations.id", nullable=True)
    created_at: Mapped[datetime] = _created_at()


class PayflowInboundEmailModel(Base):
    """One email as SendGrid delivered it, and what PayFlow did with it."""

    __tablename__ = "payflow_inbound_emails"
    __table_args__ = (
        UniqueConstraint("endpoint_id", "message_key", name="uq_payflow_inbound_message"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    endpoint_id: Mapped[int] = _fk("payflow_inbound_endpoints.id")
    # Message-ID, or a hash of the email when it has none: the same email is stored once.
    message_key: Mapped[str] = mapped_column(String(255), nullable=False)
    raw_path: Mapped[str | None] = mapped_column(String(255), nullable=True)  # until processed
    envelope_to: Mapped[list | None] = mapped_column(JSON, nullable=True)
    envelope_from: Mapped[str | None] = mapped_column(String(320), nullable=True)
    from_email: Mapped[str | None] = mapped_column(String(320), nullable=True, index=True)
    from_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    recipients: Mapped[list | None] = mapped_column(JSON, nullable=True)
    subject: Mapped[str | None] = mapped_column(String(998), nullable=True)
    text: Mapped[str | None] = mapped_column(Text, nullable=True)
    new_text: Mapped[str | None] = mapped_column(Text, nullable=True)  # without quoted history
    html: Mapped[str | None] = mapped_column(Text, nullable=True)  # sanitized
    message_id: Mapped[str | None] = mapped_column(String(998), nullable=True)
    in_reply_to: Mapped[str | None] = mapped_column(String(998), nullable=True)
    references: Mapped[list | None] = mapped_column("reference_ids", JSON, nullable=True)
    is_automatic: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # pending | matched | linked | unmatched | automatic
    match_status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="pending", index=True
    )
    match_method: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # Whose users may see it. Empty: Operations Admins only.
    client_id: Mapped[int | None] = _fk("payflow_clients.id", nullable=True)
    candidate_account_ids: Mapped[list | None] = mapped_column(JSON, nullable=True)
    conversation_id: Mapped[int | None] = _fk("payflow_conversations.id", nullable=True)
    linked_by_user_id: Mapped[uuid.UUID | None] = _user_fk()
    linked_by_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    linked_at: Mapped[datetime | None] = _when()
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    processed_at: Mapped[datetime | None] = _when()
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        server_default=func.now(),
        nullable=False,
    )


class PayflowConversationModel(Base):
    """The shared thread with one account's customer. At most one is open per account.

    Its portfolio is the account's: accounts can move, and access must follow them.
    """

    __tablename__ = "payflow_conversations"
    __table_args__ = (
        Index(
            "uq_payflow_open_conversation",
            "account_id",
            unique=True,
            postgresql_where=text("status <> 'Closed'"),
            sqlite_where=text("status <> 'Closed'"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    code: Mapped[str] = mapped_column(String(32), nullable=False, unique=True)
    client_id: Mapped[int] = _fk("payflow_clients.id")
    account_id: Mapped[int] = _fk("payflow_accounts.id")
    customer_email: Mapped[str] = mapped_column(String(320), nullable=False)
    subject: Mapped[str | None] = mapped_column(String(998), nullable=True)
    original_communication_id: Mapped[int | None] = _fk(
        "payflow_communications.id", "SET NULL", nullable=True
    )
    # Awaiting Agent Reply | Agent Replied | Closed
    status: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    # Up by one on every customer reply, agent reply, close and reopen.
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    pending_since: Mapped[datetime | None] = _when()
    last_customer_message_at: Mapped[datetime | None] = _when()
    last_activity_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, index=True
    )
    # pending | auto_acknowledged | suppressed | blocked | failed | not_applicable
    ack_status: Mapped[str] = mapped_column(String(32), nullable=False, default="not_applicable")
    ack_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    ack_due_at: Mapped[datetime | None] = _when()
    ack_at: Mapped[datetime | None] = _when()
    ack_cycle: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    closed_at: Mapped[datetime | None] = _when()
    closed_by_user_id: Mapped[uuid.UUID | None] = _user_fk()
    closed_by_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    reopened_at: Mapped[datetime | None] = _when()
    reopened_by_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = _created_at()

    client = relationship("PayflowClientModel")
    account = relationship("PayflowAccountModel")


class PayflowConversationMessageModel(Base):
    """One email of a conversation. Collection emails stay in payflow_communications."""

    __tablename__ = "payflow_conversation_messages"
    __table_args__ = (
        UniqueConstraint("conversation_id", "idempotency_key", name="uq_payflow_message_once"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    conversation_id: Mapped[int] = _fk("payflow_conversations.id")
    # customer | agent | ack | auto_reply
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    direction: Mapped[str] = mapped_column(String(16), nullable=False)  # inbound | outbound
    from_email: Mapped[str | None] = mapped_column(String(320), nullable=True)
    from_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    to_email: Mapped[str | None] = mapped_column(String(320), nullable=True)
    subject: Mapped[str | None] = mapped_column(String(998), nullable=True)
    text: Mapped[str | None] = mapped_column(Text, nullable=True)
    new_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    html: Mapped[str | None] = mapped_column(Text, nullable=True)
    message_id: Mapped[str | None] = mapped_column(String(998), nullable=True, index=True)
    sender_differs: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # received | sending | sent | failed | unconfirmed
    send_status: Mapped[str] = mapped_column(String(16), nullable=False)
    provider_message_id: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    failure_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    sender_identity_id: Mapped[int | None] = _fk(
        "payflow_client_sender_identities.id", "SET NULL", nullable=True
    )
    agent_user_id: Mapped[uuid.UUID | None] = _user_fk()
    agent_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    response_minutes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    dispatched_at: Mapped[datetime | None] = _when()
    idempotency_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    inbound_email_id: Mapped[int | None] = _fk(
        "payflow_inbound_emails.id", "SET NULL", nullable=True, unique=True
    )
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = _created_at()


class PayflowConversationDraftModel(Base):
    __tablename__ = "payflow_conversation_drafts"
    __table_args__ = (
        UniqueConstraint("conversation_id", "user_id", name="uq_payflow_draft_per_user"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    conversation_id: Mapped[int] = _fk("payflow_conversations.id")
    user_id: Mapped[uuid.UUID] = _user_fk("CASCADE", nullable=False)
    sender_identity_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    subject: Mapped[str | None] = mapped_column(String(998), nullable=True)
    body: Mapped[str | None] = mapped_column(Text, nullable=True)
    based_on_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # The AI draft (payflow_reply_ai_drafts) the text started from; empty when the agent wrote it.
    ai_draft_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class PayflowConversationAttachmentModel(Base):
    """A file of a message, of a draft, or of an email that has no conversation yet."""

    __tablename__ = "payflow_conversation_attachments"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    conversation_id: Mapped[int | None] = _fk("payflow_conversations.id", nullable=True)
    message_id: Mapped[int | None] = _fk("payflow_conversation_messages.id", nullable=True)
    draft_id: Mapped[int | None] = _fk("payflow_conversation_drafts.id", nullable=True)
    inbound_email_id: Mapped[int | None] = _fk("payflow_inbound_emails.id", nullable=True)
    file_name: Mapped[str] = mapped_column(String(255), nullable=False)
    content_type: Mapped[str | None] = mapped_column(String(128), nullable=True)
    size: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    path: Mapped[str | None] = mapped_column(String(255), nullable=True)  # empty when refused
    # not_scanned | refused
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="not_scanned")
    refused_reason: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = _created_at()


class PayflowConversationReadModel(Base):
    """How far a user has read. It changes nothing for anyone else."""

    __tablename__ = "payflow_conversation_reads"
    __table_args__ = (
        UniqueConstraint("conversation_id", "user_id", name="uq_payflow_read_per_user"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    conversation_id: Mapped[int] = _fk("payflow_conversations.id")
    user_id: Mapped[uuid.UUID] = _user_fk("CASCADE", nullable=False)
    last_message_id: Mapped[int] = mapped_column(Integer, nullable=False)


class PayflowConversationAuditModel(Base):
    """Who did what and when. Never message text or addresses."""

    __tablename__ = "payflow_conversation_audit"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    conversation_id: Mapped[int | None] = _fk("payflow_conversations.id", nullable=True)
    inbound_email_id: Mapped[int | None] = _fk("payflow_inbound_emails.id", nullable=True)
    account_id: Mapped[int | None] = _fk("payflow_accounts.id", nullable=True)
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    actor_user_id: Mapped[uuid.UUID | None] = _user_fk()
    actor_name: Mapped[str | None] = mapped_column(String(255), nullable=True)  # empty: PayFlow
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    details: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = _created_at()


class PayflowWorkflowHoldModel(Base):
    """A person stopped the account's automated messages. One active hold per account."""

    __tablename__ = "payflow_workflow_holds"
    __table_args__ = (
        Index(
            "uq_payflow_active_hold",
            "account_id",
            unique=True,
            postgresql_where=text("released_at IS NULL"),
            sqlite_where=text("released_at IS NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account_id: Mapped[int] = _fk("payflow_accounts.id")
    client_id: Mapped[int] = _fk("payflow_clients.id")
    run_id: Mapped[int | None] = mapped_column(Integer, nullable=True)  # the run open at that time
    reason: Mapped[str] = mapped_column(String(64), nullable=False)
    remarks: Mapped[str | None] = mapped_column(Text, nullable=True)
    held_by_user_id: Mapped[uuid.UUID | None] = _user_fk()
    held_by_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    held_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    released_by_user_id: Mapped[uuid.UUID | None] = _user_fk()
    released_by_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    released_at: Mapped[datetime | None] = _when()


class PayflowReplyIntentModel(Base):
    """What the AI read a customer's email as being about (PAYFLOW-286). A suggestion for the agent only.

    One per customer email. ``context`` is what the AI was given, with the customer's identity hidden.
    """

    __tablename__ = "payflow_reply_intents"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    conversation_id: Mapped[int] = _fk("payflow_conversations.id")
    message_id: Mapped[int] = _fk("payflow_conversation_messages.id", unique=True)
    client_id: Mapped[int] = _fk("payflow_clients.id")
    account_id: Mapped[int] = _fk("payflow_accounts.id")
    status: Mapped[str] = mapped_column(String(16), nullable=False)  # done | failed
    # One of reply_assist.intents.INTENTS, or "Unclear" (also when the AI was not sure enough).
    intent: Mapped[str | None] = mapped_column(String(64), nullable=True)
    ai_intent: Mapped[str | None] = mapped_column(String(64), nullable=True)  # what the AI answered
    confidence: Mapped[int | None] = mapped_column(Integer, nullable=True)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    other_intents: Mapped[list | None] = mapped_column(JSON, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)  # why the AI could not be asked
    model: Mapped[str | None] = mapped_column(String(128), nullable=True)
    prompt_version: Mapped[str | None] = mapped_column(String(32), nullable=True)
    context: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class PayflowReplyAiDraftModel(Base):
    """An answer the AI drafted for an agent (PAYFLOW-286). The agent checks, changes and sends it; the AI never does.

    Every draft and every regenerated one is a row of its own, never overwritten. ``ai_body`` is what the AI wrote
    (amounts, dates and the name as {{variables}}), ``body`` what the agent was shown (variables filled in).
    ``context`` is everything the AI was given, with the customer's identity hidden.
    """

    __tablename__ = "payflow_reply_ai_drafts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    conversation_id: Mapped[int] = _fk("payflow_conversations.id")
    message_id: Mapped[int] = _fk("payflow_conversation_messages.id")  # the customer email it answers
    client_id: Mapped[int] = _fk("payflow_clients.id")
    account_id: Mapped[int] = _fk("payflow_accounts.id")
    user_id: Mapped[uuid.UUID | None] = _user_fk()  # who asked for it
    intent: Mapped[str | None] = mapped_column(String(64), nullable=True)  # what the AI read the email as
    subject: Mapped[str] = mapped_column(String(998), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    ai_body: Mapped[str] = mapped_column(Text, nullable=False)
    include_payment_link: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # ai | fallback (the AI's drafts kept breaking a rule: the fixed, safe acknowledgment instead)
    source: Mapped[str] = mapped_column(String(16), nullable=False, default="ai")
    # The AI's drafts that broke a rule before this one: [{"body", "problems"}] (reply_assist/checks.py).
    # SQL NULL when nothing failed (not a JSON null), so "IS NOT NULL" finds the drafts that broke a rule.
    failed_checks: Mapped[list | None] = mapped_column(JSON(none_as_null=True), nullable=True)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)  # the agent's request for this version
    regenerated_from_id: Mapped[int | None] = _fk("payflow_reply_ai_drafts.id", "SET NULL", nullable=True)
    model: Mapped[str | None] = mapped_column(String(128), nullable=True)
    prompt_version: Mapped[str | None] = mapped_column(String(32), nullable=True)
    context: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = _created_at()


class PayflowReplyOutcomeModel(Base):
    """How an agent's reply was written, for evaluating the AI later (PAYFLOW-286, FR-08). One per agent reply.

    ``label``: "Accepted without changes" (the AI draft's text, as it was), "Modified" (an AI draft, changed) or
    "Manual" (no AI draft). ``ai_intent`` is what the AI read the customer's email as, ``agent_intent`` what the
    agent said it is when sending (empty: not given).
    """

    __tablename__ = "payflow_reply_outcomes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    conversation_id: Mapped[int] = _fk("payflow_conversations.id")
    message_id: Mapped[int] = _fk("payflow_conversation_messages.id", unique=True)  # the agent's reply
    answered_message_id: Mapped[int | None] = _fk("payflow_conversation_messages.id", nullable=True)
    client_id: Mapped[int] = _fk("payflow_clients.id")
    account_id: Mapped[int] = _fk("payflow_accounts.id")
    user_id: Mapped[uuid.UUID | None] = _user_fk()
    ai_draft_id: Mapped[int | None] = _fk("payflow_reply_ai_drafts.id", "SET NULL", nullable=True)
    label: Mapped[str] = mapped_column(String(32), nullable=False)
    ai_intent: Mapped[str | None] = mapped_column(String(64), nullable=True)
    agent_intent: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = _created_at()
