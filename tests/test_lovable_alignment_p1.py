"""Lovable alignment P1 fixes (docs/LOVABLE_BE_ALIGNMENT.md, gaps 1, 2, 8, 11).

1  Communication responses carry the send-time sender (From) fields.
2  Dashboard date filter uses the real send time, not the stored date_bucket label.
8  GET /reviews can be narrowed to one case (account_id).
11 The accounts intake strip never shows another client's import file.
"""

from datetime import datetime, timedelta, timezone

from app.infrastructure.database.models import (
    PayflowHumanReviewModel,
    PayflowImportRunModel,
)
from tests.test_email_subject_performance import make_account, make_client, make_email
from tests.test_security_gaps import scoped_token, two_clients  # noqa: F401 (fixtures)

NOW = datetime.now(timezone.utc)


def _auth(token):
    return {"Authorization": f"Bearer {token}"}


def _sent_count(client, token, **params):
    response = client.get("/payflow/dashboard", params=params, headers=_auth(token))
    assert response.status_code == 200, response.json()
    return response.json()["funnel"][0]["value"]


# --------------------------------------------------------------------------- 1


def test_communication_returns_the_send_time_sender(client, admin_token, db_session):
    account = make_account(db_session, make_client(db_session))
    comm = make_email(db_session, account, "Your balance")
    comm.from_email = "billing@client.example"
    comm.from_name = "Client Billing"
    comm.restriction_reason = "Sent via failover From"
    db_session.commit()

    detail = client.get(f"/payflow/comms/{comm.id}", headers=_auth(admin_token)).json()
    assert detail["from_email"] == "billing@client.example"
    assert detail["from_name"] == "Client Billing"
    assert detail["from_failover"] is True
    assert "sender_identity_id" in detail
    assert detail["stripe_checkout_opens_count"] == 0

    listed = client.get("/payflow/comms", headers=_auth(admin_token)).json()["communications"]
    assert listed[0]["from_email"] == "billing@client.example"


# --------------------------------------------------------------------------- 2


def test_old_message_with_a_stale_today_label_is_not_counted_today(
    client, admin_token, db_session
):
    account = make_account(db_session, make_client(db_session))
    old = make_email(db_session, account, "Old", sent_at=NOW - timedelta(days=10))
    old.date_bucket = "Today"  # label written at creation, never refreshed
    make_email(db_session, account, "Fresh", sent_at=NOW - timedelta(minutes=5))
    db_session.commit()

    assert _sent_count(client, admin_token, date_range="today") == 1
    assert _sent_count(client, admin_token, date_range="30d") == 2
    assert _sent_count(client, admin_token, date_range="all") == 2


def test_older_messages_leave_the_30_day_window(client, admin_token, db_session):
    account = make_account(db_session, make_client(db_session))
    make_email(db_session, account, "Ancient", sent_at=NOW - timedelta(days=90))
    db_session.commit()

    assert _sent_count(client, admin_token, date_range="30d") == 0
    assert _sent_count(client, admin_token, date_range="all") == 1


def test_yesterday_and_custom_range(client, admin_token, db_session):
    account = make_account(db_session, make_client(db_session))
    today_start = NOW.replace(hour=0, minute=0, second=0, microsecond=0)
    make_email(db_session, account, "Yesterday", sent_at=today_start - timedelta(hours=3))
    make_email(db_session, account, "Last week", sent_at=today_start - timedelta(days=6))
    db_session.commit()

    assert _sent_count(client, admin_token, date_range="yesterday") == 1
    day = (today_start - timedelta(days=6)).date().isoformat()
    assert _sent_count(client, admin_token, date_range="custom", date_from=day, date_to=day) == 1
    # Dates without a range mean custom.
    assert _sent_count(client, admin_token, date_from=day) == 2


def test_bad_date_filters_are_refused(client, admin_token):
    for params in (
        {"date_range": "fortnight"},
        {"date_range": "custom"},
        {"date_range": "custom", "date_from": "2026-12-09", "date_to": "2026-12-01"},
    ):
        response = client.get("/payflow/dashboard", params=params, headers=_auth(admin_token))
        assert response.status_code == 400, params


def test_payment_initiated_opens_the_clicked_communications(client, admin_token):
    response = client.get("/payflow/dashboard", headers=_auth(admin_token))
    links = {step["label"]: step["href"] for step in response.json()["funnel"]}
    assert links["Payment Initiated"] == "/payflow/comms?status=Payment%20Link%20Clicked"
    assert links["Paid"] == "/payflow/cases?status=Resolved"


# --------------------------------------------------------------------------- 8


def _review(db, account, code):
    review = PayflowHumanReviewModel(
        code=code,
        client_id=account.client_id,
        account_id=account.id,
        reason="Hardship signal",
        proposed_action="Pause contact",
    )
    db.add(review)
    db.flush()
    return review


