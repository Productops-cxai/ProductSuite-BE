"""The shared inbox: who sees what, filters, unread, the trail and the quick view."""

from datetime import datetime, timedelta, timezone

import pytest

from app.infrastructure.database.models import (
    PayflowCommunicationModel,
    PayflowConversationAttachmentModel as Attachment,
    PayflowConversationMessageModel as Message,
    PayflowConversationModel as Conversation,
    PayflowConversationReadModel as Read,
    PayflowPaymentLinkModel,
    PayflowPermissionModel,
    PayflowRolePermissionModel,
    PayflowStrategyModel,
    PayflowWorkflowHoldModel,
    PayflowWorkflowJobModel,
    PayflowWorkflowRunModel,
)
from app.modules.payflow.services.replies.addresses import reply_to_for
from app.modules.payflow.services.replies.queries import ReplyQueries, acknowledgment_view, preview_of
from app.modules.payflow.services.replies.state import ConversationState
from tests.replies_support import (  # noqa: F401
    auth,
    login,
    make_user,
    receive,
    reply_world,
    restrict,
    role_id,
    verified_endpoint,
)

NOW = datetime.now(timezone.utc)
API = "/payflow/conversations"


@pytest.fixture()
def w(client, reply_world, monkeypatch):  # noqa: F811
    from app.core.config import settings

    monkeypatch.setattr(settings, "INBOUND_REPLY_DOMAIN", "reply.payflow.example")
    world = reply_world
    world.http = client
    world.payflow = verified_endpoint(world.db, None, "reply.payflow.example")
    world.agent = make_user(world.db, "agent@example.com", "collection_agent", [world.x], "Agent One")
    world.agent2 = make_user(world.db, "agent2@example.com", "collection_agent", [world.x], "Agent Two")
    world.sup = make_user(world.db, "sup@example.com", "supervisor", [world.x, world.y], "Sup One")
    world.tokens = {}
    return world


def call(w, user, method, path, **kwargs):
    if user.id not in w.tokens:
        w.tokens[user.id] = login(w.http, user)
    return getattr(w.http, method)(path, headers=auth(w.tokens[user.id]), **kwargs)


def get(w, user, path="", **params):
    return call(w, user, "get", API + path, params=params)


def conv(w, account, **email) -> Conversation:
    email.setdefault("from_email", account.email)
    return w.db.get(Conversation, receive(w, **email).conversation_id)


def ids(response):
    assert response.status_code == 200, response.text
    return [row["id"] for row in response.json()["items"]]


def drop_permission(w, role, code):
    permission = w.db.query(PayflowPermissionModel).filter_by(code=code).one()
    w.db.query(PayflowRolePermissionModel).filter_by(
        payflow_role_id=role_id(w.db, role), permission_id=permission.id
    ).delete()
    w.db.commit()


def test_agents_of_one_client_see_the_same_list_and_trail(w):
    one, two = conv(w, w.acc_north), conv(w, w.acc_south)
    conv(w, w.acc_y)
    first, second = get(w, w.agent), get(w, w.agent2)
    assert ids(first) == ids(second) == [two.id, one.id]  # latest first
    body = first.json()
    assert (body["total"], body["page"], body["page_size"]) == (2, 1, 20) and body["server_time"]
    row = body["items"][1]
    assert row["code"] == one.code and row["channel"] == "Email"
    assert (row["customer_name"], row["account_reference"]) == ("Customer XN-1", "XN-1")
    assert (row["client"]["name"], row["portfolio"]["name"]) == ("CLIENT X", "North")
    assert (row["subject"], row["preview"]) == ("Re: Payment reminder", "I already paid this.")
    assert (row["unread_count"], row["status"]) == (1, "Awaiting Agent Reply")
    assert row["acknowledgment"]["label"] == "Not Applicable"
    trails = [get(w, u, f"/{one.id}/messages").json()["items"] for u in (w.agent, w.agent2)]
    assert trails[0] == trails[1] and len(trails[0]) == 1


