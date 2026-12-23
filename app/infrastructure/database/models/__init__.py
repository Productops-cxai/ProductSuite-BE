"""
Database models — schema source of truth.

Platform identity / entitlement tables use explicit platform_* / *_entitlements /
*_assignments / navigation_* names. PayFlow operational auth uses payflow_* tables.
UUID only where needed: users + auth tokens.
"""

import uuid
from datetime import date, datetime

from sqlalchemy import (
    Boolean,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    JSON,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.infrastructure.database.session import Base


# ---------------------------------------------------------------------------
# PLATFORM — MAIN
# ---------------------------------------------------------------------------


class PlatformRoleModel(Base):
    """Platform-level roles only (Super Admin / User). Not PayFlow roles."""

    __tablename__ = "platform_roles"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    code: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    users = relationship("UserModel", back_populates="role")


class OrganizationModel(Base):
    __tablename__ = "organizations"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(255), unique=True, nullable=False)
    is_internal: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    users = relationship("UserModel", back_populates="organization")
    product_links = relationship(
        "OrganizationProductEntitlementModel", back_populates="organization"
    )


class ProductModel(Base):
    __tablename__ = "products"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    code: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(32), default="draft", nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    organization_links = relationship(
        "OrganizationProductEntitlementModel", back_populates="product"
    )
    user_links = relationship("UserProductAssignmentModel", back_populates="product")


class UserModel(Base):
    """Shared platform identity — UUID so user ids are not guessable."""

    __tablename__ = "users"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    full_name: Mapped[str] = mapped_column(String(255), nullable=False)
    email: Mapped[str] = mapped_column(String(255), unique=True, nullable=False, index=True)
    password_hash: Mapped[str | None] = mapped_column(String(255), nullable=True)
    avatar_url: Mapped[str | None] = mapped_column(String(512), nullable=True)
    organization_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("organizations.id"), nullable=False
    )
    role_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("platform_roles.id"), nullable=False
    )
    status: Mapped[str] = mapped_column(String(32), default="invited", nullable=False)
    last_active_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    organization = relationship("OrganizationModel", back_populates="users")
    role = relationship("PlatformRoleModel", back_populates="users")
    product_links = relationship(
        "UserProductAssignmentModel", back_populates="user", cascade="all, delete-orphan"
    )
    refresh_tokens = relationship(
        "RefreshTokenModel", back_populates="user", cascade="all, delete-orphan"
    )
    sessions = relationship(
        "UserSessionModel", back_populates="user", cascade="all, delete-orphan"
    )
    payflow_membership = relationship(
        "PayflowUserMembershipModel",
        back_populates="user",
        uselist=False,
        cascade="all, delete-orphan",
    )

    @property
    def role_code(self) -> str:
        return self.role.code if self.role else ""


