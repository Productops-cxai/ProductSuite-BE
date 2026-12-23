# FE changes needed (Lovable alignment)

The BE side is done. Only these FE changes are left.

## 1. Dashboard cards: "vs previous period"

Each item of `kpis` in `GET /payflow/dashboard` now has `trend`, or `null`:

```json
{"direction": "up", "percent": 8.4, "previous": 2290000.0, "text": "8.4% vs previous period"}
```

`direction` is `up`, `down` or `flat`. In `DashboardPage.tsx` pass it to the card: `trend={k.trend ?? undefined}`. `KpiCard` already draws it, and shows `hint` when there is no trend. Add `trend` to the KPI type.

- Sent for Accounts Under Collection, Active Collection Cases and Amount Recovered. The other cards keep their `hint`.
- `null` = nothing to compare with. Accounts and cases get a trend only once the daily counts go back to the start of the selected range.

## 2. Multi-select Sub-Client filter

Make the Sub-Client filter a multi-select on Dashboard, Accounts, Reviews and Communications. As in Lovable, show it when one client is selected. Repeat the parameter: `?portfolio_ids=1&portfolio_ids=2`.

- Works on `GET /payflow/dashboard`, `/accounts`, `/reviews`, `/comms` and `POST /payflow/comms/export`.
- The dashboard response has `portfolios: [{id, name, client_id}]` for the options.

## 3. Communications: Sender filter

`GET /payflow/comms?sender_email=...` (also on the export). Options are in `senders` of the same response.

## 4. Users

- List: `last_active` is now filled (`Today`, `Yesterday`, `3 days ago`, `Never`). No FE change.
- User detail: show `access_history: [{at, event, by}]`, newest first.

## 5. Client email: change history

`GET /payflow/clients/{id}/sender-history` (permission `edit_client`) returns `{items: [{at, user, action, previous, next}]}`, newest first.

## 6. Compliance Rules: summary cards

`GET /payflow/compliance/rules` now has `summary: {total, active, regions_covered, requiring_review, clients_affected}`. It does not change with the filters.

The five cards are already on `ComplianceRulesPage.tsx`: fill them from `summary`. "Clients affected" is hard-coded to "—" today.

## 7. New Workflow: "Ask PayFlow AI"

The box is already on `WorkflowNewPage.tsx`, but its steps come from fixed rules in the browser (`suggestFromPrompt`). Call the API instead:

`POST /payflow/workflows/suggest-steps` with `{client_id, portfolio_id?, prompt, segment?}` (prompt: 3 to 800 characters).

Returns `{name, summary, entry_node_id, steps, reasoning}`. Nothing is saved: put `steps` and `entry_node_id` in the form and save with `POST /payflow/workflows` as now. It can take several seconds, so show a loading state. A 502 means the AI could not answer: show `detail`. The message text is not included: use Write messages after saving.
