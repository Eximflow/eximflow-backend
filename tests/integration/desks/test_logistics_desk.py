"""The Logistics desk on the real stack (#81; ADR 0456 "Logistics desk (#81)").

The desk is registered as this deployment's only desk; its selector is scripted (no real model).
Proposals go through `ApprovalService.propose`, so a workspace without an autonomy gate sees each
one pending for a person.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterator
from contextlib import AbstractAsyncContextManager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai.desks.logistics.desk import LogisticsDesk
from app.ai.desks.registry import desks
from app.ai.desks.runner import DeskTurnRunner
from app.ai.desks.runtime import DeskRuntime
from app.ai.desks.selection import ModelDeskSelector
from app.ai.prompts.registry import PromptRegistry
from app.ai.router.budget import BudgetGuard
from app.ai.router.health import ProviderHealth
from app.ai.router.router import ModelRouter
from app.clients.budget.fake import MemoryBudgetStore
from app.clients.llm.base import LLMRequest
from app.clients.llm.fake import FakeLLMProvider, FakeReply
from app.clients.llmtrace.fake import RecordingTracer
from app.clients.locks.fake import MemoryLockStore
from app.clients.queue.fake import FakeTaskQueue
from app.core import clock
from app.core.constants import ModelTier, Role
from app.core.desk_constants import TurnStatus, TurnTrigger
from app.core.tenancy import TenantContext
from app.db.session import tenant_session
from app.models.approval import Approval
from app.models.document import Document, DocumentField
from app.models.outbox import Timer
from app.repositories.ai_run import AIRunRepositories, ai_run_repositories
from app.repositories.desk import DeskRepositories
from app.repositories.si_draft import SiDraftRepository
from app.schemas.shipment import ShipmentUpdate
from app.services.ai_run_service import AIRunService
from app.services.desk_events import install
from app.services.shipments.proposals import DetailsUpdated
from app.services.timer_handlers import TimerHandlerRegistry
from tests.ai.conftest import config, task
from tests.desk_support import offered
from tests.integration.conftest import Workspace
from tests.integration.desks.support import case_of, fire_wakes, run_enqueued, system, wakes
from tests.integration.desks.test_desk_ai_off import cases_in, switch
from tests.integration.e2e.test_c2_shipment_execution import (
    test_fcl_shipment_booked_stuffed_and_sailed_by_hand as c2_exit_flow,
)
from tests.integration.payments.support import party
from tests.integration.platform_access.support import (
    SALES_NO_COSTS,
    create_role,
    member_with_role,
)
from tests.integration.shipments.helpers import apply

API = "/api/v1"
SHIP = f"{API}/shipments"
TASK = "desk_plan_logistics"


# ---------------------------------------------------------------- fixtures


# A fixed instant for every test that plans from "now" (cut-offs 20 h out, an ETD 15 days out), so
# the outcome never depends on the wall clock the suite happens to run at: 10:00 UTC on a Thursday
# is working hours for the Indian forwarder (15:30) and the German buyer (11:00).
FROZEN_AT = datetime(2026, 12, 10, 10, 0, tzinfo=UTC)


@pytest.fixture
def frozen_clock() -> Iterator[datetime]:
    with clock.frozen_at(FROZEN_AT):
        yield FROZEN_AT


@pytest.fixture
def logistics() -> Iterator[LogisticsDesk]:
    """The Logistics desk is this deployment's only desk; the event hook subscribes to it."""
    desk = LogisticsDesk()
    with desks.override(desk):
        install(desks)
        yield desk
    install(desks)


