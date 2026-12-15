"""The public share page (#222, POR-01) without a database: which documents a link shows, the
order in which the token, secret and state are judged, the goods line and download names, the
token's secret kept out of problem bodies, logs and traces, and the routes' private headers,
problem codes and per-IP limit (a stub service stands in where a database would be needed)."""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta
from typing import Any

import httpx
import pytest
import structlog
from fastapi import FastAPI

from app.api import ratelimits
from app.api.deps.public_shares import get_public_share_service
from app.api.v1.endpoints.public_shares import (
    PRIVATE_HEADERS,
    redact_path,
    redact_token_in_logs,
)
from app.clients.ratelimit.fake import MemoryRateLimiter
from app.core import clock
from app.core.config import get_settings
from app.core.copy.public_shares import PUBLIC_SHARES
from app.core.exceptions import AppError, NotFoundError, PermissionDeniedError
from app.core.share_tokens import ShareSubjectType, generate
from app.main import OTEL_EXCLUDED_URLS
from app.models.share_link import ShareLink
from app.repositories.share_link import PublicDocumentRow
from app.services.public_share_service import (
    MAX_GOODS_LENGTH,
    ShareGoneError,
    check_state,
    download_name,
    goods_summary,
    redacted_token,
    visible_documents,
)

NOW = datetime(2026, 12, 12, 9, 0, tzinfo=UTC)
SHIPMENT = uuid.uuid4()
OTHER_SHIPMENT = uuid.uuid4()
API = "/api/v1/public/shares"


def doc(
    type_code: str = "BL",
    category: str = "transport",
    *,
    lineage: uuid.UUID | None = None,
    version: int = 1,
    final: bool = True,
    archived: bool = False,
    cost_bearing: bool = False,
    shipment_id: uuid.UUID | None = SHIPMENT,
    number: str | None = None,
) -> PublicDocumentRow:
    return PublicDocumentRow(
        id=uuid.uuid4(),
        lineage_id=lineage or uuid.uuid4(),
        version=version,
        shipment_id=shipment_id,
        type_code=type_code,
        category=category,
        doc_number=number,
        issued_on=date(2026, 12, 1),
        page_count=2,
        size_bytes=81234,
        final=final,
        archived=archived,
        cost_bearing=cost_bearing,
    )


def shown(
    candidates: list[PublicDocumentRow],
    *,
    subject: ShareSubjectType = ShareSubjectType.SHIPMENT,
    ids: list[uuid.UUID] | None = None,
    commercial: bool = False,
) -> list[PublicDocumentRow]:
    return visible_documents(
        subject_type=subject,
        shipment_id=SHIPMENT,
        document_ids=ids or [],
        show_commercial=commercial,
        candidates=candidates,
    )


# ---------------------------------------------------------------- documents (AC3, AC4)


def test_shipment_link_shows_latest_final_version_per_lineage() -> None:
    lineage = uuid.uuid4()
    v1 = doc(lineage=lineage, version=1)
    v2 = doc(lineage=lineage, version=2)
    v3_draft = doc(lineage=lineage, version=3, final=False)
    archived = doc("COO", "origin", archived=True)
    assert shown([v1, v3_draft, v2, archived]) == [v2]


def test_shipment_link_hides_commercial_internal_and_bank_documents() -> None:
    bl = doc("BL", "transport", number="BL-1")
    coo = doc("COO", "origin")
    ci = doc("CI", "commercial")
    ins = doc("INS", "insurance")
    lc = doc("LC", "financial")
    supplier_po = doc("SUPPLIER_PO", "transport", cost_bearing=True)
    other = doc("OTHER", "internal")
    bank = doc("BANK_STATEMENT", "financial")
    every = [bl, coo, ci, ins, lc, supplier_po, other, bank]
    assert {d.id for d in shown(every)} == {bl.id, coo.id}
    # With commercial values: commercial, insurance, financial and cost documents too, never an
    # internal document or a bank statement.
    assert {d.id for d in shown(every, commercial=True)} == {
        bl.id,
        coo.id,
        ci.id,
        ins.id,
        lc.id,
        supplier_po.id,
    }


