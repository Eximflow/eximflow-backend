"""Retrieval of the tariff lines a product could be (ADR 0084 amendment 2)."""

from __future__ import annotations

from dataclasses import replace
from datetime import date

import pytest

from app.rules.hs_candidates import (
    MAX_CANDIDATES,
    MAX_TERMS,
    TariffCandidate,
    candidate_ids,
    pick_candidates,
    rank_subheadings,
    search_terms,
    singular,
    sql_pattern,
)
from tests.hs_support import in_force

TODAY = date(2026, 12, 22)
SHRIMP = ["03061711", "03061719", "03061720", "03061730", "03061740", "03061750", "03061790"]


def found(
    name: str,
    description: str = "",
    *,
    on: date = TODAY,
    held: str | None = None,
    lines: list[TariffCandidate] | None = None,
) -> list[str]:
    pool = in_force(on) if lines is None else lines
    terms = search_terms([(name, 2), (description, 1)])
    return [c.code for c in pick_candidates(pool, terms, rank_subheadings(pool, terms), held)]


@pytest.mark.parametrize(
    "name",
    [
        "Frozen shrimp",
        "PRAWNS, frozen",
        "Vannamei HLSO",
        "Scampi",
        "Black tigers",
        "monodon",
        "Fenneropenaeus indicus, headless",
        "Penaeus merguiensis",
        "Metapenaeus dobsoni PUD",
    ],
)
def test_any_trade_name_brings_the_whole_subheading(name: str) -> None:
    assert found(name) == SHRIMP


@pytest.mark.parametrize(
    ("name", "codes"),
    [
        ("Haldi powder", ["09103020", "09103030"]),
        ("Jeera", ["09093129", "09093200"]),
        ("Isopropanol 99.5%", ["29051220"]),
        ("Tyres for cars", ["40111010"]),
        ("Cashews", ["08013210", "08013220"]),
    ],
)
def test_synonyms_and_plurals(name: str, codes: list[str]) -> None:
    assert found(name) == codes


@pytest.mark.parametrize("name", ["Frozen dried goods", "Black", "99.5% 25 kg", "Licorice", ""])
def test_words_that_do_not_name_the_goods_find_nothing(name: str) -> None:
    assert found(name) == []  # "Licorice" must not find rice


def test_the_name_outweighs_the_description() -> None:
    assert found("Granite slabs", "packed with wooden furniture") == ["68022390", "94036000"]


def test_the_date_selects_the_lines() -> None:
    assert found("Basmati rice", on=date(2025, 4, 30)) == ["10063010", "10063020", "10063090"]
    assert found("Basmati rice", on=date(2025, 5, 1)) == [
        "10063011", "10063012", "10063019", "10063091", "10063092", "10063099",
    ]  # fmt: skip


def test_the_present_subheading_is_always_a_candidate() -> None:
    assert found("Something else", held="291411") == ["29141100"]
    assert found("Haldi", held="291411") == ["09103020", "09103030", "29141100"]
    assert found("Haldi", held="091030") == ["09103020", "09103030"]
    assert found("Something else", held="999999") == []


def many(hs6: str, count: int, description: str) -> list[TariffCandidate]:
    base = in_force(TODAY)[0]
    return [
        replace(base, code=f"{hs6}{n:02d}", hs6=hs6, description=description, heading="")
        for n in range(count)
    ]


def test_the_limit_keeps_the_best_and_leaves_room_for_the_present_code() -> None:
    lines = [*many("111111", 25, "Widget"), *many("222222", 25, "Gadget")]
    lines[22] = replace(lines[22], description="Widget, blue")
    lines[24] = replace(lines[24], description="Widget, other")
    codes = found("Blue widget", lines=lines)
    assert len(codes) == MAX_CANDIDATES
    assert {"11111122", "11111124"} <= set(codes)
    codes = found("Blue widget", held="222222", lines=lines)
    assert [c[:6] for c in codes] == ["111111"] * 10 + ["222222"] * 10


def test_order_does_not_depend_on_the_input_order() -> None:
    lines = in_force(TODAY)
    assert found("rice, turmeric and cumin", lines=lines) == found(
        "rice, turmeric and cumin", lines=lines[::-1]
    )


def test_terms_are_bounded_and_the_sql_pattern_holds_no_text_as_written() -> None:
    terms = search_terms([(" ".join(f"word{chr(97 + n % 26)}{n}" for n in range(100)), 1)])
    assert len(terms) == MAX_TERMS
    assert sql_pattern(search_terms([("frozen", 2)])) is None
    pattern = sql_pattern(search_terms([("shrimp') OR 1=1 -- .* (x|", 2)])) or ""
    names = ["prawn", "shrimp"]
    genera = ["penaeus", "fenneropenaeus", "metapenaeus", "marsupenaeus", "parapenaeopsis"]
    either = [f"({n}|{n}s)" for n in names] + [f"({g}|{g}es)" for g in genera]
    assert pattern == rf"\m({'|'.join(either)})\M"


def test_singular_and_ids() -> None:
    words = ["berries", "boxes", "leaves", "glass", "tyres", "chassis", "gas"]
    assert [singular(w) for w in words] == [
        "berry", "box", "leaf", "glass", "tyre", "chassis", "gas",
    ]  # fmt: skip
    ids = candidate_ids(in_force(TODAY)[:3])
    assert [(k, v.code) for k, v in ids.items()] == [
        ("c1", "03061711"), ("c2", "03061719"), ("c3", "03061720"),
    ]  # fmt: skip
