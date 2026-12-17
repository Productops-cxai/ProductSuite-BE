"""SendGrid posts an incoming email: check it, save it, queue it, answer."""

from unittest.mock import patch

import pytest

from app.core.config import settings
from app.infrastructure.database.models import (
    PayflowInboundEmailModel as InboundEmail,
    PayflowInboundEndpointModel as Endpoint,
    PayflowWorkflowJobModel as Job,
)
from app.infrastructure.storage.private_files import open_private
from app.modules.payflow import inbound_webhook
from tests.replies_support import (  # noqa: F401
    SigningKey,
    make_email,
    post_inbound,
    reply_world,
    verified_endpoint,
)

HOST = "reply.client-x.example"
TO = f"r-{'a' * 26}@{HOST}"


@pytest.fixture()
def w(reply_world, client, tmp_path):  # noqa: F811
    reply_world.key = SigningKey()
    reply_world.endpoint = verified_endpoint(
        reply_world.db, reply_world.x, HOST, reply_world.key.public
    )
    reply_world.client = client
    reply_world.files = lambda: [p for p in (tmp_path / "private").rglob("*") if p.is_file()]
    return reply_world


def post(w, email=None, **kwargs):
    kwargs.setdefault("key", w.key)
    kwargs.setdefault("to", [TO])
    return post_inbound(w.client, w.endpoint, email or make_email(), **kwargs)


def nothing_saved(w):
    return (w.db.query(InboundEmail).count(), w.db.query(Job).count(), w.files()) == (0, 0, [])


def test_valid_signature_saves_and_queues_once(w):
    email = make_email(text="Héllo")
    assert post(w, email, envelope_from="jane@example.com").status_code == 200
    row = w.db.query(InboundEmail).one()
    assert open_private(row.raw_path) == email
    assert (row.envelope_to, row.envelope_from) == ([TO], "jane@example.com")
    assert row.match_status == "pending"
    job = w.db.query(Job).one()
    assert (job.job_type, job.payload) == ("process_inbound_email", {"inbound_email_id": row.id})


def test_same_email_again_is_200_without_second_row_or_file(w):
    email = make_email()
    assert [post(w, email).status_code for _ in range(2)] == [200, 200]
    assert (w.db.query(InboundEmail).count(), w.db.query(Job).count()) == (1, 1)
    assert len(w.files()) == 1


def test_same_email_at_the_same_moment_is_200(w):
    email = make_email()
    post(w, email)
    with patch.object(inbound_webhook, "_already_saved", side_effect=[False, True]):
        assert post(w, email).status_code == 200
    assert (w.db.query(InboundEmail).count(), len(w.files())) == (1, 1)


def test_wrong_signature_401_and_nothing_saved(w):
    assert post(w, key=SigningKey()).status_code == 401
    assert post(w, key=None).status_code == 401
    assert post(w, tamper=True).status_code == 401
    assert nothing_saved(w)


def test_unknown_key_404(w):
    response = w.client.post("/webhooks/sendgrid/inbound/nope", content=b"x")
    assert response.status_code == 404
    assert nothing_saved(w)


def test_key_from_another_endpoint_401(w):
    other = SigningKey()
    verified_endpoint(w.db, w.y, "reply.client-y.example", other.public)
    assert post(w, key=other).status_code == 401
    assert nothing_saved(w)


def test_old_key_is_accepted_until_the_new_one_is_proven(w):
    old, new = w.key, SigningKey()
    w.endpoint.public_key, w.endpoint.previous_public_key = new.public, old.public
    w.endpoint.verify_code = "c" * 26
    w.db.commit()
    assert post(w, key=old).status_code == 200
    assert post(w, to=[f"verify-{'c' * 26}@{HOST}"], key=new).status_code == 200
    w.db.expire_all()
    assert w.endpoint.previous_public_key is None
    assert post(w, key=old).status_code == 401


def test_missing_public_key_refused_in_production(w, monkeypatch):
    w.endpoint.public_key = None
    w.db.commit()
    monkeypatch.setattr(settings, "APP_ENV", "production")
    assert post(w, key=None).status_code == 401
    assert nothing_saved(w)
    monkeypatch.setattr(settings, "APP_ENV", "development")
    assert post(w, key=None).status_code == 200


def test_save_failure_is_500_and_leaves_no_file(w):
    with patch.object(inbound_webhook, "enqueue_job", side_effect=RuntimeError("db down")):
        assert post(w).status_code == 500
    assert nothing_saved(w)
    assert post(w).status_code == 200  # SendGrid's retry works


def test_verify_code_email_completes_test_and_is_not_queued(w):
    w.endpoint.status, w.endpoint.verify_code = "testing", "c" * 26
    w.db.commit()
    assert post(w, to=[f"verify-{'x' * 26}@{HOST}"]).status_code == 200
    w.db.expire_all()
    assert w.db.get(Endpoint, w.endpoint.id).status == "testing"
    assert post(w, to=[f"VERIFY-{'C' * 26}@{HOST}"]).status_code == 200
    w.db.expire_all()
    assert w.db.get(Endpoint, w.endpoint.id).status == "verified"
    assert nothing_saved(w)


def test_parsed_instead_of_raw_delivery_is_explained(w):
    """The SendGrid setting was made by hand without "raw message"."""
    assert post(w, field="text").status_code == 400
    w.db.expire_all()
    row = w.db.get(Endpoint, w.endpoint.id)
    assert "raw" in row.last_error and row.last_error_code == "raw_message_missing"
    assert nothing_saved(w)


def test_email_over_size_limit_still_saved(w):
    email = make_email(text="Big", files=[("big.pdf", b"%PDF-" + b"0" * (25 * 1024 * 1024))])
    assert post(w, email).status_code == 200
    assert w.db.query(InboundEmail).count() == 1


def test_database_errors_do_not_print_customer_data(w, caplog):
    from sqlalchemy.exc import DataError

    from app.infrastructure.database.session import engine

    assert engine.hide_parameters is True
    broken = DataError("INSERT", {}, Exception("Key (envelope_from)=(jane@example.com)"))
    with patch.object(inbound_webhook, "enqueue_job", side_effect=broken):
        assert post(w).status_code == 500
    assert "DataError" in caplog.text and "jane@" not in caplog.text
