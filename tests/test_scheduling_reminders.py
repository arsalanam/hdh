"""Tests for the reminder sweep (modules/scheduling/tasks.py).

The sweep is a plain function over an injected session + email sender, so it runs
against a fresh in-memory chart with a capturing sender — no Redis, no SES, no
Celery. Covers: who is in the window, link building, the no-double-send stamp,
and the no-email skip.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from hdh.modules.scheduling import appointments as store
from hdh.modules.scheduling import tasks
from hdh.modules.scheduling.email import EmailMessage, SendResult

_NOW = datetime(2030, 1, 7, 8, 0)  # a Monday 08:00


class _CapturingSender:
    """Records every message instead of sending — the test's inbox."""

    name = "capture"

    def __init__(self):
        self.sent: list[EmailMessage] = []

    def send(self, message: EmailMessage, *, from_addr: str) -> SendResult:
        self.sent.append(message)
        return SendResult(backend=self.name, message_id=f"msg-{len(self.sent)}", delivered=True)


@pytest.fixture(autouse=True)
def _secret(monkeypatch):
    monkeypatch.setenv("HDH_APPOINTMENT_TOKEN_SECRET", "test-secret")


@pytest.fixture
def sched_db():
    from hdh.core.generators import build_dataset
    from hdh.core.models import get_engine, get_session
    from hdh.core.schema_registry import bootstrap_schema

    bootstrap_schema()
    session = get_session(get_engine(":memory:"))
    build_dataset(session, n_patients=2, years_of_history=1, verbose=False)
    yield session
    session.close()


def _ids(session):
    from hdh.core.models import Patient, Provider

    patient = session.query(Patient).first()
    patient.email = "pat@example.org"  # deterministic recipient
    session.commit()
    return patient.id, session.query(Provider).first().id


def _book(session, patient_id, provider_id, start, *, minutes=30):
    appt = store.create(
        session,
        store.NewAppointment(patient_id, provider_id, start, start + timedelta(minutes=minutes)),
    )
    session.commit()
    return appt


def _sweep(session, sender):
    return tasks.sweep_due_reminders(
        session, sender, from_addr="c@example.org", base_url="https://h.example", within_hours=24, now=_NOW
    )


def test_reminds_appointment_in_window_with_links(sched_db):
    patient_id, provider_id = _ids(sched_db)
    appt = _book(sched_db, patient_id, provider_id, _NOW + timedelta(hours=3))
    sender = _CapturingSender()

    outcomes = _sweep(sched_db, sender)

    assert [o.appointment_id for o in outcomes if o.sent] == [appt.id]
    assert len(sender.sent) == 1
    msg = sender.sent[0]
    assert msg.to == "pat@example.org"
    assert "/appointments/action/" in msg.text  # a signed link, not raw PHI
    # and the row is stamped so it won't be sent again
    sched_db.refresh(appt)
    assert appt.reminder_sent_at == _NOW


def test_outside_the_window_is_not_reminded(sched_db):
    patient_id, provider_id = _ids(sched_db)
    _book(sched_db, patient_id, provider_id, _NOW + timedelta(hours=40))  # beyond 24h
    _book(sched_db, patient_id, provider_id, _NOW - timedelta(hours=1))  # in the past
    sender = _CapturingSender()

    outcomes = _sweep(sched_db, sender)

    assert sender.sent == []
    assert all(not o.sent for o in outcomes)


def test_already_reminded_is_not_sent_twice(sched_db):
    patient_id, provider_id = _ids(sched_db)
    _book(sched_db, patient_id, provider_id, _NOW + timedelta(hours=2))
    sender = _CapturingSender()

    _sweep(sched_db, sender)
    second = _sweep(sched_db, sender)

    assert len(sender.sent) == 1  # the second sweep sends nothing
    assert second == []


def test_patient_without_email_is_skipped_not_stamped(sched_db):
    from hdh.core.models import Patient

    patient_id, provider_id = _ids(sched_db)
    sched_db.get(Patient, patient_id).email = ""  # no address on file
    sched_db.commit()
    appt = _book(sched_db, patient_id, provider_id, _NOW + timedelta(hours=2))
    sender = _CapturingSender()

    outcomes = _sweep(sched_db, sender)

    assert sender.sent == []
    assert outcomes and outcomes[0].sent is False and "no email" in outcomes[0].detail
    sched_db.refresh(appt)
    assert appt.reminder_sent_at is None  # left unstamped, so a later address still reminds


def test_cancelled_appointment_is_not_reminded(sched_db):
    patient_id, provider_id = _ids(sched_db)
    appt = _book(sched_db, patient_id, provider_id, _NOW + timedelta(hours=2))
    appt.status = "cancelled"
    sched_db.commit()
    sender = _CapturingSender()

    assert _sweep(sched_db, sender) == []
    assert sender.sent == []
