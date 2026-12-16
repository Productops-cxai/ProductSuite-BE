# Customer Replies

Customers can answer PayFlow's emails. The answers arrive in PayFlow, agents answer from there, and the
customer sees one normal email thread.

- **Part A** is for backend and deployment: what changed and how to set it up.
- **Part B** is for frontend: one section per screen, in the order of the three FE stories.

All names and addresses here are made up.

---

# Part A: Backend

## A1. How it works

```
PayFlow email --Reply-To: r-<token>@reply.<domain>--> customer presses Reply
   --> MX record --> SendGrid Inbound Parse --> POST /webhooks/sendgrid/inbound/{key}
   --> saved, then a worker job --> matched to the account --> conversation, bell, acknowledgment timer
```

- The secret token in the address decides the account. Without one, the sender's address does, but only
  when it belongs to exactly one account. Anything else goes to the Unmatched list; nothing is guessed.
- One conversation per customer and account is open at a time. A reply to a closed one reopens it.
- Third Party clients use PayFlow's own reply domain. A First Party client uses its own once that is
  verified, and PayFlow's until then.
- A workflow hold stops automated messages for the account. The customer and agents can still write.

## A2. What changed

| Area | Change |
|---|---|
| Tables | New: reply domains, reply addresses, incoming emails, conversations, messages, attachments, drafts, read marks, audit, workflow holds, portfolio access. New columns on `payflow_notifications`, `payflow_clients` and the client assignment. Created at startup (`schema_sync`), nothing to run by hand |
| Role | New built-in role `collection_agent` and nine new permissions |
| Existing screens | A user limited to some portfolios now sees only those in every list, report, export and bell. Nobody is limited until an Operations Admin sets it |
| Workflow engine | Steps of an account on hold wait. Resume continues with the waiting step, without a backlog |
| Outgoing email | Every customer email now has a `Reply-To` on the reply domain, once that domain is verified |
| Server logs | Customer addresses were removed from three email log lines |

Code: `app/modules/payflow/services/replies/`, `workflow_hold_service.py`, `reply_routes.py`,
`inbound_webhook.py`.

## A3. New `.env` names

| Name | Value |
|---|---|
| `INBOUND_REPLY_DOMAIN` | `reply.<payflow domain>`. **Production only.** A hostname delivers to one server, so keep it empty everywhere else. Empty: emails go out as before, without a `Reply-To` |
| `PRIVATE_STORAGE_DIR` | Folder for raw emails and attachments. Put it on a disk that is backed up and shared by the API and the worker. Never inside `uploads` |

Already existing, but needed now: `PUBLIC_API_BASE` (public HTTPS address of the API), `SENDGRID_API_KEY`.

## A4. Setup of the reply domain (once, in production)

1. Set the two `.env` values and restart the API and the worker.
2. In DNS add **one MX record on the subdomain**:

   | Type | Host | Value | Priority |
   |---|---|---|---|
   | MX | `reply.<payflow domain>` | `mx.sendgrid.net` | 10 |

   > **Never put this MX record on the main domain.** It would stop the company's normal email.
3. Let the web server accept large requests on `/webhooks/sendgrid/inbound/`: an email with attachments
   can be 30 MB. For nginx: `client_max_body_size 35m;`
4. As an Operations Admin call `POST /payflow/reply-domain`. It creates the Inbound Parse setting in
   SendGrid, with "send raw" and the signature on. `GET /payflow/reply-domain` shows the status.
5. Call `POST /payflow/reply-domain/test`. PayFlow sends itself an email. When it comes back (usually
   within a minute) the status is `verified`, and emails start to carry the `Reply-To`.

If the SendGrid key may not manage Inbound Parse, step 4 answers `sendgrid_permission_missing` and shows
the webhook URL. Make the setting by hand, then repeat step 4 with `{"public_key": "..."}`.

First Party clients do the same for their own domain on the Reply Domain card (B8).

## A5. Check with one real email

