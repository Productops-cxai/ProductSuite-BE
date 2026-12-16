"""Shared fixtures for the customer-replies tests. All names and addresses are made up."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.core.security import hash_password
from app.infrastructure.database.models import (
    OrganizationModel,
    PayflowAccountModel,
    PayflowClientModel,
    PayflowPortfolioModel,
    PayflowRoleModel,
    PayflowUserClientAssignmentModel,
    PayflowUserMembershipModel,
    ProductModel,
    RoleModel,
    UserModel,
    UserProductModel,
)
from app.infrastructure.database.seeder import DatabaseSeeder
from app.shared.enums import PersonStatus, PlatformRole

PASSWORD = "Replies@12345"


def auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def seed_roles(db) -> None:
    seeder = DatabaseSeeder()
    created = seeder._seed_payflow_permissions(db)
    seeder._seed_payflow_roles(db, created)
    db.commit()


def role_id(db, code: str) -> int:
    return db.query(PayflowRoleModel).filter(PayflowRoleModel.code == code).one().id


def make_account(db, client, portfolio, reference: str, **extra) -> PayflowAccountModel:
    values = {
        "client_id": client.id,
        "portfolio_id": portfolio.id if portfolio else None,
        "customer_name": f"Customer {reference}",
        "account_reference": reference,
        "case_reference": f"CASE-{reference}",
        "outstanding_balance": 500.0,
        "original_balance": 500.0,
        "email": f"{reference.lower()}@example.com",
        "email_consent": True,
        "collection_status": "Active",
        "country_code": "CA",
        "province_state": "ON",
        **extra,
    }
    row = PayflowAccountModel(**values)
    db.add(row)
    db.commit()
    return row


def make_user(db, email: str, role_code: str, clients=(), name: str | None = None) -> UserModel:
    org = db.query(OrganizationModel).first()
    role = db.query(RoleModel).filter_by(code=PlatformRole.PLATFORM_USER.value).one()
    user = UserModel(
        full_name=name or email.split("@")[0].title(),
        email=email,
        password_hash=hash_password(PASSWORD),
        organization_id=org.id,
        role_id=role.id,
        status=PersonStatus.ACTIVE.value,
    )
    db.add(user)
    db.flush()
    payflow = db.query(ProductModel).filter_by(code="PAYFLOW").one()
    db.add(UserProductModel(user_id=user.id, product_id=payflow.id))
    membership = PayflowUserMembershipModel(
        user_id=user.id, payflow_role_id=role_id(db, role_code)
    )
    db.add(membership)
    db.flush()
    for item in clients:
        db.add(PayflowUserClientAssignmentModel(membership_id=membership.id, client_id=item.id))
    db.commit()
    return user


def login(client, user: UserModel) -> str:
    response = client.post("/auth/login", json={"email": user.email, "password": PASSWORD})
    assert response.status_code == 200, response.text
    return response.json()["access_token"]


@pytest.fixture()
def reply_world(db_session):
    """CLIENT X (portfolios North and South) and CLIENT Y, one account in each place."""
    db = db_session
    seed_roles(db)
    x = PayflowClientModel(code="client-x", name="CLIENT X", status="active", channel_email=True)
    y = PayflowClientModel(code="client-y", name="CLIENT Y", status="active", channel_email=True)
    db.add_all([x, y])
    db.flush()
    north = PayflowPortfolioModel(client_id=x.id, name="North", code="x-north")
    south = PayflowPortfolioModel(client_id=x.id, name="South", code="x-south")
    east = PayflowPortfolioModel(client_id=y.id, name="East", code="y-east")
    db.add_all([north, south, east])
    db.commit()
    return SimpleNamespace(
        db=db,
        x=x,
        y=y,
        north=north,
        south=south,
        east=east,
        acc_north=make_account(db, x, north, "XN-1"),
        acc_south=make_account(db, x, south, "XS-1"),
        acc_none=make_account(db, x, None, "X0-1"),
        acc_y=make_account(db, y, east, "YE-1"),
    )


def restrict(db, user: UserModel, client, portfolios) -> None:
    """Limit the user to these portfolios of the client."""
    from app.infrastructure.database.models import PayflowUserPortfolioAssignmentModel

    assignment = (
        db.query(PayflowUserClientAssignmentModel)
        .join(PayflowUserMembershipModel)
        .filter(
            PayflowUserMembershipModel.user_id == user.id,
            PayflowUserClientAssignmentModel.client_id == client.id,
        )
        .one()
    )
    assignment.portfolio_restricted = True
    for portfolio in portfolios:
        db.add(
            PayflowUserPortfolioAssignmentModel(
                assignment_id=assignment.id, portfolio_id=portfolio.id
            )
        )
    db.commit()


def grant_all(db, role_code: str) -> None:
    """Give a role every permission, so a refusal can only come from portfolio access."""
    from app.infrastructure.database.models import (
        PayflowPermissionModel,
        PayflowRolePermissionModel,
    )

    role = role_id(db, role_code)
    held = {
        r.permission_id
        for r in db.query(PayflowRolePermissionModel).filter_by(payflow_role_id=role)
    }
    for permission in db.query(PayflowPermissionModel).all():
        if permission.id not in held:
            db.add(PayflowRolePermissionModel(payflow_role_id=role, permission_id=permission.id))
    db.commit()


def add_case_data(db, account, label: str) -> SimpleNamespace:
    """One of everything PayFlow keeps per account. ``label`` is part of every text."""
    from datetime import date, datetime, timedelta, timezone
    from uuid import uuid4

    from app.infrastructure.database.models import (
        PayflowAdaptiveDecisionModel,
        PayflowCommunicationModel,
        PayflowComplianceOverrideModel,
        PayflowComplianceRuleModel,
        PayflowEmailUnsubscribeEventModel,
        PayflowHumanReviewModel,
        PayflowOperationalExceptionModel,
        PayflowPaymentLinkModel,
        PayflowPaymentPlanModel,
        PayflowPaymentTransactionModel,
        PayflowStrategyModel,
        PayflowWorkflowRunModel,
        PayflowWorkflowWorkerLogModel,
    )

    now = datetime.now(timezone.utc)
    own = {"client_id": account.client_id, "account_id": account.id}

    def add(row):
        db.add(row)
        db.flush()
        return row

    strategy = add(
        PayflowStrategyModel(
            code=f"wf-{label}",
            name=f"Workflow {label}",
            client_id=account.client_id,
            portfolio_id=account.portfolio_id,
            status="Active",
            steps=[],
        )
    )
    run = add(
        PayflowWorkflowRunModel(
            **own, strategy_id=strategy.id, portfolio_id=account.portfolio_id, started_at=now
        )
    )
    comm = add(
        PayflowCommunicationModel(
            **own,
            code=f"COM-{label}",
            channel="Email",
            purpose="Payment Reminder",
            status="Failed",
            subject=f"Subject {label}",
            subject_key=f"Subject {label}",
            recipient=account.email,
            sent_at=now,
            strategy_id=strategy.id,
        )
    )
    link = add(
        PayflowPaymentLinkModel(
            **own, token=f"tok-{label}", communication_id=comm.id, expires_at=now + timedelta(days=5)
        )
    )
    plan = add(
        PayflowPaymentPlanModel(
            **own,
            public_id=f"plan-{label}",
            payment_link_id=link.id,
            label=f"Plan {label}",
            installments_total=2,
            installment_amount=10,
            total_payable=20,
            start_date=date.today(),
        )
    )
    txn = add(
        PayflowPaymentTransactionModel(
            **own, public_id=f"txn-{label}", amount=100, option_type="Partial", completed_at=now
        )
    )
    review = add(
        PayflowHumanReviewModel(
            **own, code=f"HR-{label}", reason="Dispute", proposed_action="Send Email"
        )
    )
    exception = add(
        PayflowOperationalExceptionModel(
            **own, exception_type="Failed Delivery", reason=f"Bounced {label}", dedupe_key=uuid4().hex
        )
    )
    unsubscribe = add(
        PayflowEmailUnsubscribeEventModel(
            **own,
            action="unsubscribe",
            account_reference=account.account_reference,
            customer_name=account.customer_name,
        )
    )
    log = add(
        PayflowWorkflowWorkerLogModel(
            **own,
            portfolio_id=account.portfolio_id,
            event_type="step_done",
            message=f"Log {label}",
            run_id=run.id,
        )
    )
    decision = add(
        PayflowAdaptiveDecisionModel(
            run_id=run.id,
            account_id=account.id,
            strategy_id=strategy.id,
            action="wait",
            reason=f"Decision {label}",
            status="awaiting_approval",
        )
    )
    rule = add(
        PayflowComplianceRuleModel(
            code=f"CMP-{label}",
            name=f"Compliance {label}",
            category="Contact Limits",
            rule_type="JUR-02",
            enforcement="Mandatory",
            country="Canada",
            channel="Email",
            action="Block",
            status="Active",
            override_policy="Client Configurable",
            conditions=[],
            settings={},
        )
    )
    override = add(
        PayflowComplianceOverrideModel(
            **own, rule_id=rule.id, channel="Email", reason=f"Reason {label}", evidence="note"
        )
    )
    account.email_consent = False
    account.recovered_balance = 100
    db.commit()
    return SimpleNamespace(
        account=account,
        label=label,
        strategy=strategy.id,
        run=run.id,
        comm=comm.id,
        link=link.id,
        plan=plan.public_id,
        txn=txn.public_id,
        review=review.id,
        exception=exception.id,
        unsubscribe=unsubscribe.id,
        log=log.id,
        decision=decision.id,
        override=override.id,
        rule=rule.id,
    )
