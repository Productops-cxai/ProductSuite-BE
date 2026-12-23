from enum import Enum


class ProductStatus(str, Enum):
    DRAFT = "draft"
    ACTIVE = "active"
    INACTIVE = "inactive"


class EntitlementStatus(str, Enum):
    GRANTED = "granted"
    REVOKED = "revoked"


class UserStatus(str, Enum):
    INVITED = "invited"
    ACTIVE = "active"
    DISABLED = "disabled"


# Alias used by older call sites
PersonStatus = UserStatus


class PlatformRole(str, Enum):
    PLATFORM_SUPER_ADMIN = "platform_super_admin"
    PLATFORM_USER = "platform_user"


class PayflowRoleCode(str, Enum):
    OPERATIONS_ADMIN = "operations_admin"
    SUPERVISOR = "supervisor"
    COLLECTION_AGENT = "collection_agent"


class PayflowRoleScope(str, Enum):
    PLATFORM_WIDE = "platform_wide"
    CLIENT_SCOPED = "client_scoped"


class PayflowClientStatus(str, Enum):
    DRAFT = "draft"
    ACTIVE = "active"
    PAUSED = "paused"


class PayflowClientAddedThrough(str, Enum):
    ADD_CLIENT = "add_client"
    FILE_UPLOAD = "file_upload"


class PayflowClientType(str, Enum):
    FIRST_PARTY = "first_party"
    THIRD_PARTY = "third_party"


class PayflowBusinessDomain(str, Enum):
    COLLECTIONS = "collections"


class PayflowAiMode(str, Enum):
    AUTOPILOT = "autopilot"
    SUPERVISED_AI = "supervised_ai"


class PayflowDataSourceType(str, Enum):
    CRM = "crm"
    FILE = "file"


class PayflowSourceSystem(str, Enum):
    """Which upstream system a client's files come from (decides the import lane).

    CRM: fixed global field catalog (crm_catalog.py). ACE: every client's file differs,
    so it is read through that client's own mapping profile (not built yet).
    """

    CRM = "crm"
    ACE = "ace"


class PayflowConnectionStatus(str, Enum):
    NOT_CONNECTED = "not_connected"
    CONNECTING = "connecting"
    CONNECTED = "connected"
    CONNECTION_FAILED = "connection_failed"


class PayflowMappingStatus(str, Enum):
    MAPPED = "mapped"
    NEEDS_ATTENTION = "needs_attention"
    UNMAPPED = "unmapped"
    VALIDATED = "validated"


class PayflowPortfolioStatus(str, Enum):
    ONBOARDING = "onboarding"
    ACTIVE = "active"
    PAUSED = "paused"


class PayflowCollectionStatus(str, Enum):
    """Display labels match Lovable Accounts / Cases UI."""

    ACTIVE = "Active"
    PROMISE_TO_PAY = "Promise to Pay"
    PAYMENT_PLAN = "Payment Plan"
    HUMAN_REVIEW = "Human Review"
    RESOLVED = "Resolved"


class PayflowIntegrationCategory(str, Enum):
    DATA_SOURCE = "Data Source"
    COMMUNICATION = "Communication"
    PAYMENTS = "Payments"
    FUTURE = "Future"


class PayflowIntegrationStatus(str, Enum):
    CONNECTED = "Connected"
    ATTENTION_REQUIRED = "Attention Required"
    DISCONNECTED = "Disconnected"
    CONFIGURATION_PENDING = "Configuration Pending"
    TESTING = "Testing"
    COMING_LATER = "Coming Later"


class PayflowReviewPriority(str, Enum):
    HIGH = "High"
    MEDIUM = "Medium"
    NORMAL = "Normal"


class PayflowReviewStatus(str, Enum):
    AWAITING_REVIEW = "Awaiting Review"
    APPROVED = "Approved"
    MODIFIED = "Modified"
    REJECTED = "Rejected"
    ON_HOLD = "On Hold"
    COMPLETED = "Completed"


