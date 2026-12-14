"""Real dependencies in containers. Skipped without Docker unless EXIMFLOW_REQUIRE_DOCKER=1 (CI)."""

from __future__ import annotations

import asyncio
import os
import sys
import time
import uuid
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# The Ryuk reaper container fails to start on Docker Desktop for macOS (it can't mount the per-user
# socket). Every container here is stopped by its context manager, so the reaper isn't needed.
os.environ.setdefault("TESTCONTAINERS_RYUK_DISABLED", "true")

import httpx
import pytest
from alembic import command
from alembic.config import Config
from fastapi import FastAPI
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from testcontainers.core.container import DockerContainer
from testcontainers.postgres import PostgresContainer
from testcontainers.redis import RedisContainer

from app.api.deps import get_session_factory
from app.core.config import Settings
from app.core.constants import AppEnv, Role
from app.db.session import create_engine
from app.main import create_app
from app.repositories.reference import UpsertResult
from app.schemas.auth import TenantProvision
from app.seed.reference import load_reference
from app.services.provisioning_service import ProvisioningService
from tests.synthetic_tag import synthetic_tag

ROOT = Path(__file__).resolve().parents[2]
PG_IMAGE = "postgres:16.16-alpine"
REDIS_IMAGE = "redis:7.4.12-alpine"
QDRANT_IMAGE = "qdrant/qdrant:v1.20.2"
RUSTFS_IMAGE = "rustfs/rustfs:1.0.7"


def _docker_available() -> bool:
    try:
        import docker

        docker.from_env(timeout=5).ping()
    except Exception:  # noqa: BLE001 - any failure means "no Docker"
        return False
    return True


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    here = Path(__file__).parent
    integration = [i for i in items if Path(str(i.fspath)).is_relative_to(here)]
    for item in integration:
        item.add_marker(pytest.mark.integration)
    if integration and not _docker_available():
        if os.environ.get("EXIMFLOW_REQUIRE_DOCKER") == "1":
            raise pytest.UsageError(
                "Docker is required (EXIMFLOW_REQUIRE_DOCKER=1) but unreachable"
            )
        skip = pytest.mark.skip(reason="Docker daemon unreachable")
        for item in integration:
            item.add_marker(skip)


def _wait_http(url: str, timeout_s: float = 60) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            httpx.get(url, timeout=2)
        except httpx.HTTPError:
            time.sleep(0.5)
            continue
        return
    raise TimeoutError(f"{url} did not answer within {timeout_s}s")


def _dsn(container_url: str, user: str, password: str) -> SecretStr:
    # testcontainers returns a psycopg-style superuser URL; rebuild it per role for asyncpg.
    host_port_db = container_url.split("@", 1)[1]
    return SecretStr(f"postgresql+asyncpg://{user}:{password}@{host_port_db}")


def _apply_roles(pg: PostgresContainer) -> None:
    sql = (ROOT / "infra/postgres/init.sql").read_text()
    # psql meta-commands (\connect) don't apply: we're already in the eximflow database.
    statements = "\n".join(
        line for line in sql.splitlines() if not line.lstrip().startswith(("\\", "--"))
    )
    cmd = ["psql", "-v", "ON_ERROR_STOP=1", "-U", "postgres", "-d", "eximflow", "-c", statements]
    exit_code, output = pg.exec(cmd)
    if exit_code != 0:
        raise RuntimeError(output.decode())


def _pg_container() -> PostgresContainer:
    """Postgres for tests only, without durability (PostgreSQL docs, "Non-Durable Settings"): no
    fsync, no synchronous commit, no full-page writes, the data directory in memory. A crash loses
    the container, which is thrown away anyway. Never in docker-compose.yml, infra/ or deploy/."""
    return (
        PostgresContainer(PG_IMAGE, username="postgres", password="postgres", dbname="eximflow")
        .with_command("postgres -c fsync=off -c synchronous_commit=off -c full_page_writes=off")
        .with_tmpfs_mount("/var/lib/postgresql/data")
    )


@dataclass
class StackTiming:
    """How this worker's integration stack started (seconds), printed once per worker.
    `upgrades`: every `alembic.command.upgrade` call in this worker's session, by target database
    (counted by `_count_upgrades`, whoever calls it). `template_marker`: the comment written on the
    template's `public` schema; a clone carries it (pg_description is per database, copied)."""

    containers: float = 0.0
    migrate: float = 0.0
    clone: float = 0.0
    upgrades: Counter[str] = field(default_factory=Counter)
    template_marker: str = ""

    def line(self) -> str:
        total = self.containers + self.migrate + self.clone
        return (
            f"stack ready in {total:.1f}s (containers {self.containers:.1f}, "
            f"migrate {self.migrate:.1f}, clone {self.clone:.1f})"
        )


