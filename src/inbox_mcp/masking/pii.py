"""PII layer — reversible tokenization of personal data.

This is the third layer of the Phase 2 masking pipeline (Secrets -> Allowlist ->
PII -> Vault). It detects personal data (PERSON, EMAIL_ADDRESS, PHONE_NUMBER,
LOCATION, optionally ORG) and replaces each hit with a *reversible* ``<TYPE_N>``
token recorded in the in-memory vault, so :func:`inbox_mcp.masking.desanitize`
can restore real names/emails before writing a Calendar event or Slack message.

Two backends with graceful degradation:

1. **Presidio** (optional, lazily imported). When ``presidio-analyzer`` and a
   spaCy model (``en_core_web_lg`` preferred, else ``en_core_web_sm``) are
   installed, an ``AnalyzerEngine`` provides full NER including PERSON / LOCATION.
   We use Presidio only for *detection*: its spans are mapped to deterministic
   vault-backed tokens, not its own anonymizer operators.
2. **Regex baseline** (always available). Email and phone regexes cover the
   common reversible PII with no extra dependencies. Names and locations are
   NOT detectable without Presidio — this is documented.

Allowlisted spans (course codes, order/tracking/ticket IDs — see
:mod:`allowlist`) are never tokenized: any detected entity overlapping a
protected span is dropped.

Secrets are handled (irreversibly) by the secrets layer before this runs, so the
PII layer only ever produces reversible tokens.
"""

from __future__ import annotations

import re
import threading

from . import allowlist
from ..logging_setup import get_logger
from .vault import get_vault

logger = get_logger(__name__)


# --- Regex baseline ----------------------------------------------------------

# Detected entity span: (start, end, entity_type). ``end`` is exclusive.
_Span = tuple[int, int, str]

_EMAIL_RE = re.compile(
    r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b"
)

# Phone numbers: optional +country, then 7+ digits with separators. Kept
# deliberately conservative so it doesn't swallow arbitrary digit runs.
_PHONE_RE = re.compile(
    r"(?<!\w)"
    r"\+?\d{1,3}[\s.\-]?"          # optional country code
    r"(?:\(\d{1,4}\)[\s.\-]?)?"    # optional area code in parens
    r"\d{2,4}[\s.\-]\d{2,4}(?:[\s.\-]\d{2,4})?"  # grouped local digits
    r"(?!\w)"
)

_BASELINE_RULES: list[tuple[str, re.Pattern[str]]] = [
    ("EMAIL", _EMAIL_RE),
    ("PHONE", _PHONE_RE),
]

# Map Presidio entity names to our token type prefixes.
_PRESIDIO_ENTITY_MAP: dict[str, str] = {
    "PERSON": "PERSON",
    "EMAIL_ADDRESS": "EMAIL",
    "PHONE_NUMBER": "PHONE",
    "LOCATION": "LOCATION",
    "ORG": "ORG",
    "ORGANIZATION": "ORG",
}

# Entities we ask Presidio to detect.
_PRESIDIO_ENTITIES = ["PERSON", "EMAIL_ADDRESS", "PHONE_NUMBER", "LOCATION"]


# --- Presidio lazy singleton -------------------------------------------------

_ANALYZER = None  # type: ignore[var-annotated]
_PRESIDIO_TRIED = False
_PRESIDIO_OK = False
_PRESIDIO_LOCK = threading.Lock()


def _get_analyzer():
    """Return a cached Presidio ``AnalyzerEngine`` or ``None`` if unavailable.

    Imports Presidio + spaCy lazily and caches the decision so a missing
    dependency or model is logged exactly once and never retried per body.
    """
    global _ANALYZER, _PRESIDIO_TRIED, _PRESIDIO_OK
    if _PRESIDIO_TRIED:
        return _ANALYZER

    with _PRESIDIO_LOCK:
        if _PRESIDIO_TRIED:
            return _ANALYZER
        _PRESIDIO_TRIED = True
        try:
            _ANALYZER = _build_analyzer()
            _PRESIDIO_OK = _ANALYZER is not None
        except Exception as exc:  # noqa: BLE001 - any failure -> regex fallback
            logger.warning(
                "Presidio unavailable (%s); falling back to regex-only PII",
                type(exc).__name__,
            )
            _ANALYZER = None
            _PRESIDIO_OK = False
    return _ANALYZER


