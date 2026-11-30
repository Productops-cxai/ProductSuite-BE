# Email Unsubscribe Option — Backend API (for Frontend)

All paths start with `/payflow`. Session cookie auth for staff endpoints; public preference endpoints need **no JWT**.

This doc covers **backend only**. FE should implement the customer preference page, staff list, and case detail reason display against these contracts. Do not rely on any FE branch — build from this API.

---

## Product behaviour (short)

1. Governance rule **Allow Unsubscribe Option** (`code: allow-unsubscribe-option`, action `Include Unsubscribe Option`).
2. **Default off:** collection emails do **not** include an unsubscribe footer.
3. Only when the system rule is **Active** and the client has **selected** it under AI & Governance do collection emails get the unsubscribe link (and List-Unsubscribe header).
4. When that rule applies to the account’s client, the public preference page **shows** reason options + optional comment. Reasons are **never required** — customer can confirm unsubscribe with zero reasons.
5. Selecting any of `already_paid` | `wrong_person` | `dispute` | `attorney` sets `review_required: true` on the event for Ops visibility. Opt-out is **immediate** (no delay); Human Review queue is **not** used.
6. Unsubscribes are stored and listed for staff; `email_consent = false` still blocks further email (existing behaviour).

Compliance category rename (already on BE): **Consent & Opt-Out** → **Unsubscribe Option** (legacy DB rows are renamed on sample seed).

---

## Reason catalog (fixed codes)

Use these `code` values when posting reasons. Labels are also returned by the API as `reason_options`.

| code | label | Review Required? |
|------|--------|------------------|
| `too_many` | Too many emails / contacting too often | No |
| `prefer_other_channel` | Prefer a different channel (SMS, phone, or mail) | No |
| `already_paid` | Already paid or arranged a payment plan | **Yes** |
| `wrong_person` | Not the right person / wrong contact details | **Yes** |
| `dispute` | Dispute this debt / do not believe I owe this | **Yes** |
| `attorney` | Working with an attorney or another agency | **Yes** |
| `not_helpful` | Emails are not helpful or not relevant | No |
| `prefer_no_email` | Prefer not to receive collection emails | No |
| `other` | Other | No |

Comment is always optional (including when `other` is selected).

---

## Public endpoints (customer — no auth)

### 1. `GET /public/email-preferences/{token}`

Resolve the preference page.

**Response** (`PayflowEmailPreferencePublic`):

```json
{
  "account_reference": "ACC-123",
  "brand_name": "Acme Collections",
  "email_masked": "j***e@example.com",
  "subscribed": true,
  "email_consent": true,
  "unsubscribe_option_enabled": true,
  "collect_reasons": true,
  "reason_options": [
    { "code": "too_many", "label": "Too many emails / contacting too often" }
  ],
  "last_unsubscribe": null
}
```

| Field | Meaning for FE |
|-------|----------------|
| `subscribed` | `true` if customer still receives collection email (`email_consent is not false`) |
| `collect_reasons` | If `true`, **show** reason checklist + optional comment (do **not** block unsubscribe if empty) |
| `unsubscribe_option_enabled` | Same idea as rule applied for this account’s client |
| `reason_options` | Checklist options when collecting reasons; empty array when not |
| `last_unsubscribe` | Present when already unsubscribed and an event was recorded |

`last_unsubscribe` shape:

```json
{
  "id": 12,
  "reasons": ["already_paid", "other"],
  "reason_labels": ["Already paid or arranged a payment plan", "Other"],
  "comment": "Please only call me",
  "source": "preference_page",
  "review_required": true,
  "unsubscribed_at": "2026-11-12T17:00:00+00:00",
  "from_email": "collections@acme.com",
  "sender_email": "collections@acme.com",
  "sender_identity_id": 4,
  "communication_id": 881
}
```

`source` values: `preference_page` | `one_click` | `staff` | `provider`.

---

### 2. `POST /public/email-preferences/{token}/unsubscribe`

Unsubscribe. **Body is optional** so List-Unsubscribe one-click / legacy clients keep working.

**JSON body** (preference page):

```json
{
  "reasons": ["already_paid"],
  "comment": "Optional always",
  "source": "preference_page"
}
```

| When | Body | Validation |
|------|------|------------|
| Preference page + `collect_reasons` | JSON with optional `reasons` / `comment` | Empty reasons OK; unknown codes rejected |
| Preference page + no collect | JSON optional / empty reasons OK | Sets `email_consent = false`, still records an event |
| One-click / form POST | No JSON (form body) | Treated as `source: one_click`; no reason required |

**Response:** same shape as GET resolve (with `subscribed: false` and `last_unsubscribe` filled, including `review_required`).

Suggested FE route: `/email-preferences/:token` (public, outside PayFlow shell).

---

### 3. `POST /public/email-preferences/{token}/resubscribe`

No body. Sets `email_consent = true`. Response same public shape (`subscribed: true`).

---

## Staff endpoints (session auth)

### 4. `POST /accounts/{account_id}/email-consent/update`

Existing endpoint — **additive** optional fields. Still requires send-communications (or ops admin).

```json
{
  "email_consent": false,
  "reasons": ["prefer_no_email"],
  "comment": "Customer asked on call"
}
```

