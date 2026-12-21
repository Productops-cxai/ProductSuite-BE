"""Audit entries carry the client name and account reference, so FE can filter by them."""

from app.infrastructure.database.models import PayflowComplianceAuditModel
from tests.test_email_subject_performance import make_account, make_client


def _audit(db, **fields):
    row = PayflowComplianceAuditModel(entity_type="evaluation", event="Execution check: BLOCK", **fields)
    db.add(row)
    db.commit()
    return row


def test_entries_carry_client_name_and_account_reference(client, admin_token, db_session):
    payflow_client = make_client(db_session, name="Audit Client")
    account = make_account(db_session, payflow_client)
    _audit(db_session, client_id=payflow_client.id, account_id=account.id)
    _audit(db_session, rule_name="Rule only")  # no client, no account
    _audit(db_session, client_id=999999, account_id=999999)  # since deleted

    response = client.get(
        "/payflow/compliance/audit", headers={"Authorization": f"Bearer {admin_token}"}
    )
    assert response.status_code == 200, response.text
    deleted, rule_only, linked = response.json()["audit"][:3]
    assert linked["client_name"] == "Audit Client"
    assert linked["account_reference"] == account.account_reference
    assert rule_only["client_name"] is None and rule_only["account_reference"] is None
    assert deleted["client_name"] is None and deleted["account_reference"] is None
