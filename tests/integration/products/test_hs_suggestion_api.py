# ruff: noqa: F811
"""`POST /products/{id}/hs-classification/runs` on the real database with a fake model (ADR 0084
amendment 2): the switches, access, tenant isolation, and the run that is stored."""

from __future__ import annotations

import re
import uuid
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from app.clients.llm.base import LLMRequest, ProviderUnavailableError
from app.clients.llm.fake import FakeReply
from app.core.constants import Role
from app.db.session import tenant_session
from app.models.ai_run import AIRun
from app.models.audit import DomainEvent
from app.models.hs_classification import HsClassificationRun
from app.schemas.hs_classification import HsRunRead
from app.services.hs_run_read import run_read
from tests.integration.conftest import Workspace
from tests.integration.products.support import API, PRODUCTS, match, ok, product
from tests.integration.sales.support import problem
from tests.integration.test_ai_drafts_api import (  # noqa: F401 - fixtures
    FakeLLMProvider,
    FakeStorage,
    app,
    deployment,
    fake_llm,
    storage,
    sys_ctx,
)

TASK = "hs_rank"
ASK: dict[str, Any] = {"country": "IN", "on": "2026-12-22"}


@pytest.fixture(autouse=True)
def hs_on(deployment: Any) -> None:
    deployment(AI_HS_CLASSIFICATION_ENABLED="true")


def url(product_id: str) -> str:
    return f"{PRODUCTS}/{product_id}/hs-classification/runs"


async def shrimp(client: httpx.AsyncClient, ws: Workspace, **kw: Any) -> dict[str, Any]:
    body = {"name": "Frozen shrimp (synthetic)", "category": "other", **kw}
    return await product(client, ws, **{"hs_code": None, "hs_country": None, **body})


def choose(*codes: str) -> Any:
    """A reply that picks lines by the ids the prompt gave them."""

    def reply(request: LLMRequest) -> FakeReply:
        ids = {code: id_ for id_, code in re.findall(r"^(c\d+) \| (\d+) \|", request.system, re.M)}
        options = [
            {
                "candidate_id": ids.get(code, code),
                "why": "It fits what is stated.",
                "supporting": ["f1"],
                "opposing": [],
                "unresolved": ["The species."],
                "confidence": 0.9,
            }
            for code in codes
        ]
        return FakeReply(output={"options": options, "question": None})

    return reply


async def stored(ws: Workspace) -> list[HsClassificationRun]:
    async with tenant_session(sys_ctx(ws), ws.sessions) as s:
        stmt = select(HsClassificationRun).order_by(HsClassificationRun.created_at)
        rows = list((await s.execute(stmt)).scalars())
        s.expunge_all()
        return rows


async def test_a_run_offers_lines_in_force_and_is_stored(
    client: httpx.AsyncClient, ws: Workspace, fake_llm: FakeLLMProvider
) -> None:
    p = await shrimp(client, ws)
    fake_llm.push(TASK, choose("03061790", "03061799"))
    r = await client.post(url(p["id"]), json=ASK, headers=ws.headers())
    body = await ok(r, 201)
    assert (body["state"], body["reason"], body["question"]) == ("options", None, None)
    [offered] = body["options"]  # 03061799 is no candidate
    assert offered["line"]["code"] == "03061790"
    assert offered["confidence"] == 0.7

    [row] = await stored(ws)
    assert run_read(row) == HsRunRead.model_validate(body)
    assert row.candidates == [
        "03061711", "03061719", "03061720", "03061730", "03061740", "03061750", "03061790",
    ]  # fmt: skip
    assert row.created_by == ws.owner_id
    async with tenant_session(sys_ctx(ws), ws.sessions) as s:
        run = (await s.execute(select(AIRun).where(AIRun.task == TASK))).scalar_one()
        assert run.id == row.ai_run_id
        events = select(DomainEvent).where(DomainEvent.type == "product.hs_suggestion_run")
        event = (await s.execute(events)).scalar_one()
        assert (event.subject_id, event.payload["run_id"]) == (uuid.UUID(p["id"]), str(row.id))
    # The product itself is as it was.
    after = await ok(await client.get(f"{PRODUCTS}/{p['id']}", headers=ws.headers()))
    assert (after["hs_code"], after["version"]) == (None, p["version"])


