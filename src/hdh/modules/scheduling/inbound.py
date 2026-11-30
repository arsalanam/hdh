"""Inbound appointment-email replies — parse, interpret, and apply (phase C).

Phase B sent reminders carrying Cancel / Reschedule links and set a plus-addressed
``Reply-To`` (``appt+<token>@<domain>``) so a patient can simply *reply* to the
email. This module is what receives that reply. SES stores the message and
notifies us over SNS; the webhook hands the raw MIME here, and this module:

1. recovers the signed token from the plus-addressed recipient (which appointment),
2. reads the reply's top text (quoted history stripped so the *original*
   reminder's own date is never mistaken for the patient's request),
3. decides the intent — cancel, reschedule, or unclear — and, for a reschedule,
   extracts a specific new time **only when it is unambiguous**, and
4. applies the change through the **audited** chart-edit path, attributed to the
   patient (via the email reply).

The governing rule is honesty under uncertainty: a cancel is safe (it only frees
a slot and is visible), so a clear cancel reply is actioned; a reschedule commits
the patient to a *new* time, so it is applied only when the time parses with high
confidence **and** the slot is free — otherwise the reply is marked for a clerk to
follow up, never silently rebooked to a guessed time.

Everything except the final write and the S3 fetch is pure stdlib (``email`` /
``re``), so parsing and interpretation are unit-tested with no AWS and no DB.
"""

from __future__ import annotations

import base64
import binascii
import email
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from email.message import Message

from hdh.modules.scheduling import tokens

#: How the audit trail names a change a patient made by replying to an email —
#: deliberately distinct from the link-click actor so provenance is unambiguous.
_PATIENT_ACTOR = "patient (email reply)"

#: The local part of the plus-addressed reply address: ``appt+<token>@<domain>``.
_LOCAL = "appt"
_DOMAIN_ENV = "HDH_INBOUND_DOMAIN"

#: Weekday name/abbreviation → ``date.weekday()`` index (Monday = 0).
_WEEKDAYS = {
    "monday": 0,
    "mon": 0,
    "tuesday": 1,
    "tue": 1,
    "tues": 1,
    "wednesday": 2,
    "wed": 2,
    "thursday": 3,
    "thu": 3,
    "thur": 3,
    "thurs": 3,
    "friday": 4,
    "fri": 4,
    "saturday": 5,
    "sat": 5,
    "sunday": 6,
    "sun": 6,
}
_MONTHS = {
    "jan": 1,
    "january": 1,
    "feb": 2,
    "february": 2,
    "mar": 3,
    "march": 3,
    "apr": 4,
    "april": 4,
    "may": 5,
    "jun": 6,
    "june": 6,
    "jul": 7,
    "july": 7,
    "aug": 8,
    "august": 8,
    "sep": 9,
    "sept": 9,
    "september": 9,
    "oct": 10,
    "october": 10,
    "nov": 11,
    "november": 11,
    "dec": 12,
    "december": 12,
}

_CANCEL_WORDS = ("cancel", "can't make", "cant make", "cannot make", "won't make", "wont make", "not coming")
_RESCHEDULE_WORDS = (
    "reschedule",
    "re-schedule",
    "move",
    "change",
    "another time",
    "different time",
    "rebook",
)


class InboundError(Exception):
    """A reply could not be parsed or routed (no token, unreadable MIME)."""


def require_inbound_domain() -> str:
    """The domain SES receives appointment replies on, or a loud hint. Set
    ``HDH_INBOUND_DOMAIN`` to the verified receiving domain, e.g.
    ``appts.clinic.example.org``; it builds and recognizes the reply addresses."""
    domain = os.environ.get(_DOMAIN_ENV)
    if not domain:
        raise InboundError(
            f"inbound appointment replies need a receiving domain — set {_DOMAIN_ENV} to the "
            "SES-verified domain that receives replies, e.g. appts.clinic.example.org"
        )
    return domain


# ── plus-addressed reply tokens ───────────────────────────────────────────────


def reply_to_address(appointment_id: int, *, domain: str, ttl_s: int = tokens.DEFAULT_TTL_S) -> str:
    """The ``Reply-To`` a reminder sets so a reply is routable back to this one
    appointment: ``appt+<token>@<domain>``. The token is signed (tamper-proof)
    and carries only the integer id — no PHI in the address."""
    token = tokens.sign_action(appointment_id, "reschedule", ttl_s=ttl_s)
    return f"{_LOCAL}+{token}@{domain}"


