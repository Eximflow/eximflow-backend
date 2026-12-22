"""Load the global reference data from `app/seed/reference/*.csv` into Postgres.

Every row is validated before anything is written; the write is an idempotent upsert by primary
key (re-running changes nothing). Rows that disappear from a file are left in place: other tables
may reference them, and retiring a code is a deliberate migration, not a side effect of a reload.
Sources and licences: docs/reference/DATA_SOURCES.md.
"""

from __future__ import annotations

import csv
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from itertools import pairwise
from pathlib import Path
from typing import Annotated, ClassVar, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.reference_constants import (
    ContainerTypeGroup,
    CoordinatesSource,
    IncotermPlaceType,
    IncotermTransportScope,
    PortFunction,
    UnitKind,
)
from app.core.text import ascii_fold
from app.db.base import Base
from app.models.reference import (
    ContainerType,
    Country,
    Currency,
    HsChapter,
    HsHeading,
    HsSection,
    ImdgClass,
    Incoterm,
    PackageType,
    Port,
    TariffLine,
    Unit,
)
from app.packs.registry import get_pack
from app.repositories.reference import ReferenceSeedRepository, UpsertResult
from app.services.calendars.ports import coordinates_time_zone

DATA_DIR = Path(__file__).parent / "reference"

Record = dict[str, object]
Text = Annotated[str, StringConstraints(min_length=1, max_length=200)]


class SeedDataError(ValueError):
    """A reference CSV is malformed. Nothing has been written when this is raised."""


# ------------------------------------------------------------------------------------ parsers

# UN/LOCODE function classifier: position (0-based) -> the function it flags (Rec 16, annex).
_FUNCTION_POSITIONS: Mapping[int, tuple[str, PortFunction]] = {
    0: ("1", PortFunction.SEAPORT),
    1: ("2", PortFunction.RAIL),
    2: ("3", PortFunction.ROAD),
    3: ("4", PortFunction.AIRPORT),
    5: ("6", PortFunction.ICD),
}


def parse_port_functions(function_code: str) -> frozenset[PortFunction]:
    """'1-3--6--' -> {seaport, road, icd}. Other positions (postal, fixed transport, border
    crossing) are ignored."""
    if len(function_code) != 8:
        raise ValueError(f"function code must have 8 positions: {function_code!r}")
    return frozenset(
        fn for pos, (flag, fn) in _FUNCTION_POSITIONS.items() if function_code[pos] == flag
    )


class SeedRow(BaseModel):
    """One CSV line. Empty cells become None; `to_record` gives the table columns."""

    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)
    key_fields: ClassVar[tuple[str, ...]] = ("code",)

    @model_validator(mode="before")
    @classmethod
    def _blank_is_none(cls, data: object) -> object:
        if isinstance(data, dict):
            return {k: (None if v == "" else v) for k, v in data.items()}
        return data

    def key(self) -> tuple[object, ...]:
        return tuple(getattr(self, f) for f in self.key_fields)

    def to_record(self) -> Record:
        return self.model_dump(mode="python")


class CurrencyRow(SeedRow):
    code: str = Field(pattern=r"^[A-Z]{3}$")
    numeric: str | None = Field(default=None, pattern=r"^[0-9]{3}$")
    name: Text
    minor_units: int | None = Field(default=None, ge=0, le=4)


class CountryRow(SeedRow):
    key_fields: ClassVar[tuple[str, ...]] = ("iso2",)

    iso2: str = Field(pattern=r"^[A-Z]{2}$")
    iso3: str = Field(pattern=r"^[A-Z]{3}$")
    numeric: str | None = Field(default=None, pattern=r"^[0-9]{3}$")
    name: Text
    region: Text | None = None
    subregion: Text | None = None
    default_currency: str | None = Field(default=None, pattern=r"^[A-Z]{3}$")
    eu_member: bool
    phone_prefix: str | None = Field(default=None, pattern=r"^\+[0-9]{1,4}(-[0-9]{1,4})?$")


class PortRow(SeedRow):
    key_fields: ClassVar[tuple[str, ...]] = ("unlocode",)

    unlocode: str = Field(pattern=r"^[A-Z]{2}[A-Z2-9]{3}$")
    name: Text
    name_ascii: Text
    country_code: str = Field(pattern=r"^[A-Z]{2}$")
    subdivision: str | None = Field(default=None, pattern=r"^[A-Z0-9]{1,3}$")
    function_code: str = Field(pattern=r"^[0-9A-B-]{8}$")
    iata_code: str | None = Field(default=None, pattern=r"^[A-Z0-9]{3}$")
    status: str | None = Field(default=None, pattern=r"^[A-Z]{2}$")
    latitude: Decimal | None = Field(default=None, ge=-90, le=90, decimal_places=5)
    longitude: Decimal | None = Field(default=None, ge=-180, le=180, decimal_places=5)
    coordinates_source: CoordinatesSource | None = None

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        if self.unlocode[:2] != self.country_code:
            raise ValueError("UN/LOCODE must start with the country code")
        has = [self.latitude is not None, self.longitude is not None]
        if len(set([*has, self.coordinates_source is not None])) != 1:
            raise ValueError("latitude, longitude and coordinates_source go together")
        return self

    def to_record(self) -> Record:
        record = super().to_record()
        functions = parse_port_functions(self.function_code)
        record["name_ascii"] = ascii_fold(self.name_ascii)
        record["coordinates_source"] = (
            self.coordinates_source.value if self.coordinates_source else None
        )
        record["time_zone"] = (
            coordinates_time_zone(float(self.latitude), float(self.longitude), self.country_code)
            if self.latitude is not None and self.longitude is not None
            else None
        )
        record.update(
            is_seaport=PortFunction.SEAPORT in functions,
            is_rail=PortFunction.RAIL in functions,
            is_road=PortFunction.ROAD in functions,
            is_airport=PortFunction.AIRPORT in functions,
            is_icd=PortFunction.ICD in functions,
        )
        return record


