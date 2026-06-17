# Contributing to inbox-mcp

inbox-mcp is a Python [FastMCP](https://github.com/modelcontextprotocol/python-sdk)
server that exposes `gmail_*` / `calendar_*` / `slack_*` tools to a TUI coding
agent (Claude Code / Codex). It **reads and masks** email, **upserts** Google
Calendar events, and **posts** a Slack digest. The whole design is organized
around one rule: raw personal data and credentials must never reach the model.
Please read this whole document before opening a PR — especially the
[masking-first philosophy](#masking-first-philosophy) and
[security policy](#security-policy).

## Dev setup (uv)

This project targets **Python ≥ 3.13** and is managed with
[`uv`](https://docs.astral.sh/uv/).

```sh
# 1. Core dependencies (everything the server needs to run + the dev group).
uv sync

# 2. Run the tests.
uv run pytest
```

The masking pipeline runs with **no extra dependencies** — email/phone PII is
covered by a regex baseline, and all secret/card/code redaction is pure stdlib.
Full `PERSON` / `LOCATION` NER is an **optional** backend (Microsoft Presidio +
spaCy), gated behind the `nlp` extra and imported lazily in
`src/inbox_mcp/masking/pii.py`:

```sh
# Optional: install the Presidio NLP backend...
uv sync --extra nlp

# ...then download a spaCy model. en_core_web_lg is preferred; en_core_web_sm
# is a smaller fallback. The code probes for lg first, then sm.
uv run python -m spacy download en_core_web_lg
```

When the `nlp` extra (or a spaCy model) is absent, the PII layer logs a warning
once and falls back to the regex baseline; names and locations are simply not
detected. The masking tests reflect this: `test_person_reversible` is
`skipif`-guarded on `presidio_analyzer` being importable, so a plain `uv sync`
run is green and a `--extra nlp` run additionally exercises NER.

## Package layout

```
src/inbox_mcp/
  app.py            # the shared FastMCP instance (`mcp`); imported by every tool module
  __main__.py       # console entrypoint: imports the tool modules, then mcp.run()
  config.py         # env-driven Settings (lazy: required values validated at call time)
  logging_setup.py  # stderr-only logging (stdout is reserved for JSON-RPC framing)
  gmail.py          # gmail_* tools (search / read / label / reply-draft)
  calendar.py       # calendar_* tools (upsert / list)
  slack.py          # slack_* tool (post the digest)
  core/             # service plumbing, not tools
    google_auth.py  #   OAuth + Gmail/Calendar service builders
    slack_client.py #   thin Slack HTTP client
    errors.py       #   handle_error(): exception -> actionable string
  masking/          # the privacy pipeline (see below)
    __init__.py     #   orchestrator: sanitize() / desanitize()
    secrets.py      #   layer 1 — irreversible credential/card/code redaction
    allowlist.py    #   layer 2 — known-safe identifiers that must survive masking
    pii.py          #   layer 3 — reversible PII tokenization (regex + optional Presidio)
    vault.py        #   in-memory, per-process token <-> plaintext map
tests/
  test_masking.py   # the masking pipeline's behavioral contract
```

Tool modules import `mcp` from `app.py` and register tools with
`@mcp.tool`. `__main__.py` imports `inbox_mcp.gmail`, `inbox_mcp.calendar`, and
`inbox_mcp.slack` purely to trigger those decorators — this is why the instance
lives in its own `app.py` (to avoid a circular import).

## Masking-first philosophy

`masking.sanitize(text)` runs an ordered, **load-bearing** pipeline:

1. **Secrets** (`secrets.redact_secrets`) — runs FIRST and is **irreversible**.
   Credentials, Luhn-valid cards, and OTP/verification codes become
   `[REDACTED:SECRET]` / `[REDACTED:KEY]` / `[REDACTED:CARD]` / `[REDACTED:CODE]`
   placeholders. Nothing is written to the vault, so a redacted secret can never
   be restored — even on a write path.
2. **Allowlist** (`allowlist.protected_spans`) — marks known-safe identifiers
   (course codes, order/tracking/ticket IDs, dates/times, UUIDs, postal codes)
   so the PII layer leaves them readable.
3. **PII** (`pii.anonymize_pii`) — replaces `PERSON` / `EMAIL` / `PHONE` /
   `LOCATION` with **reversible** `<TYPE_xxxxxxxx>` tokens recorded in the
   in-memory vault.

`masking.desanitize(text)` restores **only** the reversible PII tokens via the
vault. Secret placeholders are never in the vault, so they stay redacted.

The two non-negotiable invariants:

- **Every new body-returning field MUST pass through `sanitize`.** Read tools
  (`gmail_batch_read_email`, `gmail_read_email_thread`, and the message
  summaries) already sanitize `from` / `to` / `cc` / `subject` / `snippet` /
  `body`. If you add any field that carries email content to the model, wrap it
  in `sanitize(...)`. The one deliberate exception is the dedicated RFC822
  `message_id` field, returned **raw** for the Apple Mail deep link — it is not
  allowlisted at the body level on purpose (a body-level `<addr@host>` allowlist
  would also leak ordinary From/To/Cc addresses). See the `apple_mail_url` /
  `contact_header_email` tests for that boundary.
- **Write paths desanitize in-process, never re-fetch.** `calendar_upsert_event`,
  `slack_post`, and `gmail_create_reply_draft` call `desanitize` on the
  human-facing text right before writing to Google / Slack, so real names appear
  but secrets stay `[REDACTED:*]`. Because the vault is per-process, a token only
  resolves if it was produced by a read **in the same run** — a fabricated or
  stale token is left untouched.

The vault (`masking/vault.py`) is **in-memory only**: no `vault.db`, no
`vault.key`, nothing on disk. Tokens use an unguessable random hex suffix (not a
`<EMAIL_1>` counter), are deterministic within a run, and vanish on restart.
Logging never includes raw bodies, originals, or secrets — use
`masking.redact_for_log` / `vault.redact_token_n` for anything potentially
sensitive.

When you touch masking, treat `tests/test_masking.py` as the contract. It uses
**only documented dummy data** (the AWS docs sample key, the Visa test card
`4111 1111 1111 1111`, `taro@example.com`). Never add a real secret or real
personal value to a test.

## Adding a new MCP tool

Follow the existing tools in `gmail.py` / `calendar.py` / `slack.py`:

1. **Pydantic input model** with `model_config = ConfigDict(extra="forbid")` and
   a `Field(..., description=...)` per argument. Descriptions are the agent's
   only documentation — write them for an LLM caller.
2. **`@mcp.tool`** with a clear `name` + `description` and `annotations`
   (`readOnlyHint` / `destructiveHint` / `idempotentHint` / `openWorldHint`).
3. **`async def`** taking the model and returning a **JSON string**
   (`json.dumps({...})`), not a dict. On error, return
   `json.dumps({"error": handle_error(e)})` — never raise out of a tool.
4. **Sanitize / desanitize at the boundary.** A read path sanitizes anything
   derived from email content before returning it; a write path desanitizes
   human-facing text just before the external call.
5. **Offload blocking I/O.** The Google client is synchronous, so wrap both the
   service build and every `.execute()` in `asyncio.to_thread(...)`.
6. **Logging is stderr-only.** Use `get_logger(__name__)`; never `print`. stdout
   carries JSON-RPC framing and must stay clean.
7. If the tool lives in a new module, add it to `_TOOL_MODULES` in `__main__.py`
   so its decorators run at startup.

## Adding a masking rule

Each layer has a single, obvious extension point:

- **Secrets** — append a `Rule(name=..., regex=..., placeholder=..., group=...)`
  to the `RULES` list in `masking/secrets.py`. `group` selects which capture
  group is the actual secret (default `0` = whole match). Fixed-prefix rules and
  the Luhn card detector intentionally ignore the allowlist — a real credential
  is always redacted. Add a test that asserts the secret is gone **and** that
  `desanitize` does not bring it back (it must be irreversible).
- **Allowlist** — append a `(name, compiled_regex)` tuple to
  `ALLOWLIST_PATTERNS` in `masking/allowlist.py`. Anchor with `\b` so partial
  matches inside larger tokens don't accidentally protect unrelated text. The
  `name` is for logging / Presidio recognizer naming only and is never written
  into output. Add a test that the identifier survives `sanitize` with no token
  issued (see `test_course_code_survives`).
- **PII** — add a `(entity_type, pattern)` to `_BASELINE_RULES` in
  `masking/pii.py` for a new reversible type, or extend `_PRESIDIO_ENTITY_MAP` /
  `_PRESIDIO_ENTITIES` to map a Presidio entity to a token prefix. New reversible
  types must round-trip: tokenized on read, restored by `desanitize` on write.

Order matters: secrets run before the allowlist and PII, so a value that looks
like both a secret and PII is destroyed, never tokenized. Keep it that way.

## Security policy

This is a **public** repository handling a real inbox. Treat it accordingly.

- **NEVER commit secrets or credentials.** `credential.json`, `token.json`,
  `*.token.json`, and `.env` are gitignored — keep it that way and double-check
  `git status` before committing. Secrets belong in your local-only
  `~/.config/inbox-mcp/.env` (chmod `600`), never in source, tests, docs, or
  agent instruction files. The only env file that belongs in the repo is
  `.env.example`, with placeholder values.
- **No personal data in the repo.** No real names, email addresses, employer or
  school names, or absolute home paths. Use generic placeholders
  (`you@example.com`, `/path/to/inbox-mcp`, `GOOGLE_CALENDAR_ID_WORK`). Tests use
  documented dummy values only.
- **Reporting a vulnerability:** please report security issues **privately** via
  GitHub Security Advisories (or a private channel to the maintainers) — do
  **not** open a public issue or PR that discloses the problem before a fix is
  available.

## Pull request expectations

- `uv run pytest` passes. If you change masking behavior, add or update a test in
  `tests/test_masking.py` (dummy data only) that captures the new contract.
- Match the existing style: typed Pydantic inputs, JSON-string returns,
  `asyncio.to_thread` around blocking Google calls, stderr-only logging, errors
  routed through `handle_error`.
- Keep changes surgical — touch only what your change requires; don't refactor or
  reformat unrelated code.
- No new runtime dependencies unless clearly justified; keep the no-extras path
  working (Presidio stays optional and lazily imported).
- Describe what changed and why, and confirm no secrets or personal data are
  included.
