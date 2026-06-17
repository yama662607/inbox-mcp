# Configuration

This guide covers everything required to run `inbox-mcp` end to end: Google OAuth (Gmail + Calendar), Slack, calendar routing, where secrets live, and how to register the server with a coding agent.

`inbox-mcp` is a **stdio** [FastMCP](https://github.com/modelcontextprotocol/python-sdk) server. It is started by your agent (Claude Code / Codex), which is in turn scheduled by an external daemon. You do not run it as a long-lived network service — the agent spawns it over stdio on demand.

> **Security note (public repo):** Every secret in this guide lives **only** in a gitignored env file or in the gitignored `credential.json` / `token.json`. Nothing secret — no tokens, no calendar IDs — belongs in the repository, in agent registration commands, or in agent config. Use placeholders everywhere else.

---

## Environment variables

All runtime configuration comes from environment variables. Required values are validated lazily at **call time** (via `require_*` accessors), so the server starts and lists its tools even before every secret is set — a tool only fails when you invoke it without its configuration.

| Variable | Required | Default | Purpose |
| --- | --- | --- | --- |
| `GOOGLE_CREDENTIALS_PATH` | For Google tools | `./credential.json` (CWD-relative) | Path to the OAuth **Desktop app** `credential.json` (Gmail API + Calendar API enabled). `~` is expanded. |
| `GOOGLE_TOKEN_PATH` | No | `./token.json` (CWD-relative) | Path where the refresh token is persisted on first auth. Created with `0600` perms. `~` is expanded. |
| `SLACK_BOT_TOKEN` | For Slack tools | _(unset)_ | Slack **Bot User OAuth token** (`xoxb-...`). The `slack_*` tool raises a config error if missing. |
| `SLACK_CHANNEL` | No | `#schedule` | Default channel for the digest post. |
| `GOOGLE_CALENDAR_ID_<KEY>` | For calendar writes | _(none)_ | One variable **per routing key**. The lowercased `<KEY>` suffix becomes a `calendar_key` you pass to the calendar tools, mapped to a **secondary** calendar's ID. Define as many as you need. |

There are no other flags. `<KEY>` is arbitrary: `GOOGLE_CALENDAR_ID_WORK` defines key `work`, `GOOGLE_CALENDAR_ID_PERSONAL` defines key `personal`. No keys are hardcoded — the server adapts to whatever you configure.

---

## 1. Google OAuth (Gmail + Calendar)

The Google tools authenticate as **you** via OAuth, using a Desktop-app client. On first use the server opens a browser for one-time consent, then persists a refresh token so subsequent runs are non-interactive.

### Scopes

The server requests exactly two scopes (`src/inbox_mcp/core/google_auth.py`):

- `https://www.googleapis.com/auth/gmail.modify` — read messages and modify labels (the masking layer reads; nothing is sent).
- `https://www.googleapis.com/auth/calendar` — create and read calendar events.

### Create the Desktop-app credential

1. In the [Google Cloud Console](https://console.cloud.google.com/), create (or pick) a project.
2. **APIs & Services → Library**: enable both **Gmail API** and **Google Calendar API**.
3. **APIs & Services → OAuth consent screen**: configure the consent screen. Add **your own Google account** as a Test user. Add the two scopes above.
4. **APIs & Services → Credentials → Create credentials → OAuth client ID**, choose application type **Desktop app**.
5. Download the client JSON. Save it to the path in `GOOGLE_CREDENTIALS_PATH` (recommended: `~/.config/inbox-mcp/credential.json`).

> **Testing vs Production mode.** While the OAuth consent screen is in **"Testing"** publishing status, Google expires the issued **refresh token after ~7 days**. When that happens the next Google tool call **fails with an auth error** — the server attempts a refresh, the dead refresh token raises `invalid_grant`, and (because the cached creds still carry a refresh token) the code does **not** silently re-open the browser. The error surfaces as a tool `{"error":...}` that the daily prompt routes into the digest's error section; the run does not hang, but **every Google action keeps failing until you re-authenticate** (see [Re-authentication & recovery](#re-authentication--recovery)). For an **unattended daily run, moving the consent screen to "Production" is effectively a hard prerequisite** — otherwise you re-auth roughly weekly. Set publishing status to **"In production"**; with only the gmail/calendar scopes and yourself as the user this typically needs no Google verification for personal use, though the unverified-app warning may still appear during consent (proceed past it for your own account). A Production refresh token has no fixed expiry (it lasts until revoked, unused for ~6 months, or a password change).

### First-run browser consent

The first time a Google tool runs and no valid `token.json` exists, the server runs an interactive `InstalledAppFlow` (`run_local_server(port=0, access_type="offline", prompt="consent")`):

1. It starts a local loopback server on a random port and opens your browser.
2. Sign in with the **same Google account** you added as a Test user and grant the requested scopes.
3. On success the server writes the refresh token to `GOOGLE_TOKEN_PATH` with `0600` permissions.

Because this step needs a real browser, **do the first run interactively** (e.g. invoke a Google tool once from your agent at a terminal you can see) before relying on the scheduled daemon. After that, the token auto-refreshes silently; you only re-consent if the token is revoked or expires (see Testing mode above).

> `credential.json` and `token.json` are both gitignored (`credential.json`, `token.json`, `*.token.json`). Never commit either.

### Re-authentication & recovery

The Google token can die three ways: the **Testing-mode ~7-day expiry**, an explicit **revoke** (Google account → Security → Third-party access), or a **password change**. The server does **not** self-heal from a dead *refresh* token — `creds.refresh()` raises `invalid_grant`, which the tool turns into an error message. So a dead token shows up as **Google tool calls erroring every run** (visible in the digest's ⚠️ error section and the server's stderr), not as a silent hang.

**Recovery procedure:**

1. Delete the stale token: `rm <GOOGLE_TOKEN_PATH>` (default `~/.config/inbox-mcp/token.json`).
2. **Re-run the interactive OAuth flow on a machine with a browser**: trigger one Google tool from the agent at a visible terminal (it will `run_local_server` and open the browser). On a headless host, do this on a desktop and copy the resulting `token.json` over.
3. **Restart the agent/MCP session.** The server caches the built Gmail/Calendar service per process (`_services` in `core/google_auth.py`); a long-lived TUI session that injected the prompt hours ago will keep using the **old** credentials object even after you replace `token.json`. Re-registration is not enough — the stdio server process must be restarted so it rebuilds the service from the new token.

To avoid this loop, run the consent screen in **Production** (no weekly expiry). Back up a known-good `token.json` — losing it forces another interactive browser bootstrap.

---

## 2. Slack

The `slack_*` tool posts the digest using a Slack **bot** token.

1. Create a Slack app at [api.slack.com/apps](https://api.slack.com/apps) (From scratch), in your workspace.
2. **OAuth & Permissions → Scopes → Bot Token Scopes**: add `chat:write`.
3. **Install to Workspace** and copy the **Bot User OAuth Token** — it starts with `xoxb-`. Put it in `SLACK_BOT_TOKEN`.
4. **Invite the bot to the target channel.** A bot with `chat:write` can only post to channels it is a member of. In the channel that matches `SLACK_CHANNEL`, run:

   ```
   /invite @your-bot-name
   ```

If `SLACK_BOT_TOKEN` is unset, the Slack tool raises a clear config error and the rest of the server keeps working. `SLACK_CHANNEL` defaults to `#schedule`.

---

## 3. Calendar routing

Calendar tools never touch your **primary** calendar. They write to and read from **secondary** calendars selected by a `calendar_key` argument, which maps to an environment variable.

### The convention

```
GOOGLE_CALENDAR_ID_<KEY>  →  calendar_key "<key>"  (lowercased)
```

For example:

```
GOOGLE_CALENDAR_ID_WORK=00000000@group.calendar.google.com       # calendar_key "work"
GOOGLE_CALENDAR_ID_PERSONAL=11111111@group.calendar.google.com   # calendar_key "personal"
```

A calendar tool call with `calendar_key="work"` resolves to the ID in `GOOGLE_CALENDAR_ID_WORK`. If you pass a key that has no matching variable, the tool fails with a `ConfigError` that lists the variable it expected and the keys that **are** configured — nothing is written.

### Getting a secondary calendar ID

Use a **secondary** calendar, not your primary one:

1. In Google Calendar, create a new calendar (left sidebar → **Other calendars → +** → **Create new calendar**) or pick an existing secondary one.
2. Open **Settings and sharing** for that calendar → **Integrate calendar**.
3. Copy the **Calendar ID**. Secondary calendar IDs end in `@group.calendar.google.com`.

Define one `GOOGLE_CALENDAR_ID_<KEY>` per category you want to route into. You can add as many as you need; there is no fixed list.

---

## 4. Secrets & the `.env` load order

`inbox-mcp` loads environment files at import time and then trusts the real environment. The load order is (`src/inbox_mcp/config.py`):

1. `~/.config/inbox-mcp/.env` — the recommended home for your secrets.
2. `./.env` — project-local, optional (relative to the process working directory).
3. **Real (already-exported) environment variables — these always win.**

The loader uses `os.environ.setdefault`, so a value from an env file **never overrides** a variable that is already exported in the environment, and an earlier file's value is not overridden by a later file. Real env > `~/.config/inbox-mcp/.env` > `./.env`.

### Where secrets must live

Secrets belong **only** in a gitignored env file — and `chmod 600` it:

```sh
mkdir -p ~/.config/inbox-mcp
cp /path/to/inbox-mcp/.env.example ~/.config/inbox-mcp/.env
chmod 600 ~/.config/inbox-mcp/.env
# then edit it and fill in real values
```

A starter file lives at `.env.example` in the repo — it is the **only** env file that belongs in version control. A filled-in `.env`, plus `credential.json` and `token.json`, are all gitignored.

Example `~/.config/inbox-mcp/.env`:

```dotenv
# --- Google OAuth (Gmail + Calendar) ---
GOOGLE_CREDENTIALS_PATH=~/.config/inbox-mcp/credential.json
GOOGLE_TOKEN_PATH=~/.config/inbox-mcp/token.json

# --- Slack ---
SLACK_BOT_TOKEN=xoxb-REPLACE-ME
SLACK_CHANNEL=#schedule

# --- Calendar routing ---
GOOGLE_CALENDAR_ID_WORK=00000000@group.calendar.google.com
GOOGLE_CALENDAR_ID_PERSONAL=11111111@group.calendar.google.com
```

**Do not** put secrets in the repository, in shell rc files that get committed, or in your agent's MCP registration / config. Keep them in the gitignored env file (or export them yourself into the environment).

---

## 5. Registering the server with an agent

The server is a stdio MCP server. Its console entrypoint is `inbox-mcp` (defined in `pyproject.toml` as `inbox-mcp = "inbox_mcp.__main__:main"`), which registers the tools and calls `mcp.run()` over stdio. Use [`uv`](https://docs.astral.sh/uv/) to run it from the repo directory so the project's dependencies and Python (`>=3.13`) are used.

The registration carries **no secrets** — they come from the env file / real environment described above.

### Claude Code

```sh
claude mcp add inbox-mcp -- \
  uv run --directory /path/to/inbox-mcp inbox-mcp
```

### Codex

```sh
codex mcp add inbox-mcp -- \
  uv run --directory /path/to/inbox-mcp inbox-mcp
```

In both cases:

- Replace `/path/to/inbox-mcp` with the absolute path to your clone.
- `uv run --directory <repo>` resolves the project's environment regardless of the agent's working directory, then launches the `inbox-mcp` console script.
- The launched process inherits the agent's environment and reads `~/.config/inbox-mcp/.env` at startup. **Do not pass tokens or calendar IDs on this command line or in the agent's config** — keep them in the gitignored env file.

After registration, do one **interactive** Google tool call (so the one-time browser consent in §1 can complete and write `token.json`) before handing the server over to the scheduled daemon.

---

## Verification checklist

- `~/.config/inbox-mcp/.env` exists, is `chmod 600`, and is **not** in git.
- `credential.json` is a **Desktop app** client with Gmail API + Calendar API enabled; your account is a Test user (or the consent screen is in Production for a long-lived token).
- First Google tool call opened a browser, you consented, and `token.json` was written (`0600`).
- `SLACK_BOT_TOKEN` starts with `xoxb-`, has `chat:write`, and the bot is invited to `SLACK_CHANNEL`.
- Each `GOOGLE_CALENDAR_ID_<KEY>` points at a **secondary** calendar (`...@group.calendar.google.com`); the keys you intend to use resolve without a `ConfigError`.
- The agent registration command references the repo path only — no secrets on the command line.