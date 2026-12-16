"""Shared fixtures for the customer-replies tests. All names and addresses are made up."""

from __future__ import annotations

import json
import os
from types import SimpleNamespace

import httpx
import pytest

from app.core.security import hash_password
from app.infrastructure.database.models import (
    OrganizationModel,
    PayflowAccountModel,
    PayflowClientModel,
    PayflowPortfolioModel,
    PayflowRoleModel,
    PayflowUserClientAssignmentModel,
    PayflowUserMembershipModel,
    ProductModel,
    RoleModel,
    UserModel,
    UserProductModel,
)
from app.infrastructure.database.seeder import DatabaseSeeder
from app.shared.enums import PersonStatus, PlatformRole

PASSWORD = "Replies@12345"


def auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def seed_roles(db) -> None:
    seeder = DatabaseSeeder()
    created = seeder._seed_payflow_permissions(db)
    seeder._seed_payflow_roles(db, created)
    db.commit()


def role_id(db, code: str) -> int:
    return db.query(PayflowRoleModel).filter(PayflowRoleModel.code == code).one().id


def make_account(db, client, portfolio, reference: str, **extra) -> PayflowAccountModel:
    values = {
        "client_id": client.id,
        "portfolio_id": portfolio.id if portfolio else None,
        "customer_name": f"Customer {reference}",
        "account_reference": reference,
        "case_reference": f"CASE-{reference}",
        "outstanding_balance": 500.0,
        "original_balance": 500.0,
        "email": f"{reference.lower()}@example.com",
        "email_consent": True,
        "collection_status": "Active",
        "country_code": "CA",
        "province_state": "ON",
        **extra,
    }
    row = PayflowAccountModel(**values)
    db.add(row)
    db.commit()
    return row


def make_user(db, email: str, role_code: str, clients=(), name: str | None = None) -> UserModel:
    org = db.query(OrganizationModel).first()
    role = db.query(RoleModel).filter_by(code=PlatformRole.PLATFORM_USER.value).one()
    user = UserModel(
        full_name=name or email.split("@")[0].title(),
        email=email,
        password_hash=hash_password(PASSWORD),
        organization_id=org.id,
        role_id=role.id,
        status=PersonStatus.ACTIVE.value,
    )
    db.add(user)
    db.flush()
    payflow = db.query(ProductModel).filter_by(code="PAYFLOW").one()
    db.add(UserProductModel(user_id=user.id, product_id=payflow.id))
    membership = PayflowUserMembershipModel(
        user_id=user.id, payflow_role_id=role_id(db, role_code)
    )
    db.add(membership)
    db.flush()
    for item in clients:
        db.add(PayflowUserClientAssignmentModel(membership_id=membership.id, client_id=item.id))
    db.commit()
    return user


def login(client, user: UserModel) -> str:
    response = client.post("/auth/login", json={"email": user.email, "password": PASSWORD})
    assert response.status_code == 200, response.text
    return response.json()["access_token"]


@pytest.fixture()
def reply_world(db_session, tmp_path, monkeypatch):
    """CLIENT X (portfolios North and South) and CLIENT Y, one account in each place."""
    from app.core.config import settings

    monkeypatch.setattr(settings, "PRIVATE_STORAGE_DIR", str(tmp_path / "private"))
    db = db_session
    seed_roles(db)
    x = PayflowClientModel(code="client-x", name="CLIENT X", status="active", channel_email=True)
    y = PayflowClientModel(code="client-y", name="CLIENT Y", status="active", channel_email=True)
    db.add_all([x, y])
    db.flush()
    north = PayflowPortfolioModel(client_id=x.id, name="North", code="x-north")
    south = PayflowPortfolioModel(client_id=x.id, name="South", code="x-south")
    east = PayflowPortfolioModel(client_id=y.id, name="East", code="y-east")
    db.add_all([north, south, east])
    db.commit()
    return SimpleNamespace(
        db=db,
        x=x,
        y=y,
        north=north,
        south=south,
        east=east,
        acc_north=make_account(db, x, north, "XN-1"),
        acc_south=make_account(db, x, south, "XS-1"),
        acc_none=make_account(db, x, None, "X0-1"),
        acc_y=make_account(db, y, east, "YE-1"),
    )