STACK_TIMING = StackTiming()


@pytest.fixture(scope="session")
def stack_timing(stack_settings: Settings) -> StackTiming:
    return STACK_TIMING


def _report(config: pytest.Config, line: str) -> None:
    """One line in the job log, past pytest's output capture (and from an xdist worker, whose
    stderr is the controller's)."""
    worker = getattr(config, "workerinput", {}).get("workerid", "main")
    capture = config.pluginmanager.getplugin("capturemanager")
    if capture is None:
        sys.stderr.write(f"[{worker}] {line}\n")
        sys.stderr.flush()
        return
    with capture.global_and_fixture_disabled():
        sys.stderr.write(f"[{worker}] {line}\n")
        sys.stderr.flush()


# ------------------------------------------------------- one migration per container: a template
#
# `alembic upgrade head` runs once per Postgres container, into TEMPLATE_DB. The worker's database
# and every `private_stack` database are copies of it (PostgreSQL docs, "Template Databases"):
# the same schema, roles' grants and `alembic_version`, made in well under a second. Reference
# data is loaded into each copy as before (the template has none). tests/integration/
# test_migrations.py still runs the real chain, on an empty database of its own.

TEMPLATE_DB = "eximflow_tmpl"


def _prepare_database(dsn: SecretStr, name: str) -> None:
    """A new, empty database prepared like infra/postgres/init.sql (the roles are cluster-wide)."""
    asyncio.run(_superuser(dsn, "postgres", f"CREATE DATABASE {name} OWNER eximflow_owner"))
    asyncio.run(
        _superuser(
            dsn,
            name,
            "ALTER SCHEMA public OWNER TO eximflow_owner",
            "GRANT USAGE ON SCHEMA public TO eximflow_app",
            "REVOKE CREATE ON SCHEMA public FROM PUBLIC",
        )
    )


def _upgrade_target(config: Config) -> str:
    dsn = config.attributes.get("dsn")
    url = dsn.get_secret_value() if isinstance(dsn, SecretStr) else str(dsn or "")
    return url.rsplit("/", 1)[-1].split("?", 1)[0]


@contextmanager
def _count_upgrades() -> Iterator[None]:
    """For the session: every `alembic.command.upgrade` (the conftest's and any test's) is counted
    in STACK_TIMING.upgrades by target database, so a second migration can't go unnoticed."""
    real = command.upgrade

    def counting(config: Config, revision: str, *args: Any, **kwargs: Any) -> None:
        STACK_TIMING.upgrades[_upgrade_target(config)] += 1
        real(config, revision, *args, **kwargs)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(command, "upgrade", counting)
        yield


def _migrate(dsn: SecretStr, name: str) -> None:
    """`alembic upgrade head` as the schema owner on database `name`. Runs its own event loop
    (alembic/env.py), so call it off any running one."""
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.attributes["dsn"] = SecretStr(
        _db_dsn(dsn, user="eximflow_owner", password="eximflow_owner", database=name)
    )
    command.upgrade(cfg, "head")


def _build_template(dsn: SecretStr) -> None:
    """Migrate TEMPLATE_DB to head, mark its `public` schema with a unique comment (copied into
    every clone, so a test can tell a clone from a database migrated on its own), and make it a
    template. env.py disposes its engine, so no session is left on it (CREATE DATABASE …
    TEMPLATE refuses while one is)."""
    _prepare_database(dsn, TEMPLATE_DB)
    _migrate(dsn, TEMPLATE_DB)
    STACK_TIMING.template_marker = f"cloned from {TEMPLATE_DB} {uuid.uuid4().hex}"
    asyncio.run(
        _superuser(
            dsn,
            TEMPLATE_DB,
            f"COMMENT ON SCHEMA public IS '{STACK_TIMING.template_marker}'",
        )
    )
    asyncio.run(_superuser(dsn, "postgres", f"ALTER DATABASE {TEMPLATE_DB} IS_TEMPLATE true"))


def _clone_statement(name: str) -> str:
    return f"CREATE DATABASE {name} TEMPLATE {TEMPLATE_DB} OWNER eximflow_owner"


def _with_database(settings: Settings, name: str) -> Settings:
    """`settings` pointed at database `name` on the same server, for both roles."""
    dsn = settings.postgres_migrate_dsn
    return settings.model_copy(
        update={
            "postgres_dsn": SecretStr(
                _db_dsn(dsn, user="eximflow_app", password="eximflow_app", database=name)
            ),
            "postgres_migrate_dsn": SecretStr(
                _db_dsn(dsn, user="eximflow_owner", password="eximflow_owner", database=name)
            ),
        }
    )


