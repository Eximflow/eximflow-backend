"""Purser reads payments, tracking and freight quotes now that those modules exist (ADR 0063):
receivables with invoice citations, tracking for one shipment, freight-quote comparison per lane
and pending incentive claims; each tenant-scoped and permission-gated."""

from __future__ import annotations

import uuid
from typing import Any

import httpx
import pytest

from app.ai.purser.tools import TOOLS_BY_NAME, ToolOutcome
from app.core import clock
from app.core.constants import Role
from app.core.purser_constants import ToolStatus
from app.services.approval_service import ApprovalSettings
from app.services.purser.sources import ModuleSources
from app.services.purser.toolbox import PurserToolbox, ToolContext
from app.services.purser_service import human_ctx
from tests.integration.conftest import Workspace, WorkspaceFactory
from tests.integration.payments.support import NOW, receivable
from tests.integration.payments.test_ageing_reminders import _book
from tests.integration.purser.conftest import current_user
from tests.integration.tracking.api_support import booked_shipment, party, quote_body

FQ = "/api/v1/freight-quotes"


async def box(ws: Workspace, headers: dict[str, str] | None = None) -> PurserToolbox:
    user = await current_user(ws, headers)
    return PurserToolbox.on_sessions(
        ToolContext(ctx=human_ctx(user), actor=user, conversation_id=uuid.uuid4(), question="q?"),
        ws.sessions,
        approval_settings=ApprovalSettings(),
        sources=ModuleSources(ws.sessions),
    )


async def run(b: PurserToolbox, name: str, args: dict[str, Any]) -> ToolOutcome:
    tool = TOOLS_BY_NAME[name]
    return await b.execute(tool, tool.input_model.model_validate(args))


async def test_receivables_list_open_invoices_with_citations(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    rec = await receivable(client, ws)
    out = await run(await box(ws), "get_receivables", {})
    assert out.status is ToolStatus.OK, out.message
    assert [r.id for r in out.records] == [uuid.UUID(rec.invoice["id"])]
    assert out.records[0].type == "invoice"
    [row] = out.data["invoices"]  # type: ignore[misc]
    assert row["outstanding"] == "12450.0000"  # type: ignore[index]
    assert out.data["outstanding"] == [  # type: ignore[comparison-overlap]
        {"currency": "USD", "amount": "12450.0000", "invoices": 1}
    ]
    overdue = await run(await box(ws), "get_receivables", {"overdue_only": True})
    assert overdue.data["invoices"] == []
    ageing = await run(await box(ws), "query_metrics", {"metric": "receivables_ageing"})
    assert ageing.status is ToolStatus.OK
    assert ageing.data["metric"] == "receivables_ageing"


async def test_receivables_are_tenant_scoped(
    client: httpx.AsyncClient, make_workspace: WorkspaceFactory
) -> None:
    a, b = await make_workspace(), await make_workspace()
    await receivable(client, b)
    out = await run(await box(a), "get_receivables", {})
    assert out.status is ToolStatus.OK
    assert out.records == ()
    assert out.data["invoices"] == []


async def test_receivables_need_finance(client: httpx.AsyncClient, ws: Workspace) -> None:
    ops = await ws.add_member(Role.OPS)
    out = await run(await box(ws, ops), "get_receivables", {})
    assert out.status is ToolStatus.DENIED


async def test_tracking_for_a_booked_shipment(client: httpx.AsyncClient, ws: Workspace) -> None:
    s = await booked_shipment(client, ws)
    out = await run(await box(ws), "get_tracking", {"shipment_id": s["id"]})
    assert out.status is ToolStatus.OK, out.message
    assert out.data["ref"] == s["ref"]
    assert out.data["events"] == []
    assert [(r.type, str(r.id)) for r in out.records] == [("shipment", s["id"])]
    other = await run(await box(ws), "get_tracking", {"shipment_id": str(uuid.uuid4())})
    assert other.status is ToolStatus.ERROR


async def test_freight_quotes_are_compared_per_lane(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    cheap = await party(client, ws, "Synthetic Forwarder A", "freight_forwarder")
    dear = await party(client, ws, "Synthetic Forwarder B", "freight_forwarder")
    ids = []
    for provider, ocean in ((cheap, "1500"), (dear, "1900")):
        r = await client.post(FQ, json=quote_body(provider, ocean), headers=ws.headers())
        assert r.status_code == 201, r.text
        ids.append(r.json()["id"])
    out = await run(await box(ws), "query_metrics", {"metric": "freight_quote_comparison"})
    assert out.status is ToolStatus.OK, out.message
    [lane] = out.data["lanes"]  # type: ignore[misc]
    assert (lane["origin"], lane["destination"], lane["equipment"]) == (  # type: ignore[index]
        "INNSA",
        "DEHAM",
        "45G1",  # 40' high cube, normalised to ISO 6346
    )
    assert lane["recommended_quote_id"] == ids[0]  # type: ignore[index]
    assert {str(r.id) for r in out.records} == set(ids)
    viewer = await ws.add_member(Role.VIEWER)
    denied = await run(
        await box(ws, viewer), "query_metrics", {"metric": "freight_quote_comparison"}
    )
    assert denied.status is ToolStatus.DENIED


async def test_incentives_pending_answer_from_payments(ws: Workspace) -> None:
    out = await run(
        await box(ws),
        "query_metrics",
        {"metric": "incentive_claims_pending", "period_from": "2026-07-01"},
    )
    assert out.status is ToolStatus.OK, out.message
    assert out.data["count"] == 0
    assert out.data["period_from"] == "2026-07-01"


async def test_receivable_totals_match_buyer_and_overdue_citations(
    client: httpx.AsyncClient, ws: Workspace, other_ws: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    with clock.frozen_at(NOW):
        book = await _book(client, ws)
        tools = await box(ws)
        args = {"party_id": book["a"], "overdue_only": True}
        result = await run(tools, "get_receivables", args)
        data: dict[str, Any] = dict(result.data)
        assert [str(r.id) for r in result.records] == [book["late"]["id"]]
        assert (
            data["overdue"]
            == data["outstanding"]
            == [{"currency": "USD", "amount": "12450.0000", "invoices": 1}]
        )
        assert [(b["currency"], b["amount"]) for b in data["ageing"]] == [("USD", "12450.0000")]
        assert "reminders_waiting" not in data

        # The most overdue invoice may be older than the citation window.
        monkeypatch.setattr("app.services.purser.sources.MAX_INVOICES", 1)
        report = await run(
            tools, "query_metrics", {"metric": "receivables_ageing", "customer_id": book["a"]}
        )
        totals: dict[str, Any] = dict(report.data)
        assert [str(r.id) for r in report.records] == [book["late"]["id"]]
        assert totals["overdue"] == data["overdue"]
        assert totals["outstanding"] == [{"currency": "USD", "amount": "13450.0000", "invoices": 2}]
        assert len(totals["ageing"]) == 2
        assert "reminders_waiting" not in totals

        missing = await run(tools, "get_receivables", {"party_id": str(uuid.uuid4())})
        foreign = await run(await box(other_ws), "get_receivables", args)
        for empty in (missing, foreign):
            assert empty.status is ToolStatus.OK
            assert empty.records == ()
            assert empty.data["ageing"] == empty.data["outstanding"] == empty.data["overdue"] == []
        all_buyers = await run(tools, "get_receivables", {})
        assert "reminders_waiting" in all_buyers.data
        assert [str(r.id) for r in all_buyers.records] == [book["old"]["id"]]
