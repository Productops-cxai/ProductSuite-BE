"""History of a client's SendGrid connection and sender emails."""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy.orm import Session

from app.infrastructure.database.models import PayflowSenderAuditModel, UserModel

A = PayflowSenderAuditModel
MAX_ROWS = 200


def record_sender(
    db: Session,
    client_id: int,
    action: str,
    actor: UserModel | None = None,
    *,
    previous: str | None = None,
    next: str | None = None,
) -> None:
    """Does not commit: saved together with the change. Never pass a key."""
    db.add(
        A(
            client_id=client_id,
            action=action,
            previous=(previous or "")[:500] or None,
            next=(next or "")[:500] or None,
            actor_user_id=actor.id if actor else None,
            actor_name=(actor.full_name or actor.email) if actor else None,
            created_at=datetime.now(timezone.utc),
        )
    )


def sender_history(db: Session, client_id: int) -> list[dict]:
    """Newest first."""
    rows = db.query(A).filter(A.client_id == client_id).order_by(A.id.desc()).limit(MAX_ROWS)
    return [
        {
            "at": r.created_at,
            "user": r.actor_name or "PayFlow",
            "action": r.action,
            "previous": r.previous,
            "next": r.next,
        }
        for r in rows
    ]
