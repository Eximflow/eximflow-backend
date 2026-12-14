"""The packing list's derived values and consistency checks (SHP-11, ADR 0092). Pure, no I/O.

A packing list is a set of package ranges (packages 1-40 of cargo line 1, 25 kg bags, batch B7, in
container MSCU…). From them come per-row and grand totals (weights in kg, volume in m³; `None`
where a row lacks the value) and the checks that keep the list consistent with the cargo lines and
the container contents:

blocking (stop `finalize`)
    no_packages, line_packages_mismatch (a line's packages ≠ its rows; a line with no rows),
    line_weight_mismatch (a line's net or gross weight ≠ its rows), container_contents_mismatch
    (per container and line), package_unallocated (containers are packed but a row has none)
warning
    package_number_gap, line_quantity_differs, total_overridden
"""

from __future__ import annotations

import itertools
import uuid
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from app.core import copy
from app.core.execution_constants import BLOCKING_PACKING_CHECKS, PackingCheck
from app.validators.units import IncompatibleUnitsError, convert

PLACES = Decimal("0.0001")
# Weights agree when equal to the gram, volumes to the litre.
WEIGHT_TOLERANCE = Decimal("0.001")


@dataclass(frozen=True)
class RowFacts:
    shipment_line_id: uuid.UUID
    container_id: uuid.UUID | None
    package_from: int
    package_to: int
    quantity_per_package: Decimal | None = None
    quantity_unit: str | None = None
    net_weight_per_package: Decimal | None = None
    gross_weight_per_package: Decimal | None = None
    weight_unit: str | None = None
    length: Decimal | None = None
    width: Decimal | None = None
    height: Decimal | None = None
    dimension_unit: str | None = None
    volume_per_package: Decimal | None = None
    volume_unit: str | None = None

    @property
    def count(self) -> int:
        return self.package_to - self.package_from + 1


@dataclass(frozen=True)
class LineFacts:
    id: uuid.UUID
    line_no: int
    quantity: Decimal
    quantity_unit: str
    packages_count: int | None
    net_weight: Decimal | None
    gross_weight: Decimal | None
    weight_unit: str | None


@dataclass(frozen=True)
class ContentFacts:
    container_id: uuid.UUID
    shipment_line_id: uuid.UUID
    packages_count: int


@dataclass(frozen=True)
class RowTotals:
    count: int
    quantity: Decimal | None
    net_kg: Decimal | None
    gross_kg: Decimal | None
    volume_m3: Decimal | None


@dataclass(frozen=True)
class Totals:
    packages: int
    net_kg: Decimal | None
    gross_kg: Decimal | None
    volume_m3: Decimal | None


@dataclass(frozen=True)
class Overrides:
    net_kg: Decimal | None = None
    gross_kg: Decimal | None = None
    volume_m3: Decimal | None = None


@dataclass(frozen=True)
class Check:
    code: PackingCheck
    message: str
    data: dict[str, Any] = field(default_factory=dict)

    @property
    def blocking(self) -> bool:
        return self.code in BLOCKING_PACKING_CHECKS


@dataclass(frozen=True)
class Assessment:
    rows: tuple[RowTotals, ...]
    computed: Totals
    declared: Totals
    checks: tuple[Check, ...]

    @property
    def can_finalize(self) -> bool:
        return not any(c.blocking for c in self.checks)


def _q(value: Decimal) -> Decimal:
    return value.quantize(PLACES, rounding=ROUND_HALF_UP)


def _kg(value: Decimal | None, unit: str | None) -> Decimal | None:
    if value is None or unit is None:
        return None
    return convert(value, unit, "KGM")


def row_totals(row: RowFacts) -> RowTotals:
    n = Decimal(row.count)
    quantity = row.quantity_per_package * n if row.quantity_per_package is not None else None
    net = _kg(row.net_weight_per_package, row.weight_unit)
    gross = _kg(row.gross_weight_per_package, row.weight_unit)
    volume: Decimal | None = None
    if (
        row.length is not None
        and row.width is not None
        and row.height is not None
        and row.dimension_unit is not None
    ):
        volume = (
            convert(row.length, row.dimension_unit, "MTR")
            * convert(row.width, row.dimension_unit, "MTR")
            * convert(row.height, row.dimension_unit, "MTR")
        )
    elif row.volume_per_package is not None and row.volume_unit is not None:
        volume = convert(row.volume_per_package, row.volume_unit, "MTQ")
    return RowTotals(
        count=row.count,
        quantity=_q(quantity) if quantity is not None else None,
        net_kg=_q(net * n) if net is not None else None,
        gross_kg=_q(gross * n) if gross is not None else None,
        volume_m3=_q(volume * n) if volume is not None else None,
    )


