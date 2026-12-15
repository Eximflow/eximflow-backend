"""Right-to-left documents at the HTML level (ticket #141, ADR 0124): the view's direction and
language, the `bi` / `ltr` macros, English output untouched, the vendored fonts and the Arabic
catalog. No PDF is made here (see tests/integration/compose/test_arabic_render.py)."""

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from app.core.compose_constants import ComposeDocType
from app.services.compose import labels as catalog
from app.services.compose.context import RTL_LANGUAGES, SignatorySnap, build_view, text_direction
from app.services.compose.rendering import MAX_OUTPUT_CHARS, builtin, render
from app.services.compose.sample import sample_context

COMPOSE = Path(__file__).parents[3] / "app" / "services" / "compose"
FONTS = COMPOSE / "fonts"
FONT_FILES = (
    "Amiri-Regular.woff2",
    "Amiri-Bold.woff2",
    "NotoSans-Regular.woff2",
    "NotoSans-Bold.woff2",
)
# sha256 of each English built-in's HTML for the sample data, taken from `origin/dev` before
# this ticket (AC4: the English output must not change by a single byte).
ENGLISH_SNAPSHOT = {
    "PI": "c0b97e86eadaff4cbe970fbdd92013bebc1d30bd152393c15a08980a9c79ec8a",
    "CI": "62bd725c63ea06cd6cdcb7ff97c361c92f6d2fe88d855049519db3e0c0b7c928",
    "PL": "26a9aaf90c052d3ab3d727f30cf6e1f5e5f051d0508adec9ac37d336eb010ed1",
    "SI": "ed0b92371b3964b63b779c16f060b9a36aba8a53f9a0d60453b67c885254cb6b",
    "VGM": "63d565174aceac2fcdabc0bb39458c8ba0da38a87312ddd09417300d0fb38edb",
    "COO": "286ad81120b6d907d1b0b7f1d75c5a39b70fff1259c296f2dd02f1fdea0944f8",
    "DGD": "bbb7132fa1f769741295fa85b2a635eb6489886d3e56d496cdf92eb1dbb4e750",
    "INS": "8b3e5e666c44e565cf706d3bc1f465d65d3f5f4448656db5c1f0d9cb82b7413b",
    "LC_COVER": "82d7e09922311d0384685eef667e4ae334bb7920ca05a96ef015b559e647a751",
    "DRAFT": "a2406d38e056aa71ac073a2a168483706f801866a0ca7e5f14dabd205f7e95ae",
    # QUO-002 groups quantities, displays buyer units and emphasizes the total.
    "QUOTATION": "d557d03a25ebf53a1e2a7698b208aa27aabc1b016956dd646e9c0e45255f081a",
    "SUPPLIER_PO": "077367c49ed4e836f2279ce47b07c9b78ba373471d0ed92040a1bbd720408ee1",
    "BC": "c080f9556592f992d4ab34842a77d5da94df13609b290cb0fceb61fd3cc5c119",
    "SHIPPING_ADVICE": "2c397c4c88552e309a7d580dd8eaca44834ba2569e7e2f03fd0c6ac14594f900",
    "LC_TERMS": "430c60054518dc94d939b020004841e686b829b8270bb601eb5b33076e3b8cbf",
    "COA": "f88a0189fc76f22e068e29fd868aab5abda6fc54bda73d66cc2f74043e8104ac",
    # --- #274 (new type: no earlier output to keep)
    "CLP": "bf7f8325e04468f25a88912adee65ea7b777ffc91d2b9cf959f44f8544e94373",
    "LABELS": "eac0ad34f1d9236e90b3ca9984b055639eeffa4d7b2ebbe4cf5660f5b5f858df",
    "CUSTOMS_INV": "e9876616e5a7563a4d69ddfdc1759d1e4a9040deb8cd53a55aa2c5cf40e2b98d",
    "SLI": "21d30a83030edd2d243f039a1f959380e6eae550240d9ef94a93127dda86a3a8",
    "NON_HAZ": "ce2cc85c910108ba3d238733f1893364f21e80154ad482341ce7287071bf07e1",
    "NWPD": "c93d7fb54d88e9185c54645ae11abb9106a8ec37278927ad2653e80bbcd1cb68",
    "EVD": "cd3ac5ed6ece30607f23fc4237004259bc727493176107066a64652954ce00f3",
    "REALISATION_REQUEST": "8dc0ff789fe95e2214511e5776b2194ae60acfc7c021c88a68c72e4b0e51918d",
    # --- #680 (new types: no earlier output to keep)
    "CB_AUTH": "9fc0cf5c079331fac802d3828a6c9ff5a5630886c369d3e516c1b4da1eab4307",
    "AD_LETTER": "9b17c3b206e126d2357a81f1286dc07745bad5882cc0b816faf11ce330ba46cd",
}


