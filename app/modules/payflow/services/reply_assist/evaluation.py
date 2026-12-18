"""Evaluation data of the reply AI (PAYFLOW-286, FR-08 / FR-09) - for people to judge the AI, never to train it.

One row per agent reply that went out (or may have): the customer's email, what the AI read it as and what the
agent said, the AI draft and the text sent, the label (outcomes.py), and what the AI got wrong on the way. Every
text is masked (privacy.py), so the export carries no customer's identity. Same shape as the workflow AI export
(services/ai_eval_export_service.py): CSV, or JSON with a summary.
"""

from __future__ import annotations

import csv
import io
import json
from collections import Counter
from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

from sqlalchemy.orm import Session

from app.core.exceptions import ForbiddenError
from app.infrastructure.database.models import (
    PayflowAccountModel,
    PayflowConversationMessageModel as Message,
    PayflowConversationModel as Conversation,
    PayflowReplyAiDraftModel as AiDraft,
    PayflowReplyIntentModel as Intent,
    PayflowReplyOutcomeModel as Outcome,
    UserModel,
)
from app.modules.payflow.services.replies.queries import AUDIT, ReplyQueries, _moment
from app.modules.payflow.services.replies.state import aware
from app.modules.payflow.services.reply_assist.drafts import reference
from app.modules.payflow.services.reply_assist.outcomes import ACCEPTED, MANUAL, MODIFIED
from app.modules.payflow.services.reply_assist.privacy import mask

MAX_ROWS = 5000
USE = "Evaluation candidate - not training data"
COLUMNS = [
    "reply_id",
    "sent_at",
    "client_code",
    "client_name",
    "conversation",
    "agent",
    "customer_email",
    "ai_intent",
    "ai_confidence",
    "agent_intent",
    "intent_agreed",
    "label",
    "ai_draft",
    "ai_drafts_for_email",
    "draft_source",
    "regenerated",
    "failed_checks",
    "ai_draft_text",
    "sent_text",
    "send_status",
    "model",
    "prompt_version",
    "use",
    "export_reference",
]


