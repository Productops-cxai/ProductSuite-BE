"""Permission sets for customer replies and the built-in Collection Agent role."""

from __future__ import annotations

# (code, name shown in Users & Permissions) — names follow the FE story.
REPLY_PERMISSION_NAMES: tuple[tuple[str, str], ...] = (
    ("view_customer_replies", "View Customer Replies"),
    ("view_conversation_history", "View Complete Conversation History"),
    ("generate_ai_drafts", "Generate AI-Assisted Drafts"),
    ("correct_customer_intent", "Correct Customer Intent"),
    ("send_customer_responses", "Draft and Send Customer Responses"),
    ("close_conversations", "Close Customer Conversations"),
    ("hold_workflows", "Flag and Hold Workflows"),
    ("resume_workflows", "Resume Workflows"),
    ("view_ai_audit_trail", "View AI Interaction & Audit Trail"),
)
REPLY_PERMISSIONS: tuple[str, ...] = tuple(code for code, _name in REPLY_PERMISSION_NAMES)

# The audit trail is supervisory, so agents do not get it.
COLLECTION_AGENT_PERMISSIONS: tuple[str, ...] = (
    "view_client",
    "view_customer_accounts",
    "view_collection_cases",
    "view_communications",
    *(code for code in REPLY_PERMISSIONS if code != "view_ai_audit_trail"),
)

# Everything an admin may ever give the role. An allow-list: a permission added
# later is refused until someone decides agents may have it.
COLLECTION_AGENT_ALLOWED: frozenset[str] = frozenset(
    {
        *COLLECTION_AGENT_PERMISSIONS,
        "view_workflows",
        "view_human_reviews",
        "view_operational_exceptions",
        "view_analytics",
    }
)
