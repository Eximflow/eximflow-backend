"""`GET /products/{id}/hs-classification` and `POST …/decisions` (ADR 0084 amendment 2). Runs are
inserted directly: what suggests them is tested on its own."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import date
from typing import Any

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import get_settings
from app.core.constants import Role
from app.db.session import tenant_session
from tests.integration.conftest import Workspace
from tests.integration.products.hs_support import context, hs_decision, hs_run
from tests.integration.products.support import (
    PRODUCTS,
    code,
    ensure_tariff_lines,
    match,
    ok,
    product,
)

pytestmark = pytest.mark.asyncio

SHRIMP, TIGER = "03061720", "03061740"
TABLES = ("hs_classification_runs", "hs_classification_decisions")


@pytest.fixture(autouse=True)
async def tariff_lines(owner_sessions: async_sessionmaker[AsyncSession]) -> None:
    await ensure_tariff_lines(owner_sessions)


@pytest.fixture(autouse=True)
def switched_on(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("AI_HS_CLASSIFICATION_ENABLED", "true")
    get_settings.cache_clear()
    yield
    monkeypatch.undo()
    get_settings.cache_clear()


def url(product_id: str) -> str:
    return f"{PRODUCTS}/{product_id}/hs-classification"


async def shrimp(client: httpx.AsyncClient, ws: Workspace) -> str:
    p = await product(
        client,
        ws,
        name="Frozen vannamei shrimp (synthetic)",
        category="other",
        hs_code="03061720",
    )
    return str(p["id"])


async def overview(
    client: httpx.AsyncClient, ws: Workspace, product_id: str, **params: Any
) -> dict[str, Any]:
    return await ok(
        await client.get(url(product_id), params={"country": "IN", **params}, headers=ws.headers())
    )


async def decide(
    client: httpx.AsyncClient,
    ws: Workspace,
    product_id: str,
    outcome: str,
    *,
    version: int | None = None,
    headers: dict[str, str] | None = None,
    **body: Any,
) -> httpx.Response:
    if outcome != "approved":
        body.setdefault("reason", "Broker's advice")
    h = dict(headers or ws.headers())
    if version is not None:
        h |= match(version)
    return await client.post(
        f"{url(product_id)}/decisions",
        json={"country": "IN", "outcome": outcome, **body},
        headers=h,
    )


async def test_approve_then_read_it_back(client: httpx.AsyncClient, ws: Workspace) -> None:
    pid = await shrimp(client, ws)
    empty = await overview(client, ws, pid)
    assert (empty["classification"], empty["latest_run"], empty["decisions"]) == (None, None, [])

    run = await hs_run(ws, pid, SHRIMP, TIGER)
    made = await ok(await decide(client, ws, pid, "approved", run_id=run, code="0306.17.20"), 201)
    assert made["classification"]["export_tariff"]["code"] == SHRIMP
    assert made["decision"]["decided_by"] == str(ws.owner_id)
    assert made["decision"]["description"] == "Shrimps, vannamei (Litopenaeus vannamei), frozen"

    o = await overview(client, ws, pid)
    assert o["classification"]["version"] == 1
    assert o["latest_run"]["id"] == run
    assert [x["line"]["code"] for x in o["latest_run"]["options"]] == [SHRIMP, TIGER]
    assert o["decisions"] == [made["decision"]]
    assert o["review_reasons"] == []

    history = await ok(
        await client.get(
            "/api/v1/audit",
            params={"subject_type": "product", "subject_id": pid},
            headers=ws.headers(),
        )
    )
    fields = {d["field"] for e in history["items"] for d in e.get("diffs", [])}
    assert {"classification.IN.export_code", "hs_decision.IN.outcome"} <= fields


async def test_if_match_and_import_code_and_notes(client: httpx.AsyncClient, ws: Workspace) -> None:
    pid = await shrimp(client, ws)
    await ok(
        await client.put(
            f"{PRODUCTS}/{pid}/classifications/IN",
            json={"export_code": SHRIMP, "import_code": SHRIMP, "notes": "As per broker"},
            headers=ws.headers(),
        ),
        201,
    )
    assert (await decide(client, ws, pid, "corrected", code=TIGER)).status_code == 428
    assert (await decide(client, ws, pid, "corrected", code=TIGER, version=9)).status_code == 412
    made = await ok(await decide(client, ws, pid, "corrected", code=TIGER, version=1), 201)
    c = made["classification"]
    assert (c["export_tariff"]["code"], c["import_tariff"]["code"]) == (TIGER, SHRIMP)
    assert (c["notes"], c["version"]) == ("As per broker", 2)
    assert made["decision"]["previous_code"] == SHRIMP
    # The same request again: the version moved on, and there is still one decision.
    assert (await decide(client, ws, pid, "corrected", code=TIGER, version=1)).status_code == 412
    assert len((await overview(client, ws, pid))["decisions"]) == 1


async def test_refused_and_rejected_decisions_leave_the_approved_code(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    pid = await shrimp(client, ws)
    first = await hs_run(ws, pid, SHRIMP)
    await ok(await decide(client, ws, pid, "approved", run_id=first, code=SHRIMP), 201)
    for bad, expected in (
        ("030617", "hs_code_not_full"),
        ("03061799", "hs_code_not_in_force"),
        ("10063020", "hs_code_not_in_force"),
        ("29054400", "hs_code_unconfirmed"),
    ):
        r = await decide(client, ws, pid, "corrected", code=bad, version=1)
        assert (r.status_code, code(r)) == (422, expected), r.text
    r = await decide(client, ws, pid, "approved", run_id=first, code=TIGER, version=1)
    assert (r.status_code, code(r)) == (422, "hs_code_not_offered")

    second = await hs_run(ws, pid, TIGER)
    await ok(await decide(client, ws, pid, "rejected", run_id=second), 201)
    r = await decide(client, ws, pid, "rejected", run_id=second)
    assert (r.status_code, code(r)) == (409, "hs_run_already_rejected")
    o = await overview(client, ws, pid)
    assert (o["classification"]["export_tariff"]["code"], o["classification"]["version"]) == (
        SHRIMP,
        1,
    )
    assert [d["outcome"] for d in o["decisions"]] == ["rejected", "approved"]


async def test_a_withdrawn_line_can_be_decided_for_its_own_date(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    pid = await shrimp(client, ws)
    day = date(2025, 4, 30)
    run = await hs_run(ws, pid, "10063020", on=day)
    body = {"run_id": run, "code": "10063020"}
    r = await decide(client, ws, pid, "approved", **body)
    assert (r.status_code, code(r)) == (422, "hs_run_date_mismatch")
    await ok(await decide(client, ws, pid, "approved", on="2025-04-30", **body), 201)
    assert (await overview(client, ws, pid, on="2025-04-30"))["review_reasons"] == []
    assert (await overview(client, ws, pid))["review_reasons"] == ["line_not_in_force"]


async def test_a_changed_product_makes_the_run_stale_and_reopens_review(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    pid = await shrimp(client, ws)
    run = await hs_run(ws, pid, SHRIMP)
    await ok(await decide(client, ws, pid, "approved", run_id=run, code=SHRIMP), 201)
    await ok(
        await client.patch(
            f"{PRODUCTS}/{pid}", json={"grade": "Broken"}, headers={**ws.headers(), **match(1)}
        )
    )
    r = await decide(client, ws, pid, "approved", run_id=run, code=SHRIMP, version=1)
    assert (r.status_code, code(r)) == (409, "hs_run_stale")
    assert (await overview(client, ws, pid))["review_reasons"] == ["facts_changed"]


async def test_archived_product(client: httpx.AsyncClient, ws: Workspace) -> None:
    pid = await shrimp(client, ws)
    run = await hs_run(ws, pid, SHRIMP)
    await ok(await client.delete(f"{PRODUCTS}/{pid}", headers={**ws.headers(), **match(1)}), 204)
    r = await decide(client, ws, pid, "approved", run_id=run, code=SHRIMP)
    assert (r.status_code, code(r)) == (409, "subject_archived")


async def test_permissions(client: httpx.AsyncClient, ws: Workspace) -> None:
    pid = await shrimp(client, ws)
    run = await hs_run(ws, pid, SHRIMP)
    viewer = await ws.add_member(Role.VIEWER)
    sales = await ws.add_member(Role.SALES)
    body = {"run_id": run, "code": SHRIMP}
    assert (await decide(client, ws, pid, "approved", headers=viewer, **body)).status_code == 403
    assert (await client.get(url(pid), params={"country": "IN"}, headers=viewer)).status_code == 200
    await ok(await decide(client, ws, pid, "approved", headers=sales, **body), 201)


async def test_off_until_switched_on(
    client: httpx.AsyncClient, ws: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    pid = await shrimp(client, ws)
    monkeypatch.setenv("AI_HS_CLASSIFICATION_ENABLED", "false")
    get_settings.cache_clear()
    r = await client.get(url(pid), params={"country": "IN"}, headers=ws.headers())
    assert r.status_code == 404
    assert (await decide(client, ws, pid, "corrected", code=SHRIMP)).status_code == 404
    # The manual way is unaffected, and nothing was saved by the refused decision.
    await ok(
        await client.put(
            f"{PRODUCTS}/{pid}/classifications/IN",
            json={"export_code": SHRIMP},
            headers=ws.headers(),
        ),
        201,
    )


async def test_another_workspace_sees_and_decides_nothing(
    client: httpx.AsyncClient, ws: Workspace, other_ws: Workspace
) -> None:
    pid = await shrimp(client, ws)
    run = await hs_run(ws, pid, SHRIMP)
    other = other_ws.headers()
    r = await client.get(url(pid), params={"country": "IN"}, headers=other)
    assert r.status_code == 404
    r = await decide(client, ws, pid, "approved", headers=other, run_id=run, code=SHRIMP)
    assert r.status_code == 404
    # Nor can it use this workspace's run on a product of its own.
    own = await shrimp(client, other_ws)
    r = await decide(client, other_ws, own, "approved", run_id=run, code=SHRIMP)
    assert (r.status_code, code(r)) == (404, "hs_run_not_found")
    assert (await overview(client, ws, pid))["decisions"] == []


@pytest.mark.parametrize("table", TABLES)
async def test_no_row_can_be_written_for_another_workspace(
    client: httpx.AsyncClient, ws: Workspace, other_ws: Workspace, table: str
) -> None:
    pid = await shrimp(client, ws)
    await hs_run(ws, pid, SHRIMP)
    await hs_decision(ws, pid)
    with pytest.raises(DBAPIError, match="row-level security"):
        async with tenant_session(context(ws), ws.sessions) as s:
            await s.execute(
                # A copy of our own row under the other workspace's id (history can't be updated).
                text(
                    f"INSERT INTO {table} SELECT (jsonb_populate_record(t, jsonb_build_object("
                    " 'id', gen_random_uuid(), 'tenant_id', CAST(:other AS text)))).*"
                    f" FROM {table} t"
                ),
                {"other": str(other_ws.tenant_id)},
            )


@pytest.mark.parametrize(
    ("values", "constraint"),
    [
        ({"country": "in"}, "country_format"),
        ({"outcome": "maybe"}, "outcome_known"),
        ({"outcome": "rejected", "reason": "No"}, "code_unless_rejected"),
        ({"code": None}, "code_unless_rejected"),
        ({"code": "0306"}, "code_format"),
        ({"outcome": "corrected"}, "reason_given"),
    ],
)
async def test_decision_checks(
    client: httpx.AsyncClient, ws: Workspace, values: dict[str, Any], constraint: str
) -> None:
    pid = await shrimp(client, ws)
    with pytest.raises(IntegrityError, match=f"ck_hs_classification_decisions_{constraint}"):
        await hs_decision(ws, pid, **values)


@pytest.mark.parametrize(
    ("values", "constraint"),
    [
        ({"country": "in"}, "country_format"),
        ({"state": "done"}, "state_known"),
        ({"state": "unresolved"}, "unresolved_reason"),
        ({"reason": "no_suitable_line"}, "unresolved_reason"),
    ],
)
async def test_run_checks(
    client: httpx.AsyncClient, ws: Workspace, values: dict[str, Any], constraint: str
) -> None:
    pid = await shrimp(client, ws)
    with pytest.raises(IntegrityError, match=f"ck_hs_classification_runs_{constraint}"):
        await hs_run(ws, pid, SHRIMP, **values)


async def test_a_decision_needs_a_real_product(ws: Workspace) -> None:
    with pytest.raises(IntegrityError, match="fk_hs_classification_decisions_product_id_products"):
        await hs_decision(ws, str(uuid.uuid4()))
