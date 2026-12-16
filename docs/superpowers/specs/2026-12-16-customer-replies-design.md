# Customer Replies: inbox, acknowledgment, agent access, hold and notifications (BE design)

Status: approved. Updated after re-reading the latest Lovable commit (75283f8, "Added Replies inbox UI") and the role/access code; those changes are marked **(v2)**. Checked against the three FE stories; those changes are marked **(v3)**. Nothing is built yet.

Items marked **(call)** are my decisions, not something the team stated. Correct any of them.

## 1. Intent

A customer answers a collection email. Today that answer goes to the From mailbox and PayFlow never sees it. After this work:

- the answer lands in PayFlow, tied to the right client, account and conversation;
- every authorized agent sees the same shared inbox and can reply from it;
- if nobody replies within the client's waiting period (default 30 minutes), one fixed acknowledgment goes out;
- an agent can hold and resume the account's automated workflow;
- agents and supervisors get an in-app notification per customer reply.

It covers three stories: (1) inbound replies, conversations and acknowledgment, (2) Collection Agent role and access, (3) reply notifications. FE has three matching stories; this API gives each of their screens its data, and section 11.1 maps them. **(v3)**

### Goals
- No customer reply is lost, duplicated, or attached to the wrong account.
- No double agent reply, no acknowledgment loop, no automated workflow message sent during a hold.
- Existing users, reports, workflows and notifications behave exactly as before.

### Non-goals
- AI drafts, intent detection and AI audit metadata (separate subtask; only their permission codes are seeded here).
- Automatic AI replies, workflow changes based on reply content, assigning a conversation to one person, inbound SMS.
- Reading a client's Microsoft or Google mailbox.
- Virus scanning (needs a tool chosen by infrastructure; a hook is left for it).
- FE code. FE gets a handoff guide.

### Anti-goals
- A silent failure where replies vanish because DNS is incomplete.
- An opt-out, provincial hold or compliance rule being bypassed because "it is only a reply".

## 2. Constraints

- FastAPI, SQLAlchemy 2, PostgreSQL. No Alembic: `schema_sync.py` creates new tables and adds missing columns, but does **not** add indexes or unique constraints to existing tables. Anything that needs uniqueness goes in a new table.
- POST for create and update, `POST /.../delete` for deletes. No PATCH or PUT.
- The worker and web process are assumed to share one host disk, as they do for imports today.
- Two sending setups exist (`sender_identity_service.resolve_for_account`): Third Party clients send from PayFlow's SendGrid; First Party clients send from their own SendGrid with their own key.

## 3. Approaches

### Receiving replies
| Option | Trade-off |
|---|---|
| **Picked: `reply.<domain>` subdomain for both** | Third Party uses `reply.<payflow-domain>`, First Party uses `reply.<client-domain>`. Branding is right for both. Each First Party client must add one MX record. |
| One PayFlow subdomain for everyone | One DNS record in total, but First Party customers would see a PayFlow address. |
| Read the client's mailbox | The connection does not exist, and Gmail needs a yearly security assessment. |

**Decided by the team:** the subdomain for both. **Proposed and taken as accepted:** until a First Party client's subdomain is proven to work, their replies use the PayFlow address, then switch automatically.

### Identifying the conversation
| Option | Trade-off |
|---|---|
| **Picked: random token in the reply address, stored in the database (call)** | Exact match. Works even if the customer edits the subject or replies from another address. |
| Signed token without storage | Nothing to store, but mail systems may lowercase addresses and break the signature. |
| Match on subject or sender only | Guesses wrong when one person has several accounts. |

### Recording agent replies and acknowledgments
| Option | Trade-off |
|---|---|
| **Picked: new conversation tables (call)** | Delivery updates need a small addition to the SendGrid event handler, but existing counts, frequency limits, subject performance and adaptive decisions stay untouched. |
| Reuse the communications table | Less code, but replies would be counted as collection contacts and change existing reports and workflows. |

## 4. How a reply arrives