class NavigationSectionModel(Base):
    """Sidebar sections — platform (product_code='') or product-scoped (e.g. PAYFLOW)."""

    __tablename__ = "navigation_sections"
    __table_args__ = (
        UniqueConstraint("product_code", "key", name="uq_navigation_section_product_key"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    key: Mapped[str] = mapped_column(String(64), nullable=False)
    label: Mapped[str] = mapped_column(String(128), nullable=False)
    context: Mapped[str] = mapped_column(String(64), nullable=False)
    product_code: Mapped[str] = mapped_column(String(64), default="", nullable=False, index=True)
    sort_order: Mapped[int] = mapped_column(Integer, default=0, nullable=False)

    items = relationship(
        "NavigationItemModel",
        back_populates="section",
        cascade="all, delete-orphan",
        order_by="NavigationItemModel.sort_order",
    )


class NavigationItemModel(Base):
    __tablename__ = "navigation_items"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    section_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("navigation_sections.id"), nullable=False
    )
    key: Mapped[str] = mapped_column(String(64), nullable=False)
    label: Mapped[str] = mapped_column(String(128), nullable=False)
    route: Mapped[str] = mapped_column(String(255), nullable=False)
    icon: Mapped[str | None] = mapped_column(String(64), nullable=True)
    sort_order: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    required_role_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    required_permission_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    is_coming_soon: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

    section = relationship("NavigationSectionModel", back_populates="items")


# ---------------------------------------------------------------------------
# PLATFORM — LINK TABLES
# ---------------------------------------------------------------------------


class OrganizationProductEntitlementModel(Base):
    """Org may use a product (granted / revoked)."""

    __tablename__ = "organization_product_entitlements"
    __table_args__ = (
        UniqueConstraint("organization_id", "product_id", name="uq_org_product_entitlement"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    organization_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("organizations.id"), nullable=False
    )
    product_id: Mapped[int] = mapped_column(Integer, ForeignKey("products.id"), nullable=False)
    status: Mapped[str] = mapped_column(String(32), default="granted", nullable=False)
    granted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    organization = relationship("OrganizationModel", back_populates="product_links")
    product = relationship("ProductModel", back_populates="organization_links")


class UserProductAssignmentModel(Base):
    """Person may open a product (within org entitlement)."""

    __tablename__ = "user_product_assignments"
    __table_args__ = (
        UniqueConstraint("user_id", "product_id", name="uq_user_product_assignment"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id"), nullable=False
    )
    product_id: Mapped[int] = mapped_column(Integer, ForeignKey("products.id"), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    user = relationship("UserModel", back_populates="product_links")
    product = relationship("ProductModel", back_populates="user_links")


# ---------------------------------------------------------------------------
# PAYFLOW — MAIN
# ---------------------------------------------------------------------------


class PayflowRoleModel(Base):
    __tablename__ = "payflow_roles"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    code: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    scope: Mapped[str] = mapped_column(String(32), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    is_built_in: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    permission_links = relationship(
        "PayflowRolePermissionModel", back_populates="role", cascade="all, delete-orphan"
    )
    memberships = relationship("PayflowUserMembershipModel", back_populates="role")


class PayflowPermissionModel(Base):
    __tablename__ = "payflow_permissions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    code: Mapped[str] = mapped_column(String(128), unique=True, nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    group_key: Mapped[str] = mapped_column(String(64), nullable=False)
    sort_order: Mapped[int] = mapped_column(Integer, default=0, nullable=False)

    role_links = relationship("PayflowRolePermissionModel", back_populates="permission")
    assignment_links = relationship(
        "PayflowUserClientPermissionModel", back_populates="permission"
    )


class PayflowClientModel(Base):
    """PayFlow collection client (organization) with onboarding configuration."""

    __tablename__ = "payflow_clients"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    code: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    category: Mapped[str | None] = mapped_column(String(128), nullable=True)  # industry display
    status: Mapped[str] = mapped_column(String(32), default="draft", nullable=False)
    client_type: Mapped[str | None] = mapped_column(String(32), nullable=True)
    business_domain: Mapped[str | None] = mapped_column(String(64), nullable=True)
    ai_mode: Mapped[str | None] = mapped_column(String(32), nullable=True)
    data_source_type: Mapped[str | None] = mapped_column(String(32), nullable=True)
    connection_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    crm_system_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # Upstream system of the client's files: crm | ace (PayflowSourceSystem).
    source_system: Mapped[str] = mapped_column(
        String(16), default="crm", nullable=False, index=True
    )
    integration_ref: Mapped[str | None] = mapped_column(String(255), nullable=True)
    crm_client_number: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    contact_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    contact_title: Mapped[str | None] = mapped_column(String(128), nullable=True)
    contact_email: Mapped[str | None] = mapped_column(String(255), nullable=True)
    contact_phone: Mapped[str | None] = mapped_column(String(64), nullable=True)
    address_line1: Mapped[str | None] = mapped_column(String(255), nullable=True)
    address_line2: Mapped[str | None] = mapped_column(String(255), nullable=True)
    city: Mapped[str | None] = mapped_column(String(128), nullable=True)
    province_state: Mapped[str | None] = mapped_column(String(128), nullable=True)
    country: Mapped[str | None] = mapped_column(String(128), nullable=True)
    postal_code: Mapped[str | None] = mapped_column(String(32), nullable=True)
    correspondence_language: Mapped[str | None] = mapped_column(String(64), nullable=True)
    currency_code: Mapped[str | None] = mapped_column(String(16), nullable=True)
    crm_status: Mapped[str | None] = mapped_column(String(64), nullable=True)
    environment: Mapped[str | None] = mapped_column(String(64), nullable=True)
    sync_frequency: Mapped[str | None] = mapped_column(String(64), nullable=True)
    brand_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    logo_url: Mapped[str | None] = mapped_column(String(512), nullable=True)
    sender_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    email_from: Mapped[str | None] = mapped_column(String(255), nullable=True)
    sms_sender_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    channel_email: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    channel_sms: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    channel_whatsapp: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    governance_rules: Mapped[list | None] = mapped_column(JSON, nullable=True)
    # Customer portal payment options (pay in full / partial / plans, min amounts).
    payment_settings: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # Send windows / quiet hours (timezone, start/end hour). Additive JSON.
    communication_settings: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # Automatic acknowledgment of customer replies. Empty until someone saves it: off.
    inbound_reply_settings: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # How long sent communications remain visible in operational search/export (FR-04).
    # Default 30. Records stay in DB after expiry; they are only hidden from FE/search.
    communication_retention_days: Mapped[int | None] = mapped_column(Integer, nullable=True, default=30)
    # How the client was first created: add_client | file_upload
    added_through: Mapped[str | None] = mapped_column(String(32), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=True
    )

    assignments = relationship("PayflowUserClientAssignmentModel", back_populates="client")
    portfolios = relationship(
        "PayflowPortfolioModel",
        back_populates="client",
        cascade="all, delete-orphan",
    )
    field_mappings = relationship(
        "PayflowClientFieldMappingModel",
        back_populates="client",
        cascade="all, delete-orphan",
    )
    accounts = relationship(
        "PayflowAccountModel",
        back_populates="client",
        cascade="all, delete-orphan",
    )
    rules = relationship(
        "PayflowRuleModel",
        back_populates="client",
        cascade="all, delete-orphan",
    )
    reviews = relationship(
        "PayflowHumanReviewModel",
        back_populates="client",
        cascade="all, delete-orphan",
    )
    strategies = relationship(
        "PayflowStrategyModel",
        back_populates="client",
        cascade="all, delete-orphan",
    )
    communications = relationship(
        "PayflowCommunicationModel",
        back_populates="client",
        cascade="all, delete-orphan",
    )
    email_provider = relationship(
        "PayflowClientEmailProviderModel",
        back_populates="client",
        uselist=False,
        cascade="all, delete-orphan",
    )
    sender_identities = relationship(
        "PayflowClientSenderIdentityModel",
        back_populates="client",
        cascade="all, delete-orphan",
    )


class PayflowClientEmailProviderModel(Base):
    """Per-client SendGrid account credentials (one row per client in v1)."""

    __tablename__ = "payflow_client_email_providers"
    __table_args__ = (
        UniqueConstraint("client_id", name="uq_payflow_client_email_provider_client"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    client_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("payflow_clients.id", ondelete="CASCADE"), nullable=False, index=True
    )
    provider: Mapped[str] = mapped_column(String(32), nullable=False, default="sendgrid")
    api_key_enc: Mapped[str] = mapped_column(Text, nullable=False)
    webhook_verification_key_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    label: Mapped[str | None] = mapped_column(String(128), nullable=True)
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    client = relationship("PayflowClientModel", back_populates="email_provider")
    sender_identities = relationship(
        "PayflowClientSenderIdentityModel",
        back_populates="email_provider",
    )


class PayflowClientSenderIdentityModel(Base):
    """From-address identity under a client's SendGrid account."""

    __tablename__ = "payflow_client_sender_identities"
    __table_args__ = (
        UniqueConstraint("client_id", "email", name="uq_payflow_client_sender_identity_email"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    client_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("payflow_clients.id", ondelete="CASCADE"), nullable=False, index=True
    )
    email_provider_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("payflow_client_email_providers.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    email: Mapped[str] = mapped_column(String(255), nullable=False)
    display_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    domain: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    is_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    is_primary: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    verification_status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="pending"
    )
    sendgrid_domain_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    dns_records: Mapped[list | dict | None] = mapped_column(JSON, nullable=True)
    last_verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    failover_order: Mapped[int] = mapped_column(Integer, nullable=False, default=100)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    connected_by_user_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    client = relationship("PayflowClientModel", back_populates="sender_identities")
    email_provider = relationship(
        "PayflowClientEmailProviderModel", back_populates="sender_identities"
    )


class PayflowAccountSenderOverrideModel(Base):
    """Per-account From failover after spam/unsub without payment."""

    __tablename__ = "payflow_account_sender_overrides"
    __table_args__ = (
        UniqueConstraint("account_id", name="uq_payflow_account_sender_override_account"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("payflow_accounts.id", ondelete="CASCADE"), nullable=False, index=True
    )
    client_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("payflow_clients.id", ondelete="CASCADE"), nullable=False, index=True
    )
    blocked_identity_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("payflow_client_sender_identities.id", ondelete="SET NULL"),
        nullable=True,
    )
    active_identity_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("payflow_client_sender_identities.id", ondelete="SET NULL"),
        nullable=True,
    )
    reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    payment_gate: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    cleared_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class PayflowPortfolioModel(Base):
    """Sub-client / portfolio under a PayFlow client."""

    __tablename__ = "payflow_portfolios"
    __table_args__ = (
        UniqueConstraint("client_id", "code", name="uq_payflow_portfolio_client_code"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    client_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("payflow_clients.id"), nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    code: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(32), default="onboarding", nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    crm_client_number: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    client = relationship("PayflowClientModel", back_populates="portfolios")
    accounts = relationship("PayflowAccountModel", back_populates="portfolio")
    strategies = relationship("PayflowStrategyModel", back_populates="portfolio")


class PayflowAccountModel(Base):
    """Customer account under collection, with linked collection-case fields."""

    __tablename__ = "payflow_accounts"
    __table_args__ = (
        UniqueConstraint(
            "client_id", "account_reference", name="uq_payflow_account_client_reference"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    client_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("payflow_clients.id"), nullable=False, index=True
    )
    portfolio_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("payflow_portfolios.id"), nullable=True, index=True
    )
    customer_name: Mapped[str] = mapped_column(String(255), nullable=False)
    account_reference: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    case_reference: Mapped[str] = mapped_column(String(64), nullable=False)
    original_balance: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    outstanding_balance: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    recovered_balance: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    collection_status: Mapped[str] = mapped_column(String(64), default="Active", nullable=False)
    current_workflow: Mapped[str | None] = mapped_column(String(128), nullable=True)
    last_action: Mapped[str | None] = mapped_column(String(255), nullable=True)
    next_action: Mapped[str | None] = mapped_column(String(255), nullable=True)
    human_review: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    timeline: Mapped[list | None] = mapped_column(JSON, nullable=True)
    customer_first_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    customer_last_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    date_of_birth: Mapped[date | None] = mapped_column(Date, nullable=True)
    age_group: Mapped[str | None] = mapped_column(String(32), nullable=True)
    employment_status: Mapped[str | None] = mapped_column(String(64), nullable=True)
    income_band: Mapped[str | None] = mapped_column(String(64), nullable=True)
    education_level: Mapped[str | None] = mapped_column(String(64), nullable=True)
    customer_segment: Mapped[str | None] = mapped_column(String(128), nullable=True)
    address_line1: Mapped[str | None] = mapped_column(String(255), nullable=True)
    city: Mapped[str | None] = mapped_column(String(128), nullable=True)
    province_state: Mapped[str | None] = mapped_column(String(64), nullable=True)
    postal_code: Mapped[str | None] = mapped_column(String(32), nullable=True)
    country_code: Mapped[str | None] = mapped_column(String(8), nullable=True)
    region: Mapped[str | None] = mapped_column(String(64), nullable=True)
    email: Mapped[str | None] = mapped_column(String(255), nullable=True)
    phone_mobile: Mapped[str | None] = mapped_column(String(32), nullable=True)
    phone_work: Mapped[str | None] = mapped_column(String(32), nullable=True)
    language: Mapped[str | None] = mapped_column(String(8), nullable=True)
    currency_code: Mapped[str | None] = mapped_column(String(8), nullable=True)
    fee_amount: Mapped[float | None] = mapped_column(Float, nullable=True)
    due_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    days_past_due: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_payment_amount: Mapped[float | None] = mapped_column(Float, nullable=True)
    last_payment_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    last_payment_is_ptp: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    ptp_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    ptp_amount: Mapped[float | None] = mapped_column(Float, nullable=True)
    ptp_due_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    account_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    account_category: Mapped[str | None] = mapped_column(String(64), nullable=True)
    negative_balance_reason: Mapped[str | None] = mapped_column(String(128), nullable=True)
    crm_case_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    debtor_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    client_reference_number: Mapped[str | None] = mapped_column(String(128), nullable=True)
    product_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    date_listed: Mapped[date | None] = mapped_column(Date, nullable=True)
    date_incurred: Mapped[date | None] = mapped_column(Date, nullable=True)
    delinquency_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    paid_amount: Mapped[float | None] = mapped_column(Float, nullable=True)
    settlement_rate: Mapped[float | None] = mapped_column(Float, nullable=True)
    commission_rate: Mapped[float | None] = mapped_column(Float, nullable=True)
    last_email_sent_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    last_sms_sent_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    last_contact_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    provincial_hold: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    hold_days: Mapped[int | None] = mapped_column(Integer, nullable=True)
    email_consent: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    sms_opt_out: Mapped[bool | None] = mapped_column(Boolean, default=False, nullable=True)
    # CRM vs PayFlow balance reconciliation (see import_service._reconcile_balance):
    # the outstanding balance the CRM file last reported, and the moment up to which
    # the CRM's number is known to include payments taken through PayFlow.
    # Compliance (jurisdiction rules): the customer's own time zone when known, and
    # the suppression / consent record an operator keeps (cease-communication,
    # attorney, dispute, workplace, SMS consent, inconvenient times, notices …).
    timezone: Mapped[str | None] = mapped_column(String(64), nullable=True)
    compliance_profile: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    crm_outstanding_balance: Mapped[float | None] = mapped_column(Float, nullable=True)
    crm_posted_through: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # AI case reassessment history: recommendations + HR decisions (additive JSON).
    ai_decision_context: Mapped[list | None] = mapped_column(JSON, nullable=True)
    source_updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_crm_refresh_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    client = relationship("PayflowClientModel", back_populates="accounts")
    portfolio = relationship("PayflowPortfolioModel", back_populates="accounts")
    reviews = relationship(
        "PayflowHumanReviewModel",
        back_populates="account",
        cascade="all, delete-orphan",
    )
    communications = relationship(
        "PayflowCommunicationModel",
        back_populates="account",
        cascade="all, delete-orphan",
    )
    email_unsubscribe_events = relationship(
        "PayflowEmailUnsubscribeEventModel",
        back_populates="account",
        cascade="all, delete-orphan",
    )


class PayflowEmailUnsubscribeEventModel(Base):
    """Email preference trail (unsubscribe / resubscribe) for staff review and audit."""

    __tablename__ = "payflow_email_unsubscribe_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("payflow_accounts.id", ondelete="CASCADE"), nullable=False, index=True
    )
    client_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("payflow_clients.id", ondelete="CASCADE"), nullable=False, index=True
    )
    # unsubscribe | resubscribe — null on legacy rows means unsubscribe.
    action: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    # Preference codes from EMAIL_UNSUBSCRIBE_REASONS (JSON list of strings).
    reasons: Mapped[list | None] = mapped_column(JSON, nullable=True)
    comment: Mapped[str | None] = mapped_column(Text, nullable=True)
    # preference_page | one_click | staff | provider
    source: Mapped[str] = mapped_column(String(32), nullable=False, default="preference_page")
    # Set when customer picks a high-risk reason; does not delay unsubscribe itself.
    review_required: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    account_reference: Mapped[str | None] = mapped_column(String(128), nullable=True)
    customer_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    email_masked: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # From address on the originating collection email (when known).
    from_email: Mapped[str | None] = mapped_column(String(255), nullable=True)
    sender_identity_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    # No FK — payflow_communications is declared later; avoid create_all cycles.
    communication_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False, index=True
    )

    account = relationship("PayflowAccountModel", back_populates="email_unsubscribe_events")
    client = relationship("PayflowClientModel")


class PayflowImportRunModel(Base):
    """Traceable CRM file ingest (daily account file in v1)."""

    __tablename__ = "payflow_import_runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    kind: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    # Import lane the file went through: crm | ace (PayflowSourceSystem).
    source_system: Mapped[str] = mapped_column(
        String(16), default="crm", nullable=False, index=True
    )
    file_name: Mapped[str] = mapped_column(String(255), nullable=False)
    stored_path: Mapped[str | None] = mapped_column(String(512), nullable=True)
    uploaded_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id"), nullable=True, index=True
    )
    uploaded_by_name: Mapped[str] = mapped_column(String(255), nullable=False)
    status: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    total_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    processed_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    created_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    updated_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    unchanged_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    failed_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False, index=True
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    uploader = relationship("UserModel")
    errors = relationship(
        "PayflowImportErrorModel",
        back_populates="run",
        cascade="all, delete-orphan",
    )


class PayflowImportJobModel(Base):
    """Async validate/upload job so the UI can poll real row progress."""

    __tablename__ = "payflow_import_jobs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    # account_validate | account_upload | client_validate | client_upload
    job_type: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    # Import lane: crm | ace (PayflowSourceSystem).
    source_system: Mapped[str] = mapped_column(
        String(16), default="crm", nullable=False, index=True
    )
    # queued | running | completed | failed
    status: Mapped[str] = mapped_column(String(32), nullable=False, index=True, default="queued")
    file_name: Mapped[str] = mapped_column(String(255), nullable=False)
    stored_path: Mapped[str | None] = mapped_column(String(512), nullable=True)
    processed_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    total_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    import_run_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("payflow_import_runs.id"), nullable=True, index=True
    )
    result_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id"), nullable=True, index=True
    )
    # Last sign of life (start + every progress report); stale = cut off by a restart.
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False, index=True
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class PayflowImportErrorModel(Base):
    __tablename__ = "payflow_import_errors"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("payflow_import_runs.id"), nullable=False, index=True
    )
    record_id: Mapped[str] = mapped_column(String(128), nullable=False)
    client: Mapped[str] = mapped_column(String(128), nullable=False, default="—")
    sub_client: Mapped[str] = mapped_column(String(128), nullable=False, default="—")
    field: Mapped[str] = mapped_column(String(64), nullable=False)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="Rejected")

    run = relationship("PayflowImportRunModel", back_populates="errors")


