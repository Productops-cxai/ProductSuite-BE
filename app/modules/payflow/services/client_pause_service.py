"""Pausing a client: no workflow or manual email / SMS goes out until it is resumed.

Workflows stop before their next step and keep their place. Accounts, payments and customer
replies (agent answers, automatic acknowledgments) keep working.
"""

from __future__ import annotations

from sqlalchemy.orm import Session

from app.core.exceptions import NotFoundError, ValidationAppError
from app.infrastructure.database.models import (
    PayflowAccountModel,
    PayflowClientModel,
    PayflowWorkflowHoldModel,
    PayflowWorkflowRunModel,
)
from app.modules.payflow.services.workflow_hold_service import OPEN_RUN, WorkflowHoldService
from app.shared.enums import PayflowClientStatus, PayflowWorkflowRunStatus

PAUSED_REASON = "Client is paused"


def is_paused(client: PayflowClientModel | None) -> bool:
    return client is not None and client.status == PayflowClientStatus.PAUSED.value


class ClientPauseService:
    def __init__(self, db: Session):
        self.db = db

    def _client(self, client_id: int) -> PayflowClientModel:
        client = (
            self.db.query(PayflowClientModel)
            .filter(PayflowClientModel.id == client_id)
            .populate_existing()
            .with_for_update()
            .first()
        )
        if client is None:
            raise NotFoundError("Client not found")
        return client

    def pause(self, client_id: int) -> None:
        client = self._client(client_id)
        if client.status != PayflowClientStatus.ACTIVE.value:
            raise ValidationAppError("Only an Active client can be paused")
        client.status = PayflowClientStatus.PAUSED.value
        self.db.commit()

    def resume(self, client_id: int) -> None:
        client = self._client(client_id)
        if client.status != PayflowClientStatus.PAUSED.value:
            raise ValidationAppError("Only a Paused client can be resumed")
        client.status = PayflowClientStatus.ACTIVE.value
        Run, Hold = PayflowWorkflowRunModel, PayflowWorkflowHoldModel
        held = (
            self.db.query(Hold.id)
            .filter(Hold.account_id == Run.account_id, Hold.released_at.is_(None))
            .exists()
        )
        runs = (
            self.db.query(Run)
            .join(PayflowAccountModel, PayflowAccountModel.id == Run.account_id)
            .filter(
                PayflowAccountModel.client_id == client_id,
                Run.status.in_(OPEN_RUN),
                Run.status != PayflowWorkflowRunStatus.PAUSED_HUMAN_REVIEW.value,
                ~held,  # a person's hold is released by a person
            )
            .order_by(Run.id)
        )
        holds = WorkflowHoldService(self.db)
        for run in runs.all():
            holds.continue_run(run)
        self.db.commit()