def _nfc(text: str) -> str:
    return unicodedata.normalize("NFC", text)


def _html(doc_type: ComposeDocType, language: str) -> str:
    return render(
        builtin(doc_type).source,
        build_view(sample_context(doc_type), language=language),
        language=language,
    )


# ------------------------------------------------------------------- the view


def test_the_view_carries_direction_and_language() -> None:
    ar = build_view(sample_context(ComposeDocType.CI), language="ar")["doc"]
    assert (ar["lang"], ar["dir"]) == ("ar", "rtl")
    assert [f["family"] for f in ar["font_faces"]] == [
        "Amiri",
        "Amiri",
        "Noto Sans",
        "Noto Sans",
    ]
    assert all(f["uri"].startswith("data:font/woff2;base64,") for f in ar["font_faces"])
    en = build_view(sample_context(ComposeDocType.CI))["doc"]
    assert (en["lang"], en["dir"], en["font_faces"]) == ("en", "ltr", [])


def test_a_language_without_a_catalog_is_english_ltr() -> None:
    doc = build_view(sample_context(ComposeDocType.CI), language="xx")["doc"]
    assert (doc["lang"], doc["dir"], doc["font_faces"]) == ("en", "ltr", [])


def test_text_direction() -> None:
    assert {"ar"} == RTL_LANGUAGES  # only languages whose fonts are vendored
    assert text_direction("ar") == "rtl"
    assert text_direction("ar-SA") == "rtl"
    assert text_direction("en") == "ltr"
    assert text_direction("de") == "ltr"


def test_the_arabic_html_is_rtl_with_fonts_and_the_arabic_labels() -> None:
    html = _html(ComposeDocType.CI, "ar")
    assert '<html lang="ar" dir="rtl">' in html
    assert html.count("@font-face") == 4
    assert 'font-family: "Amiri"; font-weight: bold;' in html
    heading = catalog.labels("ar")["ci"]["heading"]
    assert f"<h1>{heading}</h1>" in _nfc(html)
    assert _nfc(heading) == heading
    assert "COMMERCIAL INVOICE" not in html


# ------------------------------------------------------------- AC3: bi() and ltr()


def _macro(call: str) -> str:
    return render('{% import "_macros.html" as m %}' + call, {}, language="ar")


def test_bi_prints_both_languages_each_with_its_direction() -> None:
    html = _macro('{{ m.bi("Commercial invoice", "فاتورة تجارية") }}')
    assert html == (
        '<div class="bi"><div lang="en" dir="ltr">Commercial invoice</div>'
        '<div lang="ar" dir="rtl">فاتورة تجارية</div></div>'
    )


def test_bi_escapes_its_arguments() -> None:
    html = _macro('{{ m.bi("<b>", "&") }}')
    assert "&lt;b&gt;" in html
    assert "&amp;" in html
    assert "<b>" not in html


def test_ltr_isolates_a_number_inside_right_to_left_text() -> None:
    html = _macro('{{ m.ltr("INV-26-0042") }}')
    assert html == '<bdi dir="ltr">INV-26-0042</bdi>'


# --------------------------------------------------- AC4: English is untouched


@pytest.mark.parametrize("doc_type", list(ComposeDocType))
def test_english_html_has_no_direction_or_fonts(doc_type: ComposeDocType) -> None:
    html = _html(doc_type, "en")
    assert re.search(r'<html lang="en">', html)
    for marker in ("dir=", "@font-face", "data:font", "unicode-bidi", "direction:", "Noto"):
        assert marker not in html, (doc_type, marker)
    assert hashlib.sha256(html.encode()).hexdigest() == ENGLISH_SNAPSHOT[doc_type.value]
    assert len(html) < 100_000


def test_the_snapshot_covers_every_document_type() -> None:
    assert set(ENGLISH_SNAPSHOT) == {t.value for t in ComposeDocType}


# ------------------------------------------- AC5: fonts, licences, the AR catalog


def test_the_fonts_are_vendored_with_licences_and_sources() -> None:
    readme = (FONTS / "README.md").read_text("utf-8")
    for name in FONT_FILES:
        assert (FONTS / name).stat().st_size > 40_000
        assert name in readme
    for licence in ("OFL-Amiri.txt", "OFL-NotoSans.txt"):
        text = (FONTS / licence).read_text("utf-8")
        assert "SIL Open Font License, Version 1.1" in text
        assert licence in readme
    assert "SIL Open Font License 1.1" in readme
    assert "https://github.com/notofonts/" in readme
    assert "https://github.com/aliftype/amiri" in readme
    assert re.search(r"\b1\.003\b", readme)
    assert re.search(r"\b2\.015\b", readme)


