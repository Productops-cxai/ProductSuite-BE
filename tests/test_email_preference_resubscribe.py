"""Resubscribe must leave a DB trail and survive a stale CRM consent=N file."""

from app.infrastructure.database.models import (
    PayflowAccountModel,
    PayflowClientModel,
    PayflowEmailUnsubscribeEventModel,
    PayflowEngagementEventModel,
)
from app.modules.payflow.services.email_preference_service import (
    ACTION_RESUBSCRIBE,
    ACTION_UNSUBSCRIBE,
    PayflowEmailPreferenceService,
    make_email_preference_token,
)
from app.modules.payflow.services.import_service import PayflowImportService


class Parsed(dict):
    def __missing__(self, key):
        return None


def _account(db, *, email_consent=False):
    client = PayflowClientModel(code="pref-rs-c", name="Pref Resub Client")
    db.add(client)
    db.flush()
    account = PayflowAccountModel(
        client_id=client.id,
        customer_name="Sameen Jafri",
        account_reference="9501055500",
        case_reference="CASE-9501055500-01",
        email="sameen@example.com",
        email_consent=email_consent,
        outstanding_balance=100.0,
        original_balance=100.0,
    )
    db.add(account)
    db.commit()
    db.refresh(account)
    return client, account


def test_resubscribe_public_writes_event_and_engagement(db_session):
    _, account = _account(db_session, email_consent=False)
    token = make_email_preference_token(account.id)

    out = PayflowEmailPreferenceService(db_session).resubscribe_public(token)

    db_session.refresh(account)
    assert account.email_consent is True
    assert out["subscribed"] is True
    assert out["last_resubscribe"] is not None
    assert out["last_resubscribe"]["action"] == ACTION_RESUBSCRIBE
    assert out["last_resubscribe"]["source"] == "preference_page"

    event = (
        db_session.query(PayflowEmailUnsubscribeEventModel)
        .filter_by(account_id=account.id, action=ACTION_RESUBSCRIBE)
        .one()
    )
    assert event.source == "preference_page"

    eng = (
        db_session.query(PayflowEngagementEventModel)
        .filter_by(account_id=account.id, event_type="email_resubscribed")
        .one()
    )
    assert eng.source == "resubscribe"
    assert f":pref:{event.id}" in eng.dedupe_key


def test_crm_file_cannot_wipe_payflow_resubscribe(db_session):
    client, account = _account(db_session, email_consent=False)
    token = make_email_preference_token(account.id)
    PayflowEmailPreferenceService(db_session).resubscribe_public(token)
    db_session.refresh(account)
    assert account.email_consent is True

    row = Parsed(
        account_id=account.account_reference,
        customer_name=account.customer_name,
        customer_first_name="Sameen",
        customer_last_name="Jafri",
        outstanding_balance=100.0,
        original_balance=100.0,
        collection_status="Active",
        account_status="OPEN",
        language="EN",
        currency_code="CAD",
        country_code="CA",
        email=account.email,
        email_consent=False,
    )
    PayflowImportService(db_session)._upsert(account, client, None, row)
    db_session.commit()
    db_session.refresh(account)

    assert account.email_consent is True


def test_unsubscribe_after_resubscribe_is_latest_action(db_session):
    _, account = _account(db_session, email_consent=True)
    token = make_email_preference_token(account.id)
    svc = PayflowEmailPreferenceService(db_session)
    svc.resubscribe_public(token)
    svc.unsubscribe_public(token, reasons=["prefer_no_email"], source="preference_page")

    db_session.refresh(account)
    assert account.email_consent is False
    assert svc.has_payflow_managed_opt_in(account.id) is False

    actions = [
        e.action or ACTION_UNSUBSCRIBE
        for e in db_session.query(PayflowEmailUnsubscribeEventModel)
        .filter_by(account_id=account.id)
        .order_by(PayflowEmailUnsubscribeEventModel.id.asc())
        .all()
    ]
    assert ACTION_RESUBSCRIBE in actions
    assert actions[-1] == ACTION_UNSUBSCRIBE
