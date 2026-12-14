"""Webhook endpoints, hermetic part: everything that is decided before the database is touched.

Replays, tenant routing and Clerk provisioning run against Postgres in
tests/integration/test_webhooks_api.py.
"""

from __future__ import annotations

import base64
import time
from collections.abc import Callable

import httpx
import pytest
from fastapi import FastAPI
from pydantic import SecretStr

from app.api.deps import get_queue
from app.clients.queue.fake import FakeTaskQueue
from app.core.config import get_settings
from app.core.webhook_signing import composio_key, sign, svix_key

COMPOSIO_SECRET = "composio-unit-secret"
CLERK_SECRET = "whsec_" + base64.b64encode(b"clerk-unit-secret-0123456789abcd").decode()
BODY = b'{"type":"composio.trigger.message","metadata":{"connected_account_id":"ca_x"},"data":{}}'


@pytest.fixture(autouse=True)
def secrets(monkeypatch: pytest.MonkeyPatch, app: FastAPI) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "composio_webhook_secret", SecretStr(COMPOSIO_SECRET))
    monkeypatch.setattr(settings, "auth_webhook_secret", SecretStr(CLERK_SECRET))
    app.dependency_overrides[get_queue] = lambda: FakeTaskQueue()


def composio_headers(
    body: bytes, *, at: int | None = None, secret: str = COMPOSIO_SECRET
) -> dict[str, str]:
    ts = str(at if at is not None else int(time.time()))
    sig = sign(composio_key(secret), "msg_1", ts, body)
    return {"webhook-id": "msg_1", "webhook-timestamp": ts, "webhook-signature": f"v1,{sig}"}


def svix_headers(
    body: bytes, *, at: int | None = None, secret: str = CLERK_SECRET
) -> dict[str, str]:
    ts = str(at if at is not None else int(time.time()))
    sig = sign(svix_key(secret), "msg_c1", ts, body)
    return {"svix-id": "msg_c1", "svix-timestamp": ts, "svix-signature": f"v1,{sig}"}


# Headers are built when the test runs, not at collection: a slow run could otherwise turn the
# "an hour ahead" case into a current, valid timestamp.
@pytest.mark.parametrize(
    "make_headers",
    [
        lambda: {},
        lambda: {"webhook-id": "msg_1", "webhook-timestamp": "1", "webhook-signature": "v1,abc"},
        lambda: composio_headers(BODY, secret="wrong-secret"),
        lambda: composio_headers(BODY, at=int(time.time()) - 3600),
        lambda: composio_headers(BODY, at=int(time.time()) + 3600),
        lambda: composio_headers(b"other body"),
    ],
    ids=["none", "fake-signature", "wrong-secret", "an-hour-old", "an-hour-ahead", "other-body"],
)
async def test_composio_rejects_unsigned_or_stale_requests(
    client: httpx.AsyncClient, make_headers: Callable[[], dict[str, str]]
) -> None:
    r = await client.post("/api/v1/webhooks/composio", content=BODY, headers=make_headers())
    assert r.status_code == 401
    assert r.headers["content-type"].startswith("application/problem+json")
    assert r.json()["type"].endswith("/unauthenticated")


async def test_composio_without_a_configured_secret_fails_closed(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "composio_webhook_secret", None)
    r = await client.post("/api/v1/webhooks/composio", content=BODY, headers=composio_headers(BODY))
    assert r.status_code == 401


async def test_composio_signed_garbage_is_a_400(client: httpx.AsyncClient) -> None:
    body = b"not json"
    r = await client.post("/api/v1/webhooks/composio", content=body, headers=composio_headers(body))
    assert r.status_code == 400
    body = b"[1, 2]"
    r = await client.post("/api/v1/webhooks/composio", content=body, headers=composio_headers(body))
    assert r.status_code == 400


@pytest.mark.parametrize(
    "make_headers",
    [
        lambda: {},
        lambda: svix_headers(
            BODY, secret="whsec_" + base64.b64encode(b"another-secret-0123456789abcdef").decode()
        ),
        lambda: svix_headers(BODY, at=int(time.time()) - 600),
        lambda: composio_headers(BODY),  # right shape, wrong header family
    ],
    ids=["none", "other-secret", "ten-minutes-old", "composio-headers"],
)
async def test_clerk_rejects_unsigned_or_stale_requests(
    client: httpx.AsyncClient, make_headers: Callable[[], dict[str, str]]
) -> None:
    r = await client.post("/api/v1/webhooks/clerk", content=BODY, headers=make_headers())
    assert r.status_code == 401


async def test_webhooks_need_no_bearer_token_but_inbox_does(client: httpx.AsyncClient) -> None:
    r = await client.get("/api/v1/inbox/threads")
    assert r.status_code == 401