def restrict(db, user: UserModel, client, portfolios) -> None:
    """Limit the user to these portfolios of the client."""
    from app.infrastructure.database.models import PayflowUserPortfolioAssignmentModel

    assignment = (
        db.query(PayflowUserClientAssignmentModel)
        .join(PayflowUserMembershipModel)
        .filter(
            PayflowUserMembershipModel.user_id == user.id,
            PayflowUserClientAssignmentModel.client_id == client.id,
        )
        .one()
    )
    assignment.portfolio_restricted = True
    for portfolio in portfolios:
        db.add(
            PayflowUserPortfolioAssignmentModel(
                assignment_id=assignment.id, portfolio_id=portfolio.id
            )
        )
    db.commit()


def grant_all(db, role_code: str) -> None:
    """Give a role every permission, so a refusal can only come from portfolio access."""
    from app.infrastructure.database.models import (
        PayflowPermissionModel,
        PayflowRolePermissionModel,
    )

    role = role_id(db, role_code)
    held = {
        r.permission_id
        for r in db.query(PayflowRolePermissionModel).filter_by(payflow_role_id=role)
    }
    for permission in db.query(PayflowPermissionModel).all():
        if permission.id not in held:
            db.add(PayflowRolePermissionModel(payflow_role_id=role, permission_id=permission.id))
    db.commit()


def add_case_data(db, account, label: str) -> SimpleNamespace:
    """One of everything PayFlow keeps per account. ``label`` is part of every text."""
    from datetime import date, datetime, timedelta, timezone
    from uuid import uuid4

    from app.infrastructure.database.models import (
        PayflowAdaptiveDecisionModel,
        PayflowCommunicationModel,
        PayflowComplianceOverrideModel,
        PayflowComplianceRuleModel,
        PayflowEmailUnsubscribeEventModel,
        PayflowHumanReviewModel,
        PayflowOperationalExceptionModel,
        PayflowPaymentLinkModel,
        PayflowPaymentPlanModel,
        PayflowPaymentTransactionModel,
        PayflowStrategyModel,
        PayflowWorkflowRunModel,
        PayflowWorkflowWorkerLogModel,
    )

    now = datetime.now(timezone.utc)
    own = {"client_id": account.client_id, "account_id": account.id}

    def add(row):
        db.add(row)
        db.flush()
        return row

    strategy = add(
        PayflowStrategyModel(
            code=f"wf-{label}",
            name=f"Workflow {label}",
            client_id=account.client_id,
            portfolio_id=account.portfolio_id,
            status="Active",
            steps=[],
        )
    )
    run = add(
        PayflowWorkflowRunModel(
            **own, strategy_id=strategy.id, portfolio_id=account.portfolio_id, started_at=now
        )
    )
    comm = add(
        PayflowCommunicationModel(
            **own,
            code=f"COM-{label}",
            channel="Email",
            purpose="Payment Reminder",
            status="Failed",
            subject=f"Subject {label}",
            subject_key=f"Subject {label}",
            recipient=account.email,
            sent_at=now,
            strategy_id=strategy.id,
        )
    )
    link = add(
        PayflowPaymentLinkModel(
            **own, token=f"tok-{label}", communication_id=comm.id, expires_at=now + timedelta(days=5)
        )
    )
    plan = add(
        PayflowPaymentPlanModel(
            **own,
            public_id=f"plan-{label}",
            payment_link_id=link.id,
            label=f"Plan {label}",
            installments_total=2,
            installment_amount=10,
            total_payable=20,
            start_date=date.today(),
        )
    )
    txn = add(
        PayflowPaymentTransactionModel(
            **own, public_id=f"txn-{label}", amount=100, option_type="Partial", completed_at=now
        )
    )
    review = add(
        PayflowHumanReviewModel(
            **own, code=f"HR-{label}", reason="Dispute", proposed_action="Send Email"
        )
    )
    exception = add(
        PayflowOperationalExceptionModel(
            **own, exception_type="Failed Delivery", reason=f"Bounced {label}", dedupe_key=uuid4().hex
        )
    )
    unsubscribe = add(
        PayflowEmailUnsubscribeEventModel(
            **own,
            action="unsubscribe",
            account_reference=account.account_reference,
            customer_name=account.customer_name,
        )
    )
    log = add(
        PayflowWorkflowWorkerLogModel(
            **own,
            portfolio_id=account.portfolio_id,
            event_type="step_done",
            message=f"Log {label}",
            run_id=run.id,
        )
    )
    decision = add(
        PayflowAdaptiveDecisionModel(
            run_id=run.id,
            account_id=account.id,
            strategy_id=strategy.id,
            action="wait",
            reason=f"Decision {label}",
            status="awaiting_approval",
        )
    )
    rule = add(
        PayflowComplianceRuleModel(
            code=f"CMP-{label}",
            name=f"Compliance {label}",
            category="Contact Limits",
            rule_type="JUR-02",
            enforcement="Mandatory",
            country="Canada",
            channel="Email",
            action="Block",
            status="Active",
            override_policy="Client Configurable",
            conditions=[],
            settings={},
        )
    )
    override = add(
        PayflowComplianceOverrideModel(
            **own, rule_id=rule.id, channel="Email", reason=f"Reason {label}", evidence="note"
        )
    )
    account.email_consent = False
    account.recovered_balance = 100
    db.commit()
    return SimpleNamespace(
        account=account,
        label=label,
        strategy=strategy.id,
        run=run.id,
        comm=comm.id,
        link=link.id,
        plan=plan.public_id,
        txn=txn.public_id,
        review=review.id,
        exception=exception.id,
        unsubscribe=unsubscribe.id,
        log=log.id,
        decision=decision.id,
        override=override.id,
        rule=rule.id,
    )