def test_summary_matches_list_for_same_filters(w):
    a, b = conv(w, w.acc_north), conv(w, w.acc_south)
    conv(w, w.acc_y)
    ConversationState(w.db).close(b, w.sup)
    w.db.commit()
    summary = get(w, w.sup, "/summary").json()
    assert summary["total"] == 3 and summary["closed"] == 1
    assert (summary["awaiting_agent_reply"], summary["agent_replied"]) == (2, 0)
    filters = {"client_id": w.x.id, "q": "XN"}
    assert ids(get(w, w.sup, **filters)) == [a.id]
    assert get(w, w.sup, "/summary", **filters).json()["total"] == 1


@pytest.mark.parametrize("q", ["customer xn", "xn-1", "XN-1@EXAMPLE", "invoice 77"])
def test_search(w, q):
    row = conv(w, w.acc_north, subject="Re: Invoice 77")
    conv(w, w.acc_south)
    assert ids(get(w, w.agent, q=q)) == [row.id]
    assert ids(get(w, w.agent, q="100%")) == []  # a wildcard is just text


def test_filters_combine(w):
    north, south = conv(w, w.acc_north), conv(w, w.acc_south)
    none = conv(w, w.acc_none)
    south.ack_status = "pending"
    w.db.commit()
    assert ids(get(w, w.agent, portfolio_id=w.north.id)) == [north.id]
    assert ids(get(w, w.agent, ack_status="pending", status="Awaiting Agent Reply")) == [south.id]
    assert ids(get(w, w.agent, ack_status="pending", portfolio_id=w.north.id)) == []
    call(w, w.agent, "post", f"{API}/{none.id}/read")
    assert set(ids(get(w, w.agent, unread=True))) == {north.id, south.id}
    assert ids(get(w, w.agent, unread=False)) == [none.id]
    page = get(w, w.agent, page=2, page_size=2).json()
    assert (len(page["items"]), page["total"]) == (1, 3)
    for wrong in ({"status": "Open"}, {"ack_status": "x"}, {"received_from": "yesterday"}):
        response = get(w, w.agent, **wrong)
        assert response.status_code == 400 and response.json()["detail"]["code"]


def test_received_to_includes_that_whole_day(w):
    row = conv(w, w.acc_north)
    row.last_customer_message_at = datetime(2026, 5, 4, 23, 30, tzinfo=timezone.utc)
    w.db.commit()
    assert ids(get(w, w.agent, received_from="2026-05-04", received_to="2026-05-04")) == [row.id]
    assert ids(get(w, w.agent, received_to="2026-05-03")) == []
    assert ids(get(w, w.agent, received_from="2026-05-05")) == []
    # A full time with its zone, for the user's own day: 4 May in Toronto ends at 04:00 UTC.
    assert ids(get(w, w.agent, received_to="2026-05-04T23:59:59-04:00")) == [row.id]
    assert ids(get(w, w.agent, received_from="2026-05-04T20:00:00-04:00")) == []


def test_unread_is_per_user_and_read_changes_nothing_else(w):
    row = conv(w, w.acc_north)
    conv(w, w.acc_north, text="Hello again")
    before = (row.status, row.version, row.last_activity_at)
    assert get(w, w.agent).json()["items"][0]["unread_count"] == 2
    first = w.db.query(Message).order_by(Message.id).first()
    partly = call(w, w.agent, "post", f"{API}/{row.id}/read", json={"last_message_id": first.id})
    assert partly.json()["unread_count"] == 1
    done = call(w, w.agent, "post", f"{API}/{row.id}/read")
    assert done.status_code == 200 and done.json()["unread_count"] == 0
    # An older tab cannot make it unread again.
    call(w, w.agent, "post", f"{API}/{row.id}/read", json={"last_message_id": first.id})
    assert get(w, w.agent).json()["items"][0]["unread_count"] == 0
    assert get(w, w.agent2).json()["items"][0]["unread_count"] == 2
    w.db.expire_all()
    assert (row.status, row.version, row.last_activity_at) == before
    assert w.db.query(Read).count() == 1


