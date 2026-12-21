"""Approval, automation, outbox and stream endpoints without a database (dependency overrides):
request parsing, permission checks, and that they pass the right things to the services."""

from __future__ import annotations

import uuid
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from app.api.deps import (
    get_approval_service,
    get_automation_service,
    get_current_user,
    get_stream_service,
)
from app.clients.stream.fake import MemoryStreamBus
from app.core.approval_constants import ApprovalStatus, ApprovalTab, AutomationKey
from app.core.constants import Role
from app.core.exceptions import ConflictError
from app.core.permissions import permissions_for
from app.schemas.auth import CurrentUser
from app.services.stream_service import StreamService, StreamSettings


def user(role: Role) -> CurrentUser:
    return CurrentUser(
        user_id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        membership_id=uuid.uuid4(),
        role=role,
        email=f"{role.value}@example.test",
        permissions=permissions_for(role),
    )


class StubApprovals:
    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []

    async def list(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("list", kwargs))
        return {"items": [], "next_cursor": None, "counts": dict.fromkeys(ApprovalTab, 0)}

    async def approve(self, approval_id: uuid.UUID, body: Any, actor: CurrentUser) -> None:
        self.calls.append(("approve", (approval_id, body, actor)))
        raise ConflictError("Someone already decided this one.")

    async def reject(self, approval_id: uuid.UUID, body: Any, actor: CurrentUser) -> None:
        self.calls.append(("reject", (approval_id, body, actor)))
        raise ConflictError("Someone already decided this one.")

    async def undo(self, item_id: uuid.UUID, actor: CurrentUser) -> None:
        self.calls.append(("undo", (item_id, actor)))
        raise ConflictError("Too late to undo.")


class StubAutomations:
    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []

    async def list(self) -> list[Any]:
        return []

    async def put_policy(
        self, key: AutomationKey, body: Any, *, expected_version: int | None = None
    ) -> None:
        self.calls.append(("put", (key, body)))
        raise ConflictError("stub")


@pytest.fixture
def stubs(app: FastAPI) -> tuple[StubApprovals, StubAutomations]:
    approvals, automations = StubApprovals(), StubAutomations()
    app.dependency_overrides[get_approval_service] = lambda: approvals
    app.dependency_overrides[get_automation_service] = lambda: automations
    return approvals, automations


def as_role(app: FastAPI, role: Role) -> CurrentUser:
    current = user(role)
    app.dependency_overrides[get_current_user] = lambda: current
    return current


async def test_list_passes_filters(
    app: FastAPI, client: httpx.AsyncClient, stubs: tuple[StubApprovals, StubAutomations]
) -> None:
    as_role(app, Role.VIEWER)
    r = await client.get(
        "/api/v1/approvals",
        params={"status": "all", "automation": "follow_ups", "tab": "money", "limit": 5},
    )
    assert r.status_code == 200, r.text
    [(name, kwargs)] = stubs[0].calls
    assert name == "list"
    assert kwargs == {
        "status": None,
        "automation": AutomationKey.FOLLOW_UPS,
        "tab": ApprovalTab.MONEY,
        "cursor": None,
        "limit": 5,
    }
    await client.get("/api/v1/approvals")
    assert stubs[0].calls[-1][1]["status"] is ApprovalStatus.PENDING


@pytest.mark.parametrize(
    "params", [{"limit": 0}, {"limit": 201}, {"tab": "nope"}, {"automation": "nope"}]
)
async def test_list_validation(
    app: FastAPI,
    client: httpx.AsyncClient,
    stubs: tuple[StubApprovals, StubAutomations],
    params: dict[str, Any],
) -> None:
    as_role(app, Role.VIEWER)
    assert (await client.get("/api/v1/approvals", params=params)).status_code == 422


async def test_decisions_pass_the_deciding_member(
    app: FastAPI, client: httpx.AsyncClient, stubs: tuple[StubApprovals, StubAutomations]
) -> None:
    ops = as_role(app, Role.OPS)
    approval_id = uuid.uuid4()
    r = await client.post(f"/api/v1/approvals/{approval_id}/approve", json={"allow_similar": True})
    assert r.status_code == 409
    name, (got_id, body, actor) = stubs[0].calls[-1]
    assert (name, got_id, body.allow_similar, actor) == ("approve", approval_id, True, ops)
    r = await client.post(f"/api/v1/approvals/{approval_id}/reject", json={"reason": "no"})
    assert r.status_code == 409
    r = await client.post(f"/api/v1/outbox/{approval_id}/undo")
    assert r.status_code == 409
    assert [c[0] for c in stubs[0].calls] == ["approve", "reject", "undo"]


@pytest.mark.parametrize(
    ("method", "path", "json"),
    [
        ("post", "/api/v1/approvals/{id}/approve", {}),
        ("post", "/api/v1/approvals/{id}/reject", {"reason": "x"}),
        ("post", "/api/v1/outbox/{id}/undo", None),
        (
            "put",
            "/api/v1/automations/follow_ups/policy",
            {"action_type": "send_reminder", "recipient_class": "supplier", "level": "always_ask"},
        ),
    ],
)
async def test_viewers_cannot_write(
    app: FastAPI,
    client: httpx.AsyncClient,
    stubs: tuple[StubApprovals, StubAutomations],
    method: str,
    path: str,
    json: dict[str, Any] | None,
) -> None:
    as_role(app, Role.VIEWER)
    r = await client.request(method.upper(), path.format(id=uuid.uuid4()), json=json)
    assert r.status_code == 403
    assert stubs[0].calls == []
    assert stubs[1].calls == []


async def test_ops_cannot_manage_automations_but_owner_can(
    app: FastAPI, client: httpx.AsyncClient, stubs: tuple[StubApprovals, StubAutomations]
) -> None:
    body = {"action_type": "send_reminder", "recipient_class": "supplier", "level": "always_ask"}
    as_role(app, Role.OPS)
    assert (await client.put("/api/v1/automations/follow_ups/policy", json=body)).status_code == 403
    as_role(app, Role.OWNER)
    assert (await client.put("/api/v1/automations/follow_ups/policy", json=body)).status_code == 409
    assert stubs[1].calls[0][1][0] is AutomationKey.FOLLOW_UPS
    assert (await client.get("/api/v1/automations")).json() == []


async def test_stream_endpoint_streams_sse(app: FastAPI, client: httpx.AsyncClient) -> None:
    as_role(app, Role.VIEWER)
    service = StreamService(
        None,  # type: ignore[arg-type]
        MemoryStreamBus(),
        settings=StreamSettings(heartbeat_s=0.05, max_connection_s=0.2),
    )
    app.dependency_overrides[get_stream_service] = lambda: service
    r = await client.get("/api/v1/stream")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/event-stream")
    assert r.headers["x-accel-buffering"] == "no"
    assert r.text.startswith("retry: 3000")
    assert ": heartbeat" in r.text


async def test_stream_requires_auth(client: httpx.AsyncClient) -> None:
    assert (await client.get("/api/v1/stream")).status_code == 401