@pytest.fixture(scope="session")
def stack_settings(request: pytest.FixtureRequest) -> Iterator[Settings]:
    started = time.monotonic()
    with (
        _count_upgrades(),
        _pg_container() as pg,
        RedisContainer(REDIS_IMAGE) as redis,
        DockerContainer(QDRANT_IMAGE).with_exposed_ports(6333) as qdrant,
        DockerContainer(RUSTFS_IMAGE).with_exposed_ports(9000) as rustfs,
    ):
        _apply_roles(pg)
        pg_url = pg.get_connection_url()
        qdrant_url = f"http://{qdrant.get_container_host_ip()}:{qdrant.get_exposed_port(6333)}"
        s3_url = f"http://{rustfs.get_container_host_ip()}:{rustfs.get_exposed_port(9000)}"
        redis_url = f"redis://{redis.get_container_host_ip()}:{redis.get_exposed_port(6379)}/0"
        _wait_http(f"{qdrant_url}/readyz")
        _wait_http(s3_url)

        server = Settings(
            _env_file=None,  # type: ignore[call-arg]
            app_env=AppEnv.TEST,
            cell_id="it-1",
            postgres_dsn=_dsn(pg_url, "eximflow_app", "eximflow_app"),
            postgres_migrate_dsn=_dsn(pg_url, "eximflow_owner", "eximflow_owner"),
            db_pool_size=1,
            db_max_overflow=0,
            redis_url=SecretStr(redis_url),
            celery_broker_url=SecretStr(redis_url),
            vector_provider="qdrant",
            qdrant_url=qdrant_url,
            storage_provider="s3",
            s3_endpoint_url=s3_url,
            s3_bucket="eximflow-it",
        )
        dsn = server.postgres_migrate_dsn
        STACK_TIMING.containers = time.monotonic() - started

        migrating = time.monotonic()
        _build_template(dsn)
        STACK_TIMING.migrate = time.monotonic() - migrating

        cloning = time.monotonic()
        worker_db = "eximflow_worker"
        asyncio.run(_superuser(dsn, "postgres", _clone_statement(worker_db)))
        STACK_TIMING.clone = time.monotonic() - cloning

        _report(request.config, STACK_TIMING.line())
        yield _with_database(server, worker_db)


@pytest.fixture(scope="session")
async def app_engine(stack_settings: Settings) -> AsyncIterator[AsyncEngine]:
    engine = create_engine(stack_settings)
    yield engine
    await engine.dispose()


@pytest.fixture(scope="session")
async def owner_engine(stack_settings: Settings) -> AsyncIterator[AsyncEngine]:
    engine = create_engine(stack_settings, migrate=True)
    yield engine
    await engine.dispose()


