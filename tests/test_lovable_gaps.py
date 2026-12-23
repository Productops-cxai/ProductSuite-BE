"""The parts of Lovable the BE did not have: user activity and access history, invitation requests,
last file date, client pause, sender / portfolio filters, sender history, compliance cards, AI steps."""

from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from app.infrastructure.database.models import (
    AuthTokenModel,
    PayflowClientSenderIdentityModel,
    PayflowDailyAccountCountModel,
    PayflowHumanReviewModel,
    PayflowNotificationModel,
    PayflowPortfolioModel,
    PayflowSenderAuditModel,
    PayflowStrategyModel,
    PayflowUserAccessHistoryModel,
    UserModel,
    UserSessionModel,
)
from app.modules.identity.service import IdentityService
from app.modules.payflow.services.access_history_service import last_active, last_active_label
from app.modules.payflow.services.communication_service import PayflowCommunicationService
from app.modules.payflow.services.workflow_execution_service import WorkflowExecutionService
from app.modules.payflow.services.workflow_suggestion import service as suggestion_service
from tests.replies_support import reply_world, sent_emails  # noqa: F401
from tests.test_email_subject_performance import make_account, make_client, make_email, make_payment
from tests.test_lovable_alignment_p1 import _auth, _supervisor_with
from tests.test_replies_hold import hold, pending, resume, steps_of, subjects, w, work  # noqa: F401
from tests.test_workflow_suggestion_api import fake_llm

NOW = datetime.now(timezone.utc)


def get(client, token, path, **params):
    response = client.get(path, params=params, headers=_auth(token))
    assert response.status_code == 200, response.json()
    return response.json()


def post(client, token, path, status=200, **body):
    response = client.post(path, json=body, headers=_auth(token))
    assert response.status_code == status, response.json()
    return response.json()


def supervisor(client, db, permissions=("view_client",), email="gap-super@example.com"):
    _supervisor_with(client, db, list(permissions), email)
    return db.query(UserModel).filter_by(email=email).one()


def events(client, token, user):
    return [h["event"] for h in get(client, token, f"/payflow/users/{user.id}")["access_history"]]


# --- Users -----------------------------------------------------------------------------


def test_last_active_comes_from_sign_in(client, admin_token, db_session):
    user = supervisor(client, db_session)  # signs in
    db_session.refresh(user)
    assert user.last_active_at is not None
    assert get(client, admin_token, f"/payflow/users/{user.id}")["last_active"] == "Today"

    # Before this was recorded: the latest session. Never signed in: "Never".
    user.last_active_at = None
    db_session.query(UserSessionModel).filter_by(user_id=user.id).update(
        {"created_at": NOW - timedelta(days=3)}
    )
    assert last_active_label(last_active(db_session, user)) == "3 days ago"
    db_session.query(UserSessionModel).filter_by(user_id=user.id).delete()
    assert last_active_label(last_active(db_session, user)) == "Never"
    assert last_active_label(datetime.now(timezone.utc) - timedelta(days=1)) == "Yesterday"


def test_access_history_records_who_changed_what(client, admin_token, db_session):
    user = supervisor(client, db_session)
    owner = make_client(db_session, "Client A")
    db_session.commit()
    path = f"/payflow/clients/{owner.id}/update"
    post(client, admin_token, path, supervisor_user_ids=[str(user.id)])
    post(client, admin_token, path, supervisor_user_ids=[str(user.id)])  # no change, no line
    post(client, admin_token, path, supervisor_user_ids=[])
    post(client, admin_token, f"/payflow/users/{user.id}/deactivate")
    post(client, admin_token, f"/payflow/users/{user.id}/reactivate")

    detail = get(client, admin_token, f"/payflow/users/{user.id}")
    assert [h["event"] for h in detail["access_history"]] == [
        "User activated",
        "User deactivated",
        "Removed from Client A",
        "Client A assigned",
    ]
    admin_name = db_session.query(UserModel.full_name).filter(UserModel.id != user.id).first()[0]
    assert {h["by"] for h in detail["access_history"]} == {admin_name}

    post(client, admin_token, f"/payflow/users/{user.id}/delete")
    assert db_session.query(PayflowUserAccessHistoryModel).count() == 0


# --- Activation link ---------------------------------------------------------------------


@pytest.fixture()
def invited(client, admin_token, db_session):
    with patch("app.modules.identity.service.send_email"):
        created = post(
            client, admin_token, "/payflow/users",
            full_name="New Person", email="new@example.com", role_code="supervisor",
        )
    user = db_session.query(UserModel).filter_by(email="new@example.com").one()
    return user, created["activation_link"].split("token=")[1]


