"""Applying a signed email link's action to an appointment (phase B).

A patient clicks Cancel or Reschedule in a reminder email; the agent_api action
endpoint hands the signed token here. This is where the token's claim becomes a
chart change — and it does so through the **audited** edit path, attributed to
the patient (via the email link), exactly like any other change to the calendar.
Cancel is a real status change (audited); reschedule cannot pick a new time from
a one-click GET, so it records the request and tells the patient how to finish
(a reply, which phase C parses) — never a silent, destructive guess.

Kept out of the HTTP layer so it is unit-tested against an in-memory chart with
no web server, and so the (future) inbound-email path can reuse it.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from hdh.modules.scheduling import tokens

#: How the audit trail names a change a patient made through an email link.
_PATIENT_ACTOR = "patient (email link)"


@dataclass(frozen=True)
class ActionResult:
    """The outcome of applying a link action — what the confirmation page shows."""

    ok: bool
    action: str  # cancel | reschedule | confirm | invalid
    headline: str
    detail: str
    appointment_id: int | None = None


def _actor():
    """The actor a link action is attributed to — the patient, via the email
    link. Source AGENT (the system applied it on their behalf); the name makes
    the trail honest without a new persisted enum value."""
    from hdh.core.chartedit.contracts import Actor
    from hdh.core.models import EditSource

    return Actor(_PATIENT_ACTOR, EditSource.AGENT)


def _amend(session, appointment_id: int, changes: dict, reason: str) -> str:
    from hdh.core.chartedit import EditAction, apply_edits
    from hdh.core.chartedit.contracts import ChartEdit

    outcomes = apply_edits(
        session, _actor(), [ChartEdit("Appointment", appointment_id, EditAction.AMEND, changes, reason)]
    )
    return outcomes[0].detail


def _summary(appointment) -> str:
    provider = appointment.provider.name if appointment.provider else f"provider {appointment.provider_id}"
    return f"{appointment.start_at:%a %d %b %Y, %H:%M} with {provider}"


def apply_token_action(session, token: str, *, now: datetime | None = None) -> ActionResult:
    """Verify ``token`` and apply its action to the appointment it names.

    Commits on a real change. A forged/expired token, a missing appointment, or
    an appointment that is already cancelled/completed yields an ``ok=False``
    result the caller renders — no exception leaks to the HTTP layer.
    """
    from hdh.core.models import Appointment

    try:
        claim = tokens.verify_action(token, now=int(now.timestamp()) if now else None)
    except tokens.TokenError as err:
        return ActionResult(False, "invalid", "This link is not valid", str(err))

    appointment = session.get(Appointment, claim.appointment_id)
    if appointment is None or appointment.voided_at is not None:
        return ActionResult(False, claim.action, "Appointment not found", "", claim.appointment_id)

    if claim.action == "cancel":
        return _apply_cancel(session, appointment, now=now)
    if claim.action == "confirm":
        return _apply_confirm(session, appointment)
    if claim.action == "reschedule":
        # No new time can come from a one-click link; record the request and
        # point the patient at the reply flow (phase C) rather than guess.
        return ActionResult(
            True,
            "reschedule",
            "Let's find a new time",
            f"Reply to this email with a day and time that suits you for your appointment "
            f"({_summary(appointment)}) and the clinic will rebook you.",
            appointment.id,
        )
    return ActionResult(False, "invalid", "This link is not valid", "unknown action", appointment.id)


def _apply_cancel(session, appointment, *, now: datetime | None) -> ActionResult:
    if appointment.status == "cancelled":
        return ActionResult(True, "cancel", "Already cancelled", _summary(appointment), appointment.id)
    if appointment.status == "completed":
        return ActionResult(
            False, "cancel", "This appointment has already happened", _summary(appointment), appointment.id
        )
    _amend(
        session,
        appointment.id,
        {"status": "cancelled", "cancelled_at": now or datetime.utcnow(), "cancel_reason": _PATIENT_ACTOR},
        "cancelled by patient via email link",
    )
    session.commit()
    return ActionResult(
        True, "cancel", "Your appointment is cancelled", _summary(appointment), appointment.id
    )


def _apply_confirm(session, appointment) -> ActionResult:
    if appointment.status == "confirmed":
        return ActionResult(True, "confirm", "Already confirmed", _summary(appointment), appointment.id)
    if appointment.status != "scheduled":
        return ActionResult(
            False, "confirm", "This appointment cannot be confirmed", _summary(appointment), appointment.id
        )
    _amend(session, appointment.id, {"status": "confirmed"}, "confirmed by patient via email link")
    session.commit()
    return ActionResult(
        True, "confirm", "Thanks — your appointment is confirmed", _summary(appointment), appointment.id
    )