def _sum(values: Iterable[Decimal | None]) -> Decimal | None:
    items = list(values)
    if not items or any(v is None for v in items):
        return None
    return _q(sum((v for v in items if v is not None), Decimal(0)))


def totals(rows: Sequence[RowTotals]) -> Totals:
    return Totals(
        packages=sum(r.count for r in rows),
        net_kg=_sum(r.net_kg for r in rows),
        gross_kg=_sum(r.gross_kg for r in rows),
        volume_m3=_sum(r.volume_m3 for r in rows),
    )


def _differs(a: Decimal, b: Decimal) -> bool:
    return abs(a - b) >= WEIGHT_TOLERANCE


def assess(
    rows: Sequence[RowFacts],
    lines: Sequence[LineFacts],
    contents: Sequence[ContentFacts],
    *,
    overrides: Overrides | None = None,
    container_numbers: Mapping[uuid.UUID, str | None] | None = None,
) -> Assessment:
    """Totals and checks of a packing list against the shipment's lines and container contents."""
    per_row = tuple(row_totals(r) for r in rows)
    computed = totals(per_row)
    o = overrides or Overrides()
    declared = Totals(
        packages=computed.packages,
        net_kg=o.net_kg if o.net_kg is not None else computed.net_kg,
        gross_kg=o.gross_kg if o.gross_kg is not None else computed.gross_kg,
        volume_m3=o.volume_m3 if o.volume_m3 is not None else computed.volume_m3,
    )
    checks: list[Check] = []
    if not rows:
        checks.append(Check(PackingCheck.NO_PACKAGES, copy.PACKING_CHECKS["no_packages"]))
    checks.extend(_line_checks(rows, per_row, lines))
    checks.extend(_container_checks(rows, lines, contents, container_numbers or {}))
    checks.extend(_gaps(rows))
    # A single override must also agree with the other total calculated from the rows.
    if (
        declared.gross_kg is not None
        and declared.net_kg is not None
        and declared.gross_kg < declared.net_kg
    ):
        checks.append(
            Check(
                PackingCheck.GROSS_TOTAL_BELOW_NET,
                copy.PACKING_CHECKS["gross_total_below_net"],
            )
        )
    checks.extend(_override_checks(computed, o))
    return Assessment(per_row, computed, declared, tuple(checks))


def _line_checks(
    rows: Sequence[RowFacts], per_row: Sequence[RowTotals], lines: Sequence[LineFacts]
) -> list[Check]:
    by_line: dict[uuid.UUID, list[tuple[RowFacts, RowTotals]]] = defaultdict(list)
    for row, t in zip(rows, per_row, strict=True):
        by_line[row.shipment_line_id].append((row, t))
    out: list[Check] = []
    t_ = copy.PACKING_CHECKS
    for line in sorted(lines, key=lambda x: x.line_no):
        items = by_line.get(line.id, [])
        if rows and not items:
            out.append(
                Check(
                    PackingCheck.LINE_PACKAGES_MISMATCH,
                    t_["line_not_packed"].format(line=line.line_no),
                    {"line_no": line.line_no, "expected": line.packages_count, "packed": 0},
                )
            )
            continue
        if not items:
            continue
        packed = sum(t.count for _, t in items)
        if line.packages_count is not None and packed != line.packages_count:
            out.append(
                Check(
                    PackingCheck.LINE_PACKAGES_MISMATCH,
                    t_["line_packages"].format(
                        line=line.line_no, packed=packed, expected=line.packages_count
                    ),
                    {"line_no": line.line_no, "expected": line.packages_count, "packed": packed},
                )
            )
        for label, attr, value in (
            ("net", "net_kg", line.net_weight),
            ("gross", "gross_kg", line.gross_weight),
        ):
            line_kg = _kg(value, line.weight_unit)
            row_kg = _sum(getattr(t, attr) for _, t in items)
            if line_kg is not None and row_kg is not None and _differs(line_kg, row_kg):
                out.append(
                    Check(
                        PackingCheck.LINE_WEIGHT_MISMATCH,
                        t_["line_weight"].format(
                            line=line.line_no,
                            kind=label,
                            packed=_plain(row_kg),
                            expected=_plain(_q(line_kg)),
                        ),
                        {
                            "line_no": line.line_no,
                            "weight": label,
                            "expected_kg": str(_q(line_kg)),
                            "packed_kg": str(row_kg),
                        },
                    )
                )
        quantity = _line_quantity(line, [r for r, _ in items])
        if quantity is not None and quantity != line.quantity:
            out.append(
                Check(
                    PackingCheck.LINE_QUANTITY_DIFFERS,
                    t_["line_quantity"].format(
                        line=line.line_no,
                        packed=_plain(quantity),
                        expected=_plain(line.quantity),
                        unit=line.quantity_unit,
                    ),
                    {
                        "line_no": line.line_no,
                        "expected": str(line.quantity),
                        "packed": str(quantity),
                        "unit": line.quantity_unit,
                    },
                )
            )
    return out


