"""Customer replies: portfolio access, reply domains, inbox, answers, hold and resume."""

from __future__ import annotations

from typing import Annotated
from urllib.parse import quote
from uuid import UUID

from fastapi import APIRouter, Depends, File, Query, Response, UploadFile

from app.core.exceptions import AppError, ForbiddenError, NotFoundError
from app.infrastructure.database.models import PayflowAccountModel, UserModel
from app.infrastructure.storage.private_files import open_private
from app.modules.payflow.deps import DbSession, PayflowOpsAdmin, RequirePayflowProduct
from app.modules.payflow.reply_schemas import (
    Activity,
    AiDraftRequest,
    AiDraftResponse,
    AssociateRequest,
    AssociateResponse,
    AttachmentInfo,
    CandidateList,
    CloseRequest,
    ComposeOptions,
    ConfirmRequest,
    ConversationDetail,
    ConversationList,
    ConversationSummary,
    DraftRequest,
    DraftResponse,
    HoldRequest,
    HoldResponse,
    PortfolioAccessRequest,
    PortfolioAccessResponse,
    ReadRequest,
    ReadResponse,
    ReplyDomainHistory,
    ReplyDomainResponse,
    ReplyDomainSetupRequest,
    ReplyError,
    ReplyRequest,
    ReplyResult,
    Trail,
    UnmatchedDetail,
    UnmatchedList,
    map_reply_error,
)
from app.modules.payflow.services.access_context_service import AccessContextService
from app.modules.payflow.services.portfolio_access_service import PortfolioAccessService
from app.modules.payflow.services.replies.compose import (
    DraftService,
    eligible_senders,
    reply_subject,
)
from app.modules.payflow.services.replies.eligibility import check_reply_eligibility
from app.modules.payflow.services.replies.endpoints import InboundEndpointService
from app.modules.payflow.services.replies.inbound import link_email
from app.modules.payflow.services.replies.parser import MAX_FILE
from app.modules.payflow.services.replies.queries import (
    AUDIT,
    GENERATE_AI,
    HISTORY,
    SEND,
    ReplyQueries,
    attachment_view,
    workflow_view,
)
from app.modules.payflow.services.replies.sending import ReplySendService
from app.modules.payflow.services.replies.state import CLOSED, ConversationState, utcnow
from app.modules.payflow.services.reply_assist.drafts import draft_view, write_draft
from app.modules.payflow.services.reply_assist.evaluation import ReplyAiEvaluation
from app.modules.payflow.services.reply_assist.outcomes import check_choices
from app.modules.payflow.services.workflow_hold_service import WorkflowHoldService

router = APIRouter(prefix="/payflow", tags=["PayFlow · Customer Replies"])


@router.get("/users/{user_id}/portfolio-access", response_model=PortfolioAccessResponse)
def get_portfolio_access(user_id: UUID, _: PayflowOpsAdmin, db: DbSession):
    try:
        return PortfolioAccessService(db).get(user_id)
    except AppError as exc:
        raise map_reply_error(exc) from exc


@router.post("/users/{user_id}/portfolio-access", response_model=PortfolioAccessResponse)
def save_portfolio_access(
    user_id: UUID, payload: PortfolioAccessRequest, admin: PayflowOpsAdmin, db: DbSession
):
    try:
        return PortfolioAccessService(db).save(
            user_id, [c.model_dump() for c in payload.clients], actor=admin
        )
    except AppError as exc:
        raise map_reply_error(exc) from exc


# --- Reply domains ---------------------------------------------------------------------


def _client_for(db: DbSession, user: UserModel, client_id: int, permission: str | None = None):
    """404 for a client the user cannot see; 403 without the permission for all of it."""
    access = AccessContextService(db)
    if not access.can_see_client(user, client_id):
        raise NotFoundError("Client not found")
    if permission:
        if not access.can(user, permission, client_id):
            raise ForbiddenError(f"Permission required: {permission}")
        access.assert_client_wide(user, client_id)


