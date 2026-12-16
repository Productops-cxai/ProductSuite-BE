"""A portfolio-restricted user reads only their portfolios, everywhere.

Not account data, so left client-wide on purpose: rules and compliance rules, segmentation,
sender identities, integrations, AI subject advice (counts per subject, no customer). Import
runs are limited to their uploader; the compliance audit is for Operations Admins.
"""

from types import SimpleNamespace

import pytest

from app.infrastructure.database.models import (
    PayflowOperationalExceptionModel,
    PayflowRuleModel,
    PayflowStrategyModel,
)
from tests.replies_support import (  # noqa: F401
    add_case_data,
    auth,
    grant_all,
    login,
    make_user,
    reply_world,
    restrict,
)


@pytest.fixture()
def cases(reply_world, client):
    w = reply_world
    grant_all(w.db, "supervisor")
    w.n = add_case_data(w.db, w.acc_north, "XN-1")
    w.s = add_case_data(w.db, w.acc_south, "XS-1")
    w.o = add_case_data(w.db, w.acc_y, "YE-1")
    limited = make_user(w.db, "limited@example.com", "supervisor", [w.x])
    restrict(w.db, limited, w.x, [w.north])
    full = make_user(w.db, "full@example.com", "supervisor", [w.x])
    w.limited, w.full = auth(login(client, limited)), auth(login(client, full))
    w.client = client
    return w


# path -> the text that shows one account's row
LIST_PATHS = {
    "/payflow/accounts": "{ref}",
    "/payflow/accounts?client_id={x}": "{ref}",
    "/payflow/comms": "COM-{ref}",
    "/payflow/comms?client_id={x}": "COM-{ref}",
    "/payflow/reviews": "HR-{ref}",
    "/payflow/exceptions": "Bounced {ref}",
    "/payflow/email-unsubscribes": "{ref}",
    "/payflow/reports/payment-reconciliation": "{ref}",
    "/payflow/workflows": "Workflow {ref}",
    "/payflow/workflow-worker-logs": "Log {ref}",
    "/payflow/workflow-worker-logs?search=Log": "Log {ref}",
    "/payflow/workflow-runs": "Workflow {ref}",
    "/payflow/adaptive-decisions": "Decision {ref}",
    "/payflow/dashboard/email-subjects": "Subject {ref}",
    "/payflow/clients/{x}": '"{portfolio}"',
    "/payflow/clients/{x}/portfolios": '"{portfolio}"',
}


@pytest.mark.parametrize("path", LIST_PATHS)
def test_restricted_user_list_excludes_other_portfolio(cases, path):
    w, marker = cases, LIST_PATHS[path]
    url = path.format(x=w.x.id)
    north = marker.format(ref="XN-1", portfolio="North")
    south = marker.format(ref="XS-1", portfolio="South")
    limited = w.client.get(url, headers=w.limited)
    full = w.client.get(url, headers=w.full)
    assert limited.status_code == full.status_code == 200, limited.text
    assert north in full.text and south in full.text
    assert north in limited.text
    assert south not in limited.text
    assert "XS-1" not in limited.text


DETAIL_PATHS = [
    "/payflow/accounts/{c.account.id}",
    "/payflow/accounts/{c.account.id}/email-unsubscribe",
    "/payflow/accounts/{c.account.id}/workflow-execution",
    "/payflow/accounts/{c.account.id}/communication-eligibility",
    "/payflow/accounts/{c.account.id}/payment-links",
    "/payflow/accounts/{c.account.id}/payments",
    "/payflow/accounts/{c.account.id}/compliance-overrides",
    "/payflow/accounts/{c.account.id}/compliance-profile",
    "/payflow/comms/{c.comm}",
    "/payflow/reviews/{c.review}",
    "/payflow/exceptions/{c.exception}",
    "/payflow/payment-links/{c.link}",
    "/payflow/workflows/{c.strategy}",
    "/payflow/workflows/{c.strategy}/audiences",
    "/payflow/workflow-runs/{c.run}",
    "/payflow/workflow-runs/{c.run}/adaptive",
    "/payflow/clients/{c.account.client_id}/portfolios/{c.account.portfolio_id}",
]


@pytest.mark.parametrize("path", DETAIL_PATHS)
def test_restricted_user_gets_404_for_other_portfolio(cases, path):
    w = cases
    get = lambda c, who: w.client.get(path.format(c=c), headers=who)  # noqa: E731
    assert get(w.n, w.limited).status_code == 200, get(w.n, w.limited).text
    assert get(w.s, w.full).status_code == 200
    refused = get(w.s, w.limited)
    assert refused.status_code == 404, refused.text
    assert "XS-1" not in refused.text


