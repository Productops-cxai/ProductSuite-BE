"""Daily CRM account file ingest — validate, create/refresh, persist history."""

from __future__ import annotations

import csv
import io
import re
from datetime import date, datetime, timezone
from pathlib import Path
from collections.abc import Callable
from typing import Any

from openpyxl import Workbook, load_workbook
from sqlalchemy.orm import Session, joinedload

from app.core.exceptions import NotFoundError, ValidationAppError
from app.infrastructure.database.models import (
    PayflowAccountModel,
    PayflowClientModel,
    PayflowHumanReviewModel,
    PayflowImportErrorModel,
    PayflowImportRunModel,
    PayflowPaymentPlanModel,
    PayflowPaymentTransactionModel,
    PayflowPortfolioModel,
    UserModel,
)
from app.modules.payflow.services.import_progress import tick_progress
from app.modules.payflow.crm_catalog import (
    ACCOUNT_CRM_DEFAULT_COUNTRY,
    ACCOUNT_CRM_DEFAULT_CURRENCY,
    ACCOUNT_CRM_DEFAULT_PRODUCT,
    ACCOUNT_CRM_RESOLVABLE_REQUIRED,
    ACCOUNT_CRM_STATUSES,
    ACCOUNT_HEADER_ALIASES,
    ACCOUNT_IMPORT_CURRENCIES,
    ACCOUNT_IMPORT_HEADERS,
    ACCOUNT_IMPORT_LANGUAGES,
    ACCOUNT_IMPORT_REQUIRED,
    AGE_GROUPS,
)
from app.modules.payflow.services.ai_suggest_job_service import AiSuggestJobService
from app.shared.enums import (
    PayflowCollectionStatus,
    PayflowPaymentPlanStatus,
    PayflowPaymentTxnDirection,
    PayflowPaymentTxnStatus,
    PayflowPortfolioStatus,
    PayflowReviewStatus,
)

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_PHONE_DIGITS_RE = re.compile(r"\D+")
# CRM Debtor dumps put a broken JSON array in bucket_values (quotes/commas unescaped).
# That splits one logical cell into dozens of CSV fields and shifts address/contact columns.
_BUCKET_VALUES_BROKEN_RE = re.compile(r',(?:"\[\{|\[\{).*?\}\]"{0,3},', re.DOTALL)
_COUNTRY_NAME_TO_ISO = {
    "CA": "CA",
    "CAN": "CA",
    "CANADA": "CA",
    "US": "US",
    "USA": "US",
    "UNITED STATES": "US",
    "UNITED STATES OF AMERICA": "US",
}
_BE_ROOT = Path(__file__).resolve().parents[4]
_UPLOADS = _BE_ROOT / "uploads" / "imports"
_SAMPLE_PATH = _BE_ROOT / "docs" / "samples" / "payflow_daily_accounts_sample.xlsx"

_COLLECTION_BY_LOWER = {s.value.lower(): s.value for s in PayflowCollectionStatus}

_COMPARE_FLOATS = (
    "outstanding_balance",
    "fee_amount",
    "last_payment_amount",
    "ptp_amount",
)

# Word-boundary CRM → PayFlow status hints. Substring checks are unsafe:
# e.g. "paid" in "unpaid" / "closed" in "disclosure" incorrectly became Resolved.
_CRM_STATUS_RESOLVED_RE = re.compile(
    r"\b(paid\s+in\s+full|pif|resolved|settled|closed|paid)\b",
    re.IGNORECASE,
)
_CRM_STATUS_UNPAID_RE = re.compile(r"\b(un[- ]?paid|not\s+paid)\b", re.IGNORECASE)
_CRM_STATUS_PTP_RE = re.compile(r"\b(promise(?:\s+to\s+pay)?|ptp)\b", re.IGNORECASE)
_CRM_STATUS_PLAN_RE = re.compile(r"\b(payment\s+plan|arrangement)\b", re.IGNORECASE)
_CRM_STATUS_REVIEW_RE = re.compile(r"\breview\b", re.IGNORECASE)


def _fuzzy_collection_status(raw: str) -> str | None:
    """Map free-text CRM status labels to PayFlow enums. None = unknown."""
    low = re.sub(r"[_\-]+", " ", (raw or "").strip().lower())
    if not low:
        return None
    # Unpaid / not-paid must never resolve via the "paid" token.
    if _CRM_STATUS_UNPAID_RE.search(low):
        return PayflowCollectionStatus.ACTIVE.value
    if _CRM_STATUS_PTP_RE.search(low):
        return PayflowCollectionStatus.PROMISE_TO_PAY.value
    if _CRM_STATUS_PLAN_RE.search(low):
        return PayflowCollectionStatus.PAYMENT_PLAN.value
    if _CRM_STATUS_REVIEW_RE.search(low):
        return PayflowCollectionStatus.HUMAN_REVIEW.value
    if _CRM_STATUS_RESOLVED_RE.search(low):
        return PayflowCollectionStatus.RESOLVED.value
    return None


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _stamp() -> str:
    return _now().strftime("%d %b %Y, %H:%M")


# Payments that reached PayFlow. One that was later refunded or reversed still
# counts here: its refund / reversal row takes the money back off again.
_COUNTED_PAYMENT_STATUSES = (
    PayflowPaymentTxnStatus.SUCCEEDED.value,
    PayflowPaymentTxnStatus.REFUNDED.value,
    PayflowPaymentTxnStatus.REVERSED.value,
)


def _aware(value: datetime | None) -> datetime | None:
    """UTC-aware datetime (some drivers hand timestamps back without a zone)."""
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _cell(row: tuple, idx: dict[str, int], key: str) -> str:
    i = idx.get(key)
    if i is None or i >= len(row) or row[i] is None:
        return ""
    val = row[i]
    if isinstance(val, datetime):
        if val.tzinfo is None:
            return val.replace(tzinfo=timezone.utc).isoformat()
        return val.isoformat()
    if isinstance(val, date):
        return val.isoformat()
    return str(val).strip()


def _repair_debtor_csv_text(text: str) -> str:
    """Neutralize malformed bucket_values so later columns keep their header alignment."""
    if "bucket_values" not in text.lower() or "[{bucket_name" not in text.lower():
        return text
    return _BUCKET_VALUES_BROKEN_RE.sub(',"",', text)


def _is_shifted_crm_junk(val: str | None) -> bool:
    """True when a cell looks like a fragment from a broken bucket_values JSON blob."""
    if not val:
        return False
    text = str(val).strip()
    if not text:
        return False
    low = text.lower()
    if "{" in text or "}" in text:
        return True
    if any(
        tok in low
        for tok in (
            "bucket_name",
            "paid_amt",
            "adjustment",
            "\"amount\"",
            "initial",
        )
    ):
        return True
    # e.g. `"adjustment": 0.0` after quote stripping left a key:value fragment
    if ":" in text and any(ch.isdigit() for ch in text) and (
        '"' in text or low.endswith(".0") or low in {"0", "0.0", "null"}
    ):
        # Only treat as junk when it also looks like a JSON key fragment
        if any(tok in low for tok in ("paid", "adjust", "amount", "initial", "bucket")):
            return True
    return False


def _normalize_country_code(raw: str, *, crm_number: str) -> str:
    text = (raw or "").strip()
    if not text:
        return ACCOUNT_CRM_DEFAULT_COUNTRY if crm_number else ""
    upper = text.upper()
    if upper in _COUNTRY_NAME_TO_ISO:
        return _COUNTRY_NAME_TO_ISO[upper]
    if len(upper) == 2 and upper.isalpha():
        return upper
    return ACCOUNT_CRM_DEFAULT_COUNTRY if crm_number else upper


def _normalize_phone(raw: str | None) -> str | None:
    """Keep digits only; NANP 10-digit numbers get a leading 1 for SMS readiness."""
    if not raw:
        return None
    digits = _PHONE_DIGITS_RE.sub("", raw)
    if not digits:
        return None
    if len(digits) == 10:
        digits = f"1{digits}"
    if len(digits) < 10 or len(digits) > 15:
        return None
    return digits


def _parse_date(raw: str, field: str) -> date | None:
    if not raw:
        return None
    if isinstance(raw, date) and not isinstance(raw, datetime):
        return raw
    text = str(raw).strip()
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%m/%d/%Y"):
        try:
            return datetime.strptime(text[:10], fmt).date()
        except ValueError:
            continue
    raise ValidationAppError(f"{field} must be a date (YYYY-MM-DD)")


def _parse_datetime(raw: str, field: str) -> datetime | None:
    if not raw:
        return None
    if isinstance(raw, datetime):
        return raw if raw.tzinfo else raw.replace(tzinfo=timezone.utc)
    text = str(raw).strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
        try:
            parsed = datetime.strptime(text[:19] if "T" in text or " " in text else text[:10], fmt)
            return parsed.replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    raise ValidationAppError(f"{field} must be a datetime (ISO-8601)")


def _parse_float(raw: str, field: str, *, required: bool) -> float | None:
    if raw == "" or raw is None:
        if required:
            raise ValidationAppError(f"{field} is required")
        return None
    try:
        return float(str(raw).replace(",", "").replace("$", ""))
    except ValueError as exc:
        raise ValidationAppError(f"{field} must be a number") from exc


def _parse_int(raw: str, field: str) -> int | None:
    if not raw:
        return None
    try:
        return int(float(str(raw).replace(",", "")))
    except ValueError as exc:
        raise ValidationAppError(f"{field} must be a whole number") from exc


def _parse_yn(raw: str, field: str = "value") -> bool | None:
    if not raw:
        return None
    v = raw.strip().upper()
    if v in ("Y", "YES", "TRUE", "1"):
        return True
    if v in ("N", "NO", "FALSE", "0"):
        return False
    raise ValidationAppError(f"{field} must be Y or N")


def _round2(value: float | None) -> float | None:
    if value is None:
        return None
    return round(float(value), 2)


def _fmt_dt(value: datetime | None) -> str:
    if not value:
        return "—"
    local = value
    if local.tzinfo is None:
        local = local.replace(tzinfo=timezone.utc)
    return local.strftime("%d %b %Y, %H:%M")


def _fmt_date(value: date | None) -> str | None:
    return value.isoformat() if value else None


