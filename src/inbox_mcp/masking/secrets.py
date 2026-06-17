"""Secrets layer — irreversible redaction of credentials and card numbers.

This is the FIRST layer of the Phase 2 masking pipeline. It runs on the raw
email body before the allowlist / PII layers so that anything that looks like a
credential is destroyed and can never leak — even if a later layer misfires.

Secrets are **irreversible**: every hit is replaced with a clear placeholder
(``[REDACTED:SECRET]`` / ``[REDACTED:KEY]`` / ``[REDACTED:CARD]``) and nothing is
ever written to the vault. There is no way to restore a redacted secret.

Detection combines three strategies, in this order of confidence:

1. **Fixed-prefix / structural regex rules** (Gitleaks-style) for the common,
   high-signal credential shapes — AWS keys, GitHub PATs, Slack tokens, Google
   API keys, Stripe keys, private-key blocks, JWTs, DB connection strings, and
   contextual ``password: ...`` assignments. These are embedded as compiled
   Python regexes; we never shell out to the ``gitleaks`` binary.
2. **Luhn-validated credit cards** — digit runs that pass the Luhn checksum, so a
   real card redacts but a random 16-digit order number does not.
3. **Generic Shannon-entropy fallback** — long ``base64``/hex-ish tokens whose
   per-character entropy exceeds a threshold, for keys that don't match a known
   prefix. Candidates inside an allowlist-protected span are skipped.

Pure stdlib only (``re`` + ``math``). No vault, no third-party deps. The
module-level :data:`RULES` list is the single place to add new credential
shapes.
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable
from dataclasses import dataclass

# --- Placeholders (all irreversible) ----------------------------------------

REDACTED_SECRET = "[REDACTED:SECRET]"
REDACTED_KEY = "[REDACTED:KEY]"
REDACTED_CARD = "[REDACTED:CARD]"
REDACTED_CODE = "[REDACTED:CODE]"

# Entropy threshold (bits per character) for the generic high-entropy rule.
# base64 of random bytes lands around ~5–6 bits/char; English prose ~3–4. We
# bias slightly toward over-redaction for secrets — a redacted false positive is
# safe, a leaked credential is not — but keep it above prose to limit blast
# radius, and lean on the fixed-prefix rules for the common cases.
ENTROPY_THRESHOLD = 4.0

# Minimum length for a token to be considered by the generic entropy rule.
ENTROPY_MIN_LEN = 20


# --- Spans -------------------------------------------------------------------

# A detected secret span: (start, end, placeholder). ``end`` is exclusive.
Span = tuple[int, int, str]


@dataclass(frozen=True)
class Rule:
    """A named secret-detection rule backed by a compiled regex.

    The ``group`` selects which capture group is the actual secret to redact;
    group 0 (the whole match) is the default. ``placeholder`` is the irreversible
    replacement emitted for a hit.
    """

    name: str
    regex: re.Pattern[str]
    placeholder: str = REDACTED_SECRET
    group: int = 0


# --- Embedded Gitleaks-style ruleset -----------------------------------------
#
# Easy to extend: append a Rule(...) here. Order is not significant for
# correctness (spans are merged and applied left-to-right), but more specific
# rules are listed first for readability.

RULES: list[Rule] = [
    # AWS access key id (AKIA / ASIA + 16 upper-alnum).
    Rule(
        name="aws-access-key-id",
        regex=re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    ),
    # GitHub personal access / app tokens: ghp_, gho_, ghu_, ghs_, ghr_.
    Rule(
        name="github-token",
        regex=re.compile(r"\bgh[poursa]_[0-9A-Za-z]{36,255}\b"),
    ),
    # Slack tokens: xoxb-, xoxa-, xoxp-, xoxr-, xoxs-.
    Rule(
        name="slack-token",
        regex=re.compile(r"\bxox[baprs]-[0-9A-Za-z-]{10,}\b"),
    ),
    # Google API key: AIza + 35 url-safe chars.
    Rule(
        name="google-api-key",
        regex=re.compile(r"\bAIza[0-9A-Za-z\-_]{35}\b"),
    ),
    # Stripe live secret/publishable keys.
    Rule(
        name="stripe-key",
        regex=re.compile(r"\b(?:sk|pk|rk)_live_[0-9A-Za-z]{16,}\b"),
    ),
    # SendGrid API key.
    Rule(
        name="sendgrid-key",
        regex=re.compile(r"\bSG\.[0-9A-Za-z\-_]{22}\.[0-9A-Za-z\-_]{43}\b"),
    ),
    # PEM private-key blocks (RSA / EC / OPENSSH / PGP / generic). DOTALL so the
    # whole armored block collapses to one [REDACTED:KEY].
    Rule(
        name="private-key-block",
        regex=re.compile(
            r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |PGP )?PRIVATE KEY-----"
            r".*?"
            r"-----END (?:RSA |EC |DSA |OPENSSH |PGP )?PRIVATE KEY-----",
            re.DOTALL,
        ),
        placeholder=REDACTED_KEY,
    ),
    # JSON Web Token: header.payload.signature, each base64url. Require the
    # header to start with eyJ (the encoded '{"') to avoid generic dotted text.
    Rule(
        name="jwt",
        regex=re.compile(
            r"\beyJ[A-Za-z0-9_\-]+\.eyJ[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+\b"
        ),
    ),
    # DB / broker connection strings with inline credentials:
    # scheme://user:pass@host[...]. Redact the whole URI so the password and
    # host both disappear.
    Rule(
        name="connection-string",
        regex=re.compile(
            r"\b(?:postgres(?:ql)?|mysql|mongodb(?:\+srv)?|redis|rediss|amqp|amqps)"
            r"://[^\s:@/]+:[^\s:@/]+@\S+"
        ),
    ),
    # Contextual assignment, EXPLICIT password/secret label with a QUOTED value:
    # password: "correct horse" -> the whole quoted span (group 2) is redacted,
    # so multi-word secrets disappear and any length is covered. Listed before the
    # unquoted variant so a quoted value wins.
    Rule(
        name="explicit-secret-quoted",
        regex=re.compile(
            r"(?i)\b(password|passwd|pwd|secret|api[_-]?key|client[_-]?secret)\b"
            r"\s*[:=]\s*(['\"])(.*?)\2",
        ),
        group=3,
    ),
    # Contextual assignment, EXPLICIT password/secret label, UNQUOTED value:
    # password: correct horse battery staple -> redact to END-OF-LINE (group 2),
    # so multi-word secrets fully disappear and values shorter than 6 chars are
    # still redacted when the label is explicit.
    Rule(
        name="explicit-secret",
        regex=re.compile(
            r"(?i)\b(password|passwd|pwd|secret|api[_-]?key|client[_-]?secret)\b"
            r"\s*[:=]\s*(\S.*?)\s*$",
            re.MULTILINE,
        ),
        group=2,
    ),
    # Contextual assignment for token-shaped labels: token / access_token = <val>.
    # These are single-token credentials (not human passphrases), so keep the
    # tighter single-token match (group 2) to avoid over-redacting prose.
    Rule(
        name="generic-assignment",
        regex=re.compile(
            r"(?i)\b(access[_-]?token|token|auth[_-]?token)\b"
            r"\s*[:=]\s*['\"]?(\S{6,})",
        ),
        group=2,
    ),
    # One-time / verification codes (IRREVERSIBLE [REDACTED:CODE]). Contextual,
    # English + Japanese. Matches a code label optionally followed by は / : / ：
    # then the code (group 2). The code may be a hyphen-grouped alnum block such
    # as Slack's ``J7S-WLL`` (tried first), a 4-8 digit run, or a 6-8 alnum run.
    Rule(
        name="otp-code",
        regex=re.compile(
            r"(?i)("
            r"(?:verification|auth(?:entication)?|one[- ]?time|login|security"
            r"|confirmation)\s*code"
            r"|otp|passcode"
            r"|認証コード|確認コード|ワンタイムパスワード|ログインコード"
            r")\s*(?:は|is|[:：=])?\s*"
            r"([0-9A-Za-z]{3,}(?:-[0-9A-Za-z]{3,})+|\d{4,8}|[0-9A-Za-z]{6,8})\b",
        ),
        placeholder=REDACTED_CODE,
        group=2,
    ),
]


# --- Helpers -----------------------------------------------------------------


def shannon_entropy(value: str) -> float:
    """Return the Shannon entropy of ``value`` in bits per character.

    Higher values indicate more randomness. Returns ``0.0`` for the empty
    string. Used by the generic high-entropy secret rule.
    """
    if not value:
        return 0.0
    counts: dict[str, int] = {}
    for char in value:
        counts[char] = counts.get(char, 0) + 1
    length = len(value)
    entropy = 0.0
    for count in counts.values():
        probability = count / length
        entropy -= probability * math.log2(probability)
    return entropy


def luhn_valid(digits: str) -> bool:
    """Return ``True`` if ``digits`` (a string of 0-9) passes the Luhn checksum.

    Non-digit characters cause a ``False`` result. Used to confirm a candidate
    digit run is a real payment-card number before redacting it.
    """
    if not digits or not digits.isdigit():
        return False
    total = 0
    # Double every second digit from the right.
    for index, char in enumerate(reversed(digits)):
        digit = ord(char) - 48  # ord('0') == 48
        if index % 2 == 1:
            digit *= 2
            if digit > 9:
                digit -= 9
        total += digit
    return total % 10 == 0


# Candidate digit run for a credit card: 13–19 digits, optionally grouped by
# single spaces or dashes (e.g. "4111 1111 1111 1111").
_CARD_CANDIDATE = re.compile(r"\b(?:\d[ -]?){12,18}\d\b")

# Candidate token for the generic high-entropy rule. Restricted to base64/hex-ish
# characters WITHOUT '.' or '/' so a candidate never spans a URL host/path.
_ENTROPY_CANDIDATE = re.compile(r"[A-Za-z0-9+=_\-]{%d,}" % ENTROPY_MIN_LEN)

# A URL / scheme-prefixed reference (http(s)://, message://, mailto:, etc.) or a
# bare host/path run. Candidates overlapping one of these spans are skipped so the
# entropy rule never mangles links, deep-links, or source URLs.
_URL_SPAN = re.compile(r"\b[A-Za-z][A-Za-z0-9+.\-]*://\S+|\b\S+[./]\S+")


def _in_protected(start: int, end: int, protected: Iterable[tuple[int, int]]) -> bool:
    """Return ``True`` if ``[start, end)`` overlaps any protected span."""
    for p_start, p_end in protected:
        if start < p_end and p_start < end:
            return True
    return False


def _rule_spans(text: str) -> list[Span]:
    """Collect spans from every fixed/structural :data:`RULES` entry."""
    spans: list[Span] = []
    for rule in RULES:
        for match in rule.regex.finditer(text):
            start, end = match.span(rule.group)
            if start < 0 or end <= start:
                continue
            spans.append((start, end, rule.placeholder))
    return spans


def _card_spans(text: str) -> list[Span]:
    """Collect Luhn-validated credit-card spans, skipping URL path contexts.

    Hyphen-joined ID runs inside a URL (e.g. a Slack deep-link path
    ``x-p<digits>-<digits>-<digits>``) can incidentally pass Luhn; excluding URL
    spans stops those false ``[REDACTED:CARD]`` hits without weakening detection
    of real card numbers in prose.
    """
    spans: list[Span] = []
    url_spans = [m.span() for m in _URL_SPAN.finditer(text)]
    for match in _CARD_CANDIDATE.finditer(text):
        start, end = match.span()
        if _in_protected(start, end, url_spans):
            continue
        digits = re.sub(r"[ -]", "", match.group(0))
        if 13 <= len(digits) <= 19 and luhn_valid(digits):
            spans.append((start, end, REDACTED_CARD))
    return spans


def _entropy_spans(text: str, protected: Iterable[tuple[int, int]]) -> list[Span]:
    """Collect generic high-entropy token spans not inside a protected/URL span.

    URL / host / path contexts (anything containing ``://``, ``.`` or ``/``) are
    excluded: the entropy rule must never mangle links, ``message://`` deep-links,
    or source URLs, even though their path segments can look high-entropy.
    """
    spans: list[Span] = []
    url_spans = [m.span() for m in _URL_SPAN.finditer(text)]
    for match in _ENTROPY_CANDIDATE.finditer(text):
        token = match.group(0)
        start, end = match.span()
        if _in_protected(start, end, protected):
            continue
        if _in_protected(start, end, url_spans):
            continue
        if shannon_entropy(token) >= ENTROPY_THRESHOLD:
            spans.append((start, end, REDACTED_SECRET))
    return spans


def _merge_spans(spans: list[Span]) -> list[Span]:
    """Sort and merge overlapping spans, left-to-right.

    When spans overlap, they are coalesced into one. The earliest placeholder in
    a merged group wins (the more specific fixed rules are listed/collected
    first), so an overlapping entropy hit can't downgrade a card/key placeholder.
    """
    if not spans:
        return []
    ordered = sorted(spans, key=lambda s: (s[0], -s[1]))
    merged: list[Span] = [ordered[0]]
    for start, end, placeholder in ordered[1:]:
        last_start, last_end, last_placeholder = merged[-1]
        if start < last_end:  # overlap -> extend the existing span
            if end > last_end:
                merged[-1] = (last_start, end, last_placeholder)
        else:
            merged.append((start, end, placeholder))
    return merged


# --- Public API --------------------------------------------------------------


def detect_secrets(
    text: str,
    protected: Iterable[tuple[int, int]] | None = None,
) -> list[Span]:
    """Return non-overlapping ``(start, end, placeholder)`` spans of secrets.

    Runs all :data:`RULES`, the Luhn-validated card detector, and the generic
    high-entropy fallback, then merges overlapping hits. ``protected`` is an
    optional iterable of allowlist char-spans; the entropy rule skips candidates
    inside them so long course/order IDs are not mistaken for secrets. The fixed
    rules and card detector intentionally ignore the allowlist — a real key or
    card is always redacted.
    """
    if not text:
        return []
    protected = protected or ()
    spans = _rule_spans(text)
    spans.extend(_card_spans(text))
    spans.extend(_entropy_spans(text, protected))
    return _merge_spans(spans)


def redact_secrets(
    text: str,
    protected: Iterable[tuple[int, int]] | None = None,
) -> str:
    """Return ``text`` with every detected secret replaced by its placeholder.

    Irreversible: nothing is stored, so a redacted secret can never be restored.
    Replacement is applied right-to-left so earlier offsets stay valid.
    """
    if not text:
        return text
    spans = detect_secrets(text, protected)
    if not spans:
        return text
    result = text
    for start, end, placeholder in sorted(spans, key=lambda s: s[0], reverse=True):
        result = result[:start] + placeholder + result[end:]
    return result
