"""What the AI may know when it reads a customer's email or drafts an answer - code, no AI.

Only PayFlow's own records are facts: the balance, payments, payment plan, promise to pay, the client's payment
options and rules, and the account's compliance flags. What the customer writes is their message, never a fact:
"I already paid" is checked against the payments, not believed.

Everything a person wrote (the customer's emails, the agents' answers, the original collection email) is masked
(privacy.py) before it is put here, so the whole context may go to the AI.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session

from app.core.exceptions import NotFoundError
from app.infrastructure.database.models import (
    PayflowAccountModel,
    PayflowCommunicationModel,
    PayflowConversationMessageModel,
    PayflowConversationModel,
    PayflowPaymentPlanInstallmentModel,
    PayflowPaymentTransactionModel,
)
from app.modules.payflow.services.reply_assist.privacy import mask
from app.modules.payflow.services.workflow_condition_runtime import (
    _current_plan,
    _MISSED_INSTALMENT_STATUSES,
    payment_status,
    promise_to_pay_status,
)
from app.modules.payflow.services.workflow_hold_service import WorkflowHoldService
from app.modules.payflow.services.workflow_suggestion.context import load_payment_options
from app.modules.payflow.services.workflow_suggestion.required_wording import required_wording
from app.shared.enums import PayflowPaymentTxnDirection, PayflowPaymentTxnStatus

# The latest messages of the conversation before the one being answered; a long email is cut.
MAX_MESSAGES = 10
MAX_TEXT_CHARS = 3000
# Who wrote a conversation message (an out-of-office answer is left out: nobody wrote it).
AUTHORS = {"customer": "Customer", "agent": "Agent", "ack": "Automatic acknowledgment"}


def build_reply_context(
    db: Session,
    conversation: PayflowConversationModel,
    *,
    message: PayflowConversationMessageModel | None = None,
) -> dict[str, Any]:
    """The context for one customer email of `conversation` (default: the latest one).

    {"customer_message": {"id", "at", "subject", "text"}, "conversation": earlier messages (oldest first, each
    {"from", "at", "text"}), "answers_since": the agents' answers sent after it (same shape), "original_email": the
    collection email the customer answered or None, "account": the facts, "payment_options", "restrictions",
    "required_wording", "brand_name"}.
    """
    account = db.get(PayflowAccountModel, conversation.account_id)
    message = message or latest_customer_message(db, conversation.id)
    if account is None or message is None or message.conversation_id != conversation.id:
        raise NotFoundError("No customer email to answer in this conversation")
    client = account.client
    return {
        "customer_message": {
            "id": message.id,
            "at": _iso(message.at),
            "subject": mask(message.subject, account),
            "text": _text(message, account),
        },
        "conversation": _earlier_messages(db, conversation, message, account),
        "answers_since": _answers_since(db, message, account),
        "original_email": _original_email(db, conversation, account),
        "account": account_facts(db, account),
        "payment_options": load_payment_options(db, account.client_id),
        "restrictions": restrictions(db, account),
        "required_wording": required_wording(db, account.client_id, [account]).get("Email", []),
        "brand_name": (client.brand_name or client.name) if client else None,
    }


def latest_customer_message(db: Session, conversation_id: int) -> PayflowConversationMessageModel | None:
    return (
        db.query(PayflowConversationMessageModel)
        .filter_by(conversation_id=conversation_id, kind="customer")
        .order_by(PayflowConversationMessageModel.at.desc(), PayflowConversationMessageModel.id.desc())
        .first()
    )


def account_facts(db: Session, account: PayflowAccountModel) -> dict[str, Any]:
    """The account as PayFlow's records show it - no name, contact details or account number."""
    return {
        "currency": account.currency_code or (account.client.currency_code if account.client else None) or "USD",
        "outstanding_balance": _money(account.outstanding_balance),
        "original_balance": _money(account.original_balance),
        "paid_so_far": _money(account.recovered_balance),
        "days_past_due": account.days_past_due,
        "due_date": _iso(account.due_date),
        "collection_status": account.collection_status,
        "payment_status": payment_status(db, account),
        "last_payment": _last_payment(db, account),
        "payment_plan": _payment_plan(db, account),
        "promise_to_pay": _promise(account),
    }


def restrictions(db: Session, account: PayflowAccountModel) -> list[str]:
    """What limits the answer: the account's compliance flags, a workflow hold, an email opt-out."""
    profile = account.compliance_profile or {}
    flags = profile.get("flags") or {}
    lines = [f"Account flag: {name}" for name, on in flags.items() if on]
    if account.provincial_hold:
        lines.append("Account is on provincial hold")
    if account.email_consent is False:
        lines.append("Customer opted out of email")
    hold = WorkflowHoldService(db).active_hold(account.id)
    if hold is not None:
        lines.append(f"Automated messages are on hold: {hold.reason}")
    return lines


