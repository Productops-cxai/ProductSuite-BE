"""Customer replies: portfolio access, inbound email, conversations and workflow holds.

Every table here is new, so unique rules live in the table itself (schema_sync cannot
add them to a table that already exists).
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Integer, UniqueConstraint, func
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