def test_packing_list_is_shown_without_commercial_values() -> None:
    # The catalogue files the packing list under `commercial`; it carries no values (#222).
    pl = doc("PL", "commercial", number="PL-26-0418")
    pi = doc("PI", "commercial")
    assert shown([pl, pi]) == [pl]
    assert shown([pl], subject=ShareSubjectType.DOCUMENT_SET, ids=[pl.id]) == [pl]
    # Unless it shows supplier costs.
    costly = doc("PL", "commercial", cost_bearing=True)
    assert shown([costly]) == []


def test_document_set_shows_exactly_its_final_documents_in_order() -> None:
    bl = doc("BL", "transport")
    coo = doc("COO", "origin")
    other = doc("OTHER", "internal")  # chosen by a member: shown
    draft = doc("PHYTO", "regulatory", final=False)
    archived = doc("FUMIG", "regulatory", archived=True)
    ci = doc("CI", "commercial")
    elsewhere = doc("DO", "transport", shipment_id=OTHER_SHIPMENT)
    not_chosen = doc("AWB", "transport")
    ids = [coo.id, bl.id, other.id, draft.id, archived.id, ci.id, elsewhere.id, coo.id]
    candidates = [bl, coo, other, draft, archived, ci, elsewhere, not_chosen]
    subject = ShareSubjectType.DOCUMENT_SET
    assert shown(candidates, subject=subject, ids=ids) == [coo, bl, other]
    assert shown(candidates, subject=subject, ids=ids, commercial=True) == [coo, bl, other, ci]


def test_shipment_link_never_shows_another_shipments_documents() -> None:
    assert shown([doc(shipment_id=OTHER_SHIPMENT), doc(shipment_id=None)]) == []


# ---------------------------------------------------------------- states (AC2)


def link(**kw: Any) -> ShareLink:
    values: dict[str, Any] = {
        "revoked_at": None,
        "approved": True,
        "expires_at": NOW + timedelta(days=3),
        **kw,
    }
    return ShareLink(**values)


def test_states_after_the_secret_matched() -> None:
    check_state(link(), now=NOW)
    with pytest.raises(ShareGoneError) as revoked:
        check_state(link(revoked_at=NOW - timedelta(hours=1)), now=NOW)
    assert (revoked.value.http_status, revoked.value.details) == (410, {"code": "share_revoked"})
    with pytest.raises(ShareGoneError) as expired:
        check_state(link(expires_at=NOW), now=NOW)
    assert (expired.value.http_status, expired.value.details) == (410, {"code": "share_expired"})
    with pytest.raises(NotFoundError) as pending:
        check_state(link(approved=False), now=NOW)
    assert pending.value.details == {"code": "share_not_found"}
    # Revoked wins over expired.
    with pytest.raises(ShareGoneError) as both:
        check_state(link(revoked_at=NOW, expires_at=NOW - timedelta(days=1)), now=NOW)
    assert both.value.details == {"code": "share_revoked"}


# ---------------------------------------------------------------- helpers


def test_goods_summary() -> None:
    assert goods_summary(["Acetone  (synthetic)", "Acetone  (synthetic)", " ", "Toluene"]) == (
        "Acetone (synthetic); Toluene"
    )
    long = goods_summary(["x" * 400, "y" * 400])
    assert len(long) == MAX_GOODS_LENGTH
    assert long.endswith("…")


def test_download_name_from_type_and_number() -> None:
    doc_id = uuid.UUID("01937000-0000-7000-8000-0000000000aa")
    assert (
        download_name(
            type_code="PL", number="PL-26-0418", document_id=doc_id, mime_type="application/pdf"
        )
        == "PL-PL-26-0418.pdf"
    )
    # No number: the id's first characters; unsafe characters never reach the header.
    assert (
        download_name(type_code="BL", number=None, document_id=doc_id, mime_type="image/png")
        == f"BL-{doc_id.hex[:8]}.png"
    )
    odd = download_name(
        type_code="CI",
        number='../INV "7"; rm\r\n',
        document_id=doc_id,
        mime_type="application/x-unknown",
    )
    assert odd == "CI-..-INV-7-rm"
    assert all(c.isalnum() or c in "._-" for c in odd)
    long = download_name(
        type_code="CI", number="9" * 400, document_id=doc_id, mime_type="application/pdf"
    )
    assert len(long) <= 120
    assert long.endswith(".pdf")


