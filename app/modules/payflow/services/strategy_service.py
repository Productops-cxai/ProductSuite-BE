from __future__ import annotations

import copy
import re
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import func
from sqlalchemy.orm import Session, joinedload

from app.core.exceptions import ForbiddenError, NotFoundError, ValidationAppError
from app.infrastructure.database.models import (
    PayflowClientModel,
    PayflowPortfolioModel,
    PayflowStrategyModel,
    PayflowStrategyVersionModel,
    UserModel,
)
from app.modules.payflow.services.access_context_service import AccessContextService
from app.shared.deletion import record_deletion, snapshot_model
from app.shared.enums import (
    PayflowStrategyOrigin,
    PayflowStrategySource,
    PayflowStrategyStatus,
)


def read_strategy_versions(db: Session, strategy: PayflowStrategyModel) -> list[dict[str, Any]]:
    """Newest-first history for callers outside PayflowStrategyService (learning, suggest)."""
    return PayflowStrategyService(db)._list_versions(strategy)

STRATEGY_STEP_KINDS = [
    "Trigger",
    "Communication",
    "Wait",
    "Condition",
    "Payment Action",
    "Case Action",
    "Human Review",
    "AI Reassessment",
    "Outcome",
]

# Fixed channels for manual steps. AI contact steps leave channel unset (worker picks).
# Keep the string in sync with workflow_suggestion.config.CONTACT_CHANNEL (cannot import —
# config.py imports this module).
CONTACT_CHANNEL = "Email + SMS"
# Adaptive B3: Communication steps that hold approved follow-up copy (not on the flowchart).
FOLLOW_UP_FOR_VALUES = frozenset(
    {
        "email_not_opened",
        "opened_not_clicked",
        "clicked_not_paid",
        "payment_failed",  # the customer's payment did not go through: a "try again" message (AI team)
        "payment_partial",
        "no_activity",
        "plan_setup_not_finished",  # began setting up a payment plan, did not finish (AI team)
    }
)
# config.follow_up_level: 1 = the first-time text, 2 = the repeat text (the same situation again), ...
MAX_FOLLOW_UP_LEVEL = 9
CHANNELS = ["Email", "SMS"]
MESSAGE_PURPOSES = [
    "Payment Reminder",
    "Firm Reminder",
    "Payment Link",
    "Promise-to-Pay Reminder",
    "Payment Plan Reminder",
    "Contact Details Update Request",
]
REFERENCE_EVENTS = [
    "Case Received",
    "Due Date",
    "Previous Action",
    "Previous Email",
    "Previous SMS",
    "Payment Link Sent",
    "Promise-to-Pay Date",
    "Broken Promise-to-Pay",
    "Last Customer Response",
]
TIME_UNITS = ["Hours", "Days", "Weeks"]
TIME_DIRECTIONS = ["After", "Before"]
CONDITION_ATTRIBUTES = [
    "Payment Status",
    "Email Delivery",
    "SMS Delivery",
    "Email Address",
    "Mobile Number",
    "Payment Link",
    "Promise-to-Pay",
    "Customer Response",
    "Outstanding Balance",
]
CONDITION_OPERATORS = ["Equals", "Not Equals", "Greater Than", "Less Than"]
CONDITION_VALUES: dict[str, list[str]] = {
    "Payment Status": ["Unpaid", "Paid In Full", "Partial Payment", "Payment Plan Active"],
    "Email Delivery": ["Delivered", "Failed", "Bounced"],
    "SMS Delivery": ["Delivered", "Failed"],
    "Email Address": ["Valid", "Invalid", "Missing"],
    "Mobile Number": ["Valid", "Invalid", "Missing"],
    "Payment Link": ["Clicked", "Not Clicked"],
    "Promise-to-Pay": ["Created", "Kept", "Broken", "None"],
    "Customer Response": ["Received", "None", "Dispute Raised"],
    "Outstanding Balance": ["1,000", "5,000", "10,000"],
}
CASE_ACTIONS = [
    "Move Case To Escalated Treatment",
    "Hold Automated Contact",
    "Request Contact Details Update",
    "Close Case",
]
PAYMENT_ACTIONS = [
    "Send Secure Payment Link",
    "Offer Payment Plan",
    "Record Promise To Pay",
]
OUTCOMES = [
    "Paid In Full",
    "Payment Plan Active",
    "Promise To Pay Recorded",
    "No Contactable Channel",
    "Case Closed",
]
AGE_BANDS = ["All ages", "18 – 24", "25 – 34", "35 – 49", "50 – 64", "65 and over"]
POSTAL_REGIONS = [
    "All regions",
    "Ontario (M, L, K, N, P)",
    "Quebec (H, J, G)",
    "British Columbia (V)",
    "Alberta (T)",
    "Atlantic (A, B, C, E)",
    "Prairies (R, S)",
]
BALANCE_BANDS = [
    "All balances",
    "Under $500",
    "$500 – $1,500",
    "$1,500 – $5,000",
    "$5,000 and over",
]
DELINQUENCY_BANDS = [
    "All stages",
    "1 – 29 days past due",
    "30 – 59 days past due",
    "60 – 89 days past due",
    "90+ days past due",
]
LANGUAGE_PREFERENCES = ["All languages", "English", "French", "English + French"]
TENURE_BANDS = [
    "All customers",
    "New customer (under 6 months)",
    "Established (6 – 24 months)",
    "Long-standing (2 years+)",
]
EXCLUDED_TARGETING = ["Ethnicity", "Religion", "Gender", "Health status", "Marital status"]

MESSAGE_TEMPLATES = [
    {
        "id": "em-reminder",
        "name": "Email — Friendly Payment Reminder",
        "channel": "Email",
        "purpose": "Payment Reminder",
        "subject": "A friendly reminder about your balance",
        "body": (
            "Hi {{first_name}},\n\nOur records show an outstanding balance of "
            "{{outstanding_balance}} on account {{account_reference}}. You can settle it "
            "securely online at any time.\n\n{{payment_link}}\n\nIf you have already paid, "
            "please ignore this message.\n\n{{brand_name}}"
        ),
    },
    {
        "id": "em-firm",
        "name": "Email — Firm Reminder",
        "channel": "Email",
        "purpose": "Firm Reminder",
        "subject": "Action required on account {{account_reference}}",
        "body": (
            "Hi {{first_name}},\n\nYour balance of {{outstanding_balance}} remains unpaid. "
            "Please arrange payment or set up a payment plan using the secure link below.\n\n"
            "{{payment_link}}\n\nIf you need support with affordability, reply to this email "
            "and we will help.\n\n{{brand_name}}"
        ),
    },
    {
        "id": "sms-firm",
        "name": "SMS — Firm Reminder",
        "channel": "SMS",
        "purpose": "Firm Reminder",
        "body": (
            "{{brand_name}}: {{outstanding_balance}} on {{account_reference}} is still unpaid. "
            "Pay or set up a plan now: {{payment_link}}. Reply STOP to opt out."
        ),
    },
    {
        "id": "em-plan",
        "name": "Email — Payment Plan Option",
        "channel": "Email",
        "purpose": "Payment Plan Reminder",
        "subject": "Spread your balance over time",
        "body": (
            "Hi {{first_name}},\n\nYou can pay {{outstanding_balance}} in daily, weekly or "
            "monthly instalments that suit you.\n\nSet up your plan: {{payment_link}}\n\n"
            "{{brand_name}}"
        ),
    },
    {
        "id": "em-link",
        "name": "Email — Secure Payment Link",
        "channel": "Email",
        "purpose": "Payment Link",
        "subject": "Your secure payment link",
        "body": (
            "Hi {{first_name}},\n\nHere is your secure link to settle {{outstanding_balance}}:\n\n"
            "{{payment_link}}\n\nThe link is unique to account {{account_reference}}.\n\n"
            "{{brand_name}}"
        ),
    },
    {
        "id": "sms-link",
        "name": "SMS — Payment Link",
        "channel": "SMS",
        "purpose": "Payment Link",
        "body": (
            "{{brand_name}}: balance {{outstanding_balance}} on {{account_reference}}. "
            "Pay securely: {{payment_link}}. Reply STOP to opt out."
        ),
    },
    {
        "id": "sms-reminder",
        "name": "SMS — Payment Reminder",
        "channel": "SMS",
        "purpose": "Payment Reminder",
        "body": (
            "{{brand_name}}: a reminder that {{outstanding_balance}} is outstanding. "
            "Pay or set up a plan: {{payment_link}}. Reply STOP to opt out."
        ),
    },
    {
        "id": "em-promise",
        "name": "Email — Promise-to-Pay Reminder",
        "channel": "Email",
        "purpose": "Promise-to-Pay Reminder",
        "subject": "Reminder: your promised payment is due",
        "body": (
            "Hi {{first_name}},\n\nThis is a reminder that your promised payment of "
            "{{promise_amount}} for account {{account_reference}} is due on {{promise_date}}.\n\n"
            "Pay securely here: {{payment_link}}\n\n{{brand_name}}"
        ),
    },
    {
        "id": "sms-promise",
        "name": "SMS — Promise-to-Pay Reminder",
        "channel": "SMS",
        "purpose": "Promise-to-Pay Reminder",
        "body": (
            "{{brand_name}}: your promised payment of {{promise_amount}} is due {{promise_date}}. "
            "Pay now: {{payment_link}}. Reply STOP to opt out."
        ),
    },
    {
        "id": "sms-plan",
        "name": "SMS — Payment Plan Option",
        "channel": "SMS",
        "purpose": "Payment Plan Reminder",
        "body": (
            "{{brand_name}}: you can spread {{outstanding_balance}} into instalments. "
            "Choose a plan: {{payment_link}}. Reply STOP to opt out."
        ),
    },
    {
        "id": "sms-contact",
        "name": "SMS — Contact Details Update",
        "channel": "SMS",
        "purpose": "Contact Details Update Request",
        "body": (
            "{{brand_name}}: we could not reach you by email regarding {{account_reference}}. "
            "Update your details: {{payment_link}}. Reply STOP to opt out."
        ),
    },
    {
        "id": "em-contact",
        "name": "Email — Contact Details Update",
        "channel": "Email",
        "purpose": "Contact Details Update Request",
        "subject": "Please confirm your contact details",
        "body": (
            "Hi {{first_name}},\n\nWe were unable to reach you about account "
            "{{account_reference}}. Please confirm your email and mobile number so we can "
            "keep you updated.\n\n{{payment_link}}\n\n{{brand_name}}"
        ),
    },
]

