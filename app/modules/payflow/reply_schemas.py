"""Requests, responses and errors of the customer-replies endpoints."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from fastapi import HTTPException, status
from pydantic import BaseModel, ConfigDict, Field

from app.core.exceptions import AppError

_STATUS = {
    "unauthorized": status.HTTP_401_UNAUTHORIZED,
    "forbidden": status.HTTP_403_FORBIDDEN,
    "not_found": status.HTTP_404_NOT_FOUND,
    "conflict": status.HTTP_409_CONFLICT,
    "validation_error": status.HTTP_400_BAD_REQUEST,
    "service_unavailable": status.HTTP_502_BAD_GATEWAY,
}


class ReplyError(AppError):
    """An error FE can act on: a stable ``code``, a sentence to show, and details."""

    def __init__(
        self, code: str, message: str, *, status_code: int = 400, errors: list[dict] | None = None
    ):
        super().__init__(message, code=code)
        self.status_code = status_code
        self.errors = errors or []


def map_reply_error(exc: AppError) -> HTTPException:
    return HTTPException(
        status_code=getattr(exc, "status_code", None) or _STATUS.get(exc.code, 400),
        detail={"code": exc.code, "message": exc.message, "errors": getattr(exc, "errors", [])},
    )


class PortfolioAccessItem(BaseModel):
    client_id: int
    restricted: bool = False
    portfolio_ids: list[int] = Field(default_factory=list)


class PortfolioAccessRequest(BaseModel):
    clients: list[PortfolioAccessItem]


class PortfolioAccessClient(PortfolioAccessItem):
    client_name: str


class PortfolioAccessResponse(BaseModel):
    user_id: str
    clients: list[PortfolioAccessClient]


class ReplyDomainSetupRequest(BaseModel):
    # Only when the setting was made by hand in SendGrid.
    public_key: str | None = None


class MxRecord(BaseModel):
    host: str
    value: str
    priority: int


class ReplyDomainResponse(BaseModel):
    hostname: str | None = None
    # not_applicable | not_set_up | dns_pending | testing | verified | failed
    status: str
    mx: MxRecord | None = None
    warning: str
    last_error: str | None = None
    error_code: str | None = None
    failed_stage: str | None = None  # setup | test: what to repeat
    test_started_at: datetime | None = None
    verified_at: datetime | None = None
    # Where answers to new emails go now; a failed setup or test does not change it.
    active_hostname: str | None = None


class ReplyDomainHistoryItem(BaseModel):
    action: str  # set_up | settings_changed | setup_failed | test_started | verified | test_failed
    label: str
    hostname: str | None = None
    actor: str
    at: datetime
    reason: str | None = None  # an error code


class ReplyDomainHistory(BaseModel):
    items: list[ReplyDomainHistoryItem]


# --- Inbox ------------------------------------------------------------------------------


class Named(BaseModel):
    id: int
    name: str


class Acknowledgment(BaseModel):
    # pending | auto_acknowledged | suppressed | blocked | failed | not_applicable
    status: str
    label: str
    reason: str | None = None
    due_at: datetime | None = None
    at: datetime | None = None
    minutes_left: int | None = None
    urgent: bool = False


class ConversationRow(BaseModel):
    id: int
    code: str
    customer_name: str | None = None
    customer_email: str
    account_id: int
    account_reference: str | None = None
    client: Named
    portfolio: Named | None = None
    subject: str | None = None
    preview: str
    latest_received_at: datetime | None = None
    unread_count: int
    status: str
    acknowledgment: Acknowledgment
    channel: str
    # What the AI read the latest customer email as (an intent name or "Unclear"); None until it has read it.
    intent: str | None = None


class Page(BaseModel):
    total: int
    page: int
    page_size: int
    server_time: datetime


class ConversationList(Page):
    items: list[ConversationRow]


class ConversationSummary(BaseModel):
    total: int
    awaiting_agent_reply: int
    agent_replied: int
    closed: int
    unread: int
    unmatched: int
    server_time: datetime


class LastAgentReply(BaseModel):
    user_name: str | None = None
    at: datetime


class PaymentOption(BaseModel):
    label: str
    enabled: bool


class PaymentLink(BaseModel):
    url: str
    preview_url: str
    expires_at: datetime


class ConversationAccount(BaseModel):
    id: int
    customer_name: str | None = None
    account_reference: str | None = None
    case_reference: str | None = None
    outstanding_balance: float
    currency: str | None = None
    days_past_due: int | None = None
    delinquency_stage: str | None = None
    collection_status: str | None = None
    payment_options: list[PaymentOption]
    payment_link: PaymentLink | None = None


class ConversationWorkflow(BaseModel):
    name: str | None = None
    status: str
    next_scheduled: str | None = None
    next_scheduled_at: datetime | None = None


class ConversationHold(BaseModel):
    reason: str
    remarks: str | None = None
    held_by: str | None = None
    held_since: datetime


class AllowedActions(BaseModel):
    reply: bool
    close: bool
    reopen: bool
    hold: bool
    resume: bool
    associate: bool
    view_history: bool
    view_audit: bool
    ai_draft: bool  # ask the AI for a draft answer
    correct_intent: bool  # choose another intent than the AI's on Send


class ConversationDetail(ConversationRow):
    version: int
    last_agent_reply: LastAgentReply | None = None
    closed_by: str | None = None
    closed_at: datetime | None = None
    reopened_at: datetime | None = None
    reopened_by: str | None = None
    account: ConversationAccount
    workflow: ConversationWorkflow
    hold: ConversationHold | None = None
    allowed_actions: AllowedActions
    server_time: datetime


class AttachmentInfo(BaseModel):
    id: int
    file_name: str
    content_type: str | None = None
    size: int
    status: str  # not_scanned | refused
    refused_reason: str | None = None


class ReplyIntentInfo(BaseModel):
    """What the AI read a customer's email as being about (a suggestion for the agent)."""

    status: str  # done | failed (the AI could not be asked)
    intent: str | None = None  # one of the intents, or "Unclear"
    confidence: int | None = None  # 0-100
    reason: str | None = None
    other_intents: list[str] = Field(default_factory=list)


