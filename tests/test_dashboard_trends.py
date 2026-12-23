"""Dashboard cards: change since the previous period, from payments and the daily account counts."""

from datetime import datetime, timedelta, timezone

from app.infrastructure.database.models import (
    PayflowAccountModel,
    PayflowDailyAccountCountModel,
    PayflowPortfolioModel,
)
from app.modules.payflow.services import dashboard_service
from app.modules.payflow.services.daily_counts_service import DailyCountsService
from app.modules.payflow.services.portfolio_scope import PortfolioScope
from tests.test_email_subject_performance import make_account, make_client, make_payment
from tests.test_lovable_alignment_p1 import _auth, _supervisor_with

NOW = datetime.now(timezone.utc)


def _trends(client, token, **params):
    response = client.get("/payflow/dashboard", params=params, headers=_auth(token))
    assert response.status_code == 200, response.json()
    return {card["id"]: card["trend"] for card in response.json()["kpis"]}


def _saved(db, client_id, *, days_ago, accounts, active, portfolio_id=0):
    # The start day of "last 7 days", read again here so a run over midnight still matches.
    day = (datetime.now(timezone.utc) - timedelta(days=days_ago)).date()
    db.add(
        PayflowDailyAccountCountModel(
            day=day, client_id=client_id, portfolio_id=portfolio_id, accounts=accounts, active_cases=active
        )
    )


def test_recovered_is_compared_with_the_period_before(client, admin_token, db_session):
    owner = make_client(db_session)
    account = make_account(db_session, owner)  # every payment is 50.00
    for days in (1, 2, 3):
        make_payment(db_session, account, completed_at=NOW - timedelta(days=days))
    for days in (8, 9):
        make_payment(db_session, account, completed_at=NOW - timedelta(days=days))
    make_payment(db_session, account, status="Refunded", completed_at=NOW - timedelta(days=9))
    make_payment(db_session, account, completed_at=NOW - timedelta(days=20))  # before both periods
    db_session.commit()

    assert _trends(client, admin_token, date_range="7d", client_id=owner.id)["recovered"] == {
        "direction": "up",
        "percent": 50.0,
        "previous": 100.0,
        "text": "50.0% vs previous period",
    }


def test_no_trend_without_something_to_compare_with(client, admin_token, db_session):
    owner = make_client(db_session)
    make_payment(db_session, make_account(db_session, owner), completed_at=NOW - timedelta(days=1))
    db_session.commit()
    for date_range in ("7d", "all"):
        trends = _trends(client, admin_token, date_range=date_range, client_id=owner.id)
        assert set(trends.values()) == {None}, date_range


def test_accounts_and_cases_are_compared_with_the_saved_day(client, admin_token, db_session):
    owner, other = make_client(db_session), make_client(db_session)
    for _ in range(3):
        make_account(db_session, owner)
    make_account(db_session, owner).collection_status = "Resolved"
    _saved(db_session, owner.id, days_ago=7, accounts=5, active=2)
    _saved(db_session, other.id, days_ago=7, accounts=90, active=90)
    db_session.commit()

    trends = _trends(client, admin_token, date_range="7d", client_id=owner.id)
    assert (trends["accounts"]["direction"], trends["accounts"]["percent"]) == ("down", 20.0)
    assert (trends["active_cases"]["direction"], trends["active_cases"]["percent"]) == ("up", 50.0)
    assert trends["active_clients"] is None and trends["reviews"] is None
    # The card shows the count now: a period that is over has nothing to say about it.
    assert _trends(client, admin_token, date_range="yesterday")["accounts"] is None


def test_supervisor_is_compared_with_their_own_clients_only(client, db_session):
    token = _supervisor_with(
        client, db_session, ["view_customer_accounts", "view_analytics"], "trend@example.com"
    )
    mine = client.get("/payflow/dashboard", headers=_auth(token)).json()["clients"][0]["id"]
    db_session.add(
        PayflowAccountModel(
            client_id=mine, customer_name="Pat", account_reference="TR-1", case_reference="CASE-TR-1"
        )
    )
    _saved(db_session, mine, days_ago=7, accounts=1, active=1)
    _saved(db_session, make_client(db_session).id, days_ago=7, accounts=90, active=90)
    db_session.commit()

    trend = _trends(client, token, date_range="7d")["accounts"]
    assert trend["previous"] == 1
    assert trend["direction"] == "flat" and trend["text"] == "No change vs previous period"


def test_daily_counts_are_saved_once_and_follow_portfolio_access(db_session):
    owner = make_client(db_session)
    portfolio = PayflowPortfolioModel(client_id=owner.id, name="A", code="TR-A")
    db_session.add(portfolio)
    db_session.flush()
    make_account(db_session, owner, portfolio_id=portfolio.id)
    make_account(db_session, owner).collection_status = "Resolved"
    db_session.commit()

    service, today = DailyCountsService(db_session), datetime.now(timezone.utc).date()
    assert service.save_today() is True
    assert service.save_today() is False
    everything, only_a = PortfolioScope(), PortfolioScope({owner.id: frozenset({portfolio.id})})
    assert service.on_day(today, client_ids=[owner.id], scope=everything) == (2, 1)
    assert service.on_day(today, client_ids=[owner.id], scope=only_a) == (1, 1)
    assert service.on_day(today, client_ids=[], scope=everything) == (0, 0)
    assert service.on_day(today - timedelta(days=1), client_ids=None, scope=everything) is None


def test_previous_period(monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 1, 10, 14, tzinfo=tz)

    monkeypatch.setattr(dashboard_service, "datetime", Clock)

    def at(year, month, day, hour=0):
        return datetime(year, month, day, hour, tzinfo=timezone.utc)

    def previous(key, date_from=None, date_to=None):
        start, end = dashboard_service._range_bounds(key, date_from, date_to)
        return dashboard_service._previous_bounds(key, start, end)

    # A period still running: the same part of the one before.
    assert previous("today") == (at(2026, 1, 9), at(2026, 1, 9, 14))
    assert previous("this_month") == (at(2025, 12, 1), at(2025, 12, 10, 14))
    assert previous("qtd") == (at(2025, 10, 1), at(2025, 10, 10, 14))
    assert previous("7d") == (at(2025, 12, 27, 14), at(2026, 1, 3, 14))
    assert previous("yesterday") == (at(2026, 1, 8), at(2026, 1, 9))
    jan_5, jan_6 = at(2026, 1, 5).date(), at(2026, 1, 6).date()
    assert previous("custom", jan_5, jan_6) == (at(2026, 1, 3), at(2026, 1, 5))
    assert previous("custom", None, jan_6) is None
    assert previous("all") is None
