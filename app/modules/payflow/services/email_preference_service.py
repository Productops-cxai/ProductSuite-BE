"""Customer email preference (unsubscribe / resubscribe) — signed tokens, no login.

Token is HMAC over account_id (JWT_SECRET). Used in collection email footers and
List-Unsubscribe one-click. Does not affect SMS opt-out or payment links.

Unsubscribe footer + reason options are default off; both require Allow Unsubscribe
Option Active and selected for the client. One-click and POSTs without a body
still work when a link was issued.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
from datetime import datetime
from typing import Any

from sqlalchemy import func, or_
from sqlalchemy.orm import Session, joinedload

from app.core.config import settings
from app.core.exceptions import ForbiddenError, NotFoundError, ValidationAppError
from app.core.request_context import get_frontend_url
from app.infrastructure.database.models import (
    PayflowAccountModel,
    PayflowClientModel,
    PayflowCommunicationModel,
    PayflowEmailUnsubscribeEventModel,
    UserModel,
)
from app.modules.payflow.services.access_context_service import AccessContextService

logger = logging.getLogger("app.comms.email_pref")

_TOKEN_PREFIX = "ep1"

ACTION_UNSUBSCRIBE = "unsubscribe"
ACTION_RESUBSCRIBE = "resubscribe"

# Catalog for the preference-page checklist (codes stored on the event).
EMAIL_UNSUBSCRIBE_REASONS: list[dict[str, str]] = [
    {"code": "too_many", "label": "Too many emails / contacting too often"},
    {"code": "prefer_other_channel", "label": "Prefer a different channel (SMS, phone, or mail)"},
    {"code": "already_paid", "label": "Already paid or arranged a plan"},
    {"code": "wrong_person", "label": "Not the right person / wrong contact"},
    {"code": "dispute", "label": "Dispute this debt / don't believe I owe this"},
    {"code": "attorney", "label": "Working with an attorney or agency"},
    {"code": "not_helpful", "label": "Content not helpful or relevant"},
    {"code": "prefer_no_email", "label": "Prefer not to receive collection emails"},
    {"code": "other", "label": "Other"},
]

# Selecting any of these flags the unsubscribe for Operations review (does not delay opt-out).
UNSUBSCRIBE_REVIEW_REASON_CODES = frozenset(
    {
        "already_paid",
        "wrong_person",
        "dispute",
        "attorney",
    }
)

_REASON_CODES = {r["code"] for r in EMAIL_UNSUBSCRIBE_REASONS}
_REASON_LABELS = {r["code"]: r["label"] for r in EMAIL_UNSUBSCRIBE_REASONS}

INCLUDE_UNSUBSCRIBE_ACTION = "Include Unsubscribe Option"
ALLOW_UNSUBSCRIBE_RULE_CODE = "allow-unsubscribe-option"


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _b64url_decode(text: str) -> bytes:
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode((text + pad).encode("ascii"))


def make_email_preference_token(account_id: int) -> str:
    """Opaque URL-safe token bound to account_id."""
    aid = int(account_id)
    secret = (settings.JWT_SECRET or "").encode("utf-8")
    sig = hmac.new(secret, f"email_pref:{aid}".encode("utf-8"), hashlib.sha256).hexdigest()[:32]
    raw = f"{_TOKEN_PREFIX}.{aid}.{sig}".encode("utf-8")
    return _b64url(raw)


def parse_email_preference_token(token: str) -> int | None:
    try:
        raw = _b64url_decode((token or "").strip()).decode("utf-8")
        prefix, aid_s, sig = raw.split(".", 2)
    except Exception:  # noqa: BLE001
        return None
    if prefix != _TOKEN_PREFIX:
        return None
    try:
        aid = int(aid_s)
    except ValueError:
        return None
    secret = (settings.JWT_SECRET or "").encode("utf-8")
    expected = hmac.new(
        secret, f"email_pref:{aid}".encode("utf-8"), hashlib.sha256
    ).hexdigest()[:32]
    if not hmac.compare_digest(expected, sig):
        return None
    return aid


def email_preference_page_url(account_id: int) -> str:
    """Customer-facing page (confirm unsubscribe / resubscribe)."""
    token = make_email_preference_token(account_id)
    return f"{get_frontend_url()}/email-preferences/{token}"


def email_unsubscribe_one_click_url(account_id: int) -> str:
    """HTTPS endpoint for List-Unsubscribe / RFC 8058 one-click POST."""
    token = make_email_preference_token(account_id)
    public = (settings.PUBLIC_API_BASE or "").strip().rstrip("/")
    if public:
        return f"{public}/payflow/public/email-preferences/{token}/unsubscribe"
    return f"{get_frontend_url()}/api/payflow/public/email-preferences/{token}/unsubscribe"


def _mask_email(email: str | None) -> str | None:
    text = (email or "").strip()
    if not text or "@" not in text:
        return None
    local, _, domain = text.partition("@")
    if len(local) <= 2:
        masked_local = (local[:1] + "*") if local else "*"
    else:
        masked_local = local[0] + ("*" * min(6, len(local) - 2)) + local[-1]
    return f"{masked_local}@{domain}"


def reason_labels(codes: list[str] | None) -> list[str]:
    out: list[str] = []
    for code in codes or []:
        label = _REASON_LABELS.get(str(code))
        if label:
            out.append(label)
        elif code:
            out.append(str(code))
    return out


class PayflowEmailPreferenceService:
    def __init__(self, db: Session):
        self.db = db
        self.access = AccessContextService(db)

    def _load_account(self, account_id: int) -> PayflowAccountModel:
        row = (
            self.db.query(PayflowAccountModel)
            .options(joinedload(PayflowAccountModel.client))
            .filter(PayflowAccountModel.id == account_id)
            .first()
        )
        if not row:
            raise NotFoundError("Account not found")
        return row

    def _brand_name(self, account: PayflowAccountModel) -> str:
        client = account.client
        if client is None:
            return (settings.SENDGRID_FROM_NAME or "PayFlow").strip()
        return (
            (client.brand_name or "").strip()
            or (client.sender_name or "").strip()
            or (client.name or "").strip()
            or (settings.SENDGRID_FROM_NAME or "PayFlow").strip()
        )

    def client_has_unsubscribe_option(self, account: PayflowAccountModel) -> bool:
        """True when Allow Unsubscribe Option is Active and selected for this client."""
        from app.modules.payflow.services.rule_runtime_service import RuleRuntimeService

        matched = RuleRuntimeService(self.db).evaluate(
            account, channel="Email", for_communication=True
        )
        return any(m.get("action") == INCLUDE_UNSUBSCRIBE_ACTION for m in matched)

    def should_include_email_unsubscribe(self, account: PayflowAccountModel) -> bool:
        """Whether collection emails should carry unsubscribe links.

        Default off. Only when Allow Unsubscribe Option is Active and selected
        for this account's client (AI & Governance) — same gate as reason options.
        """
        return self.client_has_unsubscribe_option(account)

    @staticmethod
    def _event_action(event: PayflowEmailUnsubscribeEventModel | None) -> str:
        if event is None:
            return ACTION_UNSUBSCRIBE
        raw = (getattr(event, "action", None) or "").strip().lower()
        return ACTION_RESUBSCRIBE if raw == ACTION_RESUBSCRIBE else ACTION_UNSUBSCRIBE

    def _latest_event(
        self,
        account_id: int,
        *,
        action: str = ACTION_UNSUBSCRIBE,
    ) -> PayflowEmailUnsubscribeEventModel | None:
        q = self.db.query(PayflowEmailUnsubscribeEventModel).filter(
            PayflowEmailUnsubscribeEventModel.account_id == account_id
        )
        if action == ACTION_RESUBSCRIBE:
            q = q.filter(PayflowEmailUnsubscribeEventModel.action == ACTION_RESUBSCRIBE)
        else:
            # Legacy rows have null action and mean unsubscribe.
            q = q.filter(
                or_(
                    PayflowEmailUnsubscribeEventModel.action.is_(None),
                    PayflowEmailUnsubscribeEventModel.action == ACTION_UNSUBSCRIBE,
                )
            )
        return q.order_by(PayflowEmailUnsubscribeEventModel.id.desc()).first()

    def _latest_send_from(
        self, account_id: int
    ) -> tuple[str | None, int | None, int | None]:
        """Best-effort From from the newest email communication for this account."""
        row = (
            self.db.query(PayflowCommunicationModel)
            .filter(
                PayflowCommunicationModel.account_id == account_id,
                PayflowCommunicationModel.channel == "Email",
            )
            .order_by(PayflowCommunicationModel.id.desc())
            .first()
        )
        if row is None:
            return None, None, None
        return row.from_email, row.sender_identity_id, row.id

    def _serialize_event(self, event: PayflowEmailUnsubscribeEventModel | None) -> dict[str, Any] | None:
        if event is None:
            return None
        codes = [str(c) for c in (event.reasons or []) if c]
        from_email = getattr(event, "from_email", None)
        action = self._event_action(event)
        stamp = event.created_at.isoformat() if event.created_at else None
        return {
            "id": event.id,
            "action": action,
            "reasons": codes,
            "reason_labels": reason_labels(codes),
            "comment": event.comment,
            "source": event.source,
            "review_required": bool(getattr(event, "review_required", False)),
            # Keep unsubscribed_at for older clients; also expose occurred_at / resubscribed_at.
            "unsubscribed_at": stamp if action == ACTION_UNSUBSCRIBE else None,
            "resubscribed_at": stamp if action == ACTION_RESUBSCRIBE else None,
            "occurred_at": stamp,
            "from_email": from_email,
            "sender_email": from_email,
            "sender_identity_id": getattr(event, "sender_identity_id", None),
            "communication_id": getattr(event, "communication_id", None),
        }

    @staticmethod
    def _review_required_for(reasons: list[str] | None) -> bool:
        return bool(UNSUBSCRIBE_REVIEW_REASON_CODES.intersection(reasons or []))

    def _serialize_public(self, account: PayflowAccountModel) -> dict[str, Any]:
        consented = account.email_consent is not False
        collect = self.client_has_unsubscribe_option(account)
        latest_unsub = (
            self._latest_event(account.id, action=ACTION_UNSUBSCRIBE) if not consented else None
        )
        latest_resub = (
            self._latest_event(account.id, action=ACTION_RESUBSCRIBE) if consented else None
        )
        return {
            "account_reference": account.account_reference or str(account.id),
            "brand_name": self._brand_name(account),
            "email_masked": _mask_email(account.email),
            "subscribed": consented,
            "email_consent": account.email_consent,
            # Additive fields — old clients ignore them.
            "unsubscribe_option_enabled": collect,
            "collect_reasons": collect,
            "reason_options": list(EMAIL_UNSUBSCRIBE_REASONS) if collect else [],
            "last_unsubscribe": self._serialize_event(latest_unsub),
            "last_resubscribe": self._serialize_event(latest_resub),
        }

    def resolve_public(self, token: str) -> dict[str, Any]:
        account_id = parse_email_preference_token(token)
        if account_id is None:
            raise NotFoundError("Invalid or expired preference link")
        return self._serialize_public(self._load_account(account_id))

    def _normalize_reasons(self, reasons: list[str] | None) -> list[str]:
        if not reasons:
            return []
        cleaned: list[str] = []
        for raw in reasons:
            code = str(raw or "").strip()
            if not code:
                continue
            if code not in _REASON_CODES:
                raise ValidationAppError(f"Unknown unsubscribe reason: {code}")
            if code not in cleaned:
                cleaned.append(code)
        return cleaned

    def _record_event(
        self,
        account: PayflowAccountModel,
        *,
        reasons: list[str] | None,
        comment: str | None,
        source: str,
        action: str = ACTION_UNSUBSCRIBE,
        from_email: str | None = None,
        sender_identity_id: int | None = None,
        communication_id: int | None = None,
    ) -> PayflowEmailUnsubscribeEventModel:
        text = (comment or "").strip() or None
        if text and len(text) > 2000:
            raise ValidationAppError("Comment must be at most 2000 characters")
        resolved_action = (
            ACTION_RESUBSCRIBE
            if (action or "").strip().lower() == ACTION_RESUBSCRIBE
            else ACTION_UNSUBSCRIBE
        )
        reason_list = [] if resolved_action == ACTION_RESUBSCRIBE else list(reasons or [])
        resolved_from = (from_email or "").strip() or None
        resolved_identity = sender_identity_id
        resolved_comm = communication_id
        if resolved_from is None and resolved_identity is None and resolved_comm is None:
            resolved_from, resolved_identity, resolved_comm = self._latest_send_from(account.id)
        event = PayflowEmailUnsubscribeEventModel(
            account_id=account.id,
            client_id=account.client_id,
            action=resolved_action,
            reasons=reason_list,
            comment=text,
            source=source,
            review_required=(
                False
                if resolved_action == ACTION_RESUBSCRIBE
                else self._review_required_for(reason_list)
            ),
            account_reference=account.account_reference or str(account.id),
            customer_name=(account.customer_name or "").strip() or None,
            email_masked=_mask_email(account.email),
            from_email=resolved_from,
            sender_identity_id=resolved_identity,
            communication_id=resolved_comm,
        )
        self.db.add(event)
        self.db.flush()
        return event

    def _notify_unsubscribed(
        self,
        account: PayflowAccountModel,
        event: PayflowEmailUnsubscribeEventModel,
    ) -> None:
        """Staff inbox alert for a new opt-out (never raises into preference paths)."""
        if self._event_action(event) != ACTION_UNSUBSCRIBE:
            return
        try:
            from app.modules.payflow.services.notification_service import (
                PayflowNotificationService,
            )

            reasons = list(event.reasons or [])
            PayflowNotificationService(self.db).notify_email_unsubscribed(
                client_id=account.client_id,
                account_id=account.id,
                customer_name=account.customer_name or event.customer_name or "Customer",
                account_reference=account.account_reference
                or event.account_reference
                or str(account.id),
                event_id=event.id,
                customer_email=account.email,
                source=event.source,
                reason_labels=[_REASON_LABELS.get(code, code) for code in reasons],
                review_required=bool(event.review_required),
                send_mail=False,
            )
        except Exception:  # noqa: BLE001
            logger.exception(
                "email unsubscribe notify failed account_id=%s event_id=%s",
                account.id,
                getattr(event, "id", None),
            )

    def unsubscribe_public(
        self,
        token: str,
        *,
        reasons: list[str] | None = None,
        comment: str | None = None,
        source: str | None = None,
        commit: bool = True,
    ) -> dict[str, Any]:
        account_id = parse_email_preference_token(token)
        if account_id is None:
            raise NotFoundError("Invalid or expired preference link")
        account = self._load_account(account_id)
        cleaned = self._normalize_reasons(reasons)
        text = (comment or "").strip() or None
        # Reasons + comment are always optional (journey: confirm unsubscribe without them).
        resolved_source = (source or "").strip() or (
            "one_click" if not cleaned and not text else "preference_page"
        )

        if account.email_consent is not False:
            account.email_consent = False
            logger.info("email unsubscribed account_id=%s source=%s", account.id, resolved_source)
        # Always record an event so staff have a trail (including one-click).
        pref_event = self._record_event(
            account,
            reasons=cleaned or (["prefer_no_email"] if resolved_source == "one_click" else []),
            comment=text,
            source=resolved_source,
        )
        try:
            from app.modules.payflow.services.engagement_service import (
                safe_record_engagement_event,
            )

            safe_record_engagement_event(
                self.db,
                account_id=account.id,
                client_id=account.client_id,
                event_type="email_unsubscribed",
                source="unsubscribe",
                dedupe_key=f"unsubscribe:email:account:{account.id}:pref:{pref_event.id}",
                channel="Email",
                detail={
                    "preference_source": resolved_source,
                    "reasons": cleaned or None,
                },
            )
        except Exception:  # noqa: BLE001
            logger.exception(
                "engagement email_unsubscribed failed account_id=%s", account.id
            )
        self._notify_unsubscribed(account, pref_event)
        if commit:
            self.db.commit()
        else:
            self.db.flush()
        return self._serialize_public(account)

    def resubscribe_public(self, token: str, *, commit: bool = True) -> dict[str, Any]:
        account_id = parse_email_preference_token(token)
        if account_id is None:
            raise NotFoundError("Invalid or expired preference link")
        account = self._load_account(account_id)
        if account.email_consent is not True:
            account.email_consent = True
            logger.info("email resubscribed account_id=%s", account.id)
        # Always record an event so staff can prove the customer clicked Subscribe again.
        pref_event = self._record_event(
            account,
            reasons=[],
            comment=None,
            source="preference_page",
            action=ACTION_RESUBSCRIBE,
        )
        try:
            from app.modules.payflow.services.engagement_service import (
                safe_record_engagement_event,
            )

            safe_record_engagement_event(
                self.db,
                account_id=account.id,
                client_id=account.client_id,
                event_type="email_resubscribed",
                source="resubscribe",
                dedupe_key=f"resubscribe:email:account:{account.id}:pref:{pref_event.id}",
                channel="Email",
                detail={"preference_source": "preference_page"},
            )
        except Exception:  # noqa: BLE001
            logger.exception(
                "engagement email_resubscribed failed account_id=%s", account.id
            )
        if commit:
            self.db.commit()
        else:
            self.db.flush()
        return self._serialize_public(account)

    def set_email_consent(
        self,
        user: UserModel,
        account_id: int,
        *,
        email_consent: bool,
        reasons: list[str] | None = None,
        comment: str | None = None,
        commit: bool = True,
    ) -> dict[str, Any]:
        """Ops toggle — requires send_communications (or operations admin)."""
        account = self._load_account(account_id)
        if not self.access.is_operations_admin(user):
            if not self.access.can_see_client(user, account.client_id):
                raise ForbiddenError("Account access denied")
            if not self.access.can(user, "send_communications", account.client_id):
                raise ForbiddenError("Send Communications permission required")
            self.access.assert_account_in_scope(user, account)
        if not isinstance(email_consent, bool):
            raise ValidationAppError("email_consent must be true or false")
        previous = account.email_consent
        account.email_consent = email_consent
        if email_consent is False and previous is not False:
            cleaned = self._normalize_reasons(reasons)
            pref_event = self._record_event(
                account,
                reasons=cleaned,
                comment=comment,
                source="staff",
                action=ACTION_UNSUBSCRIBE,
            )
            try:
                from app.modules.payflow.services.engagement_service import (
                    safe_record_engagement_event,
                )

                safe_record_engagement_event(
                    self.db,
                    account_id=account.id,
                    client_id=account.client_id,
                    event_type="email_unsubscribed",
                    source="unsubscribe",
                    dedupe_key=f"unsubscribe:email:account:{account.id}:pref:{pref_event.id}",
                    channel="Email",
                    detail={
                        "preference_source": "staff",
                        "reasons": cleaned or None,
                        "by_user_id": str(user.id),
                    },
                )
            except Exception:  # noqa: BLE001
                logger.exception(
                    "engagement email_unsubscribed failed account_id=%s", account.id
                )
            self._notify_unsubscribed(account, pref_event)
        elif email_consent is True and previous is not True:
            text = (comment or "").strip() or None
            if text and len(text) > 2000:
                raise ValidationAppError("Comment must be at most 2000 characters")
            pref_event = self._record_event(
                account,
                reasons=[],
                comment=text,
                source="staff",
                action=ACTION_RESUBSCRIBE,
            )
            logger.info("email resubscribed account_id=%s source=staff", account.id)
            try:
                from app.modules.payflow.services.engagement_service import (
                    safe_record_engagement_event,
                )

                safe_record_engagement_event(
                    self.db,
                    account_id=account.id,
                    client_id=account.client_id,
                    event_type="email_resubscribed",
                    source="resubscribe",
                    dedupe_key=f"resubscribe:email:account:{account.id}:pref:{pref_event.id}",
                    channel="Email",
                    detail={
                        "preference_source": "staff",
                        "by_user_id": str(user.id),
                    },
                )
            except Exception:  # noqa: BLE001
                logger.exception(
                    "engagement email_resubscribed failed account_id=%s", account.id
                )
        if commit:
            self.db.commit()
        else:
            self.db.flush()
        from app.modules.payflow.services.account_service import PayflowAccountService

        return PayflowAccountService(self.db).get_account(user, account_id)

    def preference_summary_for_account(
        self, user: UserModel, account_id: int
    ) -> dict[str, Any]:
        """Latest unsubscribe + resubscribe events for case detail."""
        account = self._load_account(account_id)
        if not self.access.is_operations_admin(user):
            if not self.access.can_see_client(user, account.client_id):
                raise ForbiddenError("Account access denied")
            if not self.access.can(user, "view_communications", account.client_id):
                raise ForbiddenError("View Communications permission required")
            self.access.assert_account_in_scope(user, account)
        return {
            "last_unsubscribe": self._serialize_event(
                self._latest_event(account_id, action=ACTION_UNSUBSCRIBE)
            ),
            "last_resubscribe": self._serialize_event(
                self._latest_event(account_id, action=ACTION_RESUBSCRIBE)
            ),
        }

    def latest_for_account(self, user: UserModel, account_id: int) -> dict[str, Any] | None:
        return self.preference_summary_for_account(user, account_id)["last_unsubscribe"]

    def list_unsubscribes(
        self,
        user: UserModel,
        *,
        client_id: int | None = None,
        search: str | None = None,
        date_from: datetime | None = None,
        date_to: datetime | None = None,
        review_required: bool | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        """Latest unsubscribe event per currently unsubscribed account."""
        if client_id is not None:
            if not self.access.can(user, "view_communications", client_id):
                raise ForbiddenError("View Communications permission required")
        elif not self.access.can(user, "view_communications"):
            raise ForbiddenError("View Communications permission required")

        limit = max(1, min(int(limit or 50), 200))
        offset = max(0, int(offset or 0))

        # Latest unsubscribe event id per account (ignore resubscribe audit rows).
        latest_id = (
            self.db.query(
                PayflowEmailUnsubscribeEventModel.account_id.label("account_id"),
                func.max(PayflowEmailUnsubscribeEventModel.id).label("event_id"),
            )
            .filter(
                or_(
                    PayflowEmailUnsubscribeEventModel.action.is_(None),
                    PayflowEmailUnsubscribeEventModel.action == ACTION_UNSUBSCRIBE,
                )
            )
            .group_by(PayflowEmailUnsubscribeEventModel.account_id)
            .subquery()
        )
        q = (
            self.db.query(PayflowEmailUnsubscribeEventModel, PayflowAccountModel, PayflowClientModel)
            .join(latest_id, PayflowEmailUnsubscribeEventModel.id == latest_id.c.event_id)
            .join(
                PayflowAccountModel,
                PayflowAccountModel.id == PayflowEmailUnsubscribeEventModel.account_id,
            )
            .join(PayflowClientModel, PayflowClientModel.id == PayflowAccountModel.client_id)
            .filter(PayflowAccountModel.email_consent.is_(False))
        )
        if client_id is not None:
            q = q.filter(PayflowAccountModel.client_id == int(client_id))
        if review_required is True:
            q = q.filter(PayflowEmailUnsubscribeEventModel.review_required.is_(True))
        elif review_required is False:
            q = q.filter(PayflowEmailUnsubscribeEventModel.review_required.is_(False))
        if date_from is not None:
            q = q.filter(PayflowEmailUnsubscribeEventModel.created_at >= date_from)
        if date_to is not None:
            q = q.filter(PayflowEmailUnsubscribeEventModel.created_at <= date_to)
        if search:
            term = f"%{search.strip()}%"
            q = q.filter(
                (PayflowAccountModel.customer_name.ilike(term))
                | (PayflowAccountModel.account_reference.ilike(term))
                | (PayflowAccountModel.email.ilike(term))
                | (PayflowClientModel.name.ilike(term))
            )

        if not self.access.is_operations_admin(user):
            ctx = self.access.build_context(user)
            allowed = list(ctx.get("client_ids") or [])
            q = q.filter(
                PayflowAccountModel.client_id.in_(allowed or [-1]),
                self.access.portfolio_scope(user).clause(
                    PayflowAccountModel.client_id, PayflowAccountModel.portfolio_id
                ),
            )

        total = q.count()
        rows = (
            q.order_by(PayflowEmailUnsubscribeEventModel.created_at.desc())
            .offset(offset)
            .limit(limit)
            .all()
        )
        items: list[dict[str, Any]] = []
        for event, account, client in rows:
            codes = [str(c) for c in (event.reasons or []) if c]
            from_email = getattr(event, "from_email", None)
            sender_identity_id = getattr(event, "sender_identity_id", None)
            communication_id = getattr(event, "communication_id", None)
            if not from_email:
                from_email, sender_identity_id, communication_id = self._latest_send_from(
                    account.id
                )
            items.append(
                {
                    "event_id": event.id,
                    "account_id": account.id,
                    "client_id": client.id,
                    "client_name": client.name,
                    "account_reference": account.account_reference or str(account.id),
                    "customer_name": account.customer_name,
                    "email_masked": event.email_masked or _mask_email(account.email),
                    "outstanding_balance": float(account.outstanding_balance or 0),
                    "reasons": codes,
                    "reason_labels": reason_labels(codes),
                    "comment": event.comment,
                    "source": event.source,
                    "review_required": bool(getattr(event, "review_required", False)),
                    "unsubscribed_at": event.created_at.isoformat() if event.created_at else None,
                    "from_email": from_email,
                    "sender_email": from_email,
                    "sender_identity_id": sender_identity_id,
                    "communication_id": communication_id,
                }
            )
        return {
            "items": items,
            "total": total,
            "limit": limit,
            "offset": offset,
            "reason_options": list(EMAIL_UNSUBSCRIBE_REASONS),
            "review_reason_codes": sorted(UNSUBSCRIBE_REVIEW_REASON_CODES),
        }
