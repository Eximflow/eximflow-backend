"""Global reference data: countries, currencies, ports, Incoterms, units, packages, containers,
IMDG classes and the HS 2022 structure.

Not tenant data: no `tenant_id`, no RLS. The app role may only SELECT (`reference_table_sql`); the
owner role writes them through migrations and `python -m app.seed reference`. Sources and licences:
docs/reference/DATA_SOURCES.md.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from sqlalchemy import (
    CHAR,
    Boolean,
    CheckConstraint,
    Date,
    ForeignKey,
    Index,
    Numeric,
    SmallInteger,
    String,
    Text,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.core.reference_constants import (
    ContainerTypeGroup,
    CoordinatesSource,
    IncotermPlaceType,
    IncotermTransportScope,
    UnitKind,
    check_in,
)
from app.db.base import Base


class Currency(Base):
    """ISO 4217 active currencies."""

    __tablename__ = "currencies"

    code: Mapped[str] = mapped_column(CHAR(3), primary_key=True)
    numeric: Mapped[str | None] = mapped_column(CHAR(3))
    name: Mapped[str] = mapped_column(Text)
    # NULL where ISO says "N.A." (e.g. XAU gold); otherwise digits after the decimal point.
    minor_units: Mapped[int | None] = mapped_column(SmallInteger)

    __table_args__ = (
        CheckConstraint("code ~ '^[A-Z]{3}$'", name="code_format"),
        CheckConstraint("minor_units BETWEEN 0 AND 4", name="minor_units_range"),
    )


class Country(Base):
    """ISO 3166-1 countries (plus XK Kosovo, used by UN/LOCODE and trade documents)."""

    __tablename__ = "countries"

    iso2: Mapped[str] = mapped_column(CHAR(2), primary_key=True)
    iso3: Mapped[str] = mapped_column(CHAR(3), unique=True)
    numeric: Mapped[str | None] = mapped_column(CHAR(3), unique=True)
    name: Mapped[str] = mapped_column(Text)
    region: Mapped[str | None] = mapped_column(Text)
    subregion: Mapped[str | None] = mapped_column(Text)
    default_currency: Mapped[str | None] = mapped_column(CHAR(3), ForeignKey("currencies.code"))
    eu_member: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    phone_prefix: Mapped[str | None] = mapped_column(Text)

    __table_args__ = (
        CheckConstraint("iso2 ~ '^[A-Z]{2}$'", name="iso2_format"),
        CheckConstraint("iso3 ~ '^[A-Z]{3}$'", name="iso3_format"),
        CheckConstraint("numeric ~ '^[0-9]{3}$'", name="numeric_format"),
    )


class Port(Base):
    """UN/LOCODE locations we offer as ports: seaports, inland clearance depots, major airports."""

    __tablename__ = "ports"

    unlocode: Mapped[str] = mapped_column(CHAR(5), primary_key=True)
    name: Mapped[str] = mapped_column(Text)
    # ASCII-folded name: what search matches against ("Goteborg" finds Göteborg).
    name_ascii: Mapped[str] = mapped_column(Text)
    country_code: Mapped[str] = mapped_column(CHAR(2), ForeignKey("countries.iso2"), index=True)
    subdivision: Mapped[str | None] = mapped_column(String(3))
    # The raw 8-position UN/LOCODE function classifier, e.g. '12345---'.
    function_code: Mapped[str] = mapped_column(CHAR(8))
    is_seaport: Mapped[bool] = mapped_column(Boolean)
    is_rail: Mapped[bool] = mapped_column(Boolean)
    is_road: Mapped[bool] = mapped_column(Boolean)
    is_airport: Mapped[bool] = mapped_column(Boolean)
    is_icd: Mapped[bool] = mapped_column(Boolean)
    iata_code: Mapped[str | None] = mapped_column(String(3))
    status: Mapped[str | None] = mapped_column(CHAR(2))
    latitude: Mapped[Decimal | None] = mapped_column(Numeric(8, 5))
    longitude: Mapped[Decimal | None] = mapped_column(Numeric(9, 5))
    coordinates_source: Mapped[str | None] = mapped_column(Text)
    # IANA zone derived from the coordinates by the reference seed; NULL without coordinates.
    time_zone: Mapped[str | None] = mapped_column(String(64))

    __table_args__ = (
        CheckConstraint("unlocode ~ '^[A-Z]{2}[A-Z2-9]{3}$'", name="unlocode_format"),
        CheckConstraint("left(unlocode, 2) = country_code", name="unlocode_country"),
        CheckConstraint("latitude BETWEEN -90 AND 90", name="latitude_range"),
        CheckConstraint("longitude BETWEEN -180 AND 180", name="longitude_range"),
        CheckConstraint(
            "(latitude IS NULL) = (longitude IS NULL)"
            " AND (latitude IS NULL) = (coordinates_source IS NULL)",
            name="coordinates_complete",
        ),
        CheckConstraint(check_in("coordinates_source", CoordinatesSource), name="coord_source"),
        # Keyset pagination order, and trigram search on the folded name (pg_trgm, migration 0001).
        Index("ix_ports_name_unlocode", "name", "unlocode"),
        Index(
            "ix_ports_name_ascii_trgm",
            "name_ascii",
            postgresql_using="gin",
            postgresql_ops={"name_ascii": "gin_trgm_ops"},
        ),
    )


class Incoterm(Base):
    """Incoterms 2020 rules. Descriptions are our own short summaries, not ICC text."""

    __tablename__ = "incoterms"

    code: Mapped[str] = mapped_column(CHAR(3), primary_key=True)
    name: Mapped[str] = mapped_column(Text)
    version: Mapped[str] = mapped_column(String(4))
    transport_scope: Mapped[str] = mapped_column(Text)
    place_type: Mapped[str] = mapped_column(Text)
    risk_transfer: Mapped[str] = mapped_column(Text)
    cost_transfer: Mapped[str] = mapped_column(Text)
    sort_order: Mapped[int] = mapped_column(SmallInteger)

    __table_args__ = (
        CheckConstraint(check_in("transport_scope", IncotermTransportScope), name="scope"),
        CheckConstraint(check_in("place_type", IncotermPlaceType), name="place_type"),
    )


class Unit(Base):
    """UN/ECE Recommendation 20 units of measure used in trade documents."""

    __tablename__ = "units"

    code: Mapped[str] = mapped_column(String(3), primary_key=True)
    name: Mapped[str] = mapped_column(Text)
    symbol: Mapped[str | None] = mapped_column(Text)
    kind: Mapped[str] = mapped_column(Text, index=True)
    # Multiply a value in this unit by the factor to get the kind's base unit (KGM, MTQ, MTR, MTK,
    # C62). NULL when there is no fixed conversion (a set, a carton).
    factor_to_base: Mapped[Decimal | None] = mapped_column(Numeric(24, 12))
    is_base: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))

    __table_args__ = (
        CheckConstraint(check_in("kind", UnitKind), name="kind"),
        CheckConstraint("factor_to_base > 0", name="factor_positive"),
        CheckConstraint("NOT is_base OR factor_to_base = 1", name="base_factor_one"),
        Index("uq_units_base_per_kind", "kind", unique=True, postgresql_where=text("is_base")),
    )


class PackageType(Base):
    """UN/ECE Recommendation 21 codes for types of packages."""

    __tablename__ = "package_types"

    code: Mapped[str] = mapped_column(String(2), primary_key=True)
    name: Mapped[str] = mapped_column(Text)
    # Rec 21 numeric code range of the package family (e.g. '34' or '62 to 64').
    numeric_code: Mapped[str | None] = mapped_column(Text)


class ContainerType(Base):
    """ISO 6346 size-type codes for the containers exporters book."""

    __tablename__ = "container_types"

    code: Mapped[str] = mapped_column(CHAR(4), primary_key=True)
    description: Mapped[str] = mapped_column(Text)
    length_ft: Mapped[int] = mapped_column(SmallInteger)
    height_ft: Mapped[Decimal] = mapped_column(Numeric(4, 2))
    teu: Mapped[Decimal] = mapped_column(Numeric(4, 2))
    type_group: Mapped[str] = mapped_column(Text)
    is_reefer: Mapped[bool] = mapped_column(Boolean)
    is_open_top: Mapped[bool] = mapped_column(Boolean)
    is_tank: Mapped[bool] = mapped_column(Boolean)
    # --- #274 load plan: typical capacity from a published carrier spec (ADR 0356); null = unknown
    max_payload_kg: Mapped[Decimal | None] = mapped_column(Numeric(10, 2), default=None)
    internal_volume_cbm: Mapped[Decimal | None] = mapped_column(Numeric(8, 3), default=None)
    # --- end #274

    __table_args__ = (
        CheckConstraint(check_in("type_group", ContainerTypeGroup), name="type_group"),
        CheckConstraint("length_ft > 0 AND height_ft > 0 AND teu > 0", name="dimensions_positive"),
        # --- #274 load plan
        CheckConstraint(
            "(max_payload_kg IS NULL OR max_payload_kg > 0)"
            " AND (internal_volume_cbm IS NULL OR internal_volume_cbm > 0)",
            name="capacity_positive",
        ),
    )


class ImdgClass(Base):
    """IMDG Code hazard classes (1-9) and their divisions (1.1, 2.3, ...)."""

    __tablename__ = "imdg_classes"

    code: Mapped[str] = mapped_column(String(3), primary_key=True)
    class_number: Mapped[int] = mapped_column(SmallInteger)
    parent_code: Mapped[str | None] = mapped_column(String(3), ForeignKey("imdg_classes.code"))
    name: Mapped[str] = mapped_column(Text)
    description: Mapped[str] = mapped_column(Text)

    __table_args__ = (
        CheckConstraint("class_number BETWEEN 1 AND 9", name="class_number_range"),
        CheckConstraint("code ~ '^[1-9](\\.[1-6])?$'", name="code_format"),
    )


class HsSection(Base):
    """HS 2022 sections (I-XXI). Descriptions are our own short paraphrases, not WCO text."""

    __tablename__ = "hs_sections"

    code: Mapped[str] = mapped_column(String(5), primary_key=True)
    number: Mapped[int] = mapped_column(SmallInteger, unique=True)
    description: Mapped[str] = mapped_column(Text)


class HsChapter(Base):
    """HS 2022 two-digit chapters."""

    __tablename__ = "hs_chapters"

    code: Mapped[str] = mapped_column(CHAR(2), primary_key=True)
    section_code: Mapped[str] = mapped_column(String(5), ForeignKey("hs_sections.code"), index=True)
    description: Mapped[str] = mapped_column(Text)

    __table_args__ = (
        CheckConstraint("code ~ '^[0-9]{2}$'", name="code_format"),
        Index(
            "ix_hs_chapters_description_trgm",
            "description",
            postgresql_using="gin",
            postgresql_ops={"description": "gin_trgm_ops"},
        ),
    )


class HsHeading(Base):
    """HS 2022 four-digit headings."""

    __tablename__ = "hs_headings"

    code: Mapped[str] = mapped_column(CHAR(4), primary_key=True)
    chapter_code: Mapped[str] = mapped_column(CHAR(2), ForeignKey("hs_chapters.code"), index=True)
    description: Mapped[str] = mapped_column(Text)

    __table_args__ = (
        CheckConstraint("code ~ '^[0-9]{4}$'", name="code_format"),
        CheckConstraint("left(code, 2) = chapter_code", name="code_in_chapter"),
        Index(
            "ix_hs_headings_description_trgm",
            "description",
            postgresql_using="gin",
            postgresql_ops={"description": "gin_trgm_ops"},
        ),
    )


class TariffLine(Base):
    """National tariff lines (ITC-HS 8, HTS 10, CN 8...) per country (ADR 0084). Codes are the
    published identifiers; descriptions are our own short paraphrases (ADR 0018). Each country's
    pack validates its codes when the seed loads them."""

    __tablename__ = "tariff_lines"

    country: Mapped[str] = mapped_column(CHAR(2), ForeignKey("countries.iso2"), primary_key=True)
    code: Mapped[str] = mapped_column(String(12), primary_key=True)
    # In force from the first day we have confirmed to `valid_to` inclusive (null: still in force).
    # Part of the key: a code withdrawn and brought back has one row per period.
    valid_from: Mapped[date] = mapped_column(Date, primary_key=True)
    valid_to: Mapped[date | None] = mapped_column(Date, default=None)
    # The schedule's name in that country (ITC-HS, HTSUS, CN...).
    schedule: Mapped[str] = mapped_column(Text)
    hs6: Mapped[str] = mapped_column(CHAR(6))
    description: Mapped[str] = mapped_column(Text)
    # The statistical unit of quantity, as a UN/ECE Rec 20 code.
    unit: Mapped[str | None] = mapped_column(String(3), ForeignKey("units.code"))
    # Where the line was confirmed (edition or notification) and as of when.
    edition: Mapped[str] = mapped_column(Text)

    __table_args__ = (
        CheckConstraint("code ~ '^[0-9]{6,12}$'", name="code_format"),
        CheckConstraint("hs6 = left(code, 6)", name="hs6_prefix"),
        CheckConstraint("valid_to IS NULL OR valid_to >= valid_from", name="valid_period"),
        Index("ix_tariff_lines_country_hs6", "country", "hs6"),
        Index(
            "ix_tariff_lines_description_trgm",
            "description",
            postgresql_using="gin",
            postgresql_ops={"description": "gin_trgm_ops"},
        ),
    )


REFERENCE_TABLES: tuple[str, ...] = (
    "currencies",
    "countries",
    "ports",
    "incoterms",
    "units",
    "package_types",
    "container_types",
    "imdg_classes",
    "hs_sections",
    "hs_chapters",
    "hs_headings",
    "tariff_lines",
)
