"""Enqueue and run auto AI workflow suggestions; Platform lists the job history."""

from __future__ import annotations

import logging
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Iterable

from sqlalchemy import or_
from sqlalchemy.orm import Session, joinedload

from app.core.exceptions import AppError, NotFoundError, ValidationAppError
from app.infrastructure.database.models import (
    PayflowAiSuggestJobModel,
    PayflowClientModel,
    PayflowPortfolioModel,
    UserModel,
)
from app.infrastructure.database.session import SessionLocal
from app.modules.payflow.services.portfolio_scope import PortfolioScope
from app.modules.payflow.services.workflow_suggestion.context import load_suggest_scope
from app.modules.payflow.services.workflow_suggestion.gates import (
    ALL_COVERED_REASON,
    evaluate_suggest_gates,
    portfolio_has_ai_workflows,
    uncovered_accounts,
)
from app.modules.payflow.services.workflow_suggestion.segmenter import build_segments
from app.modules.payflow.services.workflow_suggestion.service import WorkflowSuggestionService, _batches
from app.shared.enums import PayflowClientStatus, PayflowPortfolioStatus, UserStatus

logger = logging.getLogger("uvicorn.error")

STATUS_PENDING = "pending"
STATUS_RUNNING = "running"
STATUS_DONE = "done"
STATUS_SKIPPED = "skipped"
STATUS_FAILED = "failed"