```
PayFlow email   From: collections@<client-domain>
                Reply-To: r-<token>@reply.<domain>
      |
customer presses Reply
      |
MX record of reply.<domain> -> SendGrid Inbound Parse -> POST our webhook
      |
verify signature -> save the raw email -> answer 200 -> queue a worker job
      |
job: detect auto-reply -> match -> conversation -> acknowledgment timer -> notification
```

SendGrid has no mailbox. It forwards each email to our webhook once, and PayFlow's database is where the email lives.

### 4.1 Reply domains (`payflow_inbound_endpoints`)
One row per receiving hostname: `client_id` (empty for PayFlow's own), `hostname` (unique), `endpoint_key` (random, unique, used in the webhook URL), `provider_policy_id`, `public_key`, `status`, `last_test_at`, `last_error`, `verified_at`.

Statuses: `dns_pending` -> `testing` -> `verified`, or `failed`.

Setup for a First Party client, started from its email settings:
1. The client's sending domain must already be verified. SendGrid requires the hostname to belong to an authenticated domain in that account.
2. PayFlow uses the client's stored API key to create the Inbound Parse setting (`POST /v3/user/webhooks/parse/settings`) with our webhook URL, create a signature policy (`POST /v3/user/webhooks/security/policies`), save the returned public key, and attach the policy to the setting.
3. PayFlow shows the one DNS record to add: `MX reply.<client-domain> -> mx.sendgrid.net, priority 10`.
4. "Test": PayFlow sends an email from its own SendGrid to `verify-<code>@reply.<client-domain>`. When it comes back through the webhook, the endpoint becomes `verified`. This proves DNS, SendGrid and our webhook together. If it has not arrived in 15 minutes, the status becomes `failed` with a message naming the MX record.

**(call)** One reply hostname per client, based on the primary From address's domain, even when the client has several sending domains. If the API key lacks permission for step 2, the error says so; the setting can be made by hand and its public key pasted in.

The same steps run once for PayFlow's own hostname (`INBOUND_REPLY_DOMAIN`), by an Operations Admin. **Decided by the team:** one PayFlow hostname, production only. No staging hostname. A hostname delivers to one server, so any other server leaves `INBOUND_REPLY_DOMAIN` empty and sends without a Reply-To. Setup never overwrites an existing Inbound Parse setting that points to another URL; it returns an error.

Warning shown in the UI and guide: the MX record goes on the **subdomain only**. Putting it on the main domain would break the client's normal company email.

### 4.2 Reply addresses (`payflow_reply_addresses`)
`token` (unique, 26 lowercase letters and digits), `client_id`, `account_id`, `communication_id` or `conversation_id`, `created_at`.

Every outgoing customer email (workflow, manual, agent reply, acknowledgment) gets a `Reply-To`. `send_collection_email` gains optional `reply_to`, `headers` and `attachments`; SMS, activation and password emails are unchanged.

| Client | Reply-To host |
|---|---|
| Third Party, or no client SendGrid | PayFlow's |
| First Party, endpoint `verified` | the client's |
| First Party, not yet verified | PayFlow's |
| PayFlow's own endpoint not verified either | no Reply-To (today's behaviour), and a warning is logged |

Emails sent before this ships, and mail written directly to the From address, are captured only if the client forwards them. Forwarded mail has no token and follows the matching rules below.

### 4.3 Webhook
`POST /webhooks/sendgrid/inbound/{endpoint_key}`

- Unknown key: 404. The signature is checked on the raw body with that endpoint's public key, using the same code as the existing event webhook: 401 if wrong. An endpoint without a key is accepted only outside production.
- The email and allowed attachments are saved in `payflow_inbound_emails`, then 200 is returned. All other work happens in a new worker job, `process_inbound_email`, which has the worker's normal retries.
- If saving fails, the answer is 500. SendGrid's docs do not say how long it retries, so saving is kept as small as possible.
- Duplicates: unique on (endpoint, message key). The key is the email's `Message-ID`, or a hash of its content when that is missing.

### 4.4 Automatic emails
Out-of-office replies, bounces and other automatic mail are recognised by `Auto-Submitted`, `X-Autoreply`, `Precedence: bulk/junk/auto_reply`, an empty return path, delivery-report content, or a `mailer-daemon`/`postmaster` sender. They are saved and shown in the history if a conversation already exists. They never open or reopen a conversation, change its status, start an acknowledgment, or notify anyone.

