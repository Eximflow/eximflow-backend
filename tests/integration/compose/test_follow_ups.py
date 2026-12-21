"""Follow-ups (BUILD_PROMPT §8.7, ADR 0054) with a frozen clock: the escalation ladder on a cut-off,
quiet hours in the recipient's zone, contact and channel choice, approval routing (including
"act, then tell me" with the undo window), snooze/stop, resolution and permissions."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import text

from app.clients.messaging.fake import FakeMessagingSender
from app.clients.ratelimit.fake import MemoryRateLimiter
from app.core import clock
from app.core.constants import ActorType, Role
from app.core.tenancy import TenantContext
from app.db.session import tenant_session
from app.repositories.unit_of_work import UnitOfWork
from app.services.approval_service import ApprovalService
from app.services.follow_up_service import FollowUpService
from app.services.followups.memory import MemoryFact, StaticMemoryFacts
from app.services.outbox_dispatcher import OutboxDispatcher
from app.services.timer_dispatch_service import TimerDispatchService
from tests.integration.autonomy.evidence import seed_gate_evidence
from tests.integration.compose.support import FOLLOW_UPS, World, get, world
from tests.integration.conftest import Workspace

# 08:00 UTC = 13:30 in Mumbai (the forwarder's zone): working hours.
SI_AT = datetime(2031, 3, 8, 8, 0, tzinfo=UTC)
ETD = datetime(2031, 3, 12, 8, 0, tzinfo=UTC)


def sys_ctx(ws: Workspace) -> TenantContext:
    return TenantContext(tenant_id=ws.tenant_id, actor_type=ActorType.SYSTEM)


async def fire(ws: Workspace, at: datetime) -> None:
    with clock.frozen_at(at):
        report = await TimerDispatchService(ws.sessions).fire_due(sys_ctx(ws), now=at)
    assert report.failed == 0, report


async def rows(ws: Workspace, sql: str, **params: Any) -> list[tuple[Any, ...]]:
    async with tenant_session(sys_ctx(ws), ws.sessions) as s:
        return [tuple(r) for r in await s.execute(text(sql), params)]


async def cutoff_chase(client: httpx.AsyncClient, ws: Workspace) -> dict[str, Any]:
    page = await get(client, ws, f"{FOLLOW_UPS}?kind=cutoff")
    [row] = [f for f in page["items"] if f["item"] == "SI"]
    return await get(client, ws, f"{FOLLOW_UPS}/{row['id']}")


async def approvals_for(ws: Workspace, follow_up_id: str) -> list[tuple[Any, ...]]:
    return await rows(
        ws,
        "SELECT action_type, channel, route, risk_flags, payload->>'body', recipient_contact_ids,"
        " reasoning->>'reasoning', status, id FROM approvals"
        " WHERE subject_type = 'follow_up' AND subject_id = :id ORDER BY created_at",
        id=follow_up_id,
    )


async def _world(client: httpx.AsyncClient, ws: Workspace, **kw: Any) -> World:
    return await world(client, ws, owner_id=ws.owner_id, etd=ETD, si_cutoff=kw.pop("si", SI_AT))


async def test_cutoff_chase_climbs_the_escalation_ladder(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    w = await _world(client, ws)
    await fire(ws, SI_AT - timedelta(hours=48))
    chase = await cutoff_chase(client, ws)
    assert chase["party_id"] == w.forwarder
    assert chase["steps_taken"] == 1
    assert chase["next_step"] == "firmer"
    assert chase["next_step_label"] == "Send a firmer reminder"
    assert chase["due_at"].startswith("2031-03-08T08:00")
    [first] = await approvals_for(ws, chase["id"])
    action, channel, route, flags, body, contacts, reasoning, status, _ = first
    assert (action, channel, route, status) == (
        "send_reminder",
        "email",
        "require_approval",
        "pending",
    )
    assert contacts == [uuid.UUID(w.contacts["anna"])]  # the primary contact
    assert "first_contact" in flags
    assert body.startswith("Dear Anna,")
    assert w.shipment["ref"] in body
    assert "Could you please send it" in body  # neutral tone to a forwarder
    assert "Anna is the main contact" in reasoning
    [step] = chase["steps"]
    assert (step["step"], step["outcome"], step["tone"], step["language"]) == (
        "reminder",
        "drafted",
        "neutral",
        "en",
    )

    await fire(ws, SI_AT - timedelta(hours=24))
    chase = await cutoff_chase(client, ws)
    assert chase["steps_taken"] == 2
    second = (await approvals_for(ws, chase["id"]))[1]
    assert "on schedule" in second[4]  # firm
    assert chase["steps"][1]["tone"] == "firm"

    await fire(ws, SI_AT - timedelta(hours=6))
    chase = await cutoff_chase(client, ws)
    assert chase["steps"][2]["outcome"] == "owner_notified"
    assert chase["next_step"] == "suggest_call"
    tasks = await rows(
        ws,
        "SELECT title, assignee_user_id, source FROM tasks WHERE subject_type = 'follow_up'"
        " AND subject_id = :id ORDER BY created_at",
        id=chase["id"],
    )
    assert tasks == [(f"Chase {chase['title']}", ws.owner_id, "ai")]
    next_at = datetime.fromisoformat(chase["next_due_at"])
    assert next_at == SI_AT - timedelta(hours=3)  # halfway to the cut-off

    await fire(ws, next_at)
    chase = await cutoff_chase(client, ws)
    assert chase["steps"][3]["outcome"] == "call_suggested"
    assert chase["next_step"] is None
    assert chase["steps_taken"] == 4
    tasks = await rows(
        ws, "SELECT title FROM tasks WHERE subject_id = :id ORDER BY created_at", id=chase["id"]
    )
    # Calls go to a contact with a phone (Ravi has WhatsApp; Anna only email).
    assert tasks[-1][0] == f"Call Ravi about {chase['title']}"
    assert chase["title"] == f"SI cut-off for {w.shipment['ref']}"
    # Firing again changes nothing: one step per trigger, never twice.
    await fire(ws, next_at + timedelta(minutes=5))
    assert len((await cutoff_chase(client, ws))["steps"]) == 4
    assert len(await approvals_for(ws, chase["id"])) == 2


async def test_quiet_hours_defer_to_the_recipients_morning(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    # T-48 h falls at 23:30 in Mumbai: the reminder waits until 08:00 there.
    si = datetime(2031, 3, 8, 18, 0, tzinfo=UTC)
    await _world(client, ws, si=si)
    night = si - timedelta(hours=48)
    await fire(ws, night)
    chase = await cutoff_chase(client, ws)
    [step] = chase["steps"]
    assert step["outcome"] == "deferred"
    morning = datetime(2031, 3, 7, 2, 30, tzinfo=UTC)  # 08:00 IST
    assert datetime.fromisoformat(step["deferred_until"]) == morning
    assert chase["steps_taken"] == 0
    assert await approvals_for(ws, chase["id"]) == []
    await fire(ws, morning)
    chase = await cutoff_chase(client, ws)
    assert chase["steps_taken"] == 1
    assert chase["steps"][1]["outcome"] == "drafted"


async def _service(
    ws: Workspace, s: Any, facts: StaticMemoryFacts | None = None
) -> FollowUpService:
    uow = UnitOfWork(s)
    ctx = sys_ctx(ws)
    return FollowUpService(ctx, uow.follow_ups, ApprovalService(ctx, uow.approvals), memory=facts)


async def test_a_deadline_inside_quiet_hours_is_drafted_for_a_person(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    w = await _world(client, ws)
    night = datetime(2031, 3, 1, 19, 0, tzinfo=UTC)  # 00:30 IST
    with clock.frozen_at(night - timedelta(days=1)):
        async with tenant_session(sys_ctx(ws), ws.sessions) as s:
            row = await (await _service(ws, s)).open_commitment(
                key=f"coa:{w.shipment['id']}",
                item="Certificate of analysis",
                party_id=uuid.UUID(w.forwarder),
                due_at=night,
                shipment_id=uuid.UUID(w.shipment["id"]),
            )
    await fire(ws, night)
    [approval] = await approvals_for(ws, str(row.id))
    assert "quiet_hours" in approval[3]
    assert approval[2] == "require_approval"
    assert "Certificate of analysis" in approval[4]


@pytest.mark.usefixtures("whatsapp_feature_enabled")
async def test_confirmed_memory_picks_contact_and_channel(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    w = await _world(client, ws)
    ravi = uuid.UUID(w.contacts["ravi"])
    facts = StaticMemoryFacts(
        {
            uuid.UUID(w.forwarder): [
                MemoryFact("preferred_contact", str(ravi), "Ravi handles our bookings", True),
                MemoryFact(
                    "preferred_channel", "whatsapp", "Ravi answers faster on WhatsApp", True, ravi
                ),
                MemoryFact("language", "es", "Writes in Spanish (unconfirmed)", False),
            ]
        }
    )
    noon = datetime(2031, 3, 2, 8, 0, tzinfo=UTC)
    with clock.frozen_at(noon):
        async with tenant_session(sys_ctx(ws), ws.sessions) as s:
            service = await _service(ws, s, facts)
            row = await service.open_commitment(
                key="memory-test", item="BL draft", party_id=uuid.UUID(w.forwarder), due_at=noon
            )
            state = await service.run_step(row.id)
    assert state.choice is not None
    assert (state.choice.contact.id, state.choice.channel.value, state.choice.language) == (
        ravi,
        "whatsapp",
        "en",  # the unconfirmed Spanish fact is ignored
    )
    [approval] = await approvals_for(ws, str(row.id))
    assert approval[1] == "whatsapp"
    assert approval[5] == [ravi]
    assert "Ravi answers faster on WhatsApp (confirmed)" in approval[6]


async def test_act_then_tell_runs_with_the_undo_window(
    client: httpx.AsyncClient, ws: Workspace, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    await _world(client, ws)
    await fire(ws, SI_AT - timedelta(hours=48))
    chase = await cutoff_chase(client, ws)
    [first] = await approvals_for(ws, chase["id"])
    # A person approves the first reminder (first contact is never automatic); it is sent.
    r = await client.post(f"/api/v1/approvals/{first[8]}/approve", json={}, headers=ws.headers())
    assert r.status_code == 200, r.text
    sent = await OutboxDispatcher.on_sessions(
        ws.sessions, FakeMessagingSender(), MemoryRateLimiter()
    ).dispatch_tenant(ws.tenant_id)
    assert sent.sent == 1
    # The owner allows routine reminders to forwarders to run on their own: refused until the
    # autonomy gate is met on this workspace's evidence (ADR 0213), then allowed.
    policy = {
        "action_type": "send_reminder",
        "recipient_class": "regular_forwarder",
        "level": "act_then_tell",
    }
    url = "/api/v1/automations/follow_ups/policy"
    r = await client.put(url, json=policy, headers=ws.headers())
    assert r.status_code == 409, r.text
    assert r.json()["details"]["code"] == "autonomy_gate_not_met"
    await seed_gate_evidence(ws, monkeypatch, tmp_path)
    r = await client.put(url, json=policy, headers=ws.headers())
    assert r.status_code == 200, r.text
    at = SI_AT - timedelta(hours=24)
    await fire(ws, at)
    second = (await approvals_for(ws, chase["id"]))[1]
    assert second[2] == "auto_with_undo"
    assert second[7] == "approved"
    [(item_id, not_before)] = await rows(
        ws, "SELECT id, not_before FROM outbox WHERE approval_id = :a", a=second[8]
    )
    assert not_before == at + timedelta(seconds=30)
    with clock.frozen_at(at + timedelta(seconds=10)):
        r = await client.post(f"/api/v1/outbox/{item_id}/undo", headers=ws.headers())
    assert r.status_code == 200, r.text
    assert r.json()["approval_status"] == "cancelled"


async def test_snooze_and_stop(client: httpx.AsyncClient, ws: Workspace) -> None:
    await _world(client, ws)
    await fire(ws, SI_AT - timedelta(hours=48))
    chase = await cutoff_chase(client, ws)
    url = f"{FOLLOW_UPS}/{chase['id']}"
    viewer = await ws.add_member(Role.VIEWER)
    assert (
        await client.post(f"{url}/stop", json={"reason": "x"}, headers=viewer)
    ).status_code == 403
    assert (await client.get(url, headers=viewer)).status_code == 200

    r = await client.post(f"{url}/snooze", json={"hours": 0}, headers=ws.headers())
    assert r.status_code == 422
    r = await client.post(
        f"{url}/snooze", json={"hours": 2, "until": "2031-03-07T00:00:00Z"}, headers=ws.headers()
    )
    assert r.status_code == 422
    r = await client.post(
        f"{url}/snooze", json={"hours": 2}, headers={**ws.headers(), "If-Match": 'W/"99"'}
    )
    assert r.status_code == 412
    r = await client.post(f"{url}/snooze", json={"hours": 24 * 90}, headers=ws.headers())
    assert r.status_code == 400
    r = await client.post(f"{url}/snooze", json={"hours": 2}, headers=ws.headers())
    assert r.status_code == 200, r.text
    snoozed = r.json()
    assert snoozed["status"] == "snoozed"
    assert snoozed["status_label"] == "Snoozed"
    assert r.headers["ETag"] == f'W/"{snoozed["version"]}"'

    r = await client.post(
        f"{url}/stop",
        json={"reason": "Forwarder confirmed by phone"},
        headers={**ws.headers(), "If-Match": r.headers["ETag"]},
    )
    assert r.status_code == 200
    assert r.json()["status"] == "stopped"
    assert r.json()["next_step"] is None
    pending = await rows(
        ws,
        "SELECT count(*) FROM timers WHERE subject_id = :id AND status = 'pending'",
        id=chase["id"],
    )
    assert pending == [(0,)]
    again = await client.post(f"{url}/stop", json={"reason": "again"}, headers=ws.headers())
    assert again.status_code == 409
    open_ids = [f["id"] for f in (await get(client, ws, FOLLOW_UPS))["items"]]
    assert chase["id"] not in open_ids
    stopped = await get(client, ws, f"{FOLLOW_UPS}?status=stopped")
    assert [f["id"] for f in stopped["items"]] == [chase["id"]]
    assert (
        await client.get(f"{FOLLOW_UPS}/{uuid.uuid4()}", headers=ws.headers())
    ).status_code == 404


async def test_a_done_cutoff_resolves_its_chase(client: httpx.AsyncClient, ws: Workspace) -> None:
    w = await _world(client, ws)
    await fire(ws, SI_AT - timedelta(hours=48))
    chase = await cutoff_chase(client, ws)
    with clock.frozen_at(SI_AT - timedelta(hours=30)):
        r = await client.post(
            f"/api/v1/shipments/{w.shipment['id']}/milestones",
            json={"code": "SI_SUBMITTED", "actual_at": (SI_AT - timedelta(hours=40)).isoformat()},
            headers=ws.headers(),
        )
    assert r.status_code == 200, r.text
    async with tenant_session(sys_ctx(ws), ws.sessions) as s:
        with clock.frozen_at(SI_AT - timedelta(hours=30)):
            await (await _service(ws, s)).scan_missing_documents(uuid.UUID(w.shipment["id"]))
    done = await get(client, ws, f"{FOLLOW_UPS}/{chase['id']}")
    assert done["status"] == "resolved"
    assert done["resolved_at"] is not None
    # The chase can't be snoozed once resolved.
    r = await client.post(
        f"{FOLLOW_UPS}/{chase['id']}/snooze", json={"hours": 2}, headers=ws.headers()
    )
    assert r.status_code == 409


async def test_follow_ups_are_isolated_between_workspaces(
    client: httpx.AsyncClient, ws: Workspace, other_ws: Workspace
) -> None:
    await _world(client, ws)
    await fire(ws, SI_AT - timedelta(hours=48))
    chase = await cutoff_chase(client, ws)
    assert (
        await client.get(f"{FOLLOW_UPS}/{chase['id']}", headers=other_ws.headers())
    ).status_code == 404
    assert (await get(client, other_ws, FOLLOW_UPS))["items"] == []


async def test_missing_required_documents_are_chased_from_the_rule_packs(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    w = await _world(client, ws)
    await fire(ws, SI_AT - timedelta(hours=48))
    page = await get(client, ws, f"{FOLLOW_UPS}?kind=missing_document")
    items = {f["item"]: f for f in page["items"]}
    # The starter packs require an ENS from the carrier (the booking's forwarder here) and a
    # REACH confirmation from the buyer, both due by the booking stage.
    ens = next(f for name, f in items.items() if "ENS" in name or "Entry" in name)
    assert ens["party_id"] == w.forwarder
    ens_detail = await get(client, ws, f"{FOLLOW_UPS}/{ens['id']}")
    assert ens_detail["steps"][0]["outcome"] == "drafted"
    reach = next(f for f in items.values() if f["party_id"] == w.customer)
    reach_detail = await get(client, ws, f"{FOLLOW_UPS}/{reach['id']}")
    # The buyer has no contacts in master data: the owner is told instead of anyone written to.
    assert reach_detail["steps"][0]["outcome"] == "no_recipient"
    assert reach_detail["next_step"] == "suggest_call"
    # Documents we produce ourselves (CI, PL, SI, VGM) are never chased.
    assert not any(name in ("Commercial invoice", "Packing list") for name in items)
    # The daily scan is scheduled.
    scans = await rows(
        ws,
        "SELECT kind FROM timers WHERE subject_id = :id AND kind = 'follow_up.missing_documents'",
        id=uuid.UUID(w.shipment["id"]),
    )
    assert scans == [("follow_up.missing_documents",)]