- `email_consent` (required bool) — unchanged
- `reasons` / `comment` — optional; recorded only when flipping **to** unsubscribed
- Staff-selected review reasons also set `review_required` on the event

Returns the account object (existing shape).

---

### 5. `GET /accounts/{account_id}/email-unsubscribe`

Latest unsubscribe event for a case (for case detail).

Needs `view_communications` for that client (or ops admin).

```json
{
  "account_id": 15,
  "last_unsubscribe": {
    "id": 12,
    "reasons": ["dispute"],
    "reason_labels": ["Dispute this debt / do not believe I owe this"],
    "comment": null,
    "source": "preference_page",
    "review_required": true,
    "unsubscribed_at": "2026-11-12T17:00:00+00:00"
  }
}
```

`last_unsubscribe` may be `null`.

---

### 6. `GET /email-unsubscribes`

Staff list: **latest event per account** that currently has `email_consent = false`.

Query (all optional):

| Param | Notes |
|-------|--------|
| `client_id` | Filter by client |
| `search` | Name / account reference / email / client name |
| `date_from` | ISO datetime |
| `date_to` | ISO datetime |
| `review_required` | `true` / `false` — filter Ops review flag |
| `limit` | Default 50, max 200 |
| `offset` | Default 0 |

Needs `view_communications` (scoped to visible clients).

```json
{
  "items": [
    {
      "event_id": 12,
      "account_id": 15,
      "client_id": 3,
      "client_name": "Acme",
      "account_reference": "ACC-123",
      "customer_name": "Jane Doe",
      "email_masked": "j***e@example.com",
      "outstanding_balance": 450.0,
      "reasons": ["dispute"],
      "reason_labels": ["Dispute this debt / do not believe I owe this"],
      "comment": null,
      "source": "preference_page",
      "review_required": true,
      "unsubscribed_at": "2026-11-12T17:00:00+00:00",
      "from_email": "collections@acme.com",
      "sender_email": "collections@acme.com",
      "sender_identity_id": 4,
      "communication_id": 881
    }
  ],
  "total": 1,
  "limit": 50,
  "offset": 0,
  "reason_options": [ { "code": "too_many", "label": "..." } ],
  "review_reason_codes": ["already_paid", "attorney", "dispute", "wrong_person"]
}
```

| Field | Meaning for FE |
|-------|----------------|
| `from_email` / `sender_email` | From on the originating collection email when known (same value; both returned for older FE helpers) |
| `sender_identity_id` | Optional identity id used on that send |
| `communication_id` | Optional originating communication |
| `source` | `preference_page` \| `one_click` \| `staff` \| `provider` (SendGrid spam/unsub that forced global stop) |

New events store From on `payflow_email_unsubscribe_events`. Legacy rows may fill From via best-effort latest email communication for the account.

Suggested FE route: `/payflow/email-unsubscribes` (permission: `view_communications`). Nav label suggestion: **Email Unsubscribes** (near Communications).

**Related (multi-From failover):** case active override is **not** this list — use `GET /payflow/accounts/{account_id}/sender-override`. See [SENDGRID_DNS_MULTI_EMAIL_WORK_BREAKDOWN.md](./SENDGRID_DNS_MULTI_EMAIL_WORK_BREAKDOWN.md) BE-2 / BE-14.

---

## What FE should build

| Screen | Behaviour |
|--------|-----------|
| Public `/email-preferences/:token` | Resolve → if subscribed and `collect_reasons`, show optional checklist + comment → POST unsubscribe with `source: "preference_page"` (empty reasons OK) → if unsubscribed, show resubscribe |
| Staff list `/payflow/email-unsubscribes` | Table from `GET /email-unsubscribes` (client / search / date / **review** filters) → show **Original From** (`from_email`) → Review Required badge → link to case |
| Case detail | If `email_consent === false`, call `GET .../email-unsubscribe` and show reason labels + comment + Review Required badge when flagged. For From failover (consent may still be true), call `GET .../sender-override` |
| Ops “Mark unsubscribed” | Existing consent toggle; optionally pass `reasons` / `comment` |

---

## What BE already does (no FE work)

- Attaches / omits unsubscribe footer + List-Unsubscribe on **collection** send only when the client has Allow Unsubscribe Option applied (default omitted).
- One-click List-Unsubscribe hits the same public unsubscribe URL (form POST).
- Sets `account.email_consent = false` and records `payflow_email_unsubscribe_events` (with `review_required` when applicable).
- Compliance category label **Unsubscribe Option** (was Consent & Opt-Out).
- Action `Include Unsubscribe Option` is activatable (capability — does not block sends).

---

## Ops setup (so FE reason UI turns on)

1. Activate system rule **Allow Unsubscribe Option**.
2. On the client, select that rule under governance.
3. After that, resolve public preference returns `collect_reasons: true` and emails for that client include the unsubscribe option.

---

## Backward compatibility

- Old `POST .../unsubscribe` with **no JSON body** still works.
- Old public response fields (`account_reference`, `brand_name`, `email_masked`, `subscribed`, `email_consent`) unchanged; new fields are additive (`review_required`, `review_reason_codes`, list filter).
- `POST .../email-consent/update` still accepts `{ "email_consent": true|false }` only.
- SMS STOP / `sms_opt_out` unchanged.
- Human Review / compliance pause flows are **not** touched by this flag.
