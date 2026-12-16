"""Limiting a client-scoped user to some portfolios of a client."""

import pytest

from app.core.exceptions import ForbiddenError, NotFoundError
from app.infrastructure.database.models import (
    PayflowAccountModel,
    PayflowPermissionModel,
    PayflowRolePermissionModel,
    PayflowUserClientAssignmentModel,
    PayflowUserMembershipModel,
    PayflowUserPortfolioAssignmentModel,
)
from app.modules.payflow.services.access_context_service import AccessContextService
from app.modules.payflow.services.client_service import PayflowClientService
from tests.replies_support import (  # noqa: F401
    auth,
    login,
    make_user,
    reply_world,
    restrict,
    role_id,
)


def _scope(world, user):
    return AccessContextService(world.db).portfolio_scope(user)


def test_unrestricted_user_sees_every_portfolio(reply_world):
    w = reply_world
    scope = _scope(w, make_user(w.db, "a@example.com", "supervisor", [w.x]))
    assert scope.is_restricted(w.x.id) is False
    assert scope.allows(w.x.id, w.north.id) and scope.allows(w.x.id, None)


def test_restricted_user_sees_only_listed(reply_world):
    w = reply_world
    user = make_user(w.db, "a@example.com", "supervisor", [w.x])
    restrict(w.db, user, w.x, [w.north])
    scope = _scope(w, user)
    assert scope.is_restricted(w.x.id) is True
    assert scope.allows(w.x.id, w.north.id) is True
    assert scope.allows(w.x.id, w.south.id) is False
    assert scope.allows(w.x.id, None) is False


def test_clauses_filter_accounts(reply_world):
    w = reply_world
    user = make_user(w.db, "a@example.com", "supervisor", [w.x, w.y])
    restrict(w.db, user, w.x, [w.north])
    scope = _scope(w, user)
    ids = lambda clause: {r.id for r in w.db.query(PayflowAccountModel).filter(clause)}  # noqa: E731
    expected = {w.acc_north.id, w.acc_y.id}
    A = PayflowAccountModel
    assert ids(scope.clause(A.client_id, A.portfolio_id)) == expected
    assert ids(scope.account_clause(A.client_id, A.id)) == expected


def test_restricted_with_no_portfolios_sees_nothing(reply_world):
    w = reply_world
    user = make_user(w.db, "a@example.com", "supervisor", [w.x])
    admin = make_user(w.db, "adm@example.com", "operations_admin")
    restrict(w.db, user, w.x, [w.north])
    PayflowClientService(w.db).delete_portfolio(w.x.id, w.north.id, actor=admin)
    assert w.db.query(PayflowUserPortfolioAssignmentModel).count() == 0
    scope = _scope(w, user)
    assert scope.is_restricted(w.x.id) is True
    assert scope.allows(w.x.id, w.south.id) is False


def test_restriction_on_one_client_does_not_affect_another(reply_world):
    w = reply_world
    user = make_user(w.db, "a@example.com", "supervisor", [w.x, w.y])
    restrict(w.db, user, w.x, [w.north])
    assert _scope(w, user).allows(w.y.id, w.east.id) is True


def test_helpers_raise(reply_world):
    w = reply_world
    user = make_user(w.db, "a@example.com", "supervisor", [w.x])
    restrict(w.db, user, w.x, [w.north])
    access = AccessContextService(w.db)
    access.assert_account_in_scope(user, w.acc_north)
    with pytest.raises(NotFoundError):
        access.assert_account_in_scope(user, w.acc_south)
    with pytest.raises(ForbiddenError):
        access.assert_client_wide(user, w.x.id)


def _url(user):
    return f"/payflow/users/{user.id}/portfolio-access"