SAMPLE_ACCOUNT_ROWS: list[dict[str, Any]] = [
    {
        "client_code": "paypal",
        "sub_client_code": "paypal-loans",
        "account_id": "PP-10482",
        "customer_first_name": "John",
        "customer_last_name": "Smith",
        "date_of_birth": "1986-03-14",
        "age_group": "35-44",
        "address_line1": "88 Queen St W",
        "city": "Toronto",
        "province_state": "ON",
        "postal_code": "M5H 2N2",
        "country_code": "CA",
        "region": "ON",
        "currency_code": "CAD",
        "outstanding_balance": 3980,
        "original_balance": 5400,
        "fee_amount": 0,
        "email": "john.smith@example.com",
        "phone_mobile": "4165550101",
        "phone_work": "",
        "language": "EN",
        "last_payment_amount": 270,
        "last_payment_date": "2026-09-20",
        "last_payment_is_ptp": "N",
        "ptp_code": "",
        "ptp_amount": "",
        "ptp_due_date": "",
        "due_date": "2026-09-01",
        "days_past_due": 35,
        "account_status": "OPEN",
        "collection_status": "Active",
        "negative_balance_reason": "",
        "account_category": "PERSONAL",
    },
    {
        "client_code": "paypal",
        "sub_client_code": "paypal-loans",
        "account_id": "PP-11903",
        "customer_first_name": "Amina",
        "customer_last_name": "Hassan",
        "date_of_birth": "1994-11-02",
        "age_group": "25-34",
        "address_line1": "12 King St W",
        "city": "Toronto",
        "province_state": "ON",
        "postal_code": "M5H 1A1",
        "country_code": "CA",
        "region": "ON",
        "currency_code": "CAD",
        "outstanding_balance": 2350,
        "original_balance": 2350,
        "fee_amount": 25,
        "email": "amina.hassan@example.com",
        "phone_mobile": "6475550199",
        "phone_work": "",
        "language": "EN",
        "last_payment_amount": "",
        "last_payment_date": "",
        "last_payment_is_ptp": "N",
        "ptp_code": "",
        "ptp_amount": "",
        "ptp_due_date": "",
        "due_date": "2026-10-12",
        "days_past_due": 0,
        "account_status": "OPEN",
        "collection_status": "Active",
        "negative_balance_reason": "",
        "account_category": "PERSONAL",
    },
    {
        "client_code": "paypal",
        "sub_client_code": "paypal-finance",
        "account_id": "PP-10655",
        "customer_first_name": "Marc",
        "customer_last_name": "Tremblay",
        "date_of_birth": "1979-07-22",
        "age_group": "45-54",
        "address_line1": "440 Boul. René-Lévesque",
        "city": "Montreal",
        "province_state": "QC",
        "postal_code": "H2Z 1V7",
        "country_code": "CA",
        "region": "QC",
        "currency_code": "CAD",
        "outstanding_balance": 2870,
        "original_balance": 3120,
        "fee_amount": 0,
        "email": "marc.tremblay@example.com",
        "phone_mobile": "5145550188",
        "phone_work": "5145552200",
        "language": "FR",
        "last_payment_amount": 250,
        "last_payment_date": "2026-09-30",
        "last_payment_is_ptp": "Y",
        "ptp_code": "PTP-OK",
        "ptp_amount": 250,
        "ptp_due_date": "2026-09-30",
        "due_date": "2026-10-15",
        "days_past_due": 0,
        "account_status": "OPEN",
        "collection_status": "Promise to Pay",
        "negative_balance_reason": "",
        "account_category": "PERSONAL",
    },
    {
        "client_code": "canadian-tire",
        "sub_client_code": "ct-triangle",
        "account_id": "CT-20394",
        "customer_first_name": "Priya",
        "customer_last_name": "Nair",
        "date_of_birth": "1991-01-09",
        "age_group": "35-44",
        "address_line1": "55 Albert St",
        "city": "Ottawa",
        "province_state": "ON",
        "postal_code": "K1P 6A4",
        "country_code": "CA",
        "region": "ON",
        "currency_code": "CAD",
        "outstanding_balance": 1180,
        "original_balance": 1275,
        "fee_amount": 0,
        "email": "priya.nair@example.com",
        "phone_mobile": "6135550144",
        "phone_work": "",
        "language": "EN",
        "last_payment_amount": 95,
        "last_payment_date": "2026-10-01",
        "last_payment_is_ptp": "N",
        "ptp_code": "",
        "ptp_amount": "",
        "ptp_due_date": "",
        "due_date": "2026-09-18",
        "days_past_due": 18,
        "account_status": "OPEN",
        "collection_status": "Active",
        "negative_balance_reason": "",
        "account_category": "PERSONAL",
    },
    {
        "client_code": "canadian-tire",
        "sub_client_code": "ct-triangle",
        "account_id": "CT-58841",
        "customer_first_name": "David",
        "customer_last_name": "Chen",
        "date_of_birth": "2000-05-30",
        "age_group": "18-24",
        "address_line1": "900 Burrard St",
        "city": "Vancouver",
        "province_state": "BC",
        "postal_code": "V6Z 2S9",
        "country_code": "CA",
        "region": "BC",
        "currency_code": "CAD",
        "outstanding_balance": 860,
        "original_balance": 860,
        "fee_amount": 15,
        "email": "david.chen@example.com",
        "phone_mobile": "6045550177",
        "phone_work": "",
        "language": "EN",
        "last_payment_amount": "",
        "last_payment_date": "",
        "last_payment_is_ptp": "N",
        "ptp_code": "",
        "ptp_amount": "",
        "ptp_due_date": "",
        "due_date": "2026-10-08",
        "days_past_due": 0,
        "account_status": "OPEN",
        "collection_status": "Active",
        "negative_balance_reason": "",
        "account_category": "PERSONAL",
    },
    {
        "client_code": "northstar-utilities",
        "sub_client_code": "ns-residential",
        "account_id": "NS-30112",
        "customer_first_name": "Helen",
        "customer_last_name": "Park",
        "date_of_birth": "1968-12-11",
        "age_group": "55-64",
        "address_line1": "210 7 Ave SW",
        "city": "Calgary",
        "province_state": "AB",
        "postal_code": "T2P 0W6",
        "country_code": "CA",
        "region": "AB",
        "currency_code": "CAD",
        "outstanding_balance": 515,
        "original_balance": 515,
        "fee_amount": 0,
        "email": "helen.park@example.com",
        "phone_mobile": "4035550122",
        "phone_work": "",
        "language": "EN",
        "last_payment_amount": 80,
        "last_payment_date": "2026-08-15",
        "last_payment_is_ptp": "N",
        "ptp_code": "",
        "ptp_amount": "",
        "ptp_due_date": "",
        "due_date": "2026-09-10",
        "days_past_due": 26,
        "account_status": "OPEN",
        "collection_status": "Active",
        "negative_balance_reason": "",
        "account_category": "PERSONAL",
    },
    {
        "client_code": "northstar-utilities",
        "sub_client_code": "ns-residential",
        "account_id": "NS-30244",
        "customer_first_name": "Robert",
        "customer_last_name": "Singh",
        "date_of_birth": "1954-02-03",
        "age_group": "65+",
        "address_line1": "100 King St E",
        "city": "Hamilton",
        "province_state": "ON",
        "postal_code": "L8N 1A4",
        "country_code": "CA",
        "region": "ON",
        "currency_code": "CAD",
        "outstanding_balance": 0,
        "original_balance": 788,
        "fee_amount": 0,
        "email": "robert.singh@example.com",
        "phone_mobile": "9055550133",
        "phone_work": "",
        "language": "EN",
        "last_payment_amount": 788,
        "last_payment_date": "2026-10-02",
        "last_payment_is_ptp": "N",
        "ptp_code": "",
        "ptp_amount": "",
        "ptp_due_date": "",
        "due_date": "2026-10-02",
        "days_past_due": 0,
        "account_status": "OPEN",
        "collection_status": "Resolved",
        "negative_balance_reason": "",
        "account_category": "PERSONAL",
    },
    {
        "client_code": "paypal",
        "sub_client_code": "paypal-loans",
        "account_id": "PP-11021",
        "customer_first_name": "Sofia",
        "customer_last_name": "Martinez",
        "date_of_birth": "1998-08-19",
        "age_group": "25-34",
        "address_line1": "1 Adelaide St E",
        "city": "Toronto",
        "province_state": "ON",
        "postal_code": "M5C 2V9",
        "country_code": "CA",
        "region": "ON",
        "currency_code": "CAD",
        "outstanding_balance": 1620,
        "original_balance": 2100,
        "fee_amount": 0,
        "email": "sofia.martinez@example.com",
        "phone_mobile": "4165550166",
        "phone_work": "",
        "language": "EN",
        "last_payment_amount": 200,
        "last_payment_date": "2026-09-25",
        "last_payment_is_ptp": "Y",
        "ptp_code": "PTP-PARTIAL",
        "ptp_amount": 200,
        "ptp_due_date": "2026-10-25",
        "due_date": "2026-10-25",
        "days_past_due": 0,
        "account_status": "OPEN",
        "collection_status": "Promise to Pay",
        "negative_balance_reason": "Failed ACH NSF",
        "account_category": "PERSONAL",
    },
    {
        "client_code": "unknown-client",
        "sub_client_code": "sc-x",
        "account_id": "ZX-00419",
        "customer_first_name": "Alex",
        "customer_last_name": "Kim",
        "date_of_birth": "1990-01-01",
        "age_group": "35-44",
        "address_line1": "10 Main St",
        "city": "Toronto",
        "province_state": "ON",
        "postal_code": "M5V 1A1",
        "country_code": "CA",
        "region": "ON",
        "currency_code": "CAD",
        "outstanding_balance": 410,
        "original_balance": 410,
        "fee_amount": 0,
        "email": "alex.kim@example.com",
        "phone_mobile": "4165550000",
        "phone_work": "",
        "language": "EN",
        "last_payment_amount": "",
        "last_payment_date": "",
        "last_payment_is_ptp": "N",
        "ptp_code": "",
        "ptp_amount": "",
        "ptp_due_date": "",
        "due_date": "2026-10-01",
        "days_past_due": 5,
        "account_status": "OPEN",
        "collection_status": "Active",
        "negative_balance_reason": "",
        "account_category": "PERSONAL",
    },
    {
        "client_code": "paypal",
        "sub_client_code": "paypal-loans",
        "account_id": "PP-NOEMAIL",
        "customer_first_name": "Jordan",
        "customer_last_name": "Lee",
        "date_of_birth": "1992-06-06",
        "age_group": "25-34",
        "address_line1": "200 Front St W",
        "city": "Toronto",
        "province_state": "ON",
        "postal_code": "M5V 3K2",
        "country_code": "CA",
        "region": "ON",
        "currency_code": "CAD",
        "outstanding_balance": 640,
        "original_balance": 640,
        "fee_amount": 0,
        "email": "",
        "phone_mobile": "4165550110",
        "phone_work": "",
        "language": "EN",
        "last_payment_amount": "",
        "last_payment_date": "",
        "last_payment_is_ptp": "N",
        "ptp_code": "",
        "ptp_amount": "",
        "ptp_due_date": "",
        "due_date": "2026-09-20",
        "days_past_due": 16,
        "account_status": "OPEN",
        "collection_status": "Active",
        "negative_balance_reason": "",
        "account_category": "PERSONAL",
    },
    {
        "client_code": "paypal",
        "sub_client_code": "paypal-third-party",
        "account_id": "PP-10702",
        "customer_first_name": "Nina",
        "customer_last_name": "Cole",
        "date_of_birth": "1983-09-09",
        "age_group": "35-44",
        "address_line1": "77 Bloor St W",
        "city": "Toronto",
        "province_state": "ON",
        "postal_code": "M5S 1M2",
        "country_code": "CA",
        "region": "ON",
        "currency_code": "CAD",
        "outstanding_balance": 640,
        "original_balance": 640,
        "fee_amount": 0,
        "email": "nina.cole@example.com",
        "phone_mobile": "4165550211",
        "phone_work": "",
        "language": "EN",
        "last_payment_amount": "",
        "last_payment_date": "",
        "last_payment_is_ptp": "N",
        "ptp_code": "",
        "ptp_amount": "",
        "ptp_due_date": "",
        "due_date": "2026-09-12",
        "days_past_due": 24,
        "account_status": "OPEN",
        "collection_status": "Active",
        "negative_balance_reason": "",
        "account_category": "PERSONAL",
    },
    {
        "client_code": "paypal",
        "sub_client_code": "paypal-loans",
        "account_id": "PP-NEG01",
        "customer_first_name": "Sam",
        "customer_last_name": "Wright",
        "date_of_birth": "1975-04-04",
        "age_group": "45-54",
        "address_line1": "5 York St",
        "city": "Toronto",
        "province_state": "ON",
        "postal_code": "M5J 0B1",
        "country_code": "CA",
        "region": "ON",
        "currency_code": "CAD",
        "outstanding_balance": -40,
        "original_balance": 400,
        "fee_amount": 0,
        "email": "sam.wright@example.com",
        "phone_mobile": "4165550440",
        "phone_work": "",
        "language": "EN",
        "last_payment_amount": "",
        "last_payment_date": "",
        "last_payment_is_ptp": "N",
        "ptp_code": "",
        "ptp_amount": "",
        "ptp_due_date": "",
        "due_date": "2026-09-01",
        "days_past_due": 35,
        "account_status": "OPEN",
        "collection_status": "Active",
        "negative_balance_reason": "",
        "account_category": "PERSONAL",
    },
    {
        "client_code": "paypal",
        "sub_client_code": "paypal-loans",
        "account_id": "PP-10482",
        "customer_first_name": "John",
        "customer_last_name": "Smith",
        "date_of_birth": "1986-03-14",
        "age_group": "35-44",
        "address_line1": "88 Queen St W",
        "city": "Toronto",
        "province_state": "ON",
        "postal_code": "M5H 2N2",
        "country_code": "CA",
        "region": "ON",
        "currency_code": "CAD",
        "outstanding_balance": 3980,
        "original_balance": 5400,
        "fee_amount": 0,
        "email": "john.smith@example.com",
        "phone_mobile": "4165550101",
        "phone_work": "",
        "language": "EN",
        "last_payment_amount": 270,
        "last_payment_date": "2026-09-20",
        "last_payment_is_ptp": "N",
        "ptp_code": "",
        "ptp_amount": "",
        "ptp_due_date": "",
        "due_date": "2026-09-01",
        "days_past_due": 35,
        "account_status": "OPEN",
        "collection_status": "Active",
        "negative_balance_reason": "",
        "account_category": "PERSONAL",
    },
]


