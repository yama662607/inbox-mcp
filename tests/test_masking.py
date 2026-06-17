"""Phase 2 masking pipeline verification tests (dummy data only).

These tests NEVER use real secrets — every credential-looking string here is a
documented dummy/test value (e.g. the AWS docs sample key, the Visa test card
4111 1111 1111 1111).

The vault is in-memory / per-process: it never reads or writes
~/.config/inbox-mcp/vault.{key,db}. The fixture just resets the process-wide
singleton so each test module starts from a clean map.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

# Make the package importable when run directly (uv run python tests/...).
_SRC = Path(__file__).resolve().parent.parent / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

PRESIDIO_AVAILABLE = importlib.util.find_spec("presidio_analyzer") is not None


@pytest.fixture(scope="module")
def masking():
    """Import the masking package with a fresh in-memory vault singleton."""
    import inbox_mcp.masking.vault as vault_mod

    # Reset any pre-existing singleton so tokens start fresh.
    vault_mod._VAULT = None

    import inbox_mcp.masking as m

    yield m

    v = vault_mod._VAULT
    if v is not None:
        v.close()


# --- (a) password line ------------------------------------------------------


def test_password_redacted_irreversibly(masking):
    out = masking.sanitize("login password: hunter2!")
    assert "hunter2!" not in out
    assert "[REDACTED:SECRET]" in out
    # Irreversible: desanitize must not bring it back.
    assert "hunter2!" not in masking.desanitize(out)


# --- (b) AWS key ------------------------------------------------------------


def test_aws_key_redacted(masking):
    out = masking.sanitize("key AKIAIOSFODNN7EXAMPLE here")
    assert "AKIAIOSFODNN7EXAMPLE" not in out
    assert "[REDACTED:SECRET]" in out


# --- (c) GitHub token -------------------------------------------------------


def test_github_token_redacted(masking):
    token = "ghp_" + "a" * 36
    out = masking.sanitize(f"token {token} end")
    assert token not in out
    assert "[REDACTED:SECRET]" in out


# --- (d) JWT ----------------------------------------------------------------


def test_jwt_redacted(masking):
    jwt = (
        "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9"
        ".eyJzdWIiOiIxMjM0NTY3ODkwIiwibmFtZSI6IkpvaG4ifQ"
        ".SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
    )
    out = masking.sanitize(f"auth {jwt} done")
    assert jwt not in out
    assert "[REDACTED:SECRET]" in out


# --- (e) credit card (Luhn-valid) -------------------------------------------


def test_credit_card_redacted(masking):
    out = masking.sanitize("card 4111 1111 1111 1111 charged")
    assert "4111 1111 1111 1111" not in out
    assert "[REDACTED:CARD]" in out


# --- (f) non-card 16-digit non-Luhn -----------------------------------------


def test_non_luhn_16_digits_not_carded(masking):
    # 1234567812345678 fails Luhn -> must NOT become a CARD.
    out = masking.sanitize("ref 1234567812345678 noted")
    assert "[REDACTED:CARD]" not in out


# --- (g) email reversible ----------------------------------------------------


def test_email_reversible(masking):
    out = masking.sanitize("contact taro@example.com please")
    assert "taro@example.com" not in out
    assert "<EMAIL_" in out
    assert masking.desanitize(out) == "contact taro@example.com please"


# --- (h) phone reversible ----------------------------------------------------


def test_phone_reversible(masking):
    out = masking.sanitize("call 090-1234-5678 now")
    assert "090-1234-5678" not in out
    assert "<PHONE_" in out
    assert "090-1234-5678" in masking.desanitize(out)


# --- (i) person name (Presidio-dependent) -----------------------------------


@pytest.mark.skipif(
    not PRESIDIO_AVAILABLE,
    reason="Presidio/spaCy not installed; PERSON NER is regex-only (names not detected)",
)
def test_person_reversible(masking):
    out = masking.sanitize("Dr. Jane Doe will interview you")
    assert "<PERSON_" in out
    assert "Jane Doe" in masking.desanitize(out)


# --- (j) course code survives -----------------------------------------------


def test_course_code_survives(masking):
    out = masking.sanitize("Reminder for PHYS-227 lecture tomorrow")
    assert "PHYS-227" in out
    assert "<" not in out  # no token issued for the allowlisted code


# --- (k) round-trip: PII restored, secrets stay redacted --------------------


def test_roundtrip_pii_restored_secret_stays(masking):
    text = "email taro@example.com password: hunter2pass done"
    out = masking.sanitize(text)
    assert "taro@example.com" not in out
    assert "hunter2pass" not in out
    restored = masking.desanitize(out)
    assert "taro@example.com" in restored          # PII restored
    assert "[REDACTED:SECRET]" in restored         # secret stays redacted
    assert "hunter2pass" not in restored


# --- (l) determinism --------------------------------------------------------


def test_determinism_same_email_same_token(masking):
    out = masking.sanitize("from taro@example.com and again taro@example.com")
    import re

    tokens = re.findall(r"<EMAIL_[0-9a-f]+>", out)
    assert len(tokens) == 2
    assert tokens[0] == tokens[1]


# --- (m) B1: header/snippet fields tokenized, not raw -----------------------


def test_header_and_snippet_fields_masked(masking):
    """from / subject / snippet carrying PII come back tokenized, not raw."""
    msg = {
        "from": masking.sanitize("hiring@example.com"),
        "subject": masking.sanitize("Interview with taro@example.com"),
        "snippet": masking.sanitize("Call 090-1234-5678 to confirm"),
    }
    assert "hiring@example.com" not in msg["from"]
    assert "<EMAIL_" in msg["from"]
    assert "taro@example.com" not in msg["subject"]
    assert "<EMAIL_" in msg["subject"]
    assert "090-1234-5678" not in msg["snippet"]
    assert "<PHONE_" in msg["snippet"]
    # Reversible on the write path.
    assert "taro@example.com" in masking.desanitize(msg["subject"])


# --- (n) B2: in-memory vault writes no files, tokens unguessable ------------


def test_vault_writes_no_files(masking):
    """sanitize() must not create ~/.config/inbox-mcp/vault.{db,key}."""
    config_dir = Path.home() / ".config" / "inbox-mcp"
    masking.sanitize("contact taro@example.com and call 090-1234-5678")
    assert not (config_dir / "vault.db").exists()
    assert not (config_dir / "vault.key").exists()


def test_tokens_are_unguessable_not_sequential(masking):
    """Tokens use a random hex suffix, never a guessable <EMAIL_1> counter."""
    import re

    out = masking.sanitize("a@example.com then b@example.com then c@example.com")
    tokens = re.findall(r"<EMAIL_[^>]+>", out)
    assert len(tokens) == 3
    # No sequential integer suffixes.
    for t in tokens:
        assert not re.fullmatch(r"<EMAIL_\d+>", t), f"sequential token {t}"
    # Random-hex shape.
    assert all(re.fullmatch(r"<EMAIL_[0-9a-f]{8}>", t) for t in tokens)


def test_fabricated_token_not_restored(masking):
    """A token never issued this process cannot be restored."""
    assert masking.desanitize("<EMAIL_deadbeef>") == "<EMAIL_deadbeef>"


# --- (o) OTP / verification codes -> [REDACTED:CODE] ------------------------


def test_otp_code_japanese_redacted(masking):
    out = masking.sanitize("認証コードは 483920 です")
    assert "483920" not in out
    assert "[REDACTED:CODE]" in out


def test_otp_code_english_redacted(masking):
    out = masking.sanitize("Your verification code: 483920")
    assert "483920" not in out
    assert "[REDACTED:CODE]" in out


# --- (p) long URL survives un-redacted --------------------------------------


def test_long_url_survives(masking):
    url = "https://example.com/very/long/path?id=abc123def456ghi789jkl012mno345"
    out = masking.sanitize(f"see {url} for details")
    assert url in out
    assert "[REDACTED" not in out


# --- (q) password redaction (long passphrase + short value) -----------------


def test_password_passphrase_fully_redacted(masking):
    out = masking.sanitize("password: correct horse battery staple")
    assert "correct horse battery staple" not in out
    assert "[REDACTED:SECRET]" in out


def test_short_password_redacted(masking):
    out = masking.sanitize("password: abc12")
    assert "abc12" not in out
    assert "[REDACTED:SECRET]" in out


# --- (r) IP address NOT tokenized -------------------------------------------


def test_ip_not_tokenized(masking):
    out = masking.sanitize("server at 10.1.2.3 responded")
    assert "10.1.2.3" in out
    assert "<" not in out  # no token issued for the IP


# --- (s) Message-ID survives + apple_mail_url shape -------------------------


def test_apple_mail_url_shape(masking):
    import inbox_mcp.gmail as gmail

    # The Message-ID for the deep-link comes from gmail.py's dedicated `message_id`
    # field, returned RAW (never passed through sanitize). It is intentionally NOT
    # allowlisted at the body level — a body-level <addr@host> allowlist would also
    # protect ordinary From/To/Cc addresses and leak them to the LLM.
    mid = "<CABc123.xyz@mail.gmail.com>"
    url = gmail.apple_mail_url(mid)
    assert url.startswith("message://%3c")
    assert url.endswith("%3e")
    assert gmail.apple_mail_url("") is None


# --- (t) B1 regression: 'Name <addr@host>' headers are tokenized ------------


def test_contact_header_email_tokenized(masking):
    """The <addr@host> in a normal 'Name <addr@host>' header must NOT be
    allowlisted as a Message-ID — it is PII and must be reversibly tokenized."""
    out = masking.sanitize("Jane Recruiter <jane.recruiter@bigco.com>")
    assert "jane.recruiter@bigco.com" not in out
    assert "<EMAIL_" in out
    # A dotted-local-part body email is PII too, not a Message-ID.
    out2 = masking.sanitize("reach me at jane.doe@corp.com")
    assert "jane.doe@corp.com" not in out2
    assert "<EMAIL_" in out2


# --- (u) dates/times are allowlisted (never masked) -------------------------


def test_iso_dates_survive(masking):
    for s in (
        "Interview on 2026-06-20",
        "Slot 2026-06-20T14:00",
        "2026-06-20 14:00:00",
    ):
        out = masking.sanitize(s)
        assert "2026-06-20" in out  # preserved, not turned into a token
        assert "<PHONE_" not in out


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