@pytest.fixture(scope="session")
def owner_sessions(owner_engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(owner_engine, expire_on_commit=False, autoflush=False)


@pytest.fixture(scope="session")
async def first_load(
    owner_sessions: async_sessionmaker[AsyncSession],
) -> dict[str, UpsertResult]:
    """The report of the very first reference-data load into the empty tables."""
    async with owner_sessions() as s, s.begin():
        return await load_reference(s)


@pytest.fixture(scope="session", autouse=True)
async def reference_data(first_load: dict[str, UpsertResult]) -> None:
    """Every integration test runs with the reference data loaded: shipments check POL/POD
    against `ports` (ADR 0041)."""


@pytest.fixture(scope="session")
def app_sessions(app_engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(app_engine, expire_on_commit=False, autoflush=False)


# ---------------------------------------------------------------- API wired to the test database


@pytest.fixture(scope="session")
async def api_engine(stack_settings: Settings) -> AsyncIterator[AsyncEngine]:
    # A real pool: requests open several short transactions (auth, then the tenant session).
    engine = create_engine(stack_settings.model_copy(update={"db_pool_size": 10}))
    yield engine
    await engine.dispose()


@pytest.fixture(scope="session")
def api_sessions(api_engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(api_engine, expire_on_commit=False, autoflush=False)


@pytest.fixture
def app(api_sessions: async_sessionmaker[AsyncSession]) -> FastAPI:
    """Overrides the hermetic `app` fixture: same app, sessions on the container database."""
    application = create_app()
    application.dependency_overrides[get_session_factory] = lambda: api_sessions
    return application


@dataclass(frozen=True)
class Workspace:
    tenant_id: uuid.UUID
    owner_id: uuid.UUID
    org: str
    owner_subject: str
    sessions: async_sessionmaker[AsyncSession]

    def headers(self, subject: str | None = None) -> dict[str, str]:
        return {"Authorization": f"Bearer fake:{self.org}:{subject or self.owner_subject}"}

    async def add_member(self, role: Role, *, name: str | None = None) -> dict[str, str]:
        """Add a member with `role`; returns their auth headers."""
        subject = f"user_{uuid.uuid4().hex[:12]}"
        await ProvisioningService(self.sessions).add_member(
            self.tenant_id,
            email=f"{subject}@example.test",
            full_name=name or f"{role.value.title()} Member",
            role=role,
            auth_provider="fake",
            auth_subject=subject,
        )
        return self.headers(subject)


WorkspaceFactory = Callable[..., Awaitable[Workspace]]


async def provision_workspace(
    sessions: async_sessionmaker[AsyncSession],
    *,
    country: str = "IN",
    currency: str = "INR",
    fiscal_year_start_month: int = 4,
    early_access: bool = False,
) -> Workspace:
    """A new synthetic workspace (tenant + owner) on the database behind `sessions`. Not on the
    Early access plan (no AI credits) unless `early_access` (#707)."""
    tag = synthetic_tag()
    org, subject = f"org_{tag}", f"user_{tag}"
    tenant_id, owner_id = await ProvisioningService(sessions).provision(
        TenantProvision(
            name=f"Synthetic Exports {tag}",
            slug=f"synthetic-{tag}",
            country=country,
            base_currency=currency,
            external_org_id=org,
            owner_email=f"owner-{tag}@example.test",
            owner_name="Synthetic Owner",
            owner_auth_provider="fake",
            owner_auth_subject=subject,
        ),
        fiscal_year_start_month=fiscal_year_start_month,
        early_access=early_access,
    )
    return Workspace(tenant_id, owner_id, org, subject, sessions)


@pytest.fixture
def make_workspace(api_sessions: async_sessionmaker[AsyncSession]) -> WorkspaceFactory:
    async def _make(
        *, country: str = "IN", currency: str = "INR", fiscal_year_start_month: int = 4
    ) -> Workspace:
        return await provision_workspace(
            api_sessions,
            country=country,
            currency=currency,
            fiscal_year_start_month=fiscal_year_start_month,
        )

    return _make


@pytest.fixture
async def ws(make_workspace: WorkspaceFactory) -> Workspace:
    return await make_workspace()


@pytest.fixture
async def other_ws(make_workspace: WorkspaceFactory) -> Workspace:
    return await make_workspace(country="DE", currency="EUR", fiscal_year_start_month=1)


# ------------------------------------------------- a private database for schema round trips
#
# A downgrade on the shared test database drops every table and column the later migrations
# created, so the upgrade back brings them back empty: reference data (e.g. `ports.time_zone`,
# PR #704) and every row other tests made are gone for the tests that run after it on the same
# worker. Tests that downgrade from head run on a database of their own instead.


def _db_dsn(dsn: SecretStr, *, user: str, password: str, database: str) -> str:
    host = dsn.get_secret_value().split("@", 1)[1].rsplit("/", 1)[0]
    return f"postgresql+asyncpg://{user}:{password}@{host}/{database}"


async def _superuser(dsn: SecretStr, database: str, *statements: str) -> None:
    engine = create_async_engine(
        _db_dsn(dsn, user="postgres", password="postgres", database=database),
        isolation_level="AUTOCOMMIT",
    )
    try:
        async with engine.connect() as conn:
            for statement in statements:
                await conn.execute(text(statement))
    finally:
        await engine.dispose()


@dataclass(frozen=True)
class PrivateStack:
    """The worker's containers with a database of the module's own: a copy of TEMPLATE_DB (migrated
    to head, prepared like infra/postgres/init.sql; the roles are cluster-wide), reference data
    loaded."""

    settings: Settings
    owner_engine: AsyncEngine
    api_sessions: async_sessionmaker[AsyncSession]

    def app(self) -> FastAPI:
        application = create_app()
        application.dependency_overrides[get_session_factory] = lambda: self.api_sessions
        return application


@pytest.fixture(scope="module")
async def private_stack(stack_settings: Settings) -> AsyncIterator[PrivateStack]:
    name = f"private_{uuid.uuid4().hex[:10]}"
    dsn = stack_settings.postgres_migrate_dsn
    # A copy of the migrated template: no `alembic upgrade` here (one per container).
    await _superuser(dsn, "postgres", _clone_statement(name))
    settings = _with_database(stack_settings, name)
    owner = create_engine(settings, migrate=True)
    api = create_engine(settings.model_copy(update={"db_pool_size": 10}))
    try:
        async with AsyncSession(owner, expire_on_commit=False) as s, s.begin():
            await load_reference(s)
        yield PrivateStack(
            settings, owner, async_sessionmaker(api, expire_on_commit=False, autoflush=False)
        )
    finally:
        await api.dispose()
        await owner.dispose()
        await _superuser(dsn, "postgres", f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")


@pytest.fixture
async def private_client(private_stack: PrivateStack) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=private_stack.app(), raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


@pytest.fixture
async def private_ws(private_stack: PrivateStack) -> Workspace:
    return await provision_workspace(private_stack.api_sessions)
