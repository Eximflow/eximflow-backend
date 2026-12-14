"""Unutilised ITC refunds end to end (#867, INC-05): the rule 89(4) and 89(5) calculators with
their working and error codes, the scheme list, the claim register with its stages, amounts,
reply deadlines and reversal, idempotency, permissions, tenant isolation and entity scope. All
data is synthetic (GSTINs from `tests/packs/gstr1_samples.py`); the clock is frozen at
2026-12-01 10:00 UTC."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from typing import Any

import httpx
import pytest

from app.core import clock
from app.core.constants import Role
from tests.integration.conftest import Workspace, WorkspaceFactory
from tests.integration.masters.support import member_headers
from tests.integration.payments.money_support import rows
from tests.integration.payments.support import API, NOW, if_match, ok
from tests.integration.tax_returns.test_tax_returns_api import register, second_entity
from tests.packs.gstr1_samples import GSTIN, OTHER_GSTIN

BASE = f"{API}/tax-refunds"
CALC = f"{BASE}/calculate"
SCHEMES = f"{BASE}/schemes"
CLAIMS = f"{BASE}/claims"
ZERO_RATED = "IN_ITC_ZERO_RATED"
INVERTED = "IN_ITC_INVERTED_DUTY"
AC1_INPUTS = {
    "zero_rated_goods_value": "8000000",
    "like_goods_domestic_value": "6000000",
    "zero_rated_services_value": "0",
    "net_itc": "900000",
    "adjusted_total_turnover": "10000000",
    "ledger_balance_period_end": "1000000",
    "ledger_balance_at_filing": "600000",
}
AC2_INPUTS = {
    "inverted_turnover": "5000000",
    "net_itc_inputs": "800000",
    "itc_inputs_and_input_services": "1000000",
    "tax_payable_inverted": "250000",
    "adjusted_total_turnover": "6000000",
}


@pytest.fixture(autouse=True)
def frozen() -> Iterator[None]:
    with clock.frozen_at(NOW):
        yield


# ---------------------------------------------------------------- helpers


def problem(r: httpx.Response, status: int, code: str) -> dict[str, Any]:
    assert r.status_code == status, r.text
    details: dict[str, Any] = r.json()["details"]
    assert details["code"] == code, details
    return details


def calc(
    client: httpx.AsyncClient, ws: Workspace, inputs: dict[str, str], scheme: str = ZERO_RATED
) -> Any:
    return client.post(CALC, json={"scheme_code": scheme, "inputs": inputs}, headers=ws.headers())


def claim_body(**kw: Any) -> dict[str, Any]:
    return {
        "scheme_code": ZERO_RATED,
        "tax_id": GSTIN,
        "period_from": "2026-04-01",
        "period_to": "2026-06-30",
        "inputs": AC1_INPUTS,
        **kw,
    }


async def create(
    client: httpx.AsyncClient,
    ws: Workspace,
    headers: dict[str, str] | None = None,
    **kw: Any,
) -> httpx.Response:
    return await client.post(CLAIMS, json=claim_body(**kw), headers=headers or ws.headers())


async def stage(
    client: httpx.AsyncClient,
    ws: Workspace,
    claim: dict[str, Any],
    kind: str,
    headers: dict[str, str] | None = None,
    **kw: Any,
) -> httpx.Response:
    return await client.post(
        f"{CLAIMS}/{claim['id']}/events",
        json={"kind": kind, **kw},
        headers=if_match(headers or ws.headers(), claim["version"]),
    )


async def reverse(
    client: httpx.AsyncClient,
    ws: Workspace,
    claim: dict[str, Any],
    event_id: str,
    reason: str = "Entered on the wrong claim",
) -> httpx.Response:
    return await client.delete(
        f"{CLAIMS}/{claim['id']}/events/{event_id}",
        params={"reason": reason},
        headers=if_match(ws.headers(), claim["version"]),
    )


async def audit_and_events(ws: Workspace, claim_id: str) -> tuple[list[Any], list[Any]]:
    audits = await rows(
        ws,
        "SELECT action, changes FROM audit_log WHERE subject_id = :id ORDER BY created_at, id",
        id=uuid.UUID(claim_id),
    )
    events = await rows(
        ws,
        "SELECT type, payload FROM domain_events WHERE subject_id = :id ORDER BY created_at, id",
        id=uuid.UUID(claim_id),
    )
    return audits, events


AMOUNT_KEYS = {"amount", "claimed_amount", "calculated_amount", "received_amount"}


# ---------------------------------------------------------------- AC1


async def test_ac1_zero_rated_calculation_and_errors(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    out = ok(await calc(client, ws, AC1_INPUTS))
    assert out["scheme_code"] == ZERO_RATED
    assert out["form"] == "GST RFD-01"
    assert out["legal_basis"] == "CGST Act s.54(3)(i); CGST Rules r.89(4)"
    assert out["currency"] == "INR"
    assert out["formula_amount"] == "720000.0000"
    assert out["claimable_amount"] == "600000.0000"
    assert out["limited_by"] == "ledger_balance_at_filing"
    assert out["warnings"] == []
    steps = {s["code"]: s for s in out["steps"]}
    assert list(steps) == ["c_goods", "d_services", "formula", "claimable"]
    assert steps["c_goods"]["amount"] == "8000000.0000"
    assert steps["formula"]["amount"] == "720000.0000"
    assert all(s["label"] and s["formula"] for s in out["steps"])
    assert out["verified"] is False
    assert out["verify"]
    assert out["sources"]
    assert all(s.startswith("https://cbic-gst.gov.in/") for s in out["sources"])

    no_like = {k: v for k, v in AC1_INPUTS.items() if k != "like_goods_domestic_value"}
    out = ok(await calc(client, ws, no_like))
    assert [w["code"] for w in out["warnings"]] == ["like_goods_value_missing"]
    assert out["warnings"][0]["message"]

    details = problem(
        await calc(client, ws, {**AC1_INPUTS, "adjusted_total_turnover": "7000000"}),
        422,
        "turnover_inconsistent",
    )
    assert details["input"] == "adjusted_total_turnover"
    missing = {k: v for k, v in AC1_INPUTS.items() if k != "net_itc"}
    assert problem(await calc(client, ws, missing), 422, "input_missing")["input"] == "net_itc"
    assert (
        problem(await calc(client, ws, {**AC1_INPUTS, "bonus": "1"}), 422, "input_unknown")["input"]
        == "bonus"
    )
    problem(
        await calc(client, ws, {**AC1_INPUTS, "adjusted_total_turnover": "0"}),
        422,
        "adjusted_turnover_zero",
    )
    problem(
        await calc(client, ws, {**AC1_INPUTS, "net_itc": "900000.005"}), 422, "amount_precision"
    )
    # Negative or more than 4 decimals: refused by validation.
    r = await calc(client, ws, {**AC1_INPUTS, "net_itc": "-1"})
    assert r.status_code == 422, r.text
    r = await calc(client, ws, {**AC1_INPUTS, "net_itc": "1.00001"})
    assert r.status_code == 422, r.text
    # The calculator writes nothing.
    assert await rows(ws, "SELECT id FROM tax_refund_claims") == []
    assert await rows(ws, "SELECT id FROM audit_log WHERE subject_type = 'tax_refund_claim'") == []


# ---------------------------------------------------------------- AC2


async def test_ac2_inverted_duty_and_schemes(
    client: httpx.AsyncClient, ws: Workspace, other_ws: Workspace
) -> None:
    out = ok(await calc(client, ws, AC2_INPUTS, INVERTED))
    steps = {s["code"]: s["amount"] for s in out["steps"]}
    assert steps == {
        "share": "666666.6700",
        "tax_part": "200000.0000",
        "formula": "466666.6700",
        "claimable": "466666.6700",
    }
    assert (out["claimable_amount"], out["limited_by"], out["warnings"]) == (
        "466666.6700",
        None,
        [],
    )
    out = ok(await calc(client, ws, {**AC2_INPUTS, "tax_payable_inverted": "900000"}, INVERTED))
    assert out["claimable_amount"] == "0.0000"
    assert [w["code"] for w in out["warnings"]] == ["negative_formula_result"]
    problem(
        await calc(client, ws, {**AC2_INPUTS, "itc_inputs_and_input_services": "700000"}, INVERTED),
        422,
        "itc_inconsistent",
    )

    schemes = ok(await client.get(SCHEMES, headers=ws.headers()))
    by_code = {s["code"]: s for s in schemes}  # type: ignore[union-attr]
    assert {ZERO_RATED, INVERTED} <= set(by_code)
    zero = by_code[ZERO_RATED]
    assert [i["code"] for i in zero["inputs"]][:2] == [
        "zero_rated_goods_value",
        "like_goods_domestic_value",
    ]
    assert {i["code"]: i["required"] for i in zero["inputs"]}["like_goods_domestic_value"] is False
    documents = {s["status"]: s for s in zero["stages"]}
    assert documents["show_cause_notice"]["document"].startswith("GST RFD-08")
    assert documents["show_cause_notice"]["reply_days"] == 15
    assert documents["filed"]["document"].startswith("GST RFD-01")
    assert documents["withdrawn"]["document"].startswith("GST RFD-01W")
    assert zero["verified"] is False
    assert zero["tax_id_type"] == "GSTIN"

    # A pack without schemes.
    assert ok(await client.get(SCHEMES, headers=other_ws.headers())) == []  # type: ignore[comparison-overlap]
    problem(await calc(client, other_ws, AC1_INPUTS), 422, "scheme_unknown")
    problem(await calc(client, ws, AC1_INPUTS, "NO_SUCH_SCHEME"), 422, "scheme_unknown")


# ---------------------------------------------------------------- AC3


async def test_ac3_claim_register_and_stages(client: httpx.AsyncClient, ws: Workspace) -> None:
    entity_id = await register(ws, GSTIN)
    headers = {**ws.headers(), "Idempotency-Key": f"rfd-{uuid.uuid4().hex[:8]}"}
    r = await client.post(CLAIMS, json=claim_body(notes="Q1 refund"), headers=headers)
    made = ok(r, 201)
    assert r.headers["ETag"] == 'W/"1"'
    assert made["status"] == "draft"
    assert made["status_document"] is None
    assert made["entity_id"] == str(entity_id)
    assert made["calculated_amount"] == "600000.0000"
    assert made["working"]["claimable_amount"] == "600000.0000"
    assert made["working"]["limited_by"] == "ledger_balance_at_filing"
    assert [s["code"] for s in made["working"]["steps"]][-1] == "claimable"
    assert made["inputs"]["net_itc"] == "900000.0000"
    assert made["next_events"] == ["filed", "withdrawn"]
    assert made["verified"] is False
    assert made["verify"]
    assert made["outstanding_amount"] == "0.0000"
    again = ok(await client.post(CLAIMS, json=claim_body(notes="Q1 refund"), headers=headers), 201)
    assert again["id"] == made["id"]
    assert len(await rows(ws, "SELECT id FROM tax_refund_claims")) == 1

    # Validation and register rules.
    problem(await create(client, ws), 409, "tax_refund_exists")
    problem(await create(client, ws, tax_id=OTHER_GSTIN), 422, "tax_id_unknown")
    problem(
        await create(client, ws, period_from="2026-07-01", period_to="2026-06-30"),
        422,
        "period_order",
    )

    claim = made
    expected = [
        ("filed", {"on": "2026-07-15", "reference": "AA2406260012345", "amount": "600000"}),
        ("acknowledged", {"on": "2026-07-25"}),
        ("show_cause_notice", {"on": "2026-11-20", "reference": "ZD2711260001234"}),
        ("reply_filed", {"on": "2026-11-25"}),
        ("sanctioned", {"on": "2026-11-28", "reference": "ZD2811260005678", "amount": "550000"}),
        ("payment", {"on": "2026-11-30", "amount": "550000"}),
    ]
    statuses = []
    for kind, body in expected:
        if kind == "acknowledged":
            # A payment before any sanction is out of order, with what may follow.
            details = problem(
                await stage(client, ws, claim, "payment", amount="1"), 409, "tax_refund_stage_order"
            )
            assert details["allowed"] == ["acknowledged", "deficiency_memo", "withdrawn"]
            # Figures are kept as filed; notes still change.
            r = await client.patch(
                f"{CLAIMS}/{claim['id']}",
                json={"inputs": AC1_INPUTS},
                headers=if_match(ws.headers(), claim["version"]),
            )
            problem(r, 409, "tax_refund_filed")
            r = await client.patch(
                f"{CLAIMS}/{claim['id']}",
                json={"notes": "Filed by our CA"},
                headers=if_match(ws.headers(), claim["version"]),
            )
            claim = ok(r)
            assert claim["notes"] == "Filed by our CA"
        r = await stage(client, ws, claim, kind, **body)
        nxt = ok(r)
        assert r.headers["ETag"] == f'W/"{claim["version"] + 1}"'
        assert nxt["version"] == claim["version"] + 1
        claim = nxt
        statuses.append((claim["status"], claim["status_document"]))
        if kind == "filed":
            assert claim["arn"] == "AA2406260012345"
            assert claim["filed_on"] == "2026-07-15"
            assert claim["claimed_amount"] == "600000.0000"
            assert claim["claimed_exceeds_calculated"] is False
            assert claim["outstanding_amount"] == "600000.0000"
        if kind == "show_cause_notice":
            assert claim["reply_due_on"] == "2026-12-05"
            assert claim["days_to_reply"] == 4
            assert claim["next_events"] == ["reply_filed", "sanctioned", "rejected"]
            listed = ok(
                await client.get(
                    CLAIMS, params={"reply_due_before": "2026-12-31"}, headers=ws.headers()
                )
            )
            assert [c["id"] for c in listed["items"]] == [claim["id"]]
        if kind == "reply_filed":
            assert claim["reply_due_on"] is None
            assert claim["days_to_reply"] is None
            assert claim["status"] == "show_cause_notice"
        if kind == "sanctioned":
            assert claim["sanctioned_amount"] == "550000.0000"
            assert claim["rejected_amount"] == "50000.0000"
            assert claim["outstanding_amount"] == "550000.0000"
    assert statuses == [
        ("filed", "GST RFD-01 (application, ARN)"),
        ("acknowledged", "GST RFD-02 (acknowledgement)"),
        ("show_cause_notice", "GST RFD-08 (show cause notice)"),
        ("show_cause_notice", "GST RFD-08 (show cause notice)"),
        ("sanctioned", "GST RFD-06 (refund sanction order)"),
        ("paid", "GST RFD-05 (payment order)"),
    ]
    assert claim["received_amount"] == "550000.0000"
    assert claim["outstanding_amount"] == "0.0000"
    assert claim["rejected_amount"] == "50000.0000"
    assert claim["next_events"] == []
    assert [(e["kind"], e["document"]) for e in claim["events"]][2:4] == [
        ("show_cause_notice", "GST RFD-08 (show cause notice)"),
        ("reply_filed", "GST RFD-09 (reply)"),
    ]
    assert claim["events"][0]["kind_label"] == "Filed"
    problem(await stage(client, ws, claim, "payment", amount="1"), 409, "tax_refund_closed")
    fetched = await client.get(f"{CLAIMS}/{claim['id']}", headers=ws.headers())
    assert ok(fetched) == claim
    assert fetched.headers["ETag"] == f'W/"{claim["version"]}"'

    # One audit row (with amounts) and one event (without) per write: create, notes, 6 stages.
    audits, events = await audit_and_events(ws, claim["id"])
    assert len(audits) == 8
    assert len(events) == 8
    assert [t for t, _ in events] == [
        "tax_refund.created",
        "tax_refund.stage_recorded",  # filed
        "tax_refund.updated",  # the notes, after filing
        *["tax_refund.stage_recorded"] * 5,
    ]
    assert audits[0][1]["calculated_amount"]["to"] == "600000"
    assert any("claimed_amount" in changes for _, changes in audits)
    for _, payload in events:
        assert not AMOUNT_KEYS & set(payload)
        assert payload["scheme_code"] == ZERO_RATED

    # Rejected: a new claim for the same period is allowed.
    rejected = ok(
        await create(
            client, ws, scheme_code=ZERO_RATED, period_from="2026-01-01", period_to="2026-03-31"
        ),
        201,
    )
    for kind, body in (
        ("filed", {"on": "2026-04-10", "reference": "AA2404260000001", "amount": "700000"}),
        ("acknowledged", {"on": "2026-04-20"}),
        ("rejected", {"on": "2026-05-20"}),
    ):
        rejected = ok(await stage(client, ws, rejected, kind, **body))
    assert (rejected["status"], rejected["rejected_amount"], rejected["outstanding_amount"]) == (
        "rejected",
        "700000.0000",
        "0.0000",
    )
    assert rejected["claimed_exceeds_calculated"] is True
    ok(await create(client, ws, period_from="2026-01-01", period_to="2026-03-31"), 201)
    # A draft is withdrawn with a note only.
    draft = ok(await create(client, ws, period_from="2025-10-01", period_to="2025-12-31"), 201)
    problem(await stage(client, ws, draft, "withdrawn"), 422, "note_required")
    gone = ok(await stage(client, ws, draft, "withdrawn", note="Duplicate of the CA's claim"))
    assert (gone["status"], gone["next_events"]) == ("withdrawn", [])
    # Undoing the withdrawal once a new claim holds the period: 409, nothing changes.
    newer = ok(await create(client, ws, period_from="2025-10-01", period_to="2025-12-31"), 201)
    problem(await reverse(client, ws, gone, gone["events"][-1]["id"]), 409, "tax_refund_exists")
    still = ok(await client.get(f"{CLAIMS}/{gone['id']}", headers=ws.headers()))
    assert (still["status"], still["version"]) == ("withdrawn", gone["version"])
    assert still["events"][-1]["reversed_at"] is None
    # Once the newer one is withdrawn too, the first can be reopened.
    ok(await stage(client, ws, newer, "withdrawn", note="Entered twice"))
    reopened = ok(await reverse(client, ws, gone, gone["events"][-1]["id"]))
    assert (reopened["status"], reopened["version"]) == ("draft", gone["version"] + 1)
    # Unknown claim.
    r = await client.get(f"{CLAIMS}/{uuid.uuid4()}", headers=ws.headers())
    assert r.status_code == 404, r.text


# ---------------------------------------------------------------- AC4


async def test_ac4_fold_deficiency_memo_and_reversal(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    await register(ws, GSTIN)
    claim = ok(await create(client, ws), 201)
    # A draft's figures and period recompute the working.
    r = await client.patch(
        f"{CLAIMS}/{claim['id']}",
        json={"inputs": {**AC1_INPUTS, "ledger_balance_at_filing": "650000"}},
        headers=if_match(ws.headers(), claim["version"]),
    )
    claim = ok(r)
    assert claim["calculated_amount"] == "650000.0000"
    r = await client.patch(
        f"{CLAIMS}/{claim['id']}",
        json={"notes": "x"},
        headers=if_match(ws.headers(), 1),
    )
    assert r.status_code == 412, r.text

    steps = [
        ("filed", {"on": "2026-07-15", "reference": "AA2406260012345", "amount": "540000"}),
        ("deficiency_memo", {"on": "2026-07-25", "reply_due_on": "2026-12-10"}),
        ("filed", {"on": "2026-08-01", "reference": "AA2408260054321", "amount": "540000"}),
        ("acknowledged", {"on": "2026-08-10"}),
        ("provisionally_sanctioned", {"on": "2026-08-15", "amount": "540000"}),
        ("payment", {"on": "2026-08-20", "amount": "540000"}),
    ]
    for kind, body in steps:
        claim = ok(await stage(client, ws, claim, kind, **body))
        if kind == "deficiency_memo":
            assert claim["reply_due_on"] == "2026-12-10"
            assert claim["status_document"] == "GST RFD-03 (deficiency memo)"
            memo_claim = claim
            # Listed with its reply due, open only.
            other = ok(
                await create(client, ws, period_from="2026-01-01", period_to="2026-03-31"), 201
            )
            listed = ok(
                await client.get(
                    CLAIMS,
                    params={"reply_due_before": "2026-12-31", "open_only": "true"},
                    headers=ws.headers(),
                )
            )
            assert [c["id"] for c in listed["items"]] == [memo_claim["id"]]
            everything = ok(await client.get(CLAIMS, headers=ws.headers()))
            # Reply due first, then latest period first.
            assert [c["id"] for c in everything["items"]] == [memo_claim["id"], other["id"]]
            page = ok(await client.get(CLAIMS, params={"limit": 1}, headers=ws.headers()))
            assert page["next_cursor"]
            rest = ok(
                await client.get(
                    CLAIMS, params={"limit": 1, "cursor": page["next_cursor"]}, headers=ws.headers()
                )
            )
            assert [c["id"] for c in rest["items"]] == [other["id"]]
        if kind == "filed" and claim["arn"] == "AA2408260054321":
            assert claim["reply_due_on"] is None
    before = claim
    assert (before["status"], before["outstanding_amount"]) == (
        "provisionally_sanctioned",
        "0.0000",
    )
    claim = ok(await stage(client, ws, claim, "sanctioned", on="2026-09-01", amount="540000"))
    assert claim["status"] == "paid"
    assert claim["arn"] == "AA2408260054321"
    assert [e["reference"] for e in claim["events"] if e["kind"] == "filed"] == [
        "AA2406260012345",
        "AA2408260054321",
    ]

    # Reversing the latest restores the state before it exactly.
    latest = claim["events"][-1]["id"]
    problem(await reverse(client, ws, claim, claim["events"][0]["id"]), 409, "not_latest_event")
    restored = ok(await reverse(client, ws, claim, latest))
    assert restored["version"] == claim["version"] + 1
    for field in (
        "status",
        "arn",
        "claimed_amount",
        "provisional_amount",
        "sanctioned_amount",
        "rejected_amount",
        "received_amount",
        "outstanding_amount",
        "reply_due_on",
        "next_events",
    ):
        assert restored[field] == before[field], field
    assert restored["events"][-1]["reversal_reason"] == "Entered on the wrong claim"
    problem(await reverse(client, ws, restored, latest), 409, "event_reversed")
    r = await reverse(client, ws, restored, str(uuid.uuid4()))
    assert r.status_code == 404, r.text
    _, events = await audit_and_events(ws, claim["id"])
    assert events[-1][0] == "tax_refund.stage_reversed"
    assert not AMOUNT_KEYS & set(events[-1][1])

    # Reversing back past the deficiency memo brings its deadline back.
    memo = restored
    for _ in range(4):
        memo = ok(await reverse(client, ws, memo, memo_events_live(memo)[-1]))
    assert (memo["status"], memo["reply_due_on"], memo["arn"]) == (
        "deficiency_memo",
        "2026-12-10",
        "AA2406260012345",
    )

    # Amount and date rules.
    claim = ok(
        await stage(
            client, ws, memo, "filed", on="2026-08-01", reference="AA2408260054321", amount="540000"
        )
    )
    claim = ok(await stage(client, ws, claim, "acknowledged", on="2026-08-10"))
    claim = ok(
        await stage(client, ws, claim, "provisionally_sanctioned", on="2026-08-15", amount="500000")
    )
    problem(await stage(client, ws, claim, "payment", amount="540000.01"), 422, "exceeds_claimed")
    problem(
        await stage(client, ws, claim, "payment", amount="1", on="2026-12-02"),
        422,
        "event_date_future",
    )
    problem(
        await stage(client, ws, claim, "payment", amount="1", on="2026-08-14"),
        422,
        "event_date_order",
    )
    problem(await stage(client, ws, claim, "payment"), 422, "amount_required")
    r = await stage(client, ws, {**claim, "version": claim["version"] - 1}, "payment", amount="1")
    assert r.status_code == 412, r.text
    # `on` defaults to today.
    paid = ok(await stage(client, ws, claim, "payment", amount="500000"))
    assert paid["events"][-1]["on"] == "2026-12-01"
    assert paid["status"] == "provisionally_sanctioned"


def memo_events_live(claim: dict[str, Any]) -> list[str]:
    return [e["id"] for e in claim["events"] if e["reversed_at"] is None]


# ---------------------------------------------------------------- AC5


async def test_ac5_permissions_tenant_and_entity_scope(
    client: httpx.AsyncClient, ws: Workspace, make_workspace: WorkspaceFactory
) -> None:
    default = await register(ws, GSTIN)
    claim = ok(await create(client, ws), 201)
    item = f"{CLAIMS}/{claim['id']}"

    operations = await ws.add_member(Role.OPERATIONS)
    for r in (
        await client.get(SCHEMES, headers=operations),
        await client.post(
            CALC, json={"scheme_code": ZERO_RATED, "inputs": AC1_INPUTS}, headers=operations
        ),
        await client.get(CLAIMS, headers=operations),
        await client.get(item, headers=operations),
        await create(
            client, ws, headers=operations, period_from="2026-01-01", period_to="2026-03-31"
        ),
        await client.patch(item, json={"notes": "x"}, headers=if_match(operations, 1)),
        await stage(client, ws, claim, "withdrawn", headers=operations, note="x"),
    ):
        assert r.status_code == 403, r.text
    admin = await ws.add_member(Role.ADMIN)  # finance:read, not finance:write
    assert (await client.get(CLAIMS, headers=admin)).status_code == 200
    assert (await client.get(item, headers=admin)).status_code == 200
    assert (
        await client.post(
            CALC, json={"scheme_code": ZERO_RATED, "inputs": AC1_INPUTS}, headers=admin
        )
    ).status_code == 200
    for r in (
        await create(client, ws, headers=admin, period_from="2026-01-01", period_to="2026-03-31"),
        await client.patch(item, json={"notes": "x"}, headers=if_match(admin, 1)),
        await stage(client, ws, claim, "withdrawn", headers=admin, note="x"),
        await client.delete(
            f"{item}/events/{uuid.uuid4()}", params={"reason": "x"}, headers=if_match(admin, 1)
        ),
    ):
        assert r.status_code == 403, r.text
    finance = await ws.add_member(Role.FINANCE)
    assert (await client.get(item, headers=finance)).status_code == 200

    # Tenant B sees none of A's claims and can't touch them.
    other = await make_workspace()
    assert ok(await client.get(CLAIMS, headers=other.headers()))["items"] == []
    assert (await client.get(item, headers=other.headers())).status_code == 404
    r = await client.patch(item, json={"notes": "x"}, headers=if_match(other.headers(), 1))
    assert r.status_code == 404, r.text
    r = await stage(client, other, claim, "withdrawn", note="x")
    assert r.status_code == 404, r.text
    # A's GSTIN isn't registered in B.
    problem(await create(client, other), 422, "tax_id_unknown")
    assert len(await rows(other, "SELECT id FROM tax_refund_claims")) == 0
    assert len(await rows(other, "SELECT id FROM tax_refund_claim_events")) == 0

    # A member limited to another entity: 403 on the claim, none listed.
    claim = ok(
        await stage(client, ws, claim, "filed", reference="AA2406260012345", amount="600000")
    )
    second = await second_entity(client, ws)
    await register(ws, OTHER_GSTIN, entity_id=second)
    member, membership_id = await member_headers(client, ws, Role.FINANCE)
    ok(
        await client.put(
            f"{API}/workspace/members/{membership_id}/entities",
            json={"entity_ids": [str(second)]},
            headers=ws.headers(),
        )
    )
    problem(await client.get(item, headers=member), 403, "entity_forbidden")
    problem(
        await client.patch(item, json={"notes": "x"}, headers=if_match(member, claim["version"])),
        403,
        "entity_forbidden",
    )
    problem(
        await stage(client, ws, claim, "withdrawn", headers=member, note="x"),
        403,
        "entity_forbidden",
    )
    r = await client.delete(
        f"{item}/events/{claim['events'][0]['id']}",
        params={"reason": "x"},
        headers=if_match(member, claim["version"]),
    )
    problem(r, 403, "entity_forbidden")
    assert ok(await client.get(item, headers=ws.headers()))["events"][0]["reversed_at"] is None
    assert ok(await client.get(CLAIMS, headers=member))["items"] == []
    # Their own entity's GSTIN goes through; the default entity's is refused.
    r = await create(client, ws, headers=member, entity_id=str(second), tax_id=OTHER_GSTIN)
    theirs = ok(r, 201)
    assert theirs["entity_id"] == str(second)
    r = await create(
        client,
        ws,
        headers=member,
        entity_id=str(default),
        tax_id=GSTIN,
        period_from="2025-04-01",
        period_to="2025-06-30",
    )
    problem(r, 403, "entity_forbidden")
    listed = ok(await client.get(CLAIMS, headers=member))
    assert [c["id"] for c in listed["items"]] == [theirs["id"]]
