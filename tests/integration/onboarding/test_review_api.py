"""Onboarding import review API (#690, ADR 0724): list and read, edit, reject, bulk decisions,
closed imports, tenant isolation, permissions and bank masking. Synthetic data; proposals are
inserted directly (no readers)."""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Any

import httpx
import pytest
from sqlalchemy import text

from app.core.constants import ActorType, Role
from app.core.onboarding_constants import (
    OnboardingImportStatus,
    ProposalKind,
    ProposalSource,
    ProposalStatus,
    SourceKind,
)
from app.core.tenancy import TenantContext
from app.db.session import tenant_session
from app.models.onboarding_import import (
    OnboardingImport,
    OnboardingImportFile,
    OnboardingProposal,
)
from app.repositories.onboarding_import import onboarding_repositories
from app.services.onboarding import validation
from tests.integration.conftest import Workspace

API = "/api/v1/onboarding-imports"

PARTY = {
    "legal_name": "Northwind Trading Synthetic GmbH",
    "roles": "customer",
    "country": "DE",
    "tax_id": "DE123456789",
}
PRODUCT = {"sku": "SYN-ACID-01", "name": "Synthetic acetic acid", "unit": "kg"}
IBAN = "DE89 3704 0044 0532 0130 00"
BANK = {
    "label": "EUR collections",
    "bank_name": "Synthetic Bank AG",
    "account_holder": "Synthetic Exports Pvt Ltd",
    "iban": IBAN,
    "swift_bic": "COBADEFFXXX",
    "currency": "EUR",
    "country": "DE",
}


def ctx_for(ws: Workspace) -> TenantContext:
    return TenantContext(tenant_id=ws.tenant_id, actor_type=ActorType.SYSTEM)


async def make_batch(
    ws: Workspace,
    *,
    files: tuple[str, ...] = ("INV-2025-118.pdf",),
    status: OnboardingImportStatus = OnboardingImportStatus.OPEN,
) -> tuple[uuid.UUID, list[uuid.UUID]]:
    async with onboarding_repositories(ctx_for(ws), ws.sessions) as repos:
        batch = await repos.imports.add(
            OnboardingImport(
                tenant_id=ws.tenant_id,
                name="Old documents",
                home_country="IN",
                budget_usd=Decimal("5.00"),
                status=status,
                created_by=ws.owner_id,
            )
        )
        ids: list[uuid.UUID] = []
        for n, name in enumerate(files):
            row = await repos.files.add(
                OnboardingImportFile(
                    tenant_id=ws.tenant_id,
                    onboarding_import_id=batch.id,
                    filename=name,
                    mime_type="application/pdf",
                    size_bytes=1024,
                    file_sha256=uuid.uuid4().hex * 2,
                    file_key=f"onboarding/{batch.id}/{n}.pdf",
                    source_kind=SourceKind.PDF,
                )
            )
            ids.append(row.id)
        return batch.id, ids


async def add_proposal(
    ws: Workspace,
    batch_id: uuid.UUID,
    kind: ProposalKind,
    values: dict[str, str],
    *,
    status: ProposalStatus = ProposalStatus.PROPOSED,
    source: ProposalSource = ProposalSource.AI,
    occurrences: int = 1,
    evidence: list[dict[str, Any]] | None = None,
    errors: list[dict[str, Any]] | None = None,
    duplicate_of: tuple[str, uuid.UUID] | None = None,
) -> uuid.UUID:
    async with onboarding_repositories(ctx_for(ws), ws.sessions) as repos:
        row = OnboardingProposal(
            tenant_id=ws.tenant_id,
            onboarding_import_id=batch_id,
            kind=kind,
            status=status,
            source=(ProposalSource.RULES if kind is ProposalKind.COMPANY_BANK_ACCOUNT else source),
            values=values,
            evidence=evidence or [],
            errors=errors or [],
            occurrences=occurrences,
            confidence=Decimal("0.9"),
            duplicate_of_type=duplicate_of[0] if duplicate_of else None,
            duplicate_of_id=duplicate_of[1] if duplicate_of else None,
            duplicate_reason="Same tax ID" if duplicate_of else None,
        )
        await repos.proposals.add_many([row])
        return row.id