def test_redacted_token_keeps_the_public_id_only() -> None:
    token = generate()
    secret = token.token.split(".", 1)[1]
    redacted = redacted_token(token.token)
    assert redacted == f"shl_{token.key_id}.***"
    assert secret not in redacted
    assert redacted_token("not-a-token") == "***"


async def test_log_path_never_carries_the_secret() -> None:
    token = generate().token
    secret = token.split(".", 1)[1]
    structlog.contextvars.clear_contextvars()
    structlog.contextvars.bind_contextvars(http_path=f"{API}/{token}/documents/x/download")
    try:
        await redact_token_in_logs()
        path = structlog.contextvars.get_contextvars()["http_path"]
    finally:
        structlog.contextvars.clear_contextvars()
    assert secret not in path
    assert path == f"{API}/{redacted_token(token)}/documents/x/download"


def test_redact_path() -> None:
    token = generate().token
    assert redact_path(f"{API}/{token}") == f"{API}/{redacted_token(token)}"
    assert redact_path(f"{API}/{token}/documents/d/download") == (
        f"{API}/{redacted_token(token)}/documents/d/download"
    )
    assert redact_path(f"{API}/garbage.secret") == f"{API}/***"
    assert redact_path("/api/v1/shipments/x") == "/api/v1/shipments/x"


def test_public_share_routes_have_no_trace_span() -> None:
    from opentelemetry.util.http import parse_excluded_urls

    excluded = parse_excluded_urls(OTEL_EXCLUDED_URLS)
    token = generate().token
    assert excluded.url_disabled(f"http://test{API}/{token}")
    assert excluded.url_disabled(f"http://test{API}/{token}/documents/d/download")
    assert excluded.url_disabled("http://test/api/v1/healthz")
    assert not excluded.url_disabled("http://test/api/v1/shipments")
    assert not excluded.url_disabled("http://test/api/v1/share-links")


# ---------------------------------------------------------------- the routes, no database


def assert_private(r: httpx.Response) -> None:
    for name, value in PRIVATE_HEADERS.items():
        assert r.headers[name] == value, (name, r.headers)


@pytest.mark.parametrize("token", ["nope", "shl_short.secret", "x" * 300])
async def test_malformed_token_is_404_with_private_headers(
    client: httpx.AsyncClient, token: str
) -> None:
    # No Authorization header; a malformed token never reaches the (closed) database.
    r = await client.get(f"{API}/{token}")
    assert r.status_code == 404, r.text
    assert r.json()["details"] == {"code": "share_not_found"}
    assert_private(r)
    d = await client.get(f"{API}/{token}/documents/{uuid.uuid4()}/download")
    assert d.status_code == 404, d.text
    assert d.json()["details"] == {"code": "share_not_found"}
    assert_private(d)


