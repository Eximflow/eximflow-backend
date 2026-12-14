"""Regulatory watch end to end (#169, ADR 0269): `/ops/v1/reg-sources`, fetch and deterministic
change detection, the three batch steps from `regwatch.*` timers, and proposals.

Models are fake providers on the real `tasks.yaml` (no live calls); pages come from the fake
fetcher; timers fire through `TimerDispatchService.fire_due` with the real handlers and a fake
task queue, whose tasks the test then runs. The reg-watch tables are global, so this module runs
on a database of its own (`private_stack`)."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai.router.recording import InMemoryRecorder
from app.clients.queue.fake import FakeTaskQueue
from app.clients.storage.fake import FakeStorage
from app.clients.web_fetch.base import FetchRefusal, WebFetchError
from app.clients.web_fetch.fake import FakePage, FakeWebFetcher
from app.core import clock
from app.core.ai_usage import Meter
from app.core.config import get_settings
from app.core.platform_ops_constants import PLATFORM_TENANT_ID, OperatorRole
from app.core.tenancy import TenantContext
from app.db.session import system_session, tenant_session
from app.models.ai_feature import AIFeatureSetting
from app.models.ai_usage import AIUsageEvent
from app.models.outbox import Timer
from app.models.platform_ops import OpsAudit, PackChangeProposal, RegSnapshot
from app.repositories.platform_ops import RegWatchRepository, new_reg_snapshot, new_reg_source
from app.services import regwatch
from app.services.ai_feature_service import AIFeatureGate
from app.services.ai_usage_service import UsageMeter
from app.services.platform_ops_service import PlatformOpsService
from app.services.regwatch import timers as regwatch_timers
from app.services.regwatch.extract import RegWatchAI
from app.services.regwatch.fetch import RegWatchChecker
from app.services.timer_dispatch_service import TimerDispatchService
from app.services.timer_handlers import TimerHandlerRegistry
from tests.integration.conftest import PrivateStack, Workspace
from tests.integration.ops.conftest import Person, PersonFactory
from tests.services.regwatch.support import (
    AFTER,
    BEFORE,
    QUOTE,
    REGULATOR,
    TARGET,
    Models,
    change,
    extraction,
    models,
    relevance,
)

SOURCES = "/ops/v1/reg-sources"
CHANGES = "/ops/v1/reg-changes"
PLATFORM = PlatformOpsService.platform_context()


@pytest.fixture
def api_sessions(private_stack: PrivateStack) -> async_sessionmaker[AsyncSession]:
    return private_stack.api_sessions


@pytest.fixture
def queue(monkeypatch: pytest.MonkeyPatch) -> FakeTaskQueue:
    fake = FakeTaskQueue()
    monkeypatch.setattr(regwatch_timers, "_queue", lambda: fake)
    return fake


@pytest.fixture(autouse=True)
def ai_on(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The switch is off by default until its eval gate passes (#169): these tests turn it on."""
    monkeypatch.setenv("AI_REGULATORY_WATCH_ENABLED", "true")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def ai_off(ai_on: None, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("AI_REGULATORY_WATCH_ENABLED", "false")
    get_settings.cache_clear()
    yield
    monkeypatch.undo()
    get_settings.cache_clear()


@dataclass
class Pipeline:
    sessions: async_sessionmaker[AsyncSession]
    fetcher: FakeWebFetcher
    storage: FakeStorage
    models: Models
    ai: RegWatchAI
    checker: RegWatchChecker
    queue: FakeTaskQueue

    async def fire(self, *, ahead: timedelta = timedelta(seconds=5)) -> list[Any]:
        """Fire the platform workspace's due regwatch timers through the real handlers; return
        the tasks they enqueued."""
        registry = TimerHandlerRegistry()
        regwatch_timers.register_regwatch_timers(registry)
        before = len(self.queue.enqueued)
        await TimerDispatchService(self.sessions, registry).fire_due(
            PLATFORM, now=clock.now() + ahead
        )
        return self.queue.enqueued[before:]

    async def run_collects(self, snapshot_id: uuid.UUID) -> list[str]:
        """Drive the batch steps the way the worker does, until none is armed."""
        outcomes: list[str] = []
        for _ in range(10):
            tasks = [
                t
                for t in await self.fire(ahead=timedelta(days=1))
                if t.task == regwatch.COLLECT_TASK and t.payload["snapshot_id"] == str(snapshot_id)
            ]
            if not tasks:
                return outcomes
            for t in tasks:
                payload = t.payload["payload"]
                assert isinstance(payload, dict)
                outcomes.append(await self.ai.collect(snapshot_id, payload))
        raise AssertionError(f"pipeline did not settle: {outcomes}")


@pytest.fixture
def pipeline(api_sessions: async_sessionmaker[AsyncSession], queue: FakeTaskQueue) -> Pipeline:
    fetcher, storage, m = FakeWebFetcher(), FakeStorage(), models(InMemoryRecorder())
    ai = RegWatchAI(
        api_sessions,
        m.router,
        storage,
        AIFeatureGate.on(api_sessions),
        collect_delay=timedelta(hours=1),
    )
    checker = RegWatchChecker(api_sessions, fetcher, storage, ai)
    return Pipeline(api_sessions, fetcher, storage, m, ai, checker, queue)


def new_url() -> str:
    return f"https://regulator.example/notices/{uuid.uuid4().hex[:10]}"


async def create_source(
    client: httpx.AsyncClient, op: Person, staff_org: str, url: str, **extra: Any
) -> dict[str, Any]:
    body = {"pack": "in", "regulator": REGULATOR, "url": url, "kind": "html", **extra}
    r = await client.post(SOURCES, headers=op.headers(staff_org), json=body)
    assert r.status_code == 201, r.text
    return dict(r.json())


async def snapshot_for_change(p: Pipeline, source_id: uuid.UUID, url: str) -> uuid.UUID:
    """Baseline, then the changed notice: the second check detects the change."""
    p.fetcher.set(url, FakePage(BEFORE))
    assert (await p.checker.check(source_id)).status == "baseline"
    p.fetcher.set(url, FakePage(AFTER))
    outcome = await p.checker.check(source_id)
    assert outcome.status == "changed"
    assert outcome.snapshot_id is not None
    return outcome.snapshot_id


async def proposals(
    sessions: async_sessionmaker[AsyncSession], snapshot_id: uuid.UUID
) -> list[PackChangeProposal]:
    async with system_session(sessions) as s:
        stmt = select(PackChangeProposal).where(PackChangeProposal.snapshot_id == snapshot_id)
        return list((await s.execute(stmt)).scalars())


def script_first_reading(m: Models, first: dict[str, Any]) -> None:
    m.anthropic.push("reg_relevance", relevance())
    m.anthropic.push("reg_change_extract", first)


# ================================================================ AC1


async def test_ac1_notice_to_proposal(
    client: httpx.AsyncClient,
    staff_org: str,
    make_person: PersonFactory,
    pipeline: Pipeline,
) -> None:
    op = await make_person(OperatorRole.OPERATOR)
    url = new_url()
    source = await create_source(client, op, staff_org, url)
    assert source["schedule"] == "Daily"
    assert source["status"] == "ok"
    # Creating it armed an immediate check: the timer enqueues the worker task.
    checks = [t for t in await pipeline.fire() if t.task == regwatch.CHECK_TASK]
    assert {"source_id": source["id"]} in [t.payload for t in checks]

    script_first_reading(pipeline.models, extraction(change("12")))
    pipeline.models.openai.push("reg_change_extract", extraction(change("12")))
    sid = uuid.UUID(source["id"])
    snapshot_id = await snapshot_for_change(pipeline, sid, url)
    outcomes = await pipeline.run_collects(snapshot_id)
    assert outcomes == ["submitted", "submitted", "proposed:1"]

    [row] = await proposals(pipeline.sessions, snapshot_id)
    assert (row.pack, row.target_key, row.status) == ("IN", TARGET, "proposed")
    assert (row.current_value, row.proposed_value) == ("9", "12")
    assert row.effective_from == date(2027, 4, 1)
    assert row.value_type == "months"
    assert row.kind == "parameter"
    assert row.source_id == sid
    assert row.ai_run_id is not None
    [cite] = row.citations
    assert cite["url"] == url
    assert cite["quote"] == QUOTE
    assert cite["quote_verified"] is True
    async with system_session(pipeline.sessions) as s:
        snap = await s.get(RegSnapshot, snapshot_id)
        assert snap is not None
        assert cite["sha256"] == snap.content_hash
        assert snap.changed is True
        assert snap.diff_from is not None
    assert row.second_opinion is not None
    assert row.second_opinion["agrees"] is True
    # The second opinion came from another family; every model call was a batch call.
    assert len(pipeline.models.openai.calls) == 1
    assert all(c.batch_id for c in pipeline.models.anthropic.calls + pipeline.models.openai.calls)

    # A redelivered last step writes nothing more.
    async with tenant_session(PLATFORM, pipeline.sessions) as s:
        fired = (
            await s.execute(
                select(Timer).where(
                    Timer.subject_id == snapshot_id, Timer.kind == regwatch.COLLECT_TIMER
                )
            )
        ).scalars()
        last = max(fired, key=lambda t: t.created_at)
        payload = dict(last.payload)
    assert await pipeline.ai.collect(snapshot_id, payload) == "already_proposed"
    assert len(await proposals(pipeline.sessions, snapshot_id)) == 1

    # Platform runs are never billed: the usage meter records nothing for the platform workspace.
    async with tenant_session(PLATFORM, pipeline.sessions) as s:
        done = await UsageMeter.on(PLATFORM, s).record(
            Meter.DOCUMENT_PAGES_READ, 1, f"{Meter.DOCUMENT_PAGES_READ.value}:{uuid.uuid4()}"
        )
        assert done.quantity == 0
        assert done.event_id is None
        count = (await s.execute(select(func.count()).select_from(AIUsageEvent))).scalar_one()
        assert count == 0


# ================================================================ AC2


async def test_ac2_quote_verbatim(
    client: httpx.AsyncClient,
    staff_org: str,
    make_person: PersonFactory,
    pipeline: Pipeline,
) -> None:
    op = await make_person(OperatorRole.OPERATOR)
    url = new_url()
    source = await create_source(client, op, staff_org, url)
    invented = change("12", quote="exporters now have twelve months to realise proceeds")
    script_first_reading(pipeline.models, extraction(invented))
    pipeline.models.openai.push("reg_change_extract", extraction(invented))
    snapshot_id = await snapshot_for_change(pipeline, uuid.UUID(source["id"]), url)
    assert await pipeline.run_collects(snapshot_id) == ["submitted", "submitted", "proposed:0"]
    assert await proposals(pipeline.sessions, snapshot_id) == []
    # The change itself stays visible to a person.
    r = await client.get(CHANGES, headers=op.headers(staff_org), params={"source_id": source["id"]})
    assert [c["snapshot_id"] for c in r.json()] == [str(snapshot_id)]
    assert r.json()[0]["proposal_count"] == 0


# ================================================================ AC3


async def test_ac3_second_opinion(
    client: httpx.AsyncClient,
    staff_org: str,
    make_person: PersonFactory,
    pipeline: Pipeline,
) -> None:
    op = await make_person(OperatorRole.OPERATOR)
    url = new_url()
    source = await create_source(client, op, staff_org, url)
    script_first_reading(pipeline.models, extraction(change("12")))
    pipeline.models.openai.push("reg_change_extract", extraction(change("15")))
    snapshot_id = await snapshot_for_change(pipeline, uuid.UUID(source["id"]), url)
    await pipeline.run_collects(snapshot_id)
    [row] = await proposals(pipeline.sessions, snapshot_id)
    # Shown, not resolved: the first reading stays proposed, the other is attached.
    assert row.status == "proposed"
    assert row.proposed_value == "12"
    assert row.second_opinion is not None
    assert row.second_opinion["agrees"] is False
    assert row.second_opinion["proposed_value"] == "15"
    assert row.second_opinion["model_family"] == "openai"


# ================================================================ AC4


async def test_ac4_ai_off_diff_items(
    client: httpx.AsyncClient,
    staff_org: str,
    make_person: PersonFactory,
    pipeline: Pipeline,
    ai_off: None,
) -> None:
    op = await make_person(OperatorRole.REVIEWER)
    writer = await make_person(OperatorRole.OPERATOR)
    url = new_url()
    source = await create_source(client, writer, staff_org, url)
    snapshot_id = await snapshot_for_change(pipeline, uuid.UUID(source["id"]), url)
    assert await pipeline.run_collects(snapshot_id) == []
    assert pipeline.models.calls() == 0
    assert isinstance(pipeline.models.recorder, InMemoryRecorder)
    assert pipeline.models.recorder.runs == {}
    assert await proposals(pipeline.sessions, snapshot_id) == []

    # The "source changed" item, for any operator (reviewers read).
    r = await client.get(CHANGES, headers=op.headers(staff_org), params={"pack": "IN"})
    assert r.status_code == 200, r.text
    item = next(c for c in r.json() if c["snapshot_id"] == str(snapshot_id))
    assert item["url"] == url
    assert item["source_id"] == source["id"]
    assert len(item["content_hash"]) == 64
    assert item["previous_snapshot_id"]
    r = await client.get(f"{SOURCES}/{source['id']}", headers=op.headers(staff_org))
    assert r.json()["last_change_at"] is not None

    # The same page again is no new item; nothing stored twice.
    assert (await pipeline.checker.check(uuid.UUID(source["id"]))).status == "unchanged"
    # Nor is the same text in other markup (a new script nonce, a wrapper element).
    restyled = AFTER.replace(b"<body>", b"<body><div class='v2'><script>n=7</script>", 1)
    pipeline.fetcher.set(url, FakePage(restyled))
    assert (await pipeline.checker.check(uuid.UUID(source["id"]))).status == "unchanged"
    async with system_session(pipeline.sessions) as s:
        n = (
            await s.execute(
                select(func.count())
                .select_from(RegSnapshot)
                .where(RegSnapshot.source_id == uuid.UUID(source["id"]))
            )
        ).scalar_one()
    assert n == 2


# ================================================================ AC5


async def test_ac5_fetch_limits_ops_only(
    client: httpx.AsyncClient,
    staff_org: str,
    make_person: PersonFactory,
    pipeline: Pipeline,
    ws: Workspace,
) -> None:
    op = await make_person(OperatorRole.OPERATOR)
    reviewer = await make_person(OperatorRole.REVIEWER)
    url = new_url()
    body = {"pack": "IN", "regulator": REGULATOR, "url": url, "kind": "html"}

    # Operators only: a workspace token, no token, a reviewer writing.
    r = await client.get(SOURCES, headers=ws.headers())
    assert r.status_code == 403
    assert r.json()["details"]["code"] == "operator_only"
    assert (await client.get(SOURCES)).status_code == 401
    r = await client.post(SOURCES, headers=reviewer.headers(staff_org), json=body)
    assert r.status_code == 403
    r = await client.post(SOURCES, headers=op.headers(staff_org, mfa=False), json=body)
    assert r.status_code == 401
    assert r.json()["details"]["code"] == "step_up_required"

    # SSRF at the door, unknown packs, duplicates.
    for bad in ("http://regulator.example/x", "https://127.0.0.1/x", "https://localhost/x"):
        r = await client.post(SOURCES, headers=op.headers(staff_org), json={**body, "url": bad})
        assert r.status_code == 422
        assert r.json()["details"]["code"] == "reg_source_url_unsafe"
    r = await client.post(SOURCES, headers=op.headers(staff_org), json={**body, "pack": "ZZ"})
    assert r.status_code == 422
    assert r.json()["details"]["code"] == "unknown_pack"
    source = await create_source(client, op, staff_org, url)
    r = await client.post(SOURCES, headers=op.headers(staff_org), json=body)
    assert r.status_code == 409
    assert r.json()["details"]["code"] == "reg_source_duplicate"

    # PATCH: If-Match required and checked; audited; schedule re-armed.
    path = f"{SOURCES}/{source['id']}"
    r = await client.patch(path, headers=op.headers(staff_org), json={"fetch_interval_hours": 6})
    assert r.status_code == 428
    stale = {**op.headers(staff_org), "If-Match": 'W/"99"'}
    r = await client.patch(path, headers=stale, json={"fetch_interval_hours": 6})
    assert r.status_code == 412
    fresh = {**op.headers(staff_org), "If-Match": 'W/"1"'}
    r = await client.patch(path, headers=fresh, json={})
    assert r.status_code == 422
    assert r.json()["details"]["code"] == "empty_patch"
    r = await client.patch(path, headers=fresh, json={"fetch_interval_hours": 6})
    assert r.status_code == 200, r.text
    assert r.json()["schedule"] == "Every 6 hours"
    assert r.headers["etag"] == 'W/"2"'
    r = await client.patch(
        f"{SOURCES}/{uuid.uuid4()}", headers=fresh, json={"fetch_interval_hours": 6}
    )
    assert r.status_code == 404
    assert r.json()["details"]["code"] == "reg_source_not_found"
    async with system_session(pipeline.sessions) as s:
        actions = [
            a.action
            for a in (
                await s.execute(select(OpsAudit).where(OpsAudit.target_id == source["id"]))
            ).scalars()
        ]
    assert sorted(actions) == ["reg_source.created", "reg_source.updated"]
    r = await client.get(SOURCES, headers=reviewer.headers(staff_org), params={"pack": "IN"})
    assert source["id"] in [s["id"] for s in r.json()]

    # Fetch limits: robots.txt marks the source blocked by terms; a too-large page fails; both
    # store nothing and keep the next check armed.
    sid = uuid.UUID(source["id"])
    pipeline.fetcher.set(url, WebFetchError(FetchRefusal.ROBOTS_DISALLOWED, "robots"))
    assert (await pipeline.checker.check(sid)).refusal is FetchRefusal.ROBOTS_DISALLOWED
    r = await client.get(path, headers=op.headers(staff_org))
    assert r.json()["status"] == "blocked_by_terms"
    assert r.json()["robots_ok"] is False
    pipeline.fetcher.set(url, FakePage(b"x" * 10, content_type="text/html"))
    pipeline.fetcher.max_bytes = 5
    assert (await pipeline.checker.check(sid)).refusal is FetchRefusal.TOO_LARGE
    r = await client.get(path, headers=op.headers(staff_org))
    assert r.json()["status"] == "failing"
    async with tenant_session(PLATFORM, pipeline.sessions) as s:
        snaps = (
            await s.execute(
                select(func.count()).select_from(RegSnapshot).where(RegSnapshot.source_id == sid)
            )
        ).scalar_one()
        pending = (
            await s.execute(
                select(func.count())
                .select_from(Timer)
                .where(
                    Timer.subject_id == sid,
                    Timer.kind == regwatch.CHECK_TIMER,
                    Timer.status == "pending",
                )
            )
        ).scalar_one()
    assert snaps == 0
    assert pending >= 1

    # Deactivating removes the pending checks; a check of an inactive source does nothing.
    r = await client.patch(
        path, headers={**op.headers(staff_org), "If-Match": 'W/"2"'}, json={"active": False}
    )
    assert r.status_code == 200, r.text
    assert (await pipeline.checker.check(sid)).status == "skipped"


async def test_regwatch_timers_ignore_other_workspaces(
    ws: Workspace, queue: FakeTaskQueue, api_sessions: async_sessionmaker[AsyncSession]
) -> None:
    ctx = TenantContext(tenant_id=ws.tenant_id, actor_type=PLATFORM.actor_type)
    async with tenant_session(ctx, api_sessions) as s:
        s.add(
            Timer(
                tenant_id=ws.tenant_id,
                kind=regwatch.CHECK_TIMER,
                subject_type=regwatch.SOURCE_SUBJECT,
                subject_id=uuid.uuid4(),
                due_at=clock.now(),
            )
        )
    registry = TimerHandlerRegistry()
    regwatch_timers.register_regwatch_timers(registry)
    report = await TimerDispatchService(api_sessions, registry).fire_due(
        ctx, now=clock.now() + timedelta(seconds=5)
    )
    assert report.fired == 1
    assert queue.enqueued == []


async def test_migration_0915_allows_the_switch(
    api_sessions: async_sessionmaker[AsyncSession],
) -> None:
    """The platform workspace can store a `regulatory_watch` switch (CHECK widened by 0915).
    Stored on, so it changes nothing for the other tests of this module."""
    async with tenant_session(PLATFORM, api_sessions) as s:
        s.add(
            AIFeatureSetting(tenant_id=PLATFORM_TENANT_ID, feature="regulatory_watch", enabled=True)
        )
    async with tenant_session(PLATFORM, api_sessions) as s:
        stored = (
            await s.execute(
                select(AIFeatureSetting.enabled).where(
                    AIFeatureSetting.feature == "regulatory_watch"
                )
            )
        ).scalar_one()
    assert stored is True
    async with system_session(api_sessions) as s:
        index = (
            await s.execute(
                text(
                    "SELECT indexdef FROM pg_indexes WHERE tablename = 'pack_change_proposals' "
                    "AND indexname = 'uq_pack_change_proposals_snapshot_target'"
                )
            )
        ).scalar_one()
    assert "UNIQUE" in index
    assert "(snapshot_id, target_key)" in index

    # A second insert of the same datum for the same snapshot is skipped (ON CONFLICT DO NOTHING).
    async with system_session(api_sessions) as s:
        repo = RegWatchRepository(s)
        src = await repo.add_source(
            new_reg_source(pack="IN", regulator=REGULATOR, url=new_url(), kind="html")
        )
        snap = await repo.add_snapshot(
            new_reg_snapshot(
                source_id=src.id,
                fetched_at=clock.now(),
                content_hash="a" * 64,
                object_key="regwatch/x",
                content_type="text/html",
                size_bytes=1,
            )
        )
        row = {
            "pack": "IN",
            "kind": "parameter",
            "target_key": TARGET,
            "target_label": "Realisation period",
            "value_type": "months",
            "proposed_value": "12",
            "effective_from": date(2027, 4, 1),
            "summary": "Twelve months.",
            "source_id": src.id,
            "snapshot_id": snap.id,
        }
        assert await repo.insert_proposals([row]) == 1
        assert await repo.insert_proposals([row, {**row, "proposed_value": "15"}]) == 0
        assert len(await repo.proposals_for_snapshot(snap.id)) == 1


async def test_platform_only_switch_is_not_a_workspace_setting(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    r = await client.get("/api/v1/ai/features", headers=ws.headers())
    assert r.status_code == 200, r.text
    assert "regulatory_watch" not in [f["key"] for f in r.json()["features"]]
    r = await client.put(
        "/api/v1/ai/features/regulatory_watch", headers=ws.headers(), json={"enabled": False}
    )
    assert r.status_code == 404, r.text
    assert r.json()["details"]["code"] == "ai_feature_unknown"
