"""Tests for inbound appointment-email replies (modules/scheduling/inbound.py).

The reply pipeline is pure up to the final audited write and the S3 fetch, so
address round-trips, MIME/SNS parsing, time extraction, intent classification and
the apply policy are all exercised on an in-memory chart with no AWS. The spine
of the design — "low-confidence → no silent action" — is asserted directly: an
ambiguous or clashing reschedule leaves the appointment untouched.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from email.message import EmailMessage as PyEmail

import pytest

from hdh.modules.scheduling import appointments as store
from hdh.modules.scheduling import inbound, tokens

_DOMAIN = "appts.clinic.example.org"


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


def _appt(session, *, start=datetime(2030, 1, 7, 9, 0), status="scheduled", provider_id=None):
    from hdh.core.models import Patient, Provider

    patient_id = session.query(Patient).first().id
    provider_id = provider_id or session.query(Provider).first().id
    appt = store.create(
        session, store.NewAppointment(patient_id, provider_id, start, start + timedelta(minutes=30))
    )
    appt.status = status
    session.commit()
    return appt


def _reply(token: str, body: str) -> inbound.ParsedReply:
    return inbound.ParsedReply(token=token, body=body, subject="Re: appointment reminder")


# ── addresses ─────────────────────────────────────────────────────────────────


def test_reply_address_round_trips_to_its_token():
    addr = inbound.reply_to_address(42, domain=_DOMAIN)
    assert addr.startswith("appt+") and addr.endswith(f"@{_DOMAIN}")
    recovered = inbound.token_from_address(addr)
    assert recovered and tokens.verify_action(recovered).appointment_id == 42


def test_token_is_found_among_recipients_and_ignores_strangers():
    addr = inbound.reply_to_address(7, domain=_DOMAIN)
    found = inbound.find_reply_token(["someone@example.com", f'"Clinic" <{addr}>'])
    assert found == inbound.token_from_address(addr)
    assert inbound.find_reply_token(["nobody@example.com"]) is None


# ── MIME parsing ──────────────────────────────────────────────────────────────


def _mime(token: str, body: str) -> bytes:
    msg = PyEmail()
    msg["From"] = "patient@example.com"
    msg["To"] = f"appt+{token}@{_DOMAIN}"
    msg["Subject"] = "Re: Reminder"
    msg.set_content(body)
    return msg.as_bytes()


def test_parse_reply_recovers_token_from_header_and_strips_quoted_history():
    token = tokens.sign_action(5, "reschedule")
    body = "Please cancel my appointment.\n\nOn Mon 06 Jan 2030, 09:00 Clinic wrote:\n> see you at 09:00\n"
    parsed = inbound.parse_reply(_mime(token, body))
    assert parsed.token == token
    assert parsed.body == "Please cancel my appointment."
    assert "09:00" not in parsed.body  # the quoted reminder time must not leak


def test_parse_reply_prefers_envelope_recipients():
    token = tokens.sign_action(9, "reschedule")
    raw = _mime("ignored-header-token", "cancel please")
    parsed = inbound.parse_reply(raw, recipients=[f"appt+{token}@{_DOMAIN}"])
    assert parsed.token == token


@pytest.mark.parametrize(
    "body,expected",
    [
        ("yes please\n> quoted", "yes please"),
        ("move it\n-----Original Message-----\nold", "move it"),
        ("keep\nFrom: clinic@x\nold", "keep"),
    ],
)
def test_strip_quoted_cuts_at_the_first_marker(body, expected):
    assert inbound.strip_quoted(body) == expected


# ── SNS + SES content ─────────────────────────────────────────────────────────


def test_parse_sns_classifies_subscription_and_notification():
    sub = inbound.parse_sns({"Type": "SubscriptionConfirmation", "SubscribeURL": "https://sns/confirm"})
    assert sub.kind == "subscription" and sub.subscribe_url == "https://sns/confirm"

    ses = {"mail": {"destination": ["appt+x@d"]}}
    note = inbound.parse_sns({"Type": "Notification", "Message": json.dumps(ses)})
    assert note.kind == "notification" and note.ses == ses

    assert inbound.parse_sns({"Type": "Nonsense"}).kind == "unknown"


def test_recipients_prefers_receipt_over_mail_destination():
    ses = {"receipt": {"recipients": ["appt+a@d"]}, "mail": {"destination": ["appt+b@d"]}}
    assert inbound.recipients_of(ses) == ["appt+a@d"]


def test_raw_email_from_inline_content_and_from_s3_seam():
    import base64

    raw = b"Subject: hi\n\nbody"
    b64 = {"content": base64.b64encode(raw).decode(), "contentEncoding": "BASE64"}
    assert inbound.raw_email_from_ses(b64) == raw

    s3 = {"receipt": {"action": {"bucketName": "mails", "objectKey": "k1"}}}
    fetched = inbound.raw_email_from_ses(
        s3, fetch_raw=lambda b, k: b"from-s3" if (b, k) == ("mails", "k1") else b""
    )
    assert fetched == b"from-s3"

    with pytest.raises(inbound.InboundError):
        inbound.raw_email_from_ses({"receipt": {"action": {}}})


# ── time extraction ───────────────────────────────────────────────────────────

_NOW = datetime(2030, 1, 7, 0, 0)  # a Monday


@pytest.mark.parametrize(
    "text,hour,weekday",
    [
        ("Can you do Tuesday at 2pm?", 14, 1),
        ("tomorrow at 14:30 works", 14, None),
        ("How about 15 Jan at 9am", 9, None),
    ],
)
def test_extract_requested_time_high_confidence(text, hour, weekday):
    req = inbound.extract_requested_time(text, now=_NOW)
    assert req.confidence == "high" and req.when is not None
    assert req.when.hour == hour and req.when > _NOW
    if weekday is not None:
        assert req.when.weekday() == weekday


@pytest.mark.parametrize(
    "text",
    ["see you on 2030-01-15", "how about 3 instead", "a bit later please"],
)
def test_extract_requested_time_is_not_high_when_underspecified(text):
    # date-only, a bare ambiguous hour, or nothing → never high confidence,
    # so the apply step refuses to auto-rebook.
    assert inbound.extract_requested_time(text, now=_NOW).confidence != "high"


# ── intent ────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "body,intent",
    [
        ("Please cancel this", "cancel"),
        ("I can't make it", "cancel"),
        ("Can we move it to Friday?", "reschedule"),
        ("reschedule please", "reschedule"),
        ("Thanks, got it", "unclear"),
    ],
)
def test_classify_intent(body, intent):
    assert inbound.classify_intent(body) == intent


# ── applying the reply ────────────────────────────────────────────────────────


def test_cancel_reply_cancels_and_audits(sched_db):
    appt = _appt(sched_db)
    token = tokens.sign_action(appt.id, "reschedule")  # reply-to token; the body decides
    out = inbound.apply_reply(sched_db, _reply(token, "Please cancel this one."))

    assert out.ok and out.action == "cancel"
    sched_db.refresh(appt)
    assert appt.status == "cancelled"
    from hdh.core.models import ChartAuditEvent

    event = (
        sched_db.query(ChartAuditEvent)
        .filter(ChartAuditEvent.entity == "Appointment", ChartAuditEvent.row_id == appt.id)
        .first()
    )
    assert event is not None and "reply" in event.actor_name


def test_reschedule_reply_rebooks_a_free_slot(sched_db):
    appt = _appt(sched_db)
    token = tokens.sign_action(appt.id, "reschedule")
    out = inbound.apply_reply(sched_db, _reply(token, "Can we reschedule to 2030-01-10 at 2pm?"), now=_NOW)
    assert out.ok and out.action == "reschedule"
    sched_db.refresh(appt)
    assert appt.start_at == datetime(2030, 1, 10, 14, 0)
    assert appt.end_at == datetime(2030, 1, 10, 14, 30) and appt.status == "scheduled"


def test_reschedule_reply_refuses_a_clashing_slot(sched_db):
    appt = _appt(sched_db)
    # another appointment already occupies the requested slot for this provider
    _appt(sched_db, start=datetime(2030, 1, 10, 14, 0), provider_id=appt.provider_id)
    token = tokens.sign_action(appt.id, "reschedule")
    out = inbound.apply_reply(sched_db, _reply(token, "Move me to 2030-01-10 at 2pm"), now=_NOW)

    assert out.ok and out.action == "review"
    sched_db.refresh(appt)
    assert appt.start_at == datetime(2030, 1, 7, 9, 0)  # unchanged — no silent rebook


def test_reschedule_reply_with_no_concrete_time_is_left_for_review(sched_db):
    appt = _appt(sched_db)
    token = tokens.sign_action(appt.id, "reschedule")
    out = inbound.apply_reply(sched_db, _reply(token, "Can we move it to sometime next week?"), now=_NOW)
    assert out.ok and out.action == "review"
    sched_db.refresh(appt)
    assert appt.start_at == datetime(2030, 1, 7, 9, 0)


def test_unclear_reply_is_acknowledged_without_change(sched_db):
    appt = _appt(sched_db)
    token = tokens.sign_action(appt.id, "reschedule")
    out = inbound.apply_reply(sched_db, _reply(token, "Thanks, see you then!"))
    assert out.ok and out.action == "review"
    sched_db.refresh(appt)
    assert appt.status == "scheduled"


def test_completed_appointment_is_not_changed_by_a_reply(sched_db):
    appt = _appt(sched_db, status="completed")
    token = tokens.sign_action(appt.id, "reschedule")
    out = inbound.apply_reply(sched_db, _reply(token, "cancel please"))
    assert out.action == "review" and "already" in out.detail.lower()
    sched_db.refresh(appt)
    assert appt.status == "completed"


def test_forged_and_missing_tokens_are_refused(sched_db):
    assert inbound.apply_reply(sched_db, _reply("not.a.token", "cancel")).action == "invalid"
    assert inbound.apply_reply(sched_db, inbound.ParsedReply(None, "cancel", "")).action == "invalid"


# ── end-to-end through the SNS handler (no S3: inline content) ─────────────────


def test_handle_inbound_applies_an_inline_notification(sched_db):
    appt = _appt(sched_db)
    token = tokens.sign_action(appt.id, "reschedule")
    ses = {
        "mail": {"destination": [f"appt+{token}@{_DOMAIN}"]},
        "content": _mime(token, "Please cancel this appointment.").decode("utf-8"),
    }
    payload = {"Type": "Notification", "Message": json.dumps(ses)}
    out = inbound.handle_inbound(sched_db, payload)

    assert out.ok and out.action == "cancel"
    sched_db.refresh(appt)
    assert appt.status == "cancelled"


def test_handle_inbound_acknowledges_a_subscription_confirmation(sched_db):
    payload = {"Type": "SubscriptionConfirmation", "SubscribeURL": "https://sns.example/confirm"}
    out = inbound.handle_inbound(sched_db, payload)
    assert out.ok and out.action == "subscription"
