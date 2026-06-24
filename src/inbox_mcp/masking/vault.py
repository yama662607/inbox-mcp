"""In-memory reversible token store for the PII masking pipeline.

The vault maps *reversible* PII tokens (``<PERSON_3f9a1c22>``, ``<EMAIL_a1b2c3d4>``
...) to their original plaintext values so that
:func:`inbox_mcp.masking.desanitize` can restore real names/emails before writing
a Calendar event or Slack message.

Design points
-------------
* **In-memory / per-process only.** The maps live in this process and are never
  written to disk. There is no ``~/.config/inbox-mcp/vault.db`` and no
  ``vault.key``; ``cryptography`` is not required. Restarting the process clears
  the vault, so a token from a previous run can never be restored.
* **Unguessable tokens.** Each new ``(entity_type, original)`` gets a token
  ``<ENTITY_rand>`` where ``rand`` is random hex from :mod:`secrets`. Because the
  random suffix is unpredictable, a token can only be restored if it was actually
  produced by this process and shown in the current context — the model cannot
  fabricate or guess a valid token (blocker B2).
* **Deterministic within the process.** The same ``(entity_type, original)``
  always returns the same token (cached by original); different originals get
  different random tokens.
* **Secrets are NEVER stored here.** The secrets layer redacts irreversibly and
  never calls the vault, so secrets can never be restored.
* **Logging is stderr-only** and NEVER includes originals — only counts and
  :func:`redact_token_n` placeholders.
"""

from __future__ import annotations

import re
import secrets as _secrets
import threading

from ..logging_setup import get_logger

logger = get_logger(__name__)

# Retained as harmless module attributes for backwards compatibility with code
# (and tests) that referenced the old on-disk paths. Nothing is written to them.
_DEFAULT_KEY_PATH = None
_DEFAULT_DB_PATH = None

# Matches the tokens this vault issues, e.g. ``<PERSON_3f9a1c22>`` or
# ``<EMAIL_a1b2c3d4>``. The suffix is random hex (token_hex), not a counter.
_TOKEN_RE = re.compile(r"<([A-Z][A-Z0-9_]*?)_([0-9a-f]+)>")

# Bytes of randomness per token suffix (token_hex(4) -> 8 hex chars).
_TOKEN_RAND_BYTES = 4


class Vault:
    """In-memory store mapping reversible PII tokens to their originals.

    Thread-safe: ``sanitize`` runs inside ``asyncio.to_thread`` in gmail.py, so
    both maps are guarded by a lock.
    """

    def __init__(
        self,
        db_path: object = None,
        key_path: object = None,
    ) -> None:
        # ``db_path`` / ``key_path`` are accepted but ignored so existing
        # callers/tests that pass them keep working with the in-memory store.
        self._lock = threading.Lock()
        # _key_to_token: "entity:original" -> token (issue/reuse same token)
        # _token_to_plain: token -> original (restore)
        self._key_to_token: dict[str, str] = {}
        self._token_to_plain: dict[str, str] = {}

    # -- core API (used by the orchestrator) ---------------------------------

    def put(self, entity_type: str, original: str) -> str:
        """Return a deterministic reversible token for ``original``.

        Reuses the existing token if this ``(entity_type, original)`` pair was
        seen in this process; otherwise mints a fresh ``<ENTITY_rand>`` token
        with an unguessable random suffix and returns it.
        """
        entity = entity_type.upper()
        key = f"{entity}:{original}"

        with self._lock:
            cached = self._key_to_token.get(key)
            if cached is not None:
                return cached

            # Mint a fresh, unguessable token. Re-roll on the (vanishingly rare)
            # chance of a suffix collision with an existing token. Also avoid an
            # all-digit hex suffix so tokens can never look like old counters.
            while True:
                suffix = _secrets.token_hex(_TOKEN_RAND_BYTES)
                if suffix.isdigit():
                    continue
                token = f"<{entity}_{suffix}>"
                if token not in self._token_to_plain:
                    break

            self._key_to_token[key] = token
            self._token_to_plain[token] = original

        logger.debug("Vault stored %s token %s", entity, redact_token_n(token))
        return token

    def get(self, token: str) -> str | None:
        """Return the original for ``token``, or ``None`` if unknown."""
        with self._lock:
            return self._token_to_plain.get(token)

    # -- convenience API requested for Phase 2 -------------------------------

    def tokenize(self, original: str, entity_type: str) -> str:
        """Alias of :meth:`put` with the ``(original, entity_type)`` arg order.

        Deterministic within the process: the same ``original`` of the same
        ``entity_type`` always yields the same ``<TYPE_rand>`` token.
        """
        return self.put(entity_type, original)

    def restore(self, text: str) -> str:
        """Replace every known reversible token in ``text`` with its original.

        Only tokens currently in this process's in-memory map are restored.
        Unknown tokens (including ``[REDACTED:*]`` secret placeholders, which are
        never stored here) are left untouched, so secrets stay redacted forever.
        """
        if "<" not in text:
            return text

        def _sub(match: re.Match[str]) -> str:
            token = match.group(0)
            original = self.get(token)
            return original if original is not None else token

        return _TOKEN_RE.sub(_sub, text)

    def reset_scope(self) -> None:
        """Clear the in-memory maps (start a fresh "run").

        No plaintext originals remain afterward and previously issued tokens can
        no longer be restored. Useful between independent batches.
        """
        with self._lock:
            self._key_to_token.clear()
            self._token_to_plain.clear()

    def close(self) -> None:
        """No-op (kept for API compatibility). Clears the in-memory maps."""
        self.reset_scope()


def redact_token_n(token: str) -> str:
    """Return a token with its random suffix stripped, for safe logging."""
    match = _TOKEN_RE.fullmatch(token)
    return f"<{match.group(1)}_*>" if match else "<token>"


# -- module-level singleton ---------------------------------------------------

_VAULT: Vault | None = None
_VAULT_LOCK = threading.Lock()


def get_vault() -> Vault:
    """Return the lazily-created process-wide :class:`Vault` singleton."""
    global _VAULT
    if _VAULT is None:
        with _VAULT_LOCK:
            if _VAULT is None:
                _VAULT = Vault()
    return _VAULT
