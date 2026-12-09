# BE changes for Lovable: what the FE must do

Date: 9 Dec 2026

## 1. Communications: show the real sender

**BE:** `GET /payflow/comms` and `GET /payflow/comms/{id}` now return 5 new fields:
- `from_email`: the From address actually used at send time
- `from_name`: the From display name used at send time
- `sender_identity_id`: the sender identity that was used
- `from_failover`: `true` if a failover From was used
- `stripe_checkout_opens_count`: how many times the customer opened Stripe Checkout

**FE:**
- Add these fields to the communication type.
- Show "From" (`from_email` / `from_name`) in the Communications table and on the detail page.
- Show a "Failover" badge when `from_failover` is `true`.

## 2. Dashboard: date filter

**BE:** `GET /payflow/dashboard` now filters by the real send date. Before, old messages were counted as "Today".

`date_range` values:
- `today`
- `yesterday` (new)
- `7d`
- `30d`
- `this_month` (new)
- `qtd`
- `all` (new)
- `custom` (new; send it with `date_from` / `date_to` as `YYYY-MM-DD`)

Any other value now returns a **400** error.

**FE:**
- Add **Yesterday**, **This Month** and **Custom Range** (two date pickers) to the funnel filter, as in Lovable.
- Send only the values above.

## 3. Case page: that case's Human Reviews

**BE:** new filter `GET /payflow/reviews?account_id={id}`.

**FE:** on the case detail page, load the Human Review list with this call.

## 4. Accounts page: intake strip

**BE:** a supervisor now sees only their own clients' file. The API did not change.

**FE:** when there is no file, `"—"` and `0` come back. Show them as they are.

## 5. Menu: compliance items

**BE:** `GET /payflow/menus` now has 2 new items under GOVERNANCE:

| Item | Route | Who sees it |
|---|---|---|
| Compliance Rules | `/payflow/compliance-rules` | Users with `view_rules` |
| Compliance Audit Log | `/payflow/compliance-audit` | Operations Admin only |

**FE:**
- **Build the Compliance Audit Log page** at `/payflow/compliance-audit` (Lovable: `routes/compliance-audit.tsx`). Data comes from `GET /payflow/compliance/audit`:
  - Filters: `rule_id`, `entity_type`, `client_id`, `account_id`, `limit` (max 500), `offset`
  - Response: `{ audit: [...], total }`. Each row has `id`, `entity_type`, `entity_id`, `rule_id`, `rule_name`, `client_id`, `account_id`, `event`, `reason`, `before`, `after`, `approval`, `by` (user name) and `at` (date/time).
  - `before` / `after` are the values before and after the change. Lovable shows them in its "Compare" view.
  - Users who are not Operations Admin get **403**.
- The FE adds Compliance Rules to the menu itself (`withComplianceRulesNav` in `PayFlowLayout.tsx`). The menu now sends it, so this code can be removed.
- Add a `history` icon to `Icon.tsx`.

## 6. Adaptive Workflow panel (case page): permissions

**BE:** the buttons now follow Lovable's permissions:

| Button | Permission |
|---|---|
| Approve, Reject | Approve Human Reviews |
| Modify | Approve Human Reviews + Modify / Guide AI Recommendation |
| Reassess Plan | Modify / Guide AI Recommendation |

**FE:**
- Enable or disable the buttons from `GET /payflow/access-context` → `permissions_by_client`, using the table above.
- On a 403, show the error message.

## 7. Differences from Lovable: follow the BE here

- **Data source:** the BE accepts only **CRM** or **File**. Do not show the "ACE" option.
- **Branding & Channels:** can be edited only while the client is **Draft**. For an Active client, show it as read-only.
