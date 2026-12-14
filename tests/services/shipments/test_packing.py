"""Packing-list totals and consistency checks (SHP-11, ADR 0092): pure and exact."""

from __future__ import annotations

import uuid
from decimal import Decimal

import pytest

from app.core.execution_constants import PackingCheck
from app.services.shipments.packing import (
    ContentFacts,
    LineFacts,
    Overrides,
    RowFacts,
    assess,
    row_totals,
    totals,
)

D = Decimal
L1, L2 = uuid.uuid4(), uuid.uuid4()
C1, C2 = uuid.uuid4(), uuid.uuid4()


def line(line_id: uuid.UUID = L1, no: int = 1, **kw: object) -> LineFacts:
    base: dict[str, object] = {
        "id": line_id,
        "line_no": no,
        "quantity": D("20000"),
        "quantity_unit": "KGM",
        "packages_count": 800,
        "net_weight": D("20000"),
        "gross_weight": D("20400"),
        "weight_unit": "KGM",
    }
    base.update(kw)
    return LineFacts(**base)  # type: ignore[arg-type]


def row(frm: int = 1, to: int = 800, line_id: uuid.UUID = L1, **kw: object) -> RowFacts:
    base: dict[str, object] = {
        "shipment_line_id": line_id,
        "container_id": None,
        "package_from": frm,
        "package_to": to,
        "quantity_per_package": D("25"),
        "quantity_unit": "KGM",
        "net_weight_per_package": D("25"),
        "gross_weight_per_package": D("25.5"),
        "weight_unit": "KGM",
    }
    base.update(kw)
    return RowFacts(**base)  # type: ignore[arg-type]


# ---------------------------------------------------------------- totals


def test_row_totals_multiply_per_package_values() -> None:
    t = row_totals(row(1, 40))
    assert t.count == 40
    assert t.quantity == D("1000.0000")
    assert t.net_kg == D("1000.0000")
    assert t.gross_kg == D("1020.0000")
    assert t.volume_m3 is None


def test_dimensions_in_cm_give_cubic_metres() -> None:
    t = row_totals(
        row(1, 10, length=D("120"), width=D("80"), height=D("100"), dimension_unit="CMT")
    )
    assert t.volume_m3 == D("9.6000")


def test_dimensions_in_inches_are_exact_then_rounded() -> None:
    t = row_totals(row(1, 1, length=D("10"), width=D("10"), height=D("10"), dimension_unit="INH"))
    # 1000 in³ = 0.016387064 m³
    assert t.volume_m3 == D("0.0164")


def test_explicit_volume_in_litres_and_weights_in_pounds() -> None:
    t = row_totals(
        row(
            1,
            2,
            volume_per_package=D("500"),
            volume_unit="LTR",
            net_weight_per_package=D("100"),
            gross_weight_per_package=D("110"),
            weight_unit="LBR",
        )
    )
    assert t.volume_m3 == D("1.0000")
    assert t.net_kg == D("90.7185")
    assert t.gross_kg == D("99.7903")


def test_totals_are_none_when_a_row_lacks_the_value() -> None:
    t = totals(
        [
            row_totals(row(1, 10)),
            row_totals(row(11, 20, net_weight_per_package=None, gross_weight_per_package=None)),
        ]
    )
    assert t.packages == 20
    assert t.net_kg is None
    assert t.gross_kg is None
    assert t.volume_m3 is None
    assert totals([]).packages == 0


# ---------------------------------------------------------------- checks


def test_a_consistent_list_can_be_finalized() -> None:
    a = assess([row()], [line()], [])
    assert a.checks == ()
    assert a.can_finalize
    assert a.computed.packages == 800
    assert a.computed.gross_kg == D("20400.0000")


def test_an_empty_list_blocks() -> None:
    a = assess([], [line()], [])
    assert [c.code for c in a.checks] == [PackingCheck.NO_PACKAGES]
    assert not a.can_finalize


def test_line_packages_and_unpacked_lines_block() -> None:
    a = assess([row(1, 700)], [line(), line(L2, 2, packages_count=None)], [])
    found = {(c.code, c.data.get("line_no")) for c in a.checks}
    assert (PackingCheck.LINE_PACKAGES_MISMATCH, 1) in found
    assert (PackingCheck.LINE_PACKAGES_MISMATCH, 2) in found
    assert not a.can_finalize
    first = next(c for c in a.checks if c.data.get("line_no") == 1)
    assert first.data == {"line_no": 1, "expected": 800, "packed": 700}
    assert "700 packages" in first.message