async def load(ws: Workspace, proposal_id: uuid.UUID) -> OnboardingProposal:
    async with onboarding_repositories(ctx_for(ws), ws.sessions) as repos:
        row = await repos.proposals.get(proposal_id)
        assert row is not None
        repos.proposals.db.expunge(row)
        return row


async def sql(ws: Workspace, statement: str, **params: Any) -> list[Any]:
    async with tenant_session(ctx_for(ws), ws.sessions) as s:
        return list((await s.execute(text(statement), params)).all())


async def events_of(ws: Workspace, subject_id: uuid.UUID) -> list[tuple[str, dict[str, Any]]]:
    rows = await sql(
        ws,
        "SELECT type, payload FROM domain_events WHERE subject_id = :i ORDER BY created_at",
        i=subject_id,
    )
    return [(t, p) for t, p in rows]


async def etag(
    client: httpx.AsyncClient, headers: dict[str, str], batch_id: uuid.UUID, pid: uuid.UUID
) -> str:
    r = await client.get(f"{API}/{batch_id}/proposals/{pid}", headers=headers)
    assert r.status_code == 200, r.text
    return r.headers["etag"]


def with_validation(
    monkeypatch: pytest.MonkeyPatch, by_id: dict[uuid.UUID, validation.Validation]
) -> None:
    """The shared checks (#689) answer `by_id` for these proposals, nothing for others."""

    async def fake(
        ctx: TenantContext, session: Any, *, home_country: str, proposals: Any
    ) -> dict[uuid.UUID, validation.Validation]:
        return {p.id: by_id.get(p.id, validation.Validation()) for p in proposals}

    monkeypatch.setattr(validation, "validate_proposals", fake)


# ---------------------------------------------------------------- AC1 list and read


async def test_list_filters_and_order(client: httpx.AsyncClient, ws: Workspace) -> None:
    batch_id, [file_id] = await make_batch(ws)
    evidence = [{"file_id": str(file_id), "page": 1, "field": "legal_name", "quote": "Northwind"}]
    p_low = await add_proposal(ws, batch_id, ProposalKind.PARTY, PARTY, occurrences=2)
    p_high = await add_proposal(
        ws, batch_id, ProposalKind.PARTY, PARTY, occurrences=14, evidence=evidence
    )
    product = await add_proposal(
        ws,
        batch_id,
        ProposalKind.PRODUCT,
        PRODUCT,
        occurrences=30,
        errors=[{"field": "hs_code", "code": "hs_invalid", "message": "HS code is not valid."}],
    )
    dup = await add_proposal(
        ws, batch_id, ProposalKind.PARTY, PARTY, duplicate_of=("party", uuid.uuid4())
    )
    rejected = await add_proposal(
        ws, batch_id, ProposalKind.PARTY, PARTY, status=ProposalStatus.REJECTED
    )
    h = ws.headers()

    r = await client.get(f"{API}/{batch_id}/proposals", headers=h)
    assert r.status_code == 200, r.text
    items = r.json()["items"]
    # Kind, then most seen first, then id; every review status.
    party_ids = sorted([dup, rejected], key=str)
    assert [i["id"] for i in items] == [
        str(p_high),
        str(p_low),
        *[str(p) for p in party_ids],
        str(product),
    ]
    first = items[0]
    assert first["evidence"] == [
        {
            "file_id": str(file_id),
            "filename": "INV-2025-118.pdf",
            "page": 1,
            "field": "legal_name",
            "quote": "Northwind",
        }
    ]
    assert first["values"] == PARTY
    assert first["confidence"] == 0.9
    assert first["status"] == "proposed"

    async def ids(**params: Any) -> list[str]:
        r = await client.get(f"{API}/{batch_id}/proposals", params=params, headers=h)
        assert r.status_code == 200, r.text
        return [i["id"] for i in r.json()["items"]]

    assert await ids(kind="product") == [str(product)]
    assert await ids(status="rejected") == [str(rejected)]
    assert await ids(has_errors=True) == [str(product)]
    assert str(product) not in await ids(has_errors=False)
    assert await ids(duplicates=True) == [str(dup)]
    assert await ids(status="raw") == []

    # Cursor pages walk the same order.
    page1 = (await client.get(f"{API}/{batch_id}/proposals", params={"limit": 2}, headers=h)).json()
    page2 = (
        await client.get(
            f"{API}/{batch_id}/proposals",
            params={"limit": 2, "cursor": page1["next_cursor"]},
            headers=h,
        )
    ).json()
    page3 = (
        await client.get(
            f"{API}/{batch_id}/proposals",
            params={"limit": 2, "cursor": page2["next_cursor"]},
            headers=h,
        )
    ).json()
    walked = [i["id"] for p in (page1, page2, page3) for i in p["items"]]
    assert walked == [i["id"] for i in items]
    assert page3["next_cursor"] is None

    missing = await client.get(f"{API}/{uuid.uuid4()}/proposals", headers=h)
    assert missing.status_code == 404
    assert missing.json()["details"]["code"] == "onboarding_import_not_found"


