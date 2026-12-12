"""AI feature switches on the real database (ADR 0080): the switches API (permissions, audit,
tenant isolation, deployment limits), AI-only endpoints refused, workers and timers skipping their
AI step, and the manual paths working end to end with AI off."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select

from app.api.deps import get_object_storage
from app.core import tenancy
from app.core.ai_features import PLATFORM_ONLY_FEATURES, AIFeature
from app.core.config import get_settings
from app.core.constants import ActorType, Role
from app.core.tenancy import TenantContext
from app.db.session import tenant_session
from app.models.ai_feature import AIFeatureSetting
from app.repositories.ai_feature import AIFeatureSettingRepository
from app.repositories.unit_of_work import UnitOfWork
from app.services.ai_feature_service import AIFeatureGate, feature_enabled
from app.services.memory_jobs import run_memory_jobs
from app.services.timer_handlers import (
    TimerJob,
    handle_exception_follow_up,
    handle_follow_up_step,
)
from app.workers.ingest import ingest_message_body
from tests.integration.conftest import Workspace
from tests.integration.intake.support import ANNA, make_env
from tests.integration.orders_support import create_quotation, line, master

FEATURES = "/api/v1/ai/features"


def ctx_of(ws: Workspace) -> TenantContext:
    return TenantContext(tenant_id=ws.tenant_id, actor_type=ActorType.SYSTEM)


async def put(
    client: httpx.AsyncClient,
    ws: Workspace,
    key: str,
    on: bool,
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    return await client.put(
        f"{FEATURES}/{key}", json={"enabled": on}, headers=headers or ws.headers()
    )


def feature(body: dict[str, Any], key: str) -> dict[str, Any]:
    return next(f for f in body["features"] if f["key"] == key)


@pytest.fixture
def deployment(monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    """Set deployment switches (env) for one test."""

    def set_env(**env: str) -> None:
        for k, v in env.items():
            monkeypatch.setenv(k, v)
        get_settings.cache_clear()

    yield set_env
    monkeypatch.undo()
    get_settings.cache_clear()


# ---------------------------------------------------------------- the switches API


async def test_features_default_on_except_the_drafting_assist(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    r = await client.get(FEATURES, headers=ws.headers())
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["enabled"] is True
    assert body["reason"] == "on"
    assert len(body["features"]) == len(AIFeature) - len(PLATFORM_ONLY_FEATURES)  # #169
    for f in body["features"]:
        # Connected AI systems stay off until the red-team gate passes (ADR 0268, #138).
        if f["key"] in ("document_drafting", "external_agents", "onboarding_import"):
            assert f["enabled"] is False
            assert f["reason"] == "feature_off_for_deployment"
            assert f["can_enable"] is False
        else:
            assert f["enabled"] is True, f
        assert f["manual"]
        # The wording rule covers what people read, not the machine key (`external_agents`):
        # every other string field (labels, reasons, modes) is checked.
        for field, value in f.items():
            if field != "key" and isinstance(value, str):
                assert "agent" not in value.lower(), (f["key"], field)
    viewer = await ws.add_member(Role.VIEWER)
    assert (await client.get(FEATURES, headers=viewer)).status_code == 200


async def test_only_owners_and_admins_change_switches(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    for role in (Role.VIEWER, Role.OPS, Role.FINANCE):
        r = await put(client, ws, "purser", False, await ws.add_member(role))
        assert r.status_code == 403, role
    admin = await ws.add_member(Role.ADMIN)
    r = await put(client, ws, "purser", False, admin)
    assert r.status_code == 200, r.text
    assert feature(r.json(), "purser")["enabled"] is False


async def test_turning_off_is_per_workspace_audited_and_reversible(
    client: httpx.AsyncClient, ws: Workspace, other_ws: Workspace
) -> None:
    r = await put(client, ws, "purser", False)
    body = r.json()
    purser = feature(body, "purser")
    assert purser["enabled"] is False
    assert purser["reason"] == "feature_off_for_workspace"
    assert purser["reason_label"] == "Turned off for this workspace."
    assert purser["can_enable"] is True
    assert purser["updated_by"] == str(ws.owner_id)
    assert feature(body, "smart_inbox")["enabled"] is True

    refused = await client.post("/api/v1/purser/conversations", json={}, headers=ws.headers())
    assert refused.status_code == 409
    assert refused.json()["details"] == {
        "code": "ai_feature_disabled",
        "feature": "purser",
        "reason": "feature_off_for_workspace",
    }
    # Another workspace is unaffected.
    theirs = (await client.get(FEATURES, headers=other_ws.headers())).json()
    assert feature(theirs, "purser")["enabled"] is True
    created = await client.post("/api/v1/purser/conversations", json={}, headers=other_ws.headers())
    assert created.status_code == 201, created.text

    audit = await client.get(
        "/api/v1/audit", params={"subject_type": "ai_feature"}, headers=ws.headers()
    )
    assert audit.status_code == 200
    entries = audit.json()["items"]
    assert len(entries) == 1
    assert entries[0]["summary"] == "Purser turned off"

    # The same value again records nothing; turning back on works.
    await put(client, ws, "purser", False)
    back = await put(client, ws, "purser", True)
    assert feature(back.json(), "purser")["enabled"] is True
    entries = (
        await client.get(
            "/api/v1/audit", params={"subject_type": "ai_feature"}, headers=ws.headers()
        )
    ).json()["items"]
    assert len(entries) == 2
    again = await client.post("/api/v1/purser/conversations", json={}, headers=ws.headers())
    assert again.status_code == 201


async def test_workspace_master_switch_turns_every_feature_off(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    body = (await put(client, ws, "all", False)).json()
    assert body["enabled"] is False
    assert body["reason"] == "ai_off_for_workspace"
    assert all(f["enabled"] is False for f in body["features"])
    r = await client.post(
        f"/api/v1/inbox/threads/{uuid.uuid4()}/draft-reply",
        json={"instruction": "Thank them"},
        headers=ws.headers(),
    )
    assert r.status_code == 409
    assert r.json()["details"]["reason"] == "ai_off_for_workspace"


async def test_cannot_turn_on_beyond_the_deployment(
    client: httpx.AsyncClient, ws: Workspace, deployment: Any
) -> None:
    r = await put(client, ws, "document_drafting", True)
    assert r.status_code == 409
    assert r.json()["details"]["code"] == "ai_feature_unavailable"
    assert (await put(client, ws, "telepathy", False)).status_code == 404
    assert (await put(client, ws, "Not-A-Key", False)).status_code == 422

    deployment(AI_ENABLED="false")
    body = (await client.get(FEATURES, headers=ws.headers())).json()
    assert body["enabled"] is False
    assert body["reason"] == "ai_off_for_deployment"
    assert all(f["reason"] == "ai_off_for_deployment" for f in body["features"])
    assert all(f["can_enable"] is False for f in body["features"])
    assert (await put(client, ws, "all", True)).status_code == 409
    assert (await put(client, ws, "smart_inbox", False)).status_code == 200  # off always works


async def test_switch_rows_are_tenant_isolated(
    client: httpx.AsyncClient, ws: Workspace, other_ws: Workspace
) -> None:
    await put(client, ws, "memory", False)
    async with tenant_session(ctx_of(other_ws), other_ws.sessions) as s:
        assert (await s.execute(select(AIFeatureSetting))).scalars().all() == []
        assert await feature_enabled(AIFeatureSettingRepository(s), AIFeature.MEMORY)
    async with tenant_session(ctx_of(ws), ws.sessions) as s:
        repo = AIFeatureSettingRepository(s)
        assert await repo.switches() == {"memory": False}
        assert not await feature_enabled(repo, AIFeature.MEMORY)
    assert not await AIFeatureGate.on(ws.sessions).enabled(ctx_of(ws), AIFeature.MEMORY)
    assert await AIFeatureGate.on(other_ws.sessions).enabled(ctx_of(other_ws), AIFeature.MEMORY)


# ---------------------------------------------------------------- workers and timers


async def test_inbound_email_is_stored_and_shown_but_not_analysed_with_smart_inbox_off(
    client: httpx.AsyncClient, ws: Workspace, app: FastAPI
) -> None:
    await put(client, ws, "smart_inbox", False)
    env = await make_env(ws)
    app.dependency_overrides[get_object_storage] = lambda: env.storage
    stored = await env.ingest("Please quote 5 t of cumin seeds CIF Hamburg.", sender=ANNA)
    assert stored.message_id is not None

    class _Service:
        async def ingest_event(self, ctx: TenantContext, **_: object) -> object:
            return stored

    gate = AIFeatureGate.on(ws.sessions)
    with tenancy.use(env.ctx):
        result = await ingest_message_body(
            _Service(),  # type: ignore[arg-type]
            event_key="k",
            connection_id=str(uuid.uuid4()),
            queue=env.queue,
            features=gate,
        )
    assert result["status"] == "stored"
    assert env.queue.enqueued == []  # no analysis queued

    # Even a queued analysis is skipped by the workflow itself.
    graph = env.graph()
    graph._features = gate  # the production wiring (build_intake_graph) passes the gate
    outcome = await graph.run(env.ctx, stored.message_id)
    assert outcome.skipped
    assert outcome.status is None
    assert env.harness.a.calls == env.harness.o.calls == env.harness.g.calls == []

    # The manual path: the message is in the inbox, readable, linkable.
    threads = (await client.get("/api/v1/inbox/threads", headers=ws.headers())).json()
    thread = next(t for t in threads["items"])
    detail = await client.get(f"/api/v1/inbox/threads/{thread['id']}", headers=ws.headers())
    assert detail.status_code == 200
    body = await client.get(
        f"/api/v1/inbox/messages/{stored.message_id}/body", headers=ws.headers()
    )
    assert body.status_code == 200
    assert "cumin" in body.json()["text"]


async def test_quotation_created_by_hand_with_all_ai_off(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    await put(client, ws, "all", False)
    m = await master(client, ws)
    q = await create_quotation(client, ws, m.customer, [line(m.acetone)])
    assert q["status"] == "draft"
    assert q["lines"][0]["product_id"] == m.acetone


async def test_memory_jobs_skip_while_memory_is_off(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    await put(client, ws, "memory", False)
    report = await run_memory_jobs(ws.sessions, ws.tenant_id, index=None)
    assert report.skipped is True
    await put(client, ws, "memory", True)
    report = await run_memory_jobs(ws.sessions, ws.tenant_id, index=None)
    assert report.skipped is False


async def test_timer_automations_propose_nothing_while_their_feature_is_off(
    client: httpx.AsyncClient, ws: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import UTC, datetime

    from app.services import timer_handlers

    built: list[str] = []

    class _Spy:
        async def run_step(self, follow_up_id: uuid.UUID) -> None:
            built.append("step")

    def spy(ctx: TenantContext, uow: UnitOfWork) -> _Spy:
        return _Spy()

    monkeypatch.setattr(timer_handlers, "follow_up_service", spy)
    job = TimerJob(
        id=uuid.uuid4(),
        kind="follow_up.step",
        subject_type="follow_up",
        subject_id=uuid.uuid4(),
        due_at=datetime(2026, 12, 1, tzinfo=UTC),
        dedupe_key="k",
        payload={"exception_id": str(uuid.uuid4())},
    )
    ctx = ctx_of(ws)
    async with tenant_session(ctx, ws.sessions) as s:
        await handle_follow_up_step(ctx, UnitOfWork(s), job)
    assert built == ["step"]  # on: the step runs

    await put(client, ws, "follow_ups", False)
    await put(client, ws, "live_tracking", False)
    async with tenant_session(ctx, ws.sessions) as s:
        uow = UnitOfWork(s)
        await handle_follow_up_step(ctx, uow, job)  # off: skipped before anything is built
        await handle_exception_follow_up(ctx, uow, job)
    assert built == ["step"]
    approvals = (await client.get("/api/v1/approvals", headers=ws.headers())).json()
    assert approvals["items"] == []
