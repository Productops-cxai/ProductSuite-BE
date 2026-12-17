"""The dashboard opens for roles without Manage Integrations, less the line about integrations."""

import pytest

from app.infrastructure.database.models import PayflowClientModel
from app.infrastructure.database.seeder import (
    _SUPERVISOR_PERMISSION_CODES,
    COLLECTION_AGENT_PERMISSIONS,
)
from tests.test_lovable_alignment_p1 import _auth, _supervisor_with


def _dashboard(client, token):
    response = client.get("/payflow/dashboard", headers=_auth(token))
    assert response.status_code == 200, response.json()
    return response.json()


def _attention(body):
    return {item["id"]: item["count"] for item in body["attention"]}


@pytest.mark.parametrize("codes", [_SUPERVISOR_PERMISSION_CODES, COLLECTION_AGENT_PERMISSIONS])
def test_opens_without_manage_integrations(client, db_session, codes):
    token = _supervisor_with(client, db_session, codes, "no-integrations@example.com")
    assert set(_attention(_dashboard(client, token))) == {
        "reviews",
        "open_exceptions",
        "failed_comms",
        "failed_payments",
    }
    # The integrations themselves stay closed.
    assert client.get("/payflow/integrations", headers=_auth(token)).status_code == 403


def test_integration_issues_still_shown_to_those_who_manage_them(client, db_session, admin_token):
    codes = [*_SUPERVISOR_PERMISSION_CODES, "manage_integrations"]
    token = _supervisor_with(client, db_session, codes, "integrations@example.com")
    for row in db_session.query(PayflowClientModel):
        row.data_source_type, row.connection_status = "crm", "connection_failed"
    db_session.commit()
    assert _attention(_dashboard(client, token))["integrations"] == 1
    assert _attention(_dashboard(client, admin_token))["integrations"] >= 1
