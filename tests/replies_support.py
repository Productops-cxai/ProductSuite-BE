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
