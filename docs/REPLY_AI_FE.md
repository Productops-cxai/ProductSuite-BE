# AI in Customer Replies — frontend guide (PAYFLOW-286)

## What the feature does

- The AI suggests **what each customer email is about** (its intent, e.g. "Already Paid").
- The agent can ask the AI for a **draft answer**, ask again with a note (**Regenerate**), edit it and send it.
- On **Send**, the agent confirms what the email was about, or picks another intent.
- Supervisors see the AI's steps in the **Activity** list and can download an **AI evaluation** file.

The AI never sends anything: only the agent's Send does.

It plugs into the Customer Replies screens you already have (`docs/CUSTOMER_REPLIES.md`):

| Where | What is new |
|---|---|
| Inbox list | An intent badge on each row |
| Conversation screen | An intent badge in the header; intent details on each customer email in the trail |
| Editor | **Draft with AI** and **Regenerate** buttons |
| Send | "This email is about: [intent ▾]" |
| Case Details | An intent badge on the Customer Replies card |
| Activity (supervisors) | Two new entries |
| Reports (supervisors) | **AI evaluation** download |

There is **one new call** for the agent (`POST .../ai-draft`) and one for supervisors (the export). Everything
else is **new fields on calls you already make**. All calls are under `/payflow` with the usual session.

---

## 0. Quick map

| Screen / element | Call | Field |
|---|---|---|
| Intent badge on an inbox row | `GET /payflow/conversations` | `items[].intent` |
| Intent badge in the conversation header | `GET /payflow/conversations/{id}` | `intent` |
| Show the Draft with AI / Regenerate buttons | `GET /payflow/conversations/{id}` | `allowed_actions.ai_draft` |
| Let the agent change the intent on Send | `GET /payflow/conversations/{id}` | `allowed_actions.correct_intent` |
| Intent details on a customer email | `GET /payflow/conversations/{id}/messages` | `items[].intent` |
| Intent badge on Case Details | `GET /payflow/accounts/{id}` | `customer_replies.intent` |
| **Draft with AI** | `POST /payflow/conversations/{id}/ai-draft` | (new) |
| **Regenerate** | `POST /payflow/conversations/{id}/ai-draft` | `note`, `previous_draft_id` |
| Editor autosave | `POST /payflow/conversations/{id}/draft` | `ai_draft_id` (new field) |
| Reopening the editor | `GET /payflow/conversations/{id}/draft` | `ai_draft_id` (new field) |
| **Send** | `POST /payflow/conversations/{id}/reply` | `ai_draft_id`, `intent` (new fields) |
| Activity list | `GET /payflow/conversations/{id}/activity` | two new `action` values |
| AI evaluation download | `GET /payflow/reports/reply-ai/export` | (new) |

## The flow in calls

One agent answering one email with the AI:

```
GET  /payflow/conversations/31                   intent: "Financial Hardship", allowed_actions.ai_draft: true
POST /payflow/conversations/31/ai-draft          → draft id 41: put subject + body in the editor
POST /payflow/conversations/31/draft             {..., "ai_draft_id": 41}                  (autosave, as today)
POST /payflow/conversations/31/ai-draft          {"note": "Shorter", "previous_draft_id": 41} → draft id 42
POST /payflow/conversations/31/draft             {..., "ai_draft_id": 42}
POST /payflow/conversations/31/reply             {..., "ai_draft_id": 42, "intent": "Payment Plan Request"}
GET  /payflow/conversations/31  + /messages      reload, as after every Send today
```

An agent who writes without the AI makes the same calls as today, without `ai_draft_id`.

---

## 1. Intent badge: inbox, conversation header, Case Details

### 1.1 The field

| Call | Field |
|---|---|
| `GET /payflow/conversations` | `items[].intent` |
| `GET /payflow/conversations/{id}` | `intent` |
| `GET /payflow/accounts/{id}` | `customer_replies.intent` |

A string, or `null`. It is the intent of the conversation's **latest customer email**:

```json
{"id": 31, "code": "CR-7F3A91C2", "preview": "I already paid this.", "status": "Awaiting Agent Reply", "intent": "Already Paid"}
```

### 1.2 The values

