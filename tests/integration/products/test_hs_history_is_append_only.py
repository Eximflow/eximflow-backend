"""HS classification history at the database (migration 0920): another workspace can't read or
delete it with direct SQL as the app role, and nobody can edit it."""

from __future__ import annotations

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.db.session import tenant_session
from tests.integration.conftest import Workspace
from tests.integration.products.hs_support import context, hs_decision, hs_run
from tests.integration.products.support import product

TABLES = ("hs_classification_runs", "hs_classification_decisions")


@pytest.fixture
async def filled(client: httpx.AsyncClient, ws: Workspace) -> Workspace:
    p = await product(client, ws)
    await hs_run(ws, p["id"], "03061720")
    await hs_decision(ws, p["id"])
    return ws


async def _count(ws: Workspace, table: str) -> int:
    async with tenant_session(context(ws), ws.sessions) as s:
        return int((await s.execute(text(f"SELECT count(*) FROM {table}"))).scalar_one())


@pytest.mark.parametrize("table", TABLES)
async def test_another_workspace_sees_and_deletes_nothing(
    filled: Workspace, other_ws: Workspace, table: str
) -> None:
    assert await _count(other_ws, table) == 0
    async with tenant_session(context(other_ws), other_ws.sessions) as s:
        assert (await s.execute(text(f"DELETE FROM {table} RETURNING id"))).all() == []
    assert await _count(filled, table) == 1


@pytest.mark.parametrize("table", TABLES)
async def test_nobody_can_edit_history(filled: Workspace, other_ws: Workspace, table: str) -> None:
    for workspace in (filled, other_ws):
        with pytest.raises(DBAPIError, match="permission denied"):
            async with tenant_session(context(workspace), workspace.sessions) as s:
                await s.execute(text(f"UPDATE {table} SET country = 'US'"))
