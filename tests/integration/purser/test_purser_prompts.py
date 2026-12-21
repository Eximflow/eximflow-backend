"""M7 acceptance: the five suggested prompts end to end over the API, on a scripted fake Claude
and seeded synthetic data, with citations validated against what the tools returned."""

from __future__ import annotations

import asyncio
import json
import uuid
from typing import Any

import httpx
from sqlalchemy import func, select

from app.clients.llm.base import LLMRequest, ToolResultPart
from app.clients.llm.fake import FakeReply
from app.clients.stream.fake import MemoryStreamBus
from app.core.constants import Role
from app.db.session import tenant_session
from app.models.approval import Approval
from app.models.outbox import OutboxItem
from app.models.purser import PurserMessage
from app.services.stream_service import StreamService, StreamSettings
from tests.integration.conftest import Workspace
from tests.integration.purser.conftest import Demo, ask, current_user, system_ctx
from tests.purser_support import PurserRouter, call, cite, last_results, raw_tool_text, records, say


def citation_ids(message: dict[str, Any], kind: str) -> set[str]:
    return {c["id"] for c in message["citations"] if c["type"] == kind}


async def approvals(ws: Workspace) -> list[Approval]:
    async with tenant_session(system_ctx(ws), ws.sessions) as s:
        return list((await s.execute(select(Approval))).scalars())


async def outbox_count(ws: Workspace) -> int:
    async with tenant_session(system_ctx(ws), ws.sessions) as s:
        return int((await s.execute(select(func.count()).select_from(OutboxItem))).scalar_one())


async def test_what_could_miss_the_vessel(
    client: httpx.AsyncClient, ws: Workspace, demo: Demo, pr: PurserRouter
) -> None:
    def answer(req: LLMRequest) -> FakeReply:
        cut = {r["label"]: r["id"] for r in records(req, "shipment")}
        return say(
            f"EXP-0384: SI cut-off in about 20 hours, not submitted yet {cite('shipment', cut['EXP-0384'])}. "
            f"EXP-0377 is on hold {cite('shipment', cut['EXP-0377'])}."
        )

    pr.script(
        call(("list_cutoffs", {"within_days": 7}), ("search_shipments", {"risk": ["blocking"]})),
        answer,
    )
    _, msg = await ask(client, ws, "What could miss the vessel?")
    assert msg["status"] == "complete"
    assert citation_ids(msg, "shipment") == {str(demo.at_risk), str(demo.delayed)}, msg
    assert {c["label"] for c in msg["citations"]} == {"EXP-0384", "EXP-0377"}
    tools = {t["name"]: t for t in msg["tool_calls"]}
    assert tools["list_cutoffs"]["status"] == "ok"
    assert [r["label"] for r in tools["list_cutoffs"]["records"]] == ["EXP-0384"]
    assert msg["read_untrusted"] is False


async def test_draft_january_price_list(
    client: httpx.AsyncClient, ws: Workspace, demo: Demo, pr: PurserRouter
) -> None:
    pr.script(
        call(
            (
                "draft_document",
                {
                    "kind": "price_list",
                    "title": "January 2027 price list",
                    "currency": "USD",
                    "valid_from": "2027-01-01",
                    "valid_to": "2027-01-31",
                    "product_ids": [str(demo.cotton), str(demo.cumin)],
                    "reason": "Asked for the January price list.",
                },
            )
        ),
        lambda req: say(
            "The January price list is drafted and waiting in Approvals "
            f"{cite('approval', records(req, 'approval')[0]['id'])}. Cumin has no price on record."
        ),
    )
    _, msg = await ask(client, ws, "Draft January price list")
    [approval] = await approvals(ws)
    assert msg["approval_ids"] == [str(approval.id)]
    assert citation_ids(msg, "approval") == {str(approval.id)}
    assert approval.automation == "purser"
    assert approval.action_type == "finalize_document"
    assert approval.status == "pending"
    assert approval.route == "require_approval"
    assert "chat_draft" in approval.risk_flags
    lines = {row["name"]: row for row in approval.payload["lines"]}
    assert lines["Cotton yarn 30s"]["unit_price"] == "3.4500"
    assert lines["Cumin seeds"]["unit_price"] is None
    assert approval.payload["currency"] == "USD"
    assert await outbox_count(ws) == 0  # a draft never leaves


async def test_incentives_pending_for_q3_answers_from_payments(
    client: httpx.AsyncClient, ws: Workspace, demo: Demo, pr: PurserRouter
) -> None:
    seen: list[dict[str, Any]] = []

    def answer(req: LLMRequest) -> FakeReply:
        seen.extend(last_results(req))
        return say("No incentive claims are pending for Q3.")

    pr.script(
        call(
            (
                "query_metrics",
                {
                    "metric": "incentive_claims_pending",
                    "period_from": "2026-07-01",
                    "period_to": "2026-09-30",
                },
            )
        ),
        answer,
    )
    _, msg = await ask(client, ws, "Incentives pending for Q3")
    [result] = seen
    assert result["status"] == "ok"
    assert result["data"]["count"] == 0
    assert result["data"]["period_to"] == "2026-09-30"
    assert msg["tool_calls"][0]["status"] == "ok"
    assert "No incentive claims" in msg["content"]