@router.get("/clients/{client_id}/reply-domain", response_model=ReplyDomainResponse)
def get_reply_domain(client_id: int, user: RequirePayflowProduct, db: DbSession):
    try:
        _client_for(db, user, client_id)
        return InboundEndpointService(db).view(client_id)
    except AppError as exc:
        raise map_reply_error(exc) from exc


@router.post("/clients/{client_id}/reply-domain", response_model=ReplyDomainResponse)
def set_up_reply_domain(
    client_id: int, payload: ReplyDomainSetupRequest, user: RequirePayflowProduct, db: DbSession
):
    try:
        _client_for(db, user, client_id, "edit_client")
        service = InboundEndpointService(db)
        service.setup(client_id, public_key=payload.public_key, user=user)
        return service.view(client_id)
    except AppError as exc:
        raise map_reply_error(exc) from exc


@router.post("/clients/{client_id}/reply-domain/test", response_model=ReplyDomainResponse)
def check_reply_domain(client_id: int, user: RequirePayflowProduct, db: DbSession):
    try:
        _client_for(db, user, client_id, "edit_client")
        service = InboundEndpointService(db)
        service.start_test(client_id, user=user)
        return service.view(client_id)
    except AppError as exc:
        raise map_reply_error(exc) from exc


@router.get("/clients/{client_id}/reply-domain/history", response_model=ReplyDomainHistory)
def get_reply_domain_history(client_id: int, user: RequirePayflowProduct, db: DbSession):
    try:
        _client_for(db, user, client_id, "edit_client")
        return {"items": InboundEndpointService(db).history(client_id)}
    except AppError as exc:
        raise map_reply_error(exc) from exc


@router.get("/reply-domain/history", response_model=ReplyDomainHistory)
def get_payflow_reply_domain_history(_: PayflowOpsAdmin, db: DbSession):
    return {"items": InboundEndpointService(db).history(None)}


@router.get("/reply-domain", response_model=ReplyDomainResponse)
def get_payflow_reply_domain(_: PayflowOpsAdmin, db: DbSession):
    return InboundEndpointService(db).view(None)


@router.post("/reply-domain", response_model=ReplyDomainResponse)
def set_up_payflow_reply_domain(
    payload: ReplyDomainSetupRequest, user: PayflowOpsAdmin, db: DbSession
):
    try:
        service = InboundEndpointService(db)
        service.setup(None, public_key=payload.public_key, user=user)
        return service.view(None)
    except AppError as exc:
        raise map_reply_error(exc) from exc


@router.post("/reply-domain/test", response_model=ReplyDomainResponse)
def check_payflow_reply_domain(user: PayflowOpsAdmin, db: DbSession):
    try:
        service = InboundEndpointService(db)
        service.start_test(None, user=user)
        return service.view(None)
    except AppError as exc:
        raise map_reply_error(exc) from exc


# --- Inbox ------------------------------------------------------------------------------


def _filters(
    q: str | None = None,
    client_id: int | None = None,
    portfolio_id: int | None = None,
    status: str | None = None,
    ack_status: str | None = None,
    unread: bool | None = None,
    received_from: str | None = None,
    received_to: str | None = None,
) -> dict:
    return locals()


Filters = Annotated[dict, Depends(_filters)]
PageNumber = Annotated[int, Query(ge=1)]
PageSize = Annotated[int, Query(ge=1, le=100)]


@router.get("/conversations/summary", response_model=ConversationSummary)
def conversation_summary(user: RequirePayflowProduct, db: DbSession, filters: Filters):
    try:
        return ReplyQueries(db).summary(user, **filters)
    except AppError as exc:
        raise map_reply_error(exc) from exc


@router.get("/conversations", response_model=ConversationList)
def list_conversations(
    user: RequirePayflowProduct,
    db: DbSession,
    filters: Filters,
    page: PageNumber = 1,
    page_size: PageSize = 20,
):
    try:
        return ReplyQueries(db).inbox(user, page=page, page_size=page_size, **filters)
    except AppError as exc:
        raise map_reply_error(exc) from exc


