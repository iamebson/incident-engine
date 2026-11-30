"""API-key minting and verification.

Design notes (these are the interview answers):

* **Never store the key.** Only an HMAC digest is persisted.
* **HMAC, not a bare hash.** A plain `sha256(key)` would let anyone who reads the
  database run an offline dictionary attack. Keying the hash with a server-side
  pepper (`API_KEY_PEPPER`) means a database dump alone is not enough.
* **No bcrypt/argon2.** Keys are 256 bits of CSPRNG output, not human passwords,
  so there is no dictionary to attack and slow hashing would only add latency to
  every request. A keyed SHA-256 is the right tool at the right cost.
* **Deterministic digest enables an indexed lookup** — `WHERE key_hash = :digest`
  is an O(1) unique-index probe, not a table scan comparing every row.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets

KEY_PREFIX = "ie_"
_PREFIX_DISPLAY_LEN = 11  # "ie_" + 8 characters, enough to identify a key in a list


def hash_api_key(plaintext: str, pepper: str) -> str:
    """Keyed digest used both to store and to look up a key."""
    return hmac.new(pepper.encode("utf-8"), plaintext.encode("utf-8"), hashlib.sha256).hexdigest()


def generate_api_key(pepper: str) -> tuple[str, str, str]:
    """Mint a key.

    Returns:
        (plaintext, prefix, digest) — plaintext is shown to the operator exactly
        once and never stored; prefix is a non-secret label; digest is persisted.
    """
    plaintext = f"{KEY_PREFIX}{secrets.token_urlsafe(32)}"
    prefix = plaintext[:_PREFIX_DISPLAY_LEN]
    return plaintext, prefix, hash_api_key(plaintext, pepper)


def keys_match(candidate: str, expected: str) -> bool:
    """Constant-time comparison, for any place we compare digests in Python."""
    return hmac.compare_digest(candidate, expected)
