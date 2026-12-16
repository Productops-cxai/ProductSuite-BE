"""An incoming email finds its account, or waits for a person."""

import pytest

from app.infrastructure.database.models import (
    PayflowConversationMessageModel as Message,
    PayflowConversationModel as Conversation,
    PayflowInboundEmailModel as InboundEmail,
)
from app.modules.payflow.services.replies.addresses import reply_to_for
from tests.replies_support import receive, reply_world, verified_endpoint  # noqa: F401


@pytest.fixture()
def w(reply_world, monkeypatch):  # noqa: F811
    from app.core.config import settings

    monkeypatch.setattr(settings, "INBOUND_REPLY_DOMAIN", "reply.payflow.example")
    reply_world.payflow = verified_endpoint(reply_world.db, None, "reply.payflow.example")
    return reply_world


def address(w, account, **what):
    return reply_to_for(w.db, client=account.client, account=account, **(what or {"communication_id": 7}))


def test_token_wins_over_sender_email(w):
    email = receive(w, to=address(w, w.acc_north), from_email=w.acc_y.email)
    assert (email.match_status, email.match_method) == ("matched", "token")
    assert w.db.get(Conversation, email.conversation_id).account_id == w.acc_north.id


def test_other_clients_token_on_client_endpoint_ignored(w):
    own = verified_endpoint(w.db, w.y, "reply.client-y.example")
    email = receive(w, own, to=address(w, w.acc_north), from_email=w.acc_y.email)
    assert email.match_method == "sender"
    assert w.db.get(Conversation, email.conversation_id).account_id == w.acc_y.id


def test_payflow_endpoint_accepts_any_clients_token(w):
    for account in (w.acc_north, w.acc_y):
        email = receive(w, to=address(w, account, communication_id=account.id), from_email=account.email)
        assert (email.match_method, email.client_id) == ("token", account.client_id)


def test_thread_header_matches_without_token(w):
    first = receive(w, to=address(w, w.acc_north), from_email=w.acc_north.email, message_id="<first@x>")
    w.acc_south.email = w.acc_north.email  # the sender alone would not be enough
    w.db.commit()
    second = receive(w, from_email=w.acc_north.email, in_reply_to="<first@x>")
    assert second.match_method == "thread"
    assert second.conversation_id == first.conversation_id


def test_thread_of_another_client_is_ignored_on_a_client_endpoint(w):
    receive(w, to=address(w, w.acc_north), from_email=w.acc_north.email, message_id="<first@x>")
    own = verified_endpoint(w.db, w.y, "reply.client-y.example")
    email = receive(w, own, from_email="nobody@example.com", in_reply_to="<first@x>")
    assert (email.match_status, email.client_id) == ("unmatched", w.y.id)


def test_unique_sender_email_matches(w):
    w.acc_north.email = " Jane.Doe@Example.com "
    w.db.commit()
    email = receive(w, from_email="JANE.DOE@example.com")
    assert (email.match_status, email.match_method, email.client_id) == ("matched", "sender", w.x.id)


def test_email_on_two_accounts_is_unmatched_with_candidates(w):
    w.acc_south.email = w.acc_north.email
    w.db.commit()
    email = receive(w, from_email=w.acc_north.email)
    assert (email.match_status, email.client_id) == ("unmatched", w.x.id)
    assert email.candidate_account_ids == [w.acc_north.id, w.acc_south.id]
    assert email.text == "I already paid this."
    assert w.db.query(Conversation).count() == 0


def test_candidates_of_two_clients_belong_to_nobody_yet(w):
    w.acc_y.email = w.acc_north.email
    w.db.commit()
    email = receive(w, from_email=w.acc_north.email)
    assert email.client_id is None and len(email.candidate_account_ids) == 2


def test_client_endpoint_never_matches_other_client(w):
    own = verified_endpoint(w.db, w.y, "reply.client-y.example")
    email = receive(w, own, from_email=w.acc_north.email)
    assert (email.match_status, email.client_id) == ("unmatched", w.y.id)
    assert email.candidate_account_ids == []


def test_unknown_sender_is_unmatched(w):
    email = receive(w, from_email="nobody@example.com")
    assert (email.match_status, email.client_id) == ("unmatched", None)


def test_token_with_different_sender_attached_and_flagged(w):
    email = receive(w, to=address(w, w.acc_north), from_email="partner@example.com")
    assert email.match_status == "matched"
    conversation = w.db.get(Conversation, email.conversation_id)
    assert w.db.query(Message).one().sender_differs is True
    assert conversation.ack_status == "not_applicable"
    assert conversation.customer_email == w.acc_north.email  # answers never go to the stranger


def test_deleted_account_token_is_unmatched(w):
    to = address(w, w.acc_north)
    from app.modules.payflow.services.client_service import PayflowClientService

    PayflowClientService(w.db)._purge_account(w.acc_north)
    w.db.commit()
    assert receive(w, to=to, from_email="x@example.com").match_status == "unmatched"
    assert w.db.query(InboundEmail).count() == 1
