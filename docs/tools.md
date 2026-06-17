# Tool Reference

This is the complete reference for every MCP tool exposed by `inbox-mcp`. Tools
are grouped by service: **Gmail**, **Calendar**, **Slack**. Every tool returns a
JSON-encoded string. On failure, a tool returns `{"error": "..."}` instead of
its normal payload.

## Conventions

- **Read-only** tools never mutate state. **Write** tools create or modify
  Gmail labels/drafts, Calendar events, or Slack messages.
- **Masking (Gmail reads).** Read tools pass human-facing text through the
  masking layer (`sanitize`) before returning it, so PII is tokenized in the
  output. See [Masking](#masking) below for exactly which fields are masked.
- **De-tokenizing (writes).** The three write tools that emit human-facing text
  — `calendar_upsert_event`, `gmail_create_reply_draft`, and `slack_post` —
  call `desanitize` **in-process** to restore reversible PII tokens to their
  real values just before writing. This only works for tokens minted by a read
  in the **same process run** (the masking vault is per-process). Irreversible
  secrets (`[REDACTED:*]`) are never restored.

---

## Gmail

| Tool | Purpose | Mode |
| --- | --- | --- |
| `gmail_search_emails` | Search and return compact message summaries | Read-only |
| `gmail_search_email_ids` | Search and return only message IDs | Read-only |
| `gmail_batch_read_email` | Fetch full bodies for up to 100 messages by ID | Read-only |
| `gmail_read_email_thread` | Fetch a full thread by thread ID | Read-only |
| `gmail_apply_labels` | Add/remove labels on specific messages by ID | Write |
| `gmail_bulk_label_matching` | Search, then add/remove labels on every match | Write |
| `gmail_create_reply_draft` | Create a threaded reply **draft** (never sends) | Write |

### `gmail_search_emails`

Search Gmail and return compact message summaries. Read-only; does not return
full bodies.

**Inputs**

| Field | Type | Required / Default | Meaning |
| --- | --- | --- | --- |
| `query` | string | required | Gmail search query (Gmail search syntax), e.g. `from:recruiter@example.com is:unread newer_than:7d`. |
| `tags` | string[] | default `[]` | Label names to AND into the query; each becomes `label:<tag>`. |
| `max_results` | int | default `20` (1–500) | Max number of summaries to return. |
| `page_token` | string \| null | default `null` | Pagination token from a prior call's `next_page_token`. |

**Returns**

```json
{
  "query": "...",            // the effective query (with tag clauses appended)
  "count": 0,
  "messages": [ /* summary objects */ ],
  "next_page_token": "..."   // null when there is no next page
}
```

Each **summary object** contains: `id`, `threadId`, `from`*, `subject`*,
`date`, `snippet`*, `labelIds`, `labels` (display names), `message_id`,
`apple_mail_url`, `gmail_url`. Fields marked `*` are masked.

### `gmail_search_email_ids`

Search Gmail and return only message IDs plus a pagination token. Cheaper than
`gmail_search_emails` when you only need IDs to feed into other tools.
Read-only.

**Inputs**

| Field | Type | Required / Default | Meaning |
| --- | --- | --- | --- |
| `query` | string | required | Gmail search query (same syntax as `gmail_search_emails`). |
| `max_results` | int | default `100` (1–500) | Max number of message IDs to return. |
| `page_token` | string \| null | default `null` | Pagination token from a prior call's `next_page_token`. |

**Returns**

```json
{
  "query": "...",
  "count": 0,
  "ids": ["..."],
  "next_page_token": "..."   // null when there is no next page
}
```

No masked content (IDs only).

### `gmail_batch_read_email`

Fetch full content for up to 100 Gmail messages by ID. Returns headers and a
decoded plaintext body for each (`text/plain` preferred; HTML is stripped to
text when that's all that's available). Bodies pass through the masking layer
before return. **Read-only.**

**Inputs**

| Field | Type | Required / Default | Meaning |
| --- | --- | --- | --- |
| `message_ids` | string[] | required (1–100) | Gmail message IDs to fetch. |
| `format` | string | default `"full"` | `full` returns the parsed payload with body parts; `metadata` returns headers only (no body). Must match `^(full\|metadata)$`. |

**Returns**

```json
{ "count": 0, "messages": [ /* message objects */ ] }
```

Each **message object** contains: `id`, `threadId`, `labelIds`, `labels`
(display names), `from`*, `to`*, `cc`*, `subject`*, `date`, `snippet`*,
`body`*, `message_id`, `apple_mail_url`, `gmail_url`. Fields marked `*` are
masked. With `format="metadata"`, `body` is an empty string.

### `gmail_read_email_thread`

Fetch a full Gmail thread by thread ID: every message in order, with headers and
a decoded plaintext body. Bodies pass through the masking layer before return.
**Read-only.**

**Inputs**

| Field | Type | Required / Default | Meaning |
| --- | --- | --- | --- |
| `thread_id` | string | required | Gmail thread ID (the `threadId` from a message summary). |

**Returns**

```json
{
  "thread_id": "...",
  "count": 0,
  "messages": [ /* message objects (same shape as gmail_batch_read_email) */ ]
}
```

Each message object has the same shape and the same masked fields as
`gmail_batch_read_email`: `from`*, `to`*, `cc`*, `subject`*, `snippet`*,
`body`* are masked; it also includes `labels` (display names), `apple_mail_url`,
and `gmail_url`.

### `gmail_apply_labels`

Add and/or remove labels on specific Gmail messages by ID via `batchModify`.
Resolves label **display names** to IDs (case-insensitive; system labels like
`UNREAD`/`INBOX` work too) and can optionally create missing add-labels.
**Write.** Errors if neither `add_label_names` nor `remove_label_names` is
provided.

**Inputs**

| Field | Type | Required / Default | Meaning |
| --- | --- | --- | --- |
| `message_ids` | string[] | required (1–1000) | Gmail message IDs to modify. |
| `add_label_names` | string[] | default `[]` | Label display names to add. |
| `remove_label_names` | string[] | default `[]` | Label display names to remove (missing ones are skipped, never created). |
| `create_missing_labels` | bool | default `false` | If true, create any add-labels that don't exist. |

**Returns**

```json
{
  "modified_count": 0,
  "message_ids": ["..."],
  "added_label_ids": ["..."],
  "removed_label_ids": ["..."],
  "unresolved_add_labels": ["..."],
  "unresolved_remove_labels": ["..."]
}
```

### `gmail_bulk_label_matching`

Search Gmail with a query, then add/remove labels on every matching message in
one call (search + `batchModify`). Resolves label names to IDs and can create
missing add-labels. **Write.** Errors if neither `add_label_names` nor
`remove_label_names` is provided.

**Inputs**

| Field | Type | Required / Default | Meaning |
| --- | --- | --- | --- |
| `query` | string | required | Gmail search query selecting messages to label. |
| `add_label_names` | string[] | default `[]` | Label display names to add to every match. |
| `remove_label_names` | string[] | default `[]` | Label display names to remove from every match. |
| `create_missing_labels` | bool | default `false` | If true, create any add-labels that don't exist. |
| `max_results` | int | default `500` (1–1000) | Max number of matching messages to label in one call. |

**Returns**

Same fields as `gmail_apply_labels`, plus `query` and `matched_count`. When the
query matches nothing, returns:

```json
{ "query": "...", "matched_count": 0, "modified_count": 0, "message_ids": [] }
```

### `gmail_create_reply_draft`

Create a threaded **reply draft** in Gmail (it syncs to Apple Mail's Drafts via
IMAP). PII tokens in the recipient/subject/body are restored to real values
in-process before saving; secrets stay redacted. **This tool NEVER sends — it
only creates a draft.**

**Inputs**

| Field | Type | Required / Default | Meaning |
| --- | --- | --- | --- |
| `to` | string | required (min length 1) | Reply recipient — pass the original email's **masked** `from` value; the tool desanitizes the token to the real address. Token must come from a read in this run. |
| `subject` | string | required (min length 1) | Original subject (may contain tokens). `Re: ` is prepended if absent. |
| `body` | string | required (min length 1) | The reply body you composed (masked text). PII tokens are restored before saving; `[REDACTED:*]` secrets stay redacted. |
| `thread_id` | string | required (min length 1) | The original message's `threadId` (keeps the draft in-thread). |
| `in_reply_to` | string | required (min length 1) | The original message's RFC822 `Message-ID` (the `message_id` field from a read). Used for `In-Reply-To`/`References`. |
| `references` | string \| null | default `null` | Optional existing `References` header chain; the original Message-ID is appended automatically. |

**Returns**

```json
{
  "draft_id": "...",
  "message_id": "...",          // self-minted RFC822 Message-ID of the draft
  "apple_mail_url": "...",      // message:// deep link to the draft
  "gmail_draft_url": "...",     // Gmail web draft URL (fallback)
  "subject": "..."              // the effective subject (with 'Re: ' applied)
}
```

---

## Masking

The Gmail read tools tokenize human-facing text via `sanitize` before returning
it. Which fields are masked, per tool:

| Tool | Masked fields |
| --- | --- |
| `gmail_search_emails` | `from`, `subject`, `snippet` (per summary) |
| `gmail_batch_read_email` | `from`, `to`, `cc`, `subject`, `snippet`, `body` |
| `gmail_read_email_thread` | `from`, `to`, `cc`, `subject`, `snippet`, `body` |

Not masked: `id`, `threadId`, `date`, `labelIds`, `labels`, `message_id`,
`apple_mail_url`, `gmail_url`. The `gmail_search_email_ids` tool returns IDs
only and masks nothing.

The two body-returning tools (`gmail_batch_read_email`,
`gmail_read_email_thread`) additionally return, per message:

- **`labels`** — the resolved label **display names** for the message's
  `labelIds` (e.g. lets the agent route by label name instead of opaque
  `Label_<n>` IDs). System label IDs are left unchanged.
- **`apple_mail_url`** — an Apple Mail `message://` deep link built from the
  RFC `Message-ID` (or `null` if there is no usable id).

(These same `labels`, `apple_mail_url`, and `gmail_url` fields also appear in
`gmail_search_emails` summaries.)

---

## Calendar

Both calendar tools operate on a **secondary** calendar resolved from config by
`calendar_key`, never the primary calendar. The `calendar_key` is a routing key
that must match a key configured via a `GOOGLE_CALENDAR_ID_<KEY>` environment
variable (the lowercased `<KEY>` suffix), e.g. `work` for
`GOOGLE_CALENDAR_ID_WORK`. An unconfigured key returns a clear error listing the
configured keys.

| Tool | Purpose | Mode |
| --- | --- | --- |
| `calendar_upsert_event` | Idempotently create/update an event (keyed on `iCalUID`) | Write |
| `calendar_list_events` | List upcoming events | Read-only |

### `calendar_upsert_event`

Create or update an event in the secondary calendar, **idempotent by
`iCalUID`**: a re-run with the same UID updates the existing event instead of
creating a duplicate. Human-facing text (`summary`/`description`/`location`) is
desanitized in-process before the event is written to Google; the `url` is left
as-is. **Write.**

**Inputs**

| Field | Type | Required / Default | Meaning |
| --- | --- | --- | --- |
| `calendar_key` | string | required (min length 1) | Routing key for the target secondary calendar (see above). |
| `summary` | string | required (min length 1) | Event title shown in the calendar. |
| `start_iso` | string | required (min length 1) | Event start. A datetime (`2026-06-20T14:00:00`, interpreted in `timezone`) creates a **timed** event; a bare date (`2026-09-19`) creates an **all-day** event. |
| `end_iso` | string | required (min length 1) | Event end. Datetime for timed events (must be after `start_iso`); bare date for all-day. The all-day end date is treated as exclusive, so a same/earlier `end_iso` is bumped to start + 1 day. |
| `timezone` | string | default `"Asia/Tokyo"` | IANA timezone applied to start/end (timed events). |
| `description` | string \| null | default `null` | Optional longer description / notes. |
| `location` | string \| null | default `null` | Optional human-readable location. |
| `ical_uid` | string \| null | default `null` | Optional explicit iCalUID for idempotency. If omitted, a stable UID is derived from (`calendar_key`, `summary`, `start_iso`). |
| `url` | string \| null | default `null` | Optional source URL; stored as a `source` link on the event and appended to the description. |

**Returns**

```json
{
  "action": "created" | "updated",
  "calendar_key": "...",
  "ical_uid": "...",
  "event_id": "...",
  "html_link": "...",
  "summary": "...",
  "start": { /* Calendar API start block */ },
  "end":   { /* Calendar API end block */ }
}
```

### `calendar_list_events`

List events from the secondary calendar for `calendar_key`. Events are expanded
into single instances and ordered by start time. **Read-only.**

**Inputs**

| Field | Type | Required / Default | Meaning |
| --- | --- | --- | --- |
| `calendar_key` | string | required (min length 1) | Routing key for the target secondary calendar (see above). |
| `time_min_iso` | string \| null | default `null` | Lower bound (inclusive) for an event's end time, as RFC3339/ISO-8601 with offset (e.g. `2026-06-17T00:00:00+09:00`). Omit to list from now. |
| `time_max_iso` | string \| null | default `null` | Upper bound (exclusive) for an event's start time, as RFC3339/ISO-8601 with offset. Omit for no upper bound. |
| `max_results` | int | default `20` (1–250) | Max number of events to return. |

**Returns**

```json
{
  "calendar_key": "...",
  "count": 0,
  "events": [
    {
      "event_id": "...",
      "ical_uid": "...",
      "summary": "...",
      "start": { /* ... */ },
      "end":   { /* ... */ },
      "location": "...",
      "html_link": "...",
      "status": "..."
    }
  ]
}
```

---

## Slack

| Tool | Purpose | Mode |
| --- | --- | --- |
| `slack_post` | Post a message (the final report) to Slack | Write |

### `slack_post`

Post a message to Slack via `chat.postMessage` — used to deliver the final
report after processing emails and registering calendar events. The text is
desanitized in-process before posting (reversible PII tokens restored to real
names; `[REDACTED:*]` secrets stay redacted). The bot must be a member of the
target channel; if not, the error tells you to invite it. **Write.**

**Inputs**

| Field | Type | Required / Default | Meaning |
| --- | --- | --- | --- |
| `text` | string | required (min length 1) | The message text to post (mrkdwn) — the report body. |
| `channel` | string \| null | default `null` | Target channel as a name (e.g. `#schedule`) or channel ID. If omitted, the configured `SLACK_CHANNEL` (default `#schedule`) is used. |

**Returns**

```json
{ "ok": true, "ts": "...", "channel": "..." }
```

On a Slack error, returns `{"error": "..."}`; for `not_in_channel` the message
includes an explicit instruction to invite the bot to the channel and retry.