def requests_for(db, user):
    return (
        db.query(PayflowNotificationModel)
        .filter_by(notification_type="invitation_requested", entity_id=str(user.id))
        .all()
    )


def test_expired_link_asks_the_admins_once(client, db_session, invited):
    user, token = invited
    db_session.query(AuthTokenModel).update({"expires_at": NOW - timedelta(days=1)})
    db_session.commit()
    assert client.get(f"/auth/activation/{token}").status_code == 400

    answers = [client.post(f"/auth/activation/{t}/request-invitation") for t in (token, token, "made-up")]
    # The answer never says whether the link was real.
    assert {a.status_code for a in answers} == {200} and len({a.text for a in answers}) == 1
    notes = requests_for(db_session, user)
    assert notes and len({n.user_id for n in notes}) == len(notes)  # one per admin, not per click
    note = notes[0]
    assert note.link == f"/payflow/users/{user.id}" and "New Person" in note.title


def test_active_account_is_told_apart_from_an_expired_link(client, db_session, invited):
    user, token = invited
    body = {"token": token, "new_password": "Strong@12345", "confirm_password": "Strong@12345"}
    assert client.post("/auth/activate", json=body).status_code == 200
    again = client.get(f"/auth/activation/{token}")
    assert again.status_code == 409 and "already active" in again.json()["detail"]
    client.post(f"/auth/activation/{token}/request-invitation")
    assert requests_for(db_session, user) == []


def test_created_and_activated_are_in_the_history(client, admin_token, db_session, invited):
    user, token = invited
    IdentityService(db_session).activate_account(token, "Strong@12345", "Strong@12345")
    history = events(client, admin_token, user)
    assert history[0] == "Account activated" and history[1].endswith("account created")


# --- Portfolio file date, client status ----------------------------------------------------


def two_portfolios(db, owner):
    rows = [PayflowPortfolioModel(client_id=owner.id, name=n, code=n.lower()) for n in ("North", "South")]
    db.add_all(rows)
    db.flush()
    return rows


def test_portfolio_shows_the_date_of_its_last_file(client, admin_token, db_session):
    owner = make_client(db_session)
    north, south = two_portfolios(db_session, owner)
    for day in (3, 14):
        make_account(db_session, owner, portfolio_id=north.id).last_crm_refresh_at = datetime(
            2026, 9, day, 10, tzinfo=timezone.utc
        )
    make_account(db_session, owner, portfolio_id=south.id)
    db_session.commit()
    path = f"/payflow/clients/{owner.id}/portfolios"
    assert get(client, admin_token, f"{path}/{north.id}")["last_file_received"] == "14 Sep 2026"
    assert get(client, admin_token, f"{path}/{south.id}")["last_file_received"] == "No file received yet"


def test_onboarding_is_a_draft_with_a_supervisor(client, admin_token, db_session):
    user = supervisor(client, db_session)
    draft, onboarding = make_client(db_session), make_client(db_session)
    draft.status = onboarding.status = "draft"
    db_session.commit()
    post(
        client, admin_token, f"/payflow/clients/{onboarding.id}/update", supervisor_user_ids=[str(user.id)]
    )
    detail = get(client, admin_token, f"/payflow/clients/{onboarding.id}")
    assert (detail["status"], detail["status_label"]) == ("draft", "Onboarding")

    def listed(status):
        return {c["id"] for c in get(client, admin_token, "/payflow/clients", status=status)["clients"]}

    assert onboarding.id in listed("onboarding") and draft.id not in listed("onboarding")
    assert draft.id in listed("draft") and onboarding.id not in listed("draft")


def test_pause_and_resume_rules(client, admin_token, db_session):
    owner = make_client(db_session)
    owner.status = "draft"
    db_session.commit()
    path = f"/payflow/clients/{owner.id}"
    post(client, admin_token, f"{path}/pause", status=400)
    owner.status = "active"
    db_session.commit()
    assert post(client, admin_token, f"{path}/pause")["status_label"] == "Paused"
    post(client, admin_token, f"{path}/activate", status=400)
    assert owner.id in {
        c["id"] for c in get(client, admin_token, "/payflow/clients", status="paused")["clients"]
    }
    assert post(client, admin_token, f"{path}/resume")["status"] == "active"
    post(client, admin_token, f"{path}/resume", status=400)


