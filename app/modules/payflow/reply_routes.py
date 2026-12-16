"""Customer replies: portfolio access, reply domains, inbox, answers, hold and resume."""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter

from app.core.exceptions import AppError
from app.modules.payflow.deps import DbSession, PayflowOpsAdmin
from app.modules.payflow.reply_schemas import (
    PortfolioAccessRequest,
    PortfolioAccessResponse,
    map_reply_error,
)
from app.modules.payflow.services.portfolio_access_service import PortfolioAccessService

router = APIRouter(prefix="/payflow", tags=["PayFlow · Customer Replies"])


@router.get("/users/{user_id}/portfolio-access", response_model=PortfolioAccessResponse)
def get_portfolio_access(user_id: UUID, _: PayflowOpsAdmin, db: DbSession):
    try:
        return PortfolioAccessService(db).get(user_id)
    except AppError as exc:
        raise map_reply_error(exc) from exc


@router.post("/users/{user_id}/portfolio-access", response_model=PortfolioAccessResponse)
def save_portfolio_access(
    user_id: UUID, payload: PortfolioAccessRequest, _: PayflowOpsAdmin, db: DbSession
):
    try:
        return PortfolioAccessService(db).save(
            user_id, [c.model_dump() for c in payload.clients]
        )
    except AppError as exc:
        raise map_reply_error(exc) from exc