### 4.5 Matching
In this order, stopping at the first hit:
1. **Token** in the recipient address. A token from another client's endpoint is ignored, except that PayFlow's own endpoint accepts any client's token (the fallback case).
2. **Thread headers** (`In-Reply-To`, `References`) that point to a message already stored, within the endpoint's scope.
3. **Sender email**, only if exactly one account in the endpoint's scope has it.

Scope means the endpoint's client, or for PayFlow's endpoint all clients. Anything else is **unmatched**. When all possible accounts belong to one client, or the email came through a client's own endpoint, it carries that client and its authorized users can see it. Otherwise only Operations Admins can. A portfolio-restricted user sees it only when there are possible accounts and all of them are in their portfolios.

If the token matches but the email came from an address that is not on the account, it is still attached, marked `sender_differs`, and gets no acknowledgment.

### 4.6 Which conversation
**(call)** An account has at most one open conversation, enforced by the database.
- Open conversation exists: the reply joins it.
- Otherwise, if the reply's thread belongs to a closed conversation: that one reopens.
- Otherwise: a new conversation.

## 5. Conversations

### 5.1 Data
| Table | Holds |
|---|---|
| `payflow_conversations` | code, client, portfolio, account, customer email, subject, original communication, status, `version`, pending-since, last customer message time, last activity, acknowledgment fields (section 7), closed/reopened by and when |
| `payflow_conversation_messages` | kind (`customer`, `agent`, `ack`, `auto_reply`), direction, from, to, subject, text body, sanitized HTML, email Message-ID, send status, provider id and error, sender identity, agent user id, dispatch time, idempotency key |
| `payflow_conversation_attachments` | message or draft, file name, type, size, private storage path, status |
| `payflow_conversation_drafts` | one per user per conversation: sender, subject, body |
| `payflow_conversation_reads` | per user: last message read |
| `payflow_inbound_emails` | raw fields, endpoint, match status, candidates, linked by and when |
| `payflow_conversation_audit` | action, actor (empty = system), reason, details, time |

Automated collection emails are not copied. The history combines conversation messages with the account's existing email communications, from the original email onward, so the trail is complete without duplicates.

### 5.2 Status
- **Awaiting Agent Reply:** set by every customer reply and by manual reopen.
- **Agent Replied:** set only after SendGrid accepts the agent's email. If that email later bounces or is dropped, and it is still the latest reply, the conversation returns to Awaiting Agent Reply with the failure shown, and authorized users are notified again. No acknowledgment is sent in that case. **(call)**
- **Closed:** set by a user with permission. A new customer reply reopens it automatically.

`version` rises on each customer reply, agent reply, close and reopen. An acknowledgment does not change it, so it never blocks an agent who is typing.

### 5.3 Unmatched
Authorized users list unmatched emails, search accounts inside the same client, and link one. Linking records the user and time, puts the email in the account's conversation as a customer reply, and sends the notification. A person has now confirmed the match, so an acknowledgment timer starts from the moment of linking, as in Lovable. **(v2)** If linking creates a new conversation, replies go to the address the customer wrote from. Linking needs the Send Customer Responses permission, as in Lovable. Linking an already linked email returns 409.

### 5.4 Retention
The client's existing `communication_retention_days` applies from the conversation's last activity. Conversations that are not closed stay visible. As today, expired items are hidden, not deleted.

## 6. Agent reply

Request: subject, body, sender identity, attachments, include payment link, `expected_version`, `idempotency_key`.

1. Lock the conversation. Same idempotency key as before: return the earlier result.
2. `version` differs, or another reply is being sent: 409 with code `conversation_changed` and the current version. The agent's draft is kept.
3. Validate (below).
4. Save the message as `sending` and commit, then call SendGrid.
5. Accepted: message `sent`, status Agent Replied, pending acknowledgment suppressed, notifications resolved, draft deleted.
   Failed: message `failed` with the reason, status unchanged, acknowledgment timer continues, draft kept.

