"""Reply domains: setup in SendGrid, the test email, and which hostname an email uses."""

from datetime import timedelta

import pytest

from app.core.config import settings
from app.infrastructure.database.models import PayflowInboundEndpointModel as Endpoint
from app.infrastructure.database.models import PayflowClientSenderIdentityModel
from app.modules.payflow.services.replies.endpoints import InboundEndpointService
from tests.replies_support import (  # noqa: F401
    FakeSendGrid,
    SigningKey,
    auth,
    login,
    make_first_party,
    make_user,
    reply_world,
    restrict,
    sent_emails,
    verified_endpoint,
)

HOST = "reply.client-x.example"
KEY = SigningKey().public


@pytest.fixture()
def dom(reply_world, client, monkeypatch, sent_emails):  # noqa: F811
    w = reply_world
    monkeypatch.setattr(settings, "PUBLIC_API_BASE", "https://api.payflow.example")
    monkeypatch.setattr(settings, "SENDGRID_API_KEY", "platform-key")
    monkeypatch.setattr(settings, "SENDGRID_FROM_EMAIL", "no-reply@payflow.example")
    monkeypatch.setattr(settings, "INBOUND_REPLY_DOMAIN", "reply.payflow.example")
    make_first_party(w.db, w.x, monkeypatch)
    w.grid = FakeSendGrid(monkeypatch)
    w.sent = sent_emails
    w.client = client
    w.ops = auth(login(client, make_user(w.db, "opsadmin@example.com", "operations_admin")))
    w.url = f"/payflow/clients/{w.x.id}/reply-domain"
    return w


def setup(w, **body):
    return w.client.post(w.url, headers=w.ops, json=body)


def endpoint(w):
    w.db.expire_all()
    return w.db.query(Endpoint).filter_by(client_id=w.x.id).one()


def test_before_setup_shows_the_hostname_it_will_use(dom):
    body = dom.client.get(dom.url, headers=dom.ops).json()
    assert (body["status"], body["hostname"]) == ("not_set_up", HOST)
    assert body["active_hostname"] is None
    assert dom.grid.calls == []


def test_setup_uses_client_key_and_returns_mx_record(dom):
    response = setup(dom)
    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["hostname"], body["status"]) == (HOST, "dns_pending")
    assert body["mx"] == {"host": HOST, "value": "mx.sendgrid.net", "priority": 10}
    assert "subdomain only" in body["warning"]
    row = endpoint(dom)
    assert {key for key, *_ in dom.grid.calls} == {"client-key"}
    setting = dom.grid.settings[HOST]
    assert setting["url"] == f"https://api.payflow.example/webhooks/sendgrid/inbound/{row.endpoint_key}"
    assert setting["send_raw"] is True and setting["security_policy"] == "policy-1"
    assert row.public_key == "public-key-1"
    for secret in (row.endpoint_key, "client-key", "public-key-1"):
        assert secret not in response.text


def test_setup_needs_verified_sending_domain(dom):
    dom.db.query(PayflowClientSenderIdentityModel).update({"verification_status": "pending"})
    dom.db.commit()
    response = setup(dom)
    assert response.status_code == 400
    assert response.json()["detail"]["code"] == "sending_domain_not_verified"
    assert dom.grid.calls == []


def test_setup_needs_public_api_address(dom, monkeypatch):
    monkeypatch.setattr(settings, "PUBLIC_API_BASE", "")
    assert setup(dom).json()["detail"]["code"] == "public_api_base_missing"


def test_missing_api_permission_explains_manual_way(dom):
    dom.grid.refuse = 403
    detail = setup(dom).json()["detail"]
    assert detail["code"] == "sendgrid_permission_missing"
    row = endpoint(dom)
    assert detail["errors"][0]["message"].endswith(f"/webhooks/sendgrid/inbound/{row.endpoint_key}")
    by_hand = setup(dom, public_key=f" {KEY} ")
    assert by_hand.status_code == 200, by_hand.text
    assert endpoint(dom).public_key == KEY


def test_sendgrid_down_is_502(dom):
    dom.grid.refuse = 500
    response = setup(dom)
    assert response.status_code == 502
    assert response.json()["detail"]["code"] == "sendgrid_unavailable"


def test_setup_twice_keeps_one_endpoint(dom):
    setup(dom)
    first = endpoint(dom)
    key = first.endpoint_key
    first.status = "verified"
    dom.db.commit()
    assert setup(dom).json()["status"] == "verified"
    assert endpoint(dom).endpoint_key == key
    assert dom.grid.policies == 1


def test_setup_in_a_new_sendgrid_account_makes_a_new_signature(dom):
    setup(dom)
    dom.grid.settings.clear()
    dom.grid.known_policies.clear()
    assert setup(dom).status_code == 200
    assert endpoint(dom).public_key == "public-key-2"
    assert dom.grid.settings[HOST]["security_policy"] == "policy-2"


def test_existing_setting_for_other_url_not_overwritten(dom):
    dom.grid.settings[HOST] = {"hostname": HOST, "url": "https://other.example/hook"}
    response = setup(dom)
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "hostname_in_use"
    assert dom.grid.settings[HOST]["url"] == "https://other.example/hook"


def test_hostname_of_another_client_is_refused(dom, monkeypatch):
    verified_endpoint(dom.db, dom.y, HOST)
    assert setup(dom).json()["detail"]["code"] == "hostname_in_use"


