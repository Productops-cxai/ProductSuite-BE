"""May we email this customer an answer?

Legal restrictions and the customer's own choice count. Outreach limits of the client
(weekly limit, stop after payment, resolved case, preferred hours, a workflow hold) do not:
the customer wrote first and is waiting.

A compliance *limit* (hours, days, holidays, number of contacts) does not refuse an agent's
answer: a reviewer decides. Strict rules (cease communication, a lawyer, consent) still do.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from sqlalchemy.orm import Session

from app.infrastructure.database.models import (
    PayflowAccountModel,
    PayflowClientModel,
    PayflowComplianceRuleModel,
)

# Conditions about when and how often. Breaking one of these can be approved by a person.
_LIMITS = {
    "Outside Permitted Hours", "Restricted Date", "Outside Customer Preference",
    "Contact Attempts", "Days Since Last Contact", "Days Since Conversation", "Days Since Notice",
}  # fmt: skip
_LIMIT_CODES = {"FREQUENCY_LIMIT", "MINIMUM_INTERVAL"}
# Nobody can approve an answer to these, whatever the rule's own action is.
_STRICT_FLAGS = {
    "Do Not Contact", "Cease Communication", "Legal Representation", "Bankruptcy", "Deceased",
}  # fmt: skip
_STRICT = _STRICT_FLAGS | {"Consent", "Opt-Out"}


@dataclass
class ReplyEligibility:
    ok: bool
    reason: str | None = None
    next_at: datetime | None = None
    temporary: bool = False  # it may be sent later
    needs_review: bool = False  # an agent's answer may go out once a reviewer approves it
    violations: list[dict[str, Any]] = field(default_factory=list)  # {code, name, reason}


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
            False,
            reason,
            verdict.next_permitted_at,
            verdict.next_permitted_at is not None,
            needs_review=_can_be_approved(db, account, verdict.matches),
            violations=[
                {"code": m["rule_code"], "name": m["name"], "reason": m["explanation"]}
                for m in verdict.matches
            ],
        )
    if respect_client_hours:
        window = _evaluate_send_window(client)
        if not window["ok"]:
            return ReplyEligibility(
                False, window["restriction_reason"], window.get("next_eligible_at"), True
            )
    return ReplyEligibility(True)


def _can_be_approved(
    db: Session, account: PayflowAccountModel, matches: list[dict[str, Any]]
) -> bool:
    """Only when every broken rule is a limit, or itself asks for a person's approval."""
    from app.modules.payflow.services.compliance.engine import REVIEW_ACTIONS

    ids = [m["rule_id"] for m in matches if m["rule_id"] is not None]
    Rule = PayflowComplianceRuleModel
    fields = {
        rule_id: {c.get("field") for c in conditions or [] if isinstance(c, dict)}
        for rule_id, conditions in db.query(Rule.id, Rule.conditions).filter(Rule.id.in_(ids))
    }
    flags = (account.compliance_profile or {}).get("flags") or {}
    for match in matches:
        if match["rule_id"] is None:
            # Location or time zone unknown: the other rules were not looked at.
            if any(flags.get(name) for name in _STRICT_FLAGS):
                return False
            continue
        about = fields.get(match["rule_id"], set())
        if about & _STRICT or match["reason_code"] == "CONSENT_EXPIRED":
            return False
        if not (
            match["action"] in REVIEW_ACTIONS
            or about & _LIMITS
            or match["reason_code"] in _LIMIT_CODES
        ):
            return False
    return bool(matches)
