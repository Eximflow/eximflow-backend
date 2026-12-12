"""#941 over HTTP: per-pair entry into force (`pair_entry_into_force`) is checked before the
per-party dates; a pair listed as null is refused (`origin_pair_not_in_force`) on create, PATCH
and confirm; pair dates make the trading pair required; the agreement list shows them; viewer
and tenant isolation. Agreements are built in each test from the synthetic one and installed with
a dependency override (the synthetic file never changes). Synthetic data."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from app.core import clock
from app.core.constants import Role
from app.rules.origin.model import Agreement
from tests.integration.conftest import Workspace
from tests.integration.origin.conftest import API, make_product, ok
from tests.integration.origin.test_origin_trading_parties_api import install, refused, variant
from tests.integration.origin.test_origin_worksheets_api import (
    AGREEMENTS,
    WORKSHEETS,
    confirm,
    create,
    methanol,
    patch,
    row,
)

NOW = datetime(2026, 12, 4, 10, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def frozen() -> Iterator[None]:
    with clock.frozen_at(NOW):
        yield


def paired(**changes: Any) -> Agreement:
    """The ticket's example: GB joined late (2026-09-01) but GB-JP is in force from 2024-12-15
    and GB-IN not at all."""
    fields: dict[str, Any] = {
        "code": "SYNTH-PAIR",
        "parties": ["IN", "EU", "JP", "GB"],
        "party_entry_into_force": {"GB": "2026-09-01"},
        "pair_entry_into_force": {"jp-gb": "2024-12-15", "GB-IN": None},
    }
    return variant(**{**fields, **changes})


def trade(exporter: str | None, importer: str | None, valid_from: str, **kw: Any) -> dict[str, Any]:
    return methanol(
        agreement_code="SYNTH-PAIR",
        exporting_country=exporter,
        importing_country=importer,
        valid_from=valid_from,
        **kw,
    )


# ================================================================ AC3: pair date wins


async def test_listed_pair_date_overrides_the_party_date(
    app: FastAPI, client: httpx.AsyncClient, ws: Workspace
) -> None:
    install(app, paired())
    product_id = await make_product(client, ws)
    sheet = ok(await create(client, ws, product_id, trade("GB", "JP", "2025-01-10")), 201)
    assert (sheet["exporting_country"], sheet["importing_country"]) == ("GB", "JP")
    # Either direction: the pair is symmetric.
    ok(await create(client, ws, product_id, trade("JP", "GB", "2024-12-15")), 201)

    r = await create(client, ws, product_id, trade("GB", "JP", "2024-12-14"), code=422)
    details = refused(r, "origin_agreement_not_in_force")
    assert details["agreement_code"] == "SYNTH-PAIR"
    assert r.json()["detail"].startswith("Synthetic test agreement applies from 2024-12-15.")
    # PATCH moving the start before the pair date is refused the same way.
    r = await patch(client, ws, sheet, {"valid_from": "2024-12-01"})
    refused(r, "origin_agreement_not_in_force")
    assert "2024-12-15" in r.json()["detail"]
    assert (await row(ws, sheet["id"])).version == 1


# ================================================================ AC4: unlisted pair falls back


async def test_unlisted_pair_uses_the_party_dates(
    app: FastAPI, client: httpx.AsyncClient, ws: Workspace
) -> None:
    install(app, paired(pair_entry_into_force={"GB-JP": "2024-12-15"}))
    product_id = await make_product(client, ws)
    r = await create(client, ws, product_id, trade("GB", "IN", "2025-01-10"), code=422)
    assert refused(r, "origin_agreement_not_in_force")["agreement_code"] == "SYNTH-PAIR"
    assert r.json()["detail"].startswith("Synthetic test agreement applies from 2026-09-01.")
    # The ticket's example on the full agreement: GB-DE isn't listed either.
    install(app, paired())
    r = await create(client, ws, product_id, trade("GB", "DE", "2025-01-10"), code=422)
    refused(r, "origin_agreement_not_in_force")
    assert "2026-09-01" in r.json()["detail"]
    ok(await create(client, ws, product_id, trade("GB", "DE", "2026-09-01")), 201)
    # Unlisted and neither party dated: effective_from only.
    ok(await create(client, ws, product_id, trade("IN", "JP", "2020-01-01")), 201)


# ================================================================ AC5: null pair, required countries


async def test_null_pair_is_refused_on_create_update_and_confirm(
    app: FastAPI, client: httpx.AsyncClient, ws: Workspace
) -> None:
    install(app, paired())
    product_id = await make_product(client, ws)
    # Create, either direction (the key is normalised: GB-IN); refused even after GB's own
    # per-party date (2026-09-01).
    for exporter, importer in (("GB", "IN"), ("IN", "GB")):
        r = await create(client, ws, product_id, trade(exporter, importer, "2026-10-01"), code=422)
        assert refused(r, "origin_pair_not_in_force") == {
            "code": "origin_pair_not_in_force",
            "pair": "GB-IN",
            "agreement_code": "SYNTH-PAIR",
        }
        assert r.json()["detail"] == (
            f"Synthetic test agreement isn't in force between {exporter} and {importer}. A"
            " preference can't be claimed under it for this trade."
        )
    # PATCH into the null pair.
    sheet = ok(await create(client, ws, product_id, trade("GB", "JP", "2026-10-01")), 201)
    r = await patch(client, ws, sheet, {"importing_country": "IN"})
    assert refused(r, "origin_pair_not_in_force")["pair"] == "GB-IN"
    stored = await row(ws, sheet["id"])
    assert (stored.importing_country, stored.version) == ("JP", 1)

    # Confirm: stored while GB-JP was in force; the agreement now lists it as null.
    install(app, paired(pair_entry_into_force={"GB-JP": None}))
    r = await confirm(client, ws, sheet)
    details = refused(r, "origin_pair_not_in_force")
    assert (details["pair"], details["agreement_code"]) == ("GB-JP", "SYNTH-PAIR")
    stored = await row(ws, sheet["id"])
    assert (stored.confirmed_at, stored.version) == (None, 1)


async def test_pair_dates_require_both_countries(
    app: FastAPI, client: httpx.AsyncClient, ws: Workspace
) -> None:
    # Pair dates only: no per-party dates.
    install(app, paired(party_entry_into_force={}))
    product_id = await make_product(client, ws)
    r = await create(client, ws, product_id, trade("GB", None, "2025-01-10"), code=422)
    assert refused(r, "origin_trading_parties_required") == {
        "code": "origin_trading_parties_required",
        "field": "importing_country",
        "agreement_code": "SYNTH-PAIR",
    }
    r = await create(client, ws, product_id, trade(None, "JP", "2025-01-10"), code=422)
    assert refused(r, "origin_trading_parties_required")["field"] == "exporting_country"
    sheet = ok(await create(client, ws, product_id, trade("GB", "JP", "2025-01-10")), 201)
    r = await patch(client, ws, sheet, {"exporting_country": None})
    assert refused(r, "origin_trading_parties_required")["field"] == "exporting_country"
    assert (await row(ws, sheet["id"])).exporting_country == "GB"


# ================================================================ AC6: response


async def test_agreements_list_pair_dates(
    app: FastAPI, client: httpx.AsyncClient, ws: Workspace
) -> None:
    install(app, variant(), paired())
    viewer = await ws.add_member(Role.VIEWER)
    r = await client.get(AGREEMENTS, headers=viewer)
    assert r.status_code == 200, r.text
    items = {a["code"]: a for a in r.json()}
    assert items["SYNTH-FTA"]["pair_entry_into_force"] == {}
    assert items["SYNTH-PAIR"]["pair_entry_into_force"] == {"GB-JP": "2024-12-15", "GB-IN": None}
    assert items["SYNTH-PAIR"]["party_entry_into_force"] == {"GB": "2026-09-01"}


# ================================================================ AC7: permission, isolation


async def test_viewer_cannot_write_on_a_pair_dated_agreement(
    app: FastAPI, client: httpx.AsyncClient, ws: Workspace
) -> None:
    install(app, paired())
    product_id = await make_product(client, ws)
    viewer = await ws.add_member(Role.VIEWER)
    await create(client, ws, product_id, trade("GB", "JP", "2025-01-10"), headers=viewer, code=403)
    listed = ok(
        await client.get(f"{API}/products/{product_id}/origin-worksheets", headers=ws.headers())
    )
    assert listed["items"] == []


async def test_other_workspace_cannot_see_a_pair_dated_worksheet(
    app: FastAPI, client: httpx.AsyncClient, ws: Workspace, other_ws: Workspace
) -> None:
    install(app, paired())
    product_id = await make_product(client, ws)
    sheet = ok(await create(client, ws, product_id, trade("GB", "JP", "2025-01-10")), 201)
    theirs = other_ws.headers()
    assert (await client.get(f"{WORKSHEETS}/{sheet['id']}", headers=theirs)).status_code == 404
    r = await patch(client, ws, sheet, {"importing_country": "IN"}, headers=theirs)
    assert r.status_code == 404
    stored = await row(ws, sheet["id"])
    assert (stored.exporting_country, stored.importing_country, stored.version) == (
        "GB",
        "JP",
        1,
    )
