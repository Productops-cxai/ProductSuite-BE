"""A person's hold and resume: automated messages stop, everything else goes on, no backlog."""

from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from sqlalchemy.orm import sessionmaker

from app.core.exceptions import ValidationAppError
from app.infrastructure.database.models import (
    PayflowCommunicationModel,
    PayflowConversationAuditModel as Audit,
    PayflowConversationModel as Conversation,
    PayflowEngagementEventModel,
    PayflowPermissionModel,
    PayflowRolePermissionModel,
    PayflowStrategyModel,
    PayflowWorkflowHoldModel as Hold,
    PayflowWorkflowJobModel as Job,
    PayflowWorkflowRunModel as Run,
    PayflowWorkflowStepRunModel as StepRun,
)
from app.modules.payflow.services.communication_service import PayflowCommunicationService
from app.modules.payflow.services.engagement_service import record_engagement_event
from app.modules.payflow.services.replies.sending import ReplySendService
from app.modules.payflow.services.replies.state import ConversationState
from app.modules.payflow.services.workflow_execution_service import WorkflowExecutionService
from app.modules.payflow.services.workflow_hold_service import WorkflowHoldService
from app.modules.payflow.services.workflow_queue import enqueue_execute_step
from app.worker import handlers
from tests.replies_support import (  # noqa: F401
    auth,
    login,
    make_user,
    receive,
    reply_world,
    role_id,
    sent_emails,
    verified_endpoint,
)


def now():
    return datetime.now(timezone.utc)


def email_step(step_id, **links):
    config = {"purpose": f"Reminder {step_id}", "subject": step_id, "body": f"Text {step_id}", "channel": "Email"}
    return {"id": step_id, "kind": "Communication", "title": f"Reminder {step_id}", "config": config, **links}


def wait_step(step_id, following):
    config = {"amount": 2, "unit": "Days", "direction": "After", "reference_event": "Previous Action"}
    return {"id": step_id, "kind": "Wait", "title": "Wait 2 days", "next": following, "config": config}


STEPS = [
    email_step("s1", next="w1"), wait_step("w1", "s2"),
    email_step("s2", next="w2"), wait_step("w2", "s3"), email_step("s3"),
]  # fmt: skip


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
    world.http, world.sent, world.tokens = client, sent_emails, {}
    world.payflow = verified_endpoint(world.db, None, "reply.payflow.example")
    world.agent = make_user(world.db, "agent@example.com", "collection_agent", [world.x], "Agent One")
    world.run = start(world, world.acc_north)
    return world


def start(w, account, steps=STEPS, adaptive=False, code="wf"):
    strategy = PayflowStrategyModel(
        code=f"{code}-{account.id}", name="Early Stage", client_id=account.client_id, status="Active",
        steps=steps, entry_node_id=steps[0]["id"], adaptive=adaptive,
    )  # fmt: skip
    w.db.add(strategy)
    w.db.flush()
    run = Run(account_id=account.id, strategy_id=strategy.id, client_id=account.client_id,
              status="Active", current_step_id=steps[0]["id"], strategy_version=1)  # fmt: skip
    w.db.add(run)
    w.db.flush()
    enqueue_execute_step(w.db, run_id=run.id, step_id=steps[0]["id"], account_id=account.id,
                         strategy_id=strategy.id)  # fmt: skip
    w.db.commit()
    return run


def pending(w, run=None, job_type="execute_step"):
    run = run or w.run
    return (
        w.db.query(Job).filter_by(run_id=run.id, job_type=job_type, status="pending")
        .order_by(Job.scheduled_at, Job.id).all()
    )  # fmt: skip


def work(w, run=None):
    """The worker runs the next waiting step, whatever its time."""
    job = pending(w, run)[0]
    job.status, job.attempts = "running", 1
    w.db.commit()
    handlers.process_job(job.id)
    w.db.expire_all()
    return job.step_id


def call(w, path, user=None, account=None, **body):
    user, account = user or w.agent, account or w.acc_north
    if user.id not in w.tokens:
        w.tokens[user.id] = login(w.http, user)
    response = w.http.post(
        f"/payflow/accounts/{account.id}/{path}", headers=auth(w.tokens[user.id]), json=body
    )
    w.db.expire_all()
    return response


def hold(w, user=None, account=None, **body):
    body.setdefault("reason", "Already Paid")
    response = call(w, "workflow-hold", user, account, **body)
    assert response.status_code == 200, response.text
    return response.json()