class PayflowAiSuggestJobModel(Base):
    """Background auto-suggest run history (Platform ops view)."""

    __tablename__ = "payflow_ai_suggest_jobs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    client_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("payflow_clients.id"), nullable=False, index=True
    )
    # Null = client-level / parent accounts (no sub-client portfolio).
    portfolio_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("payflow_portfolios.id"), nullable=True, index=True
    )
    trigger: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="pending", index=True)
    skip_reason: Mapped[str | None] = mapped_column(String(512), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    requested_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id"), nullable=True, index=True
    )
    import_run_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("payflow_import_runs.id"), nullable=True, index=True
    )
    workflows_created: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    workflow_ids: Mapped[list | None] = mapped_column(JSON, nullable=True)
    segments_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    batches_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    groq_calls: Mapped[int | None] = mapped_column(Integer, nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False, index=True
    )

    client = relationship("PayflowClientModel")
    portfolio = relationship("PayflowPortfolioModel")
    requested_by = relationship("UserModel")


class PayflowStrategyModel(Base):
    """Collection strategy / visual workflow for a client (optionally portfolio-scoped)."""

    __tablename__ = "payflow_strategies"
    __table_args__ = (UniqueConstraint("code", name="uq_payflow_strategy_code"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    code: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    client_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("payflow_clients.id"), nullable=False, index=True
    )
    portfolio_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("payflow_portfolios.id"), nullable=True, index=True
    )
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="Draft")
    origin: Mapped[str] = mapped_column(String(32), nullable=False, default="Human Created")
    # Nullable for additive schema_sync on existing DBs; app always sets on create.
    source: Mapped[str | None] = mapped_column(String(32), nullable=True, default="Human Created")
    # Adaptive B3: event-driven next-best-action layer (default on). Off = fixed flowchart only.
    adaptive: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    coverage: Mapped[str | None] = mapped_column(String(128), nullable=True)
    segment: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    steps: Mapped[list | None] = mapped_column(JSON, nullable=True)
    entry_node_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    ai_context: Mapped[list | None] = mapped_column(JSON, nullable=True)
    ai_proposal_snapshot: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # Segmentation rules used when this workflow's variants were generated (FR-10 / AC17).
    # Later client config edits must not silently change matching for this workflow.
    segmentation_snapshot: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # Regenerate: id of the workflow this one was regenerated from. Plain id (no foreign key),
    # so deleting the parent never blocks or breaks — following the chain just stops there.
    revision_of_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Legacy JSON history — kept for one-time migration into payflow_strategy_versions.
    # New writes go to PayflowStrategyVersionModel only.
    versions: Mapped[list | None] = mapped_column(JSON, nullable=True)
    approved_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    approval_date: Mapped[str | None] = mapped_column(String(64), nullable=True)
    reviewed_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    client = relationship("PayflowClientModel", back_populates="strategies")
    portfolio = relationship("PayflowPortfolioModel", back_populates="strategies")
    version_rows = relationship(
        "PayflowStrategyVersionModel",
        back_populates="strategy",
        cascade="all, delete-orphan",
        order_by="PayflowStrategyVersionModel.id.desc()",
    )


