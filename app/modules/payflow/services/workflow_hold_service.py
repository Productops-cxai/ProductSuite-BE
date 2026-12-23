"""A person's hold on an account's automated messages.

It belongs to the account, not to one run: a new workflow version starts a new run and
would otherwise escape it.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.exceptions import ForbiddenError, NotFoundError
from app.infrastructure.database.models import (
    PayflowAccountModel,
    PayflowClientModel,
    PayflowConversationAuditModel,
    PayflowEngagementEventModel,
    PayflowStrategyModel,
    PayflowWorkflowHoldModel,
    PayflowWorkflowJobModel,
    PayflowWorkflowRunModel,
    PayflowWorkflowStepRunModel,
    UserModel,
)
from app.modules.payflow.reply_schemas import ReplyError
from app.modules.payflow.services.access_context_service import AccessContextService
from app.modules.payflow.services.workflow_queue import enqueue_execute_step, enqueue_reassess_run
from app.shared.enums import (
    PayflowWorkflowJobStatus,
    PayflowWorkflowJobType,
    PayflowWorkflowRunStatus,
)

OPEN_RUN = (
    PayflowWorkflowRunStatus.ACTIVE.value,
    PayflowWorkflowRunStatus.WAITING.value,
    PayflowWorkflowRunStatus.PAUSED_HUMAN_REVIEW.value,
)



def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


HOLD_REASONS = (
    "Already Paid",
    "Balance Dispute",
    "Wrong Customer / Account",
    "Financial Hardship",
    "Payment Arrangement Under Review",
    "Other",
)
MAX_REMARKS = 2000


class WorkflowOnHold(Exception):
    """A workflow message was about to go out while its account is on hold."""


class WorkflowHoldService:
    def __init__(self, db: Session):
        self.db = db

    def active_hold(self, account_id: int) -> PayflowWorkflowHoldModel | None:
        return (
            self.db.query(PayflowWorkflowHoldModel)
            .filter(
                PayflowWorkflowHoldModel.account_id == account_id,
                PayflowWorkflowHoldModel.released_at.is_(None),
            )
            .first()
        )

    def open_run(self, account_id: int) -> PayflowWorkflowRunModel | None:
        return self._open_runs(account_id).first()

    def _open_runs(self, account_id: int):
        return (
            self.db.query(PayflowWorkflowRunModel)
            .filter(
                PayflowWorkflowRunModel.account_id == account_id,
                PayflowWorkflowRunModel.status.in_(OPEN_RUN),
            )
            .order_by(PayflowWorkflowRunModel.id.desc())
        )

    # --- What a person does -----------------------------------------------------------

    def account_for(
        self, user: UserModel, account_id: int, permission: str
    ) -> PayflowAccountModel:
        access = AccessContextService(self.db)
        account = self.db.get(PayflowAccountModel, account_id)
        if account is None or not access.can_see_client(user, account.client_id):
            raise NotFoundError("Account not found")
        access.assert_account_in_scope(user, account)
        if not access.can(user, permission, account.client_id):
            raise ForbiddenError(f"Permission required: {permission}")
        return account

    def hold(
        self, user: UserModel, account_id: int, *, reason: str, remarks: str | None
    ) -> PayflowWorkflowHoldModel:
        """Does not commit. A message already handed to the provider is not recalled."""
        account = self.account_for(user, account_id, "hold_workflows")
        if reason not in HOLD_REASONS:
            raise ReplyError("invalid_reason", "Please choose a reason for the hold.")
        run = self.open_run(account.id)
        if self.active_hold(account.id) is None and run is None:
            raise ReplyError(
                "no_active_workflow",
                "This account has no active workflow to put on hold.",
                status_code=409,
            )
        row = PayflowWorkflowHoldModel(
            account_id=account.id,
            client_id=account.client_id,
            run_id=run.id if run else None,
            reason=reason,
            remarks=(remarks or "").strip()[:MAX_REMARKS] or None,
            held_by_user_id=user.id,
            held_by_name=user.full_name,
            held_at=_utcnow(),
        )
        try:
            with self.db.begin_nested():
                self.db.add(row)
                self.db.flush()
        except IntegrityError:  # one active hold per account
            raise ReplyError(
                "already_on_hold", "The workflow is already on hold.", status_code=409
            ) from None
        self._audit(account, "workflow_held", user, reason=reason, hold=row)
        return row

    def resume(self, user: UserModel, account_id: int) -> None:
        """The stopped step continues; steps that are not due yet keep their time.

        Commits a refusal (its audit), not a success.
        """
        account = self.account_for(user, account_id, "resume_workflows")
        hold = (
            self.db.query(PayflowWorkflowHoldModel)
            .filter_by(account_id=account.id, released_at=None)
            .populate_existing()
            .with_for_update()
            .first()
        )
        if hold is None:
            raise ReplyError("not_on_hold", "The workflow is not on hold.", status_code=409)
        blocked = self._resume_block(account)
        if blocked:
            self._audit(account, "workflow_resume_refused", user, reason=blocked, hold=hold)
            self.db.commit()
            raise ReplyError(
                "resume_blocked", f"The workflow cannot be resumed. {blocked}", status_code=409
            )
        hold.released_by_user_id, hold.released_by_name = user.id, user.full_name
        hold.released_at = _utcnow()
        self._audit(account, "workflow_resumed", user, reason=None, hold=hold)
        for run in self._open_runs(account.id).filter(
            PayflowWorkflowRunModel.status != PayflowWorkflowRunStatus.PAUSED_HUMAN_REVIEW.value
        ):
            self.continue_run(run)
        self.db.flush()

    def _resume_block(self, account: PayflowAccountModel) -> str | None:
        """Why automated messages must not start again. Temporary limits are not a reason:
        the normal checks delay the message."""
        from app.modules.payflow.services.communication_service import PayflowCommunicationService
        from app.modules.payflow.services.workflow_execution_service import (
            _account_execution_block_reason,
        )

        reason = _account_execution_block_reason(account)
        if reason:
            return reason
        if (account.account_status or "").strip().upper() == "CLOSED":
            return "The account is closed."
        if float(account.outstanding_balance or 0) <= 0:
            return "Nothing is owed on this account."
        client = self.db.get(PayflowClientModel, account.client_id)
        channels = [
            name
            for name, enabled in (("Email", client.channel_email), ("SMS", client.channel_sms))
            if enabled is not False
        ]
        reasons = []
        for channel in channels:
            allowed = PayflowCommunicationService(self.db).evaluate_send_eligibility(
                account, channel=channel
            )
            if allowed["ok"] or allowed["eligibility_status"] != "Blocked":
                return None
            if allowed["next_eligible_at"] is not None:
                return None
            reasons.append(f"{channel}: {allowed['restriction_reason']}")
        if not reasons:
            return "Email and SMS are turned off for this Client."
        return f"The customer cannot be contacted. {'; '.join(reasons)}"

    def continue_run(self, run: PayflowWorkflowRunModel) -> None:
        last = (
            self.db.query(PayflowWorkflowStepRunModel)
            .filter_by(run_id=run.id)
            .order_by(PayflowWorkflowStepRunModel.id.desc())
            .first()
        )
        stopped = last.result_json if last is not None and last.status == "blocked" else None
        stopped = stopped if isinstance(stopped, dict) and stopped.get("workflow_hold") else None
        if stopped is not None and not self._has_job(run.id):
            run.last_error = None
            enqueue_execute_step(
                self.db,
                run_id=run.id,
                step_id=last.step_id,
                account_id=run.account_id,
                strategy_id=run.strategy_id,
                # As it was when it stopped, e.g. already approved by a reviewer.
                payload=stopped.get("flags") or None,
            )
            if last.kind == "Communication":
                return  # looks at what happened in the meantime by itself
        happened = (
            self.db.query(PayflowEngagementEventModel.id)
            .filter_by(run_id=run.id, processed_at=None)
            .first()
        )
        strategy = self.db.get(PayflowStrategyModel, run.strategy_id)
        if happened and strategy is not None and strategy.adaptive:
            enqueue_reassess_run(
                self.db,
                run_id=run.id,
                account_id=run.account_id,
                strategy_id=run.strategy_id,
                payload={"trigger": "event"},
            )

    def _has_job(self, run_id: int) -> bool:
        return (
            self.db.query(PayflowWorkflowJobModel.id)
            .filter(
                PayflowWorkflowJobModel.run_id == run_id,
                PayflowWorkflowJobModel.job_type.in_(
                    (
                        PayflowWorkflowJobType.EXECUTE_STEP.value,
                        PayflowWorkflowJobType.RESUME_RUN.value,
                    )
                ),
                PayflowWorkflowJobModel.status.in_(
                    (
                        PayflowWorkflowJobStatus.PENDING.value,
                        PayflowWorkflowJobStatus.RUNNING.value,
                    )
                ),
            )
            .first()
            is not None
        )

    def _audit(
        self,
        account: PayflowAccountModel,
        action: str,
        user: UserModel,
        *,
        reason: str | None,
        hold: PayflowWorkflowHoldModel,
    ) -> None:
        self.db.add(
            PayflowConversationAuditModel(
                account_id=account.id,
                action=action,
                actor_user_id=user.id,
                actor_name=user.full_name,
                reason=reason,
                details={"hold_id": hold.id},
                created_at=_utcnow(),
            )
        )
        self.db.flush()

    # --- What is shown ----------------------------------------------------------------

    def view(self, account_id: int) -> dict[str, Any]:
        """What the workflow card shows, for the inbox and Case Details."""
        hold, run = self.active_hold(account_id), self.open_run(account_id)
        strategy = self.db.get(PayflowStrategyModel, run.strategy_id) if run else None
        if hold:
            status = "On Hold"
        elif run is None:
            status = "No active workflow"
        elif run.status == PayflowWorkflowRunStatus.PAUSED_HUMAN_REVIEW.value:
            status = "Waiting for human review"
        else:
            status = "Active"
        label, at = ("Suspended", None) if hold else self._next(run, strategy)
        return {
            "on_hold": hold is not None,
            "reason": hold.reason if hold else None,
            "remarks": hold.remarks if hold else None,
            "held_by": hold.held_by_name if hold else None,
            "held_since": hold.held_at if hold else None,
            "workflow": strategy.name if strategy else None,
            "workflow_status": status,
            "next_scheduled": label,
            "next_scheduled_at": at,
        }

    def _next(self, run: PayflowWorkflowRunModel | None, strategy: PayflowStrategyModel | None):
        """(name of the next step, when), or nothing is planned."""
        job = run and (
            self.db.query(PayflowWorkflowJobModel)
            .filter(
                PayflowWorkflowJobModel.run_id == run.id,
                PayflowWorkflowJobModel.job_type == PayflowWorkflowJobType.EXECUTE_STEP.value,
                PayflowWorkflowJobModel.status == PayflowWorkflowJobStatus.PENDING.value,
            )
            .order_by(PayflowWorkflowJobModel.scheduled_at)
            .first()
        )
        if not job:
            return None, None
        from app.modules.payflow.services.workflow_execution_service import (
            WorkflowExecutionService,
        )

        steps = WorkflowExecutionService(self.db)._run_steps(run, strategy) if strategy else []
        step = next((s for s in steps if isinstance(s, dict) and s.get("id") == job.step_id), {})
        return step.get("title") or step.get("kind") or "Next step", job.scheduled_at