def resume(w, **kwargs):
    return call(w, "workflow-resume", **kwargs)


def code(response):
    return response.status_code, response.json()["detail"]["code"]


def steps_of(w, step_id, run=None):
    rows = w.db.query(StepRun).filter_by(run_id=(run or w.run).id, step_id=step_id)
    return [s.status for s in rows.order_by(StepRun.id)]


def subjects(w):
    return [email["subject"] for email in w.sent]


# --- Hold -------------------------------------------------------------------------------


def test_account_without_hold_behaves_as_before(w):
    assert [work(w) for _ in range(3)] == ["s1", "w1", "s2"]
    assert subjects(w) == ["s1", "s2"]


def test_due_step_is_parked_and_nothing_sent(w):
    work(w)
    work(w)
    shown = hold(w, remarks="  Customer sent a receipt  ")
    assert shown["workflow"] == {
        "name": "Early Stage", "status": "On Hold", "next_scheduled": "Suspended", "next_scheduled_at": None,
    }  # fmt: skip
    assert (shown["hold"]["reason"], shown["hold"]["remarks"]) == ("Already Paid", "Customer sent a receipt")
    assert shown["hold"]["held_by"] == "Agent One" and shown["hold"]["held_since"]
    assert work(w) == "s2"
    assert subjects(w) == ["s1"] and steps_of(w, "s2") == ["blocked"] and pending(w) == []
    assert w.run.status == "Waiting" and "Already Paid" in w.acc_north.next_action
    assert w.db.query(PayflowCommunicationModel).count() == 1
    audit = w.db.query(Audit).filter_by(action="workflow_held").one()
    assert (audit.actor_name, audit.reason, audit.account_id) == ("Agent One", "Already Paid", w.acc_north.id)
    assert "receipt" not in str(audit.details)


def test_hold_placed_between_check_and_send_stops_it(w):
    hold(w)
    real, asked = WorkflowHoldService.active_hold, []

    def not_yet(self, account_id):
        asked.append(account_id)
        return None if len(asked) == 1 else real(self, account_id)

    with patch.object(WorkflowHoldService, "active_hold", not_yet):
        work(w)
    assert len(asked) > 1 and w.sent == []
    assert w.db.query(PayflowCommunicationModel).count() == 0
    assert steps_of(w, "s1") == ["blocked"] and w.run.status == "Waiting"
    resume(w)
    work(w)
    assert subjects(w) == ["s1"]


def test_worker_release_sweep_does_not_undo_hold(w):
    hold(w)
    work(w)
    service = WorkflowExecutionService(w.db)
    assert service.resume_released_holds() == {"examined": 0, "resumed": 0}
    service.resume_run(w.run.id)  # someone else's wake-up, such as a payment
    assert work(w) == "s1"
    assert w.sent == [] and steps_of(w, "s1") == ["blocked", "blocked"]


def test_new_workflow_version_stays_held(w):
    hold(w)
    work(w)
    w.run.status = "Superseded"
    new = start(w, w.acc_north, code="wf2")
    work(w, new)
    assert w.sent == [] and steps_of(w, "s1", new) == ["blocked"]
    assert resume(w).status_code == 200
    work(w, new)
    assert subjects(w) == ["s1"] and pending(w) == []


def test_human_review_decision_is_kept_during_a_hold(w):
    """The reviewer approved the message; after the resume it is sent without asking again."""
    w.run.status = "Paused Human Review"
    w.db.commit()
    from app.shared.enums import PayflowWorkflowRunStatus

    w.run.status = PayflowWorkflowRunStatus.PAUSED_HUMAN_REVIEW.value
    for job in pending(w):
        job.status = "done"
    w.db.add(StepRun(run_id=w.run.id, step_id="s1", kind="Communication", attempt=1,
                     status="paused_human_review"))  # fmt: skip
    w.db.commit()
    hold(w)
    WorkflowExecutionService(w.db).resume_run(w.run.id, after_human_review=True)
    work(w)
    assert w.sent == [] and steps_of(w, "s1")[-1] == "blocked"
    resume(w)
    assert pending(w)[0].payload == {"after_human_review": True}
    work(w)
    assert subjects(w) == ["s1"]