class PayflowStrategyVersionModel(Base):
    """Immutable workflow change-history row (one entry per archive / approve / edit)."""

    __tablename__ = "payflow_strategy_versions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    strategy_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("payflow_strategies.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    event_date: Mapped[str] = mapped_column(String(64), nullable=False)
    note: Mapped[str] = mapped_column(Text, nullable=False, default="")
    status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    origin: Mapped[str | None] = mapped_column(String(32), nullable=True)
    approved_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    approval_date: Mapped[str | None] = mapped_column(String(64), nullable=True)
    reviewer_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    changes: Mapped[list | None] = mapped_column(JSON, nullable=True)
    steps: Mapped[list | None] = mapped_column(JSON, nullable=True)
    segment: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False, index=True
    )

    strategy = relationship("PayflowStrategyModel", back_populates="version_rows")


class PayflowCommunicationModel(Base):
    """Customer collection communication log entry."""

    __tablename__ = "payflow_communications"
    __table_args__ = (UniqueConstraint("code", name="uq_payflow_communication_code"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    code: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    client_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("payflow_clients.id"), nullable=False, index=True
    )
    account_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("payflow_accounts.id"), nullable=False, index=True
    )
    channel: Mapped[str] = mapped_column(String(32), nullable=False)
    purpose: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(64), nullable=False, default="Sent")
    workflow_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    strategy_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("payflow_strategies.id"), nullable=True, index=True
    )
    # Which of the workflow step's texts was sent: "main", or an audience version written for the
    # customer's group (e.g. "age_65_plus"); None when the step had no text and a template was sent.
    # Lets results be compared per version (the step itself: step_id, with the tracking columns below).
    message_audience: Mapped[str | None] = mapped_column(String(64), nullable=True)
    engagement: Mapped[str | None] = mapped_column(String(128), nullable=True)
    date_bucket: Mapped[str | None] = mapped_column(String(32), nullable=True)
    date_label: Mapped[str | None] = mapped_column(String(64), nullable=True)
    time_label: Mapped[str | None] = mapped_column(String(32), nullable=True)
    subject: Mapped[str | None] = mapped_column(String(512), nullable=True)
    body_lines: Mapped[list | None] = mapped_column(JSON, nullable=True)
    payment_link: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    why_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    why_channel: Mapped[str | None] = mapped_column(Text, nullable=True)
    why_timing: Mapped[str | None] = mapped_column(Text, nullable=True)
    events: Mapped[list | None] = mapped_column(JSON, nullable=True)
    balance: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    review_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("payflow_human_reviews.id"), nullable=True, index=True
    )
    provider: Mapped[str | None] = mapped_column(String(32), nullable=True)
    provider_message_id: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    recipient: Mapped[str | None] = mapped_column(String(255), nullable=True)
    provider_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    opens_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    clicks_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    first_opened_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_opened_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    first_clicked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_clicked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_clicked_url: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    engagement_tracking: Mapped[str | None] = mapped_column(String(32), nullable=True)
    payment_initiated: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    payment_completed: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    eligibility_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    restriction_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    rule_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    rule_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    rule_code: Mapped[str | None] = mapped_column(String(128), nullable=True)
    next_eligible_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Email subject performance tracking (all nullable: older rows have none of it).
    # subject_template: the subject before customer values were filled in ({{...}} kept);
    # subject_key: the same, whitespace-normalised - what subjects are grouped by.
    subject_template: Mapped[str | None] = mapped_column(String(512), nullable=True)
    subject_key: Mapped[str | None] = mapped_column(String(512), nullable=True, index=True)
    message_version_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    step_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    strategy_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    run_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    portfolio_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    reminder_stage: Mapped[str | None] = mapped_column(String(32), nullable=True)
    language: Mapped[str | None] = mapped_column(String(16), nullable=True)
    is_manual: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    # Opens the provider flagged as automatic (a mail app pre-loading the email, not a person).
    # They stay in opens_count (existing behaviour); subject performance leaves them out.
    machine_opens_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Actual From used on the wire (client multi-sender / failover).
    from_email: Mapped[str | None] = mapped_column(String(255), nullable=True)
    from_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    sender_identity_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("payflow_client_sender_identities.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    client = relationship("PayflowClientModel", back_populates="communications")
    account = relationship("PayflowAccountModel", back_populates="communications")
    review = relationship("PayflowHumanReviewModel")
    event_rows = relationship(
        "PayflowCommunicationEventModel",
        back_populates="communication",
        cascade="all, delete-orphan",
        order_by="PayflowCommunicationEventModel.id",
    )


class PayflowCommunicationEventModel(Base):
    """Provider/internal communication delivery & engagement events (dedupeable)."""

    __tablename__ = "payflow_communication_events"
    __table_args__ = (
        UniqueConstraint("provider_event_id", name="uq_payflow_comm_provider_event_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    communication_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("payflow_communications.id"), nullable=False, index=True
    )
    provider_event_id: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    event_type: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    detail: Mapped[str | None] = mapped_column(Text, nullable=True)
    payload: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    communication = relationship("PayflowCommunicationModel", back_populates="event_rows")


class PayflowEngagementEventModel(Base):
    """Normalized customer engagement / payment signals for adaptive workflow reassessment (B1)."""

    __tablename__ = "payflow_engagement_events"
    __table_args__ = (
        UniqueConstraint("dedupe_key", name="uq_payflow_engagement_dedupe"),
        Index("ix_payflow_engagement_account_occurred", "account_id", "occurred_at"),
        Index("ix_payflow_engagement_run_processed", "run_id", "processed_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    client_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("payflow_clients.id"), nullable=False, index=True
    )
    account_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("payflow_accounts.id"), nullable=False, index=True
    )
    run_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("payflow_workflow_runs.id", ondelete="SET NULL"), nullable=True, index=True
    )
    strategy_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("payflow_strategies.id", ondelete="SET NULL"), nullable=True, index=True
    )
    communication_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("payflow_communications.id", ondelete="SET NULL"), nullable=True, index=True
    )
    event_type: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    channel: Mapped[str | None] = mapped_column(String(32), nullable=True)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    detail: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    dedupe_key: Mapped[str] = mapped_column(String(255), nullable=False)
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class PayflowPaymentLinkModel(Base):
    """Secure, trackable payment link for a collection case (opaque token, not CRM ids)."""

    __tablename__ = "payflow_payment_links"
    __table_args__ = (
        UniqueConstraint("token", name="uq_payflow_payment_link_token"),
        Index("ix_payflow_payment_links_account_status", "account_id", "status"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    token: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    client_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("payflow_clients.id"), nullable=False, index=True
    )
    account_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("payflow_accounts.id"), nullable=False, index=True
    )
    communication_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("payflow_communications.id"), nullable=True, index=True
    )
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="Active", index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    access_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    clicks_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    last_accessed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_clicked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    events: Mapped[list | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    client = relationship("PayflowClientModel")
    account = relationship("PayflowAccountModel")
    communication = relationship("PayflowCommunicationModel")
    attempts = relationship(
        "PayflowPaymentAttemptModel",
        back_populates="payment_link",
        cascade="all, delete-orphan",
    )


class PayflowPaymentAttemptModel(Base):
    """Customer payment initiation via Stripe Checkout (or local mock when unset)."""

    __tablename__ = "payflow_payment_attempts"
    __table_args__ = (
        UniqueConstraint("public_id", name="uq_payflow_payment_attempt_public_id"),
        Index("ix_payflow_payment_attempts_stripe_session", "stripe_session_id"),
        Index("ix_payflow_payment_attempts_stripe_pi", "stripe_payment_intent_id"),
        Index("ix_payflow_payment_attempts_link_status", "payment_link_id", "status"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    public_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    payment_link_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("payflow_payment_links.id"), nullable=False, index=True
    )
    client_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("payflow_clients.id"), nullable=False, index=True
    )
    account_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("payflow_accounts.id"), nullable=False, index=True
    )
    option_type: Mapped[str] = mapped_column(String(32), nullable=False)
    plan_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    amount: Mapped[float] = mapped_column(Float, nullable=False)
    currency_code: Mapped[str] = mapped_column(String(8), nullable=False, default="USD")
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="Initiated", index=True)
    provider: Mapped[str] = mapped_column(String(32), nullable=False, default="stripe")
    stripe_session_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    stripe_payment_intent_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    checkout_url: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    idempotency_key: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    balance_at_initiation: Mapped[float | None] = mapped_column(Float, nullable=True)
    events: Mapped[list | None] = mapped_column(JSON, nullable=True)
    provider_payload: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # The email / SMS whose payment link the customer came in through (plain id, no foreign key).
    communication_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    payment_link = relationship("PayflowPaymentLinkModel", back_populates="attempts")
    client = relationship("PayflowClientModel")
    account = relationship("PayflowAccountModel")


