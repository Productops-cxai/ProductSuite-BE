"""A portfolio-restricted user changes nothing outside their portfolios, and is not told about it."""

import pytest

from app.infrastructure.database.models import (
    PayflowAccountModel,
    PayflowAdaptiveDecisionModel,
    PayflowCommunicationModel,
    PayflowComplianceOverrideModel,
    PayflowHumanReviewModel,
    PayflowNotificationModel,
    PayflowOperationalExceptionModel,
    PayflowPaymentLinkModel,
    PayflowPaymentPlanModel,
    PayflowStrategyModel,
)
from app.modules.payflow.services.notification_service import PayflowNotificationService
from tests.replies_support import (  # noqa: F401
    auth,
    login,
    make_user,
    reply_world,
    restrict,
)
from tests.test_replies_portfolio_reads import cases  # noqa: F401

EMAIL = {"subject": "Hello", "body": "Please call us."}

ACCOUNT_WRITES = [
    ("/payflow/accounts/{c.account.id}/communications/email/send", EMAIL),
    ("/payflow/accounts/{c.account.id}/communications/sms/send", {"body": "Please call us."}),
    ("/payflow/accounts/{c.account.id}/email-consent/update", {"email_consent": True}),
    ("/payflow/accounts/{c.account.id}/ai-reassess", None),
    (
        "/payflow/accounts/{c.account.id}/compliance-profile/update",
        {"timezone": "America/Toronto", "reason": "Asked"},
    ),
    ("/payflow/comms/{c.comm}/resend", {}),
    ("/payflow/payment-links/{c.link}/revoke", None),
    ("/payflow/payment-plans/{c.plan}/cancel", None),
    ("/payflow/payment-plans/{c.plan}/auto-charge", {"enabled": False}),
    ("/payflow/reviews/{c.review}/assign", {"assigned_supervisor": "Someone"}),
    ("/payflow/reviews/{c.review}/approve", {}),
    ("/payflow/reviews/{c.review}/hold", {"hold_until": "2030-01-01"}),
    ("/payflow/exceptions/{c.exception}/acknowledge", None),
    ("/payflow/exceptions/{c.exception}/resolve", {}),
    ("/payflow/compliance/overrides/{c.override}/approve", {}),
    ("/payflow/compliance/overrides/{c.override}/reject", {"review_note": "No"}),
    ("/payflow/workflow-runs/{c.run}/reassess", None),
    ("/payflow/adaptive-decisions/{c.decision}/approve", {}),
    ("/payflow/adaptive-decisions/{c.decision}/modify", {"action": "wait"}),
    ("/payflow/adaptive-decisions/{c.decision}/reject", {}),
    ("/payflow/workflows/{c.strategy}/update", {"name": "Renamed"}),
    ("/payflow/workflows/{c.strategy}/deactivate", None),
    ("/payflow/workflows/{c.strategy}/reject", {"note": "No"}),
]


def _state(db):
    db.expire_all()
    out = [db.query(PayflowCommunicationModel).count()]
    for model in (
        PayflowHumanReviewModel,
        PayflowOperationalExceptionModel,
        PayflowPaymentLinkModel,
        PayflowPaymentPlanModel,
        PayflowComplianceOverrideModel,
        PayflowAdaptiveDecisionModel,
        PayflowStrategyModel,
    ):
        out.append([(r.id, r.status) for r in db.query(model).order_by(model.id)])
    out.append([(a.id, a.email_consent, a.timezone) for a in db.query(PayflowAccountModel)])
    out.append([(s.id, s.name, s.version) for s in db.query(PayflowStrategyModel)])
    return out


@pytest.mark.parametrize("path,body", ACCOUNT_WRITES, ids=[p for p, _ in ACCOUNT_WRITES])
def test_restricted_user_cannot_change_other_portfolio(cases, path, body):  # noqa: F811
    w = cases
    before = _state(w.db)
    response = w.client.post(path.format(c=w.s), json=body, headers=w.limited)
    assert response.status_code == 404, response.text
    assert _state(w.db) == before


@pytest.mark.parametrize("path,body", ACCOUNT_WRITES, ids=[p for p, _ in ACCOUNT_WRITES])
def test_restricted_user_can_act_in_own_portfolio(cases, path, body):  # noqa: F811
    """Whatever the endpoint answers, it is not refused because of the portfolio."""
    w = cases
    response = w.client.post(path.format(c=w.n), json=body, headers=w.limited)
    assert response.status_code not in (403, 404, 500), response.text


RULE = {
    "name": "Rule",
    "rule_type": "Client Rule",
    "category": "Amount",
    "action": "Hold Action",
    "conditions": [{"field": "Outstanding Balance", "operator": "Less Than", "value": "1"}],
}
CSV = {"file": ("a.csv", b"client_code\nclient-x\n", "text/csv")}
CLIENT_WIDE_WRITES = [
    ("/payflow/clients/{x}/update", {"json": {"brand_name": "New"}}),
    ("/payflow/clients/{x}/portfolios", {"json": {"name": "West", "code": "west"}}),
    ("/payflow/clients/{x}/sender-identities", {"json": {"email": "a@example.com"}}),
    ("/payflow/rules", {"json": {**RULE, "client_id": 1}}),
    ("/payflow/workflows", {"json": {"name": "All", "client_id": 1, "steps": []}}),
    ("/payflow/workflows/{wide}/update", {"json": {"name": "Renamed"}}),
    ("/payflow/workflows/suggest", {"json": {"client_id": 1}}),
    ("/payflow/workflows/suggest-jobs", {"json": {"client_id": 1}}),
    ("/payflow/clients/{x}/compliance-rules/sync", {}),
    ("/payflow/compliance/rules", {"json": {"name": "All clients"}}),
    ("/payflow/imports/accounts/validate", {"files": CSV}),
    ("/payflow/imports/accounts/upload", {"files": CSV}),
    ("/payflow/clients/bulk-upload", {"files": CSV}),
]