@pytest.mark.parametrize("path", DETAIL_PATHS)
def test_other_client_still_403(cases, path):
    w = cases
    assert w.client.get(path.format(c=w.o), headers=w.limited).status_code == 403


def _kpis(response):
    return {k["id"]: k["value"] for k in response.json()["kpis"]}


def test_dashboard_numbers_count_only_allowed_portfolio(cases):
    w = cases
    limited = w.client.get("/payflow/dashboard?date_range=all", headers=w.limited)
    full = w.client.get("/payflow/dashboard?date_range=all", headers=w.full)
    mine, all_ = _kpis(limited), _kpis(full)
    assert (mine["accounts"], all_["accounts"]) == (1, 3)
    assert (mine["recovered"], all_["recovered"]) == (100, 200)
    assert "XS-1" not in limited.text


def test_dashboard_exceptions_count_only_allowed_portfolio(cases):
    w = cases
    read = lambda who: w.client.get("/payflow/exceptions", headers=who).json()["open_count"]  # noqa: E731
    assert (read(w.limited), read(w.full)) == (1, 2)


def test_export_contains_only_allowed_portfolio(cases):
    w = cases
    reason = {"reason": "Audit", "format": "csv"}
    comms = w.client.post("/payflow/comms/export", json=reason, headers=w.limited)
    assert comms.status_code == 200, comms.text
    money = w.client.get("/payflow/reports/payment-reconciliation/export", headers=w.limited)
    assert money.status_code == 200, money.text
    for response in (comms, money):
        assert "XN-1" in response.text and "XS-1" not in response.text


def test_ai_report_contains_only_allowed_portfolio(cases):
    w = cases
    reviews = lambda who: w.client.get("/payflow/reports/ai-eval", headers=who).json()  # noqa: E731
    mine, all_ = reviews(w.limited), reviews(w.full)
    assert mine["performance"]["human_reviews"] == 1
    assert all_["performance"]["human_reviews"] == 2


def test_restricted_user_with_no_accounts_gets_zero_not_client_total(cases):
    w = cases
    user = make_user(w.db, "none@example.com", "supervisor", [w.x])
    restrict(w.db, user, w.x, [])
    response = w.client.get(
        "/payflow/dashboard?date_range=all", headers=auth(login(w.client, user))
    )
    values = _kpis(response)
    assert values["accounts"] == 0 and values["recovered"] == 0
    assert all(not row.get("value") for row in response.json().get("payment_outcomes", []))
    assert "XN-1" not in response.text and "XS-1" not in response.text


def test_client_wide_rule_and_workflow_stay_visible(cases):
    w = cases
    w.db.add_all(
        [
            PayflowStrategyModel(
                code="wf-all", name="Workflow for everyone", client_id=w.x.id, status="Active"
            ),
            PayflowRuleModel(
                code="r-x",
                name="Rule of client",
                client_id=w.x.id,
                rule_type="Client",
                category="Compliance",
                action="Block",
                status="Active",
                logic="ALL",
                conditions=[],
            ),
            PayflowOperationalExceptionModel(
                client_id=w.x.id,
                exception_type="Integration",
                reason="Feed is late",
                dedupe_key="feed",
            ),
        ]
    )
    w.db.commit()
    for path, text in (
        ("/payflow/workflows", "Workflow for everyone"),
        ("/payflow/rules", "Rule of client"),
        ("/payflow/exceptions", "Feed is late"),
    ):
        assert text in w.client.get(path, headers=w.limited).text, path


def test_rule_detail_hides_other_portfolio_triggers(cases):
    w = cases
    rule = PayflowRuleModel(
        code="r-x",
        name="Rule of client",
        client_id=w.x.id,
        rule_type="Client",
        category="Compliance",
        action="Block",
        status="Active",
        logic="ALL",
        conditions=[],
    )
    w.db.add(rule)
    w.db.flush()
    from app.infrastructure.database.models import PayflowHumanReviewModel

    w.db.query(PayflowHumanReviewModel).update({"rule_id": rule.id})
    w.db.commit()
    read = lambda who: w.client.get(f"/payflow/rules/{rule.id}", headers=who).text  # noqa: E731
    assert "XS-1" in read(w.full)
    assert "XN-1" in read(w.limited) and "XS-1" not in read(w.limited)


def test_unrestricted_supervisor_results_unchanged(cases):
    """Every account of the client, including the one without a portfolio."""
    w = cases
    body = w.client.get("/payflow/accounts", headers=w.full).json()
    assert {a["account_reference"] for a in body["accounts"]} == {"XN-1", "XS-1", "X0-1"}