@pytest.fixture
def desk_runtime(
    api_sessions: async_sessionmaker[AsyncSession],
    fake_llm: FakeLLMProvider,
    queue: FakeTaskQueue,
    logistics: LogisticsDesk,
) -> DeskRuntime:
    def scope(ctx: TenantContext) -> AbstractAsyncContextManager[AIRunRepositories]:
        return ai_run_repositories(ctx, api_sessions)

    recorder = AIRunService(scope)
    router = ModelRouter(
        config(
            **{
                TASK: task(
                    tier=ModelTier.FAST,
                    feature="logistics_desk",
                    output_schema="desk_selection.v1",
                    temperature=None,
                    cost_ceiling_usd=Decimal("0.05"),
                )
            }
        ),
        {fake_llm.name: fake_llm},
        prompts=PromptRegistry(),
        recorder=recorder,
        budget=BudgetGuard(
            MemoryBudgetStore(), daily_budget_usd=Decimal("10"), requests_per_minute=1000
        ),
        tracer=RecordingTracer(),
        health=ProviderHealth(failure_threshold=3, open_s=30),
        features=recorder,
    )
    return DeskRuntime(
        api_sessions, registry=desks, selector=ModelDeskSelector(router), queue=queue
    )


@pytest.fixture
def desk_runner(desk_runtime: DeskRuntime) -> DeskTurnRunner:
    return DeskTurnRunner(desk_runtime, MemoryLockStore())


def pick(*texts: str) -> Callable[[LLMRequest], FakeReply]:
    """A scripted selector: per item, the first offered candidate whose label has one of
    `texts` (at most one per item, as the selector must)."""

    def reply(request: LLMRequest) -> FakeReply:
        chosen: dict[str, str] = {}
        for c in offered(request):
            if c["item"] not in chosen and any(t in c["does"] for t in texts):
                chosen[c["item"]] = c["id"]
        return FakeReply(
            output={
                "selected": [
                    {"candidate_id": i, "reason_code": "most_urgent"} for i in chosen.values()
                ],
                "note": "Scripted selection.",
            }
        )

    return reply


# ---------------------------------------------------------------- builders


async def post(client: httpx.AsyncClient, ws: Workspace, url: str, body: Any) -> dict[str, Any]:
    r = await client.post(url, json=body, headers=ws.headers())
    assert r.status_code in (200, 201), r.text
    data: dict[str, Any] = r.json()
    return data


async def export_shipment(
    client: httpx.AsyncClient, ws: Workspace, **overrides: Any
) -> tuple[dict[str, Any], str, str]:
    """An export from Nhava Sheva with a buyer and a forwarder that each have a contact."""
    buyer = await party(client, ws, "Harbor Foods Synthetic GmbH", ["customer"])
    forwarder = await party(
        client, ws, "BlueWave Logistics Synthetic", ["freight_forwarder"], country="IN"
    )
    body = {
        "customer_id": buyer,
        "forwarder_id": forwarder,
        "destination_country": "DE",
        "origin_country": "IN",
        "pol": "INNSA",
        "pod": "DEHAM",
        "incoterm": "CIF",
        "incoterm_place": "Hamburg",
        "payment_method": "lc_sight",
        **overrides,
    }
    return await post(client, ws, SHIP, body), buyer, forwarder


async def booked(
    client: httpx.AsyncClient, ws: Workspace, sid: str, forwarder: str, *, etd: datetime
) -> dict[str, Any]:
    carrier = await party(
        client, ws, "Synthetic Ocean Line", ["shipping_line"], country="DK", contact=False
    )
    booking = await post(
        client,
        ws,
        f"{SHIP}/{sid}/bookings",
        {
            "carrier_id": carrier,
            "forwarder_id": forwarder,
            "booking_request_ref": "REQ-SYN-81",
            "vessel_name": "SYNTHETIC STAR",
            "voyage_no": "612W",
            "etd": etd.isoformat(),
            "eta": (etd + timedelta(days=21)).isoformat(),
            "si_cutoff": (etd - timedelta(days=3)).isoformat(),
            "vgm_cutoff": (etd - timedelta(days=2)).isoformat(),
            "cy_cutoff": (etd - timedelta(days=1)).isoformat(),
        },
    )
    return await post(
        client, ws, f"{SHIP}/{sid}/bookings/{booking['id']}/confirm", {"booking_number": "BK81"}
    )


