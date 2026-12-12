"""Report schedule alerts (#893), the hermetic parts: the two notification rules, the copy and
the defaults. No database."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any, cast

import pytest

from app.core.copy.base import NOTIFICATION_KIND_LABELS, NOTIFICATION_TEXT
from app.core.copy.report_schedule_alerts import REPORT_SCHEDULE_ALERTS
from app.core.copy.web_push_notifications import NOTIFICATION_PUSH_TEXT
from app.core.permissions import Permission
from app.core.record_constants import EMAIL_BY_DEFAULT, NotificationKind
from app.services.notification_rules import (
    RULES,
    RuleContext,
    report_schedule_failing,
    report_schedule_paused,
)
from app.services.report_schedule_runner import FAILURES_BEFORE_ALERT, ScheduleRunError

ADMIN, OWNER, CREATOR = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
SCHEDULE = uuid.uuid4()


class FakeRules:
    def __init__(self, managers: list[uuid.UUID]) -> None:
        self.managers = managers
        self.asked: list[Permission] = []

    async def roles_with(self, permission: Permission) -> list[Any]:
        self.asked.append(permission)
        return [SimpleNamespace(user_id=u) for u in self.managers]


def _rc(*managers: uuid.UUID) -> RuleContext:
    return cast(RuleContext, FakeRules(list(managers) or [OWNER, ADMIN]))


def _event(payload: dict[str, Any], subject_id: uuid.UUID | None = SCHEDULE) -> Any:
    return SimpleNamespace(id=uuid.uuid4(), subject_id=subject_id, payload=payload)


def _failed(**over: Any) -> dict[str, Any]:
    return {
        "run_id": str(uuid.uuid4()),
        "trigger": "schedule",
        "status": "failed",
        "error": "report_unavailable",
        "recipient_count": 0,
        "consecutive_failures": 3,
        "created_by": str(CREATOR),
        "name": "Weekly order book",
        **over,
    }


@pytest.mark.asyncio
async def test_rules_copy_and_defaults() -> None:
    # Registered on the two events.
    assert RULES["report_schedule.paused"] is report_schedule_paused
    assert RULES["report_schedule.run_failed"] is report_schedule_failing

    # Paused: only for a lost-access pause, to the managers, behind settings:manage.
    paused = await report_schedule_paused(
        _rc(), _event({"name": "Weekly", "reason": "creator_no_access"})
    )
    assert len(paused) == 1
    assert paused[0].kind is NotificationKind.REPORT_SCHEDULE_PROBLEM
    assert list(paused[0].recipients) == [OWNER, ADMIN]
    assert (paused[0].subject_type, paused[0].subject_id) == ("report_schedule", SCHEDULE)
    assert paused[0].requires is Permission.SETTINGS_MANAGE
    assert paused[0].params == {"name": "Weekly", "why": REPORT_SCHEDULE_ALERTS["paused_no_access"]}
    assert await report_schedule_paused(_rc(), _event({"name": "W", "reason": "other"})) == []
    assert await report_schedule_paused(_rc(), _event({"name": "W"})) == []
    assert await report_schedule_paused(_rc(), _event({"reason": "creator_no_access"}, None)) == []

    # Failing: exactly the third scheduled failure, the managers plus the creator.
    drafts = await report_schedule_failing(_rc(), _event(_failed()))
    assert len(drafts) == 1
    assert list(drafts[0].recipients) == [OWNER, ADMIN, CREATOR]
    assert drafts[0].requires is None
    assert drafts[0].params["name"] == "Weekly order book"
    assert drafts[0].params["why"] == (
        "Its last 3 scheduled runs failed (the report is no longer available). "
        "Check the report and its filters."
    )
    for count in (0, 1, 2, 4):
        assert (
            await report_schedule_failing(_rc(), _event(_failed(consecutive_failures=count))) == []
        )
    assert await report_schedule_failing(_rc(), _event(_failed(trigger="manual"))) == []
    assert await report_schedule_failing(_rc(), _event(_failed(error="creator_no_access"))) == []
    # The creator is also an admin: told once, order kept.
    both = await report_schedule_failing(_rc(OWNER, CREATOR), _event(_failed()))
    assert list(both[0].recipients) == [OWNER, CREATOR]
    # A creator who left (no id) leaves the managers.
    none = await report_schedule_failing(_rc(), _event(_failed(created_by=None)))
    assert list(none[0].recipients) == [OWNER, ADMIN]
    # An unknown error code falls back to the code itself.
    odd = await report_schedule_failing(_rc(), _event(_failed(error="new_code")))
    assert "(new_code)" in odd[0].params["why"]
    assert FAILURES_BEFORE_ALERT == 3

    # Copy: one label per error code, kind text and push text, email on by default.
    for code in ScheduleRunError:
        assert f"error_{code.value}" in REPORT_SCHEDULE_ALERTS
    kind = NotificationKind.REPORT_SCHEDULE_PROBLEM.value
    assert NOTIFICATION_KIND_LABELS[kind] == "Report schedules that stopped"
    assert NOTIFICATION_TEXT[kind]["title"] == "Report schedule {name} needs attention"
    assert kind in NOTIFICATION_PUSH_TEXT
    assert NotificationKind.REPORT_SCHEDULE_PROBLEM in EMAIL_BY_DEFAULT
    for text in REPORT_SCHEDULE_ALERTS.values():
        assert "agent" not in text.lower()