class TrailItem(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    id: str
    message_id: int | None = None
    kind: str  # workflow | customer | agent | ack | auto_reply
    sender_label: str
    agent_name: str | None = None
    from_: str | None = Field(None, alias="from")
    to: str | None = None
    subject: str | None = None
    text: str
    full_text: str
    html: str | None = None
    at: datetime
    send_status: str  # received | sending | sent | failed | unconfirmed
    failure_reason: str | None = None
    sender_differs: bool = False
    response_minutes: int | None = None
    attachments: list[AttachmentInfo]
    # Customer emails only; None until the AI has read it.
    intent: ReplyIntentInfo | None = None


class Trail(BaseModel):
    items: list[TrailItem]
    version: int
    server_time: datetime


class ReadRequest(BaseModel):
    # The newest message the user has on screen; empty: all of them.
    last_message_id: int | None = None


class ReadResponse(BaseModel):
    unread_count: int


class CloseRequest(BaseModel):
    expected_version: int | None = None


class UnmatchedRow(BaseModel):
    id: int
    from_email: str | None = None
    from_name: str | None = None
    to_email: str | None = None
    client: Named | None = None
    subject: str | None = None
    preview: str
    received_at: datetime
    possible_accounts: int
    note: str | None = None
    can_link: bool


class UnmatchedList(Page):
    items: list[UnmatchedRow]


class UnmatchedDetail(UnmatchedRow):
    status: str  # unmatched | linked
    text: str
    full_text: str
    html: str | None = None
    attachments: list[AttachmentInfo]
    conversation_id: int | None = None
    linked_by: str | None = None
    linked_at: datetime | None = None
    server_time: datetime


class CandidateAccount(BaseModel):
    account_id: int
    customer_name: str | None = None
    account_reference: str | None = None
    case_reference: str | None = None
    client: Named
    portfolio: Named | None = None
    suggested: bool


class CandidateList(BaseModel):
    items: list[CandidateAccount]


class AssociateRequest(BaseModel):
    account_id: int


class AssociateResponse(BaseModel):
    conversation_id: int
    message_id: int


# --- Writing an answer ------------------------------------------------------------------


class Sender(BaseModel):
    id: int | None = None  # empty: PayFlow's own address
    email: str
    name: str | None = None
    is_default: bool


class Restriction(BaseModel):
    reason: str
    next_at: datetime | None = None


class ComposeOptions(BaseModel):
    to_email: str
    default_subject: str
    senders: list[Sender]
    # Set when no answer may be sent to this customer (now).
    restriction: Restriction | None = None


class DraftRequest(BaseModel):
    sender_identity_id: int | None = None
    subject: str | None = Field(None, max_length=998)
    body: str | None = Field(None, max_length=100_000)
    # The AI draft the text started from (POST .../ai-draft); send it with every save, empty when written by hand.
    ai_draft_id: int | None = None


class DraftResponse(BaseModel):
    sender_identity_id: int | None = None
    subject: str
    body: str
    attachments: list[AttachmentInfo]
    based_on_version: int | None = None
    updated_at: datetime | None = None
    ai_draft_id: int | None = None


class AiDraftRequest(BaseModel):
    # Regenerate: what the agent wants different, and the draft being redone (both optional).
    note: str | None = Field(None, max_length=1000)
    previous_draft_id: int | None = None


class AiDraftResponse(BaseModel):
    """A draft answer the AI wrote for the agent to check, change and send. Nothing is sent or saved as the
    agent's draft until the agent does it."""

    id: int
    reference: str  # "AID-000123"
    message_id: int  # the customer email it answers
    intent: ReplyIntentInfo | None = None  # what the AI read that email as
    subject: str
    body: str
    # True: the answer invites the customer to pay (FE ticks "include payment link" for the agent).
    include_payment_link: bool
    # ai | fallback: the AI's drafts kept breaking a rule, so this is a fixed, safe acknowledgment to start from.
    source: str
    note: str | None = None
    regenerated_from_id: int | None = None
    created_at: datetime


class ReplyRequest(BaseModel):
    subject: str = Field("", max_length=998)
    body: str = Field("", max_length=100_000)
    sender_identity_id: int | None = None  # empty: the default sender
    attachment_ids: list[int] = Field(default_factory=list, max_length=50)
    include_payment_link: bool = False
    # The version of the conversation the agent was looking at.
    expected_version: int
    # A new random value for every press of Send; repeated only when the same request is retried.
    idempotency_key: str = Field(min_length=1, max_length=128)
    # Kept for evaluating the AI (PAYFLOW-286): the AI draft the text started from, and what the customer's
    # email is about as the agent says (one of the intents; the AI's suggestion confirmed or corrected).
    ai_draft_id: int | None = None
    intent: str | None = Field(None, max_length=64)


class ReplyResult(BaseModel):
    message: TrailItem
    conversation: ConversationDetail


class ConfirmRequest(BaseModel):
    outcome: Literal["sent", "not_sent"]


# --- Workflow hold ----------------------------------------------------------------------


class HoldRequest(BaseModel):
    reason: str
    remarks: str | None = None


class HoldResponse(BaseModel):
    workflow: ConversationWorkflow
    hold: ConversationHold | None = None


class ActivityItem(BaseModel):
    action: str
    label: str
    actor: str
    at: datetime
    reason: str | None = None


class Activity(BaseModel):
    items: list[ActivityItem]
