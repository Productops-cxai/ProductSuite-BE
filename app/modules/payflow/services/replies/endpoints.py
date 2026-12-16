"""Reply domains: the hostnames on which PayFlow receives customers' answers."""

from __future__ import annotations

import base64
import logging
import secrets
import string
from datetime import datetime, timedelta, timezone

from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.exceptions import NotFoundError
from app.infrastructure.database.models import (
    PayflowClientModel,
    PayflowClientSenderIdentityModel,
    PayflowInboundEndpointModel,
)
from app.infrastructure.email import sendgrid_inbound
from app.infrastructure.email.collection_provider import send_collection_email, sendgrid_configured
from app.modules.payflow.reply_schemas import ReplyError
from app.modules.payflow.services.email_provider_service import PayflowEmailProviderService
from app.modules.payflow.services.sender_identity_service import _is_third_party

logger = logging.getLogger("app.payflow.replies.endpoints")

MX_VALUE = "mx.sendgrid.net"
TEST_MINUTES = 15
MX_WARNING = (
    "Add this MX record on the reply subdomain only. "
    "On the main domain it would stop the company's normal email."
)
_ALPHABET = string.ascii_lowercase + string.digits


def random_token(length: int) -> str:
    """Lower case only: mail systems may change the case of an address."""
    return "".join(secrets.choice(_ALPHABET) for _ in range(length))


def _is_public_key(value: str) -> bool:
    from cryptography.hazmat.primitives.asymmetric.ec import EllipticCurvePublicKey
    from cryptography.hazmat.primitives.serialization import load_der_public_key, load_pem_public_key

    try:
        if "BEGIN PUBLIC KEY" in value:
            key = load_pem_public_key(value.encode())
        else:
            key = load_der_public_key(base64.b64decode(value, validate=True))
    except Exception:  # noqa: BLE001 - anything else is not a key
        return False
    return isinstance(key, EllipticCurvePublicKey)


def webhook_url(endpoint: PayflowInboundEndpointModel) -> str:
    base = settings.PUBLIC_API_BASE.strip().rstrip("/")
    return f"{base}/webhooks/sendgrid/inbound/{endpoint.endpoint_key}"