class PayflowPaymentPlanModel(Base):
    """Customer payment plan — PayFlow owns schedule; Stripe pulls when auto_charge is on."""

    __tablename__ = "payflow_payment_plans"
    __table_args__ = (
        UniqueConstraint("public_id", name="uq_payflow_payment_plan_public_id"),
        Index("ix_payflow_payment_plans_account_status", "account_id", "status"),
        Index(
            "ix_payflow_payment_plans_autocharge",
            "auto_charge_enabled",
            "status",
            "next_due_date",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    public_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    client_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("payflow_clients.id"), nullable=False, index=True
    )
    account_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("payflow_accounts.id"), nullable=False, index=True
    )
    payment_link_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("payflow_payment_links.id"), nullable=True, index=True
    )
    plan_option_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    label: Mapped[str | None] = mapped_column(String(255), nullable=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="Active", index=True)
    installments_total: Mapped[int] = mapped_column(Integer, nullable=False)
    installment_amount: Mapped[float] = mapped_column(Float, nullable=False)
    frequency: Mapped[str] = mapped_column(String(32), nullable=False, default="monthly")
    currency_code: Mapped[str] = mapped_column(String(8), nullable=False, default="USD")
    total_payable: Mapped[float] = mapped_column(Float, nullable=False)
    amount_paid: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    start_date: Mapped[date] = mapped_column(Date, nullable=False)
    next_due_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    auto_charge_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    stripe_customer_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    stripe_payment_method_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    payment_method_type: Mapped[str | None] = mapped_column(String(32), nullable=True)
    consecutive_charge_failures: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    events: Mapped[list | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    client = relationship("PayflowClientModel")
    account = relationship("PayflowAccountModel")
    payment_link = relationship("PayflowPaymentLinkModel")
    installments = relationship(
        "PayflowPaymentPlanInstallmentModel",
        back_populates="plan",
        cascade="all, delete-orphan",
        order_by="PayflowPaymentPlanInstallmentModel.sequence",
    )


class PayflowPaymentPlanInstallmentModel(Base):
    __tablename__ = "payflow_payment_plan_installments"
    __table_args__ = (
        UniqueConstraint("plan_id", "sequence", name="uq_payflow_plan_installment_seq"),
        Index("ix_payflow_plan_installments_due", "due_date", "status"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    plan_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("payflow_payment_plans.id"), nullable=False, index=True
    )
    sequence: Mapped[int] = mapped_column(Integer, nullable=False)
    amount: Mapped[float] = mapped_column(Float, nullable=False)
    due_date: Mapped[date] = mapped_column(Date, nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="Pending", index=True)
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    payment_attempt_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("payflow_payment_attempts.id"), nullable=True
    )
    # Set after ledger row exists (no FK to avoid create_all cycles).
    payment_transaction_public_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    plan = relationship("PayflowPaymentPlanModel", back_populates="installments")


class PayflowPaymentTransactionModel(Base):
    """Durable payment ledger — never delete; refunds/reversals are new rows."""

    __tablename__ = "payflow_payment_transactions"
    __table_args__ = (
        UniqueConstraint("public_id", name="uq_payflow_payment_txn_public_id"),
        # Application enforces one Succeeded payment txn per attempt; provider_ref
        # indexed for lookup (unique not forced — legacy/mock nulls + refunds share refs).
        Index("ix_payflow_payment_txns_provider_ref", "provider_ref"),
        Index("ix_payflow_payment_txns_account", "account_id", "created_at"),
        Index("ix_payflow_payment_txns_attempt", "payment_attempt_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    public_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    client_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("payflow_clients.id"), nullable=False, index=True
    )
    account_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("payflow_accounts.id"), nullable=False, index=True
    )
    payment_attempt_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    payment_plan_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    installment_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    direction: Mapped[str] = mapped_column(String(16), nullable=False, default="payment")
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="Succeeded", index=True)
    option_type: Mapped[str | None] = mapped_column(String(32), nullable=True)
    amount: Mapped[float] = mapped_column(Float, nullable=False)
    currency_code: Mapped[str] = mapped_column(String(8), nullable=False, default="USD")
    provider: Mapped[str | None] = mapped_column(String(32), nullable=True)
    provider_ref: Mapped[str | None] = mapped_column(String(255), nullable=True)
    method_label: Mapped[str | None] = mapped_column(String(64), nullable=True)
    balance_before: Mapped[float | None] = mapped_column(Float, nullable=True)
    balance_after: Mapped[float | None] = mapped_column(Float, nullable=True)
    recovered_delta: Mapped[float | None] = mapped_column(Float, nullable=True)
    related_transaction_public_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    events: Mapped[list | None] = mapped_column(JSON, nullable=True)
    # Which communication this payment is credited to (one per transaction, so never two subjects).
    # attribution_method: "last_click" | "plan" (instalment of a plan that email started) |
    # "none" (no qualifying payment-link click) | NULL (recorded before attribution existed).
    attributed_communication_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    attribution_method: Mapped[str | None] = mapped_column(String(32), nullable=True)
    attributed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    client = relationship("PayflowClientModel")
    account = relationship("PayflowAccountModel")


class PayflowMessageVersionModel(Base):
    """One distinct email / SMS text (subject + body, placeholders kept) that was actually sent.

    The history of what was sent: rows are never changed or deleted, so an old version keeps its
    results after a workflow's text is edited. Communications point here (message_version_id).
    """

    __tablename__ = "payflow_message_versions"
    __table_args__ = (
        UniqueConstraint("client_id", "content_hash", name="uq_payflow_message_version_content"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    client_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("payflow_clients.id"), nullable=False, index=True
    )
    # sha256 of channel + language + subject + body (whitespace-normalised).
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    channel: Mapped[str] = mapped_column(String(32), nullable=False)
    language: Mapped[str | None] = mapped_column(String(16), nullable=True)
    subject_template: Mapped[str | None] = mapped_column(String(512), nullable=True)
    subject_key: Mapped[str | None] = mapped_column(String(512), nullable=True, index=True)
    body_template: Mapped[str] = mapped_column(Text, nullable=False, default="")
    purpose: Mapped[str | None] = mapped_column(String(64), nullable=True)
    reminder_stage: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # "AI Generated" | "Human Created" | "AI Generated, Human Edited" | "System Template"
    origin: Mapped[str | None] = mapped_column(String(48), nullable=True)
    # Where it was first used (plain ids, no foreign keys: a deleted workflow keeps its history).
    strategy_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    step_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    strategy_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    template_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # Which of the step's texts this is: "main", or an audience version written for one group of
    # customers (e.g. "age_65_plus", workflow_suggestion/audiences.py); None for a template / older rows.
    audience: Mapped[str | None] = mapped_column(String(64), nullable=True)
    first_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class PayflowMessageProposalModel(Base):
    """An AI recommendation for one email step of a workflow, waiting for a human decision.

    The AI never changes a workflow: a proposal only becomes workflow text when a user accepts
    (or edits and accepts) it, through the normal workflow update / approval path.
    """

    __tablename__ = "payflow_message_proposals"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    client_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("payflow_clients.id"), nullable=False, index=True
    )
    strategy_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    step_id: Mapped[str] = mapped_column(String(64), nullable=False)
    step_title: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # "Retain" | "Revise" | "Test alternative subjects" | "Replace" | "Insufficient data"
    recommendation: Mapped[str] = mapped_column(String(48), nullable=False)
    # "Pending" | "Accepted" | "Edited" | "Rejected"
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="Pending", index=True)
    existing_subject: Mapped[str | None] = mapped_column(String(512), nullable=True)
    existing_body: Mapped[str | None] = mapped_column(Text, nullable=True)
    proposed_subject: Mapped[str | None] = mapped_column(String(512), nullable=True)
    proposed_body: Mapped[str | None] = mapped_column(Text, nullable=True)
    alternative_subjects: Mapped[list | None] = mapped_column(JSON, nullable=True)
    explanation: Mapped[str | None] = mapped_column(Text, nullable=True)
    # {"step": metrics, "peers": metrics, "examples": [...], "scope": "..."} - numbers only.
    evidence: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # What was put on the workflow when accepted (the proposal as written, or the user's edit).
    final_subject: Mapped[str | None] = mapped_column(String(512), nullable=True)
    final_body: Mapped[str | None] = mapped_column(Text, nullable=True)
    decision_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    decided_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class PayflowEmailSubjectInsightModel(Base):
    """Durable cache of AI explanations for email subject / KPI / section insights (BE-07).

    Keyed by a hash of the exact numbers shown to the model so a stored answer is never about
    stale metrics. TTL is enforced on read via ``EMAIL_INSIGHT_CACHE_MINUTES``.
    """

    __tablename__ = "payflow_email_subject_insights"
    __table_args__ = (
        UniqueConstraint("facts_hash", name="uq_payflow_email_subject_insight_hash"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    facts_hash: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    insight: Mapped[str] = mapped_column(Text, nullable=False)
    observations: Mapped[list | None] = mapped_column(JSON, nullable=True)
    generated_by: Mapped[str] = mapped_column(String(32), nullable=False, default="ai")
    subject_key: Mapped[str | None] = mapped_column(String(512), nullable=True, index=True)
    scope: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    client_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("payflow_clients.id"), nullable=True, index=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False, index=True
    )


class PayflowOperationalExceptionModel(Base):
    """Operational failure requiring attention (separate from Human Review governance)."""

    __tablename__ = "payflow_operational_exceptions"
    __table_args__ = (
        UniqueConstraint("dedupe_key", name="uq_payflow_ops_exception_dedupe"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    exception_type: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    severity: Mapped[str] = mapped_column(String(32), nullable=False, default="Medium")
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="Open", index=True)
    retriable: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    client_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("payflow_clients.id"), nullable=True, index=True
    )
    account_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("payflow_accounts.id"), nullable=True, index=True
    )
    source_entity_type: Mapped[str | None] = mapped_column(String(64), nullable=True)
    source_entity_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    diagnostic_ref: Mapped[str | None] = mapped_column(String(512), nullable=True)
    link: Mapped[str | None] = mapped_column(String(512), nullable=True)
    dedupe_key: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    acknowledged_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    acknowledged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    resolved_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    client = relationship("PayflowClientModel")
    account = relationship("PayflowAccountModel")


