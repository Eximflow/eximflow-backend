"""Rules of origin as data (ADR 0287): trade agreements, their product-specific rules, and what the
engine takes in and gives back.

An agreement spans its parties, so it is not a country pack: it lives in
`app/rules/origin/agreements/<code>.yaml` and validates against `Agreement`. Every agreement
carries `status` / `source_citation` / `verify` like other regulatory data; a `verified` one must
cite an https source.
"""

from __future__ import annotations

import re
from datetime import date
from decimal import Decimal
from enum import StrEnum
from typing import Annotated, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

from app.core.rules_constants import FactStatus
from app.rules.regions import REGIONS

AgreementCode = Annotated[str, StringConstraints(pattern=r"^[A-Z0-9][A-Z0-9_-]{1,31}$")]
# A product-specific rule names a chapter (2 digits), heading (4) or subheading (6), or a national
# line below it (up to 10).
HsPrefix = Annotated[str, StringConstraints(pattern=r"^\d{2,10}$")]
Percent = Annotated[Decimal, Field(ge=0, le=100, max_digits=7, decimal_places=4)]
# An HS chapter, two digits (#944).
Chapter = Annotated[str, StringConstraints(pattern=r"^\d{2}$")]
_COUNTRY = re.compile(r"^[A-Z]{2}$")
_CHAPTER_RANGE = re.compile(r"^(\d{2})-(\d{2})$")
# The textile and apparel chapters: a PSR line in one needs the agreement's tolerance article
# checked for chapter exclusions first (#944).
TEXTILE_CHAPTERS = frozenset(f"{c:02d}" for c in range(50, 64))


class OriginRule(StrEnum):
    """The product-specific rule a worksheet is checked against."""

    # Change of tariff heading (4 digits), subheading (6) or chapter (2) for every non-originating
    # input, with de minimis.
    CTH = "CTH"
    CTSH = "CTSH"
    CC = "CC"
    # Regional value content of at least `rvc_pct`.
    RVC = "RVC"
    # Wholly obtained: no non-originating input at all.
    WO = "WO"
    # Either a change of tariff heading or the regional value content.
    CTH_OR_RVC = "CTH_OR_RVC"


RVC_RULES = frozenset({OriginRule.RVC, OriginRule.CTH_OR_RVC})


class RvcMethod(StrEnum):
    """How an agreement measures regional value content."""

    # (price - value of non-originating materials) / price x 100
    BUILD_DOWN = "build_down"
    # value of originating materials / price x 100
    BUILD_UP = "build_up"
    # Either method: the worksheet passes when one of them reaches the threshold.
    BOTH = "both"


class PriceBasis(StrEnum):
    """The price the worksheet measures value content against."""

    EXW = "EXW"
    FOB = "FOB"


class HsEdition(StrEnum):
    """The HS edition an agreement's product-specific rules are written in."""

    HS2007 = "HS2007"
    HS2012 = "HS2012"
    HS2017 = "HS2017"
    HS2022 = "HS2022"


class OriginStatus(StrEnum):
    PASS = "pass"  # noqa: S105 - an outcome, not a password
    FAIL = "fail"


