from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, joinedload

from app.core.exceptions import ValidationAppError

from app.infrastructure.database.models import (
    PayflowAccountModel,
    PayflowClientModel,
    PayflowCommunicationModel,
    PayflowHumanReviewModel,
    PayflowNotificationModel,
    PayflowOperationalExceptionModel,
    PayflowPaymentAttemptModel,
    PayflowPaymentPlanModel,
    PayflowPaymentTransactionModel,
    PayflowPortfolioModel,
    UserModel,
)
from app.modules.payflow.services.access_context_service import AccessContextService
from app.modules.payflow.services.daily_counts_service import DailyCountsService
from app.modules.payflow.services.integration_service import PayflowIntegrationService
from app.shared.enums import (
    PayflowClientStatus,
    PayflowCollectionStatus,
    PayflowCommChannel,
    PayflowCommStatus,
    PayflowOperationalExceptionStatus,
    PayflowPaymentAttemptStatus,
    PayflowPaymentOptionType,
    PayflowPaymentPlanStatus,
    PayflowPaymentTxnDirection,
    PayflowPaymentTxnStatus,
    PayflowReviewPriority,
    PayflowReviewStatus,
)

# Address / contact failures that never entered a successful send path.
_INVALID_ADDRESS_RE = re.compile(
    r"invalid|not a valid|no valid email|no valid mobile|no valid phone|"
    r"format is invalid|email address format|phone number is not|"
    r"\bbounce\b|\bbounced\b|\bdropped\b|undelivered|mailbox (?:not found|unavailable)|"
    r"user unknown|recipient rejected|does not exist",
    re.IGNORECASE,
)

_SPAM_SIGNAL_RE = re.compile(r"spamreport|\bspam\b", re.IGNORECASE)

# Statuses that have progressed at least to this funnel stage.
# Opened = real open/read (or opens_count), not click-only.
FUNNEL_STAGES: list[tuple[str, str, set[str]]] = [
    (
        "01",
        "Sent",
        {
            PayflowCommStatus.SENT.value,
            PayflowCommStatus.DELIVERED.value,
            PayflowCommStatus.OPENED_READ.value,
            PayflowCommStatus.PAYMENT_LINK_CLICKED.value,
        },
    ),
    (
        "02",
        "Delivered",
        {
            PayflowCommStatus.DELIVERED.value,
            PayflowCommStatus.OPENED_READ.value,
            PayflowCommStatus.PAYMENT_LINK_CLICKED.value,
        },
    ),
    (
        "03",
        "Opened / Read",
        # Stripe / provider open only — click must not inflate this stage.
        {PayflowCommStatus.OPENED_READ.value},
    ),
    (
        "04",
        "Clicked",
        {PayflowCommStatus.PAYMENT_LINK_CLICKED.value},
    ),
]


DATE_RANGES = ("today", "yesterday", "7d", "30d", "this_month", "qtd", "all", "custom")


def _day_start(d: date) -> datetime:
    return datetime(d.year, d.month, d.day, tzinfo=timezone.utc)


