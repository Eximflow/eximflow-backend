"""Migration 0906 (#909): the money-at-risk kind CHECK gains `scrip_sale_unpaid`. The downgrade
deletes the items of that kind and restores the CHECK; upgrade → downgrade → upgrade on a database
of its own."""

from __future__ import annotations

import asyncio
import uuid
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.constants import ActorType
from app.core.tenancy import TenantContext
from app.db.session import tenant_session
from app.models.money_at_risk import MoneyAtRiskItem
from tests.integration.conftest import PrivateStack, Workspace, provision_workspace

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[3]
REVISION = "0906"
KIND = "scrip_sale_unpaid"
KIND_CHECK = "ck_money_at_risk_items_kind_valid"


def _ctx(ws: Workspace) -> TenantContext:
    return TenantContext(tenant_id=ws.tenant_id, actor_type=ActorType.SYSTEM)


async def _kind_check(engine: AsyncEngine) -> str:
    async with engine.connect() as conn:
        value: Any = await conn.scalar(
            text("SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = :n"),
            {"n": KIND_CHECK},
        )
    return str(value)


def _item(ws: Workspace, kind: str) -> MoneyAtRiskItem:
    subject = uuid.uuid4()
    return MoneyAtRiskItem(
        tenant_id=ws.tenant_id,
        item_key=f"{kind}:scrip_sale:{subject}",
        kind=kind,
        subject_type="scrip_sale",
        subject_id=subject,
        currency="USD",
        first_amount=Decimal("12000"),
        last_amount=Decimal("12000"),
        first_seen_on=date(2026, 12, 1),
        last_seen_on=date(2026, 12, 1),
    )


async def _kinds(ws: Workspace) -> list[str]:
    async with tenant_session(_ctx(ws), ws.sessions) as s:
        rows = await s.execute(text("SELECT kind FROM money_at_risk_items ORDER BY kind"))
        return list(rows.scalars().all())


async def test_round_trip(private_stack: PrivateStack) -> None:
    engine = private_stack.owner_engine
    ws = await provision_workspace(private_stack.api_sessions)

    check = await _kind_check(engine)
    assert f"'{KIND}'" in check
    assert "'bank_overcharge'" in check
    async with tenant_session(_ctx(ws), ws.sessions) as s:
        s.add_all([_item(ws, KIND), _item(ws, "proceeds_deadline")])
    with pytest.raises(DBAPIError):
        async with tenant_session(_ctx(ws), ws.sessions) as s:
            s.add(_item(ws, "scrip_sale_nope"))

    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.attributes["dsn"] = private_stack.settings.postgres_migrate_dsn
    script = ScriptDirectory.from_config(cfg).get_revision(REVISION)
    assert script is not None
    below = script.down_revision
    assert isinstance(below, str)  # re-chained at each train: never a literal id
    try:
        # Later migrations may sit on top of 0906: step down to it first, so the downgrade is 0906's.
        await asyncio.to_thread(command.downgrade, cfg, REVISION)
        await asyncio.to_thread(command.downgrade, cfg, below)
        check = await _kind_check(engine)
        assert KIND not in check
        assert "'bank_overcharge'" in check
        assert "'proceeds_deadline'" in check
        assert await _kinds(ws) == ["proceeds_deadline"]
        async with engine.connect() as conn:
            forced = await conn.scalar(
                text(
                    "SELECT relforcerowsecurity FROM pg_class WHERE relname = 'money_at_risk_items'"
                )
            )
        assert forced is True
    finally:
        await asyncio.to_thread(command.upgrade, cfg, "head")
    assert f"'{KIND}'" in await _kind_check(engine)
    async with tenant_session(_ctx(ws), ws.sessions) as s:
        s.add(_item(ws, KIND))
    assert await _kinds(ws) == ["proceeds_deadline", "scrip_sale_unpaid"]