def test_admin_sets_and_reads_access(client, reply_world, admin_token):
    w = reply_world
    user = make_user(w.db, "a@example.com", "collection_agent", [w.x, w.y])
    body = {"clients": [{"client_id": w.x.id, "restricted": True, "portfolio_ids": [w.north.id]}]}
    saved = client.post(_url(user), headers=auth(admin_token), json=body)
    assert saved.status_code == 200, saved.text
    read = client.get(_url(user), headers=auth(admin_token)).json()
    assert read == saved.json()
    rows = {c["client_id"]: c for c in read["clients"]}
    assert rows[w.x.id]["restricted"] is True and rows[w.x.id]["portfolio_ids"] == [w.north.id]
    assert rows[w.y.id]["restricted"] is False and rows[w.y.id]["portfolio_ids"] == []

    body["clients"][0] = {"client_id": w.x.id, "restricted": False, "portfolio_ids": []}
    client.post(_url(user), headers=auth(admin_token), json=body)
    assert _scope(w, user).allows(w.x.id, w.south.id) is True


def test_only_operations_admin_can_set_access(client, reply_world):
    w = reply_world
    manage = w.db.query(PayflowPermissionModel).filter_by(code="manage_users").one()
    w.db.add(
        PayflowRolePermissionModel(
            payflow_role_id=role_id(w.db, "supervisor"), permission_id=manage.id
        )
    )
    w.db.commit()
    boss = make_user(w.db, "boss@example.com", "supervisor", [w.x])
    token = login(client, boss)
    body = {"clients": [{"client_id": w.x.id, "restricted": False, "portfolio_ids": []}]}
    assert client.post(_url(boss), headers=auth(token), json=body).status_code == 403
    assert client.get(_url(boss), headers=auth(token)).status_code == 403


def _post(client, token, user, client_id, portfolio_ids):
    body = {
        "clients": [{"client_id": client_id, "restricted": True, "portfolio_ids": portfolio_ids}]
    }
    return client.post(_url(user), headers=auth(token), json=body)


def test_portfolio_of_other_client_rejected(client, reply_world, admin_token):
    w = reply_world
    user = make_user(w.db, "a@example.com", "collection_agent", [w.x])
    response = _post(client, admin_token, user, w.x.id, [w.east.id])
    assert response.status_code == 400
    assert response.json()["detail"]["code"] == "portfolio_not_in_client"
    assert _scope(w, user).is_restricted(w.x.id) is False


def test_unassigned_client_rejected(client, reply_world, admin_token):
    w = reply_world
    user = make_user(w.db, "a@example.com", "collection_agent", [w.x])
    response = _post(client, admin_token, user, w.y.id, [w.east.id])
    assert response.status_code == 400
    assert response.json()["detail"]["code"] == "client_not_assigned"


def test_client_response_shows_role_and_portfolio_access(client, reply_world, admin_token):
    w = reply_world
    user = make_user(w.db, "a@example.com", "collection_agent", [w.x])
    restrict(w.db, user, w.x, [w.north])
    detail = client.get(f"/payflow/clients/{w.x.id}", headers=auth(admin_token)).json()
    row = next(s for s in detail["supervisors"] if s["user_id"] == str(user.id))
    assert row["role_code"] == "collection_agent"
    assert row["portfolio_restricted"] is True
    assert row["portfolio_ids"] == [w.north.id]


def test_removing_user_from_client_removes_portfolio_rows(reply_world):
    w = reply_world
    user = make_user(w.db, "a@example.com", "collection_agent", [w.x])
    restrict(w.db, user, w.x, [w.north])
    service = PayflowClientService(w.db)
    service._sync_supervisors(w.x, [])
    w.db.commit()
    assert w.db.query(PayflowUserPortfolioAssignmentModel).count() == 0
    service._sync_supervisors(w.x, [str(user.id)])
    w.db.commit()
    assignment = (
        w.db.query(PayflowUserClientAssignmentModel)
        .join(PayflowUserMembershipModel)
        .filter(PayflowUserMembershipModel.user_id == user.id)
        .one()
    )
    assert assignment.portfolio_restricted is False
