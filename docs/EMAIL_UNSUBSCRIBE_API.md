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

No body. Sets `email_consent = true`, writes a `payflow_email_unsubscribe_events` row with `action=resubscribe`, and records engagement `email_resubscribed`.

Response same public shape (`subscribed: true`) plus additive `last_resubscribe`.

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
- `reasons` / `comment` — optional; recorded when flipping **to** unsubscribed; comment also stored when restoring consent
- Staff restore (`email_consent: true`) records `action=resubscribe` + engagement `email_resubscribed`
- Staff-selected review reasons also set `review_required` on unsubscribe events

Returns the account object (existing shape).

---

### 5. `GET /accounts/{account_id}/email-unsubscribe`

Latest unsubscribe **and** resubscribe events for a case (for case detail).

Needs `view_communications` for that client (or ops admin).

```json
{
  "account_id": 15,
  "last_unsubscribe": {
    "id": 12,
    "action": "unsubscribe",
    "reasons": ["dispute"],
    "reason_labels": ["Dispute this debt / do not believe I owe this"],
    "comment": null,
    "source": "preference_page",
    "review_required": true,
    "unsubscribed_at": "2026-11-12T17:00:00+00:00",
    "occurred_at": "2026-11-12T17:00:00+00:00"
  },
  "last_resubscribe": {
    "id": 18,
    "action": "resubscribe",
    "reasons": [],
    "reason_labels": [],
    "comment": null,
    "source": "preference_page",
    "review_required": false,
    "resubscribed_at": "2026-12-01T20:15:00+00:00",
    "occurred_at": "2026-12-01T20:15:00+00:00"
  }
}
```

`last_unsubscribe` / `last_resubscribe` may be `null`.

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

Column `action` is `unsubscribe` or `resubscribe` (null on older rows = unsubscribe). Staff unsubscribes list only uses unsubscribe rows.

Suggested FE route: `/payflow/email-unsubscribes` (permission: `view_communications`). Nav label suggestion: **Email Unsubscribes** (near Communications).

**Related (multi-From failover):** case active override is **not** this list — use `GET /payflow/accounts/{account_id}/sender-override`. See [SENDGRID_DNS_MULTI_EMAIL_WORK_BREAKDOWN.md](./SENDGRID_DNS_MULTI_EMAIL_WORK_BREAKDOWN.md) BE-2 / BE-14.

---

## What FE should build (screens)

| Screen | Behaviour |
|--------|-----------|
| Public `/email-preferences/:token` | See **FE checklist → Public preference page** below (required product behaviour) |
| Staff list `/payflow/email-unsubscribes` | Table from `GET /email-unsubscribes` (client / search / date / **review** filters) → show **Original From** (`from_email`) → Review Required badge → link to case |
| Case detail | Call `GET .../email-unsubscribe`: if unsubscribed show reasons/comment; if consented show `last_resubscribe` when present. For From failover, call `GET .../sender-override` |
| Ops “Mark unsubscribed” / Restore consent | Existing consent toggle; optionally pass `reasons` / `comment`; restore also writes a resubscribe event |
| Notifications bell | Existing `GET /payflow/notifications` — no special UI required if title/body/link already render; new type is `email_unsubscribed` (see checklist) |

---

## FE checklist (BE already shipped — FE follow-up only)

Do **not** change BE contracts. Implement display / UX only.

### 1. Public preference page `/email-preferences/:token` (required)

Align with Lovable + BE (reasons/comment are **never** required).

| Do | Do not |
|----|--------|
| Show optional reason checklist when `collect_reasons` / `reason_options` present | Require a reason before Confirm |
| Always show optional **Comments** with any reason (including fixed lines, not only `other`) | Send comment only when reason is `other` |
| `POST …/unsubscribe` with `source: "preference_page"`, `reasons: []` or one/more codes, optional `comment` | Block empty reasons |
| After success / when `subscribed === false`: show confirmation message only | Show **Subscribe again** / call public resubscribe |
| Invalid token → “link unavailable / expired” | |

Customer resubscribe is **out of scope** on this page. Staff restore uses `POST /accounts/{id}/email-consent/update` with `email_consent: true`. Public `POST …/resubscribe` may remain unused by FE.

### 2. Staff notifications bell (PAYFLOW-276 — FE awareness)

**BE changes (already done — FE can rely on these):**

1. **No more “Email sent” inbox noise** — collection/manual email sends no longer create `comm_sent` notifications (`notify_comm_sent` no-ops for Email). SMS `comm_sent` is unchanged.
2. **Legacy “Email sent” hidden** — `GET /payflow/notifications` (list + `unread_count`) **excludes** historical rows whose type is `comm_sent` and title starts with `Email sent`. FE does **not** need to filter these client-side; the bell badge will drop them automatically.
3. **Unsubscribe alerts** — BE creates in-app rows with `notification_type: "email_unsubscribed"` when someone opts out (preference page, one-click, staff mark, or provider global stop).
4. **Click target** — `link` is `/payflow/cases/{account_id}` (opens that customer’s account). Counts toward unread; cleared by existing **Mark all read**.