def test_adaptive_reassess_skipped_and_events_kept(w):
    from app.modules.payflow.services.adaptive_workflow_service import AdaptiveWorkflowService

    run = start(w, w.acc_south, adaptive=True)
    hold(w, account=w.acc_south)
    record_engagement_event(w.db, account_id=w.acc_south.id, event_type="payment_failed",
                            source="test", dedupe_key="one", run_id=run.id)  # fmt: skip
    w.db.commit()
    result = AdaptiveWorkflowService(w.db).reassess(run.id)
    assert result == {"skipped": True, "reason": "workflow_hold", "abort_send": True}
    assert w.db.query(PayflowEngagementEventModel).one().processed_at is None
    work(w, run)
    assert w.sent == [] and steps_of(w, "s1", run) == ["blocked"]
    for job in pending(w, run, "reassess_run"):
        job.status = "done"
    w.db.commit()
    assert resume(w, account=w.acc_south).status_code == 200
    work(w, run)
    w.db.expire_all()
    assert w.db.query(PayflowEngagementEventModel).filter_by(dedupe_key="one").one().processed_at


def test_events_without_a_parked_message_are_handled_after_resume(w):
    run = start(w, w.acc_south, adaptive=True)
    work(w, run)
    work(w, run)  # now waiting for s2
    hold(w, account=w.acc_south)
    record_engagement_event(w.db, account_id=w.acc_south.id, event_type="payment_failed",
                            source="test", dedupe_key="one", run_id=run.id)  # fmt: skip
    w.db.query(Job).filter_by(job_type="reassess_run").update({"status": "done"})
    w.db.commit()
    resume(w, account=w.acc_south)
    assert len(pending(w, run, "reassess_run")) == 1
    assert [j.step_id for j in pending(w, run)] == ["s2"]


def test_resend_of_workflow_message_refused(w):
    work(w)
    comm = w.db.query(PayflowCommunicationModel).one()
    comm.status = "Failed"
    w.db.commit()
    supervisor = make_user(w.db, "opsadmin@example.com", "operations_admin", [], "Ops One")
    service = PayflowCommunicationService(w.db)
    hold(w)
    with pytest.raises(ValidationAppError, match="on hold"):
        service.resend_failed_communication(supervisor, comm.id)
    comm.strategy_id = None  # one that a user had sent by hand
    w.db.commit()
    service.resend_failed_communication(supervisor, comm.id)
    assert len(w.sent) == 2


def test_manual_email_and_agent_reply_still_work(w):
    from app.modules.payflow.services.workflow_execution_service import (
        _account_execution_block_reason,
    )

    supervisor = make_user(w.db, "opsadmin@example.com", "operations_admin", [], "Ops One")
    hold(w)
    PayflowCommunicationService(w.db).send_manual_email(
        supervisor, w.acc_north, subject="By hand", body="Hello"
    )
    row = w.db.get(Conversation, receive(w, from_email=w.acc_north.email).conversation_id)
    ReplySendService(w.db).send(
        w.agent, row.id, subject="Answer", body="Hello", sender_identity_id=None, attachment_ids=[],
        include_payment_link=False, expected_version=1, idempotency_key="k",
    )  # fmt: skip
    assert subjects(w) == ["By hand", "Answer"]
    # Payment plan charges ask this function, and a manual hold is not part of it.
    assert _account_execution_block_reason(w.acc_north) is None


def test_remarks_optional_even_for_other(w):
    assert hold(w, reason="Other")["hold"]["remarks"] is None


def test_unknown_reason_400(w):
    assert code(call(w, "workflow-hold", reason="Because")) == (400, "invalid_reason")


def test_second_hold_and_no_run_409(w):
    hold(w)
    assert code(call(w, "workflow-hold", reason="Other")) == (409, "already_on_hold")
    nothing = call(w, "workflow-hold", account=w.acc_south, reason="Other")
    assert code(nothing) == (409, "no_active_workflow")


def drop_permission(w, name):
    permission = w.db.query(PayflowPermissionModel).filter_by(code=name).one()
    w.db.query(PayflowRolePermissionModel).filter_by(
        payflow_role_id=role_id(w.db, "collection_agent"), permission_id=permission.id
    ).delete()
    w.db.commit()


def test_needs_hold_permission_not_resume(w):
    drop_permission(w, "resume_workflows")
    hold(w)
    assert code(resume(w)) == (403, "forbidden")
    drop_permission(w, "hold_workflows")
    assert code(call(w, "workflow-hold", reason="Other")) == (403, "forbidden")


def test_other_clients_account_404(w):
    start(w, w.acc_y)
    for path in ("workflow-hold", "workflow-resume"):
        assert code(call(w, path, account=w.acc_y, reason="Other")) == (404, "not_found")