AWAITING_STATUSES = {
    PayflowStrategyStatus.AI_PROPOSED.value,
    PayflowStrategyStatus.UNDER_REVIEW.value,
}


def _slugify(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (name or "").lower()).strip("-")
    return slug or "strategy"


def _stamp() -> str:
    return datetime.now(timezone.utc).strftime("%d %b %Y")


def _stamp_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _cfg(step: dict[str, Any]) -> dict[str, Any]:
    cfg = step.get("config")
    return dict(cfg) if isinstance(cfg, dict) else {}


def follow_up_for(step: dict[str, Any] | None) -> str | None:
    """Situation label on an adaptive follow-up Communication step, else None."""
    if not isinstance(step, dict):
        return None
    raw = str(_cfg(step).get("follow_up_for") or "").strip()
    return raw if raw in FOLLOW_UP_FOR_VALUES else None


def is_follow_up_step(step: dict[str, Any] | None) -> bool:
    return follow_up_for(step) is not None


def follow_up_level(step: dict[str, Any] | None) -> int:
    """Which text of its situation a follow-up step is: 1 the first time (also when not set), 2 the repeat, ..."""
    try:
        return max(1, int(_cfg(step or {}).get("follow_up_level") or 1))
    except (TypeError, ValueError):
        return 1


def _timing_label(step: dict[str, Any]) -> str | None:
    if step.get("timing"):
        return str(step["timing"])
    cfg = _cfg(step)
    reference = cfg.get("reference_event") or step.get("reference_event")
    if not reference:
        return None
    amount = cfg.get("amount", step.get("amount"))
    unit = cfg.get("unit") or step.get("unit") or "Days"
    direction = cfg.get("direction") or step.get("direction") or "After"
    try:
        amount_num = float(amount) if amount is not None else 0.0
    except (TypeError, ValueError):
        amount_num = 0.0
    if amount_num == 0:
        return f"Immediately when {str(reference).lower()} occurs"
    unit_label = unit
    if amount_num == 1 and isinstance(unit, str) and unit.endswith("s"):
        unit_label = unit[:-1]
    # Explicit event-based timing (never "Day 3")
    return f"{int(amount_num) if amount_num == int(amount_num) else amount_num} {unit_label} {direction} {reference}"


def _follow_up_level_value(raw: Any, title: str) -> int:
    if raw in (None, ""):
        return 1
    try:
        level = int(str(raw).strip())  # "2.5" and True are refused, not rounded
    except ValueError:
        level = 0
    if not 1 <= level <= MAX_FOLLOW_UP_LEVEL:
        raise ValidationAppError(
            f"Step '{title}' follow_up_level must be a whole number from 1 to {MAX_FOLLOW_UP_LEVEL}"
        )
    return level


def _normalize_step(raw: dict[str, Any], *, default_origin: str | None = None) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValidationAppError("Each workflow step must be an object")
    kind = (raw.get("kind") or "").strip()
    if kind not in STRATEGY_STEP_KINDS:
        raise ValidationAppError(f"Unsupported step kind: {kind or '(empty)'}")
    title = (raw.get("title") or "").strip() or kind
    step_id = (raw.get("id") or "").strip() or None
    cfg = _cfg(raw)
    # Lift legacy flat fields into config
    for key in (
        "channel",
        "purpose",
        "reference_event",
        "amount",
        "unit",
        "direction",
        "attribute",
        "operator",
        "value",
        "action",
        "outcome",
        "note",
        "review_reason",
        "template_id",
        "subject",
        "body",
        "sms_body",
        "tone",
    ):
        if key in raw and raw[key] is not None and key not in cfg:
            cfg[key] = raw[key]
    # Accept camelCase from Lovable-shaped clients
    aliases = {
        "referenceEvent": "reference_event",
        "templateId": "template_id",
        "smsBody": "sms_body",
        "reviewReason": "review_reason",
    }
    for camel, snake in aliases.items():
        if camel in raw and raw[camel] is not None and snake not in cfg:
            cfg[snake] = raw[camel]
        if isinstance(raw.get("config"), dict) and camel in raw["config"] and snake not in cfg:
            cfg[snake] = raw["config"][camel]

    amount = cfg.get("amount")
    unit = cfg.get("unit")
    if amount not in (None, "", 0, 0.0) or unit:
        if not cfg.get("reference_event"):
            raise ValidationAppError(
                f"Step '{title}' timing must use an explicit reference event "
                "(e.g. 3 Days After Due Date), not Day N wording"
            )

    # Contact-step contract: "Email + SMS" (or empty) means no fixed channel / template.
    # Prefer explicit config.channel (including null) over a stale top-level channel.
    if kind == "Communication":
        if "channel" in cfg:
            channel_val = cfg.get("channel")
        else:
            channel_val = raw.get("channel")
        channel_norm = str(channel_val or "").strip()
        if (not channel_norm) or channel_norm == CONTACT_CHANNEL:
            cfg.pop("channel", None)
            cfg.pop("template_id", None)
            channel_val = None
        else:
            cfg["channel"] = channel_norm
            channel_val = channel_norm
    else:
        channel_val = cfg.get("channel") or raw.get("channel")

    # Other-language versions of a message step's text (see _clean_translations).
    raw_translations = cfg.pop("translations", None)
    translations = _clean_translations(raw_translations) if kind == "Communication" else {}
    if translations:
        cfg["translations"] = translations
    # The AI's plan for the text, and the same message written for each audience (see _clean_versions).
    raw_brief, raw_versions = cfg.pop("brief", None), cfg.pop("versions", None)
    raw_review_status = cfg.pop("review_status", None)
    raw_follow_up_for = cfg.pop("follow_up_for", None)
    raw_follow_up_level = cfg.pop("follow_up_level", None)
    if kind == "Communication":
        brief = _clean_brief(raw_brief)
        if brief:
            cfg["brief"] = brief
        if isinstance(raw_versions, dict):
            # Sent: these are the step's versions ({} = every version removed on purpose) - see _carry_versions.
            cfg["versions"] = _clean_versions(raw_versions)
        from app.modules.payflow.services.message_variant_review import normalize_review_status

        status = normalize_review_status(raw_review_status)
        if status:
            cfg["review_status"] = status
        follow_for = str(raw_follow_up_for or "").strip()
        if follow_for:
            if follow_for not in FOLLOW_UP_FOR_VALUES:
                raise ValidationAppError(
                    f"Step '{title}' follow_up_for must be one of: "
                    f"{', '.join(sorted(FOLLOW_UP_FOR_VALUES))}"
                )
            cfg["follow_up_for"] = follow_for
            level = _follow_up_level_value(raw_follow_up_level, title)
            if level > 1:  # the first-time text keeps no level, as before
                cfg["follow_up_level"] = level

    if kind == "Human Review" and not (cfg.get("review_reason") or "").strip():
        note = (cfg.get("note") or raw.get("detail") or "").strip()
        if note:
            from app.modules.payflow.services.review_service import normalize_review_reason

            cfg["review_reason"] = normalize_review_reason(note)

    origin = (raw.get("origin") or default_origin or PayflowStrategyOrigin.HUMAN_CREATED.value).strip()
    # Follow-up steps sit off the flowchart: no next/yes/no (adaptive swap only).
    is_follow_up = bool(cfg.get("follow_up_for"))
    step: dict[str, Any] = {
        "id": step_id,
        "kind": kind,
        "title": title,
        "origin": origin,
        "disabled": bool(raw.get("disabled") or False),
        "config": cfg,
        "next": None if is_follow_up else raw.get("next"),
        "yes": None if is_follow_up else raw.get("yes"),
        "no": None if is_follow_up else raw.get("no"),
        "channel": channel_val,
        "purpose": cfg.get("purpose") or raw.get("purpose"),
        "detail": raw.get("detail"),
    }
    step["timing"] = _timing_label(step)
    if kind == "Condition" and not (step.get("yes") or step.get("no")):
        # Conditions should branch; allow incomplete drafts but prefer yes/no when provided
        pass
    return step


MESSAGE_TEXT_KEYS = ("subject", "body", "sms_body")


def _clean_translations(raw: Any) -> dict[str, dict[str, str]]:
    """{"FR": {"subject", "body", "sms_body"}, ...}: the step's text in other languages, keyed by the
    account language code (PayflowAccountModel.language). The worker sends the version matching the
    customer's language, else the step's main text. Entries without any text are dropped."""
    if not isinstance(raw, dict):
        return {}
    cleaned: dict[str, dict[str, str]] = {}
    for code, text in raw.items():
        if not isinstance(text, dict) or not str(code or "").strip():
            continue
        version = {key: str(text[key]).strip() for key in MESSAGE_TEXT_KEYS if str(text.get(key) or "").strip()}
        if version.get("body") or version.get("sms_body"):
            cleaned[str(code).strip().upper()] = version
    return cleaned


BRIEF_KEYS = ("approach", "tone", "length", "subject_style", "lead_option", "call_to_action", "why")


def _clean_brief(raw: Any) -> dict[str, str]:
    """How the AI planned a message (message_brief.py): text fields only, empty ones dropped."""
    if not isinstance(raw, dict):
        return {}
    return {key: str(raw[key]).strip() for key in BRIEF_KEYS if str(raw.get(key) or "").strip()}