def test_pause_needs_edit_permission(client, db_session):
    token = _supervisor_with(client, db_session, ["view_client"], "gap-view@example.com")
    owner = make_client(db_session)
    db_session.commit()
    assert client.post(f"/payflow/clients/{owner.id}/pause", headers=_auth(token)).status_code == 403


def set_status(w, status):  # noqa: F811
    from app.infrastructure.database.models import PayflowClientModel

    w.db.query(PayflowClientModel).filter_by(id=w.acc_north.client_id).update({"status": status})
    w.db.commit()


def test_paused_client_sends_nothing_and_continues_where_it_stopped(w):  # noqa: F811
    from app.modules.payflow.services.client_pause_service import ClientPauseService

    set_status(w, "active")
    ClientPauseService(w.db).pause(w.acc_north.client_id)
    work(w)
    assert subjects(w) == [] and steps_of(w, "s1") == ["blocked"]
    assert w.run.last_error == "Client is paused"
    gate = PayflowCommunicationService(w.db).evaluate_send_eligibility(w.acc_north, channel="Email")
    assert gate["restriction_reason"] == "Client is paused"
    # The worker's sweep leaves it alone.
    assert WorkflowExecutionService(w.db).resume_released_holds()["resumed"] == 0
    assert not pending(w)

    ClientPauseService(w.db).resume(w.acc_north.client_id)
    assert len(pending(w)) == 1
    work(w)
    assert subjects(w) == ["s1"]


def test_a_persons_hold_outlives_the_pause(w):  # noqa: F811
    from app.modules.payflow.services.client_pause_service import ClientPauseService

    set_status(w, "active")
    hold(w)
    ClientPauseService(w.db).pause(w.acc_north.client_id)
    work(w)
    ClientPauseService(w.db).resume(w.acc_north.client_id)
    assert not pending(w)  # still held by the person
    assert resume(w).status_code == 200
    work(w)
    assert subjects(w) == ["s1"]


# --- Filters -------------------------------------------------------------------------------


@pytest.fixture()
def filtered(db_session):
    """One client with an account, email and review in each of three portfolios (and one without)."""
    owner = make_client(db_session)
    portfolios = two_portfolios(db_session, owner)
    extra = PayflowPortfolioModel(client_id=owner.id, name="West", code="west")
    db_session.add(extra)
    db_session.flush()
    portfolios.append(extra)
    accounts = [make_account(db_session, owner, portfolio_id=p.id) for p in portfolios]
    accounts.append(make_account(db_session, owner))
    for i, account in enumerate(accounts):
        make_email(db_session, account, f"Subject {i}").from_email = f"Sender{i % 2}@client.example"
        make_payment(db_session, account)
        db_session.add(
            PayflowHumanReviewModel(
                code=f"HR-G{i}", client_id=owner.id, account_id=account.id,
                reason="Other", proposed_action="Send", status="Awaiting Review",
            )
        )
    db_session.commit()
    return owner, [p.id for p in portfolios], accounts


def test_lists_take_several_portfolios(client, admin_token, filtered):
    owner, (north, south, _), accounts = filtered
    wanted = {accounts[0].id, accounts[1].id}
    ids = {"client_id": owner.id, "portfolio_ids": [north, south]}
    assert {a["id"] for a in get(client, admin_token, "/payflow/accounts", **ids)["accounts"]} == wanted
    reviews = get(client, admin_token, "/payflow/reviews", **ids)
    assert {r["account_id"] for r in reviews["reviews"]} == wanted
    comms = get(client, admin_token, "/payflow/comms", **ids)
    assert {c["account_id"] for c in comms["communications"]} == wanted
    exported = client.post("/payflow/comms/export", params=ids, headers=_auth(admin_token)).json()
    assert exported["total_emails"] == 2 and exported["portfolio_name"] == "North, South"
    # The single filter still works, and no filter is everything.
    one = get(client, admin_token, "/payflow/accounts", client_id=owner.id, portfolio_id=north)
    assert one["total"] == 1
    assert get(client, admin_token, "/payflow/accounts", client_id=owner.id)["total"] == 4