async def document(
    ws: Workspace, sid: uuid.UUID, type_code: str, fields: dict[str, tuple[str, Any]] | None = None
) -> uuid.UUID:
    """A synthetic document on the shipment, with fields as a reader would have stored them."""
    async with tenant_session(system(ws), ws.sessions) as s:
        doc = Document(
            tenant_id=ws.tenant_id,
            lineage_id=uuid.uuid4(),
            document_type_code=type_code,
            source="received",
            status="in_review",
            shipment_id=sid,
            doc_number=f"{type_code}-SYN-1",
            storage_key=f"t/{uuid.uuid4()}",
            sha256=uuid.uuid4().hex * 2,
            mime_type="application/pdf",
            size_bytes=10,
            original_filename=f"{type_code.lower()}.pdf",
        )
        s.add(doc)
        await s.flush()
        for key, (text_value, normalized) in (fields or {}).items():
            s.add(
                DocumentField(
                    tenant_id=ws.tenant_id,
                    document_id=doc.id,
                    field_key=key,
                    value_text=text_value,
                    normalized=normalized,
                    status="needs_review",
                )
            )
        return doc.id


async def si_drafted(ws: Workspace, sid: uuid.UUID) -> uuid.UUID:
    doc = await document(ws, sid, "SI")
    async with tenant_session(system(ws), ws.sessions) as s:
        draft = await SiDraftRepository(s).ensure(sid, tenant_id=ws.tenant_id, actor_id=None)
        draft.document_id = doc
    return doc


async def approvals(ws: Workspace, case_id: uuid.UUID) -> list[Approval]:
    async with tenant_session(system(ws), ws.sessions) as s:
        stmt = (
            select(Approval)
            .where(Approval.desk_case_id == case_id)
            .order_by(Approval.created_at, Approval.id)
        )
        return list((await s.execute(stmt)).scalars())


async def contact_of(client: httpx.AsyncClient, ws: Workspace, party_id: str) -> str:
    r = await client.get(f"{API}/parties/{party_id}/contacts", headers=ws.headers())
    assert r.status_code == 200, r.text
    return str(r.json()[0]["id"])


async def steps(
    client: httpx.AsyncClient, ws: Workspace, sid: str, **params: str
) -> list[dict[str, Any]]:
    r = await client.get(f"{SHIP}/{sid}/next-steps", params=params, headers=ws.headers())
    assert r.status_code == 200, r.text
    items: list[dict[str, Any]] = r.json()["items"]
    return items


# ---------------------------------------------------------------- AC3


@pytest.mark.usefixtures("frozen_clock")
async def test_ac3_rolled_container_flow(
    client: httpx.AsyncClient,
    ws: Workspace,
    desk_runtime: DeskRuntime,
    fake_llm: FakeLLMProvider,
) -> None:
    now = clock.now().replace(microsecond=0)
    shipment, buyer, forwarder = await export_shipment(client, ws)
    sid = uuid.UUID(shipment["id"])
    booking = await booked(client, ws, shipment["id"], forwarder, etd=now + timedelta(days=5))
    # Rolled to a sailing 3 days 20 h out: the cut-offs move with it, so SI is due in 20 h.
    await post(
        client,
        ws,
        f"{SHIP}/{shipment['id']}/bookings/{booking['id']}/rollover",
        {
            "vessel_name": "SYNTHETIC BLUE",
            "voyage_no": "613W",
            "etd": (now + timedelta(days=3, hours=20)).isoformat(),
            "reason": "Carrier rolled the cargo: vessel overbooked",
        },
    )
    si_doc = await si_drafted(ws, sid)
    case = await case_of(ws, sid)
    assert case is not None

    fake_llm.push(TASK, pick("Send SI to", "Send a buyer update"))
    first = await desk_runtime.run_turn(system(ws), case.id, trigger=TurnTrigger.TIMER)
    assert first.status is TurnStatus.COMPLETED, first.reason
    items = {i["key"].split(":")[0]: i for i in await steps(client, ws, shipment["id"])}
    si_item = items["si_cutoff"]
    assert si_item["deadline"] is not None
    deadline = datetime.fromisoformat(si_item["deadline"].replace("Z", "+00:00"))
    assert deadline == (now + timedelta(hours=20)).astimezone(UTC)
    assert "container_rolled" in items

    fake_llm.push(TASK, pick("to confirm the new sailing"))
    second = await desk_runtime.run_turn(system(ws), case.id, trigger=TurnTrigger.TIMER)
    assert second.status is TurnStatus.COMPLETED, second.reason
    assert len(fake_llm.calls) == 2
    assert fake_llm.calls[0].request.task == TASK

    rows = {a.action_type: a for a in await approvals(ws, case.id)}
    assert set(rows) == {
        "submit_shipping_instructions",
        "send_buyer_update",
        "send_reminder",
    }, f"turn 1: {first.results}; turn 2 ({second.selection_source}): {second.results}"
    forwarder_contact = await contact_of(client, ws, forwarder)
    buyer_contact = await contact_of(client, ws, buyer)
    si = rows["submit_shipping_instructions"]
    assert str(si.recipient_party_id) == forwarder
    assert [str(c) for c in si.recipient_contact_ids] == [forwarder_contact]
    assert si.payload["attachments"] == [str(si_doc)]
    reminder = rows["send_reminder"]
    assert str(reminder.recipient_party_id) == forwarder
    assert [str(c) for c in reminder.recipient_contact_ids] == [forwarder_contact]
    update = rows["send_buyer_update"]
    assert str(update.recipient_party_id) == buyer
    assert [str(c) for c in update.recipient_contact_ids] == [buyer_contact]
    for a in rows.values():
        # No autonomy gate passed in this workspace: each waits for a person.
        assert (a.automation, a.status) == ("logistics_desk", "pending")
        assert a.route == "require_approval"
        assert a.ai_run_id is not None


