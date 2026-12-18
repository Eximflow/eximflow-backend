"""Money at risk, AI layer over HTTP (#671, ADR 0701 "AI layer"): the ranking stored at snapshot
time and `?order=ai`, a refused ranking, AI off as the manual twin, drafts that wait in Approvals,
their errors, permissions and isolation, and the suggested recipient. The real `tasks.yaml` and
prompts on a fake provider (the low-cost primary's), the real database. Synthetic data; the clock
is frozen."""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from decimal import Decimal
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai.prompts.registry import get_prompt_registry
from app.ai.router.budget import BudgetGuard
from app.ai.router.config import get_router_config
from app.ai.router.router import ModelRouter
from app.api.deps import get_model_router
from app.clients.budget.fake import MemoryBudgetStore
from app.clients.llm.base import LLMRequest, text_of
from app.clients.llm.fake import FakeLLMProvider, ScriptItem
from app.core import clock
from app.core.constants import Role
from app.core.tenancy import TenantContext
from app.db.session import tenant_session
from app.models.fx_contract import FxContract
from app.models.party import Party
from app.repositories.ai_run import ai_run_repositories
from app.services.ai_run_service import AIRunService
from app.services.money_at_risk.ai import numbers_in
from tests.integration.alerts.test_alert_kinds_money_lc import _claim, _forward, _realisation
from tests.integration.alerts.test_alerts_api import ENTITIES, NOW, _ctx, _in, _lut, _rows, days
from tests.integration.conftest import Workspace
from tests.integration.money.support import fx_rate
from tests.integration.money_at_risk.test_money_at_risk_api import (
    MAR,
    REFRESH,
    _limited,
    _passed_invoice,
    _seven,
)
from tests.integration.payments.support import API, customer, invoice, ok, party, sales_order
from tests.integration.shipments.conftest import make_shipment

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("whatsapp_feature_enabled")]

FEATURE = f"{API}/ai/features/collections"


def draft_url(key: str) -> str:
    return f"{MAR}/{key}/draft"


# ---------------------------------------------------------------- the fake model


def _data(request: LLMRequest) -> str:
    text = text_of(request.messages)
    start = text.index(">>>\n") + 4
    return text[start : text.index("\n<<<END_UNTRUSTED_DATA", start)]


def reverse_ranking(request: LLMRequest) -> ScriptItem:
    """A valid ranking: the input order reversed, sentences without numbers."""
    items = json.loads(_data(request))["items"]
    n = len(items)
    return {
        "items": [
            {"key": it["key"], "rank": n - i, "explanation": "Look at this one before the rest."}
            for i, it in enumerate(items)
        ]
    }


def faithful_draft(request: LLMRequest) -> ScriptItem:
    """A draft naming the record's reference and amount as given."""
    facts = dict(line.split(": ", 1) for line in _data(request).splitlines())
    return {
        "subject": f"Follow-up: {facts['ref']}",
        "body": f"Dear {facts['recipient']},\n\nCould you tell us the status of {facts['ref']} "
        f"for {facts['amount']}?\n\nKind regards,\n{facts['company']}",
    }


def respond(request: LLMRequest) -> ScriptItem:
    if request.task == "money_at_risk_rank":
        return reverse_ranking(request)
    return faithful_draft(request)


@pytest.fixture(autouse=True)
def frozen() -> Iterator[None]:
    with clock.frozen_at(NOW):
        yield


@pytest.fixture
def fake_llm() -> FakeLLMProvider:
    # The low-cost primary of both tasks is a Gemini model.
    return FakeLLMProvider(provider_name="google", default=respond)


@pytest.fixture
def app(
    app: FastAPI, fake_llm: FakeLLMProvider, api_sessions: async_sessionmaker[AsyncSession]
) -> FastAPI:
    def scope(ctx: TenantContext) -> Any:
        return ai_run_repositories(ctx, api_sessions)

    router = ModelRouter(
        get_router_config(),
        {"google": fake_llm},
        prompts=get_prompt_registry(),
        recorder=AIRunService(scope),
        budget=BudgetGuard(
            MemoryBudgetStore(), daily_budget_usd=Decimal("10"), requests_per_minute=1000
        ),
        features=AIRunService(scope),
    )
    app.dependency_overrides[get_model_router] = lambda: router
    return app


# ---------------------------------------------------------------- helpers


async def get(client: httpx.AsyncClient, headers: dict[str, str], **params: Any) -> dict[str, Any]:
    return ok(await client.get(MAR, params=params, headers=headers))


