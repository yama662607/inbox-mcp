"""Allowlist layer — suppress known-safe patterns so they survive masking.

This is layer 3 of the Phase 2 masking pipeline (Secrets -> Allowlist ->
PII -> Vault). It identifies spans of text that look superficially like PII or
high-entropy secrets but are in fact harmless identifiers a user genuinely wants
to keep readable: university course codes (``PHYS-227``, ``CS101``,
``MATH 240``, ``EECS281``), student-id-like tokens, and order / tracking /
ticket numbers.

The spans returned by :func:`protected_spans` are consumed in two places:

* the PII layer drops any detected entity overlapping a protected span (used as
  a pre-filter for the regex baseline and a post-filter on Presidio results);
* the secrets high-entropy generic rule skips candidates inside protected spans
  so a long course / order id is not mistaken for a secret.

Fixed-prefix secret rules (AWS keys, GitHub PATs, JWTs, private keys, Luhn-valid
cards) are intentionally NOT subject to the allowlist — a real credential must
always be redacted regardless of surrounding text.

Pure stdlib + :mod:`re`; no third-party dependency. When Presidio is present the
caller may additionally feed :func:`presidio_allow_list` /
:func:`allowlist_recognizers` to the analyzer so NER context scoring does not
promote these patterns.
"""

from __future__ import annotations

import re

# ---------------------------------------------------------------------------
# Allowlist patterns
#
# Each entry is (name, compiled-regex). ``name`` is human-readable for logging /
# Presidio recognizer naming only — it is never written into masked output.
# Patterns are anchored with word boundaries so partial matches inside larger
# tokens do not accidentally protect unrelated text. Extend this list to teach
# the pipeline about new known-safe identifier shapes.
# ---------------------------------------------------------------------------

ALLOWLIST_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    # University course codes: PHYS-227, CS101, MATH 240, EECS281.
    # 2-4 letters, optional space/hyphen, exactly 3 digits, optional trailing
    # section letter (e.g. CS101A).
    (
        "COURSE_CODE",
        re.compile(r"\b[A-Z]{2,4}[\s-]?\d{3}[A-Z]?\b"),
    ),
    # Student-id-like: a two-digit year, a letter, then five digits (e.g.
    # 21A12345), or a single leading letter + 6-8 digits (e.g. A1234567).
    (
        "STUDENT_ID",
        re.compile(r"\b(?:\d{2}[A-Z]\d{5}|[A-Z]\d{6,8})\b"),
    ),
    # Order numbers: ORDER-5582-9931, ORD-12345, ORDER #12345.
    (
        "ORDER_ID",
        re.compile(r"\bORD(?:ER)?[-\s#]?\d{3,}(?:-\d{3,})*\b", re.IGNORECASE),
    ),
    # Carrier tracking numbers: UPS (1Z + 16 alnum) and long 12-22 digit runs
    # used by USPS / FedEx.
    (
        "TRACKING_NUMBER",
        re.compile(r"\b(?:1Z[0-9A-Z]{16}|\d{12,22})\b"),
    ),
    # Ticket / issue ids: JIRA-style PROJ-123, plus #1234 ticket refs.
    (
        "TICKET_ID",
        re.compile(r"\b[A-Z]{2,5}-\d+\b|#\d{4,}\b"),
    ),
    # ISO-8601 dates / datetimes: 2026-06-20, 2026-06-20T14:00, 2026-06-20 14:00:00.
    # Dates and times must NEVER be masked — the LLM needs them readable to reason
    # about and write calendar events (an explicit user requirement). Allowlisting
    # them also stops the PII PHONE baseline from tokenizing date-shaped digit runs.
    (
        "DATE_TIME",
        re.compile(r"\b\d{4}-\d{2}-\d{2}(?:[T\s]\d{2}:\d{2}(?::\d{2})?)?\b"),
    ),
    # Clock time-of-day: 17:30, 10:56:00. Protects forwarded RFC822 date headers
    # ("Wed, 10 Jun 2026 10:56:00") and event times from the PHONE baseline, which
    # would otherwise tokenize the adjacent "year hour" digit run (e.g. "2026 10").
    (
        "CLOCK_TIME",
        re.compile(r"\b\d{1,2}:\d{2}(?::\d{2})?\b"),
    ),
    # UUIDs (event/object ids in URLs, e.g. supporterz event links). The hex
    # blocks otherwise look like phone-number digit groups to the PII baseline.
    (
        "UUID",
        re.compile(
            r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
            r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
        ),
    ),
    # Japanese postal code with the 〒 marker: 〒606-8502. Unambiguous given the
    # marker; keeps office addresses from being tokenized as phone numbers.
    (
        "JP_POSTAL",
        re.compile(r"〒\s*\d{3}-?\d{4}"),
    ),
    # NOTE: RFC822 Message-IDs are intentionally NOT allowlisted here. The
    # Message-ID used for the Apple Mail deep-link comes from the dedicated
    # `message-id` header (returned RAW, never passed through sanitize, in
    # gmail.py), so it stays intact without an allowlist entry. A body-level
    # angle-bracket-email pattern would also protect ordinary From/To/Cc
    # addresses (`Name <addr@host>`) and leak them to the LLM — so it is omitted.
]


