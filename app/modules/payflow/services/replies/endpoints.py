"""Reply domains: the hostnames on which PayFlow receives customers' answers."""

from __future__ import annotations

import base64
import logging
import secrets
import string
from datetime import datetime, timedelta, timezone

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.exceptions import NotFoundError
from app.infrastructure.database.models import (
    PayflowClientModel,
    PayflowClientSenderIdentityModel,
    PayflowInboundEndpointModel,
    PayflowReplyDomainAuditModel,
    UserModel,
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
_LABELS = {
    "set_up": "Reply domain set up",
    "settings_changed": "Reply domain settings changed",
    "setup_failed": "Reply domain setup failed",
    "test_started": "Reply domain test started",
    "verified": "Reply domain verified",
    "test_failed": "Reply domain test failed",
}
_TEST_ERRORS = {"mx_incorrect", "test_timed_out", "raw_message_missing"}
# Nothing was attempted: the request itself was wrong.
_NOT_ATTEMPTED = {"invalid_public_key", "third_party_client"}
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


def find_mx(hostname: str) -> list[str] | None:
    """The mail servers in DNS. None: DNS gave no clear answer."""
    import dns.resolver

    try:
        answers = dns.resolver.resolve(hostname, "MX", lifetime=5)
    except (dns.resolver.NXDOMAIN, dns.resolver.NoAnswer):
        return []
    except Exception:  # noqa: BLE001 - slow or broken DNS says nothing about the record
        return None
    return [str(a.exchange).rstrip(".").lower() for a in answers]


def webhook_url(endpoint: PayflowInboundEndpointModel) -> str:
    base = settings.PUBLIC_API_BASE.strip().rstrip("/")
    return f"{base}/webhooks/sendgrid/inbound/{endpoint.endpoint_key}"


def _failed_stage(row: PayflowInboundEndpointModel) -> str | None:
    if row.status != "failed":
        return None
    return "test" if (row.last_error_code or "mx_incorrect") in _TEST_ERRORS else "setup"


class InboundEndpointService:
    """``client_id`` None is PayFlow's own hostname (``INBOUND_REPLY_DOMAIN``)."""

    def __init__(self, db: Session):
        self.db = db

    def get(self, client_id: int | None) -> PayflowInboundEndpointModel | None:
        """The one set up last."""
        Endpoint = PayflowInboundEndpointModel
        query = self.db.query(Endpoint).filter_by(client_id=client_id)
        if client_id is None:
            query = query.filter_by(hostname=settings.INBOUND_REPLY_DOMAIN.strip().lower())
        return query.order_by(
            func.coalesce(Endpoint.setup_at, Endpoint.created_at).desc(), Endpoint.id.desc()
        ).first()

    def _working(self, client_id: int | None) -> PayflowInboundEndpointModel | None:
        """The one verified last. A later setup or test that fails does not change it."""
        Endpoint = PayflowInboundEndpointModel
        query = self.db.query(Endpoint).filter_by(client_id=client_id)
        if client_id is None:
            query = query.filter_by(hostname=settings.INBOUND_REPLY_DOMAIN.strip().lower())
        return (
            query.filter(Endpoint.verified_at.is_not(None))
            .order_by(Endpoint.verified_at.desc(), Endpoint.id.desc())
            .first()
        )

    def host_for(self, client: PayflowClientModel | None) -> PayflowInboundEndpointModel | None:
        """Where answers to this client's emails go: its own hostname once verified, else PayFlow's."""
        own = None
        if client is not None and not _is_third_party(client):
            own = self._working(client.id)
        return own or self._working(None)

    def setup(
        self,
        client_id: int | None,
        *,
        public_key: str | None = None,
        user: UserModel | None = None,
    ) -> PayflowInboundEndpointModel:
        try:
            return self._setup(client_id, public_key, user)
        except ReplyError as exc:
            if exc.code not in _NOT_ATTEMPTED:
                self._setup_failed(client_id, exc, user)
            raise

    def _setup_failed(
        self, client_id: int | None, exc: ReplyError, user: UserModel | None
    ) -> None:
        """Shown on the settings screen until the next attempt."""
        self.db.rollback()
        try:
            hostname = self._hostname(client_id)
        except ReplyError:
            hostname = None
        row = self.get(client_id)
        if row is not None and row.hostname == hostname:
            row.status, row.last_error, row.last_error_code = "failed", exc.message, exc.code
        self._record(client_id, hostname, "setup_failed", user=user, reason=exc.code)
        self.db.commit()

    def _record(
        self,
        client_id: int | None,
        hostname: str | None,
        action: str,
        *,
        user: UserModel | None = None,
        reason: str | None = None,
    ) -> None:
        """No user means PayFlow itself."""
        self.db.add(
            PayflowReplyDomainAuditModel(
                client_id=client_id,
                hostname=hostname,
                action=action,
                actor_user_id=user.id if user else None,
                actor_name=user.full_name if user else None,
                reason=reason,
                created_at=datetime.now(timezone.utc),
            )
        )

    def history(self, client_id: int | None) -> list[dict]:
        Audit = PayflowReplyDomainAuditModel
        rows = self.db.query(Audit).filter_by(client_id=client_id).order_by(Audit.id.desc())
        return [
            {
                "action": r.action,
                "label": _LABELS.get(r.action, r.action),
                "hostname": r.hostname,
                "actor": r.actor_name or "PayFlow",
                "at": r.created_at,
                "reason": r.reason,
            }
            for r in rows.limit(200)
        ]

    def _setup(
        self, client_id: int | None, public_key: str | None, user: UserModel | None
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
        row = self.db.query(PayflowInboundEndpointModel).filter_by(hostname=hostname).first()
        if row is not None and row.client_id != client_id:
            raise self._in_use(hostname)
        shown = self.get(client_id)
        if row is None:
            row = PayflowInboundEndpointModel(
                client_id=client_id, hostname=hostname, endpoint_key=random_token(40)
            )
            self.db.add(row)
        elif row is not shown and row is not self._working(client_id):
            # Back to an earlier domain: its DNS record may be gone by now.
            row.status, row.verified_at = "dns_pending", None
        if shown is not None and shown is not row:
            # A late test email of the other domain must not switch back to it.
            shown.verify_code = None
            if shown.status == "testing":
                shown.status = "verified" if shown.verified_at else "dns_pending"
        row.setup_at = datetime.now(timezone.utc)
        # Saved before SendGrid is called: a retry must use the same URL.
        self.db.commit()
        old_key, proven = row.public_key, row.verified_at is not None
        if public_key:
            row.public_key = public_key
            if public_key != old_key:
                row.provider_policy_id = None
        else:
            self._configure_sendgrid(row)
        changed = bool(old_key) and row.public_key != old_key
        if changed:
            # A test has to prove the new key. Until then the old one must keep working.
            row.status = "dns_pending"
            if proven and not row.previous_public_key:
                row.previous_public_key = old_key
        elif row.status == "failed":
            row.status = "dns_pending"
        row.last_error = row.last_error_code = None
        self._record(client_id, hostname, "settings_changed" if changed else "set_up", user=user)
        self.db.commit()
        return row

    def start_test(
        self, client_id: int | None, *, user: UserModel | None = None
    ) -> PayflowInboundEndpointModel:
        """Send an email to the hostname. When it comes back, DNS, SendGrid and we all work."""
        row = self.get(client_id)
        if row is None or (_failed_stage(row) == "setup" and not row.public_key):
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
            self._record(
                client_id, row.hostname, "test_failed", user=user, reason="test_email_failed"
            )
            self.db.commit()
            raise ReplyError(
                "test_email_failed",
                "The test email could not be sent. Please try again.",
                status_code=502,
            )
        row.verify_code, row.status = code, "testing"
        row.last_error = row.last_error_code = None
        row.test_started_at = datetime.now(timezone.utc)
        self._record(client_id, row.hostname, "test_started", user=user)
        self.db.commit()
        return row

    def complete_test(
        self, endpoint: PayflowInboundEndpointModel, code: str, *, signed_with: str | None = None
    ) -> bool:
        """The test email came back. Arriving late still proves that everything works."""
        if not endpoint.verify_code or not secrets.compare_digest(endpoint.verify_code, code):
            return False
        now = datetime.now(timezone.utc)
        endpoint.status, endpoint.verify_code = "verified", None
        endpoint.last_error = endpoint.last_error_code = None
        endpoint.verified_at = endpoint.last_test_at = now
        if signed_with and signed_with == (endpoint.public_key or "").strip():
            endpoint.previous_public_key = None  # the new key is proven
        self._record(endpoint.client_id, endpoint.hostname, "verified")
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
            if row.last_error is None:  # otherwise it arrived, but could not be used
                row.last_error_code, row.last_error = self._why_no_test_email(row.hostname)
            self._record(
                row.client_id, row.hostname, "test_failed", reason=row.last_error_code
            )
        self.db.commit()
        return len(rows)

    @staticmethod
    def _why_no_test_email(hostname: str) -> tuple[str, str]:
        record = f"MX {hostname} -> {MX_VALUE}, priority 10"
        found = find_mx(hostname)
        if found is not None and MX_VALUE not in found:
            return "mx_incorrect", (
                f"The MX record is missing or points to another mail server. Add this DNS record: "
                f"{record}."
            )
        return "test_timed_out", (
            f"The test email did not arrive within {TEST_MINUTES} minutes. DNS changes can take "
            f"longer. Check that this DNS record exists: {record}. Then test again."
        )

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
            "error_code": row.last_error_code if row else None,
            "failed_stage": _failed_stage(row) if row else None,
            "test_started_at": row.test_started_at if row and status == "testing" else None,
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