async def test_raw_and_merged_are_hidden(client: httpx.AsyncClient, ws: Workspace) -> None:
    batch_id, _ = await make_batch(ws, files=())
    raw = await add_proposal(ws, batch_id, ProposalKind.PARTY, PARTY, status=ProposalStatus.RAW)
    merged = await add_proposal(
        ws, batch_id, ProposalKind.PARTY, PARTY, status=ProposalStatus.MERGED
    )
    shown = await add_proposal(ws, batch_id, ProposalKind.PARTY, PARTY)
    h = ws.headers()
    r = await client.get(f"{API}/{batch_id}/proposals", headers=h)
    assert [i["id"] for i in r.json()["items"]] == [str(shown)]
    for pid in (raw, merged):
        got = await client.get(f"{API}/{batch_id}/proposals/{pid}", headers=h)
        assert got.status_code == 404
        assert got.json()["details"]["code"] == "proposal_not_found"
        accept = await client.post(
            f"{API}/{batch_id}/proposals/{pid}/accept", headers={**h, "If-Match": 'W/"1"'}
        )
        assert accept.status_code == 404
    # A proposal of another import of the workspace is not found under this one.
    other_batch, _ = await make_batch(ws, files=())
    assert (
        await client.get(f"{API}/{other_batch}/proposals/{shown}", headers=h)
    ).status_code == 404
    ok = await client.get(f"{API}/{batch_id}/proposals/{shown}", headers=h)
    assert ok.status_code == 200
    assert ok.headers["etag"] == 'W/"1"'


# ---------------------------------------------------------------- AC2 edit