Example shape (same list API as today):

```json
{
  "notification_type": "email_unsubscribed",
  "title": "Email unsubscribe · Jane Doe",
  "body": "jane.doe@example.com · ACC-123",
  "link": "/payflow/cases/15"
}
```

- **Title:** `Email unsubscribe · [Customer name]` (when `review_required`, `Email unsubscribe · needs review · [Customer name]`).
- **Body (second line):** customer email · account reference (same layout pattern as other inbox rows). Reasons/source stay on the Email Unsubscribes / case detail APIs — not on the bell body.

| FE | Notes |
|----|--------|
| Render like any other notification (title, body, link) | No new endpoint |
| Optional: icon / label map for `email_unsubscribed` | e.g. “Email unsubscribe” |
| Do **not** filter out “Email sent” on FE | BE already excludes them from list + unread |
| Do **not** expect new `comm_sent` rows for **Email** | SMS `comm_sent` may still appear |
| Navigate `link` to the case | Same as payment / other case-linked alerts |

### 3. Adaptive engagement / decision history labels (required)

Engagement click events store `detail.url` and may store `detail.link_kind`:

| `events[].type` | `detail` | Show |
|-----------------|----------|------|
| `payment_link_clicked` | `link_kind` may be `payment` | **Payment link clicked** |
| `email_clicked` | `link_kind: "unsubscribe"` **or** URL contains `email-preferences` / `/unsubscribe` | **Unsubscribe link clicked** |
| `email_clicked` | other / missing | **Link clicked** |
| `email_unsubscribed` | — | **Unsubscribed from email** |
| `email_resubscribed` | — | **Resubscribed to email** (optional) |

Also documented in [ADAPTIVE_WORKFLOWS_FE.md](./ADAPTIVE_WORKFLOWS_FE.md).

### 4. Case detail — resubscribe trail (recommended)

Additive fields (ignore-safe if FE not ready yet):

| API | Fields |
|-----|--------|
| `GET` / `POST …/public/email-preferences/{token}` | `last_resubscribe` |
| Event object | `action` (`unsubscribe` \| `resubscribe`), `occurred_at`, `resubscribed_at` |
| `GET /payflow/accounts/{id}/email-unsubscribe` | `last_unsubscribe` + `last_resubscribe` |

```json
{
  "account_id": 15,
  "last_unsubscribe": { "id": 12, "action": "unsubscribe", "unsubscribed_at": "...", "occurred_at": "..." },
  "last_resubscribe": { "id": 18, "action": "resubscribe", "source": "preference_page", "resubscribed_at": "...", "occurred_at": "..." }
}
```

1. Extend types with optional `action`, `occurred_at`, `resubscribed_at`, `last_resubscribe`.
2. Call `GET .../email-unsubscribe` whenever user can `view_communications` (not only when consent is `false`).
3. If `email_consent === false`: show unsubscribe reasons / comment / source / stamp.
4. If consent is not `false` and `last_resubscribe` present: show **Resubscribed** + source (`preference_page` → “Preference page”, `staff` → “Staff”, `provider` → “Email provider”).
5. Do **not** change staff Email Unsubscribes list to include resubscribed accounts — BE list is active opt-outs only (`email_consent = false`).

### Out of scope for FE

- Creating notifications, engagement rows, or unsubscribe/resubscribe DB events (BE-only)
- Re-enabling collection **email sent** notifications
- Customer “Subscribe again” on the public preference page

---

## What BE already does (no FE work)

- Attaches / omits unsubscribe footer + List-Unsubscribe on **collection** send only when the client has Allow Unsubscribe Option applied (default omitted).
- One-click List-Unsubscribe hits the same public unsubscribe URL (form POST).
- Sets `account.email_consent = false` / `true` and records `payflow_email_unsubscribe_events` with `action=unsubscribe` or `action=resubscribe` (plus engagement `email_unsubscribed` / `email_resubscribed`).
- Classifies ESP link clicks by **URL** (not `payment_link` flag): pay URL → `payment_link_clicked`; unsubscribe / email-preferences → `email_clicked` + `detail.link_kind: "unsubscribe"`.
- Staff inbox notification `email_unsubscribed` on opt-out (title + email · account ref body; link to case). Collection **email sent** (`comm_sent` for Email) is **not** created; legacy “Email sent · …” rows are excluded from `GET /notifications` list and unread count.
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
