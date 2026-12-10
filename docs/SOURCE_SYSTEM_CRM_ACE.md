# Source System (CRM / ACE): Phase 1

Part A covers the backend changes that are done. Part B tells the FE developer what to change to match them.

# Part A: Backend changes

**Goal:** split file import into two lanes by source system.
- **CRM:** the current flow, unchanged.
- **ACE:** each client's file layout is different, so one generic mapping will not work.

Phase 1 adds the lane plumbing only. The CRM flow behaves exactly as before. ACE is a recognised value, but an ACE file upload returns a clear `400` until Phase 2 builds per-client mapping.

---

## 1. Core idea: one engine, two adapters

```
File → [CRM adapter: global catalog (crm_catalog.py)]   ┐
                                                         ├→ canonical rows → validate → upsert/reconcile → AI suggest (shared)
File → [ACE adapter: per-client mapping profile]  (P2)  ┘
```

The two lanes differ in only one step: deciding which file column is which PayFlow field. The rest of the import engine is shared.

---

## 2. What changed

### 2.1 Enum
`app/shared/enums.py`: new `PayflowSourceSystem` with the values `crm` and `ace`.

`data_source_type` (crm/file) already exists and means a different thing. It describes **how** data arrives. `source_system` says **which system** the files come from.

### 2.2 DB columns (added automatically by `schema_sync`)

| Table | Column | Type | Default |
|---|---|---|---|
| `payflow_clients` | `source_system` | varchar(16), NOT NULL, indexed | `'crm'` |
| `payflow_import_runs` | `source_system` | varchar(16), NOT NULL, indexed | `'crm'` |
| `payflow_import_jobs` | `source_system` | varchar(16), NOT NULL, indexed | `'crm'` |

`schema_sync.py` now adds this column with `DEFAULT 'crm'`, so every existing client and import becomes CRM automatically. No manual migration is needed.

### 2.3 New modules
- `app/modules/payflow/source_system.py`:
  - `parse_source_system()`: turns `CRM` / `crm` / `ACE` into the canonical value. Anything else raises "Source system must be CRM or ACE".
  - `source_system_label()`: `crm` → `CRM`, `ace` → `ACE`.
  - `require_crm_lane()`: blank or crm passes. `ace` raises a `ValidationAppError` that starts "ACE file import is not available yet…".
- `app/modules/payflow/services/import_adapters.py`:
  - `CrmAccountAdapter` now holds the account-header normalisation that used to be in `import_service.py`. The logic is identical: `ACCOUNT_HEADER_ALIASES`, the required-column checks and duplicate-column placeholders.
  - `account_adapter_for(source)`: crm → `CrmAccountAdapter`. ace → the same "not available yet" error.

### 2.4 Services
- **`import_service.py`:**
  - `PayflowImportService(db, source_system=None)` picks its adapter in `__init__`.
  - `_finalize_account_headers` delegates to `self.adapter`. The old helper methods remain as thin wrappers, for backward compatibility.
  - A new import run saves `source_system`.
  - `list_imports(..., source_system=None)` adds a filter, and `_serialize_run` now returns `source_system`.
- **`import_job_service.py`:**
  - `create_job(..., source_system="crm")` stores the lane.
  - The job runner passes `job.source_system` on to `PayflowImportService`.
  - `serialize()` returns `source_system`.
- **`client_service.py`:**
  - Create and upsert accept `source_system` (default `crm`).
  - Update accepts `source_system`.
  - `list_clients(source_system=...)` adds a filter.
  - The serializer returns `source_system` and `source_system_label`.
  - **ACE clients do not get the CRM default field mappings** (`_seed_default_mappings` now runs only for CRM clients).
- **`integration_service.py`:** if `crm_system_name` is empty, the data-source label falls back to the source system label.

### 2.5 API changes (all backward compatible)

| Endpoint | Change |
|---|---|
| `POST /payflow/clients/bulk-validate` `[/start]` | New optional multipart form field `source_system` |
| `POST /payflow/clients/bulk-upload` `[/start]` | Same |
| `POST /payflow/imports/accounts/validate` `[/start]` | Same |
| `POST /payflow/imports/accounts/upload` `[/start]` | Same |
| `GET /payflow/clients/mapping-catalog` | New optional query `?source=crm`. `ace` returns `400`, because ACE has no global catalog. |
| `GET /payflow/clients` | New optional query `?source=crm\|ace` |
| `GET /payflow/imports` | New optional query `?source=crm\|ace` |
| `POST /payflow/clients` | Body accepts `source_system` |
| `POST /payflow/clients/{id}/update` | Body accepts `source_system` |
| Client list and detail responses | New fields `source_system` and `source_system_label` |
| Import run and import job responses | New field `source_system` |