class PayflowRuleModel(Base):
    """Governance rule — system-wide or client-scoped."""

    __tablename__ = "payflow_rules"
    __table_args__ = (UniqueConstraint("code", name="uq_payflow_rule_code"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    code: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    rule_type: Mapped[str] = mapped_column(String(32), nullable=False, default="Client Rule")
    client_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("payflow_clients.id"), nullable=True, index=True
    )
    category: Mapped[str] = mapped_column(String(64), nullable=False)
    logic: Mapped[str] = mapped_column(String(8), nullable=False, default="ALL")
    conditions: Mapped[list | None] = mapped_column(JSON, nullable=True)
    action: Mapped[str] = mapped_column(String(128), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="Draft")
    created_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    triggers_7d: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    applied_to: Mapped[list | None] = mapped_column(JSON, nullable=True)
    history: Mapped[list | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    client = relationship("PayflowClientModel", back_populates="rules")
    reviews = relationship("PayflowHumanReviewModel", back_populates="rule")


class PayflowHumanReviewModel(Base):
    """Exception queue item requiring supervisor judgement before a proposed action."""

    __tablename__ = "payflow_human_reviews"
    __table_args__ = (UniqueConstraint("code", name="uq_payflow_human_review_code"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    code: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    client_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("payflow_clients.id"), nullable=False, index=True
    )
    account_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("payflow_accounts.id"), nullable=False, index=True
    )
    rule_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("payflow_rules.id"), nullable=True, index=True
    )
    strategy_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("payflow_strategies.id"), nullable=True, index=True
    )
    workflow_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    exception_step_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    priority: Mapped[str] = mapped_column(String(32), nullable=False, default="Normal")
    reason: Mapped[str] = mapped_column(String(255), nullable=False)
    condition_text: Mapped[str | None] = mapped_column(String(512), nullable=True)
    observed_value: Mapped[str | None] = mapped_column(String(512), nullable=True)
    proposed_action: Mapped[str] = mapped_column(String(255), nullable=False)
    confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    explanation: Mapped[list | None] = mapped_column(JSON, nullable=True)
    context: Mapped[list | None] = mapped_column(JSON, nullable=True)
    timeline: Mapped[list | None] = mapped_column(JSON, nullable=True)
    waiting_minutes: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="Awaiting Review")
    assigned_supervisor: Mapped[str | None] = mapped_column(String(255), nullable=True)
    assigned_user_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id"), nullable=True, index=True
    )
    decided_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id"), nullable=True, index=True
    )
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    final_action: Mapped[str | None] = mapped_column(String(512), nullable=True)
    guidance: Mapped[str | None] = mapped_column(Text, nullable=True)
    rejection_reason: Mapped[str | None] = mapped_column(String(255), nullable=True)
    hold_until: Mapped[str | None] = mapped_column(String(128), nullable=True)
    history: Mapped[list | None] = mapped_column(JSON, nullable=True)
    days_past_due: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    # Optimistic concurrency token — bumped on every lifecycle/decision write.
    decision_version: Mapped[int | None] = mapped_column(Integer, nullable=True, default=1)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    client = relationship("PayflowClientModel", back_populates="reviews")
    account = relationship("PayflowAccountModel", back_populates="reviews")
    rule = relationship("PayflowRuleModel", back_populates="reviews")
    strategy = relationship("PayflowStrategyModel")
    assigned_user = relationship("UserModel", foreign_keys=[assigned_user_id])
    decided_by_user = relationship("UserModel", foreign_keys=[decided_by_user_id])
    audit_events = relationship(
        "PayflowHumanReviewAuditModel",
        back_populates="review",
        cascade="all, delete-orphan",
        order_by="PayflowHumanReviewAuditModel.id",
    )


class PayflowHumanReviewAuditModel(Base):
    """Immutable audit trail for Human Review lifecycle and decisions."""

    __tablename__ = "payflow_human_review_audits"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    review_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("payflow_human_reviews.id"), nullable=False, index=True
    )
    event: Mapped[str] = mapped_column(String(128), nullable=False)
    detail: Mapped[str | None] = mapped_column(Text, nullable=True)
    actor_user_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id"), nullable=True, index=True
    )
    actor_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    before_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    after_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    before_values: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    after_values: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False, index=True
    )

    review = relationship("PayflowHumanReviewModel", back_populates="audit_events")
    actor = relationship("UserModel")


class PayflowClientFieldMappingModel(Base):
    """CRM source field → PayFlow field mapping for a client."""

    __tablename__ = "payflow_client_field_mappings"
    __table_args__ = (
        UniqueConstraint(
            "client_id", "source_field", name="uq_payflow_client_source_field"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    client_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("payflow_clients.id"), nullable=False, index=True
    )
    source_field: Mapped[str] = mapped_column(String(128), nullable=False)
    payflow_field: Mapped[str | None] = mapped_column(String(128), nullable=True)
    sample_value: Mapped[str | None] = mapped_column(String(255), nullable=True)
    status: Mapped[str] = mapped_column(String(32), default="unmapped", nullable=False)
    is_required: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    sort_order: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    client = relationship("PayflowClientModel", back_populates="field_mappings")


class PayflowUserMembershipModel(Base):
    """Links a platform user to their PayFlow role (one membership per user)."""

    __tablename__ = "payflow_user_memberships"
    __table_args__ = (UniqueConstraint("user_id", name="uq_payflow_user_membership"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id"), nullable=False
    )
    payflow_role_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("payflow_roles.id"), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    user = relationship("UserModel", back_populates="payflow_membership")
    role = relationship("PayflowRoleModel", back_populates="memberships")
    client_assignments = relationship(
        "PayflowUserClientAssignmentModel",
        back_populates="membership",
        cascade="all, delete-orphan",
    )


# ---------------------------------------------------------------------------
# PAYFLOW — LINK TABLES
# ---------------------------------------------------------------------------


class PayflowRolePermissionModel(Base):
    __tablename__ = "payflow_role_permissions"
    __table_args__ = (
        UniqueConstraint("payflow_role_id", "permission_id", name="uq_payflow_role_permission"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    payflow_role_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("payflow_roles.id"), nullable=False
    )
    permission_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("payflow_permissions.id"), nullable=False
    )

    role = relationship("PayflowRoleModel", back_populates="permission_links")
    permission = relationship("PayflowPermissionModel", back_populates="role_links")


class PayflowUserClientAssignmentModel(Base):
    """WHERE a client-scoped PayFlow user may work."""

    __tablename__ = "payflow_user_client_assignments"
    __table_args__ = (
        UniqueConstraint(
            "membership_id", "client_id", name="uq_payflow_membership_client"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    membership_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("payflow_user_memberships.id"), nullable=False
    )
    client_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("payflow_clients.id"), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    # False = every portfolio of the client. True = only ``portfolios`` (none = nothing).
    portfolio_restricted: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    membership = relationship("PayflowUserMembershipModel", back_populates="client_assignments")
    client = relationship("PayflowClientModel", back_populates="assignments")
    portfolios = relationship(
        "PayflowUserPortfolioAssignmentModel",
        back_populates="assignment",
        cascade="all, delete-orphan",
    )
    permissions = relationship(
        "PayflowUserClientPermissionModel",
        back_populates="assignment",
        cascade="all, delete-orphan",
    )


class PayflowUserClientPermissionModel(Base):
    """WHAT a user may do inside an assigned client."""

    __tablename__ = "payflow_user_client_permissions"
    __table_args__ = (
        UniqueConstraint(
            "assignment_id", "permission_id", name="uq_payflow_assignment_permission"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    assignment_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("payflow_user_client_assignments.id"), nullable=False
    )
    permission_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("payflow_permissions.id"), nullable=False
    )

    assignment = relationship("PayflowUserClientAssignmentModel", back_populates="permissions")
    permission = relationship("PayflowPermissionModel", back_populates="assignment_links")


# ---------------------------------------------------------------------------
# AUTH SUPPORT
# ---------------------------------------------------------------------------


class AuthTokenModel(Base):
    __tablename__ = "auth_tokens"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id"), nullable=False
    )
    token_hash: Mapped[str] = mapped_column(String(255), unique=True, nullable=False)
    token_type: Mapped[str] = mapped_column(String(32), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class UserSessionModel(Base):
    """Single active login session per user — new login revokes prior rows."""

    __tablename__ = "user_sessions"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id"), nullable=False, index=True
    )
    refresh_jti: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoke_reason: Mapped[str | None] = mapped_column(String(32), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    user = relationship("UserModel", back_populates="sessions")
    refresh_tokens = relationship("RefreshTokenModel", back_populates="session")


class RefreshTokenModel(Base):
    __tablename__ = "refresh_tokens"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id"), nullable=False
    )
    session_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("user_sessions.id"), nullable=True, index=True
    )
    jti: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    user = relationship("UserModel", back_populates="refresh_tokens")
    session = relationship("UserSessionModel", back_populates="refresh_tokens")


class TokenDenylistModel(Base):
    __tablename__ = "token_denylist"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    jti: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class EmailLogModel(Base):
    """Outbound email archive — used when SMTP is not configured (Phase 1)."""

    __tablename__ = "email_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    to_email: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    subject: Mapped[str] = mapped_column(String(500), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    email_type: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    action_link: Mapped[str | None] = mapped_column(Text, nullable=True)
    related_user_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id"), nullable=True
    )
    status: Mapped[str] = mapped_column(String(32), default="logged", nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class PayflowNotificationModel(Base):
    """In-app notification inbox for PayFlow users (supervisors + ops admins)."""

    __tablename__ = "payflow_notifications"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id"), nullable=False, index=True
    )
    notification_type: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    body: Mapped[str | None] = mapped_column(String(512), nullable=True)
    link: Mapped[str | None] = mapped_column(String(512), nullable=True)
    client_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("payflow_clients.id"), nullable=True, index=True
    )
    details: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # Dealt with for everyone (an agent answered or closed), unlike read_at.
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    resolved_reason: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # The account it is about, so it can follow portfolio access. Empty on older rows.
    account_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    entity_type: Mapped[str | None] = mapped_column(String(64), nullable=True)
    entity_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    user = relationship("UserModel")
    client = relationship("PayflowClientModel")


