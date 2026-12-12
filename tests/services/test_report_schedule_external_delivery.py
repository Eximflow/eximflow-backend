"""Hermetic parts of the outside-recipient report email (#891): the kind test, the payload parsing
and the idempotency key format. All data is synthetic."""

from __future__ import annotations

import hashlib
import uuid
from typing import Any

import pytest

from app.core.copy import OUTBOX_ERRORS, OUTBOX_KIND_LABELS
from app.core.record_constants import NOTIFICATION_EMAIL_KIND, REPORT_SCHEDULE_EXTERNAL_EMAIL_KIND
from app.models.outbox import OutboxItem
from app.services.report_schedule_external_delivery import (
    ExternalReportEmail,
    MalformedReportEmailError,
    idempotency_key,
    is_external_report_email,
    parsed,
)

RUN = uuid.UUID("01900000-0000-7000-8000-0000000000a1")
DOC = uuid.UUID("01900000-0000-7000-8000-0000000000d1")


def payload(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "to": "rm@bank.example",
        "subject": "Weekly order book",
        "body_text": "Please find this week's order book attached.",
        "summary": "Weekly order book to rm@bank.example",
        "document_id": str(DOC),
        "fingerprint": "9c1e" * 16,
    }
    base.update(overrides)
    return {k: v for k, v in base.items() if v is not None}


def item(kind: Any = REPORT_SCHEDULE_EXTERNAL_EMAIL_KIND, **overrides: Any) -> OutboxItem:
    return OutboxItem(kind=kind, payload=payload(**overrides), subject_id=RUN)


def test_kind_payload_and_key() -> None:
    # Only the new kind matches.
    assert is_external_report_email(item())
    for other in (NOTIFICATION_EMAIL_KIND, "message.send", "report_schedule.email", ""):
        assert not is_external_report_email(item(kind=other))

    assert parsed(item()) == ExternalReportEmail(
        to="rm@bank.example",
        subject="Weekly order book",
        body_text="Please find this week's order book attached.",
        summary="Weekly order book to rm@bank.example",
        document_id=DOC,
        fingerprint="9c1e" * 16,
    )
    # Every field is required, a string, not blank; the document id is a UUID.
    for field in ("to", "subject", "body_text", "summary", "document_id", "fingerprint"):
        with pytest.raises(MalformedReportEmailError):
            parsed(item(**{field: None}))
        with pytest.raises(MalformedReportEmailError):
            parsed(item(**{field: "  "}))
        with pytest.raises(MalformedReportEmailError):
            parsed(item(**{field: 42}))
    with pytest.raises(MalformedReportEmailError):
        parsed(item(document_id="not-a-uuid"))
    with pytest.raises(MalformedReportEmailError):
        parsed(OutboxItem(kind=REPORT_SCHEDULE_EXTERNAL_EMAIL_KIND, payload=["rm@bank.example"]))

    # The key: stable, one per run and address (case-insensitive), the address never in clear.
    key = idempotency_key(RUN, "rm@bank.example")
    digest = hashlib.sha256(b"rm@bank.example").hexdigest()[:16]
    assert key == f"report_schedule_external:{RUN}:{digest}"
    assert idempotency_key(RUN, "RM@Bank.example") == key
    assert idempotency_key(RUN, "ops@bank.example") != key
    assert idempotency_key(uuid.uuid4(), "rm@bank.example") != key
    assert "rm@bank.example" not in key
    assert "bank" not in key

    # Copy for the kind and the two new refusal codes.
    assert OUTBOX_KIND_LABELS[REPORT_SCHEDULE_EXTERNAL_EMAIL_KIND] == (
        "Scheduled report to an outside address"
    )
    assert "paused" in OUTBOX_ERRORS["report_schedule_changed"]
    assert "incomplete" in OUTBOX_ERRORS["report_email_malformed"]
    for code in ("report_schedule_changed", "report_email_malformed"):
        assert "agent" not in OUTBOX_ERRORS[code].lower()