def _earlier_messages(
    db: Session,
    conversation: PayflowConversationModel,
    message: PayflowConversationMessageModel,
    account: PayflowAccountModel,
) -> list[dict[str, Any]]:
    rows = (
        db.query(PayflowConversationMessageModel)
        .filter(
            PayflowConversationMessageModel.conversation_id == conversation.id,
            PayflowConversationMessageModel.id != message.id,
            PayflowConversationMessageModel.at <= message.at,
            PayflowConversationMessageModel.kind.in_(list(AUTHORS)),
            PayflowConversationMessageModel.send_status != "failed",  # never reached the customer
        )
        .order_by(PayflowConversationMessageModel.at.desc(), PayflowConversationMessageModel.id.desc())
        .limit(MAX_MESSAGES)
        .all()
    )
    return [
        {"from": AUTHORS[row.kind], "at": _iso(row.at), "text": _text(row, account)} for row in reversed(rows)
    ]


def _answers_since(
    db: Session, message: PayflowConversationMessageModel, account: PayflowAccountModel
) -> list[dict[str, Any]]:
    """The agents' answers sent after `message`, oldest first: a new draft must not say them again."""
    rows = (
        db.query(PayflowConversationMessageModel)
        .filter(
            PayflowConversationMessageModel.conversation_id == message.conversation_id,
            PayflowConversationMessageModel.kind == "agent",
            PayflowConversationMessageModel.at >= message.at,
            PayflowConversationMessageModel.id != message.id,
            PayflowConversationMessageModel.send_status != "failed",
        )
        .order_by(PayflowConversationMessageModel.at, PayflowConversationMessageModel.id)
        .limit(MAX_MESSAGES)
        .all()
    )
    return [{"from": AUTHORS[row.kind], "at": _iso(row.at), "text": _text(row, account)} for row in rows]


def _original_email(
    db: Session, conversation: PayflowConversationModel, account: PayflowAccountModel
) -> dict[str, Any] | None:
    comm = (
        db.get(PayflowCommunicationModel, conversation.original_communication_id)
        if conversation.original_communication_id
        else None
    )
    if comm is None:
        return None
    return {
        "purpose": comm.purpose,
        "sent_at": _iso(comm.sent_at),
        "subject": mask(comm.subject, account),
        "text": mask("\n".join(str(line) for line in comm.body_lines or [])[:MAX_TEXT_CHARS], account),
    }


def _last_payment(db: Session, account: PayflowAccountModel) -> dict[str, Any] | None:
    """The latest payment PayFlow received, else the one the client's file reported."""
    txn = (
        db.query(PayflowPaymentTransactionModel)
        .filter(
            PayflowPaymentTransactionModel.account_id == account.id,
            PayflowPaymentTransactionModel.direction == PayflowPaymentTxnDirection.PAYMENT.value,
            PayflowPaymentTransactionModel.status == PayflowPaymentTxnStatus.SUCCEEDED.value,
        )
        .order_by(PayflowPaymentTransactionModel.id.desc())
        .first()
    )
    if txn is not None:
        return {"amount": _money(txn.amount), "date": _iso(txn.completed_at or txn.created_at)}
    if account.last_payment_amount:
        return {"amount": _money(account.last_payment_amount), "date": _iso(account.last_payment_date)}
    return None


def _payment_plan(db: Session, account: PayflowAccountModel) -> dict[str, Any] | None:
    plan = _current_plan(db, account.id)
    if plan is None:
        return None
    missed = (
        db.query(PayflowPaymentPlanInstallmentModel)
        .filter(
            PayflowPaymentPlanInstallmentModel.plan_id == plan.id,
            PayflowPaymentPlanInstallmentModel.status.in_(_MISSED_INSTALMENT_STATUSES),
        )
        .count()
    )
    return {
        "status": plan.status,
        "instalment_amount": _money(plan.installment_amount),
        "frequency": plan.frequency,
        "instalments_total": plan.installments_total,
        "amount_paid": _money(plan.amount_paid),
        "next_due_date": _iso(plan.next_due_date),
        "missed_instalments": missed,
    }


def _promise(account: PayflowAccountModel) -> dict[str, Any] | None:
    status = promise_to_pay_status(account)
    if status == "None":
        return None
    # "Kept" there means any payment before the due date, even one made before the promise: only the
    # client's file saying the last payment kept the promise is sure.
    if status == "Kept" and not account.last_payment_is_ptp:
        status = "Not confirmed"
    return {"amount": _money(account.ptp_amount), "date": _iso(account.ptp_due_date), "status": status}


def _text(row: PayflowConversationMessageModel, account: PayflowAccountModel) -> str:
    """A customer's email without the quoted history under it; anything else as written."""
    text = (row.new_text or row.text) if row.kind == "customer" else row.text
    return mask((text or "").strip()[:MAX_TEXT_CHARS], account)


def _money(value: Any) -> float:
    return round(float(value or 0), 2)


def _iso(value: Any) -> str | None:
    return value.isoformat() if value is not None else None