async def test_rate_limit_per_ip_before_the_token_is_read(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = get_settings()
    monkeypatch.setattr(
        ratelimits, "get_settings", lambda: real.model_copy(update={"http_rate_limits": True})
    )
    limiter = MemoryRateLimiter()
    app.dependency_overrides[ratelimits.get_request_rate_limiter] = lambda: limiter
    # Keep the burst within a single fixed minute, even on slow CI workers.
    with clock.frozen_at(NOW):
        for _ in range(ratelimits.PUBLIC_SHARE_REQUESTS_PER_MINUTE):
            assert (await client.get(f"{API}/nope")).status_code == 404
        r = await client.get(f"{API}/nope")
        assert r.status_code == 429, r.text
        assert r.headers["retry-after"]
        assert_private(r)
        # Downloads count towards the same limit.
        d = await client.get(f"{API}/nope/documents/{uuid.uuid4()}/download")
        assert d.status_code == 429
        clock.advance(timedelta(minutes=1))
        assert (await client.get(f"{API}/nope")).status_code == 404


def test_openapi_contract(app: FastAPI) -> None:
    spec = app.openapi()
    view = spec["paths"][f"{API}/{{token}}"]["get"]
    download = spec["paths"][f"{API}/{{token}}/documents/{{document_id}}/download"]["get"]
    assert view["operationId"] == "get_public_share"
    assert download["operationId"] == "download_public_share_document"
    for op in (view, download):
        assert op["tags"] == ["public"]
        assert op["x-screens"] == ["POR-01"]
        assert "security" not in op or op["security"] == []
        assert "401" not in op["responses"]
    schema = view["responses"]["200"]["content"]["application/json"]["schema"]
    assert schema == {"$ref": "#/components/schemas/PublicShareRead"}
    fields = spec["components"]["schemas"]["PublicShareRead"]["properties"]
    assert set(fields) == {"workspace", "link", "shipment", "documents"}


class StubService:
    """Raises what the real service would, and notes the log path it ran under."""

    def __init__(self, error: Exception) -> None:
        self.error = error
        self.log_paths: list[str] = []

    async def _fail(self) -> Any:
        self.log_paths.append(str(structlog.contextvars.get_contextvars().get("http_path")))
        raise self.error

    async def view(self, token: str) -> Any:
        return await self._fail()

    async def download(self, token: str, raw_document_id: str) -> Any:
        return await self._fail()


def coded(cls: type[AppError], key: str, code: str) -> AppError:
    return cls(PUBLIC_SHARES[key], details={"code": code})


# (what the service raises, the status, whether the view route can answer it too)
ERRORS = [
    (coded(NotFoundError, "not_found", "share_not_found"), 404, True),
    (coded(ShareGoneError, "revoked", "share_revoked"), 410, True),
    (coded(ShareGoneError, "expired", "share_expired"), 410, True),
    (coded(PermissionDeniedError, "download_not_allowed", "download_not_allowed"), 403, False),
    (coded(NotFoundError, "document_not_shared", "document_not_shared"), 404, False),
    (RuntimeError("boom"), 500, True),
]


@pytest.mark.parametrize(("error", "status", "on_view"), ERRORS)
async def test_error_bodies_and_logs_never_carry_the_secret(
    app: FastAPI, client: httpx.AsyncClient, error: Exception, status: int, on_view: bool
) -> None:
    stub = StubService(error)
    app.dependency_overrides[get_public_share_service] = lambda: stub
    token = generate().token
    secret = token.split(".", 1)[1]
    urls = [f"{API}/{token}/documents/{uuid.uuid4()}/download"]
    if on_view:
        urls.append(f"{API}/{token}")
    for url in urls:
        r = await client.get(url)
        assert r.status_code == status, r.text
        assert secret not in r.text
        assert_private(r)
        body = r.json()
        assert body["instance"].startswith(f"{API}/{redacted_token(token)}")
        if isinstance(error, NotFoundError | ShareGoneError | PermissionDeniedError):
            assert body["details"] == error.details
    assert len(stub.log_paths) == len(urls)
    for path in stub.log_paths:
        assert secret not in path
        assert path.startswith(f"{API}/{redacted_token(token)}")


async def test_rate_limited_body_never_carries_the_secret(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = get_settings()
    monkeypatch.setattr(
        ratelimits, "get_settings", lambda: real.model_copy(update={"http_rate_limits": True})
    )
    limiter = MemoryRateLimiter()
    app.dependency_overrides[ratelimits.get_request_rate_limiter] = lambda: limiter
    app.dependency_overrides[get_public_share_service] = lambda: StubService(
        NotFoundError("x", details={"code": "share_not_found"})
    )
    token = generate().token
    secret = token.split(".", 1)[1]
    # Keep the burst within a single fixed minute, even on slow CI workers.
    with clock.frozen_at(NOW):
        for _ in range(ratelimits.PUBLIC_SHARE_REQUESTS_PER_MINUTE):
            await client.get(f"{API}/{token}")
        r = await client.get(f"{API}/{token}")
        assert r.status_code == 429
        assert secret not in r.text
        assert_private(r)


def test_problem_codes_declared(app: FastAPI) -> None:
    spec = app.openapi()
    view = spec["paths"][f"{API}/{{token}}"]["get"]
    download = spec["paths"][f"{API}/{{token}}/documents/{{document_id}}/download"]["get"]

    def codes(op: dict[str, Any]) -> set[tuple[str, int]]:
        return {(e["code"], e["status"]) for e in op["x-problem-codes"]}

    assert codes(view) == {("share_not_found", 404)}
    assert codes(download) == {
        ("share_not_found", 404),
        ("download_not_allowed", 403),
        ("document_not_shared", 404),
    }
