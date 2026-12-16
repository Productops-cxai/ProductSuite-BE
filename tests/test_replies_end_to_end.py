"""One customer's story from the collection email to the next workflow step, and the guide."""

import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy.orm import sessionmaker

from app.infrastructure.database.models import (
    PayflowConversationModel as Conversation,
    PayflowStrategyModel,
    PayflowWorkflowJobModel as Job,
    PayflowWorkflowRunModel as Run,
)
from app.modules.payflow.services.workflow_execution_service import WorkflowExecutionService
from app.modules.payflow.services.workflow_queue import enqueue_execute_step
from app.worker import handlers
from tests.replies_support import (  # noqa: F401
    SigningKey,
    auth,
    login,
    make_email,
    make_user,
    post_inbound,
    reply_world,
    sent_emails,
    verified_endpoint,
)

GUIDE = Path(__file__).parent.parent / "docs" / "CUSTOMER_REPLIES.md"


def step(step_id, **links):
    config = {"purpose": "Reminder", "subject": f"Subject {step_id}", "body": "Please pay", "channel": "Email"}
    return {"id": step_id, "kind": "Communication", "title": step_id, "config": config, **links}


@pytest.fixture()
def w(client, reply_world, sent_emails, monkeypatch):  # noqa: F811
    from app.core.config import settings

    monkeypatch.setattr(settings, "INBOUND_REPLY_DOMAIN", "reply.payflow.example")
    monkeypatch.setattr(settings, "SENDGRID_API_KEY", "platform-key")
    monkeypatch.setattr(settings, "SENDGRID_FROM_EMAIL", "collections@payflow.example")
    world = reply_world
    factory = sessionmaker(autocommit=False, autoflush=False, bind=world.db.get_bind())
    monkeypatch.setattr(handlers, "SessionLocal", factory)
    monkeypatch.setattr(WorkflowExecutionService, "_payment_link", lambda self, account: "")
    world.key = SigningKey()
    world.payflow = verified_endpoint(world.db, None, "reply.payflow.example", world.key.public)
    world.http, world.sent = client, sent_emails
    world.agent = make_user(world.db, "agent@example.com", "collection_agent", [world.x], "Agent One")
    world.token = auth(login(client, world.agent))
    world.x.inbound_reply_settings = {"enabled": True, "wait_minutes": 30, "template": "Thank you."}
    world.db.commit()
    return world


def work(w, job_type, run_id=None):
    """The worker takes the next waiting job of this kind, whatever its time."""
    query = w.db.query(Job).filter_by(job_type=job_type, status="pending")
    if run_id:
        query = query.filter_by(run_id=run_id)
    job = query.order_by(Job.id).first()
    assert job is not None, f"no {job_type} job is waiting"
    job.status, job.attempts = "running", 1
    w.db.commit()
    handlers.process_job(job.id)
    w.db.expire_all()


def api(w, path, body=None, status=200):
    method = w.http.get if body is None else w.http.post
    response = method(f"/payflow{path}", headers=w.token, **({} if body is None else {"json": body}))
    assert response.status_code == status, response.text
    w.db.expire_all()
    return response.json()


def customer_writes(w, text):
    """The customer presses Reply on the last email that reached them."""
    to = w.sent[-1]["reply_to"]
    email = make_email(text, from_email=w.acc_north.email, to=to)
    for _ in range(2):  # SendGrid may deliver twice
        response = post_inbound(w.http, w.payflow, email, to=[to], key=w.key)
        assert response.status_code == 200, response.text
    work(w, "process_inbound_email")


def bell(w):
    rows = api(w, "/notifications")["notifications"]
    return [n["customer_reply"] for n in rows if n["notification_type"] == "customer_reply"]


