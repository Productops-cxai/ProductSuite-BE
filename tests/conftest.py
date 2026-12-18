from datetime import datetime, timezone
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.security import hash_password
from app.infrastructure.database.models import (
    MenuItemModel,
    MenuSectionModel,
    OrganizationModel,
    OrganizationProductModel,
    PayflowRoleModel,
    PayflowUserMembershipModel,
    ProductModel,
    RoleModel,
    UserModel,
    UserProductModel,
)
from app.infrastructure.database.session import Base, get_db
from app.main import app
from app.shared.enums import (
    EntitlementStatus,
    MenuContext,
    PayflowRoleCode,
    PayflowRoleScope,
    PersonStatus,
    PlatformRole,
    ProductStatus,
)


@pytest.fixture(autouse=True)
def message_ai_off():
    """Suggest / Regenerate also write email & SMS text — never call the real AI from tests.

    By default the message writer's AI is unavailable, so workflows keep their templates
    (as before). Tests of the writer patch message_writer.call_llm with their own fake.
    """
    from app.core.exceptions import ServiceUnavailableError
    from app.modules.payflow.services import case_reassessment_service
    from app.modules.payflow.services.reply_assist import drafts, intents
    from app.modules.payflow.services.workflow_suggestion import message_brief, message_writer, next_action_ai

    off = ServiceUnavailableError("AI is off in tests")
    # Case reassessment asks the AI too; off, it uses its fixed rules (tests patch it to try the AI).
    # The message briefs (plan per audience) too; off, messages are written without them.
    # Adaptive workflows' next action too; off, the rules' answer stands.
    # Customer replies' intent too; off, the email is saved as "failed" and the agent works without it.
    # And the draft answers for agents; off, asking for one is refused (tests patch it to try the AI).
    with patch.object(message_writer, "call_llm", side_effect=off), patch.object(
        case_reassessment_service, "call_llm", side_effect=off
    ), patch.object(message_brief, "call_llm", side_effect=off), patch.object(
        next_action_ai, "call_llm", side_effect=off
    ), patch.object(intents, "call_llm", side_effect=off), patch.object(drafts, "call_llm", side_effect=off):
        yield


@pytest.fixture()
def db_session():
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    session = TestingSessionLocal()

    admin_role = RoleModel(
        code=PlatformRole.PLATFORM_SUPER_ADMIN.value,
        name="Platform Super Admin",
    )
    user_role = RoleModel(
        code=PlatformRole.PLATFORM_USER.value,
        name="Platform User",
    )
    session.add_all([admin_role, user_role])
    session.flush()

    org = OrganizationModel(name="Test Org", is_internal=True)
    session.add(org)
    session.flush()

    payflow = ProductModel(
        name="PayFlow",
        code="PAYFLOW",
        description="Collections",
        status=ProductStatus.ACTIVE.value,
    )
    insight = ProductModel(
        name="InsightIQ",
        code="INSIGHTIQ",
        description="Analytics sample",
        status=ProductStatus.ACTIVE.value,
    )
    session.add_all([payflow, insight])
    session.flush()

    admin = UserModel(
        full_name="Platform Super Admin",
        email="admin@payflow.ai",
        password_hash=hash_password("Admin@12345"),
        organization_id=org.id,
        role_id=admin_role.id,
        status=PersonStatus.ACTIVE.value,
    )
    user = UserModel(
        full_name="Ops User",
        email="ops@example.com",
        password_hash=hash_password("User@12345"),
        organization_id=org.id,
        role_id=user_role.id,
        status=PersonStatus.ACTIVE.value,
    )
    session.add_all([admin, user])
    session.flush()

    session.add_all(
        [
            OrganizationProductModel(
                organization_id=org.id,
                product_id=payflow.id,
                status=EntitlementStatus.GRANTED.value,
                granted_at=datetime.now(timezone.utc),
            ),
            OrganizationProductModel(
                organization_id=org.id,
                product_id=insight.id,
                status=EntitlementStatus.GRANTED.value,
                granted_at=datetime.now(timezone.utc),
            ),
            UserProductModel(user_id=admin.id, product_id=payflow.id),
            UserProductModel(user_id=admin.id, product_id=insight.id),
            UserProductModel(user_id=user.id, product_id=payflow.id),
        ]
    )

    ops_admin = PayflowRoleModel(
        code=PayflowRoleCode.OPERATIONS_ADMIN.value,
        name="Operations Admin",
        scope=PayflowRoleScope.PLATFORM_WIDE.value,
        description="Full access",
        is_built_in=True,
    )
    supervisor = PayflowRoleModel(
        code=PayflowRoleCode.SUPERVISOR.value,
        name="Supervisor",
        scope=PayflowRoleScope.CLIENT_SCOPED.value,
        description="Client scoped",
        is_built_in=True,
    )
    session.add_all([ops_admin, supervisor])
    session.flush()
    session.add_all(
        [
            PayflowUserMembershipModel(user_id=admin.id, payflow_role_id=ops_admin.id),
            PayflowUserMembershipModel(user_id=user.id, payflow_role_id=ops_admin.id),
        ]
    )

    section = MenuSectionModel(
        key="platform",
        label="PLATFORM",
        context=MenuContext.PLATFORM_ADMIN.value,
        product_code="",
        sort_order=1,
    )
    session.add(section)
    session.flush()
    session.add(
        MenuItemModel(
            section_id=section.id,
            key="overview",
            label="Overview",
            route="/platform/overview",
            icon="layout",
            sort_order=1,
            required_role_code=PlatformRole.PLATFORM_SUPER_ADMIN.value,
            is_coming_soon=False,
            is_active=True,
        )
    )
    future = MenuSectionModel(
        key="future",
        label="FUTURE",
        context=MenuContext.PLATFORM_ADMIN.value,
        product_code="",
        sort_order=2,
    )
    session.add(future)
    session.flush()
    session.add(
        MenuItemModel(
            section_id=future.id,
            key="billing",
            label="Billing & Invoices",
            route="/platform/billing",
            icon="receipt",
            sort_order=1,
            required_role_code=PlatformRole.PLATFORM_SUPER_ADMIN.value,
            is_coming_soon=True,
            is_active=True,
        )
    )
    session.commit()

    yield session
    session.close()


@pytest.fixture()
def client(db_session):
    def _override_get_db():
        try:
            yield db_session
        finally:
            pass

    app.dependency_overrides[get_db] = _override_get_db
    with patch("app.main.run_seeder"):
        with TestClient(app) as test_client:
            yield test_client
    app.dependency_overrides.clear()


@pytest.fixture()
def admin_token(client):
    response = client.post(
        "/auth/login",
        json={"email": "admin@payflow.ai", "password": "Admin@12345"},
    )
    assert response.status_code == 200
    return response.json()["access_token"]


@pytest.fixture()
def user_token(client):
    response = client.post(
        "/auth/login",
        json={"email": "ops@example.com", "password": "User@12345"},
    )
    assert response.status_code == 200
    return response.json()["access_token"]


@pytest.fixture(autouse=True)
def fresh_rate_limits():
    """Every test starts with empty throttle counters (they are per process)."""
    from app.core import rate_limit

    rate_limit.reset()
    yield
    rate_limit.reset()
