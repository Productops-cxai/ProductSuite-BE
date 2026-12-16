"""Before an answer is sent: may we write, from which address, and is the text all right."""

from datetime import datetime, timedelta, timezone

import pytest

from app.infrastructure.database.models import (
    PayflowAccountSenderOverrideModel,
    PayflowClientSenderIdentityModel,
    PayflowCommunicationModel,
    PayflowComplianceEventModel,
    PayflowComplianceRuleModel,
    PayflowConversationAttachmentModel as Attachment,
    PayflowConversationDraftModel as Draft,
    PayflowConversationModel as Conversation,
    PayflowHumanReviewModel,
    PayflowWorkflowHoldModel,
)
from app.infrastructure.storage.private_files import open_private
from app.modules.payflow.services.replies import compose
from app.modules.payflow.services.replies.compose import (
    body_to_html,
    eligible_senders,
    validate_reply,
)
from app.modules.payflow.services.replies.eligibility import check_reply_eligibility
from tests.replies_support import (  # noqa: F401
    auth,
    login,
    make_first_party,
    make_user,
    receive,
    reply_world,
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
    world.tokens = {}
    return world


@pytest.fixture()
def first_party(w, monkeypatch):
    w.primary = make_first_party(w.db, w.x, monkeypatch)
    w.second = add_sender(w, "billing@client-x.example", failover_order=20)
    return w


def add_sender(w, email, client=None, **extra):
    values = {"is_enabled": True, "verification_status": "verified", "is_primary": False, **extra}
    row = PayflowClientSenderIdentityModel(
        client_id=(client or w.x).id, email=email, domain=email.split("@")[1], **values
    )
    w.db.add(row)
    w.db.commit()
    return row


def call(w, user, method, path, **kwargs):
    if user.id not in w.tokens:
        w.tokens[user.id] = login(w.http, user)
    return getattr(w.http, method)(API + path, headers=auth(w.tokens[user.id]), **kwargs)


def conv(w, account=None, **email) -> Conversation:
    account = account or w.acc_north
    email.setdefault("from_email", account.email)
    return w.db.get(Conversation, receive(w, **email).conversation_id)


def rule(w, *, field, value="Yes", operator="Equals", action="Block", rule_type="JUR-09",
         category="Unsubscribe Option", settings=None):  # fmt: skip
    w.db.add(
        PayflowComplianceRuleModel(
            code=f"CMP-{field}", name=f"Rule {field}", category=category, rule_type=rule_type,
            enforcement="Mandatory", country="Canada", channel="All Channels", action=action,
            status="Active", version=1, settings=settings or {},
            conditions=[{"field": field, "operator": operator, "value": value, "period": 7}],
        )
    )  # fmt: skip
    w.db.commit()


def flag(w, name):
    w.acc_north.compliance_profile = {"flags": {name: True}}
    w.db.commit()


CLOSED_HOURS = {"start": "00:00", "end": "00:01", "days": [0, 1, 2, 3, 4, 5, 6]}


def legal_hours(w):
    rule(w, field="Outside Permitted Hours", action="Reschedule", rule_type="JUR-01",
         category="Permitted Hours", settings=CLOSED_HOURS)  # fmt: skip


def client_hours(w):
    hour = datetime.now(timezone.utc).hour
    w.x.communication_settings = {
        "send_window_start_hour": (hour + 2) % 24,
        "send_window_end_hour": (hour + 3) % 24,
        "timezone": "UTC",
    }
    w.db.commit()


def attorney_review(w):
    rule(w, field="Legal Representation", action="Require Approval", rule_type="JUR-11")
    flag(w, "Legal Representation")


def prepare(w, setup):
    account = w.acc_north
    if setup == "no_consent":
        account.email_consent = False
    elif setup == "provincial_hold":
        account.provincial_hold = True
    elif setup == "email_off":
        w.x.channel_email = False
    elif setup == "compliance_block":
        rule(w, field="Cease Communication")
        flag(w, "Cease Communication")
    elif setup == "outside_legal_hours":
        legal_hours(w)
    elif setup == "review_required":
        attorney_review(w)
    elif setup == "legal_contact_limit":
        rule(w, field="Contact Attempts", value="0", operator="Greater Than", rule_type="JUR-04",
             category="Frequency", settings={"combined": True})  # fmt: skip
        w.db.add(
            PayflowComplianceEventModel(
                client_id=w.x.id, account_id=account.id, channel="Email", kind="attempted",
                event_key="one", occurred_at=NOW - timedelta(days=1),
            )
        )  # fmt: skip
    elif setup == "client_weekly_limit":
        for n in range(20):
            w.db.add(
                PayflowCommunicationModel(
                    code=f"C{n}", client_id=w.x.id, account_id=account.id, channel="Email",
                    purpose="Payment Reminder", status="Sent", sent_at=NOW,
                )
            )  # fmt: skip
    elif setup == "resolved_case":
        account.collection_status = "Resolved"
    elif setup == "outside_client_hours":
        client_hours(w)
    elif setup == "manual_hold":
        w.db.add(
            PayflowWorkflowHoldModel(
                account_id=account.id, client_id=w.x.id, reason="Already Paid", held_at=NOW
            )
        )
    w.db.commit()


@pytest.mark.parametrize(
    ("setup", "ok"),
    [
        ("nothing", True), ("no_consent", False), ("provincial_hold", False), ("email_off", False),
        ("compliance_block", False), ("outside_legal_hours", False), ("review_required", False),
        ("legal_contact_limit", False), ("client_weekly_limit", True), ("resolved_case", True),
        ("outside_client_hours", True), ("manual_hold", True),
    ],
)  # fmt: skip
def test_reply_eligibility(w, setup, ok):
    prepare(w, setup)
    result = check_reply_eligibility(w.db, w.acc_north, message_text="Hello")
    assert result.ok is ok and bool(result.reason) is not ok


def test_legal_hours_refusal_gives_next_time(w):
    legal_hours(w)
    result = check_reply_eligibility(w.db, w.acc_north, message_text="Hello")
    assert result.temporary and result.next_at > NOW


def test_client_hours_only_when_asked(w):
    client_hours(w)
    result = check_reply_eligibility(
        w.db, w.acc_north, message_text="Hello", respect_client_hours=True
    )
    assert not result.ok and result.temporary and result.next_at > NOW


def test_review_required_creates_no_review(w):
    attorney_review(w)
    assert not check_reply_eligibility(w.db, w.acc_north, message_text="Hello").ok
    w.db.commit()
    assert w.db.query(PayflowHumanReviewModel).count() == 0


# --- Senders ----------------------------------------------------------------------------


def default_of(w, row):
    return [s.email for s in eligible_senders(w.db, row) if s.is_default]


def answered(w, identity, **email):
    """A conversation about an email that was sent from this identity."""
    from app.modules.payflow.services.replies.addresses import reply_to_for

    comm = PayflowCommunicationModel(
        code="COM-1", client_id=w.x.id, account_id=w.acc_north.id, channel="Email",
        purpose="Payment Reminder", status="Sent", sent_at=NOW, sender_identity_id=identity.id,
        from_email=identity.email,
    )  # fmt: skip
    w.db.add(comm)
    w.db.commit()
    to = reply_to_for(w.db, client=w.x, account=w.acc_north, communication_id=comm.id)
    return conv(w, to=to, **email)


def test_third_party_uses_payflows_sender(w, monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "SENDGRID_FROM_EMAIL", "collections@payflow.example")
    (option,) = eligible_senders(w.db, conv(w))
    assert (option.id, option.email, option.is_default) == (None, "collections@payflow.example", True)


def test_default_sender_is_original_one(first_party):
    w = first_party
    row = answered(w, w.second)
    assert {s.email for s in eligible_senders(w.db, row)} == {w.primary.email, w.second.email}
    assert default_of(w, row) == [w.second.email]
    body = call(w, w.agent, "get", f"/{row.id}/senders").json()
    assert [(s["id"], s["is_default"]) for s in body["senders"]] == [
        (w.primary.id, False), (w.second.id, True),
    ]  # fmt: skip
    assert "api_key" not in str(body) and "client-key" not in str(body)
    assert (body["to_email"], body["default_subject"]) == (w.acc_north.email, "Re: Payment reminder")
    assert body["restriction"] is None


def test_default_falls_back_when_original_disabled(first_party):
    w = first_party
    row = answered(w, w.second)
    w.second.is_enabled = False
    w.db.commit()
    assert [s.email for s in eligible_senders(w.db, row)] == default_of(w, row) == [w.primary.email]


def test_override_is_default_and_rejected_address_not_offered(first_party):
    w = first_party
    row = answered(w, w.primary)
    w.db.add(
        PayflowAccountSenderOverrideModel(
            account_id=w.acc_north.id, client_id=w.x.id, reason="spamreport",
            blocked_identity_id=w.primary.id, active_identity_id=w.second.id,
        )
    )  # fmt: skip
    w.db.commit()
    assert [s.email for s in eligible_senders(w.db, row)] == default_of(w, row) == [w.second.email]
    errors = validate_reply(w.db, row, subject="Re", body="Hi", sender_identity_id=w.primary.id)
    assert [e["code"] for e in errors] == ["sender_not_eligible"]


def test_unverified_and_other_clients_senders_refused(first_party):
    w = first_party
    row = conv(w)
    pending = add_sender(w, "new@client-x.example", verification_status="dns_pending")
    other = add_sender(w, "collections@client-y.example", client=w.y)
    for identity in (pending, other):
        errors = validate_reply(w.db, row, subject="Re", body="Hi", sender_identity_id=identity.id)
        assert errors == [
            {
                "field": "sender_identity_id",
                "code": "sender_not_eligible",
                "message": "The selected sender identity is not eligible. "
                "Choose a verified, enabled sender for this Client.",
            }
        ]
    assert validate_reply(w.db, row, subject="Re", body="Hi", sender_identity_id=None) == []


def test_no_sender_at_all(first_party):
    w = first_party
    row = conv(w)
    w.primary.is_enabled = w.second.is_enabled = False
    w.db.commit()
    (error,) = validate_reply(w.db, row, subject="Re", body="Hi", sender_identity_id=None)
    assert error["message"] == (
        "This Client has no verified, enabled sender identity. "
        "Replies cannot be sent until one is available."
    )


# --- Text -------------------------------------------------------------------------------


@pytest.mark.parametrize("text", ["a payment plan", "each instalment", "3 Installments"])
def test_plan_wording_refused_when_plans_off(w, text):
    row = conv(w)
    w.x.payment_settings = {"allow_plans": False, "allow_partial": True}
    w.db.commit()
    (error,) = validate_reply(w.db, row, subject="Re", body=text, sender_identity_id=None)
    assert (error["field"], error["code"]) == ("body", "plans_not_enabled")
    assert error["message"] == (
        "Payment plans are not enabled for this Client. "
        "Please update the response before sending."
    )
    w.x.payment_settings = {"allow_plans": True}
    w.db.commit()
    assert validate_reply(w.db, row, subject="Re", body=text, sender_identity_id=None) == []


def test_all_problems_returned_together(w):
    row = conv(w)
    w.x.payment_settings = {"allow_plans": False, "allow_partial": False}
    w.db.commit()
    errors = validate_reply(
        w.db, row, subject=" ", body="A partial payment or payment plan", sender_identity_id=999
    )
    assert {e["code"] for e in errors} == {
        "empty_message", "sender_not_eligible", "plans_not_enabled", "partial_not_enabled",
    }  # fmt: skip
    messages = [e["message"] for e in errors]
    assert "Add a subject and a message before sending." in messages
    assert (
        "Partial payments are not enabled for this Client. "
        "Please update the response before sending." in messages
    )


def test_body_html_escapes_tags():
    assert "&lt;b&gt;x&lt;/b&gt; <strong>y</strong>" in body_to_html("<b>x</b> **y**")
    html = body_to_html("Hello _Jane_,\nnew line\n\n- one\n- two & **three**\n\nfile_name_here")
    assert "Hello <em>Jane</em>,<br>\nnew line" in html
    assert "<ul" in html and html.count("<li>") == 2 and "two &amp; <strong>three</strong>" in html
    assert "file_name_here" in html  # underscores inside words are text
    assert compose.body_to_text("Hello _Jane_, **now**\n- one") == "Hello Jane, now\n- one"


# --- Drafts and files -------------------------------------------------------------------


def upload(w, user, row, name, content):
    return call(w, user, "post", f"/{row.id}/attachments", files={"file": (name, content)})


def test_draft_is_private_to_its_author(w):
    row = conv(w)
    empty = call(w, w.agent, "get", f"/{row.id}/draft").json()
    assert (empty["subject"], empty["body"], empty["updated_at"]) == ("Re: Payment reminder", "", None)
    saved = call(w, w.agent, "post", f"/{row.id}/draft",
                 json={"subject": "Re: Yours", "body": "Half a", "sender_identity_id": None})  # fmt: skip
    assert saved.status_code == 200, saved.text
    assert (saved.json()["body"], saved.json()["based_on_version"]) == ("Half a", 1)
    file = upload(w, w.agent, row, "note.txt", b"hello").json()
    call(w, w.agent, "post", f"/{row.id}/draft", json={"subject": "Re: Yours", "body": "Half a text"})
    mine = call(w, w.agent, "get", f"/{row.id}/draft").json()
    assert mine["body"] == "Half a text" and mine["updated_at"]
    assert [f["file_name"] for f in mine["attachments"]] == ["note.txt"]
    theirs = call(w, w.agent2, "get", f"/{row.id}/draft").json()
    assert (theirs["body"], theirs["attachments"]) == ("", [])
    path = f"/{row.id}/attachments/{file['id']}"
    assert call(w, w.agent, "get", path).content == b"hello"
    assert call(w, w.agent2, "get", path).status_code == 404
    assert call(w, w.agent2, "post", f"{path}/delete").status_code == 404
    call(w, w.agent2, "post", f"/{row.id}/draft/delete")  # removes only their own
    assert w.db.query(Draft).count() == 1


def test_upload_rules_and_limits(w, monkeypatch):
    row = conv(w)
    for name, content, text in (
        ("run.exe", b"MZ", "not allowed"), ("a.pdf", b"not a pdf", "does not match"),
        ("a.txt", b"", "empty"), ("big.txt", b"a" * (10 * 1024 * 1024 + 1), "10 MB"),
    ):  # fmt: skip
        response = upload(w, w.agent, row, name, content)
        assert response.status_code == 400, name
        assert response.json()["detail"]["code"] == "file_refused"
        assert text in response.json()["detail"]["message"]
    monkeypatch.setattr(compose, "MAX_FILES_TOTAL", 10)
    assert upload(w, w.agent, row, "../../one.txt", b"123456").json()["file_name"] == "one.txt"
    too_much = upload(w, w.agent, row, "two.txt", b"123456")
    assert too_much.status_code == 400 and "20 MB" in too_much.json()["detail"]["message"]
    assert upload(w, w.agent2, row, "two.txt", b"123456").status_code == 200  # their own draft
    assert w.db.query(Attachment).count() == 2


def test_discard_removes_draft_files(w):
    row = conv(w, files=[("customer.txt", b"theirs")])
    one = upload(w, w.agent, row, "one.txt", b"1").json()
    upload(w, w.agent, row, "two.txt", b"2")
    paths = [a.path for a in w.db.query(Attachment).filter(Attachment.draft_id.is_not(None))]
    assert call(w, w.agent, "post", f"/{row.id}/attachments/{one['id']}/delete").status_code == 200
    assert call(w, w.agent, "post", f"/{row.id}/draft/delete").json()["body"] == ""
    w.db.expire_all()
    assert w.db.query(Draft).count() == 0
    (left,) = w.db.query(Attachment).all()
    assert open_private(left.path) == b"theirs"
    for path in paths:
        with pytest.raises(Exception, match="not found"):
            open_private(path)
    # The customer's file is not a draft file.
    assert call(w, w.agent, "post", f"/{row.id}/attachments/{left.id}/delete").status_code == 404


def test_restriction_is_shown_before_writing(w):
    row = conv(w)
    w.acc_north.email_consent = False
    w.db.commit()
    body = call(w, w.agent, "get", f"/{row.id}/senders").json()
    assert body["restriction"]["reason"] and body["restriction"]["next_at"] is None


def test_compose_needs_send_permission_and_scope(w):
    from app.infrastructure.database.models import (
        PayflowPermissionModel,
        PayflowRolePermissionModel,
    )

    other = conv(w, w.acc_y)
    mine = conv(w)
    paths = [("get", "senders"), ("get", "draft"), ("post", "draft/delete")]
    for method, path in paths:
        assert call(w, w.agent, method, f"/{other.id}/{path}").status_code == 404
    permission = w.db.query(PayflowPermissionModel).filter_by(code="send_customer_responses").one()
    w.db.query(PayflowRolePermissionModel).filter_by(permission_id=permission.id).delete()
    w.db.commit()
    for method, path in paths:
        assert call(w, w.agent, method, f"/{mine.id}/{path}").status_code == 403
    assert upload(w, w.agent, mine, "a.txt", b"1").status_code == 403