def _clean_versions(raw: Any) -> dict[str, dict[str, Any]]:
    """{"age_65_plus": {"label", "subject", "body", "sms_body", "tone", "brief", "translations",
    "review_status", "segment"}, ...}: the step's message written for each audience
    (workflow_suggestion/audiences.py). Versions without text are dropped."""
    if not isinstance(raw, dict):
        return {}
    from app.modules.payflow.services.message_variant_review import normalize_review_status

    cleaned: dict[str, dict[str, Any]] = {}
    for key, version in raw.items():
        if not isinstance(version, dict) or not str(key or "").strip():
            continue
        text = {name: str(version[name]).strip() for name in (*MESSAGE_TEXT_KEYS, "tone", "label")
                if str(version.get(name) or "").strip()}
        if not (text.get("body") or text.get("sms_body")):
            continue
        brief, translations = _clean_brief(version.get("brief")), _clean_translations(version.get("translations"))
        entry = {**text, **({"brief": brief} if brief else {}),
                 **({"translations": translations} if translations else {})}
        status = normalize_review_status(version.get("review_status"))
        if status:
            entry["review_status"] = status
        segment = version.get("segment")
        if isinstance(segment, dict) and segment:
            entry["segment"] = {
                k: v for k, v in segment.items() if v is not None and v != ""
            }
        content_origin = str(version.get("content_origin") or "").strip()
        if content_origin:
            entry["content_origin"] = content_origin
        cleaned[str(key).strip()] = entry
    return cleaned


def _sends_as(step: dict) -> tuple[str, str]:
    """(channel, purpose) a message step is sent with - channel "" when the worker picks it ("Email + SMS").
    The channel is read the way the worker reads it (workflow_contact_runtime.is_contact_step)."""
    cfg = _cfg(step)
    raw = cfg.get("channel") if cfg.get("channel") is not None else step.get("channel")
    channel = str(raw or "").strip()
    purpose = str(cfg.get("purpose") or step.get("purpose") or "").strip()
    return ("" if channel == CONTACT_CHANNEL else channel), purpose


def _carry_versions(before: list[dict], after: list[dict]) -> list[dict]:
    """A step's audience versions and the AI's plan (brief) when a person saves the steps. Every text - the main
    one and each version - is edited on its own; nothing is removed automatically.

    - `versions` not sent (a client that does not know about them) → the stored ones stay.
    - `versions` sent → they are the step's versions: a version left out was removed on purpose ({} = all of them).
      A version whose own text was edited loses its outdated other-language versions (the update route writes them
      again); an unchanged one keeps its stored ones - and its label and brief - when they were not sent back.
    - Editing a reviewed text resets its review_status to Modified (FR-05 / FR-06).
    - The main text's brief stays unless a new one is sent.
    - The step's channel or purpose changed → its texts were written for the old one (an SMS-only step would send
      a version's email body): every version not sent with new text is removed, and so is the main text's brief.
    """
    from app.modules.payflow.services.message_variant_review import (
        REVIEW_MODIFIED,
        normalize_review_status,
    )

    stored = {step.get("id"): step for step in before}
    result = []
    for step in after:
        if step.get("kind") != "Communication":
            result.append(step)
            continue
        cfg, old = _cfg(step), stored.get(step.get("id"))
        if old is not None:
            old_cfg = _cfg(old)
            old_versions = old_cfg.get("versions") or {}
            outdated = _sends_as(step) != _sends_as(old)
            main_edited = _message_text(old) != _message_text(step)
            if main_edited and (
                normalize_review_status(old_cfg.get("review_status"))
                or normalize_review_status(cfg.get("review_status"))
            ):
                cfg["review_status"] = REVIEW_MODIFIED
            elif old_cfg.get("review_status") and not cfg.get("review_status"):
                cfg["review_status"] = old_cfg["review_status"]
            if "versions" not in cfg:
                if old_versions and not outdated:
                    cfg["versions"] = copy.deepcopy(old_versions)
            else:
                for key, version in list((cfg.get("versions") or {}).items()):
                    was = old_versions.get(key) or {}
                    edited = any((version.get(k) or "") != (was.get(k) or "") for k in MESSAGE_TEXT_KEYS)
                    if outdated and not edited:
                        cfg["versions"].pop(key)
                        continue
                    if edited and version.get("translations") == was.get("translations"):
                        version.pop("translations", None)
                    elif not edited and was.get("translations") and not version.get("translations"):
                        version["translations"] = copy.deepcopy(was["translations"])
                    for name in ("label", "brief", "segment", "content_origin"):
                        if was.get(name) and not version.get(name):
                            version[name] = copy.deepcopy(was[name])
                    if edited and (
                        normalize_review_status(was.get("review_status"))
                        or normalize_review_status(version.get("review_status"))
                    ):
                        version["review_status"] = REVIEW_MODIFIED
                    elif was.get("review_status") and not version.get("review_status"):
                        version["review_status"] = was["review_status"]
            if outdated:
                if cfg.get("brief") == old_cfg.get("brief"):
                    cfg.pop("brief", None)  # sent back as it was: the plan of the old message
            elif old_cfg.get("brief") and not cfg.get("brief"):
                cfg["brief"] = copy.deepcopy(old_cfg["brief"])
        if "versions" in cfg and not cfg["versions"]:
            cfg.pop("versions")  # sent empty: every version removed
        result.append({**step, "config": cfg})
    return result


def _carry_translations(before: list[dict], after: list[dict]) -> list[dict]:
    """A step's other-language versions follow its main text.

    - Main text edited or cleared, and the versions sent back as they were (or not sent) → they are
      outdated and dropped; the update route then asks the AI to write them again.
    - Main text edited together with new versions → the new versions are kept.
    - Main text unchanged and no versions sent (a client that does not know about them) → the stored
      versions stay.
    """
    stored = {step.get("id"): step for step in before}
    result = []
    for step in after:
        old = stored.get(step.get("id"))
        if old is not None:
            cfg = _cfg(step)
            old_versions = _cfg(old).get("translations") or {}
            new_versions = cfg.get("translations") or {}
            if _message_text(old) != _message_text(step):
                if not new_versions or new_versions == old_versions:
                    cfg.pop("translations", None)
            elif not new_versions and old_versions:
                cfg["translations"] = copy.deepcopy(old_versions)
            step = {**step, "config": cfg}
        result.append(step)
    return result


def _assert_entry_not_follow_up(steps: list[dict[str, Any]], entry_node_id: str | None) -> None:
    if not entry_node_id:
        return
    for step in steps:
        if step.get("id") == entry_node_id and is_follow_up_step(step):
            raise ValidationAppError(
                f"entry_node_id '{entry_node_id}' cannot be a follow-up step"
            )


def _normalize_steps(
    steps: list[Any], *, default_origin: str | None = None
) -> list[dict[str, Any]]:
    if not isinstance(steps, list) or not steps:
        raise ValidationAppError("At least one step is required")
    normalized: list[dict[str, Any]] = []
    seen: set[str] = set()
    for idx, raw in enumerate(steps):
        step = _normalize_step(raw if isinstance(raw, dict) else {}, default_origin=default_origin)
        if not step["id"]:
            step["id"] = f"s{idx + 1}"
        if step["id"] in seen:
            raise ValidationAppError(f"Duplicate step id: {step['id']}")
        seen.add(step["id"])
        normalized.append(step)
    ids = {s["id"] for s in normalized}
    follow_up_ids = {s["id"] for s in normalized if is_follow_up_step(s)}
    seen_follow_ups: dict[tuple[str, int], str] = {}
    for step in normalized:
        situation = follow_up_for(step)
        if situation:
            if step.get("kind") != "Communication":
                raise ValidationAppError(
                    f"Step '{step['id']}' follow_up_for is only allowed on Communication steps"
                )
            # One step per situation and level (the first-time text, the repeat, ...).
            level = follow_up_level(step)
            prior = seen_follow_ups.get((situation, level))
            if prior:
                text = f"'{situation}'" if level == 1 else f"'{situation}' level {level}"
                raise ValidationAppError(
                    f"Only one follow-up step is allowed for {text} (already set on '{prior}')"
                )
            seen_follow_ups[(situation, level)] = step["id"]
        for link in ("next", "yes", "no"):
            target = step.get(link)
            if not target:
                continue
            if target not in ids:
                raise ValidationAppError(
                    f"Step '{step['id']}' {link} points to unknown step '{target}'"
                )
            if target in follow_up_ids:
                raise ValidationAppError(
                    f"Step '{step['id']}' {link} cannot point to follow-up step '{target}' "
                    "(follow-ups are reached only via adaptive swap)"
                )
    return normalized


def _step_stats(steps: list[dict]) -> dict[str, int]:
    def _comm_channel(step: dict) -> str:
        return str(_cfg(step).get("channel") or step.get("channel") or "").strip()

    def _is_contact(step: dict) -> bool:
        ch = _comm_channel(step)
        return step.get("kind") == "Communication" and (not ch or ch == CONTACT_CHANNEL)

    def _planned_comm(step: dict) -> bool:
        return step.get("kind") == "Communication" and not is_follow_up_step(step)

    return {
        "steps": len(steps),
        "branches": sum(1 for s in steps if s.get("kind") == "Condition"),
        "emails": sum(
            1
            for s in steps
            if _planned_comm(s) and (_is_contact(s) or _comm_channel(s) == "Email")
        ),
        "sms": sum(
            1
            for s in steps
            if _planned_comm(s) and (_is_contact(s) or _comm_channel(s) == "SMS")
        ),
        "follow_ups": sum(1 for s in steps if is_follow_up_step(s)),
        "payment_actions": sum(1 for s in steps if s.get("kind") == "Payment Action"),
        "case_actions": sum(1 for s in steps if s.get("kind") == "Case Action"),
    }