def token_from_address(address: str) -> str | None:
    """The signed token carried in a plus-addressed recipient, or ``None`` when
    the address is not one of ours. Matches ``appt+<token>@<anything>`` and
    tolerates a display name (``"Clinic" <appt+..@..>``)."""
    match = re.search(rf"\b{_LOCAL}\+([^@\s>]+)@", address)
    return match.group(1) if match else None


def find_reply_token(recipients: list[str]) -> str | None:
    """The first recipient that carries one of our reply tokens — SES hands the
    envelope recipients, which are authoritative over header addresses."""
    for addr in recipients:
        token = token_from_address(addr)
        if token:
            return token
    return None


# ── MIME parsing (pure) ───────────────────────────────────────────────────────


@dataclass(frozen=True)
class ParsedReply:
    """A reply reduced to what the interpreter needs: which appointment (via the
    signed token) and the patient's own words (quoted history stripped)."""

    token: str | None
    body: str
    subject: str


def _plain_text(msg: Message) -> str:
    """The first ``text/plain`` part's text, or a crude de-tagging of HTML when a
    reply is HTML-only. Decodes the transfer encoding and charset best-effort."""
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_type() == "text/plain" and not part.is_multipart():
                return _decode(part)
        for part in msg.walk():
            if part.get_content_type() == "text/html" and not part.is_multipart():
                return re.sub(r"<[^>]+>", " ", _decode(part))
        return ""
    text = _decode(msg)
    return re.sub(r"<[^>]+>", " ", text) if msg.get_content_type() == "text/html" else text


def _decode(part: Message) -> str:
    payload = part.get_payload(decode=True)
    if not isinstance(payload, (bytes, bytearray)):
        return str(part.get_payload() or "")
    charset = part.get_content_charset() or "utf-8"
    try:
        return bytes(payload).decode(charset, errors="replace")
    except LookupError:
        return bytes(payload).decode("utf-8", errors="replace")


#: Lines that begin quoted history — everything from the first such line is the
#: *original* message, not the patient's reply, and must not be interpreted.
_QUOTE_MARKERS = (
    re.compile(r"^\s*>"),
    re.compile(r"^\s*On .*wrote:\s*$", re.IGNORECASE),
    re.compile(r"^\s*-{2,}\s*Original Message\s*-{2,}", re.IGNORECASE),
    re.compile(r"^\s*_{5,}\s*$"),
    re.compile(r"^\s*From:\s", re.IGNORECASE),
)


def strip_quoted(body: str) -> str:
    """The patient's own reply text, with the quoted original removed. Keeps only
    the lines above the first quote marker so the reminder's own date/time inside
    the quote is never read as the requested new time."""
    kept: list[str] = []
    for line in body.splitlines():
        if any(marker.match(line) for marker in _QUOTE_MARKERS):
            break
        kept.append(line)
    return "\n".join(kept).strip()


def parse_reply(raw: bytes | str, *, recipients: list[str] | None = None) -> ParsedReply:
    """Parse a raw MIME reply into its token, de-quoted body, and subject.

    The token is taken from ``recipients`` (the SES envelope recipients) when
    given, else recovered from the ``To`` / ``Delivered-To`` / ``X-Original-To``
    headers — whichever carries our ``appt+<token>`` plus-address.
    """
    msg = email.message_from_bytes(raw) if isinstance(raw, bytes) else email.message_from_string(raw)
    token = find_reply_token(recipients) if recipients else None
    if token is None:
        header_addrs = [v for h in ("To", "Delivered-To", "X-Original-To", "Cc") for v in msg.get_all(h, [])]
        token = find_reply_token(header_addrs)
    return ParsedReply(token=token, body=strip_quoted(_plain_text(msg)), subject=msg.get("Subject", ""))


# ── SNS envelope + SES content (the cloud boundary) ──────────────────────────


@dataclass(frozen=True)
class SnsEnvelope:
    """An SNS POST reduced to what the webhook branches on. ``ses`` is the inner
    SES event (for a delivery notification); ``subscribe_url`` is present on a
    subscription-confirmation POST that must be visited once to activate."""

    kind: str  # subscription | notification | unsubscribe | unknown
    ses: dict | None = None
    subscribe_url: str | None = None


