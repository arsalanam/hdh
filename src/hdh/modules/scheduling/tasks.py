"""Appointment reminders — the due-sweep and its Celery/beat trigger (phase B).

The clinical logic is a plain function, :func:`sweep_due_reminders`, that takes
an injected session and email sender: it finds appointments coming up inside the
reminder window that have not been reminded yet, emails each patient a reminder
carrying signed Cancel / Reschedule links, and stamps ``reminder_sent_at`` so the
next sweep never double-sends. Because the sender is injected, the whole sweep is
unit-tested with :class:`LogEmailSender` on an in-memory chart — no Redis, no SES.

Celery is only the *trigger*: a beat schedule runs the sweep every few minutes.
It is imported lazily (the ``scheduling`` extra) so importing this module for the
pure sweep — or anywhere else — never requires celery/redis to be installed.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from datetime import datetime, timedelta

from hdh.modules.scheduling import tokens
from hdh.modules.scheduling.email import (
    EmailSender,
    ReminderContext,
    build_reminder_email,
    make_email_sender,
    require_email_from,
)

logger = logging.getLogger("hdh.scheduling.reminders")

_WINDOW_ENV = "HDH_APPT_REMINDER_HOURS"
_BASE_URL_ENV = "HDH_PUBLIC_BASE_URL"
_INBOUND_DOMAIN_ENV = "HDH_INBOUND_DOMAIN"
_DEFAULT_WINDOW_H = 24
_DEFAULT_BASE_URL = "http://localhost:8100"
_WHEN_FORMAT = "%a %d %b %Y, %H:%M"


def _reply_to(appointment_id: int) -> str | None:
    """The plus-addressed reply address for this appointment, when an inbound
    receiving domain is configured (phase C); otherwise ``None`` and the reminder
    simply carries no Reply-To, so the link flow still works on its own."""
    domain = os.environ.get(_INBOUND_DOMAIN_ENV)
    if not domain:
        return None
    from hdh.modules.scheduling.inbound import reply_to_address

    return reply_to_address(appointment_id, domain=domain)


@dataclass(frozen=True)
class ReminderOutcome:
    """What the sweep did for one appointment — reportable and test-assertable."""

    appointment_id: int
    sent: bool
    detail: str


def action_url(base_url: str, appointment_id: int, action: str) -> str:
    """The public link a patient clicks for ``action`` on this appointment — the
    signed token on the agent_api action path. The token carries the id and
    action; the URL carries no PHI."""
    token = tokens.sign_action(appointment_id, action)
    return f"{base_url.rstrip('/')}/appointments/action/{token}"


def _due(session, *, since: datetime, until: datetime):
    """Active, un-reminded, un-voided appointments starting within the window."""
    from hdh.core.models import Appointment

    return (
        session.query(Appointment)
        .filter(
            Appointment.status.in_(Appointment.ACTIVE_STATUSES),
            Appointment.reminder_sent_at.is_(None),
            Appointment.voided_at.is_(None),
            Appointment.start_at >= since,
            Appointment.start_at < until,
        )
        .order_by(Appointment.start_at)
        .all()
    )


def _remind_one(appointment, sender: EmailSender, *, from_addr: str, base_url: str) -> ReminderOutcome:
    """Build and send one reminder, or explain why it could not be sent. Does
    not stamp — the caller stamps only on a real send so a no-email appointment
    is retried if an address is added later."""
    patient = appointment.patient
    email = getattr(patient, "email", None)
    if not email:
        return ReminderOutcome(appointment.id, False, "patient has no email on file")
    provider_name = (
        appointment.provider.name if appointment.provider else f"provider {appointment.provider_id}"
    )
    message = build_reminder_email(
        ReminderContext(
            to=email,
            patient_name=patient.display_name,
            provider_name=provider_name,
            when=appointment.start_at.strftime(_WHEN_FORMAT),
            cancel_url=action_url(base_url, appointment.id, "cancel"),
            reschedule_url=action_url(base_url, appointment.id, "reschedule"),
            reply_to=_reply_to(appointment.id),
        )
    )
    result = sender.send(message, from_addr=from_addr)
    return ReminderOutcome(appointment.id, True, f"reminder {result.backend}:{result.message_id}")


def sweep_due_reminders(
    session,
    sender: EmailSender,
    *,
    from_addr: str,
    base_url: str,
    within_hours: int = _DEFAULT_WINDOW_H,
    now: datetime | None = None,
) -> list[ReminderOutcome]:
    """Email a reminder for every appointment starting within ``within_hours``
    that has not been reminded, stamping ``reminder_sent_at`` on each send so it
    is never sent twice. Commits once at the end. Returns one outcome per
    appointment considered."""
    moment = now or datetime.utcnow()
    outcomes: list[ReminderOutcome] = []
    stamped = False
    for appointment in _due(session, since=moment, until=moment + timedelta(hours=within_hours)):
        outcome = _remind_one(appointment, sender, from_addr=from_addr, base_url=base_url)
        if outcome.sent:
            # Operational metadata, not a clinical amendment — a direct write,
            # not an audited chart edit (reminder_sent_at records the event itself).
            appointment.reminder_sent_at = moment
            stamped = True
        outcomes.append(outcome)
    if stamped:
        session.commit()
    logger.info("reminder sweep: %d considered, %d sent", len(outcomes), sum(o.sent for o in outcomes))
    return outcomes


def run_sweep(db_path: str | None = None) -> list[ReminderOutcome]:
    """Open a request-scoped session and run the sweep with the configured email
    backend — the entry point the Celery beat task and the ``just serve-reminders``
    recipe call. Reads From address, base URL and window from the environment."""
    from hdh.core.models import get_engine, get_session

    resolved = db_path or os.environ.get("HDH_DB_URL") or "family_medicine.db"
    # This IS the composition root for the reminder worker/CLI trigger — the
    # session is request-scoped here (mirrors agent_api._gateway_ask).
    session = get_session(get_engine(resolved))  # quality: allow(dependency-injection)
    try:
        return sweep_due_reminders(
            session,
            make_email_sender(),
            from_addr=require_email_from(),
            base_url=os.environ.get(_BASE_URL_ENV, _DEFAULT_BASE_URL),
            within_hours=int(os.environ.get(_WINDOW_ENV, _DEFAULT_WINDOW_H)),
        )
    finally:
        session.close()


# ── Celery trigger (imported lazily; the `scheduling` extra) ───────────────────


def make_celery_app():  # pragma: no cover - needs celery/redis
    """The Celery app whose beat schedule runs the sweep. Imported here (not at
    module top) so this module loads for the pure sweep without celery/redis.
    ``celery -A hdh.modules.scheduling.tasks worker --beat`` runs it."""
    from celery import Celery

    broker = os.environ.get("HDH_REDIS_URL", "redis://localhost:6379/0")
    every_s = float(os.environ.get("HDH_APPT_SWEEP_SECONDS", "300"))
    celery_app = Celery("hdh-reminders", broker=broker, backend=broker)

    @celery_app.task(name="hdh.scheduling.sweep_due_reminders")
    def _sweep_task() -> int:
        return sum(o.sent for o in run_sweep())

    celery_app.conf.beat_schedule = {
        "sweep-appointment-reminders": {
            "task": "hdh.scheduling.sweep_due_reminders",
            "schedule": every_s,
        }
    }
    return celery_app


# Celery's `-A hdh.modules.scheduling.tasks` looks for a module attribute named
# `app` (or `celery`). Build it only when celery is importable, so the pure sweep
# and the rest of the package never require the `scheduling` extra.
try:  # pragma: no cover - exercised only with the scheduling extra installed
    import celery as _celery  # noqa: F401

    app = make_celery_app()
except Exception:  # noqa: BLE001 - celery absent or misconfigured: no trigger, pure sweep still works
    app = None