# ---------------------------------------------------------------- AC4


@pytest.mark.usefixtures("frozen_clock")
async def test_ac4_booking_confirmation_record_change(
    client: httpx.AsyncClient,
    ws: Workspace,
    desk_runtime: DeskRuntime,
    fake_llm: FakeLLMProvider,
) -> None:
    now = clock.now().replace(microsecond=0)
    etd = now + timedelta(days=20)
    shipment, _, _ = await export_shipment(client, ws, etd=etd.isoformat())
    sid = uuid.UUID(shipment["id"])
    # Cargo is ready, so the only open item is the booking confirmation's ETD.
    r = await client.post(
        f"{SHIP}/{shipment['id']}/milestones",
        json={"code": "CARGO_READY", "actual_at": now.isoformat()},
        headers=ws.headers(),
    )
    assert r.status_code == 200, r.text
    read = (etd + timedelta(days=2)).astimezone(ZoneInfo("Asia/Kolkata")).date()
    await document(ws, sid, "BKG", {"transport.etd": (read.strftime("%d %b %Y"), read.isoformat())})
    case = await case_of(ws, sid)
    assert case is not None

    outcome = await desk_runtime.run_turn(system(ws), case.id, trigger=TurnTrigger.TIMER)
    assert outcome.status is TurnStatus.COMPLETED, outcome.reason
    assert fake_llm.calls == []  # one candidate: default order
    [approval] = await approvals(ws, case.id)
    version = (await client.get(f"{SHIP}/{sid}", headers=ws.headers())).json()["version"]
    assert approval.action_type == "apply_record_change"
    assert approval.payload["record"]["expected_version"] == version
    assert "untrusted_context" in approval.risk_flags
    r = await client.post(f"{API}/approvals/{approval.id}/approve", json={}, headers=ws.headers())
    assert r.status_code == 200, r.text
    got = (await client.get(f"{SHIP}/{sid}", headers=ws.headers())).json()
    # The read date at the ETD's own local time (Nhava Sheva has no DST).
    assert datetime.fromisoformat(got["etd"].replace("Z", "+00:00")) == etd + timedelta(days=2)
    assert [
        i for i in await steps(client, ws, str(sid)) if i["key"].startswith("booking_conf")
    ] == []

    # A newer confirmation, then a person changes the shipment: approving is 409, and the next
    # turn proposes again at the shipment's new version.
    later = read + timedelta(days=3)
    await document(ws, sid, "BKG", {"transport.etd": (later.isoformat(), later.isoformat())})
    await desk_runtime.run_turn(system(ws), case.id, trigger=TurnTrigger.TIMER)
    stale = (await approvals(ws, case.id))[-1]
    assert stale.status == "pending"
    await apply(ws, sid, DetailsUpdated(changes=ShipmentUpdate(notes="Changed by a person")))
    r = await client.post(f"{API}/approvals/{stale.id}/approve", json={}, headers=ws.headers())
    assert r.status_code == 409, r.text
    assert r.json()["details"]["code"] == "record_changed"
    replan = await desk_runtime.run_turn(system(ws), case.id, trigger=TurnTrigger.EVENT)
    assert replan.status is TurnStatus.COMPLETED, replan.reason
    fresh = (await approvals(ws, case.id))[-1]
    assert fresh.id != stale.id
    new_version = (await client.get(f"{SHIP}/{sid}", headers=ws.headers())).json()["version"]
    assert fresh.payload["record"]["expected_version"] == new_version