def collection_email(w, account, subject, sent_at, **extra):
    comm = PayflowCommunicationModel(
        code=f"COM-{subject}", client_id=account.client_id, account_id=account.id,
        channel=extra.pop("channel", "Email"), purpose="Payment Reminder", status="Sent",
        subject=subject, body_lines=["Dear customer,", "Please pay."], sent_at=sent_at,
        recipient=account.email, from_email="collections@example.com", **extra,
    )  # fmt: skip
    w.db.add(comm)
    w.db.commit()
    return comm


def test_trail_mixes_original_emails_and_messages_in_order(w):
    collection_email(w, w.acc_north, "Older", NOW - timedelta(days=9))
    original = collection_email(w, w.acc_north, "Original", NOW - timedelta(days=5))
    collection_email(w, w.acc_north, "Text", NOW - timedelta(days=4), channel="SMS")
    collection_email(w, w.acc_north, "Not sent", None)
    collection_email(w, w.acc_south, "Other account", NOW - timedelta(days=4))
    to = reply_to_for(w.db, client=w.x, account=w.acc_north, communication_id=original.id)
    row = conv(w, w.acc_north, to=to, text="Mine\n\nOn Mon, Dec 7, 2026 at 9:00 AM CLIENT X wrote:\n> Please pay.")
    collection_email(w, w.acc_north, "Later", datetime.now(timezone.utc) + timedelta(minutes=1))
    items = get(w, w.agent, f"/{row.id}/messages").json()["items"]
    assert [(i["kind"], i["subject"]) for i in items] == [
        ("workflow", "Original"), ("customer", "Re: Payment reminder"), ("workflow", "Later"),
    ]  # fmt: skip
    assert items[0]["sender_label"] == "PayFlow — Workflow Communication"
    assert items[0]["text"] == "Dear customer,\nPlease pay."
    assert (items[0]["from"], items[0]["to"]) == ("collections@example.com", w.acc_north.email)
    assert items[1]["sender_label"] == "Customer — Customer XN-1"
    assert items[1]["text"] == "Mine" and "> Please pay." in items[1]["full_text"]
    assert len({i["id"] for i in items}) == 3  # unique across both sources


def test_failed_reply_not_shown_as_sent(w):
    row = conv(w, w.acc_north)
    w.db.add(
        Message(
            conversation_id=row.id, kind="agent", direction="outbound", text="Hi", subject="Re",
            send_status="failed", failure_reason="Mailbox full", agent_name="Agent One",
            at=datetime.now(timezone.utc),
        )
    )  # fmt: skip
    w.db.commit()
    item = get(w, w.agent, f"/{row.id}/messages").json()["items"][-1]
    assert (item["send_status"], item["failure_reason"]) == ("failed", "Mailbox full")
    assert (item["sender_label"], item["agent_name"]) == ("Agent — Agent One", "Agent One")
    assert get(w, w.agent, f"/{row.id}").json()["last_agent_reply"] is None


def test_other_client_and_other_portfolio_are_404(w):
    other, south = conv(w, w.acc_y), conv(w, w.acc_south, files=[("a.txt", b"hello")])
    file = w.db.query(Attachment).one()
    restrict(w.db, w.agent, w.x, [w.north])
    for row in (other, south):
        for method, path in (
            ("get", ""), ("get", "/messages"), ("get", f"/attachments/{file.id}"),
            ("post", "/read"), ("post", "/close"), ("post", "/reopen"),
        ):  # fmt: skip
            response = call(w, w.agent, method, f"{API}/{row.id}{path}")
            assert response.status_code == 404, path
            assert response.json()["detail"]["code"] == "not_found"
    assert ids(get(w, w.agent)) == []
    assert ids(get(w, w.agent, client_id=w.y.id)) == []
    assert get(w, w.agent, "/summary").json()["total"] == 0


