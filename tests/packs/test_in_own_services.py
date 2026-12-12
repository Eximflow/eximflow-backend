"""#224: India's rules for taxing EximFlow's own services, and the destination notes (ADR 0437)."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
import yaml

from app.packs._global import own_services as g
from app.packs.facts import FactStatus
from app.packs.in_ import own_services as india
from app.packs.in_.facts import LUT_LEGEND
from app.packs.registry import get_pack

ROOT = Path(__file__).resolve().parents[2]
REGISTER = ROOT / "docs/reference/verify_register.yaml"
ON = date(2026, 12, 12)


def _anchors() -> list[tuple[str, str]]:
    raw = yaml.safe_load(REGISTER.read_text(encoding="utf-8"))
    return [(a["path"], a["text"]) for i in raw["items"] for a in i["anchors"] if "path" in a]


def test_every_datum_is_to_verify_with_an_official_source() -> None:
    assert set(india.DATA) >= {
        "rate",
        "sac",
        "domestic_place_of_supply",
        "export_of_services",
        "rounding",
        "lut_validity",
    }
    for key, prov in india.DATA.items():
        assert prov.status is FactStatus.TO_VERIFY, key
        assert prov.verify
        assert all(s.startswith("https://") and "(read 2026-12-12)" in s for s in prov.sources)
    for note in g.DESTINATION_NOTES:
        assert note.status is FactStatus.TO_VERIFY


@pytest.mark.parametrize(
    "path", ["app/packs/in_/own_services.py", "app/packs/_global/own_services.py"]
)
def test_every_note_to_verify_has_a_register_entry(path: str) -> None:
    lines = [
        ln for ln in (ROOT / path).read_text(encoding="utf-8").splitlines() if "TODO(verify)" in ln
    ]
    assert lines
    anchors = [text for p, text in _anchors() if p == path]
    for line in lines:
        assert any(text in line for text in anchors), line


def test_rates_and_sac_candidates() -> None:
    assert (india.CGST.rate, india.SGST.rate, india.IGST.rate) == (
        Decimal("9"),
        Decimal("9"),
        Decimal("18"),
    )
    assert india.CGST.rate + india.SGST.rate == india.IGST.rate
    assert india.SAC_CODE_CANDIDATES == ("998314", "998315", "997331")


def test_export_reuses_the_verified_lut_treatment() -> None:
    lut = india.export_lut()
    assert lut.code == "EXPORT_LUT"
    assert lut.legend == LUT_LEGEND
    assert lut.status is FactStatus.VERIFIED


def test_seller_rules_are_found_by_pack_code_only_for_india() -> None:
    rules = g.own_services_rules(get_pack("IN").code)
    assert rules is india.RULES
    for code in ("US", "DE", "GB", "AE", "_global", "ZZ"):
        assert g.own_services_rules(get_pack(code).code) is None


@pytest.mark.parametrize(
    ("subdivision", "state"),
    [
        ("IN-27", "27"),
        ("IN-MH", "27"),
        ("in-ka", "29"),
        ("IN-7", "07"),
        ("IN-99", None),
        (None, None),
    ],
)
def test_subdivision_to_gst_state(subdivision: str | None, state: str | None) -> None:
    assert india._subdivision_state(subdivision) == state


@pytest.mark.parametrize(
    ("pack_code", "applies"),
    [
        ("EU", g.NoteApplies.BUYER_UNREGISTERED),
        ("GB", g.NoteApplies.BUYER_UNREGISTERED),
        ("SA", g.NoteApplies.ALWAYS),
        ("AE", g.NoteApplies.ALWAYS),
        ("PH", g.NoteApplies.ALWAYS),
    ],
)
def test_destination_notes(pack_code: str, applies: g.NoteApplies) -> None:
    (note,) = g.destination_notes(pack_code, pack_code, ON)
    assert note.applies is applies
    assert note.flag == g.FLAG_REGISTRATION_REVIEW
    if pack_code in ("EU", "GB"):
        assert note.wording == "Reverse charge: the customer accounts for VAT"


def test_no_destination_note_elsewhere() -> None:
    for code in ("US", "CN", "_global"):
        assert g.destination_notes(code, get_pack(code).code, ON) == ()


def test_northern_ireland_gets_the_uk_note_not_the_eu_one() -> None:
    assert get_pack("XI").code == "EU"
    (xi,) = g.destination_notes("XI", "EU", ON)
    (gb,) = g.destination_notes("GB", "GB", ON)
    (eu,) = g.destination_notes("DE", "EU", ON)
    assert xi.pack_code == "XI"
    assert (xi.applies, xi.flag, xi.wording, xi.provenance) == (
        gb.applies,
        gb.flag,
        gb.wording,
        gb.provenance,
    )
    assert eu.pack_code == "EU"


@pytest.mark.parametrize(
    ("day", "start"),
    [
        (date(2026, 4, 1), date(2026, 4, 1)),
        (date(2026, 3, 31), date(2025, 4, 1)),
        (date(2027, 1, 15), date(2026, 4, 1)),
    ],
)
def test_financial_year_start(day: date, start: date) -> None:
    assert india.financial_year_start(day) == start


def test_lut_current() -> None:
    assert india.lut_current("AD1", date(2026, 4, 1), ON)
    assert not india.lut_current("AD1", date(2025, 4, 1), ON)
    assert not india.lut_current("AD1", date(2026, 12, 13), ON)
    assert not india.lut_current(None, date(2026, 4, 1), ON)
    assert not india.lut_current("AD1", None, ON)


def test_export_treatments_are_the_verified_pack_ones() -> None:
    assert india.export_igst_paid().code == "EXPORT_IGST_PAID"
    assert india.export_igst_paid().status is FactStatus.VERIFIED


def test_treatment_shape_is_checked() -> None:
    prov = india.RATE_PROVENANCE
    with pytest.raises(ValueError, match="flags"):
        g.OwnServicesTreatment(
            treatment_code="X",
            components=(),
            legend=None,
            buyer_id_required=None,
            place_of_supply="IN",
            sac_code_candidates=(),
            flags=("blocked",),
            facts=(prov,),
        )
    with pytest.raises(ValueError, match="facts"):
        g.OwnServicesTreatment(
            treatment_code="X",
            components=(),
            legend=None,
            buyer_id_required=None,
            place_of_supply="IN",
            sac_code_candidates=(),
            flags=(),
            facts=(),
        )
    with pytest.raises(ValueError, match="rate"):
        g.OwnServicesTaxComponent("CGST", Decimal("0"))