def test_dashboard_takes_several_portfolios(client, admin_token, db_session, filtered):
    owner, (north, south, west), _ = filtered
    day = (datetime.now(timezone.utc) - timedelta(days=7)).date()
    for portfolio_id, count in ((north, 1), (south, 3), (west, 50)):
        db_session.add(
            PayflowDailyAccountCountModel(
                day=day, client_id=owner.id, portfolio_id=portfolio_id, accounts=count, active_cases=count
            )
        )
    empty = PayflowPortfolioModel(client_id=owner.id, name="Empty", code="empty")
    db_session.add(empty)
    db_session.commit()

    def cards(*ids):
        body = get(client, admin_token, "/payflow/dashboard", date_range="7d", portfolio_ids=list(ids))
        return body, {k["id"]: k for k in body["kpis"]}

    body, kpis = cards(north, south)
    assert (kpis["accounts"]["value"], kpis["reviews"]["value"], kpis["recovered"]["value"]) == (2, 2, 100)
    assert kpis["active_clients"]["hint"] == "1 total in view"
    assert (kpis["accounts"]["trend"]["direction"], kpis["accounts"]["trend"]["percent"]) == ("down", 50.0)
    assert body["funnel"][0]["value"] == 2
    assert [p["name"] for p in body["portfolios"] if p["client_id"] == owner.id] == [
        "Empty", "North", "South", "West",
    ]
    # An empty portfolio is empty: not the whole client's payments.
    assert cards(empty.id)[1]["recovered"]["value"] == 0


def test_portfolio_filter_never_opens_another_client(client, db_session, filtered):
    _, portfolio_ids, _ = filtered
    token = _supervisor_with(
        client, db_session,
        ["view_client", "view_customer_accounts", "view_communications", "view_human_reviews"],
        "gap-other@example.com",
    )
    params = {"portfolio_ids": portfolio_ids}
    assert get(client, token, "/payflow/accounts", **params)["total"] == 0
    assert get(client, token, "/payflow/reviews", **params)["reviews"] == []
    comms = get(client, token, "/payflow/comms", **params)
    assert comms["communications"] == [] and comms["senders"] == []
    body = get(client, token, "/payflow/dashboard", **params)
    assert {k["id"]: k["value"] for k in body["kpis"]}["accounts"] == 0
    assert not {p["id"] for p in body["portfolios"]} & set(portfolio_ids)


def test_comms_sender_filter(client, admin_token, filtered):
    owner, _, accounts = filtered
    body = get(
        client, admin_token, "/payflow/comms", client_id=owner.id, sender_email="SENDER0@client.example"
    )
    assert {c["account_id"] for c in body["communications"]} == {accounts[0].id, accounts[2].id}
    assert body["total"] == 2
    assert body["senders"] == ["sender0@client.example", "sender1@client.example"]  # all options stay
    exported = client.post(
        "/payflow/comms/export",
        params={"client_id": owner.id, "sender_email": "sender0@client.example"},
        headers=_auth(admin_token),
    ).json()
    assert exported["total_emails"] == 2


# --- Sender history ------------------------------------------------------------------------


def test_sender_history(client, admin_token, db_session):
    owner = make_client(db_session)
    rows = [
        PayflowClientSenderIdentityModel(
            client_id=owner.id, email=f"{n}@client.example", domain="client.example", display_name=n,
            is_enabled=True, is_primary=n == "one", verification_status="verified", failover_order=10,
        )
        for n in ("one", "two")
    ]
    db_session.add_all(rows)
    db_session.commit()
    path, two = f"/payflow/clients/{owner.id}/sender-identities", rows[1].id
    post(client, admin_token, f"{path}/{two}/update", display_name="Two", failover_order=10)
    post(client, admin_token, f"{path}/{two}/toggle", is_enabled=False)
    post(client, admin_token, f"{path}/{two}/set-primary")
    post(client, admin_token, f"{path}/{two}/set-primary")  # already primary: no line
    post(client, admin_token, f"{path}/{two}/delete")

    items = get(client, admin_token, f"/payflow/clients/{owner.id}/sender-history")["items"]
    assert [(i["action"], i["previous"], i["next"]) for i in reversed(items)] == [
        ("Sender details edited", "two@client.example · two", "two@client.example · Two"),
        ("Sender disabled", None, "two@client.example"),
        ("Primary sender changed", "one@client.example", "two@client.example"),
        ("Sender removed", "two@client.example", None),
        ("Primary sender changed", "two@client.example", "one@client.example"),
    ]
    assert all(i["user"] != "PayFlow" for i in items)


