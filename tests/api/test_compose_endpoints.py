"""Drafting, template and follow-up endpoints without a database (dependency overrides): request
parsing, permissions, response shapes and headers."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from app.api.deps import (
    get_compose_service,
    get_current_user,
    get_document_template_service,
    get_follow_up_service,
)
from app.core.compose_constants import ExportFormat
from app.core.constants import Role
from app.core.exceptions import ConflictError
from app.core.permissions import permissions_for
from app.schemas.auth import CurrentUser
from app.schemas.compose import GeneratedExport


def user(role: Role) -> CurrentUser:
    return CurrentUser(
        user_id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        membership_id=uuid.uuid4(),
        role=role,
        email=f"{role.value}@example.test",
        permissions=permissions_for(role),
    )


class StubCompose:
    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []

    async def generate(self, data: Any) -> Any:
        self.calls.append(("generate", data))
        raise ConflictError("Add the goods to the shipment first.")

    async def preview(self, data: Any) -> str:
        self.calls.append(("preview", data))
        return "<p>preview</p>"

    async def preview_pdf(self, data: Any) -> bytes:
        self.calls.append(("preview_pdf", data))
        return b"%PDF-draft"

    async def html(self, generated_id: uuid.UUID) -> str:
        return "<p>stored</p>"

    async def search(self, **kw: Any) -> dict[str, Any]:
        self.calls.append(("search", kw))
        return {"items": [], "next_cursor": None}

    async def export(self, generated_id: uuid.UUID, fmt: ExportFormat) -> GeneratedExport:
        return GeneratedExport(
            format=fmt, filename="CI-1.docx", media_type="application/x-test", data=b"DOCX"
        )


class StubTemplates:
    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []

    async def update(self, template_id: uuid.UUID, data: Any, *, expected_version: int) -> Any:
        self.calls.append(("update", expected_version))
        raise ConflictError("stub")

    async def delete(self, template_id: uuid.UUID, *, expected_version: int) -> None:
        self.calls.append(("delete", expected_version))

    @staticmethod
    def builtins() -> list[Any]:
        return []


class StubFollowUps:
    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []

    async def search(self, **kw: Any) -> dict[str, Any]:
        self.calls.append(("search", kw))
        return {"items": [], "next_cursor": None}

    async def stop(
        self, follow_up_id: uuid.UUID, data: Any, *, expected_version: int | None
    ) -> Any:
        self.calls.append(("stop", (data.reason, expected_version)))
        raise ConflictError("This follow-up is already stopped.")


@pytest.fixture
def stubs(app: FastAPI) -> Iterator[tuple[StubCompose, StubTemplates, StubFollowUps]]:
    compose, templates, follow_ups = StubCompose(), StubTemplates(), StubFollowUps()
    app.dependency_overrides[get_compose_service] = lambda: compose
    app.dependency_overrides[get_document_template_service] = lambda: templates
    app.dependency_overrides[get_follow_up_service] = lambda: follow_ups
    yield compose, templates, follow_ups
    app.dependency_overrides.clear()


def as_role(app: FastAPI, role: Role) -> None:
    app.dependency_overrides[get_current_user] = lambda: user(role)


async def test_generate_validates_and_passes_the_request(
    app: FastAPI, client: httpx.AsyncClient, stubs: tuple[StubCompose, Any, Any]
) -> None:
    compose = stubs[0]
    as_role(app, Role.OPS)
    sid = str(uuid.uuid4())
    r = await client.post("/api/v1/documents/generate", json={"type": "CI", "shipment_id": sid})
    assert r.status_code == 409
    assert r.headers["content-type"].startswith("application/problem+json")
    [(name, data)] = compose.calls
    assert (name, str(data.shipment_id), data.ai_assist) == ("generate", sid, False)
    bad = await client.post(
        "/api/v1/documents/generate",
        json={"type": "CI", "shipment_id": sid, "sales_order_id": sid},
    )
    assert bad.status_code == 422
    unknown = await client.post(
        "/api/v1/documents/generate", json={"type": "CI", "shipment_id": sid, "extra": 1}
    )
    assert unknown.status_code == 422


@pytest.mark.parametrize(
    ("role", "code"), [(Role.VIEWER, 403), (Role.FINANCE, 403), (Role.OPS, 409), (Role.ADMIN, 409)]
)
async def test_generate_needs_documents_write(
    app: FastAPI, client: httpx.AsyncClient, stubs: Any, role: Role, code: int
) -> None:
    as_role(app, role)
    r = await client.post(
        "/api/v1/documents/generate", json={"type": "PI", "sales_order_id": str(uuid.uuid4())}
    )
    assert r.status_code == code


async def test_draft_pdf_content_negotiation(
    app: FastAPI, client: httpx.AsyncClient, stubs: Any
) -> None:
    as_role(app, Role.VIEWER)
    response = await client.post(
        "/api/v1/documents/generate/preview",
        headers={"Accept": "application/pdf"},
        json={"type": "QUOTATION", "quotation_id": str(uuid.uuid4())},
    )
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/pdf"
    assert response.headers["content-disposition"].startswith("attachment")
    assert "no-store" in response.headers["cache-control"]
    assert response.content == b"%PDF-draft"


async def test_html_responses_carry_a_strict_policy(
    app: FastAPI, client: httpx.AsyncClient, stubs: Any
) -> None:
    as_role(app, Role.VIEWER)
    r = await client.post(
        "/api/v1/documents/generate/preview",
        json={"type": "PL", "shipment_id": str(uuid.uuid4())},
    )
    assert r.status_code == 200
    assert r.text == "<p>preview</p>"
    assert r.headers["content-security-policy"].startswith("default-src 'none'")
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["cache-control"] == "no-store"
    r = await client.get(f"/api/v1/generated-documents/{uuid.uuid4()}/html")
    assert r.text == "<p>stored</p>"


async def test_exports_download_as_attachments(
    app: FastAPI, client: httpx.AsyncClient, stubs: Any
) -> None:
    as_role(app, Role.VIEWER)
    r = await client.get(f"/api/v1/generated-documents/{uuid.uuid4()}/export?format=docx")
    assert r.status_code == 200
    assert r.content == b"DOCX"
    assert r.headers["content-disposition"] == 'attachment; filename="CI-1.docx"'
    bad = await client.get(f"/api/v1/generated-documents/{uuid.uuid4()}/export?format=pdf")
    assert bad.status_code == 422


async def test_listing_filters(
    app: FastAPI, client: httpx.AsyncClient, stubs: tuple[StubCompose, Any, StubFollowUps]
) -> None:
    as_role(app, Role.VIEWER)
    sid = uuid.uuid4()
    r = await client.get(f"/api/v1/generated-documents?shipment_id={sid}&type=PL&limit=5")
    assert r.status_code == 200
    assert stubs[0].calls[-1][1]["shipment_id"] == sid
    r = await client.get("/api/v1/follow-ups?status=snoozed&status=open&kind=cutoff")
    assert r.status_code == 200
    kw = stubs[2].calls[-1][1]
    assert [s.value for s in kw["statuses"]] == ["snoozed", "open"]
    r = await client.get("/api/v1/follow-ups")
    assert sorted(s.value for s in stubs[2].calls[-1][1]["statuses"]) == ["open", "snoozed"]
    assert (await client.get("/api/v1/follow-ups?limit=0")).status_code == 422


@pytest.mark.parametrize("role", [Role.OPS, Role.FINANCE, Role.VIEWER])
async def test_templates_are_admin_only(
    app: FastAPI, client: httpx.AsyncClient, stubs: Any, role: Role
) -> None:
    as_role(app, role)
    assert (await client.get("/api/v1/document-templates/builtin")).status_code == 403


async def test_template_writes_need_if_match(
    app: FastAPI, client: httpx.AsyncClient, stubs: tuple[Any, StubTemplates, Any]
) -> None:
    as_role(app, Role.ADMIN)
    url = f"/api/v1/document-templates/{uuid.uuid4()}"
    assert (await client.patch(url, json={"name": "x"})).status_code == 428
    assert (
        await client.patch(url, json={"name": "x"}, headers={"If-Match": "nope"})
    ).status_code == 412
    r = await client.patch(url, json={"name": "x"}, headers={"If-Match": 'W/"4"'})
    assert r.status_code == 409
    assert (await client.delete(url, headers={"If-Match": '"5"'})).status_code == 204
    assert stubs[1].calls == [("update", 4), ("delete", 5)]
    bad = await client.post("/api/v1/document-templates", json={"document_type_code": "CI"})
    assert bad.status_code == 422


async def test_follow_up_writes(
    app: FastAPI, client: httpx.AsyncClient, stubs: tuple[Any, Any, StubFollowUps]
) -> None:
    as_role(app, Role.VIEWER)
    url = f"/api/v1/follow-ups/{uuid.uuid4()}"
    assert (await client.post(f"{url}/stop", json={"reason": "x"})).status_code == 403
    as_role(app, Role.OPS)
    assert (await client.post(f"{url}/stop", json={"reason": ""})).status_code == 422
    assert (await client.post(f"{url}/snooze", json={})).status_code == 422
    r = await client.post(f"{url}/stop", json={"reason": "done"}, headers={"If-Match": 'W/"3"'})
    assert r.status_code == 409
    r = await client.post(f"{url}/stop", json={"reason": "done"})
    assert stubs[2].calls == [("stop", ("done", 3)), ("stop", ("done", None))]
