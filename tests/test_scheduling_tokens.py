"""Tests for signed appointment action tokens (modules/scheduling/tokens.py).

Pure HMAC sign/verify — no DB, no cloud. The secret is injected via the
environment; an unset secret must refuse loudly rather than sign with a default.
"""

from __future__ import annotations

import pytest

from hdh.modules.scheduling import tokens

_SECRET = "test-secret-do-not-use-in-prod"


@pytest.fixture(autouse=True)
def _secret(monkeypatch):
    monkeypatch.setenv("HDH_APPOINTMENT_TOKEN_SECRET", _SECRET)


def test_round_trip_recovers_the_claim():
    token = tokens.sign_action(42, "cancel")
    claim = tokens.verify_action(token)
    assert claim.appointment_id == 42
    assert claim.action == "cancel"


def test_tampering_breaks_the_signature():
    token = tokens.sign_action(42, "cancel")
    payload, sig = token.split(".", 1)
    # Re-sign nothing; flip a byte of the payload so the id/action no longer match.
    forged = tokens.sign_action(99, "cancel").split(".", 1)[0] + "." + sig
    with pytest.raises(tokens.TokenError, match="signature"):
        tokens.verify_action(forged)
    # the original is still fine
    assert tokens.verify_action(token).appointment_id == 42


def test_a_different_secret_cannot_verify(monkeypatch):
    token = tokens.sign_action(7, "reschedule")
    monkeypatch.setenv("HDH_APPOINTMENT_TOKEN_SECRET", "a-different-secret")
    with pytest.raises(tokens.TokenError, match="signature"):
        tokens.verify_action(token)


def test_expiry_is_enforced():
    token = tokens.sign_action(1, "confirm", ttl_s=100, now=1_000)
    # just before expiry: ok
    assert tokens.verify_action(token, now=1_099).appointment_id == 1
    # at/after expiry: refused
    with pytest.raises(tokens.TokenError, match="expired"):
        tokens.verify_action(token, now=1_100)


def test_unknown_action_is_refused():
    with pytest.raises(tokens.TokenError, match="unknown action"):
        tokens.sign_action(1, "delete")


def test_malformed_token_is_refused():
    for bad in ["", "no-separator", "not-base64.@@@", "a.b.c"]:
        with pytest.raises(tokens.TokenError):
            tokens.verify_action(bad)


def test_missing_secret_refuses_loudly(monkeypatch):
    monkeypatch.delenv("HDH_APPOINTMENT_TOKEN_SECRET", raising=False)
    with pytest.raises(tokens.TokenError, match="signing secret"):
        tokens.sign_action(1, "cancel")