def test_without_history_permission_trail_is_403_but_list_works(w):
    row = conv(w, w.acc_north)
    drop_permission(w, "collection_agent", "view_conversation_history")
    assert ids(get(w, w.agent)) == [row.id]
    assert get(w, w.agent, f"/{row.id}").status_code == 200
    denied = get(w, w.agent, f"/{row.id}/messages")
    assert denied.status_code == 403 and denied.json()["detail"]["code"] == "forbidden"
    drop_permission(w, "collection_agent", "view_customer_replies")
    assert get(w, w.agent).status_code == get(w, w.agent, f"/{row.id}").status_code == 403


def test_retention_hides_old_closed_but_not_open(w):
    old, still_open = conv(w, w.acc_north), conv(w, w.acc_south)
    ConversationState(w.db).close(old, w.sup)
    w.x.communication_retention_days = 30
    old.last_activity_at = still_open.last_activity_at = NOW - timedelta(days=31)
    w.db.commit()
    assert ids(get(w, w.agent)) == [still_open.id]
    assert get(w, w.agent, f"/{old.id}").status_code == 404
    w.x.communication_retention_days = 60
    w.db.commit()
    assert len(ids(get(w, w.agent))) == 2


def test_download_needs_access_and_sends_attachment_header(w):
    row = conv(w, w.acc_north, files=[("ré\"çu.txt", b"hello"), ("run.exe", b"MZ")])
    good, refused = w.db.query(Attachment).order_by(Attachment.id).all()
    files = get(w, w.agent, f"/{row.id}/messages").json()["items"][0]["attachments"]
    assert [(f["id"], f["status"]) for f in files] == [(good.id, "not_scanned"), (refused.id, "refused")]
    assert files[1]["refused_reason"] and "path" not in files[0]
    response = get(w, w.agent, f"/{row.id}/attachments/{good.id}")
    assert response.status_code == 200 and response.content == b"hello"
    assert response.headers["content-disposition"].startswith("attachment;")
    assert response.headers["x-content-type-options"] == "nosniff"
    assert "no-store" in response.headers["cache-control"]
    assert get(w, w.agent, f"/{row.id}/attachments/{refused.id}").status_code == 404
    other = conv(w, w.acc_south)
    assert get(w, w.agent, f"/{other.id}/attachments/{good.id}").status_code == 404
    outsider = make_user(w.db, "agent-y@example.com", "collection_agent", [w.y])
    assert get(w, outsider, f"/{row.id}/attachments/{good.id}").status_code == 404
    drop_permission(w, "collection_agent", "view_conversation_history")
    assert get(w, w.agent, f"/{row.id}/attachments/{good.id}").status_code == 403


@pytest.mark.parametrize(
    ("days", "stage"),
    [
        (1, "Early stage (1–30 days past due)"), (30, "Early stage (1–30 days past due)"),
        (31, "Mid stage (31–90 days past due)"), (90, "Mid stage (31–90 days past due)"),
        (91, "Late stage (91+ days past due)"), (0, None), (None, None),
    ],
)  # fmt: skip
def test_stage_by_days_past_due(w, days, stage):
    w.acc_north.days_past_due = days
    w.db.commit()
    row = conv(w, w.acc_north)
    assert get(w, w.agent, f"/{row.id}").json()["account"]["delinquency_stage"] == stage


