"""Source system lane (Phase 1): CRM keeps today's flow; ACE is recognised but refused."""

import pytest

from app.core.exceptions import ValidationAppError
from app.infrastructure.database.models import PayflowClientModel, PayflowImportRunModel
from app.modules.payflow.services.import_adapters import (
    CrmAccountAdapter,
    account_adapter_for,
)
from app.modules.payflow.services.import_service import PayflowImportService

ACE_REFUSED = "ACE file import is not available yet"
CSV = b"client_code,account_id\nX,1\n"


def _auth(token):
    return {"Authorization": f"Bearer {token}"}


def _file():
    return {"file": ("daily.csv", CSV, "text/csv")}


@pytest.mark.parametrize(
    "path",
    [
        "/payflow/imports/accounts/validate",
        "/payflow/imports/accounts/validate/start",
        "/payflow/imports/accounts/upload",
        "/payflow/imports/accounts/upload/start",
        "/payflow/clients/bulk-validate",
        "/payflow/clients/bulk-validate/start",
        "/payflow/clients/bulk-upload",
        "/payflow/clients/bulk-upload/start",
    ],
)
def test_ace_upload_is_refused_on_every_upload_endpoint(client, admin_token, path):
    response = client.post(
        path, headers=_auth(admin_token), files=_file(), data={"source_system": "ACE"}
    )
    assert response.status_code == 400
    assert ACE_REFUSED in response.json()["detail"]


def test_unknown_source_system_is_rejected(client, admin_token):
    response = client.post(
        "/payflow/imports/accounts/validate",
        headers=_auth(admin_token),
        files=_file(),
        data={"source_system": "sap"},
    )
    assert response.status_code == 400
    assert "Source system must be CRM or ACE" in response.json()["detail"]


@pytest.mark.parametrize("form", [{}, {"source_system": "crm"}, {"source_system": "CRM"}])
def test_crm_or_no_source_keeps_the_existing_validate_flow(client, admin_token, form):
    response = client.post(
        "/payflow/imports/accounts/validate",
        headers=_auth(admin_token),
        files=_file(),
        data=form,
    )
    assert response.status_code == 200
    assert "ok" in response.json()


def test_import_job_records_the_crm_lane(client, admin_token):
    response = client.post(
        "/payflow/imports/accounts/validate/start",
        headers=_auth(admin_token),
        files=_file(),
        data={"source_system": "crm"},
    )
    assert response.status_code == 200
    assert response.json()["source_system"] == "crm"


def test_mapping_catalog_is_crm_only(client, admin_token):
    crm = client.get("/payflow/clients/mapping-catalog?source=crm", headers=_auth(admin_token))
    default = client.get("/payflow/clients/mapping-catalog", headers=_auth(admin_token))
    ace = client.get("/payflow/clients/mapping-catalog?source=ace", headers=_auth(admin_token))
    assert crm.status_code == 200 and default.status_code == 200
    assert crm.json()["account_fields"] == default.json()["account_fields"]
    assert ace.status_code == 400


def test_client_source_system_defaults_to_crm_and_can_be_ace(client, admin_token, db_session):
    crm = client.post(
        "/payflow/clients",
        headers=_auth(admin_token),
        json={"name": "Lane CRM", "code": "LANE-CRM"},
    )
    ace = client.post(
        "/payflow/clients",
        headers=_auth(admin_token),
        json={"name": "Lane ACE", "code": "LANE-ACE", "source_system": "ACE"},
    )
    assert crm.status_code in (200, 201), crm.text
    assert ace.status_code in (200, 201), ace.text
    assert crm.json()["source_system"] == "crm"
    assert crm.json()["source_system_label"] == "CRM"
    assert ace.json()["source_system"] == "ace"
    assert ace.json()["source_system_label"] == "ACE"

    # ACE clients do not get the CRM catalog's field mappings.
    ace_row = db_session.query(PayflowClientModel).filter_by(code="LANE-ACE").one()
    assert list(ace_row.field_mappings or []) == []

    listed = client.get("/payflow/clients?source=ace", headers=_auth(admin_token))
    assert listed.status_code == 200
    assert [c["code"] for c in listed.json()["clients"]] == ["LANE-ACE"]


def test_client_source_system_can_be_changed(client, admin_token):
    created = client.post(
        "/payflow/clients",
        headers=_auth(admin_token),
        json={"name": "Lane Switch", "code": "LANE-SW"},
    ).json()
    response = client.post(
        f"/payflow/clients/{created['id']}/update",
        headers=_auth(admin_token),
        json={"source_system": "ace"},
    )
    assert response.status_code == 200, response.text
    assert response.json()["source_system"] == "ace"


def test_import_history_filters_by_source(client, admin_token, db_session):
    run = PayflowImportRunModel(
        kind="account",
        file_name="crm.csv",
        uploaded_by_name="Ops",
        status="Completed",
    )
    db_session.add(run)
    db_session.commit()
    assert run.source_system == "crm"

    crm = client.get("/payflow/imports?source=crm", headers=_auth(admin_token)).json()
    ace = client.get("/payflow/imports?source=ace", headers=_auth(admin_token)).json()
    assert [r["id"] for r in crm["imports"]] == [run.id]
    assert crm["imports"][0]["source_system"] == "crm"
    assert ace["imports"] == []


def test_crm_adapter_keeps_the_old_header_mapping(db_session):
    headers = ["Client Number", "client_code", "client_code", "Account ID"]
    old_style = PayflowImportService(db_session)._normalize_account_headers(headers)
    assert CrmAccountAdapter().normalize_headers(headers) == old_style
    assert old_style[0] == "client_number"
    assert old_style[2].startswith("__dup_")


def test_ace_adapter_is_not_available_yet(db_session):
    assert account_adapter_for(None).source_system == "crm"
    with pytest.raises(ValidationAppError, match=ACE_REFUSED):
        account_adapter_for("ace")
    with pytest.raises(ValidationAppError, match=ACE_REFUSED):
        PayflowImportService(db_session, source_system="ace")