@router.get("/conversations/{conversation_id}", response_model=ConversationDetail)
def get_conversation(conversation_id: int, user: RequirePayflowProduct, db: DbSession):
    try:
        queries = ReplyQueries(db)
        return queries.detail(user, queries.get(user, conversation_id))
    except AppError as exc:
        raise map_reply_error(exc) from exc


@router.get("/conversations/{conversation_id}/messages", response_model=Trail)
def get_conversation_trail(conversation_id: int, user: RequirePayflowProduct, db: DbSession):
    try:
        queries = ReplyQueries(db)
        row = queries.get(user, conversation_id, HISTORY)
        return {"items": queries.trail(row), "version": row.version, "server_time": utcnow()}
    except AppError as exc:
        raise map_reply_error(exc) from exc


@router.post("/conversations/{conversation_id}/read", response_model=ReadResponse)
def mark_conversation_read(
    conversation_id: int,
    user: RequirePayflowProduct,
    db: DbSession,
    payload: ReadRequest | None = None,
):
    try:
        queries = ReplyQueries(db)
        row = queries.get(user, conversation_id)
        left = queries.mark_read(user, row, payload.last_message_id if payload else None)
        db.commit()
        return {"unread_count": left}
    except AppError as exc:
        raise map_reply_error(exc) from exc


@router.post("/conversations/{conversation_id}/close", response_model=ConversationDetail)
def close_conversation(
    conversation_id: int,
    user: RequirePayflowProduct,
    db: DbSession,
    payload: CloseRequest | None = None,
):
    try:
        queries = ReplyQueries(db)
        row = queries.get(user, conversation_id, "close_conversations")
        ConversationState(db).close(row, user, payload.expected_version if payload else None)
        db.commit()
        return queries.detail(user, row)
    except AppError as exc:
        db.rollback()
        raise map_reply_error(exc) from exc


@router.post("/conversations/{conversation_id}/reopen", response_model=ConversationDetail)
def reopen_conversation(conversation_id: int, user: RequirePayflowProduct, db: DbSession):
    try:
        queries = ReplyQueries(db)
        row = queries.get(user, conversation_id, "close_conversations")
        ConversationState(db).reopen(row, user)
        db.commit()
        return queries.detail(user, row)
    except AppError as exc:
        db.rollback()
        raise map_reply_error(exc) from exc


@router.get("/conversations/{conversation_id}/attachments/{attachment_id}")
def download_attachment(
    conversation_id: int, attachment_id: int, user: RequirePayflowProduct, db: DbSession
):
    try:
        queries = ReplyQueries(db)
        file = queries.attachment(
            user, queries.get(user, conversation_id, HISTORY), attachment_id
        )
        content = open_private(file.path)
    except AppError as exc:
        raise map_reply_error(exc) from exc
    return Response(
        content,
        media_type=file.content_type or "application/octet-stream",
        headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(file.file_name, safe='')}",
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, no-store",
        },
    )


@router.get("/conversations/{conversation_id}/activity", response_model=Activity)
def list_activity(conversation_id: int, user: RequirePayflowProduct, db: DbSession):
    try:
        queries = ReplyQueries(db)
        return {"items": queries.activity(queries.get(user, conversation_id, AUDIT))}
    except AppError as exc:
        raise map_reply_error(exc) from exc


# --- Writing an answer ------------------------------------------------------------------


@router.get("/conversations/{conversation_id}/senders", response_model=ComposeOptions)
def get_compose_options(conversation_id: int, user: RequirePayflowProduct, db: DbSession):
    try:
        row = ReplyQueries(db).get(user, conversation_id, SEND)
        allowed = check_reply_eligibility(db, row.account, message_text=None)
        return {
            "to_email": row.customer_email,
            "default_subject": reply_subject(row),
            "senders": [
                {"id": s.id, "email": s.email, "name": s.name, "is_default": s.is_default}
                for s in eligible_senders(db, row)
            ],
            "restriction": None
            if allowed.ok
            else {"reason": allowed.reason, "next_at": allowed.next_at},
        }
    except AppError as exc:
        raise map_reply_error(exc) from exc