# Do not enqueue another job while one is waiting or in flight.
_BLOCKING_STATUSES = {STATUS_PENDING, STATUS_RUNNING}
# "Suggest with AI" pressed by a person: designs a workflow for every segment, as the button
# always did. Every other trigger is automatic and only fills what has no workflow yet.
TRIGGER_MANUAL = "manual_suggest"


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class AiSuggestJobService:
    def __init__(self, db: Session):
        self.db = db

    def enqueue(
        self,
        client_id: int,
        portfolio_id: int | None,
        *,
        trigger: str,
        requested_by_user_id: uuid.UUID | None = None,
        import_run_id: int | None = None,
    ) -> PayflowAiSuggestJobModel | None:
        """Create a pending job unless one is already pending/running.

        ``portfolio_id=None`` = client-level job for parent accounts (no sub-client).

        A scope that already has AI-generated workflows gets a new job only when some of
        its eligible accounts fit no existing workflow (they moved into, or arrived in, a
        segment without one). The job then designs workflows for those accounts only.
        """
        q = self.db.query(PayflowAiSuggestJobModel).filter(
            PayflowAiSuggestJobModel.client_id == client_id,
            PayflowAiSuggestJobModel.status.in_(list(_BLOCKING_STATUSES)),
        )
        if portfolio_id is None:
            q = q.filter(PayflowAiSuggestJobModel.portfolio_id.is_(None))
        else:
            q = q.filter(PayflowAiSuggestJobModel.portfolio_id == portfolio_id)
        in_flight = q.order_by(PayflowAiSuggestJobModel.id.desc()).first()
        if in_flight:
            logger.info(
                "AI suggest skip enqueue client=%s portfolio=%s status=%s trigger=%s",
                client_id,
                portfolio_id,
                in_flight.status,
                trigger,
            )
            return None

        if trigger != TRIGGER_MANUAL and portfolio_has_ai_workflows(
            self.db, client_id, portfolio_id
        ):
            try:
                _, accounts = load_suggest_scope(self.db, client_id, portfolio_id)
            except NotFoundError:
                return None
            if not uncovered_accounts(self.db, client_id, portfolio_id, accounts):
                logger.info(
                    "AI suggest skip enqueue client=%s portfolio=%s every account is covered trigger=%s",
                    client_id,
                    portfolio_id,
                    trigger,
                )
                return None

        job = PayflowAiSuggestJobModel(
            client_id=client_id,
            portfolio_id=portfolio_id,
            trigger=trigger,
            status=STATUS_PENDING,
            requested_by_user_id=requested_by_user_id,
            import_run_id=import_run_id,
        )
        self.db.add(job)
        self.db.flush()
        logger.info(
            "AI suggest enqueued job=%s client=%s portfolio=%s trigger=%s",
            job.id,
            client_id,
            portfolio_id,
            trigger,
        )
        return job

    def start_manual(
        self, user: UserModel, client_id: int, portfolio_id: int | None
    ) -> tuple[PayflowAiSuggestJobModel, bool]:
        """ "Suggest with AI" as a background job: (job, started).

        Checked here so the person gets the reason at once instead of a failed job. While a
        job for the scope is already waiting or running that job is returned (started=False):
        a second run would only produce the same workflows twice.
        """
        gates = evaluate_suggest_gates(self.db, client_id, portfolio_id)
        if not gates.ok:
            raise ValidationAppError(gates.reason or "AI suggestion is not available for this scope")
        job = self.enqueue(
            client_id, portfolio_id, trigger=TRIGGER_MANUAL, requested_by_user_id=user.id
        )
        if job is not None:
            self.db.commit()
            return job, True
        q = self.db.query(PayflowAiSuggestJobModel).filter(
            PayflowAiSuggestJobModel.client_id == client_id,
            PayflowAiSuggestJobModel.status.in_(list(_BLOCKING_STATUSES)),
        )
        if portfolio_id is None:
            q = q.filter(PayflowAiSuggestJobModel.portfolio_id.is_(None))
        else:
            q = q.filter(PayflowAiSuggestJobModel.portfolio_id == portfolio_id)
        return q.order_by(PayflowAiSuggestJobModel.id.desc()).first(), False

    def get_job(self, job_id: int) -> dict[str, Any] | None:
        job = (
            self.db.query(PayflowAiSuggestJobModel)
            .options(
                joinedload(PayflowAiSuggestJobModel.client),
                joinedload(PayflowAiSuggestJobModel.portfolio),
            )
            .filter(PayflowAiSuggestJobModel.id == job_id)
            .first()
        )
        return self._serialize(job) if job else None

    def enqueue_many(
        self,
        pairs: Iterable[tuple[int, int | None]],
        *,
        trigger: str,
        requested_by_user_id: uuid.UUID | None = None,
        import_run_id: int | None = None,
    ) -> list[int]:
        ids: list[int] = []
        seen: set[tuple[int, int | None]] = set()
        for client_id, portfolio_id in pairs:
            key = (client_id, portfolio_id)
            if key in seen:
                continue
            seen.add(key)
            job = self.enqueue(
                client_id,
                portfolio_id,
                trigger=trigger,
                requested_by_user_id=requested_by_user_id,
                import_run_id=import_run_id,
            )
            if job:
                ids.append(job.id)
        return ids

    def enqueue_for_client(
        self,
        client_id: int,
        *,
        trigger: str,
        requested_by_user_id: uuid.UUID | None = None,
    ) -> list[int]:
        """Enqueue portfolio jobs + a client-level (parent accounts) job."""
        portfolios = (
            self.db.query(PayflowPortfolioModel)
            .filter(PayflowPortfolioModel.client_id == client_id)
            .all()
        )
        pairs: list[tuple[int, int | None]] = [(client_id, p.id) for p in portfolios]
        # Always include parent-level scope so accounts without a sub-client get AI coverage.
        pairs.append((client_id, None))
        return self.enqueue_many(
            pairs,
            trigger=trigger,
            requested_by_user_id=requested_by_user_id,
        )

    def requeue_missing(
        self,
        *,
        requested_by_user_id: uuid.UUID | None = None,
        client_id: int | None = None,
        trigger: str = "requeue_missing",
    ) -> list[int]:
        """Enqueue AI suggest for active scopes that have no AI-generated workflows.

        Covers active portfolios and client-level (parent) scopes on active clients.
        """
        q = (
            self.db.query(PayflowPortfolioModel)
            .join(PayflowClientModel, PayflowPortfolioModel.client_id == PayflowClientModel.id)
            .filter(
                PayflowClientModel.status == PayflowClientStatus.ACTIVE.value,
                PayflowPortfolioModel.status == PayflowPortfolioStatus.ACTIVE.value,
            )
        )
        if client_id is not None:
            q = q.filter(PayflowPortfolioModel.client_id == client_id)
        portfolios = q.all()
        pairs: list[tuple[int, int | None]] = [(p.client_id, p.id) for p in portfolios]

        clients_q = self.db.query(PayflowClientModel).filter(
            PayflowClientModel.status == PayflowClientStatus.ACTIVE.value
        )
        if client_id is not None:
            clients_q = clients_q.filter(PayflowClientModel.id == client_id)
        for client in clients_q.all():
            pairs.append((client.id, None))

        job_ids = self.enqueue_many(
            pairs,
            trigger=trigger,
            requested_by_user_id=requested_by_user_id,
        )
        if job_ids:
            self.db.commit()
        logger.info(
            "AI suggest requeue_missing scanned=%s enqueued=%s client_id=%s",
            len(pairs),
            len(job_ids),
            client_id,
        )
        return job_ids

    def process(self, job_id: int) -> None:
        job = (
            self.db.query(PayflowAiSuggestJobModel)
            .filter(PayflowAiSuggestJobModel.id == job_id)
            .first()
        )
        if not job:
            logger.warning("AI suggest job=%s not found", job_id)
            return
        if job.status != STATUS_PENDING:
            logger.info("AI suggest job=%s not pending (%s)", job_id, job.status)
            return

        # Claim in one statement: the API process and the worker's recovery sweep
        # may both pick the same pending job; only one may run it.
        claimed = (
            self.db.query(PayflowAiSuggestJobModel)
            .filter(
                PayflowAiSuggestJobModel.id == job_id,
                PayflowAiSuggestJobModel.status == STATUS_PENDING,
            )
            .update(
                {"status": STATUS_RUNNING, "started_at": _utcnow()},
                synchronize_session=False,
            )
        )
        self.db.commit()
        if not claimed:
            logger.info("AI suggest job=%s already claimed elsewhere", job_id)
            return
        self.db.refresh(job)

        t0 = time.perf_counter()
        try:
            gates = evaluate_suggest_gates(self.db, job.client_id, job.portfolio_id)
            if not gates.ok:
                self._finish(
                    job,
                    STATUS_SKIPPED,
                    skip_reason=gates.reason,
                    duration_ms=int((time.perf_counter() - t0) * 1000),
                )
                logger.info(
                    "AI suggest job=%s skipped: %s",
                    job.id,
                    gates.reason,
                )
                return

            # An automatic run on a scope that already has AI workflows only designs workflows
            # for the accounts that fit none of them. A person's Suggest designs all of them.
            only_uncovered = job.trigger != TRIGGER_MANUAL and portfolio_has_ai_workflows(
                self.db, job.client_id, job.portfolio_id
            )
            _, accounts = load_suggest_scope(self.db, job.client_id, job.portfolio_id)
            if only_uncovered:
                accounts = uncovered_accounts(self.db, job.client_id, job.portfolio_id, accounts)
                if not accounts:
                    self._finish(
                        job,
                        STATUS_SKIPPED,
                        skip_reason=ALL_COVERED_REASON,
                        duration_ms=int((time.perf_counter() - t0) * 1000),
                    )
                    logger.info("AI suggest job=%s skipped: every account is covered", job.id)
                    return

            user = self._resolve_user(job)
            if not user:
                self._finish(
                    job,
                    STATUS_FAILED,
                    error_message="No user available to run AI suggest (missing requested_by_user_id)",
                    duration_ms=int((time.perf_counter() - t0) * 1000),
                )
                return

            segments = build_segments(accounts)["segments"]
            batches = _batches(segments)
            job.segments_count = len(segments)
            job.batches_count = len(batches)
            self.db.commit()

            result = WorkflowSuggestionService(self.db).suggest_workflows(
                user, job.client_id, job.portfolio_id, only_uncovered=only_uncovered
            )
            workflows = result.get("workflows") or []
            ids = [w.get("id") for w in workflows if isinstance(w, dict) and w.get("id") is not None]
            # Approximate: one primary LLM call per batch (retries not counted precisely).
            job.groq_calls = len(batches)
            self._finish(
                job,
                STATUS_DONE,
                workflows_created=len(ids),
                workflow_ids=ids,
                duration_ms=int((time.perf_counter() - t0) * 1000),
            )
            logger.info(
                "AI suggest job=%s done workflows=%s ids=%s duration_ms=%s",
                job.id,
                len(ids),
                ids,
                job.duration_ms,
            )
        except AppError as exc:
            self.db.rollback()
            job = self.db.query(PayflowAiSuggestJobModel).filter_by(id=job_id).first()
            if job:
                self._finish(
                    job,
                    STATUS_FAILED,
                    error_message=str(exc.message),
                    duration_ms=int((time.perf_counter() - t0) * 1000),
                )
            logger.exception("AI suggest job=%s failed: %s", job_id, exc.message)
        except Exception as exc:
            self.db.rollback()
            job = self.db.query(PayflowAiSuggestJobModel).filter_by(id=job_id).first()
            if job:
                self._finish(
                    job,
                    STATUS_FAILED,
                    error_message=str(exc)[:2000],
                    duration_ms=int((time.perf_counter() - t0) * 1000),
                )
            logger.exception("AI suggest job=%s failed unexpectedly", job_id)

    def list_jobs(
        self,
        *,
        search: str | None = None,
        status: str | None = None,
        client_id: int | None = None,
        portfolio_id: int | None = None,
        limit: int = 100,
        scope: PortfolioScope | None = None,
    ) -> list[dict[str, Any]]:
        q = (
            self.db.query(PayflowAiSuggestJobModel)
            .options(
                joinedload(PayflowAiSuggestJobModel.client),
                joinedload(PayflowAiSuggestJobModel.portfolio),
            )
            .order_by(PayflowAiSuggestJobModel.id.desc())
        )
        if status:
            q = q.filter(PayflowAiSuggestJobModel.status == status)
        if client_id is not None:
            q = q.filter(PayflowAiSuggestJobModel.client_id == client_id)
        if portfolio_id is not None:
            q = q.filter(PayflowAiSuggestJobModel.portfolio_id == portfolio_id)
        if scope is not None:
            q = q.filter(
                scope.clause(
                    PayflowAiSuggestJobModel.client_id,
                    PayflowAiSuggestJobModel.portfolio_id,
                    null_visible=True,
                )
            )
        if search:
            like = f"%{search.strip()}%"
            q = (
                q.outerjoin(PayflowClientModel, PayflowAiSuggestJobModel.client_id == PayflowClientModel.id)
                .outerjoin(
                    PayflowPortfolioModel,
                    PayflowAiSuggestJobModel.portfolio_id == PayflowPortfolioModel.id,
                )
                .filter(
                    or_(
                        PayflowClientModel.name.ilike(like),
                        PayflowClientModel.code.ilike(like),
                        PayflowPortfolioModel.name.ilike(like),
                        PayflowPortfolioModel.code.ilike(like),
                        PayflowAiSuggestJobModel.trigger.ilike(like),
                        PayflowAiSuggestJobModel.skip_reason.ilike(like),
                        PayflowAiSuggestJobModel.error_message.ilike(like),
                        PayflowAiSuggestJobModel.status.ilike(like),
                    )
                )
                .distinct()
            )
        rows = q.limit(min(limit, 500)).all()
        return [self._serialize(r) for r in rows]

    def _resolve_user(self, job: PayflowAiSuggestJobModel) -> UserModel | None:
        if job.requested_by_user_id:
            user = (
                self.db.query(UserModel)
                .filter(UserModel.id == job.requested_by_user_id)
                .first()
            )
            if user:
                return user
        # Fallback so requeue / import without actor still can create strategies.
        return (
            self.db.query(UserModel)
            .filter(UserModel.status == UserStatus.ACTIVE.value)
            .order_by(UserModel.created_at.asc())
            .first()
        )

    def _finish(
        self,
        job: PayflowAiSuggestJobModel,
        status: str,
        *,
        skip_reason: str | None = None,
        error_message: str | None = None,
        workflows_created: int = 0,
        workflow_ids: list | None = None,
        duration_ms: int | None = None,
    ) -> None:
        job.status = status
        job.skip_reason = skip_reason
        job.error_message = error_message
        job.workflows_created = workflows_created
        job.workflow_ids = workflow_ids
        job.finished_at = _utcnow()
        job.duration_ms = duration_ms
        self.db.commit()

    def _serialize(self, job: PayflowAiSuggestJobModel) -> dict[str, Any]:
        client = job.client
        portfolio = job.portfolio
        return {
            "id": job.id,
            "client_id": job.client_id,
            "client_name": client.name if client else None,
            "client_code": client.code if client else None,
            "portfolio_id": job.portfolio_id,
            "portfolio_name": (
                portfolio.name
                if portfolio
                else ("Parent client" if job.portfolio_id is None else None)
            ),
            "portfolio_code": portfolio.code if portfolio else None,
            "trigger": job.trigger,
            "status": job.status,
            "skip_reason": job.skip_reason,
            "error_message": job.error_message,
            "requested_by_user_id": str(job.requested_by_user_id) if job.requested_by_user_id else None,
            "import_run_id": job.import_run_id,
            "workflows_created": job.workflows_created,
            "workflow_ids": list(job.workflow_ids or []),
            "segments_count": job.segments_count,
            "batches_count": job.batches_count,
            "groq_calls": job.groq_calls,
            "started_at": job.started_at,
            "finished_at": job.finished_at,
            "duration_ms": job.duration_ms,
            "created_at": job.created_at,
        }


def process_ai_suggest_jobs(job_ids: list[int]) -> None:
    """Background entry: each job gets its own DB session."""
    for job_id in job_ids:
        db = SessionLocal()
        try:
            AiSuggestJobService(db).process(job_id)
        finally:
            db.close()


def schedule_ai_suggest_jobs(background_tasks: Any, job_ids: list[int]) -> None:
    """Attach processing to FastAPI BackgroundTasks when there is work."""
    if not job_ids:
        return
    background_tasks.add_task(process_ai_suggest_jobs, list(job_ids))