def protected_spans(text: str) -> list[tuple[int, int]]:
    """Return ``(start, end)`` char spans of all allowlisted matches in *text*.

    Spans may overlap; callers should treat any overlap with a candidate as a
    reason to keep that candidate unmasked. The list is sorted by start offset.
    """
    spans: list[tuple[int, int]] = []
    for _name, pattern in ALLOWLIST_PATTERNS:
        for match in pattern.finditer(text):
            spans.append((match.start(), match.end()))
    spans.sort()
    return spans


def _looks_like_card(candidate: str) -> bool:
    """Return ``True`` if *candidate* is a card-length, Luhn-valid digit run.

    Used to defensively exclude real credit-card numbers from
    :func:`is_allowlisted` so they are never treated as known-safe — the secrets
    layer owns card redaction. Local Luhn check keeps this module stdlib-only and
    independent of ``secrets.py``.
    """
    digits = re.sub(r"[\s-]", "", candidate)
    if not (13 <= len(digits) <= 19) or not digits.isdigit():
        return False
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = int(ch)
        if i % 2 == 1:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


def is_allowlisted(value: str) -> bool:
    """Return ``True`` if *value* is fully covered by an allowlist pattern.

    A convenience for checking a single already-extracted token (e.g. a Presidio
    entity's text). The whole string — after stripping surrounding whitespace —
    must match one pattern end to end; a partial match does not count.

    Card-length, Luhn-valid digit runs are never allowlisted: real credit cards
    must always reach the secrets layer for irreversible redaction.
    """
    candidate = value.strip()
    if not candidate or _looks_like_card(candidate):
        return False
    return any(
        pattern.fullmatch(candidate) is not None
        for _name, pattern in ALLOWLIST_PATTERNS
    )


def presidio_allow_list() -> list[str]:
    """Return the allowlist regex sources as plain strings.

    Suitable for feeding to a Presidio ``PatternRecognizer`` ``deny_list`` /
    allow-list style configuration. Imported lazily by the PII layer only when
    Presidio is installed; returning strings keeps this module Presidio-free.
    """
    return [pattern.pattern for _name, pattern in ALLOWLIST_PATTERNS]


def allowlist_recognizers() -> list:
    """Build Presidio ``PatternRecognizer`` objects for the allowlist patterns.

    Returns an empty list when ``presidio-analyzer`` is not importable so the
    caller can fall back to regex-only operation without raising. Each
    recognizer flags an ``ALLOWLISTED`` entity which the PII layer treats as a
    span to exclude from masking (anti-context).
    """
    try:
        from presidio_analyzer import Pattern, PatternRecognizer
    except ImportError:
        return []

    recognizers: list = []
    for name, pattern in ALLOWLIST_PATTERNS:
        recognizers.append(
            PatternRecognizer(
                supported_entity="ALLOWLISTED",
                name=f"allowlist_{name.lower()}",
                patterns=[Pattern(name=name, regex=pattern.pattern, score=1.0)],
            )
        )
    return recognizers
