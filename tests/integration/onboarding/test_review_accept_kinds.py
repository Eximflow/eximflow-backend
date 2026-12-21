"""Accepting onboarding proposals (#690, ADR 0724): each kind is created by the service manual
entry uses (same validation, audit and events); invalid proposals create nothing; duplicates are
linked without writing to the existing record unless `as_new`. Synthetic data."""

from __future__ import annotations

import uuid
from typing import Any

import httpx
import pytest

from app.core.onboarding_constants import ProposalKind, ProposalSource, ProposalStatus
from app.services.onboarding import validation
from tests.integration.conftest import Workspace
from tests.integration.onboarding.test_review_api import (
    API,
    BANK,
    PARTY,
    PRODUCT,
    add_proposal,
    events_of,
    load,
    make_batch,
    sql,
    with_validation,
)


async def accept(
    client: httpx.AsyncClient,
    ws: Workspace,
    batch_id: uuid.UUID,
    pid: uuid.UUID,
    *,
    version: int = 1,
    **body: Any,
) -> httpx.Response:
    return await client.post(
        f"{API}/{batch_id}/proposals/{pid}/accept",
        json=body,
        headers={**ws.headers(), "If-Match": f'W/"{version}"'},
    )


async def test_accept_party_creates_party_contact_address(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    batch_id, [file_id] = await make_batch(ws)
    values = {
        **PARTY,
        "email": "buying@northwind.example",
        "contact_name": "Lena Synthetic",
        "address_line1": "Speicherstadt 1",
        "city": "Bremen",
        "postal_code": "20457",
        "default_incoterm": "FOB",
        "default_incoterm_place": "Nhava Sheva",
    }
    evidence = [{"file_id": str(file_id), "page": 1, "field": "legal_name", "quote": "Northwind"}]
    pid = await add_proposal(
        ws, batch_id, ProposalKind.PARTY, values, occurrences=14, evidence=evidence
    )
    h = {**ws.headers(), "If-Match": 'W/"1"'}
    edit = await client.patch(
        f"{API}/{batch_id}/proposals/{pid}", json={"values": {"city": "Hamburg"}}, headers=h
    )
    assert edit.status_code == 200, edit.text

    r = await accept(client, ws, batch_id, pid, version=2, as_new=False)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "created"
    assert body["edited_fields"] == ["city"]
    assert body["decided_by"] is not None
    assert body["decided_at"] is not None
    assert body["version"] == 3
    assert r.headers["etag"] == 'W/"3"'
    record = body["created_record"]
    assert record["type"] == "party"
    assert record["label"] == PARTY["legal_name"]
    assert body["evidence"][0]["filename"] == "INV-2025-118.pdf"

    party = (await client.get(f"/api/v1/parties/{record['id']}", headers=ws.headers())).json()
    assert party["legal_name"] == PARTY["legal_name"]
    assert party["country"] == "DE"
    assert party["roles"] == ["customer"]
    assert party["default_incoterm"] == "FOB"
    assert party["default_incoterm_place"] == "Nhava Sheva"
    assert [(c["name"], c["email"]) for c in party["contacts"]] == [
        ("Lena Synthetic", "buying@northwind.example")
    ]
    assert [(a["line1"], a["city"]) for a in party["addresses"]] == [("Speicherstadt 1", "Hamburg")]

    # The party's own audit and events, as manual entry writes them.
    party_events = [t for t, _ in await events_of(ws, uuid.UUID(record["id"]))]
    assert "party.created" in party_events
    assert "party.updated" in party_events
    assert await sql(
        ws,
        "SELECT 1 FROM audit_log WHERE subject_type = 'party' AND subject_id = :i AND action = "
        "'create'",
        i=uuid.UUID(record["id"]),
    )
    assert (await events_of(ws, pid))[-1] == (
        "onboarding_proposal.accepted",
        {"kind": "party", "record_type": "party", "record_id": record["id"], "as_new": False},
    )
    row = await load(ws, pid)
    assert row.created_record_type == "party"
    assert row.edited_fields == ["city"]


async def test_accept_party_without_roles_takes_the_default_role(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    batch_id, _ = await make_batch(ws, files=())
    pid = await add_proposal(
        ws, batch_id, ProposalKind.PARTY, {"legal_name": "Roleless Synthetic SA", "country": "FR"}
    )
    r = await accept(client, ws, batch_id, pid)
    assert r.status_code == 200, r.text
    party_id = r.json()["created_record"]["id"]
    party = (await client.get(f"/api/v1/parties/{party_id}", headers=ws.headers())).json()
    assert party["roles"] == ["other"]


async def test_accept_product(client: httpx.AsyncClient, ws: Workspace) -> None:
    batch_id, _ = await make_batch(ws, files=())
    pid = await add_proposal(
        ws, batch_id, ProposalKind.PRODUCT, {**PRODUCT, "hs_code": "2915.21.00"}
    )
    r = await accept(client, ws, batch_id, pid)
    assert r.status_code == 200, r.text
    record = r.json()["created_record"]
    assert (record["type"], record["label"]) == ("product", PRODUCT["name"])
    product = (await client.get(f"/api/v1/products/{record['id']}", headers=ws.headers())).json()
    assert product["sku"] == PRODUCT["sku"]
    assert product["hs_code"].startswith("291521")
    assert "product.created" in [t for t, _ in await events_of(ws, uuid.UUID(record["id"]))]


async def test_accept_registration(client: httpx.AsyncClient, ws: Workspace) -> None:
    batch_id, _ = await make_batch(ws, files=())
    pid = await add_proposal(
        ws,
        batch_id,
        ProposalKind.COMPANY_REGISTRATION,
        {
            "type_code": "iec",
            "number": "0388000001",
            # Ids never come from a proposal: these are ignored.
            "entity_id": str(uuid.uuid4()),
            "document_id": str(uuid.uuid4()),
            "location_id": str(uuid.uuid4()),
        },
    )
    r = await accept(client, ws, batch_id, pid)
    assert r.status_code == 200, r.text
    record = r.json()["created_record"]
    assert record["type"] == "company_registration"
    reg = (await client.get(f"/api/v1/registrations/{record['id']}", headers=ws.headers())).json()
    assert (reg["type_code"], reg["number"], reg["country"]) == ("IEC", "0388000001", "IN")
    assert reg["document_id"] is None
    assert reg["location_id"] is None

    # The registration service's own refusal comes back as it is; nothing is decided.
    bad = await add_proposal(
        ws, batch_id, ProposalKind.COMPANY_REGISTRATION, {"type_code": "IEC", "number": "12"}
    )
    refused = await accept(client, ws, batch_id, bad)
    assert refused.status_code == 422, refused.text
    assert (await load(ws, bad)).status == "proposed"


async def test_accept_bank_account(client: httpx.AsyncClient, ws: Workspace) -> None:
    batch_id, _ = await make_batch(ws, files=())
    stray_entity = str(uuid.uuid4())
    # Ids never come from a proposal: a stored `entity_id` is ignored.
    pid = await add_proposal(
        ws, batch_id, ProposalKind.COMPANY_BANK_ACCOUNT, {**BANK, "entity_id": stray_entity}
    )
    # Without a currency the proposal names it until edited.
    no_currency = await add_proposal(
        ws,
        batch_id,
        ProposalKind.COMPANY_BANK_ACCOUNT,
        {k: v for k, v in BANK.items() if k != "currency"},
    )
    refused = await accept(client, ws, batch_id, no_currency)
    assert refused.status_code == 422, refused.text
    problem = refused.json()
    assert problem["details"]["code"] == "proposal_invalid"
    assert [e["field"] for e in problem["details"]["errors"]] == ["currency"]
    assert "Currency" in problem["detail"]
    # The account's name isn't guessed: the checks (#689) ask for it until a person enters it.
    no_label = await add_proposal(
        ws,
        batch_id,
        ProposalKind.COMPANY_BANK_ACCOUNT,
        {k: v for k, v in BANK.items() if k != "label"},
    )
    unnamed = await accept(client, ws, batch_id, no_label)
    assert unnamed.status_code == 422, unnamed.text
    assert [e["field"] for e in unnamed.json()["details"]["errors"]] == ["label"]

    r = await accept(client, ws, batch_id, pid)
    assert r.status_code == 200, r.text
    record = r.json()["created_record"]
    assert record["type"] == "company_bank_account"
    account = (
        await client.get(f"/api/v1/bank-accounts/{record['id']}", headers=ws.headers())
    ).json()
    assert account["iban"] == "DE89370400440532013000"
    assert account["label"] == "EUR collections"
    assert account["currency"] == "EUR"
    # The first EUR account, yet not the default: a person chooses that.
    assert account["is_default"] is False
    assert account["entity_id"] != stray_entity
    # Events of the proposal carry ids and kinds only.
    _, payload = (await events_of(ws, pid))[-1]
    assert set(payload) == {"kind", "record_type", "record_id", "as_new"}
    listed = (await client.get("/api/v1/bank-accounts", headers=ws.headers())).json()["items"]
    assert [a["id"] for a in listed] == [record["id"]]


async def test_accept_numbering_series(client: httpx.AsyncClient, ws: Workspace) -> None:
    batch_id, _ = await make_batch(ws, files=())
    pid = await add_proposal(
        ws,
        batch_id,
        ProposalKind.NUMBERING_SERIES,
        {
            "key": "invoice",
            "template": "EXP/{fy}/{seq:4}",
            "reset": "fiscal_year",
            "next_value": "119",
        },
    )
    # Otherwise valid (consolidation always proposes a next number), but not a series we number.
    unknown = await add_proposal(
        ws,
        batch_id,
        ProposalKind.NUMBERING_SERIES,
        {"key": "spaceship", "template": "S-{seq:4}", "next_value": "1"},
    )
    no_next = await add_proposal(
        ws, batch_id, ProposalKind.NUMBERING_SERIES, {"key": "proforma", "template": "PI-{seq:4}"}
    )
    r = await accept(client, ws, batch_id, pid)
    assert r.status_code == 200, r.text
    assert r.json()["created_record"]["type"] == "numbering_series"
    series = {
        s["key"]: s
        for s in (await client.get("/api/v1/numbering-series", headers=ws.headers())).json()
    }
    assert series["invoice"]["template"] == "EXP/{fy}/{seq:4}"
    assert series["invoice"]["next_value"] == 119
    assert series["invoice"]["reset"] == "fiscal_year"
    refused = await accept(client, ws, batch_id, unknown)
    assert refused.status_code == 422
    assert [(e["field"], e["code"]) for e in refused.json()["details"]["errors"]] == [
        ("key", "series_unknown")
    ]
    # The checks (#689) need the next number (1 or more).
    missing = await accept(client, ws, batch_id, no_next)
    assert missing.status_code == 422
    assert [(e["field"], e["code"]) for e in missing.json()["details"]["errors"]] == [
        ("next_value", "next_value_invalid")
    ]


# ---------------------------------------------------------------- AC4


async def test_invalid_is_refused(
    client: httpx.AsyncClient, ws: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With the shared checks stubbed (#689 not merged on this base), errors come from a
    monkeypatched validator; the importer's own check is exercised too."""
    batch_id, _ = await make_batch(ws, files=())
    pid = await add_proposal(ws, batch_id, ProposalKind.PARTY, PARTY)
    with_validation(
        monkeypatch,
        {
            pid: validation.Validation(
                errors=(validation.Issue("tax_id", "tax_id_invalid", "Tax ID is not valid."),),
                warnings=(validation.Issue("city", "city_missing", "City is missing."),),
            )
        },
    )
    r = await accept(client, ws, batch_id, pid)
    assert r.status_code == 422, r.text
    problem = r.json()
    assert problem["details"]["code"] == "proposal_invalid"
    assert problem["details"]["errors"] == [
        {"field": "tax_id", "code": "tax_id_invalid", "message": "Tax ID is not valid."}
    ]
    assert problem["detail"] == "Fix 1 field before accepting: Tax ID is not valid."
    assert (await client.get("/api/v1/parties", headers=ws.headers())).json()["items"] == []
    row = await load(ws, pid)
    assert (row.status, row.version, row.decided_at) == ("proposed", 1, None)

    # Warnings alone don't block.
    with_validation(
        monkeypatch,
        {pid: validation.Validation(warnings=(validation.Issue(None, "w", "Check it."),))},
    )
    ok = await accept(client, ws, batch_id, pid)
    assert ok.status_code == 200, ok.text
    assert ok.json()["warnings"] == [{"field": None, "code": "w", "message": "Check it."}]

    # The importer's own checks: no country.
    no_country = await add_proposal(
        ws, batch_id, ProposalKind.PARTY, {"legal_name": "Countryless Synthetic Ltd"}
    )
    r = await accept(client, ws, batch_id, no_country)
    assert r.status_code == 422
    assert [e["field"] for e in r.json()["details"]["errors"]] == ["country"]
    # An Incoterm the party can't take: nothing is created either.
    bad_incoterm = await add_proposal(
        ws,
        batch_id,
        ProposalKind.PARTY,
        {**PARTY, "legal_name": "Ok Synthetic", "default_incoterm": "XYZ"},
    )
    r = await accept(client, ws, batch_id, bad_incoterm)
    assert r.status_code == 422
    assert r.json()["details"]["errors"][0]["field"] == "default_incoterm"
    names = [
        p["legal_name"]
        for p in (await client.get("/api/v1/parties", headers=ws.headers())).json()["items"]
    ]
    assert names == [PARTY["legal_name"]]


async def test_duplicate_links_without_writing(
    client: httpx.AsyncClient, ws: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    h = ws.headers()
    created = await client.post(
        "/api/v1/parties",
        json={
            "legal_name": PARTY["legal_name"],
            "country": "DE",
            "roles": ["customer"],
        },
        headers=h,
    )
    assert created.status_code == 201, created.text
    existing = created.json()
    existing_id = uuid.UUID(existing["id"])
    before = (await client.get(f"/api/v1/parties/{existing_id}", headers=h)).json()
    batch_id, _ = await make_batch(ws, files=())

    # Consolidation marked it a duplicate.
    marked = await add_proposal(
        ws,
        batch_id,
        ProposalKind.PARTY,
        {**PARTY, "city": "Hamburg", "default_incoterm": "CIF"},
        duplicate_of=("party", existing_id),
    )
    r = await accept(client, ws, batch_id, marked)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "linked"
    assert body["created_record"]["id"] == str(existing_id)
    assert body["duplicate_of"] == {
        "type": "party",
        "id": str(existing_id),
        "label": PARTY["legal_name"],
    }
    assert (await events_of(ws, marked))[-1] == (
        "onboarding_proposal.linked",
        {"kind": "party", "record_type": "party", "record_id": str(existing_id)},
    )

    # Not marked, but the importer's dedupe finds it at accept time (same name and country): linked too.
    found_late = await add_proposal(ws, batch_id, ProposalKind.PARTY, PARTY)
    r = await accept(client, ws, batch_id, found_late)
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "linked"
    assert r.json()["created_record"]["id"] == str(existing_id)

    # The checks (#689) report a duplicate of a live product: linked as well.
    product = await client.post(
        "/api/v1/products",
        json={"sku": "SYN-EXISTING", "name": "Synthetic acetic acid", "unit": "KGM"},
        headers=h,
    )
    assert product.status_code == 201, product.text
    product_id = uuid.UUID(product.json()["id"])
    reported = await add_proposal(
        ws, batch_id, ProposalKind.PRODUCT, {**PRODUCT, "sku": "SYN-OTHER"}
    )
    with_validation(
        monkeypatch,
        {
            reported: validation.Validation(
                duplicate_of=("product", product_id), duplicate_reason="Same name"
            )
        },
    )
    r = await accept(client, ws, batch_id, reported)
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "linked"
    assert r.json()["created_record"] == {
        "type": "product",
        "id": str(product_id),
        "label": "Synthetic acetic acid",
    }

    after = (await client.get(f"/api/v1/parties/{existing_id}", headers=h)).json()
    assert (after["version"], after["updated_at"]) == (before["version"], before["updated_at"])
    assert after["addresses"] == before["addresses"]
    assert after["default_incoterm"] is None
    assert len((await client.get("/api/v1/parties", headers=h)).json()["items"]) == 1
    assert "party.updated" not in [t for t, _ in await events_of(ws, existing_id)]


async def test_as_new_creates(client: httpx.AsyncClient, ws: Workspace) -> None:
    h = ws.headers()
    created = await client.post(
        "/api/v1/parties",
        json={"legal_name": PARTY["legal_name"], "country": "DE", "roles": ["customer"]},
        headers=h,
    )
    existing_id = uuid.UUID(created.json()["id"])
    batch_id, _ = await make_batch(ws, files=())
    pid = await add_proposal(
        ws, batch_id, ProposalKind.PARTY, PARTY, duplicate_of=("party", existing_id)
    )
    r = await accept(client, ws, batch_id, pid, as_new=True)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "created"
    new_id = body["created_record"]["id"]
    assert new_id != str(existing_id)
    assert (await events_of(ws, pid))[-1][1]["as_new"] is True
    parties = (await client.get("/api/v1/parties", headers=h)).json()["items"]
    assert sorted(p["id"] for p in parties) == sorted([str(existing_id), new_id])
    assert (await load(ws, pid)).status == ProposalStatus.CREATED

    # Bulk as_new must not bypass individual review of an AI proposal.
    ai_id = await add_proposal(
        ws, batch_id, ProposalKind.PARTY, PARTY, duplicate_of=("party", existing_id)
    )
    # Rules-based proposals remain eligible for bulk creation.
    again = await add_proposal(
        ws,
        batch_id,
        ProposalKind.PARTY,
        PARTY,
        source=ProposalSource.RULES,
        duplicate_of=("party", existing_id),
    )
    bulk = await client.post(
        f"{API}/{batch_id}/proposals/decide",
        json={"decision": "accept", "ids": [str(ai_id), str(again)], "as_new": True},
        headers=h,
    )
    assert bulk.status_code == 200
    refused, created = bulk.json()["results"]
    assert refused["id"] == str(ai_id)
    assert refused["error"]["code"] == "individual_review_required"
    assert (await load(ws, ai_id)).status == ProposalStatus.PROPOSED
    assert created == {"id": str(again), "status": "created", "error": None}
    assert len((await client.get("/api/v1/parties", headers=h)).json()["items"]) == 3


async def test_duplicate_must_be_a_live_record_of_the_same_kind(
    client: httpx.AsyncClient, ws: Workspace, other_ws: Workspace
) -> None:
    h = ws.headers()
    gone = await client.post(
        "/api/v1/parties",
        json={"legal_name": "Archived Synthetic Ltd", "country": "GB", "roles": ["customer"]},
        headers=h,
    )
    gone_id = uuid.UUID(gone.json()["id"])
    archived = await client.delete(f"/api/v1/parties/{gone_id}", headers={**h, "If-Match": 'W/"1"'})
    assert archived.status_code == 204, archived.text
    live = await client.post(
        "/api/v1/parties",
        json={"legal_name": "Live Synthetic Ltd", "country": "GB", "roles": ["customer"]},
        headers=h,
    )
    live_id = uuid.UUID(live.json()["id"])
    elsewhere = await client.post(
        "/api/v1/parties",
        json={"legal_name": "Other Tenant Synthetic Ltd", "country": "GB", "roles": ["customer"]},
        headers=other_ws.headers(),
    )
    elsewhere_id = uuid.UUID(elsewhere.json()["id"])
    batch_id, _ = await make_batch(ws, files=())

    # Each case has its own, clearly different name and SKU: the checks (#689) run at accept
    # time with fuzzy name matching, so a record an earlier case created with `as_new` (or a
    # near-identical name) would be found as a live duplicate.
    words = ("", "Aurora Polymers", "Kestrel Textiles", "Marigold Spices", "Quartz", "Juniper")

    def party(n: int) -> dict[str, str]:
        return {"legal_name": f"{words[n]} Synthetic GmbH", "country": "DE"}

    def product(n: int) -> dict[str, str]:
        return {"sku": f"SYN-STALE-{n}", "name": f"{words[n]} synthetic resin", "unit": "kg"}

    cases = [
        (ProposalKind.PARTY, party(1), ("party", uuid.uuid4())),  # no such record
        (ProposalKind.PARTY, party(2), ("party", gone_id)),  # archived
        (ProposalKind.PARTY, party(3), ("party", elsewhere_id)),  # another workspace's
        (ProposalKind.PRODUCT, product(4), ("party", live_id)),  # another kind
        (ProposalKind.PRODUCT, product(5), ("product", live_id)),  # a party id as a product
    ]
    for kind, values, duplicate in cases:
        pid = await add_proposal(ws, batch_id, kind, values, duplicate_of=duplicate)
        r = await accept(client, ws, batch_id, pid)
        assert r.status_code == 422, (duplicate, r.text)
        assert r.json()["details"]["code"] == "duplicate_not_found"
        row = await load(ws, pid)
        assert (row.status, row.version, row.created_record_id) == ("proposed", 1, None)
        # As a new record it can still be accepted.
        created = await accept(client, ws, batch_id, pid, as_new=True)
        assert created.status_code == 200, created.text
        assert created.json()["status"] == "created"
    names = sorted(
        p["legal_name"] for p in (await client.get("/api/v1/parties", headers=h)).json()["items"]
    )
    assert names == sorted(["Live Synthetic Ltd", *(party(n)["legal_name"] for n in (1, 2, 3))])

    # A stale stored duplicate, but the checks find a live record now: linked to the live one.
    found_now = await add_proposal(
        ws, batch_id, ProposalKind.PARTY, party(1), duplicate_of=("party", gone_id)
    )
    r = await accept(client, ws, batch_id, found_now)
    assert r.status_code == 200, r.text
    linked_to = r.json()["created_record"]
    assert r.json()["status"] == "linked"
    assert linked_to["id"] != str(gone_id)
    assert linked_to["label"] == party(1)["legal_name"]