# --- Email in and out -------------------------------------------------------------------


def make_first_party(db, client, monkeypatch, domain: str | None = None):
    """The client's own SendGrid account with one verified From address."""
    from cryptography.fernet import Fernet

    from app.infrastructure.database.models import PayflowClientSenderIdentityModel
    from app.modules.payflow.services.email_provider_service import PayflowEmailProviderService

    if not os.environ.get("ENV_MASTER_KEY"):
        monkeypatch.setenv("ENV_MASTER_KEY", Fernet.generate_key().decode())
    domain = domain or f"{client.code}.example"
    client.client_type = "first_party"
    PayflowEmailProviderService(db).upsert(client.id, api_key="client-key")
    identity = PayflowClientSenderIdentityModel(
        client_id=client.id,
        email=f"collections@{domain}",
        display_name="Collections",
        domain=domain,
        is_primary=True,
        is_enabled=True,
        verification_status="verified",
    )
    db.add(identity)
    db.commit()
    return identity


def verified_endpoint(db, client, hostname: str, public_key: str | None = None):
    from datetime import datetime, timezone

    from app.infrastructure.database.models import PayflowInboundEndpointModel

    row = PayflowInboundEndpointModel(
        client_id=client.id if client else None,
        hostname=hostname,
        endpoint_key=f"key-{hostname}",
        public_key=public_key,
        status="verified",
        verified_at=datetime.now(timezone.utc),
    )
    db.add(row)
    db.commit()
    return row


