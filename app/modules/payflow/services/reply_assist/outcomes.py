"""How each agent reply was written, kept for evaluating the AI later (PAYFLOW-286, FR-08) - no AI.

With the reply the agent may send the AI draft it started from (`ai_draft_id`) and what the customer's email is
about (`intent`, the AI's suggestion confirmed or corrected). The reply is labelled by comparing the text sent with
the draft, spacing aside - no similarity score:

- "Accepted without changes": the AI draft's text, as it was;
- "Modified": an AI draft, changed;
- "Manual": no AI draft.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session

from app.infrastructure.database.models import (
    PayflowConversationMessageModel,
    PayflowConversationModel,
    PayflowReplyAiDraftModel,
    PayflowReplyIntentModel,
    PayflowReplyOutcomeModel,
    UserModel,
)
from app.modules.payflow.services.reply_assist.context import latest_customer_message
from app.modules.payflow.services.reply_assist.intents import DONE, INTENTS

ACCEPTED, MODIFIED, MANUAL = "Accepted without changes", "Modified", "Manual"


def check_choices(
    db: Session,
    conversation: PayflowConversationModel,
    ai_draft_id: int | None,
    intent: str | None = None,
    *,
    may_correct: bool = True,
) -> list[dict[str, Any]]:
    """Errors, in the shape of the reply checks (compose.validate_reply), for an AI draft of another
    conversation, an intent that is not one of the list, and one other than the AI's without `may_correct`
    (the correct_customer_intent permission)."""
    errors = []
    if ai_draft_id is not None and _ai_draft(db, conversation, ai_draft_id) is None:
        errors.append({"field": "ai_draft_id", "code": "ai_draft_not_found",
                       "message": "The AI draft was not found in this conversation."})  # fmt: skip
    if intent is not None and intent not in INTENTS:
        errors.append({"field": "intent", "code": "unknown_intent",
                       "message": "Choose what the customer's email is about from the list."})  # fmt: skip
    elif intent is not None and not may_correct and intent != _suggested_intent(db, conversation):
        errors.append({"field": "intent", "code": "intent_not_allowed",
                       "message": "You may confirm what the AI read the email as, not change it."})  # fmt: skip
    return errors


def label_for(ai_draft: PayflowReplyAiDraftModel | None, body: str) -> str:
    if ai_draft is None:
        return MANUAL
    return ACCEPTED if _normal(body) == _normal(ai_draft.body) else MODIFIED


def record_outcome(
    db: Session,
    conversation: PayflowConversationModel,
    message: PayflowConversationMessageModel,
    user: UserModel,
    *,
    body: str,
    ai_draft_id: int | None,
    intent: str | None,
) -> PayflowReplyOutcomeModel:
    """Saved with the agent's reply (checked first with check_choices). `body`: the text the agent wrote,
    without the payment link line. Does not commit."""
    ai_draft = _ai_draft(db, conversation, ai_draft_id) if ai_draft_id is not None else None
    answered = latest_customer_message(db, conversation.id)
    row = PayflowReplyOutcomeModel(
        conversation_id=conversation.id,
        message_id=message.id,
        answered_message_id=answered.id if answered is not None else None,
        client_id=conversation.client_id,
        account_id=conversation.account_id,
        user_id=user.id,
        ai_draft_id=ai_draft.id if ai_draft is not None else None,
        label=label_for(ai_draft, body),
        ai_intent=_suggested_intent(db, conversation),
        agent_intent=intent,
    )
    db.add(row)
    db.flush()
    return row


def _suggested_intent(db: Session, conversation: PayflowConversationModel) -> str | None:
    """What the AI read the latest customer email as (None: not read, or the AI could not be asked)."""
    answered = latest_customer_message(db, conversation.id)
    suggested = (
        db.query(PayflowReplyIntentModel).filter_by(message_id=answered.id, status=DONE).first()
        if answered is not None
        else None
    )
    return suggested.intent if suggested is not None else None


def _ai_draft(
    db: Session, conversation: PayflowConversationModel, ai_draft_id: int
) -> PayflowReplyAiDraftModel | None:
    row = db.get(PayflowReplyAiDraftModel, ai_draft_id)
    return row if row is not None and row.conversation_id == conversation.id else None


def _normal(text: str | None) -> str:
    return " ".join((text or "").split())