class IncotermRow(SeedRow):
    code: str = Field(pattern=r"^[A-Z]{3}$")
    name: Text
    version: str = Field(pattern=r"^[0-9]{4}$")
    transport_scope: IncotermTransportScope
    place_type: IncotermPlaceType
    risk_transfer: Text
    cost_transfer: Text
    sort_order: int = Field(ge=1)

    def to_record(self) -> Record:
        return self.model_dump(mode="json")


class UnitRow(SeedRow):
    code: str = Field(pattern=r"^[A-Z0-9]{2,3}$")
    name: Text
    symbol: str | None = None
    kind: UnitKind
    factor_to_base: Decimal | None = Field(default=None, gt=0, decimal_places=12)
    is_base: bool

    @model_validator(mode="after")
    def _base_is_one(self) -> Self:
        if self.is_base and self.factor_to_base != 1:
            raise ValueError("a base unit has factor_to_base 1")
        return self

    def to_record(self) -> Record:
        record = super().to_record()
        record["kind"] = self.kind.value
        return record


class PackageTypeRow(SeedRow):
    code: str = Field(pattern=r"^[A-Z0-9]{2}$")
    name: Text
    numeric_code: str | None = None


class ContainerTypeRow(SeedRow):
    code: str = Field(pattern=r"^[0-9A-Z]{2}[A-Z][0-9]$")
    description: Text
    length_ft: int = Field(gt=0, le=60)
    height_ft: Decimal = Field(gt=0, le=12, decimal_places=2)
    teu: Decimal = Field(gt=0, le=3, decimal_places=2)
    type_group: ContainerTypeGroup
    is_reefer: bool
    is_open_top: bool
    is_tank: bool
    # --- #274 typical capacity (ADR 0356); empty = unknown
    max_payload_kg: Decimal | None = Field(default=None, gt=0, le=100000, decimal_places=2)
    internal_volume_cbm: Decimal | None = Field(default=None, gt=0, le=200, decimal_places=3)

    def to_record(self) -> Record:
        record = super().to_record()
        record["type_group"] = self.type_group.value
        return record


class ImdgClassRow(SeedRow):
    code: str = Field(pattern=r"^[1-9](\.[1-6])?$")
    class_number: int = Field(ge=1, le=9)
    parent_code: str | None = Field(default=None, pattern=r"^[1-9]$")
    name: Text
    description: Text

    @model_validator(mode="after")
    def _hierarchy(self) -> Self:
        if self.code[0] != str(self.class_number):
            raise ValueError("code must start with its class number")
        expected_parent = self.code[0] if "." in self.code else None
        if self.parent_code != expected_parent:
            raise ValueError("a division's parent is its class; a class has no parent")
        return self


class HsSectionRow(SeedRow):
    code: str = Field(pattern=r"^[IVX]{1,5}$")
    number: int = Field(ge=1, le=21)
    description: Text


class HsChapterRow(SeedRow):
    code: str = Field(pattern=r"^[0-9]{2}$")
    section_code: str = Field(pattern=r"^[IVX]{1,5}$")
    description: Text


class HsHeadingRow(SeedRow):
    code: str = Field(pattern=r"^[0-9]{4}$")
    chapter_code: str = Field(pattern=r"^[0-9]{2}$")
    description: Text

    @model_validator(mode="after")
    def _in_chapter(self) -> Self:
        if self.code[:2] != self.chapter_code:
            raise ValueError("a heading's first two digits are its chapter")
        return self


class TariffLineRow(SeedRow):
    """A national tariff line (ADR 0084). The country's pack must accept the code (digit count,
    chapter); the description is our own paraphrase (ADR 0018)."""

    key_fields: ClassVar[tuple[str, ...]] = ("country", "code", "valid_from")

    country: str = Field(pattern=r"^[A-Z]{2}$")
    code: str = Field(pattern=r"^[0-9]{6,12}$")
    # The first day the line is confirmed in force, and its last day (empty: still in force).
    valid_from: date
    valid_to: date | None = None
    schedule: Text
    description: Text
    unit: str | None = Field(default=None, pattern=r"^[A-Z0-9]{2,3}$")
    edition: Text

    @field_validator("code")
    @classmethod
    def _pack_accepts_the_code(cls, code: str, info: ValidationInfo) -> str:
        country = info.data.get("country")
        if country is not None:  # else the country's own error is reported
            result = get_pack(country).validate_tariff_code(code)
            if not result.ok:
                raise ValueError(f"{country} pack refuses {code}: {result.message}")
        return code

    @model_validator(mode="after")
    def _period(self) -> Self:
        if self.valid_to is not None and self.valid_to < self.valid_from:
            raise ValueError("valid_to is before valid_from")
        return self

    def to_record(self) -> Record:
        record = super().to_record()
        record["hs6"] = self.code[:6]
        return record


