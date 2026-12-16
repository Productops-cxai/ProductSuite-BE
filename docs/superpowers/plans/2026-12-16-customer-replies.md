# Customer Replies Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Customer replies land in PayFlow as shared conversations that agents can answer, with a timed acknowledgment, workflow hold/resume, a Collection Agent role and bell notifications, shaped so FE can build its three stories straight from the API.

**Architecture:** SendGrid Inbound Parse posts each reply to our webhook, which stores it and queues a worker job. The job matches it to an account and updates new conversation tables. Agent replies and acknowledgments are separate from the existing communications table, so current reports, limits and workflows do not change. Portfolio access is one shared filter used by old and new endpoints.

**Tech Stack:** FastAPI, SQLAlchemy 2, PostgreSQL (SQLite in tests), existing Postgres job worker, SendGrid, httpx, stdlib `email` and `html.parser`. No new dependencies.

**Spec:** `docs/superpowers/specs/2026-12-16-customer-replies-design.md`. Read it with this plan; section numbers below (§) refer to it.

## The work at a glance

| # | Task | Result |
|---|---|---|
| **A** | **Access** | |
| 1 | Permissions and Collection Agent role | 9 permissions, new built-in role, guard |
| 2 | Portfolio access: data, helper, endpoints | admin can limit a user to portfolios |
| 3 | Portfolio filter on existing reads | lists, details, numbers, exports |
| 4 | Portfolio filter on existing writes and old notifications | no change outside the portfolio |
| **B** | **Receiving** | |
| 5 | Tables and private file storage | all new tables, cleanup on delete |
| 6 | Reply domain setup and test | `reply.<domain>` per client and for PayFlow |
| 7 | Reply-To on every outgoing customer email | token in each email |
| 8 | Webhook and email parsing | email stored once, safely |
| 9 | Matching, conversations, status | reply reaches the right account |
| 10 | Inbox APIs and unmatched linking | FE list, trail, quick view, link |
| **C** | **Answering** | |
| 11 | Eligibility, senders, drafts, attachments | all checks before a send |
| 12 | Send reply, double-send protection, delivery events | agent answers from PayFlow |
| 13 | Acknowledgment and client settings | automatic message after the wait |
| **D** | **Workflow and bell** | |
| 14 | Hold | automated messages stop |
| 15 | Resume | continues without backlog |
| 16 | Reply notifications | bell for agents and supervisors |
| 17 | Case Details fields and activity | case page and audit |
| **E** | **Finish** | |
| 18 | `docs/CUSTOMER_REPLIES.md`, full test suite | FE guide, everything green |

## Global Constraints

