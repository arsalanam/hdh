"""Signed, stateless action tokens for appointment emails (phase B).

A reminder email carries a Cancel and a Reschedule link the patient can click
without signing in. The link must prove *which* appointment and *which* action
it is for, be impossible to forge, and expire — but it must not require a token
column on the row or a server-side store. So it is a **signed capability**: an
HMAC-SHA256 over ``appointment_id | action | expiry`` with a server secret,
base64url-encoded. No PHI goes in the URL (just the integer id), tampering
breaks the signature, and the expiry bounds the window.

Pure stdlib (``hmac`` / ``hashlib`` / ``base64``) so sign and verify are unit-
tested with no cloud and no database. The secret comes from
``HDH_APPOINTMENT_TOKEN_SECRET``; there is deliberately no default — an unset
secret is a loud refusal, never a predictable signing key.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import time
from dataclasses import dataclass

#: The actions a signed link may authorize. ``confirm`` lets a patient
#: acknowledge; ``cancel`` / ``reschedule`` drive the change flow.
ACTIONS = ("confirm", "cancel", "reschedule")

_SECRET_ENV = "HDH_APPOINTMENT_TOKEN_SECRET"
#: Default validity of a link, in seconds (7 days) — long enough for a reminder
#: that lands a day or two out, short enough to bound a leaked link.
DEFAULT_TTL_S = 7 * 24 * 3600


class TokenError(Exception):
    """A token could not be produced or is not valid (forged, expired, malformed)."""


@dataclass(frozen=True)
class ActionToken:
    """A verified token's claims — what the bearer is allowed to do, to which
    appointment, until when."""

    appointment_id: int
    action: str
    expires_at: int  # unix seconds


def require_secret() -> bytes:
    """The HMAC signing secret, or a loud refusal when unset. No default: a
    guessable key would make every cancel link forgeable."""
    secret = os.environ.get(_SECRET_ENV)
    if not secret:
        raise TokenError(
            f"appointment action links need a signing secret — set {_SECRET_ENV} to a long "
            "random string (e.g. `openssl rand -hex 32`); it signs cancel/reschedule links"
        )
    return secret.encode("utf-8")


def _b64(raw: bytes) -> str:
    """URL-safe base64 without padding — clean in a query-free path segment."""
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _unb64(text: str) -> bytes:
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + pad)


def _sign(payload: bytes, secret: bytes) -> bytes:
    return hmac.new(secret, payload, hashlib.sha256).digest()


def sign_action(
    appointment_id: int, action: str, *, ttl_s: int = DEFAULT_TTL_S, now: int | None = None
) -> str:
    """A signed link token authorizing ``action`` on ``appointment_id`` until
    ``now + ttl_s``. ``now`` is injectable so expiry is unit-tested."""
    if action not in ACTIONS:
        raise TokenError(f"unknown action {action!r} (expected {', '.join(ACTIONS)})")
    secret = require_secret()
    expires_at = int(now if now is not None else time.time()) + ttl_s
    payload = f"{appointment_id}:{action}:{expires_at}".encode()
    token = _b64(payload) + "." + _b64(_sign(payload, secret))
    return token


def verify_action(token: str, *, now: int | None = None) -> ActionToken:
    """The claims of a valid token, or a :class:`TokenError`. Checks the
    signature in constant time, then the expiry — so a forged token is rejected
    for the forgery, not for being stale."""
    secret = require_secret()
    try:
        payload_b64, sig_b64 = token.split(".", 1)
        payload = _unb64(payload_b64)
        signature = _unb64(sig_b64)
    except Exception as err:  # noqa: BLE001 — any malformed input is one refusal
        raise TokenError("malformed token") from err
    if not hmac.compare_digest(signature, _sign(payload, secret)):
        raise TokenError("bad signature")
    try:
        appt_s, action, exp_s = payload.decode("utf-8").split(":")
        claims = ActionToken(int(appt_s), action, int(exp_s))
    except (ValueError, UnicodeDecodeError) as err:
        raise TokenError("malformed token payload") from err
    moment = int(now if now is not None else time.time())
    if moment >= claims.expires_at:
        raise TokenError("token expired")
    if claims.action not in ACTIONS:
        raise TokenError(f"unknown action {claims.action!r}")
    return claims
