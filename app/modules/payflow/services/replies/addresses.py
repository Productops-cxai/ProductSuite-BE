"""Reply-To addresses: the token tells which email or conversation an answer belongs to."""

from __future__ import annotations

import logging
import re

from sqlalchemy.orm import Session

from app.infrastructure.database.models import (
    PayflowAccountModel,
    PayflowClientModel,
    PayflowReplyAddressModel,
)
from app.modules.payflow.services.replies.endpoints import InboundEndpointService, random_token

logger = logging.getLogger("app.payflow.replies.addresses")

_TOKEN = re.compile(r"(?<![a-z0-9._+-])r-([a-z0-9]{26})@", re.IGNORECASE)


def reply_to_for(
    db: Session,
    *,
    client: PayflowClientModel | None,
    account: PayflowAccountModel,
    communication_id: int | None = None,
    conversation_id: int | None = None,
) -> str | None:
    """The address for answers to this email. None when replies cannot be received.

    It never stops the email itself: any problem here means no Reply-To.
    """
    try:
        with db.begin_nested():
            endpoint = InboundEndpointService(db).host_for(client)
            if endpoint is None:
                logger.warning("no verified reply domain client_id=%s", account.client_id)
                return None
            values = {"communication_id": communication_id, "conversation_id": conversation_id}
            row = db.query(PayflowReplyAddressModel).filter_by(**values).first()
            if row is None:
                row = PayflowReplyAddressModel(
                    token=random_token(26),
                    client_id=account.client_id,
                    account_id=account.id,
                    **values,
                )
                db.add(row)
            return f"r-{row.token}@{endpoint.hostname}"
    except Exception:  # noqa: BLE001
        logger.exception("reply address failed client_id=%s", account.client_id)
        return None


def find_token(addresses: list[str]) -> str | None:
    """The token of the first PayFlow reply address among these."""
    for address in addresses:
        match = _TOKEN.search(address or "")
        if match:
            return match.group(1).lower()
    return None
