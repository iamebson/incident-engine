"""API-key hashing — pure unit tests."""

from __future__ import annotations

import pytest

from incident_engine.security import generate_api_key, hash_api_key, keys_match

PEPPER = "test-pepper"


def test_generated_key_has_the_expected_shape() -> None:
    plaintext, prefix, digest = generate_api_key(PEPPER)
    assert plaintext.startswith("ie_")
    assert prefix == plaintext[:11]
    assert plaintext.startswith(prefix)
    assert len(digest) == 64  # sha256 hex


def test_generated_keys_are_unique() -> None:
    keys = {generate_api_key(PEPPER)[0] for _ in range(50)}
    assert len(keys) == 50


def test_plaintext_is_never_recoverable_from_the_digest() -> None:
    plaintext, _prefix, digest = generate_api_key(PEPPER)
    assert plaintext not in digest
    assert digest != plaintext


def test_hash_is_deterministic() -> None:
    plaintext = "ie_fixed-value-for-testing"
    assert hash_api_key(plaintext, PEPPER) == hash_api_key(plaintext, PEPPER)


def test_hash_is_pepper_sensitive() -> None:
    plaintext = "ie_fixed-value-for-testing"
    assert hash_api_key(plaintext, PEPPER) != hash_api_key(plaintext, "other-pepper")


def test_verification_accepts_the_right_key_and_rejects_others() -> None:
    plaintext, _prefix, digest = generate_api_key(PEPPER)
    assert keys_match(hash_api_key(plaintext, PEPPER), digest)
    assert not keys_match(hash_api_key(plaintext + "x", PEPPER), digest)


@pytest.mark.parametrize("pepper", ["", "p", "x" * 200])
def test_pepper_can_be_any_length(pepper: str) -> None:
    plaintext, _prefix, digest = generate_api_key(pepper)
    assert hash_api_key(plaintext, pepper) == digest