class InboundEndpointService:
    """``client_id`` None is PayFlow's own hostname (``INBOUND_REPLY_DOMAIN``)."""

    def __init__(self, db: Session):
        self.db = db

    def get(self, client_id: int | None) -> PayflowInboundEndpointModel | None:
        query = self.db.query(PayflowInboundEndpointModel)
        if client_id is None:
            hostname = settings.INBOUND_REPLY_DOMAIN.strip().lower()
            return query.filter_by(client_id=None, hostname=hostname).first()
        return query.filter_by(client_id=client_id).first()

    def host_for(self, client: PayflowClientModel | None) -> PayflowInboundEndpointModel | None:
        """Where answers to this client's emails go: its own hostname once verified, else PayFlow's."""
        own = None
        if client is not None and not _is_third_party(client):
            own = self.get(client.id)
        for endpoint in (own, self.get(None)):
            if endpoint is not None and endpoint.status == "verified":
                return endpoint
        return None

    def setup(
        self, client_id: int | None, *, public_key: str | None = None
    ) -> PayflowInboundEndpointModel:
        """Make SendGrid deliver the hostname here. Safe to repeat.

        ``public_key``: the setting was made by hand in SendGrid, so only its key is saved.
        """
        public_key = (public_key or "").strip()
        if public_key and not _is_public_key(public_key):
            raise ReplyError(
                "invalid_public_key",
                "This is not a SendGrid public key. Copy it from the signature policy in SendGrid.",
            )
        hostname = self._hostname(client_id)
        if not settings.PUBLIC_API_BASE.strip():
            raise ReplyError(
                "public_api_base_missing", "PayFlow's public API address is not configured."
            )
        row = self.get(client_id)
        taken = self.db.query(PayflowInboundEndpointModel).filter_by(hostname=hostname).first()
        if taken is not None and (row is None or taken.id != row.id):
            raise self._in_use(hostname)
        if row is None:
            row = PayflowInboundEndpointModel(
                client_id=client_id, hostname=hostname, endpoint_key=random_token(40)
            )
            self.db.add(row)
        elif row.hostname != hostname:
            row.hostname, row.status, row.verified_at = hostname, "dns_pending", None
        # Saved before SendGrid is called: a retry must use the same URL.
        self.db.commit()
        old_key = row.public_key
        if public_key:
            row.public_key = public_key
            if public_key != old_key:
                row.provider_policy_id = None
        else:
            self._configure_sendgrid(row)
        if old_key and row.public_key != old_key:
            # Deliveries signed with the other key are refused, so a test has to prove this one.
            row.status, row.verified_at = "dns_pending", None
        row.last_error = None
        self.db.commit()
        return row

    def start_test(self, client_id: int | None) -> PayflowInboundEndpointModel:
        """Send an email to the hostname. When it comes back, DNS, SendGrid and we all work."""
        row = self.get(client_id)
        if row is None:
            raise ReplyError("reply_domain_not_set_up", "Set up the reply domain first.")
        if not sendgrid_configured():
            raise ReplyError("email_not_configured", "PayFlow's own SendGrid is not configured.")
        code = random_token(26)
        log = send_collection_email(
            self.db,
            to_email=f"verify-{code}@{row.hostname}",
            subject="PayFlow reply domain test",
            body="This email checks that replies reach PayFlow. No action is needed.",
            email_type="reply_domain_test",
            commit=False,
        )
        if log.status != "sent":
            self.db.rollback()
            raise ReplyError(
                "test_email_failed",
                "The test email could not be sent. Please try again.",
                status_code=502,
            )
        row.verify_code, row.status, row.last_error = code, "testing", None
        row.test_started_at = datetime.now(timezone.utc)
        self.db.commit()
        return row

    def complete_test(self, endpoint: PayflowInboundEndpointModel, code: str) -> bool:
        """The test email came back. Arriving late still proves that everything works."""
        if not endpoint.verify_code or not secrets.compare_digest(endpoint.verify_code, code):
            return False
        now = datetime.now(timezone.utc)
        endpoint.status, endpoint.verify_code, endpoint.last_error = "verified", None, None
        endpoint.verified_at = endpoint.last_test_at = now
        self.db.commit()
        return True

    def expire_tests(self) -> int:
        now = datetime.now(timezone.utc)
        rows = (
            self.db.query(PayflowInboundEndpointModel)
            .filter(
                PayflowInboundEndpointModel.status == "testing",
                PayflowInboundEndpointModel.test_started_at < now - timedelta(minutes=TEST_MINUTES),
            )
            .all()
        )
        for row in rows:
            row.status, row.last_test_at = "failed", now
            row.last_error = (
                f"The test email did not arrive within {TEST_MINUTES} minutes. Check that this DNS "
                f"record exists: MX {row.hostname} -> {MX_VALUE}, priority 10."
            )
        self.db.commit()
        return len(rows)

    def view(self, client_id: int | None) -> dict:
        """What the settings screen shows. Never the webhook key, test code or signature key."""
        row = self.get(client_id)
        client = self.db.get(PayflowClientModel, client_id) if client_id is not None else None
        status, hostname = "not_set_up", None
        if row is not None:
            status, hostname = row.status, row.hostname
        if client is not None and _is_third_party(client):
            status, hostname = "not_applicable", None
        elif row is None:
            try:
                hostname = self._hostname(client_id)
            except ReplyError:
                pass  # no verified sending domain yet: nothing to show
        active = self.host_for(client)
        return {
            "hostname": hostname,
            "status": status,
            "mx": {"host": hostname, "value": MX_VALUE, "priority": 10} if hostname else None,
            "warning": MX_WARNING,
            "last_error": row.last_error if row else None,
            "verified_at": row.verified_at if row else None,
            "active_hostname": active.hostname if active else None,
        }

    # ------------------------------------------------------------------

    def _hostname(self, client_id: int | None) -> str:
        if client_id is None:
            hostname = settings.INBOUND_REPLY_DOMAIN.strip().lower()
            if not hostname:
                raise ReplyError(
                    "reply_domain_missing", "INBOUND_REPLY_DOMAIN is not set on this server."
                )
            return hostname
        client = self.db.get(PayflowClientModel, client_id)
        if client is None:
            raise NotFoundError("Client not found")
        if _is_third_party(client):
            raise ReplyError(
                "third_party_client", "Third Party clients use PayFlow's own reply domain."
            )
        primary = (
            self.db.query(PayflowClientSenderIdentityModel)
            .filter_by(client_id=client_id, is_primary=True, verification_status="verified")
            .first()
        )
        if primary is None:
            raise ReplyError(
                "sending_domain_not_verified",
                "Verify the domain of the client's primary From address first.",
            )
        return f"reply.{primary.domain.strip().lower()}"

    def _api_key(self, client_id: int | None) -> str:
        if client_id is None:
            key = settings.SENDGRID_API_KEY.strip()
        else:
            key = PayflowEmailProviderService(self.db).decrypt_api_key(client_id)
        if not key:
            raise ReplyError("sendgrid_not_connected", "Connect SendGrid first.")
        return key

    def _configure_sendgrid(self, row: PayflowInboundEndpointModel) -> None:
        key = self._api_key(row.client_id)
        try:
            sendgrid_inbound.create_parse_setting(
                key, hostname=row.hostname, url=webhook_url(row)
            )
            if not self._reuse_policy(key, row):
                policy_id, public_key = sendgrid_inbound.create_signature_policy(
                    key, name=f"PayFlow replies {row.hostname}"
                )
                sendgrid_inbound.attach_policy(key, hostname=row.hostname, policy_id=policy_id)
                row.provider_policy_id, row.public_key = policy_id, public_key
        except sendgrid_inbound.HostnameInUse as exc:
            raise self._in_use(row.hostname) from exc
        except sendgrid_inbound.SendGridInboundError as exc:
            logger.warning("reply domain setup failed endpoint=%s: %s", row.id, exc)
            if exc.status in (401, 403):
                raise ReplyError(
                    "sendgrid_permission_missing",
                    "This SendGrid API key may not manage Inbound Parse. Allow it for the key, or "
                    "create the setting by hand in SendGrid and paste its signature public key.",
                    errors=[
                        {
                            "field": "public_key",
                            "code": "manual_setup",
                            "message": f"Hostname {row.hostname}, raw message on, "
                            f"signature on, URL {webhook_url(row)}",
                        }
                    ],
                ) from exc
            raise ReplyError(
                "sendgrid_unavailable",
                "SendGrid did not accept the setup. Please try again.",
                status_code=502,
            ) from exc

    @staticmethod
    def _reuse_policy(key: str, row: PayflowInboundEndpointModel) -> bool:
        """The saved signature, unless it belongs to a SendGrid account no longer used."""
        if not row.provider_policy_id or not row.public_key:
            return False
        try:
            sendgrid_inbound.attach_policy(
                key, hostname=row.hostname, policy_id=row.provider_policy_id
            )
            return True
        except sendgrid_inbound.SendGridInboundError as exc:
            if exc.status in (400, 404, 422):
                return False
            raise

    @staticmethod
    def _in_use(hostname: str) -> ReplyError:
        return ReplyError(
            "hostname_in_use",
            f"{hostname} already receives email for something else. Nothing was changed.",
            status_code=409,
        )
