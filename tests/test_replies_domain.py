"""Reply domains: setup in SendGrid, the test email, and which hostname an email uses."""

from datetime import datetime, timedelta, timezone

import pytest

from app.core.config import settings
from app.infrastructure.database.models import PayflowInboundEndpointModel as Endpoint
from app.infrastructure.database.models import PayflowClientSenderIdentityModel
from app.infrastructure.database.models import PayflowReplyDomainAuditModel as DomainAudit
from app.modules.payflow.services.replies import endpoints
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
    w.mx = [endpoints.MX_VALUE]  # what DNS answers; None: DNS cannot be reached
    monkeypatch.setattr(endpoints, "find_mx", lambda hostname: w.mx)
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


def prove(w):
    """As if the test email came back."""
    row = endpoint(w)
    row.status, row.verified_at = "verified", datetime.now(timezone.utc)
    w.db.commit()


def time_out(w, client_id):
    service = InboundEndpointService(w.db)
    service.start_test(client_id)
    row = service.get(client_id)
    row.test_started_at -= timedelta(minutes=16)
    w.db.commit()
    assert service.expire_tests() == 1


def new_primary_domain(w, domain="new.example"):
    w.db.query(PayflowClientSenderIdentityModel).filter_by(
        client_id=w.x.id, is_primary=True
    ).update({"domain": domain})
    w.db.commit()


def history(w):
    return w.client.get(f"{w.url}/history", headers=w.ops).json()["items"]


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
    prove(dom)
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


@pytest.mark.parametrize(
    ("found", "code"),
    [
        ([], "mx_incorrect"), (["mail.other.example"], "mx_incorrect"),
        (["mx.sendgrid.net"], "test_timed_out"), (None, "test_timed_out"),
    ],
)  # fmt: skip
def test_failed_test_says_whether_the_mx_record_is_wrong(dom, found, code):
    setup(dom)
    dom.mx = found
    time_out(dom, dom.x.id)
    body = dom.client.get(dom.url, headers=dom.ops).json()
    assert (body["status"], body["error_code"], body["failed_stage"]) == ("failed", code, "test")
    assert body["last_error"]


def test_failed_setup_is_still_shown_after_a_reload(dom):
    dom.grid.refuse = 403
    setup(dom)
    body = dom.client.get(dom.url, headers=dom.ops).json()
    assert (body["status"], body["failed_stage"]) == ("failed", "setup")
    assert body["error_code"] == "sendgrid_permission_missing" and body["last_error"]
    refused = dom.client.post(f"{dom.url}/test", headers=dom.ops)
    assert refused.json()["detail"]["code"] == "reply_domain_not_set_up"
    dom.grid.refuse = None
    body = setup(dom).json()
    assert (body["status"], body["last_error"], body["error_code"], body["failed_stage"]) == (
        "dns_pending", None, None, None
    )  # fmt: skip


def test_first_party_uses_payflow_host_until_verified(dom):
    service = InboundEndpointService(dom.db)
    assert service.host_for(dom.x) is None  # nothing is verified yet
    verified_endpoint(dom.db, None, "reply.payflow.example")
    assert service.host_for(dom.x).hostname == "reply.payflow.example"
    setup(dom)
    assert service.host_for(dom.x).hostname == "reply.payflow.example"
    prove(dom)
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


def test_verified_domain_stays_in_use_while_tested_again(dom):
    verified_endpoint(dom.db, None, "reply.payflow.example")
    verified_endpoint(dom.db, dom.x, HOST)
    service = InboundEndpointService(dom.db)
    service.start_test(dom.x.id)
    assert service.host_for(dom.x).hostname == HOST
    endpoint(dom).test_started_at -= timedelta(minutes=16)
    dom.db.commit()
    service.expire_tests()
    assert endpoint(dom).status == "failed"
    assert service.host_for(dom.x).hostname == HOST
    assert service.view(dom.x.id)["active_hostname"] == HOST


def test_payflows_domain_stays_in_use_while_tested_again(dom):
    verified_endpoint(dom.db, None, "reply.payflow.example")
    service = InboundEndpointService(dom.db)
    service.start_test(None)
    assert service.host_for(None).hostname == "reply.payflow.example"
    time_out(dom, None)
    assert service.host_for(None).hostname == "reply.payflow.example"


def test_failed_setup_keeps_the_verified_domain_in_use(dom):
    setup(dom)
    prove(dom)
    dom.grid.refuse = 500
    assert setup(dom).status_code == 502
    body = dom.client.get(dom.url, headers=dom.ops).json()
    assert (body["status"], body["active_hostname"]) == ("failed", HOST)


