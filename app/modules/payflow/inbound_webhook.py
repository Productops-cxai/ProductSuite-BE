"""SendGrid Inbound Parse: save an incoming email and queue it. All other work is the worker's."""

from __future__ import annotations

import json
import logging
import re
import traceback

from fastapi import APIRouter, HTTPException, Request
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.core.config import settings
from app.core.deps import DbSession
from app.infrastructure.database.models import (
    PayflowInboundEmailModel,
    PayflowInboundEndpointModel,
)
from app.infrastructure.storage.private_files import delete_private, save_private
from app.modules.payflow.sendgrid_webhook import _verify_with_key
from app.modules.payflow.services.replies.endpoints import InboundEndpointService
from app.modules.payflow.services.replies.parser import form_parts, message_key
from app.modules.payflow.services.workflow_queue import enqueue_job
from app.shared.enums import PayflowWorkflowJobType

logger = logging.getLogger("app.payflow.replies.webhook")

router = APIRouter(tags=["Webhooks · SendGrid"])

_VERIFY = re.compile(r"^verify-([a-z0-9]{26})@", re.IGNORECASE)


@router.post("/webhooks/sendgrid/inbound/{endpoint_key}")
async def receive_email(endpoint_key: str, request: Request, db: DbSession):
    # The signature covers the exact bytes, so they are read before anything else.
    raw = await request.body()
    return await run_in_threadpool(_receive, db, endpoint_key, raw, dict(request.headers))


def _receive(db: Session, endpoint_key: str, raw: bytes, headers: dict[str, str]) -> dict:
    endpoint = (
        db.query(PayflowInboundEndpointModel).filter_by(endpoint_key=endpoint_key).first()
    )
    if endpoint is None:
        raise HTTPException(status_code=404, detail="Not found")
    if not _signature_ok(endpoint, raw, headers):
        raise HTTPException(status_code=401, detail="Invalid signature")

    parts = form_parts(headers.get("content-type", ""), raw)
    email = parts.get("email")
    if email is None:
        endpoint.last_error = (
            'SendGrid is not sending the original message. Turn on "POST the raw, full MIME '
            'message" in its Inbound Parse setting.'
        )
        db.commit()
        logger.error("inbound email without raw message endpoint=%s", endpoint.id)
        raise HTTPException(status_code=400, detail="The raw message is missing")
    recipients, sender = _envelope(parts.get("envelope"))

    for address in recipients:
        code = _VERIFY.match(address)
        if code:
            InboundEndpointService(db).complete_test(endpoint, code.group(1).lower())
            return {"status": "ok"}

    key = message_key(email)
    if _already_saved(db, endpoint.id, key):
        return {"status": "ok"}
    path = None
    try:
        path = save_private("inbound", email)
        row = PayflowInboundEmailModel(
            endpoint_id=endpoint.id,
            message_key=key,
            raw_path=path,
            envelope_to=recipients,
            envelope_from=sender,
        )
        db.add(row)
        db.flush()
        enqueue_job(
            db,
            job_type=PayflowWorkflowJobType.PROCESS_INBOUND_EMAIL.value,
            payload={"inbound_email_id": row.id},
            priority=20,
        )
        db.commit()
    except Exception as exc:  # noqa: BLE001
        db.rollback()
        if path:
            delete_private(path)
        if isinstance(exc, IntegrityError) and _already_saved(db, endpoint.id, key):
            return {"status": "ok"}  # the same delivery arrived twice at once
        # The error text may quote the sender, so only its kind and place are logged.
        place = "".join(traceback.format_tb(exc.__traceback__)[-3:])
        logger.error("inbound email not saved endpoint=%s: %s\n%s", endpoint_key[:6], type(exc).__name__, place)
        raise HTTPException(status_code=500, detail="Not saved, please retry") from None
    return {"status": "ok"}


def _signature_ok(
    endpoint: PayflowInboundEndpointModel, raw: bytes, headers: dict[str, str]
) -> bool:
    if not (endpoint.public_key or "").strip():
        return (settings.APP_ENV or "").strip().lower() != "production"
    return _verify_with_key(
        raw,
        headers.get("x-twilio-email-event-webhook-signature"),
        headers.get("x-twilio-email-event-webhook-timestamp"),
        endpoint.public_key.strip(),
    )


def _envelope(raw: bytes | None) -> tuple[list[str], str | None]:
    """Who the mail server was told to deliver to, and the return address."""
    try:
        data = json.loads(raw or b"{}")
        recipients = [str(a)[:320] for a in data.get("to") or []]
        sender = data.get("from")
        return recipients, None if sender is None else str(sender)[:320]
    except (ValueError, AttributeError, TypeError):
        return [], None


def _already_saved(db: Session, endpoint_id: int, key: str) -> bool:
    return (
        db.query(PayflowInboundEmailModel.id)
        .filter_by(endpoint_id=endpoint_id, message_key=key)
        .first()
        is not None
    )
