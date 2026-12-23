"""Who changed a user's access, and when the user was last active (User detail page)."""

from __future__ import annotations

from datetime import datetime, timezone
from uuid import UUID

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.infrastructure.database.models import (
    PayflowUserAccessHistoryModel,
    UserModel,
    UserSessionModel,
)

H = PayflowUserAccessHistoryModel
MAX_ROWS = 100


def record_access(db: Session, user_id: UUID, event: str, actor: UserModel | None = None) -> None:
    """Does not commit: the line is saved together with the change it describes."""
    db.add(
        H(
            user_id=user_id,
            event=event[:500],
            actor_user_id=actor.id if actor else None,
            actor_name=(actor.full_name or actor.email) if actor else None,
            created_at=datetime.now(timezone.utc),
        )
    )


def access_history(db: Session, user_id: UUID) -> list[dict]:
    """Newest first."""
    rows = (
        db.query(H).filter(H.user_id == user_id).order_by(H.created_at.desc(), H.id.desc()).limit(MAX_ROWS)
    )
    return [{"at": r.created_at, "event": r.event, "by": r.actor_name or "PayFlow"} for r in rows]


def last_active(db: Session, user: UserModel) -> datetime | None:
    """Sign-in or token refresh; before that was recorded, the latest sign-in session."""
    at = user.last_active_at or (
        db.query(func.max(UserSessionModel.created_at)).filter(UserSessionModel.user_id == user.id).scalar()
    )
    return at.replace(tzinfo=timezone.utc) if at is not None and at.tzinfo is None else at


def last_active_label(at: datetime | None) -> str:
    if at is None:
        return "Never"
    days = (datetime.now(timezone.utc).date() - at.astimezone(timezone.utc).date()).days
    if days <= 0:
        return "Today"
    return "Yesterday" if days == 1 else f"{days} days ago"
