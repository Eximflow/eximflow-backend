"""Core v1 acceptance: the 13-step AI-off test (CORE_PRODUCT_CHECKLIST §6, SCOPE_OF_WORK §8) over
the HTTP API, on a freshly signed-up workspace, as the people a real team would use (owner, sales,
operations, finance), with every AI feature switched off. Plan: docs/plans/C-acceptance.md.

The same trade runs for every home country with a case file in `acceptance/cases/` (global from
day one, ADR 0003; "Deep" = this test passes with the country as home). Today:

- `IN`: an Indian exporter (the IN pack: IEC/GSTIN/AD code/LUT, shipping bill + LEO + EGM, IRM,
  e-BRC, RoDTEP and IGST refund).
- `DE`: a German exporter (the EU pack, the deepest pack after IN: VAT/EORI, an export declaration
  (MRN) released and exited; no realisation regime, no export incentive to claim). Where the pack
  has no equivalent of a step, the step asserts it is correctly not required.

The steps read everything jurisdiction-specific from the case (`acceptance/case.py`, documented in
`acceptance/README.md`); a new country adds only its own case file. `ACCEPTANCE_CASES=HK,IN` runs
some of them.

Each step is its own test so a gap is one precise failure. Steps run in order and share one
`Journey` per case; a step whose prerequisites failed is skipped (the first failure is the one to
read). A step waiting on work in flight is marked by its case (`step_marks`, `xfail(gap_id)`:
strict, with the gap's id in docs/plans/C-acceptance-gaps.md), so it fails the run the moment the
work lands; today none is.

All companies, people, numbers and documents are synthetic.
"""

from __future__ import annotations

import base64
import inspect
import io
import json
import re
import time
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import timedelta
from decimal import Decimal
from typing import Any, TypeVar

import httpx
import pytest
from fastapi import FastAPI
from openpyxl import Workbook, load_workbook
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api.deps import get_pdf, get_upload_scanner
from app.clients.messaging.fake import FakeMessagingSender
from app.clients.pdf.base import PdfRenderer
from app.clients.pdf.fake import HtmlOnlyRenderer
from app.clients.pdf.weasyprint import WeasyPrintRenderer, weasyprint_available
from app.clients.scanning.fake import FakeScanner
from app.clients.storage.s3 import S3Storage
from app.core import clock
from app.core.config import get_settings
from app.core.webhook_signing import sign, svix_key
from app.db.session import tenant_session
from app.repositories.export import export_scope
from app.services.compose.agreement import extract_fields
from app.services.export_service import ExportJobs, ExportSettings
from tests.access_support import jpeg, png
from tests.integration.conftest import Workspace
from tests.integration.e2e.acceptance.case import (
    CERTIFICATES,
    REMITTANCES,
    Certificate,
    ChecklistItem,
    OpenBookStage,
    PackCase,
    pack_fact_problems,
)
from tests.integration.e2e.acceptance.cases import CASES
from tests.integration.e2e.acceptance.marks import (
    XFail,
    check_step_marks,
    is_not_required,
    pytest_marks,
    step_of,
)
from tests.integration.e2e.support import dispatch, sys_ctx
from tests.synthetic_documents import pdf as synthetic_pdf

API = "/api/v1"
TODAY = clock.now().date()
CLERK_SECRET = "whsec_" + base64.b64encode(b"acceptance-clerk-secret-0123456").decode()
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

# Every table an AI feature writes when it runs; all must stay empty with AI off.
AI_TABLES = (
    "ai_runs",
    "llm_calls",
    "extraction_runs",
    "message_analyses",
    "requirement_analyses",
    "purser_conversations",
)


# ============================================================================ the exporters

# The trade (the same for every case): 16 t of acetone, USD 1.25/kg FOB = USD 20,000.00;
# 30% advance against the proforma, 70% under a sight LC.
QTY = "16000"
PRICE = "1.2500"
TOTAL = Decimal("20000.00")
ADVANCE = Decimal("6000.00")
BALANCE = TOTAL - ADVANCE
BANK_CHARGES = Decimal("35.00")


# ============================================================================ the journey


ROLES = ("owner", "sales", "operations", "finance")


@dataclass
class Journey:
    """One exporter's run through the 13 steps: who they are and what each step made."""

    case: PackCase
    org: str
    subjects: dict[str, str]
    sessions: async_sessionmaker[AsyncSession]
    ws: Workspace | None = None
    ids: dict[str, Any] = field(default_factory=dict)
    # Every document made or received on the way (step 13 downloads each one).
    documents: dict[str, str] = field(default_factory=dict)
    # Records whose history step 13 reads: (subject_type, id).
    records: dict[str, tuple[str, str]] = field(default_factory=dict)
    done: set[str] = field(default_factory=set)

    def h(self, role: str = "owner", **extra: str) -> dict[str, str]:
        return {"Authorization": f"Bearer fake:{self.org}:{self.subjects[role]}", **extra}

    def needs(self, *steps: str) -> None:
        missing = [s for s in steps if s not in self.done]
        if missing:
            pytest.skip(f"an earlier step failed: {', '.join(missing)}")

    @property
    def workspace(self) -> Workspace:
        assert self.ws is not None
        return self.ws


@pytest.fixture(scope="module")
def journey(
    request: pytest.FixtureRequest, api_sessions: async_sessionmaker[AsyncSession]
) -> Journey:
    case = CASES[request.param]
    tag = uuid.uuid4().hex[:8]
    return Journey(
        case=case,
        org=f"org_acc_{case.code.lower()}_{tag}",
        subjects={role: f"user_{role[:3]}_{tag}" for role in ROLES},
        sessions=api_sessions,
    )


Step = TypeVar("Step", bound=Callable[..., Any])
# Every step (`step_11`), in order, with the steps it needs (its `j.needs(...)`).
STEP_NEEDS: dict[str, tuple[str, ...]] = {}
_NEEDS = re.compile(r"\bj\.needs\(([^)]*)\)")


def needed_by(test: Callable[..., Any]) -> tuple[str, ...]:
    """The steps a step's body asks for with `j.needs("step_…", …)`."""
    calls = _NEEDS.findall(inspect.getsource(test))
    return tuple(name for call in calls for name in re.findall(r'"(step_\w+)"', call))


def packs(gap: Callable[[PackCase], XFail | None] | None = None) -> Callable[[Step], Step]:
    """Run a step for every case (test id = the case's code), with the marks the case puts on
    this step (`step_marks`: a strict xfail for a gap) or, failing that, the step's own `gap`
    for the case."""

    def parametrise(test: Step) -> Step:
        step = step_of(test.__name__)
        STEP_NEEDS[step] = needed_by(test)
        params = [
            pytest.param(code, id=code, marks=pytest_marks(case, step, gap(case) if gap else None))
            for code, case in CASES.items()
        ]
        marked: Step = pytest.mark.parametrize("journey", params, indirect=True, scope="module")(
            test
        )
        return marked

    return parametrise


@pytest.fixture(scope="module")
def renderer() -> PdfRenderer:
    """A real PDF when Pango is installed (the gate sets its path), else the HTML stand-in."""
    return WeasyPrintRenderer() if weasyprint_available() else HtmlOnlyRenderer()


@pytest.fixture
def app(app: FastAPI, renderer: PdfRenderer) -> FastAPI:
    app.dependency_overrides[get_pdf] = lambda: renderer
    app.dependency_overrides[get_upload_scanner] = lambda: FakeScanner()
    return app


# ============================================================================ HTTP