def test_reviews_can_be_listed_for_one_case(client, admin_token, db_session):
    payflow_client = make_client(db_session)
    mine = make_account(db_session, payflow_client)
    other = make_account(db_session, payflow_client)
    _review(db_session, mine, "HR-T-1")
    _review(db_session, mine, "HR-T-2")
    _review(db_session, other, "HR-T-3")
    db_session.commit()

    body = client.get(
        "/payflow/reviews", params={"account_id": mine.id}, headers=_auth(admin_token)
    ).json()
    assert body["total"] == 2
    assert {r["account_id"] for r in body["reviews"]} == {mine.id}


# --------------------------------------------------------------------------- 11


def _import_run(db, *, started, finished, accounts):
    db.add(
        PayflowImportRunModel(
            kind="account",
            file_name="daily.csv",
            uploaded_by_name="Ops",
            status="Completed",
            created_count=accounts,
            created_at=started,
            completed_at=finished,
        )
    )


def test_supervisor_intake_shows_only_their_clients_file(
    client, db_session, scoped_token, two_clients  # noqa: F811
):
    mine, other, _portfolio = two_clients
    my_account = make_account(db_session, mine)
    other_account = make_account(db_session, other)

    # My client's file came in 3 days ago; the other client's file is newer.
    mine_at = NOW - timedelta(days=3)
    other_at = NOW - timedelta(hours=1)
    _import_run(db_session, started=mine_at, finished=mine_at + timedelta(minutes=5), accounts=1)
    _import_run(db_session, started=other_at, finished=other_at + timedelta(minutes=5), accounts=40)
    my_account.last_crm_refresh_at = mine_at + timedelta(minutes=1)
    other_account.last_crm_refresh_at = other_at + timedelta(minutes=1)
    db_session.commit()

    intake = client.get("/payflow/accounts", headers=_auth(scoped_token)).json()["intake"]
    assert intake["latest_received_at"] == mine_at.strftime("%d %b %Y, %H:%M")
    assert intake["accounts_in_files"] == 1
    assert intake["files"] == 1


def test_admin_client_filter_scopes_the_intake(client, admin_token, db_session):
    first, second = make_client(db_session), make_client(db_session)
    a = make_account(db_session, first)
    b = make_account(db_session, second)
    first_at, second_at = NOW - timedelta(days=2), NOW - timedelta(minutes=30)
    _import_run(db_session, started=first_at, finished=first_at + timedelta(minutes=2), accounts=1)
    _import_run(db_session, started=second_at, finished=second_at + timedelta(minutes=2), accounts=1)
    a.last_crm_refresh_at = first_at + timedelta(seconds=30)
    b.last_crm_refresh_at = second_at + timedelta(seconds=30)
    db_session.commit()

    scoped = client.get(
        "/payflow/accounts", params={"client_id": first.id}, headers=_auth(admin_token)
    ).json()["intake"]
    assert scoped["latest_received_at"] == first_at.strftime("%d %b %Y, %H:%M")

    overall = client.get("/payflow/accounts", headers=_auth(admin_token)).json()["intake"]
    assert overall["latest_received_at"] == second_at.strftime("%d %b %Y, %H:%M")


def test_client_without_any_imported_accounts_shows_no_file(client, admin_token, db_session):
    fresh = make_client(db_session)
    make_account(db_session, fresh)  # never refreshed by a file
    db_session.commit()

    intake = client.get(
        "/payflow/accounts", params={"client_id": fresh.id}, headers=_auth(admin_token)
    ).json()["intake"]
    assert intake == {
        "files": 0,
        "latest_received_at": "—",
        "latest_assigned_at": "—",
        "accounts_in_files": 0,
    }


# --------------------------------------------------------------------------- 9


def _menu(client, token):
    response = client.get("/payflow/menus", headers=_auth(token))
    assert response.status_code == 200, response.json()
    return {
        item["key"]: (section["key"], item)
        for section in response.json()["sections"]
        for item in section["items"]
    }


def test_menu_has_both_compliance_items_for_operations_admin(client, admin_token, db_session):
    from app.infrastructure.database.seeder import DatabaseSeeder

    seeder = DatabaseSeeder()
    seeder._seed_payflow_permissions(db_session)
    seeder._seed_payflow_roles(db_session)
    seeder._seed_payflow_menus(db_session)
    db_session.commit()

    menu = _menu(client, admin_token)
    section, rules = menu["compliance_rules"]
    assert section == "governance"
    assert (rules["label"], rules["route"]) == ("Compliance Rules", "/payflow/compliance-rules")
    section, audit = menu["compliance_audit"]
    assert section == "governance"
    assert (audit["label"], audit["route"]) == (
        "Compliance Audit Log",
        "/payflow/compliance-audit",
    )
    # Left as they are.
    assert menu["integrations"][1]["label"] == "System Mapping"
    for kept in ("email_unsubscribes", "payment_recon", "ai_eval"):
        assert kept in menu