def test_old_domain_stays_in_use_until_the_new_one_is_verified(dom):
    service = InboundEndpointService(dom.db)
    setup(dom)
    prove(dom)
    old = endpoint(dom).endpoint_key
    new_primary_domain(dom)
    dom.grid.refuse = 500
    setup(dom)
    body = dom.client.get(dom.url, headers=dom.ops).json()
    assert (body["hostname"], body["status"]) == ("reply.new.example", "failed")
    assert (body["verified_at"], body["active_hostname"]) == (None, HOST)
    dom.grid.refuse = None
    body = setup(dom).json()
    assert (body["status"], body["active_hostname"]) == ("dns_pending", HOST)
    dom.client.post(f"{dom.url}/test", headers=dom.ops)
    new = service.get(dom.x.id)
    service.complete_test(new, new.verify_code)
    body = dom.client.get(dom.url, headers=dom.ops).json()
    assert (body["status"], body["active_hostname"]) == ("verified", "reply.new.example")
    # Answers to emails sent earlier still arrive at the old address.
    assert dom.db.query(Endpoint).filter_by(client_id=dom.x.id, endpoint_key=old).count() == 1


def test_going_back_to_an_earlier_domain_needs_a_new_test(dom):
    setup(dom)
    prove(dom)
    new_primary_domain(dom)
    setup(dom)
    service = InboundEndpointService(dom.db)
    row = service.get(dom.x.id)
    row.status, row.verified_at = "verified", datetime.now(timezone.utc)
    dom.db.commit()
    new_primary_domain(dom, HOST.removeprefix("reply."))
    body = setup(dom).json()
    assert (body["hostname"], body["status"], body["verified_at"]) == (HOST, "dns_pending", None)
    assert body["active_hostname"] == "reply.new.example"


def test_history_records_who_did_what(dom):
    dom.grid.refuse = 500
    setup(dom)
    dom.grid.refuse = None
    setup(dom)
    dom.mx = []
    time_out(dom, dom.x.id)
    dom.client.post(f"{dom.url}/test", headers=dom.ops)
    service = InboundEndpointService(dom.db)
    row = endpoint(dom)
    service.complete_test(row, row.verify_code)
    setup(dom, public_key=KEY)
    items = history(dom)
    assert [(i["action"], i["reason"]) for i in items] == [
        ("settings_changed", None), ("verified", None), ("test_started", None),
        ("test_failed", "mx_incorrect"), ("test_started", None), ("set_up", None),
        ("setup_failed", "sendgrid_unavailable"),
    ]  # fmt: skip
    assert items[0]["actor"] and items[1]["actor"] == "PayFlow"
    assert {i["hostname"] for i in items} == {HOST} and all(i["label"] and i["at"] for i in items)


def test_refused_setup_is_in_the_history(dom):
    verified_endpoint(dom.db, dom.y, HOST)
    setup(dom)
    (item,) = history(dom)
    assert (item["action"], item["reason"]) == ("setup_failed", "hostname_in_use")


def test_history_access(dom):
    setup(dom)
    agent = auth(login(dom.client, make_user(dom.db, "a@example.com", "collection_agent", [dom.x])))
    assert dom.client.get(f"{dom.url}/history", headers=agent).status_code == 403
    assert dom.client.get("/payflow/reply-domain/history", headers=agent).status_code == 403
    dom.client.post("/payflow/reply-domain", headers=dom.ops, json={})
    items = dom.client.get("/payflow/reply-domain/history", headers=dom.ops).json()["items"]
    assert [i["hostname"] for i in items] == ["reply.payflow.example"]
    assert dom.db.query(DomainAudit).count() == 2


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
    prove(dom)
    for wrong in ("garbage", "https://api.payflow.example", "YWJj"):
        response = setup(dom, public_key=wrong)
        assert (response.status_code, response.json()["detail"]["code"]) == (400, "invalid_public_key")
    assert (endpoint(dom).status, endpoint(dom).public_key) == ("verified", "public-key-1")


def test_new_signature_has_to_be_tested_again(dom):
    """Until then deliveries with the proven key are accepted too, so no answer is lost."""
    verified_endpoint(dom.db, None, "reply.payflow.example")
    setup(dom)
    prove(dom)
    body = setup(dom, public_key=KEY).json()
    assert (body["status"], body["active_hostname"]) == ("dns_pending", HOST)
    assert (endpoint(dom).public_key, endpoint(dom).previous_public_key) == (KEY, "public-key-1")
    prove(dom)
    assert setup(dom, public_key=KEY).json()["status"] == "verified"  # the same key again
    dom.grid.settings.clear()
    dom.grid.known_policies.clear()
    assert setup(dom).json()["status"] == "dns_pending"  # a new SendGrid account