class DeletionLogModel(Base):
    """Permanent audit of admin deletes — snapshot + related cascade + actor."""

    __tablename__ = "deletion_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    module: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    entity_type: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    entity_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    entity_label: Mapped[str] = mapped_column(String(512), nullable=False)
    activity: Mapped[str] = mapped_column(String(64), default="delete", nullable=False)
    source: Mapped[str | None] = mapped_column(String(512), nullable=True)
    actor_user_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), nullable=True, index=True
    )
    actor_name: Mapped[str] = mapped_column(String(255), nullable=False)
    actor_email: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    actor_role: Mapped[str] = mapped_column(String(128), nullable=False)
    record_snapshot: Mapped[dict | list | None] = mapped_column(JSON, nullable=True)
    related_deleted: Mapped[list | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False, index=True
    )


class PayflowWorkflowRunModel(Base):
    """One enrollment of an account onto an active strategy version."""

    __tablename__ = "payflow_workflow_runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("payflow_accounts.id"), nullable=False, index=True
    )
    strategy_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("payflow_strategies.id"), nullable=False, index=True
    )
    strategy_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    client_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("payflow_clients.id"), nullable=False, index=True
    )
    portfolio_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("payflow_portfolios.id"), nullable=True, index=True
    )
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="Active", index=True)
    current_step_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    segment: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    human_review_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("payflow_human_reviews.id"), nullable=True, index=True
    )
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    # Amount already recovered when the run started. Condition "Payment Status" counts only payments
    # made since then: a part payment from before the workflow is not the customer acting on it.
    # Null on runs from before this column (they count every part payment, as before).
    recovered_at_start: Mapped[float | None] = mapped_column(Float, nullable=True)
    # Adaptive B4: latest engagement label for Ops screens.
    engagement_state: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # Adaptive: preferred channel after switch_channel (Email / SMS).
    preferred_channel: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # Adaptive: {planned_step_id: follow_up_step_id} swaps awaiting send.
    swaps: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    last_reassessed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class PayflowAdaptiveDecisionModel(Base):
    """Audit trail for adaptive next-best-action decisions (B4/B5)."""

    __tablename__ = "payflow_adaptive_decisions"
    __table_args__ = (
        Index("ix_payflow_adaptive_decisions_run_status", "run_id", "status"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("payflow_workflow_runs.id", ondelete="CASCADE"), nullable=False, index=True
    )
    account_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("payflow_accounts.id"), nullable=False, index=True
    )
    strategy_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("payflow_strategies.id"), nullable=False, index=True
    )
    trigger_event_ids: Mapped[list | None] = mapped_column(JSON, nullable=True)
    decided_by: Mapped[str] = mapped_column(String(32), nullable=False, default="rules")
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    replace_step_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    follow_up_step_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    channel: Mapped[str | None] = mapped_column(String(32), nullable=True)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    confidence: Mapped[int | None] = mapped_column(Integer, nullable=True)
    needs_approval: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="executed", index=True)
    decided_by_user: Mapped[str | None] = mapped_column(String(255), nullable=True)
    decision_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    human_review_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    executed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    outcome: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    context: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class PayflowWorkflowStepRunModel(Base):
    """Audit row for a single step execution within a workflow run."""

    __tablename__ = "payflow_workflow_step_runs"
    __table_args__ = (
        UniqueConstraint(
            "run_id", "step_id", "attempt", name="uq_payflow_workflow_step_run_attempt"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("payflow_workflow_runs.id", ondelete="CASCADE"), nullable=False, index=True
    )
    job_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    step_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    kind: Mapped[str] = mapped_column(String(64), nullable=False)
    attempt: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="pending", index=True)
    scheduled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    result_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class PayflowWorkflowJobModel(Base):
    """Thin due-queue for the workflow worker (SKIP LOCKED + LISTEN/NOTIFY)."""

    __tablename__ = "payflow_workflow_jobs"
    __table_args__ = (
        Index("ix_payflow_workflow_jobs_due", "status", "scheduled_at", "priority"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    job_type: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    run_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("payflow_workflow_runs.id", ondelete="SET NULL"), nullable=True, index=True
    )
    strategy_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    step_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    account_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    payload: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="pending", index=True)
    priority: Mapped[int] = mapped_column(Integer, nullable=False, default=100)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=5)
    scheduled_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False, index=True
    )
    locked_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    locked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class PayflowWorkflowWorkerLogModel(Base):
    """Operator-facing event stream for workflow worker activity."""

    __tablename__ = "payflow_workflow_worker_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    event_type: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    level: Mapped[str] = mapped_column(String(16), nullable=False, default="info", index=True)
    message: Mapped[str] = mapped_column(String(512), nullable=False)
    detail: Mapped[str | None] = mapped_column(Text, nullable=True)
    client_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    portfolio_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    account_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    strategy_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    run_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    job_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    step_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False, index=True
    )


class SmsLogModel(Base):
    """Outbound SMS archive (Twilio or log-only)."""

    __tablename__ = "sms_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    to_phone: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    sms_type: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(32), default="logged", nullable=False, index=True)
    provider_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    account_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    run_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    client_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False, index=True
    )


# ---------------------------------------------------------------------------
# Compliance rules (jurisdiction-based): catalogue, versions, calendar, audit,
# client mapping, counted contact events.
# ---------------------------------------------------------------------------


