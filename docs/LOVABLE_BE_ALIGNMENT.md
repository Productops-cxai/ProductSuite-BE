# FE changes needed (Lovable alignment)

The BE side is done. Only these 4 FE changes are left.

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