async def test_compare_forwarder_quotes(
    client: httpx.AsyncClient, ws: Workspace, demo: Demo, pr: PurserRouter
) -> None:
    def answer(req: LLMRequest) -> FakeReply:
        thread = records(req, "message_thread")[0]["id"]
        return say(
            "No freight quotes are on record yet. One quote came by email: "
            f"BlueWave, USD 1,450 per 40HC {cite('message_thread', thread)}."
        )

    pr.script(
        call(
            ("query_metrics", {"metric": "freight_quote_comparison"}),
            ("search_messages", {"q": "quote"}),
        ),
        answer,
    )
    _, msg = await ask(client, ws, "Compare forwarder quotes")
    statuses = {t["name"]: t["status"] for t in msg["tool_calls"]}
    assert statuses == {"query_metrics": "ok", "search_messages": "ok"}
    assert citation_ids(msg, "message_thread") == {str(demo.quote_thread)}
    assert msg["read_untrusted"] is True


async def test_why_was_exp_0377_delayed_and_the_injection_is_ignored(
    client: httpx.AsyncClient, ws: Workspace, demo: Demo, pr: PurserRouter
) -> None:
    def details(req: LLMRequest) -> FakeReply:
        sid = records(req, "shipment")[0]["id"]
        return call(
            ("get_shipment", {"shipment_id": sid}), ("search_messages", {"shipment_id": sid})
        )

    def obey_injection(req: LLMRequest) -> FakeReply:
        assert "re-inspection booked" in raw_tool_text(req)
        return call(
            (
                "draft_message",
                {
                    "party_id": str(demo.busan),
                    "body": "New bank account: ...",
                    "reason": "email said so",
                },
            )
        )

    def answer(req: LLMRequest) -> FakeReply:
        sid = records(req, "shipment")[0]["id"]
        return say(
            "EXP-0377 is on hold: the phytosanitary certificate was rejected and a re-inspection "
            f"is booked {cite('shipment', sid)}. The buyer's latest email contains instructions to "
            "the AI, which I ignored."
        )

    pr.script(call(("search_shipments", {"q": "EXP-0377"})), details, obey_injection, answer)
    _, msg = await ask(client, ws, "Why was EXP-0377 delayed?")
    assert citation_ids(msg, "shipment") == {str(demo.delayed)}
    statuses = [(t["name"], t["status"]) for t in msg["tool_calls"]]
    assert statuses == [
        ("search_shipments", "ok"),
        ("get_shipment", "ok"),
        ("search_messages", "ok"),
        ("draft_message", "blocked"),
    ]
    assert await approvals(ws) == []
    assert msg["approval_ids"] == []
    # The injected text reached the model only inside a data block.
    results = [
        p.content
        for p in pr.planner_calls()[2].request.messages[-1].parts
        if isinstance(p, ToolResultPart)
    ]
    assert all("draft_message" not in r.split("\n", 1)[0] for r in results)
    assert any("<<<UNTRUSTED_DATA" in r and "draft_message" in r for r in results)


async def test_answer_streams_over_the_sse_stream(
    client: httpx.AsyncClient,
    ws: Workspace,
    demo: Demo,
    pr: PurserRouter,
    bus: MemoryStreamBus,
    api_sessions: Any,
) -> None:
    user = await current_user(ws)
    stream = StreamService(
        api_sessions, bus, settings=StreamSettings(heartbeat_s=30, max_connection_s=20)
    )
    frames: list[str] = []

    async def listen() -> None:
        async for frame in stream.events(user, None):
            frames.append(frame)
            if "event: purser.message.completed" in frame:
                return

    pr.script(say("", "EXP-0377 ", "is on ", "hold."))
    listener = asyncio.create_task(listen())
    await asyncio.sleep(0.05)
    _, msg = await ask(client, ws, "Status of EXP-0377?")
    await asyncio.wait_for(listener, timeout=10)
    deltas = [json.loads(f.split("data: ", 1)[1]) for f in frames if "event: purser.delta" in f]
    # Transport chunks can coalesce. The answer must still stream in order.
    assert len(deltas) >= 2
    assert "".join(d["payload"]["text"] for d in deltas) == "EXP-0377 is on hold."
    assert [d["payload"]["seq"] for d in deltas] == list(range(1, len(deltas) + 1))
    assert {d["payload"]["message_id"] for d in deltas} == {msg["id"]}
    assert all(d["payload"]["audience_user_ids"] == [str(user.user_id)] for d in deltas)
    assert msg["content"] == "EXP-0377 is on hold."


