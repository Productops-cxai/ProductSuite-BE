"""Emails PayFlow could not place: who sees them and how a person links them."""

import pytest

from app.infrastructure.database.models import (
    PayflowConversationAuditModel as Audit,
    PayflowConversationMessageModel as Message,
    PayflowConversationModel as Conversation,
)
from tests.replies_support import (  # noqa: F401
    auth,
    login,
    make_account,
    make_user,
    receive,
    reply_world,
    restrict,
    role_id,
    verified_endpoint,
)

API = "/payflow/inbound-emails"


@pytest.fixture()
def w(client, reply_world, monkeypatch):  # noqa: F811
    from app.core.config import settings

    monkeypatch.setattr(settings, "INBOUND_REPLY_DOMAIN", "reply.payflow.example")
    world = reply_world
    world.http = client
    world.payflow = verified_endpoint(world.db, None, "reply.payflow.example")
    world.endpoint_x = verified_endpoint(world.db, world.x, "reply.client-x.example")
    world.agent = make_user(world.db, "agent@example.com", "collection_agent", [world.x], "Agent One")
    world.agent_y = make_user(world.db, "agent-y@example.com", "collection_agent", [world.y])
    world.admin = make_user(world.db, "opsadmin@example.com", "operations_admin")
    world.tokens = {}
    return world


def call(w, user, method, path="", **kwargs):
    if user.id not in w.tokens:
        w.tokens[user.id] = login(w.http, user)
    return getattr(w.http, method)(API + path, headers=auth(w.tokens[user.id]), **kwargs)


def unmatched(w, user, **params):
    response = call(w, user, "get", "/unmatched", params=params)
    assert response.status_code == 200, response.text
    return [row["id"] for row in response.json()["items"]]


def stranger(w, endpoint=None, **email):
    email.setdefault("from_email", "jane.home@example.com")
    return receive(w, endpoint or w.endpoint_x, **email)


def link(w, user, email, account):
    return call(w, user, "post", f"/{email.id}/associate", json={"account_id": account.id})


def test_client_endpoint_email_visible_to_that_client_only(w):
    email = stranger(w, text="Is this about me?", files=[("a.txt", b"hello")])
    assert unmatched(w, w.agent) == unmatched(w, w.admin) == [email.id]
    assert unmatched(w, w.agent_y) == []
    assert call(w, w.agent_y, "get", f"/{email.id}").status_code == 404
    assert call(w, w.agent_y, "get", f"/{email.id}/candidates").status_code == 404
    row = call(w, w.agent, "get", "/unmatched").json()["items"][0]
    assert (row["from_email"], row["from_name"]) == ("jane.home@example.com", "Jane Doe")
    assert (row["client"]["name"], row["preview"]) == ("CLIENT X", "Is this about me?")
    assert row["can_link"] is True
    detail = call(w, w.agent, "get", f"/{email.id}").json()
    assert (detail["status"], detail["text"]) == ("unmatched", "Is this about me?")
    assert [f["file_name"] for f in detail["attachments"]] == ["a.txt"]
    summary = w.http.get("/payflow/conversations/summary", headers=auth(w.tokens[w.agent.id]))
    assert summary.json()["unmatched"] == 1


def test_matched_emails_are_not_listed(w):
    email = receive(w, w.endpoint_x, from_email=w.acc_north.email)
    assert unmatched(w, w.agent) == []
    assert call(w, w.agent, "get", f"/{email.id}").status_code == 404


def test_unknown_client_email_visible_to_operations_admin_only(w):
    email = stranger(w, w.payflow)
    assert unmatched(w, w.admin) == [email.id]
    assert unmatched(w, w.agent) == unmatched(w, w.agent_y) == []
    assert call(w, w.agent, "get", f"/{email.id}").status_code == 404
    assert link(w, w.admin, email, w.acc_y).status_code == 200


def test_restricted_user_sees_it_only_if_all_candidates_allowed(w):
    north2 = make_account(w.db, w.x, w.north, "XN-2", email="two@example.com")
    w.acc_north.email = "two@example.com"
    w.db.commit()
    inside = stranger(w, from_email="two@example.com")
    nobody = stranger(w)
    restrict(w.db, w.agent, w.x, [w.north])
    assert unmatched(w, w.agent) == [inside.id]
    assert call(w, w.agent, "get", f"/{nobody.id}").status_code == 404
    north2.portfolio_id = w.south.id
    w.db.commit()
    assert unmatched(w, w.agent) == []


