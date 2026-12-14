"""Report schedule alerts and file clean-up (#893, ADR 0393 "Alerts and clean-up") on the real
database: a schedule paused for lost access or failing three scheduled runs in a row tells the
workspace's managers (and the creator), and each stored run file is deleted 30 days later by a
timer whose subject is the run. All data is synthetic."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from typing import Any

import httpx
import pytest

from app.clients.storage.fake import FakeStorage
from app.core import clock
from app.core.constants import Role
from app.db.session import tenant_session
from app.models.report_schedule import ReportScheduleRun
from app.repositories.reliability import TimerRepository
from tests.integration.conftest import Workspace
from tests.integration.reports.support import book_data, ok
from tests.integration.reports.test_report_schedule_runs import (
    NEXT,
    NOW,
    SLOT,
    events,
    execute,
    fire,
    frozen,
    make,
    pending,
    runs,
    system,
    timer_storage,
)
from tests.integration.reports.test_report_schedules_api import URL, sql, user_id

pytestmark = pytest.mark.asyncio
__all__ = ["frozen", "timer_storage"]

NOTES = "/api/v1/notifications"
EXPIRE = "report_schedule.file_expire"


async def mine(client: httpx.AsyncClient, headers: dict[str, str]) -> list[dict[str, Any]]:
    """The member's `report_schedule_problem` notifications."""
    items = (await ok(await client.get(NOTES, headers=headers)))["items"]
    return [n for n in items if n["kind"] == "report_schedule_problem"]


async def emails_for(ws: Workspace) -> list[Any]:
    return list(
        await sql(
            ws,
            "SELECT payload FROM outbox WHERE kind = 'notification.email'"
            " AND subject_type = 'notification'",
        )
    )


async def break_report(ws: Workspace, sid: str) -> None:
    """The schedule's report key no longer exists: every run fails with `report_unavailable`."""
    await execute(
        ws,
        "UPDATE report_schedules SET target = CAST(:t AS jsonb) WHERE id = :s",
        t='{"kind": "report", "report_key": "gone-report"}',
        s=sid,
    )


async def failures(ws: Workspace, sid: str) -> list[Any]:
    return [p["consecutive_failures"] for t, p in await events(ws, sid) if t.endswith("run_failed")]


async def add_expire(ws: Workspace, key: str, due: datetime) -> None:
    async with tenant_session(system(ws), ws.sessions) as s:
        await TimerRepository(s).schedule(
            tenant_id=ws.tenant_id,
            kind=EXPIRE,
            subject_type="report_schedule_run",
            subject_id=uuid.uuid4(),
            due_at=due,
            payload={"storage_key": key},
        )