- Backend only. Never edit `ProductSuite-FE`. FE gets one file: `docs/CUSTOMER_REPLIES.md`.
- POST for create and update, `POST /.../delete` for deletes. No PATCH or PUT in our API. (SendGrid's own API needs PATCH once, Task 6.)
- No Alembic. New tables come from `create_all`; new columns on existing tables must be nullable, or boolean with default false. Uniqueness only on new tables.
- Partial unique indexes use both `postgresql_where` and `sqlite_where`, so tests enforce them too.
- Role code `collection_agent`. Permission codes: `view_customer_replies`, `view_conversation_history`, `generate_ai_drafts`, `correct_customer_intent`, `send_customer_responses`, `close_conversations`, `hold_workflows`, `resume_workflows`, `view_ai_audit_trail`.
- Conversation statuses, exact: `Awaiting Agent Reply`, `Agent Replied`, `Closed`.
- Acknowledgment codes: `pending`, `auto_acknowledged`, `suppressed`, `blocked`, `failed`, `not_applicable`. Labels: `Pending`, `Auto-Acknowledged`, `Suppressed — Agent Replied`, `Blocked`, `Failed`, `Not Applicable`. Closing also gives `suppressed`, label `Suppressed`.
- Hold reasons, exact: `Already Paid`, `Balance Dispute`, `Wrong Customer / Account`, `Financial Hardship`, `Payment Arrangement Under Review`, `Other`. Remarks always optional.
- New endpoints: errors are `detail: {"code", "message", "errors"}`; anything outside the user's scope is 404; a missing permission is 403. Existing endpoints keep plain text `detail` and 403 for another client; 404 for a portfolio outside scope.
- Never put message text, email addresses or customer names in server logs or audit rows. Use ids.
- Never write a "customer reply" entry to the communications timeline: `workflow_condition_runtime.customer_response` would react to it.
- Use made-up names in tests and docs ("CLIENT X", `jane@example.com`). Never copy names from Lovable's sample data.
- Per task run only that task's tests. The full suite (about 9 minutes) runs once, in Task 18.
- Work on branch `feature/customer-replies`, created from `develop`. One local commit per task, message ending with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`. No push and no PR until the user asks.
- Tests run with `venv/Scripts/python -m pytest <file> -q`.

## Review Focus

1. A customer's mail app sends HTML only, or an old character set (accents in French names): the trail shows readable text, not tags or broken letters. → Task 8
2. The reply quotes our whole original email: preview and notification show the customer's own words. → Task 8
3. Two replies from one customer are processed at the same moment: one conversation with two messages, not an error or two conversations. → Task 9
4. An email with a very large or forbidden attachment: the text is still saved and shown, with the refused file's name and reason. → Task 8
5. An Operations Admin deletes a client or portfolio that has conversations: the delete still works and leaves nothing behind. → Task 5

## File Structure

New, under `app/`:

| File | Responsibility |
|---|---|
| `infrastructure/database/models/replies.py` | all new tables; imported by `models/__init__.py` |
| `infrastructure/email/sendgrid_inbound.py` | SendGrid Inbound Parse API calls |
| `infrastructure/storage/private_files.py` | save, open, delete private files |
| `modules/payflow/services/portfolio_scope.py` | who may see which portfolio |
| `modules/payflow/services/workflow_hold_service.py` | hold and resume |
| `modules/payflow/services/replies/endpoints.py` | reply domains |
| `.../replies/addresses.py` | Reply-To tokens |
| `.../replies/parser.py` | raw email to clean fields; automatic-mail detection; file checks |
| `.../replies/matching.py` | find the account |
| `.../replies/state.py` | every conversation change (receive, replied, close, reopen) and audit |
| `.../replies/inbound.py` | the worker job that ties these together |
| `.../replies/queries.py` | lists, detail, trail, counts |
| `.../replies/eligibility.py` | may we email this customer an answer |
| `.../replies/compose.py` | senders, drafts, attachments, body formatting |
| `.../replies/sending.py` | send, confirm, delivery events |
| `.../replies/acknowledgment.py` | timer, send, statuses |
| `.../replies/notifications.py` | bell entries |
| `modules/payflow/inbound_webhook.py`, `reply_routes.py`, `reply_schemas.py` | HTTP |

Tests: `tests/replies_support.py` (shared fixtures), then one `tests/test_replies_*.py` per task.

---

## Part A: Access

### Task 1: Permissions and Collection Agent role

**Files:**
- Modify: `app/shared/enums.py` (`PayflowRoleCode.COLLECTION_AGENT`), `app/infrastructure/database/seeder.py`, `app/modules/payflow/service.py` (`create_role`, `update_role`, catalog group label), `app/modules/payflow/services/client_service.py` (`_supervisors` and the activation blockers)
- Create: `tests/replies_support.py`, `tests/test_replies_role.py`

**Interfaces:**
- Produces: `COLLECTION_AGENT_PERMISSIONS: tuple[str, ...]` (12) and `COLLECTION_AGENT_ALLOWED: frozenset[str]` (those plus `view_workflows`, `view_human_reviews`, `view_operational_exceptions`, `view_analytics`) in `app/shared/payflow_permissions.py`.
- Produces test fixtures: `reply_world(db_session)` with CLIENT X (portfolios North, South), CLIENT Y, one account in each, all roles seeded; `token_for(role_code, clients, portfolios=None) -> str`.

- [ ] **Step 1: Write failing tests** in `tests/test_replies_role.py`

```python
def test_seed_creates_role_with_twelve_permissions():      # set(codes) == set(COLLECTION_AGENT_PERMISSIONS); built-in; client_scoped
def test_supervisor_gets_nine_codes_once():                # remove hold_workflows from Supervisor, seed again -> still removed
def test_existing_custom_role_with_same_code_is_adopted(): # extra "edit_client" gone, is built-in, its users keep the role
def test_agent_role_rejects_forbidden_permission():        # update with "modify_governance" -> 400, role unchanged
def test_agent_role_accepts_view_workflows():              # 200
def test_client_with_only_an_agent_cannot_be_activated():  # supervisor blocker still listed
def test_permission_names_match_fe_story():                # names in §11.1, group label "Customer Replies"
```

- [ ] **Step 2: Run, expect FAIL** (`COLLECTION_AGENT` missing): `venv/Scripts/python -m pytest tests/test_replies_role.py -q`
- [ ] **Step 3: Seed and guard.** Supervisor gets the new codes only when the permission row is created in that same run; do not add them to the existing additive list, which re-adds on every start. The guard compares requested codes with `COLLECTION_AGENT_ALLOWED` and names the refused ones in the message.
- [ ] **Step 4: Activation.** Collection Agents stay visible among a client's assigned users but do not satisfy the "needs a supervisor" check. Custom client-scoped roles count as they do today.
- [ ] **Step 5: Run, expect PASS**, plus `tests/test_security_gaps.py tests/test_client_gaps.py`
- [ ] **Step 6: Commit** `Add Collection Agent role and customer reply permissions`

### Task 2: Portfolio access: data, helper, endpoints

**Files:**
- Modify: `models/__init__.py` (`portfolio_restricted` on `PayflowUserClientAssignmentModel`), `client_service.py` (`_supervisors` output, `delete_portfolio`)
- Create: `models/replies.py` (`PayflowUserPortfolioAssignmentModel`: `assignment_id`, `portfolio_id`, unique together), `services/portfolio_scope.py`, `reply_routes.py`, `reply_schemas.py`, `tests/test_replies_portfolio_access.py`

**Interfaces:**
- Produces:

```python
class PortfolioScope:
    def is_restricted(self, client_id: int) -> bool
    def allows(self, client_id: int, portfolio_id: int | None) -> bool
    def clause(self, client_col, portfolio_col) -> ColumnElement[bool]
    def account_clause(self, client_col, account_id_col, *, null_visible: bool = False) -> ColumnElement[bool]
class AccessContextService:
    def portfolio_scope(self, user: UserModel) -> PortfolioScope
    def assert_account_in_scope(self, user: UserModel, account: PayflowAccountModel) -> None   # NotFoundError
    def assert_client_wide(self, user: UserModel, client_id: int) -> None                      # ForbiddenError when restricted
```

- `GET` and `POST /users/{id}/portfolio-access`; body and response: `{"clients": [{"client_id": 1, "restricted": true, "portfolio_ids": [3]}]}`. Operations Admin only.
- New-style errors: `ReplyError(code, message, errors=None, status)` and `map_reply_error` in `reply_schemas.py`, used by every later route.

- [ ] **Step 1: Write failing tests**

```python
def test_unrestricted_user_sees_every_portfolio():            # allows(x, north) and allows(x, None)
def test_restricted_user_sees_only_listed():                  # north True, south False, None False
def test_restricted_with_no_portfolios_sees_nothing():        # after deleting North: still restricted, allows(...) False
def test_restriction_on_one_client_does_not_affect_another():
def test_only_operations_admin_can_set_access():              # Supervisor with manage_users -> 403
def test_portfolio_of_other_client_rejected():                # 400, code "portfolio_not_in_client"
def test_unassigned_client_rejected():                        # 400, code "client_not_assigned"
def test_client_response_shows_role_and_portfolio_access():   # assigned user has role_code, portfolio_restricted, portfolio_ids
```

- [ ] **Step 2: Run, expect FAIL**
- [ ] **Step 3: Implement.** `clause` is, for each restricted client `c`: `or_(client_col.is_(None), client_col != c, portfolio_col.in_(allowed_c))`, combined with `and_`; with no restriction it is `true()`, so existing users' queries do not change. `account_clause` uses a subquery on accounts, because old communications have no portfolio id.
- [ ] **Step 4: Run, expect PASS**
- [ ] **Step 5: Commit** `Add portfolio access for client-scoped users`

### Task 3: Portfolio filter on existing reads

**Files:**
- Modify (read paths): `account_service.py`, `communication_service.py`, `communication_export_service.py`, `payment_link_service.py`, `payment_outcome_service.py`, `payment_reconciliation_service.py`, `email_preference_service.py`, `compliance/evaluation_service.py`, `compliance/override_service.py`, `review_service.py`, `operational_exception_service.py`, `dashboard_service.py`, `strategy_service.py`, `rule_service.py`, `email_subject_service.py`, `email_subject_ai.py`, `ai_eval_export_service.py`, `workflow_execution_service.py` (`list_worker_logs`, `list_runs`, `get_run`), adaptive decision reads, client portfolio and run routes in `routes.py`
- Create: `tests/test_replies_portfolio_reads.py`

**Interfaces:** Consumes `PortfolioScope` from Task 2. Nothing new produced.

- [ ] **Step 1: List the places.** `rg -n "client_ids|can_see_client|_assert_view" app/modules/payflow` and write each hit into the test's parameter list: filtered, client-wide, or not account data (with the reason in a comment). Nothing is skipped silently.
- [ ] **Step 2: Write failing tests**, one parametrized over the list endpoints and one over the detail endpoints

```python
@pytest.mark.parametrize("path", LIST_PATHS)
def test_restricted_user_list_excludes_other_portfolio(path):   # South's marker text absent, North's present
@pytest.mark.parametrize("path", DETAIL_PATHS)
def test_restricted_user_gets_404_for_other_portfolio(path):
def test_dashboard_numbers_count_only_allowed_portfolio():
def test_export_contains_only_allowed_portfolio():
def test_restricted_user_with_no_accounts_gets_zero_not_client_total():  # dashboard falls back to client ids today
def test_client_wide_rule_and_workflow_stay_visible():
def test_unrestricted_supervisor_results_unchanged():           # same ids before and after
def test_other_client_still_403():
```

- [ ] **Step 3: Run, expect FAIL; implement; run, expect PASS**, plus `tests/test_security_gaps.py tests/test_compliance_api.py tests/test_lovable_alignment_p1.py tests/test_email_subject_performance.py`
- [ ] **Step 4: Commit** `Apply portfolio access to existing reads`

### Task 4: Portfolio filter on existing writes and notifications

**Files:**
- Modify: write paths of the Task 3 services, `_assert_client_permission` and `_assert_client_update_fields` in `routes.py`, `sender_routes.py`, `import_service.py`, `notification_service.py`, `models/__init__.py` (nullable `account_id` on `PayflowNotificationModel`)
- Create: `tests/test_replies_portfolio_writes.py`

**Interfaces:**
- Produces: `notify(..., account_id: int | None = None)`; the callers that know an account pass it.

- [ ] **Step 1: Write failing tests**

```python
@pytest.mark.parametrize("path,body", ACCOUNT_WRITES)    # manual email, payment link, review decision, override, exception resolve, resend, run retry
def test_restricted_user_cannot_change_other_portfolio(path, body):     # 404 and nothing changed
@pytest.mark.parametrize("path,body", CLIENT_WIDE_WRITES)  # client update, sender add, client-wide rule or workflow, import
def test_restricted_user_cannot_change_client_wide_things(path, body):  # 403
def test_restricted_user_can_act_in_own_portfolio():
def test_review_cannot_be_assigned_to_user_without_portfolio():
def test_restricted_user_not_notified_about_other_portfolio():
def test_old_notification_without_account_hidden_from_restricted_user():  # client-level types stay visible
def test_unrestricted_supervisor_notifications_unchanged():
```

- [ ] **Step 2: Run, expect FAIL; implement with `assert_account_in_scope` and `assert_client_wide`; run, expect PASS**, plus `tests/test_security_gaps.py tests/test_client_gaps.py tests/test_engine_human_review.py`
- [ ] **Step 3: Commit** `Apply portfolio access to existing writes and notifications`

---

## Part B: Receiving

### Task 5: Tables and private file storage

**Files:**
- Modify: `models/replies.py`, `models/__init__.py` (`inbound_reply_settings` JSON on client; `details` JSON, `resolved_at`, `resolved_reason` on notification), `client_service.py` (`delete_client`, `delete_portfolio`), `app/core/config.py`, `.gitignore`, `.env.example`
- Create: `infrastructure/storage/private_files.py`, `tests/test_replies_tables.py`

**Interfaces:**
- Produces models, fields as in §4.1, 4.2, 5.1, 8: `PayflowInboundEndpointModel` (also `verify_code`, `test_started_at`), `PayflowReplyAddressModel`, `PayflowInboundEmailModel`, `PayflowConversationModel`, `PayflowConversationMessageModel`, `PayflowConversationAttachmentModel`, `PayflowConversationDraftModel`, `PayflowConversationReadModel`, `PayflowConversationAuditModel`, `PayflowWorkflowHoldModel`.
- Conversation acknowledgment fields: `ack_status`, `ack_reason`, `ack_due_at`, `ack_at`, `ack_cycle` (int, goes up with each new pending inquiry).
- Message `send_status`: `received`, `sending`, `sent`, `failed`, `unconfirmed`.
- Unique: endpoint `hostname`, `endpoint_key`; address `token`; inbound `(endpoint_id, message_key)`; conversation `code`; message `(conversation_id, idempotency_key)` where not null; draft and read `(conversation_id, user_id)`; one conversation per `account_id` where `status != 'Closed'`; one hold per `account_id` where `released_at IS NULL`.
- Settings: `INBOUND_REPLY_DOMAIN: str = ""`, `PRIVATE_STORAGE_DIR: str = "private_storage"`.

```python
def save_private(folder: str, data: bytes) -> str          # returns a random relative path, never the customer's file name
def open_private(path: str) -> bytes                       # NotFoundError when missing or outside the folder
def delete_private(path: str) -> None
```

- [ ] **Step 1: Write failing tests**

```python
def test_second_open_conversation_for_account_rejected():    # IntegrityError; allowed once the first is Closed
def test_second_active_hold_rejected():
def test_same_email_twice_on_one_endpoint_rejected():
def test_private_path_cannot_escape_folder():                # "../.env" -> NotFoundError
def test_private_files_not_served_under_uploads():           # GET /uploads/../private_storage/x -> 404
def test_delete_client_removes_conversations_and_files():    # 200; no rows left in any new table; file gone
def test_delete_portfolio_keeps_conversations_of_moved_accounts():
def test_schema_sync_adds_columns_to_old_database():         # existing notification row still loads
```

- [ ] **Step 2: Run, expect FAIL; implement; run, expect PASS**
- [ ] **Step 3: Commit** `Add conversation tables and private file storage`

### Task 6: Reply domain setup and test

**Files:**
- Create: `infrastructure/email/sendgrid_inbound.py`, `services/replies/endpoints.py`, `tests/test_replies_domain.py`
- Modify: `reply_routes.py`, `app/worker/loop.py` (`run_maintenance`)

**Interfaces:**
- Consumes: `email_provider_service.decrypt_api_key(client_id)`, `sendgrid_domain_auth` httpx pattern.
- Produces:

```python
# sendgrid_inbound.py
def create_parse_setting(api_key: str, *, hostname: str, url: str) -> None      # send_raw True, spam_check False; existing setting with our url is success
def create_signature_policy(api_key: str, *, name: str) -> tuple[str, str]      # (policy id, public key)
def attach_policy(api_key: str, *, hostname: str, policy_id: str) -> None       # PATCH, SendGrid's own API
# endpoints.py
class InboundEndpointService:
    def setup(self, client_id: int | None, *, public_key: str | None = None) -> PayflowInboundEndpointModel
    def start_test(self, client_id: int | None) -> PayflowInboundEndpointModel
    def complete_test(self, endpoint: PayflowInboundEndpointModel, code: str) -> bool
    def expire_tests(self) -> int                                                # 15 minutes -> failed
    def host_for(self, client: PayflowClientModel | None) -> PayflowInboundEndpointModel | None   # table in §4.2
```

- Routes: `GET`, `POST /clients/{id}/reply-domain`, `POST /clients/{id}/reply-domain/test`, and the same under `/reply-domain` for PayFlow's own (Operations Admin). Response: `hostname`, `status`, `mx: {host, value: "mx.sendgrid.net", priority: 10}`, `warning`, `last_error`, `verified_at`, `active_hostname`. Never the key, the endpoint key or the verify code.

- [ ] **Step 1: Write failing tests** (SendGrid faked with `httpx.MockTransport`)

```python
def test_setup_uses_client_key_and_returns_mx_record():     # reply.client-x.example, priority 10, status dns_pending
def test_setup_needs_verified_sending_domain():              # 400 code "sending_domain_not_verified", SendGrid not called
def test_missing_api_permission_explains_manual_way():       # SendGrid 403 -> 400 code "sendgrid_permission_missing"; POST with public_key then works
def test_setup_twice_keeps_one_endpoint():
def test_existing_setting_for_other_url_not_overwritten():   # 409 code "hostname_in_use"
def test_test_email_marks_verified():                        # sent from PayFlow's key to verify-<code>@host
def test_test_times_out_after_15_minutes_naming_mx():
def test_first_party_uses_payflow_host_until_verified():     # then its own
def test_third_party_uses_payflow_host():
def test_no_verified_endpoint_gives_none():
def test_failed_retest_of_verified_domain_falls_back():
```

- [ ] **Step 2: Run, expect FAIL; implement; run, expect PASS**
- [ ] **Step 3: Commit** `Add reply domain setup and verification`

### Task 7: Reply-To on every outgoing customer email

**Files:**
- Create: `services/replies/addresses.py`, `tests/test_replies_reply_to.py`
- Modify: `collection_provider.py` (`send_collection_email`, `_send_via_sendgrid`, `_send_via_smtp`), `communication_service.py` (around line 1348)

**Interfaces:**
- Consumes: `InboundEndpointService.host_for`.
- Produces:

```python
def reply_to_for(db, *, client, account, communication_id: int | None = None, conversation_id: int | None = None) -> str | None
    # "r-<26 lowercase letters/digits>@host"; secrets module; reused for the same communication or conversation
def find_token(addresses: list[str]) -> str | None        # any letter case, "Name <addr>" accepted
send_collection_email(..., reply_to: str | None = None, headers: dict[str, str] | None = None,
                      attachments: list[EmailAttachment] | None = None, html_body: str | None = None)
EmailAttachment = dataclass(filename: str, content_type: str, content: bytes)
```

- `html_body` is wrapped in the existing branded layout, without balance block or Pay Now button, for email types `conversation_reply` and `conversation_ack`.

- [ ] **Step 1: Write failing tests**

```python
def test_workflow_and_manual_emails_carry_reply_to():       # SendGrid payload reply_to.email matches ^r-[a-z0-9]{26}@
def test_resend_gets_its_own_token():
def test_find_token_ignores_case_and_display_name():
def test_no_endpoint_sends_without_reply_to_and_warns():    # email still sent, warning logged without addresses
def test_token_failure_never_stops_the_email():
def test_activation_email_has_no_reply_to():
def test_attachments_and_headers_reach_sendgrid_and_smtp():
def test_conversation_email_has_no_balance_or_pay_button():
```

- [ ] **Step 2: Run, expect FAIL; implement; run, expect PASS**, plus `tests/test_client_sendgrid.py tests/test_email_preference_resubscribe.py`
- [ ] **Step 3: Commit** `Add Reply-To tokens to customer emails`

### Task 8: Webhook and email parsing

**Files:**
- Create: `inbound_webhook.py`, `services/replies/parser.py`, `tests/test_replies_webhook.py`, `tests/test_replies_parser.py`, sample emails in `tests/samples/inbound/*.eml`
- Modify: `app/main.py` (router), `app/shared/enums.py` (`PayflowWorkflowJobType.PROCESS_INBOUND_EMAIL`, `SEND_ACKNOWLEDGMENT`)

**Interfaces:**
- Consumes: `_verify_with_key` from `sendgrid_webhook.py`; `save_private`.
- Produces:

```python
def form_parts(content_type: str, raw: bytes) -> dict[str, bytes]
def parse_email(raw_mime: bytes, envelope_to: list[str]) -> ParsedEmail
@dataclass
class ParsedEmail:
    message_id: str | None; from_email: str; from_name: str | None; recipients: list[str]
    subject: str; text: str; new_text: str; html: str | None      # new_text = without quoted history; html sanitized
    in_reply_to: str | None; references: list[str]; is_automatic: bool; sent_at: datetime | None
    files: list[ParsedFile]                                       # name, type, size, content | None, refused_reason | None
def check_file(name: str, content: bytes) -> str | None           # None = allowed; limits in §6
def message_key(raw_mime: bytes) -> str                           # Message-ID, else sha256 of content
```

- `POST /webhooks/sendgrid/inbound/{endpoint_key}`; stores the raw email with `save_private("inbound", ...)`, adds the row, queues the job with payload `{"inbound_email_id": id}`.

- [ ] **Step 1: Write failing webhook tests**

```python
def test_valid_signature_saves_and_queues_once():           # 200; 1 row; 1 job
def test_same_email_again_is_200_without_second_row_or_file():
def test_wrong_signature_401_and_nothing_saved():
def test_unknown_key_404():
def test_key_from_another_endpoint_401():
def test_missing_public_key_refused_in_production():        # accepted when APP_ENV is not production
def test_save_failure_is_500_and_leaves_no_file():
def test_verify_code_email_completes_test_and_is_not_queued():
def test_email_over_size_limit_still_saved():               # 25 MB attachment -> 200
```

- [ ] **Step 2: Write failing parser tests**

```python
def test_html_only_email_gives_readable_text():             # "<p>Hi<br>there</p>" -> "Hi\nthere"
def test_latin1_french_email_keeps_accents():               # "Réponse à votre courriel"
def test_new_text_drops_quoted_history():                   # Gmail, Outlook, Apple and French "Le ... a écrit :" samples
def test_reply_that_is_only_a_quote_keeps_full_text():      # new_text is never empty when text is not
@pytest.mark.parametrize("sample", ["ooo", "bounce", "precedence_bulk", "x_autoreply", "mailer_daemon", "empty_return_path"])
def test_automatic_mail_detected(sample):
def test_person_writing_auto_in_subject_is_not_automatic():
def test_script_and_remote_images_removed_from_html():      # no script, on*, javascript:, http img
def test_exe_renamed_to_pdf_refused():                      # "File content does not match its type"
def test_oversized_file_refused_but_text_kept():            # > 10 MB each, > 20 MB together
def test_file_name_cannot_contain_a_path():                 # "../../a.pdf" -> "a.pdf"
def test_broken_email_does_not_raise():
```

- [ ] **Step 3: Run, expect FAIL; implement.** Read the raw body first (the signature covers it). `form_parts` uses the stdlib `email` parser on `Content-Type` plus body, not Starlette's form, so original bytes and character sets survive. The sanitizer is an allow-list built on `html.parser`. docx and xlsx are checked by opening the zip and finding `word/` or `xl/`.
- [ ] **Step 4: Run, expect PASS; commit** `Add inbound email webhook and parser`

### Task 9: Matching, conversations, status

**Files:**
- Create: `services/replies/matching.py`, `state.py`, `inbound.py`, `tests/test_replies_matching.py`, `tests/test_replies_state.py`
- Modify: `app/worker/handlers.py`, `workflow_execution_service.py` (`on_job_failed_for_good`)

**Interfaces:**
- Consumes: `ParsedEmail`, `find_token`.
- Produces:

```python
@dataclass
class Match: account: PayflowAccountModel | None; method: str; sender_differs: bool; candidate_account_ids: list[int]; client_id: int | None; thread_conversation_id: int | None; communication_id: int | None
def match_email(db, endpoint, parsed) -> Match
class ConversationState:                          # every method locks the row, writes audit, does not commit
    def receive(self, account, parsed, *, inbound_email, match, linked_by: UserModel | None = None) -> PayflowConversationMessageModel
    def mark_agent_replied(self, conversation, message) -> None
    def back_to_awaiting(self, conversation, message, reason: str) -> None
    def close(self, conversation, user) -> None
    def reopen(self, conversation, user) -> None
    def audit(self, conversation, action: str, *, user=None, reason=None, details=None) -> None
    on_change: hooks called in order: acknowledgment (Task 13), notifications (Task 16)
def process_inbound_email(db, inbound_email_id: int) -> None
```

- [ ] **Step 1: Write failing matching tests**

```python
def test_token_wins_over_sender_email():
def test_other_clients_token_on_client_endpoint_ignored():    # falls to the next rule
def test_payflow_endpoint_accepts_any_clients_token():
def test_thread_header_matches_without_token():
def test_unique_sender_email_matches():
def test_email_on_two_accounts_is_unmatched_with_candidates():
def test_client_endpoint_never_matches_other_client():
def test_token_with_different_sender_attached_and_flagged():  # sender_differs True, ack not_applicable
```

- [ ] **Step 2: Write failing state tests**

```python
def test_first_reply_creates_awaiting_conversation():         # version 1, code set, pending_since set
def test_next_reply_joins_open_conversation():
def test_reply_to_closed_thread_reopens_it():                 # reopened_at set, same id
def test_reply_to_other_thread_after_close_starts_new():
def test_two_replies_at_same_moment_make_one_conversation():  # unique index hit -> second joins
def test_automatic_email_added_without_status_change():       # and never creates a conversation
def test_job_run_twice_adds_one_message():
def test_raw_file_deleted_after_processing():
def test_job_out_of_retries_shows_email_as_unmatched():       # match_status "unmatched", error noted, text kept
def test_closed_then_manual_reopen_is_awaiting():
def test_no_communication_row_or_timeline_entry_written():
def test_logs_contain_no_address_or_text(caplog):
```

- [ ] **Step 3: Run, expect FAIL; implement** (create inside a savepoint; on `IntegrityError` load the open conversation); **run, expect PASS**, plus `tests/test_worker_reliability.py`
- [ ] **Step 4: Commit** `Match inbound emails and keep conversations`

### Task 10: Inbox APIs and unmatched linking

**Files:**
- Create: `services/replies/queries.py`, `tests/test_replies_inbox_api.py`, `tests/test_replies_unmatched.py`
- Modify: `reply_routes.py`, `reply_schemas.py`, `app/main.py`

**Interfaces:**
- Produces endpoints in §11 for `conversations` (summary, list, detail, messages, read, close, reopen, attachment download) and `inbound-emails`.
- Query: `q`, `client_id`, `portfolio_id`, `status`, `ack_status`, `unread`, `received_from`, `received_to`, `page`, `page_size` (20, max 100). List response: `items`, `total`, `page`, `page_size`, `server_time`. Order: latest received first.
- Row: `id`, `code`, `customer_name`, `customer_email`, `account_id`, `account_reference`, `client`, `portfolio`, `subject`, `preview` (110 characters of `new_text`), `latest_received_at`, `unread_count`, `status`, `acknowledgment`, `channel` ("Email").
- `acknowledgment_view(conversation, settings, now) -> dict` with `status`, `label`, `reason`, `due_at`, `minutes_left`, `urgent` (§11.1).
- Detail adds: `version`, `last_agent_reply {user_name, at}`, `closed_by`, `closed_at`, `reopened_at`, `intent: null`, `account` (balance, `delinquency_stage`, `payment_options [{label, enabled}]`, `payment_link`, workflow name and status, next scheduled communication), `hold`, `allowed_actions`.
- Trail item: `id`, `kind` (`workflow`, `customer`, `agent`, `ack`, `auto_reply`), `sender_label`, `agent_name`, `from`, `to`, `subject`, `text`, `html`, `at`, `send_status`, `failure_reason`, `response_minutes`, `attachments`.

- [ ] **Step 1: Write failing inbox tests**

```python
def test_agents_of_one_client_see_the_same_list_and_trail():
def test_summary_matches_list_for_same_filters():
@pytest.mark.parametrize("q", ["customer name", "account ref", "email", "subject"])
def test_search(q):
def test_filters_combine():                                  # client + portfolio + status + ack + dates
def test_received_to_includes_that_whole_day():
def test_unread_is_per_user_and_read_changes_nothing_else():
def test_trail_mixes_original_emails_and_messages_in_order():  # from the original email onward
def test_failed_reply_not_shown_as_sent():
def test_other_client_and_other_portfolio_are_404():           # every endpoint, by id
def test_without_history_permission_trail_is_403_but_list_works():
def test_retention_hides_old_closed_but_not_open():
def test_download_needs_access_and_sends_attachment_header():
def test_stage_by_days_past_due():   # 1-30 "Early stage (1–30 days past due)", 31-90 "Mid stage (31–90 days past due)", 91+ "Late stage (91+ days past due)", unknown null
def test_no_payment_link_when_nothing_owed():
def test_allowed_actions_follow_permissions_and_status():
def test_close_asks_for_permission_and_twice_is_409():
```

- [ ] **Step 2: Write failing unmatched tests**

```python
def test_client_endpoint_email_visible_to_that_client_only():
def test_unknown_client_email_visible_to_operations_admin_only():
def test_restricted_user_sees_it_only_if_all_candidates_allowed():
def test_candidate_search_stays_in_client_and_scope():
def test_link_joins_conversation_records_user_and_time():
def test_link_to_account_of_other_client_404():
def test_link_twice_409():                                   # code "already_linked"
def test_link_creating_conversation_replies_to_writer_address():
def test_view_only_user_cannot_link():                       # 403
```

- [ ] **Step 3: Run, expect FAIL; implement; run, expect PASS.** Reading payment link data must not create a new link or a portal visit on every page load: reuse the active one.
- [ ] **Step 4: Commit** `Add customer replies inbox APIs`

---

## Part C: Answering

### Task 11: Eligibility, senders, drafts, attachments

**Files:**
- Create: `services/replies/eligibility.py`, `compose.py`, `tests/test_replies_compose.py`
- Modify: `reply_routes.py`

**Interfaces:**
- Consumes: `ComplianceEvaluationService.evaluate_account`, `resolve_for_account`, `_evaluate_send_window`.
- Produces:

```python
@dataclass
class ReplyEligibility: ok: bool; reason: str | None; next_at: datetime | None; temporary: bool
def check_reply_eligibility(db, account, *, message_text: str, respect_client_hours: bool = False) -> ReplyEligibility   # table in §6
def eligible_senders(db, conversation) -> list[SenderOption]       # id (null = PayFlow's), email, name, is_default
def validate_reply(db, conversation, *, subject, body, sender_identity_id) -> list[dict]   # [{field, code, message}], all problems together
def body_to_html(text: str) -> str                                 # **bold**, _italic_, "- " lists; everything escaped
```

- Draft body: `sender_identity_id`, `subject`, `body`; response adds `attachments`, `based_on_version`, `updated_at`. Only its owner can read it.
- Exact messages, from Lovable:
  - `Add a subject and a message before sending.`
  - `This Client has no verified, enabled sender identity. Replies cannot be sent until one is available.`
  - `The selected sender identity is not eligible. Choose a verified, enabled sender for this Client.`
  - `Payment plans are not enabled for this Client. Please update the response before sending.`
  - `Partial payments are not enabled for this Client. Please update the response before sending.`

- [ ] **Step 1: Write failing tests**

```python
@pytest.mark.parametrize("setup,ok", [("no_consent", False), ("provincial_hold", False), ("email_off", False),
    ("compliance_block", False), ("outside_legal_hours", False), ("review_required", False), ("legal_contact_limit", False),
    ("client_weekly_limit", True), ("resolved_case", True), ("outside_client_hours", True), ("manual_hold", True)])
def test_reply_eligibility(setup, ok):
def test_legal_hours_refusal_gives_next_time():
def test_review_required_creates_no_review():
def test_default_sender_is_original_one():
def test_default_falls_back_when_original_disabled():
def test_override_is_default_and_rejected_address_not_offered():
def test_other_clients_sender_refused():
def test_plan_wording_refused_when_plans_off():             # "payment plan", "instalment", "installments"
def test_all_problems_returned_together():
def test_body_html_escapes_tags():                          # "<b>x</b> **y**" -> "&lt;b&gt;x&lt;/b&gt; <strong>y</strong>"
def test_draft_is_private_to_its_author():                  # another agent gets an empty draft
def test_upload_rules_and_limits():                         # type, content, 10 MB, 20 MB together
def test_discard_removes_draft_files():
```

- [ ] **Step 2: Run, expect FAIL; implement; run, expect PASS; commit** `Add reply checks, senders, drafts and attachments`

### Task 12: Send reply, double-send protection, delivery events

**Files:**
- Create: `services/replies/sending.py`, `tests/test_replies_sending.py`
- Modify: `reply_routes.py`, `sendgrid_webhook.py`, `app/worker/loop.py` (`run_maintenance`)

**Interfaces:**
- Consumes: Task 11 functions, `ConversationState.mark_agent_replied`, `back_to_awaiting`, `reply_to_for(conversation_id=...)`.
- Produces:

```python
class ReplySendService:
    def send(self, user, conversation_id, *, subject, body, sender_identity_id, attachment_ids, include_payment_link, expected_version, idempotency_key) -> dict
    def confirm(self, user, conversation_id, message_id, *, outcome: Literal["sent", "not_sent"]) -> dict
    def mark_stuck(self, *, older_than_minutes: int = 10) -> int
    def apply_delivery_event(self, message_id: int, event: str, reason: str | None) -> None
```

- Custom arg on these emails: `conversation_message_id`. Headers: `In-Reply-To`, `References`. Our `Message-ID` is stored.
- 409 codes: `conversation_changed` (`errors: [{current_version, last_agent_reply}]`), `reply_in_progress`, `reply_unconfirmed`, `conversation_closed`. Blocked: 400 `reply_blocked`. Refused by SendGrid: 502 `reply_not_sent`.

- [ ] **Step 1: Write failing tests**

```python
def test_accepted_reply_updates_everything():               # sent, Agent Replied, version+1, draft gone, agent and time stored
def test_old_version_409_and_draft_kept():
def test_same_idempotency_key_sends_once():                 # provider called once, same response
def test_second_send_while_sending_409():
def test_acknowledgment_does_not_change_version():
def test_provider_refusal_keeps_status_and_draft():         # failed with reason
def test_timeout_is_unconfirmed_not_resent():
def test_crash_after_commit_becomes_unconfirmed_after_10_minutes():
def test_unconfirmed_blocks_second_reply_until_settled():
def test_confirm_not_sent_frees_the_conversation():
def test_delivered_event_settles_unconfirmed():
def test_bounce_of_latest_reply_returns_to_awaiting():      # failure shown, no new acknowledgment
def test_bounce_of_older_reply_only_marks_that_message():
def test_spam_report_follows_existing_sender_failover():    # same consent/failover result as for a normal email
def test_blocked_reply_audited_and_not_sent():
def test_reply_not_counted_as_collection_contact():
def test_customer_reply_after_agent_is_awaiting_again():
def test_no_send_permission_403_and_other_client_404():
```

- [ ] **Step 2: Run, expect FAIL; implement** in the order of §6, committing `sending` before the provider call; a connection failure before the request is sent is `failed`, a timeout waiting for the answer is `unconfirmed`. **Run, expect PASS**, plus `tests/test_client_sendgrid.py`
- [ ] **Step 3: Commit** `Send agent replies safely`

### Task 13: Acknowledgment and client settings

**Files:**
- Create: `services/replies/acknowledgment.py`, `tests/test_replies_acknowledgment.py`
- Modify: `handlers.py`, `state.py` (hook), `client_service.py`, `schemas.py` (client detail and update), `_assert_client_update_fields` stays as is (new field counts as configuration)

**Interfaces:**
- Produces:

```python
def reply_settings(client) -> dict      # enabled False, wait_minutes 30, template (text in §7), approved_by/at null, until saved
class AcknowledgmentService:
    def start(self, conversation, message) -> None
    def suppress(self, conversation, reason: str) -> None
    def send_due(self, conversation_id: int, cycle: int) -> None
    def settings_changed(self, client) -> None
```

- Job `send_acknowledgment`, payload `{"conversation_id", "cycle"}`. Client field: `inbound_reply_settings {enabled, wait_minutes, template}`. Accepted: 1 to 1440 minutes; template not empty when enabled.
- Reason text on agent reply: `Auto-acknowledgment suppressed — Agent replied directly.` On close: `Conversation closed before the waiting period ended.` When off: `Automated acknowledgment is turned off for this Client.`

- [ ] **Step 1: Write failing tests**

```python
def test_never_saved_client_sends_nothing_and_shows_off():
def test_full_client_save_without_touching_section_stays_off():   # send back exactly what GET returned
def test_enabling_records_approver():
def test_wait_and_template_validation():                     # 0, 1441, empty text -> 400
def test_sent_after_wait_keeps_awaiting_and_notification():
def test_three_replies_one_acknowledgment():                 # same due time
def test_new_inquiry_after_agent_reply_gets_new_one():
def test_agent_reply_suppresses():
def test_close_suppresses():
def test_agent_reply_in_progress_waits_one_minute():
def test_unconfirmed_reply_stops_acknowledgment():
def test_opted_out_customer_blocked_at_once():
def test_outside_hours_moves_due_time():                     # still Pending
def test_shorter_wait_moves_due_earlier_and_off_stops():     # old job does nothing
def test_job_crash_after_provider_call_marks_failed_not_resent():
def test_provider_refusal_retried_then_failed():
def test_unmatched_different_sender_and_automatic_not_applicable():
def test_linking_starts_timer_from_link_time():
def test_ack_email_has_auto_submitted_header():
def test_max_five_per_address_per_day():                     # sixth: blocked with reason
def test_hold_does_not_stop_it():
```

- [ ] **Step 2: Run, expect FAIL; implement.** Save "being sent" on the message before calling SendGrid; a rerun that finds it marks Failed. **Run, expect PASS**, plus `tests/test_client_gaps.py`
- [ ] **Step 3: Commit** `Add automated acknowledgment`

---

## Part D: Workflow and bell

### Task 14: Hold

**Files:**
- Create: `services/workflow_hold_service.py`, `tests/test_replies_hold.py`
- Modify: `workflow_execution_service.py` (`execute_step` before the adaptive reassess, `resume_run`, `resume_released_holds`, the two `send_workflow_step` callers), `communication_service.py` (`send_workflow_step`, `resend_failed_communication`), `adaptive_workflow_service.py` (`reassess`), `reply_routes.py`

**Interfaces:**
- Produces:

```python
class WorkflowHoldService:
    def active_hold(self, account_id: int) -> PayflowWorkflowHoldModel | None
    def hold(self, user, account_id: int, *, reason: str, remarks: str | None) -> PayflowWorkflowHoldModel
    def view(self, account_id: int) -> dict    # on_hold, reason, remarks, held_by, held_since, workflow, workflow_status, next_scheduled ("Suspended")
```

- `POST /accounts/{id}/workflow-hold` body `{reason, remarks}`. Codes: 409 `already_on_hold`, 409 `no_active_workflow`, 400 `invalid_reason`.

- [ ] **Step 1: Write failing tests**

```python
def test_due_step_is_parked_and_nothing_sent():
def test_hold_placed_between_check_and_send_stops_it():     # hold inserted after execute_step's check
def test_worker_release_sweep_does_not_undo_hold():
def test_new_workflow_version_stays_held():
def test_adaptive_reassess_skipped_and_events_kept():
def test_resend_of_workflow_message_refused():
def test_manual_email_agent_reply_and_plan_autocharge_still_work():
def test_remarks_optional_even_for_other():
def test_second_hold_and_no_run_409():
def test_needs_hold_permission_not_resume():
def test_account_without_hold_behaves_as_before():
```

- [ ] **Step 2: Run, expect FAIL; implement** (do not put the check in `_account_execution_block_reason`, §8); **run, expect PASS**, plus `tests/test_engine_hold_release.py tests/test_engine_worker_gaps.py tests/test_adaptive_end_to_end.py tests/test_payment_plan_gaps.py`
- [ ] **Step 3: Commit** `Add manual workflow hold`

### Task 15: Resume

**Files:**
- Modify: `workflow_hold_service.py`, `reply_routes.py`
- Create: `tests/test_replies_resume.py`

**Interfaces:**
- Produces: `resume(self, user, account_id: int) -> dict` (same shape as `view`). Refusal: 409 `resume_blocked` with the reason; hold stays and the refusal is audited.

- [ ] **Step 1: Write failing tests**

```python
@pytest.mark.parametrize("state", ["resolved", "closed", "ineligible", "nothing_owed", "provincial_hold", "all_channels_blocked"])
def test_resume_refused(state):                              # hold still active, reason returned
def test_quiet_hours_or_limit_does_not_refuse():             # message delayed by the normal checks
def test_one_message_after_long_hold_not_a_backlog():        # held 10 days over 3 steps -> 1 send
def test_future_steps_keep_schedule():
def test_cancelled_run_and_review_wait_not_restarted():
def test_kept_adaptive_events_handled_after_resume():
def test_closing_conversation_does_not_resume():
def test_resume_twice_409():                                 # "not_on_hold"
def test_needs_resume_permission():
```

- [ ] **Step 2: Run, expect FAIL; implement; run, expect PASS; commit** `Add workflow resume`

### Task 16: Reply notifications

**Files:**
- Create: `services/replies/notifications.py`, `tests/test_replies_notifications.py`
- Modify: `enums.py` (`PayflowNotificationType.CUSTOMER_REPLY`), `notification_service.py` (`list_for_user`, `_serialize`), `schemas.py` (notification item), `state.py` (hook)

**Interfaces:**
- Produces: `recipients(db, client_id, account) -> list[UserModel]`, `notify_reply(db, conversation, message, reply_kind) -> None` (adds rows, never commits), `resolve(db, conversation, reason: str, by: UserModel) -> None`.
- Item gains nullable `customer_reply`: `conversation_id`, `conversation_code`, `customer_name`, `account_reference`, `client_name`, `portfolio_name`, `preview`, `received_at`, `reply_kind` (`new`, `further`, `reopened`, and `reply_failed` when an agent's email bounces), `acknowledgment`, `conversation_status`, `resolved`, `resolved_at`, `resolved_reason` (`agent_replied`, `closed`), `resolved_by`. `link` = `/communications/replies/{id}`. Duplicate check: entity type `conversation_message`, entity id = the customer message, or the bounced agent message for `reply_failed`. The list gains `server_time`.

- [ ] **Step 1: Write failing tests**

```python
def test_agents_and_supervisors_of_client_notified_once():
def test_other_client_other_portfolio_disabled_user_and_ops_admin_not_notified():
def test_job_retry_creates_no_second_one():
def test_rollback_leaves_no_notification():
def test_second_reply_is_further_and_reopen_is_reopened():
def test_reading_is_per_user_and_resolves_nothing():
def test_agent_reply_resolves_for_everyone_with_name():
def test_close_resolves_and_acknowledgment_does_not():
def test_bounced_reply_notifies_again():                      # reply_failed, once
def test_countdown_is_live_and_urgent_near_deadline():       # wait 30: urgent at 6 minutes left, not at 7
def test_user_removed_from_client_no_longer_sees_it():
def test_unmatched_notifies_only_after_linking():
def test_other_notification_types_unchanged():
def test_list_of_100_uses_few_queries():                     # at most 12 queries
```

- [ ] **Step 2: Run, expect FAIL; implement; run, expect PASS; commit** `Add customer reply notifications`

### Task 17: Case Details fields and activity

**Files:**
- Modify: `account_service.py` (`get_account`), `schemas.py`, `queries.py`, `reply_routes.py`
- Create: `tests/test_replies_case_details.py`

**Interfaces:**
- Produces on account detail: `customer_replies: {total, conversation_id, code, latest_reply, latest_received_at, status, acknowledgment, intent} | null` (null without `view_customer_replies`) and `workflow_hold` (Task 14 `view`, plus `can_hold`, `can_resume`).
- `GET /conversations/{id}/activity`: `[{action, actor, at, reason}]`, oldest first, including account hold and resume entries.

- [ ] **Step 1: Write failing tests**

```python
def test_case_shows_latest_conversation_and_count():
def test_hold_is_the_same_in_case_and_conversation():
def test_user_without_reply_permission_gets_null_but_sees_hold():
def test_existing_case_fields_unchanged():
def test_activity_needs_audit_permission():                  # Collection Agent 403, Supervisor 200
def test_activity_has_every_event_in_section_12_without_message_text():
```

- [ ] **Step 2: Run, expect FAIL; implement; run, expect PASS; commit** `Show replies and hold in Case Details`

---

## Part E: Finish

### Task 18: Guide and full check

**Files:**
- Create: `docs/CUSTOMER_REPLIES.md`, `tests/test_replies_end_to_end.py`

- [ ] **Step 1: End-to-end test**

```python
def test_whole_story():
    # workflow email -> signed webhook -> job -> list and bell show it -> ack after wait -> hold
    # -> agent replies -> bell resolved -> close -> new reply reopens -> resume -> next step sends once
```

- [ ] **Step 2: Write the guide.** Part A: what changed in BE, new `.env` names, setup steps for `reply.<domain>` with the warning that the MX record goes on the subdomain only, what to check with one real email (§14). Part B, for FE, one section per screen in the order of the three FE stories, plus the Reply Domain card (First Party clients only): endpoint, example request and response, permission, every error code with what to show, when to poll (conversation and bell every 20 seconds), and which acceptance criterion it covers. It also says: a new `idempotency_key` per composed reply and the same one on retry; send `expected_version` from the version the agent is looking at; preview is drawn in FE; the AI buttons, intent editing and role switcher need nothing from this API yet. Made-up data only.
- [ ] **Step 3: Check the guide against the code:** every path in it exists in `app.openapi()["paths"]` (add as `test_guide_paths_exist`).
- [ ] **Step 4: Full suite once:** `venv/Scripts/python -m pytest -q`, expect 0 failed. Compare any failure with `develop` before calling it old.
- [ ] **Step 5: Check on PostgreSQL** with an empty local database, not the team's: start the app, confirm tables and partial indexes exist, and run two sends of one conversation in parallel: one succeeds, one gets 409.
- [ ] **Step 6: Commit** `Add customer replies guide and end-to-end test`

## FE stories covered

| FE story | Criteria | Tasks |
|---|---|---|
| Customer Replies | 1, 2, 3, 5, 11, 12 | 10, 13 |
| | 4 | 10 |
| | 6, 7, 8, 9, 10 | 11, 12 |
| | 13 | 13 |
| | 14, 15, 16 | 14, 15, 17 |
| | 17 | error codes in 2, 10 to 15 |
| | 18 | FE only |
| Collection Agent | 1 to 8, 10 | 1 to 4, 10, 17 |
| | 9 (demo switcher) | FE only |
| Notifications | 1 to 11 | 16 |

## Waiting on the team (does not stop the coding)

1. PayFlow reply domain and its one MX record (production only, no staging). The team adds it.
2. Public HTTPS address for the webhook, in `PUBLIC_API_BASE`.
3. Whether First Party clients' SendGrid keys may manage Inbound Parse.
4. Compliance answer: do legal contact limits also apply to answers to a customer's own email? Built as yes.