@dataclass(frozen=True)
class Dataset:
    filename: str
    model: type[Base]
    row: type[SeedRow]

    @property
    def table(self) -> str:
        return str(self.model.__tablename__)


# Foreign-key order: parents first.
DATASETS: tuple[Dataset, ...] = (
    Dataset("currencies.csv", Currency, CurrencyRow),
    Dataset("countries.csv", Country, CountryRow),
    Dataset("ports.csv", Port, PortRow),
    Dataset("incoterms.csv", Incoterm, IncotermRow),
    Dataset("units.csv", Unit, UnitRow),
    Dataset("package_types.csv", PackageType, PackageTypeRow),
    Dataset("container_types.csv", ContainerType, ContainerTypeRow),
    Dataset("imdg_classes.csv", ImdgClass, ImdgClassRow),
    Dataset("hs_sections.csv", HsSection, HsSectionRow),
    Dataset("hs_chapters.csv", HsChapter, HsChapterRow),
    Dataset("hs_headings.csv", HsHeading, HsHeadingRow),
    Dataset("tariff_lines.csv", TariffLine, TariffLineRow),
)


def read_rows(dataset: Dataset, data_dir: Path = DATA_DIR) -> list[SeedRow]:
    """Parse and validate one CSV. Raises `SeedDataError` naming the file and line."""
    path = data_dir / dataset.filename
    rows: list[SeedRow] = []
    seen: set[tuple[object, ...]] = set()
    with path.open(encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        for line, raw in enumerate(reader, start=2):
            if None in raw or None in raw.values():
                raise SeedDataError(f"{dataset.filename} line {line}: wrong number of columns")
            try:
                row = dataset.row.model_validate(raw)
            except ValidationError as exc:
                raise SeedDataError(f"{dataset.filename} line {line}: {exc}") from exc
            if row.key() in seen:
                raise SeedDataError(f"{dataset.filename} line {line}: duplicate key {row.key()}")
            seen.add(row.key())
            rows.append(row)
    return rows


def read_all(data_dir: Path = DATA_DIR) -> dict[str, list[SeedRow]]:
    """Every dataset, validated, plus cross-file reference checks (fail before any write)."""
    data = {ds.table: read_rows(ds, data_dir) for ds in DATASETS}
    _check_references(data)
    return data


def _check_references(data: Mapping[str, list[SeedRow]]) -> None:
    def keys(table: str) -> set[object]:
        return {r.key()[0] for r in data[table]}

    checks = (
        ("countries", "default_currency", "currencies"),
        ("ports", "country_code", "countries"),
        ("imdg_classes", "parent_code", "imdg_classes"),
        ("hs_chapters", "section_code", "hs_sections"),
        ("hs_headings", "chapter_code", "hs_chapters"),
        ("tariff_lines", "country", "countries"),
        ("tariff_lines", "unit", "units"),
    )
    for table, column, parent in checks:
        known = keys(parent)
        missing = sorted(
            {str(v) for r in data[table] if (v := getattr(r, column)) is not None} - known
        )
        if missing:
            raise SeedDataError(f"{table}.{column} refers to unknown {parent}: {missing[:10]}")
    _check_tariff_lines(data)


def _check_tariff_lines(data: Mapping[str, list[SeedRow]]) -> None:
    """Every line sits under a heading we hold, and a code is one line on any given date."""
    headings = {r.key()[0] for r in data["hs_headings"]}
    rows = [r for r in data["tariff_lines"] if isinstance(r, TariffLineRow)]
    orphans = sorted({r.code for r in rows if r.code[:4] not in headings})
    if orphans:
        raise SeedDataError(f"tariff_lines have no parent in hs_headings: {orphans[:10]}")
    rows.sort(key=lambda r: (r.country, r.code, r.valid_from))
    for earlier, later in pairwise(rows):
        same = (earlier.country, earlier.code) == (later.country, later.code)
        if same and (earlier.valid_to is None or later.valid_from <= earlier.valid_to):
            raise SeedDataError(
                f"tariff_lines: {later.country} {later.code} has overlapping dates"
                f" (from {earlier.valid_from} and from {later.valid_from})"
            )


async def load_reference(
    session: AsyncSession, data_dir: Path = DATA_DIR
) -> dict[str, UpsertResult]:
    """Validate every file, then upsert every table in FK order inside the caller's transaction."""
    data = read_all(data_dir)
    repo = ReferenceSeedRepository(session)
    return {
        ds.table: await repo.upsert(ds.model, [r.to_record() for r in data[ds.table]])
        for ds in DATASETS
    }