def test_supervisor_sees_compliance_rules_but_not_the_audit_log(
    client, db_session, scoped_token  # noqa: F811
):
    from app.infrastructure.database.models import (
        PayflowPermissionModel,
        PayflowRoleModel,
        PayflowRolePermissionModel,
    )
    from app.infrastructure.database.seeder import DatabaseSeeder

    supervisor = db_session.query(PayflowRoleModel).filter_by(code="supervisor").one()
    view_rules = PayflowPermissionModel(code="view_rules", name="View Rules", group_key="test")
    db_session.add(view_rules)
    db_session.flush()
    db_session.add(
        PayflowRolePermissionModel(payflow_role_id=supervisor.id, permission_id=view_rules.id)
    )
    DatabaseSeeder()._seed_payflow_menus(db_session)
    db_session.commit()

    menu = _menu(client, scoped_token)
    assert "compliance_rules" in menu
    assert "compliance_audit" not in menu


# --------------------------------------------------------------------------- 10


def _supervisor_with(client, db_session, permissions, email):
    """A supervisor of one client holding exactly these permissions; returns its token."""
    from app.core.security import hash_password
    from app.infrastructure.database.models import (
        OrganizationModel,
        PayflowPermissionModel,
        PayflowRoleModel,
        PayflowRolePermissionModel,
        PayflowUserClientAssignmentModel,
        PayflowUserMembershipModel,
        ProductModel,
        RoleModel,
        UserModel,
        UserProductModel,
    )

    payflow_client = make_client(db_session)
    role = PayflowRoleModel(
        code=f"role-{email}", name=f"Role {email}", scope="client_scoped", is_built_in=False
    )
    db_session.add(role)
    db_session.flush()
    for code in permissions:
        perm = db_session.query(PayflowPermissionModel).filter_by(code=code).first()
        if perm is None:
            perm = PayflowPermissionModel(code=code, name=code, group_key="test")
            db_session.add(perm)
            db_session.flush()
        db_session.add(PayflowRolePermissionModel(payflow_role_id=role.id, permission_id=perm.id))
    user = UserModel(
        full_name="Case Supervisor",
        email=email,
        password_hash=hash_password("Super@12345"),
        organization_id=db_session.query(OrganizationModel).first().id,
        role_id=db_session.query(RoleModel).filter_by(code="platform_user").one().id,
        status="active",
    )
    db_session.add(user)
    db_session.flush()
    payflow = db_session.query(ProductModel).filter_by(code="PAYFLOW").one()
    db_session.add(UserProductModel(user_id=user.id, product_id=payflow.id))
    membership = PayflowUserMembershipModel(user_id=user.id, payflow_role_id=role.id)
    db_session.add(membership)
    db_session.flush()
    db_session.add(
        PayflowUserClientAssignmentModel(membership_id=membership.id, client_id=payflow_client.id)
    )
    db_session.commit()
    response = client.post("/auth/login", json={"email": email, "password": "Super@12345"})
    assert response.status_code == 200, response.json()
    return response.json()["access_token"]


def _decide(client, token, action, body=None):
    # Decision 999999 does not exist: 404 means the permission gate let the user through.
    return client.post(
        f"/payflow/adaptive-decisions/999999/{action}",
        json=body or {"note": "ok"},
        headers=_auth(token),
    ).status_code


def test_workflow_editors_can_no_longer_decide_adaptive_cases(client, db_session):
    token = _supervisor_with(client, db_session, ["create_edit_workflows"], "editor@example.com")
    assert _decide(client, token, "approve") == 403
    assert _decide(client, token, "reject") == 403
    assert _decide(client, token, "modify", {"action": "Send email"}) == 403
    assert (
        client.post("/payflow/workflow-runs/999999/reassess", headers=_auth(token)).status_code
        == 403
    )


def test_review_approvers_can_approve_and_reject_but_not_modify(client, db_session):
    token = _supervisor_with(client, db_session, ["approve_human_reviews"], "approver@example.com")
    assert _decide(client, token, "approve") == 404
    assert _decide(client, token, "reject") == 404
    assert _decide(client, token, "modify", {"action": "Send email"}) == 403


def test_modify_needs_both_permissions_and_reassess_needs_guide_ai(client, db_session):
    token = _supervisor_with(
        client,
        db_session,
        ["approve_human_reviews", "modify_guide_ai_recommendation"],
        "guide@example.com",
    )
    assert _decide(client, token, "modify", {"action": "Send email"}) == 404
    assert (
        client.post("/payflow/workflow-runs/999999/reassess", headers=_auth(token)).status_code
        == 404
    )
