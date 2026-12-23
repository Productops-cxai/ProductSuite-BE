"""Operations Admin sets which portfolios of a client a user may work in."""

from __future__ import annotations

from typing import Any
from uuid import UUID

from sqlalchemy.orm import Session, joinedload

from app.core.exceptions import NotFoundError
from app.infrastructure.database.models import (
    PayflowPortfolioModel,
    PayflowUserClientAssignmentModel,
    PayflowUserMembershipModel,
    PayflowUserPortfolioAssignmentModel,
    UserModel,
)
from app.modules.payflow.reply_schemas import ReplyError
from app.modules.payflow.services.access_history_service import record_access
from app.shared.enums import PayflowRoleScope


class PortfolioAccessService:
    def __init__(self, db: Session):
        self.db = db

    def _assignments(self, user_id: UUID) -> list[PayflowUserClientAssignmentModel]:
        membership = (
            self.db.query(PayflowUserMembershipModel)
            .options(joinedload(PayflowUserMembershipModel.role))
            .filter(PayflowUserMembershipModel.user_id == user_id)
            .first()
        )
        if membership is None:
            raise NotFoundError("User not found")
        if membership.role is None or membership.role.scope != PayflowRoleScope.CLIENT_SCOPED.value:
            raise ReplyError(
                "not_client_scoped", "This user's role covers every client, so it cannot be limited."
            )
        return (
            self.db.query(PayflowUserClientAssignmentModel)
            .filter(PayflowUserClientAssignmentModel.membership_id == membership.id)
            .order_by(PayflowUserClientAssignmentModel.client_id)
            .all()
        )

    def get(self, user_id: UUID) -> dict[str, Any]:
        return {
            "user_id": str(user_id),
            "clients": [
                {
                    "client_id": a.client_id,
                    "client_name": a.client.name,
                    "restricted": bool(a.portfolio_restricted),
                    "portfolio_ids": sorted(p.portfolio_id for p in a.portfolios),
                }
                for a in self._assignments(user_id)
            ],
        }

    def save(
        self, user_id: UUID, clients: list[dict[str, Any]], *, actor: UserModel | None = None
    ) -> dict[str, Any]:
        by_client = {a.client_id: a for a in self._assignments(user_id)}
        for item in clients:
            assignment = by_client.get(item["client_id"])
            if assignment is None:
                raise ReplyError(
                    "client_not_assigned", "Assign the user to this client first."
                )
            wanted = set(item["portfolio_ids"]) if item["restricted"] else set()
            known = {
                pid
                for (pid,) in self.db.query(PayflowPortfolioModel.id).filter(
                    PayflowPortfolioModel.client_id == assignment.client_id
                )
            }
            if wanted - known:
                raise ReplyError(
                    "portfolio_not_in_client", "A selected portfolio does not belong to this client."
                )
            before = {row.portfolio_id for row in assignment.portfolios}
            if bool(assignment.portfolio_restricted) != bool(item["restricted"]) or before != wanted:
                limit = f"{len(wanted)} portfolio(s)" if item["restricted"] else "all portfolios"
                record_access(
                    self.db, user_id, f"{assignment.client.name}: access set to {limit}", actor
                )
            assignment.portfolio_restricted = item["restricted"]
            assignment.portfolios = [
                row for row in assignment.portfolios if row.portfolio_id in wanted
            ]
            have = {row.portfolio_id for row in assignment.portfolios}
            for pid in sorted(wanted - have):
                assignment.portfolios.append(
                    PayflowUserPortfolioAssignmentModel(portfolio_id=pid)
                )
        self.db.commit()
        return self.get(user_id)