def _build_analyzer():
    """Construct the Presidio analyzer, preferring en_core_web_lg.

    Returns ``None`` (after logging a warning) when neither spaCy model is
    installed. Raises only on unexpected errors, which the caller catches.
    """
    from presidio_analyzer import AnalyzerEngine
    from presidio_analyzer.nlp_engine import NlpEngineProvider

    model_name = None
    for candidate in ("en_core_web_lg", "en_core_web_sm"):
        try:
            import spacy

            if spacy.util.is_package(candidate):
                model_name = candidate
                break
        except Exception:  # noqa: BLE001 - spacy import/probe failure
            continue

    if model_name is None:
        logger.warning(
            "No spaCy model installed (tried en_core_web_lg, en_core_web_sm); "
            "falling back to regex-only PII. Run: "
            "python -m spacy download en_core_web_lg"
        )
        return None

    provider = NlpEngineProvider(
        nlp_configuration={
            "nlp_engine_name": "spacy",
            "models": [{"lang_code": "en", "model_name": model_name}],
        }
    )
    nlp_engine = provider.create_engine()

    # LemmaContextAwareEnhancer improves PERSON / LOCATION context scoring.
    try:
        from presidio_analyzer.context_aware_enhancers import (
            LemmaContextAwareEnhancer,
        )

        enhancer = LemmaContextAwareEnhancer()
    except Exception:  # noqa: BLE001 - enhancer optional across versions
        enhancer = None

    if enhancer is not None:
        analyzer = AnalyzerEngine(
            nlp_engine=nlp_engine, context_aware_enhancer=enhancer
        )
    else:
        analyzer = AnalyzerEngine(nlp_engine=nlp_engine)

    # Register allowlist recognizers so course codes etc. aren't promoted.
    for recognizer in allowlist.allowlist_recognizers():
        try:
            analyzer.registry.add_recognizer(recognizer)
        except Exception:  # noqa: BLE001 - non-fatal registry quirk
            pass

    logger.info("Presidio PII analyzer ready (spaCy model %s)", model_name)
    return analyzer


# --- Detection ---------------------------------------------------------------


def _overlaps_protected(
    start: int, end: int, protected: list[tuple[int, int]]
) -> bool:
    for p_start, p_end in protected:
        if start < p_end and p_start < end:
            return True
    return False


def _presidio_spans(text: str) -> list[_Span]:
    """Return PII spans from Presidio, or ``[]`` if Presidio is unavailable."""
    analyzer = _get_analyzer()
    if analyzer is None:
        return []
    results = analyzer.analyze(
        text=text, entities=_PRESIDIO_ENTITIES, language="en"
    )
    spans: list[_Span] = []
    for res in results:
        if res.entity_type == "ALLOWLISTED":
            continue
        mapped = _PRESIDIO_ENTITY_MAP.get(res.entity_type)
        if mapped is None:
            continue
        spans.append((res.start, res.end, mapped))
    return spans


def _baseline_spans(text: str) -> list[_Span]:
    """Return PII spans from the regex baseline (email / phone)."""
    spans: list[_Span] = []
    for entity_type, pattern in _BASELINE_RULES:
        for match in pattern.finditer(text):
            spans.append((match.start(), match.end(), entity_type))
    return spans


def _dedupe_spans(spans: list[_Span]) -> list[_Span]:
    """Sort by start and drop spans overlapping an already-kept earlier span."""
    ordered = sorted(spans, key=lambda s: (s[0], -(s[1] - s[0])))
    kept: list[_Span] = []
    last_end = -1
    for start, end, entity in ordered:
        if start < last_end:
            continue  # overlaps a kept span -> skip
        kept.append((start, end, entity))
        last_end = end
    return kept


# --- Public API --------------------------------------------------------------


def anonymize_pii(
    text: str,
    protected: list[tuple[int, int]] | None = None,
) -> str:
    """Replace PII in ``text`` with reversible vault-backed ``<TYPE_N>`` tokens.

    Uses Presidio when available (full NER), else the regex baseline (email /
    phone). ``protected`` is an optional list of allowlist char-spans to
    exclude; when omitted it is computed from :func:`allowlist.protected_spans`.
    Detected entities overlapping a protected span are left untouched. The same
    original value maps to the same token within a run (vault determinism).
    """
    if not text:
        return text

    if protected is None:
        protected = allowlist.protected_spans(text)

    spans = _presidio_spans(text)
    if not spans:
        spans = _baseline_spans(text)

    # Drop allowlisted / explicitly-safe entities.
    filtered: list[_Span] = []
    for start, end, entity in spans:
        if _overlaps_protected(start, end, protected):
            continue
        if allowlist.is_allowlisted(text[start:end]):
            continue
        filtered.append((start, end, entity))

    if not filtered:
        return text

    filtered = _dedupe_spans(filtered)

    vault = get_vault()
    # Replace right-to-left so earlier offsets stay valid.
    result = text
    for start, end, entity in sorted(filtered, key=lambda s: s[0], reverse=True):
        original = text[start:end]
        token = vault.tokenize(original, entity)
        result = result[:start] + token + result[end:]
    return result