def test_no_payment_link_when_nothing_owed(w):
    w.x.payment_settings = {"allow_partial": True, "allow_plans": False}
    link = PayflowPaymentLinkModel(
        client_id=w.x.id, account_id=w.acc_north.id, token="tok", status="Active",
        expires_at=NOW + timedelta(days=3),
    )  # fmt: skip
    w.db.add(link)
    w.db.commit()
    row = conv(w, w.acc_north)
    account = get(w, w.agent, f"/{row.id}").json()["account"]
    assert account["payment_link"]["url"].endswith("/tok")
    assert account["payment_link"]["preview_url"].endswith("/preview.tok")
    assert account["payment_options"] == [
        {"label": "Pay in Full", "enabled": True},
        {"label": "Partial Payment", "enabled": True},
        {"label": "Payment Plan", "enabled": False},
    ]
    link.expires_at = NOW - timedelta(days=1)
    w.db.commit()
    assert get(w, w.agent, f"/{row.id}").json()["account"]["payment_link"] is None
    link.expires_at = NOW + timedelta(days=3)
    w.acc_north.outstanding_balance = 0
    w.db.commit()
    assert get(w, w.agent, f"/{row.id}").json()["account"]["payment_link"] is None
    w.db.expire_all()  # looking changed nothing
    assert (link.status, link.access_count) == ("Active", 0)
    assert w.db.query(PayflowPaymentLinkModel).count() == 1


def start_run(w, account):
    strategy = PayflowStrategyModel(
        code="wf", name="Early Stage", client_id=account.client_id, status="Active",
        steps=[{"id": "s2", "kind": "Communication", "title": "Second reminder"}],
    )  # fmt: skip
    w.db.add(strategy)
    w.db.flush()
    run = PayflowWorkflowRunModel(
        account_id=account.id, strategy_id=strategy.id, client_id=account.client_id,
        status="Active", started_at=NOW,
    )  # fmt: skip
    w.db.add(run)
    w.db.flush()
    w.db.add(
        PayflowWorkflowJobModel(
            job_type="execute_step", run_id=run.id, account_id=account.id, step_id="s2",
            status="pending", scheduled_at=NOW + timedelta(days=2),
        )
    )  # fmt: skip
    w.db.commit()
    return run


def test_detail_shows_workflow_and_hold(w):
    row = conv(w, w.acc_north)
    detail = get(w, w.agent, f"/{row.id}").json()
    assert detail["version"] == 1 and detail["intent"] is None and detail["server_time"]
    assert detail["account"]["outstanding_balance"] == 500
    assert detail["account"]["case_reference"] == "CASE-XN-1"
    assert (detail["workflow"]["name"], detail["workflow"]["status"]) == (None, "No active workflow")
    assert detail["allowed_actions"]["hold"] is False and detail["hold"] is None
    run = start_run(w, w.acc_north)
    detail = get(w, w.agent, f"/{row.id}").json()
    assert (detail["workflow"]["name"], detail["workflow"]["status"]) == ("Early Stage", "Active")
    assert detail["workflow"]["next_scheduled"] == "Second reminder"
    assert detail["workflow"]["next_scheduled_at"]
    assert detail["allowed_actions"]["hold"] is True
    w.db.add(
        PayflowWorkflowHoldModel(
            account_id=w.acc_north.id, client_id=w.x.id, run_id=run.id, reason="Already Paid",
            remarks="Checking", held_by_name="Sup One", held_at=NOW,
        )
    )  # fmt: skip
    w.db.commit()
    detail = get(w, w.agent, f"/{row.id}").json()
    assert detail["workflow"]["status"] == "On Hold"
    assert detail["workflow"]["next_scheduled"] == "Suspended"
    assert detail["workflow"]["next_scheduled_at"] is None
    assert (detail["hold"]["reason"], detail["hold"]["remarks"]) == ("Already Paid", "Checking")
    assert detail["hold"]["held_by"] == "Sup One" and detail["hold"]["held_since"]
    assert (detail["allowed_actions"]["hold"], detail["allowed_actions"]["resume"]) == (False, True)


