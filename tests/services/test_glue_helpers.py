"""Pure helpers of the glue work (ADR 0040-0042): activity lines, overnight window, timer backoff,
correction request copy, field feedback mirroring."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from app.core import copy
from app.core.approval_constants import FeedbackKind
from app.models.document import FieldCorrection
from app.schemas.activity import EventRead
from app.services.document_field_service import FIELD_SUBJECT, field_feedback
from app.services.maintenance_service import month_start
from app.services.operations_service import overnight_since
from app.services.timer_dispatch_service import RetryPolicy

NOW = datetime(2026, 12, 1, 9, 30, tzinfo=UTC)


@pytest.mark.parametrize(
    ("event_type", "payload", "line"),
    [
        (
            "approval.created",
            {"line": "Suggested by AI: SI reminder"},
            "Suggested by AI: SI reminder",
        ),
        ("shipment.track_changed", {"ref": "EXP-0001"}, "EXP-0001: Status changed"),
        ("shipment.created", {}, "Shipment created"),
        (
            "check_run.completed",
            {"blocking": 1, "warnings": 2},
            "Document check: 1 blocking, 2 warnings",
        ),
        ("check_run.completed", {}, "Document check"),
        ("document.uploaded", {}, "Document received"),
        ("document.version_added", {}, "New version of a document received"),
        ("something.new", {}, copy.ACTIVITY_FALLBACK),
    ],
)
def test_event_lines_come_from_copy(event_type: str, payload: dict[str, object], line: str) -> None:
    assert copy.event_line(event_type, payload) == line


def test_event_read_carries_its_display_line() -> None:
    event = EventRead.model_validate(
        {
            "id": uuid.uuid4(),
            "created_at": NOW,
            "type": "document.fields_extracted",
            "subject_type": "document",
            "subject_id": None,
            "actor_type": "ai",
            "actor_id": None,
            "payload": {"written": 12, "auto_accepted": 9},
        }
    )
    assert event.line == "Read by AI: 12 fields, 9 accepted"


def test_no_display_string_says_agent() -> None:
    lines = [*copy.all_strings(), *copy.EVENT_LINES.values()]
    assert not [s for s in lines if "agent" in s.lower().replace("inspection agency", "")]


@pytest.mark.parametrize(
    ("zone", "expected"),
    [
        ("UTC", datetime(2026, 11, 30, 18, 0, tzinfo=UTC)),
        ("Asia/Kolkata", datetime(2026, 11, 30, 12, 30, tzinfo=UTC)),
        ("Not/AZone", datetime(2026, 11, 30, 18, 0, tzinfo=UTC)),
    ],
)
def test_overnight_starts_at_six_pm_yesterday_local(zone: str, expected: datetime) -> None:
    assert overnight_since(NOW, zone) == expected


def test_timer_backoff_doubles_and_is_capped() -> None:
    policy = RetryPolicy(max_attempts=8, backoff_base_s=30, backoff_cap_s=3600)
    assert [policy.delay(n).total_seconds() for n in (1, 2, 3, 10)] == [30, 60, 120, 3600]
    assert policy.delay(0) == timedelta(seconds=30)


def test_month_start() -> None:
    assert month_start(NOW).isoformat() == "2026-12-01"


def _correction(kind: str) -> FieldCorrection:
    return FieldCorrection(
        id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        document_id=uuid.uuid4(),
        document_field_id=uuid.uuid4(),
        field_key="bank.account_number",
        row_index=None,
        kind=kind,
        previous_status="needs_review",
        previous_value="DE89 3704",
        previous_normalized="DE893704",
        new_value="DE89 3705",
        new_normalized="DE893705",
        reason="typo",
        confidence=Decimal("0.8100"),
        model="claude",
        prompt_version="v3",
        ai_run_id=None,
        actor_id=uuid.uuid4(),
    )


def test_field_feedback_mirrors_the_correction() -> None:
    c = _correction("correct")
    fb = field_feedback(c, sensitive=False)
    assert (fb.subject_type, fb.subject_id, fb.kind) == (
        FIELD_SUBJECT,
        c.document_field_id,
        FeedbackKind.FIELD_CORRECTED.value,
    )
    assert fb.field_correction_id == c.id
    assert fb.automation == "document_reading"
    assert fb.diff is not None
    assert fb.diff["new_value"] == "DE89 3705"
    assert fb.diff["confidence"] == "0.8100"


def test_sensitive_values_stay_out_of_feedback() -> None:
    fb = field_feedback(_correction("confirm"), sensitive=True)
    assert fb.kind == FeedbackKind.FIELD_CONFIRMED.value
    assert fb.diff is not None
    assert fb.diff["sensitive"] is True
    assert not {"previous_value", "new_value", "previous_normalized", "new_normalized"} & set(
        fb.diff
    )


def test_correction_copy_renders() -> None:
    body = copy.CORRECTIONS["body"].format(
        document="Bill of lading (draft)", ref="EXP-1", fix="HS code should be 5205.23", note=""
    )
    assert "EXP-1" in body
    assert "HS code should be 5205.23" in body


def test_shipment_document_events_are_local_to_the_timeline() -> None:
    from app.core.copy import base

    assert base.SHIPMENT_DOCUMENT_EVENTS["document.uploaded"] == "Document uploaded"
    assert copy.event_line("document.uploaded", {}) == "Document received"
    assert not hasattr(copy, "SHIPMENT_DOCUMENT_EVENTS")
