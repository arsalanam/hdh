"""Tests for the email seam and message builders (modules/scheduling/email.py).

Pure message construction + backend selection — no SES, no network. The default
backend logs and sends nothing; selection and the loud From-address hint are the
config contract.
"""

from __future__ import annotations

import pytest

from hdh.modules.scheduling import email


def _ctx(**over):
    base = dict(
        to="pat@example.org",
        patient_name="Pat Jones",
        provider_name="Dr. Chen",
        when="Mon 27 Oct 2026, 09:00",
        cancel_url="https://h.example/appointments/action/CANCELTOKEN",
        reschedule_url="https://h.example/appointments/action/RESKED",
    )
    base.update(over)
    return email.ReminderContext(**base)


def test_reminder_email_carries_both_links_and_the_when():
    msg = email.build_reminder_email(_ctx())
    assert msg.to == "pat@example.org"
    assert "Mon 27 Oct 2026, 09:00" in msg.subject
    assert "Dr. Chen" in msg.text and "Pat Jones" in msg.text
    # both action links present in text and html
    assert "CANCELTOKEN" in msg.text and "CANCELTOKEN" in msg.html
    assert "RESKED" in msg.text and "RESKED" in msg.html


def test_log_sender_reports_not_delivered():
    result = email.LogEmailSender().send(email.build_reminder_email(_ctx()), from_addr="c@example.org")
    assert result.backend == "log"
    assert result.delivered is False


def test_make_email_sender_selects_by_name_and_env(monkeypatch):
    assert isinstance(email.make_email_sender("log"), email.LogEmailSender)
    assert isinstance(email.make_email_sender("null"), email.NullEmailSender)
    monkeypatch.setenv("HDH_EMAIL_BACKEND", "null")
    assert isinstance(email.make_email_sender(), email.NullEmailSender)
    monkeypatch.delenv("HDH_EMAIL_BACKEND", raising=False)
    assert isinstance(email.make_email_sender(), email.LogEmailSender)  # default


def test_unknown_backend_fails_loudly():
    with pytest.raises(email.EmailError, match="unknown email backend"):
        email.make_email_sender("carrier-pigeon")


def test_require_email_from(monkeypatch):
    monkeypatch.setenv("HDH_EMAIL_FROM", "appts@clinic.example.org")
    assert email.require_email_from() == "appts@clinic.example.org"
    monkeypatch.delenv("HDH_EMAIL_FROM", raising=False)
    with pytest.raises(email.EmailError, match="From address"):
        email.require_email_from()