def test_whole_story(w):
    steps = [
        step("s1", next="w1"),
        {"id": "w1", "kind": "Wait", "title": "Wait", "next": "s2",
         "config": {"amount": 2, "unit": "Days", "direction": "After", "reference_event": "Previous Action"}},
        step("s2"),
    ]  # fmt: skip
    strategy = PayflowStrategyModel(
        code="story", name="Early Stage", client_id=w.x.id, status="Active", steps=steps, entry_node_id="s1"
    )
    w.db.add(strategy)
    w.db.flush()
    run = Run(account_id=w.acc_north.id, strategy_id=strategy.id, client_id=w.x.id, status="Active",
              current_step_id="s1", strategy_version=1)  # fmt: skip
    w.db.add(run)
    w.db.flush()
    enqueue_execute_step(w.db, run_id=run.id, step_id="s1", account_id=w.acc_north.id, strategy_id=strategy.id)
    w.db.commit()

    work(w, "execute_step", run.id)
    work(w, "execute_step", run.id)  # the wait: the next reminder is due in two days
    assert len(w.sent) == 1

    customer_writes(w, "I already paid this.")
    (row,) = api(w, "/conversations")["items"]
    assert (row["preview"], row["status"], row["unread_count"]) == (
        "I already paid this.", "Awaiting Agent Reply", 1,
    )  # fmt: skip
    path = f"/conversations/{row['id']}"
    assert [n["resolved"] for n in bell(w)] == [False]
    assert row["acknowledgment"]["status"] == "pending"

    w.db.get(Conversation, row["id"]).ack_due_at = datetime.now(timezone.utc) - timedelta(minutes=1)
    w.db.commit()
    work(w, "send_acknowledgment")
    assert len(w.sent) == 2
    assert api(w, path)["acknowledgment"]["status"] == "auto_acknowledged"
    assert [n["resolved"] for n in bell(w)] == [False]

    account = f"/accounts/{w.acc_north.id}"
    api(w, f"{account}/workflow-hold", {"reason": "Already Paid", "remarks": None})
    work(w, "execute_step", run.id)
    assert len(w.sent) == 2  # the next reminder stays inside

    detail = api(w, path)
    assert detail["workflow"]["next_scheduled"] == "Suspended"
    options = api(w, f"{path}/senders")
    answer = {
        "subject": options["default_subject"], "body": "Thank you, we will check.",
        "sender_identity_id": options["senders"][0]["id"], "attachment_ids": [],
        "include_payment_link": False, "expected_version": detail["version"], "idempotency_key": "one",
    }  # fmt: skip
    api(w, f"{path}/reply", answer)
    api(w, f"{path}/reply", answer)  # the same press of Send, repeated by the network
    assert len(w.sent) == 3
    assert [n["resolved_by"] for n in bell(w)] == ["Agent One"]

    assert api(w, f"{path}/close", {})["status"] == "Closed"
    customer_writes(w, "Thank you!")
    again = api(w, path)
    assert (again["status"], again["hold"]["reason"]) == ("Awaiting Agent Reply", "Already Paid")
    assert bell(w)[0]["reply_kind"] == "reopened"
    kinds = [i["kind"] for i in api(w, f"{path}/messages")["items"]]
    assert kinds == ["workflow", "customer", "ack", "agent", "customer"]
    case = api(w, account)
    assert (case["customer_replies"]["total"], case["workflow_hold"]["can_resume"]) == (1, True)

    api(w, f"{account}/workflow-resume", {})
    work(w, "execute_step", run.id)
    assert len(w.sent) == 4 and w.sent[-1]["subject"] == "Subject s2"
    waiting = w.db.query(Job).filter_by(run_id=run.id, job_type="execute_step", status="pending").count()
    assert waiting == 0


def test_guide_paths_exist(client):
    """Every endpoint in the guide is a real one, and every new one is in the guide."""
    paths = client.app.openapi()["paths"]
    shape = re.compile(r"\{[^}]*\}")
    real = {(m.upper(), shape.sub("{}", p)) for p, methods in paths.items() for m in methods}
    text = GUIDE.read_text(encoding="utf-8")
    named = {
        (method, shape.sub("{}", path.split("?")[0]))
        for method, path in re.findall(r"`(GET|POST) (/[^\s`]+)`", text)
    }
    assert len(named) > 30
    assert named - real == set()
    new = {
        (m.upper(), shape.sub("{}", p))
        for p, methods in paths.items()
        for m in methods
        if re.search(r"/conversations|/inbound-emails|/reply-domain|/workflow-(hold|resume)|/portfolio-access", p)
    }
    assert new - named == set()
