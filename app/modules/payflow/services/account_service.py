from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session, joinedload

from app.core.exceptions import ForbiddenError, NotFoundError
from app.infrastructure.database.models import (
    PayflowAccountModel,
    UserModel,
)
from app.modules.payflow.services.access_context_service import AccessContextService
from app.modules.payflow.services.communication_export_service import chosen_portfolios
from app.shared.enums import PayflowCollectionStatus

COLLECTION_WORKFLOWS = [
    "Early Stage Collection",
    "Progressive Reminder",
    "Promise-to-Pay Follow-Up",
    "Payment Plan Monitoring",
    "Escalated Collection",
]


class PayflowAccountService:
    def __init__(self, db: Session):
        self.db = db
        self.access = AccessContextService(db)

    def _visible_client_ids(self, user: UserModel) -> list[int] | None:
        if self.access.is_operations_admin(user):
            return None
        ctx = self.access.build_context(user)
        return list(ctx.get("client_ids") or [])

    def _assert_account_permission(self, user: UserModel, client_id: int) -> None:
        if self.access.is_operations_admin(user):
            return
        if not self.access.can_see_client(user, client_id):
            raise ForbiddenError("Account access denied")
        can_accounts = self.access.can(user, "view_customer_accounts", client_id)
        can_cases = self.access.can(user, "view_collection_cases", client_id)
        if not (can_accounts or can_cases):
            raise ForbiddenError("Account access denied")

    def _serialize(self, row: PayflowAccountModel) -> dict[str, Any]:
        client = row.client
        portfolio = row.portfolio
        return {
            "id": row.id,
            "client_id": row.client_id,
            "client_code": client.code if client else None,
            "client_name": client.name if client else None,
            "portfolio_id": row.portfolio_id,
            "portfolio_name": portfolio.name if portfolio else None,
            "customer_name": row.customer_name,
            "account_reference": row.account_reference,
            "case_reference": row.case_reference,
            "original_balance": float(row.original_balance or 0),
            "outstanding_balance": float(row.outstanding_balance or 0),
            "recovered_balance": float(row.recovered_balance or 0),
            "collection_status": row.collection_status,
            "current_workflow": row.current_workflow,
            "last_action": row.last_action,
            "next_action": row.next_action,
            "human_review": bool(row.human_review),
            "timeline": list(row.timeline or []),
            "ai_decision_context": list(getattr(row, "ai_decision_context", None) or []),

            "portfolio_code": portfolio.code if portfolio else None,
            "customer_first_name": row.customer_first_name,
            "customer_last_name": row.customer_last_name,
            "date_of_birth": row.date_of_birth.isoformat() if row.date_of_birth else None,
            "age_group": row.age_group,
            "employment_status": row.employment_status,
            "income_band": row.income_band,
            "education_level": row.education_level,
            "customer_segment": row.customer_segment,
            "address_line1": row.address_line1,
            "city": row.city,
            "province_state": row.province_state,
            "postal_code": row.postal_code,
            "country_code": row.country_code,
            "region": row.region,
            "email": row.email,
            "phone_mobile": row.phone_mobile,
            "phone_work": row.phone_work,
            "language": row.language,
            "currency_code": row.currency_code,
            "fee_amount": float(row.fee_amount) if row.fee_amount is not None else None,
            "due_date": row.due_date.isoformat() if row.due_date else None,
            "days_past_due": row.days_past_due,
            "last_payment_amount": float(row.last_payment_amount)
            if row.last_payment_amount is not None
            else None,
            "last_payment_date": row.last_payment_date.isoformat() if row.last_payment_date else None,
            "last_payment_is_ptp": row.last_payment_is_ptp,
            "ptp_code": row.ptp_code,
            "ptp_amount": float(row.ptp_amount) if row.ptp_amount is not None else None,
            "ptp_due_date": row.ptp_due_date.isoformat() if row.ptp_due_date else None,
            "account_status": row.account_status,
            "account_category": row.account_category,
            "negative_balance_reason": row.negative_balance_reason,
            "crm_case_id": row.crm_case_id,
            "debtor_id": row.debtor_id,
            "client_reference_number": row.client_reference_number,
            "product_code": row.product_code,
            "date_listed": row.date_listed.isoformat() if row.date_listed else None,
            "date_incurred": row.date_incurred.isoformat() if row.date_incurred else None,
            "delinquency_date": row.delinquency_date.isoformat() if row.delinquency_date else None,
            "paid_amount": float(row.paid_amount) if row.paid_amount is not None else None,
            "settlement_rate": float(row.settlement_rate) if row.settlement_rate is not None else None,
            "commission_rate": float(row.commission_rate) if row.commission_rate is not None else None,
            "last_email_sent_date": row.last_email_sent_date.isoformat()
            if row.last_email_sent_date
            else None,
            "last_sms_sent_date": row.last_sms_sent_date.isoformat()
            if row.last_sms_sent_date
            else None,
            "last_contact_date": row.last_contact_date.isoformat()
            if row.last_contact_date
            else None,
            "provincial_hold": row.provincial_hold,
            "hold_days": row.hold_days,
            "email_consent": row.email_consent,
            "source_updated_at": row.source_updated_at.isoformat()
            if row.source_updated_at
            else None,
            "last_crm_refresh_at": row.last_crm_refresh_at.isoformat()
            if row.last_crm_refresh_at
            else None,
            "created_at": row.created_at,
            "updated_at": row.updated_at,
        }

    def list_accounts(
        self,
        user: UserModel,
        *,
        client_id: int | None = None,
        portfolio_id: int | None = None,
        portfolio_ids: list[int] | None = None,
        status: str | None = None,
        workflow: str | None = None,
        human_review: str | None = None,
        search: str | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> dict[str, Any]:
        # None limit = return full filtered set (backward compatible for nested tabs).
        page_size = max(1, min(int(limit), 500)) if limit is not None else None
        page_offset = max(0, int(offset or 0))
        empty = {
            "accounts": [],
            "intake": self._empty_intake(),
            "workflows": COLLECTION_WORKFLOWS,
            "statuses": [s.value for s in PayflowCollectionStatus],
            "total": 0,
            "limit": page_size if page_size is not None else 0,
            "offset": page_offset,
        }
        allowed = self._visible_client_ids(user)
        q = self.db.query(PayflowAccountModel).options(
            joinedload(PayflowAccountModel.client),
            joinedload(PayflowAccountModel.portfolio),
        )
        if allowed is not None:
            if not allowed:
                return empty
            q = q.filter(
                PayflowAccountModel.client_id.in_(allowed),
                self.access.portfolio_scope(user).clause(
                    PayflowAccountModel.client_id, PayflowAccountModel.portfolio_id
                ),
            )
        if client_id is not None:
            self._assert_account_permission(user, client_id)
            q = q.filter(PayflowAccountModel.client_id == client_id)
        chosen = chosen_portfolios(portfolio_id, portfolio_ids)
        if chosen:
            q = q.filter(PayflowAccountModel.portfolio_id.in_(chosen))
        # Intake strip scope: access + client/portfolio, before status/search filters.
        intake_scope_q = q
        if status:
            q = q.filter(PayflowAccountModel.collection_status == status)
        if workflow:
            q = q.filter(PayflowAccountModel.current_workflow == workflow)
        if human_review == "Yes":
            q = q.filter(PayflowAccountModel.human_review.is_(True))
        elif human_review == "No":
            q = q.filter(PayflowAccountModel.human_review.is_(False))
        if search:
            term = f"%{search.strip()}%"
            q = q.filter(
                (PayflowAccountModel.customer_name.ilike(term))
                | (PayflowAccountModel.account_reference.ilike(term))
                | (PayflowAccountModel.case_reference.ilike(term))
                | (PayflowAccountModel.email.ilike(term))
            )

        rows = q.order_by(PayflowAccountModel.customer_name.asc()).all()
        # Permission filter for supervisors when listing across clients
        if not self.access.is_operations_admin(user):
            rows = [
                r
                for r in rows
                if self.access.can(user, "view_customer_accounts", r.client_id)
                or self.access.can(user, "view_collection_cases", r.client_id)
            ]

        total = len(rows)
        page_rows = (
            rows[page_offset : page_offset + page_size]
            if page_size is not None
            else rows[page_offset:]
        )

        from app.modules.payflow.services.import_service import PayflowImportService

        importer = PayflowImportService(self.db)
        if allowed is None and client_id is None and not chosen:
            # Operations admin, all clients: the latest file overall.
            intake = importer.latest_account_intake()
        else:
            scope = intake_scope_q.with_entities(
                PayflowAccountModel.client_id, PayflowAccountModel.last_crm_refresh_at
            ).all()
            if not self.access.is_operations_admin(user):
                scope = [
                    (cid, at)
                    for cid, at in scope
                    if self.access.can(user, "view_customer_accounts", cid)
                    or self.access.can(user, "view_collection_cases", cid)
                ]
            intake = importer.latest_account_intake(scope=list(scope))

        return {
            "accounts": [self._serialize(r) for r in page_rows],
            "intake": intake,
            "workflows": COLLECTION_WORKFLOWS,
            "statuses": [s.value for s in PayflowCollectionStatus],
            "total": total,
            "limit": page_size if page_size is not None else total,
            "offset": page_offset,
        }

    def get_account(self, user: UserModel, account_id: int) -> dict[str, Any]:
        row = (
            self.db.query(PayflowAccountModel)
            .options(
                joinedload(PayflowAccountModel.client),
                joinedload(PayflowAccountModel.portfolio),
            )
            .filter(PayflowAccountModel.id == account_id)
            .first()
        )
        if not row:
            raise NotFoundError("Account not found")
        self._assert_account_permission(user, row.client_id)
        self.access.assert_account_in_scope(user, row)
        from app.modules.payflow.services.replies.queries import ReplyQueries

        return {**self._serialize(row), **ReplyQueries(self.db).case_fields(user, row)}

    def _empty_intake(self) -> dict[str, Any]:
        return {
            "files": 0,
            "latest_received_at": "—",
            "latest_assigned_at": "—",
            "accounts_in_files": 0,
        }
