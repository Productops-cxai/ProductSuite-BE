from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlparse, urlunparse
from uuid import uuid4

from sqlalchemy.orm import Session, joinedload

from app.core.config import settings
from app.core.exceptions import ForbiddenError, NotFoundError, ValidationAppError
from app.infrastructure.database.models import (
    PayflowAccountModel,
    PayflowClientModel,
    PayflowCommunicationEventModel,
    PayflowCommunicationModel,
    PayflowPortfolioModel,
    PayflowStrategyModel,
    UserModel,
)
from app.infrastructure.email.collection_provider import (
    active_collection_provider,
    scrub_action_urls_from_body,
    send_collection_email,
)
from app.infrastructure.sms.twilio_service import (
    normalize_e164,
    send_collection_sms,
    truncate_sms_body,
)
from app.modules.payflow.services.access_context_service import AccessContextService
from app.modules.payflow.services.client_pause_service import PAUSED_REASON, is_paused
from app.modules.payflow.services.workflow_hold_service import WorkflowHoldService, WorkflowOnHold
from app.shared.enums import (
    PayflowClientType,
    PayflowCommChannel,
    PayflowCommPurpose,
    PayflowCommStatus,
)

logger = logging.getLogger("app.comms")

_EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")


def _valid_email(value: str | None) -> bool:
    text = (value or "").strip()
    return bool(text and _EMAIL_RE.match(text) and len(text) <= 255)


def _is_third_party_client(client: PayflowClientModel | None) -> bool:
    """Match payment portal: missing/unknown type defaults to Third Party."""
    if not client or not client.client_type:
        return True
    key = str(client.client_type).strip().lower().replace(" ", "_").replace("-", "_")
    return key in {
        PayflowClientType.THIRD_PARTY.value,
        "thirdparty",
        "third_party",
    }


def _resolve_collection_from(
    client: PayflowClientModel | None,
    *,
    account: PayflowAccountModel | None = None,
    db: Session | None = None,
) -> tuple[str | None, str | None, int | None, str | None, str]:
    """Wire From + optional client SendGrid API key for collection email.

    Returns ``(from_email, from_name, sender_identity_id, api_key, source)``.

    - Third Party → platform SendGrid
    - First Party → verified sender identity (override → primary → failover) when configured
    - ``source=unresolved`` means First Party SendGrid/identities exist but none are sendable
    """
    if db is not None:
        from app.modules.payflow.services.sender_identity_service import (
            PayflowSenderIdentityService,
        )

        resolved = PayflowSenderIdentityService(db).resolve_for_account(
            client=client, account=account
        )
        return (
            resolved.from_email,
            resolved.from_name,
            resolved.identity_id,
            resolved.api_key,
            resolved.source,
        )

    # Legacy fallback when no session is available.
    if _is_third_party_client(client):
        from_email = (settings.SENDGRID_FROM_EMAIL or "").strip() or None
        from_name = (
            (settings.PAYFLOW_OPERATOR_BRAND_NAME or "").strip()
            or (settings.SENDGRID_FROM_NAME or "").strip()
            or "PayFlow Collections"
        )
        return (
            from_email,
            from_name,
            None,
            (settings.SENDGRID_API_KEY or "").strip() or None,
            "platform",
        )
    if not client:
        return None, None, None, None, "unresolved"
    from_email = (client.email_from or "").strip() or None
    from_name = (
        (client.sender_name or "").strip()
        or (client.brand_name or "").strip()
        or (client.name or "").strip()
        or None
    )
    return (
        from_email,
        from_name,
        None,
        (settings.SENDGRID_API_KEY or "").strip() or None,
        "legacy_email_from",
    )


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _client_comm_settings(client: PayflowClientModel | None) -> dict[str, Any]:
    raw = getattr(client, "communication_settings", None) if client else None
    return dict(raw) if isinstance(raw, dict) else {}


def _evaluate_send_window(client: PayflowClientModel | None) -> dict[str, Any]:
    """Quiet-hours / send window in the client's timezone. Default: always open."""
    cfg = _client_comm_settings(client)
    if cfg.get("quiet_hours_enabled") is False:
        return {"ok": True}
    start_h = cfg.get("send_window_start_hour")
    end_h = cfg.get("send_window_end_hour")
    if start_h is None and end_h is None:
        return {"ok": True}
    try:
        start_h = int(start_h if start_h is not None else 9)
        end_h = int(end_h if end_h is not None else 20)
    except (TypeError, ValueError):
        return {"ok": True}
    if start_h == end_h:
        return {"ok": True}

    tz_name = str(cfg.get("timezone") or "America/Toronto")
    try:
        from zoneinfo import ZoneInfo

        tz = ZoneInfo(tz_name)
    except Exception:  # noqa: BLE001
        tz = timezone.utc
        tz_name = "UTC"

    local_now = datetime.now(timezone.utc).astimezone(tz)
    hour = local_now.hour
    in_window = start_h <= hour < end_h if start_h < end_h else hour >= start_h or hour < end_h
    if in_window:
        return {"ok": True}

    # Next window start in client TZ → UTC.
    next_local = local_now.replace(hour=start_h, minute=0, second=0, microsecond=0)
    if local_now >= next_local:
        next_local = next_local + timedelta(days=1)
    # When window wraps midnight and we are after midnight but before end, start is today — handled by in_window.
    next_utc = next_local.astimezone(timezone.utc)
    return {
        "ok": False,
        "eligibility_status": "Deferred",
        "restriction_reason": (
            f"Outside permitted send window ({start_h:02d}:00–{end_h:02d}:00 {tz_name})"
        ),
        "next_eligible_at": next_utc,
    }


def _next_eligible_after_frequency(db: Session, account_id: int) -> datetime | None:
    """When Messages Sent (7 days) may drop: oldest message in the rolling window + 7 days."""
    cutoff = _utcnow() - timedelta(days=7)
    rows = (
        db.query(PayflowCommunicationModel)
        .filter(PayflowCommunicationModel.account_id == account_id)
        .filter(PayflowCommunicationModel.created_at >= cutoff)
        .order_by(PayflowCommunicationModel.created_at.asc())
        .all()
    )
    if not rows or not rows[0].created_at:
        return _utcnow() + timedelta(hours=1)
    oldest = rows[0].created_at
    if oldest.tzinfo is None:
        oldest = oldest.replace(tzinfo=timezone.utc)
    return oldest + timedelta(days=7)


DROP_OFF_SEGMENTS = [
    "Delivered but Not Opened / Read",
    "Opened / Read but Did Not Click",
    "Clicked but Did Not Initiate Payment",
    "Initiated Payment but Did Not Complete",
]

_STATUS_RANK = {
    PayflowCommStatus.PREPARED.value: 10,
    PayflowCommStatus.AWAITING_GOVERNANCE.value: 15,
    PayflowCommStatus.APPROVED.value: 20,
    PayflowCommStatus.SCHEDULED.value: 25,
    PayflowCommStatus.QUEUED.value: 28,
    PayflowCommStatus.SENT.value: 30,
    PayflowCommStatus.DELIVERED.value: 40,
    PayflowCommStatus.OPENED_READ.value: 50,
    PayflowCommStatus.PAYMENT_LINK_CLICKED.value: 60,
    PayflowCommStatus.FAILED.value: 100,
    PayflowCommStatus.CANCELLED.value: 100,
    PayflowCommStatus.SUPPRESSED.value: 100,
}


def _drop_off_segment(
    status: str,
    payment_link: bool,
    payment_initiated: bool = False,
    payment_completed: bool = False,
) -> str | None:
    if status == PayflowCommStatus.DELIVERED.value:
        return DROP_OFF_SEGMENTS[0]
    if status == PayflowCommStatus.OPENED_READ.value and payment_link:
        return DROP_OFF_SEGMENTS[1]
    if status == PayflowCommStatus.PAYMENT_LINK_CLICKED.value and not payment_initiated:
        return DROP_OFF_SEGMENTS[2]
    # Checkout opened / payment started but never verified paid.
    if payment_initiated and not payment_completed:
        return DROP_OFF_SEGMENTS[3]
    return None


def _date_meta(when: datetime | None = None) -> tuple[str, str, str]:
    now = when or _utcnow()
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    local = now.astimezone()
    today = datetime.now(local.tzinfo).date()
    d = local.date()
    if d == today:
        bucket = "Today"
    elif d == today - timedelta(days=1):
        bucket = "Yesterday"
    elif d >= today - timedelta(days=6):
        bucket = "Last 7 Days"
    else:
        bucket = "This Month"
    return bucket, local.strftime("%d %b %Y"), local.strftime("%H:%M")


def _redact_url(url: str | None) -> str | None:
    if not url:
        return None
    try:
        parsed = urlparse(url)
        # Keep path shape but strip query/fragment (payment tokens often live there).
        return urlunparse((parsed.scheme, parsed.netloc, parsed.path, "", "", ""))
    except Exception:  # noqa: BLE001
        return "[redacted]"


def _days_since(start: datetime | None) -> int | None:
    if not start:
        return None
    if start.tzinfo is None:
        start = start.replace(tzinfo=timezone.utc)
    return max(0, (_utcnow() - start).days)