1. Send a workflow email to your own mailbox and press Reply. The answer shows under Customer Replies.
2. Answer it in PayFlow. It must arrive in the **same thread** of your mailbox.
3. Turn on an out-of-office reply and write again. It is shown in the trail, but starts no
   acknowledgment and no bell.
4. Reply again from the mailbox. It lands in the same conversation.

If step 2 starts a new thread, the mail provider changed our headers. Matching still works.

## A6. Compliance rules and an agent's answer (decided 2026-12-17)

| Rule | An agent's answer |
|---|---|
| Hours, days, holidays, number of contacts, waiting periods, customer's preferred times | **Waits for a reviewer**, with the broken rule shown. Approved: it is sent |
| A rule whose action is Require Approval or Flag for Review | Waits for a reviewer, except for the next row |
| Cease communication, do not contact, a lawyer, bankruptcy, deceased, consent or opt-out | Refused |
| Any other rule that blocks; provincial hold; email off for the client | Refused |

Reviewer: `approve_human_reviews` for the client (Supervisor, Operations Admin), never the writer.
These reviews are on the Customer Replies screen, not in the Human Review list: an entry there stops the
account's workflow, and an account can have only one.
The automated acknowledgment never goes to review; a limit delays or blocks it as before.

---

# Part B: Frontend

## B1. Rules for all new endpoints

- Same login and base URL as today. Changes are always `POST`; there is no PUT, PATCH or DELETE.
- Errors of the endpoints in this guide look like this. Show `message`; decide on `code`.

```json
{"detail": {"code": "conversation_changed", "message": "This conversation has changed. Please review the latest messages first.", "errors": []}}
```

- Endpoints that existed before (client, account, notifications) keep their plain text `detail`.

| Status | `code` | Show |
|---|---|---|
| 401 | | Go to login |
| 403 | `forbidden` | "You do not have permission" |
| 404 | `not_found` | "Not found". Also the answer for a client or portfolio the user may not see |
| 422 | | Wrong request from FE (a missing or wrongly typed field); standard FastAPI format |

- Times are UTC with a zone. Responses with a countdown carry `server_time`: count from that, not from
  the user's clock.
- **Refresh every 20 seconds** while the screen is visible: the open conversation, the list and the bell.

### Permissions

| Code | Name | Gives |
|---|---|---|
| `view_customer_replies` | View Customer Replies | Tab, list, detail, unmatched, bell |
| `view_conversation_history` | View Complete Conversation History | Trail and received files |
| `send_customer_responses` | Draft and Send Customer Responses | Draft, files, send, link an unmatched email |
| `close_conversations` | Close Customer Conversations | Close and reopen |
| `hold_workflows` | Flag and Hold Workflows | Hold |
| `resume_workflows` | Resume Workflows | Resume |
| `view_ai_audit_trail` | View AI Interaction & Audit Trail | Activity list |
| `approve_human_reviews` (exists already) | Approve Human Reviews | Decide about an answer that waits for review (B5) |
| `generate_ai_drafts`, `correct_customer_intent` | Generate AI-Assisted Drafts, Correct Customer Intent | Nothing yet (AI part) |

Use `allowed_actions` of the conversation to show or hide buttons; it is already worked out for this user,
client and state.

### `acknowledgment` (the same object everywhere)

```json
{"status": "pending", "label": "Pending", "reason": null, "due_at": "2026-12-16T15:30:00Z", "at": null, "minutes_left": 12, "urgent": false}
```

| `status` | `label` | Show |
|---|---|---|
| `pending` | Pending | Countdown to `due_at`; highlight when `urgent` |
| `auto_acknowledged` | Auto-Acknowledged | `at` |
| `suppressed` | Suppressed | `reason`, e.g. the agent replied first |
| `blocked` | Blocked | `reason` (a compliance rule) |
| `failed` | Failed | `reason` |
| `not_applicable` | Not Applicable | `reason`, if there is one |

`urgent` follows Lovable: minutes left at or under 5, or one fifth of the waiting period if that is more.

---

## B2. Customer Replies list (FE story 1: AC 1, 2, 3, 5, 11, 12)

A tab inside Communications. Show it when the user has `view_customer_replies`.