def _cases_covered(coverage: str | None, cases_covered: int | None = None) -> int | None:
    if cases_covered is not None:
        return int(cases_covered)
    if coverage is None:
        return None
    text = str(coverage).strip().replace(",", "")
    if text.isdigit():
        return int(text)
    return None


def _coverage_value(payload: dict[str, Any], existing: str | None = None) -> str | None:
    if payload.get("cases_covered") is not None:
        return str(int(payload["cases_covered"]))
    if "coverage" in payload:
        cov = payload.get("coverage")
        return None if cov is None else str(cov)
    return existing


def _is_human_modified(row: PayflowStrategyModel, steps: list[dict]) -> bool:
    if row.origin == PayflowStrategyOrigin.HUMAN_MODIFIED.value:
        return True
    return any(s.get("origin") == PayflowStrategyOrigin.HUMAN_MODIFIED.value for s in steps)


def _step_content(step: dict[str, Any]) -> dict[str, Any]:
    """Everything a step holds except its origin marker (empty values ignored)."""
    content = {key: value for key, value in step.items() if key != "origin" and value is not None}
    content["config"] = {key: value for key, value in _cfg(step).items() if value is not None}
    content["disabled"] = bool(step.get("disabled"))
    return content


def _steps_changed(before: list[dict], after: list[dict]) -> bool:
    """True when the steps really differ — re-sending the same steps is not a change."""
    return [_step_content(s) for s in before] != [_step_content(s) for s in after]


def _row_source(row: PayflowStrategyModel) -> str:
    if row.source:
        return row.source
    if row.origin == PayflowStrategyOrigin.AI_PROPOSED.value:
        return PayflowStrategySource.AI_GENERATED.value
    return PayflowStrategySource.HUMAN_CREATED.value


def _awaiting_review(status: str) -> bool:
    return status in AWAITING_STATUSES


def _clean_note(note: str | None) -> str | None:
    """Optional reviewer note: trimmed, and blank means no note."""
    return (note or "").strip() or None


def _catalog() -> dict[str, Any]:
    return {
        "channels": [CONTACT_CHANNEL, *CHANNELS],
        "message_purposes": MESSAGE_PURPOSES,
        "reference_events": REFERENCE_EVENTS,
        "time_units": TIME_UNITS,
        "time_directions": TIME_DIRECTIONS,
        "condition_attributes": CONDITION_ATTRIBUTES,
        "condition_operators": CONDITION_OPERATORS,
        "condition_values": CONDITION_VALUES,
        "case_actions": CASE_ACTIONS,
        "payment_actions": PAYMENT_ACTIONS,
        "outcomes": OUTCOMES,
        "age_bands": AGE_BANDS,
        "postal_regions": POSTAL_REGIONS,
        "balance_bands": BALANCE_BANDS,
        "delinquency_bands": DELINQUENCY_BANDS,
        "language_preferences": LANGUAGE_PREFERENCES,
        "tenure_bands": TENURE_BANDS,
        "excluded_targeting_attributes": EXCLUDED_TARGETING,
        "message_templates": MESSAGE_TEMPLATES,
    }


def _step_fingerprint(step: dict[str, Any]) -> str:
    cfg = _cfg(step)
    parts = [
        step.get("kind"),
        step.get("title"),
        cfg.get("channel") or step.get("channel"),
        cfg.get("purpose") or step.get("purpose"),
        _timing_label(step),
        cfg.get("attribute"),
        cfg.get("operator"),
        cfg.get("value"),
        cfg.get("action"),
        cfg.get("outcome"),
        "disabled" if step.get("disabled") else "enabled",
        f"next={step.get('next')}",
        f"yes={step.get('yes')}",
        f"no={step.get('no')}",
    ]
    return "|".join("" if p is None else str(p) for p in parts)


def _message_text(step: dict[str, Any]) -> tuple[str, str, str]:
    """A Communication step's own subject + body + SMS version ("" when it uses its template)."""
    cfg = _cfg(step)
    return cfg.get("subject") or "", cfg.get("body") or "", cfg.get("sms_body") or ""


def _diff_versions(old: dict[str, Any], new: dict[str, Any]) -> list[str]:
    """Audit lines for audience-variant add / edit / remove on one Communication step."""
    if old.get("kind") != "Communication" and new.get("kind") != "Communication":
        return []
    title = new.get("title") or old.get("title") or new.get("id") or old.get("id") or "message"
    before = (_cfg(old).get("versions") or {}) if isinstance(_cfg(old).get("versions"), dict) else {}
    after = (_cfg(new).get("versions") or {}) if isinstance(_cfg(new).get("versions"), dict) else {}
    lines: list[str] = []
    for key in sorted(set(before) | set(after)):
        was, now = before.get(key), after.get(key)
        label = (
            (now or was or {}).get("label")
            or key
        )
        if was and not now:
            lines.append(f"{title}: removed variant '{label}' ({key})")
        elif now and not was:
            lines.append(f"{title}: added variant '{label}' ({key})")
        elif was and now:
            edited = any((now.get(k) or "") != (was.get(k) or "") for k in MESSAGE_TEXT_KEYS)
            if edited:
                lines.append(f"{title}: edited variant '{label}' ({key})")
    return lines


def _diff_steps(before: list[dict], after: list[dict]) -> list[str]:
    before_by_id = {s.get("id"): s for s in before if s.get("id")}
    after_by_id = {s.get("id"): s for s in after if s.get("id")}
    changes: list[str] = []
    for sid, old in before_by_id.items():
        if sid not in after_by_id:
            changes.append(f"Removed step '{old.get('title') or sid}'")
            continue
        new = after_by_id[sid]
        old_timing = _timing_label(old)
        new_timing = _timing_label(new)
        if old_timing != new_timing and (old_timing or new_timing):
            changes.append(
                f"{new.get('title') or sid}: timing changed from "
                f"{old_timing or 'unset'} to {new_timing or 'unset'}"
            )
        old_ch = _cfg(old).get("channel") or old.get("channel")
        new_ch = _cfg(new).get("channel") or new.get("channel")
        if old_ch != new_ch and (old_ch or new_ch):
            changes.append(
                f"{new.get('title') or sid}: channel changed from {old_ch or 'unset'} to {new_ch or 'unset'}"
            )
        old_cond = (
            f"{_cfg(old).get('attribute')} {_cfg(old).get('operator')} {_cfg(old).get('value')}"
        )
        new_cond = (
            f"{_cfg(new).get('attribute')} {_cfg(new).get('operator')} {_cfg(new).get('value')}"
        )
        if old.get("kind") == "Condition" and old_cond != new_cond:
            changes.append(f"{new.get('title') or sid}: condition changed to {new_cond.strip()}")
        if _message_text(old) != _message_text(new):
            changes.append(f"{new.get('title') or sid}: message text edited")
        changes.extend(_diff_versions(old, new))
        if bool(old.get("disabled")) != bool(new.get("disabled")):
            changes.append(
                f"{new.get('title') or sid}: "
                f"{'disabled' if new.get('disabled') else 're-enabled'}"
            )
        if (
            old.get("next") != new.get("next")
            or old.get("yes") != new.get("yes")
            or old.get("no") != new.get("no")
        ):
            changes.append(f"{new.get('title') or sid}: branch/sequence connection updated")
        if _step_fingerprint(old) != _step_fingerprint(new) and not any(
            sid in c or (new.get("title") or "") in c for c in changes[-5:]
        ):
            changes.append(f"{new.get('title') or sid}: configuration updated")
    for sid, new in after_by_id.items():
        if sid not in before_by_id:
            changes.append(f"Added step '{new.get('title') or sid}' ({new.get('kind')})")
    # de-dupe while preserving order
    seen: set[str] = set()
    unique: list[str] = []
    for c in changes:
        if c not in seen:
            seen.add(c)
            unique.append(c)
    return unique