def test_test_email_marks_verified(dom):
    setup(dom)
    response = dom.client.post(f"{dom.url}/test", headers=dom.ops)
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "testing"
    (mail,) = dom.sent
    code = endpoint(dom).verify_code
    assert mail["to_email"] == f"verify-{code}@{HOST}"
    assert mail["api_key"] is None  # PayFlow's own SendGrid
    assert code not in response.text
    service = InboundEndpointService(dom.db)
    assert service.complete_test(endpoint(dom), "wrong") is False
    assert endpoint(dom).status == "testing"
    assert service.complete_test(endpoint(dom), code) is True
    body = dom.client.get(dom.url, headers=dom.ops).json()
    assert body["status"] == "verified" and body["verified_at"]
    assert body["active_hostname"] == HOST


def test_test_before_setup_is_refused(dom):
    response = dom.client.post(f"{dom.url}/test", headers=dom.ops)
    assert response.json()["detail"]["code"] == "reply_domain_not_set_up"


def test_failed_test_email_is_reported(dom, sent_emails):  # noqa: F811
    setup(dom)
    sent_emails.fail = True
    response = dom.client.post(f"{dom.url}/test", headers=dom.ops)
    assert response.status_code == 502
    assert endpoint(dom).status == "dns_pending"


def test_test_times_out_after_15_minutes_naming_mx(dom):
    setup(dom)
    dom.client.post(f"{dom.url}/test", headers=dom.ops)
    service = InboundEndpointService(dom.db)
    assert service.expire_tests() == 0
    row = endpoint(dom)
    row.test_started_at -= timedelta(minutes=16)
    dom.db.commit()
    assert service.expire_tests() == 1
    row = endpoint(dom)
    assert row.status == "failed"
    assert f"MX {HOST} -> mx.sendgrid.net" in row.last_error


def test_first_party_uses_payflow_host_until_verified(dom):
    service = InboundEndpointService(dom.db)
    assert service.host_for(dom.x) is None  # nothing is verified yet
    verified_endpoint(dom.db, None, "reply.payflow.example")
    assert service.host_for(dom.x).hostname == "reply.payflow.example"
    setup(dom)
    assert service.host_for(dom.x).hostname == "reply.payflow.example"
    row = endpoint(dom)
    row.status = "verified"
    dom.db.commit()
    assert service.host_for(dom.x).hostname == HOST


def test_third_party_uses_payflow_host(dom):
    verified_endpoint(dom.db, None, "reply.payflow.example")
    verified_endpoint(dom.db, dom.y, "reply.client-y.example")
    dom.y.client_type = "third_party"
    dom.db.commit()
    assert InboundEndpointService(dom.db).host_for(dom.y).hostname == "reply.payflow.example"
    url = f"/payflow/clients/{dom.y.id}/reply-domain"
    assert dom.client.get(url, headers=dom.ops).json()["status"] == "not_applicable"
    refused = dom.client.post(url, headers=dom.ops, json={})
    assert refused.json()["detail"]["code"] == "third_party_client"


def test_server_without_reply_domain_never_uses_payflows(dom, monkeypatch):
    verified_endpoint(dom.db, None, "reply.payflow.example")
    monkeypatch.setattr(settings, "INBOUND_REPLY_DOMAIN", "")
    assert InboundEndpointService(dom.db).host_for(dom.x) is None


def test_failed_retest_of_verified_domain_falls_back(dom):
    verified_endpoint(dom.db, None, "reply.payflow.example")
    verified_endpoint(dom.db, dom.x, HOST)
    service = InboundEndpointService(dom.db)
    service.start_test(dom.x.id)
    row = endpoint(dom)
    row.test_started_at -= timedelta(minutes=16)
    dom.db.commit()
    service.expire_tests()
    assert service.host_for(dom.x).hostname == "reply.payflow.example"


def test_payflow_own_domain_is_for_operations_admin(dom):
    agent = make_user(dom.db, "sup@example.com", "supervisor", [dom.x])
    token = auth(login(dom.client, agent))
    assert dom.client.post("/payflow/reply-domain", headers=token, json={}).status_code == 403
    body = dom.client.post("/payflow/reply-domain", headers=dom.ops, json={})
    assert body.status_code == 200, body.text
    assert body.json()["hostname"] == "reply.payflow.example"
    assert {key for key, *_ in dom.grid.calls} == {"platform-key"}


def test_client_domain_access(dom):
    other = auth(login(dom.client, make_user(dom.db, "o@example.com", "supervisor", [dom.y])))
    assert dom.client.get(dom.url, headers=other).status_code == 404
    assert dom.client.post(dom.url, headers=other, json={}).status_code in (403, 404)
    agent = auth(login(dom.client, make_user(dom.db, "a@example.com", "collection_agent", [dom.x])))
    assert dom.client.post(dom.url, headers=agent, json={}).status_code == 403
    assert dom.grid.calls == []


def test_wrong_public_key_is_refused(dom):
    setup(dom)
    endpoint(dom).status = "verified"
    dom.db.commit()
    for wrong in ("garbage", "https://api.payflow.example", "YWJj"):
        response = setup(dom, public_key=wrong)
        assert (response.status_code, response.json()["detail"]["code"]) == (400, "invalid_public_key")
    assert (endpoint(dom).status, endpoint(dom).public_key) == ("verified", "public-key-1")


def test_new_signature_has_to_be_tested_again(dom):
    """With another key SendGrid's deliveries may be refused, so nothing may point here yet."""
    verified_endpoint(dom.db, None, "reply.payflow.example")
    setup(dom)
    endpoint(dom).status = "verified"
    dom.db.commit()
    body = setup(dom, public_key=KEY).json()
    assert (body["status"], body["verified_at"]) == ("dns_pending", None)
    assert body["active_hostname"] == "reply.payflow.example"
    endpoint(dom).status = "verified"
    dom.db.commit()
    assert setup(dom, public_key=KEY).json()["status"] == "verified"  # the same key again
    dom.grid.settings.clear()
    dom.grid.known_policies.clear()
    assert setup(dom).json()["status"] == "dns_pending"  # a new SendGrid account