| `intent` | Tooltip |
|---|---|
| `Payment Plan Request` | Asks to pay in instalments or over time |
| `Partial Payment Request` | Asks to pay part of the balance now |
| `Financial Hardship` | Can't pay because of money trouble, job loss, illness... |
| `Balance Dispute / Proof Request` | Disagrees with the debt or the amount, or asks for proof |
| `Settlement Inquiry` | Asks to pay less than the balance, or for a discount |
| `Already Paid` | Says they already paid |
| `Payment Failure / Technical Issue` | A payment failed, or the payment page doesn't work |
| `Wrong Customer / Account` | Says it isn't their debt, or we have the wrong person |
| `Stop Communication Request` | Asks us to stop contacting them |
| `Attorney Representation` | Says a lawyer handles the debt now |
| `General Inquiry` | Another question about the account |
| `Other` | A clear message that fits none of the above |
| `Unclear` | The email doesn't say enough. Show in grey |
| `null` | Not read yet. Show no badge |

### 1.3 When it changes

The intent appears **a few seconds after** a customer email arrives, and changes when the customer writes again.
It shows on the next load of the list or the conversation that you already do. No extra polling is needed.

**Suggested UI:** a small badge, marked as an AI suggestion (e.g. a sparkle icon and the tooltip "Suggested by
AI").

---

## 2. Trail: intent details on a customer email

`GET /payflow/conversations/{id}/messages`: every item with `kind: "customer"` has an `intent` (other items have
`null`):

```json
{
  "id": 318, "kind": "customer", "text": "I lost my job. Can I pay monthly?",
  "intent": {
    "status": "done",
    "intent": "Financial Hardship",
    "confidence": 85,
    "reason": "Lost their job and asks to pay in instalments.",
    "other_intents": ["Payment Plan Request"]
  }
}
```

| `intent` | Show |
|---|---|
| `null` | Nothing (not read yet) |
| `status: "failed"` | Nothing (the AI couldn't read it; it is tried again later) |
| `status: "done"` | The badge with `intent`. On hover or click: `reason`, `confidence` as a %, and "Also: ..." for `other_intents` (0 to 2 values) |

---

## 3. Editor: Draft with AI

### 3.1 The call

```
POST /payflow/conversations/{id}/ai-draft
```

No body (or `{}`). Show the button only when `allowed_actions.ai_draft` is true.

**It takes 2 to 5 seconds, sometimes up to 15.** Show a loading state on the button, disable it until the answer
comes, and give the request a timeout of at least 30 seconds.

### 3.2 The answer

```json
{
  "id": 41,
  "reference": "AID-000041",
  "message_id": 318,
  "intent": {"status": "done", "intent": "Financial Hardship", "confidence": 85,
             "reason": "Lost their job and asks to pay in instalments.", "other_intents": ["Payment Plan Request"]},
  "subject": "Re: Payment reminder",
  "body": "Hi Jane,\n\nThank you for telling us, and we are sorry to hear about your job. You can set up a payment plan online with the payment link below.\n\nKind regards,\nCLIENT X",
  "include_payment_link": true,
  "source": "ai",
  "note": null,
  "regenerated_from_id": null,
  "created_at": "2026-12-18T10:15:00Z"
}
```

### 3.3 What to do with each field

| Field | In the UI |
|---|---|
| `subject`, `body` | Put them in the editor. The text is ready to show: the name, amounts and dates are already filled in. If the editor already has text, ask first: "Replace your text with the AI draft?" |
| `include_payment_link` | Tick "Include payment link" when `true`. The agent can untick it |
| `id` | Keep it. Send it as `ai_draft_id` with every autosave and with Send (sections 5 and 6) |
| `reference` | Show it small by the editor: "AI draft AID-000041" |
| `source` | `"ai"`: normal. `"fallback"`: show a note above the editor: "The AI couldn't write a suitable answer, so this is a simple acknowledgment to start from." |
| `intent` | The intent of the email it answers (same shape as section 2). Optional to show |
| `message_id` | The customer email it answers (the latest one) |
| `note`, `regenerated_from_id`, `created_at` | Not needed in the editor |

The call doesn't save the agent's draft and doesn't send anything. Your normal autosave saves the text once it is
in the editor.

### 3.4 Errors

Errors have the usual Customer Replies shape: `{"detail": {"code": "...", "message": "..."}}`. Show `message`.

| Status | `code` | What to do |
|---|---|---|
| 403 | `forbidden` | The user may not use the AI. Hide the button (`allowed_actions.ai_draft`) |
| 404 | `not_found` | Conversation not found, or no customer email in it |
| 409 | `conversation_closed` | Closed conversation. The button should already be hidden (`ai_draft` is false when closed) |
| 429 | `ai_draft_limit` | 20 AI drafts were already made for this email. Show `message`; the agent edits a draft or writes their own. A new email from the customer allows drafts again |
| 502 | `service_unavailable` | The AI can't be reached right now. Show `message`; the agent can try again or write their own |

---

## 4. Editor: Regenerate

The same call, with what the agent wants changed and the draft being redone:

```
POST /payflow/conversations/{id}/ai-draft
{"note": "Shorter please, and mention they can pay part now.", "previous_draft_id": 41}
```

| Field | |
|---|---|
| `note` | Optional, up to 1000 characters: what should be different |
| `previous_draft_id` | Optional: the `id` of the draft in the editor |

The answer has the same shape as section 3.2, with a **new `id` and `reference`** and `regenerated_from_id: 41`:

- Put it in the editor as in section 3.3 (ask first if the agent has changed the text).
- **Use the new `id` from now on**, in autosave and Send.
- The `note` comes back with personal details shown as `[customer name]`, `[email]`, ... That is expected.
- The same errors as section 3.4, and 404 `not_found` when `previous_draft_id` is not from this conversation.

**Suggested UI:** a "Regenerate" button next to the reference. It opens a small box, "What should be different?
(optional)", with a Regenerate button.

---

## 5. Editor: autosave and reopening

The autosave you already call takes one more field:

```
POST /payflow/conversations/{id}/draft
{"sender_identity_id": 3, "subject": "...", "body": "...", "ai_draft_id": 41}
```

| `ai_draft_id` | When |
|---|---|
| The AI draft's `id` | From the moment an AI draft is put in the editor, with **every** save, also after the agent edits the text |
| `null` or left out | The agent writes by hand, or discarded the draft |

`GET /payflow/conversations/{id}/draft` now returns `ai_draft_id` too. When the editor is reopened with
`ai_draft_id` set, show "AI draft" by the editor and keep sending it.

404 `not_found` when the `ai_draft_id` is not from this conversation.

---

## 6. Send

The Send you already call takes two more fields:

```
POST /payflow/conversations/{id}/reply
{
  "subject": "...", "body": "...", "sender_identity_id": 3, "attachment_ids": [],
  "include_payment_link": true, "expected_version": 7, "idempotency_key": "...",
  "ai_draft_id": 42,
  "intent": "Payment Plan Request"
}
```

| Field | What to send |
|---|---|
| `ai_draft_id` | The AI draft the text started from (the same as in autosave). Leave it out when written by hand |
| `intent` | What the email is about, from the picker below. Leave it out when nothing is chosen |

**The intent picker:** "This email is about: [intent ▾]", above the Send button.

- **Pre-fill it** with the conversation's `intent` (section 1).
- When `allowed_actions.correct_intent` is true, the agent can pick any value from the list in section 1.2
  (not `Unclear`). When it is false, show it read-only.
- When the conversation's `intent` is `null` or `"Unclear"`, start empty. The agent picks one if allowed, or it is
  left out.
- Never send `"Unclear"`.

**New errors.** They come in the existing 400 `reply_invalid` answer, in its `errors` list. Show each at its field
as you do today:

| `errors[].code` | `field` | Meaning |
|---|---|---|
| `ai_draft_not_found` | `ai_draft_id` | The AI draft is not from this conversation |
| `unknown_intent` | `intent` | Not one of the intents in section 1.2 |
| `intent_not_allowed` | `intent` | The agent may not change the AI's intent (`correct_intent` is false) |

After Send, reload the conversation and the trail as you do today.

---

## 7. Activity (supervisors)

`GET /payflow/conversations/{id}/activity` has two new `action` values. If you already show `label`, `actor` and
`reason`, there is nothing to do:

| `action` | `label` | `actor` | `reason` |
|---|---|---|---|
| `customer_intent_suggested` | AI suggested what the customer's email is about | `System` | The intent, e.g. `Already Paid` |
| `ai_draft_generated` | AI draft generated for the agent | The agent who asked | The draft's reference, e.g. `AID-000041` |

---

## 8. Reports: AI evaluation download (supervisors)

```
GET /payflow/reports/reply-ai/export?format=csv&client_id=4&date_from=2026-12-01&date_to=2026-12-31
```

| Param | |
|---|---|
| `format` | `csv` (default) or `json` |
| `client_id` | Optional: one client |
| `date_from`, `date_to` | Optional: `YYYY-MM-DD` (the whole day) or a full time with zone |

- The answer is a **file**. Download it like the other report exports: fetch it with the session, and save it
  under the name in the `Content-Disposition` header (`reply-ai-eval-REPLYAI-....csv`).
- One row per agent reply, with what the AI suggested next to what the agent did. Personal details are hidden.
- Show the button only to users with `view_ai_audit_trail` (the same as the Activity list).

| Status | `code` | |
|---|---|---|
| 403 | `forbidden` | The user may not export. Hide the button |
| 400 | `invalid_filter` | A date is not `YYYY-MM-DD` or a full time |

---

## 9. Shapes (TypeScript)

```ts
// The values of section 1.2
type ReplyIntent =
  | "Payment Plan Request" | "Partial Payment Request" | "Financial Hardship"
  | "Balance Dispute / Proof Request" | "Settlement Inquiry" | "Already Paid"
  | "Payment Failure / Technical Issue" | "Wrong Customer / Account" | "Stop Communication Request"
  | "Attorney Representation" | "General Inquiry" | "Other";
type SuggestedIntent = ReplyIntent | "Unclear";

interface ReplyIntentInfo {               // trail items, AI draft
  status: "done" | "failed";
  intent: SuggestedIntent | null;
  confidence: number | null;              // 0-100
  reason: string | null;
  other_intents: ReplyIntent[];
}

interface AiDraftRequest { note?: string; previous_draft_id?: number }

interface AiDraft {
  id: number;
  reference: string;                      // "AID-000041"
  message_id: number;
  intent: ReplyIntentInfo | null;
  subject: string;
  body: string;
  include_payment_link: boolean;
  source: "ai" | "fallback";
  note: string | null;
  regenerated_from_id: number | null;
  created_at: string;
}

// New fields on existing shapes
//   ConversationRow / ConversationDetail:  intent: SuggestedIntent | null
//   ConversationDetail.allowed_actions:    ai_draft: boolean; correct_intent: boolean
//   TrailItem (kind "customer"):           intent: ReplyIntentInfo | null
//   Case Details customer_replies:         intent: SuggestedIntent | null
//   Draft (GET and POST .../draft):        ai_draft_id: number | null
//   Reply (POST .../reply):                ai_draft_id?: number; intent?: ReplyIntent
```

---

## 10. Rules the screens must follow

- Only the agent's button asks for a draft. Never ask automatically, for example when a conversation opens.
- Only the agent's Send sends. Never send an AI draft by itself.
- Keep "AI draft" visible by the editor while the text came from the AI.
- Use `allowed_actions` to show or hide the buttons, as for the other actions.

## 11. Checklist

1. Intent badge on inbox rows, the conversation header and Case Details (`intent`). `Unclear` in grey, nothing
   for `null`.
2. Intent details on customer emails in the trail (`reason`, `confidence`, `other_intents`).
3. **Draft with AI** (`POST .../ai-draft`), shown by `allowed_actions.ai_draft`, with a loading state and a 30 s
   timeout. Fills subject, body and "include payment link", and shows the reference.
4. The fallback note when `source` is `"fallback"`.
5. **Regenerate** with an optional note and `previous_draft_id`. Use the new `id` afterwards.
6. `ai_draft_id` in every autosave; read it back from `GET .../draft`.
7. Send with `ai_draft_id` and `intent`. Intent picker pre-filled, editable only with
   `allowed_actions.correct_intent`, never `Unclear`.
8. Errors: 429 `ai_draft_limit`, 502 `service_unavailable`, and the three new Send codes.
9. Activity: the two new entries (nothing to do if label, actor and reason are shown).
10. AI evaluation download for supervisors.