_SEGMENT_CYCLE = [
    ("Employed", "$40K–$75K", "Bachelor", "Digital preferred"),
    ("Self-employed", "$75K–$120K", "College", "High balance"),
    ("Employed", "$120K+", "Graduate", "Early arrears"),
    ("Unemployed", "Under $40K", "High school", "Hardship"),
    ("Retired", "$40K–$75K", "College", "Promise to pay"),
    ("Employed", "$75K–$120K", "Bachelor", "SMS preferred"),
]


def _enrich_sample_row(index: int, row: dict[str, Any]) -> dict[str, Any]:
    employment, income, education, segment = _SEGMENT_CYCLE[index % len(_SEGMENT_CYCLE)]
    enriched = dict(row)
    enriched.setdefault("employment_status", employment)
    enriched.setdefault("income_band", income)
    enriched.setdefault("education_level", education)
    enriched.setdefault("customer_segment", segment)
    account_id = str(enriched.get("account_id") or f"ACC-{index + 1}")
    enriched.setdefault("product_code", "P4")
    enriched.setdefault("crm_case_id", f"CASE-{account_id}")
    enriched.setdefault("debtor_id", f"DBT-{account_id}")
    enriched.setdefault("client_reference_number", f"CRN-{account_id}")
    enriched.setdefault("date_listed", "2026-08-12")
    enriched.setdefault("last_email_sent_date", "2026-09-20")
    enriched.setdefault("last_sms_sent_date", "2026-09-22")
    enriched.setdefault("last_contact_date", "2026-09-22")
    enriched.setdefault("provincial_hold", "N")
    enriched.setdefault("hold_days", 0)
    enriched.setdefault("email_consent", "Y")
    enriched.setdefault("source_updated_at", "2026-10-05T14:30:00Z")
    return enriched


for _i, _row in enumerate(SAMPLE_ACCOUNT_ROWS):
    SAMPLE_ACCOUNT_ROWS[_i] = _enrich_sample_row(_i, _row)