def test_allowed_actions_follow_permissions_and_status(w):
    row = conv(w, w.acc_north)
    actions = get(w, w.agent, f"/{row.id}").json()["allowed_actions"]
    assert actions == {
        "reply": True, "close": True, "reopen": False, "hold": False, "resume": False,
        "associate": True, "view_history": True, "view_audit": False, "ai_draft": True, "correct_intent": True,
    }  # fmt: skip
    assert get(w, w.sup, f"/{row.id}").json()["allowed_actions"]["view_audit"] is True
    assert call(w, w.agent, "post", f"{API}/{row.id}/close").status_code == 200
    actions = get(w, w.agent, f"/{row.id}").json()["allowed_actions"]
    assert (actions["reply"], actions["close"], actions["reopen"]) == (False, False, True)
    drop_permission(w, "collection_agent", "close_conversations")
    drop_permission(w, "collection_agent", "send_customer_responses")
    actions = get(w, w.agent, f"/{row.id}").json()["allowed_actions"]
    assert (actions["reopen"], actions["associate"]) == (False, False)


def test_close_asks_for_permission_and_twice_is_409(w):
    row = conv(w, w.acc_north)
    closed = call(w, w.agent, "post", f"{API}/{row.id}/close", json={"expected_version": 1})
    assert closed.status_code == 200
    body = closed.json()
    assert (body["status"], body["closed_by"], body["version"]) == ("Closed", "Agent One", 2)
    assert body["closed_at"]
    again = call(w, w.agent2, "post", f"{API}/{row.id}/close")
    assert (again.status_code, again.json()["detail"]["code"]) == (409, "conversation_closed")
    reopened = call(w, w.agent, "post", f"{API}/{row.id}/reopen").json()
    assert reopened["status"] == "Awaiting Agent Reply" and reopened["reopened_by"] == "Agent One"
    conv(w, w.acc_north, text="One more thing")  # arrives while the agent is about to close
    stale = call(w, w.agent, "post", f"{API}/{row.id}/close", json={"expected_version": 3})
    assert (stale.status_code, stale.json()["detail"]["code"]) == (409, "conversation_changed")
    assert stale.json()["detail"]["errors"] == [{"current_version": 4, "last_agent_reply": None}]
    drop_permission(w, "collection_agent", "close_conversations")
    assert call(w, w.agent, "post", f"{API}/{row.id}/close").status_code == 403


@pytest.mark.parametrize(
    ("wait", "left", "minutes", "urgent"),
    [(30, 6.5, 7, False), (30, 5.5, 6, True), (60, 12, 12, True), (60, 13, 13, False), (5, 4, 4, True),
     (30, -3, 0, True)],
)  # fmt: skip
def test_acknowledgment_view(wait, left, minutes, urgent):
    row = Conversation(ack_status="pending", ack_due_at=NOW + timedelta(minutes=left))
    view = acknowledgment_view(row, {"wait_minutes": wait}, NOW)
    assert (view["status"], view["label"]) == ("pending", "Pending")
    assert (view["minutes_left"], view["urgent"]) == (minutes, urgent)


@pytest.mark.parametrize(
    ("status", "reason", "label"),
    [
        ("auto_acknowledged", None, "Auto-Acknowledged"),
        ("suppressed", "agent_replied", "Suppressed — Agent Replied"),
        ("suppressed", "closed", "Suppressed"),
        ("blocked", "Opted out", "Blocked"), ("failed", "Refused", "Failed"),
        ("not_applicable", None, "Not Applicable"),
    ],
)  # fmt: skip
def test_acknowledgment_labels(status, reason, label):
    view = acknowledgment_view(Conversation(ack_status=status, ack_reason=reason), {}, NOW)
    assert (view["label"], view["minutes_left"], view["urgent"]) == (label, None, False)
    if status == "suppressed":  # a sentence, not our code
        assert view["reason"].endswith(".")


def test_email_without_own_words_says_so(w):
    quote = "On Tue, 1 Dec 2026 at 10:00 Collections <c@x.example> wrote:\n> Please pay"
    row = w.db.get(Conversation, receive(w, from_email=w.acc_north.email, text=quote).conversation_id)
    queries = ReplyQueries(w.db)
    assert preview_of(w.db.query(Message).filter_by(conversation_id=row.id).one()) == "(No text)"
    (item,) = queries.trail(row)
    assert item["text"] == "" and "Please pay" in item["full_text"]
