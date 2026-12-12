"""Pack datum paths regulatory watch may propose changes to (#169).

A datum path is `<PACK>.<area>.<name>`, addressing one value a pack publishes:

- `<PACK>.realisation.period_months`: the general export-proceeds realisation period (months) in
  force on a date (`RealisationScheme.periods`, else `deadline_months`);
- `<PACK>.parameters.<key>`: an effective-dated `PackParameter` (ADR 0105).

The candidate list code gives the models is built here, and a proposal's target must resolve
here (with the current value read from the pack), or it is dropped. Pure: reads packs only.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation

from app.core.platform_ops_constants import ProposalKind, ProposalValueType
from app.packs.base import CountryPack, PackParameter
from app.packs.registry import GLOBAL_CODE, PACKS

REALISATION_PERIOD = "realisation.period_months"
PARAMETER_PREFIX = "parameters."
_CURRENCY = re.compile(r"^[A-Z]{3}$")


@dataclass(frozen=True, slots=True)
class PackTarget:
    key: str
    label: str
    kind: ProposalKind
    value_type: ProposalValueType
    unit: str | None
    current: str | None

    def line(self) -> str:
        unit = f" ({self.unit})" if self.unit else ""
        current = self.current if self.current is not None else "none"
        return f"- {self.key}: {self.label}{unit}; {self.value_type.value}; current {current}"


def known_pack(code: str) -> CountryPack | None:
    pack = PACKS.get(code)
    return None if pack is None or code == GLOBAL_CODE else pack


def _value_type(unit: str | None, value: str) -> ProposalValueType:
    u = (unit or "").strip()
    if u == "%" or u.lower() == "percent":
        return ProposalValueType.PERCENT
    if u.lower() == "days":
        return ProposalValueType.DAYS
    if u.lower() == "months":
        return ProposalValueType.MONTHS
    if _CURRENCY.match(u):
        return ProposalValueType.MONEY
    try:
        Decimal(value)
    except InvalidOperation:
        return ProposalValueType.TEXT
    return ProposalValueType.DECIMAL


def _in_force(p: PackParameter, on: date) -> bool:
    if p.effective_from is not None and on < p.effective_from:
        return False
    return p.effective_to is None or on <= p.effective_to


def _realisation(pack: CountryPack, on: date) -> PackTarget | None:
    scheme = pack.realisation
    if scheme is None or not (scheme.periods or scheme.deadline_months):
        return None
    general = [
        p
        for p in scheme.periods
        if p.currency is None
        and (p.effective_from is None or p.effective_from <= on)
        and (p.effective_to is None or on <= p.effective_to)
    ]
    months = general[0].months if general else scheme.deadline_months
    return PackTarget(
        key=f"{pack.code}.{REALISATION_PERIOD}",
        label=f"{scheme.name}: period to realise export proceeds",
        kind=ProposalKind.PARAMETER,
        value_type=ProposalValueType.MONTHS,
        unit="months",
        current=str(months) if months is not None else None,
    )


def _parameters(pack: CountryPack, on: date) -> list[PackTarget]:
    found: dict[str, PackParameter] = {}
    for p in pack.parameters:
        # The row in force on `on` wins; otherwise the first row of the key stands for it.
        if p.key not in found or (_in_force(p, on) and not _in_force(found[p.key], on)):
            found[p.key] = p
    return [
        PackTarget(
            key=f"{pack.code}.{PARAMETER_PREFIX}{p.key}",
            label=p.label,
            kind=ProposalKind.PARAMETER,
            value_type=_value_type(p.unit, p.value),
            unit=p.unit,
            current=p.value if _in_force(p, on) else None,
        )
        for p in found.values()
    ]


def pack_targets(code: str, on: date) -> list[PackTarget]:
    """Every datum path of the pack, with its value in force on `on`."""
    pack = known_pack(code)
    if pack is None:
        return []
    out: list[PackTarget] = []
    realisation = _realisation(pack, on)
    if realisation is not None:
        out.append(realisation)
    out.extend(_parameters(pack, on))
    return out


def resolve_target(key: str, on: date) -> PackTarget | None:
    """The datum at `key` with its value in force on `on`, or None if the path names nothing."""
    code, _, _ = key.partition(".")
    return next((t for t in pack_targets(code, on) if t.key == key), None)


def same_value(a: str | None, b: str | None) -> bool:
    """Equal as decimals when both are numbers, else as trimmed text."""
    if a is None or b is None:
        return a is b
    try:
        return Decimal(a.strip()) == Decimal(b.strip())
    except InvalidOperation:
        return a.strip() == b.strip()