def parse_sns(payload: dict) -> SnsEnvelope:
    """Classify an SNS POST body. A ``Notification`` carries the SES event as a
    JSON string in ``Message``; a ``SubscriptionConfirmation`` carries the URL to
    visit once to confirm the subscription."""
    import json

    kind = payload.get("Type", "")
    if kind == "SubscriptionConfirmation":
        return SnsEnvelope("subscription", subscribe_url=payload.get("SubscribeURL"))
    if kind == "UnsubscribeConfirmation":
        return SnsEnvelope("unsubscribe", subscribe_url=payload.get("SubscribeURL"))
    if kind == "Notification":
        try:
            ses = json.loads(payload.get("Message", "") or "{}")
        except (ValueError, TypeError):
            ses = {}
        return SnsEnvelope("notification", ses=ses)
    return SnsEnvelope("unknown")


def recipients_of(ses: dict) -> list[str]:
    """The envelope recipients SES reports — the authoritative place to find our
    plus-addressed reply address, ahead of the message's own ``To`` header."""
    receipt = ses.get("receipt") or {}
    mail = ses.get("mail") or {}
    return list(receipt.get("recipients") or mail.get("destination") or [])


def raw_email_from_ses(ses: dict, *, fetch_raw=None) -> bytes:
    """The raw MIME of a received email, from whichever SES delivery shape was
    configured: inline ``content`` (the SNS action, base64 or text) or an S3
    object (the S3 action, fetched through the injected ``fetch_raw`` seam)."""
    content = ses.get("content")
    if content is not None:
        if ses.get("contentEncoding", "").upper() == "BASE64" or _looks_base64(content):
            try:
                return base64.b64decode(content)
            except (binascii.Error, ValueError):
                return content.encode("utf-8", errors="replace")
        return content.encode("utf-8", errors="replace")
    action = (ses.get("receipt") or {}).get("action") or {}
    bucket, key = action.get("bucketName"), action.get("objectKey")
    if bucket and key and fetch_raw is not None:
        return fetch_raw(bucket, key)
    raise InboundError("SES notification carried neither inline content nor a fetchable S3 object")


def _looks_base64(text: str) -> bool:
    sample = text.strip()[:200]
    return bool(sample) and re.fullmatch(r"[A-Za-z0-9+/=\s]+", sample) is not None and "\n" not in sample[:40]


# ── interpreting the reply (pure) ─────────────────────────────────────────────


@dataclass(frozen=True)
class TimeRequest:
    """A new-time guess with its confidence. ``when`` is ``None`` unless a
    specific date *and* time were both found; ``confidence`` is ``high`` only
    then — a partial match (date but no time, or a bare hour with no am/pm) is
    ``low`` and must not drive an automatic rebooking."""

    when: datetime | None
    confidence: str  # high | low | none
    phrase: str = ""


def _find_time(text: str) -> tuple[time, bool] | None:
    """A time-of-day in ``text`` and whether it is unambiguous. ``2pm`` / ``14:00``
    are confident; a bare ``2`` (am or pm?) is returned low-confidence."""
    meridiem = re.search(r"\b(\d{1,2})(?::(\d{2}))?\s*(am|pm)\b", text, re.IGNORECASE)
    if meridiem:
        hour, minute = int(meridiem.group(1)), int(meridiem.group(2) or 0)
        if hour == 12:
            hour = 0
        if meridiem.group(3).lower() == "pm":
            hour += 12
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            return time(hour, minute), True
    h24 = re.search(r"\b([01]?\d|2[0-3]):([0-5]\d)\b", text)
    if h24:
        return time(int(h24.group(1)), int(h24.group(2))), True
    bare = re.search(r"\bat\s+(\d{1,2})\b", text)
    if bare and 0 <= int(bare.group(1)) <= 23:
        return time(int(bare.group(1)), 0), False
    return None


def _find_date(text: str, now: datetime) -> datetime | None:
    """A specific calendar date in ``text`` (midnight), resolving relative forms
    against ``now``. ``None`` when no date is named."""
    lower = text.lower()
    if re.search(r"\btomorrow\b", lower):
        return datetime.combine((now + timedelta(days=1)).date(), time())
    if re.search(r"\btoday\b", lower):
        return datetime.combine(now.date(), time())
    iso = re.search(r"\b(\d{4})-(\d{2})-(\d{2})\b", text)
    if iso:
        return _safe_date(int(iso.group(1)), int(iso.group(2)), int(iso.group(3)))
    named = _find_named_date(lower, now)
    if named:
        return named
    return _find_weekday(lower, now)