class FakeSendGrid:
    """SendGrid's Inbound Parse settings API, in memory."""

    def __init__(self, monkeypatch):
        from app.infrastructure.email import sendgrid_inbound

        self.calls: list[tuple[str, str, str]] = []  # (api key, method, path)
        self.settings: dict[str, dict] = {}
        self.known_policies: set[str] = set()
        self.policies = 0
        self.refuse: int | None = None
        monkeypatch.setattr(
            sendgrid_inbound,
            "_client",
            lambda key: httpx.Client(
                base_url=sendgrid_inbound.BASE,
                headers={"Authorization": f"Bearer {key}"},
                transport=httpx.MockTransport(self._answer),
            ),
        )

    def _answer(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/v3/user/webhooks/")
        key = request.headers["Authorization"].removeprefix("Bearer ")
        self.calls.append((key, request.method, path))
        if self.refuse:
            return httpx.Response(self.refuse, json={"errors": [{"message": "no"}]})
        body = json.loads(request.content or b"{}")
        if path == "security/policies":
            self.policies += 1
            policy = f"policy-{self.policies}"
            self.known_policies.add(policy)
            signature = {"public_key": f"public-key-{self.policies}"}
            return httpx.Response(201, json={"policy": {"id": policy, "signature": signature}})
        if path == "parse/settings":
            self.settings[body["hostname"]] = body
            return httpx.Response(201, json=body)
        setting = self.settings.get(path.removeprefix("parse/settings/"))
        if setting is None:
            return httpx.Response(404, json={"errors": [{"message": "not found"}]})
        if request.method == "PATCH":
            if body.get("security_policy", "") not in self.known_policies | {""}:
                return httpx.Response(400, json={"errors": [{"message": "unknown policy"}]})
            setting.update(body)
        return httpx.Response(200, json=setting)


class SentEmails(list):
    """Every email handed to SendGrid or SMTP: the arguments of the provider call."""

    fail = False
    error = "sendgrid_http_400: refused"


@pytest.fixture()
def sent_emails(monkeypatch):
    from app.infrastructure.email import collection_provider

    sent = SentEmails()

    def send(**kwargs):
        if sent.fail:
            return False, sent.error, None
        sent.append(kwargs)
        return True, None, f"provider-{len(sent)}"

    monkeypatch.setattr(collection_provider, "_send_via_sendgrid", send)
    monkeypatch.setattr(collection_provider, "_send_via_smtp", send)
    return sent


def make_email(
    text: str = "I already paid this.",
    *,
    from_email: str = "jane@example.com",
    to: str = "someone@reply.example",
    subject: str = "Re: Payment reminder",
    message_id: str | None = None,
    in_reply_to: str | None = None,
    headers: dict[str, str] | None = None,
    files=(),
) -> bytes:
    """A customer's email as the mail system sends it."""
    from email.message import EmailMessage
    from email.policy import SMTP
    from uuid import uuid4

    message = EmailMessage(policy=SMTP)
    message["From"] = f"Jane Doe <{from_email}>"
    message["To"] = to
    message["Subject"] = subject
    message["Message-ID"] = message_id or f"<{uuid4().hex}@mail.example>"
    if in_reply_to:
        message["In-Reply-To"] = in_reply_to
        message["References"] = in_reply_to
    for name, value in (headers or {}).items():
        message[name] = value
    message.set_content(text)
    for name, content in files:
        message.add_attachment(
            content, maintype="application", subtype="octet-stream", filename=name
        )
    return message.as_bytes()


class SigningKey:
    """SendGrid's signature on a webhook call."""

    def __init__(self):
        import base64

        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ec

        self._key = ec.generate_private_key(ec.SECP256R1())
        self.public = base64.b64encode(
            self._key.public_key().public_bytes(
                serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
            )
        ).decode()

    def headers(self, body: bytes) -> dict[str, str]:
        import base64

        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import ec

        signature = self._key.sign(b"1700000000" + body, ec.ECDSA(hashes.SHA256()))
        return {
            "X-Twilio-Email-Event-Webhook-Signature": base64.b64encode(signature).decode(),
            "X-Twilio-Email-Event-Webhook-Timestamp": "1700000000",
        }


def post_inbound(
    client,
    endpoint,
    email: bytes,
    *,
    to: list[str],
    key: SigningKey | None,
    envelope_from: str = "jane@example.com",
    field: str = "email",
    tamper: bool = False,
):
    """Deliver an email to the webhook the way SendGrid does (raw message on)."""
    envelope = json.dumps({"to": to, "from": envelope_from}).encode()
    body = b"".join(
        b'--xYzZY\r\nContent-Disposition: form-data; name="' + name + b'"\r\n\r\n' + value + b"\r\n"
        for name, value in ((b"envelope", envelope), (field.encode(), email), (b"SPF", b"pass"))
    )
    body += b"--xYzZY--\r\n"
    headers = key.headers(body) if key else {}
    if tamper:
        body = body.replace(b"pass", b"fail")
    return client.post(
        f"/webhooks/sendgrid/inbound/{endpoint.endpoint_key}",
        content=body,
        headers={"Content-Type": "multipart/form-data; boundary=xYzZY", **headers},
    )


def save_inbound(db, endpoint, email: bytes, *, to=None, envelope_from: str = "jane@example.com"):
    """An email as the webhook leaves it for the worker."""
    from app.infrastructure.database.models import PayflowInboundEmailModel
    from app.infrastructure.storage.private_files import save_private
    from app.modules.payflow.services.replies.parser import message_key

    row = PayflowInboundEmailModel(
        endpoint_id=endpoint.id,
        message_key=message_key(email),
        raw_path=save_private("inbound", email),
        envelope_to=[to or f"someone@{endpoint.hostname}"],
        envelope_from=envelope_from,
    )
    db.add(row)
    db.commit()
    return row


def receive(w, endpoint=None, *, to=None, text: str = "I already paid this.", **email):
    """A customer's email arrives (on PayFlow's hostname) and the worker handles it."""
    from app.modules.payflow.services.replies.inbound import process_inbound_email

    endpoint = endpoint or w.payflow
    row = save_inbound(w.db, endpoint, make_email(text, **email), to=to)
    process_inbound_email(w.db, row.id)
    w.db.expire_all()
    return row
