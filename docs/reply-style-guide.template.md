# Reply-voice guide (TEMPLATE)

> A generic skeleton for teaching the agent to draft replies in *your* voice via
> `gmail_create_reply_draft`. **Copy this into `operating/reply-style-guide.md`**
> and fill in the `<…>` placeholders from your own sent mail. The best way to fill
> it: paste 5–10 of your real sent replies and extract the patterns below.
>
> Drafts are **never sent** — you review and send them yourself.

---

## 1. Structure template

```
<salutation / recipient line>

<opening greeting + who you are>

<body: thanks → the point (propose times / confirm / ask)>

<closing>

<signature>
```

- **Salutation** — how you address a company vs. an individual.
- **Opening** — first contact vs. an ongoing thread (usually shorter).
- **Body** — keep it "thanks + the point"; don't pad.
- **Closing / signature** — your fixed sign-off block.

## 2. Tone

- Overall register: `<e.g. formal / friendly-professional / casual>`.
- Cushion phrases you use: `<…>`.
- First person you prefer: `<…>`.

## 3. Common intents (fill with your real phrasings)

- **Propose meeting times**: `<your phrasing>` — and your scheduling preferences
  (e.g. `<preferred days/times>`), used when suggesting new slots.
- **Confirm attendance**: `<your phrasing>`.
- **Ask about a process / next step**: `<your phrasing>`.
- **Decline / apologize for a change**: `<your phrasing>`.

## 4. Generation rules

- Default to a short "thanks + point" reply; do not be verbose.
- Date format in the body is prose (`<your local format>`); the calendar tool uses
  ISO separately — don't conflate them.
- **Never restore secrets**: drafts are de-tokenized for PII before saving, but
  `[REDACTED:*]` values stay redacted — never re-introduce them.
- **Never send** — draft only; you do the final review and send.
- Omit any one-off boilerplate (e.g. a temporary "my address changed" note) unless
  you add it yourself.

## 5. Few-shot examples (add your own, with names/addresses generalized)

```
<paste 2–3 of your real replies here, with personal details replaced by placeholders>
```