**Upload rules:**
- `source_system` missing, `crm` or `CRM`: the existing CRM flow runs, unchanged.
- `ace`: `400` with `"ACE file import is not available yet. ACE files need a per-client mapping, which is coming in the next phase."`
- Anything else: `400` with `"Source system must be CRM or ACE"`.

### 2.6 Cleanup
The `_normalize_account_headers` docstring named a real client. That name is removed (the docstring now lives in `import_adapters.py`).

---

## 3. Tests
- New file `tests/test_source_system_lane.py` (19 tests) covers:
  - ACE refused on all 8 upload endpoints
  - an invalid value is rejected
  - with CRM or no source, the existing validate flow still works
  - the job records its lane
  - the mapping catalog is CRM only
  - client default, ACE value and update
  - ACE clients get no CRM mappings
  - client list and import history filters
  - the CRM adapter gives the same output as the old header mapping
  - the ACE adapter is refused
- Related existing suites also pass: security gaps, import payment state, workflow import enroll, client gaps.

---

## 4. Phase 2 (when ACE sample files arrive)
1. **Tables:**
   - `ace_mapping_profiles`: one per client, versioned. It stores the sheet name, the header row and a header fingerprint.
   - `ace_mapping_fields`: one row per source column. It stores the target `payflow_field` and a transform JSON. Example transforms: date format, absolute balance, splitting a name, status value map, constant default.
2. **`AceAccountAdapter`:**
   - It applies the client's profile and produces the same canonical columns as CRM.
   - The client is fixed by the upload, so it is not looked up per row.
3. **Endpoints:**
   - `POST /imports/ace/{client_id}/inspect` returns the headers, sample rows and a suggested mapping.
   - `GET/PUT /clients/{id}/ace-mapping`.
   - The ACE validate and upload calls take `client_id`.
4. **Fingerprint check:**
   - The same headers reuse the saved profile automatically.
   - New or missing columns block the upload and ask for the mapping to be updated.
5. **Open questions for the ACE files:**
   - Is there a separate client/hierarchy file?
   - Does one file hold one client or many?
   - Is it a full file or changed rows only?
   - Which column is the account identifier?
   - What status codes and balance format does it use?

---

# Part B: FE developer guide

The backend now has a **source system** lane: `crm` | `ace`. BE details are in Part A.

**Phase 1 FE goal:**
- Every upload first asks whether the file is from CRM or ACE.
- **CRM:** the existing flow runs unchanged.
- **ACE:** visible but disabled ("Coming soon"). The BE refuses ACE uploads with a `400` until Phase 2.

All paths below are under `ProductSuite-FE/src/`.

---

## B1. Types (`types/index.ts`)

```ts
export type PayflowSourceSystem = "crm" | "ace";
```

Add these fields:
- `PayflowClient`:
  ```ts
  source_system?: PayflowSourceSystem | null;
  source_system_label?: string | null;   // "CRM" | "ACE"
  ```
- `PayflowImportRun`: `source_system?: PayflowSourceSystem;`
- `PayflowImportJob`: `source_system?: PayflowSourceSystem;`

---

## B2. API (`api/payflow.ts`)

### B2.1 Upload calls: send `source_system` in the form data
In all 8 functions below, add a second parameter `sourceSystem: PayflowSourceSystem = "crm"`, and put it in the FormData:

```ts
formData.append("file", file);
formData.append("source_system", sourceSystem);
```

- `validatePayflowClientsBulk`, `startPayflowClientsBulkValidate`
- `uploadPayflowClientsBulk`, `startPayflowClientsBulkUpload`
- `validatePayflowAccountImport`, `startPayflowAccountImportValidate`
- `uploadPayflowAccountImport`, `startPayflowAccountImportUpload`

If the field is not sent, the BE treats the upload as CRM, so old calls keep working.

### B2.2 Filters
- `listPayflowClients(params)`: add `source?: PayflowSourceSystem`, sent as the `?source=` query.
- `listPayflowImports(params)`: add `source?: PayflowSourceSystem`, sent as the `?source=` query.

### B2.3 Client create and update
- `createPayflowClient` payload: `source_system?: PayflowSourceSystem`
- `UpdatePayflowClientPayload`: `source_system?: PayflowSourceSystem`

### B2.4 Mapping catalog
`GET /payflow/clients/mapping-catalog` is CRM only and can be called as `?source=crm`. Do not call it with `?source=ace`: that returns `400`.

---

## B3. Import flow (`components/payflow/import-flow.tsx`)

One component handles both client and account uploads, so the change is needed in one place only.