**Counters:** `GET /payflow/conversations/summary`

```json
{"total": 14, "awaiting_agent_reply": 5, "agent_replied": 6, "closed": 3, "unread": 4, "in_review": 1, "unmatched": 2, "server_time": "2026-12-16T15:18:00Z"}
```

**List:** `GET /payflow/conversations`

| Query | Meaning |
|---|---|
| `q` | Customer, email, account or case reference, subject, conversation code |
| `client_id`, `portfolio_id` | |
| `status` | `Awaiting Agent Reply`, `Agent Replied`, `Closed` |
| `ack_status` | A `status` from the table in B1 |
| `unread` | `true`: only with unread messages |
| `in_review` | `true`: only where an answer waits for review (the reviewer's list) |
| `received_from`, `received_to` | A day `2026-12-01` (UTC) or a time with zone; the end day is included |
| `page`, `page_size` | From 1; size 1 to 100, normally 20 |

The counters take the same filters.

```json
{
  "items": [{
    "id": 31, "code": "CR-7F3A91C2", "customer_name": "Jane Doe", "customer_email": "jane@example.com",
    "account_id": 812, "account_reference": "ACC-1001",
    "client": {"id": 4, "name": "CLIENT X"}, "portfolio": {"id": 9, "name": "Retail"},
    "subject": "Re: Payment reminder", "preview": "I already paid this.",
    "latest_received_at": "2026-12-16T15:00:00Z", "unread_count": 1,
    "status": "Awaiting Agent Reply", "acknowledgment": {"status": "pending", "label": "Pending", "minutes_left": 12, "urgent": false},
    "in_review": false, "channel": "Email"
  }],
  "total": 14, "page": 1, "page_size": 20, "server_time": "2026-12-16T15:18:00Z"
}
```

Errors: 400 `invalid_filter` (a wrong status or date).

Unread is per user. The preview is the customer's own words, without the quoted older email.

---

## B3. Conversation screen (AC 4)

**Detail:** `GET /payflow/conversations/{id}`. Everything from the list row, plus:

```json
{
  "version": 7,
  "pending_review": null,
  "last_agent_reply": {"user_name": "Agent One", "at": "2026-12-16T14:10:00Z"},
  "closed_by": null, "closed_at": null, "reopened_by": null, "reopened_at": null,
  "intent": null,
  "account": {
    "id": 812, "customer_name": "Jane Doe", "account_reference": "ACC-1001", "case_reference": "CASE-7",
    "outstanding_balance": 420.5, "currency": "CAD", "days_past_due": 35,
    "delinquency_stage": "Mid stage (31–90 days past due)", "collection_status": "Active",
    "payment_options": [{"label": "Pay in Full", "enabled": true}, {"label": "Payment Plan", "enabled": false}],
    "payment_link": {"url": "https://...", "preview_url": "https://...", "expires_at": "2027-01-10T00:00:00Z"}
  },
  "workflow": {"name": "Early Stage", "status": "Active", "next_scheduled": "Reminder 2", "next_scheduled_at": "2026-12-18T14:00:00Z"},
  "hold": null,
  "allowed_actions": {"reply": true, "close": true, "reopen": false, "hold": true, "resume": false, "associate": true, "view_history": true, "view_audit": false},
  "server_time": "2026-12-16T15:18:00Z"
}
```

- Open the payment link for staff with `preview_url`; it is not counted as the customer's visit.
  `payment_link` is null when the account has no active link. One is made when an agent includes it.
- `intent` is always null until the AI part is built.
- `pending_review`: an answer that waits for a reviewer, see B5. `reply` and `close` in
  `allowed_actions` are false in the meantime.

**Trail:** `GET /payflow/conversations/{id}/messages` (`view_conversation_history`), oldest first.

```json
{
  "items": [{
    "id": "m-55", "message_id": 55, "kind": "customer", "sender_label": "Customer", "agent_name": null,
    "from": "jane@example.com", "to": "collections@payflow.example", "subject": "Re: Payment reminder",
    "text": "I already paid this.", "full_text": "I already paid this.\n\nOn Tue ... wrote: ...", "html": "<p>I already paid this.</p>",
    "at": "2026-12-16T15:00:00Z", "send_status": "received", "failure_reason": null, "sender_differs": false,
    "response_minutes": null, "violations": [], "reviewed_by": null, "reviewed_at": null,
    "attachments": [{"id": 8, "file_name": "receipt.pdf", "content_type": "application/pdf", "size": 20480, "status": "not_scanned", "refused_reason": null}]
  }],
  "version": 7, "server_time": "2026-12-16T15:18:00Z"
}
```

| Field | Meaning |
|---|---|
| `kind` | `workflow` (our automated email), `customer`, `agent`, `ack`, `auto_reply` (out of office) |
| `text` / `full_text` | Own words / whole email with the quoted part ("Show full email"). `text` is empty when the customer only sent a file or our email back: show "(No text)", as the preview does |
| `html` | Already cleaned. Still show it in a sandboxed iframe |
| `send_status` | `received`, `sending`, `sent`, `failed` (show `failure_reason`), `unconfirmed` (see B5), `in_review`, `rejected` (`failure_reason` is the reviewer's note), `withdrawn`. The last three never reached the customer: show them differently from a sent answer |
| `violations` | The compliance rules this answer breaks or broke: `[{"code", "name", "reason"}]`. Highlight them |
| `sender_differs` | The customer wrote from an address that is not on the account: show a warning |
| `response_minutes` | On an agent message: time since the customer's message |
| `status` of a file | `refused`: show `refused_reason`, no download. `not_scanned`: say "not scanned for viruses" |

**Mark as read:** `POST /payflow/conversations/{id}/read` `{"last_message_id": 55}` when the trail is on
screen → `{"unread_count": 0}`. Send the newest message the user has seen, so later ones stay unread.

**Open a received file:** `GET /payflow/conversations/{id}/attachments/{attachment_id}` (needs the login
header: fetch it and save the blob).

**Close / reopen:** `POST /payflow/conversations/{id}/close` `{"expected_version": 7}` and
`POST /payflow/conversations/{id}/reopen`. Both return the detail.

| Error | Show |
|---|---|
| 409 `conversation_changed` | Reload; the customer or another agent wrote in the meantime |
| 409 `conversation_closed`, `conversation_open` | Reload; someone was faster |
| 409 `reply_in_progress` | A reply is being sent; try again in a moment |
| 409 `reply_unconfirmed` | First settle that reply (B5) |
| 409 `reply_in_review` | First decide or withdraw that reply (B5) |
| 409 `other_conversation_open` | The customer has a newer open conversation; use that one |

Closing does not resume a workflow on hold.

If an answer bounces after the conversation was closed, it opens again by itself and the bell rings
(`reply_failed`), because the customer never got that answer.

**Activity:** `GET /payflow/conversations/{id}/activity` (`view_ai_audit_trail`), oldest first:

```json
{"items": [{"action": "workflow_held", "label": "Workflow placed on hold", "actor": "Agent One", "at": "2026-12-16T15:05:00Z", "reason": "Already Paid"}]}
```

---

## B4. Unmatched emails (AC 13)

`GET /payflow/inbound-emails/unmatched` with `q`, `client_id`, `page`, `page_size`:

```json
{"items": [{"id": 71, "from_email": "jane@example.com", "from_name": "Jane Doe", "to_email": "someone@reply.payflow.example", "client": null, "subject": "Question", "preview": "Is this mine?", "received_at": "2026-12-16T12:00:00Z", "possible_accounts": 2, "note": null, "can_link": true}], "total": 2, "page": 1, "page_size": 20, "server_time": "2026-12-16T15:18:00Z"}
```

- `GET /payflow/inbound-emails/{id}`: the same plus `text`, `full_text`, `html`, `attachments`, `status`.
  Files can be opened after linking.
- `GET /payflow/inbound-emails/{id}/candidates` with optional `q` (name, account or case reference):
  `{"items": [{"account_id": 812, "customer_name": "Jane Doe", "account_reference": "ACC-1001", "case_reference": null, "client": {"id": 4, "name": "CLIENT X"}, "portfolio": null, "suggested": true}]}`.
  Without `q`: first the accounts with the sender's address (`suggested: true`), then others the user may
  see, 20 at most. Show the suggested ones first and a search box for the rest.
- `POST /payflow/inbound-emails/{id}/associate` `{"account_id": 812}` (`send_customer_responses`) →
  `{"conversation_id": 31, "message_id": 55}`. Open that conversation. The bell rings now, not before.

Error: 409 `already_linked`: reload the list.

---

## B5. Answering (AC 6 to 10)

**1. Open the editor.** `GET /payflow/conversations/{id}/senders`

```json
{"to_email": "jane@example.com", "default_subject": "Re: Payment reminder", "senders": [{"id": 3, "email": "collections@client-x.example", "name": "CLIENT X Collections", "is_default": true}], "restriction": null}
```

`restriction` means an answer cannot go straight to the customer. Show it above the editor, highlighted:

```json
{"reason": "CMP-12: Contact Attempts greater than 3 / rolling 7 days", "next_at": null, "needs_review": true, "violations": [{"code": "CMP-12", "name": "Ontario · 3 contacts in 7 days", "reason": "Contact Attempts greater than 3 / rolling 7 days"}]}
```

- `needs_review: true`: label the button "Send for review". Pressing it does not send the email.
- `needs_review: false`: Send is refused; show `reason`. `violations` can be empty (e.g. an opt-out).

Drafting is allowed in both cases. `senders` is empty when the client has no verified address.
A sender with `id: null` is PayFlow's own address.

**2. Draft.** Each user has their own.

- `GET /payflow/conversations/{id}/draft` → `{sender_identity_id, subject, body, attachments, based_on_version, updated_at}`
- `POST /payflow/conversations/{id}/draft` `{"sender_identity_id": 3, "subject": "...", "body": "..."}`: save
  a moment after typing stops. `body` is plain text.
- `POST /payflow/conversations/{id}/draft/delete`: discard, with its files.

**3. Files.** `POST /payflow/conversations/{id}/attachments` (multipart, field `file`), one at a time.
pdf, png, jpg, docx, xlsx, csv, txt; 10 MB each, 20 MB together. Remove with
`POST /payflow/conversations/{id}/attachments/{attachment_id}/delete`.
Error: 400 `file_refused`: show `message`.

**4. Preview.** Drawn by FE from what is on screen. Nothing to call.

**5. Send.** `POST /payflow/conversations/{id}/reply`

```json
{
  "subject": "Re: Payment reminder", "body": "Thank you, we will check.", "sender_identity_id": 3,
  "attachment_ids": [12], "include_payment_link": false,
  "expected_version": 7, "idempotency_key": "5b0c5c2e-6f0e-4f0e-9d53-0b5d2a7f1c11"
}
```

→ `{"message": {trail item}, "conversation": {detail}}`. **Look at `message.send_status`:** `sent` (the
draft is gone), `in_review` (show "Sent for review", not "Sent") or `unconfirmed` (below). A rule can
start to apply while the agent types, so `in_review` can come back without a `restriction` before.

- `expected_version` is the `version` of the conversation **the agent is looking at**. Do not fetch a new
  one just before sending: that would hide a message the agent has not read.
- `idempotency_key` is a new random value for **each press of Send**. Use the same one only when the same
  request is repeated because the network failed. That way the customer never gets two copies.
- Disable the button while sending.

| Error | What to do |
|---|---|
| 400 `reply_invalid` | `errors` has every problem: `[{"field": "body", "code": "empty_message", "message": "..."}]`. Show each at its field. Codes: `empty_message`, `no_sender`, `sender_not_eligible`, `plans_not_enabled`, `partial_not_enabled`, `payment_link_unavailable`, `restricted` |
| 400 `reply_blocked` | A strict compliance rule, an opt-out or a hold. Show `message`; `errors[0].next_at` is when it is allowed again (may be null). The draft stays |
| 409 `conversation_changed` | "Another agent replied / the customer wrote while you were typing". `errors[0]` = `{"current_version": 8, "last_agent_reply": {"user_name": "Agent Two", "at": "..."}}`. Reload the trail, keep the text, let the agent press Send again (with the new version and a new key) |
| 409 `conversation_closed` | Offer Reopen |
| 409 `reply_in_progress` | Someone's reply is on its way; try again in a moment |
| 409 `reply_unconfirmed` | See below; `errors[0]` = `{"message_id": 60, "user_name": "Agent One"}` |
| 409 `reply_in_review` | An answer already waits for review; `errors[0]` = `{"message_id": 60, "user_name": "Agent One"}`. Also when its writer changes the draft in the meantime |
| 502 `reply_not_sent` | Not sent, the draft is kept. Offer "Try again" with a **new** key |

**While the agent types:** the 20 second refresh of the detail shows a higher `version`. Compare
`last_agent_reply` and show "Agent Two replied" before they press Send.

**Unconfirmed:** the mail provider gave no answer, so nobody knows whether the email left. The message has
`send_status: "unconfirmed"`, and new answers wait. Ask the agent: "Did the customer get this email?" →
`POST /payflow/conversations/{id}/messages/{message_id}/confirm` `{"outcome": "sent"}` or `"not_sent"`.
It often settles by itself. Error: 409 `already_settled`: reload.

**Compliance review.** While an answer waits, the detail has:

```json
{"pending_review": {"message_id": 60, "agent_name": "Agent One", "submitted_at": "2026-12-16T22:05:00Z", "from": "collections@client-x.example", "to": "jane@example.com", "subject": "Re: Payment reminder", "text": "Thank you, we will check.", "html": "<p>...</p>", "attachments": [], "violations": [{"code": "CMP-12", "name": "Ontario · 3 contacts in 7 days", "reason": "Contact Attempts greater than 3 / rolling 7 days"}], "can_decide": true, "can_withdraw": false}}
```

- `can_decide`: show Approve and Reject with the highlighted `violations`.
  `POST /payflow/conversations/{id}/messages/{message_id}/review`
  `{"decision": "approve", "note": null, "expected_version": 7}`. **Approve sends the email at once**;
  read `message.send_status` as after Send. Reject needs a `note`, which the agent sees.
- `can_withdraw`: the writer takes it back to change it or to send it later.
  `POST /payflow/conversations/{id}/messages/{message_id}/withdraw` (no body).
- After a rejection or withdrawal the text and files are in the agent's draft again.
- The conversation stays Awaiting Agent Reply until the email is sent.

| Error of review and withdraw | What to do |
|---|---|
| 400 `note_required` | Ask for the reason |
| 400 `reply_blocked`, `reply_invalid` | It may not be sent any more, e.g. the customer opted out. Show `message`; Reject still works |
| 403 `own_reply` | Somebody else has to review it |
| 409 `already_reviewed` | Reload; someone was faster, or it was withdrawn |
| 409 `conversation_changed` | The customer wrote in the meantime. Reload the trail, then decide with the new version |
| 409 `violations_changed` | One more rule applies by now. Reload, show the new `violations`, then decide again |
| 502 `reply_not_sent` | Not sent. The text is back with the agent, who is notified |

---

## B6. Hold and resume (AC 14, 15, 16)

On the conversation and on Case Details, by account id.

`POST /payflow/accounts/{id}/workflow-hold` `{"reason": "Already Paid", "remarks": "Sent a receipt"}`

Reasons: `Already Paid`, `Balance Dispute`, `Wrong Customer / Account`, `Financial Hardship`,
`Payment Arrangement Under Review`, `Other`. Remarks are optional, up to 2000 characters.

`POST /payflow/accounts/{id}/workflow-resume` (no body). Both return:

```json
{"workflow": {"name": "Early Stage", "status": "On Hold", "next_scheduled": "Suspended", "next_scheduled_at": null}, "hold": {"reason": "Already Paid", "remarks": "Sent a receipt", "held_by": "Agent One", "held_since": "2026-12-16T15:05:00Z"}}
```

| Error | Show |
|---|---|
| 400 `invalid_reason` | Choose a reason |
| 409 `no_active_workflow` | Nothing to hold |
| 409 `already_on_hold`, `not_on_hold` | Reload; someone was faster |
| 409 `resume_blocked` | `message` says why, e.g. legal representation. The hold stays |

After a resume at most one waiting message goes out, not everything that was missed.

---

## B7. Case Details

`GET /payflow/accounts/{id}` has two new fields; all others are unchanged.

```json
{
  "customer_replies": {"total": 2, "conversation_id": 31, "code": "CR-7F3A91C2", "latest_reply": "I already paid this.", "latest_received_at": "2026-12-16T15:00:00Z", "status": "Awaiting Agent Reply", "acknowledgment": {"status": "pending", "label": "Pending"}, "intent": null},
  "workflow_hold": {"workflow": {"name": "Early Stage", "status": "Active", "next_scheduled": "Reminder 2", "next_scheduled_at": "2026-12-18T14:00:00Z"}, "hold": null, "can_hold": true, "can_resume": false}
}
```

- `customer_replies` is **null**: the user may not see replies, hide the panel.
  `total: 0`: show "No customer replies yet".
- "Open conversation" goes to `conversation_id`. All of them: the list with `q` = account reference.

---

## B8. Client settings

### Automated acknowledgment

In `GET /payflow/clients/{id}` and `POST /payflow/clients/{id}/update`:

```json
{"inbound_reply_settings": {"enabled": true, "wait_minutes": 30, "template": "Thank you for contacting us...", "approved_by": "Ops One", "approved_at": "2026-12-10T10:00:00Z"}}
```

Send only `enabled`, `wait_minutes` (1 to 1440) and `template` (up to 5000 characters). It is **off** for
every client until someone saves it on; the suggested text is filled in. Saving a change is the approval.
Errors are plain text `detail` with status 400, as for the other client fields.

### Reply Domain card (First Party clients only; not in Lovable)

Beside the client's SendGrid settings. Do not show it for Third Party clients.

`GET /payflow/clients/{id}/reply-domain`

```json
{"hostname": "reply.client-x.example", "status": "dns_pending", "mx": {"host": "reply.client-x.example", "value": "mx.sendgrid.net", "priority": 10}, "warning": "Add this MX record on the reply subdomain only. On the main domain it would stop the company's normal email.", "last_error": null, "verified_at": null, "active_hostname": "reply.payflow.example"}
```

| `status` | Show |
|---|---|
| `not_set_up` | Button "Set up" |
| `dns_pending` | The MX record with copy buttons, the `warning`, button "Test" |
| `testing` | "Waiting for the test email"; refresh every 10 seconds, up to 15 minutes |
| `verified` | Green, with `verified_at` |
| `failed` | `last_error` and "Test" again |
| `not_applicable` | Hide the card |

`active_hostname` is where answers go right now: PayFlow's own domain until this one is verified.

- `POST /payflow/clients/{id}/reply-domain` `{}`: set up. Safe to repeat. With a new public key or a new
  SendGrid account the status goes back to `dns_pending`, so press Test again.
- `POST /payflow/clients/{id}/reply-domain/test`: send the test email. Both return the same object.

| Error | Show |
|---|---|
| 400 `sending_domain_not_verified` | Verify the primary From address' domain first |
| 400 `sendgrid_not_connected` | Connect SendGrid first |
| 400 `sendgrid_permission_missing` | `message` has the URL to enter by hand in SendGrid. Offer a field "Public key" and repeat Set up with `{"public_key": "..."}` |
| 400 `invalid_public_key` | `message` at the "Public key" field |
| 400 `reply_domain_not_set_up` | Set up first |
| 400 `third_party_client` | Hide the card |
| 400 `public_api_base_missing`, `reply_domain_missing`, `email_not_configured` | `message`; for the PayFlow team |
| 409 `hostname_in_use` | `message` |
| 502 `sendgrid_unavailable`, `test_email_failed` | Try again |

PayFlow's own domain has the same three for Operations Admins: `GET /payflow/reply-domain`,
`POST /payflow/reply-domain`, `POST /payflow/reply-domain/test`. No screen is needed.

---

## B9. Collection Agent role and access (FE story 2: AC 1 to 8, 10)

- The role `collection_agent` ("Collection Agent") appears in the existing roles list. Its permissions can
  be edited there, within limits: a permission that agents may never have answers 400 with plain text.
- Menus and buttons follow the permissions as today. An agent has no activity list.
- Give a client to an agent where Supervisors are assigned today (`supervisor_user_ids`). Each assigned
  user in the client response also has `role_code`, `role_name`, `portfolio_restricted`, `portfolio_ids`.
  A client still needs at least one Supervisor.

**Limit a user to portfolios** (Operations Admin):

`GET /payflow/users/{user_id}/portfolio-access`

```json
{"user_id": "8d0f...", "clients": [{"client_id": 4, "client_name": "CLIENT X", "restricted": true, "portfolio_ids": [9]}]}
```

`POST /payflow/users/{user_id}/portfolio-access`
`{"clients": [{"client_id": 4, "restricted": true, "portfolio_ids": [9]}]}`

`restricted: false` = every portfolio of the client. `restricted: true` with an empty list = none.

Errors (400): `not_client_scoped` (the role sees everything), `client_not_assigned`,
`portfolio_not_in_client`.

A limited user gets 404 for everything outside their portfolios and cannot run imports.

---

## B10. Bell (FE story 3: AC 1 to 11)

`GET /payflow/notifications` as today, plus `server_time`, and on entries with
`notification_type: "customer_reply"` a `customer_reply` object (null on all others):

```json
{
  "id": 900, "notification_type": "customer_reply", "title": "New customer reply · Jane Doe", "body": "I already paid this.",
  "link": "/payflow/comms/replies/31", "read": false, "created_at": "2026-12-16T15:00:05Z",
  "customer_reply": {
    "conversation_id": 31, "conversation_code": "CR-7F3A91C2", "customer_name": "Jane Doe", "account_reference": "ACC-1001",
    "client_name": "CLIENT X", "portfolio_name": "Retail", "preview": "I already paid this.", "received_at": "2026-12-16T15:00:00Z",
    "reply_kind": "new", "acknowledgment": {"status": "pending", "label": "Pending", "minutes_left": 12, "urgent": false},
    "conversation_status": "Awaiting Agent Reply",
    "resolved": false, "resolved_at": null, "resolved_reason": null, "resolved_by": null
  }
}
```

- **Add the route** `/payflow/comms/replies/:conversationId`, before `/payflow/comms/:communicationId`.
- `reply_kind`: `new`, `further` (wrote again), `reopened`, `reply_failed` (our answer did not arrive;
  `preview` is empty), `review_needed` (for reviewers; `preview` names the rules), `review_rejected` (for
  the writer only; `preview` is empty).
- **Read** is per user: `POST /payflow/notifications/{id}/read`, `POST /payflow/notifications/read-all`.
- **Resolved** is for everyone, when an agent answered (`agent_replied`) or closed (`closed`). A
  `review_needed` one also when it was decided (`approved`, `rejected`, `withdrawn`). Show
  "Resolved by Agent One". The automated acknowledgment resolves nothing.
- Who gets them: active users with `view_customer_replies` for that client and portfolio. Operations
  Admins see the list but are not notified.

---

## B11. FE only, nothing from this API

Email preview, SMS "Coming Soon", demo role switcher, loading and empty states, AI draft and intent
buttons (hide or disable them until the AI part exists).

## B12. Acceptance criteria

| FE story | AC | Section |
|---|---|---|
| Customer Replies | 1, 2, 3, 5, 11, 12 | B2, B1 (acknowledgment), B8 |
| | 4 | B3 |
| | 6 to 10 | B5 |
| | 13 | B4, B8 |
| | 14, 15, 16 | B6, B7 |
| | 17 | Error tables |
| | 19, 20, 21 (Reply Domain card) | B8 |
| Collection Agent | 1 to 8, 10 | B9, B1 |
| Notifications | 1 to 11 | B10 |
