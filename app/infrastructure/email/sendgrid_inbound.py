"""SendGrid Inbound Parse: which hostname posts incoming email to which URL, and its signature."""

from __future__ import annotations

import httpx

BASE = "https://api.sendgrid.com/v3/user/webhooks"


class SendGridInboundError(Exception):
    """``status`` is SendGrid's answer, or None when it could not be reached."""

    def __init__(self, status: int | None, text: str = ""):
        super().__init__(f"sendgrid_inbound_{status}: {text[:300]}")
        self.status = status


class HostnameInUse(Exception):
    """The hostname already delivers somewhere else; it is never overwritten."""


def _client(api_key: str) -> httpx.Client:
    return httpx.Client(
        base_url=BASE, headers={"Authorization": f"Bearer {api_key.strip()}"}, timeout=20.0
    )


def _call(
    api_key: str, method: str, path: str, json: dict | None = None, *, allow: tuple[int, ...] = ()
) -> httpx.Response:
    try:
        with _client(api_key) as client:
            response = client.request(method, path, json=json)
    except httpx.HTTPError as exc:
        raise SendGridInboundError(None, str(exc)) from exc
    if response.is_success or response.status_code in allow:
        return response
    raise SendGridInboundError(response.status_code, response.text)


def create_parse_setting(api_key: str, *, hostname: str, url: str) -> None:
    """Deliver the hostname's email to ``url`` as the full original message."""
    existing = _call(api_key, "GET", f"/parse/settings/{hostname}", allow=(404,))
    if existing.status_code == 404:
        _call(
            api_key,
            "POST",
            "/parse/settings",
            {"hostname": hostname, "url": url, "spam_check": False, "send_raw": True},
        )
    elif existing.json().get("url") != url:
        raise HostnameInUse(hostname)
    elif not existing.json().get("send_raw"):
        _call(api_key, "PATCH", f"/parse/settings/{hostname}", {"send_raw": True})


def create_signature_policy(api_key: str, *, name: str) -> tuple[str, str]:
    """(policy id, public key) of a new signature SendGrid puts on every delivery."""
    body = _call(
        api_key, "POST", "/security/policies", {"name": name, "signature": {"enabled": True}}
    ).json()
    policy = body.get("policy") or body
    public_key = (policy.get("signature") or {}).get("public_key")
    if not policy.get("id") or not public_key:
        raise SendGridInboundError(None, "no public key in the answer")
    return str(policy["id"]), str(public_key)


def attach_policy(api_key: str, *, hostname: str, policy_id: str) -> None:
    _call(api_key, "PATCH", f"/parse/settings/{hostname}", {"security_policy": policy_id})
