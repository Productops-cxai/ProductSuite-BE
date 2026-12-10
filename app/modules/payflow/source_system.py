"""Source system (import lane) helpers: CRM vs ACE.

CRM files follow one global field catalog (crm_catalog.py) and keep today's flow.
ACE files differ per client and will be read through a per-client mapping profile;
until that exists, ACE uploads are refused with a clear message.
"""

from __future__ import annotations

from typing import Any

from app.core.exceptions import ValidationAppError
from app.shared.enums import PayflowSourceSystem

SOURCE_SYSTEM_LABELS: dict[str, str] = {
    PayflowSourceSystem.CRM.value: "CRM",
    PayflowSourceSystem.ACE.value: "ACE",
}

ACE_IMPORT_NOT_READY = (
    "ACE file import is not available yet. ACE files need a per-client mapping, "
    "which is coming in the next phase."
)


def parse_source_system(value: Any, *, default: str | None = None) -> str | None:
    """'CRM' / 'crm' / 'ACE' → canonical value; blank → default; anything else → error."""
    if value is None or str(value).strip() == "":
        return default
    key = str(value).strip().lower()
    if key in SOURCE_SYSTEM_LABELS:
        return key
    raise ValidationAppError("Source system must be CRM or ACE")


def source_system_label(value: str | None) -> str:
    key = (value or PayflowSourceSystem.CRM.value).strip().lower()
    return SOURCE_SYSTEM_LABELS.get(key, key.upper())


def require_crm_lane(value: Any) -> str:
    """Upload endpoints: only the CRM lane exists today."""
    source = parse_source_system(value, default=PayflowSourceSystem.CRM.value)
    if source != PayflowSourceSystem.CRM.value:
        raise ValidationAppError(ACE_IMPORT_NOT_READY)
    return source