@router.get("/conversations/{conversation_id}/draft", response_model=DraftResponse)
def get_draft(conversation_id: int, user: RequirePayflowProduct, db: DbSession):
    try:
        return DraftService(db).view(ReplyQueries(db).get(user, conversation_id, SEND), user)
    except AppError as exc:
        raise map_reply_error(exc) from exc


@router.post("/conversations/{conversation_id}/draft", response_model=DraftResponse)
def save_draft(
    conversation_id: int, payload: DraftRequest, user: RequirePayflowProduct, db: DbSession
):
    try:
        row, drafts = ReplyQueries(db).get(user, conversation_id, SEND), DraftService(db)
        if check_choices(db, row, payload.ai_draft_id):
            raise NotFoundError("AI draft not found")
        drafts.save(row, user, **payload.model_dump())
        db.commit()
        return drafts.view(row, user)
    except AppError as exc:
        raise map_reply_error(exc) from exc


@router.post("/conversations/{conversation_id}/draft/delete", response_model=DraftResponse)
def discard_draft(conversation_id: int, user: RequirePayflowProduct, db: DbSession):
    try:
        row, drafts = ReplyQueries(db).get(user, conversation_id, SEND), DraftService(db)
        drafts.discard(row.id, user)
        db.commit()
        return drafts.view(row, user)
    except AppError as exc:
        raise map_reply_error(exc) from exc


@router.post("/conversations/{conversation_id}/ai-draft", response_model=AiDraftResponse)
def write_ai_draft(
    conversation_id: int,
    user: RequirePayflowProduct,
    db: DbSession,
    payload: AiDraftRequest | None = None,
):
    """A new AI draft answering the latest customer email; with a note (and the previous draft): regenerate."""
    try:
        queries = ReplyQueries(db)
        row = queries.get(user, conversation_id, SEND)
        if not queries.access.can(user, GENERATE_AI, row.client_id):
            raise ForbiddenError(f"Permission required: {GENERATE_AI}")
        if row.status == CLOSED:
            raise ReplyError(
                "conversation_closed",
                "This conversation is closed. Reopen it before replying.",
                status_code=409,
            )
        draft = write_draft(db, row, user, **(payload.model_dump() if payload else {}))
        db.commit()
        return draft_view(db, draft)
    except AppError as exc:
        db.rollback()
        raise map_reply_error(exc) from exc


@router.post("/conversations/{conversation_id}/attachments", response_model=AttachmentInfo)
def upload_attachment(
    conversation_id: int,
    user: RequirePayflowProduct,
    db: DbSession,
    file: UploadFile = File(...),
):
    try:
        row = ReplyQueries(db).get(user, conversation_id, SEND)
        content = file.file.read(MAX_FILE + 1)
        return attachment_view(DraftService(db).add_file(row, user, file.filename or "", content))
    except AppError as exc:
        raise map_reply_error(exc) from exc


@router.post(
    "/conversations/{conversation_id}/attachments/{attachment_id}/delete",
    response_model=DraftResponse,
)
def delete_attachment(
    conversation_id: int, attachment_id: int, user: RequirePayflowProduct, db: DbSession
):
    try:
        row, drafts = ReplyQueries(db).get(user, conversation_id, SEND), DraftService(db)
        drafts.delete_file(row.id, user, attachment_id)
        db.commit()
        return drafts.view(row, user)
    except AppError as exc:
        raise map_reply_error(exc) from exc


@router.post("/conversations/{conversation_id}/reply", response_model=ReplyResult)
def send_reply(
    conversation_id: int, payload: ReplyRequest, user: RequirePayflowProduct, db: DbSession
):
    try:
        return ReplySendService(db).send(user, conversation_id, **payload.model_dump())
    except AppError as exc:
        db.rollback()
        raise map_reply_error(exc) from exc


@router.post(
    "/conversations/{conversation_id}/messages/{message_id}/confirm", response_model=ReplyResult
)
def confirm_reply(
    conversation_id: int,
    message_id: int,
    payload: ConfirmRequest,
    user: RequirePayflowProduct,
    db: DbSession,
):
    try:
        return ReplySendService(db).confirm(
            user, conversation_id, message_id, outcome=payload.outcome
        )
    except AppError as exc:
        db.rollback()
        raise map_reply_error(exc) from exc