def _find_named_date(lower: str, now: datetime) -> datetime | None:
    month_names = "|".join(_MONTHS)
    for pattern in (rf"\b(\d{{1,2}})\s+({month_names})\b", rf"\b({month_names})\s+(\d{{1,2}})\b"):
        match = re.search(pattern, lower)
        if not match:
            continue
        groups = match.groups()
        day, month = (
            (int(groups[0]), _MONTHS[groups[1]])
            if groups[0].isdigit()
            else (int(groups[1]), _MONTHS[groups[0]])
        )
        candidate = _safe_date(now.year, month, day)
        if candidate and candidate.date() < now.date():
            candidate = _safe_date(now.year + 1, month, day)
        return candidate
    return None


def _find_weekday(lower: str, now: datetime) -> datetime | None:
    for name, index in _WEEKDAYS.items():
        if re.search(rf"\b{name}\b", lower):
            ahead = (index - now.weekday()) % 7
            ahead = ahead or 7  # a bare weekday means the next one, not today
            return datetime.combine((now + timedelta(days=ahead)).date(), time())
    return None


def _safe_date(year: int, month: int, day: int) -> datetime | None:
    try:
        return datetime(year, month, day)
    except ValueError:
        return None


def extract_requested_time(body: str, *, now: datetime) -> TimeRequest:
    """Extract a requested new appointment time from a reply. High confidence
    only when a specific date and an unambiguous time are both present; anything
    less is low/none so the caller refuses to auto-rebook on a guess."""
    found_time = _find_time(body)
    found_date = _find_date(body, now)
    if found_date and found_time:
        tod, confident = found_time
        when = found_date.replace(hour=tod.hour, minute=tod.minute)
        return TimeRequest(when, "high" if confident else "low", phrase=body.strip()[:120])
    if found_date or found_time:
        return TimeRequest(None, "low", phrase=body.strip()[:120])
    return TimeRequest(None, "none")


def classify_intent(body: str) -> str:
    """The reply's intent: ``cancel``, ``reschedule``, or ``unclear``. A clear
    cancellation wins (it is the safe action); otherwise reschedule when a
    rescheduling word or a concrete new time is present."""
    lower = body.lower()
    if any(word in lower for word in _CANCEL_WORDS):
        return "cancel"
    if any(word in lower for word in _RESCHEDULE_WORDS):
        return "reschedule"
    return "unclear"


# ── applying the reply (audited write) ────────────────────────────────────────


@dataclass(frozen=True)
class ReplyOutcome:
    """What handling a reply did — logged by the webhook and test-assertable.
    ``action`` is ``cancel`` / ``reschedule`` when a change was made, ``review``
    when the reply was understood but deliberately left for a human, or
    ``invalid`` when it could not be routed at all."""

    ok: bool
    action: str
    headline: str
    detail: str = ""
    appointment_id: int | None = None
    extras: dict = field(default_factory=dict)


def _actor():
    from hdh.core.chartedit.contracts import Actor
    from hdh.core.models import EditSource

    return Actor(_PATIENT_ACTOR, EditSource.AGENT)


def _amend(session, appointment_id: int, changes: dict, reason: str) -> None:
    from hdh.core.chartedit import EditAction, apply_edits
    from hdh.core.chartedit.contracts import ChartEdit

    apply_edits(
        session, _actor(), [ChartEdit("Appointment", appointment_id, EditAction.AMEND, changes, reason)]
    )


def _summary(appointment) -> str:
    provider = appointment.provider.name if appointment.provider else f"provider {appointment.provider_id}"
    return f"{appointment.start_at:%a %d %b %Y, %H:%M} with {provider}"


