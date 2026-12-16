"""Requests, responses and errors of the customer-replies endpoints."""

from __future__ import annotations

from fastapi import HTTPException, status
from pydantic import BaseModel, Field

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