If the process dies between 4 and 5, a sweep marks the message `unconfirmed` after 10 minutes. It is never resent automatically. The agent is told it may have gone out and records `sent` or `not_sent` through an endpoint; a later delivery event from SendGrid settles it by itself. While a message is `unconfirmed`, no acknowledgment is sent and no second reply is accepted.

**Validation**
- The conversation is open and has an account. Closed returns 409.
- Sender: an enabled, verified identity of this client (or PayFlow's sender for Third Party). Default: the one used for the original email. If the account has a sender override (the customer reported or unsubscribed from one From address), the override is the default and the rejected address cannot be chosen. Acknowledgments follow the same rule.
- Recipient: fixed by the server and shown read-only, as in Lovable: the conversation's customer email. That is the account's email, or the address the customer wrote from when the conversation was created by linking an unmatched email. **(v2)**
- Body: the light formatting of Lovable's editor (`**bold**`, `_italic_`, `- ` bullets) is converted to escaped HTML for the email. Everything else is plain text. **(v2)**
- Validation messages use Lovable's wording, and all problems are returned together.
- Replies and acknowledgments get their own eligibility check, because the existing one (`evaluate_send_eligibility`) mixes outreach limits with legal restrictions:

| Check | Agent reply |
|---|---|
| Email channel off, no consent, provincial hold | refused |
| Compliance rule: block | refused, with the reason |
| Compliance rule that requires approval | waits for a reviewer inside Customer Replies; attorney representation, cease communication, bankruptcy, deceased, consent: refused **(v3, 2026-12-17)** |
| Legal contact limits (hours, days, holidays, contacts per 7 days) | waits for a reviewer, who sends or rejects it; an authorized compliance override removes the need **(v3, decided by the team)** |
| Client's "Prevent Communication" governance rules, including its weekly limit and stop-after-payment | not applied **(call)** |
| Resolved case, client's preferred sending hours, manual workflow hold | not applied **(call)** |

  The last two rows do not apply because the customer wrote first and is waiting for an answer.
- If the text offers a payment plan or partial payment the client has not enabled, the send is refused with that reason.

Replies are not counted as collection contacts.

**Attachments (call):** pdf, png, jpg, jpeg, docx, xlsx, csv, txt. Up to 10 MB each and 20 MB together. The real content must match the extension. Files are stored privately and downloaded only through an authorized endpoint. A disallowed file on an incoming email is not stored; its name and the reason are shown. Files are marked `not_scanned` until a scanner is added.

## 7. Acknowledgment

**Client settings** (`inbound_reply_settings`, new JSON column on the client): `enabled`, `wait_minutes` (default 30, 1 to 1440), `template`, `approved_by`, `approved_at`. Changing it needs the existing client configuration permission, and saving records the approval. It is read and saved through the existing client detail and client update endpoints, because the FE story reuses the existing save button. **(v3)** Until someone turns it on and saves, acknowledgment is **off** for that client, so no customer gets a text nobody approved. The API returns that truth (`enabled: false`) with the waiting period and text pre-filled, so saving the whole form without touching this section cannot switch it on by accident. **(v3)** **Open question 2**

Pre-filled text (from Lovable): "Thank you for contacting us. We have received your message, and our team will review your inquiry and respond as soon as possible."

When a customer reply starts a new pending inquiry, a worker job `send_acknowledgment` is scheduled for reply time plus waiting period. More replies before an answer keep the same timer. One acknowledgment per pending inquiry.

Just before sending, the job locks the conversation and checks again: still awaiting, not closed, not already acknowledged, setting still on, sender matches the account, sending still allowed by the section 6 table. The client's preferred sending hours do apply here and delay it. A manual workflow hold does not stop it, because it answers the customer and is not a collection message. If an agent's reply is in progress, it waits one minute and checks again.

| Status | When |
|---|---|
| Pending | timer running, or delayed by permitted hours (the due time moves) |
| Auto-Acknowledged | sent |
| Suppressed | an agent replied, or the conversation was closed |
| Blocked | opt-out, provincial hold, compliance rule or channel off |
| Failed | SendGrid refused it after retries |
| Not Applicable | setting off, unmatched, sender differs (token matched but the address is not on the account), automatic email |

Each change stores its time and reason. The due time follows the client's live settings, as in Lovable: saving a new waiting period recalculates timers still running, and turning the feature off stops them. **(v2)** If the customer is already opted out when the reply arrives, the status is Blocked at once. An acknowledgment never changes the conversation status or the notification. Acknowledgments carry `Auto-Submitted: auto-replied`, and one address gets at most 5 per day. **(call)** If SendGrid's answer is unknown (timeout), the acknowledgment is marked Failed, not retried, to avoid sending twice.

## 8. Hold and resume

`payflow_workflow_holds`: account, client, run reference, reason, remarks, held by/at, released by/at. One active hold per account, enforced by the database. Reasons: Already Paid, Balance Dispute, Wrong Customer / Account, Financial Hardship, Payment Arrangement Under Review, Other. Remarks are always optional, as in both stories and Lovable. **(v3)**

The hold is tied to the **account**, with the run as reference, because a new workflow version creates a new run and would otherwise escape it. Holding an account with no open run returns 409.

The hold is checked:
1. in `execute_step`, before the adaptive reassessment: the step is parked the same way existing holds park it;
2. in `send_workflow_step` for workflow sends, immediately before calling the provider;
3. in `resume_run` and `resume_released_holds` (the worker's automatic resume, which would otherwise undo the hold within seconds);
4. in `AdaptiveWorkflowService.reassess`: skipped, events stay unprocessed until resume.

A hold stops automated workflow email and SMS, and resending a failed workflow message. It does not stop agent replies, acknowledgments, or a manual email or SMS a user sends on purpose. **(call)**

It is a separate check, not part of `_account_execution_block_reason`, because that function also stops payment plan auto-charges, which a hold must not do. A message already handed to SendGrid when the hold is placed is not recalled.

**Resume** is refused with a reason if the case is resolved, closed or ineligible, nothing is owed, a provincial hold is on, or every enabled channel is permanently blocked (opt-out, compliance). A temporary block such as permitted hours or a message limit does not refuse it; the normal checks delay the message. On success the one parked step continues. Steps not yet due keep their schedule. Nothing accumulates, so no backlog is sent. Runs that are cancelled or waiting for human review are not restarted.

Closing a conversation never resumes a workflow.

## 9. Role and access

### 9.1 Permissions
New codes: `view_customer_replies`, `view_conversation_history`, `generate_ai_drafts`, `correct_customer_intent`, `send_customer_responses`, `close_conversations`, `hold_workflows`, `resume_workflows`, `view_ai_audit_trail`.

- **Collection Agent** (new built-in, client-scoped): the first eight, plus `view_client`, `view_customer_accounts`, `view_collection_cases`, `view_communications`.
- **Supervisor:** gets all nine, added once without resetting custom changes.
- **Operations Admin:** has everything, as today.

Editing the Collection Agent role cannot add client configuration, governance, rules, human review, user or role, workflow editing, integration, AI mode, general sending or AI audit permissions. The role can hold only its twelve permissions plus view-only ones (`view_workflows`, `view_human_reviews`, `view_operational_exceptions`, `view_analytics`). Anything else returns 400, this API's validation status. **(v2)** To let someone hold but not resume, create a custom role without `resume_workflows`.

A client still needs a real Supervisor to be activated; a Collection Agent does not count.

### 9.2 Portfolio access
New column `portfolio_restricted` (default false) on the existing user-client assignment, and a new table `payflow_user_portfolio_assignments` under it. Not restricted = all portfolios of that client, so existing users are unchanged. Restricted = only the listed portfolios; accounts without a portfolio are hidden. If a restricted user's last portfolio is deleted they see nothing for that client, never everything.

Set by an Operations Admin after the user is assigned to the client, through the endpoint in section 11. Not `manage_users`, so nobody can widen their own access, and not at user creation, because client assignment happens on the client page. **(v2)** Removing a user from a client and adding them again starts without a restriction.

A restricted user cannot change client-wide things (client settings, senders, client-wide workflows or rules, imports): 403.

One shared helper in `AccessContextService` gives the allowed portfolios and filters queries. It is applied to every existing endpoint that returns or changes account-level data (accounts, cases, communications, exports, reviews, exceptions, payments, dashboard numbers, unsubscribes) and to all new ones. Client-level items (rules, workflows) stay visible when they apply to the whole client or to an allowed portfolio. An id outside the user's portfolios returns 404, and all new endpoints return 404 for anything outside the user's scope. Existing endpoints keep their current 403 for another client. **(v2)**

This is the widest change in the work: client scope is checked in about 30 files.

## 10. Notifications

New type `customer_reply`, one per customer reply, linked to the message id. New columns on notifications: `details` (JSON), `resolved_at`, `resolved_reason`.

- **Who:** active, client-scoped users who hold `view_customer_replies` for that client and portfolio. Operations Admins see the inbox but are not notified. **(call)** The existing recipient rules for other types do not change, except that a portfolio-restricted user is left out of, and no longer shown, notifications about accounts outside their portfolios. No such users exist today.
- **Content:** conversation reference, customer name, account reference, client and portfolio, 110-character preview, received time. The acknowledgment due time and status, and the agent reply status, are read live from the conversation when the list is fetched. `reply_kind` is `new`, `further`, `reopened`, or `reply_failed` when an agent's email bounced, and resolved items carry who resolved them and how, because Lovable's bell shows both. **(v2)**
- **No duplicates:** created in the same transaction that marks the inbound email processed, so a retry cannot repeat it.
- **Read** is per user and changes nothing else. **Resolved** for everyone when an agent replies or the conversation is closed, not on acknowledgment.
- A user who loses access no longer sees earlier reply notifications.

Delivery is in-app only, through the existing list that FE already polls. No email. **(call)**

## 11. APIs

| Endpoint | Permission |
|---|---|
| `GET /conversations/summary`, `GET /conversations` (filters: text, client, portfolio, status, acknowledgment, unread, received from/to; paged) | view_customer_replies |
| `GET /conversations/{id}` (latest reply, status, acknowledgment, account quick view, hold) | view_customer_replies |
| `GET /conversations/{id}/messages` | view_conversation_history |
| `POST /conversations/{id}/read` | view_customer_replies |
| `GET`, `POST /conversations/{id}/draft`, `POST .../draft/delete` | send_customer_responses |
| `POST /conversations/{id}/attachments`, `POST .../attachments/{aid}/delete` | send_customer_responses |
| `GET /conversations/{id}/attachments/{aid}` | view_conversation_history |
| `GET /conversations/{id}/senders`, `POST /conversations/{id}/reply` | send_customer_responses |
| `POST /conversations/{id}/messages/{mid}/confirm` (`sent` or `not_sent`) | send_customer_responses |
| `POST /conversations/{id}/close`, `POST .../reopen` | close_conversations |
| `GET /conversations/{id}/activity` (operational audit, supervisory) | view_ai_audit_trail **(v2)** |
| `GET /inbound-emails/unmatched`, `GET /inbound-emails/{id}`, `GET .../candidates` | view_customer_replies |
| `POST /inbound-emails/{id}/associate` | send_customer_responses |
| `POST /accounts/{id}/workflow-hold` | hold_workflows |
| `POST /accounts/{id}/workflow-resume` | resume_workflows |
| `GET`, `POST /users/{id}/portfolio-access` | Operations Admin |
| `inbound_reply_settings` inside the existing `GET /clients/{id}` and `POST /clients/{id}/update` **(v3)** | as today: view_client / modify_client_configuration |
| `GET`, `POST /clients/{id}/reply-domain`, `POST .../test` | same as sender settings today |

Paths sit under the existing PayFlow router. Case Details adds: conversation reference, latest reply, conversation and acknowledgment status, and hold details. "Customer Replies" is a tab inside Communications, shown to users with `view_customer_replies`; no new menu item. **(v2)** Case Details also gives the number of conversations. Summary counts follow the same filters and access as the list.

Conversation detail also gives what Lovable's side panel shows: balance, delinquency stage, payment options with enabled/unavailable, payment portal link, workflow name, and the next scheduled communication ("Suspended" during a hold). Each agent message carries its response time in minutes. `intent` is returned empty until the AI subtask fills it.

### 11.1 What each FE story needs **(v3)**
| FE need | Where it comes from |
|---|---|
| Countdown and highlight near the deadline | every list row, conversation and notification has `acknowledgment`: `status`, `label`, `reason`, `due_at`, `minutes_left`, `urgent`. `urgent` uses Lovable's rule: minutes left at or under the larger of 5 and one fifth of the waiting period. The response also has `server_time`, so a wrong clock on the user's PC does not matter |
| "Another agent replied while you were typing" | FE re-reads `GET /conversations/{id}` and compares `version`; `last_agent_reply` says who and when. Sending with an old version returns 409 `conversation_changed` |
| Validation, blocked and changed states | errors on the new endpoints use `detail: {code, message, errors}`. Existing endpoints keep their plain text `detail` |
| Buttons by permission | conversation detail has `allowed_actions` (reply, close, reopen, hold, resume, associate, view_audit) for this user and client |
| Unmatched: search an account | `GET /inbound-emails/{id}/candidates?q=` searches name, account and case reference, limited to what the user may see |
| Assign agents to clients and portfolios | client assignment stays where it is today (`supervisor_user_ids`); each assigned user in the client response also shows role and portfolio access |
| Permission names on the role screen | FE story and Lovable wording: "View Customer Replies", "View Complete Conversation History", "Generate AI-Assisted Drafts", "Correct Customer Intent", "Draft and Send Customer Responses", "Close Customer Conversations", "Flag and Hold Workflows", "Resume Workflows", "View AI Interaction & Audit Trail" |
| First Party client sees its MX record and tests it | "Reply Domain" card beside the client's SendGrid settings, added to the FE Customer Replies story by the team: status, MX record, Setup, Test. Not in Lovable. Third Party clients do not see it |
| Notification opens the conversation | `link` is `/communications/replies/{conversation_id}` |

FE only, nothing needed from BE: preview window, SMS "Coming Soon", demo role switcher, loading and empty states.

## 12. Audit
Saved with actor and time: email received, matched, unmatched, linked; acknowledgment scheduled, sent, suppressed, blocked, failed; agent reply sent, blocked or failed; closed, reopened; hold, resume, refused resume. Message text is not copied into the audit or the server logs.

## 13. Build order
Built in one go, in this order, on one feature branch. Each part has its own tests.

1. Permissions, Collection Agent role, portfolio access
2. Reply domains, Reply-To, webhook, matching, conversations, unmatched
3. Agent reply, drafts, attachments
4. Acknowledgment and client settings
5. Hold and resume
6. Notifications, Case Details fields
7. `docs/CUSTOMER_REPLIES.md`: Part A backend changes, Part B FE guide. Then the full test suite.

**Tests that matter most:** duplicate webhook, forged signature, another client's token, one email on several accounts, out-of-office loop, two agents sending at once, acknowledgment racing an agent reply, hold surviving the worker sweep and a new workflow version, resume without backlog, ids from another client and portfolio, and unchanged behaviour for existing Supervisors and workflows.

## 14. Needed from the team
1. The PayFlow reply domain and its one MX record. The team adds it.
2. The public HTTPS URL of the production API for the webhook. Local testing uses saved sample emails.
3. Confirmation that First Party clients' SendGrid API keys may manage Inbound Parse. Otherwise it is set up by hand.

To check with one real email early in part 2: that SendGrid passes our `In-Reply-To`, `References` and `Auto-Submitted` headers, and that a `reply.` subdomain is accepted under an authenticated main domain. If threading headers are dropped, matching still works through the token; only grouping in the customer's mail app is affected.

### Open questions (the document states the safe default for each)
1. Do legal contact limits also apply to an agent's answer to a customer's own email? **Decided 2026-12-17:** the answer is not refused; it shows the broken rule and waits for a reviewer. Strict rules still refuse it.
2. Should acknowledgment be on for every client immediately? Default: no, only after the client's settings are saved once.

## 15. Left to the builder
Module and function names, index choices, response field names (stay close to Lovable), HTML sanitizer, file storage layout, how the portfolio helper is applied in each service.