@pytest.mark.parametrize("path,send", CLIENT_WIDE_WRITES, ids=[p for p, _ in CLIENT_WIDE_WRITES])
def test_restricted_user_cannot_change_client_wide_things(cases, path, send):  # noqa: F811
    w = cases
    wide = PayflowStrategyModel(code="wf-all", name="All", client_id=w.x.id, status="Draft")
    w.db.add(wide)
    w.db.commit()
    url = path.format(x=w.x.id, wide=wide.id)
    assert w.client.post(url, headers=w.limited, **send).status_code == 403
    assert w.client.post(url, headers=w.full, **send).status_code != 403


def test_restricted_user_creates_workflow_only_in_own_portfolio(cases):  # noqa: F811
    w = cases
    step = {"id": "s1", "kind": "Wait", "title": "Wait", "config": {"days": 2}}
    body = lambda p: {  # noqa: E731
        "name": "New", "client_id": w.x.id, "portfolio_id": p.id, "steps": [step]
    }
    post = lambda p: w.client.post("/payflow/workflows", json=body(p), headers=w.limited)  # noqa: E731
    assert post(w.south).status_code == 404
    assert post(w.north).status_code == 200, post(w.north).text


def test_segments_of_other_portfolio_are_not_shown(cases):  # noqa: F811
    w = cases
    read = lambda p: w.client.get(  # noqa: E731
        f"/payflow/clients/{w.x.id}/portfolios/{p.id}/segments", headers=w.limited
    )
    assert read(w.north).status_code == 200
    assert read(w.south).status_code == 404


def test_review_cannot_be_assigned_to_user_without_portfolio(cases):  # noqa: F811
    w = cases
    south_only = make_user(w.db, "south@example.com", "supervisor", [w.x])
    restrict(w.db, south_only, w.x, [w.south])
    url = f"/payflow/reviews/{w.n.review}/assign"
    refused = w.client.post(
        url, json={"assigned_user_id": str(south_only.id)}, headers=w.full
    )
    assert refused.status_code == 400
    assert w.db.get(PayflowHumanReviewModel, w.n.review).assigned_user_id is None


# ------------------------------------------------------------------ notifications
def _inbox(w, who):
    body = w.client.get("/payflow/notifications", headers=who).json()
    return body, " ".join(f"{n['title']} {n['body']}" for n in body["notifications"])


def _payment(w, account):
    PayflowNotificationService(w.db).notify_payment_received(
        client_id=account.client_id,
        account_id=account.id,
        customer_name=account.customer_name,
        account_reference=account.account_reference,
        amount=5,
        currency_code="CAD",
        attempt_public_id=f"a-{account.id}",
    )


def test_restricted_user_not_notified_about_other_portfolio(cases):  # noqa: F811
    w = cases
    _payment(w, w.acc_north)
    _payment(w, w.acc_south)
    mine, text = _inbox(w, w.limited)
    assert "Payment received · Customer XN-1" in text
    assert "XS-1" not in text  # nor the awaiting review the inbox adds by itself
    assert mine["unread_count"] == len(mine["notifications"])
    _, all_text = _inbox(w, w.full)
    assert "Payment received · Customer XS-1" in all_text


def test_operational_exception_notice_follows_portfolio(cases):  # noqa: F811
    from app.modules.payflow.services.operational_exception_service import (
        PayflowOperationalExceptionService,
    )

    w = cases
    service = PayflowOperationalExceptionService(w.db)
    for account in (w.acc_north, w.acc_south, None):
        service.raise_exception(
            exception_type="processing_discrepancy",
            reason=f"Problem {account.account_reference if account else 'feed'}",
            client_id=w.x.id,
            account_id=account.id if account else None,
        )
    _, text = _inbox(w, w.limited)
    assert "Problem XN-1" in text and "Problem feed" in text
    assert "Problem XS-1" not in text


def test_old_notification_without_account_hidden_from_restricted_user(cases):  # noqa: F811
    w = cases
    from app.infrastructure.database.models import UserModel

    users = [
        w.db.query(UserModel).filter_by(email=e).one()
        for e in ("limited@example.com", "full@example.com")
    ]
    for user in users:
        for kind, title in (("payment_received", "Old payment"), ("client_activated", "Client live")):
            w.db.add(
                PayflowNotificationModel(
                    user_id=user.id, notification_type=kind, title=title, client_id=w.x.id
                )
            )
    w.db.commit()
    old = {
        n.user_id: n.id
        for n in w.db.query(PayflowNotificationModel).filter_by(title="Old payment")
    }
    _, text = _inbox(w, w.limited)
    assert "Old payment" not in text and "Client live" in text
    refused = w.client.post(f"/payflow/notifications/{old[users[0].id]}/read", headers=w.limited)
    assert refused.status_code == 404
    _, text = _inbox(w, w.full)
    assert "Old payment" in text and "Client live" in text


def test_unrestricted_supervisor_notifications_unchanged(cases):  # noqa: F811
    w = cases
    _payment(w, w.acc_none)
    body, text = _inbox(w, w.full)
    assert "Customer X0-1" in text and "Customer XN-1" in text and "Customer XS-1" in text
    assert "account_id" in body["notifications"][0]