# --- Resume -----------------------------------------------------------------------------


def block(w, state):
    account = w.acc_north
    if state in ("resolved", "closed", "ineligible"):
        account.collection_status = state.capitalize()
    elif state == "nothing_owed":
        account.outstanding_balance = 0
    elif state == "provincial_hold":
        account.provincial_hold = True
    elif state == "all_channels_blocked":
        account.email_consent, w.x.channel_sms = False, False
    w.db.commit()


@pytest.mark.parametrize(
    "state",
    ["resolved", "closed", "ineligible", "nothing_owed", "provincial_hold", "all_channels_blocked"],
)
def test_resume_refused(w, state):
    hold(w)
    work(w)
    block(w, state)
    refused = resume(w)
    assert code(refused) == (409, "resume_blocked") and refused.json()["detail"]["message"]
    assert w.db.query(Hold).one().released_at is None and pending(w) == []
    audit = w.db.query(Audit).filter_by(action="workflow_resume_refused").one()
    assert audit.actor_name == "Agent One" and audit.reason


def test_quiet_hours_or_limit_does_not_refuse(w):
    hold(w)
    work(w)
    hour = now().hour
    w.x.communication_settings = {
        "send_window_start_hour": (hour + 2) % 24, "send_window_end_hour": (hour + 3) % 24,
        "timezone": "UTC",
    }  # fmt: skip
    w.db.commit()
    assert resume(w).status_code == 200
    work(w)
    assert w.sent == [] and steps_of(w, "s1")[-1] == "scheduled"
    assert pending(w)[0].scheduled_at.replace(tzinfo=timezone.utc) > now()


def test_one_channel_left_is_enough(w):
    w.acc_north.phone_mobile, w.acc_north.email_consent = "+14165550123", False
    w.x.channel_sms = True
    w.db.commit()
    hold(w)
    assert resume(w).status_code == 200


def test_one_message_after_long_hold_not_a_backlog(w):
    work(w)
    work(w)
    hold(w)
    work(w)
    w.db.query(Hold).update({"held_at": now() - timedelta(days=10)})
    w.db.commit()
    assert pending(w) == []
    shown = resume(w).json()
    assert shown["hold"] is None and shown["workflow"]["status"] == "Active"
    assert shown["workflow"]["next_scheduled"] == "Reminder s2"
    assert [j.step_id for j in pending(w)] == ["s2"]
    work(w)
    work(w)
    assert subjects(w) == ["s1", "s2"] and [j.step_id for j in pending(w)] == ["s3"]
    assert pending(w)[0].scheduled_at.replace(tzinfo=timezone.utc) > now() + timedelta(days=1)
    audit = w.db.query(Audit).filter_by(action="workflow_resumed").one()
    assert audit.actor_name == "Agent One"


def test_future_steps_keep_schedule(w):
    work(w)
    work(w)
    (job,) = pending(w)
    due = job.scheduled_at
    hold(w)
    resume(w)
    (same,) = pending(w)
    assert (same.id, same.scheduled_at) == (job.id, due)
    assert subjects(w) == ["s1"]


def test_cancelled_run_and_review_wait_not_restarted(w):
    hold(w)
    work(w)
    w.run.status = "Cancelled"
    w.db.commit()
    assert resume(w).json()["workflow"]["status"] == "No active workflow"
    assert pending(w) == []
    from app.shared.enums import PayflowWorkflowRunStatus

    run = start(w, w.acc_south)
    hold(w, account=w.acc_south)
    work(w, run)
    run.status = PayflowWorkflowRunStatus.PAUSED_HUMAN_REVIEW.value
    w.db.commit()
    assert resume(w, account=w.acc_south).json()["workflow"]["status"] == "Waiting for human review"
    assert pending(w, run) == []


def test_closing_conversation_does_not_resume(w):
    row = w.db.get(Conversation, receive(w, from_email=w.acc_north.email).conversation_id)
    hold(w)
    work(w)
    ConversationState(w.db).close(row, w.agent)
    w.db.commit()
    assert w.db.query(Hold).one().released_at is None and pending(w) == []


def test_resume_twice_409(w):
    hold(w)
    assert resume(w).status_code == 200
    assert code(resume(w)) == (409, "not_on_hold")
    hold(w, reason="Balance Dispute")  # a new hold is possible
    assert w.db.query(Hold).count() == 2