async def refresh(client: httpx.AsyncClient, headers: dict[str, str]) -> dict[str, Any]:
    return ok(await client.post(REFRESH, headers=headers))


async def draft(
    client: httpx.AsyncClient,
    headers: dict[str, str],
    key: str,
    party_id: str,
    code: int = 201,
    **body: Any,
) -> dict[str, Any]:
    r = await client.post(draft_url(key), json={"party_id": party_id, **body}, headers=headers)
    return ok(r, code)


async def _contact(client: httpx.AsyncClient, ws: Workspace, party_id: str, **fields: Any) -> str:
    made = ok(
        await client.post(
            f"{API}/parties/{party_id}/contacts",
            json={"name": "Ravi Synthetic", **fields},
            headers=ws.headers(),
        ),
        201,
    )
    return str(made["id"])


async def _broker(client: httpx.AsyncClient, ws: Workspace) -> tuple[str, str]:
    """A customs broker with one email contact (no WhatsApp)."""
    broker = await party(
        client, ws, "Shah Customs Brokers Synthetic", ["customs_broker"], country="IN",
        contact=False, terms=None,
    )  # fmt: skip
    contact = await _contact(
        client, ws, broker, email=f"ravi-{uuid.uuid4().hex[:6]}@example.test", is_primary=True
    )
    return broker, contact


async def _set_claim_broker(ws: Workspace, claim_id: str, broker_id: str) -> None:
    from app.models.payments import IncentiveClaim

    async with tenant_session(_ctx(ws), ws.sessions) as s:
        await s.execute(
            update(IncentiveClaim)
            .where(IncentiveClaim.id == uuid.UUID(claim_id))
            .values(broker_party_id=uuid.UUID(broker_id))
        )