class ReplyAiEvaluation:
    def __init__(self, db: Session):
        self.db = db
        self.queries = ReplyQueries(db)

    def export(
        self,
        user: UserModel,
        *,
        format: str = "csv",
        client_id: int | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
    ) -> tuple[str, bytes]:
        """(file name, content). Replies sent from `date_from` to `date_to` (each a day, "2026-12-17", the whole
        of it in UTC, or a time), newest first."""
        if not self.queries.access.can(user, AUDIT):
            raise ForbiddenError(f"Permission required: {AUDIT}")
        ref = f"REPLYAI-{uuid4().hex[:12].upper()}"
        filters = {"client_id": client_id, "date_from": date_from, "date_to": date_to}
        rows = [{**row, "export_reference": ref} for row in self.rows(user, **filters)]
        if format == "json":
            payload = {
                "generated_at": datetime.now(timezone.utc).isoformat(),
                "export_reference": ref,
                "use": USE,
                "summary": self.summary(user, rows, **filters),
                "rows": rows,
            }
            return f"reply-ai-eval-{ref}.json", json.dumps(payload, default=str, indent=2).encode("utf-8")
        buf = io.StringIO()
        writer = csv.DictWriter(buf, fieldnames=COLUMNS, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
        return f"reply-ai-eval-{ref}.csv", buf.getvalue().encode("utf-8-sig")

    def rows(
        self,
        user: UserModel,
        *,
        client_id: int | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
    ) -> list[dict[str, Any]]:
        start, end = _moment(date_from, end=False), _moment(date_to, end=True)
        query = (
            self.db.query(Outcome, Message)
            .join(Message, Message.id == Outcome.message_id)
            .filter(
                Outcome.conversation_id.in_(self._scope(user)),
                Message.send_status != "failed",  # never reached the customer
            )
            .order_by(Message.at.desc(), Message.id.desc())
        )
        if client_id:
            query = query.filter(Outcome.client_id == client_id)
        if start:
            query = query.filter(Message.at >= start)
        if end:
            query = query.filter(Message.at <= end)
        found = query.limit(MAX_ROWS).all()
        drafts = _by_id(self.db, AiDraft, [o.ai_draft_id for o, _ in found])
        answered = _by_id(self.db, Message, [o.answered_message_id for o, _ in found])
        accounts = _by_id(self.db, PayflowAccountModel, [o.account_id for o, _ in found])
        conversations = _by_id(self.db, Conversation, [o.conversation_id for o, _ in found])
        read = self.db.query(Intent).filter(Intent.message_id.in_(list(answered))) if answered else []
        intents = {row.message_id: row for row in read}
        made: dict[int, list[str]] = {}  # every AI draft for the email, the one used or not (FR-08)
        for draft in self.db.query(AiDraft).filter(AiDraft.message_id.in_(list(answered))).order_by(AiDraft.id):
            made.setdefault(draft.message_id, []).append(reference(draft))
        return [
            _row(outcome, message, drafts.get(outcome.ai_draft_id), answered.get(outcome.answered_message_id),
                 intents.get(outcome.answered_message_id), accounts[outcome.account_id],
                 conversations[outcome.conversation_id], made.get(outcome.answered_message_id, []))
            for outcome, message in found
        ]  # fmt: skip

    def summary(
        self,
        user: UserModel,
        rows: list[dict[str, Any]],
        *,
        client_id: int | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
    ) -> dict[str, Any]:
        """The labels, how often the agent agreed with the AI's intent, and the AI drafts made in the period."""
        start, end = _moment(date_from, end=False), _moment(date_to, end=True)
        labels = Counter(row["label"] for row in rows)
        compared = [row["intent_agreed"] for row in rows if row["intent_agreed"] is not None]
        made = self.db.query(AiDraft).filter(AiDraft.conversation_id.in_(self._scope(user)))
        if client_id:
            made = made.filter(AiDraft.client_id == client_id)
        if start:
            made = made.filter(AiDraft.created_at >= start)
        if end:
            made = made.filter(AiDraft.created_at <= end)
        return {
            "replies": len(rows),
            "accepted_without_changes": labels[ACCEPTED],
            "modified": labels[MODIFIED],
            "manual": labels[MANUAL],
            "ai_draft_used_pct": _pct(labels[ACCEPTED] + labels[MODIFIED], len(rows)),
            "accepted_of_used_pct": _pct(labels[ACCEPTED], labels[ACCEPTED] + labels[MODIFIED]),
            "intents_compared": len(compared),
            "intent_agreement_pct": _pct(sum(compared), len(compared)),
            "ai_drafts_made": made.count(),
            "fallback_drafts": made.filter(AiDraft.source == "fallback").count(),
            "drafts_with_failed_checks": made.filter(AiDraft.failed_checks.is_not(None)).count(),
        }

    def _scope(self, user: UserModel):
        """The conversations this user may audit: clients where they hold view_ai_audit_trail, their portfolios."""
        return self.queries._conversations(user, AUDIT).with_entities(Conversation.id).scalar_subquery()


def _row(
    outcome: Outcome,
    message: Message,
    draft: AiDraft | None,
    answered: Message | None,
    intent: Intent | None,
    account: PayflowAccountModel,
    conversation: Conversation,
    made: list[str],
) -> dict[str, Any]:
    client = conversation.client
    both = outcome.ai_intent and outcome.agent_intent
    problems = [problem for failed in (draft.failed_checks or []) for problem in failed["problems"]] if draft else []
    return {
        "reply_id": outcome.id,
        "sent_at": aware(message.at),
        "client_code": client.code if client else None,
        "client_name": client.name if client else None,
        "conversation": conversation.code,
        "agent": message.agent_name,
        "customer_email": mask((answered.new_text or answered.text) if answered else None, account),
        "ai_intent": outcome.ai_intent,
        "ai_confidence": intent.confidence if intent is not None and intent.status == "done" else None,
        "agent_intent": outcome.agent_intent,
        "intent_agreed": outcome.ai_intent == outcome.agent_intent if both else None,
        "label": outcome.label,
        "ai_draft": reference(draft) if draft else None,  # the one the reply started from
        "ai_drafts_for_email": ", ".join(made) or None,
        "draft_source": draft.source if draft else None,
        "regenerated": draft.regenerated_from_id is not None if draft else None,
        "failed_checks": " | ".join(problems) or None,
        "ai_draft_text": draft.ai_body if draft else None,  # as the AI wrote it: {{variables}}, no name
        "sent_text": mask(message.text, account),
        "send_status": message.send_status,
        "model": draft.model if draft else None,
        "prompt_version": draft.prompt_version if draft else None,
        "use": USE,
    }


def _by_id(db: Session, model, ids: list[int | None]) -> dict[int, Any]:
    wanted = {i for i in ids if i is not None}
    return {row.id: row for row in db.query(model).filter(model.id.in_(wanted))} if wanted else {}


def _pct(part: int, whole: int) -> float | None:
    return round(part * 100 / whole, 1) if whole else None
