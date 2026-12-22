# ruff: noqa: F811
"""Suggest, approve, change the product, reject: the two halves of HS classification together
(ADR 0084 amendment 2), on the real database with a fake model."""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from tests.integration.conftest import Workspace
from tests.integration.products.support import PRODUCTS, code, match, ok
from tests.integration.products.test_hs_suggestion_api import TASK, choose, shrimp
from tests.integration.test_ai_drafts_api import (  # noqa: F401 - fixtures
    FakeLLMProvider,
    FakeStorage,
    app,
    deployment,
    fake_llm,
    storage,
)


@pytest.fixture(autouse=True)
def hs_on(deployment: Any) -> None:
    deployment(AI_HS_CLASSIFICATION_ENABLED="true")


async def test_suggest_approve_and_review_again(
    client: httpx.AsyncClient, ws: Workspace, fake_llm: FakeLLMProvider
) -> None:
    h = ws.headers()
    p = await shrimp(client, ws, name="Frozen vannamei shrimp (synthetic)")
    base = f"{PRODUCTS}/{p['id']}/hs-classification"

    async def overview() -> dict[str, Any]:
        return await ok(await client.get(base, params={"country": "IN"}, headers=h))

    async def decide(status: int = 201, **body: Any) -> httpx.Response:
        headers = h | (match(body.pop("version")) if "version" in body else {})
        r = await client.post(f"{base}/decisions", json={"country": "IN", **body}, headers=headers)
        assert r.status_code == status, r.text
        return r

    fake_llm.push(TASK, choose("03061720", "03061790"))
    run = await ok(await client.post(f"{base}/runs", json={"country": "IN"}, headers=h), 201)
    before = await overview()
    assert before["latest_run"] == run
    assert (before["classification"], before["decisions"]) == (None, [])  # nothing saved yet

    # A line that was not offered can't be approved; an offered one can.
    r = await decide(422, outcome="approved", run_id=run["id"], code="03061740")
    assert code(r) == "hs_code_not_offered"
    done = (await decide(outcome="approved", run_id=run["id"], code="03061720")).json()
    assert done["classification"]["export_tariff"]["code"] == "03061720"
    version = done["classification"]["version"]
    after = await overview()
    assert [d["code"] for d in after["decisions"]] == ["03061720"]
    assert after["review_reasons"] == []

    # A material fact changes: review reopens, the old suggestion is stale, the code stays.
    current = await client.get(f"{PRODUCTS}/{p['id']}", headers=h)
    r = await client.patch(
        f"{PRODUCTS}/{p['id']}",
        json={"name": "Frozen black tiger shrimp (synthetic)"},
        headers=h | {"If-Match": current.headers["etag"]},
    )
    assert r.status_code == 200, r.text
    changed = await overview()
    assert changed["review_reasons"] == ["facts_changed"]
    assert changed["classification"]["export_tariff"]["code"] == "03061720"
    r = await decide(409, outcome="approved", run_id=run["id"], code="03061790", version=version)
    assert code(r) == "hs_run_stale"

    fake_llm.push(TASK, choose("03061740"))
    again = await ok(await client.post(f"{base}/runs", json={"country": "IN"}, headers=h), 201)
    await decide(outcome="rejected", run_id=again["id"], reason="Species to be confirmed")
    last = await overview()
    assert [d["outcome"] for d in last["decisions"]] == ["rejected", "approved"]
    assert last["classification"]["export_tariff"]["code"] == "03061720"