# ---------------------------------------------------------------- AC5


@pytest.mark.usefixtures("frozen_clock")
async def test_ac5_ai_off(
    client: httpx.AsyncClient,
    ws: Workspace,
    desk_runtime: DeskRuntime,
    fake_llm: FakeLLMProvider,
    queue: FakeTaskQueue,
) -> None:
    now = clock.now().replace(microsecond=0)
    # A case opened while the desk was on.
    earlier, _, forwarder = await export_shipment(client, ws)
    case = await case_of(ws, uuid.UUID(earlier["id"]))
    assert case is not None
    await booked(client, ws, earlier["id"], forwarder, etd=now + timedelta(days=6))
    on = sorted(i["key"] for i in await steps(client, ws, earlier["id"], desk="logistics"))
    assert "si_cutoff" in on

    await switch(client, ws, "logistics_desk", on=False)
    before = await cases_in(ws)
    shipment, _, forwarder = await export_shipment(client, ws)
    sid = uuid.UUID(shipment["id"])
    assert await case_of(ws, sid) is None
    assert await cases_in(ws) == before
    r = await client.post(f"{API}/desk-cases/{case.id}/wake", headers=ws.headers())
    assert r.status_code == 409, r.text
    assert (r.json()["details"]["code"], r.json()["details"]["feature"]) == (
        "ai_feature_disabled",
        "logistics_desk",
    )
    # The manual path: the deterministic cut-off reminders exist without the desk.
    await booked(client, ws, shipment["id"], forwarder, etd=now + timedelta(days=6))
    async with tenant_session(system(ws), ws.sessions) as s:
        reminders = (
            await s.execute(
                select(Timer).where(
                    Timer.kind == "shipment.cutoff_reminder", Timer.subject_id == sid
                )
            )
        ).scalars()
        assert list(reminders)
    # Next steps lists the same items with the desk off.
    off = sorted(i["key"] for i in await steps(client, ws, earlier["id"], desk="logistics"))
    assert off == on
    assert await steps(client, ws, shipment["id"], desk="logistics")
    outcome = await desk_runtime.run_turn(system(ws), case.id, trigger=TurnTrigger.PERSON)
    assert (outcome.turn_id, outcome.reason) == (None, "feature_off")
    assert fake_llm.calls == []
    assert queue.enqueued == []


async def test_ac5_c2_exit_flow_passes_with_the_desk_registered(
    client: httpx.AsyncClient,
    ws: Workspace,
    logistics: LogisticsDesk,
    fake_llm: FakeLLMProvider,
) -> None:
    await c2_exit_flow(client, ws)
    assert await cases_in(ws) == 0
    assert fake_llm.calls == []


# ---------------------------------------------------------------- AC6, AC7


async def test_ac6_other_tenant_404(
    client: httpx.AsyncClient, ws: Workspace, other_ws: Workspace, logistics: LogisticsDesk
) -> None:
    theirs, _, _ = await export_shipment(client, other_ws)
    r = await client.get(f"{SHIP}/{theirs['id']}/next-steps", headers=ws.headers())
    assert r.status_code == 404, r.text
    r = await client.get(
        f"{SHIP}/{theirs['id']}/next-steps", params={"desk": "logistics"}, headers=ws.headers()
    )
    assert r.status_code == 404, r.text
    assert await steps(client, other_ws, theirs["id"], desk="logistics") is not None