def apply_reply(session, parsed: ParsedReply, *, now: datetime | None = None) -> ReplyOutcome:
    """Interpret a parsed reply and apply it to the appointment its token names.

    Commits on a real change. A missing/forged token, a vanished appointment, an
    ambiguous time, or a clashing requested slot yields a ``review``/``invalid``
    outcome with no chart change — never a silent, guessed rebooking.
    """
    from hdh.core.models import Appointment

    if not parsed.token:
        return ReplyOutcome(False, "invalid", "No appointment could be matched to this reply")
    try:
        claim = tokens.verify_action(parsed.token)
    except tokens.TokenError as err:
        return ReplyOutcome(False, "invalid", "This reply's link is not valid", str(err))

    appointment = session.get(Appointment, claim.appointment_id)
    if appointment is None or appointment.voided_at is not None:
        return ReplyOutcome(False, "review", "Appointment not found", appointment_id=claim.appointment_id)
    if appointment.status in ("completed", "cancelled", "no_show"):
        return ReplyOutcome(
            True, "review", "No change made", f"Appointment is already {appointment.status}.", appointment.id
        )

    intent = classify_intent(parsed.body)
    if intent == "cancel":
        return _reply_cancel(session, appointment, now=now)
    if intent == "reschedule":
        return _reply_reschedule(session, appointment, parsed.body, now=now)
    return ReplyOutcome(
        True,
        "review",
        "We'll be in touch",
        "Your reply has been passed to the clinic to action.",
        appointment.id,
    )


def _reply_cancel(session, appointment, *, now: datetime | None) -> ReplyOutcome:
    _amend(
        session,
        appointment.id,
        {"status": "cancelled", "cancelled_at": now or datetime.utcnow(), "cancel_reason": _PATIENT_ACTOR},
        "cancelled by patient via email reply",
    )
    session.commit()
    return ReplyOutcome(
        True, "cancel", "Your appointment is cancelled", _summary(appointment), appointment.id
    )


def _reply_reschedule(session, appointment, body: str, *, now: datetime | None) -> ReplyOutcome:
    from hdh.modules.scheduling import appointments as store

    moment = now or datetime.utcnow()
    request = extract_requested_time(body, now=moment)
    review = ReplyOutcome(
        True,
        "review",
        "We'll find you a new time",
        "Thanks — the clinic will confirm a new time with you shortly.",
        appointment.id,
        extras={"requested": request.phrase},
    )
    if request.confidence != "high" or request.when is None:
        return review  # ambiguous: never guess a time for the patient
    new_start = request.when
    new_end = new_start + (appointment.end_at - appointment.start_at)
    if new_start <= moment:
        return review  # a time in the past is not a booking
    if store.overlapping(session, appointment.provider_id, new_start, new_end, exclude_id=appointment.id):
        return review  # requested slot is taken — a human picks the alternative
    _amend(
        session,
        appointment.id,
        {"start_at": new_start, "end_at": new_end, "status": "scheduled"},
        "rescheduled by patient via email reply",
    )
    session.commit()
    appointment_when = f"{new_start:%a %d %b %Y, %H:%M}"
    return ReplyOutcome(
        True, "reschedule", "Your appointment is rebooked", f"New time: {appointment_when}.", appointment.id
    )


# ── composition root for the webhook ──────────────────────────────────────────


def handle_inbound(session, payload: dict, *, fetch_raw=None, now: datetime | None = None) -> ReplyOutcome:
    """Turn one SNS POST into an outcome: confirm a subscription, or parse the
    delivered email and apply the patient's reply. ``fetch_raw`` is the S3 seam
    (``(bucket, key) -> bytes``) used only for the S3 delivery shape."""
    envelope = parse_sns(payload)
    if envelope.kind in ("subscription", "unsubscribe"):
        return ReplyOutcome(True, "subscription", "Subscription acknowledged", envelope.subscribe_url or "")
    if envelope.kind != "notification" or envelope.ses is None:
        return ReplyOutcome(False, "invalid", "Unrecognized inbound payload")
    raw = raw_email_from_ses(envelope.ses, fetch_raw=fetch_raw)
    parsed = parse_reply(raw, recipients=recipients_of(envelope.ses))
    return apply_reply(session, parsed, now=now)


def s3_fetch_raw(bucket: str, key: str) -> bytes:  # pragma: no cover - needs boto3/AWS
    """Fetch a raw email object SES wrote to S3. The real cloud seam, exercised
    against AWS rather than in CI; the webhook injects a fake in tests."""
    import boto3

    client = boto3.client("s3", region_name=os.environ.get("AWS_REGION", "us-east-1"))
    return client.get_object(Bucket=bucket, Key=key)["Body"].read()
