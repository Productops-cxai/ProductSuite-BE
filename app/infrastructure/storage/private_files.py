"""Customers' files and raw emails. Never under ``uploads``, which is public."""

from __future__ import annotations

from pathlib import Path
from uuid import uuid4

from sqlalchemy import event
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.exceptions import NotFoundError

_APP_ROOT = Path(__file__).resolve().parents[3]
_DOOMED = "private_files_to_delete"


def _resolve(path: str) -> Path:
    root = (_APP_ROOT / settings.PRIVATE_STORAGE_DIR).resolve()  # an absolute setting wins
    target = (root / (path or "")).resolve()
    if target == root or not target.is_relative_to(root):
        raise NotFoundError("File not found")
    return target


def save_private(folder: str, data: bytes) -> str:
    """Returns a random relative path; the customer's own file name is never used on disk."""
    path = f"{folder}/{uuid4().hex}"
    target = _resolve(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    return path


def open_private(path: str) -> bytes:
    target = _resolve(path)
    if not target.is_file():
        raise NotFoundError("File not found")
    return target.read_bytes()


def delete_private(path: str) -> None:
    _resolve(path).unlink(missing_ok=True)


def delete_after_commit(db: Session, *paths: str | None) -> None:
    """Remove files only once the database no longer points to them."""
    db.info.setdefault(_DOOMED, []).extend(p for p in paths if p)


@event.listens_for(Session, "after_commit")
def _delete_doomed(session: Session) -> None:
    if not session.in_nested_transaction():
        for path in session.info.pop(_DOOMED, []):
            delete_private(path)


@event.listens_for(Session, "after_rollback")
def _keep_files(session: Session) -> None:
    session.info.pop(_DOOMED, None)
