import re
from datetime import datetime
from typing import Any, List, Optional
from uuid import UUID

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator, model_validator

from app.shared.postal import is_valid_postal_code, normalize_postal_code, postal_code_hint

# Canadian postal code: A1A 1A1
_POSTAL_CODE_RE = re.compile(r"^[A-Z]\d[A-Z] \d[A-Z]\d$")


def _checked_postal_code(value: Optional[str], country: Optional[str]) -> Optional[str]:
    """Postal code checked for the client's country.

    Blank comes back as "" (not None) so that clearing the box really clears the
    stored value. With no country in the same request the format cannot be judged
    here; the stored country is checked when the client is activated.
    """
    if value is None:
        return None
    if not value.strip():
        return ""
    if country is None or not country.strip():
        cleaned = value.strip().upper()
        if not is_valid_postal_code(cleaned, "unknown"):
            raise ValueError(postal_code_hint("unknown"))
        return normalize_postal_code(cleaned, None) if is_valid_postal_code(cleaned, None) else cleaned
    if not is_valid_postal_code(value, country):
        raise ValueError(postal_code_hint(country))
    return normalize_postal_code(value, country)


class PayflowRoleSummary(BaseModel):
    id: int
    code: str
    name: str
    scope: str
    description: Optional[str] = None


class AccessContextResponse(BaseModel):
    product_code: str
    user_id: str
    full_name: str
    email: str
    status: str
    role: PayflowRoleSummary
    is_operations_admin: bool
    client_ids: List[int]
    permissions_by_client: dict[str, List[str]]
    all_permissions: List[str]


class MenuItemResponse(BaseModel):
    key: str
    label: str
    route: str
    icon: Optional[str] = None
    sort_order: int
    is_coming_soon: bool = False
    badge: Optional[str] = None


class MenuSectionResponse(BaseModel):
    key: str
    label: str
    sort_order: int
    items: List[MenuItemResponse]


class MenusResponse(BaseModel):
    sections: List[MenuSectionResponse]


class CreatePayflowUserRequest(BaseModel):
    full_name: str = Field(min_length=2, max_length=255)
    email: EmailStr
    role_code: str
    status: Optional[str] = Field(
        default="invited",
        description="invited | active | disabled (Active/Inactive UI maps here)",
    )
    # Deprecated: client assignment is done on client create/edit only.
    client_ids: List[int] = Field(default_factory=list)
    # Deprecated: permissions come from the role when assigned to a client.
    permission_codes: List[str] = Field(default_factory=list)


class PayflowOnboardingStepItem(BaseModel):
    key: str
    label: str
    status: str
    informational: Optional[bool] = False


class PayflowOnboardingProgressItem(BaseModel):
    steps: List[PayflowOnboardingStepItem] = Field(default_factory=list)
    completed_required: int = 0
    total_required: int = 0
    percent: int = 0
    eligible_for_activation: bool = False


class PayflowClientItem(BaseModel):
    id: int
    code: str
    name: str
    category: Optional[str] = None
    industry: Optional[str] = None
    status: str
    status_label: Optional[str] = None
    client_type: Optional[str] = None
    client_type_label: Optional[str] = None
    business_domain: Optional[str] = None
    business_domain_label: Optional[str] = None
    ai_mode: Optional[str] = None
    ai_mode_label: Optional[str] = None
    data_source_type: Optional[str] = None
    # Upstream system of the client's files (import lane): crm | ace.
    source_system: Optional[str] = "crm"
    source_system_label: Optional[str] = "CRM"
    connection_status: Optional[str] = None
    connection_status_label: Optional[str] = None
    supervisors: List[dict] = Field(default_factory=list)
    setup_incomplete: List[str] = Field(default_factory=list)
    setup_issues: List[str] = Field(default_factory=list)
    setup_steps_remaining: int = 0
    onboarding: Optional[PayflowOnboardingProgressItem] = None
    # How the client was first created: add_client | file_upload
    added_through: Optional[str] = None
    added_through_label: Optional[str] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None


class PayflowClientsListResponse(BaseModel):
    clients: List[PayflowClientItem]


