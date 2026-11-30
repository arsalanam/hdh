"""Tests for applying a signed link action (modules/scheduling/actions.py).

A patient's Cancel / Reschedule / Confirm link becomes an audited chart change.
Exercised against a fresh in-memory chart — the token is real (signed), the write
goes through the audited edit path, no web server involved.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from hdh.modules.scheduling import actions, tokens
from hdh.modules.scheduling import appointments as store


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


def _appt(session, *, status="scheduled"):
    from hdh.core.models import Patient, Provider

    patient_id = session.query(Patient).first().id
    provider_id = session.query(Provider).first().id
    start = datetime(2030, 1, 7, 9, 0)
    appt = store.create(
        session, store.NewAppointment(patient_id, provider_id, start, start + timedelta(minutes=30))
    )
    appt.status = status
    session.commit()
    return appt


def test_cancel_link_cancels_and_audits(sched_db):
    appt = _appt(sched_db)
    result = actions.apply_token_action(sched_db, tokens.sign_action(appt.id, "cancel"))

    assert result.ok and result.action == "cancel"
    sched_db.refresh(appt)
    assert appt.status == "cancelled" and appt.cancelled_at is not None
    # audited: an event names this appointment and the patient-link actor
    from hdh.core.models import ChartAuditEvent

    event = (
        sched_db.query(ChartAuditEvent)
        .filter(ChartAuditEvent.entity == "Appointment", ChartAuditEvent.row_id == appt.id)
        .first()
    )
    assert event is not None and "patient" in event.actor_name


def test_confirm_link_confirms(sched_db):
    appt = _appt(sched_db)
    result = actions.apply_token_action(sched_db, tokens.sign_action(appt.id, "confirm"))
    assert result.ok and result.action == "confirm"
    sched_db.refresh(appt)
    assert appt.status == "confirmed"


def test_reschedule_link_requests_without_changing_state(sched_db):
    appt = _appt(sched_db)
    result = actions.apply_token_action(sched_db, tokens.sign_action(appt.id, "reschedule"))
    assert result.ok and result.action == "reschedule"
    sched_db.refresh(appt)
    assert appt.status == "scheduled"  # a GET link never silently rebooks


def test_cancelling_an_already_cancelled_appointment_is_idempotent(sched_db):
    appt = _appt(sched_db, status="cancelled")
    result = actions.apply_token_action(sched_db, tokens.sign_action(appt.id, "cancel"))
    assert result.ok and "cancel" in result.headline.lower()


def test_cannot_cancel_a_completed_appointment(sched_db):
    appt = _appt(sched_db, status="completed")
    result = actions.apply_token_action(sched_db, tokens.sign_action(appt.id, "cancel"))
    assert result.ok is False


def test_forged_token_is_refused(sched_db):
    result = actions.apply_token_action(sched_db, "not.a.valid.token")
    assert result.ok is False and result.action == "invalid"


def test_missing_appointment_is_reported(sched_db):
    result = actions.apply_token_action(sched_db, tokens.sign_action(99999, "cancel"))
    assert result.ok is False and "not found" in result.headline.lower()
