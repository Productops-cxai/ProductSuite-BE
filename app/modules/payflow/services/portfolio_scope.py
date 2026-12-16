"""Which portfolios a client-scoped user may work in.

Being assigned to a client gives every portfolio of it, unless the assignment is
restricted: then only the listed ones, and accounts without a portfolio are hidden.
"""

from __future__ import annotations

from sqlalchemy import and_, or_, select, true
from sqlalchemy.sql import ColumnElement

from app.infrastructure.database.models import PayflowAccountModel


class PortfolioScope:
    def __init__(self, allowed_by_client: dict[int, frozenset[int]] | None = None):
        # Restricted clients only. A client that is not here is not limited.
        self._allowed = allowed_by_client or {}

    @property
    def restricted_clients(self) -> list[int]:
        return sorted(self._allowed)

    def is_restricted(self, client_id: int | None) -> bool:
        return client_id in self._allowed

    def portfolio_ids(self, client_id: int) -> list[int]:
        return sorted(self._allowed.get(client_id, ()))

    def allows(self, client_id: int | None, portfolio_id: int | None) -> bool:
        if client_id not in self._allowed:
            return True
        return portfolio_id in self._allowed[client_id]

    def clause(self, client_col, portfolio_col, *, null_visible: bool = False) -> ColumnElement[bool]:
        """Rows of allowed portfolios. ``null_visible``: rows without one are client-wide."""
        parts = []
        for client_id, allowed in self._allowed.items():
            options = [
                client_col.is_(None),
                client_col != client_id,
                portfolio_col.in_(sorted(allowed)),
            ]
            if null_visible:
                options.append(portfolio_col.is_(None))
            parts.append(or_(*options))
        return and_(*parts) if parts else true()

    def account_clause(
        self, client_col, account_id_col, *, null_visible: bool = False
    ) -> ColumnElement[bool]:
        """Same, for rows that only know their account."""
        parts = []
        for client_id, allowed in self._allowed.items():
            accounts = select(PayflowAccountModel.id).where(
                PayflowAccountModel.client_id == client_id,
                PayflowAccountModel.portfolio_id.in_(sorted(allowed)),
            )
            options = [client_col.is_(None), client_col != client_id, account_id_col.in_(accounts)]
            if null_visible:
                options.append(account_id_col.is_(None))
            parts.append(or_(*options))
        return and_(*parts) if parts else true()