class PayflowStrategyService:
    def __init__(self, db: Session):
        self.db = db
        self.access = AccessContextService(db)

    def _visible_client_ids(self, user: UserModel) -> list[int] | None:
        if self.access.is_operations_admin(user):
            return None
        ctx = self.access.build_context(user)
        return list(ctx.get("client_ids") or [])

    def _assert_view(self, user: UserModel, client_id: int) -> None:
        if self.access.is_operations_admin(user):
            return
        if not self.access.can_see_client(user, client_id):
            raise ForbiddenError("Strategy access denied")
        if not self.access.can(user, "view_workflows", client_id):
            raise ForbiddenError("View Workflows permission required")

    def _assert_in_scope(self, user: UserModel, row: PayflowStrategyModel) -> None:
        """A workflow of another portfolio does not exist for this user; a client-wide one does."""
        if row.portfolio_id is not None and not self.access.portfolio_scope(user).allows(
            row.client_id, row.portfolio_id
        ):
            raise NotFoundError("Strategy not found")

    def _assert_portfolio(self, user: UserModel, client_id: int, portfolio_id: int | None) -> None:
        """``portfolio_id`` None is the whole client: not for a user limited to portfolios."""
        if portfolio_id is None:
            self.access.assert_client_wide(user, client_id)
        elif not self.access.portfolio_scope(user).allows(client_id, portfolio_id):
            raise NotFoundError("Portfolio not found")

    def _assert_manage(self, user: UserModel, client_id: int, portfolio_id: int | None) -> None:
        self._assert_view(user, client_id)
        if self.access.is_operations_admin(user):
            return
        if not self.access.can(user, "create_edit_workflows", client_id):
            raise ForbiddenError("Create / Edit Workflows permission required")
        self._assert_portfolio(user, client_id, portfolio_id)

    @staticmethod
    def _version_row_to_dict(ver: PayflowStrategyVersionModel) -> dict[str, Any]:
        return {
            "id": ver.id,
            "version": ver.version,
            "date": ver.event_date,
            "note": ver.note or "",
            "status": ver.status,
            "origin": ver.origin,
            "approved_by": ver.approved_by,
            "approval_date": ver.approval_date,
            "reviewer_note": ver.reviewer_note,
            "changes": list(ver.changes or []),
            "steps": copy.deepcopy(list(ver.steps or [])) if ver.steps is not None else None,
            "segment": copy.deepcopy(ver.segment) if ver.segment is not None else None,
        }

    def _version_entry(
        self,
        *,
        version: int,
        note: str,
        row: PayflowStrategyModel | None = None,
        steps: list[dict] | None = None,
        segment: dict | None = None,
        changes: list[str] | None = None,
        status: str | None = None,
        origin: str | None = None,
        reviewer_note: str | None = None,
    ) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "version": version,
            "date": _stamp(),
            "note": note,
            "changes": list(changes or []),
        }
        if reviewer_note:
            entry["reviewer_note"] = reviewer_note
        if row is not None:
            entry["status"] = status or row.status
            entry["origin"] = origin or row.origin
            entry["approved_by"] = row.approved_by
            entry["approval_date"] = row.approval_date
            entry["steps"] = copy.deepcopy(steps if steps is not None else list(row.steps or []))
            entry["segment"] = copy.deepcopy(
                segment if segment is not None else (row.segment or {})
            )
        elif steps is not None:
            entry["steps"] = copy.deepcopy(steps)
            entry["segment"] = copy.deepcopy(segment or {})
            if status:
                entry["status"] = status
            if origin:
                entry["origin"] = origin
        return entry

    def _migrate_legacy_versions(self, row: PayflowStrategyModel) -> None:
        """One-time copy of JSON ``versions`` into payflow_strategy_versions."""
        if not row.id:
            return
        existing = (
            self.db.query(PayflowStrategyVersionModel.id)
            .filter(PayflowStrategyVersionModel.strategy_id == row.id)
            .limit(1)
            .first()
        )
        if existing:
            return
        legacy = list(row.versions or [])
        if not legacy:
            return
        # Legacy list is newest-first; insert oldest-first so ids increase chronologically.
        for entry in reversed(legacy):
            if not isinstance(entry, dict):
                continue
            self.db.add(
                PayflowStrategyVersionModel(
                    strategy_id=row.id,
                    version=int(entry.get("version") or row.version or 1),
                    event_date=str(entry.get("date") or _stamp()),
                    note=str(entry.get("note") or ""),
                    status=entry.get("status"),
                    origin=entry.get("origin"),
                    approved_by=entry.get("approved_by"),
                    approval_date=entry.get("approval_date"),
                    reviewer_note=entry.get("reviewer_note"),
                    changes=list(entry.get("changes") or []),
                    steps=copy.deepcopy(entry.get("steps"))
                    if entry.get("steps") is not None
                    else None,
                    segment=copy.deepcopy(entry.get("segment"))
                    if entry.get("segment") is not None
                    else None,
                )
            )
        row.versions = []
        self.db.flush()

    def _list_versions(self, row: PayflowStrategyModel) -> list[dict[str, Any]]:
        """Newest-first history from the immutable version table."""
        self._migrate_legacy_versions(row)
        rows = (
            self.db.query(PayflowStrategyVersionModel)
            .filter(PayflowStrategyVersionModel.strategy_id == row.id)
            .order_by(PayflowStrategyVersionModel.id.desc())
            .all()
        )
        return [self._version_row_to_dict(v) for v in rows]

    def _prepend_version(self, row: PayflowStrategyModel, entry: dict[str, Any]) -> None:
        """Append an immutable history row (API still returns newest-first)."""
        if not row.id:
            self.db.flush()
        self._migrate_legacy_versions(row)
        # Always snapshot steps/segment so AI eval / version history can show
        # what the workflow looked like at this event (not only the live draft).
        steps = entry.get("steps")
        if steps is None:
            steps = list(row.steps or [])
        segment = entry.get("segment")
        if segment is None:
            segment = row.segment or {}
        self.db.add(
            PayflowStrategyVersionModel(
                strategy_id=row.id,
                version=int(entry.get("version") or row.version or 1),
                event_date=str(entry.get("date") or _stamp()),
                note=str(entry.get("note") or ""),
                status=entry.get("status") or row.status,
                origin=entry.get("origin") or row.origin,
                approved_by=entry.get("approved_by")
                if "approved_by" in entry
                else row.approved_by,
                approval_date=entry.get("approval_date")
                if "approval_date" in entry
                else row.approval_date,
                reviewer_note=entry.get("reviewer_note"),
                changes=list(entry.get("changes") or []),
                steps=copy.deepcopy(steps) if steps is not None else None,
                segment=copy.deepcopy(segment) if segment is not None else None,
            )
        )
        # Stop growing the legacy JSON column.
        if row.versions:
            row.versions = []

    def _archive_current(self, row: PayflowStrategyModel, *, note: str, changes: list[str] | None = None) -> None:
        self._prepend_version(
            row,
            self._version_entry(
                version=int(row.version or 1),
                note=note,
                row=row,
                changes=changes,
            ),
        )

    def _serialize(
        self, row: PayflowStrategyModel, *, replaced_by: dict[int, int] | None = None
    ) -> dict[str, Any]:
        """`replaced_by`: {id: replaced_by_id} already loaded for a list (else one query for this row)."""
        steps = list(row.steps or [])
        # Ensure timing labels present for older rows
        for step in steps:
            if isinstance(step, dict) and not step.get("timing"):
                step["timing"] = _timing_label(step)
        stats = _step_stats(steps)
        return {
            "id": row.id,
            "code": row.code,
            "name": row.name,
            "client_id": row.client_id,
            "client_code": row.client.code if row.client else None,
            "client_name": row.client.name if row.client else None,
            "portfolio_id": row.portfolio_id,
            "portfolio_name": (
                row.portfolio.name
                if row.portfolio
                else ("Parent client" if row.portfolio_id is None else None)
            ),
            "status": row.status,
            "origin": row.origin,
            "source": _row_source(row),
            "adaptive": bool(getattr(row, "adaptive", True)),
            "version": row.version,
            "summary": row.summary,
            "coverage": row.coverage,
            "cases_covered": _cases_covered(row.coverage),
            "segment": row.segment or {},
            "entry_node_id": row.entry_node_id,
            "steps": steps,
            "stats": stats,
            "ai_context": list(row.ai_context or []),
            "ai_proposal_snapshot": row.ai_proposal_snapshot,
            "segmentation_snapshot": row.segmentation_snapshot,
            "revision_of_id": row.revision_of_id,
            # The newest version regenerated from this one (it is then Rejected).
            "replaced_by_id": (
                replaced_by.get(row.id) if replaced_by is not None else self._replaced_by_map([row.id]).get(row.id)
            ),
            "versions": self._list_versions(row),
            "approved_by": row.approved_by,
            "approval_date": row.approval_date,
            "reviewed_by": row.reviewed_by,
            "created_by": row.created_by,
            "human_modified": _is_human_modified(row, steps),
            "awaiting_review": _awaiting_review(row.status),
            "last_updated_label": row.updated_at.strftime("%d %b %Y") if row.updated_at else None,
            "created_at": row.created_at,
            "updated_at": row.updated_at,
        }

    def list_strategies(
        self,
        user: UserModel,
        *,
        client_id: int | None = None,
        portfolio_id: int | None = None,
        status: str | None = None,
        search: str | None = None,
    ) -> dict[str, Any]:
        allowed = self._visible_client_ids(user)
        q = self.db.query(PayflowStrategyModel).options(
            joinedload(PayflowStrategyModel.client),
            joinedload(PayflowStrategyModel.portfolio),
        )
        if allowed is not None:
            if not allowed:
                return self._empty()
            q = q.filter(
                PayflowStrategyModel.client_id.in_(allowed),
                self.access.portfolio_scope(user).clause(
                    PayflowStrategyModel.client_id,
                    PayflowStrategyModel.portfolio_id,
                    null_visible=True,
                ),
            )
        if client_id is not None:
            self._assert_view(user, client_id)
            q = q.filter(PayflowStrategyModel.client_id == client_id)
        if portfolio_id is not None:
            q = q.filter(PayflowStrategyModel.portfolio_id == portfolio_id)
        if status:
            q = q.filter(PayflowStrategyModel.status == status)

        rows = q.order_by(PayflowStrategyModel.name.asc()).all()
        if not self.access.is_operations_admin(user):
            rows = [r for r in rows if self.access.can(user, "view_workflows", r.client_id)]
        if search:
            term = search.strip().lower()
            rows = [r for r in rows if term in (r.name or "").lower()]

        def count(status_value: str) -> int:
            return sum(1 for r in rows if r.status == status_value)

        awaiting = sum(1 for r in rows if _awaiting_review(r.status))
        replaced_by = self._replaced_by_map([r.id for r in rows])
        return {
            "strategies": [self._serialize(r, replaced_by=replaced_by) for r in rows],
            "summary": {
                "total": len(rows),
                "ai_proposed": count(PayflowStrategyStatus.AI_PROPOSED.value),
                "draft": count(PayflowStrategyStatus.DRAFT.value),
                "under_review": count(PayflowStrategyStatus.UNDER_REVIEW.value),
                "approved": count(PayflowStrategyStatus.APPROVED.value),
                "active": count(PayflowStrategyStatus.ACTIVE.value),
                "inactive": count(PayflowStrategyStatus.INACTIVE.value),
                "rejected": count(PayflowStrategyStatus.REJECTED.value),
                "awaiting_review": awaiting,
            },
            "statuses": [s.value for s in PayflowStrategyStatus],
            "step_kinds": STRATEGY_STEP_KINDS,
            "origins": [o.value for o in PayflowStrategyOrigin],
            "sources": [s.value for s in PayflowStrategySource],
            "catalog": _catalog(),
        }

    def get_strategy(self, user: UserModel, strategy_id: int) -> dict[str, Any]:
        row = self._get_row(strategy_id)
        self._assert_view(user, row.client_id)
        self._assert_in_scope(user, row)
        return self._serialize(row)

    def create_strategy(
        self,
        user: UserModel,
        payload: dict[str, Any],
        *,
        commit: bool = True,
        version: int = 1,
        history_note: str | None = None,
    ) -> dict[str, Any]:
        """commit=False only flushes and skips the notification: the caller saves several
        workflows together, commits once, then calls notify_awaiting for each.

        `version`: the starting version number — 1, except for AI Regenerate, whose new workflow
        continues the number of the one it replaces (v2 → v3). A keyword, not a payload field,
        so the create API cannot set it.
        `history_note`: the first history entry's note instead of the default (Regenerate: where it came from)."""
        name = (payload.get("name") or "").strip()
        if not name:
            raise ValidationAppError("Strategy name is required")
        client_id = payload.get("client_id")
        if client_id is None:
            raise ValidationAppError("Client is required")
        client_id = int(client_id)
        self._assert_manage(user, client_id, int(payload.get("portfolio_id") or 0) or None)
        client = (
            self.db.query(PayflowClientModel).filter(PayflowClientModel.id == client_id).first()
        )
        if not client:
            raise NotFoundError("Client not found")

        # portfolio_id optional — None = client-level workflow for parent accounts.
        raw_portfolio_id = payload.get("portfolio_id")
        portfolio_id: int | None
        if raw_portfolio_id is None or raw_portfolio_id == "":
            portfolio_id = None
        else:
            portfolio = (
                self.db.query(PayflowPortfolioModel)
                .filter(
                    PayflowPortfolioModel.id == int(raw_portfolio_id),
                    PayflowPortfolioModel.client_id == client_id,
                )
                .first()
            )
            if not portfolio:
                raise ValidationAppError("Portfolio not found for this client")
            portfolio_id = portfolio.id

        source_raw = (payload.get("source") or "").strip()
        status_raw = (payload.get("status") or "").strip()
        ai_generated = (
            source_raw == PayflowStrategySource.AI_GENERATED.value
            or status_raw == PayflowStrategyStatus.AI_PROPOSED.value
        )
        if ai_generated:
            source = PayflowStrategySource.AI_GENERATED.value
            origin = PayflowStrategyOrigin.AI_PROPOSED.value
            status = PayflowStrategyStatus.AI_PROPOSED.value
        else:
            source = PayflowStrategySource.HUMAN_CREATED.value
            origin = PayflowStrategyOrigin.HUMAN_CREATED.value
            status = status_raw or PayflowStrategyStatus.DRAFT.value
            if status == PayflowStrategyStatus.AI_PROPOSED.value:
                raise ValidationAppError("Human-created workflows cannot start as AI Proposed")
            if status not in {s.value for s in PayflowStrategyStatus}:
                raise ValidationAppError("Invalid status")
            # Manual create must not skip governance into Active
            if status in {
                PayflowStrategyStatus.ACTIVE.value,
                PayflowStrategyStatus.APPROVED.value,
            }:
                raise ValidationAppError(
                    "Newly created workflows must begin as Draft (or Under Review after submit)"
                )

        steps = _normalize_steps(
            payload.get("steps") or [],
            default_origin=origin,
        )
        entry_node_id = payload.get("entry_node_id") or (
            steps[0]["id"] if steps and steps[0].get("kind") == "Trigger" else steps[0]["id"]
        )
        _assert_entry_not_follow_up(steps, entry_node_id)
        coverage = _coverage_value(payload)
        segment = payload.get("segment") or {}
        summary = (payload.get("summary") or "").strip() or None
        ai_context = payload.get("ai_context") or []
        adaptive = True if payload.get("adaptive") is None else bool(payload.get("adaptive"))

        ai_snapshot = None
        if ai_generated:
            ai_snapshot = {
                "captured_at": _stamp_iso(),
                "summary": summary,
                "segment": copy.deepcopy(segment),
                "steps": copy.deepcopy(steps),
                "entry_node_id": entry_node_id,
                "ai_context": copy.deepcopy(ai_context),
            }

        code = self._unique_code(_slugify(name))
        row = PayflowStrategyModel(
            code=code,
            name=name,
            client_id=client_id,
            portfolio_id=portfolio_id,
            status=status,
            origin=origin,
            source=source,
            adaptive=adaptive,
            version=version,
            summary=summary,
            coverage=coverage,
            segment=segment,
            steps=steps,
            entry_node_id=entry_node_id,
            ai_context=ai_context,
            ai_proposal_snapshot=ai_snapshot,
            segmentation_snapshot=payload.get("segmentation_snapshot"),
            revision_of_id=payload.get("revision_of_id"),  # set by Regenerate only
            versions=[],
            reviewed_by=None,
            created_by=user.full_name,
        )
        self.db.add(row)
        self.db.flush()
        self._prepend_version(
            row,
            self._version_entry(
                version=version,
                note=history_note
                or ("Proposed by PayFlow AI" if ai_generated else f"Created by {user.full_name}"),
                steps=steps,
                segment=segment,
                status=status,
                origin=origin,
            ),
        )
        if not commit:
            # Already flushed above so the row has an id and version history.
            return self._serialize(self._get_row(row.id))
        self.db.commit()
        self.db.refresh(row)
        if row.status in AWAITING_STATUSES:
            self._notify_awaiting(row, user)
        return self._serialize(self._get_row(row.id))

    def notify_awaiting(self, user: UserModel, strategy_id: int) -> None:
        """Notify reviewers about a saved workflow (for create_strategy(commit=False) callers)."""
        row = self._get_row(strategy_id)
        if row.status in AWAITING_STATUSES:
            self._notify_awaiting(row, user)

    def begin_review(self, user: UserModel, strategy_id: int) -> dict[str, Any]:
        row = self._get_row(strategy_id)
        self._assert_manage(user, row.client_id, row.portfolio_id)
        self._assert_open(row)
        if row.status != PayflowStrategyStatus.AI_PROPOSED.value:
            raise ValidationAppError("Only AI Proposed workflows can begin review this way")
        row.status = PayflowStrategyStatus.UNDER_REVIEW.value
        row.reviewed_by = user.full_name
        self._prepend_version(
            row,
            {
                "version": int(row.version or 1),
                "date": _stamp(),
                "note": f"Review started by {user.full_name}",
                "changes": [],
            },
        )
        self.db.commit()
        self.db.refresh(row)
        self._notify_awaiting(row, user)
        return self._serialize(self._get_row(row.id))

    def update_strategy(
        self, user: UserModel, strategy_id: int, payload: dict[str, Any]
    ) -> dict[str, Any]:
        row = self._get_row(strategy_id)
        self._assert_manage(user, row.client_id, row.portfolio_id)
        self._assert_open(row)

        # Adaptive-only toggle: any status except Rejected, no re-review.
        payload_keys = set(payload.keys())
        if payload_keys <= {"adaptive", "note"} and "adaptive" in payload:
            desired = bool(payload["adaptive"])
            previous = bool(getattr(row, "adaptive", True))
            if desired != previous:
                row.adaptive = desired
                self._prepend_version(
                    row,
                    {
                        "version": int(row.version or 1),
                        "date": _stamp(),
                        "note": (
                            f"Adaptive turned {'on' if desired else 'off'} by {user.full_name}"
                        ),
                        "changes": [],
                        "status": row.status,
                        "origin": row.origin,
                    },
                )
                self.db.commit()
                self.db.refresh(row)
            return self._serialize(self._get_row(row.id))

        before_steps = copy.deepcopy(list(row.steps or []))
        was_ai_proposed = row.status == PayflowStrategyStatus.AI_PROPOSED.value
        was_approved_or_active = row.status in {
            PayflowStrategyStatus.APPROVED.value,
            PayflowStrategyStatus.ACTIVE.value,
        }

        adaptive_note: str | None = None
        if "adaptive" in payload:
            desired = bool(payload["adaptive"])
            previous = bool(getattr(row, "adaptive", True))
            if desired != previous:
                row.adaptive = desired
                adaptive_note = (
                    f"Adaptive turned {'on' if desired else 'off'} by {user.full_name}"
                )

        substantive = any(
            key in payload
            for key in (
                "name",
                "summary",
                "segment",
                "steps",
                "entry_node_id",
                "coverage",
                "cases_covered",
            )
        )
        if was_approved_or_active and substantive:
            self._archive_current(
                row,
                note=f"Archived approved/active configuration before edit by {user.full_name}",
            )
            row.version = int(row.version or 1) + 1
            row.status = PayflowStrategyStatus.UNDER_REVIEW.value

        if "name" in payload and payload["name"] is not None:
            name = str(payload["name"]).strip()
            if not name:
                raise ValidationAppError("Strategy name is required")
            row.name = name
        if "summary" in payload:
            row.summary = (payload.get("summary") or "").strip() or None
        segment_changed = False
        if "segment" in payload and payload["segment"] is not None:
            segment_changed = payload["segment"] != (row.segment or {})
            row.segment = payload["segment"]
        if "entry_node_id" in payload:
            row.entry_node_id = payload.get("entry_node_id")
        if "coverage" in payload or "cases_covered" in payload:
            row.coverage = _coverage_value(payload, row.coverage)

        source = _row_source(row)
        steps_changed = False
        if "steps" in payload and payload["steps"] is not None:
            default_origin = (
                PayflowStrategyOrigin.HUMAN_MODIFIED.value
                if source == PayflowStrategySource.AI_GENERATED.value
                else PayflowStrategyOrigin.HUMAN_CREATED.value
            )
            normalized = _normalize_steps(payload["steps"], default_origin=default_origin)
            new_steps = _carry_versions(before_steps, _carry_translations(before_steps, normalized))
            from app.modules.payflow.services.email_tracking import stamp_content_origin

            # Who wrote each message's text. "_ai_step_ids" (internal, not from the API): steps
            # whose new text is an AI proposal the user accepted as written.
            new_steps = stamp_content_origin(
                before_steps, new_steps, ai_step_ids=set(payload.get("_ai_step_ids") or [])
            )
            steps_changed = _steps_changed(before_steps, new_steps)
            # Same steps sent back: keep the stored ones, so step origins are not re-stamped.
            if steps_changed:
                row.steps = new_steps
            if not row.entry_node_id and row.steps:
                row.entry_node_id = row.steps[0].get("id")
            _assert_entry_not_follow_up(list(row.steps or []), row.entry_node_id)
        elif "entry_node_id" in payload:
            _assert_entry_not_follow_up(list(row.steps or []), row.entry_node_id)

        changes = _diff_steps(before_steps, list(row.steps or []))

        # Preserve original AI proposal on first human edit
        if (
            source == PayflowStrategySource.AI_GENERATED.value
            and not row.ai_proposal_snapshot
            and before_steps
        ):
            row.ai_proposal_snapshot = {
                "captured_at": _stamp_iso(),
                "summary": row.summary,
                "segment": copy.deepcopy(row.segment or {}),
                "steps": before_steps,
                "entry_node_id": row.entry_node_id,
                "ai_context": copy.deepcopy(list(row.ai_context or [])),
            }

        if source == PayflowStrategySource.AI_GENERATED.value:
            row.source = PayflowStrategySource.AI_GENERATED.value
        # "Human Modified" only when what the workflow does changed: its steps or who it applies to.
        # Name / summary edits do not count.
        if (steps_changed or segment_changed) and (
            source == PayflowStrategySource.AI_GENERATED.value
            or row.origin == PayflowStrategyOrigin.AI_PROPOSED.value
        ):
            row.origin = PayflowStrategyOrigin.HUMAN_MODIFIED.value

        if was_ai_proposed or row.status == PayflowStrategyStatus.AI_PROPOSED.value:
            row.status = PayflowStrategyStatus.UNDER_REVIEW.value
            row.reviewed_by = row.reviewed_by or user.full_name

        # A reviewer note is kept even when no step changed (e.g. only the summary was edited).
        note = _clean_note(payload.get("note"))
        if changes or note:
            entry = {
                "version": int(row.version or 1),
                "date": _stamp(),
                "note": f"Updated by {user.full_name}",
                "changes": changes,
                "status": row.status,
                "origin": row.origin,
            }
            if note:
                entry["reviewer_note"] = note
            self._prepend_version(row, entry)
        if adaptive_note:
            self._prepend_version(
                row,
                {
                    "version": int(row.version or 1),
                    "date": _stamp(),
                    "note": adaptive_note,
                    "changes": [],
                    "status": row.status,
                    "origin": row.origin,
                },
            )

        # Editing never activates (adaptive-only toggle is handled above and does not land here).
        if substantive and row.status == PayflowStrategyStatus.ACTIVE.value:
            row.status = PayflowStrategyStatus.UNDER_REVIEW.value

        self.db.commit()
        self.db.refresh(row)
        return self._serialize(self._get_row(row.id))

    def save_ai_messages(
        self,
        user: UserModel,
        strategy_id: int,
        steps: list[dict[str, Any]],
        *,
        remarks: str | None = None,
        note: str | None = None,
        ai_context: list[dict[str, str]] | None = None,
    ) -> dict[str, Any]:
        """Save email / SMS text the AI wrote for a workflow's steps.

        An AI change, not a human one: status and origin stay as they are ("Human Modified" is
        not set). While no human has changed the workflow, the AI proposal snapshot gets the
        text too, so later reviewer edits to it count as changes to the AI's words.
        `note`: the history note to record instead of the default one (e.g. for translations).
        `ai_context`: the workflow's new ai_context lines (e.g. an updated "Languages" line); None = unchanged.
        """
        row = self._get_row(strategy_id)
        self._assert_manage(user, row.client_id, row.portfolio_id)
        self._assert_open(row)
        before = {step.get("id"): step for step in row.steps or []}
        written = [
            step.get("title") or step.get("id")
            for step in steps
            if _message_text(step) != _message_text(before.get(step.get("id")) or {})
        ]
        row.steps = copy.deepcopy(steps)
        if ai_context is not None:
            row.ai_context = copy.deepcopy(ai_context)
        if row.origin == PayflowStrategyOrigin.AI_PROPOSED.value and row.ai_proposal_snapshot:
            row.ai_proposal_snapshot = {**row.ai_proposal_snapshot, "steps": copy.deepcopy(steps)}

        # No change list: reviewer-feedback readers (Regenerate history, Suggest lessons)
        # must not take the AI's own writing for a reviewer's edit.
        if note is None:
            note = f"Message text written by AI for {user.full_name}: {', '.join(written) or 'no change'}"
            if remarks:
                note += f" (remarks: {remarks})"
        self._prepend_version(
            row,
            {
                "version": int(row.version or 1),
                "date": _stamp(),
                "note": note,
                "changes": [],
                "status": row.status,
                "origin": row.origin,
            },
        )
        self.db.commit()
        self.db.refresh(row)
        return self._serialize(self._get_row(row.id))

    def save_draft(self, user: UserModel, strategy_id: int) -> dict[str, Any]:
        row = self._get_row(strategy_id)
        self._assert_manage(user, row.client_id, row.portfolio_id)
        self._assert_open(row)

        if row.status in {
            PayflowStrategyStatus.APPROVED.value,
            PayflowStrategyStatus.ACTIVE.value,
        }:
            self._archive_current(
                row,
                note=f"Archived before draft save by {user.full_name}",
            )
            row.version = int(row.version or 1) + 1
            row.status = PayflowStrategyStatus.UNDER_REVIEW.value
        elif row.status == PayflowStrategyStatus.AI_PROPOSED.value:
            if (
                _row_source(row) == PayflowStrategySource.AI_GENERATED.value
                and not row.ai_proposal_snapshot
            ):
                row.ai_proposal_snapshot = {
                    "captured_at": _stamp_iso(),
                    "summary": row.summary,
                    "segment": copy.deepcopy(row.segment or {}),
                    "steps": copy.deepcopy(list(row.steps or [])),
                    "entry_node_id": row.entry_node_id,
                    "ai_context": copy.deepcopy(list(row.ai_context or [])),
                }
            row.status = PayflowStrategyStatus.UNDER_REVIEW.value
            row.source = PayflowStrategySource.AI_GENERATED.value
            row.reviewed_by = row.reviewed_by or user.full_name
        elif row.status == PayflowStrategyStatus.DRAFT.value:
            pass  # remain Draft
        # Save Draft carries no edits, so it never marks "Human Modified" (update_strategy does).

        self._prepend_version(
            row,
            {
                "version": int(row.version or 1),
                "date": _stamp(),
                "note": f"Draft saved by {user.full_name}",
                "changes": [],
                "status": row.status,
                "origin": row.origin,
            },
        )
        self.db.commit()
        self.db.refresh(row)
        return self._serialize(self._get_row(row.id))

    def submit_review(self, user: UserModel, strategy_id: int) -> dict[str, Any]:
        row = self._get_row(strategy_id)
        self._assert_manage(user, row.client_id, row.portfolio_id)
        self._assert_open(row)
        if row.status != PayflowStrategyStatus.DRAFT.value:
            raise ValidationAppError("Only Draft workflows can be submitted for review")
        if not row.steps:
            raise ValidationAppError("Cannot submit an empty workflow for review")
        row.status = PayflowStrategyStatus.UNDER_REVIEW.value
        row.reviewed_by = user.full_name
        self._prepend_version(
            row,
            {
                "version": int(row.version or 1),
                "date": _stamp(),
                "note": f"Submitted for review by {user.full_name}",
                "changes": [],
                "status": row.status,
                "origin": row.origin,
            },
        )
        self.db.commit()
        self.db.refresh(row)
        self._notify_awaiting(row, user)
        return self._serialize(self._get_row(row.id))

    def approve(self, user: UserModel, strategy_id: int, *, note: str | None = None) -> dict[str, Any]:
        row = self._get_row(strategy_id)
        self._assert_manage(user, row.client_id, row.portfolio_id)
        self._assert_open(row)
        # Reviewer can approve from AI Proposed or Under Review; Active still requires a separate activate.
        if row.status not in {
            PayflowStrategyStatus.AI_PROPOSED.value,
            PayflowStrategyStatus.UNDER_REVIEW.value,
        }:
            raise ValidationAppError(
                "Only AI Proposed or Under Review workflows can be approved "
                "(approval does not activate — use Activate when ready)"
            )

        # Keep Human Modified if already modified; do not revert to AI Proposed
        human_modified = _is_human_modified(row, list(row.steps or []))
        source = _row_source(row)
        if human_modified:
            row.origin = PayflowStrategyOrigin.HUMAN_MODIFIED.value
        elif source == PayflowStrategySource.HUMAN_CREATED.value:
            row.origin = PayflowStrategyOrigin.HUMAN_CREATED.value
        row.source = source

        row.status = PayflowStrategyStatus.APPROVED.value
        row.approved_by = user.full_name
        row.approval_date = _stamp()
        row.reviewed_by = row.reviewed_by or user.full_name
        row.version = int(row.version or 1) + 1
        entry = self._version_entry(
            version=row.version,
            note=f"Approved by {user.full_name}",
            row=row,
        )
        note = _clean_note(note)
        if note:
            entry["reviewer_note"] = note
        self._prepend_version(row, entry)
        self.db.commit()
        self.db.refresh(row)
        self._mark_notifications_read(row)
        return self._serialize(self._get_row(row.id))

    def reject(self, user: UserModel, strategy_id: int, *, note: str | None = None) -> dict[str, Any]:
        row = self._get_row(strategy_id)
        self._assert_manage(user, row.client_id, row.portfolio_id)
        # Lovable: Reject / Request Regeneration is available for AI workflows in any
        # reviewable state including Active (returns to AI Proposed for regeneration).
        if row.status == PayflowStrategyStatus.REJECTED.value:
            # Already rejected (Regenerate did it): nothing to change - the frontend rejects right after it.
            return self._serialize(row)
        if row.status not in {
            PayflowStrategyStatus.DRAFT.value,
            PayflowStrategyStatus.UNDER_REVIEW.value,
            PayflowStrategyStatus.AI_PROPOSED.value,
            PayflowStrategyStatus.APPROVED.value,
            PayflowStrategyStatus.ACTIVE.value,
            PayflowStrategyStatus.INACTIVE.value,
        }:
            raise ValidationAppError("This workflow cannot be rejected in its current status")

        was_active = row.status == PayflowStrategyStatus.ACTIVE.value
        source = _row_source(row)
        if source == PayflowStrategySource.AI_GENERATED.value:
            row.status = PayflowStrategyStatus.AI_PROPOSED.value
            row.source = PayflowStrategySource.AI_GENERATED.value
            # Keep Human Modified marker if steps were changed; otherwise AI Proposed
            if _is_human_modified(row, list(row.steps or [])):
                row.origin = PayflowStrategyOrigin.HUMAN_MODIFIED.value
            else:
                row.origin = PayflowStrategyOrigin.AI_PROPOSED.value
        else:
            row.status = PayflowStrategyStatus.DRAFT.value
            row.origin = PayflowStrategyOrigin.HUMAN_CREATED.value
            row.source = PayflowStrategySource.HUMAN_CREATED.value

        entry = {
            "version": int(row.version or 1),
            "date": _stamp(),
            "note": note or f"Rejected / regeneration requested by {user.full_name}",
            "changes": [],
            "status": row.status,
            "origin": row.origin,
        }
        # Same key as approve / update, so the AI can find the reviewer's reason.
        reviewer_note = _clean_note(note)
        if reviewer_note:
            entry["reviewer_note"] = reviewer_note
        self._prepend_version(row, entry)
        self.db.commit()
        self.db.refresh(row)
        # Rejecting an Active workflow must stop collection execution (AC1).
        if was_active:
            try:
                from app.modules.payflow.services.workflow_execution_service import (
                    WorkflowExecutionService,
                )

                WorkflowExecutionService(self.db).on_strategy_deactivated(row.id)
            except Exception:  # noqa: BLE001
                import logging

                logging.getLogger("app.strategy").exception(
                    "Failed to cancel runs after reject of active strategy_id=%s", row.id
                )
        if row.status in AWAITING_STATUSES:
            self._notify_awaiting(row, user)
        return self._serialize(self._get_row(row.id))

    def activate(
        self, user: UserModel, strategy_id: int, *, note: str | None = None
    ) -> dict[str, Any]:
        row = self._get_row(strategy_id)
        self._assert_manage(user, row.client_id, row.portfolio_id)
        self._assert_open(row)
        if row.status in {
            PayflowStrategyStatus.AI_PROPOSED.value,
            PayflowStrategyStatus.DRAFT.value,
            PayflowStrategyStatus.UNDER_REVIEW.value,
        }:
            raise ValidationAppError(
                "AI Proposed, Draft or Under Review workflows cannot be activated"
            )
        if row.status == PayflowStrategyStatus.ACTIVE.value:
            return self._serialize(row)
        if row.status == PayflowStrategyStatus.APPROVED.value:
            pass
        elif row.status == PayflowStrategyStatus.INACTIVE.value and row.approved_by:
            pass
        else:
            raise ValidationAppError("Only an Approved workflow can become Active")

        row.status = PayflowStrategyStatus.ACTIVE.value
        entry = {
            "version": int(row.version or 1),
            "date": _stamp(),
            "note": f"Activated by {user.full_name}",
            "changes": [],
            "status": row.status,
            "origin": row.origin,
        }
        reviewer_note = _clean_note(note)
        if reviewer_note:
            entry["reviewer_note"] = reviewer_note
        self._prepend_version(row, entry)
        self.db.commit()
        self.db.refresh(row)
        # Enqueue account enrollment for the workflow worker (PostgreSQL due-queue).
        try:
            from app.modules.payflow.services.workflow_execution_service import (
                WorkflowExecutionService,
            )

            WorkflowExecutionService(self.db).on_strategy_activated(row.id)
        except Exception:  # noqa: BLE001
            import logging

            logging.getLogger("app.strategy").exception(
                "Failed to enqueue workflow enroll for strategy_id=%s", row.id
            )
        return self._serialize(self._get_row(row.id))

    def deactivate(self, user: UserModel, strategy_id: int) -> dict[str, Any]:
        row = self._get_row(strategy_id)
        self._assert_manage(user, row.client_id, row.portfolio_id)
        self._assert_open(row)
        if row.status != PayflowStrategyStatus.ACTIVE.value:
            raise ValidationAppError("Only Active workflows can be deactivated")
        row.status = PayflowStrategyStatus.INACTIVE.value
        self._prepend_version(
            row,
            {
                "version": int(row.version or 1),
                "date": _stamp(),
                "note": f"Deactivated by {user.full_name}",
                "changes": [],
                "status": row.status,
                "origin": row.origin,
            },
        )
        self.db.commit()
        self.db.refresh(row)
        try:
            from app.modules.payflow.services.workflow_execution_service import (
                WorkflowExecutionService,
            )

            WorkflowExecutionService(self.db).on_strategy_deactivated(row.id)
        except Exception:  # noqa: BLE001
            import logging

            logging.getLogger("app.strategy").exception(
                "Failed to cancel runs for deactivated strategy_id=%s", row.id
            )
        return self._serialize(self._get_row(row.id))

    def delete_strategy(
        self, user: UserModel, strategy_id: int, *, source: str | None = None
    ) -> dict[str, Any]:
        if not self.access.is_operations_admin(user):
            raise ForbiddenError("Operations Admin access required")
        row = self._get_row(strategy_id)
        snapshot = snapshot_model(row)
        version_rows = (
            self.db.query(PayflowStrategyVersionModel)
            .filter(PayflowStrategyVersionModel.strategy_id == row.id)
            .all()
        )
        related = [
            {
                "entity_type": "workflow_version",
                "id": str(v.id),
                "label": f"v{v.version}",
            }
            for v in version_rows
        ]
        for v in version_rows:
            self.db.delete(v)
        record_deletion(
            self.db,
            actor=user,
            module="payflow",
            entity_type="workflow",
            entity_id=row.id,
            entity_label=row.name,
            source=source,
            record_snapshot=snapshot,
            related_deleted=related,
        )
        self.db.delete(row)
        self.db.commit()
        return {"message": "Workflow deleted"}

    def _notify_awaiting(self, row: PayflowStrategyModel, user: UserModel) -> None:
        try:
            from app.modules.payflow.services.notification_service import (
                PayflowNotificationService,
            )

            PayflowNotificationService(self.db).notify_workflow_awaiting(
                strategy_id=row.id,
                strategy_name=row.name,
                client_id=row.client_id,
                portfolio_id=row.portfolio_id,
                actor_user_id=user.id,
                send_mail=False,
            )
        except Exception:
            pass

    def _mark_notifications_read(self, row: PayflowStrategyModel) -> None:
        try:
            from app.modules.payflow.services.notification_service import (
                PayflowNotificationService,
            )

            PayflowNotificationService(self.db).mark_entity_read(
                entity_type="workflow", entity_id=row.id
            )
        except Exception:
            pass

    def _replaced_by_map(self, strategy_ids: list[int]) -> dict[int, int]:
        """{id: newest workflow regenerated from it} for the given workflows (one query)."""
        if not strategy_ids:
            return {}
        rows = (
            self.db.query(PayflowStrategyModel.revision_of_id, func.max(PayflowStrategyModel.id))
            .filter(PayflowStrategyModel.revision_of_id.in_(strategy_ids))
            .group_by(PayflowStrategyModel.revision_of_id)
            .all()
        )
        return {original_id: newest_id for original_id, newest_id in rows}

    def _assert_open(self, row: PayflowStrategyModel) -> None:
        """A Rejected workflow is closed: it was replaced by a regenerated version."""
        if row.status != PayflowStrategyStatus.REJECTED.value:
            return
        replaced_by = self._replaced_by_map([row.id]).get(row.id)
        where = f" by #{replaced_by}" if replaced_by else ""
        raise ValidationAppError(f"This workflow was rejected and replaced{where} - use the new version")

    def _get_row(self, strategy_id: int) -> PayflowStrategyModel:
        row = (
            self.db.query(PayflowStrategyModel)
            .options(
                joinedload(PayflowStrategyModel.client),
                joinedload(PayflowStrategyModel.portfolio),
            )
            .filter(PayflowStrategyModel.id == strategy_id)
            .first()
        )
        if not row:
            raise NotFoundError("Strategy not found")
        return row

    def _unique_code(self, base: str) -> str:
        code = base
        n = 2
        while self.db.query(PayflowStrategyModel).filter(PayflowStrategyModel.code == code).first():
            code = f"{base}-{n}"
            n += 1
        return code

    def _empty(self) -> dict[str, Any]:
        return {
            "strategies": [],
            "summary": {
                "total": 0,
                "ai_proposed": 0,
                "draft": 0,
                "under_review": 0,
                "approved": 0,
                "active": 0,
                "inactive": 0,
                "rejected": 0,
                "awaiting_review": 0,
            },
            "statuses": [s.value for s in PayflowStrategyStatus],
            "step_kinds": STRATEGY_STEP_KINDS,
            "origins": [o.value for o in PayflowStrategyOrigin],
            "sources": [s.value for s in PayflowStrategySource],
            "catalog": _catalog(),
        }