class PayflowRuleType(str, Enum):
    SYSTEM = "System Rule"
    CLIENT = "Client Rule"


class PayflowRuleStatus(str, Enum):
    DRAFT = "Draft"
    ACTIVE = "Active"
    INACTIVE = "Inactive"


class PayflowRuleLogic(str, Enum):
    ALL = "ALL"
    ANY = "ANY"


class PayflowStrategyStatus(str, Enum):
    AI_PROPOSED = "AI Proposed"
    DRAFT = "Draft"
    UNDER_REVIEW = "Under Review"
    APPROVED = "Approved"
    ACTIVE = "Active"
    INACTIVE = "Inactive"
    # Replaced by a regenerated version (revision_of_id points back to it): closed, never runs.
    REJECTED = "Rejected"


class PayflowStrategyOrigin(str, Enum):
    AI_PROPOSED = "AI Proposed"
    HUMAN_CREATED = "Human Created"
    HUMAN_MODIFIED = "Human Modified"


class PayflowStrategySource(str, Enum):
    AI_GENERATED = "AI Generated"
    HUMAN_CREATED = "Human Created"


class PayflowCommChannel(str, Enum):
    EMAIL = "Email"
    SMS = "SMS"
    WHATSAPP = "WhatsApp"


class PayflowCommStatus(str, Enum):
    PREPARED = "Prepared"
    AWAITING_GOVERNANCE = "Awaiting Governance"
    APPROVED = "Approved"
    SCHEDULED = "Scheduled"
    QUEUED = "Queued"
    SENT = "Sent"
    DELIVERED = "Delivered"
    OPENED_READ = "Opened / Read"
    PAYMENT_LINK_CLICKED = "Payment Link Clicked"
    FAILED = "Failed"
    CANCELLED = "Cancelled"
    SUPPRESSED = "Suppressed"


class PayflowOperationalExceptionType(str, Enum):
    COMMUNICATION_FAILURE = "communication_failure"
    WORKFLOW_EXECUTION_FAILURE = "workflow_execution_failure"
    PAYMENT_PROCESSING_ISSUE = "payment_processing_issue"
    PROCESSING_DISCREPANCY = "processing_discrepancy"


class PayflowOperationalExceptionStatus(str, Enum):
    OPEN = "Open"
    ACKNOWLEDGED = "Acknowledged"
    RESOLVED = "Resolved"


class PayflowOperationalExceptionSeverity(str, Enum):
    LOW = "Low"
    MEDIUM = "Medium"
    HIGH = "High"
    CRITICAL = "Critical"


class PayflowPaymentLinkStatus(str, Enum):
    ACTIVE = "Active"
    EXPIRED = "Expired"
    REVOKED = "Revoked"
    COMPLETED = "Completed"


class PayflowPaymentOptionType(str, Enum):
    PAY_IN_FULL = "pay_in_full"
    PARTIAL = "partial"
    PAYMENT_PLAN = "payment_plan"
    PAY_NEXT_INSTALMENT = "pay_next_instalment"


class PayflowPaymentAttemptStatus(str, Enum):
    INITIATED = "Initiated"
    PROCESSING = "Processing"
    SUCCEEDED = "Succeeded"
    FAILED = "Failed"
    CANCELLED = "Cancelled"
    EXPIRED = "Expired"


class PayflowPaymentTxnStatus(str, Enum):
    PENDING = "Pending"
    SUCCEEDED = "Succeeded"
    FAILED = "Failed"
    CANCELLED = "Cancelled"
    REFUNDED = "Refunded"
    REVERSED = "Reversed"


class PayflowPaymentTxnDirection(str, Enum):
    PAYMENT = "payment"
    REFUND = "refund"
    REVERSAL = "reversal"


class PayflowPaymentPlanStatus(str, Enum):
    ACTIVE = "Active"
    COMPLETED = "Completed"
    CANCELLED = "Cancelled"
    OVERDUE = "Overdue"
    DEFAULTED = "Defaulted"


