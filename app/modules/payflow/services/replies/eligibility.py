"""May we email this customer an answer?

Legal restrictions and the customer's own choice count. Outreach limits of the client
(weekly limit, stop after payment, resolved case, preferred hours, a workflow hold) do not:
the customer wrote first and is waiting.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy.orm import Session

from app.infrastructure.database.models import PayflowAccountModel, PayflowClientModel


@dataclass
class ReplyEligibility:
    ok: bool
    reason: str | None = None
    next_at: datetime | None = None
    temporary: bool = False  # it may be sent later


def check_reply_eligibility(
    db: Session,
    account: PayflowAccountModel,
    *,
    message_text: str | None,
    respect_client_hours: bool = False,
    record: bool = False,
) -> ReplyEligibility:
    """``record``: note the compliance outcome, for a message that is really being sent."""
    from app.modules.payflow.services.communication_service import _evaluate_send_window
    from app.modules.payflow.services.compliance.evaluation_service import (
        ComplianceEvaluationService,
    )

    client = db.get(PayflowClientModel, account.client_id)
    if client is not None and client.channel_email is False:
        return ReplyEligibility(False, "Email is turned off for this Client.")
    if account.email_consent is False:
        return ReplyEligibility(
            False,
            "This customer has opted out of email. "
            "Mandatory compliance restrictions cannot be overridden.",
        )
    if account.provincial_hold:
        return ReplyEligibility(False, "This account is on provincial hold.")
    verdict = ComplianceEvaluationService(db).evaluate_account(
        account,
        channel="Email",
        message_text=message_text,
        record=record,
        actor_name="PayFlow customer replies",
    )
    if verdict.decision != "ALLOW":
        reason = verdict.explanation or "A compliance rule does not allow this message."
        if verdict.decision == "REVIEW_REQUIRED":
            reason = f"A compliance review is required first. {reason}"
        return ReplyEligibility(
            False, reason, verdict.next_permitted_at, verdict.next_permitted_at is not None
        )
    if respect_client_hours:
        window = _evaluate_send_window(client)
        if not window["ok"]:
            return ReplyEligibility(
                False, window["restriction_reason"], window.get("next_eligible_at"), True
            )
    return ReplyEligibility(True)