def test_line_weights_must_agree_to_the_gram() -> None:
    a = assess([row(gross_weight_per_package=D("25.6"))], [line()], [])
    check = next(c for c in a.checks if c.code is PackingCheck.LINE_WEIGHT_MISMATCH)
    assert check.data["weight"] == "gross"
    assert check.data["packed_kg"] == "20480.0000"
    # 0.0005 kg apart is the same weight.
    ok = assess([row()], [line(gross_weight=D("20400.0005"))], [])
    assert PackingCheck.LINE_WEIGHT_MISMATCH not in {c.code for c in ok.checks}


def test_weights_compare_across_units() -> None:
    a = assess([row()], [line(net_weight=D("20"), gross_weight=D("20.4"), weight_unit="TNE")], [])
    assert a.can_finalize


def test_rows_without_weights_are_not_compared() -> None:
    a = assess([row(net_weight_per_package=None, gross_weight_per_package=None)], [line()], [])
    assert a.can_finalize


def test_quantity_difference_is_a_warning() -> None:
    a = assess([row(quantity_per_package=D("24"))], [line()], [])
    check = next(c for c in a.checks if c.code is PackingCheck.LINE_QUANTITY_DIFFERS)
    assert not check.blocking
    assert a.can_finalize
    # A unit that doesn't convert (bags vs kg) is not compared.
    b = assess([row(quantity_unit="H87")], [line()], [])
    assert PackingCheck.LINE_QUANTITY_DIFFERS not in {c.code for c in b.checks}


def test_container_contents_must_match_per_container_and_line() -> None:
    rows = [row(1, 400, container_id=C1), row(401, 800, container_id=C2)]
    contents = [ContentFacts(C1, L1, 400), ContentFacts(C2, L1, 400)]
    assert assess(rows, [line()], contents).can_finalize
    wrong = [ContentFacts(C1, L1, 500), ContentFacts(C2, L1, 300)]
    a = assess(rows, [line()], wrong, container_numbers={C1: "MSCU1234565", C2: None})
    mismatches = [c for c in a.checks if c.code is PackingCheck.CONTAINER_CONTENTS_MISMATCH]
    assert len(mismatches) == 2
    assert any("MSCU1234565" in c.message for c in mismatches)
    assert any("no number yet" in c.message for c in mismatches)
    assert not a.can_finalize


def test_unallocated_rows_block_once_containers_are_packed() -> None:
    rows = [row(1, 400, container_id=C1), row(401, 800)]
    a = assess(rows, [line()], [ContentFacts(C1, L1, 400)])
    assert PackingCheck.PACKAGE_UNALLOCATED in {c.code for c in a.checks}
    assert not a.can_finalize
    # No contents recorded: rows need no container.
    assert assess([row()], [line()], []).can_finalize


def test_gaps_in_package_numbers_are_a_warning() -> None:
    a = assess([row(3, 402), row(410, 809)], [line()], [])
    gap = next(c for c in a.checks if c.code is PackingCheck.PACKAGE_NUMBER_GAP)
    assert gap.data["missing"] == ["1-2", "403-409"]
    assert not gap.blocking
    assert a.can_finalize
    single = assess([row(2, 801)], [line()], [])
    assert next(c for c in single.checks if c.code is PackingCheck.PACKAGE_NUMBER_GAP).data[
        "missing"
    ] == ["1"]


@pytest.mark.parametrize(
    "override", [Overrides(gross_kg=D("19999.9999")), Overrides(net_kg=D("20400.0001"))]
)
def test_single_override_cannot_put_gross_below_net(override: Overrides) -> None:
    result = assess([row()], [line()], [], overrides=override)
    assert not result.can_finalize
    assert [c.code for c in result.checks if c.blocking] == [PackingCheck.GROSS_TOTAL_BELOW_NET]
    assert assess([row()], [line()], [], overrides=Overrides(gross_kg=D("20000"))).can_finalize


def test_declared_totals_override_and_are_reported() -> None:
    a = assess([row()], [line()], [], overrides=Overrides(gross_kg=D("20450")))
    assert a.declared.gross_kg == D("20450")
    assert a.computed.gross_kg == D("20400.0000")
    check = next(c for c in a.checks if c.code is PackingCheck.TOTAL_OVERRIDDEN)
    assert not check.blocking
    same = assess([row()], [line()], [], overrides=Overrides(gross_kg=D("20400")))
    assert PackingCheck.TOTAL_OVERRIDDEN not in {c.code for c in same.checks}
    unknown = assess(
        [row(net_weight_per_package=None, gross_weight_per_package=None)],
        [line()],
        [],
        overrides=Overrides(volume_m3=D("33")),
    )
    assert any(
        c.code is PackingCheck.TOTAL_OVERRIDDEN and c.data["computed"] is None
        for c in unknown.checks
    )


@pytest.mark.parametrize("count", [1, 7, 800])
def test_totals_equal_count_times_per_package(count: int) -> None:
    t = row_totals(row(1, count, gross_weight_per_package=D("12.3456")))
    assert t.gross_kg == (D("12.3456") * count).quantize(D("0.0001"))
