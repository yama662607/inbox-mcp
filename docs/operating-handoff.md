# Operating handoff

This guide is for a team that **operates** `inbox-mcp` to process one specific
user's mail on a schedule (for example, a scheduling-daemon team). It describes
the run mechanism generically. It does **not** contain anyone's personalized
prompt content, taxonomy, or reply voice — those are private and live outside the
published repo (see [The `operating/` layer](#the-operating-layer)).

`inbox-mcp` itself is just the MCP server: it exposes `gmail_*`, `calendar_*`,
and `slack_post` tools over stdio. It does **not** decide what to do with an
inbox and it does **not** schedule anything. The *behavior* of a daily run comes
entirely from a prompt you inject into a TUI coding agent (Claude Code or Codex)
that has this server registered. The *cadence* comes from whatever scheduler your
team runs. Both of those are your responsibility, not the repo's.

---

## Mental model

```
your scheduler (cron / launchd / your daemon)
        │  on schedule, starts an interactive TUI agent session…
        ▼
TUI coding agent (Claude Code / Codex)         ← CWD = this repo
   • has inbox-mcp registered as an MCP server
   • is injected with operating/daily-run-prompt.md
        │  the prompt drives the agent to call MCP tools:
        ▼
inbox-mcp (this FastMCP stdio server)
   gmail_*      read & MASK email, apply/remove labels, create reply DRAFTS
   calendar_*   idempotent upsert into a secondary calendar (by iCalUID)
   slack_post   post one digest to a Slack channel
```

The server is a tool surface. The agent is the operator. The prompt is the
program. The scheduler is the clock.

---

## 1. This repo is the agent's working directory (CWD)

A daily run is an interactive TUI-agent session whose **current working
directory is the root of this repo** (`/path/to/inbox-mcp`). The CWD matters
because several defaults are resolved relative to it:

- `operating/` (the private prompt/taxonomy/voice — see below) is read from the
  CWD.
- The OAuth credential and token default to `./credential.json` and
  `./token.json` (CWD-relative) unless `GOOGLE_CREDENTIALS_PATH` /
  `GOOGLE_TOKEN_PATH` point elsewhere. (See `src/inbox_mcp/config.py`.)
- A project-local `./.env` is loaded if present (after the user's
  `~/.config/inbox-mcp/.env`).
- The run's `session.log` is written into the CWD (see
  [Outputs](#5-outputs-per-run)).

So: start the agent **in this directory**. If you launch the agent elsewhere,
the prompt file, credentials, and log won't be where the run expects them.

## 2. The daily run

A run is one TUI-agent session that:

1. **Starts** with this repo as CWD and `inbox-mcp` registered as an MCP server
   (registration is described in the project `README.md`; verify the
   `--directory` path — see [§7](#7-when-the-repo-moves)).
2. **Is injected** with the contents of `operating/daily-run-prompt.md` as the
   session's instruction. (You provide that prompt; a generic template is
   shipped — see [§3](#3-prompt-templates).)
3. **Executes** the prompt by calling the MCP tools. The standard shape is
   **read → classify → act → label**:
   - **read** — `gmail_search_emails` / `gmail_search_email_ids` to find
     candidate messages, then `gmail_batch_read_email` /
     `gmail_read_email_thread` to pull bodies. **All returned headers/bodies are
     masked** by the server before the agent ever sees them ([§6](#6-safety)).
   - **classify** — the agent categorizes each message using the user's private
     taxonomy and decides an action.
   - **act** — depending on the category:
     - `calendar_upsert_event` to put a dated item on a secondary calendar.
       Upserts are **idempotent by `iCalUID`** (default UID derived from
       `calendar_key + summary + start_iso`), so re-running a day does not create
       duplicate events.
     - `gmail_create_reply_draft` to compose a **reply draft** in the user's
       voice. This creates a Gmail draft only; **it never sends**.
     - `slack_post` to deliver the run's digest.
   - **label** — `gmail_apply_labels` / `gmail_bulk_label_matching` to mark
     messages processed (e.g. add a "processed" label, remove `UNREAD`) so the
     next run's search query skips them. Labels are resolved by display name;
     missing add-labels can be auto-created if the prompt asks for it.

The agent is non-deterministic; the prompt and taxonomy are what make runs
consistent. Treat them as the operating contract.

### Calendar routing keys

`calendar_upsert_event` / `calendar_list_events` take a `calendar_key`. Each key
is configured by a `GOOGLE_CALENDAR_ID_<KEY>` environment variable: the
lowercased `<KEY>` suffix is the key the tools accept. For example,
`GOOGLE_CALENDAR_ID_WORK` defines key `work`. Define as many as the user's
taxonomy needs. Calendar writes only ever touch these **secondary** calendars,
never the primary. An unknown key returns an error listing the configured keys.

## 3. Prompt templates

The prompt and the reply-style guide that actually drive a run are **private**
and per-user, so the repo ships only generic, PII-free **templates**:

| Template (published) | Copy to (private) | Purpose |
|---|---|---|
| `docs/daily-run-prompt.template.md` | `operating/daily-run-prompt.md` | The instruction injected each run: which queries to read, how to classify, when to upsert/draft/post, how to label. |
| `docs/reply-style-guide.template.md` | `operating/reply-style-guide.md` | Tone/structure rules the agent follows when generating reply drafts. |

To onboard a user:

```sh
# from the repo root
mkdir -p operating
cp docs/daily-run-prompt.template.md   operating/daily-run-prompt.md
cp docs/reply-style-guide.template.md  operating/reply-style-guide.md
# then personalize the copies in operating/
```

The email **taxonomy** (`operating/email-taxonomy.md`) is referenced by the
prompt to drive classification. It is inherently user-specific; author it from
the user's real categories. Keep all three personalized files in `operating/`
only — never commit them ([see below](#the-operating-layer)).

### The `operating/` layer

`operating/` is **git-ignored** (see `.gitignore`). It holds the user's private,
personalized run inputs:

- `daily-run-prompt.md` — the standard prompt injected every run.
- `reply-style-guide.md` — the user's reply voice/structure rules.
- `email-taxonomy.md` — the user's categories and decision tree.

These exist on disk because the agent's CWD reads them at run time, but they are
**never published**. The repo distributes only the generic `docs/*.template.md`
versions. Do not move user content into `docs/`, the `README`, or any committed
file. If you operate for multiple users, keep one private `operating/` per
user's checkout/CWD — do not share one prompt across users.

## 4. Scheduling is your responsibility

**This repo ships no scheduler.** There is no cron entry, no launchd plist, no
daemon, and no timer inside the server. The server runs only when something
starts the TUI agent and that agent calls a tool.

Your team owns the cadence. Whatever you already use — cron, launchd, systemd
timers, or your own scheduling daemon — is what triggers a run. A run is
"start the TUI agent in this repo's directory, with `inbox-mcp` registered, and
inject `operating/daily-run-prompt.md`." The mechanics of *how* your scheduler
launches and drives an interactive TUI agent (vs. a one-shot CLI invocation) are
specific to your tooling and out of scope here.

Operational notes:

- **Idempotency is your safety net for retries.** Calendar upserts dedupe by
  `iCalUID`, and the label step makes the next run's search skip already-handled
  messages. A re-run of the same day should not double-book the calendar. Reply
  drafts and `slack_post`, however, are **not** idempotent — re-running can
  produce a second draft or a second digest. Prefer to mark messages processed
  (label step) so a retry's read query no longer matches them.
- **One run at a time per account.** Don't schedule overlapping sessions against
  the same mailbox.

## 5. Outputs per run

Each run produces two artifacts:

1. **`session.log`** in the CWD (repo root). It is git-ignored. This is the
   per-run record your team inspects when a run misbehaves. (Note: the MCP
   **server's** own diagnostic logging goes to **stderr only** — stdout carries
   JSON-RPC framing — and never includes raw bodies or secrets. The
   `session.log` is the agent session's transcript/output in the CWD, distinct
   from the server's stderr logs.)
2. **One Slack digest** per run, posted by `slack_post` to the configured
   channel (`SLACK_CHANNEL`, default `#schedule`), summarizing what the run did.
   This is the human-facing report; treat "did the digest arrive?" as your
   primary liveness check.

If a run posts no digest, check `session.log` and the server's stderr.

## 6. Safety

These properties are enforced by the **server**, not by the prompt, so they hold
regardless of what the agent decides to do:

- **Drafts are never auto-sent.** `gmail_create_reply_draft` only creates a Gmail
  draft (which also syncs to the user's mail client). There is no send tool in
  this server. A human reviews and sends.
- **Masking runs before the LLM sees anything.** Every body-returning Gmail read
  (`gmail_batch_read_email`, `gmail_read_email_thread`) and message summary
  passes through `masking.sanitize` *inside the server* before returning. The
  pipeline runs in a fixed order — **secrets → allowlist → PII**:
  - **secrets** are **irreversibly** redacted to `[REDACTED:*]` and are *never*
    recoverable;
  - **PII** (names/emails/phones/locations) becomes **reversible** `<TYPE_N>`
    tokens held in an in-memory, per-process vault.
  On the write paths (`calendar_upsert_event`, `slack_post`,
  `gmail_create_reply_draft`), the server `desanitize`s text so real names appear
  in the calendar/Slack/draft — but only PII tokens are restored; `[REDACTED:*]`
  secrets stay redacted forever. Because the vault is **per process**, a PII
  token can only be restored within the **same run** that produced it; don't
  carry tokens across sessions.
- **Secrets live in `~/.config`, not in the repo or agent config.** The server
  loads `~/.config/inbox-mcp/.env` (then a CWD-local `./.env`) and reads
  `SLACK_BOT_TOKEN`, calendar IDs, and credential paths from the environment.
  Real exported env vars always win over file values. The persisted Google token
  is written with `0600` permissions. `credential.json`, `token.json`, `.env`,
  and `operating/` are all git-ignored — keep them that way.

## 7. When the repo moves

The agent runtimes register the server by **absolute path** via
`uv run --directory <path> inbox-mcp` (see the registration snippets in the
project `README.md`). If you move or rename the checkout, **re-register the MCP
with the new `--directory` path** in the relevant agent config (e.g. the Claude
Code / Codex MCP server entry). Also re-confirm:

- the run is started with the **new** path as CWD;
- `GOOGLE_CREDENTIALS_PATH` / `GOOGLE_TOKEN_PATH` (or the CWD-relative
  `credential.json` / `token.json`) still resolve;
- `operating/` and `~/.config/inbox-mcp/.env` are present for the new location.

A stale `--directory` is the most common cause of "the tools disappeared after I
moved the folder."

---

## Onboarding checklist

1. Place the Google OAuth credential and run the one-time OAuth flow (see
   `README.md`). Confirm `token.json` exists with `0600` perms.
2. Put secrets in `~/.config/inbox-mcp/.env`: `SLACK_BOT_TOKEN`, the
   `GOOGLE_CALENDAR_ID_<KEY>` variables your taxonomy needs, and optionally
   `SLACK_CHANNEL`.
3. Register `inbox-mcp` in the TUI agent with the correct `--directory`
   (this repo's absolute path).
4. `cp docs/daily-run-prompt.template.md operating/daily-run-prompt.md` and
   `cp docs/reply-style-guide.template.md operating/reply-style-guide.md`, then
   personalize both; author `operating/email-taxonomy.md`.
5. Do a **manual** run first: start the TUI agent in this repo's CWD and inject
   `operating/daily-run-prompt.md`. Verify a Slack digest arrives and a
   `session.log` is written. Inspect any created drafts / calendar events.
6. Only then wire it into **your** scheduler.