1. **State:** `const [sourceSystem, setSourceSystem] = useState<PayflowSourceSystem>("crm");`
2. **"File source" panel:** at the top of the **upload** stage, before the dropzone, at full width (`lg:col-span-2`).
   - The question is "Which system did this client/account file come from?"
   - It has two `ChoiceCard`s (from `lovable/payflow-ui`):
     - **CRM:** selected by default, clickable. Description: the file is read with the global CRM → PayFlow mapping.
     - **ACE:** `disabled`, `badge="Coming soon"`. Description: each ACE client's layout is different, so it gets a per-client column mapping (next phase).
3. **Pass the lane:** send `sourceSystem` as the second argument to the `start*Validate` and `start*Upload` calls (in `validateFile` and `processFile`).
4. **Error handling:** the BE `400` detail ("ACE file import is not available yet…") already shows through the existing `submitError` path. Nothing extra is needed.
5. **Copy cleanup:** the account `formatInfo.note` contains a real client name and a real client code. Make them generic, for example "The file's 'Client Number' usually holds that same code" and "e.g. ABC123".

---

## B4. Client setup: Data Source section (`components/payflow/client-config-sections.tsx`)

1. **`ClientDraftConfig`:** add `sourceSystem: PayflowSourceSystem`.
   - `emptyDraft()`: `sourceSystem: "crm"`.
   - `draftFromDetail()`: `sourceSystem: detail.source_system === "ace" ? "ace" : "crm"`. Also add `source_system` to the `detail` param type.
   - `draftToUpdatePayload()`: send `source_system: draft.config.sourceSystem`.
2. **`DataSourceSection`:** add a **Source system** choice at the top, with two clickable `ChoiceCard`s:
   - **CRM:** "Standard layout, global mapping under System Mapping."
   - **ACE:** "Per-client column mapping; ACE file upload coming in the next phase." When it is selected, show the badge "Upload coming soon".
   - Use `patchConfig({ sourceSystem })` and respect `readOnly`.
   - Keep the existing Daily file and CRM connection cards. To avoid confusion, rename the second card's title to "CRM connection".
   - Change the bottom note by lane. For ACE: "ACE clients will map their own file columns once ACE upload is available."
3. **Copy cleanup:** the Daily file card description has a real client name. Replace it with "the file's Client Number usually carries that code".

---

## B5. Client detail page (`pages/payflow/ClientDetailPage.tsx`)
- **Section field list:** in the `"Data Source"` list (around L125), add `"source_system"`.
- **Header pill:** next to the data source pill, add `<StatusPill>Source: {detail.source_system_label || "CRM"}</StatusPill>`. Use tone `warning` for ACE.

---

## B6. System Mapping (`pages/payflow/IntegrationsPage.tsx`)
1. **Tabs:** add a `TabBar` with the tabs **CRM** and **ACE**.
2. **CRM tab:** the existing page, unchanged (KPIs, Client file panel, Accounts file panel, Outbound).
3. **ACE tab:**
   - An info panel. It explains that ACE has no global catalog and every ACE client gets its own mapping:
     1. Mark the client as ACE.
     2. On the first file, confirm the suggested mapping.
     3. The same columns are reused on later files; changed columns ask for an update.
   - Then an "ACE clients" table from `listPayflowClients({ source: "ace" })`, with the columns Client, Code, Status and File mapping. File mapping shows the pill "Not set up" for now.
   - When there are no ACE clients, show the empty state "Set a client's source system to ACE under Client → Data Source."
4. **Header description:** "How each source system's files map to PayFlow. CRM uses one global mapping for all CRM clients; ACE uses a mapping per client."

---

## B7. Labels
- `pages/payflow/CasesPage.tsx` button and `pages/payflow/AccountImportPage.tsx` title/breadcrumb: change "Upload Daily CRM File" to **"Upload Daily File"**, because the file can now come from either source.
- `AccountImportPage` description: "Provide the latest account data (CRM files today; ACE coming next)."

## B8. Optional (nice to have)
- Import History (`ImportsPage.tsx`) and Import Detail: a **Source** column or pill from `run.source_system`, plus a source filter (`listPayflowImports({ source })`).
- Clients list: a source filter and column.

---

## B9. Phase 2 preview (no FE work yet)
When ACE is built, the ACE card in the import flow will be enabled. Picking ACE will run these steps:
1. Pick the client (`listPayflowClients({ source: "ace" })`).
2. Inspect the file (`POST /imports/ace/{client_id}/inspect`), which returns the headers, samples and a suggested mapping.
3. Show a mapping step if there is no profile or the headers changed (`GET/PUT /clients/{id}/ace-mapping`).
4. Validate, preview and process, the same as CRM.

The endpoints will be documented when they land.
