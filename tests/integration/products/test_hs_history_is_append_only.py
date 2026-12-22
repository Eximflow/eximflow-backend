"""The app role cannot edit HS classification history (migration 0920)."""

from __future__ import annotations

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine


@pytest.mark.parametrize("table", ["hs_classification_runs", "hs_classification_decisions"])
async def test_the_app_role_cannot_update_history(app_engine: AsyncEngine, table: str) -> None:
    with pytest.raises(DBAPIError, match="permission denied"):
        async with app_engine.begin() as conn:
            await conn.execute(text(f"UPDATE {table} SET country = 'IN'"))