async def test_ac1_paused_for_lost_access_tells_admins(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    owner = ws.headers()
    await book_data(client, ws)
    admin = await ws.add_member(Role.ADMIN)
    sales = await ws.add_member(Role.SALES)
    ops = await ws.add_member(Role.OPERATIONS)
    recipient = {"user_id": await user_id(ws, sales)}
    gone = await make(client, ops, [recipient], name="Ops book")
    await execute(
        ws,
        "UPDATE memberships SET status = 'disabled' WHERE user_id = :u",
        u=await user_id(ws, ops),
    )
    await fire(ws, SLOT)

    for who in (owner, admin):
        [n] = await mine(client, who)
        assert n["title"] == "Report schedule Ops book needs attention"
        assert (n["subject_type"], n["subject_id"]) == ("report_schedule", gone["id"])
        assert "paused because the person who created it can no longer see the report" in n["body"]
    # Not a settings manager: told nothing.
    assert await mine(client, sales) == []
    # The run's own `run_failed` (creator_no_access) adds no second notice, and email is queued.
    assert len(await mine(client, owner)) == 1
    assert len(await emails_for(ws)) == 2
    assert await failures(ws, gone["id"]) == [0]

    # A person pausing by hand tells nobody.
    hand = await make(client, sales, [recipient], name="By hand")
    await ok(await client.post(f"{URL}/{hand['id']}/pause", headers={**sales, "If-Match": 'W/"1"'}))
    assert len(await mine(client, owner)) == 1
    assert len(await emails_for(ws)) == 2


async def test_ac2_third_failure_in_a_row_tells_once(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    owner = ws.headers()
    await book_data(client, ws)
    admin = await ws.add_member(Role.ADMIN)
    creator = await ws.add_member(Role.SALES)
    other = await ws.add_member(Role.OPERATIONS)
    made = await make(client, creator, [{"user_id": await user_id(ws, other)}], name="Weekly")
    sid = made["id"]
    await break_report(ws, sid)

    await fire(ws, SLOT)
    await fire(ws, NEXT)
    for who in (owner, admin, creator):
        assert await mine(client, who) == []
    day3 = NEXT + timedelta(days=1)
    await fire(ws, day3)
    assert await failures(ws, sid) == [1, 2, 3]
    for who in (owner, admin, creator):
        [n] = await mine(client, who)
        assert n["title"] == "Report schedule Weekly needs attention"
        assert n["body"] == (
            "Its last 3 scheduled runs failed (the report is no longer available). "
            "Check the report and its filters."
        )
    assert await mine(client, other) == []
    assert len(await emails_for(ws)) == 3

    # The 4th failure notifies nobody.
    await fire(ws, day3 + timedelta(days=1))
    assert await failures(ws, sid) == [1, 2, 3, 4]
    assert len(await mine(client, owner)) == 1

    # A manual failure counts 0 and notifies nobody.
    await ok(await client.post(f"{URL}/{sid}/send-now", headers=creator), 202)
    assert (await failures(ws, sid))[-1] == 0
    assert len(await mine(client, creator)) == 1

    # A success resets the count: success, then two failures, nobody told again.
    await execute(
        ws,
        "UPDATE report_schedules SET target = CAST(:t AS jsonb) WHERE id = :s",
        t='{"kind": "report", "report_key": "order-book"}',
        s=sid,
    )
    day5 = day3 + timedelta(days=2)
    await fire(ws, day5)
    assert (await runs(ws, sid))[-1]["status"] == "sent"
    await break_report(ws, sid)
    await fire(ws, day5 + timedelta(days=1))
    await fire(ws, day5 + timedelta(days=2))
    assert (await failures(ws, sid))[-2:] == [1, 2]
    for who in (owner, admin, creator):
        assert len(await mine(client, who)) == 1

    # `run_sent` keeps its payload.
    sent = [p for t, p in await events(ws, sid) if t == "report_schedule.run_sent"]
    assert set(sent[0]) == {"run_id", "trigger", "status", "error", "recipient_count"}


async def _expire_timers(ws: Workspace) -> list[Any]:
    return list(
        await sql(
            ws,
            "SELECT subject_type, subject_id, due_at, payload, dedupe_key, status FROM timers"
            " WHERE kind = :k ORDER BY due_at",
            k=EXPIRE,
        )
    )


async def test_ac3_run_files_expire_after_30_days(
    client: httpx.AsyncClient, ws: Workspace, storage: FakeStorage
) -> None:
    owner = ws.headers()
    await book_data(client, ws)
    member = {"user_id": await user_id(ws, await ws.add_member(Role.SALES))}
    made = await make(client, owner, [member])
    sid = made["id"]
    await fire(ws, SLOT)
    [run] = await runs(ws, sid)
    key = f"report-schedules/{run['id']}.xlsx"
    due = SLOT + timedelta(days=30)
    [(subject_type, subject_id, due_at, payload, dedupe, status)] = await _expire_timers(ws)
    assert (subject_type, subject_id, due_at) == ("report_schedule_run", run["id"], due)
    assert payload == {"storage_key": key}
    assert (dedupe, status) == (f"{EXPIRE}:{run['id']}", "pending")

    # Edit, pause and archive keep the clean-up pending.
    headers = {**owner, "If-Match": 'W/"1"'}
    edited = await ok(await client.patch(f"{URL}/{sid}", json={"name": "Renamed"}, headers=headers))
    version = edited["version"]
    paused = await ok(
        await client.post(f"{URL}/{sid}/pause", headers={**owner, "If-Match": f'W/"{version}"'})
    )
    archived = await client.delete(
        f"{URL}/{sid}", headers={**owner, "If-Match": f'W/"{paused["version"]}"'}
    )
    assert archived.status_code == 204
    assert [t[5] for t in await _expire_timers(ws)] == ["pending"]
    assert await pending(ws, sid) == []

    # Not yet due: the file stays. Due: it goes, the run row stays.
    await fire(ws, due - timedelta(minutes=1))
    assert await storage.get(system(ws), key)
    before = await runs(ws, sid)
    await fire(ws, due)
    assert key not in await storage.list_keys(system(ws), "report-schedules/")
    assert await runs(ws, sid) == before
    # Re-delivered: harmless.
    await execute(ws, "UPDATE timers SET status = 'pending' WHERE kind = :k", k=EXPIRE)
    await fire(ws)
    assert key not in await storage.list_keys(system(ws), "report-schedules/")

    # A key outside report-schedules/ deletes nothing.
    other = "exports/keep-me.csv"
    await storage.put(system(ws), other, b"x", "text/csv")
    await add_expire(ws, "exports/keep-me.csv", clock.now())
    await fire(ws)
    assert await storage.get(system(ws), other) == b"x"


async def test_ac6_tenant_isolation(
    client: httpx.AsyncClient, ws: Workspace, other_ws: Workspace, storage: FakeStorage
) -> None:
    await book_data(client, ws)
    admin_b = await other_ws.add_member(Role.ADMIN)
    creator = await ws.add_member(Role.SALES)
    made = await make(client, creator, [{"user_id": await user_id(ws, creator)}], name="A only")
    await fire(ws, SLOT)
    [run] = await runs(ws, made["id"])
    key = f"report-schedules/{run['id']}.xlsx"
    await break_report(ws, made["id"])
    await fire(ws, NEXT)
    await fire(ws, NEXT + timedelta(days=1))
    await fire(ws, NEXT + timedelta(days=2))
    assert len(await mine(client, ws.headers())) == 1
    assert await mine(client, other_ws.headers()) == []
    assert await mine(client, admin_b) == []
    assert await emails_for(other_ws) == []

    # Tenant B's clean-up timer for the same key deletes none of tenant A's file.
    await add_expire(other_ws, key, NOW)
    await fire(other_ws)
    assert await storage.get(system(ws), key)


async def test_ac3_skipped_empty_run_arms_no_timer(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    member = {"user_id": await user_id(ws, await ws.add_member(Role.SALES))}
    made = await make(client, ws.headers(), [member], skip_if_empty=True)
    await fire(ws, SLOT)
    [run] = await runs(ws, made["id"])
    assert run["status"] == "skipped_empty"
    assert await _expire_timers(ws) == []


async def past_runs(ws: Workspace, sid: str, *errors: str) -> None:
    """Earlier scheduled runs, oldest first, all failed with the given error codes."""
    async with tenant_session(system(ws), ws.sessions) as s:
        for number, error in enumerate(errors):
            s.add(
                ReportScheduleRun(
                    tenant_id=ws.tenant_id,
                    schedule_id=uuid.UUID(sid),
                    ran_at=NOW - timedelta(hours=len(errors) - number),
                    status="failed",
                    recipient_count=0,
                    trigger="schedule",
                    error=error,
                )
            )
        await s.flush()


async def test_ac2_lost_access_then_resume_counts_two_without_alert(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    creator = await ws.add_member(Role.SALES)
    sid = (await make(client, creator, [{"user_id": await user_id(ws, creator)}]))["id"]
    # Failed for lost access, then resumed: two failures count 1, 2 and nobody is told.
    await past_runs(ws, sid, "creator_no_access")
    await break_report(ws, sid)
    await fire(ws, SLOT)
    await fire(ws, NEXT)
    assert await failures(ws, sid) == [1, 2]
    assert await mine(client, ws.headers()) == []


async def test_ac2_failures_before_a_lost_access_pause_do_not_count(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    creator = await ws.add_member(Role.SALES)
    sid = (await make(client, creator, [{"user_id": await user_id(ws, creator)}], name="Two"))["id"]
    # Three failures, a pause for lost access, a resume: the next three count 1, 2, 3 and the
    # third tells once.
    bad = "report_unavailable"
    await past_runs(ws, sid, bad, bad, bad, "creator_no_access")
    await break_report(ws, sid)
    await fire(ws, SLOT)
    await fire(ws, NEXT)
    assert await mine(client, ws.headers()) == []
    await fire(ws, NEXT + timedelta(days=1))
    assert await failures(ws, sid) == [1, 2, 3]
    [n] = await mine(client, ws.headers())
    assert n["title"] == "Report schedule Two needs attention"