class CreatePayflowClientRequest(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    code: str = Field(min_length=1, max_length=64)
    client_type: Optional[str] = "Third Party"
    business_domain: Optional[str] = "Collections"
    industry: Optional[str] = None
    ai_mode: Optional[str] = "Supervised AI"
    data_source_type: Optional[str] = None
    source_system: Optional[str] = None  # crm (default) | ace
    crm_client_number: Optional[str] = None
    contact_name: Optional[str] = None
    contact_title: Optional[str] = None
    contact_email: Optional[str] = None
    contact_phone: Optional[str] = None
    address_line1: Optional[str] = None
    address_line2: Optional[str] = None
    city: Optional[str] = None
    province_state: Optional[str] = None
    country: Optional[str] = None
    postal_code: Optional[str] = None
    correspondence_language: Optional[str] = None
    currency_code: Optional[str] = None

    @model_validator(mode="after")
    def postal_code_format(self):
        if self.postal_code is not None:
            checked = _checked_postal_code(self.postal_code, self.country)
            if checked != self.postal_code:
                self.postal_code = checked
        return self


class MappingUpdateItem(BaseModel):
    source_field: str
    payflow_field: Optional[str] = None
    sample_value: Optional[str] = None
    status: Optional[str] = None


class UpdatePayflowClientRequest(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=255)
    code: Optional[str] = Field(default=None, min_length=1, max_length=64)
    client_type: Optional[str] = None
    business_domain: Optional[str] = None
    industry: Optional[str] = None
    category: Optional[str] = None
    ai_mode: Optional[str] = None
    data_source_type: Optional[str] = None
    source_system: Optional[str] = None  # crm | ace
    connection_status: Optional[str] = None
    crm_system_name: Optional[str] = None
    integration_ref: Optional[str] = None
    crm_client_number: Optional[str] = None
    contact_name: Optional[str] = None
    contact_title: Optional[str] = None
    contact_email: Optional[str] = None
    contact_phone: Optional[str] = None
    address_line1: Optional[str] = None
    address_line2: Optional[str] = None
    city: Optional[str] = None
    province_state: Optional[str] = None
    country: Optional[str] = None
    postal_code: Optional[str] = None
    correspondence_language: Optional[str] = None
    currency_code: Optional[str] = None
    crm_status: Optional[str] = None
    environment: Optional[str] = None
    sync_frequency: Optional[str] = None
    brand_name: Optional[str] = None
    sender_name: Optional[str] = None
    email_from: Optional[str] = None
    sms_sender_id: Optional[str] = None
    channels: Optional[dict] = None
    governance_rules: Optional[List[str]] = None
    # Portal options: allow_pay_in_full, allow_partial, allow_payment_plan, min amounts, plans.
    payment_settings: Optional[dict] = None
    communication_settings: Optional[dict] = None
    # Automated acknowledgment of customer replies: enabled, wait_minutes, template.
    inbound_reply_settings: Optional[dict] = None
    # FR-04 — days of communication history kept visible in search/export (default 30).
    communication_retention_days: Optional[int] = Field(default=None, ge=1, le=3650)
    # Required when shortening retention so existing rows become newly expired (FR-05).
    confirm_retention_shorten: Optional[bool] = False
    mappings: Optional[List[MappingUpdateItem]] = None
    supervisor_user_ids: Optional[List[UUID]] = None

    @model_validator(mode="after")
    def postal_code_format(self):
        if self.postal_code is not None:
            checked = _checked_postal_code(self.postal_code, self.country)
            if checked != self.postal_code:
                self.postal_code = checked
        return self


class CreatePortfolioRequest(BaseModel):
    name: str = Field(max_length=255, description="Portfolio name")
    code: str = Field(max_length=64, description="Portfolio code / reference")
    status: Optional[str] = "onboarding"
    description: Optional[str] = None
    crm_client_number: Optional[str] = None

    @field_validator("name")
    @classmethod
    def name_required(cls, value: str) -> str:
        cleaned = (value or "").strip()
        if not cleaned:
            raise ValueError("Portfolio name is required")
        return cleaned

    @field_validator("code")
    @classmethod
    def code_required(cls, value: str) -> str:
        cleaned = (value or "").strip()
        if not cleaned:
            raise ValueError("Portfolio code / reference is required")
        return cleaned


class UpdatePortfolioRequest(BaseModel):
    name: Optional[str] = Field(default=None, max_length=255)
    code: Optional[str] = Field(default=None, max_length=64)
    status: Optional[str] = None
    description: Optional[str] = None
    crm_client_number: Optional[str] = None

    @field_validator("name")
    @classmethod
    def name_if_set(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return value
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Portfolio name is required")
        return cleaned

    @field_validator("code")
    @classmethod
    def code_if_set(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return value
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Portfolio code / reference is required")
        return cleaned


class UpdatePayflowUserRequest(BaseModel):
    full_name: Optional[str] = Field(default=None, min_length=2, max_length=255)
    email: Optional[EmailStr] = None
    role_code: Optional[str] = None
    confirm_role_change: bool = False


class PayflowUserListItem(BaseModel):
    id: UUID
    full_name: str
    email: str
    role_code: str
    role_name: str
    role_scope: str
    status: str
    status_label: str
    assigned_clients: List[str]
    permission_profile: str
    role_permission_names: List[str] = Field(default_factory=list)
    role_permission_codes: List[str] = Field(default_factory=list)
    last_active: Optional[str] = None  # Today | Yesterday | N days ago | Never
    last_active_at: Optional[datetime] = None
    created_at: Optional[datetime] = None


class PayflowAccessHistoryItem(BaseModel):
    at: datetime
    event: str
    by: str


class PayflowUserDetailResponse(PayflowUserListItem):
    access_history: List[PayflowAccessHistoryItem] = Field(default_factory=list)
    organization_id: int
    organization_name: Optional[str] = None
    activation_link: Optional[str] = None


class PayflowUsersListResponse(BaseModel):
    users: List[PayflowUserListItem]
    total: int
    summary: dict


class PayflowRoleListItem(BaseModel):
    id: int
    code: str
    name: str
    scope: str
    description: Optional[str] = None
    is_built_in: bool
    permission_count: int
    permission_codes: List[str]
    user_count: int


class PayflowRolesListResponse(BaseModel):
    roles: List[PayflowRoleListItem]


class PayflowPermissionItem(BaseModel):
    code: str
    name: str
    group_key: str
    sort_order: int


class PayflowPermissionGroup(BaseModel):
    group_key: str
    group_label: str
    permissions: List[PayflowPermissionItem]


class PayflowPermissionsCatalogResponse(BaseModel):
    groups: List[PayflowPermissionGroup]


class CreatePayflowRoleRequest(BaseModel):
    name: str = Field(min_length=2, max_length=128)
    scope: str = Field(description="platform_wide | client_scoped")
    description: Optional[str] = None
    permission_codes: List[str] = Field(default_factory=list)


class UpdatePayflowRoleRequest(BaseModel):
    name: Optional[str] = Field(default=None, min_length=2, max_length=128)
    description: Optional[str] = None
    permission_codes: Optional[List[str]] = None


class MessageResponse(BaseModel):
    message: str
    activation_link: Optional[str] = None


class AccountTimelineEvent(BaseModel):
    label: str
    detail: str
    at: str


class PayflowAccountItem(BaseModel):
    id: int
    client_id: int
    client_code: Optional[str] = None
    client_name: Optional[str] = None
    portfolio_id: Optional[int] = None
    portfolio_name: Optional[str] = None
    customer_name: str
    account_reference: str
    case_reference: str
    original_balance: float
    outstanding_balance: float
    recovered_balance: float
    collection_status: str
    current_workflow: Optional[str] = None
    last_action: Optional[str] = None
    next_action: Optional[str] = None
    human_review: bool = False
    timeline: List[AccountTimelineEvent] = Field(default_factory=list)
    portfolio_code: Optional[str] = None
    customer_first_name: Optional[str] = None
    customer_last_name: Optional[str] = None
    date_of_birth: Optional[str] = None
    age_group: Optional[str] = None
    employment_status: Optional[str] = None
    income_band: Optional[str] = None
    education_level: Optional[str] = None
    customer_segment: Optional[str] = None
    address_line1: Optional[str] = None
    city: Optional[str] = None
    province_state: Optional[str] = None
    postal_code: Optional[str] = None
    country_code: Optional[str] = None
    region: Optional[str] = None
    email: Optional[str] = None
    phone_mobile: Optional[str] = None
    phone_work: Optional[str] = None
    language: Optional[str] = None
    currency_code: Optional[str] = None
    fee_amount: Optional[float] = None
    due_date: Optional[str] = None
    days_past_due: Optional[int] = None
    last_payment_amount: Optional[float] = None
    last_payment_date: Optional[str] = None
    last_payment_is_ptp: Optional[bool] = None
    ptp_code: Optional[str] = None
    ptp_amount: Optional[float] = None
    ptp_due_date: Optional[str] = None
    account_status: Optional[str] = None
    account_category: Optional[str] = None
    negative_balance_reason: Optional[str] = None
    crm_case_id: Optional[str] = None
    debtor_id: Optional[str] = None
    client_reference_number: Optional[str] = None
    product_code: Optional[str] = None
    date_listed: Optional[str] = None
    date_incurred: Optional[str] = None
    delinquency_date: Optional[str] = None
    paid_amount: Optional[float] = None
    settlement_rate: Optional[float] = None
    commission_rate: Optional[float] = None
    last_email_sent_date: Optional[str] = None
    last_sms_sent_date: Optional[str] = None
    last_contact_date: Optional[str] = None
    provincial_hold: Optional[bool] = None
    hold_days: Optional[int] = None
    email_consent: Optional[bool] = None
    source_updated_at: Optional[str] = None
    last_crm_refresh_at: Optional[str] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None


class AccountsIntakeSummary(BaseModel):
    files: int = 0
    latest_received_at: str = "—"
    latest_assigned_at: str = "—"
    accounts_in_files: int = 0


class PayflowAccountsListResponse(BaseModel):
    accounts: List[PayflowAccountItem]
    intake: AccountsIntakeSummary
    workflows: List[str] = Field(default_factory=list)
    statuses: List[str] = Field(default_factory=list)
    total: int = 0
    limit: int = 50
    offset: int = 0


class IntegrationIssueItem(BaseModel):
    at: str
    summary: str


class IntegrationMappingItem(BaseModel):
    source_field: str
    payflow_field: Optional[str] = None
    sample_value: Optional[str] = None
    status: str


class IntegrationMappingSummary(BaseModel):
    mapped: int = 0
    attention: int = 0
    unmapped: int = 0
    total: int = 0


class PayflowIntegrationItem(BaseModel):
    id: str
    name: str
    category: str
    client_id: Optional[int] = None
    client_name: str
    client_code: Optional[str] = None
    status: str
    last_activity: str
    last_successful: Optional[str] = None
    purpose: str
    data_source: Optional[str] = None
    issues: List[IntegrationIssueItem] = Field(default_factory=list)
    mappings: List[IntegrationMappingItem] = Field(default_factory=list)
    mapping_summary: Optional[IntegrationMappingSummary] = None


class IntegrationsSummary(BaseModel):
    connected: int = 0
    attention: int = 0
    pending: int = 0
    disconnected: int = 0


class PayflowIntegrationsListResponse(BaseModel):
    integrations: List[PayflowIntegrationItem]
    summary: IntegrationsSummary
    categories: List[str] = Field(default_factory=list)
    statuses: List[str] = Field(default_factory=list)


class IntegrationTestResponse(BaseModel):
    message: str
    integration_id: str
    status: str


class ReviewContextItem(BaseModel):
    label: str
    value: str


class ReviewTimelineItem(BaseModel):
    at: str
    label: str


class ReviewHistoryItem(BaseModel):
    at: str
    event: str
    detail: Optional[str] = None
    by: Optional[str] = None


class ReviewCommunicationItem(BaseModel):
    id: int
    code: str
    channel: str
    purpose: str
    status: str
    engagement: Optional[str] = None
    date_label: Optional[str] = None
    time_label: Optional[str] = None
    subject: Optional[str] = None


class ReviewPaymentContext(BaseModel):
    last_payment_amount: Optional[float] = None
    last_payment_date: Optional[str] = None
    last_payment_is_ptp: Optional[bool] = None
    ptp_code: Optional[str] = None
    ptp_amount: Optional[float] = None
    ptp_due_date: Optional[str] = None
    paid_amount: Optional[float] = None


class ReviewExceptionStep(BaseModel):
    id: Optional[str] = None
    title: Optional[str] = None
    kind: Optional[str] = None
    available: bool = True
    message: Optional[str] = None


class ReviewExecutionSummary(BaseModel):
    run_id: Optional[int] = None
    status: Optional[str] = None
    strategy_id: Optional[int] = None
    strategy_name: Optional[str] = None
    strategy_version: Optional[int] = None
    current_step_id: Optional[str] = None
    current_step_title: Optional[str] = None
    current_step_kind: Optional[str] = None
    next_step_id: Optional[str] = None
    next_step_title: Optional[str] = None
    next_scheduled_at: Optional[datetime] = None
    block_reason: Optional[str] = None
    workflow_definition_path: Optional[str] = None


class ReviewMissingRef(BaseModel):
    ref: str
    message: str


class ReviewWorkflowContext(BaseModel):
    strategy_id: Optional[int] = None
    strategy_name: Optional[str] = None
    strategy_code: Optional[str] = None
    strategy_available: Optional[bool] = None
    workflow_version: Optional[int] = None
    exception_step_id: Optional[str] = None
    exception_step: Optional[ReviewExceptionStep] = None
    current_workflow: Optional[str] = None
    collection_status: Optional[str] = None
    last_action: Optional[str] = None
    next_action: Optional[str] = None
    action_blocked: bool = False
    execution: Optional[ReviewExecutionSummary] = None
    workflow_definition_path: Optional[str] = None


class ReviewAuditItem(BaseModel):
    id: int
    event: str
    detail: Optional[str] = None
    actor_name: Optional[str] = None
    before_status: Optional[str] = None
    after_status: Optional[str] = None
    before_values: Optional[dict] = None
    after_values: Optional[dict] = None
    created_at: Optional[datetime] = None


class PayflowReviewItem(BaseModel):
    id: int
    code: str
    client_id: int
    client_code: Optional[str] = None
    client_name: Optional[str] = None
    account_id: int
    customer_name: Optional[str] = None
    account_reference: Optional[str] = None
    case_reference: Optional[str] = None
    portfolio_id: Optional[int] = None
    portfolio_name: Optional[str] = None
    original_balance: float = 0
    outstanding_balance: float = 0
    recovered_balance: float = 0
    days_past_due: int = 0
    current_workflow: Optional[str] = None
    priority: str
    reason: str
    rule_id: Optional[int] = None
    rule_code: Optional[str] = None
    rule_name: Optional[str] = None
    condition_text: Optional[str] = None
    observed_value: Optional[str] = None
    proposed_action: str
    confidence: Optional[float] = None
    explanation: List[str] = Field(default_factory=list)
    context: List[ReviewContextItem] = Field(default_factory=list)
    timeline: List[ReviewTimelineItem] = Field(default_factory=list)
    waiting_minutes: int = 0
    waiting_label: Optional[str] = None
    status: str
    assigned_supervisor: Optional[str] = None
    assigned_user_id: Optional[str] = None
    decided_by_user_id: Optional[str] = None
    decided_at: Optional[datetime] = None
    final_action: Optional[str] = None
    guidance: Optional[str] = None
    rejection_reason: Optional[str] = None
    hold_until: Optional[str] = None
    history: List[ReviewHistoryItem] = Field(default_factory=list)
    audit_trail: List[ReviewAuditItem] = Field(default_factory=list)
    communications: List[ReviewCommunicationItem] = Field(default_factory=list)
    payment_context: Optional[ReviewPaymentContext] = None
    workflow_context: Optional[ReviewWorkflowContext] = None
    available_actions: List[str] = Field(default_factory=list)
    missing_refs: List[ReviewMissingRef] = Field(default_factory=list)
    decision_version: Optional[int] = None
    strategy_id: Optional[int] = None
    workflow_version: Optional[int] = None
    exception_step_id: Optional[str] = None
    exception_step: Optional[ReviewExceptionStep] = None
    can_decide: Optional[bool] = None
    can_modify: Optional[bool] = None
    can_release: Optional[bool] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None


class ReviewsSummary(BaseModel):
    awaiting: int = 0
    high_priority: int = 0
    due_today: int = 0
    on_hold: int = 0


class PayflowReviewsListResponse(BaseModel):
    reviews: List[PayflowReviewItem]
    summary: ReviewsSummary
    page: int = 1
    page_size: int = 50
    total: int = 0
    total_pages: int = 0
    statuses: List[str] = Field(default_factory=list)
    priorities: List[str] = Field(default_factory=list)
    reasons: List[str] = Field(default_factory=list)
    proposed_actions: List[str] = Field(default_factory=list)
    rejection_reasons: List[str] = Field(default_factory=list)
    waiting_buckets: List[str] = Field(default_factory=list)
    sort_by: Optional[str] = None
    sort_dir: Optional[str] = None


class CreateHumanReviewRequest(BaseModel):
    account_id: int
    reason: str
    proposed_action: str
    priority: Optional[str] = "Normal"
    rule_id: Optional[int] = None
    condition_text: Optional[str] = None
    observed_value: Optional[str] = None
    confidence: Optional[float] = None
    explanation: List[str] = Field(default_factory=list)
    context: List[ReviewContextItem] = Field(default_factory=list)
    strategy_id: Optional[int] = None
    workflow_version: Optional[int] = None
    exception_step_id: Optional[str] = None
    assigned_user_id: Optional[str] = None
    assigned_supervisor: Optional[str] = None


class AssignReviewRequest(BaseModel):
    assigned_user_id: Optional[str] = None
    assigned_supervisor: Optional[str] = None


class ApproveReviewRequest(BaseModel):
    note: Optional[str] = None
    decision_version: Optional[int] = None


class ModifyReviewRequest(BaseModel):
    action: str
    guidance: Optional[str] = None
    decision_version: Optional[int] = None


class RejectReviewRequest(BaseModel):
    reason: str
    comment: Optional[str] = None
    decision_version: Optional[int] = None


class HoldReviewRequest(BaseModel):
    until: Optional[str] = None
    reason: Optional[str] = None
    decision_version: Optional[int] = None


class ReleaseReviewRequest(BaseModel):
    note: Optional[str] = None
    decision_version: Optional[int] = None


class RuleConditionItem(BaseModel):
    id: Optional[str] = None
    field: str
    operator: str
    value: str


class RuleHistoryItem(BaseModel):
    at: str
    change: str
    by: str


class RuleRecentTrigger(BaseModel):
    review_id: int
    review_code: str
    customer_name: Optional[str] = None
    account_reference: Optional[str] = None
    client_name: Optional[str] = None
    status: str
    waiting_minutes: int = 0


class PayflowRuleItem(BaseModel):
    id: int
    code: str
    name: str
    description: Optional[str] = None
    rule_type: str
    client_id: Optional[int] = None
    client_code: Optional[str] = None
    client_name: Optional[str] = None
    category: str
    logic: str
    conditions: List[RuleConditionItem] = Field(default_factory=list)
    condition_summary: Optional[str] = None
    action: str
    status: str
    created_by: Optional[str] = None
    triggers_7d: int = 0
    applied_to: List[str] = Field(default_factory=list)
    history: List[RuleHistoryItem] = Field(default_factory=list)
    can_edit: Optional[bool] = None
    recent_triggers: List[RuleRecentTrigger] = Field(default_factory=list)
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None
    last_updated_label: Optional[str] = None


class RulesSummary(BaseModel):
    active: int = 0
    system: int = 0
    client: int = 0
    triggers_7d: int = 0


class RuleFieldCatalogItem(BaseModel):
    label: str
    category: str
    type: str
    options: Optional[List[str]] = None


class PayflowRulesListResponse(BaseModel):
    rules: List[PayflowRuleItem]
    summary: RulesSummary
    can_create: bool = False
    categories: List[str] = Field(default_factory=list)
    actions: List[str] = Field(default_factory=list)
    fields: List[RuleFieldCatalogItem] = Field(default_factory=list)
    statuses: List[str] = Field(default_factory=list)
    types: List[str] = Field(default_factory=list)
    logics: List[str] = Field(default_factory=list)


class CreatePayflowRuleRequest(BaseModel):
    """Create or update a rule. When ``id`` is set, the same POST updates that rule."""

    id: Optional[int] = None
    name: str = Field(min_length=1, max_length=255)
    description: Optional[str] = None
    rule_type: str = "Client Rule"
    client_id: Optional[int] = None
    category: str
    logic: str = "ALL"
    conditions: List[RuleConditionItem] = Field(default_factory=list)
    action: str
    status: str = "Draft"


class StrategyMessageText(BaseModel):
    """A message step's text in one other language (StrategyNodeConfig.translations)."""

    model_config = ConfigDict(extra="ignore")

    subject: Optional[str] = Field(default=None, max_length=255)
    body: Optional[str] = Field(default=None, max_length=5000)
    sms_body: Optional[str] = Field(default=None, max_length=1000)


class StrategyMessageBrief(BaseModel):
    """How the AI planned a message for its audience, before writing it (message_brief.py)."""

    model_config = ConfigDict(extra="ignore")

    approach: Optional[str] = None
    tone: Optional[str] = None
    length: Optional[str] = None
    subject_style: Optional[str] = None
    lead_option: Optional[str] = None
    call_to_action: Optional[str] = None
    why: Optional[str] = None


class StrategyMessageVersion(BaseModel):
    """A message step's text for one audience, e.g. "age_65_plus" (StrategyNodeConfig.versions)."""

    model_config = ConfigDict(extra="ignore")

    label: Optional[str] = None
    subject: Optional[str] = Field(default=None, max_length=255)
    body: Optional[str] = Field(default=None, max_length=5000)
    sms_body: Optional[str] = Field(default=None, max_length=1000)
    tone: Optional[str] = Field(default=None, max_length=32)
    brief: Optional[StrategyMessageBrief] = None
    translations: Optional[dict[str, StrategyMessageText]] = None
    # Pending Review | Reviewed | Modified — independent per variant (FR-06).
    review_status: Optional[str] = Field(default=None, max_length=64)
    # {"dimension": "age"|"country"|"region", "criteria": {...}}
    segment: Optional[dict] = None
    content_origin: Optional[str] = Field(default=None, max_length=64)


class StrategyNodeConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")

    channel: Optional[str] = None
    purpose: Optional[str] = None
    reference_event: Optional[str] = None
    amount: Optional[float] = None
    unit: Optional[str] = None
    direction: Optional[str] = None
    attribute: Optional[str] = None
    operator: Optional[str] = None
    value: Optional[str] = None
    action: Optional[str] = None
    outcome: Optional[str] = None
    note: Optional[str] = None
    # Human Review steps: the reason shown on the review the step opens.
    review_reason: Optional[str] = Field(default=None, max_length=255)
    template_id: Optional[str] = None
    # Communication steps: the step's own message text (no text → the template is sent).
    subject: Optional[str] = Field(default=None, max_length=255)
    body: Optional[str] = Field(default=None, max_length=5000)
    # A step without a channel (AI "contact" step): subject + body are the email, sms_body the SMS;
    # the worker picks the channel for each customer.
    sms_body: Optional[str] = Field(default=None, max_length=1000)
    tone: Optional[str] = Field(default=None, max_length=32)
    # The same message in other languages, keyed by account language code: {"FR": {subject, body, sms_body}}.
    # The worker sends the customer's language when there is a version for it, else the text above.
    translations: Optional[dict[str, StrategyMessageText]] = None
    # How the AI planned the text above (its audience: the accounts without a version of their own).
    brief: Optional[StrategyMessageBrief] = None
    # The same message written for an audience, keyed by audience (audiences.py), e.g. "age_65_plus".
    # Each has its own text, brief and translations; customers outside every audience get the text above.
    versions: Optional[dict[str, StrategyMessageVersion]] = None
    # Review status of the Main / Default text (same values as StrategyMessageVersion.review_status).
    review_status: Optional[str] = Field(default=None, max_length=64)
    # Adaptive B3: orphan Communication used as a situation-specific follow-up (swap target).
    # email_not_opened | opened_not_clicked | clicked_not_paid | payment_failed | payment_partial | no_activity
    # | plan_setup_not_finished
    follow_up_for: Optional[str] = Field(default=None, max_length=64)
    # Which text of that situation: 1 (or unset) the first time, 2 the repeat when it happens again, ...
    follow_up_level: Optional[int] = Field(default=None, ge=1, le=9)

    @field_validator("subject", "body", "sms_body", "tone")
    @classmethod
    def blank_is_none(cls, value: Optional[str]) -> Optional[str]:
        """An empty text box means "no own text", not a change."""
        cleaned = (value or "").strip()
        return cleaned or None


class StrategyStepItem(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: Optional[str] = None
    kind: str
    title: str
    origin: Optional[str] = None
    disabled: bool = False
    config: Optional[StrategyNodeConfig] = None
    next: Optional[str] = None
    yes: Optional[str] = None
    no: Optional[str] = None
    # Legacy flat fields (still accepted / returned for compatibility)
    channel: Optional[str] = None
    purpose: Optional[str] = None
    timing: Optional[str] = None
    detail: Optional[str] = None


class StrategySegment(BaseModel):
    age_band: Optional[str] = None
    postal_region: Optional[str] = None
    balance_band: Optional[str] = None
    delinquency: Optional[str] = None
    language: Optional[str] = None
    tenure: Optional[str] = None


class StrategyVersionItem(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: Optional[int] = None  # payflow_strategy_versions.id when from immutable table
    version: int
    date: str
    note: str
    status: Optional[str] = None
    origin: Optional[str] = None
    approved_by: Optional[str] = None
    approval_date: Optional[str] = None
    steps: Optional[List[Any]] = None
    segment: Optional[dict] = None
    changes: List[str] = Field(default_factory=list)
    reviewer_note: Optional[str] = None  # why the reviewer approved / edited (optional)


class StrategyStats(BaseModel):
    steps: int = 0
    branches: int = 0
    emails: int = 0
    sms: int = 0
    follow_ups: int = 0
    payment_actions: int = 0
    case_actions: int = 0


class StrategyContextItem(BaseModel):
    label: str
    value: str


class StrategyMessageTemplate(BaseModel):
    id: str
    name: str
    channel: str
    purpose: str
    subject: Optional[str] = None
    body: str


class StrategyCatalog(BaseModel):
    channels: List[str] = Field(default_factory=list)
    message_purposes: List[str] = Field(default_factory=list)
    reference_events: List[str] = Field(default_factory=list)
    time_units: List[str] = Field(default_factory=list)
    time_directions: List[str] = Field(default_factory=list)
    condition_attributes: List[str] = Field(default_factory=list)
    condition_operators: List[str] = Field(default_factory=list)
    condition_values: dict[str, List[str]] = Field(default_factory=dict)
    case_actions: List[str] = Field(default_factory=list)
    payment_actions: List[str] = Field(default_factory=list)
    outcomes: List[str] = Field(default_factory=list)
    age_bands: List[str] = Field(default_factory=list)
    postal_regions: List[str] = Field(default_factory=list)
    balance_bands: List[str] = Field(default_factory=list)
    delinquency_bands: List[str] = Field(default_factory=list)
    language_preferences: List[str] = Field(default_factory=list)
    tenure_bands: List[str] = Field(default_factory=list)
    excluded_targeting_attributes: List[str] = Field(default_factory=list)
    message_templates: List[StrategyMessageTemplate] = Field(default_factory=list)


class PayflowStrategyItem(BaseModel):
    id: int
    code: str
    name: str
    client_id: int
    client_code: Optional[str] = None
    client_name: Optional[str] = None
    portfolio_id: Optional[int] = None
    portfolio_name: Optional[str] = None
    status: str
    origin: str
    source: str = "Human Created"
    adaptive: bool = True
    version: int = 1
    summary: Optional[str] = None
    coverage: Optional[str] = None
    cases_covered: Optional[int] = None
    segment: dict = Field(default_factory=dict)
    entry_node_id: Optional[str] = None
    steps: List[StrategyStepItem] = Field(default_factory=list)
    stats: StrategyStats = Field(default_factory=StrategyStats)
    ai_context: List[StrategyContextItem] = Field(default_factory=list)
    ai_proposal_snapshot: Optional[dict] = None
    # Segmentation rules snapshotted when variants were generated (FR-10 / AC17).
    segmentation_snapshot: Optional[dict] = None
    revision_of_id: Optional[int] = None  # Regenerate: the workflow this one was regenerated from
    replaced_by_id: Optional[int] = None  # Regenerate: the newest version made from this one (it is then Rejected)
    versions: List[StrategyVersionItem] = Field(default_factory=list)
    approved_by: Optional[str] = None
    approval_date: Optional[str] = None
    reviewed_by: Optional[str] = None
    created_by: Optional[str] = None
    human_modified: bool = False
    awaiting_review: bool = False
    last_updated_label: Optional[str] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None


class PayflowTextWarning(BaseModel):
    """A problem with a message text a person wrote - the checks the AI's own text passes. Never blocks the save."""

    step_id: str
    text: str  # which of the step's texts: "main" or an audience version, e.g. "age_65_plus"
    channel: str  # the part with the problem: "Email" or "SMS"
    problem: str


class PayflowStrategyUpdateItem(PayflowStrategyItem):
    """POST /workflows/{id}/update: the saved workflow, and problems with the texts this save changed."""

    text_warnings: List[PayflowTextWarning] = Field(default_factory=list)


class WorkflowTextAudience(BaseModel):
    """Who gets one of a workflow's texts, from today's accounts - totals only, never one person."""

    key: str  # "main" or an audience version, e.g. "age_65_plus"
    label: str  # "Main text", "Age 65 and over"
    accounts: int
    # Shares in % of the accounts and averages: age, regions, countries, languages, avg_balance, balance_bands,
    # partly_paid_pct, avg_days_past_due, with_email_pct, with_mobile_pct, contact_history
    # (workflow_suggestion/audiences.py: audience_profile + reach_profile)
    profile: dict = Field(default_factory=dict)


class WorkflowAudiencesResponse(BaseModel):
    """GET /workflows/{id}/audiences: the context of the main text and of each audience version."""

    workflow_id: int
    accounts: int  # the workflow's eligible accounts today
    situation: Optional[str] = None  # the segment's situation (e.g. "Payment Plan"); None for an ordinary segment
    texts: List[WorkflowTextAudience] = Field(default_factory=list)


class StrategiesSummary(BaseModel):
    total: int = 0
    ai_proposed: int = 0
    draft: int = 0
    under_review: int = 0
    approved: int = 0
    active: int = 0
    inactive: int = 0
    awaiting_review: int = 0


class PayflowStrategiesListResponse(BaseModel):
    strategies: List[PayflowStrategyItem]
    summary: StrategiesSummary
    statuses: List[str] = Field(default_factory=list)
    step_kinds: List[str] = Field(default_factory=list)
    origins: List[str] = Field(default_factory=list)
    sources: List[str] = Field(default_factory=list)
    catalog: StrategyCatalog = Field(default_factory=StrategyCatalog)


class CreatePayflowStrategyRequest(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    client_id: int
    # Null = client-level workflow for parent accounts (no sub-client).
    portfolio_id: Optional[int] = None
    summary: Optional[str] = None
    coverage: Optional[str] = None
    cases_covered: Optional[int] = None
    segment: Optional[dict] = None
    steps: List[StrategyStepItem] = Field(default_factory=list)
    entry_node_id: Optional[str] = None
    status: Optional[str] = None
    source: Optional[str] = None
    # Adaptive B3: default on unless the client explicitly turns it off.
    adaptive: Optional[bool] = True
    ai_context: Optional[List[StrategyContextItem]] = None


class UpdatePayflowStrategyRequest(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=255)
    summary: Optional[str] = None
    coverage: Optional[str] = None
    cases_covered: Optional[int] = None
    segment: Optional[dict] = None
    steps: Optional[List[StrategyStepItem]] = None
    entry_node_id: Optional[str] = None
    # Adaptive toggle does not force re-review (any status except Rejected).
    adaptive: Optional[bool] = None
    note: Optional[str] = Field(default=None, max_length=2000, description="Optional: why this edit was made")


class ApproveStrategyRequest(BaseModel):
    note: Optional[str] = Field(default=None, max_length=2000, description="Optional: why it was approved")


class ActivateStrategyRequest(BaseModel):
    note: Optional[str] = Field(
        default=None,
        max_length=2000,
        description="Optional: why this workflow is being activated",
    )


class RejectStrategyRequest(BaseModel):
    note: Optional[str] = None


class CommEventItem(BaseModel):
    at: str
    label: str
    detail: Optional[str] = None


class PayflowCommunicationItem(BaseModel):
    id: int
    code: str
    client_id: int
    client_code: Optional[str] = None
    client_name: Optional[str] = None
    portfolio_id: Optional[int] = None
    portfolio_name: Optional[str] = None
    account_id: int
    customer_name: Optional[str] = None
    account_reference: Optional[str] = None
    case_reference: Optional[str] = None
    case_status: Optional[str] = None
    channel: str
    purpose: str
    status: str
    workflow_name: Optional[str] = None
    strategy_id: Optional[int] = None
    engagement: Optional[str] = None
    engagement_tracking: Optional[str] = None
    date_bucket: Optional[str] = None
    date_label: Optional[str] = None
    time_label: Optional[str] = None
    subject: Optional[str] = None
    body_lines: List[str] = Field(default_factory=list)
    payment_link: bool = False
    payment_link_url: Optional[str] = None
    why_message: Optional[str] = None
    why_channel: Optional[str] = None
    why_timing: Optional[str] = None
    events: List[CommEventItem] = Field(default_factory=list)
    balance: float = 0
    review_id: Optional[int] = None
    drop_off_segment: Optional[str] = None
    brand_name: Optional[str] = None
    sender_name: Optional[str] = None
    email_from: Optional[str] = None
    # Send-time From actually used (does not follow later sender changes).
    from_email: Optional[str] = None
    from_name: Optional[str] = None
    sender_identity_id: Optional[int] = None
    from_failover: bool = False
    sms_sender_id: Optional[str] = None
    provider: Optional[str] = None
    provider_message_id: Optional[str] = None
    recipient: Optional[str] = None
    provider_error: Optional[str] = None
    sent_at: Optional[datetime] = None
    delivered_at: Optional[datetime] = None
    opens_count: int = 0
    clicks_count: int = 0
    stripe_checkout_opens_count: int = 0
    first_opened_at: Optional[datetime] = None
    last_opened_at: Optional[datetime] = None
    first_clicked_at: Optional[datetime] = None
    last_clicked_at: Optional[datetime] = None
    last_clicked_url: Optional[str] = None
    days_since_delivery_without_open: Optional[int] = None
    days_since_delivery_without_click: Optional[int] = None
    payment_initiated: bool = False
    payment_completed: bool = False
    eligibility_status: Optional[str] = None
    restriction_reason: Optional[str] = None
    rule_id: Optional[int] = None
    rule_name: Optional[str] = None
    rule_code: Optional[str] = None
    next_eligible_at: Optional[datetime] = None
    can_view_rule: bool = False
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None


class CommunicationsSummary(BaseModel):
    sent_today: int = 0
    delivered: int = 0
    engaged: int = 0
    clicks: int = 0
    failed: int = 0


class PayflowCommunicationsListResponse(BaseModel):
    communications: List[PayflowCommunicationItem]
    summary: CommunicationsSummary
    drop_off: dict[str, int] = Field(default_factory=dict)
    statuses: List[str] = Field(default_factory=list)
    channels: List[str] = Field(default_factory=list)
    purposes: List[str] = Field(default_factory=list)
    workflows: List[str] = Field(default_factory=list)
    senders: List[str] = Field(default_factory=list)
    drop_off_segments: List[str] = Field(default_factory=list)
    total: int = 0
    limit: int = 100
    offset: int = 0


class CommunicationEligibilitySnapshot(BaseModel):
    email: dict = Field(default_factory=dict)
    sms: dict = Field(default_factory=dict)
    latest_restriction_reason: Optional[str] = None
    latest_eligibility_status: Optional[str] = None
    next_eligible_at: Optional[datetime] = None
    rule_id: Optional[int] = None
    rule_name: Optional[str] = None
    rule_code: Optional[str] = None
    can_view_rule: bool = False
    communication_id: Optional[int] = None


class ManualSmsSendRequest(BaseModel):
    body: str = Field(min_length=1, max_length=1600)
    purpose: str = "Payment Reminder"
    include_payment_link: bool = False
    idempotency_key: Optional[str] = Field(default=None, max_length=64)


class ManualSmsSendResponse(BaseModel):
    skipped: Optional[str] = None
    communication_id: Optional[int] = None
    code: Optional[str] = None
    status: Optional[str] = None
    comm_status: Optional[str] = None
    recipient: Optional[str] = None
    provider_error: Optional[str] = None
    restriction_reason: Optional[str] = None


class ManualEmailSendRequest(BaseModel):
    subject: str = Field(min_length=1, max_length=500)
    body: str = Field(min_length=1, max_length=20000)
    purpose: str = "Payment Reminder"
    include_payment_link: bool = False
    idempotency_key: Optional[str] = Field(default=None, max_length=64)


class ManualEmailSendResponse(BaseModel):
    skipped: Optional[str] = None
    communication_id: Optional[int] = None
    code: Optional[str] = None
    status: Optional[str] = None
    comm_status: Optional[str] = None
    recipient: Optional[str] = None
    provider_error: Optional[str] = None
    restriction_reason: Optional[str] = None


class ResendCommunicationRequest(BaseModel):
    idempotency_key: Optional[str] = Field(default=None, max_length=64)


class UpdateEmailConsentRequest(BaseModel):
    email_consent: bool
    reasons: Optional[List[str]] = None
    comment: Optional[str] = None


class EmailUnsubscribeRequest(BaseModel):
    """Optional body for preference-page unsubscribe (one-click sends no body)."""

    reasons: Optional[List[str]] = None
    comment: Optional[str] = None
    source: Optional[str] = None


class PayflowEmailUnsubscribeReasonOption(BaseModel):
    code: str
    label: str


class PayflowEmailUnsubscribePublicEvent(BaseModel):
    id: int
    action: Optional[str] = None  # unsubscribe | resubscribe
    reasons: List[str] = []
    reason_labels: List[str] = []
    comment: Optional[str] = None
    source: str
    review_required: bool = False
    unsubscribed_at: Optional[str] = None
    resubscribed_at: Optional[str] = None
    occurred_at: Optional[str] = None
    from_email: Optional[str] = None
    sender_email: Optional[str] = None
    sender_identity_id: Optional[int] = None
    communication_id: Optional[int] = None


class PayflowEmailPreferencePublic(BaseModel):
    account_reference: str
    brand_name: str
    email_masked: Optional[str] = None
    subscribed: bool
    email_consent: Optional[bool] = None
    unsubscribe_option_enabled: bool = False
    collect_reasons: bool = False
    reason_options: List[PayflowEmailUnsubscribeReasonOption] = []
    last_unsubscribe: Optional[PayflowEmailUnsubscribePublicEvent] = None
    last_resubscribe: Optional[PayflowEmailUnsubscribePublicEvent] = None


class PayflowEmailUnsubscribeListItem(BaseModel):
    event_id: int
    account_id: int
    client_id: int
    client_name: str
    account_reference: str
    customer_name: Optional[str] = None
    email_masked: Optional[str] = None
    outstanding_balance: float = 0
    reasons: List[str] = []
    reason_labels: List[str] = []
    comment: Optional[str] = None
    source: str
    review_required: bool = False
    unsubscribed_at: Optional[str] = None
    from_email: Optional[str] = None
    sender_email: Optional[str] = None
    sender_identity_id: Optional[int] = None
    communication_id: Optional[int] = None


class PayflowEmailUnsubscribeListResponse(BaseModel):
    items: List[PayflowEmailUnsubscribeListItem]
    total: int
    limit: int
    offset: int
    reason_options: List[PayflowEmailUnsubscribeReasonOption] = []
    review_reason_codes: List[str] = []


class PayflowPaymentLinkEventItem(BaseModel):
    at: Optional[str] = None
    label: Optional[str] = None
    detail: Optional[str] = None


class PayflowPaymentLinkItem(BaseModel):
    id: int
    token: str
    url: str
    status: str
    client_id: int
    account_id: int
    account_reference: Optional[str] = None
    customer_name: Optional[str] = None
    communication_id: Optional[int] = None
    communication_code: Optional[str] = None
    communication_channel: Optional[str] = None
    expires_at: Optional[datetime] = None
    revoked_at: Optional[datetime] = None
    revoked_by: Optional[str] = None
    completed_at: Optional[datetime] = None
    access_count: int = 0
    clicks_count: int = 0
    last_accessed_at: Optional[datetime] = None
    last_clicked_at: Optional[datetime] = None
    events: List[PayflowPaymentLinkEventItem] = Field(default_factory=list)
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None
    is_usable: bool = False


class PayflowPaymentLinksListResponse(BaseModel):
    payment_links: List[PayflowPaymentLinkItem]
    total: int = 0
    active_count: int = 0


class PayflowPaymentLinkPublicResolve(BaseModel):
    usable: bool
    status: str
    block_reason: Optional[str] = None
    expires_at: Optional[datetime] = None
    token: Optional[str] = None
    customer: dict = Field(default_factory=dict)
    case: dict = Field(default_factory=dict)
    brand: dict = Field(default_factory=dict)
    link_ref: Optional[str] = None
    payment_options: List[dict] = Field(default_factory=list)
    active_payment_plans: List[dict] = Field(default_factory=list)
    provider: dict = Field(default_factory=dict)
    preview_mode: bool = False


class PayflowPaymentPlanQuoteRequest(BaseModel):
    frequency: str = Field(min_length=3, max_length=16)
    installment_amount: Optional[float] = Field(default=None, gt=0)
    start_date: Optional[str] = Field(default=None, max_length=32)


class PayflowPaymentInitiateRequest(BaseModel):
    option_id: str = Field(min_length=1, max_length=64)
    amount: Optional[float] = Field(default=None, gt=0)
    idempotency_key: Optional[str] = Field(default=None, max_length=128)
    # Custom amount-first plan (Lovable): frequency + instalment + start date
    frequency: Optional[str] = Field(default=None, max_length=16)
    installment_amount: Optional[float] = Field(default=None, gt=0)
    start_date: Optional[str] = Field(default=None, max_length=32)
    # Explicit customer consent to auto-charge future plan instalments (optional).
    authorize_recurring: Optional[bool] = False


class PayflowPaymentAttemptItem(BaseModel):
    id: str
    status: str
    option_type: str
    option_label: Optional[str] = None
    plan_id: Optional[str] = None
    amount: float
    currency_code: str
    provider: str
    checkout_url: Optional[str] = None
    error_message: Optional[str] = None
    balance_at_initiation: Optional[float] = None
    remaining_balance: Optional[float] = None
    outstanding_balance: Optional[float] = None
    account_reference: Optional[str] = None
    account_reference_masked: Optional[str] = None
    payment_method: Optional[str] = None
    stripe_session_id: Optional[str] = None
    reference: Optional[str] = None
    confirmed: bool = False
    events: List[dict] = Field(default_factory=list)
    created_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None
    paid_at: Optional[datetime] = None
    plan: Optional[dict] = None
    brand: Optional[dict] = None


class PayflowPaymentMockOutcomeRequest(BaseModel):
    outcome: str = Field(min_length=1, max_length=32)


class PayflowPlanCancelRequest(BaseModel):
    reason: Optional[str] = Field(default=None, max_length=500)


class PayflowPlanAutoChargeRequest(BaseModel):
    enabled: bool


class PayflowAccountPaymentsResponse(BaseModel):
    account_id: int
    balances: dict = Field(default_factory=dict)
    transactions: List[dict] = Field(default_factory=list)
    attempts: List[dict] = Field(default_factory=list)
    payment_plans: List[dict] = Field(default_factory=list)
    total_transactions: int = 0


class PayflowOperationalExceptionItem(BaseModel):
    id: int
    exception_type: str
    severity: str
    status: str
    retriable: bool = True
    client_id: Optional[int] = None
    client_name: Optional[str] = None
    account_id: Optional[int] = None
    account_reference: Optional[str] = None
    customer_name: Optional[str] = None
    case_reference: Optional[str] = None
    source_entity_type: Optional[str] = None
    source_entity_id: Optional[str] = None
    reason: str
    diagnostic_ref: Optional[str] = None
    link: Optional[str] = None
    dedupe_key: str
    acknowledged_by: Optional[str] = None
    acknowledged_at: Optional[datetime] = None
    resolved_by: Optional[str] = None
    resolved_at: Optional[datetime] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None


class PayflowOperationalExceptionsListResponse(BaseModel):
    exceptions: List[PayflowOperationalExceptionItem]
    total: int = 0
    open_count: int = 0
    acknowledged_count: int = 0
    resolved_count: int = 0


class ResolveOperationalExceptionRequest(BaseModel):
    note: Optional[str] = Field(default=None, max_length=1000)


class CustomerReplyAcknowledgment(BaseModel):
    status: str
    label: str
    reason: Optional[str] = None
    due_at: Optional[datetime] = None
    at: Optional[datetime] = None
    minutes_left: Optional[int] = None
    urgent: bool = False


class CustomerReplyNotification(BaseModel):
    conversation_id: int
    conversation_code: str
    customer_name: str
    account_reference: str
    client_name: str
    portfolio_name: Optional[str] = None
    preview: str
    received_at: Optional[datetime] = None
    reply_kind: Optional[str] = None  # new | further | reopened | reply_failed
    acknowledgment: CustomerReplyAcknowledgment
    conversation_status: str
    resolved: bool = False
    resolved_at: Optional[datetime] = None
    resolved_reason: Optional[str] = None  # agent_replied | closed
    resolved_by: Optional[str] = None


class PayflowNotificationItem(BaseModel):
    id: int
    notification_type: str
    title: str
    body: Optional[str] = None
    link: Optional[str] = None
    client_id: Optional[int] = None
    account_id: Optional[int] = None
    entity_type: Optional[str] = None
    entity_id: Optional[str] = None
    read: bool = False
    read_at: Optional[datetime] = None
    created_at: Optional[datetime] = None
    # Only on notification_type "customer_reply".
    customer_reply: Optional[CustomerReplyNotification] = None


class PayflowNotificationsListResponse(BaseModel):
    notifications: List[PayflowNotificationItem]
    unread_count: int = 0
    server_time: Optional[datetime] = None


class DashboardKpiTrend(BaseModel):
    direction: str  # up | down | flat
    percent: float  # size of the change, never negative
    previous: float | int  # the value it is compared with
    text: str  # "3.1% vs previous period"


class DashboardKpiItem(BaseModel):
    id: str
    label: str
    value: float | int = 0
    display: str
    hint: Optional[str] = None
    tone: str = "neutral"
    href: Optional[str] = None
    # None: nothing to compare with (lifetime range, no earlier data).
    trend: Optional[DashboardKpiTrend] = None


class DashboardAttentionItem(BaseModel):
    id: str
    label: str
    count: int = 0
    tone: str = "peach"
    href: Optional[str] = None


class DashboardFunnelStep(BaseModel):
    step: str
    label: str
    value: int = 0
    display: str
    rate: Optional[str] = None
    drop: Optional[str] = None
    bar: float = 0
    paid: bool = False
    href: Optional[str] = None


class DashboardFunnelPlacementItem(BaseModel):
    label: str
    volume: int = 0


class DashboardFunnelBreakdown(BaseModel):
    valid_addresses: int = 0
    invalid_addresses: int = 0
    sent: int = 0
    delivered: int = 0
    placement_available: bool = False
    placement: List[DashboardFunnelPlacementItem] = Field(default_factory=list)
    opens_available: bool = True
    # SendGrid (and similar ESPs) do not report Gmail Promotions / tab placement.
    promotions_available: bool = False
    placement_note: Optional[str] = None


class DashboardOutcomeItem(BaseModel):
    id: str
    label: str
    value: float | int = 0
    display: str
    href: Optional[str] = None


class DashboardClientAttentionItem(BaseModel):
    client_id: int
    name: str
    reviews: int = 0
    flagged_accounts: int = 0
    detail: str = ""
    badge: str = ""
    tone: str = "tan"
    href: Optional[str] = None


class DashboardActivityItem(BaseModel):
    id: int
    text: str
    when: str = ""
    href: Optional[str] = None
    created_at: Optional[str] = None


class DashboardClientOption(BaseModel):
    id: int
    name: str
    code: str
    status: str


class DashboardPortfolioOption(BaseModel):
    id: int
    name: str
    client_id: int


class PayflowDashboardResponse(BaseModel):
    description: str
    filters: dict = Field(default_factory=dict)
    clients: List[DashboardClientOption] = Field(default_factory=list)
    portfolios: List[DashboardPortfolioOption] = Field(default_factory=list)
    channels: List[str] = Field(default_factory=list)
    workflows: List[str] = Field(default_factory=list)
    kpis: List[DashboardKpiItem] = Field(default_factory=list)
    attention: List[DashboardAttentionItem] = Field(default_factory=list)
    funnel: List[DashboardFunnelStep] = Field(default_factory=list)
    funnel_breakdown: Optional[DashboardFunnelBreakdown] = None
    outcomes: List[DashboardOutcomeItem] = Field(default_factory=list)
    clients_attention: List[DashboardClientAttentionItem] = Field(default_factory=list)
    activity: List[DashboardActivityItem] = Field(default_factory=list)


class PayflowImportErrorItem(BaseModel):
    record_id: str
    client: str
    sub_client: str
    field: str
    error: str
    status: str
    client_id: Optional[int] = None
    setup_issues: List[str] = Field(default_factory=list)


class PayflowImportCounts(BaseModel):
    total: int = 0
    processed: int = 0
    created: int = 0
    updated: int = 0
    unchanged: int = 0
    failed: int = 0
    rejected: int = 0
    successful: int = 0


class PayflowImportRunItem(BaseModel):
    id: int
    kind: str
    source_system: str = "crm"
    file_name: str
    date_time: str
    uploaded_by: str
    status: str
    counts: PayflowImportCounts
    errors: List[PayflowImportErrorItem] = Field(default_factory=list)


class PayflowImportJobItem(BaseModel):
    id: int
    job_type: str
    source_system: str = "crm"
    status: str
    file_name: str
    processed_count: int = 0
    total_count: int = 0
    import_run_id: Optional[int] = None
    error_message: Optional[str] = None
    result: Optional[Any] = None
    created_at: Optional[str] = None
    completed_at: Optional[str] = None


class PayflowImportListResponse(BaseModel):
    imports: List[PayflowImportRunItem]


class PayflowImportPreviewRecord(BaseModel):
    id: str
    record_id: str
    client: str
    sub_client: str
    client_name: str
    sub_client_name: str
    action: str
    client_code: Optional[str] = None
    is_sub: bool = False
    current_balance: Optional[float] = None
    incoming_balance: Optional[float] = None
    note: Optional[str] = None
    setup_issues: List[str] = Field(default_factory=list)


class PayflowImportPreviewSummary(BaseModel):
    total: int = 0
    created: int = 0
    updated: int = 0
    unchanged: int = 0
    failed: int = 0
    rejected: int = 0
    successful: int = 0
    new_clients: int = 0
    existing_clients: int = 0
    new_sub_clients: int = 0
    existing_sub_clients: int = 0


class PayflowImportPreviewResponse(BaseModel):
    ok: bool
    file_name: str
    status: str
    message: Optional[str] = None
    summary: PayflowImportPreviewSummary
    preview: List[PayflowImportPreviewRecord] = Field(default_factory=list)
    errors: List[PayflowImportErrorItem] = Field(default_factory=list)


# AI workflow suggestion


class PortfolioSegmentStats(BaseModel):
    accounts: int
    total_outstanding: float
    avg_outstanding: float
    avg_days_past_due: Optional[int] = None
    with_email_pct: int
    with_mobile_pct: int
    email_consent_pct: int
    email_allowed_pct: int  # has an email and consent not refused (unknown = allowed, like the worker)
    languages: dict[str, int] = Field(default_factory=dict)


class PortfolioSegmentItem(BaseModel):
    segment_id: str
    label: str
    segment: dict[str, str]
    stats: PortfolioSegmentStats


class PortfolioSegmentsResponse(BaseModel):
    client_id: int
    portfolio_id: Optional[int] = None
    portfolio_name: str
    total_accounts: int
    eligible_accounts: int
    excluded: dict[str, int]
    segments: List[PortfolioSegmentItem] = Field(default_factory=list)


class SuggestWorkflowsRequest(BaseModel):
    client_id: int
    # Null / omitted = client-level suggest for parent accounts (no sub-client).
    portfolio_id: Optional[int] = None


class SuggestStepsRequest(BaseModel):
    """The "Ask PayFlow AI" box of a workflow that is not saved yet."""

    client_id: int
    portfolio_id: Optional[int] = None
    prompt: str = Field(min_length=3, max_length=800, description="The outcome the user wants")
    segment: Optional[StrategySegment] = None

    @field_validator("prompt")
    @classmethod
    def prompt_required(cls, value: str) -> str:
        cleaned = value.strip()
        if len(cleaned) < 3:
            raise ValueError("Describe the outcome you want")
        return cleaned


class SuggestStepsResponse(BaseModel):
    name: str
    summary: Optional[str] = None
    entry_node_id: str
    steps: List[StrategyStepItem]
    reasoning: List[StrategyContextItem] = Field(default_factory=list)


class SuggestWorkflowsResponse(BaseModel):
    client_id: int
    portfolio_id: Optional[int] = None
    portfolio_name: str
    workflows: List[PayflowStrategyItem] = Field(default_factory=list)


class WriteWorkflowMessagesRequest(BaseModel):
    step_id: Optional[str] = Field(default=None, max_length=64, description="Rewrite only this message step")
    remarks: Optional[str] = Field(default=None, max_length=2000, description="What the reviewer wants changed")
    audience: Optional[str] = Field(
        default=None,
        max_length=32,
        description='With step_id: rewrite only this text of the message - "main" (its main text) or one of its '
        'audience versions (e.g. "age_65_plus"); its other texts stay as they are',
    )
    follow_ups_only: bool = Field(
        default=False,
        description="Add the workflow's adaptive follow-ups (when missing) and write the ones without text - the "
        "workflow's other messages are not touched. Not with step_id or audience.",
    )

    @field_validator("step_id", "remarks", "audience")
    @classmethod
    def blank_is_none(cls, value: Optional[str]) -> Optional[str]:
        cleaned = (value or "").strip()
        return cleaned or None


class RegenerateWorkflowRequest(BaseModel):
    remarks: str = Field(min_length=3, max_length=2000, description="Reviewer remarks the AI should address")

    @field_validator("remarks")
    @classmethod
    def remarks_required(cls, value: str) -> str:
        cleaned = (value or "").strip()
        if len(cleaned) < 3:
            raise ValueError("Remarks are required")
        return cleaned


class PayflowWorkflowWorkerLogItem(BaseModel):
    id: int
    event_type: str
    level: str
    message: str
    detail: Optional[str] = None
    client_id: Optional[int] = None
    client_name: Optional[str] = None
    client_code: Optional[str] = None
    portfolio_id: Optional[int] = None
    portfolio_name: Optional[str] = None
    portfolio_code: Optional[str] = None
    account_id: Optional[int] = None
    account_reference: Optional[str] = None
    customer_name: Optional[str] = None
    strategy_id: Optional[int] = None
    strategy_name: Optional[str] = None
    strategy_code: Optional[str] = None
    run_id: Optional[int] = None
    job_id: Optional[int] = None
    step_id: Optional[str] = None
    created_at: Optional[datetime] = None
    event_count: Optional[int] = 1
    group_key: Optional[str] = None
    step_summary: Optional[str] = None
    related_events: Optional[List["PayflowWorkflowWorkerLogItem"]] = None


class PayflowWorkflowWorkerLogsResponse(BaseModel):
    items: List[PayflowWorkflowWorkerLogItem] = Field(default_factory=list)


class PayflowWorkflowStepRunItem(BaseModel):
    id: int
    step_id: str
    kind: str
    title: Optional[str] = None
    attempt: int
    status: str
    ui_status: Optional[str] = None
    scheduled_at: Optional[datetime] = None
    started_at: Optional[datetime] = None
    finished_at: Optional[datetime] = None
    error: Optional[str] = None
    block_reason: Optional[str] = None
    result_json: Optional[dict[str, Any]] = None
    communication_id: Optional[int] = None


class PayflowWorkflowActivityItem(BaseModel):
    at: Optional[datetime] = None
    label: str
    kind: Optional[str] = None
    detail: Optional[str] = None
    ui_status: Optional[str] = None
    step_id: Optional[str] = None
    step_run_id: Optional[int] = None
    communication_id: Optional[int] = None
    block_reason: Optional[str] = None
    error: Optional[str] = None


class PayflowWorkflowCurrentStep(BaseModel):
    id: Optional[str] = None
    title: Optional[str] = None
    kind: Optional[str] = None


class PayflowWorkflowRunItem(BaseModel):
    id: int
    account_id: int
    strategy_id: int
    strategy_version: Optional[int] = None
    strategy_name: Optional[str] = None
    strategy_code: Optional[str] = None
    workflow_definition_path: Optional[str] = None
    client_id: Optional[int] = None
    portfolio_id: Optional[int] = None
    status: str
    current_step_id: Optional[str] = None
    current_step: Optional[PayflowWorkflowCurrentStep] = None
    next_step_id: Optional[str] = None
    next_step_title: Optional[str] = None
    next_scheduled_at: Optional[datetime] = None
    human_review_id: Optional[int] = None
    started_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None
    last_error: Optional[str] = None
    block_reason: Optional[str] = None
    deactivate_policy: Optional[str] = None
    step_runs: List[PayflowWorkflowStepRunItem] = Field(default_factory=list)
    activity: List[PayflowWorkflowActivityItem] = Field(default_factory=list)
    adaptive: Optional[dict[str, Any]] = None


class PayflowWorkflowRunsResponse(BaseModel):
    items: List[PayflowWorkflowRunItem] = Field(default_factory=list)


class PayflowAdaptiveEngagementEventItem(BaseModel):
    id: int
    type: str
    at: Optional[datetime] = None
    channel: Optional[str] = None
    source: Optional[str] = None
    step_id: Optional[str] = None
    detail: Optional[dict[str, Any]] = None
    processed_at: Optional[datetime] = None


class PayflowAdaptiveFollowUpLevel(BaseModel):
    level: int  # 1 the first-time text, 2 the repeat (config.follow_up_level)
    name: str  # "First time", "Repeat"
    step_title: str  # the title its step gets on a workflow, e.g. "Follow-up: part paid (repeat)"


class PayflowAdaptiveFollowUpType(BaseModel):
    """One situation the adaptive layer answers with a follow-up (GET /payflow/adaptive/follow-up-types)."""

    follow_up_for: str  # config.follow_up_for of its steps
    label: str  # name on screen, e.g. "Payment Not Finished"
    trigger: str  # when it is used, with the waiting time from the settings
    waiting_hours: int
    needs_payment_plans: bool = False  # only on workflows of clients that offer payment plans
    levels: List[PayflowAdaptiveFollowUpLevel] = Field(default_factory=list)


class PayflowAdaptiveFollowUpTypesResponse(BaseModel):
    items: List[PayflowAdaptiveFollowUpType] = Field(default_factory=list)


class PayflowAdaptiveMessagePreview(BaseModel):
    """The text a follow-up decision sends this customer: their audience version, in their language when the
    follow-up is written in it. Variables ({{first_name}}, ...) are filled at send time."""

    step_id: str
    title: Optional[str] = None
    level: int = 1  # 1 the first-time text, 2 the repeat
    version: Optional[str] = None  # "main", an audience key ("age_65_plus"), None when a template is sent
    version_label: Optional[str] = None  # "Main text", "Age 65 and over"
    language: Optional[str] = None  # account language code of the text, None = the main language
    subject: Optional[str] = None
    body: Optional[str] = None
    sms_body: Optional[str] = None


class PayflowAdaptiveSentMessage(BaseModel):
    """A message the run sent: which text went out and, for a follow-up, the planned message it replaced."""

    communication_id: int
    step_id: Optional[str] = None
    title: Optional[str] = None
    channel: Optional[str] = None
    status: Optional[str] = None
    sent_at: Optional[datetime] = None
    version: Optional[str] = None
    version_label: Optional[str] = None
    follow_up: bool = False
    follow_up_level: Optional[int] = None
    replaced_step_id: Optional[str] = None
    replaced_title: Optional[str] = None


class PayflowAdaptiveLinedUp(BaseModel):
    """A follow-up waiting to go out in a planned message's place (at that message's time)."""

    replace_step_id: str
    replace_title: Optional[str] = None
    follow_up_step_id: str
    follow_up_title: Optional[str] = None
    follow_up_level: int = 1


class PayflowAdaptiveFollowUpUsage(BaseModel):
    """One follow-up of the run's workflow and where it stands for this customer."""

    step_id: str
    follow_up_for: Optional[str] = None
    level: int = 1  # 1 first time, 2 repeat
    title: Optional[str] = None
    state: str  # "sent" | "lined_up" | "available" | "not_written"
    sent_at: Optional[datetime] = None
    replaced_step_id: Optional[str] = None  # sent / lined up in place of this planned message
    replaced_title: Optional[str] = None
    last_failed: bool = False  # a send failed or was blocked: it did not count, so it is still available


class PayflowAdaptiveDecisionItem(BaseModel):
    id: int
    run_id: int
    account_id: int
    strategy_id: int
    client_id: Optional[int] = None
    trigger_event_ids: List[int] = Field(default_factory=list)
    decided_by: str
    action: str
    replace_step_id: Optional[str] = None
    follow_up_step_id: Optional[str] = None
    at: Optional[datetime] = None
    channel: Optional[str] = None
    reason: Optional[str] = None
    confidence: Optional[int] = None
    needs_approval: bool = False
    status: str
    decided_by_user: Optional[str] = None
    decision_note: Optional[str] = None
    decided_at: Optional[datetime] = None
    human_review_id: Optional[int] = None
    executed_at: Optional[datetime] = None
    outcome: Optional[dict[str, Any]] = None
    created_at: Optional[datetime] = None
    # In the run snapshot only: the titles of replace_step_id / follow_up_step_id, and on follow-up decisions
    # the text this customer would get.
    replace_title: Optional[str] = None
    follow_up_title: Optional[str] = None
    preview: Optional[PayflowAdaptiveMessagePreview] = None


class PayflowAdaptiveDecisionsListResponse(BaseModel):
    items: List[PayflowAdaptiveDecisionItem] = Field(default_factory=list)


class PayflowAdaptiveNextScheduled(BaseModel):
    step_id: Optional[str] = None
    kind: Optional[str] = None
    title: Optional[str] = None
    at: Optional[datetime] = None


class PayflowAdaptiveNextMessage(BaseModel):
    """The next planned message: the next step, or the message it leads to past waits and checks."""

    step_id: str
    title: Optional[str] = None
    not_before: Optional[datetime] = None  # the next step's time: the message goes then, or after a wait / check


class PayflowAdaptiveRunSnapshot(BaseModel):
    run_id: int
    account_id: int
    client_id: Optional[int] = None
    strategy_id: int
    adaptive: bool = True
    engagement_state: Optional[str] = None
    preferred_channel: Optional[str] = None
    swaps: dict[str, Any] = Field(default_factory=dict)
    last_reassessed_at: Optional[datetime] = None
    next_scheduled: Optional[PayflowAdaptiveNextScheduled] = None
    next_message: Optional[PayflowAdaptiveNextMessage] = None
    events: List[PayflowAdaptiveEngagementEventItem] = Field(default_factory=list)
    decisions: List[PayflowAdaptiveDecisionItem] = Field(default_factory=list)
    messages: List[PayflowAdaptiveSentMessage] = Field(default_factory=list)  # latest first
    lined_up: List[PayflowAdaptiveLinedUp] = Field(default_factory=list)
    follow_ups: List[PayflowAdaptiveFollowUpUsage] = Field(default_factory=list)  # the usage table


class PayflowAdaptiveDecisionNoteRequest(BaseModel):
    note: Optional[str] = None


class PayflowAdaptiveDecisionModifyRequest(BaseModel):
    note: Optional[str] = None
    action: Optional[str] = None
    replace_step_id: Optional[str] = None
    follow_up_step_id: Optional[str] = None
    at: Optional[str] = None
    channel: Optional[str] = None


class PayflowWorkflowReassessResponse(BaseModel):
    run_id: int
    job_id: Optional[int] = None
    scheduled_at: Optional[datetime] = None


class PayflowWorkflowPaymentEventRequest(BaseModel):
    amount: Optional[float] = None
    payment_date: Optional[str] = None
    is_ptp: Optional[bool] = None
    note: Optional[str] = None


# --- Client SendGrid provider + sender identities ---


class PayflowEmailProviderUpsertRequest(BaseModel):
    api_key: Optional[str] = None
    webhook_verification_key: Optional[str] = None
    label: Optional[str] = None
    is_active: Optional[bool] = None


class PayflowEmailProviderStatusResponse(BaseModel):
    configured: bool = False
    provider: Optional[str] = None
    is_active: bool = False
    label: Optional[str] = None
    has_api_key: bool = False
    has_webhook_verification_key: bool = False
    last_checked_at: Optional[str] = None
    last_error: Optional[str] = None
    ok: Optional[bool] = None
    error: Optional[str] = None
    deleted: Optional[bool] = None


class PayflowSenderHistoryItem(BaseModel):
    at: datetime
    user: str
    action: str
    previous: Optional[str] = None
    next: Optional[str] = None


class PayflowSenderHistoryResponse(BaseModel):
    items: List[PayflowSenderHistoryItem] = Field(default_factory=list)


class PayflowSenderIdentityCreateRequest(BaseModel):
    email: str
    display_name: Optional[str] = None
    is_primary: Optional[bool] = None
    failover_order: Optional[int] = None


class PayflowSenderIdentityUpdateRequest(BaseModel):
    display_name: Optional[str] = None
    failover_order: Optional[int] = None


class PayflowSenderIdentityToggleRequest(BaseModel):
    is_enabled: bool


class PayflowSenderIdentityResponse(BaseModel):
    id: int
    client_id: int
    email_provider_id: Optional[int] = None
    email: str
    display_name: Optional[str] = None
    domain: str
    is_enabled: bool = True
    is_primary: bool = False
    verification_status: str = "pending"
    sendgrid_domain_id: Optional[str] = None
    dns_records: List[Any] = Field(default_factory=list)
    last_verified_at: Optional[str] = None
    failover_order: int = 100
    last_error: Optional[str] = None
    created_at: Optional[str] = None
    updated_at: Optional[str] = None


class PayflowSenderIdentityListResponse(BaseModel):
    items: List[PayflowSenderIdentityResponse] = Field(default_factory=list)


class PayflowAccountSenderOverrideDetail(BaseModel):
    id: Optional[int] = None
    previous: Optional[str] = None
    current: Optional[str] = None
    reason: Optional[str] = None
    effective: Optional[str] = None
    status: Optional[str] = None


class PayflowAccountSenderOverrideResponse(BaseModel):
    active: bool = False
    status: Optional[str] = None
    account_id: int
    client_id: Optional[int] = None
    reason: Optional[str] = None
    reason_label: Optional[str] = None
    payment_gate: Optional[bool] = None
    effective_at: Optional[str] = None
    previous_email: Optional[str] = None
    previous_identity_id: Optional[int] = None
    current_email: Optional[str] = None
    current_identity_id: Optional[int] = None
    override: Optional[PayflowAccountSenderOverrideDetail] = None


class PayflowSenderDomainItem(BaseModel):
    domain: str
    verification_status: str = "pending"
    sendgrid_domain_id: Optional[str] = None
    dns_records: List[Any] = Field(default_factory=list)
    emails: List[str] = Field(default_factory=list)


class PayflowSenderDomainListResponse(BaseModel):
    items: List[PayflowSenderDomainItem] = Field(default_factory=list)
