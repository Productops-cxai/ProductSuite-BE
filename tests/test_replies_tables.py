"""Conversation tables, private files, and cleaning up with the account, client or user."""

from datetime import datetime, timezone

import pytest
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.exceptions import NotFoundError
from app.infrastructure.database.models import (
    PayflowConversationAttachmentModel,
    PayflowConversationAuditModel,
    PayflowConversationDraftModel,
    PayflowConversationMessageModel,
    PayflowConversationModel,
    PayflowConversationReadModel,
    PayflowInboundEmailModel,
    PayflowInboundEndpointModel,
    PayflowNotificationModel,
    PayflowReplyAddressModel,
    PayflowWorkflowHoldModel,
    UserModel,
)
from app.infrastructure.storage.private_files import delete_private, open_private, save_private
from app.modules.payflow.services.client_service import PayflowClientService
from app.shared.deletion import purge_user_identity
from tests.replies_support import auth, login, make_user, reply_world  # noqa: F401

NOW = datetime(2026, 12, 1, 15, 0, tzinfo=timezone.utc)
TABLES = [
    PayflowConversationMessageModel,
    PayflowConversationAttachmentModel,
    PayflowConversationDraftModel,
    PayflowConversationReadModel,
    PayflowConversationAuditModel,
    PayflowInboundEmailModel,
    PayflowInboundEndpointModel,
    PayflowReplyAddressModel,
    PayflowWorkflowHoldModel,
    PayflowConversationModel,
]


def conversation(db, account, code="CR-1"):
    row = PayflowConversationModel(
        code=code,
        client_id=account.client_id,
        account_id=account.id,
        customer_email=account.email or "jane@example.com",
        subject="Question",
        status="Awaiting Agent Reply",
        last_activity_at=NOW,
    )
    db.add(row)
    db.flush()
    return row


def endpoint(db, client, hostname="reply.client-x.example", key="k1"):
    row = PayflowInboundEndpointModel(client_id=client.id, hostname=hostname, endpoint_key=key)
    db.add(row)
    db.flush()
    return row


def full_conversation(db, account, user, code="CR-1"):
    """A row in every table, and two files."""
    point = endpoint(db, account.client, f"reply.{code.lower()}.example", code)
    conv = conversation(db, account, code)
    mail = PayflowInboundEmailModel(
        endpoint_id=point.id, message_key=code, client_id=account.client_id, conversation_id=conv.id
    )
    db.add(mail)
    db.flush()
    message = PayflowConversationMessageModel(
        conversation_id=conv.id,
        kind="customer",
        direction="inbound",
        send_status="received",
        inbound_email_id=mail.id,
        at=NOW,
    )
    draft = PayflowConversationDraftModel(conversation_id=conv.id, user_id=user.id, body="Hi")
    db.add_all([message, draft])
    db.flush()
    paths = [save_private("attachments", b"one"), save_private("attachments", b"two")]
    db.add_all(
        [
            PayflowConversationAttachmentModel(
                conversation_id=conv.id, message_id=message.id, file_name="a.txt", path=paths[0]
            ),
            PayflowConversationAttachmentModel(
                conversation_id=conv.id, draft_id=draft.id, file_name="b.txt", path=paths[1]
            ),
            PayflowConversationReadModel(
                conversation_id=conv.id, user_id=user.id, last_message_id=message.id
            ),
            PayflowConversationAuditModel(
                conversation_id=conv.id, account_id=account.id, action="email_received"
            ),
            PayflowReplyAddressModel(
                token=code.lower() + "a" * 20,
                client_id=account.client_id,
                account_id=account.id,
                conversation_id=conv.id,
            ),
            PayflowWorkflowHoldModel(
                account_id=account.id,
                client_id=account.client_id,
                reason="Already Paid",
                held_at=NOW,
            ),
        ]
    )
    db.commit()
    return conv, paths


def exists(path):
    try:
        open_private(path)
        return True
    except NotFoundError:
        return False


def test_second_open_conversation_for_account_rejected(reply_world):  # noqa: F811
    db, account = reply_world.db, reply_world.acc_north
    first = conversation(db, account)
    db.commit()
    with pytest.raises(IntegrityError):
        conversation(db, account, "CR-2")
    db.rollback()
    first.status = "Closed"
    db.commit()
    conversation(db, account, "CR-2")
    db.commit()
    assert db.query(PayflowConversationModel).count() == 2


def test_second_active_hold_rejected(reply_world):  # noqa: F811
    db, account = reply_world.db, reply_world.acc_north

    def hold():
        return PayflowWorkflowHoldModel(
            account_id=account.id, client_id=account.client_id, reason="Other", held_at=NOW
        )

    first = hold()
    db.add(first)
    db.commit()
    db.add(hold())
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()
    first.released_at = NOW
    db.flush()
    db.add(hold())
    db.commit()
    assert db.query(PayflowWorkflowHoldModel).count() == 2


def test_same_email_twice_on_one_endpoint_rejected(reply_world):  # noqa: F811
    db = reply_world.db
    one = endpoint(db, reply_world.x)
    two = endpoint(db, reply_world.y, "reply.y.example", "k2")
    db.add_all(
        [
            PayflowInboundEmailModel(endpoint_id=one.id, message_key="m"),
            PayflowInboundEmailModel(endpoint_id=two.id, message_key="m"),
        ]
    )
    db.commit()
    db.add(PayflowInboundEmailModel(endpoint_id=one.id, message_key="m"))
    with pytest.raises(IntegrityError):
        db.commit()