class Api:
    """The API as one member of the team calls it."""

    def __init__(self, client: httpx.AsyncClient, journey: Journey) -> None:
        self.client = client
        self.j = journey

    async def call(
        self,
        method: str,
        url: str,
        body: Any = None,
        *,
        as_: str = "owner",
        code: int = 200,
        version: int | None = None,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> Any:
        h = self.j.h(as_, **(headers or {}))
        if version is not None:
            h["If-Match"] = f'W/"{version}"'
        r = await self.client.request(
            method, f"{API}{url}", json=body, headers=h, params=params or None
        )
        assert r.status_code == code, f"{method} {url} as {as_}: {r.status_code} {r.text}"
        return r.json() if r.content else None

    async def get(self, url: str, *, as_: str = "owner", **params: Any) -> Any:
        return await self.call("GET", url, as_=as_, params=params)

    async def post(self, url: str, body: Any = None, *, as_: str = "owner", **kw: Any) -> Any:
        return await self.call("POST", url, {} if body is None else body, as_=as_, **kw)

    async def put(self, url: str, body: Any, *, as_: str = "owner", **kw: Any) -> Any:
        return await self.call("PUT", url, body, as_=as_, **kw)

    async def patch(self, url: str, body: Any, *, as_: str = "owner", **kw: Any) -> Any:
        return await self.call("PATCH", url, body, as_=as_, **kw)

    async def raw(
        self,
        method: str,
        url: str,
        body: Any = None,
        *,
        as_: str = "owner",
        version: int | None = None,
        **kw: Any,
    ) -> httpx.Response:
        h = self.j.h(as_)
        if version is not None:
            h["If-Match"] = f'W/"{version}"'
        return await self.client.request(method, f"{API}{url}", json=body, headers=h, **kw)

    async def upload(
        self,
        url: str,
        name: str,
        data: bytes,
        media: str,
        form: dict[str, str] | None = None,
        *,
        as_: str = "owner",
        code: int = 201,
        method: str = "POST",
    ) -> Any:
        r = await self.client.request(
            method,
            f"{API}{url}",
            files={"file": (name, io.BytesIO(data), media)},
            data=form or None,
            headers=self.j.h(as_),
        )
        assert r.status_code == code, f"{method} {url} as {as_}: {r.status_code} {r.text}"
        return r.json() if r.content else None


async def scalar(j: Journey, sql: str, **params: Any) -> Any:
    async with tenant_session(sys_ctx(j.workspace), j.sessions) as s:
        return (await s.execute(text(sql), params)).scalar_one()


async def assert_ai_off(j: Journey) -> None:
    """With every AI feature off nothing called a model, read a document, analysed a message or
    proposed anything on the AI's behalf."""
    for table in AI_TABLES:
        assert await scalar(j, f"SELECT count(*) FROM {table}") == 0, table
    assert await scalar(j, "SELECT count(*) FROM audit_log WHERE actor_type = 'ai'") == 0


# ============================================================================ step 1: sign-up


def fiscal_year_label(start_month: int) -> str:
    """The `{fy}` of a number today: 26-27 for an April year, 2026 for a calendar year."""
    if start_month == 1:
        return str(TODAY.year)
    first = TODAY.year if TODAY.month >= start_month else TODAY.year - 1
    return f"{first % 100:02d}-{(first + 1) % 100:02d}"


def clerk_event(event_type: str, data: dict[str, Any]) -> tuple[bytes, dict[str, str]]:
    body = json.dumps({"type": event_type, "object": "event", "data": data, "timestamp": 1})
    ts, mid = str(int(time.time())), f"msg_{uuid.uuid4().hex[:12]}"
    sig = sign(svix_key(CLERK_SECRET), mid, ts, body.encode())
    return body.encode(), {"svix-id": mid, "svix-timestamp": ts, "svix-signature": f"v1,{sig}"}


def organization(j: Journey) -> dict[str, Any]:
    return {
        "id": j.org,
        "name": j.case.legal_name,
        "slug": None,
        "created_by": j.subjects["owner"],
        "public_metadata": {"country": j.case.country, "base_currency": j.case.base_currency},
    }


def membership(j: Journey, role: str, email: str) -> dict[str, Any]:
    return {
        "id": f"orgmem_{uuid.uuid4().hex[:8]}",
        "role": "org:admin" if role == "owner" else "org:member",
        "organization": organization(j),
        "public_user_data": {
            "user_id": j.subjects[role],
            "identifier": email,
            "first_name": role.title(),
            "last_name": "Synthetic",
        },
    }


def email_of(j: Journey, role: str) -> str:
    return f"{role}.{j.subjects[role]}@{j.case.code.lower()}-synthetic.example"


async def webhook(client: httpx.AsyncClient, event_type: str, data: dict[str, Any]) -> None:
    body, headers = clerk_event(event_type, data)
    r = await client.post(f"{API}/webhooks/clerk", content=body, headers=headers)
    assert r.status_code == 200, r.text
    assert r.json() == {"status": "processed"}, r.text


@packs()
async def test_step_01_sign_up_company_registrations_bank_letterhead_and_team(
    client: httpx.AsyncClient, journey: Journey, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Sign up; set up the company, its registrations (from the pack), a bank account and the
    letterhead; invite colleagues with roles. Every AI feature is switched off first."""
    j, case = journey, journey.case
    api = Api(client, j)
    monkeypatch.setattr(get_settings(), "auth_webhook_secret", SecretStr(CLERK_SECRET))

    # ---- sign-up: the auth provider creates the organisation and its first member (owner)
    await webhook(client, "organization.created", organization(j))
    await webhook(
        client, "organizationMembership.created", membership(j, "owner", email_of(j, "owner"))
    )
    me = await api.get("/me")
    assert me["role"] == "owner"
    tenant = me["tenant"]
    assert (tenant["country"], tenant["base_currency"]) == (case.country, case.base_currency)
    # The fiscal year starts where the country's pack says (April in India, January in Germany):
    # every fiscal-year number series (PI/26-27/…) follows it from the first document.
    assert tenant["fiscal_year_start_month"] == case.fiscal_year_start_month
    j.ws = Workspace(
        tenant_id=uuid.UUID(tenant["id"]),
        owner_id=uuid.UUID(me["user_id"]),
        org=j.org,
        owner_subject=j.subjects["owner"],
        sessions=j.sessions,
    )

    # ---- every AI feature off for the workspace (the AI settings screen); Purser hidden
    off = await api.put("/ai/features/all", {"enabled": False})
    assert off["enabled"] is False
    assert all(f["enabled"] is False for f in off["features"])

    # ---- the company profile
    company = await api.patch(
        "/workspace",
        {
            "legal_name": case.legal_name,
            "trade_name": case.legal_name.split()[1],
            "registered_address": case.address,
            "timezone": case.timezone,
            "signatories": [{"name": "Owner Synthetic", "designation": "Director",
                             "is_default": True}],
        },
    )  # fmt: skip
    assert company["legal_name"] == case.legal_name
    assert company["registered_address"]["country"] == case.country
    assert (company["timezone"], company["fiscal_year_start_month"]) == (
        case.timezone,
        case.fiscal_year_start_month,
    )
    fy = fiscal_year_label(case.fiscal_year_start_month)
    preview = await api.get("/numbering-series/invoice/preview")
    assert preview["next_number"] == f"INV/{fy}/0001"

    # ---- registrations: the pack decides which exist and validates each number
    types = await api.get("/registration-types")
    assert types["pack"] == case.pack
    offered = {t["code"] for t in types["types"]}
    assert {r.type_code for r in case.registrations} <= offered
    for reg in case.registrations:
        body: dict[str, Any] = {"type_code": reg.type_code, "number": reg.number}
        if reg.scope:
            body["scope"] = reg.scope
        if reg.valid_to:
            body["valid_to"] = reg.valid_to
        made = await api.post("/registrations", body, code=201)
        assert made["country"] == case.country
        j.records[f"registration_{reg.type_code}"] = ("company_registration", made["id"])
    # Another jurisdiction's numbers are not required here: the pack doesn't offer them, and
    # recording one as this country's is refused.
    for reg in case.foreign_registrations:
        assert reg.type_code not in offered
        refused = await api.raw("POST", "/registrations", {"type_code": reg.type_code,
                                                            "number": reg.number})  # fmt: skip
        assert refused.status_code == 422, refused.text
    listed = await api.get("/registrations")
    assert {r["type_code"] for r in listed["items"]} == {r.type_code for r in case.registrations}

    # ---- the company bank account printed on the PI and invoices
    account = await api.post("/bank-accounts", case.bank_account, code=201)
    assert (account["currency"], account["is_default"], account["masked"]) == ("USD", True, False)
    j.ids["bank_account"] = account["id"]

    # ---- logo and letterhead
    await api.upload(
        "/workspace/logo", "logo.png", png(240, 80), "image/png", code=200, method="PUT"
    )
    head = await api.upload(
        "/workspace/letterhead", "letterhead.jpg", jpeg(1200, 200), "image/jpeg", code=200,
        method="PUT",
    )  # fmt: skip
    assert head["width"] == 1200
    brand = await api.get("/workspace")
    assert (brand["has_logo"], brand["has_letterhead"]) == (True, True)

    # ---- three colleagues invited with their roles; each joins through the auth provider
    for role in ("sales", "operations", "finance"):
        inv = await api.post("/workspace/invitations", {"email": email_of(j, role), "role": role},
                             code=201)  # fmt: skip
        assert inv["role"] == role
        await webhook(
            client, "organizationMembership.created", membership(j, role, email_of(j, role))
        )
        assert (await api.get("/me", as_=role))["role"] == role
    listed_members = await api.get("/workspace/members")
    members = {m["email"]: m["role"] for m in listed_members}
    for m in listed_members:
        j.ids[f"user_{m['role']}"] = m["user_id"]
    assert members == {email_of(j, r): r for r in ROLES}
    invitations = await api.get("/workspace/invitations")
    assert {i["status"] for i in invitations["items"]} == {"accepted"}

    await assert_ai_off(j)
    j.done.add("step_01")


# ============================================================================ step 2: imports


@dataclass(frozen=True)
class Counterpart:
    key: str
    name: str
    roles: str
    country: str  # as people write it in a spreadsheet
    contact: str | None = None
    tax_id: str = ""


def counterparts(case: PackCase) -> list[Counterpart]:
    """The people the trade needs, first in the party file."""
    home, abroad = case.country_name, case.buyer_country_name
    return [
        Counterpart("buyer", f"Meridian Synthetic Coatings {case.code}", "Customer", abroad,
                    "Greta Purchasing", case.buyer_tax_id),
        Counterpart("notify", f"Nordkap Synthetic Notify {case.code}", "Notify party", abroad,
                    "Nils Notify"),
        Counterpart("supplier", f"Solvent Synthetic Works {case.code}", "Supplier", home,
                    "Ravi Supplies"),
        Counterpart("forwarder", f"BlueWave Synthetic Logistics {case.code}", "Forwarder", home,
                    "Anna Bookings"),
        Counterpart("broker", f"Clearwell Synthetic Customs {case.code}", "Customs broker", home,
                    "Vik Clearance"),
        Counterpart("carrier", f"Synthetic Ocean Line {case.code}", "Shipping line", "Denmark"),
        Counterpart("bank", f"Synthetic Trade Bank {case.code}", "Bank", home),
    ]  # fmt: skip


FILLER = [
    "Aurora", "Basalt", "Cobalt", "Delta", "Ember", "Fjord", "Granite", "Harbor", "Indigo",
    "Juniper", "Kestrel", "Lagoon", "Nimbus", "Obsidian", "Pinnacle", "Quartz", "Riverstone",
    "Saffron", "Tamarind", "Umber", "Vantage", "Willow", "Xenon", "Yarrow", "Zephyr", "Acacia",
    "Bramble", "Cedar", "Dune", "Estuary", "Falcon", "Glacier", "Heron", "Iris", "Jasper", "Kelp",
    "Lotus", "Marigold", "Nectar", "Orchid", "Pelican", "Quill", "Raven",
]  # fmt: skip
SECTORS = ["Textiles", "Spices", "Ceramics", "Machinery", "Foods", "Papers", "Plastics"]
FILLER_COUNTRIES = ["Germany", "India", "USA", "United Kingdom", "Japan", "Brazil"]
BAD_PARTY_ROW = 12  # spreadsheet row (the header is row 1): a country nobody has heard of
BAD_PRODUCT_ROW = 7  # a unit nobody uses

PRODUCTS = [
    ("Acetone 99.5% min", "2914.11", "kg", "Chemicals"),
    ("Toluene", "2902.30", "kg", "Chemicals"), ("Cumin seeds", "0909.31", "kg", "Food"),
    ("Turmeric fingers", "0910.30", "kg", "Food"), ("Black pepper", "0904.11", "kg", "Food"),
    ("Cotton poplin", "5208.21", "MTR", "Textiles"), ("Ceramic floor tile", "6907.21", "MTK", "Ceramics"),
    ("Ball valve", "8481.80", "pcs", "Engineering"), ("Basmati rice", "1006.30", "kg", "Food"),
    ("Cashew kernels", "0801.32", "kg", "Food"), ("Sesame seeds", "1207.40", "kg", "Food"),
    ("Guar gum", "1302.32", "kg", "Food"), ("Castor oil", "1515.30", "litre", "Chemicals"),
    ("Granite slab", "6802.93", "MTK", "Ceramics"), ("Brass fitting", "7412.20", "pcs", "Engineering"),
    ("Leather glove", "4203.29", "pair", "Other"), ("Jute bag", "6305.10", "pcs", "Textiles"),
    ("Steel flange", "7307.91", "pcs", "Engineering"), ("Mango pulp", "2008.99", "kg", "Food"),
    ("Green tea", "0902.10", "kg", "Food"), ("Silk scarf", "6214.10", "pcs", "Textiles"),
    ("Wooden toy", "9503.00", "pcs", "Other"), ("Glass bottle", "7010.90", "pcs", "Other"),
    ("Pump impeller", "8413.91", "pcs", "Engineering"), ("Onion powder", "0712.20", "kg", "Food"),
    ("Ginger dried", "0910.11", "kg", "Food"), ("Coir mat", "5702.20", "pcs", "Other"),
    ("Hand towel", "6302.60", "pcs", "Textiles"), ("Copper wire", "7408.11", "kg", "Other"),
    ("Rubber hose", "4009.11", "MTR", "Other"),
]  # fmt: skip


def xlsx(rows: list[list[object]]) -> bytes:
    wb = Workbook()
    sheet = wb.active
    assert sheet is not None
    for row in rows:
        sheet.append(row)
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def party_rows(case: PackCase) -> list[dict[str, str]]:
    rows = [
        {
            "legal_name": c.name, "roles": c.roles, "country": c.country, "tax_id": c.tax_id,
            "contact_name": c.contact or "", "default_currency": "USD",
            "email": f"{c.key}@{c.key}-{case.code.lower()}-synthetic.example" if c.contact else "",
            "address_line1": f"{n + 1} Synthetic Quay", "city": "Synthetic City",
            "payment_terms_days": "30" if c.key == "buyer" else "",
        }
        for n, c in enumerate(counterparts(case))
    ]  # fmt: skip
    for i, word in enumerate(FILLER):
        rows.append(
            {
                "legal_name": f"{word} {SECTORS[i % len(SECTORS)]} Synthetic {case.code}",
                "display_name": word,
                "roles": ["Customer", "Supplier", "Forwarder"][i % 3],
                "country": FILLER_COUNTRIES[i % len(FILLER_COUNTRIES)],
                "contact_name": f"{word} Contact",
                "email": f"ops@{word.lower()}-synthetic.example",
                "address_line1": f"{i + 1} Synthetic Road",
                "city": "Synthetic City",
                "default_currency": ["EUR", "USD", "INR"][i % 3],
            }
        )
    rows[BAD_PARTY_ROW - 2]["country"] = "Atlantis"
    assert len(rows) == 50
    return rows


def product_rows(case: PackCase) -> list[dict[str, str]]:
    rows = [
        {
            "sku": f"SYN-{case.code}-{n + 1:03d}", "name": name, "description": f"Synthetic {name}",
            "category": category, "hs_code": hs, "unit": unit, "origin_country":
            case.country_name, "default_packing": "160 kg drums" if n == 0 else "Cartons",
            "is_dg": "Yes" if n == 0 else "No",
        }
        for n, (name, hs, unit, category) in enumerate(PRODUCTS)
    ]  # fmt: skip
    rows[BAD_PRODUCT_ROW - 2]["unit"] = "bushels"
    assert len(rows) == 30
    return rows


async def import_file(
    api: Api, kind: str, rows: list[dict[str, str]], name: str, *, as_: str = "owner"
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Template -> filled in -> uploaded -> every column mapped (no AI) -> checked."""
    template = await api.get(f"/imports/templates/{kind}", format="json", as_=as_)
    fields = [(f["header"], f["field"]) for f in template["fields"]]
    data = xlsx([[h for h, _ in fields], *[[r.get(f, "") for _, f in fields] for r in rows]])
    created = await api.upload("/imports", name, data, XLSX, {"kind": kind}, as_=as_)
    assert created["row_count"] == len(rows)
    assert not any(p["source"] == "ai" for p in created["proposal"])
    by_header = dict(fields)
    choice = {"columns": [{"column": p["column"], "field": by_header[p["header"]]}
                          for p in created["proposal"]]}  # fmt: skip
    mapped = await api.post(f"/imports/{created['id']}/confirm-mapping", choice, as_=as_)
    return created, mapped


async def import_open(
    api: Api, kind: str, rows: list[dict[str, str]], *, as_: str, created: int
) -> list[dict[str, Any]]:
    """An open-balance kind through the wizard by the person who owns it: valid, confirmed,
    confirming again creates nothing. Returns the import's rows (with the records made)."""
    imp, mapped = await import_file(api, kind, rows, f"{kind}.xlsx", as_=as_)
    assert (mapped["summary"]["valid"], mapped["summary"]["invalid"]) == (len(rows), 0), mapped
    done = await api.post(f"/imports/{imp['id']}/confirm", as_=as_)
    assert done["summary"]["created"] == created, done["summary"]
    again = await api.post(f"/imports/{imp['id']}/confirm", as_=as_)
    assert again["summary"] == done["summary"]
    page = await api.get(f"/imports/{imp['id']}/rows", limit=200, as_=as_)
    return list(page["items"])


async def invalid_rows(api: Api, import_id: str) -> list[dict[str, Any]]:
    page = await api.get(f"/imports/{import_id}/rows", status="invalid", limit=200)
    return list(page["items"])


async def find_party(api: Api, name: str) -> dict[str, Any]:
    found = [p for p in (await api.get("/parties", q=name))["items"] if p["legal_name"] == name]
    assert len(found) == 1, (name, found)
    return await api.get(f"/parties/{found[0]['id']}")


@packs()
async def test_step_02_import_50_parties_and_30_products_fixing_two_errors(
    client: httpx.AsyncClient, journey: Journey
) -> None:
    """Import 50 parties and 30 products from Excel; fix two validation errors in the UI."""
    j = journey
    j.needs("step_01")
    api = Api(client, j)

    parties, mapped_parties = await import_file(api, "parties", party_rows(j.case), "parties.xlsx")
    products, mapped_products = await import_file(
        api, "products", product_rows(j.case), "products.xlsx"
    )
    assert (mapped_parties["summary"]["valid"], mapped_parties["summary"]["invalid"]) == (49, 1)
    assert (mapped_products["summary"]["valid"], mapped_products["summary"]["invalid"]) == (29, 1)
    assert (await api.get("/parties", limit=200))["items"] == []  # nothing before the confirm

    # The two errors, each with its field and reason, fixed in place.
    [bad_party] = await invalid_rows(api, parties["id"])
    [bad_product] = await invalid_rows(api, products["id"])
    assert bad_party["row_number"] == BAD_PARTY_ROW
    assert [(e["field"], e["code"]) for e in bad_party["errors"]] == [
        ("country", "country_unknown")
    ]
    assert bad_product["row_number"] == BAD_PRODUCT_ROW
    assert [(e["field"], e["code"]) for e in bad_product["errors"]] == [("unit", "unit_unknown")]
    for imp, row, values in (
        (parties, bad_party, {"country": "Netherlands"}),
        (products, bad_product, {"unit": "kg"}),
    ):
        fixed = await api.patch(
            f"/imports/{imp['id']}/rows/{row['row_number']}", {"values": values},
            version=row["version"],
        )  # fmt: skip
        assert fixed["status"] == "valid"

    for imp, count in ((parties, 50), (products, 30)):
        done = await api.post(f"/imports/{imp['id']}/confirm")
        assert done["summary"]["created"] == count
        again = await api.post(f"/imports/{imp['id']}/confirm")
        assert again["summary"] == done["summary"]  # confirming again creates nothing
    assert len((await api.get("/parties", limit=200))["items"]) == 50
    assert len((await api.get("/products", limit=200))["items"]) == 30

    # The trade's counterparts, as imported (contact and address included).
    for c in counterparts(j.case):
        party = await find_party(api, c.name)
        j.ids[c.key] = party["id"]
        if c.contact:
            [contact] = [x for x in party["contacts"] if x["name"] == c.contact]
            j.ids[f"{c.key}_contact"] = contact["id"]
    buyer = await api.get(f"/parties/{j.ids['buyer']}")
    assert buyer["roles"] == ["customer"]
    assert buyer["payment_terms_days"] == 30
    assert buyer["addresses"], "the buyer's address came with the import"
    [acetone] = (await api.get("/products", q=f"SYN-{j.case.code}-001"))["items"]
    assert acetone["unit"] == "KGM"
    j.ids["product"] = acetone["id"]
    j.records["buyer"] = ("party", j.ids["buyer"])
    j.records["product"] = ("product", acetone["id"])
    # Acetone is dangerous goods: its DG data completes the product by hand (PRD-03d).
    dg = await api.put(
        f"/products/{acetone['id']}/dangerous-goods",
        {"un_number": "1090", "proper_shipping_name": "ACETONE", "imdg_class": "3",
         "packing_group": "II", "flash_point_c": "-20", "ems": "F-E, S-D"},
    )  # fmt: skip
    assert (dg["un_number"], dg["imdg_class"]) == ("1090", "3")

    await assert_ai_off(j)
    j.done.add("step_02")


def day_first(offset: int) -> str:
    """A date `offset` days from today, written day first as spreadsheets do."""
    return f"{TODAY + timedelta(days=offset):%d/%m/%Y}"


# The open-book realisation row of a case without a realisation regime: the import refuses it
# with `invoice_direction` before reading the stage, so the stage only has to be present.
NO_REGIME_OPEN_BOOK = OpenBookStage("Bank advice", "bank_advice", "FIRA")


def open_book_realisation(case: PackCase) -> tuple[dict[str, str], str | None]:
    """Step 2b's open-book realisation row, at the case's open-book stage, and the stage the
    register then shows (None: the pack has no realisation regime and refuses the row)."""
    code = case.code
    stage = case.proceeds.open_book if case.proceeds is not None else NO_REGIME_OPEN_BOOK
    row = {"invoice_number": f"OB-INV-{code}-1", "realised_amount": "1000.00",
           "realised_on": day_first(-5), "payment_reference": f"SWIFT-{code}-OB1",
           "realisation_stage": stage.written}  # fmt: skip
    if stage.reference_prefix is not None:
        row["stage_reference"] = f"{stage.reference_prefix}-{code}-OB1"
    row |= {"stage_date": day_first(-4), "declaration_number": "7712345",
            "declaration_date": day_first(-13)}  # fmt: skip
    return row, stage.code if case.proceeds is not None else None


@packs()
async def test_step_02b_import_the_open_book(client: httpx.AsyncClient, journey: Journey) -> None:
    """The open book a new workspace starts with, through the wizard's open-balance kinds (ADRs
    0112-0114), each imported by the person who owns it: a price list and an open order (sales),
    a shipment at sea and an LC drawn on (operations), an invoice part paid and (IN) its part
    realised (finance). The EU pack tracks no realisation: that row is refused, not required."""
    j = journey
    j.needs("step_02")
    api = Api(client, j)
    code, case = j.case.code, j.case
    # The customer whose business predates EximFlow: a party of the step-2 file in another
    # country than the exporter (the case names it).
    buyer, pod, country = case.open_buyer.name, case.open_buyer.pod, case.open_buyer.country
    sku = f"SYN-{code}-002"  # toluene, not the product the 13-step trade sells
    order, shipment, invoice, lc = (f"OB-{x}-{code}-1" for x in ("SO", "EXP", "INV", "LC"))

    await import_open(api, "price_lists", [
        {"price_list_name": f"General FOB {code}", "currency": "USD", "incoterm": "FOB",
         "sku": sku, "unit": "kg", "unit_price": "1.10", "price_breaks": "5000=1.05"},
    ], as_="sales", created=1)  # fmt: skip
    [order_row] = await import_open(api, "open_orders", [
        {"order_number": order, "buyer": buyer, "customer_po_number": f"PO-{code}-OLD",
         "currency": "USD", "incoterm": "FOB", "incoterm_place": case.port,
         "payment_method": "CAD", "sku": sku, "quantity": "8000", "unit": "kg",
         "unit_price": "1.10", "shipped_quantity": "2000"},
    ], as_="sales", created=1)  # fmt: skip
    await import_open(api, "open_shipments", [
        {"shipment_number": shipment, "trade_direction": case.trade_direction.title(),
         "buyer": buyer, "order_number": order, "mode": "Sea", "pol": case.port, "pod": pod,
         "origin_country": case.country_name, "destination_country": country,
         "incoterm": "FOB", "incoterm_place": case.port, "payment_method": "CAD",
         "etd": day_first(-12), "eta": day_first(16), "container_numbers": "MSCU1234566",
         "bl_number": f"MEDU{code}OB1", "ops_state": "Sailed", "documents_state": "In progress",
         "money_state": "Invoiced", "sku": sku, "quantity": "3000", "unit": "kg"},
    ], as_="operations", created=1)  # fmt: skip
    [invoice_row] = await import_open(api, "open_invoices", [
        {"invoice_number": invoice, "buyer": buyer, "order_number": order,
         "shipment_number": shipment, "currency": "USD", "invoice_date": day_first(-10),
         "due_date": day_first(20), "invoice_amount": "3300.00", "outstanding_amount": "2300.00",
         # A USD company has no rate to give for a USD invoice (the import refuses one).
         **({"fx_rate": case.fx_rate} if case.base_currency != "USD" else {})},
    ], as_="finance", created=1)  # fmt: skip
    [lc_row] = await import_open(api, "open_lcs", [
        {"lc_number": lc, "applicant": buyer, "issuing_bank": "Synthetic Handelsbank AG",
         "currency": "USD", "lc_amount": "8800.00", "tolerance_plus": "5",
         "tolerance_minus": "5", "issue_date": day_first(-60), "expiry_date": day_first(60),
         "latest_ship_date": day_first(30), "partial_shipments": "Allowed",
         "drawn_amount": "3300.00", "settled_amount": "1000.00", "lc_status": "Accepted",
         "order_number": order},
    ], as_="operations", created=1)  # fmt: skip
    realised, open_stage = open_book_realisation(case)
    if case.realisation:
        await import_open(api, "open_realisations", [realised], as_="finance", created=1)
    else:
        imp, mapped = await import_file(api, "open_realisations", [realised],
                                        "open_realisations.xlsx", as_="finance")  # fmt: skip
        assert mapped["summary"]["invalid"] == 1
        [refused] = await invalid_rows(api, imp["id"])
        assert [e["code"] for e in refused["errors"]] == ["invoice_direction"]

    # The book reads right from day one: the invoice owes USD 2,300 in ageing, the order has
    # 3,000 kg left to ship, the LC USD 3,300 drawn, and (IN) the realisation is under way.
    buyer_id = (await find_party(api, buyer))["id"]
    ageing = await api.get("/payments/ageing", as_="finance", group_by="buyer")
    [group] = [g for g in ageing["groups"] if g["key"] == buyer_id]
    assert [(c["currency"], c["total"]) for c in group["currencies"]] == [("USD", "2300.0000")]
    fulfilment = await api.get(f"{SO}/{order_row['entity_id']}/fulfilment", as_="sales")
    [line] = fulfilment["lines"]
    assert (line["ordered"], line["shipped"], line["balance"]) == (
        "8000.0000",
        "5000.0000",
        "3000.0000",
    )
    use = await api.get(f"/letters-of-credit/{lc_row['entity_id']}/utilisation", as_="operations")
    assert use["drawn_amount"] == "3300.0000"
    register = await api.get("/realisations", as_="finance")
    open_entries = [r for r in register["items"] if r["invoice_ref"] == invoice]
    if case.realisation:
        [entry] = open_entries
        assert entry["current_stage"] == open_stage
    else:
        assert open_entries == []
    j.ids["open_invoice"] = invoice
    j.ids["open_order"] = order_row["entity_id"]
    j.records["open_invoice"] = ("invoice", invoice_row["entity_id"])
    j.records["open_order"] = ("sales_order", order_row["entity_id"])

    await assert_ai_off(j)
    j.done.add("step_02b")


# ============================================================================ step 3: quotation

QT = "/orders/quotations"
SO = "/orders/sales-orders"
PO = "/orders/purchase-orders"


def is_pdf(renderer: PdfRenderer) -> str:
    return "application/pdf" if isinstance(renderer, WeasyPrintRenderer) else "text/html"


async def email(
    api: Api,
    j: Journey,
    *,
    subject_type: str,
    subject_id: str,
    party: str,
    subject: str,
    documents: list[str],
    as_: str,
) -> dict[str, Any]:
    """Send an email from the record to the party's contact in master data: the person's send is
    the approval (ADR 0096); it waits in the outbox like every side effect."""
    sent: dict[str, Any] = await api.post(
        "/messages",
        {
            "subject_type": subject_type,
            "subject_id": subject_id,
            "channel": "email",
            "party_id": j.ids[party],
            "contact_ids": [j.ids[f"{party}_contact"]],
            "subject": subject,
            "body": f"Dear partner,\n\nplease find attached: {subject}.\n\nKind regards",
            "document_ids": documents,
            "confirm_first_contact": True,
        },
        as_=as_,
        code=201,
    )
    assert sent["status"] == "queued"
    assert [a["document_id"] for a in sent["attachments"]] == documents
    approval = await api.get(f"/approvals/{sent['approval_id']}")
    assert (approval["status"], approval["sent_by_person"]) == ("approved", True)
    return sent


async def costs(api: Api, j: Journey) -> list[dict[str, Any]]:
    """The cost elements up to FOB, in the exporter's own currency."""
    cost = j.case.costing
    return [
        {"code": "inland_origin", "basis": "per_lot", "amount": cost.inland_origin,
         "currency": j.case.base_currency},
        {"code": "export_clearance", "basis": "per_lot", "amount": cost.export_clearance,
         "currency": j.case.base_currency},
        {"code": "origin_terminal", "basis": "per_lot", "amount": cost.origin_terminal,
         "currency": j.case.base_currency},
    ]  # fmt: skip


def unit_cost(j: Journey) -> str:
    return j.case.costing.unit_cost


@packs()
async def test_step_03_enquiry_cost_sheet_quotation_emailed_and_revised(
    client: httpx.AsyncClient, journey: Journey, renderer: PdfRenderer
) -> None:
    """Log an enquiry; build a cost sheet; send a quotation PDF by email; revise it once."""
    j = journey
    j.needs("step_02")
    api = Api(client, j)
    case = j.case

    # Today's rate for costing (finance keeps the rates); none when the base currency is USD.
    if case.base_currency != "USD":
        await api.post(
            "/fx-rates",
            {"base": "USD", "quote": case.base_currency, "rate": case.fx_rate,
             "rate_date": TODAY.isoformat()},
            as_="finance", code=201,
        )  # fmt: skip

    # ---- the enquiry (ENQ-02)
    enquiry = await api.post(
        "/orders/requirements",
        {
            "customer_id": j.ids["buyer"],
            "source_channel": "email",
            "currency": "USD",
            "incoterm": "FOB",
            "incoterm_place": case.port,
            "destination_country": case.buyer_country,
            "destination_port": case.buyer_port,
            "payment_terms": "30% advance, 70% by LC at sight",
            "lines": [{"description": "Acetone 99.5% min, 160 kg drums",
                       "product_id": j.ids["product"], "quantity": QTY, "unit": "KGM",
                       "target_price": "1.20"}],
        },
        as_="sales", code=201,
    )  # fmt: skip
    j.records["enquiry"] = ("requirement", enquiry["id"])

    # ---- the quotation from the enquiry, costed by its cost sheet (QUO-03)
    q = await api.post(f"/orders/requirements/{enquiry['id']}/draft-quotation", as_="sales",
                       code=201)  # fmt: skip
    line = q["lines"][0]
    q = await api.patch(
        f"{QT}/{q['id']}",
        {"lines": [{"product_id": j.ids["product"], "description": line["description"],
                    "quantity": line["quantity"], "unit": line["unit"],
                    "supplier_id": j.ids["supplier"]}]},
        as_="sales", version=q["version"],
    )  # fmt: skip
    sheet = await api.put(
        f"{QT}/{q['id']}/cost-sheet",
        {
            "margin_pct": "15",
            "apply_to_quotation": True,
            "lines": [{"quotation_line_id": q["lines"][0]["id"], "unit_cost": unit_cost(j),
                       "cost_currency": case.base_currency}],
            "elements": await costs(api, j),
        },
        as_="sales", headers={"If-Match": 'W/"0"'},
    )  # fmt: skip
    assert sheet["applied_at"] is not None
    v1 = await api.get(f"{QT}/{q['id']}", as_="sales")
    assert v1["pricing_status"] == "complete"
    assert v1["incoterm"] == "FOB"
    assert Decimal(v1["margin_pct"]) >= Decimal(10)

    # ---- its PDF on the letterhead, emailed to the buyer from the quotation
    doc = await api.post("/documents/generate", {"type": "QUOTATION", "quotation_id": v1["id"]},
                         as_="sales", code=201)  # fmt: skip
    assert (doc["doc_number"], doc["mime_type"]) == (v1["ref"], is_pdf(renderer))
    j.documents["quotation_v1"] = doc["document_id"]
    v1 = await api.post(f"{QT}/{v1['id']}/transitions", {"to": "sent"}, as_="sales")
    await email(api, j, subject_type="quotation", subject_id=v1["id"], party="buyer",
                subject=f"Quotation {v1['ref']}", documents=[doc["document_id"]], as_="sales")  # fmt: skip

    # ---- the buyer pushes back: revised once (v2) at USD 1.25, sent again
    v2 = await api.post(f"{QT}/{v1['id']}/revise", {"reason": "Buyer asked for USD 1.25 FOB"},
                        as_="sales", code=201)  # fmt: skip
    assert (v2["revision"], v2["revision_reason"]) == (2, "Buyer asked for USD 1.25 FOB")
    line = v2["lines"][0]
    v2 = await api.patch(
        f"{QT}/{v2['id']}",
        {"lines": [{"product_id": line["product_id"], "description": line["description"],
                    "quantity": line["quantity"], "unit": line["unit"], "unit_price": PRICE,
                    "unit_cost": line["unit_cost"], "supplier_id": line["supplier_id"]}]},
        as_="sales", version=v2["version"],
    )  # fmt: skip
    assert Decimal(v2["total_amount"]) == TOTAL
    doc2 = await api.post("/documents/generate", {"type": "QUOTATION", "quotation_id": v2["id"]},
                          as_="sales", code=201)  # fmt: skip
    j.documents["quotation_v2"] = doc2["document_id"]
    v2 = await api.post(f"{QT}/{v2['id']}/transitions", {"to": "sent"}, as_="sales")
    await email(api, j, subject_type="quotation", subject_id=v2["id"], party="buyer",
                subject=f"Quotation {v2['ref']} (revised)", documents=[doc2["document_id"]],
                as_="sales")  # fmt: skip
    versions = await api.get(f"{QT}/{v2['id']}/versions", as_="sales")
    assert [(v["revision"], v["status"]) for v in versions["versions"]] == [
        (1, "superseded"),
        (2, "sent"),
    ]
    log = await api.get("/messages", subject_type="quotation", subject_id=v2["id"])
    assert len(log["items"]) == 1
    j.ids["quotation"] = v2["id"]
    j.records["quotation_v1"] = ("quotation", v1["id"])
    j.records["quotation"] = ("quotation", v2["id"])

    await assert_ai_off(j)
    j.done.add("step_03")


# ============================================================================ step 4: order, PI


def money(value: Decimal) -> str:
    return f"{value:.4f}"


@packs()
async def test_step_04_sales_order_with_buyer_po_proforma_and_30pct_advance(
    client: httpx.AsyncClient, journey: Journey, renderer: PdfRenderer
) -> None:
    """Convert to a sales order with a buyer PO attached; issue the proforma PDF; record a 30%
    advance."""
    j = journey
    j.needs("step_03")
    api = Api(client, j)
    po_number = f"MSC-PO-{j.case.code}-4471"

    # ---- the buyer accepts v2: the sales order, 30% advance and 70% by LC at sight
    accepted = await api.post(
        f"{QT}/{j.ids['quotation']}/accept",
        {"issue_pi": False, "customer_po_number": po_number,
         "customer_po_date": TODAY.isoformat(), "payment_method": "mixed", "advance_pct": "30",
         "latest_ship_date": (TODAY + timedelta(days=45)).isoformat()},
        as_="sales", code=201,
    )  # fmt: skip
    so = accepted["sales_order"]
    assert (so["status"], so["customer_po_number"]) == ("draft", po_number)
    assert so["advance_amount"] == money(ADVANCE)
    j.ids["so"] = so["id"]
    j.records["sales_order"] = ("sales_order", so["id"])

    # ---- the buyer's PO, attached to the order
    buyer_po = await api.upload(
        "/documents", "buyer-po.pdf", synthetic_pdf([[f"PURCHASE ORDER {po_number}"]]),
        "application/pdf",
        {"sales_order_id": so["id"], "document_type_code": "PO", "doc_number": po_number},
        as_="sales",
    )  # fmt: skip
    buyer_po = buyer_po.get("document", buyer_po)
    assert (buyer_po["document_type_code"], buyer_po["sales_order_id"]) == ("PO", so["id"])
    j.documents["buyer_po"] = buyer_po["id"]

    # ---- the proforma: its number and its PDF; the buyer confirms
    so = await api.post(f"{SO}/{so['id']}/issue-proforma", {}, as_="sales")
    assert so["status"] == "pi_issued"
    pi = so["proforma_document"]
    assert (pi["document_type_code"], pi["doc_number"]) == ("PI", so["pi_number"])
    pi_doc = await api.get(f"/generated-documents/{pi['generated_document_id']}", as_="sales")
    assert pi_doc["mime_type"] == is_pdf(renderer)
    j.documents["proforma"] = pi_doc["document_id"]
    await email(api, j, subject_type="sales_order", subject_id=so["id"], party="buyer",
                subject=f"Proforma invoice {so['pi_number']}", documents=[pi_doc["document_id"]],
                as_="sales")  # fmt: skip
    # --- #497 export control: classify each line's product and decide the line under the
    # seller pack's regime (the US EAR), or confirming waits (409 export_control_unresolved)
    control = j.case.export_control
    if control is not None:
        for line in so["lines"]:
            await api.post(
                f"/products/{line['product_id']}/export-controls",
                {"regime": control.regime, "code": control.code,
                 "not_listed": control.not_listed, "method": "self"},
                code=201,
            )  # fmt: skip
            decision: dict[str, Any] = {"licence_required": False}
            if control.not_listed:
                decision["catch_all"] = dict(control.catch_all)
            else:
                decision["reason"] = f"No licence required for {control.code}"
            await api.put(
                f"{SO}/{so['id']}/lines/{line['id']}/export-control/{control.regime}",
                decision, as_="sales",
            )  # fmt: skip
    # --- end #497
    so = await api.post(f"{SO}/{so['id']}/transitions", {"to": "confirmed"}, as_="sales")
    assert so["status"] == "confirmed"

    # ---- the 30% advance (ADR 0121): the proforma asks for it; the receipt is held for the
    # order as an advance answering the proforma, until it is applied to the commercial invoice
    proforma = await api.post(
        "/invoices", {"sales_order_id": so["id"], "kind": "proforma"}, as_="finance", code=201
    )
    assert (proforma["total_amount"], proforma["ref"]) == (money(ADVANCE), so["pi_number"])
    received = await api.post(
        "/payments",
        {"amount": f"{ADVANCE:.2f}", "currency": "USD", "value_date": TODAY.isoformat(),
         "payer_party_id": j.ids["buyer"], "bank_reference": f"SYN-ADV-{j.case.code}-001",
         "sales_order_id": so["id"], "proforma_invoice_id": proforma["id"]},
        as_="finance", code=201,
    )  # fmt: skip
    [advance] = received["advances"]
    assert (advance["status"], advance["amount"], advance["proforma_ref"]) == (
        "held",
        money(ADVANCE),
        so["pi_number"],
    )
    # The proforma is answered (it stops ageing); the money stays held for the order.
    proforma = await api.get(f"/invoices/{proforma['id']}", as_="finance")
    assert proforma["status"] == "paid"
    order_money = await api.get(f"{SO}/{so['id']}/money", as_="finance")
    [held] = order_money["advance_totals"]
    assert (held["currency"], held["received"], held["applied"], held["remaining"]) == (
        "USD",
        money(ADVANCE),
        money(Decimal(0)),
        money(ADVANCE),
    )
    assert order_money["advance_requested"] == money(ADVANCE)
    j.ids["advance_invoice"] = proforma["id"]
    j.ids["advance"] = advance["id"]
    j.ids["advance_payment"] = received["id"]
    j.records["advance_payment"] = ("payment", received["id"])

    await assert_ai_off(j)
    j.done.add("step_04")


# ============================================================================ step 5: supplier PO


@packs()
async def test_step_05_supplier_po_from_the_order_and_cargo_ready(
    client: httpx.AsyncClient, journey: Journey, renderer: PdfRenderer
) -> None:
    """Raise a supplier PO from the SO; record cargo-ready."""
    j = journey
    j.needs("step_04")
    api = Api(client, j)

    split = await api.post(f"{SO}/{j.ids['so']}/purchase-orders", as_="sales", code=201)
    [po] = split["purchase_orders"]
    assert po["supplier_id"] == j.ids["supplier"]
    doc = await api.post("/documents/generate", {"type": "SUPPLIER_PO", "purchase_order_id": po["id"]},
                         as_="sales", code=201)  # fmt: skip
    assert (doc["doc_number"], doc["mime_type"]) == (po["ref"], is_pdf(renderer))
    j.documents["supplier_po"] = doc["document_id"]
    po = await api.post(f"{PO}/{po['id']}/transitions", {"to": "issued"}, as_="sales")
    await email(api, j, subject_type="purchase_order", subject_id=po["id"], party="supplier",
                subject=f"Purchase order {po['ref']}", documents=[doc["document_id"]],
                as_="sales")  # fmt: skip

    # The supplier acknowledges and says when the cargo is ready (operations records it).
    ready = (TODAY + timedelta(days=10)).isoformat()
    po = await api.patch(
        f"{PO}/{po['id']}",
        {"acknowledged_on": TODAY.isoformat(), "cargo_ready_date": ready},
        as_="operations", version=po["version"],
    )  # fmt: skip
    assert (po["status"], po["cargo_ready_date"]) == ("acknowledged", ready)
    fulfilment = await api.get(f"{SO}/{j.ids['so']}/fulfilment", as_="sales")
    [line] = fulfilment["lines"]
    assert (line["ordered"], line["purchased"], line["balance"]) == (
        money(Decimal(QTY)),
        money(Decimal(QTY)),
        money(Decimal(QTY)),
    )
    j.ids["po"] = po["id"]
    j.records["purchase_order"] = ("purchase_order", po["id"])

    await assert_ai_off(j)
    j.done.add("step_05")


# ============================================================================ step 6: shipment

SHIP = "/shipments"
CONTAINERS = ("CSQU3054383", "MSKU1234565")


def at(days: float) -> str:
    return (clock.now().replace(microsecond=0) + timedelta(days=days)).isoformat()


def lc_terms(j: Journey) -> dict[str, Any]:
    """The LC as the advising bank sent it, entered by hand (MT700-shaped)."""
    case = j.case
    return {
        "lc_number": f"SYNLC{j.case.code}{uuid.uuid4().hex[:6].upper()}",
        "issue_date": (TODAY - timedelta(days=2)).isoformat(),
        "expiry_date": (TODAY + timedelta(days=90)).isoformat(),
        "expiry_place": case.country_name.upper(),
        "issuing_bank": f"SYNTHETIC BANK, {case.buyer_city.upper()}",
        "applicant": f"MERIDIAN SYNTHETIC COATINGS {case.code}",
        "beneficiary": case.legal_name.upper(),
        "currency": "USD",
        "amount": f"{BALANCE:.2f}",
        "tolerance_plus_pct": "5",
        "tolerance_minus_pct": "5",
        "available_with_by": "ANY BANK BY NEGOTIATION",
        "draft_terms": "AT SIGHT",
        "partial_shipments": "not_allowed",
        "transhipment": "allowed",
        "port_of_loading": case.port,
        "port_of_discharge": case.buyer_port,
        "latest_shipment_date": (TODAY + timedelta(days=45)).isoformat(),
        "goods_description": "16000 KGS ACETONE 99.5 PCT MIN IN 160 KG DRUMS, FOB",
        "documents_required_text": (
            "+SIGNED COMMERCIAL INVOICE IN 3 COPIES\n"
            "+PACKING LIST IN 3 COPIES\n"
            "+FULL SET OF CLEAN ON BOARD BILLS OF LADING MADE OUT TO ORDER"
        ),
        "additional_conditions_text": "+ALL DOCUMENTS MUST SHOW THE LC NUMBER",
        "presentation_days": 21,
    }


async def approve_and_dispatch(api: Api, j: Journey, *approval_ids: str) -> None:
    """A person approves drafted documents; the outbox finalizes them (what the worker does)."""
    for approval_id in approval_ids:
        await api.post(f"/approvals/{approval_id}/approve", {}, as_="operations")
    await dispatch(j.workspace, FakeMessagingSender())


def requirement(checklist: dict[str, Any], code: str) -> dict[str, Any]:
    return next(d for d in checklist["documents"] if d["document_type_code"] == code)


def tracks(s: dict[str, Any]) -> dict[str, str]:
    return {k: v["state"] for k, v in s["tracks"].items()}


@packs()
async def test_step_06_shipment_booking_containers_packing_list_vgm_and_si(
    client: httpx.AsyncClient, journey: Journey, renderer: PdfRenderer
) -> None:
    """Create the shipment from the SO; add booking with cut-offs; add two containers, packing
    list, VGM; send SI to the forwarder. (The buyer's LC arrived first: it is recorded,
    scrutinised and linked, and its documents join the shipment's checklist.)"""
    j = journey
    j.needs("step_05")
    api = Api(client, j)
    case = j.case
    ops = "operations"

    # ---- the shipment from the sales order (SHP-02); the parties block (SHP-04)
    s = await api.post(f"{SO}/{j.ids['so']}/shipments",
                       {"pol": case.port, "pod": case.buyer_port, "packing_material": "non_wood"},
                       as_=ops, code=201)  # fmt: skip
    sid = s["id"]
    j.ids["shipment"] = sid
    j.records["shipment"] = ("shipment", sid)
    assert (s["freight_terms"], s["insurance_responsibility"]) == ("collect", "buyer")  # FOB
    assert s["sales_order_id"] == j.ids["so"]
    s = await api.patch(
        f"{SHIP}/{sid}",
        {"forwarder_id": j.ids["forwarder"], "cha_id": j.ids["broker"],
         "notify_party_id": j.ids["notify"]},
        as_=ops, version=s["version"],
    )  # fmt: skip
    [line] = await api.get(f"{SHIP}/{sid}/lines", as_=ops)
    assert (line["quantity"], line["quantity_unit"]) == (money(Decimal(QTY)), "KGM")
    line = await api.patch(
        f"{SHIP}/{sid}/lines/{line['id']}",
        {"packages_count": 100, "package_type": "DR", "net_weight": "16000",
         "gross_weight": "17250", "weight_unit": "KGM", "marks_and_numbers": "MSC/1-100"},
        as_=ops,
    )  # fmt: skip
    j.ids["line"] = line["id"]

    # ---- the LC: recorded by hand, scrutinised clause by clause, linked to order and shipment
    lc = await api.post("/letters-of-credit",
                        {**lc_terms(j), "sales_order_id": j.ids["so"], "shipment_id": sid},
                        as_=ops, code=201)  # fmt: skip
    assert lc["source"] == "manual"
    j.ids["lc"] = lc["id"]
    j.records["letter_of_credit"] = ("letter_of_credit", lc["id"])
    scrutiny = await api.get(f"/letters-of-credit/{lc['id']}/scrutiny", as_=ops)
    decisions = [
        {"clause_key": i["clause_key"], "decision": "accept_risk", "comment": "Checked"}
        if i["flags"]
        else {"clause_key": i["clause_key"], "decision": "ok"}
        for i in scrutiny["items"]
    ]
    saved = await api.put(f"/letters-of-credit/{lc['id']}/scrutiny", {"items": decisions},
                          as_=ops, version=scrutiny["version"])  # fmt: skip
    assert saved["complete"] is True
    lc = await api.get(f"/letters-of-credit/{lc['id']}", as_=ops)
    assert {link["subject_type"] for link in lc["links"]} >= {"sales_order", "shipment"}
    assert (await api.get(f"{SHIP}/{sid}", as_=ops))["lc_id"] == lc["id"]
    checklist = await api.get(f"{SHIP}/{sid}/requirements", as_=ops)
    for code in ("CI", "PL", "BL"):
        assert requirement(checklist, code)["level"] == "mandatory", code

    # ---- booking with cut-offs, confirmed (SHP-06/07)
    booking = await api.post(
        f"{SHIP}/{sid}/bookings",
        {"carrier_id": j.ids["carrier"], "forwarder_id": j.ids["forwarder"],
         "booking_request_ref": f"REQ-{case.code}-1", "vessel_name": "SYNTHETIC STAR",
         "voyage_no": "612W", "etd": at(12), "eta": at(33), "si_cutoff": at(8),
         "vgm_cutoff": at(9), "cy_cutoff": at(10)},
        as_=ops, code=201,
    )  # fmt: skip
    booking = await api.post(f"{SHIP}/{sid}/bookings/{booking['id']}/confirm",
                             {"booking_number": f"SYNBK-{case.code}-1"}, as_=ops)  # fmt: skip
    j.ids["booking"] = booking["id"]
    summary = await api.get(f"{SHIP}/{sid}/summary", as_=ops)
    assert tracks(summary)["ops"] == "booked"
    assert {d["ref"] for d in summary["next_deadlines"] if d["kind"] == "cutoff"} == {
        "si",
        "vgm",
        "cy",
    }

    # ---- two containers, each with half the cargo; stuffed (SHP-09/10)
    containers = []
    for number in CONTAINERS:
        c = await api.post(
            f"{SHIP}/{sid}/containers",
            {"booking_id": booking["id"], "container_number": number, "size_type": "22G1",
             "seal_numbers": [f"SEAL-{number[-4:]}"], "tare_weight": "2200",
             "weight_unit": "KGM"},
            as_=ops, code=201,
        )  # fmt: skip
        await api.post(
            f"{SHIP}/{sid}/containers/{c['id']}/contents",
            {"shipment_line_id": line["id"], "packages_count": 50, "net_weight": "8000",
             "gross_weight": "8625", "weight_unit": "KGM"},
            as_=ops, code=201,
        )  # fmt: skip
        containers.append(c)
    j.ids["containers"] = [c["id"] for c in containers]
    await api.post(f"{SHIP}/{sid}/milestones", {"code": "STUFFED", "actual_at": at(0)}, as_=ops)
    assert tracks(await api.get(f"{SHIP}/{sid}/summary", as_=ops))["ops"] == "cargo_ready"

    # ---- the packing list, built and finalized: the PL document (SHP-11)
    common = {
        "shipment_line_id": line["id"], "package_type": "DR", "quantity_per_package": "160",
        "quantity_unit": "KGM", "net_weight_per_package": "160",
        "gross_weight_per_package": "172.5", "weight_unit": "KGM", "length": "58", "width": "58",
        "height": "93", "dimension_unit": "CMT",
    }  # fmt: skip
    pl = await api.put(
        f"{SHIP}/{sid}/packing-list",
        {"shipping_marks": "MSC/1-100",
         "packages": [{**common, "container_id": containers[0]["id"], "package_from": 1,
                       "package_to": 50, "batch": "B-01"},
                      {**common, "container_id": containers[1]["id"], "package_from": 51,
                       "package_to": 100, "batch": "B-02"}]},
        as_=ops,
    )  # fmt: skip
    assert pl["checks"] == []
    assert pl["computed"]["gross_weight_kg"] == "17250.0000"
    finalized = await api.post(f"{SHIP}/{sid}/packing-list/finalize", as_=ops)
    assert finalized["packing_list"]["status"] == "final"

    # ---- VGM for each container: the VGM declarations (SHP-12)
    vgms = []
    for c in containers:
        vgm = await api.post(
            f"{SHIP}/{sid}/containers/{c['id']}/vgm",
            {"method": "method_2", "packing_mass": "0",
             "method_approval_reference": f"SYN-AUTH-{case.code}",
             "signatory": {"name": "Ops Synthetic", "position": "Logistics manager"},
             "submitted_at": at(0)},
            as_=ops, code=201,
        )  # fmt: skip
        assert vgm["declaration"]["verified_gross_mass"] == "10825.0000"  # 8625 + 2200 tare
        vgms.append(vgm)
    await approve_and_dispatch(api, j, finalized["approval_id"], *(v["approval_id"] for v in vgms))
    j.documents["packing_list"] = finalized["document_id"]
    for n, vgm in enumerate(vgms):
        j.documents[f"vgm_{n + 1}"] = vgm["document_id"]
    checklist = await api.get(f"{SHIP}/{sid}/requirements", as_=ops)
    assert requirement(checklist, "PL")["status"] == "approved"
    assert requirement(checklist, "VGM")["status"] == "approved"
    summary = await api.get(f"{SHIP}/{sid}/summary", as_=ops)
    assert summary["documents"]["containers_with_vgm"] == 2

    # ---- the shipping instructions, drafted from the shipment and sent to the forwarder
    si = await api.post("/documents/generate", {"type": "SI", "shipment_id": sid}, as_=ops,
                        code=201)  # fmt: skip
    assert si["mime_type"] == is_pdf(renderer)
    await api.post(f"/documents/{si['document_id']}/finalize", as_=ops)
    sent = await api.post(f"{SHIP}/{sid}/send-shipping-instructions",
                          {"confirm_first_contact": True}, as_=ops, code=201)  # fmt: skip
    assert sent["party_id"] == j.ids["forwarder"]
    assert [c["id"] for c in sent["contacts"]] == [j.ids["forwarder_contact"]]
    assert [a["document_id"] for a in sent["attachments"]] == [si["document_id"]]
    j.documents["shipping_instructions"] = si["document_id"]
    log = await api.get("/messages", as_=ops, subject_type="shipment", subject_id=sid)
    assert [m["id"] for m in log["items"]] == [sent["id"]]

    await assert_ai_off(j)
    j.done.add("step_06")


# ============================================================================ step 7: documents


async def work_through_outstanding(api: Api, j: Journey, codes: Iterable[str]) -> None:
    """What the checklist still asks for before customs, worked through by hand from the case:
    a document the manufacturer provides is uploaded as received, a filing another party makes
    is waived with its reason, a government step the exporter makes runs the case's handler.
    A code the case covers nowhere fails the step, naming the case and the code."""
    sid, ops, case = j.ids["shipment"], "operations", j.case
    received = {d.code: d.title for d in case.supplier_documents}
    filed_by_others = {f.code: f.reason for f in case.advance_filings}
    extra = {f.code: f.handler for f in case.extra_filings}
    for code in codes:
        if code in received:
            got = await api.upload(
                "/documents", f"{code.lower()}.pdf",
                synthetic_pdf([[received[code], "Acetone 99.5%"]]), "application/pdf",
                {"shipment_id": sid, "document_type_code": code}, as_=ops,
            )  # fmt: skip
            got = got.get("document", got)
            await api.post(f"/documents/{got['id']}/finalize", as_=ops)
            j.documents[code.lower()] = got["id"]
        elif code in filed_by_others:
            await api.post(f"{SHIP}/{sid}/requirements/{code}/waive",
                           {"reason": filed_by_others[code]}, as_=ops)  # fmt: skip
        elif code in extra:
            await extra[code](ChecklistItem(api, case, code, sid, j.documents))
        else:
            pytest.fail(
                f"case {case.code}: the shipment's checklist asks for {code}, which the case"
                " covers nowhere (supplier_documents, advance_filings or extra_filings)",
                pytrace=False,
            )


async def record_received_references(
    api: Api, j: Journey, documents: Iterable[dict[str, Any]]
) -> None:
    """Records each mandatory reference the checklist still asks for with the value the case
    received (`received_references`). One the case doesn't cover fails the step, naming it."""
    sid, case = j.ids["shipment"], j.case
    received = {r.code: r.value for r in case.received_references}
    for d in documents:
        if d["requirement_kind"] != "reference" or d["level"] != "mandatory":
            continue
        if d["status"] != "missing":
            continue
        code = d["document_type_code"]
        if code not in received:
            pytest.fail(
                f"case {case.code}: the shipment's checklist asks for the reference {code},"
                " which the case doesn't cover (received_references)",
                pytrace=False,
            )
        await api.post(f"{SHIP}/{sid}/requirements/{code}/reference",
                       {"value": received[code]}, as_="operations")  # fmt: skip


def still_open(d: dict[str, Any]) -> bool:
    """The product's own rule (`is_open`): a document is done when approved or waived; a
    reference, registration or statement when received or waived."""
    done = ("approved", "waived") if d["requirement_kind"] == "document" else ("received", "waived")
    return d["status"] not in done


@packs()
async def test_step_07_ci_pl_bill_of_exchange_and_covering_letter_finalised_ci_revised(
    client: httpx.AsyncClient, journey: Journey, renderer: PdfRenderer
) -> None:
    """Generate CI, PL, bill of exchange and bank covering letter; finalise; revise the CI once
    with a reason. (The PL was generated when its builder was finalized in step 6.)"""
    j = journey
    j.needs("step_06")
    api = Api(client, j)
    sid, ops = j.ids["shipment"], "operations"

    pl = await api.get(f"/documents/{j.documents['packing_list']}", as_=ops)
    assert (pl["document_type_code"], pl["status"]) == ("PL", "issued")
    assert pl["locked_at"] is not None

    generated: dict[str, dict[str, Any]] = {}
    for doc_type in ("CI", "DRAFT", "LC_COVER"):
        gen = await api.post("/documents/generate", {"type": doc_type, "shipment_id": sid},
                             as_=ops, code=201)  # fmt: skip
        assert gen["mime_type"] == is_pdf(renderer)
        generated[doc_type] = gen
    # The 30% advance was received (step 4): the CI deducts it and the LC (the 70% balance)
    # covers what is drawn, so the Document check finds nothing to decide (step 7b looks closer).
    assert {t: g["status"] for t, g in generated.items()} == {
        "CI": "proposed",
        "DRAFT": "proposed",
        "LC_COVER": "proposed",
    }, {t: g["findings"] for t, g in generated.items()}
    j.ids["generated"] = {t: g["id"] for t, g in generated.items()}
    # The documents carry the LC's number (LC condition 47A) and the shipment's figures.
    ci_data = await api.get(f"/documents/{generated['CI']['document_id']}/data", as_=ops)
    lc = await api.get(f"/letters-of-credit/{j.ids['lc']}", as_=ops)
    assert lc["lc_number"] in json.dumps(ci_data["data"])
    # What the case expects the pack to state for the CI (its export tax treatment and that
    # treatment's evidence, the languages it must be in); only when the case states it.
    if j.case.pack_facts.stated:
        pack = await api.get(f"/country-packs/{j.case.country}")
        assert pack_fact_problems(j.case, pack) == []

    for doc_type, gen in generated.items():
        done = await api.post(f"/documents/{gen['document_id']}/finalize", as_=ops)
        assert done["document"]["status"] == "issued", doc_type
        assert done["document"]["locked_at"] is not None
        approval = await api.get(f"/approvals/{gen['approval_id']}")
        assert approval["status"] == "approved"

    # The CI revised once with a reason: v2; v1 stays locked and readable.
    ci = generated["CI"]
    revision = await api.post(f"/documents/{ci['document_id']}/revise",
                              {"reason": "Buyer asked for the PO number on the invoice"},
                              as_=ops, code=201)  # fmt: skip
    v2 = revision["document"]
    assert (v2["version"], v2["revision_reason"]) == (
        2,
        "Buyer asked for the PO number on the invoice",
    )
    assert revision["generated_document"]["doc_number"] == ci["doc_number"]
    v1 = await api.get(f"/documents/{ci['document_id']}", as_=ops)
    assert (v1["is_current"], v1["locked_at"] is not None) == (False, True)
    await api.post(f"/documents/{v2['id']}/finalize", as_=ops)
    versions = await api.get(f"/documents/{v2['id']}/versions", as_=ops)
    assert [(v["version"], v["locked_at"] is not None) for v in versions] == [(2, True), (1, True)]

    # ---- the rest of the shipment's required documents, worked through by hand: the DG
    # declaration generated from the product's DG data, the documents the manufacturer provides
    # (the SDS; the REACH declaration into the EU) uploaded as received, and the advance filings
    # other parties make waived with a reason (both lists come from the case). The DG
    # declaration's emergency contact, signatory and place of signing are filled in first: the
    # DGD can't be generated while they are missing (#220).
    dg_decl = await api.get(f"{SHIP}/{sid}/dg-declaration", as_=ops)
    dg_decl = await api.put(
        f"{SHIP}/{sid}/dg-declaration",
        {"emergency_contact_name": "Synthetic Safety Desk",
         "emergency_contact_phone": "+10000000000", "signatory_name": "A. Person",
         "signatory_position": "DG officer", "place_of_signing": "Synthetic City"},
        as_=ops, version=dg_decl["version"],
    )  # fmt: skip
    assert dg_decl["missing"] == []
    dgd = await api.post("/documents/generate", {"type": "DGD", "shipment_id": sid}, as_=ops,
                         code=201)  # fmt: skip
    assert dgd["status"] == "proposed", dgd["findings"]
    await api.post(f"/documents/{dgd['document_id']}/finalize", as_=ops)
    j.documents["dg_declaration"] = dgd["document_id"]
    checklist = await api.get(f"{SHIP}/{sid}/requirements", as_=ops)
    await work_through_outstanding(api, j, checklist["outstanding_for_customs"])
    checklist = await api.get(f"{SHIP}/{sid}/requirements", as_=ops)
    assert checklist["outstanding_for_customs"] == []
    # References another party's filing returns (the buyer's ISF transaction number, #132):
    # not documents, so not in `outstanding_for_customs`; recorded as the case receives them.
    await record_received_references(api, j, checklist["documents"])

    j.ids["ci_number"] = ci["doc_number"]
    j.documents["ci_v1"] = ci["document_id"]
    j.documents["ci"] = v2["id"]
    j.documents["bill_of_exchange"] = generated["DRAFT"]["document_id"]
    j.documents["covering_letter"] = generated["LC_COVER"]["document_id"]
    checklist = await api.get(f"{SHIP}/{sid}/requirements", as_=ops)
    assert requirement(checklist, "CI")["status"] == "approved"

    await assert_ai_off(j)
    j.done.add("step_07")


def printed(html: str) -> dict[str, list[str]]:
    """What a generated document printed, by field (its `data-field` marks)."""
    return extract_fields(html)


@packs()
async def test_step_07b_paid_advance_deducted_and_only_the_balance_drawn_under_the_lc(
    client: httpx.AsyncClient, journey: Journey
) -> None:
    """With USD 6,000 received in advance, the invoice shows the full USD 20,000 less the
    advance and USD 14,000 due, and the bill of exchange and covering letter draw USD 14,000
    under the USD 14,000 LC (ISBP 745: an invoice may show a deduction for an advance payment).
    The Document check compares the amount due with the LC, so nothing needs deciding by hand."""
    j = journey
    j.needs("step_07")
    api = Api(client, j)
    html = {
        doc_type: (await api.raw("GET", f"/generated-documents/{gid}/html", as_="operations")).text
        for doc_type, gid in j.ids["generated"].items()
    }
    ci = printed(html["CI"])
    assert (ci["invoice.amount"], ci["totals.advance_received"], ci["totals.amount_due"]) == (
        ["20,000.00"],
        ["6,000.00"],
        ["14,000.00"],
    )
    draft = printed(html["DRAFT"])
    assert draft["bill.amount"] == ["14,000.00"]
    assert "invoice.amount" not in draft  # never the invoice total
    assert "FOURTEEN THOUSAND" in html["DRAFT"].upper()
    cover = printed(html["LC_COVER"])
    assert cover["bill.amount"] == ["14,000.00"]
    checks = await api.get("/discrepancies", as_="operations", shipment_id=j.ids["shipment"])
    assert "lc.amount_within_tolerance" not in {d["rule_key"] for d in checks["items"]}


# ============================================================================ step 8: BL, customs


def declaration_body(j: Journey) -> dict[str, Any]:
    """The pack's export declaration for this shipment, as the customs broker filed it: the
    trade's facts here, the declaration's own fields (number, office, rate, tariff digits, the
    pack's header and line data) from the case."""
    return j.case.declaration.payload(
        shipment_id=j.ids["shipment"],
        type_code=j.case.declaration_type,
        on=TODAY,
        currency="USD",
        value=f"{TOTAL:.2f}",
        line={
            "description": "Acetone 99.5% min, 160 kg drums",
            "quantity": QTY,
            "quantity_unit": "KGM",
            "value": f"{TOTAL:.2f}",
        },
    )


@packs()
async def test_step_08_bl_draft_approved_and_issued_customs_declaration_cleared_and_exited(
    client: httpx.AsyncClient, journey: Journey
) -> None:
    """Upload the BL draft, approve it, record the BL; record SB, LEO and EGM (IN) — or the
    pack's own export declaration, release and exit (EU: MRN, release, exit)."""
    j = journey
    j.needs("step_07")
    api = Api(client, j)
    sid, ops, case = j.ids["shipment"], "operations", j.case

    # ---- the BL: draft received from the carrier (uploaded), approved, issued
    draft = await api.upload(
        "/documents", "bl-draft.pdf", synthetic_pdf([["BILL OF LADING (DRAFT)", "SYNL-0001"]]),
        "application/pdf", {"shipment_id": sid, "document_type_code": "BL_DRAFT"}, as_=ops,
    )  # fmt: skip
    draft = draft.get("document", draft)
    j.documents["bl_draft"] = draft["id"]
    bl = await api.post(
        f"{SHIP}/{sid}/transport-documents",
        {"number": f"SYNL{case.code}0001", "issuer_id": j.ids["carrier"], "bl_form": "order",
         "originals_count": 3, "booking_id": j.ids["booking"], "draft_document_id": draft["id"]},
        as_=ops, code=201,
    )  # fmt: skip
    assert bl["draft_document_id"] == draft["id"]
    bl = await api.post(f"{SHIP}/{sid}/transport-documents/{bl['id']}/approve-draft", as_=ops)
    assert bl["draft_approved_by"] is not None
    issued_copy = await api.upload(
        "/documents", "bl.pdf", synthetic_pdf([["BILL OF LADING", f"SYNL{case.code}0001"]]),
        "application/pdf", {"shipment_id": sid, "document_type_code": "BL"}, as_=ops,
    )  # fmt: skip
    issued_copy = issued_copy.get("document", issued_copy)
    bl = await api.post(
        f"{SHIP}/{sid}/transport-documents/{bl['id']}/issue",
        {"issue_date": TODAY.isoformat(), "on_board_date": TODAY.isoformat(),
         "document_id": issued_copy["id"]},
        as_=ops,
    )  # fmt: skip
    assert bl["status"] == "issued"
    j.documents["bl"] = issued_copy["id"]
    j.ids["bl"] = bl["id"]
    checklist = await api.get(f"{SHIP}/{sid}/requirements", as_=ops)
    assert requirement(checklist, "BL")["status"] == "approved"

    # ---- the customs broker's job and the declaration the pack defines
    types = await api.get("/customs-declaration-types", as_=ops, country=case.country,
                          direction=case.trade_direction)  # fmt: skip
    assert case.declaration_type in {t["code"] for t in types}
    await api.put(
        f"{SHIP}/{sid}/customs-job",
        {"broker_id": j.ids["broker"], "broker_job_ref": f"JOB-{case.code}-0042",
         "documents_sent": [{"document_id": j.documents["ci"], "sent_on": TODAY.isoformat()},
                            {"document_id": j.documents["packing_list"],
                             "sent_on": TODAY.isoformat()}]},
        as_=ops, headers={"If-Match": 'W/"0"'},
    )  # fmt: skip
    declaration = await api.post("/customs-declarations", declaration_body(j), as_=ops, code=201)
    assert declaration["status"] == "filed"
    j.ids["declaration"] = declaration["id"]
    j.records["customs_declaration"] = ("customs_declaration", declaration["id"])
    assert tracks(await api.get(f"{SHIP}/{sid}", as_=ops))["regulatory"] == "filed"
    # The pack's own event kinds (LEO and EGM, release and exit), each with the status after it.
    for n, (kind, status) in enumerate((e.kind, e.status) for e in case.customs_events):
        event = await api.post(
            f"/customs-declarations/{declaration['id']}/events",
            {"kind": kind, "date": TODAY.isoformat(), "ref": f"{kind.upper()}-{case.code}-{n}"},
            as_=ops, code=201,
        )  # fmt: skip
        assert event["status"] == status, kind
    register = await api.get("/customs-declarations", as_=ops, shipment_id=sid)
    assert [d["status"] for d in register["items"]] == ["completed"]
    # The broker's copy of the declaration (the shipping bill, the EAD) is the document the
    # checklist asks for: uploaded to the shipment and filed on the declaration record too.
    title = case.declaration.copy_title
    copy_ = await api.upload(
        "/documents", "declaration.pdf",
        synthetic_pdf([[title, declaration["number"]]]), "application/pdf",
        {"shipment_id": sid, "document_type_code": "EXPORT_DECL",
         "doc_number": declaration["number"]},
        as_=ops,
    )  # fmt: skip
    copy_ = copy_.get("document", copy_)
    await api.post(f"/documents/{copy_['id']}/finalize", as_=ops)
    await api.post(
        "/file-links",
        {"document_id": copy_["id"], "subject_type": "customs_declaration",
         "subject_id": declaration["id"], "label": "Declaration as filed"},
        as_=ops, code=201,
    )  # fmt: skip
    j.documents["export_declaration"] = copy_["id"]
    checklist = await api.get(f"{SHIP}/{sid}/requirements", as_=ops)
    outstanding = [
        d["document_type_code"]
        for d in checklist["documents"]
        if d["level"] == "mandatory" and still_open(d)
    ]
    assert outstanding == []

    # ---- sailed
    await api.post(f"{SHIP}/{sid}/milestones", {"code": "SAILED", "actual_at": at(0)}, as_=ops)
    s = await api.get(f"{SHIP}/{sid}", as_=ops)
    assert tracks(s)["ops"] == "sailed"
    assert tracks(s)["regulatory"] in ("post_shipment", "complete")

    await assert_ai_off(j)
    j.done.add("step_08")


# ============================================================================ step 9: the bank


@packs()
async def test_step_09_documents_presented_under_the_lc_discrepancy_recorded_and_resolved(
    client: httpx.AsyncClient, journey: Journey
) -> None:
    """Present documents to the bank under the LC; record a discrepancy and its resolution."""
    j = journey
    j.needs("step_08")
    api = Api(client, j)
    fin, sid = "finance", j.ids["shipment"]

    presented = [
        {"document_id": j.documents[key], "originals": originals}
        for key, originals in (
            ("ci", 3), ("packing_list", 3), ("bl", 3), ("bill_of_exchange", 2),
            ("covering_letter", 1),
        )
    ]  # fmt: skip
    sub = await api.post(
        "/bank-submissions",
        {"route": "lc", "lc_id": j.ids["lc"], "bank_id": j.ids["bank"], "currency": "USD",
         "amount": f"{BALANCE:.2f}", "tenor_days": 0, "tenor_text": "at sight",
         "shipment_ids": [sid], "documents": presented},
        as_=fin, code=201, headers={"Idempotency-Key": f"bs-{sid}"},
    )  # fmt: skip
    assert (sub["status"], sub["route"]) == ("draft", "lc")
    j.ids["bank_submission"] = sub["id"]
    j.records["bank_submission"] = ("bank_submission", sub["id"])
    sub = await api.post(
        f"/bank-submissions/{sub['id']}/transitions",
        {"to": "submitted", "date": TODAY.isoformat(), "reference": f"FBN-{j.case.code}-0099"},
        as_=fin, version=sub["version"],
    )  # fmt: skip
    assert sub["status"] == "submitted"

    # The bank finds a discrepancy; it is resolved (the applicant waives it).
    disc = await api.post(
        f"/bank-submissions/{sub['id']}/discrepancies",
        {"raised_on": TODAY.isoformat(), "description": "Packing list doesn't show the LC number",
         "document_type_code": "PL"},
        as_=fin, code=201,
    )  # fmt: skip
    assert disc["status"] == "open"
    resolved = await api.patch(
        f"/bank-submissions/{sub['id']}/discrepancies/{disc['id']}",
        {"status": "waived", "resolution_note": "Applicant waived the discrepancy (MT734 reply)"},
        as_=fin, version=disc["version"],
    )  # fmt: skip
    assert resolved["status"] == "waived"
    sub = await api.get(f"/bank-submissions/{sub['id']}", as_=fin)
    sub = await api.post(f"/bank-submissions/{sub['id']}/transitions", {"to": "forwarded"},
                         as_=fin, version=sub["version"])  # fmt: skip
    assert sub["status"] == "forwarded"

    use = await api.get(f"/letters-of-credit/{j.ids['lc']}/utilisation", as_=fin)
    assert [(d["ref"], d["amount"]) for d in use["drawings"]] == [(sub["ref"], money(BALANCE))]
    assert use["balance"] == money(Decimal("700.00"))  # within the +5% tolerance

    await assert_ai_off(j)
    j.done.add("step_09")


# ============================================================================ step 10: money


async def ageing_for_buyer(api: Api, j: Journey) -> tuple[str | None, str | None]:
    """The buyer's open receivables in USD and in the base currency (None: nothing open)."""
    report = await api.get("/payments/ageing", as_="finance", group_by="buyer")
    group = next((g for g in report["groups"] if g["key"] == j.ids["buyer"]), None)
    if group is None:
        return None, None
    usd = next((t for t in group["currencies"] if t["currency"] == "USD"), None)
    return (usd["total"] if usd else None), (group["base"] or {}).get("total")


@packs()
async def test_step_10_commercial_invoice_balance_receipt_with_charges_ageing_to_zero(
    client: httpx.AsyncClient, journey: Journey
) -> None:
    """Record the balance receipt with bank charges; allocate it; see ageing go to zero."""
    j = journey
    j.needs("step_09")
    api = Api(client, j)
    fin, sid = "finance", j.ids["shipment"]

    # ---- the commercial invoice: the financial record of the CI the shipment carries
    inv = await api.post("/invoices", {"sales_order_id": j.ids["so"], "shipment_id": sid},
                         as_=fin, code=201)  # fmt: skip
    assert (inv["kind"], inv["status"], inv["total_amount"]) == (
        "commercial",
        "open",
        money(TOTAL),
    )
    # One invoice, one number: the financial record carries the number printed on the CI.
    assert inv["ref"] == j.ids["ci_number"]
    j.ids["invoice"] = inv["id"]
    j.ids["invoice_ref"] = inv["ref"]
    j.records["invoice"] = ("invoice", inv["id"])
    usd, _ = await ageing_for_buyer(api, j)
    assert usd == money(TOTAL)

    # ---- the advance held for the order is applied to its invoice (ADR 0121)
    applied = await api.post(
        f"/advances/{j.ids['advance']}/apply",
        {"lines": [{"invoice_id": inv["id"], "amount": f"{ADVANCE:.2f}"}]},
        as_=fin,
    )
    assert applied["advance"]["status"] == "applied"
    [after_advance] = applied["invoices"]
    assert (after_advance["id"], after_advance["outstanding_amount"]) == (inv["id"], money(BALANCE))
    j.ids["invoice_outstanding_after_advance"] = after_advance["outstanding_amount"]

    # ---- the LC proceeds: USD 14,000 less USD 35 charges credited; matched
    received = await api.post(
        "/payments",
        {"amount": f"{BALANCE - BANK_CHARGES:.2f}", "currency": "USD",
         "value_date": TODAY.isoformat(), "payer_party_id": j.ids["buyer"],
         "bank_reference": f"SYN-LC-{j.case.code}-001", "bank_charges": f"{BANK_CHARGES:.2f}"},
        as_=fin, code=201,
    )  # fmt: skip
    matched = await api.post(
        f"/payments/{received['id']}/allocate",
        {"lines": [{"invoice_id": inv["id"], "amount": f"{BALANCE - BANK_CHARGES:.2f}",
                    "bank_charges": f"{BANK_CHARGES:.2f}"}]},
        as_=fin,
    )  # fmt: skip
    j.ids["balance_payment"] = received["id"]
    j.records["balance_payment"] = ("payment", received["id"])
    assert matched["invoices"][0]["id"] == inv["id"]
    inv = await api.get(f"/invoices/{inv['id']}", as_=fin)
    assert (inv["status"], inv["outstanding_amount"]) == ("paid", money(Decimal(0)))

    # ---- ageing: nothing open for the buyer, in USD or in the base currency
    usd, base = await ageing_for_buyer(api, j)
    assert usd in (None, money(Decimal(0)))
    assert base in (None, money(Decimal(0)))

    # ---- the bank bill is settled; the shipment's money track shows it
    sub = await api.get(f"/bank-submissions/{j.ids['bank_submission']}", as_=fin)
    sub = await api.post(f"/bank-submissions/{sub['id']}/transitions",
                         {"to": "settled", "date": TODAY.isoformat()}, as_=fin,
                         version=sub["version"])  # fmt: skip
    assert sub["status"] == "settled"
    money_track = tracks(await api.get(f"{SHIP}/{sid}", as_=fin))["money"]
    assert money_track in ("paid", "realised")

    await assert_ai_off(j)
    j.done.add("step_10")


@packs()
async def test_step_10b_the_advance_applied_and_the_buyers_account_settled(
    client: httpx.AsyncClient, journey: Journey
) -> None:
    """The order's money (SO-02f) shows the 30% advance received and applied, nothing held and
    nothing owed; the buyer's statement of account (PTY-03h) closes at zero."""
    j = journey
    j.needs("step_10")
    api = Api(client, j)
    assert j.ids["invoice_outstanding_after_advance"] == money(BALANCE)
    order_money = await api.get(f"{SO}/{j.ids['so']}/money", as_="finance")
    [advances] = order_money["advance_totals"]
    assert (advances["received"], advances["applied"], advances["remaining"]) == (
        money(ADVANCE),
        money(ADVANCE),
        money(Decimal(0)),
    )
    assert [a["status"] for a in order_money["advances"]] == ["applied"]
    assert order_money["invoiced"] == money(TOTAL)
    # Nothing owed on the order in any currency, net of advances.
    assert [r for r in order_money["receivable"] if Decimal(r["net"] or 0) != 0] == []
    # Up to tomorrow (UTC): the journey dates payments with TODAY (the UTC date), the statement
    # ends on the company's own day by default, and the two differ by a day either side of UTC.
    statement = await api.get(f"/parties/{j.ids['buyer']}/statement", as_="finance",
                              currency="USD", date_to=(TODAY + timedelta(days=1)).isoformat())  # fmt: skip
    [account] = statement["currencies"]
    assert account["closing_balance"] == money(Decimal(0))


def evidence_tasks(tasks: dict[str, Any]) -> list[dict[str, Any]]:
    return [t for t in tasks["items"] if "proof of export" in t["title"].lower()]


@packs(gap=lambda case: case.ci_checks.gap)
async def test_step_10c_the_invoice_carries_its_tax_treatment_and_proof_of_export_task(
    client: httpx.AsyncClient, journey: Journey
) -> None:
    """The commercial invoice is issued under the tax treatment the case names (snapshotted at
    finalise) and, when that treatment needs proof of export, a task to collect it opens
    (E06: #53, #60, #69). A strict xfail for every case until that work lands
    (`CiChecks.gap`); nothing after it needs this step."""
    j = journey
    j.needs("step_10")
    api = Api(client, j)
    expected = j.case.ci_checks
    invoice = await api.get(f"/invoices/{j.ids['invoice']}", as_="finance")
    assert "tax_treatment_code" in invoice, "the invoice carries no tax treatment yet"
    assert invoice["tax_treatment_code"] == expected.tax_treatment
    if expected.tax_treatment is not None:
        assert (invoice["tax_treatment"] or {}).get("code") == expected.tax_treatment
    tasks = await api.get("/tasks", as_="finance", record_type="invoice",
                          record_id=j.ids["invoice"])  # fmt: skip
    assert len(evidence_tasks(tasks)) == (1 if expected.evidence_task else 0), tasks["items"]
    await assert_ai_off(j)


# ============================================================================ step 11: closing


# The declaration's facts every incentive claim carries (the case adds the programme's own).
DECLARATION_FACTS = {"invoice_value": f"{TOTAL:.2f}", "invoice_currency": "USD"}


async def close(api: Api, sid: str) -> httpx.Response:
    return await api.raw(
        "POST",
        f"{SHIP}/{sid}/transitions",
        {"track": "shipment", "to": "closed"},
        as_="operations",
    )


def step_11_has_nothing_to_do(case: PackCase) -> bool:
    """Step 11's not-required form: no realisation regime and no incentive to claim."""
    return not case.realisation and not case.incentives


async def refuse_remittances(api: Api, j: Journey, url: str) -> None:
    """The pack has no remittance messages: the remittance endpoint refuses a well-formed one."""
    refused = await api.raw(
        "POST", url,
        {"reference": f"SYNIRM-{j.case.code}-1", "remittance_date": TODAY.isoformat(),
         "currency": "USD", "amount": "1.00", "purpose_code": "P0102", "bank_code": "X",
         "branch_code": "Y"},
        as_="finance",
    )  # fmt: skip
    assert refused.status_code == 422, refused.text
    assert refused.json()["details"]["code"] == "remittances_not_in_pack"


async def refuse_certificates(api: Api, j: Journey, url: str) -> None:
    """The pack has no realisation certificate: the certificate import refuses a file."""
    no_certificates = await api.client.post(
        f"{API}{url}",
        files={"file": ("ebrc.json", io.BytesIO(b"[]"), "application/octet-stream")},
        headers=j.h("finance"),
    )
    assert no_certificates.status_code == 422, no_certificates.text
    assert no_certificates.json()["details"]["code"] == "certificates_not_in_pack"


async def no_realisation_regime(api: Api, j: Journey, pack: dict[str, Any]) -> None:
    """Nothing to realise here: the pack has no regime, the remittance and certificate screens
    refuse, nothing is pending."""
    fin = "finance"
    assert pack["realisation"] is None
    assert pack["remittance"] is None
    await refuse_remittances(api, j, REMITTANCES)
    await refuse_certificates(api, j, CERTIFICATES)
    sid = j.ids["shipment"]
    assert (await api.get(f"/realisations?shipment_id={sid}", as_=fin))["items"] == []


async def no_incentives(api: Api, j: Journey) -> None:
    """Nothing to claim here."""
    claims = await api.get("/incentives", as_="finance", shipment_id=j.ids["shipment"])
    assert claims["items"] == []


@packs()
async def test_step_11_irm_ebrc_incentives_recorded_and_the_shipment_closed(
    client: httpx.AsyncClient, journey: Journey
) -> None:
    """Map the IRM, record the e-BRC, record RoDTEP and IGST refund credits; close the shipment.
    For a pack with no realisation regime or export incentive, none of it is required: the
    remittance and certificate screens say so and the shipment closes once it is paid. (The
    case supplies the proceeds evidence and the incentives; `not_required` marks the step's
    not-required form.)"""
    j = journey
    j.needs("step_10")
    api = Api(client, j)
    fin, ops, sid, case = "finance", "operations", j.ids["shipment"], j.case

    # ---- the voyage ends; the documents are released to the buyer's bank
    for code in ("ARRIVED", "DELIVERED"):
        await api.post(f"{SHIP}/{sid}/milestones", {"code": code, "actual_at": at(0)}, as_=ops)

    pack = await api.get(f"/country-packs/{case.country}", as_=fin)
    if is_not_required(case, "step_11"):
        # ---- nothing to realise or claim here: the pack has no regime, the screens say so
        await no_realisation_regime(api, j, pack)
        await no_incentives(api, j)
    else:
        await realise_and_claim(api, j, pack)

    # ---- closed
    s = await api.get(f"{SHIP}/{sid}", as_=ops)
    if case.realisation:
        assert tracks(s)["money"] == "realised"
    assert tracks(s)["regulatory"] == "complete"
    r = await close(api, sid)
    assert r.status_code == 200, r.text
    assert (r.json()["status"], r.json()["phase"]) == ("closed", "closed")
    assert (
        await scalar(j, "SELECT count(*) FROM approvals WHERE action_type = 'government_filing'")
        == 0
    )  # nothing was filed for the exporter

    await assert_ai_off(j)
    j.done.add("step_11")


async def realise_and_claim(api: Api, j: Journey, pack: dict[str, Any]) -> None:
    """Step 11 where the pack has a realisation regime, incentives, or both: the remittances
    mapped, the claims made, an early close refused, the stages a person records recorded, the
    certificate matched, the credits in. Each part of the case's proceeds the pack lacks (no
    remittance messages, no certificate) is asserted refused instead."""
    fin, sid, case = "finance", j.ids["shipment"], j.case
    decl = await api.get(f"/customs-declarations/{j.ids['declaration']}", as_=fin)
    decl_ref, decl_date = decl["number"], decl["declaration_date"]

    # ---- the remittances (IRMs in India) mapped to the invoice and the declaration
    proceeds = case.proceeds
    if proceeds is None:
        await no_realisation_regime(api, j, pack)
    else:
        # No remittance messages (South Africa): the endpoint refuses, nothing is mapped.
        remittance = proceeds.remittance
        if remittance is None:
            await refuse_remittances(api, j, proceeds.remittances)
        payments = (
            (("advance_payment", ADVANCE), ("balance_payment", BALANCE - BANK_CHARGES))
            if remittance is not None
            else ()
        )
        for key, amount in payments:
            made = await api.post(
                proceeds.remittances,
                {"reference": f"SYNIRM{uuid.uuid4().hex[:10].upper()}",
                 "remittance_date": TODAY.isoformat(), "currency": "USD",
                 "amount": f"{amount:.2f}", **(remittance or {}),
                 "payment_id": j.ids[key], "customer_id": j.ids["buyer"]},
                as_=fin, code=201,
            )  # fmt: skip
            mapped = await api.post(
                f"{proceeds.remittances}/{made['id']}/allocations",
                {"lines": [{"amount": f"{amount:.2f}", "invoice_id": j.ids["invoice"],
                            "declaration_ref": decl_ref, "declaration_date": decl_date,
                            **proceeds.allocation}]},
                as_=fin, version=made["version"],
            )  # fmt: skip
            assert mapped["status"] == "allocated"
            j.records[f"irm_{key}"] = ("inward_remittance", made["id"])
        register = await api.get("/realisations", as_=fin, shipment_id=sid)
        assert register["items"]
        assert {r["declaration_ref"] for r in register["items"]} == {decl_ref}

    # ---- the incentive claims on the declaration (RoDTEP and the IGST refund in India)
    claims = {}
    opened: dict[str, Any] | None = None  # #703: the claims the filed declaration opened
    posted: set[str] = set()  # #703: claims made here (201), never in `opened`
    for incentive in case.incentives:
        r = await api.raw(
            "POST", "/incentives",
            {"shipment_id": sid, "programme_code": incentive.programme,
             "declaration_ref": decl_ref, "declaration_date": decl_date,
             "declaration_data": {**DECLARATION_FACTS, **incentive.facts},
             "currency": case.base_currency, "expected_amount": incentive.expected_amount},
            as_=fin,
        )  # fmt: skip
        if r.status_code == 409 and r.json()["details"]["code"] == "duplicate_claim":
            # #703: the filed declaration already opened this claim (India: RoDTEP): complete it.
            if opened is None:  # read once; a claim POSTed above (201) is never credited twice
                opened = {c["programme_code"]: c for c in
                          (await api.get("/incentives", as_=fin, shipment_id=sid))["items"]
                          if c["id"] not in posted}  # fmt: skip
            found = opened.pop(incentive.programme)
            claims[incentive.programme] = await api.patch(
                f"/incentives/{found['id']}",
                {"invoice_id": j.ids["invoice"],
                 "declaration_data": {**DECLARATION_FACTS, **incentive.facts},
                 "currency": case.base_currency, "expected_amount": incentive.expected_amount},
                as_=fin, version=found["version"],
            )  # fmt: skip
        else:
            assert r.status_code == 201, r.text
            claims[incentive.programme] = r.json()
            posted.add(claims[incentive.programme]["id"])
        assert claims[incentive.programme]["status"] == "eligible", claims[incentive.programme]
    if not case.incentives:
        await no_incentives(api, j)

    # ---- an early close is refused, naming what's missing
    r = await close(api, sid)
    assert r.status_code == 409
    missing = r.json()["details"]["missing"]
    expected = {proceeds.close_blocker} if proceeds is not None else set()
    expected |= {i.close_blocker for i in case.incentives}
    assert expected <= set(missing)

    # ---- the stages a person records on each realisation record, with the document's
    # reference (the authorised dealer's in South Africa); the company's own today
    if proceeds is not None and proceeds.recorded_stages:
        register = await api.get("/realisations", as_=fin, shipment_id=sid)
        assert register["items"]
        for n, record in enumerate(register["items"], start=1):
            version = record["version"]
            for recorded in proceeds.recorded_stages:
                reached = await api.post(
                    f"/realisations/{record['id']}/stages",
                    {"stage": recorded.stage, "reference": f"{recorded.reference}-{n}"},
                    as_=fin, version=version,
                )  # fmt: skip
                assert reached["current_stage"] == recorded.stage, reached
                version = reached["version"]
            j.records[f"realisation_{n}"] = ("realisation_record", record["id"])

    # ---- the realisation certificate (the e-BRC data file from DGFT), imported and matched
    if proceeds is not None and proceeds.certificate is None:
        await refuse_certificates(api, j, proceeds.certificates)
    elif proceeds is not None and proceeds.certificate is not None:
        file = proceeds.certificate(
            Certificate(
                invoice_ref=j.ids["invoice_ref"],
                declaration_ref=decl_ref,
                amount=ADVANCE + BALANCE - BANK_CHARGES,
                currency="USD",
                on=TODAY,
            )
        )
        result = await api.upload(proceeds.certificates, file.name, file.content,
                                  file.media_type, as_=fin)  # fmt: skip
        assert (result["matched"], result["unmatched"]) == (1, 0)
        j.records["ebrc"] = ("realisation_certificate", result["created"][0]["id"])
    if proceeds is not None:
        register = await api.get("/realisations", as_=fin, shipment_id=sid)
        assert {(r["status"], r["current_stage"]) for r in register["items"]} == {
            ("complete", proceeds.certified_stage)
        }

    # ---- the credits in (the RoDTEP scrip and the IGST refund scroll in India)
    for incentive in case.incentives:
        claim = claims[incentive.programme]
        claimed = await api.patch(
            f"/incentives/{claim['id']}",
            {"status": "claimed", "claimed_amount": claim["expected_amount"]},
            as_=fin, version=claim["version"],
        )  # fmt: skip
        credited = await api.patch(
            f"/incentives/{claim['id']}",
            {"status": "received", "received_amount": claim["expected_amount"],
             "scrip_ref": incentive.credit_ref},
            as_=fin, version=claimed["version"],
        )  # fmt: skip
        assert credited["status"] == "received"
        j.records[f"incentive_{incentive.programme}"] = ("incentive_claim", claim["id"])
    # #703: a claim the declaration opened that the case doesn't credit (India: drawback) is
    # credited too, so the shipment can close.
    for programme, found in (opened or {}).items():
        claimed = await api.patch(
            f"/incentives/{found['id']}",
            {"status": "claimed", "currency": case.base_currency, "claimed_amount": "1200.00",
             "declaration_data": DECLARATION_FACTS, "invoice_id": j.ids["invoice"]},
            as_=fin, version=found["version"],
        )  # fmt: skip
        credited = await api.patch(
            f"/incentives/{found['id']}",
            {"status": "received", "received_amount": "1200.00", "scrip_ref": f"SYN-{programme}-1"},
            as_=fin, version=claimed["version"],
        )  # fmt: skip
        assert credited["status"] == "received", credited


# Steps with a not-required form, and the case facts under which the step has nothing to do
# (a case marks it `not_required(reason)` exactly then).
NOT_REQUIRED_STEPS: dict[str, Callable[[PackCase], bool]] = {
    "step_11": step_11_has_nothing_to_do,
}


# ============================================================================ step 12: reports

EXPORT_SETTINGS = ExportSettings(
    max_rows=5000, ttl=timedelta(days=7), signed_url_ttl=timedelta(minutes=15), batch_size=100
)


async def fetch(url: str) -> httpx.Response:
    """A signed link, as the browser opens it (straight from object storage)."""
    async with httpx.AsyncClient() as http:
        return await http.get(url)


@packs()
async def test_step_12_order_book_export_register_ageing_and_realisation_exported_to_xlsx(
    client: httpx.AsyncClient, journey: Journey, s3: S3Storage
) -> None:
    """Run order book, export register, receivables ageing and realisation pending; export each
    to XLSX (API_PLAN §14: `GET /reports/{key}`, `POST /exports {report, format}`; ADRs
    0109-0111). Realisation pending exists only where the pack tracks realisation: for the EU
    exporter it is correctly not offered. The open book imported in step 2b is on the pending
    lists; the 13-step trade, closed, is only on the export register."""
    j = journey
    j.needs("step_11", "step_02b")
    api = Api(client, j)
    case = j.case
    keys = ["order-book", "export-register", "receivables-ageing"]
    keys += ["realisation-pending"] if case.realisation else []

    catalogue = await api.get("/reports")
    offered = {r["key"] for r in catalogue["items"]}
    assert set(keys) <= offered
    assert catalogue["base_currency"] == case.base_currency
    if not case.realisation:
        assert "realisation-pending" not in offered
        absent = await api.raw("GET", "/reports/realisation-pending")
        assert absent.status_code == 404

    # The closed trade: off the pending lists, on the export register.
    data = {key: await api.get(f"/reports/{key}") for key in keys}
    refs = {key: json.dumps(d["rows"]) for key, d in data.items()}
    assert j.ids["invoice_ref"] in refs["export-register"]
    assert j.ids["invoice_ref"] not in refs["receivables-ageing"]  # paid
    assert j.ids["so"] not in json.dumps([r["links"] for r in data["order-book"]["rows"]])
    if case.realisation:
        assert j.ids["invoice_ref"] not in refs["realisation-pending"]  # realised, e-BRC in
    # The imported open book: still owed, still to ship, (IN) still to realise.
    assert j.ids["open_invoice"] in refs["receivables-ageing"]
    assert j.ids["open_order"] in json.dumps([r["links"] for r in data["order-book"]["rows"]])
    if case.realisation:
        assert j.ids["open_invoice"] in refs["realisation-pending"]

    # Each to XLSX: the job runs, the file downloads, the sheet has the report's columns.
    for key in keys:
        job = await api.post("/exports", {"report": key, "format": "xlsx"}, code=202)
        await ExportJobs(export_scope(j.sessions), s3, EXPORT_SETTINGS).run(
            sys_ctx(j.workspace), uuid.UUID(job["id"])
        )
        ready = await api.get(f"/exports/{job['id']}")
        assert ready["status"] == "ready", ready
        assert ready["download_url"] == f"/exports/{job['id']}/download"
        got = await client.get(API + ready["download_url"], headers=j.h("owner"))
        assert got.status_code == 200
        book = load_workbook(io.BytesIO(got.content), read_only=True)
        header = next(book.worksheets[0].iter_rows(values_only=True))
        labels = {c["label"] for c in data[key]["columns"]}
        assert labels & {str(h) for h in header if h is not None}, key

    await assert_ai_off(j)
    j.done.add("step_12")


# ============================================================================ step 13: history


# Who did the work on each record: their actions are in its history.
HISTORY_ACTORS = {
    "quotation": "sales",
    "sales_order": "sales",
    "purchase_order": "operations",
    "shipment": "operations",
    "letter_of_credit": "operations",
    "customs_declaration": "operations",
    "bank_submission": "finance",
    "invoice": "finance",
    "advance_payment": "finance",
    "balance_payment": "finance",
}


@packs()
async def test_step_13_every_step_is_in_the_records_history_and_every_document_downloads(
    client: httpx.AsyncClient, journey: Journey, renderer: PdfRenderer
) -> None:
    """Every step is visible in the record's history, and every document can be downloaded."""
    j = journey
    j.needs("step_11")
    api = Api(client, j)
    sid = j.ids["shipment"]
    # The incentive claims (step 11) are finance's work too.
    actors = HISTORY_ACTORS | {f"incentive_{i.programme}": "finance" for i in j.case.incentives}

    # ---- each record's history: who did what, nothing done by AI
    for name, (subject_type, subject_id) in sorted(j.records.items()):
        history = await api.get("/audit", subject_type=subject_type, subject_id=subject_id,
                                limit=200)  # fmt: skip
        entries = history["items"]
        assert entries, name
        assert all(e["actor_type"] != "ai" and e["ai_run_id"] is None for e in entries), name
        if name in actors:
            did = {e["actor_id"] for e in entries}
            assert j.ids[f"user_{actors[name]}"] in did, name

    # ---- the shipment's own timeline and status history tell the story end to end
    timeline = await api.get(f"{SHIP}/{sid}/timeline", limit=200)
    types = {i["type"] for i in timeline["items"]}
    assert {
        "shipment.packing_list_finalized",
        "shipment.vgm_declared",
        "shipment.transport_document_issued",
    } <= types, types
    moved = {
        (c["track"], c["to_state"]) for c in (await api.get(f"{SHIP}/{sid}/track-changes"))["items"]
    }
    assert {("ops", "booked"), ("ops", "sailed"), ("regulatory", "complete")} <= moved
    assert ("shipment", "closed") in moved or (await api.get(f"{SHIP}/{sid}"))["status"] == "closed"

    # ---- every document made or received on the way downloads, as the file it is
    assert len(j.documents) >= 15
    for name, document_id in sorted(j.documents.items()):
        doc = await api.get(f"/documents/{document_id}")
        link = await api.get(f"/documents/{document_id}/download")
        got = await fetch(link["url"])
        assert got.status_code == 200, (name, got.status_code)
        assert got.content, name
        if doc["mime_type"] == "application/pdf":
            assert got.content.startswith(b"%PDF"), name
        assert doc["mime_type"] in ("application/pdf", "text/html"), (name, doc["mime_type"])
    received = {"buyer_po", "bl_draft", "bl"} | {d.code.lower() for d in j.case.supplier_documents}
    generated = [d for d in j.documents if d not in received]
    if isinstance(renderer, WeasyPrintRenderer):
        for name in generated:
            assert (await api.get(f"/documents/{j.documents[name]}"))["mime_type"] == (
                "application/pdf"
            ), name

    await assert_ai_off(j)
    j.done.add("step_13")


# A case's step marks name real steps, and `not_required` only where the step has that form and
# the case's facts say it has nothing to do (checked once every step is defined).
check_step_marks(CASES.values(), STEP_NEEDS, NOT_REQUIRED_STEPS)
