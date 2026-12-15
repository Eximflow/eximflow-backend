"""Non-hazardous cargo declaration and wood packaging declaration: the built-ins, numbering,
labels and the view keys they print (#678, ADR 0710). Hermetic."""

from __future__ import annotations

from typing import Literal

import pytest

from app.core import copy
from app.core.compose_constants import ComposeDocType
from app.core.numbering import DEFAULT_SERIES
from app.services.compose import labels as catalog
from app.services.compose.context import (
    WoodPackagingSnap,
    build_view,
    dangerous_goods_regime,
)
from app.services.compose.rendering import _NAMES, builtin, render
from app.services.compose.sample import sample_context
from app.services.compose_service import SERIES

NEW = (ComposeDocType.NON_HAZ, ComposeDocType.NWPD)


def _html(doc_type: ComposeDocType, **update: object) -> str:
    ctx = sample_context(doc_type)
    if update:
        ctx = ctx.model_copy(update={"master": ctx.master.model_copy(update=update)})
    return render(builtin(doc_type).source, build_view(ctx))


@pytest.mark.parametrize("doc_type", NEW)
def test_types_builtins_series_and_names(doc_type: ComposeDocType) -> None:
    template = builtin(doc_type)
    assert template.locale == "en"
    assert template.variant == "standard"
    assert template.name == _NAMES[doc_type]
    assert SERIES[doc_type] in DEFAULT_SERIES
    assert catalog.labels("en")["document_types"][doc_type.value] == _NAMES[doc_type]
    assert copy.DOCUMENT_TYPES[doc_type.value] == _NAMES[doc_type]
    html = _html(doc_type)
    assert "<html" in html
    assert "{{" not in html


def test_series_formats() -> None:
    assert DEFAULT_SERIES["non_hazardous_declaration"][0] == "NHD/{fy}/{seq:4}"
    assert DEFAULT_SERIES["wood_packaging_declaration"][0] == "WPD/{fy}/{seq:4}"


@pytest.mark.parametrize(
    ("mode", "regime"),
    [
        ("sea", "imdg"),
        ("air", "iata_dgr"),
        ("road", "adr"),
        ("rail", "rid"),
        ("multimodal", "generic"),
        ("courier", "generic"),
        (None, "generic"),
    ],
)
def test_regime_follows_the_mode(mode: str | None, regime: str) -> None:
    assert dangerous_goods_regime(mode) == regime
    html = _html(ComposeDocType.NON_HAZ, mode=mode)
    assert "not dangerous goods under" in html
    if regime == "generic":
        assert "applicable to the mode of transport" in html


def test_non_haz_prints_the_goods_and_the_regime() -> None:
    html = _html(ComposeDocType.NON_HAZ)
    assert "IMDG Code" in html
    for text in ("acetone", "toluene", "291411", "290230"):
        assert text not in html.lower()
    for text in ("Cotton T-shirts", "610910", "Cotton towels", "630260"):
        assert text in html
    for text in ("Acetone 99.5%", "291411", "Toluene"):
        assert text in _html(ComposeDocType.CI)
    for text in ("800 CT", "125 CT"):
        assert text in html
    assert "NON-HAZARDOUS CARGO DECLARATION" in html
    air = _html(ComposeDocType.NON_HAZ, mode="air")
    assert "IATA Dangerous Goods Regulations" in air
    assert "IMDG" not in air


@pytest.mark.parametrize(
    ("statement", "heading", "sentence"),
    [
        ("no_wood", "NON-WOOD PACKING DECLARATION", "no wood packaging material is used"),
        ("ispm15_treated", "(ISPM 15)", "treated and marked in accordance with ISPM 15"),
    ],
)
def test_nwpd_heading_and_statement_follow_the_statement(
    statement: Literal["no_wood", "ispm15_treated"], heading: str, sentence: str
) -> None:
    wood = WoodPackagingSnap(statement=statement)
    html = _html(ComposeDocType.NWPD, wood_packaging=wood)
    assert heading in html
    assert sentence in html


def test_nwpd_prints_the_mark_details() -> None:
    wood = WoodPackagingSnap(
        statement="ispm15_treated", treatment="HT", mark_country="IN", mark_producer="000-123"
    )
    html = _html(ComposeDocType.NWPD, wood_packaging=wood)
    assert "<td>HT</td>" in html
    assert "<td>IN</td>" in html
    assert "<td>000-123</td>" in html


def test_wood_packaging_limits() -> None:
    with pytest.raises(ValueError, match="at most 10"):
        WoodPackagingSnap(statement="no_wood", treatment="x" * 11)
    with pytest.raises(ValueError, match="at most 40"):
        WoodPackagingSnap(statement="no_wood", mark_producer="x" * 41)


@pytest.mark.parametrize("doc_type", [t for t in ComposeDocType if t is not ComposeDocType.NWPD])
def test_other_types_have_no_wood_packaging(doc_type: ComposeDocType) -> None:
    ctx = sample_context(doc_type)
    assert ctx.master.wood_packaging is None
    assert build_view(ctx)["wood_packaging"] is None


def test_nwpd_sample_is_ispm15() -> None:
    ctx = sample_context(ComposeDocType.NWPD)
    assert ctx.master.wood_packaging is not None
    assert ctx.master.wood_packaging.statement == "ispm15_treated"