class PayflowComplianceRuleModel(Base):
    """One jurisdiction-specific compliance rule (current version)."""

    __tablename__ = "payflow_compliance_rules"
    __table_args__ = (
        UniqueConstraint("code", name="uq_payflow_compliance_rule_code"),
        Index("ix_payflow_compliance_rules_scope", "status", "country", "state"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    code: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    # UI group (9) and the story's rule category / type (JUR-01 … JUR-25).
    category: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    rule_type: Mapped[str] = mapped_column(String(16), nullable=False, index=True)
    # Classification: Mandatory | Client Configurable | Advisory.
    enforcement: Mapped[str] = mapped_column(String(32), nullable=False, default="Mandatory")
    regulatory_authority: Mapped[str | None] = mapped_column(String(255), nullable=True)
    legal_reference: Mapped[str | None] = mapped_column(Text, nullable=True)
    source: Mapped[str | None] = mapped_column(String(255), nullable=True)
    jurisdiction_type: Mapped[str | None] = mapped_column(String(32), nullable=True)
    country: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    state: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    region: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    city: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    postal: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    collector_type: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    debt_type: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    channel: Mapped[str] = mapped_column(String(32), nullable=False, default="All Channels")
    logic: Mapped[str] = mapped_column(String(8), nullable=False, default="AND")
    conditions: Mapped[list | None] = mapped_column(JSON, nullable=True)
    settings: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    action: Mapped[str] = mapped_column(String(32), nullable=False, default="Block")
    override_policy: Mapped[str | None] = mapped_column(String(64), nullable=True)
    priority: Mapped[int] = mapped_column(Integer, nullable=False, default=100)
    effective_from: Mapped[date | None] = mapped_column(Date, nullable=True)
    effective_until: Mapped[date | None] = mapped_column(Date, nullable=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="Draft", index=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    # Null = applies to every client; set = an extra rule for that client only.
    client_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("payflow_clients.id"), nullable=True, index=True
    )
    is_library: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    updated_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    submitted_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    approved_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    rejection_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    version_rows = relationship(
        "PayflowComplianceRuleVersionModel",
        back_populates="rule",
        cascade="all, delete-orphan",
        order_by="PayflowComplianceRuleVersionModel.id.desc()",
    )


class PayflowComplianceRuleVersionModel(Base):
    """Immutable snapshot of a rule at one version (history is never overwritten)."""

    __tablename__ = "payflow_compliance_rule_versions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    rule_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("payflow_compliance_rules.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    event: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    snapshot: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    change_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    changed_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False, index=True
    )

    rule = relationship("PayflowComplianceRuleModel", back_populates="version_rows")


class PayflowComplianceHolidayModel(Base):
    """Blackout date for a country (optionally one state / province)."""

    __tablename__ = "payflow_compliance_holidays"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    holiday_date: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    recurring: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    country: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    state: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    source: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class PayflowComplianceAuditModel(Base):
    """Who changed or evaluated what, with before / after values."""

    __tablename__ = "payflow_compliance_audit"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    # rule | holiday | client_mapping | account_profile | evaluation
    entity_type: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    entity_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    rule_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    rule_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    client_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    account_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    event: Mapped[str] = mapped_column(String(255), nullable=False)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    before: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    after: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    approval: Mapped[str | None] = mapped_column(String(64), nullable=True)
    actor_user_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    actor_name: Mapped[str] = mapped_column(String(255), nullable=False, default="PayFlow")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False, index=True
    )


class PayflowClientComplianceRuleModel(Base):
    """A compliance rule associated with a client; optional rules can be switched off."""

    __tablename__ = "payflow_client_compliance_rules"
    __table_args__ = (
        UniqueConstraint("client_id", "rule_id", name="uq_payflow_client_compliance_rule"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    client_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("payflow_clients.id"), nullable=False, index=True
    )
    rule_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("payflow_compliance_rules.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    source: Mapped[str] = mapped_column(String(32), nullable=False, default="auto")
    updated_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class PayflowComplianceEventModel(Base):
    """A counted contact (attempt, completed contact, conversation).

    ``event_key`` is unique: the same provider event delivered twice is stored
    once, so it is never counted twice toward a frequency limit.
    """

    __tablename__ = "payflow_compliance_events"
    __table_args__ = (
        UniqueConstraint("event_key", name="uq_payflow_compliance_event_key"),
        Index("ix_payflow_compliance_events_account", "account_id", "occurred_at"),
        Index("ix_payflow_compliance_events_debtor", "client_id", "debtor_ref", "occurred_at"),
        Index("ix_payflow_compliance_events_portfolio", "client_id", "portfolio_id", "occurred_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    event_key: Mapped[str] = mapped_column(String(255), nullable=False)
    client_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    account_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    debtor_ref: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # Portfolio ≈ creditor book within a client (FR-08 creditor scope).
    portfolio_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    channel: Mapped[str] = mapped_column(String(32), nullable=False)
    kind: Mapped[str] = mapped_column(String(32), nullable=False, default="attempted")
    source: Mapped[str | None] = mapped_column(String(64), nullable=True)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class PayflowComplianceOverrideModel(Base):
    """A time-bounded, authorized exception to one compliance rule for one account (FR-13).

    Mandatory rules with ``override_policy = Not Permitted`` cannot be overridden.
    Only an Approved override inside its validity window may clear a restriction;
    the evaluation engine itself is unchanged — overrides are applied after it runs.
    """

    __tablename__ = "payflow_compliance_overrides"
    __table_args__ = (
        Index("ix_payflow_compliance_overrides_account", "account_id", "status", "valid_until"),
        Index("ix_payflow_compliance_overrides_rule", "rule_id", "status"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    client_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    rule_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("payflow_compliance_rules.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    channel: Mapped[str] = mapped_column(String(32), nullable=False, default="All Channels")
    # Pending | Approved | Rejected | Expired | Used
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="Pending", index=True)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    evidence: Mapped[str] = mapped_column(Text, nullable=False)
    requested_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    requested_by_user_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    requested_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    reviewed_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    reviewed_by_user_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    review_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    valid_from: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    valid_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    communication_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# PAYFLOW — DEMOGRAPHIC SEGMENTATION CONFIG
# ---------------------------------------------------------------------------


class PayflowSegmentationConfigModel(Base):
    """Per-client demographic segmentation rules for communication variants."""

    __tablename__ = "payflow_segmentation_configs"
    __table_args__ = (UniqueConstraint("client_id", name="uq_payflow_segmentation_config_client"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    client_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("payflow_clients.id", ondelete="CASCADE"), nullable=False, index=True
    )
    config: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    updated_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class PayflowSegmentationConfigVersionModel(Base):
    """Immutable history of segmentation config changes (FR-10)."""

    __tablename__ = "payflow_segmentation_config_versions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    config_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("payflow_segmentation_configs.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    client_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("payflow_clients.id", ondelete="CASCADE"), nullable=False, index=True
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    config: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    changed_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False, index=True
    )


class PayflowDailyAccountCountModel(Base):
    """How many accounts / active cases a portfolio had at the start of a UTC day (Dashboard trends)."""

    __tablename__ = "payflow_daily_account_counts"
    __table_args__ = (
        UniqueConstraint("day", "client_id", "portfolio_id", name="uq_payflow_daily_account_count"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    day: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    # No foreign keys: the history stays when a client or portfolio is deleted.
    client_id: Mapped[int] = mapped_column(Integer, nullable=False)
    portfolio_id: Mapped[int] = mapped_column(Integer, nullable=False, default=0)  # 0 = no portfolio
    accounts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    active_cases: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class PayflowUserAccessHistoryModel(Base):
    """One change of a user's access. Deleted with the user; an actor keeps the name next to it."""

    __tablename__ = "payflow_user_access_history"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False, index=True)
    event: Mapped[str] = mapped_column(String(500), nullable=False)
    actor_user_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    actor_name: Mapped[str | None] = mapped_column(String(255), nullable=True)  # empty: PayFlow
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class PayflowSenderAuditModel(Base):
    """One change of a client's SendGrid connection or sender emails. Never holds a key."""

    __tablename__ = "payflow_sender_audit"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    client_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    previous: Mapped[str | None] = mapped_column(String(500), nullable=True)
    next: Mapped[str | None] = mapped_column(String(500), nullable=True)
    actor_user_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    actor_name: Mapped[str | None] = mapped_column(String(255), nullable=True)  # empty: PayFlow
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


# Customer replies (own module; imported here so create_all sees the tables)
from app.infrastructure.database.models.replies import (  # noqa: E402,F401
    PayflowConversationAttachmentModel,
    PayflowConversationAuditModel,
    PayflowConversationDraftModel,
    PayflowConversationMessageModel,
    PayflowConversationModel,
    PayflowConversationReadModel,
    PayflowInboundEmailModel,
    PayflowInboundEndpointModel,
    PayflowReplyAddressModel,
    PayflowReplyAiDraftModel,
    PayflowReplyDomainAuditModel,
    PayflowReplyIntentModel,
    PayflowReplyOutcomeModel,
    PayflowUserPortfolioAssignmentModel,
    PayflowWorkflowHoldModel,
)

# Backward-compatible aliases
# ---------------------------------------------------------------------------

RoleModel = PlatformRoleModel
OrganizationProductModel = OrganizationProductEntitlementModel
UserProductModel = UserProductAssignmentModel
MenuSectionModel = NavigationSectionModel
MenuItemModel = NavigationItemModel
PersonModel = UserModel
OrgProductEntitlementModel = OrganizationProductEntitlementModel
PersonProductAssignmentModel = UserProductAssignmentModel