def test_every_font_is_a_woff2_the_fetcher_accepts() -> None:
    for name in FONT_FILES:
        assert (FONTS / name).read_bytes()[:4] == b"wOF2"


def test_the_arabic_catalog_covers_the_ci_pi_and_pl_labels() -> None:
    assert "ar" in catalog.available_languages()
    ar = catalog.raw_catalog("ar")
    en = catalog.labels("en")
    for section in ("ci", "pi", "pl"):
        assert set(ar[section]) == set(en[section]), section


def test_the_arabic_catalog_is_registered_for_review() -> None:
    header = (COMPOSE / "catalogs" / "ar.yaml").read_text("utf-8").splitlines()[:6]
    assert any("TODO(verify)" in line and "native speaker" in line for line in header)
    register = Path(__file__).parents[3] / "docs" / "reference" / "verify_register.yaml"
    assert "id: COMPOSE-AR-LABELS" in register.read_text("utf-8")


SHARED_SECTIONS = (
    "common", "parties", "refs", "terms", "transport", "goods", "totals", "bank", "signature",
    "declarations",
)  # fmt: skip


def _leaves(node: object, prefix: str = "") -> list[tuple[str, str]]:
    if isinstance(node, str):
        return [(prefix, node)]
    assert isinstance(node, Mapping)
    return [x for k, v in node.items() for x in _leaves(v, f"{prefix}.{k}" if prefix else k)]


def _lookup(tree: Mapping[str, Any], path: str) -> str:
    node: Any = tree
    for part in path.split("."):
        node = node[part]
    return str(node)


@pytest.mark.parametrize("doc_type", [ComposeDocType.CI, ComposeDocType.PI, ComposeDocType.PL])
def test_ci_pi_and_pl_print_no_english_label_in_arabic(doc_type: ComposeDocType) -> None:
    html = _html(doc_type, "ar")
    heading = catalog.labels("ar")[doc_type.value.lower()]["heading"]
    assert f"<h1>{heading}</h1>" in html
    en_heading = catalog.labels("en")[doc_type.value.lower()]["heading"]
    assert en_heading not in html
    # No English label of the sections this document prints appears as a text of the page.
    body = re.sub(r"<style.*?</style>", "", html, flags=re.S)
    printed = {line.strip() for line in re.sub(r"<[^>]+>", "\n", body).split("\n")}
    english, arabic = catalog.labels("en"), catalog.labels("ar")
    sections = [*SHARED_SECTIONS, doc_type.value.lower()]
    leaked = [
        f"{path}: {value}"
        for path, value in _leaves({k: english[k] for k in sections if k in english})
        if value in printed and value != _lookup(arabic, path)
    ]
    assert leaked == []
    assert any(
        _lookup(arabic, path) in printed
        for path, _ in _leaves({k: english[k] for k in sections if k in english})
    )


# ------------------------------------------------ Arabic is offered for CI, PI and PL only


def test_arabic_is_offered_for_ci_pi_and_pl_only() -> None:
    for doc_type in ComposeDocType:
        expected = (
            ("en", "ar")
            if doc_type in (ComposeDocType.CI, ComposeDocType.PI, ComposeDocType.PL)
            else ("en",)
        )
        assert catalog.offered_languages(doc_type) == expected, doc_type


def test_arabic_is_never_picked_without_being_asked_for() -> None:
    assert catalog.automatic_language("ar") is None
    assert catalog.automatic_language("ar-SA") is None
    assert catalog.automatic_language("en") == "en"
    assert catalog.automatic_language(None) is None


# --------------------------------------- the size cap with a logo and a letterhead image


def test_arabic_with_the_largest_brand_images_fits_the_output_cap() -> None:
    # The largest brand images the service accepts (512 KiB each) as base64 data URIs. A letterhead
    # image replaces the logo in the built-in head, so the worst case there is it plus a signature.
    image = "data:image/png;base64," + "A" * (512 * 1024 * 4 // 3)
    ctx = sample_context(ComposeDocType.CI)
    ctx = ctx.model_copy(
        update={
            "master": ctx.master.model_copy(
                update={"signatory": SignatorySnap(name="A. Signer", designation="Director")}
            )
        }
    )
    view = build_view(
        ctx,
        language="ar",
        logo_data_uri=image,
        letterhead_data_uri=image,
        signature_data_uri=image,
    )
    html = render(builtin(ComposeDocType.CI).source, view, language="ar")
    assert 1_400_000 < len(html) < MAX_OUTPUT_CHARS
    english = build_view(
        ctx,
        logo_data_uri=image,
        letterhead_data_uri=image,
        signature_data_uri=image,
    )
    assert len(html) - len(render(builtin(ComposeDocType.CI).source, english)) < 450_000