class _Frozen(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


def _upper_list(value: object) -> object:
    if isinstance(value, list):
        return [v.strip().upper() if isinstance(v, str) else v for v in value]
    return value


def _countries(codes: list[str]) -> list[str]:
    bad = [c for c in codes if not (c in REGIONS or _COUNTRY.fullmatch(c))]
    if bad:
        raise ValueError(f"{bad} must be ISO 3166-1 alpha-2 codes or regions {sorted(REGIONS)}")
    return codes


def _chapters(value: object) -> object:
    """Expand `"50-63"` into `"50"` ... `"63"`; single chapters pass through unchanged."""
    if not isinstance(value, list):
        return value
    out: list[object] = []
    for item in value:
        if isinstance(item, str) and "-" in item:
            m = _CHAPTER_RANGE.fullmatch(item.strip())
            if m is None or int(m.group(1)) > int(m.group(2)):
                raise ValueError(f"bad chapter range {item!r}")
            out.extend(f"{c:02d}" for c in range(int(m.group(1)), int(m.group(2)) + 1))
        else:
            out.append(item.strip() if isinstance(item, str) else item)
    return out


def _pair_norm(key: str) -> str:
    """`jp-gb` -> `GB-JP`; a key that isn't two codes joined by `-` is only upper-cased (the
    agreement check refuses it)."""
    codes = [c.strip() for c in key.strip().upper().split("-")]
    return "-".join(sorted(codes)) if len(codes) == 2 else key.strip().upper()


def expand(codes: list[str]) -> frozenset[str]:
    """Countries named directly plus the members of every region named (`EU` -> its states)."""
    out: set[str] = set()
    for code in codes:
        out |= REGIONS.get(code, frozenset({code}))
    return frozenset(out)


class ProductSpecificRule(_Frozen):
    """One line of the agreement's product-specific rules: the longest matching prefix wins."""

    hs_prefix: HsPrefix
    rule: OriginRule
    rvc_pct: Percent | None = None

    @model_validator(mode="after")
    def _threshold(self) -> Self:
        if self.rule in RVC_RULES and self.rvc_pct is None:
            raise ValueError(f"rule {self.rule.value} at {self.hs_prefix} needs rvc_pct")
        if self.rule not in RVC_RULES and self.rvc_pct is not None:
            raise ValueError(f"rule {self.rule.value} at {self.hs_prefix} takes no rvc_pct")
        return self


class Agreement(_Frozen):
    """A trade agreement's rules of origin, as the engine reads them."""

    code: AgreementCode
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
    parties: Annotated[list[str], Field(min_length=1, max_length=60)]
    effective_from: date
    de_minimis_pct: Percent = Decimal(0)
    rvc_method: RvcMethod = RvcMethod.BUILD_DOWN
    cumulation: Annotated[list[str], Field(max_length=60)] = Field(default_factory=list)
    psr: Annotated[list[ProductSpecificRule], Field(min_length=1, max_length=5000)]
    status: FactStatus = FactStatus.TO_VERIFY
    source_citation: Annotated[str, Field(max_length=1000)] | None = None
    # What still has to be checked, and how, while `status` is `to_verify`.
    verify: Annotated[str, Field(max_length=2000)] | None = None
    # The price bases the agreement measures value on (#739); a worksheet on another is refused.
    price_bases: Annotated[list[PriceBasis], Field(min_length=1, max_length=2)] = Field(
        default_factory=lambda: [PriceBasis.EXW, PriceBasis.FOB]
    )
    # Points added to every RVC threshold on an FOB price (capped at 100); needs FOB accepted.
    fob_rvc_uplift_pct: Percent = Decimal(0)
    # Per-party entry into force (alpha-2 countries of `parties`); null = not in force for that
    # party. A party not listed uses `effective_from`.
    party_entry_into_force: dict[str, date | None] = Field(default_factory=dict)
    # Entry into force between two parties (#941), keyed "AA-BB" (alpha-2 party countries,
    # alphabetical); null = not in force between them. Checked before the per-party dates.
    pair_entry_into_force: dict[str, date | None] = Field(default_factory=dict)
    # The HS edition of `psr` (#943); worksheet codes are HS 2022.
    hs_edition: HsEdition = HsEdition.HS2022
    # HS chapters whose products don't get the value de minimis (#944); the agreement gives them
    # weight-based tolerances the engine doesn't apply, so they get none.
    de_minimis_excluded_chapters: Annotated[list[Chapter], Field(max_length=99)] = Field(
        default_factory=list
    )
    # True once someone checked the agreement's tolerance article for chapter exclusions (needed
    # before a chapter 50-63 line can be loaded); set automatically when 50-63 are all excluded.
    de_minimis_excluded_chapters_checked: bool = False

    @field_validator("de_minimis_excluded_chapters", mode="before")
    @classmethod
    def _expand_chapters(cls, v: object) -> object:
        return _chapters(v)

    @field_validator("de_minimis_excluded_chapters")
    @classmethod
    def _chapter_list(cls, v: list[str]) -> list[str]:
        repeated = sorted({c for c in v if v.count(c) > 1})
        if repeated:
            raise ValueError(f"chapter repeated {repeated}")
        outside = [c for c in v if not 1 <= int(c) <= 97]
        if outside:
            raise ValueError(f"{outside} not an HS chapter (01-97)")
        return sorted(v)

    @model_validator(mode="before")
    @classmethod
    def _listing_is_checking(cls, data: object) -> object:
        # Excluding all of chapters 50-63 means the tolerance article was read for textiles. A
        # partial list doesn't: an unlisted textile line still needs an explicit `checked: true`.
        if not isinstance(data, dict):
            return data
        try:
            listed = _chapters(data.get("de_minimis_excluded_chapters"))
        except ValueError:
            return data  # the field validator refuses it with its own message
        if (
            isinstance(listed, list)
            and {c for c in listed if isinstance(c, str)} >= TEXTILE_CHAPTERS
        ):
            return {**data, "de_minimis_excluded_chapters_checked": True}
        return data

    @field_validator("parties", "cumulation", mode="before")
    @classmethod
    def _norm(cls, v: object) -> object:
        return _upper_list(v)

    @field_validator("party_entry_into_force", mode="before")
    @classmethod
    def _norm_keys(cls, v: object) -> object:
        if isinstance(v, dict):
            return {k.strip().upper() if isinstance(k, str) else k: d for k, d in v.items()}
        return v

    @field_validator("pair_entry_into_force", mode="before")
    @classmethod
    def _norm_pairs(cls, v: object) -> object:
        # Normalised here so the same pair written twice (`GB-JP`, `jp-gb`) is caught before the
        # dict would silently keep only one of them.
        if not isinstance(v, dict):
            return v
        out: dict[object, object] = {}
        for key, since in v.items():
            norm = _pair_norm(key) if isinstance(key, str) else key
            if norm in out:
                raise ValueError(f"pair repeated {norm}")
            out[norm] = since
        return out

    @field_validator("parties", "cumulation")
    @classmethod
    def _known(cls, v: list[str]) -> list[str]:
        return _countries(v)

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        prefixes = [r.hs_prefix for r in self.psr]
        repeated = sorted({p for p in prefixes if prefixes.count(p) > 1})
        if repeated:
            raise ValueError(f"agreement {self.code}: hs_prefix repeated {repeated}")
        if self.status is FactStatus.VERIFIED and "https://" not in (self.source_citation or ""):
            raise ValueError(f"agreement {self.code}: a verified agreement cites an https source")
        if len(set(self.price_bases)) != len(self.price_bases):
            raise ValueError(f"agreement {self.code}: price_bases repeated")
        if self.fob_rvc_uplift_pct > 0 and PriceBasis.FOB not in self.price_bases:
            raise ValueError(f"agreement {self.code}: fob_rvc_uplift_pct needs FOB in price_bases")
        countries = expand(self.parties)
        for country, since in self.party_entry_into_force.items():
            # A region code (`EU`) is not in the expansion: per-member dates are out of scope.
            if not _COUNTRY.fullmatch(country) or country not in countries:
                raise ValueError(f"agreement {self.code}: {country} is not a party country")
            if since is not None and since < self.effective_from:
                raise ValueError(
                    f"agreement {self.code}: {country} date {since} is before effective_from"
                )
        for pair, since in self.pair_entry_into_force.items():
            codes = pair.split("-")
            if (
                len(codes) != 2
                or codes[0] == codes[1]
                or not all(_COUNTRY.fullmatch(c) and c in countries for c in codes)
            ):
                raise ValueError(f"agreement {self.code}: {pair} is not a pair of party countries")
            if since is not None and since < self.effective_from:
                raise ValueError(
                    f"agreement {self.code}: pair {pair} date {since} is before effective_from"
                )
        excluded = set(self.de_minimis_excluded_chapters)
        unchecked = sorted(
            {p[:2] for p in prefixes if p[:2] in TEXTILE_CHAPTERS and p[:2] not in excluded}
        )
        if unchecked and not self.de_minimis_excluded_chapters_checked:
            raise ValueError(
                f"agreement {self.code}: textile lines need de_minimis_excluded_chapters"
                f" (chapters {unchecked}), or de_minimis_excluded_chapters_checked: true"
            )
        return self

    def de_minimis_for(self, hs_code: str) -> Decimal:
        """0 for a product in an excluded chapter, else de_minimis_pct."""
        if hs_code[:2] in self.de_minimis_excluded_chapters:
            return Decimal(0)
        return self.de_minimis_pct

    def in_force_from(self, country: str) -> date | None:
        """`party_entry_into_force[country]` if listed (None = not in force), else
        `effective_from`."""
        if country in self.party_entry_into_force:
            return self.party_entry_into_force[country]
        return self.effective_from

    @staticmethod
    def pair_key(a: str, b: str) -> str:
        """`GB-JP` for ("JP", "GB")."""
        return "-".join(sorted((a.strip().upper(), b.strip().upper())))

    def pair_in_force_from(self, a: str, b: str) -> tuple[bool, date | None]:
        """(listed, date) for the pair a/b in either order: (True, date or None) when listed,
        (False, None) when not."""
        key = self.pair_key(a, b)
        if key in self.pair_entry_into_force:
            return True, self.pair_entry_into_force[key]
        return False, None

    @property
    def originating_countries(self) -> frozenset[str]:
        """Inputs from these countries count as originating: the parties and the cumulation."""
        return expand(self.parties) | expand(self.cumulation)

    def rule_for(self, hs_code: str) -> ProductSpecificRule | None:
        """The product-specific rule for `hs_code` (digits): the longest matching prefix wins."""
        found = [r for r in self.psr if hs_code.startswith(r.hs_prefix)]
        return max(found, key=lambda r: len(r.hs_prefix)) if found else None


# ---------------------------------------------------------------- engine input and output


class MaterialInput(_Frozen):
    """One line of the bill of materials, in the worksheet's price currency."""

    hs_code: Annotated[str, StringConstraints(pattern=r"^\d{4,12}$")]
    # ISO 3166-1 alpha-2; None when unknown (treated as non-originating).
    origin: Annotated[str, StringConstraints(pattern=r"^[A-Z]{2}$")] | None = None
    value: Annotated[Decimal, Field(ge=0)]


class InputFinding(_Frozen):
    """What the engine decided about one input (`index` into the worksheet's inputs)."""

    index: int
    originating: bool
    # None when the rule doesn't test a tariff shift or the input is originating.
    shift_ok: bool | None = None
    # The input fails the tariff shift but de minimis lets it through.
    de_minimis: bool = False
    note: str


class OriginResult(_Frozen):
    """The worksheet's outcome: pass or fail, the rule applied, the numbers and why."""

    status: OriginStatus
    rule: OriginRule
    hs_prefix: str
    # Regional value content in %, two decimals rounded down (never shows a pass that isn't);
    # None when the rule doesn't measure it.
    rvc_pct: str | None = None
    rvc_method: RvcMethod | None = None
    threshold_pct: str | None = None
    tariff_shift_ok: bool | None = None
    de_minimis_used: bool = False
    de_minimis_pct: str
    non_originating_value: str
    originating_value: str
    inputs: list[InputFinding]
    explanation: str
