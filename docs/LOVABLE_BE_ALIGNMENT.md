# FE changes needed (Lovable alignment)

The BE side is done. Only these FE changes are left.

## 1. Dashboard: more date options

Funnel date filter: add **Yesterday**, **This Month** and **Custom Range** (two date pickers), as in Lovable.

API: `GET /payflow/dashboard?date_range=yesterday | this_month | custom&date_from=YYYY-MM-DD&date_to=YYYY-MM-DD`

## 2. Case page: load reviews by case

`CaseDetailPage.tsx` loads reviews with `search=<account_reference>`. Use `GET /payflow/reviews?account_id={id}` instead.

## 3. Build the Compliance Audit Log page

The menu link `/payflow/compliance-audit` is live, but the FE has no page for it, so clicking it redirects. Build the page (Lovable: `routes/compliance-audit.tsx`) and add a `history` icon to `Icon.tsx`.

API: `GET /payflow/compliance/audit` (Operations Admin only)
- Filters: `rule_id`, `entity_type`, `client_id`, `account_id`, `limit`, `offset`
- Returns `{ audit: [...], total }`
- Each row has: `id`, `entity_type`, `entity_id`, `rule_id`, `rule_name`, `client_id`, `account_id`, `event`, `reason`, `before`, `after`, `approval`, `by`, `at`

## 4. Adaptive Workflow panel: permissions

`CaseDetailPage.tsx` passes `create_edit_workflows` to the panel. Change it to:

| Button | Permission |
|---|---|
| Approve, Reject | `approve_human_reviews` |
| Modify | `approve_human_reviews` + `modify_guide_ai_recommendation` |
| Reassess Plan | `modify_guide_ai_recommendation` |

## 5. Dashboard cards: "vs previous period"

Each item of `kpis` in `GET /payflow/dashboard` now has `trend`, or `null`:

```json
{"direction": "up", "percent": 8.4, "previous": 2290000.0, "text": "8.4% vs previous period"}
```

`direction` is `up`, `down` or `flat`. In `DashboardPage.tsx` pass it to the card: `trend={k.trend ?? undefined}`. `KpiCard` already draws it, and shows `hint` when there is no trend. Add `trend` to the KPI type.

- Sent for Accounts Under Collection, Active Collection Cases and Amount Recovered. The other cards keep their `hint`.
- `null` = nothing to compare with. Accounts and cases get a trend only once the daily counts go back to the start of the selected range.

## 6. Multi-portfolio filter

Replace the single Portfolio filter with a multi-select on Dashboard, Accounts, Reviews and Communications. Repeat the parameter: `?portfolio_ids=1&portfolio_ids=2`.

- Works on `GET /payflow/dashboard`, `/accounts`, `/reviews`, `/comms` and `POST /payflow/comms/export`.
- The dashboard response has `portfolios: [{id, name, client_id}]` for the options.

## 7. Communications: Sender Email filter

`GET /payflow/comms?sender_email=...` (also on the export). Options are in `senders` of the same response.

## 8. Users

- List: `last_active` is now filled (`Today`, `Yesterday`, `3 days ago`, `Never`). No FE change.
- User detail: show `access_history: [{at, event, by}]`, newest first.

## 9. Clients: Onboarding and Paused

- `status_label` can now be `Active`, `Onboarding`, `Paused` or `Draft`. `phase1StatusLabel` in `ClientsPage.tsx` turns everything except Active into Draft: show the label as it comes, and add the two options to the status filter.
- `Onboarding` = a draft client with a supervisor assigned. Its `status` is still `draft`.
- Add Pause / Resume buttons (permission `edit_client`): `POST /payflow/clients/{id}/pause` (Active only) and `POST /payflow/clients/{id}/resume` (Paused only). Both return the client.
- While a client is paused, no workflow or manual email / SMS goes out. Agent answers and automatic acknowledgments to customer replies still go out. Workflows continue where they stopped after Resume.

## 10. Client email: change history

`GET /payflow/clients/{id}/sender-history` (permission `edit_client`) returns `{items: [{at, user, action, previous, next}]}`, newest first.

## 11. Compliance Rules: summary cards

`GET /payflow/compliance/rules` now has `summary: {total, active, regions_covered, requiring_review, clients_affected}`. It does not change with the filters.

## 12. Activation page

- `GET /auth/activation/{token}` returns **409** when the account is already active (show "already active, sign in") and **400** when the link is expired or invalid.
- On 400 show **Request New Invitation**: `POST /auth/activation/{token}/request-invitation` (no login, no body). Show the returned `message`. Operations Admins get a notification that links to the user.

## 13. New Workflow: "Ask PayFlow AI"

`POST /payflow/workflows/suggest-steps` with `{client_id, portfolio_id?, prompt, segment?}` (prompt: 3 to 800 characters).

Returns `{name, summary, entry_node_id, steps, reasoning}`. Nothing is saved: put `steps` and `entry_node_id` in the form and save with `POST /payflow/workflows` as now. It can take several seconds, so show a loading state. A 502 means the AI could not answer: show `detail`. The message text is not included: use Write messages after saving.
