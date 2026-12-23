"""Accounts and active cases per portfolio, saved once a day.

An account only knows its status now, so "how many were active last week" has no answer unless it
was written down then. The worker saves the counts at the first sweep of each UTC day, and the
Dashboard cards compare against them.
"""

from __future__ import annotations

from datetime import date, datetime, timezone

from sqlalchemy import case, func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.infrastructure.database.models import PayflowAccountModel, PayflowDailyAccountCountModel
from app.modules.payflow.services.portfolio_scope import PortfolioScope
from app.shared.enums import PayflowCollectionStatus

A = PayflowAccountModel
D = PayflowDailyAccountCountModel


class DailyCountsService:
    def __init__(self, db: Session):
        self.db = db

    def _saved(self, day: date) -> bool:
        return self.db.query(D.id).filter(D.day == day).first() is not None

    def save_today(self) -> bool:
        """Save today's counts unless they are already there. True when this call saved them."""
        day = datetime.now(timezone.utc).date()
        if self._saved(day):
            return False
        active = case((A.collection_status == PayflowCollectionStatus.ACTIVE.value, 1), else_=0)
        rows = (
            self.db.query(A.client_id, A.portfolio_id, func.count(A.id), func.sum(active))
            .group_by(A.client_id, A.portfolio_id)
            .all()
        )
        self.db.add_all(
            D(
                day=day,
                client_id=client_id,
                portfolio_id=portfolio_id or 0,
                accounts=int(accounts or 0),
                active_cases=int(active_cases or 0),
            )
            for client_id, portfolio_id, accounts, active_cases in rows
        )
        try:
            self.db.commit()
        except IntegrityError:  # another worker saved the same day first
            self.db.rollback()
            return False
        return bool(rows)

    def on_day(
        self,
        day: date,
        *,
        client_ids: list[int] | None,
        scope: PortfolioScope,
        portfolio_ids: list[int] | None = None,
    ) -> tuple[int, int] | None:
        """(accounts, active cases) at the start of ``day``; None when that day was not saved.
        ``client_ids`` None means every client."""
        if not self._saved(day):
            return None
        query = self.db.query(
            func.coalesce(func.sum(D.accounts), 0), func.coalesce(func.sum(D.active_cases), 0)
        ).filter(D.day == day, scope.clause(D.client_id, D.portfolio_id))
        if client_ids is not None:
            query = query.filter(D.client_id.in_(client_ids))
        if portfolio_ids:
            query = query.filter(D.portfolio_id.in_(portfolio_ids))
        accounts, active_cases = query.one()
        return int(accounts), int(active_cases)