class PayflowPaymentInstallmentStatus(str, Enum):
    PENDING = "Pending"
    PAID = "Paid"
    FAILED = "Failed"
    OVERDUE = "Overdue"
    WAIVED = "Waived"


class PayflowCommPurpose(str, Enum):
    PAYMENT_REMINDER = "Payment Reminder"
    PROMISE_FOLLOW_UP = "Promise-to-Pay Follow-Up"
    PAYMENT_PLAN_REMINDER = "Payment Plan Reminder"
    SETTLEMENT_OFFER = "Settlement Offer"
    FINAL_NOTICE = "Final Notice"


class PayflowNotificationType(str, Enum):
    HUMAN_REVIEW_AWAITING = "human_review_awaiting"
    WORKFLOW_AWAITING_APPROVAL = "workflow_awaiting_approval"
    ADAPTIVE_DECISION_AWAITING = "adaptive_decision_awaiting"
    COMM_AWAITING_GOVERNANCE = "comm_awaiting_governance"
    COMM_SENT = "comm_sent"
    EMAIL_UNSUBSCRIBED = "email_unsubscribed"
    INTEGRATION_CONNECTION_FAILED = "integration_connection_failed"
    SUPERVISOR_ASSIGNMENT = "supervisor_assignment"
    CLIENT_ACTIVATED = "client_activated"
    # Someone opened an expired activation link and asked for a new one
    INVITATION_REQUESTED = "invitation_requested"
    REVIEW_DECIDED = "review_decided"
    WORKFLOW_DECIDED = "workflow_decided"
    WORKFLOW_STEP_FAILED = "workflow_step_failed"
    WORKFLOW_RULE_BLOCKED = "workflow_rule_blocked"
    WORKFLOW_RUN_SUPERSEDED = "workflow_run_superseded"
    PROVIDER_SEND_FAILED = "provider_send_failed"
    OPERATIONAL_EXCEPTION = "operational_exception"
    # Customer payment portal / Stripe (or mock) outcomes
    PAYMENT_RECEIVED = "payment_received"
    PAYMENT_FAILED = "payment_failed"
    # The automatic email-performance check stored AI proposals for a workflow
    EMAIL_PROPOSALS_READY = "email_proposals_ready"
    # A customer answered one of our emails
    CUSTOMER_REPLY = "customer_reply"


class PayflowWorkflowRunStatus(str, Enum):
    ACTIVE = "Active"
    WAITING = "Waiting"
    PAUSED_HUMAN_REVIEW = "PausedHumanReview"
    COMPLETED = "Completed"
    CANCELLED = "Cancelled"
    FAILED = "Failed"
    SUPERSEDED = "Superseded"


class PayflowWorkflowJobStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"
    CANCELLED = "cancelled"


class PayflowWorkflowJobType(str, Enum):
    ENROLL_STRATEGY = "enroll_strategy"
    EXECUTE_STEP = "execute_step"
    RESUME_RUN = "resume_run"
    GAP_FILL = "gap_fill"
    REASSESS_RUN = "reassess_run"
    PROCESS_INBOUND_EMAIL = "process_inbound_email"
    SEND_ACKNOWLEDGMENT = "send_acknowledgment"
    CLASSIFY_CUSTOMER_EMAIL = "classify_customer_email"


class PayflowOnboardingStepStatus(str, Enum):
    COMPLETE = "complete"
    PENDING = "pending"
    INCOMPLETE = "incomplete"
    BLOCKED = "blocked"


class AuthTokenType(str, Enum):
    ACTIVATION = "activation"
    PASSWORD_RESET = "password_reset"


class LoginNextStep(str, Enum):
    PLATFORM_ADMIN = "platform_admin"
    PRODUCT_SELECTION = "product_selection"
    DIRECT_ENTRY = "direct_entry"
    NO_ACCESS = "no_access"


class MenuContext(str, Enum):
    PLATFORM_ADMIN = "platform_admin"
    PRODUCT = "product"