# --- Workflow hold ----------------------------------------------------------------------


@router.post("/accounts/{account_id}/workflow-hold", response_model=HoldResponse)
def hold_workflow(
    account_id: int, payload: HoldRequest, user: RequirePayflowProduct, db: DbSession
):
    try:
        service = WorkflowHoldService(db)
        service.hold(user, account_id, reason=payload.reason, remarks=payload.remarks)
        db.commit()
        return workflow_view(service.view(account_id))
    except AppError as exc:
        db.rollback()
        raise map_reply_error(exc) from exc


@router.post("/accounts/{account_id}/workflow-resume", response_model=HoldResponse)
def resume_workflow(account_id: int, user: RequirePayflowProduct, db: DbSession):
    try:
        service = WorkflowHoldService(db)
        service.resume(user, account_id)
        db.commit()
        return workflow_view(service.view(account_id))
    except AppError as exc:
        db.rollback()
        raise map_reply_error(exc) from exc


# --- AI evaluation (PAYFLOW-286) --------------------------------------------------------


@router.get("/reports/reply-ai/export")
def export_reply_ai_evaluation(
    user: RequirePayflowProduct,
    db: DbSession,
    client_id: int | None = None,
    date_from: str | None = Query(default=None, description="a day (YYYY-MM-DD, all of it) or a time"),
    date_to: str | None = Query(default=None, description="a day (YYYY-MM-DD, all of it) or a time"),
    format: str = Query(default="csv", pattern="^(csv|json)$"),
):
    """One row per agent reply: the AI's draft and intent next to what the agent sent (masked, for evaluation)."""
    try:
        filename, body = ReplyAiEvaluation(db).export(
            user, format=format, client_id=client_id, date_from=date_from, date_to=date_to
        )
    except AppError as exc:
        raise map_reply_error(exc) from exc
    return Response(
        content=body,
        media_type="application/json" if format == "json" else "text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# --- Unmatched emails -------------------------------------------------------------------


@router.get("/inbound-emails/unmatched", response_model=UnmatchedList)
def list_unmatched_emails(
    user: RequirePayflowProduct,
    db: DbSession,
    q: str | None = None,
    client_id: int | None = None,
    page: PageNumber = 1,
    page_size: PageSize = 20,
):
    try:
        return ReplyQueries(db).unmatched(
            user, page=page, page_size=page_size, q=q, client_id=client_id
        )
    except AppError as exc:
        raise map_reply_error(exc) from exc


@router.get("/inbound-emails/{email_id}", response_model=UnmatchedDetail)
def get_unmatched_email(email_id: int, user: RequirePayflowProduct, db: DbSession):
    try:
        queries = ReplyQueries(db)
        return queries.email_detail(user, queries.get_email(user, email_id))
    except AppError as exc:
        raise map_reply_error(exc) from exc


@router.get("/inbound-emails/{email_id}/candidates", response_model=CandidateList)
def search_accounts_for_email(
    email_id: int, user: RequirePayflowProduct, db: DbSession, q: str | None = None
):
    try:
        queries = ReplyQueries(db)
        return queries.candidates(user, queries.get_email(user, email_id), q)
    except AppError as exc:
        raise map_reply_error(exc) from exc


@router.post("/inbound-emails/{email_id}/associate", response_model=AssociateResponse)
def link_email_to_account(
    email_id: int, payload: AssociateRequest, user: RequirePayflowProduct, db: DbSession
):
    try:
        queries = ReplyQueries(db)
        email = queries.get_email(user, email_id, SEND)
        account = (
            queries.linkable_accounts(user, email)
            .filter(PayflowAccountModel.id == payload.account_id)
            .first()
        )
        if account is None:
            raise NotFoundError("Account not found")
        message = link_email(db, email, account, user)
        return {"conversation_id": message.conversation_id, "message_id": message.id}
    except AppError as exc:
        db.rollback()
        raise map_reply_error(exc) from exc
