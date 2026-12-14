"""Beneficiary certificate and shipment advice, pack declarations and document languages, over
the API (ADR 0124): generated from master data, checked, finalised and revised like the others."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import httpx
import pytest

from app.core.permissions import Role
from app.services.compose import labels as catalog
from app.services.compose import rendering
from app.services.compose.agreement import extract_fields
from tests.integration.compose.support import GENERATED, generate, get, post, world
from tests.integration.conftest import Workspace

API = "/api/v1"

LC_WITH_CLAUSES = (
    ":20:SYN/LC/{tag}\n:31C:261101\n:31D:271231HAMBURG\n:32B:USD25000,00\n:39A:5/5\n"
    ":44C:271130\n:45A:ACETONE 99.5 PCT MIN IN 160 KG DRUMS AS PER PROFORMA INVOICE\n"
    ":46A:+SIGNED COMMERCIAL INVOICE IN 3 ORIGINALS\n"
    "+PACKING LIST IN 3 COPIES\n"
    "+BENEFICIARY'S CERTIFICATE CERTIFYING THAT ONE SET OF NON-NEGOTIABLE DOCUMENTS HAS BEEN"
    " SENT TO THE APPLICANT BY COURIER WITHIN 5 DAYS AFTER SHIPMENT.\n"
    "+COPY OF SHIPMENT ADVICE SENT TO APPLICANT WITHIN 3 DAYS AFTER SHIPMENT QUOTING LC NUMBER\n"
    ":47A:+BENEFICIARY'S CERTIFICATE MUST ALSO CERTIFY THAT THE GOODS ARE OF INDIAN ORIGIN.\n"
    "+ALL DOCUMENTS MUST SHOW THE LC NUMBER.\n"
)
# A credit that asks for a certificate without saying what it must certify.
LC_SILENT_CERTIFICATE = (
    ":20:SYN/LC/{tag}\n:31C:261101\n:31D:271231HAMBURG\n:32B:USD25000,00\n:39A:5/5\n"
    ":44C:271130\n:45A:ACETONE 99.5 PCT MIN IN 160 KG DRUMS AS PER PROFORMA INVOICE\n"
    ":46A:+SIGNED COMMERCIAL INVOICE IN 3 ORIGINALS\n+BENEFICIARY'S CERTIFICATE IN DUPLICATE\n"
)


async def html_of(client: httpx.AsyncClient, ws: Workspace, gen: dict[str, Any]) -> str:
    r = await client.get(f"{GENERATED}/{gen['id']}/html", headers=ws.headers())
    assert r.status_code == 200, r.text
    return r.text


async def call(
    client: httpx.AsyncClient,
    ws: Workspace,
    method: str,
    url: str,
    body: dict[str, Any] | None = None,
    *,
    status: int = 200,
    headers: dict[str, str] | None = None,
) -> Any:
    r = await client.request(method, f"{API}{url}", json=body, headers=headers or ws.headers())
    assert r.status_code == status, f"{method} {url}: {r.status_code} {r.text}"
    return r.json() if r.content else None


async def transport_document(
    client: httpx.AsyncClient, ws: Workspace, shipment_id: str, number: str = "SYNBL0000123"
) -> dict[str, Any]:
    return await post(
        client,
        ws,
        f"{API}/shipments/{shipment_id}/transport-documents",
        {"number": number, "issue_date": "2026-12-12", "on_board_date": "2026-12-11"},
    )


# ---------------------------------------------------------------- beneficiary certificate


async def test_beneficiary_certificate_certifies_what_the_credit_asks(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    w = await world(client, ws, lc_text=LC_WITH_CLAUSES)
    sid = w.shipment["id"]
    ci = await generate(client, ws, "CI", shipment_id=sid)
    bc = await generate(client, ws, "BC", shipment_id=sid)
    assert bc["document_type_name"] == "Beneficiary certificate"
    assert bc["doc_number"].startswith("BC/")
    assert bc["status"] == "proposed", bc["findings"]
    html = await html_of(client, ws, bc)
    assert "<h1>BENEFICIARY&#39;S CERTIFICATE</h1>" in html
    assert (
        "WE HEREBY CERTIFY THAT ONE SET OF NON-NEGOTIABLE DOCUMENTS HAS BEEN SENT TO THE"
        " APPLICANT BY COURIER WITHIN 5 DAYS AFTER SHIPMENT." in html
    )
    assert "WE HEREBY CERTIFY THAT THE GOODS ARE OF INDIAN ORIGIN." in html
    assert "As required by the documentary credit, field 46A 3" in html
    assert "As required by the documentary credit, field 47A 1" in html
    assert "ALL DOCUMENTS MUST SHOW" not in html  # a 47A condition about every document
    assert ci["doc_number"] in html  # quotes the shipment's invoice
    fields = extract_fields(html)
    assert w.lc is not None
    assert fields["lc.number"] == [w.lc["lc_number"]]
    assert fields["doc.number"] == [bc["doc_number"]]
    data = await call(client, ws, "GET", f"/documents/{bc['document_id']}/data")
    statements = data["data"]["master"]["certificate"]["statements"]
    assert [s["source"] for s in statements] == ["lc_46a", "lc_47a"]
    assert statements[0]["clause"].startswith("BENEFICIARY'S CERTIFICATE CERTIFYING THAT")


async def test_beneficiary_certificate_from_the_buyers_wording(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    w = await world(client, ws)
    await post(
        client,
        ws,
        f"{API}/parties/{w.customer}/document-requirements",
        {
            "document_type_code": "BC",
            "wording": "We certify that the goods are packed in new drums.\n\n"
            "We certify that no wood packing material was used.",
        },
    )
    bc = await generate(client, ws, "BC", shipment_id=w.shipment["id"])
    html = await html_of(client, ws, bc)
    assert "We, the seller of the goods below, certify the following:" in html
    assert "We certify that the goods are packed in new drums." in html
    assert "We certify that no wood packing material was used." in html
    assert "As required by the documentary credit" not in html


async def test_a_certificate_with_nothing_to_certify_is_refused(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    plain = await world(client, ws)
    r = await client.post(
        f"{API}/documents/generate",
        json={"type": "BC", "shipment_id": plain.shipment["id"]},
        headers=ws.headers(),
    )
    assert r.status_code == 409
    assert r.json()["details"]["code"] == "no_certificate_statements"
    # A credit that calls for a certificate but doesn't say what it certifies: nothing invented.
    silent = await world(client, ws, lc_text=LC_SILENT_CERTIFICATE)
    r = await client.post(
        f"{API}/documents/generate",
        json={"type": "BC", "shipment_id": silent.shipment["id"]},
        headers=ws.headers(),
    )
    assert r.status_code == 409
    assert r.json()["details"]["code"] == "no_certificate_statements"


async def test_certificate_wording_is_edited_by_hand_but_the_credits_words_are_not(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    w = await world(client, ws, lc_text=LC_WITH_CLAUSES)
    bc = await generate(client, ws, "BC", shipment_id=w.shipment["id"])
    url = f"{API}/documents/{bc['document_id']}/data"
    current = await client.get(url, headers=ws.headers())
    etag = current.headers["etag"]
    text = "WE HEREBY CERTIFY THAT THE GOODS ARE OF INDIAN ORIGIN (MAHARASHTRA)."
    for path, code in (
        ("master.certificate.statements.0.clause", "override_path"),
        ("master.declarations", "override_path"),
        ("master.invoice_number", "override_path"),
    ):
        r = await client.put(
            url, json={"overrides": {path: "X"}}, headers={**ws.headers(), "If-Match": etag}
        )
        assert r.status_code == 422, path
        assert r.json()["details"]["code"] == code
    r = await client.put(
        url,
        json={"overrides": {"master.certificate.statements.1.text": text}, "reason": "Origin"},
        headers={**ws.headers(), "If-Match": etag},
    )
    assert r.status_code == 200, r.text
    [entry] = r.json()["history"]
    assert entry["path"] == "master.certificate.statements.1.text"
    assert text in await html_of(client, ws, bc)


async def test_certificate_and_advice_are_finalised_and_revised(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    w = await world(client, ws, lc_text=LC_WITH_CLAUSES)
    sid = w.shipment["id"]
    await transport_document(client, ws, sid)
    for doc_type in ("BC", "SHIPPING_ADVICE"):
        gen = await generate(client, ws, doc_type, shipment_id=sid)
        final = await call(client, ws, "POST", f"/documents/{gen['document_id']}/finalize")
        assert final["document"]["status"] == "issued", doc_type
        assert final["document"]["locked_at"] is not None
        revised = await call(
            client,
            ws,
            "POST",
            f"/documents/{gen['document_id']}/revise",
            {"reason": "Courier receipt number added"},
            status=201,
        )
        assert revised["document"]["version"] == 2
        assert revised["generated_document"]["doc_number"] == gen["doc_number"]
        assert revised["generated_document"]["document_type_code"] == doc_type
        history = await call(client, ws, "GET", f"/shipments/{sid}/timeline")
        actions = {
            item["type"]
            for item in history["items"]
            if item["payload"].get("document_type_code") == doc_type
        }
        assert {"document.generated", "document.issued", "document.revised"} <= actions


# ---------------------------------------------------------------- shipment advice


async def test_shipment_advice_carries_vessel_transport_document_containers_and_value(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    w = await world(client, ws, lc_text=LC_WITH_CLAUSES)
    sid = w.shipment["id"]
    await transport_document(client, ws, sid)
    ci = await generate(client, ws, "CI", shipment_id=sid)
    sa = await generate(client, ws, "SHIPPING_ADVICE", shipment_id=sid)
    assert sa["document_type_name"] == "Shipment advice"
    assert sa["doc_number"].startswith("SA/")
    assert sa["status"] == "proposed", sa["findings"]
    html = await html_of(client, ws, sa)
    fields = extract_fields(html)
    assert fields["transport.vessel"] == ["SYNTHETIC STAR"]
    assert fields["transport.bl_number"] == ["SYNBL0000123"]
    assert fields["transport.shipped_on_board_date"] == ["2026-12-11"]
    assert fields["containers.0.number"] == ["MSKU1234565"]
    assert fields["containers.0.seals"] == ["SL-001, SL-002"]
    assert fields["invoice.amount"] == ["20,000.00"]
    assert fields["invoice.currency"] == ["USD"]
    assert fields["totals.packages"] == ["100"]
    assert fields["totals.gross_weight_kg"] == ["17250.5"]
    assert ci["doc_number"] in html
    assert "COPY OF SHIPMENT ADVICE SENT TO APPLICANT WITHIN 3 DAYS" in html
    # FOB: the buyer insures the main carriage, so the advice is their notice to cover it.
    assert "the cargo insurance is yours to arrange" in html


async def test_shipment_advice_needs_a_booking(client: httpx.AsyncClient, ws: Workspace) -> None:
    w = await world(client, ws)
    bare = await post(
        client,
        ws,
        f"{API}/shipments",
        {
            "customer_id": w.customer,
            "destination_country": "DE",
            "pol": "INNSA",
            "pod": "DEHAM",
            "incoterm": "FOB",
            "payment_method": "advance",
        },
    )
    await post(
        client,
        ws,
        f"{API}/shipments/{bare['id']}/lines",
        {"description": "Acetone", "quantity": "10", "quantity_unit": "KGM"},
    )
    r = await client.post(
        f"{API}/documents/generate",
        json={"type": "SHIPPING_ADVICE", "shipment_id": bare["id"]},
        headers=ws.headers(),
    )
    assert r.status_code == 409, r.text
    assert r.json()["detail"] == "Record the booking first."


async def test_the_covering_letter_lists_certificate_and_advice(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    w = await world(client, ws, lc_text=LC_WITH_CLAUSES)
    sid = w.shipment["id"]
    for doc_type in ("CI", "BC", "SHIPPING_ADVICE"):
        await generate(client, ws, doc_type, shipment_id=sid)
    pl = await generate(client, ws, "PL", shipment_id=sid)
    assert w.lc
    assert extract_fields(await html_of(client, ws, pl))["lc.number"] == [w.lc["lc_number"]]
    cover = await generate(client, ws, "LC_COVER", shipment_id=sid)
    data = await call(client, ws, "GET", f"/documents/{cover['document_id']}/data")
    enclosures = {e["type_code"]: e for e in data["data"]["master"]["enclosures"]}
    assert (enclosures["CI"]["originals"], enclosures["CI"]["copies"]) == (3, 0)
    assert (enclosures["PL"]["originals"], enclosures["PL"]["copies"]) == (0, 3)
    assert enclosures["BC"]["name"] == "Beneficiary certificate"
    assert (
        enclosures["SHIPPING_ADVICE"]["originals"],
        enclosures["SHIPPING_ADVICE"]["copies"],
    ) == (
        0,
        1,
    )


# ---------------------------------------------------------------- permissions and isolation


async def test_who_may_draft_and_read_the_new_documents(
    client: httpx.AsyncClient, ws: Workspace, other_ws: Workspace
) -> None:
    w = await world(client, ws, lc_text=LC_WITH_CLAUSES)
    sid = w.shipment["id"]
    viewer = await ws.add_member(Role.VIEWER)
    finance = await ws.add_member(Role.FINANCE)
    for headers in (viewer, finance):
        r = await client.post(
            f"{API}/documents/generate", json={"type": "BC", "shipment_id": sid}, headers=headers
        )
        assert r.status_code == 403, r.text
    ops = await ws.add_member(Role.OPERATIONS)
    bc = await generate(client, ws, "BC", shipment_id=sid, headers=ops)
    # Not a cost document: a viewer reads it.
    r = await client.get(f"{GENERATED}/{bc['id']}/html", headers=viewer)
    assert r.status_code == 200
    # Another workspace never sees it, nor can it draft on this shipment.
    r = await client.get(f"{GENERATED}/{bc['id']}", headers=other_ws.headers())
    assert r.status_code == 404
    r = await client.post(
        f"{API}/documents/generate",
        json={"type": "SHIPPING_ADVICE", "shipment_id": sid},
        headers=other_ws.headers(),
    )
    assert r.status_code == 404


# ---------------------------------------------------------------- pack declarations


async def test_indian_export_invoice_declares_igst_until_an_lut_is_recorded(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    w = await world(client, ws)
    sid = w.shipment["id"]
    ci = await generate(client, ws, "CI", shipment_id=sid)
    html = await html_of(client, ws, ci)
    assert "We declare that this invoice shows the actual price" in html
    assert "SUPPLY MEANT FOR EXPORT ON PAYMENT OF INTEGRATED TAX" in html
    await post(
        client,
        ws,
        f"{API}/registrations",
        {"type_code": "LUT", "number": "AD270426001234X", "valid_to": "2099-03-31"},
    )
    await call(client, ws, "POST", f"/documents/{ci['document_id']}/finalize")
    revised = await call(
        client,
        ws,
        "POST",
        f"/documents/{ci['document_id']}/revise",
        {"reason": "LUT filed"},
        status=201,
    )
    html = await html_of(client, ws, revised["generated_document"])
    assert (
        "SUPPLY MEANT FOR EXPORT UNDER BOND OR LETTER OF UNDERTAKING WITHOUT PAYMENT OF"
        " INTEGRATED TAX (LUT ARN AD270426001234X)" in html
    )
    assert "ON PAYMENT OF INTEGRATED TAX" not in html


async def test_a_german_exporter_prints_only_the_global_declaration(
    client: httpx.AsyncClient, other_ws: Workspace
) -> None:
    w = await world(client, other_ws)
    ci = await generate(client, other_ws, "CI", shipment_id=w.shipment["id"])
    html = await html_of(client, other_ws, ci)
    assert "We declare that this invoice shows the actual price" in html
    assert "INTEGRATED TAX" not in html


# ---------------------------------------------------------------- document languages


@pytest.fixture
def german_labels(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    shipped = catalog._sources()
    german = (
        'ci:\n  heading: "HANDELSRECHNUNG"\n'
        'common:\n  date: "Datum"\n'
        'declarations:\n  ci_true_and_correct: "Wir erklaeren, dass diese Rechnung den'
        ' tatsaechlichen Preis der Waren zeigt."\n'
        'bill:\n  at_sight: "BEI SICHT"\n'
    )
    monkeypatch.setattr(catalog, "_sources", lambda: {**shipped, "de": german})
    catalog.clear_cache()
    rendering._environment.cache_clear()
    yield
    monkeypatch.undo()
    catalog.clear_cache()
    rendering._environment.cache_clear()


async def test_a_language_without_labels_or_template_is_refused(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    w = await world(client, ws)
    r = await client.post(
        f"{API}/documents/generate",
        json={"type": "CI", "shipment_id": w.shipment["id"], "language": "fr"},
        headers=ws.headers(),
    )
    assert r.status_code == 422
    assert r.json()["details"] == {"code": "language_unavailable", "available": ["en", "ar"]}


async def test_documents_print_in_the_requested_or_buyers_language(
    client: httpx.AsyncClient, ws: Workspace, german_labels: None
) -> None:
    w = await world(client, ws, lc_amount="25000,00")  # the buyer's language is German
    sid = w.shipment["id"]
    ci = await generate(client, ws, "CI", shipment_id=sid)
    assert ci["locale"] == "de"
    html = await html_of(client, ws, ci)
    assert '<html lang="de">' in html
    assert "<h1>HANDELSRECHNUNG</h1>" in html
    assert "Wir erklaeren, dass diese Rechnung" in html
    assert "<th>Invoice no.</th>" in html  # not translated yet: English, key by key
    draft = await generate(client, ws, "DRAFT", shipment_id=sid, language="en")
    assert draft["locale"] == "en"
    drafted = await call(client, ws, "GET", f"/documents/{draft['document_id']}/data")
    assert drafted["data"]["master"]["bill"]["tenor"] == "AT SIGHT"
    german = await generate(client, ws, "PL", shipment_id=sid, language="de")
    assert german["locale"] == "de"
    # A revision keeps the document's language.
    await call(client, ws, "POST", f"/documents/{ci['document_id']}/finalize")
    revised = await call(
        client, ws, "POST", f"/documents/{ci['document_id']}/revise", {"reason": "x"}, status=201
    )
    assert revised["generated_document"]["locale"] == "de"
    assert "<h1>HANDELSRECHNUNG</h1>" in await html_of(client, ws, revised["generated_document"])


async def test_a_template_in_another_language_than_requested_is_refused(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    builtin = await get(client, ws, f"{API}/document-templates/builtin")
    [pl] = [b for b in builtin if b["document_type_code"] == "PL"]
    assert pl["languages"] == ["en", "ar"]
    template = await post(
        client,
        ws,
        f"{API}/document-templates",
        {"document_type_code": "PL", "name": "Packliste", "locale": "de", "source": pl["source"]},
    )
    w = await world(client, ws)
    r = await client.post(
        f"{API}/documents/generate",
        json={
            "type": "PL",
            "shipment_id": w.shipment["id"],
            "template_id": template["id"],
            "language": "en",
        },
        headers=ws.headers(),
    )
    assert r.status_code == 422
    assert r.json()["details"]["code"] == "template_language"
    chosen = await generate(client, ws, "PL", shipment_id=w.shipment["id"], language="de")
    assert chosen["template_id"] == template["id"]
    assert chosen["locale"] == "de"