def test_sender_history_never_holds_the_key(client, admin_token, db_session, monkeypatch):
    from app.modules.payflow.services import email_provider_service

    monkeypatch.setattr(email_provider_service, "encrypt_client_secret", lambda value: "enc")
    monkeypatch.setattr(email_provider_service, "decrypt_client_secret", lambda value: "SG.secret-one")
    owner = make_client(db_session)
    db_session.commit()
    path = f"/payflow/clients/{owner.id}/email-provider"
    post(client, admin_token, f"{path}/upsert", api_key="SG.secret-one")
    post(client, admin_token, f"{path}/upsert", api_key="SG.secret-two")
    post(client, admin_token, f"{path}/delete")
    rows = db_session.query(PayflowSenderAuditModel).order_by(PayflowSenderAuditModel.id).all()
    assert [r.action for r in rows] == ["SendGrid connected", "Credentials rotated", "SendGrid disconnected"]
    assert not any("secret" in f"{r.previous}{r.next}" for r in rows)


def test_sender_history_needs_the_client(client, db_session):
    token = _supervisor_with(client, db_session, ["edit_client"], "gap-edit@example.com")
    owner = make_client(db_session)
    db_session.commit()
    response = client.get(f"/payflow/clients/{owner.id}/sender-history", headers=_auth(token))
    assert response.status_code == 403


# --- Compliance cards ------------------------------------------------------------------------


def test_compliance_summary_ignores_the_filters(client, admin_token, db_session):
    from app.infrastructure.database.models import (
        PayflowClientComplianceRuleModel as Link,
        PayflowComplianceRuleModel as Rule,
    )

    before = get(client, admin_token, "/payflow/compliance/rules")["summary"]
    rules = [
        Rule(code=f"GAP-{i}", name=f"Rule {i}", rule_type="JUR-23", category="Content", country="Canada",
             state=state, action="Block", status=status)
        for i, (state, status) in enumerate([
            ("Gap A", "Active"), ("Gap A", "Draft"), ("Gap B", "Pending Approval"),
            ("Gap C", "Archived"), ("Gap B", "Inactive"),
        ])
    ]  # fmt: skip
    db_session.add_all(rules)
    applies, switched_off, elsewhere = (make_client(db_session) for _ in range(3))
    applies.country = switched_off.country = "Canada"
    elsewhere.country = "United States"
    db_session.flush()
    # "applies" has no saved association: the rule is in force for it all the same.
    db_session.add(Link(client_id=switched_off.id, rule_id=rules[0].id, enabled=False))
    db_session.commit()
    body = get(client, admin_token, "/payflow/compliance/rules", status="Draft", search="Rule 1")
    assert body["total"] == 1
    grown = {key: body["summary"][key] - before[key] for key in before}
    assert grown == {
        "total": 4, "active": 1, "regions_covered": 2, "requiring_review": 2, "clients_affected": 1,
    }


# --- Ask PayFlow AI --------------------------------------------------------------------------


def test_ai_steps_are_checked_and_not_saved(client, admin_token, db_session):
    owner = make_client(db_session)
    owner.channel_email = owner.channel_sms = True
    db_session.commit()
    call, calls = fake_llm(broken_calls=1)
    with patch.object(suggestion_service, "call_llm", side_effect=call):
        body = post(
            client, admin_token, "/payflow/workflows/suggest-steps",
            client_id=owner.id, prompt="gentle reminder, then a payment plan",
            segment={"delinquency": "1 – 29 days past due"},
        )
    assert len(calls) == 2  # the first answer failed the checks and was sent back
    text = calls[0][-1]["content"]
    assert "gentle reminder, then a payment plan" in text and "1 – 29 days past due" in text
    assert body["entry_node_id"] in {s["id"] for s in body["steps"]} and body["reasoning"]
    assert db_session.query(PayflowStrategyModel).filter_by(client_id=owner.id).count() == 0

    # What came back can be saved as it is.
    saved = post(
        client, admin_token, "/payflow/workflows", name=body["name"], client_id=owner.id,
        steps=body["steps"], entry_node_id=body["entry_node_id"],
    )
    assert [s["id"] for s in saved["steps"]] == [s["id"] for s in body["steps"]]


def test_ai_steps_need_a_request_and_permission(client, admin_token, db_session):
    owner = make_client(db_session)
    db_session.commit()
    path = "/payflow/workflows/suggest-steps"
    post(client, admin_token, path, status=422, client_id=owner.id, prompt="   ")
    token = _supervisor_with(client, db_session, ["create_edit_workflows"], "gap-ai@example.com")
    with patch.object(suggestion_service, "call_llm") as call:
        response = client.post(path, json={"client_id": owner.id, "prompt": "remind"}, headers=_auth(token))
    assert response.status_code in (403, 404) and not call.called