def test_candidate_search_stays_in_client_and_scope(w):
    email = stranger(w)

    def found(user, q=None):
        response = call(w, user, "get", f"/{email.id}/candidates", params={"q": q} if q else {})
        return {row["account_reference"] for row in response.json()["items"]}

    assert found(w.agent) == {"XN-1", "XS-1", "X0-1"}
    assert found(w.agent, "xs-1") == found(w.agent, "CASE-XS") == {"XS-1"}
    assert found(w.agent, "customer xn") == {"XN-1"}
    assert found(w.agent, "YE-1") == found(w.admin, "YE-1") == set()
    w.acc_north.email = w.acc_south.email = "two@example.com"
    w.db.commit()
    email = stranger(w, from_email="two@example.com")
    rows = call(w, w.agent, "get", f"/{email.id}/candidates").json()["items"]
    assert [r["suggested"] for r in rows] == [True, True, False]
    assert rows[0]["portfolio"]["name"] == "North" and "email" not in rows[0]


def test_link_joins_conversation_records_user_and_time(w):
    receive(w, w.endpoint_x, from_email=w.acc_north.email)
    before = w.db.query(Conversation).one()
    email = stranger(w, text="From my other address", files=[("a.txt", b"hello")])
    response = link(w, w.agent, email, w.acc_north)
    assert response.status_code == 200, response.text
    assert response.json()["conversation_id"] == before.id
    w.db.expire_all()
    assert (email.match_status, email.linked_by_name) == ("linked", "Agent One")
    assert email.linked_at and email.linked_by_user_id == w.agent.id
    message = w.db.query(Message).order_by(Message.id.desc()).first()
    assert (message.kind, message.text) == ("customer", "From my other address")
    assert before.version == 2 and before.customer_email == w.acc_north.email
    audit = w.db.query(Audit).filter_by(action="email_linked").one()
    assert (audit.actor_name, audit.inbound_email_id) == ("Agent One", email.id)
    assert unmatched(w, w.agent) == []
    detail = call(w, w.agent, "get", f"/{email.id}").json()
    assert (detail["status"], detail["conversation_id"]) == ("linked", before.id)
    assert detail["linked_by"] == "Agent One"


def test_link_to_account_of_other_client_404(w):
    email = stranger(w)
    assert link(w, w.agent, email, w.acc_y).status_code == 404
    assert link(w, w.admin, email, w.acc_y).status_code == 404  # it came to CLIENT X's address
    assert w.db.query(Conversation).count() == 0


def test_restricted_user_cannot_link_outside_the_portfolio(w):
    w.acc_north.email = "two@example.com"
    make_account(w.db, w.x, w.north, "XN-2", email="two@example.com")
    email = stranger(w, from_email="two@example.com")
    restrict(w.db, w.agent, w.x, [w.north])
    assert link(w, w.agent, email, w.acc_south).status_code == 404
    assert link(w, w.agent, email, w.acc_north).status_code == 200


def test_link_twice_409(w):
    email = stranger(w)
    assert link(w, w.agent, email, w.acc_north).status_code == 200
    again = link(w, w.agent, email, w.acc_south)
    assert (again.status_code, again.json()["detail"]["code"]) == (409, "already_linked")
    assert w.db.query(Message).count() == 1


def test_link_creating_conversation_replies_to_writer_address(w):
    email = stranger(w)
    link(w, w.agent, email, w.acc_north)
    row = w.db.query(Conversation).one()
    assert (row.customer_email, row.status) == ("jane.home@example.com", "Awaiting Agent Reply")


def test_view_only_user_cannot_link(w):
    from app.infrastructure.database.models import (
        PayflowPermissionModel,
        PayflowRolePermissionModel,
    )

    email = stranger(w)
    permission = w.db.query(PayflowPermissionModel).filter_by(code="send_customer_responses").one()
    w.db.query(PayflowRolePermissionModel).filter_by(
        payflow_role_id=role_id(w.db, "collection_agent"), permission_id=permission.id
    ).delete()
    w.db.commit()
    assert unmatched(w, w.agent) == [email.id]
    assert call(w, w.agent, "get", "/unmatched").json()["items"][0]["can_link"] is False
    denied = link(w, w.agent, email, w.acc_north)
    assert (denied.status_code, denied.json()["detail"]["code"]) == (403, "forbidden")


def test_search_and_pages(w):
    first, second = stranger(w, subject="About my bill"), stranger(w, from_email="bob@example.com")
    assert unmatched(w, w.agent) == [second.id, first.id]
    assert unmatched(w, w.agent, q="bill") == [first.id]
    assert unmatched(w, w.agent, q="bob@") == [second.id]
    assert unmatched(w, w.agent, page=2, page_size=1) == [first.id]
    assert unmatched(w, w.admin, client_id=w.y.id) == []
