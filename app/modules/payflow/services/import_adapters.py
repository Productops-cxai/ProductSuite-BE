"""Account-file adapters: turn a source file's header row into PayFlow column names.

One import engine (validate → upsert → reconcile → AI suggest) sits behind every
adapter; only the "which file column is which PayFlow field" step differs.

- CRM: one global catalog of aliases (crm_catalog.ACCOUNT_HEADER_ALIASES) for all clients.
- ACE: every client's file differs, so it will be read through that client's own
  mapping profile. Not built yet: asking for it raises a clear validation error.
"""

from __future__ import annotations

import re
from typing import Any, Protocol

from app.core.exceptions import ValidationAppError
from app.modules.payflow.crm_catalog import (
    ACCOUNT_CRM_RESOLVABLE_REQUIRED,
    ACCOUNT_HEADER_ALIASES,
    ACCOUNT_IMPORT_REQUIRED,
)
from app.modules.payflow.source_system import parse_source_system, require_crm_lane
from app.shared.enums import PayflowSourceSystem


class AccountFileAdapter(Protocol):
    source_system: str

    def finalize_headers(
        self, headers: list[str], data_rows: list[tuple[Any, ...]]
    ) -> tuple[dict[str, int], list[tuple[Any, ...]]]: ...


def slug_account_header(raw: str) -> str:
    """Title-Case / spaced headers → snake_case (Account Number → account_number)."""
    key = (raw or "").strip().lower()
    key = key.replace("/", " ").replace("\\", " ")
    key = re.sub(r"[#]+", "", key)
    key = re.sub(r"[^a-z0-9]+", "_", key)
    return re.sub(r"_+", "_", key).strip("_")


class CrmAccountAdapter:
    """CRM daily account file: global alias catalog, client resolved per row."""

    source_system = PayflowSourceSystem.CRM.value

    def normalize_headers(self, headers: list[str]) -> list[str]:
        """Map CRM dump headers onto PayFlow names; first occurrence wins.

        Accepts snake_case dumps and Title Case labels (e.g. Client Number,
        Outstanding Balance) without touching client import.

        Note: some CRM account files put PayFlow client_code values (e.g. ABC123) in
        "Client Number", not formal CRM numbers — resolution prefers code.
        """
        normalized: list[str] = []
        seen: set[str] = set()
        for raw in headers:
            key = (raw or "").strip().lower()
            slug = slug_account_header(raw)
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

    def finalize_headers(
        self, headers: list[str], data_rows: list[tuple[Any, ...]]
    ) -> tuple[dict[str, int], list[tuple[Any, ...]]]:
        headers = self.normalize_headers(headers)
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


def account_adapter_for(source_system: Any) -> AccountFileAdapter:
    """The adapter for a source system; ACE is refused until per-client profiles exist."""
    source = parse_source_system(source_system, default=PayflowSourceSystem.CRM.value)
    require_crm_lane(source)
    return CrmAccountAdapter()
