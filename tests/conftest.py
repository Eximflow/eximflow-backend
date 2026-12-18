"""Shared test fixtures — the default suite is hermetic: no Docker, database, Redis or network.

Strategy:
- Env is pinned BEFORE any app import (app.main builds the app at import): fake storage/vectors/
  auth, and Postgres/Redis DSNs that point at a closed port, so a developer's .env can never make a
  unit test reach a real service.
- App: the real `create_app()`; requests go through httpx.ASGITransport, which does NOT run the
  lifespan. Services are swapped with `app.dependency_overrides`.
- Docker-backed tests live in tests/integration/ (testcontainers) and are skipped without Docker
  unless EXIMFLOW_REQUIRE_DOCKER=1 (CI).
"""

from __future__ import annotations

import os
import re
import uuid
from collections.abc import AsyncIterator
from pathlib import Path

os.environ.update(
    {
        "APP_ENV": "test",
        "CELL_ID": "test-1",
        "STORAGE_PROVIDER": "fake",
        "VECTOR_PROVIDER": "fake",
        "AUTH_PROVIDER": "fake",
        "POSTGRES_DSN": "postgresql+asyncpg://eximflow_app:x@127.0.0.1:1/eximflow",
        "POSTGRES_MIGRATE_DSN": "postgresql+asyncpg://eximflow_owner:x@127.0.0.1:1/eximflow",
        "REDIS_URL": "redis://127.0.0.1:1/0",
        "CELERY_BROKER_URL": "redis://127.0.0.1:1/1",
        "OTEL_EXPORTER_OTLP_ENDPOINT": "",
        "READINESS_TIMEOUT_S": "1",
        "EMBEDDING_PROVIDER": "fake",
        "STREAM_PROVIDER": "memory",
        "RATE_LIMITER": "memory",
        # Request limits (ADR 0066) have their own tests; the suite sends far more from one client.
        "HTTP_RATE_LIMITS": "false",
        "MESSAGING_PROVIDER": "fake",
        "PDF_RENDERER": "html",
    }
)

import httpx
import pytest
from fastapi import FastAPI

from app.api.deps import get_ai_feature_service
from app.core.constants import ActorType
from app.core.tenancy import TenantContext
from app.main import create_app
from tests import sharding
from tests.ai_switches import StubFeatures


@pytest.fixture
def tenant_a() -> TenantContext:
    return TenantContext(tenant_id=uuid.uuid4(), actor_type=ActorType.HUMAN, actor_id=uuid.uuid4())


@pytest.fixture
def tenant_b() -> TenantContext:
    return TenantContext(tenant_id=uuid.uuid4(), actor_type=ActorType.HUMAN, actor_id=uuid.uuid4())


@pytest.fixture
def app() -> FastAPI:
    application = create_app()
    # Hermetic: every AI feature on without reading the database; tests of the switches
    # override this (tests/ai_switches.py). The integration `app` fixture uses the real ones.
    application.dependency_overrides[get_ai_feature_service] = lambda: StubFeatures()
    return application


@pytest.fixture
async def client(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


_DURATIONS_OUT = os.environ.get("PYTEST_DURATIONS_OUT")


# --- CI sharding: PYTEST_SHARD_TOTAL=N PYTEST_SHARD_INDEX=k runs only the test files packed onto
# shard k (whole files, so module fixtures stay together; packing by measured duration in
# tests/sharding.py). Unset = run everything.
# The variables are removed once read: tests that run pytest in a subprocess must see all their tests.
def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    total = int(os.environ.pop("PYTEST_SHARD_TOTAL", "1"))
    index = int(os.environ.pop("PYTEST_SHARD_INDEX", "0"))
    if total <= 1:
        return
    shard_of = sharding.assign_shards(
        (item.nodeid.split("::", 1)[0] for item in items), sharding.load_durations(), total
    )
    keep: list[pytest.Item] = []
    drop: list[pytest.Item] = []
    for item in items:
        (keep if shard_of[item.nodeid.split("::", 1)[0]] == index else drop).append(item)
    if drop:
        config.hook.pytest_deselected(items=drop)
        items[:] = keep


# pytest-xdist needs every worker to collect the same test ids, and a test id shows its parameter
# values: a random UUID built at import (`ID = uuid.uuid4()` in a parametrised path) differs per
# worker. Such ids show `<uuid>` instead; the values the tests receive are unchanged.
_UUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")


def pytest_make_parametrize_id(config: pytest.Config, val: object, argname: str) -> str | None:
    if isinstance(val, uuid.UUID):
        return "<uuid>"
    text = val.decode("ascii", "replace") if isinstance(val, bytes) else val
    if isinstance(text, str) and _UUID.search(text):
        return _UUID.sub("<uuid>", text)
    return None


# PYTEST_DURATIONS_OUT=path records seconds per test file (setup+call+teardown) for refreshing
# tests/shard_durations.json (the test-durations workflow).
def pytest_runtest_logreport(report: pytest.TestReport) -> None:
    if _DURATIONS_OUT:
        sharding.record_file_duration(report.nodeid, report.duration)


# Under pytest-xdist the controller receives every worker's reports and writes the file once.
def pytest_sessionfinish(session: pytest.Session) -> None:
    if _DURATIONS_OUT and not hasattr(session.config, "workerinput"):
        sharding.write_durations(Path(_DURATIONS_OUT))


# `-n 4 --dist loadfile` (CI): whole files per worker, heaviest first, the acceptance journey
# split by country case (tests/sharding.py). Each worker is its own pytest session: the
# integration stack (containers, migrated database) is per worker.
@pytest.hookimpl(optionalhook=True)
def pytest_xdist_make_scheduler(config: pytest.Config, log: object) -> object | None:
    if config.getvalue("dist") != "loadfile":
        return None
    return sharding.xdist_scheduler(config, log)


@pytest.fixture
def whatsapp_feature_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    """Exercise the paused provider contract with fakes. Release tests use the default hold."""
    from app.core import channel_hold

    monkeypatch.setattr(channel_hold, "WHATSAPP_ENABLED", True)
