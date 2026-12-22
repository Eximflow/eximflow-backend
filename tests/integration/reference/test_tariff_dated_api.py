"""`GET /reference/tariff/{country}/lines` and the check HS suggestions go through (ADR 0084
amendment): only full national codes in force on the date; off with `AI_HS_CLASSIFICATION_ENABLED`."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import date
from typing import Any

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import get_settings
from app.repositories.reference import TariffRepository
from app.services.tariff_lookup_service import refused_codes
from tests.integration.products.support import ensure_tariff_lines

P = "/api/v1/reference/tariff"
SHRIMP = ["03061711", "03061719", "03061720", "03061730", "03061740", "03061750", "03061790"]
NOW = date(2026, 12, 22)


@pytest.fixture(autouse=True)
async def tariff_lines(owner_sessions: async_sessionmaker[AsyncSession]) -> None:
    await ensure_tariff_lines(owner_sessions)


@pytest.fixture
def switched_on(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("AI_HS_CLASSIFICATION_ENABLED", "true")
    get_settings.cache_clear()
    yield
    monkeypatch.undo()
    get_settings.cache_clear()


async def _codes(c: httpx.AsyncClient, country: str = "IN", **params: Any) -> list[str]:
    r = await c.get(f"{P}/{country}/lines", params=params)
    assert r.status_code == 200, r.text
    return [i["code"] for i in r.json()["items"]]


async def test_off_by_default(ref_client: httpx.AsyncClient) -> None:
    r = await ref_client.get(f"{P}/IN/lines", params={"prefix": "030617", "on": "2026-12-22"})
    assert r.status_code == 404
    # The undated search keeps working.
    assert (await ref_client.get(f"{P}/IN", params={"q": "030617"})).status_code == 200


@pytest.mark.usefixtures("switched_on")
async def test_a_partial_code_keeps_its_zero_and_answers_full_codes(
    ref_client: httpx.AsyncClient,
) -> None:
    for prefix in ("030617", "0306.17", "0306 17"):
        assert await _codes(ref_client, prefix=prefix, on="2026-12-22") == SHRIMP
    r = await ref_client.get(f"{P}/in/lines", params={"prefix": "03061720", "on": "2026-12-22"})
    (item,) = r.json()["items"]
    assert (item["code"], item["formatted"]) == ("03061720", "0306.17.20")
    assert (item["valid_from"], item["valid_to"]) == ("2024-10-10", None)
    assert await _codes(ref_client, "US", prefix="030617", on="2026-12-22") == []


@pytest.mark.usefixtures("switched_on")
async def test_the_date_picks_the_lines(ref_client: httpx.AsyncClient) -> None:
    old = ["10063010", "10063020", "10063090"]
    new = ["10063011", "10063012", "10063019", "10063091", "10063092", "10063099"]
    assert await _codes(ref_client, prefix="100630", on="2025-04-30") == old
    assert await _codes(ref_client, prefix="100630", on="2025-05-01") == new
    assert await _codes(ref_client, prefix="100630", on="2024-10-09") == []  # not confirmed


@pytest.mark.usefixtures("switched_on")
async def test_pages(ref_client: httpx.AsyncClient) -> None:
    params: dict[str, Any] = {"prefix": "030617", "on": "2026-12-22", "limit": 4}
    first = (await ref_client.get(f"{P}/IN/lines", params=params)).json()
    second = await _codes(ref_client, **params, cursor=first["next_cursor"])
    assert [i["code"] for i in first["items"]] + second == SHRIMP


@pytest.mark.usefixtures("switched_on")
@pytest.mark.parametrize("prefix", ["", "030", "shrimp", "0306%", "٠٣٠٦"])
async def test_bad_prefix(ref_client: httpx.AsyncClient, prefix: str) -> None:
    r = await ref_client.get(f"{P}/IN/lines", params={"prefix": prefix, "on": "2026-12-22"})
    assert r.status_code == 422


async def test_refused_codes(owner_sessions: async_sessionmaker[AsyncSession]) -> None:
    async with owner_sessions() as s:
        repo = TariffRepository(s)
        codes = [
            "03061720",  # in force
            "03061799",  # invented ending under a real subheading
            "10063020",  # withdrawn from 2025-05-01
            "29054400",  # its subheading is not loaded: can't be judged
        ]
        assert await refused_codes(repo, "IN", codes, NOW) == {"03061799", "10063020"}
        assert await refused_codes(repo, "IN", codes, date(2025, 4, 30)) == {"03061799"}
        assert await refused_codes(repo, "US", codes, NOW) == set()
        assert await refused_codes(repo, "IN", [], NOW) == set()
