# Masking & Privacy Design

`inbox-mcp` is built so a TUI coding agent (Claude Code / Codex) can read your
email, write calendar events, and post a Slack digest **without ever seeing your
raw secrets** and **without leaking personal data into long-lived stores**.

Every email body the agent receives has been run through a masking pipeline
first. Credentials are destroyed; personal data (names, emails, phone numbers,
locations) is swapped for short reversible placeholder tokens so the agent can
still reason about "who" and "what" — and the *real* values are spliced back in
only at the last moment, just before text is written to Google Calendar or
Slack.

All of this lives in `src/inbox_mcp/masking/`:

| Module | Layer | Role |
| --- | --- | --- |
| `secrets.py` | 1. Secrets | Irreversibly redact credentials / cards / OTP codes |
| `allowlist.py` | 2. Allowlist | Mark known-safe identifiers so later layers skip them |
| `pii.py` | 3. PII | Tokenize names / emails / phones / locations (reversible) |
| `vault.py` | — | In-memory, per-process store backing the reversible tokens |
| `__init__.py` | — | Orchestrator: `sanitize()` / `desanitize()` |

## Where it runs

Two entry points in `__init__.py` bracket the agent's view of the world:

- **`sanitize(text)`** is called on every email body by the body-returning Gmail
  tools (`gmail_batch_read_email` / `gmail_read_email_thread`) **before** the
  body is handed to the agent.
- **`desanitize(text)`** is called on human-facing text by the write paths
  (`calendar_upsert_event` / `slack_post`) **before** that text is written to
  Google / Slack, so real names reappear while secrets stay redacted.

```
Gmail body ──sanitize()──► agent sees masked text ──agent drafts──►
draft text ──desanitize()──► Calendar / Slack see de-tokenized text
```

## The ordered pipeline

`sanitize()` runs three layers in a fixed order. **The order is load-bearing.**

```
raw text
  │
  │ 1. secrets.redact_secrets()      ── IRREVERSIBLE, nothing stored
  ▼
  │ 2. allowlist.protected_spans()   ── marks known-safe spans
  ▼
  │ 3. pii.anonymize_pii()           ── REVERSIBLE <TYPE_x> tokens in vault
  ▼
masked text → agent
```

### 1. Secrets first (irreversible)

`secrets.redact_secrets()` runs **first**, on the raw body, so that anything
that looks like a credential is destroyed before any other layer can tokenize it
or hand it back. A value that looks like *both* a secret and PII is therefore
always destroyed, never tokenized.

Every hit is replaced with a clear, fixed placeholder and **nothing is written
to the vault** — there is no way to restore it:

| Placeholder | Emitted for |
| --- | --- |
| `[REDACTED:SECRET]` | API keys, tokens, connection strings, `password:`/`secret:` assignments, high-entropy blobs |
| `[REDACTED:KEY]` | PEM private-key blocks (`-----BEGIN ... PRIVATE KEY-----`) |
| `[REDACTED:CARD]` | Luhn-valid payment-card numbers |
| `[REDACTED:CODE]` | One-time / verification / login codes (EN + JP labels) |

Detection combines three strategies, most-confident first:

1. **Fixed-prefix / structural regex rules** (Gitleaks-style) for high-signal
   shapes — AWS access keys, GitHub PATs, Slack tokens, Google API keys, Stripe
   keys, SendGrid keys, PEM private-key blocks, JWTs, DB/broker connection
   strings with inline credentials, contextual `password: ...` /
   `token: ...` assignments, and OTP codes. These are compiled Python regexes in
   the module-level `RULES` list — the project never shells out to the
   `gitleaks` binary.
2. **Luhn-validated credit cards** — a 13–19 digit run only redacts if it passes
   the Luhn checksum, so a real card disappears but a random 16-digit order
   number survives.
3. **Generic Shannon-entropy fallback** — long base64/hex-ish tokens whose
   per-character entropy exceeds `ENTROPY_THRESHOLD` (4.0 bits/char), for keys
   that match no known prefix. Candidates inside an allowlist-protected span or a
   URL are skipped.

The fixed rules and the card detector intentionally **ignore the allowlist** — a
real key or card is always redacted regardless of surrounding text. Only the
generic entropy rule respects allowlist spans (so a long course/order ID is not
mistaken for a high-entropy secret).

### 2. Allowlist (never masked)

`allowlist.protected_spans()` marks spans that look superficially like PII or
high-entropy secrets but are actually harmless identifiers you want to stay
readable. Detected entities overlapping a protected span are **dropped** by the
PII layer, and the entropy rule skips candidates inside them.

The shipped `ALLOWLIST_PATTERNS` are:

| Name | Examples |
| --- | --- |
| `COURSE_CODE` | `PHYS-227`, `CS101`, `MATH 240`, `EECS281` |
| `STUDENT_ID` | `21A12345`, `A1234567` |
| `ORDER_ID` | `ORDER-5582-9931`, `ORD-12345`, `ORDER #12345` |
| `TRACKING_NUMBER` | UPS `1Z…` + 16 alnum; 12–22 digit USPS/FedEx runs |
| `TICKET_ID` | `PROJ-123`, `#1234` |
| `DATE_TIME` | ISO-8601 `2026-06-20`, `2026-06-20T14:00`, `2026-06-20 14:00:00` |
| `CLOCK_TIME` | `17:30`, `10:56:00` |
| `UUID` | `xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx` |
| `JP_POSTAL` | `〒606-8502` (requires the 〒 marker) |

Dates and clock times are explicitly never masked: the agent needs them readable
to reason about meetings and write calendar events. Allowlisting them also stops
the PII phone baseline from tokenizing date-shaped digit runs.

> Note: RFC822 Message-IDs and body-level `Name <addr@host>` headers are
> intentionally **not** allowlisted. The Apple-Mail deep-link Message-ID comes
> from a dedicated header returned raw (never passed through `sanitize`), and a
> body-level angle-bracket-email pattern would protect — and thus leak — ordinary
> From/To/Cc addresses.

### 3. PII (reversible)

`pii.anonymize_pii()` detects personal data and replaces each hit with a
**reversible** `<TYPE_x>` token recorded in the in-memory vault. The same
original value maps to the same token within a run.

Two backends, selected **per body, not combined**:

1. **Presidio (optional `[nlp]` extra).** When `presidio-analyzer` and a spaCy
   model (`en_core_web_lg` preferred, else `en_core_web_sm`) are installed, an
   `AnalyzerEngine` provides NER — including **PERSON** and **LOCATION**.
   Presidio is used for *detection only*; its spans are mapped to vault-backed
   tokens, not its own anonymizer operators. The analyzer is lazily imported and
   cached, and a missing dependency/model is logged exactly once.
2. **Regex baseline (always available).** `EMAIL` and `PHONE` regexes cover the
   common reversible PII with no extra dependencies.

> **Important — names are NOT masked by default, and Presidio is English-only.**
> - Without the `[nlp]` extra, the baseline detects **email and phone only**;
>   **names and locations stay unmasked** (they go to your model as-is).
> - The two backends are **mutually exclusive per body** (`anonymize_pii` uses
>   Presidio's spans *or*, if it returns none, the regex baseline — never the
>   union). Installing Presidio therefore *replaces* the baseline for any body it
>   produces spans on, which can change email/phone coverage — not strictly add to it.
> - The spaCy model is **English** (`en_core_web_*`). **Non-English names/locations
>   (e.g. Japanese 山田太郎) are not detected even with the `[nlp]` extra.** There is
>   no Japanese NER here by design — so for a Japanese mailbox, names reach the
>   model regardless. Treat unmasked names as an accepted property, not a gap to
>   fix with `[nlp]`.
>
> To add (English) PERSON/LOCATION masking anyway: install the extra and a model
> (`uv sync --extra nlp` then `python -m spacy download en_core_web_lg`).

Token type prefixes: `PERSON`, `EMAIL`, `PHONE`, `LOCATION`, `ORG`.

## Reversible vs. irreversible — the core invariant

| | Irreversible | Reversible |
| --- | --- | --- |
| Produced by | Secrets layer | PII layer |
| Looks like | `[REDACTED:SECRET]` / `[REDACTED:KEY]` / `[REDACTED:CARD]` / `[REDACTED:CODE]` | `<EMAIL_x>` / `<PHONE_x>` / `<PERSON_x>` / `<LOCATION_x>` |
| Stored in vault? | **No** | Yes (in-memory) |
| Restored by `desanitize()`? | **Never** | Yes |

`desanitize()` restores **only** the reversible PII tokens, by looking each one
up in the vault. `[REDACTED:*]` placeholders are never in the vault, so secrets
can never be resurrected on the write path. Unknown tokens are left untouched.

```
sanitize:   "Call me, key is sk_live_…"  ->  "Call <PHONE_b3>, key is [REDACTED:SECRET]"
desanitize: "Call <PHONE_b3>, key is [REDACTED:SECRET]"  ->  "Call 555-0142, key is [REDACTED:SECRET]"
                  ▲ phone restored                                              ▲ secret still gone
```

## The vault is in-memory and per-process

The vault (`vault.py`) maps reversible tokens to their originals so
`desanitize()` can splice real values back in. Key properties:

- **In-memory / per-process only.** The maps live in the process and are never
  written to disk — there is no `vault.db` and no `vault.key`, and
  `cryptography` is not required. **Restarting the process clears the vault**, so
  a token from a previous run can never be restored.
- **Unguessable, random token suffixes.** Each new `(entity_type, original)`
  pair mints `<ENTITY_rand>` where `rand` is random hex from Python's `secrets`
  module (e.g. `<EMAIL_a1b2c3d4>`) — **not** a sequential counter. Because the
  suffix is unpredictable, the agent cannot fabricate or guess a valid token; a
  token can only be restored if this process actually produced it in the current
  context.
- **Deterministic within the process.** The same `(entity_type, original)`
  always returns the same token; different originals get different tokens.
