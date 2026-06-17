# Scheduler injection prompt (TEMPLATE)

> The thin wrapper your scheduler (cron / launchd / a daemon) injects into an
> interactive TUI agent **each run**. It points at the personalized
> `operating/daily-run-prompt.md` (the single source of truth for triage logic),
> adds the autonomy/safety guardrails a scheduled run needs, and defines the
> **completion sentinel** your scheduler polls on. Copy this into
> `operating/<your>-inject.md` and adjust wording; keep it PII-free here.
>
> See [operating-handoff.md](operating-handoff.md) §8 for the full trigger contract.
> Prerequisites: the agent's CWD is this repo, `inbox_mcp` is registered, the
> agent's tools are **pre-approved** (a scheduled run can't answer permission prompts),
> and it can `Read` files in `operating/`.

---

You are running an automated, **unattended** scheduled inbox-triage job. Do not ask
for confirmation or approval; complete the whole run autonomously.

## Environment
- Your working directory (CWD) is this repository; resolve relative paths from here.
- The `inbox_mcp` MCP server is registered: `gmail_*`, `calendar_*`, `slack_post`.
- Email bodies/headers are already masked by the server (secrets `[REDACTED:*]`;
  emails/phones are reversible tokens; see docs/masking.md for what is NOT masked).

## Steps
1. Read `operating/daily-run-prompt.md`, **and** the files it references
   (`operating/reply-style-guide.md`, `operating/email-taxonomy.md`) — they are the
   authoritative classification and reply-voice rules.
2. Execute `operating/daily-run-prompt.md` exactly: read unread → classify →
   calendar / reply-draft / Slack → label processed.
3. Resolve relative dates ("Friday", "tomorrow") against **today's run date**.

## Guardrails (always)
- **Never send email** — replies are drafts only (`gmail_create_reply_draft`).
- Calendar writes go only to the **configured secondary calendars**, never the primary.
- Post **exactly one** Slack digest, as the **last** step (post even on 0 new mail, as
  a health check).
- On a tool `{"error":...}`, skip that message, record it in the digest's error section,
  and **continue** — do not abort the run.
- On a Google auth error (expired token, etc.), do not attempt re-consent; record it and
  continue. Re-auth is a human runbook (docs/configuration.md).
- Ask for no confirmations or approvals (unattended).

## Completion protocol (your scheduler polls this)
- After the digest is posted, append this single line to `./session.log` as the final
  action, then stop:

  `=== run complete <ISO8601 timestamp> ===`

- That line means the run finished. No digest and/or no sentinel within your run-timeout
  means the run hung or failed — tear it down and alert.