class PayflowCommunicationService:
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
            raise ForbiddenError("Communication access denied")
        if not self.access.can(user, "view_communications", client_id):
            raise ForbiddenError("View Communications permission required")

    def _resolve_payment_link_url(
        self, row: PayflowCommunicationModel, account: PayflowAccountModel | None
    ) -> str | None:
        try:
            from app.modules.payflow.services.payment_link_service import (
                PayflowPaymentLinkService,
            )

            return PayflowPaymentLinkService(self.db).url_for_communication(row, account)
        except Exception:  # noqa: BLE001
            return None

    def _ensure_payment_url(
        self, account: PayflowAccountModel, *, communication_id: int | None = None
    ) -> str | None:
        try:
            from app.modules.payflow.services.payment_link_service import (
                PayflowPaymentLinkService,
            )

            link = PayflowPaymentLinkService(self.db).ensure_active_link(
                account, communication_id=communication_id, commit=False
            )
            return PayflowPaymentLinkService(self.db).public_url(link, communication_id=communication_id)
        except Exception:  # noqa: BLE001
            logger.exception("failed to ensure payment link for account_id=%s", account.id)
            return None

    def _append_json_event(self, row: PayflowCommunicationModel, label: str, detail: str | None = None) -> None:
        events = list(row.events or [])
        events.append({"at": _utcnow().isoformat(), "label": label, "detail": detail})
        row.events = events[-80:]

    def _record_provider_unsubscribe_event(
        self,
        account: PayflowAccountModel,
        row: PayflowCommunicationModel,
        *,
        source: str,
        provider_event: str,
    ) -> None:
        """Staff unsubscribe list row when provider spam/unsub forces global stop."""
        try:
            from app.modules.payflow.services.email_preference_service import (
                PayflowEmailPreferenceService,
            )

            pref = PayflowEmailPreferenceService(self.db)
            pref_event = pref._record_event(
                account,
                reasons=[],
                comment=f"Provider event: {provider_event}",
                source=source,
                from_email=row.from_email,
                sender_identity_id=row.sender_identity_id,
                communication_id=row.id,
            )
            pref._notify_unsubscribed(account, pref_event)
        except Exception:  # noqa: BLE001
            logger.exception(
                "failed to record provider unsubscribe event account_id=%s comm=%s",
                account.id,
                row.id,
            )

    def _record_event_row(
        self,
        row: PayflowCommunicationModel,
        *,
        event_type: str,
        occurred_at: datetime | None = None,
        detail: str | None = None,
        provider_event_id: str | None = None,
        payload: dict | None = None,
        label: str | None = None,
    ) -> bool:
        """Persist provider/internal event. Returns False if duplicate provider_event_id."""
        if provider_event_id:
            exists = (
                self.db.query(PayflowCommunicationEventModel.id)
                .filter(PayflowCommunicationEventModel.provider_event_id == provider_event_id)
                .first()
            )
            if exists:
                return False
        when = occurred_at or _utcnow()
        self.db.add(
            PayflowCommunicationEventModel(
                communication_id=row.id,
                provider_event_id=provider_event_id,
                event_type=event_type,
                occurred_at=when,
                detail=detail,
                payload=payload,
            )
        )
        self._append_json_event(row, label or event_type.replace("_", " ").title(), detail)
        return True

    def _advance_status(self, row: PayflowCommunicationModel, new_status: str) -> None:
        current = _STATUS_RANK.get(row.status or "", 0)
        incoming = _STATUS_RANK.get(new_status, 0)
        # Terminal Failed/Suppressed can overwrite lower ranks; never regress engagement ladder.
        if incoming >= 100 or incoming > current:
            row.status = new_status

    def _latest_checkout_outcome(self, row: PayflowCommunicationModel) -> str | None:
        """Newest payment lifecycle signal from the JSON timeline (not email open/click)."""
        for ev in reversed(list(row.events or [])):
            if not isinstance(ev, dict):
                continue
            label = str(ev.get("label") or "").strip().lower()
            if label in {"payment completed"}:
                return "completed"
            if label in {"checkout cancelled", "payment abandoned"}:
                return "cancelled"
            if label in {"payment failed"}:
                return "failed"
            if label in {"checkout expired"}:
                return "expired"
            if label in {"payment initiated", "stripe checkout opened"}:
                return "initiated"
        return None

    def _engagement_label(self, row: PayflowCommunicationModel) -> str | None:
        tracking = row.engagement_tracking or (
            "not_available" if (row.channel or "") == "SMS" else "available"
        )
        if tracking == "not_available":
            return None
        if row.payment_completed:
            return "Payment completed"
        # Align with Account Payments: cancelled / failed / expired after initiate.
        outcome = self._latest_checkout_outcome(row)
        if outcome == "cancelled":
            return "Checkout cancelled"
        if outcome == "failed":
            return "Payment failed"
        if outcome == "expired":
            return "Checkout expired"
        if row.payment_initiated or outcome == "initiated":
            return "Payment initiated"
        if (row.clicks_count or 0) > 0 or row.status == PayflowCommStatus.PAYMENT_LINK_CLICKED.value:
            return "Payment link clicked"
        if (row.opens_count or 0) > 0 or row.status == PayflowCommStatus.OPENED_READ.value:
            return "Opened / Read"
        if row.delivered_at or row.status == PayflowCommStatus.DELIVERED.value:
            return "Delivered · no open yet"
        return row.engagement

    @staticmethod
    def _from_failover_flag(row: PayflowCommunicationModel) -> bool:
        """True when this send used (or recorded) a From failover / account override."""
        reason = (row.restriction_reason or "").lower()
        if "from failover" in reason or "sent via failover" in reason:
            return True
        for ev in list(row.events or []):
            if not isinstance(ev, dict):
                continue
            blob = " ".join(
                str(ev.get(k) or "")
                for k in ("label", "detail", "event_type", "type", "reason")
            ).lower()
            if "failover" in blob or "account-level override" in blob or "account override" in blob:
                return True
        return False

    def _serialize(self, row: PayflowCommunicationModel, *, user: UserModel | None = None) -> dict[str, Any]:
        account = row.account
        client = row.client
        has_link = bool(row.payment_link)
        date_bucket = row.date_bucket
        date_label = row.date_label
        time_label = row.time_label
        if not date_bucket or not date_label or not time_label:
            fallback_bucket, fallback_date, fallback_time = _date_meta(row.created_at)
            date_bucket = date_bucket or fallback_bucket
            date_label = date_label or fallback_date
            time_label = time_label or fallback_time

        tracking = row.engagement_tracking or (
            "not_available" if (row.channel or "") == "SMS" else "available"
        )
        delivered_at = row.delivered_at
        days_wo_open = None
        days_wo_click = None
        if tracking == "available" and delivered_at:
            if not row.first_opened_at:
                days_wo_open = _days_since(delivered_at)
            if not row.first_clicked_at:
                days_wo_click = _days_since(delivered_at)

        can_view_rule = False
        if user and row.rule_id and row.client_id:
            can_view_rule = self.access.is_operations_admin(user) or self.access.can(
                user, "view_rules", row.client_id
            )

        eligibility_status = row.eligibility_status
        if not eligibility_status:
            if row.status == PayflowCommStatus.SUPPRESSED.value:
                eligibility_status = "Blocked"
            elif row.status == PayflowCommStatus.FAILED.value:
                eligibility_status = "Failed"
            elif row.status == PayflowCommStatus.SCHEDULED.value:
                eligibility_status = "Scheduled"
            elif row.status in {
                PayflowCommStatus.QUEUED.value,
                PayflowCommStatus.SENT.value,
                PayflowCommStatus.DELIVERED.value,
                PayflowCommStatus.OPENED_READ.value,
                PayflowCommStatus.PAYMENT_LINK_CLICKED.value,
            }:
                eligibility_status = "Eligible"
            else:
                eligibility_status = "Eligible"

        recipient = row.recipient
        if not recipient and account:
            if (row.channel or "") == "SMS":
                recipient = (account.phone_mobile or account.phone_work or None)
            else:
                recipient = account.email

        provider_error = row.provider_error
        if not provider_error and row.status == PayflowCommStatus.FAILED.value:
            for ev in reversed(list(row.events or [])):
                if isinstance(ev, dict) and (
                    "fail" in (ev.get("label") or "").lower()
                    or "bounce" in (ev.get("label") or "").lower()
                ):
                    provider_error = ev.get("detail")
                    break

        portfolio_id = getattr(row, "portfolio_id", None)
        if portfolio_id is None and account is not None:
            portfolio_id = getattr(account, "portfolio_id", None)
        portfolio_name = None
        account_portfolio = getattr(account, "portfolio", None) if account is not None else None
        if account_portfolio is not None and getattr(account_portfolio, "id", None) == portfolio_id:
            portfolio_name = getattr(account_portfolio, "name", None)
        elif portfolio_id is not None:
            portfolio = self.db.get(PayflowPortfolioModel, int(portfolio_id))
            portfolio_name = portfolio.name if portfolio else None

        return {
            "id": row.id,
            "code": row.code,
            "client_id": row.client_id,
            "client_code": client.code if client else None,
            "client_name": client.name if client else None,
            "portfolio_id": portfolio_id,
            "portfolio_name": portfolio_name,
            "account_id": row.account_id,
            "customer_name": account.customer_name if account else None,
            "account_reference": account.account_reference if account else None,
            "case_reference": account.case_reference if account else None,
            "case_status": (account.collection_status if account else None),
            "channel": row.channel,
            "purpose": row.purpose,
            "status": row.status,
            "recipient": recipient,
            "provider_error": provider_error,
            "workflow_name": row.workflow_name,
            "strategy_id": row.strategy_id,
            "engagement": self._engagement_label(row),
            "engagement_tracking": tracking,
            "date_bucket": date_bucket,
            "date_label": date_label,
            "time_label": time_label,
            "subject": row.subject,
            "body_lines": list(row.body_lines or []),
            "payment_link": has_link,
            "payment_link_url": self._resolve_payment_link_url(row, account) if has_link else None,
            "why_message": row.why_message,
            "why_channel": row.why_channel,
            "why_timing": row.why_timing,
            # Latest engagement events first.
            "events": list(reversed(list(row.events or []))),
            "balance": float(row.balance or 0),
            "review_id": row.review_id,
            "drop_off_segment": _drop_off_segment(
                row.status,
                has_link,
                bool(row.payment_initiated),
                bool(row.payment_completed),
            ),
            "brand_name": client.brand_name or (client.name if client else None),
            "sender_name": client.sender_name,
            # Profile branding From (may change after send). Prefer from_email for display.
            "email_from": client.email_from,
            # Send-time From persisted on the communication row.
            "from_email": row.from_email,
            "from_name": row.from_name,
            "sender_identity_id": row.sender_identity_id,
            "from_failover": self._from_failover_flag(row),
            "sms_sender_id": client.sms_sender_id,
            "provider": row.provider,
            "provider_message_id": row.provider_message_id,
            "sent_at": row.sent_at or row.created_at,
            "delivered_at": row.delivered_at,
            "opens_count": int(row.opens_count or 0),
            "clicks_count": int(row.clicks_count or 0),
            # How many times customer was sent to checkout.stripe.com (Pay Now → Stripe).
            "stripe_checkout_opens_count": sum(
                1
                for ev in list(row.events or [])
                if isinstance(ev, dict)
                and str(ev.get("label") or "").strip().lower() == "stripe checkout opened"
            ),
            "first_opened_at": row.first_opened_at,
            "last_opened_at": row.last_opened_at,
            "first_clicked_at": row.first_clicked_at,
            "last_clicked_at": row.last_clicked_at,
            "last_clicked_url": _redact_url(row.last_clicked_url),
            "days_since_delivery_without_open": days_wo_open,
            "days_since_delivery_without_click": days_wo_click,
            "payment_initiated": bool(row.payment_initiated),
            "payment_completed": bool(row.payment_completed),
            "eligibility_status": eligibility_status,
            "restriction_reason": row.restriction_reason,
            "rule_id": row.rule_id if can_view_rule else None,
            "rule_name": row.rule_name if can_view_rule else None,
            "rule_code": row.rule_code if can_view_rule else None,
            "next_eligible_at": row.next_eligible_at,
            "can_view_rule": can_view_rule,
            "created_at": row.created_at,
            "updated_at": row.updated_at,
            **self._unsubscribe_preview_fields(row, account),
        }

    def _unsubscribe_preview_fields(
        self, row: PayflowCommunicationModel, account: Any
    ) -> dict[str, Any]:
        """Staff Message Preview: same unsubscribe link the customer email carries."""
        if (row.channel or "") != "Email" or account is None:
            return {
                "include_email_unsubscribe": False,
                "email_unsubscribe_url": None,
            }
        try:
            from app.modules.payflow.services.email_preference_service import (
                PayflowEmailPreferenceService,
                email_preference_page_url,
            )

            include = PayflowEmailPreferenceService(self.db).should_include_email_unsubscribe(
                account
            )
            return {
                "include_email_unsubscribe": include,
                "email_unsubscribe_url": email_preference_page_url(account.id) if include else None,
            }
        except Exception:
            return {
                "include_email_unsubscribe": False,
                "email_unsubscribe_url": None,
            }

    def list_communications(
        self,
        user: UserModel,
        *,
        client_id: int | None = None,
        portfolio_id: int | None = None,
        portfolio_ids: list[int] | None = None,
        sender_email: str | None = None,
        account_id: int | None = None,
        status: str | None = None,
        channel: str | None = None,
        purpose: str | None = None,
        workflow: str | None = None,
        search: str | None = None,
        recipient_email: str | None = None,
        date_from: datetime | None = None,
        date_to: datetime | None = None,
        include_expired: bool = False,
        limit: int = 100,
        offset: int = 0,
    ) -> dict[str, Any]:
        from app.modules.payflow.services.communication_export_service import (
            apply_portfolio_filter,
            assert_portfolio_scope,
            chosen_portfolios,
            within_retention,
        )

        allowed = self._visible_client_ids(user)
        q = self.db.query(PayflowCommunicationModel).options(
            joinedload(PayflowCommunicationModel.client),
            joinedload(PayflowCommunicationModel.account),
        )
        if allowed is not None:
            if not allowed:
                return self._empty()
            q = q.filter(
                PayflowCommunicationModel.client_id.in_(allowed),
                self.access.portfolio_scope(user).account_clause(
                    PayflowCommunicationModel.client_id, PayflowCommunicationModel.account_id
                ),
            )
        if client_id is not None:
            self._assert_view(user, client_id)
            q = q.filter(PayflowCommunicationModel.client_id == client_id)
        chosen = chosen_portfolios(portfolio_id, portfolio_ids)
        for chosen_id in chosen:
            assert_portfolio_scope(self.db, portfolio_id=chosen_id, client_id=client_id)
        if chosen:
            q = apply_portfolio_filter(q, chosen)
        if account_id is not None:
            q = q.filter(PayflowCommunicationModel.account_id == account_id)
        if status:
            q = q.filter(PayflowCommunicationModel.status == status)
        if channel:
            q = q.filter(PayflowCommunicationModel.channel == channel)
        if purpose:
            q = q.filter(PayflowCommunicationModel.purpose == purpose)
        if recipient_email:
            term = recipient_email.strip().lower()
            q = q.filter(PayflowCommunicationModel.recipient.ilike(f"%{term}%"))
        # Date filtering uses sent timestamp (fallback created_at) — FR-01.
        if date_from is not None:
            q = q.filter(
                (PayflowCommunicationModel.sent_at >= date_from)
                | (
                    (PayflowCommunicationModel.sent_at.is_(None))
                    & (PayflowCommunicationModel.created_at >= date_from)
                )
            )
        if date_to is not None:
            q = q.filter(
                (PayflowCommunicationModel.sent_at <= date_to)
                | (
                    (PayflowCommunicationModel.sent_at.is_(None))
                    & (PayflowCommunicationModel.created_at <= date_to)
                )
            )

        rows = q.order_by(PayflowCommunicationModel.id.desc()).all()
        if not self.access.is_operations_admin(user):
            rows = [
                r for r in rows if self.access.can(user, "view_communications", r.client_id)
            ]
        if search:
            term = search.strip().lower()
            rows = [
                r
                for r in rows
                if term
                in " ".join(
                    [
                        r.code or "",
                        str(r.id),
                        r.recipient or "",
                        r.subject or "",
                        (r.account.customer_name if r.account else ""),
                        (r.account.account_reference if r.account else ""),
                        (r.account.case_reference if r.account else ""),
                        (r.client.name if r.client else ""),
                        r.purpose or "",
                        r.channel or "",
                        r.workflow_name or "",
                        r.status or "",
                    ]
                ).lower()
            ]

        # Retention: hide expired from operational listing (rows remain in DB) — FR-05 / AC10.
        if not include_expired:
            rows = [r for r in rows if within_retention(r)]

        workflows = sorted({r.workflow_name for r in rows if r.workflow_name})
        # Options for the Sender filter: every sender in view, not only the chosen one.
        senders = sorted({r.from_email.strip().lower() for r in rows if (r.from_email or "").strip()})
        if workflow:
            rows = [r for r in rows if r.workflow_name == workflow]
        if sender_email:
            wanted = sender_email.strip().lower()
            rows = [r for r in rows if (r.from_email or "").strip().lower() == wanted]

        total = len(rows)
        page = rows[offset : offset + max(1, min(limit, 500))]
        summary = {
            "sent_today": sum(1 for r in rows if r.date_bucket == "Today"),
            "delivered": sum(
                1
                for r in rows
                if r.status
                in {
                    PayflowCommStatus.DELIVERED.value,
                    PayflowCommStatus.OPENED_READ.value,
                    PayflowCommStatus.PAYMENT_LINK_CLICKED.value,
                }
            ),
            "engaged": sum(
                1
                for r in rows
                if r.status
                in {
                    PayflowCommStatus.OPENED_READ.value,
                    PayflowCommStatus.PAYMENT_LINK_CLICKED.value,
                }
                or (r.opens_count or 0) > 0
                or (r.clicks_count or 0) > 0
            ),
            "clicks": sum(
                1
                for r in rows
                if r.status == PayflowCommStatus.PAYMENT_LINK_CLICKED.value
                or (r.clicks_count or 0) > 0
            ),
            "failed": sum(1 for r in rows if r.status == PayflowCommStatus.FAILED.value),
        }
        drop_off = {
            seg: sum(
                1
                for r in rows
                if _drop_off_segment(
                    r.status,
                    bool(r.payment_link),
                    bool(r.payment_initiated),
                    bool(r.payment_completed),
                )
                == seg
            )
            for seg in DROP_OFF_SEGMENTS
        }
        return {
            "communications": [self._serialize(r, user=user) for r in page],
            "summary": summary,
            "drop_off": drop_off,
            "statuses": [s.value for s in PayflowCommStatus],
            "channels": [c.value for c in PayflowCommChannel if c != PayflowCommChannel.WHATSAPP],
            "purposes": [p.value for p in PayflowCommPurpose],
            "workflows": workflows,
            "senders": senders,
            "drop_off_segments": DROP_OFF_SEGMENTS,
            "total": total,
            "limit": limit,
            "offset": offset,
        }

    def get_communication(self, user: UserModel, communication_id: int) -> dict[str, Any]:
        from app.modules.payflow.services.communication_export_service import within_retention

        row = (
            self.db.query(PayflowCommunicationModel)
            .options(
                joinedload(PayflowCommunicationModel.client),
                joinedload(PayflowCommunicationModel.account),
            )
            .filter(PayflowCommunicationModel.id == communication_id)
            .first()
        )
        if not row:
            raise NotFoundError("Communication not found")
        self._assert_view(user, row.client_id)
        self.access.assert_record_in_scope(
            user, row.client_id, row.account_id, "Communication not found"
        )
        # Expired rows stay in DB but are hidden from operational detail views (FR-05).
        if not within_retention(row):
            raise NotFoundError("Communication not found")
        return self._serialize(row, user=user)

    def evaluate_send_eligibility(
        self,
        account: PayflowAccountModel,
        *,
        channel: str,
        message_text: str | None = None,
        record_compliance: bool = False,
        compliance_review_approved: bool = False,
    ) -> dict[str, Any]:
        """Pre-send gates: channel, consent, contact, holds, send windows, Prevent Communication."""
        channel_norm = (channel or "Email").strip()
        client: PayflowClientModel | None = account.client
        if account.client is None and account.client_id:
            client = self.db.get(PayflowClientModel, account.client_id)

        def _blocked(
            reason: str,
            *,
            status: str = "Blocked",
            next_at: datetime | None = None,
            rule_id: int | None = None,
            rule_name: str | None = None,
            rule_code: str | None = None,
        ) -> dict[str, Any]:
            return {
                "ok": False,
                "eligibility_status": status,
                "restriction_reason": reason,
                "next_eligible_at": next_at,
                "rule_id": rule_id,
                "rule_name": rule_name,
                "rule_code": rule_code,
            }

        if is_paused(client):
            return _blocked(PAUSED_REASON)
        if account.provincial_hold:
            return _blocked("Account is on provincial hold")
        status = (account.collection_status or "").strip().lower()
        if status in {"resolved", "closed", "ineligible", "paid"}:
            return _blocked(f"Case status '{account.collection_status}' prevents outreach")
        if channel_norm == "SMS":
            if client is not None and client.channel_sms is False:
                return _blocked("SMS channel is disabled for this client")
            if getattr(account, "sms_opt_out", False):
                return _blocked("Customer opted out of SMS (STOP)")
            phone = (account.phone_mobile or account.phone_work or "").strip()
            if not phone:
                return _blocked("No valid mobile/work phone on file")
            if not normalize_e164(phone):
                return _blocked("Phone number is not a valid E.164 / NANP number")
        else:
            if client is not None and client.channel_email is False:
                return _blocked("Email channel is disabled for this client")
            email = (account.email or "").strip()
            if not email:
                return _blocked("No valid email on file")
            if not _valid_email(email):
                return _blocked("Email address format is invalid")
            if account.email_consent is False:
                return _blocked("Customer has not consented to email")

        window = _evaluate_send_window(client)
        if not window["ok"]:
            return _blocked(
                str(window["restriction_reason"]),
                status=str(window.get("eligibility_status") or "Deferred"),
                next_at=window.get("next_eligible_at"),
            )

        # Same Prevent Communication / frequency path as workflow execution.
        from app.modules.payflow.services.rule_runtime_service import RuleRuntimeService

        runtime = RuleRuntimeService(self.db)
        matched = runtime.first_blocking_action(
            account, channel=channel_norm, for_communication=True
        )
        if matched and matched.get("action") == "Prevent Communication":
            next_at = _next_eligible_after_frequency(self.db, account.id)
            return _blocked(
                f"Prevent Communication — {matched.get('name') or 'governance rule'}",
                next_at=next_at,
                rule_id=matched.get("rule_id"),
                rule_name=matched.get("name"),
                rule_code=matched.get("code"),
            )

        # Jurisdiction compliance rules: asked last, and asked every time (a message
        # scheduled earlier is re-checked here when it is actually sent).
        from app.modules.payflow.services.compliance.evaluation_service import (
            ComplianceEvaluationService,
        )

        verdict = ComplianceEvaluationService(self.db).evaluate_account(
            account,
            channel=channel_norm,
            message_text=message_text,
            record=record_compliance,
            actor_name="PayFlow send gate",
        )
        review_cleared = verdict.decision == "REVIEW_REQUIRED" and compliance_review_approved
        if verdict.decision != "ALLOW" and not review_cleared:
            first = verdict.matches[0] if verdict.matches else {}
            held = _blocked(
                f"Compliance — {verdict.explanation}",
                status={
                    "BLOCK": "Blocked",
                    "RESCHEDULE": "Deferred",
                    "REVIEW_REQUIRED": "Review Required",
                }.get(verdict.decision, "Blocked"),
                next_at=verdict.next_permitted_at,
                rule_name=first.get("name"),
                rule_code=first.get("rule_code"),
            )
            held["compliance"] = verdict.as_dict()
            return held

        return {
            "ok": True,
            "eligibility_status": "Eligible",
            "restriction_reason": None,
            "next_eligible_at": None,
            "rule_id": None,
            "rule_name": None,
            "rule_code": None,
        }

    def _count_contact(
        self,
        account: PayflowAccountModel,
        comm: PayflowCommunicationModel,
        *,
        kind: str,
        at: datetime | None,
    ) -> None:
        """Count this message toward frequency limits, once per message and kind."""
        try:
            from app.modules.payflow.services.compliance.evaluation_service import (
                ComplianceEvaluationService,
            )

            ComplianceEvaluationService(self.db).record_event(
                account,
                channel=comm.channel,
                kind=kind,
                key=f"comm:{comm.id}:{kind}",
                at=at,
                source="communication",
            )
        except Exception:  # noqa: BLE001 - counting must never fail a send
            logger.exception("failed to count contact for communication_id=%s", comm.id)

    def record_blocked_communication(
        self,
        *,
        account: PayflowAccountModel,
        strategy: PayflowStrategyModel | Any | None,
        channel: str,
        purpose: str,
        subject: str | None = None,
        body: str | None = None,
        payment_link: bool = False,
        restriction_reason: str,
        eligibility_status: str = "Blocked",
        rule_id: int | None = None,
        rule_name: str | None = None,
        rule_code: str | None = None,
        next_eligible_at: datetime | None = None,
        client_id: int | None = None,
    ) -> PayflowCommunicationModel:
        now = _utcnow()
        date_bucket, date_label, time_label = _date_meta(now)
        channel_norm = (channel or "Email").strip()
        code = f"COM-{uuid4().hex[:10].upper()}"
        body_lines = (body or "").splitlines()[:40] if body else []
        comm = PayflowCommunicationModel(
            code=code,
            client_id=client_id or account.client_id,
            account_id=account.id,
            channel=channel_norm,
            purpose=purpose or "Payment Reminder",
            status=PayflowCommStatus.SUPPRESSED.value
            if eligibility_status == "Blocked"
            else PayflowCommStatus.FAILED.value,
            workflow_name=strategy.name if strategy else account.current_workflow,
            strategy_id=getattr(strategy, "id", None),
            engagement=None,
            engagement_tracking="not_available" if channel_norm == "SMS" else "available",
            date_bucket=date_bucket,
            date_label=date_label,
            time_label=time_label,
            subject=subject if channel_norm != "SMS" else None,
            body_lines=body_lines,
            payment_link=bool(payment_link),
            why_message="Communication blocked by governance or eligibility checks",
            why_channel=channel_norm,
            why_timing="Evaluated at workflow execution time",
            events=[],
            balance=float(account.outstanding_balance or 0),
            eligibility_status=eligibility_status,
            restriction_reason=restriction_reason,
            rule_id=rule_id,
            rule_name=rule_name,
            rule_code=rule_code,
            next_eligible_at=next_eligible_at,
        )
        self.db.add(comm)
        self.db.flush()
        self._record_event_row(
            comm,
            event_type="governance_blocked",
            detail=restriction_reason,
            label="Governance Check Blocked",
        )
        return comm

    def send_workflow_step(
        self,
        *,
        account: PayflowAccountModel,
        strategy: PayflowStrategyModel | Any,
        channel: str,
        purpose: str,
        subject: str,
        body: str,
        payment_link: str | None = None,
        run_id: int | None = None,
        client_id: int | None = None,
        compliance_review_approved: bool = False,
        tracking: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """`tracking`: what email_tracking.apply_tracking records on the communication (the text
        before customer values were filled in, its workflow step, reminder stage, which of the step's
        texts was sent - "main" or an audience version such as "age_65_plus" - ...)."""
        channel_norm = (channel or "Email").strip()
        purpose_norm = purpose or "Payment Reminder"

        gate = self.evaluate_send_eligibility(
            account,
            channel=channel_norm,
            message_text=f"{subject or ''}\n{body or ''}",
            record_compliance=True,
            compliance_review_approved=compliance_review_approved,
        )
        if not gate.get("ok"):
            blocked = self.record_blocked_communication(
                account=account,
                strategy=strategy,
                channel=channel_norm,
                purpose=purpose_norm,
                subject=subject,
                body=body,
                payment_link=bool(payment_link),
                restriction_reason=str(gate.get("restriction_reason") or "Not eligible"),
                eligibility_status=str(gate.get("eligibility_status") or "Blocked"),
                rule_id=gate.get("rule_id"),
                rule_name=gate.get("rule_name"),
                rule_code=gate.get("rule_code"),
                next_eligible_at=gate.get("next_eligible_at"),
                client_id=client_id,
            )
            return {
                "skipped": "eligibility",
                "channel": channel_norm,
                "status": "blocked",
                "communication_id": blocked.id,
                "code": blocked.code,
                "restriction_reason": blocked.restriction_reason,
                "eligibility_status": gate.get("eligibility_status"),
                "next_eligible_at": gate.get("next_eligible_at"),
                "compliance_decision": (gate.get("compliance") or {}).get("decision"),
            }

        now = _utcnow()
        date_bucket, date_label, time_label = _date_meta(now)
        code = f"COM-{uuid4().hex[:10].upper()}"
        email_provider = active_collection_provider()
        engagement_tracking = (
            "not_available"
            if channel_norm == "SMS" or email_provider in {"smtp", "log"}
            else "available"
        )
        client = account.client
        if client is None and account.client_id:
            client = self.db.get(PayflowClientModel, account.client_id)
        brand_from, brand_name, sender_identity_id, sender_api_key, sender_source = (
            _resolve_collection_from(client, account=account, db=self.db)
        )
        if channel_norm != "SMS" and (
            sender_source == "unresolved"
            or (
                sender_source
                in {"identity", "account_override", "failover_identity"}
                and (not brand_from or not sender_api_key)
            )
        ):
            reason = (
                "No verified client From address / SendGrid API key available for send. "
                "Connect SendGrid, add DNS, and verify a primary From email."
            )
            blocked = self.record_blocked_communication(
                account=account,
                strategy=strategy,
                channel=channel_norm,
                purpose=purpose_norm,
                subject=subject,
                body=body,
                payment_link=bool(payment_link),
                restriction_reason=reason,
                eligibility_status="Blocked",
                client_id=client_id,
            )
            try:
                from app.modules.payflow.services.operational_exception_service import (
                    PayflowOperationalExceptionService,
                )
                from app.shared.enums import PayflowOperationalExceptionType

                PayflowOperationalExceptionService(self.db).raise_exception(
                    exception_type=PayflowOperationalExceptionType.COMMUNICATION_FAILURE.value,
                    reason=reason,
                    client_id=client_id or account.client_id,
                    account_id=account.id,
                    source_entity_type="communication",
                    source_entity_id=blocked.id,
                    severity="High",
                    retriable=True,
                    diagnostic_ref=blocked.code,
                    link=f"/payflow/comms/{blocked.id}",
                    notify=True,
                    commit=False,
                )
            except Exception:  # noqa: BLE001
                logger.exception("failed to raise sender unresolved exception")
            self.db.commit()
            return {
                "skipped": "sender_unresolved",
                "channel": channel_norm,
                "status": "blocked",
                "communication_id": blocked.id,
                "code": blocked.code,
                "restriction_reason": reason,
                "eligibility_status": "Blocked",
            }

        # Prefer client SendGrid when a key was resolved.
        if channel_norm != "SMS" and sender_api_key:
            email_provider = "sendgrid"
            engagement_tracking = "available"
        comm = PayflowCommunicationModel(
            code=code,
            client_id=client_id or account.client_id,
            account_id=account.id,
            channel=channel_norm,
            purpose=purpose_norm,
            status=PayflowCommStatus.PREPARED.value,
            workflow_name=strategy.name,
            strategy_id=getattr(strategy, "id", None),
            engagement=None,
            engagement_tracking=engagement_tracking,
            date_bucket=date_bucket,
            date_label=date_label,
            time_label=time_label,
            subject=subject if channel_norm != "SMS" else None,
            body_lines=body.splitlines()[:40],
            payment_link=bool(payment_link),
            why_message="Workflow communication step",
            why_channel=channel_norm,
            why_timing="Scheduled by workflow worker",
            events=[],
            balance=float(account.outstanding_balance or 0),
            eligibility_status="Eligible",
            provider=(
                "twilio"
                if channel_norm == "SMS"
                else email_provider
            ),
            from_email=brand_from if channel_norm != "SMS" else None,
            from_name=brand_name if channel_norm != "SMS" else None,
            sender_identity_id=sender_identity_id if channel_norm != "SMS" else None,
        )
        self.db.add(comm)
        self.db.flush()
        self._record_event_row(comm, event_type="prepared", label="Communication Prepared")
        if channel_norm != "SMS" and sender_source in {
            "account_override",
            "failover_identity",
        }:
            detail = (
                "Account-level sender override"
                if sender_source == "account_override"
                else "Primary sender unavailable; next eligible sender by priority"
            )
            self._record_event_row(
                comm,
                event_type="from_failover_send",
                label="Sent via failover",
                detail=detail,
                payload={"from_email": brand_from, "source": sender_source},
            )
        try:
            from app.modules.payflow.services.email_tracking import apply_tracking

            apply_tracking(
                self.db,
                comm,
                {
                    "portfolio_id": getattr(account, "portfolio_id", None),
                    "language": (str(getattr(account, "language", None) or "").strip().upper() or None),
                    **(tracking or {}),
                },
            )
        except Exception:  # noqa: BLE001 - tracking never blocks a send
            logger.exception("failed to record tracking for communication_id=%s", comm.id)

        # Opaque tokenized payment URL (reuse Active link; never account_reference).
        action_url: str | None = None
        if payment_link:
            action_url = self._ensure_payment_url(account, communication_id=comm.id)
            if action_url:
                if channel_norm == "SMS":
                    # The worker rendered the account's plain link: make it this message's own.
                    from app.modules.payflow.services.payment_link_service import split_tracked_token

                    plain_url = action_url.rsplit("/", 1)[0] + "/" + split_tracked_token(
                        action_url.rsplit("/", 1)[-1]
                    )[0]
                    if action_url not in (body or "") and plain_url in (body or ""):
                        body = body.replace(plain_url, action_url)
                        comm.body_lines = body.splitlines()[:40]
                    # SMS has no button — keep the raw URL in the message body.
                    if action_url not in (body or ""):
                        body = f"{(body or '').rstrip()}\nPay: {action_url}"
                        comm.body_lines = body.splitlines()[:40]
                else:
                    # Email: CTA button carries the href. Scrub raw /pay/ URLs from
                    # stored preview lines so Message Preview matches the inbox HTML.
                    base = (body or "").rstrip()
                    if not base:
                        base = (
                            f"Hello,\n\nThis is a payment reminder for account "
                            f"{account.account_reference or account.id}.\n\nThank you."
                        )
                    body = scrub_action_urls_from_body(base, action_url) or base
                    comm.body_lines = body.splitlines()[:40]

        # SendGrid requires content value length >= 1; workflow steps with no
        # template/body previously sent "" and failed with content.0.value.
        if channel_norm != "SMS" and not (body or "").strip():
            body = (
                f"Hello,\n\nThis is a payment reminder for account "
                f"{account.account_reference or account.id}.\n\nThank you."
            )
            comm.body_lines = body.splitlines()[:40]

        send_status = "logged"
        recipient = ""
        provider_error: str | None = None
        provider_message_id: str | None = None

        custom_args = {
            "communication_id": str(comm.id),
            "communication_code": code,
        }

        # The last moment at which a person's hold can stop a workflow message.
        if run_id is not None and WorkflowHoldService(self.db).active_hold(account.id):
            raise WorkflowOnHold()

        if channel_norm == "SMS":
            phone = normalize_e164(account.phone_mobile or account.phone_work) or (
                account.phone_mobile or account.phone_work or ""
            ).strip()
            recipient = phone
            sms = send_collection_sms(
                self.db,
                to_phone=phone,
                body=truncate_sms_body(body),
                sms_type="collection_workflow",
                account_id=account.id,
                run_id=run_id,
                client_id=client_id or account.client_id,
                commit=False,
            )
            send_status = sms.status
            provider_message_id = getattr(sms, "provider_id", None)
            account.last_sms_sent_date = now.date()
            if sms.status == "failed":
                provider_error = sms.error or "failed"
        else:
            email = (account.email or "").strip()
            recipient = email
            # Prefer client branding on the wire; fall back to global SENDGRID_/SMTP_FROM.
            rendered_body = body
            if brand_name and "{{brand_name}}" not in body:
                # Already rendered templates may include brand; leave body as-is.
                pass
            from app.modules.payflow.services.email_preference_service import (
                PayflowEmailPreferenceService,
                email_preference_page_url,
                email_unsubscribe_one_click_url,
            )
            from app.modules.payflow.services.replies.addresses import reply_to_for

            pref = PayflowEmailPreferenceService(self.db)
            include_unsub = pref.should_include_email_unsubscribe(account)
            unsub_page = email_preference_page_url(account.id) if include_unsub else None
            unsub_one_click = (
                email_unsubscribe_one_click_url(account.id) if include_unsub else None
            )
            log = send_collection_email(
                self.db,
                to_email=email,
                subject=subject,
                body=rendered_body,
                email_type="collection_workflow",
                action_link=action_url,
                custom_args=custom_args if email_provider == "sendgrid" else None,
                from_email=brand_from,
                from_name=brand_name,
                balance=float(account.outstanding_balance or 0),
                unsubscribe_url=unsub_page,
                list_unsubscribe_url=unsub_one_click,
                api_key=sender_api_key,
                reply_to=reply_to_for(
                    self.db, client=account.client, account=account, communication_id=comm.id
                ),
                commit=False,
            )
            send_status = log.status
            provider_message_id = getattr(log, "provider_message_id", None)
            provider_name = getattr(log, "provider_name", None) or email_provider
            comm.provider = provider_name
            account.last_email_sent_date = now.date()
            if log.status == "failed":
                provider_error = getattr(log, "error", None) or f"{provider_name}_failed"

        account.last_contact_date = now.date()
        comm.provider_message_id = provider_message_id
        comm.recipient = recipient
        comm.provider_error = provider_error
        if send_status in {"queued", "sent", "logged"}:
            # One counted contact attempt per message, keyed by the message itself.
            self._count_contact(account, comm, kind="attempted", at=now)
        if send_status == "queued":
            comm.status = PayflowCommStatus.QUEUED.value
            comm.sent_at = now
            self._record_event_row(
                comm,
                event_type="queued",
                label=f"{channel_norm} Queued",
                detail=f"recipient={recipient}",
            )
        elif send_status in {"sent", "logged"}:
            comm.status = PayflowCommStatus.SENT.value
            comm.sent_at = now
            self._record_event_row(
                comm,
                event_type="sent",
                label=f"{channel_norm} Sent" if send_status == "sent" else f"{channel_norm} Logged",
                detail=f"recipient={recipient}",
            )
        else:
            comm.status = PayflowCommStatus.FAILED.value
            self._record_event_row(
                comm,
                event_type="failed",
                label=f"{channel_norm} Failed",
                detail=provider_error,
            )
            try:
                from app.modules.payflow.services.operational_exception_service import (
                    PayflowOperationalExceptionService,
                )
                from app.shared.enums import PayflowOperationalExceptionType

                PayflowOperationalExceptionService(self.db).raise_exception(
                    exception_type=PayflowOperationalExceptionType.COMMUNICATION_FAILURE.value,
                    reason=provider_error or f"{channel_norm} send failed",
                    client_id=comm.client_id,
                    account_id=comm.account_id,
                    source_entity_type="communication",
                    source_entity_id=comm.id,
                    severity="High",
                    retriable=True,
                    diagnostic_ref=comm.provider_message_id or comm.code,
                    link=f"/payflow/comms/{comm.id}",
                    notify=True,
                    commit=False,
                )
            except Exception:  # noqa: BLE001
                logger.exception("failed to raise communication exception on send")

        return {
            "skipped": None,
            "channel": channel_norm,
            "status": send_status,
            "comm_status": comm.status,
            "recipient": recipient,
            "communication_id": comm.id,
            "provider_error": provider_error,
            "provider_message_id": provider_message_id,
            "code": code,
        }

    def _same_label_within(
        self,
        row: PayflowCommunicationModel,
        *,
        label: str,
        within_seconds: int = 3,
    ) -> bool:
        """Guard only against double-fire of the *same* label (e.g. React remount)."""
        want = label.strip().lower()
        cutoff = _utcnow() - timedelta(seconds=within_seconds)
        for ev in reversed(list(row.events or [])):
            if not isinstance(ev, dict):
                continue
            if str(ev.get("label") or "").strip().lower() != want:
                continue
            raw = ev.get("at")
            if not raw:
                return True
            try:
                when = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
                if when.tzinfo is None:
                    when = when.replace(tzinfo=timezone.utc)
                return when >= cutoff
            except ValueError:
                return True
        return False

    def record_portal_visit(
        self,
        communication_id: int,
        *,
        detail: str = "Customer opened payment portal",
    ) -> None:
        """
        PayFlow app Click — customer hit our /pay portal.

        Separate from Stripe/provider "Payment Link Opened".
        Does NOT touch opens_count (email open = provider open only).
        """
        row = (
            self.db.query(PayflowCommunicationModel)
            .filter(PayflowCommunicationModel.id == communication_id)
            .with_for_update()
            .first()
        )
        if not row:
            return
        # Skip identical Click in the same remount burst (race-safe under row lock).
        if self._same_label_within(row, label="Click", within_seconds=3):
            return
        now = _utcnow()
        row.clicks_count = int(row.clicks_count or 0) + 1
        row.first_clicked_at = row.first_clicked_at or now
        row.last_clicked_at = now
        if row.payment_link:
            self._advance_status(row, PayflowCommStatus.PAYMENT_LINK_CLICKED.value)
        self._record_event_row(
            row,
            event_type="click",
            label="Click",
            detail=detail,
            occurred_at=now,
        )
        try:
            from app.modules.payflow.services.engagement_service import (
                safe_record_engagement_event,
            )

            safe_record_engagement_event(
                self.db,
                account_id=row.account_id,
                client_id=row.client_id,
                event_type="payment_page_opened",
                source="portal",
                dedupe_key=(
                    f"portal:payment_page_opened:comm:{row.id}:"
                    f"{now.strftime('%Y%m%d%H%M%S')}"
                ),
                occurred_at=now,
                communication_id=row.id,
                channel=row.channel,
                detail={"label": detail} if detail else None,
                run_id=row.run_id,
                strategy_id=row.strategy_id,
            )
        except Exception:  # noqa: BLE001
            logger.exception(
                "engagement payment_page_opened failed communication_id=%s", row.id
            )

    def update_status(
        self,
        communication_id: int,
        status: str,
        *,
        event_label: str | None = None,
        commit: bool = True,
    ) -> PayflowCommunicationModel:
        row = self.db.get(PayflowCommunicationModel, communication_id)
        if not row:
            raise NotFoundError("Communication not found")
        previous = row.status
        self._advance_status(row, status)
        self._record_event_row(
            row,
            event_type=status.lower().replace(" ", "_").replace("/", "_"),
            label=event_label or f"Status → {status}",
            detail=f"{previous} → {row.status}",
        )
        if commit:
            self.db.commit()
            self.db.refresh(row)
        else:
            self.db.flush()
        try:
            from app.modules.payflow.services.workflow_execution_service import (
                WorkflowExecutionService,
            )

            WorkflowExecutionService(self.db).on_communication_event(
                communication_id, row.status, commit=commit
            )
        except Exception:  # noqa: BLE001
            logger.exception(
                "workflow advance failed for communication_id=%s", communication_id
            )
        return row

    def react_to_complaint(
        self, account: PayflowAccountModel, row: Any, et: str, *, reference: str | None = None
    ) -> bool:
        """Spam report or unsubscribe at the provider. True: another From address took over.

        ``row``: the email it is about. ``reference`` replaces its id where it has none.
        """
        switched = False
        from app.modules.payflow.services.sender_identity_service import (
            PayflowSenderIdentityService,
        )

        sender_svc = PayflowSenderIdentityService(self.db)
        paid = sender_svc.account_has_successful_payment(account.id)
        # No payment + SendGrid spam/unsub → From failover (keep email_consent).
        # Paid accounts keep today's global stop.
        if not paid and et in {
            "spamreport",
            "spam",
            "unsubscribe",
            "group_unsubscribe",
        }:
            failover = sender_svc.apply_from_failover(
                account=account,
                blocked_identity_id=row.sender_identity_id,
                reason=et,
            )
            if failover.get("failover"):
                switched = True
                row.restriction_reason = (
                    f"From failover after {et} → {failover.get('active_email')}"
                )
                # Do not set email_consent=False — next send uses override From.
                try:
                    from app.modules.payflow.services.engagement_service import (
                        safe_record_engagement_event,
                    )

                    safe_record_engagement_event(
                        self.db,
                        account_id=account.id,
                        client_id=row.client_id,
                        event_type="email_from_failover",
                        source="sendgrid",
                        communication_id=row.id,
                        run_id=row.run_id,
                        dedupe_key=(
                            f"sendgrid:failover:{reference or row.id}:{et}:"
                            f"{failover.get('active_identity_id')}"
                        ),
                        detail={
                            "provider_event": et,
                            "blocked_identity_id": failover.get(
                                "blocked_identity_id"
                            ),
                            "active_identity_id": failover.get(
                                "active_identity_id"
                            ),
                            "active_email": failover.get("active_email"),
                        },
                    )
                except Exception:  # noqa: BLE001
                    logger.exception("email_from_failover engagement failed")
            else:
                # No alternate From — fall back to global unsub.
                account.email_consent = False
                row.restriction_reason = (
                    f"Provider event: {et} (no alternate From)"
                )
                self._record_provider_unsubscribe_event(
                    account, row, source="provider", provider_event=et
                )
        else:
            account.email_consent = False
            self._record_provider_unsubscribe_event(
                account, row, source="provider", provider_event=et
            )
        return switched

    def apply_provider_event(
        self,
        *,
        event_type: str,
        occurred_at: datetime | None = None,
        communication_id: int | None = None,
        communication_code: str | None = None,
        provider_message_id: str | None = None,
        provider_event_id: str | None = None,
        url: str | None = None,
        payload: dict | None = None,
        commit: bool = True,
    ) -> dict[str, Any]:
        row: PayflowCommunicationModel | None = None
        if communication_id:
            row = self.db.get(PayflowCommunicationModel, communication_id)
        if row is None and communication_code:
            row = (
                self.db.query(PayflowCommunicationModel)
                .filter(PayflowCommunicationModel.code == communication_code)
                .first()
            )
        if row is None and provider_message_id:
            row = (
                self.db.query(PayflowCommunicationModel)
                .filter(PayflowCommunicationModel.provider_message_id == provider_message_id)
                .first()
            )
        if row is None:
            return {"matched": False, "reason": "communication_not_found"}

        when = occurred_at or _utcnow()
        et = (event_type or "").lower().strip()
        payment_base = (settings.WORKFLOW_PAYMENT_LINK_BASE or "").rstrip("/")
        # Classify by clicked URL only. Do NOT use row.payment_link — collection emails
        # often include a pay CTA plus other links (e.g. unsubscribe / email-preferences);
        # those must stay email_clicked, not payment_link_clicked.
        url_l = (url or "").lower()
        is_payment_click = bool(url and payment_base and payment_base in url)
        is_unsubscribe_click = bool(
            url_l
            and (
                "email-preferences" in url_l
                or "/unsubscribe" in url_l
                or "list-unsubscribe" in url_l
            )
        )
        from_failover_applied = False

        # Always attach the communication's From so spam/unsub/failover can be audited.
        if row.from_email or row.sender_identity_id:
            base_payload = dict(payload) if isinstance(payload, dict) else {}
            if row.from_email and "from_email" not in base_payload:
                base_payload["from_email"] = row.from_email
            if row.sender_identity_id is not None and "sender_identity_id" not in base_payload:
                base_payload["sender_identity_id"] = row.sender_identity_id
            payload = base_payload or payload

        # Email provider (SendGrid) link click ≠ Stripe payment webhooks.
        # PayFlow app Click = record_portal_visit. Stripe = checkout/PI/refund only.
        event_label = et.replace("_", " ").title()
        event_type_stored = et
        if et in {"click", "clicked"} and is_payment_click:
            event_label = "Email Link Clicked"
            event_type_stored = "email_link_clicked"
        elif et in {"click", "clicked"} and is_unsubscribe_click:
            event_label = "Unsubscribe Link Clicked"
            event_type_stored = "email_unsubscribe_link_clicked"

        recorded = self._record_event_row(
            row,
            event_type=event_type_stored,
            occurred_at=when,
            detail=url,
            provider_event_id=provider_event_id,
            payload=payload,
            label=event_label,
        )
        if not recorded:
            return {"matched": True, "duplicate": True, "communication_id": row.id}

        fail_detail = None
        if isinstance(payload, dict):
            fail_detail = (
                payload.get("ErrorMessage")
                or payload.get("error_message")
                or payload.get("reason")
                or payload.get("ErrorCode")
            )
            if fail_detail is not None:
                fail_detail = str(fail_detail)[:500]

        if et in {"queued", "accepted"}:
            self._advance_status(row, PayflowCommStatus.QUEUED.value)
            row.sent_at = row.sent_at or when
        elif et in {"processed", "sending", "sent"}:
            self._advance_status(row, PayflowCommStatus.SENT.value)
            row.sent_at = row.sent_at or when
        elif et in {"delivered"}:
            self._advance_status(row, PayflowCommStatus.DELIVERED.value)
            row.delivered_at = row.delivered_at or when
            # Providers repeat events: the key makes a second "delivered" a no-op.
            if row.account is not None:
                self._count_contact(row.account, row, kind="completed", at=when)
        elif et in {"open", "opened"}:
            # Email open (provider) only — never from pay-link click / portal.
            row.opens_count = int(row.opens_count or 0) + 1
            if isinstance(payload, dict) and payload.get("sg_machine_open") in (True, "true", "True", 1):
                # An automatic open (mail app pre-load): counted apart, see machine_opens_count.
                row.machine_opens_count = int(row.machine_opens_count or 0) + 1
            row.first_opened_at = row.first_opened_at or when
            row.last_opened_at = when
            self._advance_status(row, PayflowCommStatus.OPENED_READ.value)
        elif et in {"click", "clicked"}:
            # Unique subject analytics use last_clicked_url / payment-link status / clicks_count.
            # Portal visits still own incremental clicks_count; ESP clicks must not double-count it.
            if url:
                row.last_clicked_url = url[:1024]
            if is_payment_click:
                self._advance_status(row, PayflowCommStatus.PAYMENT_LINK_CLICKED.value)
                try:
                    from app.modules.payflow.services.payment_link_service import (
                        PayflowPaymentLinkService,
                    )

                    PayflowPaymentLinkService(self.db).record_click_by_url(url, commit=False)
                except Exception:  # noqa: BLE001
                    logger.exception("payment link click record failed")
            else:
                # Non-pay URL click (unsubscribe, footer, etc.) — not a payment CTA.
                self._advance_status(row, PayflowCommStatus.OPENED_READ.value)
        elif et in {"canceled", "cancelled"}:
            self._advance_status(row, PayflowCommStatus.CANCELLED.value)
            self._append_json_event(row, "Cancelled", fail_detail or "Provider cancelled send")
            row.provider_error = fail_detail or row.provider_error
            row.eligibility_status = "Blocked"
            row.restriction_reason = fail_detail or "Communication cancelled"
        elif et in {
            "bounce",
            "bounced",
            "dropped",
            "failed",
            "undelivered",
        }:
            self._advance_status(row, PayflowCommStatus.FAILED.value)
            row.provider_error = fail_detail or row.provider_error or f"Provider {et}"
            row.restriction_reason = row.restriction_reason or row.provider_error
            try:
                from app.modules.payflow.services.operational_exception_service import (
                    PayflowOperationalExceptionService,
                )
                from app.shared.enums import PayflowOperationalExceptionType

                PayflowOperationalExceptionService(self.db).raise_exception(
                    exception_type=PayflowOperationalExceptionType.COMMUNICATION_FAILURE.value,
                    reason=row.provider_error or f"Communication {et}",
                    client_id=row.client_id,
                    account_id=row.account_id,
                    source_entity_type="communication",
                    source_entity_id=row.id,
                    severity="High",
                    retriable=et in {"undelivered"},
                    diagnostic_ref=row.provider_message_id or row.code,
                    link=f"/payflow/comms/{row.id}",
                    notify=True,
                    commit=False,
                )
            except Exception:  # noqa: BLE001
                logger.exception("failed to raise communication exception")
        elif et in {"spamreport", "spam", "unsubscribe", "group_unsubscribe"}:
            self._advance_status(row, PayflowCommStatus.SUPPRESSED.value)
            row.eligibility_status = "Blocked"
            row.restriction_reason = f"Provider event: {et}"
            if row.account_id:
                account = self.db.get(PayflowAccountModel, row.account_id)
                if account is not None:
                    from_failover_applied = self.react_to_complaint(account, row, et)
        elif et in {"group_resubscribe", "resubscribe"}:
            # SendGrid / ESP resubscribe — restore email consent only (do not change SMS).
            self._append_json_event(row, "Email Resubscribed", f"Provider event: {et}")
            if row.account_id:
                account = self.db.get(PayflowAccountModel, row.account_id)
                if account is not None:
                    account.email_consent = True
                    row.eligibility_status = "Eligible"
                    if row.restriction_reason and "Provider event:" in (row.restriction_reason or ""):
                        row.restriction_reason = None
                    try:
                        from app.modules.payflow.services.email_preference_service import (
                            ACTION_RESUBSCRIBE,
                            PayflowEmailPreferenceService,
                        )

                        PayflowEmailPreferenceService(self.db)._record_event(
                            account,
                            reasons=[],
                            comment=f"Provider event: {et}",
                            source="provider",
                            action=ACTION_RESUBSCRIBE,
                            from_email=row.from_email,
                            sender_identity_id=row.sender_identity_id,
                            communication_id=row.id,
                        )
                    except Exception:  # noqa: BLE001
                        logger.exception(
                            "failed to record provider resubscribe event account_id=%s comm=%s",
                            account.id,
                            row.id,
                        )
        elif et in {"deferred"}:
            self._append_json_event(row, "Delivery Deferred", "Temporary delay from provider")
            row.eligibility_status = "Deferred"
            row.restriction_reason = "Provider deferred delivery"
            row.next_eligible_at = _utcnow() + timedelta(hours=4)

        # Adaptive B1: normalize provider engagement into payflow_engagement_events.
        try:
            from app.modules.payflow.services.engagement_service import (
                map_provider_event_type,
                safe_record_engagement_event,
            )

            mapped = map_provider_event_type(
                provider_event_type=et,
                channel=row.channel,
                is_payment_link_click=bool(
                    et in {"click", "clicked"} and is_payment_click
                ),
            )
            # Failover already recorded email_from_failover — do not also mark unsubscribed.
            if from_failover_applied and mapped == "email_unsubscribed":
                mapped = None
            if mapped and row.account_id:
                machine_open = False
                if isinstance(payload, dict) and payload.get("sg_machine_open") in (
                    True,
                    "true",
                    "True",
                    1,
                ):
                    machine_open = True
                provider_name = (row.provider or "").strip().lower()
                if provider_name in {"twilio", "sms"}:
                    source = "twilio"
                elif provider_name in {"sendgrid", "email"}:
                    source = "sendgrid"
                else:
                    source = "twilio" if (row.channel or "").lower() == "sms" else "sendgrid"
                if provider_event_id:
                    dedupe = f"{source}:{provider_event_id}"
                else:
                    dedupe = (
                        f"{source}:{mapped}:comm:{row.id}:"
                        f"{when.strftime('%Y%m%d%H%M%S')}"
                    )
                detail: dict[str, Any] = {}
                if machine_open:
                    detail["machine_open"] = True
                if url:
                    detail["url"] = url[:1024]
                if et in {"click", "clicked"}:
                    if is_payment_click:
                        detail["link_kind"] = "payment"
                    elif is_unsubscribe_click:
                        detail["link_kind"] = "unsubscribe"
                if fail_detail:
                    detail["provider_error"] = fail_detail
                if et:
                    detail["provider_event"] = et
                safe_record_engagement_event(
                    self.db,
                    account_id=row.account_id,
                    client_id=row.client_id,
                    event_type=mapped,
                    source=source,
                    dedupe_key=dedupe,
                    occurred_at=when,
                    communication_id=row.id,
                    channel=row.channel,
                    detail=detail or None,
                    run_id=row.run_id,
                    strategy_id=row.strategy_id,
                )
        except Exception:  # noqa: BLE001
            logger.exception(
                "engagement event record failed for communication_id=%s", row.id
            )

        if commit:
            self.db.commit()
        else:
            self.db.flush()
        try:
            from app.modules.payflow.services.workflow_execution_service import (
                WorkflowExecutionService,
            )

            WorkflowExecutionService(self.db).on_communication_event(
                row.id, row.status, commit=commit
            )
        except Exception:  # noqa: BLE001
            logger.exception("workflow advance failed for communication_id=%s", row.id)
        return {"matched": True, "duplicate": False, "communication_id": row.id, "status": row.status}

    def mark_payment_event(
        self,
        account_id: int,
        *,
        event: str,
        communication_id: int | None = None,
        detail: str | None = None,
        commit: bool = True,
    ) -> None:
        """
        Attach payment lifecycle to the originating communication.

        Events: initiated | completed | cancelled | failed | expired.
        Prefer explicit communication_id (from payment link). Fallback: latest
        payment-link email/SMS for the account.
        """
        row: PayflowCommunicationModel | None = None
        if communication_id:
            row = self.db.get(PayflowCommunicationModel, communication_id)
            if row and row.account_id != account_id:
                row = None
        if row is None:
            row = (
                self.db.query(PayflowCommunicationModel)
                .filter(
                    PayflowCommunicationModel.account_id == account_id,
                    PayflowCommunicationModel.payment_link.is_(True),
                )
                .order_by(PayflowCommunicationModel.id.desc())
                .first()
            )
        if not row:
            return
        if event == "initiated":
            # Stripe Checkout session created → customer is on checkout.stripe.com.
            # Always record "Stripe Checkout Opened" (user's Stripe-side signal).
            # payment_initiated stays sticky once true (funnel: they did start checkout).
            already = bool(row.payment_initiated)
            row.payment_initiated = True
            if not self._same_label_within(row, label="Stripe Checkout Opened", within_seconds=3):
                self._record_event_row(
                    row,
                    event_type="stripe_checkout_opened",
                    label="Stripe Checkout Opened",
                    detail=detail or "Customer opened Stripe Checkout",
                )
            if already and not detail:
                if commit:
                    self.db.commit()
                else:
                    self.db.flush()
                return
            if not already and not self._same_label_within(
                row, label="Payment Initiated", within_seconds=3
            ):
                # Keep legacy label once for ops that filter on it.
                self._record_event_row(
                    row,
                    event_type="payment_initiated",
                    label="Payment Initiated",
                    detail=detail,
                )
        elif event == "completed":
            if row.payment_completed:
                if commit:
                    self.db.commit()
                else:
                    self.db.flush()
                return
            row.payment_initiated = True
            row.payment_completed = True
            self._record_event_row(row, event_type="payment_completed", label="Payment Completed")
        elif event in {"cancelled", "canceled", "abandoned"}:
            # Account attempt Cancelled — keep payment_initiated sticky; engagement flips.
            if row.payment_completed:
                if commit:
                    self.db.commit()
                else:
                    self.db.flush()
                return
            if not self._same_label_within(row, label="Checkout Cancelled", within_seconds=3):
                self._record_event_row(
                    row,
                    event_type="checkout_cancelled",
                    label="Checkout Cancelled",
                    detail=detail or "Customer left checkout without paying",
                )
        elif event == "failed":
            if row.payment_completed:
                if commit:
                    self.db.commit()
                else:
                    self.db.flush()
                return
            if not self._same_label_within(row, label="Payment Failed", within_seconds=3):
                self._record_event_row(
                    row,
                    event_type="payment_failed",
                    label="Payment Failed",
                    detail=detail or "Payment failed",
                )
        elif event == "expired":
            if row.payment_completed:
                if commit:
                    self.db.commit()
                else:
                    self.db.flush()
                return
            if not self._same_label_within(row, label="Checkout Expired", within_seconds=3):
                self._record_event_row(
                    row,
                    event_type="checkout_expired",
                    label="Checkout Expired",
                    detail=detail or "Stripe Checkout session expired",
                )
        if commit:
            self.db.commit()
        else:
            self.db.flush()

    def mark_sms_opt_out_by_phone(self, from_phone: str, *, commit: bool = True) -> int:
        """Set sms_opt_out on accounts matching inbound From number. Returns count updated."""
        normalized = normalize_e164(from_phone)
        if not normalized:
            return 0
        digits = re.sub(r"\D+", "", normalized)
        candidates = (
            self.db.query(PayflowAccountModel)
            .filter(
                (PayflowAccountModel.phone_mobile.isnot(None))
                | (PayflowAccountModel.phone_work.isnot(None))
            )
            .all()
        )
        updated = 0
        newly_opted: list[PayflowAccountModel] = []
        for account in candidates:
            for raw in (account.phone_mobile, account.phone_work):
                other = normalize_e164(raw)
                other_digits = re.sub(r"\D+", "", other or "") if other else ""
                if other == normalized or (other_digits and other_digits == digits):
                    if not account.sms_opt_out:
                        account.sms_opt_out = True
                        updated += 1
                        newly_opted.append(account)
                    break
        if newly_opted:
            try:
                from app.modules.payflow.services.engagement_service import (
                    safe_record_engagement_event,
                )

                now = _utcnow()
                for account in newly_opted:
                    safe_record_engagement_event(
                        self.db,
                        account_id=account.id,
                        client_id=account.client_id,
                        event_type="sms_opted_out",
                        source="twilio",
                        dedupe_key=(
                            f"twilio:sms_opted_out:account:{account.id}:"
                            f"{now.strftime('%Y%m%d%H%M%S')}"
                        ),
                        occurred_at=now,
                        channel="SMS",
                        detail={"from_phone_digits": digits[-4:] if digits else None},
                    )
            except Exception:  # noqa: BLE001
                logger.exception("engagement sms_opted_out failed")
        if commit:
            self.db.commit()
        else:
            self.db.flush()
        return updated

    def send_manual_sms(
        self,
        user: UserModel,
        account: PayflowAccountModel,
        *,
        body: str,
        purpose: str = "Payment Reminder",
        include_payment_link: bool = False,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Authorized manual SMS — same eligibility gates as workflow send."""
        if not self.access.is_operations_admin(user) and not self.access.can(
            user, "send_communications", account.client_id
        ):
            raise ForbiddenError("Send Communications permission required")
        self._assert_view(user, account.client_id)
        self.access.assert_account_in_scope(user, account)

        purpose_norm = (purpose or "Payment Reminder").strip()
        if idempotency_key:
            existing = (
                self.db.query(PayflowCommunicationModel)
                .filter(
                    PayflowCommunicationModel.account_id == account.id,
                    PayflowCommunicationModel.channel == "SMS",
                    PayflowCommunicationModel.why_timing == f"manual:{idempotency_key}",
                )
                .first()
            )
            if existing:
                return {
                    "skipped": "idempotent",
                    "communication_id": existing.id,
                    "code": existing.code,
                    "comm_status": existing.status,
                }

        recent = (
            self.db.query(PayflowCommunicationModel)
            .filter(
                PayflowCommunicationModel.account_id == account.id,
                PayflowCommunicationModel.channel == "SMS",
                PayflowCommunicationModel.purpose == purpose_norm,
                PayflowCommunicationModel.status.in_(
                    [
                        PayflowCommStatus.QUEUED.value,
                        PayflowCommStatus.SENT.value,
                        PayflowCommStatus.PREPARED.value,
                    ]
                ),
                PayflowCommunicationModel.created_at >= _utcnow() - timedelta(minutes=5),
            )
            .order_by(PayflowCommunicationModel.id.desc())
            .first()
        )
        if recent and not idempotency_key:
            return {
                "skipped": "duplicate_window",
                "communication_id": recent.id,
                "code": recent.code,
                "comm_status": recent.status,
                "restriction_reason": "An SMS for this purpose was already sent in the last 5 minutes",
            }

        # Truthy flag → send_workflow_step ensures a secure Active tokenized link.
        payment_url = "1" if include_payment_link else None

        strategy = SimpleNamespace(name="Manual SMS")

        result = self.send_workflow_step(
            account=account,
            strategy=strategy,  # type: ignore[arg-type]
            channel="SMS",
            purpose=purpose_norm,
            subject="",
            body=body,
            payment_link=payment_url,
            run_id=None,
            client_id=account.client_id,
        )
        if result.get("communication_id"):
            row = self.db.get(PayflowCommunicationModel, result["communication_id"])
            if row:
                row.why_message = "Authorized manual SMS"
                row.why_timing = (
                    f"manual:{idempotency_key}" if idempotency_key else "Manual send by authorized user"
                )
                row.workflow_name = "Manual SMS"
                if result.get("skipped") == "eligibility":
                    pass
                else:
                    self.db.flush()
        self.db.commit()
        self._notify_manual_comm_sent(account, result, channel="SMS")
        return result

    def send_manual_email(
        self,
        user: UserModel,
        account: PayflowAccountModel,
        *,
        subject: str,
        body: str,
        purpose: str = "Payment Reminder",
        include_payment_link: bool = False,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Authorized manual email — same eligibility gates as workflow send."""
        if not self.access.is_operations_admin(user) and not self.access.can(
            user, "send_communications", account.client_id
        ):
            raise ForbiddenError("Send Communications permission required")
        self._assert_view(user, account.client_id)
        self.access.assert_account_in_scope(user, account)

        purpose_norm = (purpose or "Payment Reminder").strip()
        subject_norm = (subject or "Payment reminder").strip()[:500]
        if idempotency_key:
            existing = (
                self.db.query(PayflowCommunicationModel)
                .filter(
                    PayflowCommunicationModel.account_id == account.id,
                    PayflowCommunicationModel.channel == "Email",
                    PayflowCommunicationModel.why_timing == f"manual:{idempotency_key}",
                )
                .first()
            )
            if existing:
                return {
                    "skipped": "idempotent",
                    "communication_id": existing.id,
                    "code": existing.code,
                    "comm_status": existing.status,
                }

        recent = (
            self.db.query(PayflowCommunicationModel)
            .filter(
                PayflowCommunicationModel.account_id == account.id,
                PayflowCommunicationModel.channel == "Email",
                PayflowCommunicationModel.purpose == purpose_norm,
                PayflowCommunicationModel.status.in_(
                    [
                        PayflowCommStatus.QUEUED.value,
                        PayflowCommStatus.SENT.value,
                        PayflowCommStatus.PREPARED.value,
                        PayflowCommStatus.DELIVERED.value,
                    ]
                ),
                PayflowCommunicationModel.created_at >= _utcnow() - timedelta(minutes=5),
            )
            .order_by(PayflowCommunicationModel.id.desc())
            .first()
        )
        if recent and not idempotency_key:
            return {
                "skipped": "duplicate_window",
                "communication_id": recent.id,
                "code": recent.code,
                "comm_status": recent.status,
                "restriction_reason": "An email for this purpose was already sent in the last 5 minutes",
            }

        payment_url = "1" if include_payment_link else None
        strategy = SimpleNamespace(name="Manual Email")
        result = self.send_workflow_step(
            account=account,
            strategy=strategy,  # type: ignore[arg-type]
            channel="Email",
            purpose=purpose_norm,
            subject=subject_norm,
            body=body,
            payment_link=payment_url,
            run_id=None,
            client_id=account.client_id,
            tracking={"is_manual": True},
        )
        if result.get("communication_id"):
            row = self.db.get(PayflowCommunicationModel, result["communication_id"])
            if row:
                row.why_message = "Authorized manual email"
                row.why_timing = (
                    f"manual:{idempotency_key}" if idempotency_key else "Manual send by authorized user"
                )
                row.workflow_name = "Manual Email"
                self.db.flush()
        self.db.commit()
        self._notify_manual_comm_sent(account, result, channel="Email")
        return result

    def _notify_manual_comm_sent(
        self, account: PayflowAccountModel, result: dict[str, Any], *, channel: str
    ) -> None:
        if result.get("skipped") or result.get("status") in {"blocked", "failed"}:
            return
        if not result.get("communication_id"):
            return
        try:
            from app.modules.payflow.services.notification_service import (
                PayflowNotificationService,
            )

            PayflowNotificationService(self.db).notify_comm_sent(
                client_id=account.client_id,
                account_id=account.id,
                customer_name=account.customer_name or "Customer",
                account_reference=account.account_reference or str(account.id),
                channel=channel,
                recipient=result.get("recipient"),
                communication_id=result.get("communication_id"),
                communication_code=result.get("code"),
            )
        except Exception:  # noqa: BLE001
            logger.exception("manual %s sent notify failed account_id=%s", channel, account.id)

    def resend_failed_communication(
        self,
        user: UserModel,
        communication_id: int,
        *,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Safe retry for a Failed email/SMS — creates a new send; never duplicates a non-failed row."""
        row = (
            self.db.query(PayflowCommunicationModel)
            .options(
                joinedload(PayflowCommunicationModel.account).joinedload(PayflowAccountModel.client),
                joinedload(PayflowCommunicationModel.client),
            )
            .filter(PayflowCommunicationModel.id == communication_id)
            .first()
        )
        if not row:
            raise NotFoundError("Communication not found")
        self._assert_view(user, row.client_id)
        if not self.access.is_operations_admin(user) and not self.access.can(
            user, "send_communications", row.client_id
        ):
            raise ForbiddenError("Send Communications permission required")
        self.access.assert_record_in_scope(
            user, row.client_id, row.account_id, "Communication not found"
        )
        if row.status != PayflowCommStatus.FAILED.value:
            raise ValidationAppError("Only failed communications can be resent")
        account = row.account
        if not account:
            raise NotFoundError("Account not found for communication")
        if row.strategy_id is not None and WorkflowHoldService(self.db).active_hold(account.id):
            raise ValidationAppError(
                "This account's workflow is on hold. Resume it before resending a workflow message."
            )

        body = "\n".join(row.body_lines or []) or "Payment reminder"
        key = idempotency_key or f"resend-{row.id}"
        if row.channel == "SMS":
            return self.send_manual_sms(
                user,
                account,
                body=body,
                purpose=row.purpose or "Payment Reminder",
                include_payment_link=bool(row.payment_link),
                idempotency_key=key,
            )
        return self.send_manual_email(
            user,
            account,
            subject=row.subject or "Payment reminder",
            body=body,
            purpose=row.purpose or "Payment Reminder",
            include_payment_link=bool(row.payment_link),
            idempotency_key=key,
        )

    def case_eligibility_snapshot(self, user: UserModel, account: PayflowAccountModel) -> dict[str, Any]:
        self._assert_view(user, account.client_id)
        self.access.assert_account_in_scope(user, account)
        email_gate = self.evaluate_send_eligibility(account, channel="Email")
        sms_gate = self.evaluate_send_eligibility(account, channel="SMS")
        latest_blocked = (
            self.db.query(PayflowCommunicationModel)
            .filter(
                PayflowCommunicationModel.account_id == account.id,
                PayflowCommunicationModel.eligibility_status.in_(["Blocked", "Deferred", "Failed"]),
            )
            .order_by(PayflowCommunicationModel.id.desc())
            .first()
        )
        can_view_rule = False
        if latest_blocked and latest_blocked.rule_id:
            can_view_rule = self.access.is_operations_admin(user) or self.access.can(
                user, "view_rules", account.client_id
            )
        return {
            "email": email_gate,
            "sms": sms_gate,
            "latest_restriction_reason": latest_blocked.restriction_reason if latest_blocked else None,
            "latest_eligibility_status": latest_blocked.eligibility_status if latest_blocked else None,
            "next_eligible_at": latest_blocked.next_eligible_at if latest_blocked else None,
            "rule_id": latest_blocked.rule_id if latest_blocked and can_view_rule else None,
            "rule_name": latest_blocked.rule_name if latest_blocked and can_view_rule else None,
            "rule_code": latest_blocked.rule_code if latest_blocked and can_view_rule else None,
            "can_view_rule": can_view_rule,
            "communication_id": latest_blocked.id if latest_blocked else None,
        }

    def _empty(self) -> dict[str, Any]:
        return {
            "communications": [],
            "summary": {
                "sent_today": 0,
                "delivered": 0,
                "engaged": 0,
                "clicks": 0,
                "failed": 0,
            },
            "drop_off": {seg: 0 for seg in DROP_OFF_SEGMENTS},
            "statuses": [s.value for s in PayflowCommStatus],
            "channels": [c.value for c in PayflowCommChannel if c != PayflowCommChannel.WHATSAPP],
            "purposes": [p.value for p in PayflowCommPurpose],
            "workflows": [],
            "senders": [],
            "drop_off_segments": DROP_OFF_SEGMENTS,
            "total": 0,
            "limit": 100,
            "offset": 0,
        }