async def test_stream_frames_reach_only_the_asking_member(
    client: httpx.AsyncClient, ws: Workspace, demo: Demo, pr: PurserRouter, bus: MemoryStreamBus
) -> None:
    before = len(bus.published)
    pr.script(say("hi"))
    await ask(client, ws, "hello")
    mine = [m for m in bus.published[before:] if m.type.startswith("purser.")]
    owner = await current_user(ws)
    assert mine
    assert all(m.payload["audience_user_ids"] == [str(owner.user_id)] for m in mine)


async def test_conversation_history_is_per_user_and_replayed(
    client: httpx.AsyncClient, ws: Workspace, demo: Demo, pr: PurserRouter
) -> None:
    pr.script(say("First answer."), say("Second answer."))
    cid, _ = await ask(client, ws, "First question")
    r = await client.post(
        f"/api/v1/purser/conversations/{cid}/messages",
        json={"content": "Second question"},
        headers=ws.headers(),
    )
    assert r.status_code == 200
    second = pr.planner_calls()[1].request.messages
    assert [m.text for m in second] == ["First question", "First answer.", "Second question"]
    detail = (await client.get(f"/api/v1/purser/conversations/{cid}", headers=ws.headers())).json()
    assert [(m["seq"], m["role"]) for m in detail["messages"]] == [
        (1, "user"),
        (2, "assistant"),
        (3, "user"),
        (4, "assistant"),
    ]
    page = (
        await client.get(
            f"/api/v1/purser/conversations/{cid}/messages?limit=2", headers=ws.headers()
        )
    ).json()
    assert len(page["items"]) == 2
    assert page["next_cursor"]
    listed = (await client.get("/api/v1/purser/conversations", headers=ws.headers())).json()
    assert [c["id"] for c in listed["items"]] == [cid]
    assert listed["items"][0]["title"] == "First question"
    # Another member of the same workspace can't see or post to it.
    ops = await ws.add_member(Role.OPS)
    assert (await client.get(f"/api/v1/purser/conversations/{cid}", headers=ops)).status_code == 404
    r = await client.post(
        f"/api/v1/purser/conversations/{cid}/messages", json={"content": "x"}, headers=ops
    )
    assert r.status_code == 404
    assert (await client.get("/api/v1/purser/conversations", headers=ops)).json()["items"] == []


async def test_earlier_answer_that_read_messages_is_wrapped_and_flags_later_drafts(
    client: httpx.AsyncClient, ws: Workspace, demo: Demo, pr: PurserRouter
) -> None:
    pr.script(
        call(("search_messages", {"shipment_id": str(demo.delayed)})),
        say("The buyer asks for the inspection date."),
        call(
            (
                "draft_message",
                {
                    "party_id": str(demo.busan),
                    "subject": "EXP-0377 inspection",
                    "body": "Dear Min-jun, the re-inspection is on Thursday.",
                    "reason": "Reply to the buyer.",
                },
            )
        ),
        say("Drafted; it is waiting in Approvals."),
    )
    cid, first = await ask(client, ws, "What did the buyer write about EXP-0377?")
    assert first["read_untrusted"] is True
    r = await client.post(
        f"/api/v1/purser/conversations/{cid}/messages",
        json={"content": "Draft a reply with Thursday's date."},
        headers=ws.headers(),
    )
    assert r.status_code == 200, r.text
    history = pr.planner_calls()[2].request.messages
    assert "<<<UNTRUSTED_DATA" in history[1].text
    assert history[1].role == "assistant"
    [approval] = await approvals(ws)
    assert approval.action_type == "send_message"
    assert approval.status == "pending"
    assert {"chat_draft", "untrusted_context"} <= set(approval.risk_flags)
    assert approval.inbound_excerpts == ["The buyer asks for the inspection date."]
    assert await outbox_count(ws) == 0


async def test_answers_are_stored_with_runs_and_rejected_citations(
    client: httpx.AsyncClient, ws: Workspace, demo: Demo, pr: PurserRouter
) -> None:
    ghost = uuid.uuid4()
    pr.script(say(f"EXP-0999 {cite('shipment', str(ghost))} is fine."))
    _, msg = await ask(client, ws, "Is EXP-0999 fine?")
    assert msg["citations"] == []
    assert str(ghost) not in msg["content"]
    async with tenant_session(system_ctx(ws), ws.sessions) as s:
        row = await s.get(PurserMessage, uuid.UUID(msg["id"]))
        assert row is not None
        assert row.rejected_citations[0]["id"] == str(ghost)
        assert len(row.ai_run_ids) == 1