class PayflowImportService:
    def __init__(self, db: Session):
        self.db = db

    def template_bytes(self, *, include_samples: bool = True) -> bytes:
        wb = Workbook()
        ws = wb.active
        ws.title = "Accounts"
        ws.append(list(ACCOUNT_IMPORT_HEADERS))
        if include_samples:
            for row in SAMPLE_ACCOUNT_ROWS:
                ws.append([row.get(h, "") for h in ACCOUNT_IMPORT_HEADERS])
        readme = wb.create_sheet("README")
        readme.append(["PayFlow daily CRM account file"])
        readme.append(["Frequency: daily. Mode: upsert/refresh (not delete)."])
        readme.append([
            "Sheet Accounts, header row 1. Clients must already exist. "
            "Link accounts by client_code (PayFlow Client.code). "
            "Canaccede 'Client Number' / client_number also resolves via client_code first, "
            "then CRM client_number. sub_client_code is optional — blank = parent-level."
        ])
        readme.append(["Match key: client_code + account_id. Missing accounts in this file are left unchanged (not deleted)."])
        readme.append(["original_balance is applied only when creating an account."])
        readme.append(["Negative outstanding_balance values are coerced to absolute value per CRM contract."])
        readme.append(["account_status CLOSED rows are rejected. Dates YYYY-MM-DD. Y/N flags: last_payment_is_ptp, provincial_hold, email_consent."])
        readme.append(["Optional segmentation: employment_status, income_band, education_level, customer_segment."])
        readme.append([
            "Also: crm_case_id, debtor_id, client_reference_number, product_code*, date_listed, "
            "date_incurred, delinquency_date, paid_amount, settlement_rate, commission_rate, "
            "case_life_status (status fallback), last_*_sent/contact, hold_days, source_updated_at."
        ])
        readme.append(["Required: " + ", ".join(ACCOUNT_IMPORT_REQUIRED)])
        buf = io.BytesIO()
        wb.save(buf)
        return buf.getvalue()

    def write_sample_workbook(self) -> Path:
        _SAMPLE_PATH.parent.mkdir(parents=True, exist_ok=True)
        _SAMPLE_PATH.write_bytes(self.template_bytes(include_samples=True))
        return _SAMPLE_PATH

    def validate_account_file(
        self,
        file_bytes: bytes,
        filename: str,
        progress_cb: Callable[[int, int], None] | None = None,
    ) -> dict[str, Any]:
        """Dry-run validation — no DB writes."""
        safe_name = Path(filename or "upload.xlsx").name
        try:
            idx, data_rows = self._load_account_rows(file_bytes, safe_name)
        except ValidationAppError as exc:
            return self._preview_file_fail(safe_name, self._guess_field(str(exc.message)), str(exc.message))
        except Exception:
            return self._preview_file_fail(
                safe_name,
                "File structure",
                "The file is not a valid CSV or Excel workbook.",
            )

        total_rows = len(data_rows)
        tick_progress(progress_cb, 0, total_rows, force=True)

        lookups = self._build_client_lookups()
        clients = lookups["by_code"]
        portfolios_by_key = lookups["port_by_key"]

        seen_keys: set[tuple[str, str]] = set()
        created = updated = unchanged = failed = 0
        preview: list[dict[str, Any]] = []
        errors: list[dict[str, Any]] = []
        preview_limit = 50

        for row_i, row in enumerate(data_rows, start=1):
            record_id = _cell(row, idx, "account_id") or "Row"
            client_code = _cell(row, idx, "client_code") or _cell(row, idx, "client_number")
            sub_code = _cell(row, idx, "sub_client_code")
            try:
                parsed = self._parse_row(row, idx)
                self._resolve_client_hierarchy(parsed, lookups)
                client_code = parsed["client_code"]
                sub_code = parsed["sub_client_code"]
                key = (parsed["client_code"].lower(), parsed["account_id"].lower())
                if key in seen_keys:
                    raise ValidationAppError("Duplicate record — this account appears twice in the file.")
                seen_keys.add(key)

                client = clients.get(parsed["client_code"].lower())
                if not client:
                    raise ValidationAppError("Unknown Client — this client has not been set up in PayFlow.")
                sub_code = (parsed.get("sub_client_code") or "").strip()
                parsed["sub_client_code"] = sub_code
                portfolio = None
                if sub_code:
                    portfolio = portfolios_by_key.get((client.id, sub_code.lower()))
                    if not portfolio:
                        raise ValidationAppError(
                            "Unknown Sub-Client — this portfolio does not exist for the Client."
                        )

                existing = (
                    self.db.query(PayflowAccountModel)
                    .filter(
                        PayflowAccountModel.client_id == client.id,
                        PayflowAccountModel.account_reference == parsed["account_id"],
                    )
                    .first()
                )
                portfolio_id = portfolio.id if portfolio else None
                action_key = self._classify_account_action(existing, parsed, portfolio_id)
                if action_key == "created":
                    created += 1
                    action_label = "Create"
                elif action_key == "updated":
                    updated += 1
                    action_label = "Update"
                else:
                    unchanged += 1
                    action_label = "No Change"

                if len(preview) < preview_limit:
                    preview.append(
                        self._preview_account_row(
                            parsed,
                            client.name,
                            portfolio.name if portfolio else "—",
                            action_label,
                            existing,
                        )
                    )
            except ValidationAppError as exc:
                failed += 1
                err = {
                    "record_id": record_id or "—",
                    "client": client_code or "—",
                    "sub_client": sub_code or "—",
                    "field": self._guess_field(str(exc.message)),
                    "error": str(exc.message),
                    "status": "Skipped" if "Duplicate" in str(exc.message) else "Rejected",
                }
                errors.append(err)
                if len(preview) < preview_limit:
                    preview.append(
                        {
                            "id": f"err-{record_id}",
                            "record_id": record_id,
                            "client": client_code or "—",
                            "sub_client": sub_code or "—",
                            "client_name": client_code or "—",
                            "sub_client_name": sub_code or "—",
                            "action": "Error",
                            "current_balance": None,
                            "incoming_balance": None,
                            "note": record_id,
                        }
                    )
            tick_progress(progress_cb, row_i, total_rows, force=row_i >= total_rows)

        rejected = sum(1 for e in errors if (e.get("status") or "").lower() == "rejected")
        successful = created + updated + unchanged
        return {
            "ok": True,
            "file_name": safe_name,
            "status": "Ready",
            "message": None,
            "summary": {
                "total": len(data_rows),
                "created": created,
                "updated": updated,
                "unchanged": unchanged,
                "failed": failed,
                "rejected": rejected,
                "successful": successful,
                "new_clients": 0,
                "existing_clients": 0,
                "new_sub_clients": 0,
                "existing_sub_clients": 0,
            },
            "preview": preview,
            "errors": errors,
        }

    def process_account_file(
        self,
        user: UserModel,
        file_bytes: bytes,
        filename: str,
        progress_cb: Callable[[int, int], None] | None = None,
        job_id: int | None = None,
    ) -> tuple[dict[str, Any], list[int]]:
        from app.modules.payflow.services.import_progress import make_progress_cb, report_import_progress

        _UPLOADS.mkdir(parents=True, exist_ok=True)
        safe_name = Path(filename or "upload.xlsx").name
        stored = _UPLOADS / f"{int(_now().timestamp())}-{safe_name}"
        stored.write_bytes(file_bytes)

        run = PayflowImportRunModel(
            kind="account",
            file_name=safe_name,
            stored_path=str(stored.relative_to(_BE_ROOT)).replace("\\", "/"),
            uploaded_by_user_id=user.id,
            uploaded_by_name=user.full_name or user.email,
            status="Uploaded",
        )
        self.db.add(run)
        self.db.flush()

        run.status = "Validating"
        self.db.flush()

        try:
            idx, data_rows = self._load_account_rows(file_bytes, safe_name)
        except ValidationAppError as exc:
            return self._fail_run(run, self._guess_field(str(exc.message)), str(exc.message)), []
        except Exception as exc:
            return (
                self._fail_run(
                    run, "File structure", "The file is not a valid CSV or Excel workbook.", exc
                ),
                [],
            )

        run.status = "Processing"
        run.total_count = len(data_rows)
        run.processed_count = 0
        self.db.flush()
        # Make run id + totals visible to pollers before the long loop.
        self.db.commit()
        self.db.refresh(run)

        if job_id is not None:
            report_import_progress(
                job_id=job_id, run_id=run.id, processed=0, total=len(data_rows)
            )
            # Keep job.import_run_id linked for history.
            from app.infrastructure.database.models import PayflowImportJobModel

            job_row = (
                self.db.query(PayflowImportJobModel)
                .filter(PayflowImportJobModel.id == job_id)
                .first()
            )
            if job_row:
                job_row.import_run_id = run.id
                self.db.commit()

        row_progress = progress_cb or make_progress_cb(job_id=job_id, run_id=run.id)

        lookups = self._build_client_lookups()
        clients = lookups["by_code"]
        portfolios_by_key = lookups["port_by_key"]

        seen_keys: set[tuple[str, str]] = set()
        import_allowed: dict[int, bool] = {}  # client id -> uploader may import for it
        created = updated = unchanged = failed = 0
        touched_portfolios: set[tuple[int, int]] = set()
        touched_parent_clients: set[int] = set()
        total_rows = len(data_rows)

        for row_i, row in enumerate(data_rows, start=1):
            record_id = _cell(row, idx, "account_id") or "Row"
            client_code = _cell(row, idx, "client_code") or _cell(row, idx, "client_number")
            sub_code = _cell(row, idx, "sub_client_code")
            try:
                parsed = self._parse_row(row, idx)
                self._resolve_client_hierarchy(parsed, lookups)
                client_code = parsed["client_code"]
                sub_code = parsed["sub_client_code"]
                key = (parsed["client_code"].lower(), parsed["account_id"].lower())
                if key in seen_keys:
                    raise ValidationAppError("Duplicate record — this account appears twice in the file.")
                seen_keys.add(key)

                client = clients.get(parsed["client_code"].lower())
                if not client:
                    raise ValidationAppError("Unknown Client — this client has not been set up in PayFlow.")
                self._assert_may_import_for(user, client, import_allowed)
                sub_code = (parsed.get("sub_client_code") or "").strip()
                parsed["sub_client_code"] = sub_code
                portfolio = None
                if sub_code:
                    portfolio = portfolios_by_key.get((client.id, sub_code.lower()))
                    if not portfolio:
                        raise ValidationAppError(
                            "Unknown Sub-Client — this portfolio does not exist for the Client."
                        )

                existing = (
                    self.db.query(PayflowAccountModel)
                    .filter(
                        PayflowAccountModel.client_id == client.id,
                        PayflowAccountModel.account_reference == parsed["account_id"],
                    )
                    .first()
                )
                action = self._upsert(existing, client, portfolio, parsed)
                if action == "created":
                    created += 1
                elif action == "updated":
                    updated += 1
                else:
                    unchanged += 1
                if portfolio is not None:
                    touched_portfolios.add((client.id, portfolio.id))
                else:
                    touched_parent_clients.add(client.id)
            except ValidationAppError as exc:
                failed += 1
                self.db.add(
                    PayflowImportErrorModel(
                        run_id=run.id,
                        record_id=record_id or "—",
                        client=client_code or "—",
                        sub_client=sub_code or "—",
                        field=self._guess_field(str(exc.message)),
                        message=str(exc.message),
                        status="Skipped" if "Duplicate" in str(exc.message) else "Rejected",
                    )
                )
            tick_progress(row_progress, row_i, total_rows, force=row_i >= total_rows)

        if created or updated or unchanged:
            run.status = "Completed with Errors" if failed else "Completed"
        else:
            run.status = "Failed"
        run.created_count = created
        run.updated_count = updated
        run.unchanged_count = unchanged
        run.failed_count = failed
        run.processed_count = total_rows
        run.completed_at = _now()

        ai_job_ids: list[int] = []
        if run.status in ("Completed", "Completed with Errors") and (
            touched_portfolios or touched_parent_clients
        ):
            suggest = AiSuggestJobService(self.db)
            pairs: list[tuple[int, int | None]] = [
                (cid, pid) for cid, pid in touched_portfolios
            ]
            pairs.extend((cid, None) for cid in touched_parent_clients)
            ai_job_ids = suggest.enqueue_many(
                pairs,
                trigger="import",
                requested_by_user_id=user.id,
                import_run_id=run.id,
            )
            # New / refreshed accounts must join already-Active workflows. Activate only
            # enrolled the snapshot at activate time; enroll_strategy skips open runs.
            if created or updated:
                try:
                    from app.modules.payflow.services.workflow_execution_service import (
                        WorkflowExecutionService,
                    )

                    WorkflowExecutionService(self.db).enqueue_enrolls_for_scopes(
                        portfolio_pairs=touched_portfolios,
                        parent_client_ids=touched_parent_clients,
                        commit=False,
                    )
                except Exception:  # noqa: BLE001
                    import logging

                    logging.getLogger("app.import").exception(
                        "workflow enroll after import failed run_id=%s", run.id
                    )

        self.db.commit()
        self.db.refresh(run)
        return self._serialize_run(run), ai_job_ids

    def _assert_may_import_for(
        self, user: Any, client: PayflowClientModel, cache: dict[int, bool]
    ) -> None:
        """A file may only touch clients its uploader may import accounts for."""
        if user is None:
            return
        allowed = cache.get(client.id)
        if allowed is None:
            from app.modules.payflow.services.access_context_service import AccessContextService

            allowed = AccessContextService(self.db).can(user, "import_accounts", client.id)
            cache[client.id] = allowed
        if not allowed:
            raise ValidationAppError(
                "Not authorized — you cannot import accounts for this client."
            )

    def list_imports(self, kind: str | None = None, *, owner_id: Any = None) -> dict[str, Any]:
        q = self.db.query(PayflowImportRunModel).options(joinedload(PayflowImportRunModel.errors))
        if kind:
            q = q.filter(PayflowImportRunModel.kind == kind)
        if owner_id is not None:
            q = q.filter(PayflowImportRunModel.uploaded_by_user_id == owner_id)
        rows = q.order_by(PayflowImportRunModel.created_at.desc()).all()
        return {"imports": [self._serialize_run(r) for r in rows]}

    def get_import(self, import_id: int, *, owner_id: Any = None) -> dict[str, Any]:
        row = (
            self.db.query(PayflowImportRunModel)
            .options(joinedload(PayflowImportRunModel.errors))
            .filter(PayflowImportRunModel.id == import_id)
            .first()
        )
        if not row or (owner_id is not None and row.uploaded_by_user_id != owner_id):
            raise NotFoundError("Import not found")
        return self._serialize_run(row)

    def latest_account_intake(
        self, scope: list[tuple[int, datetime | None]] | None = None
    ) -> dict[str, Any]:
        """Latest daily account file for the intake strip.

        ``scope=None`` is the unscoped view (operations admin, no client filter):
        the latest completed account import overall. Otherwise ``scope`` is the
        ``(client_id, last_crm_refresh_at)`` of the accounts the caller may see, and
        the answer comes only from those accounts: the import run that last
        refreshed them, and how many of them it carried. Another client's file
        never shows. (Import runs are not linked to clients; each account's
        refresh time falls inside the run that wrote it.)
        """
        if scope is not None:
            return self._scoped_account_intake(scope)
        row = (
            self.db.query(PayflowImportRunModel)
            .filter(
                PayflowImportRunModel.kind == "account",
                PayflowImportRunModel.status.in_(("Completed", "Completed with Errors")),
            )
            .order_by(PayflowImportRunModel.created_at.desc())
            .first()
        )
        if not row:
            return {
                "files": 0,
                "latest_received_at": "—",
                "latest_assigned_at": "—",
                "accounts_in_files": 0,
            }
        return {
            "files": 1,
            "latest_received_at": _fmt_dt(row.created_at),
            "latest_assigned_at": _fmt_dt(row.completed_at or row.created_at),
            "accounts_in_files": row.created_count + row.updated_count + row.unchanged_count,
        }

    def _scoped_account_intake(self, scope: list[tuple[int, datetime | None]]) -> dict[str, Any]:
        empty = {
            "files": 0,
            "latest_received_at": "—",
            "latest_assigned_at": "—",
            "accounts_in_files": 0,
        }

        def aware(value: datetime | None) -> datetime | None:
            if value is None:
                return None
            return value if value.tzinfo else value.replace(tzinfo=timezone.utc)

        refreshed = [aware(at) for _, at in scope if at is not None]
        if not refreshed:
            return empty
        latest = max(refreshed)
        runs = (
            self.db.query(PayflowImportRunModel)
            .filter(
                PayflowImportRunModel.kind == "account",
                PayflowImportRunModel.status.in_(("Completed", "Completed with Errors")),
            )
            .order_by(PayflowImportRunModel.created_at.desc())
            .all()
        )
        for run in runs:
            start = aware(run.created_at)
            end = aware(run.completed_at) or latest
            if start is None or not (start <= latest <= end):
                continue
            in_file = [at for at in refreshed if start <= at <= end]
            return {
                "files": 1,
                "latest_received_at": _fmt_dt(run.created_at),
                "latest_assigned_at": _fmt_dt(run.completed_at or run.created_at),
                "accounts_in_files": len(in_file),
            }
        return empty

    def _load_account_rows(
        self, file_bytes: bytes, filename: str
    ) -> tuple[dict[str, int], list[tuple[Any, ...]]]:
        lower = (filename or "").lower()
        if lower.endswith(".csv"):
            return self._load_account_csv(file_bytes)
        return self._load_account_xlsx(file_bytes)

    @staticmethod
    def _slug_account_header(raw: str) -> str:
        """Title-Case / spaced CRM headers → snake_case (Account Number → account_number)."""
        key = (raw or "").strip().lower()
        key = key.replace("/", " ").replace("\\", " ")
        key = re.sub(r"[#]+", "", key)
        key = re.sub(r"[^a-z0-9]+", "_", key)
        return re.sub(r"_+", "_", key).strip("_")

    def _normalize_account_headers(self, headers: list[str]) -> list[str]:
        """Map CRM dump headers onto PayFlow names; first occurrence wins.

        Accepts snake_case dumps and Canaccede-style Title Case labels
        (e.g. Client Number, Outstanding Balance) without touching client import.

        Note: Canaccede Accounts "Client Number" often holds PayFlow client_code
        values (e.g. PAYP3P), not formal CRM numbers — resolution prefers code.
        """
        normalized: list[str] = []
        seen: set[str] = set()
        for raw in headers:
            key = (raw or "").strip().lower()
            slug = self._slug_account_header(raw)
            canon = (
                ACCOUNT_HEADER_ALIASES.get(key)
                or ACCOUNT_HEADER_ALIASES.get(slug)
                or slug
                or key
            )
            if canon in seen:
                # Keep a unique placeholder so column indices stay aligned.
                placeholder = f"__dup_{len(normalized)}_{slug or key}"
                normalized.append(placeholder)
                continue
            seen.add(canon)
            normalized.append(canon)
        return normalized

    def _finalize_account_headers(
        self, headers: list[str], data_rows: list[tuple[Any, ...]]
    ) -> tuple[dict[str, int], list[tuple[Any, ...]]]:
        headers = self._normalize_account_headers(headers)
        required = list(ACCOUNT_IMPORT_REQUIRED)
        # Debtor dump style: client_number / Client Number resolves via client_code
        # (preferred) or CRM number; other fields may default.
        if "client_number" in headers:
            required = [h for h in required if h not in ACCOUNT_CRM_RESOLVABLE_REQUIRED]
        missing = [h for h in required if h not in headers]
        if missing:
            raise ValidationAppError(f"Missing required column(s): {', '.join(missing)}")
        idx = {h: i for i, h in enumerate(headers)}
        if not data_rows:
            raise ValidationAppError("No account rows were found.")
        return idx, data_rows

    def _build_client_lookups(self) -> dict[str, Any]:
        clients = list(self.db.query(PayflowClientModel).all())
        portfolios = list(self.db.query(PayflowPortfolioModel).all())
        by_code = {c.code.lower(): c for c in clients if c.code}
        by_crm = {
            (c.crm_client_number or "").strip().lower(): c
            for c in clients
            if (c.crm_client_number or "").strip()
        }
        port_by_key = {(p.client_id, p.code.lower()): p for p in portfolios if p.code}
        port_by_crm = {
            (p.crm_client_number or "").strip().lower(): p
            for p in portfolios
            if (p.crm_client_number or "").strip()
        }
        # Unique portfolio codes only — ambiguous codes are omitted from this map.
        port_by_code: dict[str, PayflowPortfolioModel] = {}
        ambiguous_port_codes: set[str] = set()
        for p in portfolios:
            if not p.code:
                continue
            ck = p.code.lower()
            if ck in ambiguous_port_codes:
                continue
            if ck in port_by_code:
                del port_by_code[ck]
                ambiguous_port_codes.add(ck)
            else:
                port_by_code[ck] = p
        ports_by_client: dict[int, list[PayflowPortfolioModel]] = {}
        for p in portfolios:
            ports_by_client.setdefault(p.client_id, []).append(p)
        return {
            "by_code": by_code,
            "by_crm": by_crm,
            "port_by_key": port_by_key,
            "port_by_crm": port_by_crm,
            "port_by_code": port_by_code,
            "ports_by_client": ports_by_client,
            "clients_by_id": {c.id: c for c in clients},
        }

    def _resolve_client_hierarchy(
        self, parsed: dict[str, Any], lookups: dict[str, Any]
    ) -> None:
        """Fill client_code / optional sub_client_code when the row omits client_code.

        Account ↔ Client linkage is always by PayFlow client_code (Client.code).
        Canaccede Accounts often put that code in a column named Client Number /
        client_number (e.g. PAYP3P). Resolution order when only that column is set:

        1. Client.code (preferred — real Canaccede account dumps)
        2. Portfolio.code (unique sub-client code)
        3. Portfolio.crm_client_number
        4. Client.crm_client_number (formal CRM number dumps)

        Blank sub_client_code = parent-level account (portfolio_id null).
        """
        client_code = (parsed.get("client_code") or "").strip()
        sub_code = (parsed.get("sub_client_code") or "").strip()
        if client_code:
            parsed["client_code"] = client_code
            parsed["sub_client_code"] = sub_code
            return

        crm_num = (parsed.get("client_number") or "").strip()
        if not crm_num:
            raise ValidationAppError(
                "client_code is required (or provide client_number)"
            )
        key = crm_num.lower()

        # 1) Prefer client_code — Accounts "Client Number" usually holds codes.
        client = lookups["by_code"].get(key)
        if client is not None:
            parsed["client_code"] = client.code
            parsed["sub_client_code"] = sub_code
            return

        # 2) Unique portfolio/sub-client code → attach under that portfolio.
        port = lookups["port_by_code"].get(key)
        if port is not None:
            client = lookups["clients_by_id"].get(port.client_id)
            if not client:
                raise ValidationAppError(
                    "Unknown Client — portfolio code is not linked to a PayFlow client."
                )
            parsed["client_code"] = client.code
            parsed["sub_client_code"] = sub_code or port.code
            return

        # 3) Formal CRM number on a portfolio (sub-client).
        port = lookups["port_by_crm"].get(key)
        if port is not None:
            client = lookups["clients_by_id"].get(port.client_id)
            if not client:
                raise ValidationAppError(
                    "Unknown Client — portfolio client_number is not linked to a PayFlow client."
                )
            parsed["client_code"] = client.code
            # Sub-client number in file → that portfolio; otherwise keep any explicit sub code.
            parsed["sub_client_code"] = sub_code or port.code
            return

        # 4) Formal CRM number on a master client.
        client = lookups["by_crm"].get(key)
        if client is not None:
            parsed["client_code"] = client.code
            parsed["sub_client_code"] = sub_code
            return

        raise ValidationAppError(
            "Unknown Client — this client_code / client_number has not been set up in PayFlow."
        )

    def _load_account_csv(
        self, file_bytes: bytes
    ) -> tuple[dict[str, int], list[tuple[Any, ...]]]:
        try:
            text = file_bytes.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise ValidationAppError(
                "The CSV file could not be read. Save it as UTF-8 and try again."
            ) from exc
        text = _repair_debtor_csv_text(text)
        reader = csv.reader(io.StringIO(text))
        rows = list(reader)
        if not rows:
            raise ValidationAppError("The file is empty.")
        headers = [str(h or "").strip().lower() for h in rows[0]]
        data_rows = [
            tuple(row)
            for row in rows[1:]
            if row and any(str(c or "").strip() != "" for c in row)
        ]
        return self._finalize_account_headers(headers, data_rows)

    def _load_account_xlsx(
        self, file_bytes: bytes
    ) -> tuple[dict[str, int], list[tuple[Any, ...]]]:
        try:
            wb = load_workbook(io.BytesIO(file_bytes), data_only=True)
        except Exception as exc:
            raise ValidationAppError("The file is not a valid Excel workbook.") from exc

        ws = wb["Accounts"] if "Accounts" in wb.sheetnames else wb.active
        rows = list(ws.iter_rows(values_only=True))
        if not rows:
            raise ValidationAppError("The file is empty.")

        headers = [str(h or "").strip().lower() for h in rows[0]]
        data_rows = [
            row
            for row in rows[1:]
            if row and any(c is not None and str(c).strip() != "" for c in row)
        ]
        return self._finalize_account_headers(headers, data_rows)

    def _classify_account_action(
        self,
        existing: PayflowAccountModel | None,
        parsed: dict[str, Any],
        portfolio_id: int | None,
    ) -> str:
        if existing is None:
            return "created"
        if self._is_unchanged(existing, parsed, portfolio_id):
            return "unchanged"
        return "updated"

    def _preview_account_row(
        self,
        parsed: dict[str, Any],
        client_name: str,
        portfolio_name: str,
        action_label: str,
        existing: PayflowAccountModel | None,
    ) -> dict[str, Any]:
        account_id = parsed["account_id"]
        current = float(existing.outstanding_balance) if existing else None
        incoming = float(parsed["outstanding_balance"])
        sub_code = (parsed.get("sub_client_code") or "").strip() or "—"
        return {
            "id": account_id,
            "record_id": account_id,
            "client": parsed["client_code"],
            "sub_client": sub_code,
            "client_name": client_name,
            "sub_client_name": portfolio_name or "—",
            "action": action_label,
            "current_balance": current,
            "incoming_balance": incoming,
            "note": account_id,
        }

    def _preview_file_fail(self, file_name: str, field: str, message: str) -> dict[str, Any]:
        return {
            "ok": False,
            "file_name": file_name,
            "status": "Failed",
            "message": message,
            "summary": {
                "total": 0,
                "created": 0,
                "updated": 0,
                "unchanged": 0,
                "failed": 0,
                "rejected": 1,
                "successful": 0,
                "new_clients": 0,
                "existing_clients": 0,
                "new_sub_clients": 0,
                "existing_sub_clients": 0,
            },
            "preview": [],
            "errors": [
                {
                    "record_id": "File",
                    "client": "—",
                    "sub_client": "—",
                    "field": field,
                    "error": message,
                    "status": "Rejected",
                }
            ],
        }

    def _fail_run(self, run: PayflowImportRunModel, field: str, message: str, exc: Exception | None = None) -> dict:
        _ = exc
        run.status = "Failed"
        run.completed_at = _now()
        self.db.add(
            PayflowImportErrorModel(
                run_id=run.id,
                record_id="File",
                client="—",
                sub_client="—",
                field=field,
                message=message,
                status="Rejected",
            )
        )
        self.db.commit()
        self.db.refresh(run)
        return self._serialize_run(run)

    def _parse_row(self, row: tuple, idx: dict[str, int]) -> dict[str, Any]:
        def c(key: str) -> str:
            raw = _cell(row, idx, key)
            if raw.upper() == "NULL":
                return ""
            return raw

        crm_number = c("client_number")
        # CRM debtor dump defaults when columns are missing or corrupted after bucket_values.
        country = _normalize_country_code(c("country_code"), crm_number=crm_number)
        currency = c("currency_code").upper()
        if currency not in ACCOUNT_IMPORT_CURRENCIES:
            # Accept CRM labels: CDN, Canadian Dollars, US Dollar, …
            if currency in {"CDN", "CAD"} or "CAD" in currency or "CANADIAN" in currency:
                currency = "CAD"
            elif "USD" in currency or "US DOLLAR" in currency or currency in {"USD", "US"}:
                currency = "USD"
            elif crm_number:
                currency = ACCOUNT_CRM_DEFAULT_CURRENCY
        product = c("product_code")
        if crm_number:
            # Debtor dump product columns are company/labels, not PayFlow product codes.
            product = ACCOUNT_CRM_DEFAULT_PRODUCT
        elif not product:
            product = ""

        account_status = c("account_status").upper()
        if not account_status and "is_active" in idx:
            active = c("is_active")
            if active in ("1", "TRUE", "YES", "Y"):
                account_status = "OPEN"
            elif active in ("0", "FALSE", "NO", "N"):
                account_status = "CLOSED"
        account_status = account_status or "OPEN"

        # Account debtor contact — collection email/SMS targets. Not client.contact_email.
        email_raw = (c("email") or "").strip().lower()
        # Soft-fill so required check works for CRM dumps.
        values = {
            "client_code": c("client_code"),
            "sub_client_code": c("sub_client_code"),
            "account_id": c("account_id"),
            "product_code": product,
            "customer_first_name": c("customer_first_name"),
            "customer_last_name": c("customer_last_name"),
            "country_code": country,
            "currency_code": currency,
            "outstanding_balance": c("outstanding_balance"),
            "email": email_raw,
        }
        for key in ACCOUNT_IMPORT_REQUIRED:
            if key in ("client_code", "sub_client_code") and crm_number:
                continue
            if not values.get(key):
                raise ValidationAppError(
                    f"{key} is required"
                    + (
                        " (account customer email — used for collection alerts)"
                        if key == "email"
                        else ""
                    )
                )

        email = values["email"]
        if not _EMAIL_RE.match(email):
            raise ValidationAppError(
                "email is not a valid address (account customer email for alerts)"
            )

        outstanding = _parse_float(
            values["outstanding_balance"], "outstanding_balance", required=True
        )
        if outstanding is None:
            raise ValidationAppError("outstanding_balance is required")
        # CRM contract: use absolute value of negative balances.
        if outstanding < 0:
            outstanding = abs(outstanding)

        if len(values["country_code"]) != 2:
            raise ValidationAppError("country_code must be ISO-2 (e.g. CA)")

        if values["currency_code"] not in ACCOUNT_IMPORT_CURRENCIES:
            raise ValidationAppError("currency_code must be CAD or USD")

        language = (c("language") or "EN").upper()
        if language not in ACCOUNT_IMPORT_LANGUAGES:
            if crm_number:
                language = "EN"
            else:
                raise ValidationAppError("language must be EN or FR")

        age_group = c("age_group")
        if age_group and age_group not in AGE_GROUPS:
            raise ValidationAppError("age_group is not a recognised band")

        if account_status not in ACCOUNT_CRM_STATUSES:
            raise ValidationAppError("account_status must be OPEN or CLOSED")
        if account_status == "CLOSED":
            raise ValidationAppError("CLOSED accounts are excluded at intake")

        # Prefer dn_collection_status_name (aliased to collection_status); fall back to case_life_status.
        collection_raw = c("collection_status") or c("case_life_status")
        if _is_shifted_crm_junk(collection_raw):
            # Shifted/corrupt debtor-dump cell after broken bucket_values quoting.
            collection_raw = ""
        if collection_raw:
            collection_status = _COLLECTION_BY_LOWER.get(collection_raw.lower())
            if not collection_status:
                # Light CRM → PayFlow status mapping for common closed/paid labels.
                collection_status = _fuzzy_collection_status(collection_raw)
                if not collection_status:
                    if crm_number:
                        collection_status = PayflowCollectionStatus.ACTIVE.value
                    else:
                        raise ValidationAppError(
                            "collection_status is not a recognised PayFlow status"
                        )
        else:
            collection_status = PayflowCollectionStatus.ACTIVE.value

        province = c("province_state")
        if _is_shifted_crm_junk(province):
            province = ""
        region_raw = c("region")
        if _is_shifted_crm_junk(region_raw):
            region_raw = ""
        region = region_raw or province
        first = values["customer_first_name"]
        last = values["customer_last_name"]

        def safe_text(key: str) -> str | None:
            val = c(key)
            if not val or _is_shifted_crm_junk(val):
                return None
            return val

        return {
            "client_code": values["client_code"],
            "sub_client_code": values["sub_client_code"],
            "client_number": crm_number or None,
            "account_id": values["account_id"],
            "crm_case_id": c("crm_case_id") or c("case_id") or None,
            "debtor_id": c("debtor_id") or c("customer_debtor_id") or None,
            "client_reference_number": c("client_reference_number") or None,
            "product_code": values["product_code"],
            "customer_first_name": first,
            "customer_last_name": last,
            "customer_name": f"{first} {last}".strip(),
            "date_of_birth": self._soft_date(
                c("date_of_birth"), "date_of_birth", soft=bool(crm_number)
            ),
            "age_group": age_group or None,
            "employment_status": c("employment_status") or c("employment_type") or None,
            "income_band": c("income_band") or None,
            "education_level": c("education_level") or None,
            "customer_segment": c("customer_segment") or c("persona") or None,
            "address_line1": safe_text("address_line1"),
            "city": safe_text("city"),
            "province_state": province or None,
            "postal_code": safe_text("postal_code"),
            "country_code": values["country_code"],
            "region": region or None,
            "currency_code": currency,
            "outstanding_balance": outstanding,
            "original_balance": _parse_float(c("original_balance"), "original_balance", required=False),
            "fee_amount": _parse_float(c("fee_amount"), "fee_amount", required=False),
            "email": email,
            "phone_mobile": _normalize_phone(safe_text("phone_mobile")),
            "phone_work": _normalize_phone(safe_text("phone_work")),
            "language": language,
            "date_listed": _parse_date(c("date_listed") or c("placement_date"), "date_listed"),
            "date_incurred": self._soft_date(
                c("date_incurred"), "date_incurred", soft=bool(crm_number)
            ),
            "delinquency_date": self._soft_date(
                c("delinquency_date"), "delinquency_date", soft=bool(crm_number)
            ),
            "paid_amount": _parse_float(c("paid_amount"), "paid_amount", required=False),
            "settlement_rate": _parse_float(c("settlement_rate"), "settlement_rate", required=False),
            "commission_rate": _parse_float(c("commission_rate"), "commission_rate", required=False),
            "last_email_sent_date": self._soft_date(
                c("last_email_sent_date"), "last_email_sent_date", soft=bool(crm_number)
            ),
            "last_sms_sent_date": self._soft_date(
                c("last_sms_sent_date"), "last_sms_sent_date", soft=bool(crm_number)
            ),
            "last_contact_date": self._soft_date(
                c("last_contact_date"), "last_contact_date", soft=bool(crm_number)
            ),
            # Per-account hold only. Canaccede "Client Is Provincial Hold" is ignored
            # (client demographic, not account hold) — see ACCOUNT_HEADER_ALIASES.
            "provincial_hold": self._soft_yn(
                c("provincial_hold") or c("communication_hold"), soft=bool(crm_number)
            ),
            "hold_days": self._soft_int(c("hold_days"), soft=bool(crm_number)),
            "email_consent": self._soft_yn(
                c("email_consent") or c("contact_permission"), soft=bool(crm_number)
            ),
            "source_updated_at": self._soft_datetime(
                c("source_updated_at"), soft=bool(crm_number)
            ),
            "last_payment_amount": _parse_float(c("last_payment_amount"), "last_payment_amount", required=False),
            "last_payment_date": self._soft_date(
                c("last_payment_date"), "last_payment_date", soft=bool(crm_number)
            ),
            "last_payment_is_ptp": self._soft_yn(c("last_payment_is_ptp"), soft=bool(crm_number)),
            "ptp_code": c("ptp_code") or None,
            "ptp_amount": _parse_float(c("ptp_amount"), "ptp_amount", required=False),
            "ptp_due_date": self._soft_date(c("ptp_due_date"), "ptp_due_date", soft=bool(crm_number)),
            "due_date": self._soft_date(c("due_date"), "due_date", soft=bool(crm_number)),
            "days_past_due": self._soft_int(c("days_past_due"), soft=bool(crm_number)),
            "account_status": account_status,
            "collection_status": collection_status,
            "negative_balance_reason": c("negative_balance_reason") or None,
            "account_category": c("account_category") or None,
        }

    @staticmethod
    def _soft_date(raw: str, field: str, *, soft: bool) -> date | None:
        if not raw:
            return None
        try:
            return _parse_date(raw, field)
        except ValidationAppError:
            if soft:
                return None
            raise

    @staticmethod
    def _soft_datetime(raw: str, *, soft: bool) -> datetime | None:
        if not raw:
            return None
        try:
            return _parse_datetime(raw, "source_updated_at")
        except ValidationAppError:
            if soft:
                return None
            raise

    @staticmethod
    def _soft_yn(raw: str, *, soft: bool) -> bool | None:
        if not raw:
            return None
        try:
            return _parse_yn(raw)
        except ValidationAppError:
            if soft:
                return None
            raise

    @staticmethod
    def _soft_int(raw: str, *, soft: bool) -> int | None:
        if not raw:
            return None
        try:
            return _parse_int(raw, "value")
        except ValidationAppError:
            if soft:
                return None
            raise

    def _upsert(
        self,
        existing: PayflowAccountModel | None,
        client: PayflowClientModel,
        portfolio: PayflowPortfolioModel | None,
        parsed: dict[str, Any],
    ) -> str:
        now = _now()
        stamp = now.strftime("%d %b %Y, %H:%M")
        portfolio_id = portfolio.id if portfolio is not None else None
        incoming_original = parsed["original_balance"]
        if existing is None:
            original = incoming_original if incoming_original is not None else parsed["outstanding_balance"]
            recovered = max(0.0, float(original) - float(parsed["outstanding_balance"]))
            row = PayflowAccountModel(
                client_id=client.id,
                portfolio_id=portfolio_id,
                customer_name=parsed["customer_name"],
                account_reference=parsed["account_id"],
                case_reference=f"CASE-{parsed['account_id']}-01",
                original_balance=float(original),
                outstanding_balance=float(parsed["outstanding_balance"]),
                recovered_balance=recovered,
                collection_status=parsed["collection_status"],
                last_action="Created from file upload",
                next_action="Assign workflow",
                human_review=parsed["collection_status"] == PayflowCollectionStatus.HUMAN_REVIEW.value,
                timeline=[
                    {
                        "label": "Created from file upload",
                        "detail": (
                            f"Account {parsed['account_id']} imported from uploaded file "
                            f"(collection_status={parsed['collection_status']})"
                        ),
                        "at": stamp,
                        "source": "file_upload",
                    }
                ],
            )
            self._apply_crm_fields(row, parsed, original_locked=False)
            row.last_crm_refresh_at = now
            row.crm_outstanding_balance = float(parsed["outstanding_balance"])
            self.db.add(row)
            self.db.flush()
            self._ensure_human_review_request(row)
            return "created"

        if self._is_unchanged(existing, parsed, portfolio_id):
            existing.last_crm_refresh_at = now
            if existing.crm_outstanding_balance is None:
                existing.crm_outstanding_balance = float(parsed["outstanding_balance"])
            return "unchanged"

        previous_status = existing.collection_status
        previous_payment_date = existing.last_payment_date
        previous_hold = bool(existing.provincial_hold)

        original = float(existing.original_balance or 0)
        existing.portfolio_id = portfolio_id
        existing.customer_name = parsed["customer_name"]
        # The CRM does not know about payments taken through PayFlow until it posts
        # them, so its balance is reconciled with the PayFlow ledger, not copied.
        existing.outstanding_balance = self._reconcile_balance(existing, parsed)
        existing.recovered_balance = max(0.0, original - existing.outstanding_balance)
        existing.collection_status = self._reconcile_status(
            existing, parsed["collection_status"]
        )
        existing.last_action = "Updated from file upload"
        existing.human_review = (
            existing.collection_status == PayflowCollectionStatus.HUMAN_REVIEW.value
        )
        events = list(existing.timeline or [])
        events.append(
            {
                "label": "Updated from file upload",
                "detail": (
                    f"Outstanding {parsed['outstanding_balance']}; "
                    f"collection_status={parsed['collection_status']}"
                ),
                "at": stamp,
                "source": "file_upload",
            }
        )
        existing.timeline = events[-40:]
        recorded_opt_out = existing.email_consent is False
        self._apply_crm_fields(existing, parsed, original_locked=True)
        # A recorded "no" (unsubscribe link, provider event, staff) stays a "no": a
        # file can withdraw consent but never give it back. Staff can re-consent on
        # the account itself.
        if recorded_opt_out:
            existing.email_consent = False
        existing.last_crm_refresh_at = now
        self._ensure_human_review_request(existing)
        try:
            from app.modules.payflow.services.workflow_execution_service import (
                WorkflowExecutionService,
            )

            WorkflowExecutionService(self.db).on_account_import_changed(
                existing,
                previous_status=previous_status,
                previous_payment_date=previous_payment_date,
                previous_hold=previous_hold,
                commit=False,
            )
        except Exception:  # noqa: BLE001
            import logging

            logging.getLogger("app.import").exception(
                "workflow event hook failed for account_id=%s", existing.id
            )
        return "updated"

    def _reconcile_balance(self, account: PayflowAccountModel, parsed: dict[str, Any]) -> float:
        """Outstanding balance = what the CRM reports minus PayFlow payments it has not posted.

        PayFlow never writes payments back to the CRM, so a file that still shows
        the old balance must not undo a verified payment. The CRM is taken to have
        posted a PayFlow payment once its own number drops by at least that amount
        (oldest payment first) and its extract is newer than the payment
        (``source_updated_at``, when the file carries it).
        """
        file_balance = float(parsed["outstanding_balance"])
        previous_crm = account.crm_outstanding_balance
        account.crm_outstanding_balance = file_balance

        rows = (
            self.db.query(PayflowPaymentTransactionModel)
            .filter(PayflowPaymentTransactionModel.account_id == account.id)
            .order_by(PayflowPaymentTransactionModel.id.asc())
            .all()
        )
        if not rows:
            return file_balance

        def when(txn: PayflowPaymentTransactionModel) -> datetime:
            return _aware(txn.completed_at or txn.created_at) or _now()

        if previous_crm is None:
            # First file since this tracking began: nothing to compare with, so take
            # the CRM number as it is and start counting from here.
            account.crm_posted_through = max(when(t) for t in rows)
            return file_balance

        posted_through = _aware(account.crm_posted_through)
        snapshot_at = _aware(parsed.get("source_updated_at"))
        pending = [
            t
            for t in rows
            if t.direction == PayflowPaymentTxnDirection.PAYMENT.value
            and t.status in _COUNTED_PAYMENT_STATUSES
            and (posted_through is None or when(t) > posted_through)
        ]

        # How far the CRM's own number came down since its last file.
        drop = float(previous_crm) - file_balance
        for txn in pending:
            amount = float(txn.amount or 0)
            if amount <= 0 or drop + 0.005 < amount:
                break
            if snapshot_at is not None and when(txn) > snapshot_at:
                break  # paid after the CRM extract was taken: it cannot be in there
            drop -= amount
            posted_through = when(txn)
        account.crm_posted_through = posted_through

        unposted = 0.0
        for txn in rows:
            if posted_through is not None and when(txn) <= posted_through:
                continue
            amount = float(txn.amount or 0)
            if txn.direction == PayflowPaymentTxnDirection.PAYMENT.value:
                if txn.status in _COUNTED_PAYMENT_STATUSES:
                    unposted += amount
            else:
                unposted -= amount  # refund / reversal of a payment the CRM never saw
        return round(max(0.0, file_balance - max(0.0, unposted)), 2)

    def _reconcile_status(self, account: PayflowAccountModel, file_status: str) -> str:
        """Collection status from the file, unless PayFlow knows something the CRM does not."""
        resolved = PayflowCollectionStatus.RESOLVED.value
        if file_status == resolved:
            return resolved
        if float(account.outstanding_balance or 0) <= 0.005:
            return resolved  # paid off through PayFlow: do not reopen the case
        open_review = (
            self.db.query(PayflowHumanReviewModel.id)
            .filter(
                PayflowHumanReviewModel.account_id == account.id,
                PayflowHumanReviewModel.status.in_(
                    [
                        PayflowReviewStatus.AWAITING_REVIEW.value,
                        PayflowReviewStatus.ON_HOLD.value,
                    ]
                ),
            )
            .first()
        )
        if open_review or file_status == PayflowCollectionStatus.HUMAN_REVIEW.value:
            return PayflowCollectionStatus.HUMAN_REVIEW.value
        open_plan = (
            self.db.query(PayflowPaymentPlanModel.id)
            .filter(
                PayflowPaymentPlanModel.account_id == account.id,
                PayflowPaymentPlanModel.status.in_(
                    [
                        PayflowPaymentPlanStatus.ACTIVE.value,
                        PayflowPaymentPlanStatus.OVERDUE.value,
                    ]
                ),
            )
            .first()
        )
        if open_plan:
            return PayflowCollectionStatus.PAYMENT_PLAN.value
        return file_status

    def _ensure_human_review_request(self, account: PayflowAccountModel) -> None:
        """Enqueue a Human Review row when import marks the case for review."""
        if not account.human_review and account.collection_status != (
            PayflowCollectionStatus.HUMAN_REVIEW.value
        ):
            return
        from app.modules.payflow.services.review_service import PayflowReviewService

        PayflowReviewService(self.db).ensure_review_for_account(
            account,
            reason="High balance treatment",
            proposed_action="Move to stronger collection treatment",
            actor_name="File upload",
            commit=False,
        )

    def _apply_crm_fields(self, row: PayflowAccountModel, parsed: dict[str, Any], *, original_locked: bool) -> None:
        row.customer_first_name = parsed["customer_first_name"]
        row.customer_last_name = parsed["customer_last_name"]
        row.date_of_birth = parsed["date_of_birth"]
        row.age_group = parsed["age_group"]
        row.employment_status = parsed["employment_status"]
        row.income_band = parsed["income_band"]
        row.education_level = parsed["education_level"]
        row.customer_segment = parsed["customer_segment"]
        row.address_line1 = parsed["address_line1"]
        row.city = parsed["city"]
        row.province_state = parsed["province_state"]
        row.postal_code = parsed["postal_code"]
        row.country_code = parsed["country_code"]
        row.region = parsed["region"]
        row.email = parsed["email"]
        row.phone_mobile = parsed["phone_mobile"]
        row.phone_work = parsed["phone_work"]
        row.language = parsed["language"]
        row.currency_code = parsed["currency_code"]
        if not original_locked and parsed["original_balance"] is not None:
            row.original_balance = float(parsed["original_balance"])
        row.fee_amount = parsed["fee_amount"]
        row.due_date = parsed["due_date"]
        row.days_past_due = parsed["days_past_due"]
        row.last_payment_amount = parsed["last_payment_amount"]
        row.last_payment_date = parsed["last_payment_date"]
        row.last_payment_is_ptp = parsed["last_payment_is_ptp"]
        row.ptp_code = parsed["ptp_code"]
        row.ptp_amount = parsed["ptp_amount"]
        row.ptp_due_date = parsed["ptp_due_date"]
        row.account_status = parsed["account_status"]
        row.account_category = parsed["account_category"]
        row.negative_balance_reason = parsed["negative_balance_reason"]
        row.crm_case_id = parsed["crm_case_id"]
        row.debtor_id = parsed["debtor_id"]
        row.client_reference_number = parsed["client_reference_number"]
        row.product_code = parsed["product_code"]
        row.date_listed = parsed["date_listed"]
        row.date_incurred = parsed.get("date_incurred")
        row.delinquency_date = parsed.get("delinquency_date")
        row.paid_amount = parsed.get("paid_amount")
        row.settlement_rate = parsed.get("settlement_rate")
        row.commission_rate = parsed.get("commission_rate")
        row.last_email_sent_date = parsed["last_email_sent_date"]
        row.last_sms_sent_date = parsed["last_sms_sent_date"]
        row.last_contact_date = parsed["last_contact_date"]
        row.provincial_hold = parsed["provincial_hold"]
        row.hold_days = parsed["hold_days"]
        row.email_consent = parsed["email_consent"]
        row.source_updated_at = parsed["source_updated_at"]

    def _is_unchanged(
        self, row: PayflowAccountModel, parsed: dict[str, Any], portfolio_id: int | None
    ) -> bool:
        checks: list[tuple[Any, Any]] = [
            (row.portfolio_id, portfolio_id),
            (row.customer_name, parsed["customer_name"]),
            (
                _round2(
                    row.crm_outstanding_balance
                    if row.crm_outstanding_balance is not None
                    else row.outstanding_balance
                ),
                _round2(parsed["outstanding_balance"]),
            ),
            (row.collection_status, self._reconcile_status(row, parsed["collection_status"])),
            (row.email, parsed["email"]),
            (row.phone_mobile, parsed["phone_mobile"]),
            (row.language, parsed["language"]),
            (row.age_group, parsed["age_group"]),
            (row.employment_status, parsed["employment_status"]),
            (row.income_band, parsed["income_band"]),
            (row.education_level, parsed["education_level"]),
            (row.customer_segment, parsed["customer_segment"]),
            (row.region, parsed["region"]),
            (row.address_line1, parsed["address_line1"]),
            (row.city, parsed["city"]),
            (row.province_state, parsed["province_state"]),
            (row.postal_code, parsed["postal_code"]),
            (row.country_code, parsed["country_code"]),
            (row.currency_code, parsed["currency_code"]),
            (_round2(row.fee_amount), _round2(parsed["fee_amount"])),
            (row.due_date, parsed["due_date"]),
            (row.days_past_due, parsed["days_past_due"]),
            (_round2(row.last_payment_amount), _round2(parsed["last_payment_amount"])),
            (row.last_payment_date, parsed["last_payment_date"]),
            (row.last_payment_is_ptp, parsed["last_payment_is_ptp"]),
            (row.ptp_code, parsed["ptp_code"]),
            (_round2(row.ptp_amount), _round2(parsed["ptp_amount"])),
            (row.ptp_due_date, parsed["ptp_due_date"]),
            (row.account_status, parsed["account_status"]),
            (row.account_category, parsed["account_category"]),
            (row.date_of_birth, parsed["date_of_birth"]),
            (row.crm_case_id, parsed["crm_case_id"]),
            (row.debtor_id, parsed["debtor_id"]),
            (row.client_reference_number, parsed["client_reference_number"]),
            (row.product_code, parsed["product_code"]),
            (row.date_listed, parsed["date_listed"]),
            (row.date_incurred, parsed.get("date_incurred")),
            (row.delinquency_date, parsed.get("delinquency_date")),
            (_round2(row.paid_amount), _round2(parsed.get("paid_amount"))),
            (_round2(row.settlement_rate), _round2(parsed.get("settlement_rate"))),
            (_round2(row.commission_rate), _round2(parsed.get("commission_rate"))),
            (row.last_email_sent_date, parsed["last_email_sent_date"]),
            (row.last_sms_sent_date, parsed["last_sms_sent_date"]),
            (row.last_contact_date, parsed["last_contact_date"]),
            (row.provincial_hold, parsed["provincial_hold"]),
            (row.hold_days, parsed["hold_days"]),
            (row.email_consent, parsed["email_consent"]),
            (row.source_updated_at, parsed["source_updated_at"]),
        ]
        return all(a == b for a, b in checks)

    def _guess_field(self, message: str) -> str:
        for h in ACCOUNT_IMPORT_HEADERS:
            if message.lower().startswith(h) or h in message:
                return h
        if "Unknown Client" in message:
            return "client_code"
        if "Unknown Sub-Client" in message or "portfolio" in message.lower():
            return "sub_client_code"
        if "Duplicate" in message:
            return "account_id"
        return "record"

    def _serialize_run(self, run: PayflowImportRunModel) -> dict[str, Any]:
        errors = [
            {
                "record_id": e.record_id,
                "client": e.client,
                "sub_client": e.sub_client,
                "field": e.field,
                "error": e.message,
                "status": e.status,
            }
            for e in (run.errors or [])
        ]
        rejected = sum(1 for e in errors if (e.get("status") or "").lower() == "rejected")
        successful = run.created_count + run.updated_count + run.unchanged_count
        return {
            "id": run.id,
            "kind": run.kind,
            "file_name": run.file_name,
            "date_time": _fmt_dt(run.created_at),
            "uploaded_by": run.uploaded_by_name,
            "status": run.status,
            "counts": {
                "total": run.total_count,
                "processed": getattr(run, "processed_count", None) or run.total_count,
                "created": run.created_count,
                "updated": run.updated_count,
                "unchanged": run.unchanged_count,
                "failed": run.failed_count,
                "rejected": rejected,
                "successful": successful,
            },
            "errors": errors,
        }


def seed_demo_portfolios(db: Session) -> None:
    specs = [
        ("paypal", "paypal-loans", "PayPal Loans"),
        ("paypal", "paypal-finance", "PayPal Finance"),
        ("canadian-tire", "ct-triangle", "Canadian Tire Triangle Cards"),
        ("northstar-utilities", "ns-residential", "Northstar Residential"),
    ]
    clients = {c.code: c for c in db.query(PayflowClientModel).all()}
    portfolios = db.query(PayflowPortfolioModel).all()
    by_key = {(p.client_id, p.code.lower()): p for p in portfolios}
    for client_code, code, name in specs:
        client = clients.get(client_code)
        if not client:
            continue
        if (client.id, code.lower()) in by_key:
            continue
        db.add(
            PayflowPortfolioModel(
                client_id=client.id,
                code=code,
                name=name,
                status=PayflowPortfolioStatus.ACTIVE.value,
                description="Seeded for daily CRM account import.",
            )
        )
    db.flush()
    # Parent-level accounts (portfolio_id null) are valid — do not force-assign a portfolio.