async def test_sql_retrieval_by_trade_name_heading_and_date(
    client: httpx.AsyncClient, ws: Workspace, fake_llm: FakeLLMProvider
) -> None:
    cases = [
        ("Prawns, whole", "2026-12-22", "030617", 7),  # siblings named "scampi" come too
        ("Jeera", "2026-12-22", "0909", 2),
        ("Basmati rice", "2025-04-30", "100630", 3),
        ("Basmati rice", "2025-05-01", "100630", 6),
    ]
    for name, on, prefix, count in cases:
        p = await shrimp(client, ws, name=name)
        fake_llm.push(TASK, choose(prefix))
        await ok(await client.post(url(p["id"]), json={**ASK, "on": on}, headers=ws.headers()), 201)
        row = next(r for r in await stored(ws) if str(r.product_id) == p["id"])
        assert len(row.candidates) == count, (name, on, row.candidates)
        assert all(c.startswith(prefix) for c in row.candidates)


async def test_no_model_is_called_when_our_data_settles_it(
    client: httpx.AsyncClient, ws: Workspace, fake_llm: FakeLLMProvider
) -> None:
    p = await shrimp(client, ws)
    r = await client.post(url(p["id"]), json={**ASK, "country": "DE"}, headers=ws.headers())
    body = await ok(r, 201)
    assert (body["state"], body["reason"]) == ("unresolved", "country_not_loaded")
    assert "Classification tab" in body["message"]
    p = await shrimp(client, ws, name="Unobtainium")
    body = await ok(await client.post(url(p["id"]), json=ASK, headers=ws.headers()), 201)
    assert body["reason"] == "no_suitable_line"
    assert fake_llm.calls == []


async def test_provider_down_or_talking_nonsense_is_unresolved(
    client: httpx.AsyncClient, ws: Workspace, fake_llm: FakeLLMProvider
) -> None:
    p = await shrimp(client, ws)
    down = ProviderUnavailableError("anthropic", "m", "down")
    for replies in ([down] * 4, ["not json"] * 4):
        fake_llm.push(TASK, *replies)
        body = await ok(await client.post(url(p["id"]), json=ASK, headers=ws.headers()), 201)
        assert (body["state"], body["reason"]) == ("unresolved", "suggestion_unavailable")
    assert len(await stored(ws)) == 2


async def test_404_while_the_deployment_switch_is_off(
    client: httpx.AsyncClient, ws: Workspace, fake_llm: FakeLLMProvider, deployment: Any
) -> None:
    p = await shrimp(client, ws)
    # The switch of Draft with AI (#97) is a separate one and does not open this.
    deployment(AI_HS_CLASSIFICATION_ENABLED="false", AI_HS_SUGGEST_ENABLED="true")
    r = await client.post(url(p["id"]), json=ASK, headers=ws.headers())
    assert r.status_code == 404
    assert (fake_llm.calls, await stored(ws)) == ([], [])


async def test_409_while_the_workspace_has_the_feature_off(
    client: httpx.AsyncClient, ws: Workspace, fake_llm: FakeLLMProvider
) -> None:
    p = await shrimp(client, ws)
    feature = f"{API}/ai/features/form_drafts"
    await ok(await client.put(feature, json={"enabled": False}, headers=ws.headers()))
    r = await client.post(url(p["id"]), json=ASK, headers=ws.headers())
    problem(r, 409, "ai_feature_disabled")
    assert (fake_llm.calls, await stored(ws)) == ([], [])


async def test_other_workspaces_products_and_runs_are_invisible(
    client: httpx.AsyncClient, ws: Workspace, other_ws: Workspace, fake_llm: FakeLLMProvider
) -> None:
    theirs = await shrimp(client, other_ws)
    r = await client.post(url(theirs["id"]), json=ASK, headers=ws.headers())
    assert r.status_code == 404
    assert fake_llm.calls == []
    mine = await shrimp(client, ws)
    fake_llm.push(TASK, choose("03061790"))
    await ok(await client.post(url(mine["id"]), json=ASK, headers=ws.headers()), 201)
    assert len(await stored(ws)) == 1
    assert await stored(other_ws) == []


async def test_a_reader_may_not_ask_and_an_archived_product_is_refused(
    client: httpx.AsyncClient, ws: Workspace, fake_llm: FakeLLMProvider
) -> None:
    p = await shrimp(client, ws)
    viewer = await ws.add_member(Role.VIEWER)
    r = await client.post(url(p["id"]), json=ASK, headers=viewer)
    assert r.status_code == 403
    r = await client.delete(f"{PRODUCTS}/{p['id']}", headers=ws.headers() | match(p["version"]))
    assert r.status_code in (200, 204), r.text
    r = await client.post(url(p["id"]), json=ASK, headers=ws.headers())
    problem(r, 409, "subject_archived")
    assert (fake_llm.calls, await stored(ws)) == ([], [])