async def test_edit_revalidates(
    client: httpx.AsyncClient, ws: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    batch_id, _ = await make_batch(ws, files=())
    pid = await add_proposal(ws, batch_id, ProposalKind.PARTY, {**PARTY, "city": "Hamburg"})
    with_validation(
        monkeypatch,
        {
            pid: validation.Validation(
                warnings=(validation.Issue("tax_id", "tax_id_unchecked", "Check the tax ID."),)
            )
        },
    )
    h = ws.headers()
    r = await client.patch(
        f"{API}/{batch_id}/proposals/{pid}",
        json={"values": {"city": None, "display_name": "Northwind", "country": " de "}},
        headers={**h, "If-Match": 'W/"1"'},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert r.headers["etag"] == 'W/"2"'
    assert body["version"] == 2
    assert "city" not in body["values"]
    assert body["values"]["display_name"] == "Northwind"
    assert body["values"]["country"] == "de"
    assert body["edited_fields"] == ["city", "country", "display_name"]
    assert body["warnings"] == [
        {"field": "tax_id", "code": "tax_id_unchecked", "message": "Check the tax ID."}
    ]
    assert body["status"] == "proposed"

    row = await load(ws, pid)
    # Edits are kept apart from what was read.
    assert row.values == {**PARTY, "city": "Hamburg"}
    assert row.edits == {"city": "", "display_name": "Northwind", "country": "de"}
    assert await events_of(ws, pid) == [
        ("onboarding_proposal.edited", {"fields": ["city", "country", "display_name"]})
    ]
    [(summary, changes)] = await sql(
        ws,
        "SELECT summary, changes FROM audit_log WHERE subject_id = :i AND subject_type = "
        "'onboarding_proposal'",
        i=pid,
    )
    assert "Northwind" not in summary
    assert changes == {f: {"changed": True} for f in ("city", "country", "display_name")}


async def test_edit_errors(client: httpx.AsyncClient, ws: Workspace) -> None:
    batch_id, _ = await make_batch(ws, files=())
    pid = await add_proposal(ws, batch_id, ProposalKind.PARTY, PARTY)
    h = ws.headers()
    url = f"{API}/{batch_id}/proposals/{pid}"
    v1 = {**h, "If-Match": 'W/"1"'}

    unknown = await client.patch(url, json={"values": {"iban": "X"}}, headers=v1)
    assert unknown.status_code == 422
    assert unknown.json()["details"]["code"] == "field_unknown"
    too_long = await client.patch(url, json={"values": {"notes": "x" * 2001}}, headers=v1)
    assert too_long.status_code == 422
    assert too_long.json()["details"]["code"] == "value_too_long"
    missing = await client.patch(url, json={"values": {"city": "Bremen"}}, headers=h)
    assert missing.status_code == 428
    stale = await client.patch(
        url, json={"values": {"city": "Bremen"}}, headers={**h, "If-Match": 'W/"7"'}
    )
    assert stale.status_code == 412
    assert (await load(ws, pid)).edits == {}

    rejected = await client.post(f"{url}/reject", headers=v1)
    assert rejected.status_code == 200
    # Decided: 409 even with the old ETag (status before version).
    decided = await client.patch(url, json={"values": {"city": "Bremen"}}, headers=v1)
    assert decided.status_code == 409
    assert decided.json()["details"]["code"] == "proposal_decided"
    nothing = await client.patch(
        f"{API}/{batch_id}/proposals/{uuid.uuid4()}", json={"values": {"city": "x"}}, headers=v1
    )
    assert nothing.status_code == 404


# ---------------------------------------------------------------- AC5 reject and bulk


async def test_reject(client: httpx.AsyncClient, ws: Workspace) -> None:
    batch_id, _ = await make_batch(ws, files=())
    pid = await add_proposal(ws, batch_id, ProposalKind.PARTY, PARTY)
    h = ws.headers()
    url = f"{API}/{batch_id}/proposals/{pid}/reject"
    assert (await client.post(url, headers=h)).status_code == 428
    assert (await client.post(url, headers={**h, "If-Match": 'W/"3"'})).status_code == 412
    r = await client.post(url, headers={**h, "If-Match": 'W/"1"'})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "rejected"
    assert body["created_record"] is None
    assert body["decided_by"] is not None
    assert body["decided_at"] is not None
    assert body["version"] == 2
    assert r.headers["etag"] == 'W/"2"'
    parties = await client.get("/api/v1/parties", headers=h)
    assert parties.json()["items"] == []
    assert await events_of(ws, pid) == [("onboarding_proposal.rejected", {"kind": "party"})]
    again = await client.post(url, headers={**h, "If-Match": 'W/"2"'})
    assert again.status_code == 409
    assert again.json()["details"]["code"] == "proposal_decided"


async def test_bulk_partial_success(client: httpx.AsyncClient, ws: Workspace) -> None:
    h = ws.headers()
    existing = await client.post(
        "/api/v1/parties",
        json={"legal_name": "Old Buyer Synthetic Ltd", "country": "GB", "roles": ["customer"]},
        headers=h,
    )
    assert existing.status_code == 201, existing.text
    existing_id = uuid.UUID(existing.json()["id"])
    batch_id, _ = await make_batch(ws, files=())
    good = await add_proposal(ws, batch_id, ProposalKind.PARTY, PARTY, source=ProposalSource.RULES)
    linked = await add_proposal(
        ws,
        batch_id,
        ProposalKind.PARTY,
        {"legal_name": "Old Buyer Synthetic Ltd", "country": "GB"},
        duplicate_of=("party", existing_id),
        source=ProposalSource.RULES,
    )
    bad = await add_proposal(
        ws,
        batch_id,
        ProposalKind.PARTY,
        {"legal_name": "No Country Ltd"},
        source=ProposalSource.RULES,
    )
    done = await add_proposal(
        ws, batch_id, ProposalKind.PARTY, PARTY, status=ProposalStatus.REJECTED
    )
    unknown = uuid.uuid4()

    r = await client.post(
        f"{API}/{batch_id}/proposals/decide",
        json={"decision": "accept", "ids": [str(i) for i in (good, linked, bad, done, unknown)]},
        headers=h,
    )
    assert r.status_code == 200, r.text
    results = r.json()["results"]
    assert [(x["id"], x["status"]) for x in results] == [
        (str(good), "created"),
        (str(linked), "linked"),
        (str(bad), "proposed"),
        (str(done), "rejected"),
        (str(unknown), None),
    ]
    assert results[0]["error"] is None
    assert results[1]["error"] is None
    assert results[2]["error"]["code"] == "proposal_invalid"
    assert "Country" in results[2]["error"]["message"]
    assert results[3]["error"]["code"] == "proposal_decided"
    assert results[4]["error"]["code"] == "proposal_not_found"

    # The refused one undid nothing of the others.
    parties = (await client.get("/api/v1/parties", headers=h)).json()["items"]
    assert sorted(p["legal_name"] for p in parties) == sorted(
        ["Old Buyer Synthetic Ltd", PARTY["legal_name"]]
    )
    assert (await load(ws, good)).status == ProposalStatus.CREATED
    assert (await load(ws, linked)).created_record_id == existing_id
    bad_row = await load(ws, bad)
    assert (bad_row.status, bad_row.version, bad_row.decided_at) == ("proposed", 1, None)
    assert await events_of(ws, bad) == []

    rejected = await client.post(
        f"{API}/{batch_id}/proposals/decide",
        json={"decision": "reject", "ids": [str(bad)]},
        headers=h,
    )
    assert rejected.json()["results"] == [{"id": str(bad), "status": "rejected", "error": None}]


async def test_bulk_limit(client: httpx.AsyncClient, ws: Workspace) -> None:
    batch_id, _ = await make_batch(ws, files=())
    h = ws.headers()
    url = f"{API}/{batch_id}/proposals/decide"
    too_many = [str(uuid.uuid4()) for _ in range(201)]
    r = await client.post(url, json={"decision": "accept", "ids": too_many}, headers=h)
    assert r.status_code == 422
    r = await client.post(url, json={"decision": "accept", "ids": []}, headers=h)
    assert r.status_code == 422
    r = await client.post(
        f"{API}/{uuid.uuid4()}/proposals/decide",
        json={"decision": "accept", "ids": too_many[:1]},
        headers=h,
    )
    assert r.status_code == 404


# ---------------------------------------------------------------- AC6 closed batch


async def test_closed_batch_refuses_decisions(client: httpx.AsyncClient, ws: Workspace) -> None:
    batch_id, _ = await make_batch(ws, files=(), status=OnboardingImportStatus.CLOSED)
    pid = await add_proposal(ws, batch_id, ProposalKind.PARTY, PARTY)
    h = {**ws.headers(), "If-Match": 'W/"1"'}
    base = f"{API}/{batch_id}/proposals"
    answers = [
        await client.patch(f"{base}/{pid}", json={"values": {"city": "Kiel"}}, headers=h),
        await client.post(f"{base}/{pid}/accept", json={}, headers=h),
        await client.post(f"{base}/{pid}/reject", headers=h),
        await client.post(
            f"{base}/decide", json={"decision": "reject", "ids": [str(pid)]}, headers=h
        ),
        # Status before version: a stale ETag still gets the meaningful 409.
        await client.post(f"{base}/{pid}/reject", headers={**h, "If-Match": 'W/"9"'}),
    ]
    for r in answers:
        assert r.status_code == 409, r.text
        assert r.json()["details"]["code"] == "onboarding_import_closed"
    # Still readable.
    assert (await client.get(f"{base}/{pid}", headers=h)).status_code == 200
    row = await load(ws, pid)
    assert (row.status, row.version, row.edits) == ("proposed", 1, {})


# ---------------------------------------------------------------- AC7 tenant isolation


async def test_other_tenant_gets_404(
    client: httpx.AsyncClient, ws: Workspace, other_ws: Workspace
) -> None:
    batch_id, _ = await make_batch(ws, files=())
    pid = await add_proposal(ws, batch_id, ProposalKind.PARTY, PARTY)
    h = {**other_ws.headers(), "If-Match": 'W/"1"'}
    base = f"{API}/{batch_id}/proposals"
    answers = [
        await client.get(base, headers=h),
        await client.get(f"{base}/{pid}", headers=h),
        await client.patch(f"{base}/{pid}", json={"values": {"city": "Kiel"}}, headers=h),
        await client.post(f"{base}/{pid}/accept", json={}, headers=h),
        await client.post(f"{base}/{pid}/reject", headers=h),
        await client.post(
            f"{base}/decide", json={"decision": "accept", "ids": [str(pid)]}, headers=h
        ),
    ]
    assert [r.status_code for r in answers] == [404] * 6
    row = await load(ws, pid)
    assert (row.status, row.version, row.edits) == ("proposed", 1, {})
    assert (await client.get("/api/v1/parties", headers=other_ws.headers())).json()["items"] == []
    assert (await client.get("/api/v1/parties", headers=ws.headers())).json()["items"] == []


# ---------------------------------------------------------------- AC8 permissions and masking


async def test_without_master_write_is_403(client: httpx.AsyncClient, ws: Workspace) -> None:
    batch_id, _ = await make_batch(ws, files=())
    pid = await add_proposal(ws, batch_id, ProposalKind.PARTY, PARTY)
    for role in (Role.VIEWER, Role.FINANCE):
        h = {**(await ws.add_member(role)), "If-Match": 'W/"1"'}
        base = f"{API}/{batch_id}/proposals"
        answers = [
            await client.get(base, headers=h),
            await client.get(f"{base}/{pid}", headers=h),
            await client.patch(f"{base}/{pid}", json={"values": {"city": "Kiel"}}, headers=h),
            await client.post(f"{base}/{pid}/accept", json={}, headers=h),
            await client.post(f"{base}/{pid}/reject", headers=h),
            await client.post(
                f"{base}/decide", json={"decision": "reject", "ids": [str(pid)]}, headers=h
            ),
        ]
        assert [r.status_code for r in answers] == [403] * 6, role
    assert (await load(ws, pid)).status == "proposed"


async def test_kind_permissions_on_accept(client: httpx.AsyncClient, ws: Workspace) -> None:
    batch_id, _ = await make_batch(ws, files=())
    bank = await add_proposal(ws, batch_id, ProposalKind.COMPANY_BANK_ACCOUNT, BANK)
    reg = await add_proposal(
        ws,
        batch_id,
        ProposalKind.COMPANY_REGISTRATION,
        {"type_code": "IEC", "number": "0388000001"},
    )
    series = await add_proposal(
        ws,
        batch_id,
        ProposalKind.NUMBERING_SERIES,
        {"key": "invoice", "template": "INV/{fy}/{seq:4}"},
    )
    party = await add_proposal(ws, batch_id, ProposalKind.PARTY, PARTY, source=ProposalSource.RULES)
    base = f"{API}/{batch_id}/proposals"
    sales = await ws.add_member(Role.SALES)  # master:write only
    admin = await ws.add_member(Role.ADMIN)  # settings:manage, no finance:write

    for headers, pid in ((sales, bank), (admin, bank), (sales, reg), (sales, series)):
        r = await client.post(
            f"{base}/{pid}/accept", json={}, headers={**headers, "If-Match": 'W/"1"'}
        )
        assert r.status_code == 403, r.text
        assert r.json()["details"]["code"] == "kind_forbidden"
    bulk = await client.post(
        f"{base}/decide",
        json={"decision": "accept", "ids": [str(bank), str(party)]},
        headers=sales,
    )
    assert [(x["status"], (x["error"] or {}).get("code")) for x in bulk.json()["results"]] == [
        ("proposed", "kind_forbidden"),
        ("created", None),
    ]
    # Sales may still edit and reject them (reading and editing need master:write).
    edited = await client.patch(
        f"{base}/{series}", json={"values": {"reset": "fiscal_year"}},
        headers={**sales, "If-Match": 'W/"1"'},
    )  # fmt: skip
    assert edited.status_code == 200, edited.text
    accepted = await client.post(
        f"{base}/{reg}/accept", json={}, headers={**admin, "If-Match": 'W/"1"'}
    )
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["status"] == "created"
    assert (await load(ws, bank)).status == "proposed"


async def test_bank_values_masked_without_reveal(client: httpx.AsyncClient, ws: Workspace) -> None:
    batch_id, [file_id] = await make_batch(ws, files=("bank-letter.pdf",))
    evidence = [{"file_id": str(file_id), "page": 1, "field": "iban", "quote": f"IBAN {IBAN}"}]
    pid = await add_proposal(
        ws,
        batch_id,
        ProposalKind.COMPANY_BANK_ACCOUNT,
        {**BANK, "account_number": "0532013000", "ad_code": "0123456"},
        evidence=evidence,
    )
    sales = await ws.add_member(Role.SALES)
    admin = await ws.add_member(Role.ADMIN)
    for headers in (sales, admin):
        for body in (
            (await client.get(f"{API}/{batch_id}/proposals/{pid}", headers=headers)).json(),
            (await client.get(f"{API}/{batch_id}/proposals", headers=headers)).json()["items"][0],
        ):
            assert body["values"]["iban"] == "•••• 3000"
            assert body["values"]["account_number"] == "•••• 3000"
            assert body["values"]["ad_code"] == "•••• 3456"
            assert body["values"]["bank_name"] == "Synthetic Bank AG"
            assert body["evidence"][0]["quote"] == "•••• 3000"
            assert body["evidence"][0]["filename"] == "bank-letter.pdf"
            assert "DE89" not in str(body)
    # An edit by a masked reader comes back masked too, and its event names fields only.
    edited = await client.patch(
        f"{API}/{batch_id}/proposals/{pid}",
        json={"values": {"label": "EUR main"}},
        headers={**sales, "If-Match": 'W/"1"'},
    )
    assert edited.json()["values"]["iban"] == "•••• 3000"
    assert await events_of(ws, pid) == [("onboarding_proposal.edited", {"fields": ["label"]})]
    # The owner (bank:reveal) sees them in full.
    full = (await client.get(f"{API}/{batch_id}/proposals/{pid}", headers=ws.headers())).json()
    assert full["values"]["iban"] == IBAN
    assert full["values"]["account_number"] == "0532013000"
    assert full["evidence"][0]["quote"] == f"IBAN {IBAN}"
    # Nothing in the audit log or events carries a bank value.
    stored = await sql(
        ws,
        "SELECT summary, changes::text FROM audit_log WHERE subject_id = :i",
        i=pid,
    )
    assert stored
    assert all("DE89" not in str(row) and "0532013000" not in str(row) for row in stored)


async def test_bulk_accept_keeps_distinct_tax_ids_separate(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    batch, _ = await make_batch(ws, files=())
    ids = [
        await add_proposal(
            ws,
            batch,
            ProposalKind.PARTY,
            {**PARTY, "legal_name": f"Northwind Synthetic {i} GmbH", "tax_id": f"DE12345678{i}"},
            source=ProposalSource.RULES,
        )
        for i in range(2)
    ]
    response = await client.post(
        f"{API}/{batch}/proposals/decide",
        json={"decision": "accept", "ids": [str(i) for i in ids]},
        headers=ws.headers(),
    )
    assert response.status_code == 200, response.text
    assert [row["status"] for row in response.json()["results"]] == ["created", "created"]
    assert len({(await load(ws, i)).created_record_id for i in ids}) == 2


async def test_ai_requires_individual_review(client: httpx.AsyncClient, ws: Workspace) -> None:
    batch, _ = await make_batch(ws, files=())
    pid = await add_proposal(ws, batch, ProposalKind.PARTY, PARTY)
    base = f"{API}/{batch}/proposals"
    result = await client.post(
        f"{base}/decide", json={"decision": "accept", "ids": [str(pid)]}, headers=ws.headers()
    )
    assert result.json()["results"][0]["error"]["code"] == "individual_review_required"
    assert (await load(ws, pid)).status == "proposed"
    accepted = await client.post(
        f"{base}/{pid}/accept", json={}, headers={**ws.headers(), "If-Match": 'W/"1"'}
    )
    assert accepted.status_code == 200, accepted.text