async def test_ac7_no_trade_read_403(
    client: httpx.AsyncClient, ws: Workspace, logistics: LogisticsDesk
) -> None:
    shipment, _, _ = await export_shipment(client, ws)
    no_trade = await member_with_role(
        client,
        ws,
        await create_role(
            client, ws, {**SALES_NO_COSTS, "permissions": ["tenant:read"], "hidden_fields": []}
        ),
    )
    r = await client.get(f"{SHIP}/{shipment['id']}/next-steps", headers=no_trade)
    assert r.status_code == 403, r.text
    ops = await ws.add_member(Role.OPERATIONS)
    r = await client.get(f"{SHIP}/{shipment['id']}/next-steps", headers=ops)
    assert r.status_code == 200, r.text


# ---------------------------------------------------------------- wakes


async def ready_export(
    client: httpx.AsyncClient, ws: Workspace, etd: datetime
) -> tuple[uuid.UUID, uuid.UUID]:
    """An export with its ETD and cargo ready (so no other item asks for anything)."""
    shipment, _, _ = await export_shipment(client, ws, etd=etd.isoformat())
    r = await client.post(
        f"{SHIP}/{shipment['id']}/milestones",
        json={"code": "CARGO_READY", "actual_at": clock.now().isoformat()},
        headers=ws.headers(),
    )
    assert r.status_code == 200, r.text
    sid = uuid.UUID(shipment["id"])
    case = await case_of(ws, sid)
    assert case is not None
    return sid, case.id


@pytest.mark.usefixtures("frozen_clock")
async def test_a_booking_confirmation_read_later_wakes_the_case(
    client: httpx.AsyncClient,
    ws: Workspace,
    desk_runner: DeskTurnRunner,
    timers: TimerHandlerRegistry,
    queue: FakeTaskQueue,
) -> None:
    etd = clock.now().replace(microsecond=0) + timedelta(days=20)
    sid, case_id = await ready_export(client, ws, etd)
    await fire_wakes(ws, timers)
    first = await run_enqueued(queue, desk_runner)
    assert first
    assert {o.status for o in first} == {TurnStatus.COMPLETED}
    assert await approvals(ws, case_id) == []

    # The confirmation arrives after that turn; the reader's event names only the document.
    read = (etd + timedelta(days=2)).astimezone(ZoneInfo("Asia/Kolkata")).date()
    doc = await document(ws, sid, "BKG", {"transport.etd": (read.isoformat(), read.isoformat())})
    async with tenant_session(system(ws), ws.sessions) as s:
        await DeskRepositories.on(s).events.append(
            system(ws),
            type="document.fields_extracted",
            subject_type="document",
            subject_id=doc,
            payload={"written": 1, "auto_accepted": 0, "needs_review": 1},
        )
    report = await fire_wakes(ws, timers)
    assert report.fired >= 1
    outcomes = await run_enqueued(queue, desk_runner)
    assert outcomes
    assert {o.status for o in outcomes} == {TurnStatus.COMPLETED}
    [approval] = await approvals(ws, case_id)
    assert approval.action_type == "apply_record_change"


@pytest.mark.usefixtures("frozen_clock")
async def test_the_case_wakes_when_the_booking_window_opens(
    client: httpx.AsyncClient,
    ws: Workspace,
    desk_runner: DeskTurnRunner,
    timers: TimerHandlerRegistry,
    queue: FakeTaskQueue,
) -> None:
    etd = clock.now().replace(microsecond=0) + timedelta(days=15)
    sid, case_id = await ready_export(client, ws, etd)
    await fire_wakes(ws, timers)
    first = await run_enqueued(queue, desk_runner)
    assert first
    assert {o.status for o in first} == {TurnStatus.COMPLETED}
    opens = etd - timedelta(days=10)  # Nhava Sheva keeps no DST
    assert [w.due_at for w in await wakes(ws, case_id)] == [opens]
    [item] = await steps(client, ws, str(sid), desk="logistics")
    assert item["key"] == "booking_window"
    # Nothing is due before the window opens; at the window the case wakes.
    assert (await fire_wakes(ws, timers)).fired == 0
    report = await fire_wakes(ws, timers, at=opens + timedelta(minutes=1))
    assert report.fired == 1
    assert len(queue.enqueued) == 1
