"""Smart inbox linking and intent in shadow mode (ADR 0212), end to end on the real database.

The message is analysed (models called through the router's real switch backstop) but the inbox
looks exactly as with Smart inbox off: no card, no link, no flags or hold, no commitment, no
enquiry, no approval. The link and the intent become shadow runs, compared with what the person
then did (linked the conversation, replied, created the enquiry).
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from decimal import Decimal

import httpx
import pytest
from sqlalchemy import select

from app.ai.prompts.registry import get_prompt_registry
from app.ai.router.budget import BudgetGuard
from app.ai.router.router import ModelRouter
from app.clients.budget.fake import MemoryBudgetStore
from app.core import clock
from app.core.integration_constants import LinkStatus, ThreadChannel
from app.core.shadow import ShadowJob
from app.db.session import tenant_session
from app.models.audit import DomainEvent
from app.models.intake import MessageAnalysis
from app.models.message import MessageThread
from app.services.ai_feature_service import AIFeatureGate
from app.services.intake_graph import IntakeGraph
from app.workers.ingest import ingest_message_body
from tests.intake_fixtures import IntakeHarness, classification, intake_config, translation
from tests.integration.conftest import Workspace
from tests.integration.intake.support import Env, make_env
from tests.integration.shadow.support import (
    compare_and_rollup,
    effects,
    gate_for,
    matches,
    runs,
    set_mode,
    sys_ctx,
)

QUERY = "Hello, could you share the status of container CSQU3054383? We need the ETA."


def gated(env: Env) -> IntakeGraph:
    """Env's graph, with the workspace's real switches on the graph and on the router."""
    h = env.harness
    router = ModelRouter(
        intake_config(),
        {"anthropic": h.a, "openai": h.o, "google": h.g},
        prompts=get_prompt_registry(),
        recorder=h.recorder,
        budget=BudgetGuard(
            MemoryBudgetStore(), daily_budget_usd=Decimal(10), requests_per_minute=1000
        ),
        features=gate_for(env.ws),
    )
    env.harness = IntakeHarness(router, h.a, h.o, h.g, h.recorder)
    graph = env.graph()
    return IntakeGraph(
        env.ws.sessions,
        storage=env.storage,
        translator=graph._translator,
        classifier=graph._classifier,
        documents=env.documents,
        features=AIFeatureGate.on(env.ws.sessions),
        queue=env.queue,
    )


async def thread(ws: Workspace, thread_id: uuid.UUID) -> MessageThread:
    async with tenant_session(sys_ctx(ws), ws.sessions) as s:
        return (
            await s.execute(select(MessageThread).where(MessageThread.id == thread_id))
        ).scalar_one()


async def test_a_conversation_is_linked_and_classified_in_shadow_and_compared(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    env = await make_env(ws)
    await set_mode(client, ws, "smart_inbox", "shadow")
    graph = gated(env)
    env.harness.a.push(
        "intake_classify",
        classification(
            evidence=["could you share the status of container CSQU3054383?"],
            summary="Asks for the status of container CSQU3054383",
        ),
    )
    stored = await env.ingest(QUERY, subject="Container status")
    assert stored.message_id is not None
    before = await effects(ws)
    outcome = await graph.run(env.ctx, stored.message_id)
    assert len(outcome.shadow_run_ids) == 2
    assert outcome.analysis_id is None
    assert outcome.approval_ids == ()
    assert len(env.harness.a.calls) == 1  # the model was called, inside the shadow scope

    # The inbox shows the message as it would with Smart inbox off.
    assert await effects(ws) == before
    async with tenant_session(env.ctx, ws.sessions) as s:
        assert (await s.execute(select(MessageAnalysis))).scalars().first() is None
        types = set((await s.execute(select(DomainEvent.type))).scalars())
    assert not {"inbox.message_analysed", "inbox.thread_linked"} & types
    [link_run] = await runs(ws, ShadowJob.INTAKE_LINKING)
    t = await thread(ws, link_run.subject_id)
    assert t.link_status == LinkStatus.NEEDS_LINKING.value
    assert (t.shipment_id, t.summary, t.held, t.risk_flags) == (None, None, False, [])

    shipment = env.seeded.shipments["exp418"]
    assert link_run.output["decision"] == "auto_linked"
    assert link_run.output["target_id"] == str(shipment)
    [intent_run] = await runs(ws, ShadowJob.INTAKE_INTENT)
    assert intent_run.output["intent"] == "query"
    assert intent_run.model is not None
    assert intent_run.prompt_version == "v1"
    assert intent_run.ai_run_ids

    # A redelivered task is a no-op: no second model call, no second run.
    again = await graph.run(env.ctx, stored.message_id)
    assert again.skipped
    assert len(env.harness.a.calls) == 1
    assert len(await runs(ws)) == 2

    # The person links the conversation to the same shipment and replies.
    r = await client.post(
        f"/api/v1/inbox/threads/{t.id}/link",
        json={"shipment_id": str(shipment)},
        headers=ws.headers(),
    )
    assert r.status_code == 200, r.text
    reply = await client.post(
        f"/api/v1/inbox/threads/{t.id}/replies",
        json={"body": "The container sailed; ETA is on track.", "confirm_first_contact": True},
        headers=ws.headers(),
    )
    assert reply.status_code == 201, reply.text

    report = await compare_and_rollup(ws, clock.now() + timedelta(minutes=5))
    assert report.compared == 2
    [linked] = await matches(ws, ShadowJob.INTAKE_LINKING)
    assert (linked.verdict, linked.critical_error) == ("match", False)
    [answered] = await matches(ws, ShadowJob.INTAKE_INTENT)
    assert answered.verdict == "match"
    assert answered.details["first_action"] == "reply"


@pytest.mark.usefixtures("whatsapp_feature_enabled")
async def test_an_rfq_creates_nothing_in_shadow_and_the_persons_enquiry_is_the_answer(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    env = await make_env(ws)
    await set_mode(client, ws, "smart_inbox", "shadow")
    graph = gated(env)
    env.harness.a.push("message_translate", translation())
    env.harness.a.push("intake_classify", classification(intent="rfq", evidence=["jeera chahiye"]))
    stored = await env.ingest(
        "Bhai 25 MT jeera chahiye, rate bhejo jaldi.",
        sender="+919810000001",
        channel=ThreadChannel.WHATSAPP,
    )
    assert stored.message_id is not None
    before = await effects(ws)
    outcome = await graph.run(env.ctx, stored.message_id)
    assert outcome.shadow_run_ids
    assert await effects(ws) == before  # no requirement, no card, no approval
    # The English rendering is used, never stored.
    assert not [k for k in env.storage.objects if "translations" in k]
    [intent_run] = await runs(ws, ShadowJob.INTAKE_INTENT)
    assert intent_run.output["create_requirement"] is True

    # The person enters the enquiry by hand from the message.
    customer = env.seeded.parties["delhi"]
    r = await client.post(
        "/api/v1/orders/requirements",
        json={
            "customer_id": str(customer),
            "source_channel": "whatsapp",
            "source_message_id": str(stored.message_id),
        },
        headers=ws.headers(),
    )
    assert r.status_code == 201, r.text
    await compare_and_rollup(ws, clock.now() + timedelta(minutes=5))
    [m] = await matches(ws, ShadowJob.INTAKE_INTENT)
    assert m.verdict == "match"
    assert m.details["first_action"] == "enquiry"


async def test_with_smart_inbox_off_nothing_is_analysed_or_recorded(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    env = await make_env(ws)
    r = await client.put(
        "/api/v1/ai/features/smart_inbox", json={"mode": "off"}, headers=ws.headers()
    )
    assert r.status_code == 200, r.text
    graph = gated(env)
    stored = await env.ingest(QUERY)
    assert stored.message_id is not None
    outcome = await graph.run(env.ctx, stored.message_id)
    assert outcome.skipped
    assert await runs(ws) == []
    assert env.harness.a.calls == []


async def test_ingest_queues_the_analysis_in_shadow_but_not_when_off(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    """The ingest worker's hook: shadow still analyses (unseen); off does not."""
    from app.clients.queue.fake import FakeTaskQueue
    from app.core.intake_constants import INTAKE_TASK
    from app.services.intake_service import IngestOutcome

    class Stored:
        def __init__(self, message_id: uuid.UUID) -> None:
            self.message_id = message_id

        async def ingest_event(self, *args: object, **kw: object) -> IngestOutcome:
            return IngestOutcome(message_id=self.message_id, duplicate=False, held=False)

    from app.core import tenancy

    message_id = uuid.uuid4()
    for mode, queued in (("shadow", True), ("off", False)):
        r = await client.put(
            "/api/v1/ai/features/smart_inbox", json={"mode": mode}, headers=ws.headers()
        )
        assert r.status_code == 200, r.text
        queue = FakeTaskQueue()
        with tenancy.use(sys_ctx(ws)):
            await ingest_message_body(
                Stored(message_id),  # type: ignore[arg-type]
                event_key="k",
                connection_id=str(uuid.uuid4()),
                queue=queue,
                features=AIFeatureGate.on(ws.sessions),
            )
        assert [t.task == INTAKE_TASK for t in queue.enqueued] == ([True] if queued else [])