def by_subject(listing: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {i["subject"]["id"]: i for i in listing["items"]}


async def _count(ws: Workspace, sql: str, **params: Any) -> int:
    return int((await _rows(ws, sql, **params))[0][0])


# ---------------------------------------------------------------- AC1


async def test_ac1_rank_stored_and_ordered(
    client: httpx.AsyncClient, ws: Workspace, fake_llm: FakeLLMProvider
) -> None:
    await _seven(client, ws)
    await fx_rate(client, ws, "USD", "INR", "84", days(-2).isoformat())
    owner = ws.headers()
    before = await get(client, owner)
    default_keys = [i["key"] for i in before["items"]]
    assert len(default_keys) == 7
    assert before["ai"] is None
    assert all(i["ai_rank"] is None and i["ai_explanation"] is None for i in before["items"])
    assert fake_llm.calls == []  # reading never calls the model

    refreshed = await refresh(client, owner)
    [call] = [c for c in fake_llm.calls if c.request.task == "money_at_risk_rank"]
    assert call.request.model == "gemini-3.5-flash-lite"
    # The model saw the items in the deterministic order, facts only.
    sent = json.loads(_data(call.request))
    assert [i["key"] for i in sent["items"]] == default_keys
    assert set(sent["items"][0]) == {
        "key", "kind", "amount", "currency", "base_amount", "due_on", "days_left", "ref"
    }  # fmt: skip

    assert refreshed["ai"]["items_ranked"] == 7
    run_id = refreshed["ai"]["run_id"]
    # The default order is unchanged; every line carries its rank and sentence.
    assert [i["key"] for i in refreshed["items"]] == default_keys
    ranks = {i["key"]: i["ai_rank"] for i in refreshed["items"]}
    assert ranks == {k: 7 - n for n, k in enumerate(default_keys)}
    assert {i["ai_explanation"] for i in refreshed["items"]} == {
        "Look at this one before the rest."
    }
    ai_order = await get(client, owner, order="ai")
    assert [i["key"] for i in ai_order["items"]] == list(reversed(default_keys))
    assert [i["key"] for i in (await get(client, owner))["items"]] == default_keys

    # One event per ranking snapshot, naming the run (an ai_runs row of the rank task).
    events = await _rows(
        ws, "SELECT payload FROM domain_events WHERE type = 'money_at_risk.ranked'"
    )
    assert [e[0] for e in events] == [{"items_ranked": 7, "run_id": run_id}]
    assert (
        await _count(
            ws,
            "SELECT count(*) FROM ai_runs WHERE id = CAST(:r AS uuid) AND task = 'money_at_risk_rank'",
            r=run_id,
        )
        == 1
    )


async def test_ac2_a_refused_ranking_keeps_the_default_order_and_clears_the_old_one(
    client: httpx.AsyncClient, ws: Workspace, fake_llm: FakeLLMProvider
) -> None:
    await _seven(client, ws)
    await fx_rate(client, ws, "USD", "INR", "84", days(-2).isoformat())
    owner = ws.headers()
    first = await refresh(client, owner)
    assert first["ai"] is not None
    keys = [i["key"] for i in first["items"]]
    # The next answer invents a number: the whole ranking is refused.
    fake_llm.push(
        "money_at_risk_rank",
        {
            "items": [
                {"key": k, "rank": n + 1, "explanation": f"Worth 999{n} more if acted on."}
                for n, k in enumerate(keys)
            ]
        },
    )
    second = await refresh(client, owner)
    assert second["ai"] is None
    assert all(i["ai_rank"] is None and i["ai_explanation"] is None for i in second["items"])
    assert [i["key"] for i in (await get(client, owner, order="ai"))["items"]] == keys
    assert (
        await _count(ws, "SELECT count(*) FROM money_at_risk_items WHERE ai_rank IS NOT NULL") == 0
    )
    assert (
        await _count(ws, "SELECT count(*) FROM domain_events WHERE type = 'money_at_risk.ranked'")
        == 1
    )


# ---------------------------------------------------------------- AC3


async def test_ac3_ai_off_manual_twin(
    client: httpx.AsyncClient, ws: Workspace, fake_llm: FakeLLMProvider
) -> None:
    shipment = await make_shipment(client, ws)
    claim = await _claim(ws, shipment["id"], "DRAWBACK", "claimed", expected="50000")
    await _passed_invoice(client, ws)
    broker, contact = await _broker(client, ws)
    await _set_claim_broker(ws, claim, broker)
    owner = ws.headers()
    ok(await client.put(FEATURE, json={"enabled": False}, headers=owner))

    refreshed = await refresh(client, owner)
    assert refreshed["ai"] is None
    assert all(i["ai_rank"] is None for i in refreshed["items"])
    item = by_subject(refreshed)[claim]

    made = await draft(client, owner, item["key"], broker, channel="email")
    assert made["ai_drafted"] is False
    assert made["status"] == "pending"
    assert fake_llm.calls == []  # no model call at all
    assert await _count(ws, "SELECT count(*) FROM ai_runs WHERE task LIKE 'money_at_risk_%'") == 0
    [(payload, flags, contacts)] = await _rows(
        ws,
        "SELECT payload, risk_flags, recipient_contact_ids FROM approvals"
        " WHERE id = CAST(:a AS uuid)",
        a=made["approval_id"],
    )
    # The copy template of the next step, filled with the item's facts.
    assert payload["subject"] == f"Claim status for {item['subject']['ref']}"
    assert item["subject"]["ref"] in payload["body"]
    assert "INR 50,000.00" in payload["body"]
    assert "chat_draft" in flags
    assert "ai_free_text" not in flags
    assert [str(c) for c in contacts] == [contact]


# ---------------------------------------------------------------- AC4


async def test_ac4_draft_waits_in_approvals(
    client: httpx.AsyncClient, ws: Workspace, fake_llm: FakeLLMProvider
) -> None:
    shipment = await make_shipment(client, ws)
    claim = await _claim(ws, shipment["id"], "DRAWBACK", "claimed", expected="50000")
    broker, contact = await _broker(client, ws)
    await _set_claim_broker(ws, claim, broker)
    finance = await ws.add_member(Role.FINANCE)
    item = by_subject(await get(client, finance))[claim]
    assert item["kind"] == "incentive_not_credited"
    assert item["suggested_party_id"] == broker

    made = await draft(client, finance, item["key"], broker, contact_id=None, note=None)
    assert made["ai_drafted"] is True
    assert made["status"] == "pending"
    assert made["summary"].startswith("Message to Shah Customs Brokers Synthetic")
    [call] = [c for c in fake_llm.calls if c.request.task == "money_at_risk_draft"]
    assert "Message" not in _data(call.request)  # facts only, no message text

    [row] = await _rows(
        ws,
        "SELECT automation, action_type, status, recipient_party_id, recipient_contact_ids,"
        " channel, payload, risk_flags, route, ai_run_id FROM approvals",
    )
    automation, action, status, recipient, contacts, channel, payload, flags, route, run = row
    assert (automation, action, status) == ("collections", "send_message", "pending")
    assert (str(recipient), [str(c) for c in contacts], channel) == (broker, [contact], "email")
    # The subject and body name the claim's reference and the shortfall.
    ref = item["subject"]["ref"]
    assert ref in payload["subject"]
    assert ref in payload["body"]
    assert Decimal(item["amount"]) in numbers_in(payload["body"])
    # A person asked for it: it waits for a person, whatever the policy.
    assert {"chat_draft", "ai_free_text"} <= set(flags)
    assert route == "require_approval"
    assert run is not None

    [audit] = await _rows(
        ws,
        "SELECT subject_type, subject_id, changes FROM audit_log"
        " WHERE subject_type = 'incentive_claim' AND action = 'create'",
    )
    assert (audit[0], str(audit[1])) == ("incentive_claim", claim)
    assert audit[2]["money_at_risk_draft"]["to"]["approval_id"] == made["approval_id"]
    [event] = await _rows(
        ws, "SELECT payload FROM domain_events WHERE type = 'money_at_risk.draft_proposed'"
    )
    assert event[0] == {
        "item_key": item["key"],
        "approval_id": made["approval_id"],
        "ai_drafted": True,
    }
    # Nothing leaves until the approval is decided (the outbox may hold the "approval waiting"
    # notice to members, which carries no approval; nothing is queued for this one).
    assert (
        await _count(
            ws,
            "SELECT count(*) FROM outbox WHERE approval_id = CAST(:a AS uuid)",
            a=made["approval_id"],
        )
        == 0
    )
    [(outbox_item,)] = await _rows(
        ws,
        "SELECT outbox_item_id FROM approvals WHERE id = CAST(:a AS uuid)",
        a=made["approval_id"],
    )
    assert outbox_item is None


# ---------------------------------------------------------------- AC5


async def _claims_in_two_entities(
    client: httpx.AsyncClient, ws: Workspace, *, per_entity: int = 1
) -> tuple[str, str, dict[str, str]]:
    """The default entity A, a second entity B, and claims in each (`a`, `b`, then `a1`...)."""
    entities = ok(await client.get(ENTITIES, headers=ws.headers()))["items"]
    a = next(e for e in entities if e["is_default"])["id"]
    b = ok(
        await client.post(
            ENTITIES,
            json={
                "code": "GUJ",
                "legal_name": f"Synthetic Gujarat Exports {uuid.uuid4().hex[:6]}",
                "country": "IN",
                "base_currency": "INR",
                "timezone": "Asia/Kolkata",
            },
            headers=ws.headers(),
        ),
        201,
    )["id"]
    await _lut(ws, b)
    claims: dict[str, str] = {}
    for name, entity in (("a", a), ("b", b)):
        for n in range(per_entity):
            shipment = await make_shipment(client, _in(ws, entity))
            claims[name if n == 0 else f"{name}{n}"] = await _claim(
                ws,
                shipment["id"],
                "RODTEP",
                "claimed",
                expected=str(100 * (n + 1)),
                entity_id=uuid.UUID(entity),
            )
    return a, b, claims


async def test_ac5_draft_errors_permissions_and_isolation(
    client: httpx.AsyncClient, ws: Workspace, other_ws: Workspace
) -> None:
    a, _b, claims = await _claims_in_two_entities(client, ws)
    broker, _ = await _broker(client, ws)
    owner = ws.headers()
    listed = by_subject(await get(client, owner))
    key_a, key_b = listed[claims["a"]]["key"], listed[claims["b"]]["key"]

    # No WhatsApp contact for the channel asked; a contact of another party.
    r = await client.post(
        draft_url(key_a), json={"party_id": broker, "channel": "whatsapp"}, headers=owner
    )
    assert (r.status_code, r.json()["details"]["code"]) == (422, "no_contact")
    stranger = await customer(client, ws)
    r = await client.post(
        draft_url(key_a),
        json={"party_id": broker, "contact_id": str(uuid.uuid4())},
        headers=owner,
    )
    assert (r.status_code, r.json()["details"]["code"]) == (422, "no_contact")
    # An archived party, and a party of another workspace.
    async with tenant_session(_ctx(ws), ws.sessions) as s:
        await s.execute(
            update(Party).where(Party.id == uuid.UUID(stranger)).values(archived_at=clock.now())
        )
    r = await client.post(draft_url(key_a), json={"party_id": stranger}, headers=owner)
    assert (r.status_code, r.json()["details"]["code"]) == (422, "party_unavailable")
    theirs_party = await customer(client, other_ws)
    r = await client.post(draft_url(key_a), json={"party_id": theirs_party}, headers=owner)
    assert (r.status_code, r.json()["details"]["code"]) == (422, "party_unavailable")
    # A key that is not a live item.
    gone = f"incentive_not_credited:incentive_claim:{uuid.uuid4()}"
    r = await client.post(draft_url(gone), json={"party_id": broker}, headers=owner)
    assert (r.status_code, r.json()["details"]["code"]) == (404, "item_not_found")
    # Body validation.
    r = await client.post(
        draft_url(key_a), json={"party_id": broker, "note": "x" * 501}, headers=owner
    )
    assert r.status_code == 422

    # Operations and viewers may not draft.
    for role in (Role.OPERATIONS, Role.VIEWER):
        headers = await ws.add_member(role)
        r = await client.post(draft_url(key_a), json={"party_id": broker}, headers=headers)
        assert r.status_code == 403, role

    # Another workspace: tenant A's key is not theirs.
    r = await client.post(
        draft_url(key_a), json={"party_id": theirs_party}, headers=other_ws.headers()
    )
    assert (r.status_code, r.json()["details"]["code"]) == (404, "item_not_found")
    assert await _count(ws, "SELECT count(*) FROM approvals") == 0
    assert await _count(other_ws, "SELECT count(*) FROM approvals") == 0

    # A member limited to entity A: B's claim is not found; A's drafts.
    member_a = await _limited(client, ws, a, Role.FINANCE)
    r = await client.post(draft_url(key_b), json={"party_id": broker}, headers=member_a)
    assert (r.status_code, r.json()["details"]["code"]) == (404, "item_not_found")
    assert await _count(ws, "SELECT count(*) FROM approvals") == 0
    made = await draft(client, member_a, key_a, broker)
    assert made["status"] == "pending"
    assert await _count(ws, "SELECT count(*) FROM approvals") == 1


# ---------------------------------------------------------------- AC6


async def test_ac6_suggested_party(client: httpx.AsyncClient, ws: Workspace) -> None:
    shipment = await make_shipment(client, ws)
    claim = await _claim(ws, shipment["id"], "DRAWBACK", "claimed", expected="50000")
    broker, _ = await _broker(client, ws)
    await _set_claim_broker(ws, claim, broker)
    forward = await _forward(client, ws, maturity_in=10)
    bank = await party(client, ws, "Synthetic Bank", ["bank"], country="IN", terms=None)
    async with tenant_session(_ctx(ws), ws.sessions) as s:
        await s.execute(
            update(FxContract)
            .where(FxContract.id == uuid.UUID(forward))
            .values(bank_party_id=uuid.UUID(bank))
        )
    buyer = await customer(client, ws)
    so = await sales_order(client, ws, buyer)
    near = (await invoice(client, ws, so["id"], amount="200.00", issue_date="2026-06-05"))["id"]
    passed = await _passed_invoice(client, ws)
    ebrc = await _realisation(ws, passed, realised_ago=20, deadline=days(180), amount="2500")

    items = by_subject(await get(client, ws.headers()))
    assert items[claim]["suggested_party_id"] == broker
    assert items[forward]["suggested_party_id"] == bank
    assert items[str(near)]["kind"] == "proceeds_deadline"
    assert items[str(near)]["days_left"] >= 0
    assert items[str(near)]["suggested_party_id"] == buyer
    assert items[ebrc]["kind"] == "ebrc_missing"
    assert items[ebrc]["suggested_party_id"] is None
    # Past the deadline the next step is the bank's extension: the person picks the bank.
    assert items[passed]["suggested_party_id"] is None


# ---------------------------------------------------------------- entity scope of the ranking


async def test_items_ranked_counts_only_the_callers_items(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    a, _, claims = await _claims_in_two_entities(client, ws, per_entity=2)
    owner = ws.headers()
    everything = await refresh(client, owner)
    assert everything["ai"]["items_ranked"] == 4

    member_a = await _limited(client, ws, a, Role.FINANCE)
    mine = await get(client, member_a)
    seen = {i["subject"]["id"] for i in mine["items"]}
    assert seen == {claims["a"], claims["a1"]}
    # The same run, counted over the member's own lines only.
    assert mine["ai"]["run_id"] == everything["ai"]["run_id"]
    assert mine["ai"]["items_ranked"] == 2
    assert all(i["ai_rank"] is not None for i in mine["items"])
