"""Appointment email — the sender seam and the message builders (phase B).

Like the media service, email delivery is a swappable backend behind a
``Protocol`` so the deployment target is a config choice, not a rewrite. The
default **logs** the message and sends nothing, so reminders are exercised end
to end — the sweep, the signed links, the message body — with no SES, no AWS
credentials, and no real inbox. ``HDH_EMAIL_BACKEND`` selects the implementation;
``ses`` is the real route (lazy ``boto3``), chosen only in a deployed BAA account.

Message construction is pure (``build_reminder_email``): subject + plaintext +
HTML built from an appointment summary and the action links, unit-tested with no
cloud. The From address — the configurable sending domain the user asked for —
comes from ``HDH_EMAIL_FROM`` with a loud hint when unset.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from pydantic import BaseModel, Field

logger = logging.getLogger("hdh.scheduling.email")

_FROM_ENV = "HDH_EMAIL_FROM"
_BACKEND_ENV = "HDH_EMAIL_BACKEND"


class EmailError(Exception):
    """An email could not be built or sent (missing address, backend failure)."""


class EmailMessage(BaseModel):
    """One message to send — plain data, no transport. ``html`` is optional; a
    text/plain-only message is valid."""

    to: str = Field(min_length=3)
    subject: str
    text: str
    html: str | None = None
    #: Where a reply should go — the plus-addressed inbound token, when inbound
    #: replies are configured (phase C). Absent, replies go to the From address.
    reply_to: str | None = None


@dataclass(frozen=True)
class SendResult:
    """What a send attempt did — ``message_id`` is the provider's id when real,
    a synthetic marker for the log/null backends."""

    backend: str
    message_id: str
    delivered: bool


@runtime_checkable
class EmailSender(Protocol):
    def send(self, message: EmailMessage, *, from_addr: str) -> SendResult: ...


# ── the testable default: log, don't send ────────────────────────────────────


class LogEmailSender:
    """Logs the message (recipient, subject, and the action links in the body)
    and delivers nothing. The default everywhere except a deployed SES backend,
    so reminder sweeps are fully testable with no cloud."""

    name = "log"

    def send(self, message: EmailMessage, *, from_addr: str) -> SendResult:
        logger.info(
            "appointment email (not sent — log backend)\n  from: %s\n  to:   %s\n  reply-to: %s\n"
            "  subj: %s\n%s",
            from_addr,
            message.to,
            message.reply_to or from_addr,
            message.subject,
            message.text,
        )
        return SendResult(backend=self.name, message_id="log:not-sent", delivered=False)


class NullEmailSender:
    """Drops the message silently — for tests that only count calls."""

    name = "null"

    def send(self, message: EmailMessage, *, from_addr: str) -> SendResult:
        return SendResult(backend=self.name, message_id="null", delivered=False)


class SesEmailSender:
    """Sends via Amazon SES v2 (``boto3``). Real network send, so it is imported
    and constructed only when ``HDH_EMAIL_BACKEND=ses``; the body stays
    ``# pragma: no cover`` — it is exercised against AWS, not in CI."""

    name = "ses"

    def __init__(self, client=None) -> None:  # pragma: no cover - needs boto3/AWS
        self._client = client

    def _ses(self):  # pragma: no cover - needs boto3/AWS
        if self._client is None:
            import boto3

            self._client = boto3.client("sesv2", region_name=os.environ.get("AWS_REGION", "us-east-1"))
        return self._client

    def send(self, message: EmailMessage, *, from_addr: str) -> SendResult:  # pragma: no cover
        """Send one message via SES v2, with its Reply-To when set; returns the
        provider message id. Real network call — exercised against AWS, not CI."""
        body: dict = {"Text": {"Data": message.text, "Charset": "UTF-8"}}
        if message.html:
            body["Html"] = {"Data": message.html, "Charset": "UTF-8"}
        kwargs: dict = {
            "FromEmailAddress": from_addr,
            "Destination": {"ToAddresses": [message.to]},
            "Content": {"Simple": {"Subject": {"Data": message.subject, "Charset": "UTF-8"}, "Body": body}},
        }
        if message.reply_to:
            kwargs["ReplyToAddresses"] = [message.reply_to]
        response = self._ses().send_email(**kwargs)
        return SendResult(backend=self.name, message_id=response.get("MessageId", ""), delivered=True)


def make_email_sender(name: str | None = None) -> EmailSender:
    """Build the sender named by ``name`` (or ``HDH_EMAIL_BACKEND``, default
    ``log``). ``ses`` builds the real boto3 client; unknown names fail loudly."""
    chosen = (name or os.environ.get(_BACKEND_ENV) or "log").lower()
    if chosen == "log":
        return LogEmailSender()
    if chosen == "null":
        return NullEmailSender()
    if chosen == "ses":
        return SesEmailSender()
    raise EmailError(f"unknown email backend: {chosen!r} (expected log | null | ses)")


def require_email_from() -> str:
    """The From address (the configurable sending domain), or a loud hint. Set
    ``HDH_EMAIL_FROM`` to a verified SES identity, e.g. ``clinic@appts.example.org``."""
    sender = os.environ.get(_FROM_ENV)
    if not sender:
        raise EmailError(
            f"appointment emails need a From address — set {_FROM_ENV} to a verified SES "
            "sender on your configured domain, e.g. appointments@clinic.example.org"
        )
    return sender


# ── message builders (pure — unit-tested, no cloud) ───────────────────────────


@dataclass(frozen=True)
class ReminderContext:
    """What a reminder email needs to render — grouped so the builder stays a
    single-purpose, ≤6-arg function (the no-god-class rule)."""

    to: str
    patient_name: str
    provider_name: str
    when: str  # already-formatted local datetime, e.g. "Mon 27 Oct 2026, 09:00"
    cancel_url: str
    reschedule_url: str
    #: Plus-addressed reply address, when inbound replies are configured (phase C).
    reply_to: str | None = None


def build_reminder_email(ctx: ReminderContext) -> EmailMessage:
    """A reminder message with working Cancel / Reschedule links. The links are
    pre-signed URLs (built by the caller from the token secret) so this stays a
    pure function of its inputs."""
    subject = f"Reminder: your appointment on {ctx.when}"
    text = (
        f"Hello {ctx.patient_name},\n\n"
        f"This is a reminder of your appointment with {ctx.provider_name} on {ctx.when}.\n\n"
        f"Need to change it?\n"
        f"  Cancel:     {ctx.cancel_url}\n"
        f"  Reschedule: {ctx.reschedule_url}\n\n"
        f"If the time still works, no action is needed. See you then.\n"
    )
    if ctx.reply_to:
        text += "\nOr simply reply to this email with a day and time that suits you.\n"
    html = (
        f"<p>Hello {ctx.patient_name},</p>"
        f"<p>This is a reminder of your appointment with <strong>{ctx.provider_name}</strong> "
        f"on <strong>{ctx.when}</strong>.</p>"
        f"<p>Need to change it?</p>"
        f'<p><a href="{ctx.cancel_url}">Cancel this appointment</a><br>'
        f'<a href="{ctx.reschedule_url}">Request a different time</a></p>'
        + ("<p>Or simply reply to this email with a day and time that suits you.</p>" if ctx.reply_to else "")
        + "<p>If the time still works, no action is needed. See you then.</p>"
    )
    return EmailMessage(to=ctx.to, subject=subject, text=text, html=html, reply_to=ctx.reply_to)