def _line_quantity(line: LineFacts, rows: Sequence[RowFacts]) -> Decimal | None:
    """The rows' total quantity in the line's unit, when every row states one we can convert."""
    total = Decimal(0)
    for row in rows:
        if row.quantity_per_package is None or row.quantity_unit is None:
            return None
        try:
            each = convert(row.quantity_per_package, row.quantity_unit, line.quantity_unit)
        except (IncompatibleUnitsError, ValueError):
            return None
        total += each * row.count
    return _q(total)


def _container_checks(
    rows: Sequence[RowFacts],
    lines: Sequence[LineFacts],
    contents: Sequence[ContentFacts],
    numbers: Mapping[uuid.UUID, str | None],
) -> list[Check]:
    if not contents:
        return []
    t_ = copy.PACKING_CHECKS
    line_no = {line.id: line.line_no for line in lines}
    out: list[Check] = []
    unallocated = sorted({r.package_from for r in rows if r.container_id is None})
    if unallocated:
        out.append(
            Check(
                PackingCheck.PACKAGE_UNALLOCATED,
                t_["unallocated"].format(count=len(unallocated)),
                {"package_from": unallocated[:20]},
            )
        )
    packed: dict[tuple[uuid.UUID, uuid.UUID], int] = defaultdict(int)
    for row in rows:
        if row.container_id is not None:
            packed[(row.container_id, row.shipment_line_id)] += row.count
    stuffed: dict[tuple[uuid.UUID, uuid.UUID], int] = defaultdict(int)
    for c in contents:
        stuffed[(c.container_id, c.shipment_line_id)] += c.packages_count
    for key in sorted(set(packed) | set(stuffed), key=lambda k: (str(k[0]), line_no.get(k[1], 0))):
        if packed.get(key, 0) == stuffed.get(key, 0):
            continue
        container, line = key
        label = numbers.get(container) or copy.PACKING_CHECKS["container_unnumbered"]
        out.append(
            Check(
                PackingCheck.CONTAINER_CONTENTS_MISMATCH,
                t_["container_contents"].format(
                    container=label,
                    line=line_no.get(line, "?"),
                    packed=packed.get(key, 0),
                    stuffed=stuffed.get(key, 0),
                ),
                {
                    "container_id": str(container),
                    "line_no": line_no.get(line),
                    "packed": packed.get(key, 0),
                    "stuffed": stuffed.get(key, 0),
                },
            )
        )
    return out


def _gaps(rows: Sequence[RowFacts]) -> list[Check]:
    ranges = sorted((r.package_from, r.package_to) for r in rows)
    if not ranges:
        return []
    missing: list[str] = []
    if ranges[0][0] > 1:
        missing.append(_span(1, ranges[0][0] - 1))
    for (_, a_to), (b_from, _) in itertools.pairwise(ranges):
        if b_from > a_to + 1:
            missing.append(_span(a_to + 1, b_from - 1))
    if not missing:
        return []
    return [
        Check(
            PackingCheck.PACKAGE_NUMBER_GAP,
            copy.PACKING_CHECKS["gap"].format(missing=", ".join(missing[:5])),
            {"missing": missing[:20]},
        )
    ]


def _span(a: int, b: int) -> str:
    return str(a) if a == b else f"{a}-{b}"


def _override_checks(computed: Totals, o: Overrides) -> list[Check]:
    out: list[Check] = []
    for label, given, calc in (
        ("net weight (kg)", o.net_kg, computed.net_kg),
        ("gross weight (kg)", o.gross_kg, computed.gross_kg),
        ("volume (m³)", o.volume_m3, computed.volume_m3),
    ):
        if given is None or (calc is not None and not _differs(given, calc)):
            continue
        out.append(
            Check(
                PackingCheck.TOTAL_OVERRIDDEN,
                copy.PACKING_CHECKS["override"].format(
                    total=label,
                    declared=_plain(given),
                    computed=_plain(calc) if calc is not None else "-",
                ),
                {
                    "total": label,
                    "declared": str(given),
                    "computed": str(calc) if calc is not None else None,
                },
            )
        )
    return out


def _plain(value: Decimal) -> str:
    text = format(value.normalize(), "f")
    return text