def test_private_path_cannot_escape_folder(reply_world):  # noqa: F811
    path = save_private("inbound", b"secret")
    assert open_private(path) == b"secret"
    for bad in ("../.env", "inbound/../../.env", "C:/Windows/win.ini", "/etc/passwd", "", "inbound"):
        with pytest.raises(NotFoundError):
            open_private(bad)
    delete_private(path)
    delete_private(path)  # already gone: nothing to do
    assert not exists(path)


def test_private_files_not_served_under_uploads(client, monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "PRIVATE_STORAGE_DIR", "private_storage")
    path = save_private("attachments", b"secret")
    try:
        for url in (
            f"/uploads/../private_storage/{path}",
            f"/uploads/%2e%2e/private_storage/{path}",
            f"/private_storage/{path}",
        ):
            assert client.get(url).status_code == 404
    finally:
        delete_private(path)


def test_delete_client_removes_conversations_and_files(reply_world, client):  # noqa: F811
    w = reply_world
    admin = make_user(w.db, "adm@example.com", "operations_admin")
    agent = make_user(w.db, "agent@example.com", "collection_agent", [w.x])
    _, paths = full_conversation(w.db, w.acc_north, agent)
    _, kept = full_conversation(w.db, w.acc_y, agent, "CR-9")
    # An email nobody could match still belongs to the client's reply domain.
    point = w.db.query(PayflowInboundEndpointModel).filter_by(client_id=w.x.id).one()
    raw, loose_file = save_private("inbound", b"raw"), save_private("attachments", b"three")
    loose = PayflowInboundEmailModel(endpoint_id=point.id, message_key="z", raw_path=raw)
    w.db.add(loose)
    w.db.flush()
    w.db.add(
        PayflowConversationAttachmentModel(
            inbound_email_id=loose.id, file_name="c.txt", path=loose_file
        )
    )
    w.db.commit()
    response = client.post(
        f"/payflow/clients/{w.x.id}/delete", headers=auth(login(client, admin))
    )
    assert response.status_code == 200, response.text
    for model in TABLES:
        left = 2 if model is PayflowConversationAttachmentModel else 1
        assert w.db.query(model).count() == left, model.__name__
    assert not any(exists(p) for p in (*paths, raw, loose_file))
    assert all(exists(p) for p in kept)


def test_files_stay_when_the_delete_is_rolled_back(reply_world):  # noqa: F811
    w = reply_world
    admin = make_user(w.db, "adm@example.com", "operations_admin")
    _, paths = full_conversation(w.db, w.acc_north, admin)
    PayflowClientService(w.db)._purge_account(w.acc_north)
    w.db.rollback()
    w.db.commit()
    assert all(exists(p) for p in paths)
    assert w.db.query(PayflowConversationModel).count() == 1


def test_delete_portfolio_keeps_conversations_of_moved_accounts(reply_world):  # noqa: F811
    w = reply_world
    admin = make_user(w.db, "adm@example.com", "operations_admin")
    moved, gone = (
        full_conversation(w.db, account, admin, code)[0].id
        for account, code in ((w.acc_north, "CR-1"), (w.acc_south, "CR-2"))
    )
    w.acc_north.portfolio_id = None
    w.db.commit()
    for portfolio in (w.north.id, w.south.id):
        PayflowClientService(w.db).delete_portfolio(w.x.id, portfolio, actor=admin)
    assert [i for (i,) in w.db.query(PayflowConversationModel.id)] == [moved] != [gone]


def test_delete_user_removes_drafts_and_keeps_their_name_on_history(reply_world):  # noqa: F811
    w = reply_world
    admin = make_user(w.db, "adm@example.com", "operations_admin")
    agent = make_user(w.db, "agent@example.com", "collection_agent", [w.x], name="Agent One")
    conv, paths = full_conversation(w.db, w.acc_north, agent)
    w.db.add(
        PayflowConversationMessageModel(
            conversation_id=conv.id,
            kind="agent",
            direction="outbound",
            send_status="sent",
            agent_user_id=agent.id,
            agent_name="Agent One",
            at=NOW,
        )
    )
    w.db.commit()
    purge_user_identity(w.db, agent, actor=admin)
    w.db.commit()
    w.db.expire_all()
    assert w.db.query(UserModel).filter_by(email="agent@example.com").count() == 0
    assert w.db.query(PayflowConversationDraftModel).count() == 0
    assert w.db.query(PayflowConversationReadModel).count() == 0
    assert exists(paths[0]) and not exists(paths[1])
    sent = w.db.query(PayflowConversationMessageModel).filter_by(kind="agent").one()
    assert sent.agent_name == "Agent One" and sent.agent_user_id is None


def test_schema_sync_adds_columns_to_old_database():
    from app.infrastructure.database.schema_sync import sync_schema
    from app.infrastructure.database.session import Base

    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    new = ["details", "resolved_at", "resolved_reason"]
    with engine.begin() as conn:
        for name in new:
            conn.execute(text(f"ALTER TABLE payflow_notifications DROP COLUMN {name}"))
        conn.execute(text("ALTER TABLE payflow_clients DROP COLUMN inbound_reply_settings"))
        conn.execute(text("DROP TABLE payflow_conversations"))
        conn.execute(
            text(
                "INSERT INTO payflow_notifications (user_id, notification_type, title, created_at)"
                " VALUES ('00000000000000000000000000000001', 'comm_sent', 'Old', '2026-01-01')"
            )
        )
    sync_schema(engine)
    tables = inspect(engine)
    assert set(new) <= {c["name"] for c in tables.get_columns("payflow_notifications")}
    assert "inbound_reply_settings" in {c["name"] for c in tables.get_columns("payflow_clients")}
    assert tables.has_table("payflow_conversations")
    with Session(engine) as db:
        row = db.query(PayflowNotificationModel).one()
        assert (row.title, row.details, row.resolved_at) == ("Old", None, None)