def _range_bounds(
    date_range: str | None,
    date_from: date | None = None,
    date_to: date | None = None,
) -> tuple[datetime | None, datetime | None]:
    """[start, end) in UTC for the dashboard date filter. ``None`` means unbounded.

    ``all`` is lifetime. ``custom`` uses ``date_from`` / ``date_to`` (both days
    included); giving either date without a range also means custom.
    """
    key = (date_range or "").strip().lower()
    if not key:
        key = "custom" if (date_from or date_to) else "today"
    if key not in DATE_RANGES:
        raise ValidationAppError(
            f"Unknown date_range '{date_range}'. Use one of: {', '.join(DATE_RANGES)}"
        )
    now = datetime.now(timezone.utc)
    today = _day_start(now.date())
    if key == "today":
        return today, None
    if key == "yesterday":
        return today - timedelta(days=1), today
    if key == "7d":
        return now - timedelta(days=7), None
    if key == "30d":
        return now - timedelta(days=30), None
    if key == "this_month":
        return today.replace(day=1), None
    if key == "qtd":
        # Calendar quarter start
        q_month = ((now.month - 1) // 3) * 3 + 1
        return today.replace(month=q_month, day=1), None
    if key == "all":
        return None, None
    # custom
    if not date_from and not date_to:
        raise ValidationAppError("date_range=custom needs date_from and/or date_to")
    if date_from and date_to and date_from > date_to:
        raise ValidationAppError("date_from must be on or before date_to")
    start = _day_start(date_from) if date_from else None
    end = _day_start(date_to) + timedelta(days=1) if date_to else None
    return start, end


def _previous_bounds(
    date_range: str | None, start: datetime | None, end: datetime | None
) -> tuple[datetime, datetime] | None:
    """The period just before [start, end), or None when there is none (lifetime, no start).

    A period still running is compared with the same part of the one before: today until
    14:00 with yesterday until 14:00, not with the whole of yesterday.
    """
    now = datetime.now(timezone.utc)
    if start is None or start >= now:
        return None
    key = (date_range or "").strip().lower()
    if key in ("this_month", "qtd"):
        month = start.month - (1 if key == "this_month" else 3)
        previous = start.replace(
            year=start.year if month > 0 else start.year - 1, month=month if month > 0 else month + 12
        )
    elif key == "today":
        previous = start - timedelta(days=1)
    else:
        previous = start - ((end or now) - start)
    elapsed = min(end or now, now) - start
    return previous, min(start, previous + elapsed)


def _trend(current: float, previous: float | None) -> dict[str, Any] | None:
    """The change since ``previous``; None when there is nothing to take a percentage of."""
    if not previous or previous < 0:
        return None
    change = round((current - previous) / previous * 100, 1)
    direction = "up" if change > 0 else "down" if change < 0 else "flat"
    return {
        "direction": direction,
        "percent": abs(change),
        "previous": round(previous, 2),
        "text": f"{abs(change):,.1f}% vs previous period" if change else "No change vs previous period",
    }


def _aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _in_range(dt: datetime | None, start: datetime | None, end: datetime | None) -> bool:
    dt = _aware(dt)
    if dt is None:
        return start is None and end is None
    return (start is None or dt >= start) and (end is None or dt < end)


def _rel_time(dt: datetime | None) -> str:
    if not dt:
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    seconds = max(0, int((datetime.now(timezone.utc) - dt).total_seconds()))
    if seconds < 60:
        return "Just now"
    if seconds < 3600:
        m = seconds // 60
        return f"{m} min ago"
    if seconds < 86400:
        h = seconds // 3600
        return f"{h} hour{'s' if h != 1 else ''} ago"
    days = seconds // 86400
    if days == 1:
        return "Yesterday"
    return f"{days} days ago"


class PayflowDashboardService:
    def __init__(self, db: Session):
        self.db = db
        self.access = AccessContextService(db)

    def _visible_client_ids(self, user: UserModel) -> list[int] | None:
        if self.access.is_operations_admin(user):
            return None
        ctx = self.access.build_context(user)
        return list(ctx.get("client_ids") or [])

    def get_dashboard(
        self,
        user: UserModel,
        *,
        date_range: str = "today",
        client_id: int | None = None,
        portfolio_ids: list[int] | None = None,
        channel: str | None = None,
        workflow: str | None = None,
        date_from: date | None = None,
        date_to: date | None = None,
    ) -> dict[str, Any]:
        # Validate the date filter first: a bad value is a 400, not a silent "today".
        range_start, range_end = _range_bounds(date_range, date_from, date_to)
        if not (date_range or "").strip():
            date_range = "custom" if (date_from or date_to) else "today"
        allowed = self._visible_client_ids(user)
        if allowed is not None and not allowed:
            return self._empty(user)

        scope = self.access.portfolio_scope(user)
        clients_q = self.db.query(PayflowClientModel)
        accounts_q = self.db.query(PayflowAccountModel).options(
            joinedload(PayflowAccountModel.client),
        )
        reviews_q = self.db.query(PayflowHumanReviewModel).options(
            joinedload(PayflowHumanReviewModel.account),
            joinedload(PayflowHumanReviewModel.client),
        )
        comms_q = self.db.query(PayflowCommunicationModel).options(
            joinedload(PayflowCommunicationModel.account),
            joinedload(PayflowCommunicationModel.client),
        )

        if allowed is not None:
            clients_q = clients_q.filter(PayflowClientModel.id.in_(allowed))
            accounts_q = accounts_q.filter(PayflowAccountModel.client_id.in_(allowed))
            reviews_q = reviews_q.filter(PayflowHumanReviewModel.client_id.in_(allowed))
            comms_q = comms_q.filter(PayflowCommunicationModel.client_id.in_(allowed))
            accounts_q = accounts_q.filter(
                scope.clause(PayflowAccountModel.client_id, PayflowAccountModel.portfolio_id)
            )
            reviews_q = reviews_q.filter(
                scope.account_clause(
                    PayflowHumanReviewModel.client_id, PayflowHumanReviewModel.account_id
                )
            )
            comms_q = comms_q.filter(
                scope.account_clause(
                    PayflowCommunicationModel.client_id, PayflowCommunicationModel.account_id
                )
            )

        # Full filter catalogs (never shrink when a filter is applied).
        catalog_clients = clients_q.order_by(PayflowClientModel.name.asc()).all()
        catalog_comms = comms_q.all()
        catalog_accounts = accounts_q.all()
        catalog_channels = sorted({c.channel for c in catalog_comms if c.channel})
        if not catalog_channels:
            catalog_channels = [
                c.value for c in PayflowCommChannel if c != PayflowCommChannel.WHATSAPP
            ]
        catalog_workflows = sorted(
            {
                *(a.current_workflow for a in catalog_accounts if a.current_workflow),
                *(c.workflow_name for c in catalog_comms if c.workflow_name),
            }
        )

        if client_id is not None:
            if allowed is not None and client_id not in allowed:
                return self._empty(user)
            clients_q = clients_q.filter(PayflowClientModel.id == client_id)
            accounts_q = accounts_q.filter(PayflowAccountModel.client_id == client_id)
            reviews_q = reviews_q.filter(PayflowHumanReviewModel.client_id == client_id)
            comms_q = comms_q.filter(PayflowCommunicationModel.client_id == client_id)

        # The portfolios to choose from: those of the chosen client, or of every client in view.
        P = PayflowPortfolioModel
        portfolios_q = self.db.query(P).filter(
            P.client_id.in_([client_id] if client_id is not None else [c.id for c in catalog_clients]),
            scope.clause(P.client_id, P.id),
        )
        catalog_portfolios = portfolios_q.order_by(P.name.asc(), P.id.asc()).all()
        in_portfolios = None  # the accounts of the chosen portfolios
        if portfolio_ids:
            in_portfolios = select(PayflowAccountModel.id).where(
                PayflowAccountModel.portfolio_id.in_(portfolio_ids)
            )
            clients_q = clients_q.filter(
                PayflowClientModel.id.in_(select(P.client_id).where(P.id.in_(portfolio_ids)))
            )
            accounts_q = accounts_q.filter(PayflowAccountModel.portfolio_id.in_(portfolio_ids))
            reviews_q = reviews_q.filter(PayflowHumanReviewModel.account_id.in_(in_portfolios))
            comms_q = comms_q.filter(
                or_(
                    PayflowCommunicationModel.portfolio_id.in_(portfolio_ids),
                    PayflowCommunicationModel.portfolio_id.is_(None)
                    & PayflowCommunicationModel.account_id.in_(in_portfolios),
                )
            )

        clients = clients_q.order_by(PayflowClientModel.name.asc()).all()
        accounts = accounts_q.all()
        reviews = reviews_q.all()
        # None: the user may not open integrations, so the dashboard leaves them out.
        integration_issues: int | None = None
        if self.access.can(user, "manage_integrations"):
            integ = PayflowIntegrationService(self.db).list_integrations(
                user, client_id=client_id
            )
            integration_issues = int((integ.get("summary") or {}).get("attention") or 0)

        # Apply date/channel/workflow only to metrics — catalogs stay full above.
        # Date is the real send time (falls back to created). The stored
        # ``date_bucket`` label is fixed at creation and goes stale, so it is not used.
        all_scoped_comms = comms_q.order_by(PayflowCommunicationModel.id.desc()).all()
        comms = [
            c
            for c in all_scoped_comms
            if _in_range(c.sent_at or c.created_at, range_start, range_end)
            and (not channel or c.channel == channel)
            and (not workflow or c.workflow_name == workflow)
        ]

        if not self.access.is_operations_admin(user):
            reviews = [
                r
                for r in reviews
                if self.access.can(user, "view_human_reviews", r.client_id)
            ]
            accounts = [
                a
                for a in accounts
                if self.access.can(user, "view_customer_accounts", a.client_id)
                or self.access.can(user, "view_collection_cases", a.client_id)
            ]
            comms = [
                c for c in comms if self.access.can(user, "view_communications", c.client_id)
            ]

        active_clients = [c for c in clients if c.status == PayflowClientStatus.ACTIVE.value]
        active_cases = [
            a for a in accounts if a.collection_status == PayflowCollectionStatus.ACTIVE.value
        ]
        awaiting = [r for r in reviews if r.status == PayflowReviewStatus.AWAITING_REVIEW.value]
        high_priority = sum(
            1 for r in awaiting if r.priority == PayflowReviewPriority.HIGH.value
        )
        failed_comms = sum(1 for c in comms if c.status == PayflowCommStatus.FAILED.value)
        open_exceptions_q = self.db.query(PayflowOperationalExceptionModel).filter(
            PayflowOperationalExceptionModel.status
            == PayflowOperationalExceptionStatus.OPEN.value,
            scope.account_clause(
                PayflowOperationalExceptionModel.client_id,
                PayflowOperationalExceptionModel.account_id,
                null_visible=True,
            ),
        )
        if client_id is not None:
            open_exceptions_q = open_exceptions_q.filter(
                PayflowOperationalExceptionModel.client_id == client_id
            )
        elif allowed is not None:
            if allowed:
                open_exceptions_q = open_exceptions_q.filter(
                    PayflowOperationalExceptionModel.client_id.in_(allowed)
                )
            else:
                open_exceptions_q = open_exceptions_q.filter(
                    PayflowOperationalExceptionModel.id == -1
                )
        if in_portfolios is not None:
            open_exceptions_q = open_exceptions_q.filter(
                PayflowOperationalExceptionModel.account_id.in_(in_portfolios)
            )
        open_exceptions_count = open_exceptions_q.count()

        # ---- Payment ledger / attempts / plans (backend-confirmed wire-up) ----
        # Truthy when the range is bounded (anything but "all"); lifetime figures otherwise.
        since = range_start or range_end
        account_ids = [a.id for a in accounts]
        client_ids_scope = [c.id for c in clients]

        # Limited here too: with no accounts in view the filter below falls back to the client.
        attempts_q, txns_q, plans_q = (
            self.db.query(model).filter(scope.account_clause(model.client_id, model.account_id))
            for model in (
                PayflowPaymentAttemptModel,
                PayflowPaymentTransactionModel,
                PayflowPaymentPlanModel,
            )
        )
        if account_ids:
            attempts_q = attempts_q.filter(PayflowPaymentAttemptModel.account_id.in_(account_ids))
            txns_q = txns_q.filter(PayflowPaymentTransactionModel.account_id.in_(account_ids))
            plans_q = plans_q.filter(PayflowPaymentPlanModel.account_id.in_(account_ids))
        elif client_ids_scope and in_portfolios is None:
            attempts_q = attempts_q.filter(PayflowPaymentAttemptModel.client_id.in_(client_ids_scope))
            txns_q = txns_q.filter(PayflowPaymentTransactionModel.client_id.in_(client_ids_scope))
            plans_q = plans_q.filter(PayflowPaymentPlanModel.client_id.in_(client_ids_scope))
        else:
            attempts_q = attempts_q.filter(PayflowPaymentAttemptModel.id == -1)
            txns_q = txns_q.filter(PayflowPaymentTransactionModel.id == -1)
            plans_q = plans_q.filter(PayflowPaymentPlanModel.id == -1)

        recovered_before = self._recovered_between(
            txns_q, _previous_bounds(date_range, range_start, range_end)
        )
        if range_start is not None:
            attempts_q = attempts_q.filter(PayflowPaymentAttemptModel.created_at >= range_start)
            txns_q = txns_q.filter(
                (PayflowPaymentTransactionModel.completed_at >= range_start)
                | (
                    PayflowPaymentTransactionModel.completed_at.is_(None)
                    & (PayflowPaymentTransactionModel.created_at >= range_start)
                )
            )
        if range_end is not None:
            attempts_q = attempts_q.filter(PayflowPaymentAttemptModel.created_at < range_end)
            txns_q = txns_q.filter(
                (PayflowPaymentTransactionModel.completed_at < range_end)
                | (
                    PayflowPaymentTransactionModel.completed_at.is_(None)
                    & (PayflowPaymentTransactionModel.created_at < range_end)
                )
            )

        attempts = attempts_q.all()
        txns = txns_q.all()
        plans = plans_q.all()

        succeeded_payments = [
            t
            for t in txns
            if t.direction == PayflowPaymentTxnDirection.PAYMENT.value
            and t.status == PayflowPaymentTxnStatus.SUCCEEDED.value
        ]
        # Period recovered from confirmed ledger (not initiation).
        recovered_period = sum(float(t.amount or 0) for t in succeeded_payments)
        # Lifetime recovered still from accounts (KPI parity with case balances).
        recovered_total = sum(float(a.recovered_balance or 0) for a in accounts)

        partial_payments = sum(
            1
            for t in succeeded_payments
            if t.option_type == PayflowPaymentOptionType.PARTIAL.value
        )
        if partial_payments == 0 and since is None:
            # Lifetime fallback only: accounts with recovery but still outstanding
            partial_payments = sum(
                1
                for a in accounts
                if float(a.recovered_balance or 0) > 0 and float(a.outstanding_balance or 0) > 0
            )

        paid_in_full = sum(
            1 for a in accounts if a.collection_status == PayflowCollectionStatus.RESOLVED.value
        )
        paid_in_full_txns = sum(
            1
            for t in succeeded_payments
            if t.option_type == PayflowPaymentOptionType.PAY_IN_FULL.value
            or (t.balance_after is not None and float(t.balance_after) <= 0)
        )

        active_plan_rows = [
            p
            for p in plans
            if p.status
            in {
                PayflowPaymentPlanStatus.ACTIVE.value,
                PayflowPaymentPlanStatus.OVERDUE.value,
            }
        ]
        # Prefer live plan rows; fall back to case status when plans table empty for older data.
        payment_plans = len(active_plan_rows) or sum(
            1
            for a in accounts
            if a.collection_status == PayflowCollectionStatus.PAYMENT_PLAN.value
        )

        failed_payments = sum(
            1 for a in attempts if a.status == PayflowPaymentAttemptStatus.FAILED.value
        )
        # Must match Comm detail "Payment initiated" — do not count orphan attempts
        # that never marked the communication (that inflated funnel past Click).
        payment_initiated = sum(
            1 for c in comms if getattr(c, "payment_initiated", False)
        )

        # Paid funnel = confirmed payments in range (ledger), not lifetime resolved count.
        paid_funnel = (
            len(succeeded_payments)
            if since
            else max(paid_in_full, paid_in_full_txns, len(succeeded_payments))
        )

        accounts_before, active_before = self._counts_before(
            user, clients, client_id, portfolio_ids, scope, range_start, range_end
        )

        kpis = [
            {
                "id": "active_clients",
                "label": "Active Clients",
                "value": len(active_clients),
                "display": str(len(active_clients)),
                "hint": f"{len(clients)} total in view",
                "tone": "neutral",
                "href": "/payflow/clients?status=active",
            },
            {
                "id": "accounts",
                "label": "Accounts Under Collection",
                "value": len(accounts),
                "display": f"{len(accounts):,}",
                "hint": f"{len(active_cases):,} active cases",
                "trend": _trend(len(accounts), accounts_before),
                "tone": "neutral",
                "href": "/payflow/cases",
            },
            {
                "id": "active_cases",
                "label": "Active Collection Cases",
                "value": len(active_cases),
                "display": f"{len(active_cases):,}",
                "hint": f"{sum(1 for a in accounts if a.human_review)} flagged for review",
                "trend": _trend(len(active_cases), active_before),
                "tone": "neutral",
                "href": "/payflow/cases?status=Active",
            },
            {
                "id": "recovered",
                "label": "Amount Recovered",
                # Same definition as Payment Outcomes for the selected date range.
                "value": recovered_period if since else recovered_total,
                "display": _money(recovered_period if since else recovered_total),
                "hint": (
                    f"{paid_in_full} paid in full"
                    + (
                        f" · lifetime {_money(recovered_total)}"
                        if since and recovered_total != recovered_period
                        else ""
                    )
                ),
                "trend": _trend(recovered_period, recovered_before),
                "tone": "primary",
                "href": "/payflow/cases?status=Resolved",
            },
            {
                "id": "reviews",
                "label": "Human Reviews Pending",
                "value": len(awaiting),
                "display": str(len(awaiting)),
                "hint": f"{high_priority} high priority · open queue",
                "tone": "neutral",
                "href": "/payflow/review?status=Awaiting%20Review",
            },
        ]

        attention = [
            {
                "id": "reviews",
                "label": f"Human Reviews Pending · {len(awaiting)}",
                "count": len(awaiting),
                "tone": "peach",
                "href": "/payflow/review?status=Awaiting%20Review",
            },
            {
                "id": "open_exceptions",
                "label": f"Open Exceptions · {open_exceptions_count}",
                "count": open_exceptions_count,
                "tone": "coral",
                "href": "/payflow/exceptions?status=Open",
            },
            {
                "id": "failed_comms",
                "label": f"Failed Communications · {failed_comms}",
                "count": failed_comms,
                "tone": "amber",
                "href": "/payflow/comms?status=Failed",
            },
            {
                "id": "failed_payments",
                "label": f"Failed Payments · {failed_payments}",
                "count": failed_payments,
                "tone": "coral",
                "href": "/payflow/exceptions?type=payment_processing_issue",
            },
        ]
        if integration_issues is not None:
            attention.append(
                {
                    "id": "integrations",
                    "label": f"Integration Issues · {integration_issues}",
                    "count": integration_issues,
                    "tone": "rose",
                    "href": "/payflow/system-mapping",
                }
            )

        funnel = self._build_funnel(comms, paid_funnel, payment_initiated)
        funnel_breakdown = self._build_funnel_breakdown(comms, funnel, channel=channel)

        outcomes = [
            {
                "id": "amount_recovered",
                "label": "Amount Recovered",
                "value": recovered_period if since else recovered_total,
                "display": _money(recovered_period if since else recovered_total),
                "href": "/payflow/cases?status=Resolved",
            },
            {
                "id": "paid_in_full",
                "label": "Accounts Paid in Full",
                "value": paid_in_full,
                "display": str(paid_in_full),
                "href": "/payflow/cases?status=Resolved",
            },
            {
                "id": "payment_plans",
                "label": "Active Payment Plans",
                "value": payment_plans,
                "display": str(payment_plans),
                "href": "/payflow/cases?status=Payment%20Plan",
            },
            {
                "id": "partial",
                "label": "Partial Payments",
                "value": partial_payments,
                "display": str(partial_payments),
                "href": "/payflow/cases",
            },
            {
                "id": "failed_payments",
                "label": "Failed Payments",
                "value": failed_payments,
                "display": str(failed_payments),
                "href": "/payflow/exceptions?type=payment_processing_issue",
            },
        ]

        clients_attention = self._clients_needing_attention(clients, accounts, awaiting)
        activity = self._recent_activity(user)

        role = (self.access.build_context(user).get("role") or {}).get("name") or "PayFlow"
        return {
            "description": f"{role} view · {len(accounts):,} accounts in scope",
            "filters": {
                "date_range": date_range,
                "client_id": client_id,
                "portfolio_ids": portfolio_ids or [],
                "channel": channel,
                "workflow": workflow,
                "date_from": date_from.isoformat() if date_from else None,
                "date_to": date_to.isoformat() if date_to else None,
            },
            "clients": [
                {"id": c.id, "name": c.name, "code": c.code, "status": c.status}
                for c in catalog_clients
            ],
            "portfolios": [
                {"id": p.id, "name": p.name, "client_id": p.client_id} for p in catalog_portfolios
            ],
            "channels": catalog_channels,
            "workflows": catalog_workflows,
            "kpis": kpis,
            "attention": attention,
            "funnel": funnel,
            "funnel_breakdown": funnel_breakdown,
            "outcomes": outcomes,
            "clients_attention": clients_attention,
            "activity": activity,
        }

    @staticmethod
    def _recovered_between(txns_q: Any, bounds: tuple[datetime, datetime] | None) -> float | None:
        """Confirmed payments of these transactions inside ``bounds``."""
        if bounds is None:
            return None
        T = PayflowPaymentTransactionModel
        paid_at = func.coalesce(T.completed_at, T.created_at)
        total = (
            txns_q.filter(
                T.direction == PayflowPaymentTxnDirection.PAYMENT.value,
                T.status == PayflowPaymentTxnStatus.SUCCEEDED.value,
                paid_at >= bounds[0],
                paid_at < bounds[1],
            )
            .with_entities(func.sum(T.amount))
            .scalar()
        )
        return float(total or 0)

    def _counts_before(
        self,
        user: UserModel,
        clients: list[PayflowClientModel],
        client_id: int | None,
        portfolio_ids: list[int] | None,
        scope: Any,
        start: datetime | None,
        end: datetime | None,
    ) -> tuple[int | None, int | None]:
        """Accounts and active cases when the selected period began, for the same clients the cards
        count. The cards show the count now, so a period that is already over has no trend."""
        now = datetime.now(timezone.utc)
        if start is None or start > now or (end is not None and end <= now):
            return None, None
        if not self.access.is_operations_admin(user):
            client_ids: list[int] | None = [
                c.id
                for c in clients
                if self.access.can(user, "view_customer_accounts", c.id)
                or self.access.can(user, "view_collection_cases", c.id)
            ]
        else:
            client_ids = None if client_id is None else [client_id]
        before = DailyCountsService(self.db).on_day(
            start.date(), client_ids=client_ids, scope=scope, portfolio_ids=portfolio_ids
        )
        return before or (None, None)

    def _build_funnel_breakdown(
        self,
        comms: list[PayflowCommunicationModel],
        funnel: list[dict[str, Any]],
        *,
        channel: str | None,
    ) -> dict[str, Any]:
        """Expandable Total Records + Delivered inbox placement (additive to funnel steps)."""
        by_label = {str(step.get("label")): int(step.get("value") or 0) for step in funnel}
        sent = by_label.get("Sent", 0)
        delivered = by_label.get("Delivered", 0)

        # Total Records = Valid + Invalid (partition of scoped communications).
        invalid = sum(1 for c in comms if _is_invalid_address_comm(c))
        valid = max(0, len(comms) - invalid)

        channel_norm = (channel or "").strip().lower()
        opens_available = channel_norm != "sms"
        # Inbox/Spam only when Email (or All with email rows) and we have
        # real placement/engagement signals — never invent Inbox = delivered.
        # Promotions is not reported by SendGrid; FE shows it as unavailable.
        placement: list[dict[str, Any]] = []
        placement_available = False
        promotions_available = False
        placement_note: str | None = None
        if channel_norm == "sms":
            placement_note = "Inbox placement is not available for SMS."
        else:
            placement, placement_available = _placement_split(comms, delivered)
            if placement_available:
                placement_note = (
                    "Inbox uses open/click signals; Spam uses provider spam-report events. "
                    "Promotions is not reported by the email provider."
                )
            else:
                placement_note = (
                    "Inbox / Spam / Promotions unavailable — no placement or "
                    "engagement signals for delivered messages in this filter."
                )

        return {
            "valid_addresses": int(valid),
            "invalid_addresses": int(invalid),
            "sent": int(sent),
            "delivered": int(delivered),
            "placement_available": placement_available,
            "placement": placement,
            "opens_available": opens_available,
            "promotions_available": promotions_available,
            "placement_note": placement_note,
        }

    def _build_funnel(
        self,
        comms: list[PayflowCommunicationModel],
        paid_count: int,
        payment_initiated: int,
    ) -> list[dict[str, Any]]:
        counts = []
        for step, label, statuses in FUNNEL_STAGES:
            if label == "Opened / Read":
                # Stripe open pixel / provider open only.
                n = sum(
                    1 for c in comms if int(getattr(c, "opens_count", 0) or 0) > 0
                )
            elif label == "Clicked":
                # Our payment-link click (status or clicks_count).
                n = sum(
                    1
                    for c in comms
                    if c.status == PayflowCommStatus.PAYMENT_LINK_CLICKED.value
                    or int(getattr(c, "clicks_count", 0) or 0) > 0
                )
            else:
                n = sum(1 for c in comms if c.status in statuses)
            counts.append((step, label, n, False))
        # 05 Click → 06 payment process (initiated) → Paid.
        counts.append(("05", "Payment Initiated", payment_initiated, False))
        counts.append(("06", "Paid", paid_count, True))

        base = counts[0][2] or 1
        prev = counts[0][2]
        out: list[dict[str, Any]] = []
        for i, (step, label, value, paid) in enumerate(counts):
            rate = None if i == 0 else (f"{(value / prev * 100):.1f}%" if prev else "0%")
            drop = None if i == 0 else f"−{max(0, prev - value):,}"
            bar = min(100.0, (value / base) * 100) if base else 0
            # Comm stages, and checkout started from a message → comms filter; Paid → cases.
            href_map = {
                "Sent": "/payflow/comms?status=Sent",
                "Delivered": "/payflow/comms?status=Delivered",
                "Opened / Read": "/payflow/comms?status=Opened%20%2F%20Read",
                "Clicked": "/payflow/comms?status=Payment%20Link%20Clicked",
                "Payment Initiated": "/payflow/comms?status=Payment%20Link%20Clicked",
                "Paid": "/payflow/cases?status=Resolved",
            }
            href = href_map.get(label)
            out.append(
                {
                    "step": step,
                    "label": label,
                    "value": value,
                    "display": f"{value:,}",
                    "rate": rate,
                    "drop": drop,
                    "bar": round(bar, 1),
                    "paid": paid,
                    "href": href,
                }
            )
            prev = value if i < 4 else prev  # keep drop relative within comms then to payment
            if i >= 4:
                prev = value
        return out

    def _clients_needing_attention(
        self,
        clients: list[PayflowClientModel],
        accounts: list[PayflowAccountModel],
        awaiting: list[PayflowHumanReviewModel],
    ) -> list[dict[str, Any]]:
        by_client: dict[int, dict[str, Any]] = {}
        for c in clients:
            by_client[c.id] = {
                "client_id": c.id,
                "name": c.name,
                "reviews": 0,
                "flagged_accounts": 0,
                "detail": "",
                "badge": "",
                "tone": "tan",
                "href": f"/payflow/clients/{c.id}",
            }
        for r in awaiting:
            if r.client_id in by_client:
                by_client[r.client_id]["reviews"] += 1
        for a in accounts:
            if a.client_id in by_client and a.human_review:
                by_client[a.client_id]["flagged_accounts"] += 1

        rows = []
        for item in by_client.values():
            reviews = item["reviews"]
            flagged = item["flagged_accounts"]
            if reviews == 0 and flagged == 0:
                continue
            if reviews >= 5:
                item["tone"] = "rose"
                item["detail"] = f"{reviews} escalated reviews awaiting supervisor decision"
            elif reviews > 0:
                item["tone"] = "amber"
                item["detail"] = f"{reviews} open human review{'s' if reviews != 1 else ''}"
            else:
                item["tone"] = "tan"
                item["detail"] = f"{flagged} account{'s' if flagged != 1 else ''} flagged for review"
            item["badge"] = f"{reviews} review{'s' if reviews != 1 else ''}"
            rows.append(item)

        rows.sort(key=lambda x: (-x["reviews"], -x["flagged_accounts"], x["name"]))
        return rows[:8]

    def _recent_activity(self, user: UserModel) -> list[dict[str, Any]]:
        rows = (
            self.db.query(PayflowNotificationModel)
            .filter(PayflowNotificationModel.user_id == user.id)
            .order_by(PayflowNotificationModel.created_at.desc())
            .limit(12)
            .all()
        )
        return [
            {
                "id": n.id,
                "text": n.body or n.title,
                "when": _rel_time(n.created_at),
                "href": n.link or "/payflow",
                "created_at": n.created_at.isoformat() if n.created_at else None,
            }
            for n in rows
        ]

    def _empty(self, user: UserModel) -> dict[str, Any]:
        role = (self.access.build_context(user).get("role") or {}).get("name") or "PayFlow"
        return {
            "description": f"{role} view · 0 accounts in scope",
            "filters": {"date_range": "today", "client_id": None, "portfolio_ids": [], "channel": None, "workflow": None},
            "clients": [],
            "portfolios": [],
            "channels": [
                c.value for c in PayflowCommChannel if c != PayflowCommChannel.WHATSAPP
            ],
            "workflows": [],
            "kpis": [
                {
                    "id": "active_clients",
                    "label": "Active Clients",
                    "value": 0,
                    "display": "0",
                    "hint": "0 total in view",
                    "tone": "neutral",
                    "href": "/payflow/clients",
                },
                {
                    "id": "accounts",
                    "label": "Accounts Under Collection",
                    "value": 0,
                    "display": "0",
                    "hint": None,
                    "tone": "neutral",
                    "href": "/payflow/cases",
                },
                {
                    "id": "active_cases",
                    "label": "Active Collection Cases",
                    "value": 0,
                    "display": "0",
                    "hint": None,
                    "tone": "neutral",
                    "href": "/payflow/cases?status=Active",
                },
                {
                    "id": "recovered",
                    "label": "Amount Recovered",
                    "value": 0,
                    "display": "$0",
                    "hint": None,
                    "tone": "primary",
                    "href": "/payflow/cases",
                },
                {
                    "id": "reviews",
                    "label": "Human Reviews Pending",
                    "value": 0,
                    "display": "0",
                    "hint": "open queue",
                    "tone": "neutral",
                    "href": "/payflow/review",
                },
            ],
            "attention": [],
            "funnel": [],
            "funnel_breakdown": {
                "valid_addresses": 0,
                "invalid_addresses": 0,
                "sent": 0,
                "delivered": 0,
                "placement_available": False,
                "placement": [],
                "opens_available": True,
                "promotions_available": False,
                "placement_note": None,
            },
            "outcomes": [],
            "clients_attention": [],
            "activity": [],
        }


def _is_invalid_address_comm(row: PayflowCommunicationModel) -> bool:
    """True when the attempt failed because the address/contact was bad or undeliverable."""
    if row.status != PayflowCommStatus.FAILED.value:
        return False
    blob = " ".join(
        str(part or "")
        for part in (
            getattr(row, "restriction_reason", None),
            getattr(row, "provider_error", None),
            getattr(row, "eligibility_status", None),
        )
    )
    return bool(_INVALID_ADDRESS_RE.search(blob))


def _has_spam_signal(row: PayflowCommunicationModel) -> bool:
    reason = str(getattr(row, "restriction_reason", None) or "")
    error = str(getattr(row, "provider_error", None) or "")
    if _SPAM_SIGNAL_RE.search(reason) or _SPAM_SIGNAL_RE.search(error):
        return True
    events = getattr(row, "events", None) or []
    for ev in events:
        if not isinstance(ev, dict):
            continue
        blob = " ".join(
            str(ev.get(key) or "")
            for key in ("label", "detail", "type", "event_type", "event")
        )
        if _SPAM_SIGNAL_RE.search(blob):
            return True
    return False


def _placement_split(
    comms: list[PayflowCommunicationModel], delivered: int
) -> tuple[list[dict[str, Any]], bool]:
    """Inbox / Spam / Promotions from real signals only.

    Returns (placement rows, available). Never invents Inbox = all delivered.
    Promotions volume stays 0 — provider does not report tab placement (FE shows N/A).
    """
    empty = [
        {"label": "Inbox", "volume": 0},
        {"label": "Spam", "volume": 0},
        {"label": "Promotions", "volume": 0},
    ]
    if delivered <= 0:
        return empty, False

    email_comms = [
        c
        for c in comms
        if str(getattr(c, "channel", "") or "").strip().lower() == "email"
    ]
    if not email_comms:
        # Channel filter "all" with only SMS — no email placement.
        return empty, False

    spam_ids: set[int] = set()
    for c in email_comms:
        if _has_spam_signal(c):
            spam_ids.add(int(c.id))

    inbox = 0
    for c in email_comms:
        if int(c.id) in spam_ids:
            continue
        opened = int(getattr(c, "opens_count", 0) or 0) > 0
        clicked = int(getattr(c, "clicks_count", 0) or 0) > 0
        engaged = opened or clicked or c.status in {
            PayflowCommStatus.OPENED_READ.value,
            PayflowCommStatus.PAYMENT_LINK_CLICKED.value,
        }
        if engaged:
            inbox += 1

    spam = len(spam_ids)
    inbox = min(delivered, max(0, inbox))
    # Spam reports can arrive after delivery; cap so Inbox + Spam never exceed Delivered.
    spam = min(max(0, delivered - inbox), max(0, spam))
    promotions = 0
    if inbox == 0 and spam == 0:
        return empty, False
    return (
        [
            {"label": "Inbox", "volume": int(inbox)},
            {"label": "Spam", "volume": int(spam)},
            {"label": "Promotions", "volume": int(promotions)},
        ],
        True,
    )


def _money(value: float) -> str:
    if value >= 1_000_000:
        return f"${value / 1_000_000:.2f}M"
    if value >= 1_000:
        return f"${value / 1_000:.1f}K"
    return f"${value:,.0f}"