- **Secrets are never stored here.** The secrets layer redacts irreversibly and
  never touches the vault.

> **Consequence:** sanitize and the matching desanitize must happen **in the same
> process run.** The agent should not persist masked text across restarts and
> expect tokens to round-trip — once the process exits (or `reset_scope()` is
> called), the mapping is gone and the tokens become inert.
>
> In the docs above, `<EMAIL_x>` / `<PHONE_b3>` etc. are shortened for
> readability. Real tokens carry an 8-hex-char random suffix.

## Before → after examples

All values below are **fake**.

**1. A secret + a real name (Presidio installed).**

```
in:   Hi Jordan, your deploy token is ghp_AbcDef0123456789AbcDef0123456789Abcd. Thanks!
out:  Hi <PERSON_5e1f>, your deploy token is [REDACTED:SECRET]. Thanks!
```

`Jordan` becomes a reversible token (restored before a Slack post); the GitHub
PAT is gone forever. *Without* the `[nlp]` extra, `Jordan` would stay as
plaintext — the regex baseline does not detect names.

**2. PII the baseline catches, plus an allowlisted code.**

```
in:   Reach me at sam@example.com or 555-0142 about order ORDER-5582-9931.
out:  Reach me at <EMAIL_a1b2c3d4> or <PHONE_7f9c2d10> about order ORDER-5582-9931.
```

Email and phone are tokenized (reversible). `ORDER-5582-9931` matches the
`ORDER_ID` allowlist and is left readable.

**3. A one-time code and a card number.**

```
in:   Your verification code is 824193. Card on file: 4111 1111 1111 1111.
out:  Your verification code is [REDACTED:CODE]. Card on file: [REDACTED:CARD].
```

The OTP and the Luhn-valid card are both irreversibly redacted — neither is
stored, so `desanitize()` leaves both `[REDACTED:*]` placeholders untouched.

## Extending the rules

The pipeline is designed to grow by editing two lists.

### Add a secret shape — `RULES` in `secrets.py`

Append a `Rule(...)`. Order isn't significant for correctness (spans are merged
left-to-right, more specific placeholders win on overlap), but more specific
rules are listed first for readability.

```python
RULES.append(
    Rule(
        name="example-service-key",
        regex=re.compile(r"\bexsk_[0-9A-Za-z]{32}\b"),
        placeholder=REDACTED_SECRET,   # or REDACTED_KEY / REDACTED_CARD / REDACTED_CODE
        # group=2,  # set when the secret is a capture group, not the whole match
    )
)
```

Use `group=` when only part of the match is the secret (e.g. the value in a
`label: value` assignment). Remember: fixed rules ignore the allowlist by
design, so only add shapes you are sure should always be destroyed.

### Add a known-safe identifier — `ALLOWLIST_PATTERNS` in `allowlist.py`

Append `(name, compiled_regex)`. The `name` is for logging / Presidio recognizer
naming only and is never written into output. Anchor patterns with word
boundaries so a partial match inside a larger token doesn't accidentally protect
unrelated text.

```python
ALLOWLIST_PATTERNS.append(
    ("INVOICE_ID", re.compile(r"\bINV-\d{4,}\b")),
)
```

New allowlist entries automatically feed both consumers: the PII layer's
pre/post filter and the secrets entropy rule's skip list. When Presidio is
installed they are also registered as `PatternRecognizer`s (via
`allowlist_recognizers()`) so NER context scoring doesn't promote them.

## Logging safety

Logging is **stderr-only and never includes raw bodies or secrets.** The vault
logs only counts and suffix-stripped token placeholders (`<EMAIL_*>` via
`redact_token_n`), and `redact_for_log()` returns `[omitted]` in place of any
potentially sensitive value.

## Trust boundary — what is NOT masked

Masking guards the **happy-path read surface** (bodies, snippets, headers of the
Gmail read tools). Several things sit *outside* that boundary — know them:

- **Names / non-English PII** — unmasked by default (see the Important callout above).
- **Tool error strings** — `core/errors.py` builds messages from the raw
  exception, including an upstream HTTP response excerpt (`resp.text[:300]`, for
  Slack/HTTP errors) and the fallback `f"{type}: {exc}"`. These are *not* run
  through `sanitize`. They reach the agent (and may land in the digest's
  ⚠️ error section). In practice they carry API metadata, not email bodies, but
  treat error text as untrusted-for-PII.
- **De-tokenized write outputs** — by design, `desanitize()` restores real names /
  emails / phones into what you write to Calendar, Slack and the reply draft.
  Those destinations therefore hold real PII (secrets stay redacted).
- **`session.log`** — written by the *prompt* (not the server) and contains
  human-readable, de-tokenized results (company / person names). It is a
  PII-bearing file at rest. See `docs/operating-handoff.md` §5 for handling
  (permissions, rotation).
- **The model itself** — masked text still goes to whatever LLM backs your agent.
  Masking limits the blast radius; it does not remove the need to trust that model.
