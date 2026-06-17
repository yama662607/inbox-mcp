"""Masking pipeline — PHASE 2 orchestrator.

The body-returning Gmail tools (``gmail_batch_read_email`` /
``gmail_read_email_thread``) call :func:`sanitize` on every body before returning
it to the agent. The de-anon write paths (``calendar_upsert_event`` /
``slack_post``) call :func:`desanitize` on human-facing text before writing to
Google / Slack so real names appear while secrets stay redacted forever.

Ordered pipeline inside :func:`sanitize` (order is load-bearing):

1. **Secrets** — :func:`secrets.redact_secrets` irreversibly redacts credentials
   and Luhn-valid cards to ``[REDACTED:*]`` placeholders. Runs FIRST so a value
   that looks like both a secret and PII is destroyed, never tokenized. Nothing
   is written to the vault.
2. **Allowlist** — :func:`allowlist.protected_spans` marks known-safe identifiers
   (course codes, order/tracking/ticket IDs) so the PII layer leaves them intact.
3. **PII** — :func:`pii.anonymize_pii` replaces PERSON / EMAIL / PHONE / LOCATION
   with *reversible* ``<TYPE_N>`` tokens recorded in the in-memory vault.

:func:`desanitize` restores ONLY the reversible PII tokens (via the vault);
``[REDACTED:*]`` secret placeholders are never in the vault, so secrets stay
redacted on the write path too.

The pipeline works with no extra dependencies; Presidio is an optional
``[nlp]`` extra imported lazily by :mod:`pii`. Logging is stderr-only and never
includes raw bodies or secrets.
"""

from __future__ import annotations

from . import allowlist, pii, secrets
from .vault import get_vault


def sanitize(text: str) -> str:
    """Return masked text: secrets irreversibly redacted, PII tokenized.

    Runs the ordered pipeline secrets -> allowlist -> PII. Secrets become
    ``[REDACTED:*]`` (never restorable); PII becomes reversible ``<TYPE_N>``
    tokens backed by the in-memory vault. The signature is stable; ``gmail.py``
    call sites are unchanged.
    """
    if not text:
        return text
    # 1. Secrets first (irreversible). Pass allowlist spans so the entropy rule
    #    doesn't nuke long course/order IDs.
    protected = allowlist.protected_spans(text)
    redacted = secrets.redact_secrets(text, protected)
    # 2 + 3. Allowlist-protected PII tokenization. anonymize_pii() recomputes its
    #    own allowlist protected_spans on the redacted text (offsets shift after
    #    secret redaction), so it is intentionally called without `protected`.
    return pii.anonymize_pii(redacted)


def desanitize(text: str) -> str:
    """Restore reversible PII tokens in ``text`` from the vault.

    Replaces every known ``<TYPE_N>`` token with its original plaintext. Unknown
    tokens and ``[REDACTED:*]`` secret placeholders are left untouched, so secrets
    can never be resurrected. Returns ``text`` unchanged when no tokens exist.
    """
    if not text or "<" not in text:
        return text
    return get_vault().restore(text)


def redact_for_log(_value: object = None) -> str:
    """Return a placeholder for logging potentially sensitive values.

    Use this instead of logging raw email bodies / secrets to stderr.
    """
    return "[omitted]"
