"""A partial tariff code can be searched but never saved, and a refused save leaves the code a
person already approved as it was (ADR 0084 amendment)."""

from __future__ import annotations

import httpx

from tests.integration.conftest import Workspace
from tests.integration.products.support import PRODUCTS, code, match, ok, product


async def test_a_prefix_is_refused_and_the_approved_code_stays(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    p = await product(client, ws)
    url = f"{PRODUCTS}/{p['id']}/classifications/IN"
    r = await client.put(url, json={"export_code": "030617"}, headers=ws.headers())
    assert (r.status_code, code(r)) == (422, "tariff_code_invalid")

    saved = await ok(
        await client.put(url, json={"export_code": "0306.17.20"}, headers=ws.headers()), 201
    )
    assert saved["export_tariff"]["code"] == "03061720"
    r = await client.put(
        url, json={"export_code": "030617"}, headers=ws.headers() | match(saved["version"])
    )
    assert (r.status_code, code(r)) == (422, "tariff_code_invalid")
    after = await ok(await client.get(url, headers=ws.headers()))
    assert (after["export_tariff"]["code"], after["version"]) == ("03061720", saved["version"])
