"""Turn one spreadsheet row into validated create-schemas, with per-field errors (ADR 0106).

A row's values are its mapped cells overridden by what a person typed when fixing it
(`effective_values`). Every problem is a `RowError` (field, stable code, message from
`app.core.copy`): the shared validators' codes where a validator decides (email, phone, currency,
tariff code), import codes otherwise. Country names and currency codes are checked against the
shipped reference data (`app/seed/reference/*.csv`), so "Germany", "germany" and "DE" all become
"DE".
"""

from __future__ import annotations

import csv
import re
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any, Protocol

from pydantic import BaseModel, ValidationError

from app.core import copy
from app.core.constants import AddressKind, PartyRole, ProductCategory
from app.core.integration_constants import ImportField
from app.core.text import ascii_fold
from app.packs.base import normalize_tax_id
from app.packs.registry import get_pack
from app.schemas.party import AddressCreate, ContactCreate, PartyCreate
from app.schemas.product import ProductCreate
from app.services.imports.kinds import label
from app.services.imports.tabular import MAX_CELL_CHARS
from app.validators.contact import PhoneNumber, normalize_email, normalize_phone
from app.validators.hs import validate_hs_code
from app.validators.iso import validate_country, validate_currency
from app.validators.result import Issue, Result

F = ImportField
REFERENCE_DIR = Path(__file__).resolve().parents[2] / "seed" / "reference"

ROLE_WORDS: dict[str, PartyRole] = {
    "customer": PartyRole.CUSTOMER, "buyer": PartyRole.CUSTOMER, "client": PartyRole.CUSTOMER,
    "importer": PartyRole.CUSTOMER, "cliente": PartyRole.CUSTOMER, "kunde": PartyRole.CUSTOMER,
    "supplier": PartyRole.SUPPLIER, "vendor": PartyRole.SUPPLIER, "manufacturer": PartyRole.SUPPLIER,
    "proveedor": PartyRole.SUPPLIER, "fournisseur": PartyRole.SUPPLIER,
    "lieferant": PartyRole.SUPPLIER, "fornecedor": PartyRole.SUPPLIER,
    "forwarder": PartyRole.FREIGHT_FORWARDER, "freight forwarder": PartyRole.FREIGHT_FORWARDER,
    "ff": PartyRole.FREIGHT_FORWARDER, "logistics": PartyRole.FREIGHT_FORWARDER,
    "cha": PartyRole.CUSTOMS_BROKER, "customs broker": PartyRole.CUSTOMS_BROKER,
    "broker": PartyRole.CUSTOMS_BROKER, "clearing agent": PartyRole.CUSTOMS_BROKER,
    "bank": PartyRole.BANK, "insurer": PartyRole.INSURER, "insurance": PartyRole.INSURER,
    "carrier": PartyRole.SHIPPING_LINE, "shipping line": PartyRole.SHIPPING_LINE,
    "line": PartyRole.SHIPPING_LINE, "notify": PartyRole.NOTIFY_PARTY,
    "notify party": PartyRole.NOTIFY_PARTY, "consignee": PartyRole.CONSIGNEE,
    "transporter": PartyRole.TRUCKER, "trucker": PartyRole.TRUCKER,
    "inspection": PartyRole.INSPECTION_AGENCY, "surveyor": PartyRole.INSPECTION_AGENCY,
    "certifying body": PartyRole.CERTIFYING_BODY, "chamber": PartyRole.CERTIFYING_BODY,
}  # fmt: skip

CATEGORY_WORDS: dict[str, ProductCategory] = {c.value: c for c in ProductCategory} | {
    "chemical": ProductCategory.CHEMICALS,
    "pharmaceutical": ProductCategory.PHARMA,
    "textile": ProductCategory.TEXTILES,
    "agriculture": ProductCategory.AGRI,
    "spices": ProductCategory.FOOD,
    "engineering goods": ProductCategory.ENGINEERING,
    "tiles": ProductCategory.CERAMICS,
}

_TRUE = frozenset({"yes", "y", "true", "1", "dg", "haz", "si", "sí", "oui", "ja", "sim", "haan"})
_FALSE = frozenset({"no", "n", "false", "0", "non", "nein", "nao", "não", "nahi", ""})


@lru_cache
def _countries() -> dict[str, str]:
    out: dict[str, str] = {}
    with (REFERENCE_DIR / "countries.csv").open(encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            iso2 = row["iso2"].upper()
            # "The Netherlands" / "Bolivia (Plurinational State of)" are also known by short names.
            short = re.sub(r"^the\s+", "", row["name"].split("(")[0].split(",")[0], flags=re.I)
            for key in (row["iso2"], row["iso3"], row["name"], short):
                out.setdefault(_key(key), iso2)
    out |= {
        _key(k): v
        for k, v in {
            "UK": "GB", "England": "GB", "Great Britain": "GB", "USA": "US", "U.S.A.": "US",
            "United States of America": "US", "America": "US", "UAE": "AE", "U.A.E.": "AE",
            "Dubai": "AE", "Holland": "NL", "Korea": "KR", "South Korea": "KR",
            "Russia": "RU", "Vietnam": "VN", "Turkey": "TR", "Turkiye": "TR", "Iran": "IR",
            "Deutschland": "DE", "Espana": "ES", "Bharat": "IN", "China PRC": "CN",
            "The Netherlands": "NL", "Czech Republic": "CZ", "Ivory Coast": "CI",
            "Saudi": "SA", "KSA": "SA", "Hong Kong": "HK", "Taiwan": "TW",
        }.items()
    }  # fmt: skip
    return out


@lru_cache
def _units() -> frozenset[str]:
    with (REFERENCE_DIR / "units.csv").open(encoding="utf-8") as fh:
        return frozenset(row["code"].upper() for row in csv.DictReader(fh))


_UNIT_WORDS = {
    "kg": "KGM", "kgs": "KGM", "kilogram": "KGM", "g": "GRM", "gram": "GRM", "mt": "TNE",
    "ton": "TNE", "tonne": "TNE", "l": "LTR", "litre": "LTR", "liter": "LTR", "m": "MTR",
    "meter": "MTR", "metre": "MTR", "pcs": "H87", "pc": "H87", "piece": "H87", "pieces": "H87", "nos": "H87",
    "each": "H87", "ea": "H87", "unit": "C62", "lb": "LBR", "lbs": "LBR", "sqm": "MTK",
    "m2": "MTK", "cbm": "MTQ", "m3": "MTQ", "box": "BX", "carton": "CT", "set": "SET",
    "pair": "PR", "dozen": "DZN",
}  # fmt: skip


def _key(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", ascii_fold(value).casefold())


def parse_country(value: str) -> str | None:
    """ISO alpha-2/alpha-3 via the shared validator, else an English country name."""
    coded = validate_country(value)
    if coded.ok and coded.value is not None:
        return coded.value
    # Accept an invoice's name and ISO suffix only if they agree.
    pair = re.fullmatch(r"(.+?)\s*\(\s*([A-Za-z]{2,3})\s*\)", value.strip())
    if pair:
        named = _countries().get(_key(pair[1]))
        suffix = validate_country(pair[2])
        return named if suffix.ok and named == suffix.value else None
    return _countries().get(_key(value))


def parse_currency(value: str) -> str | None:
    result = validate_currency(value)
    return result.value if result.ok else None


def parse_unit(value: str) -> str | None:
    raw = value.strip()
    if raw.upper() in _units():
        return raw.upper()
    code = _UNIT_WORDS.get(raw.casefold())
    return code if code is not None and code in _units() else None


def parse_roles(value: str) -> list[PartyRole]:
    roles: list[PartyRole] = []
    for part in re.split(r"[,/;&|+]| and ", value.casefold()):
        word = " ".join(part.split())
        role = ROLE_WORDS.get(word) or ROLE_WORDS.get(word.rstrip("s"))
        if role is None:
            try:
                role = PartyRole(word.replace(" ", "_"))
            except ValueError:
                continue
        if role not in roles:
            roles.append(role)
    return roles


def parse_int(value: str) -> int | None:
    match = re.search(r"-?\d+", value.replace(",", ""))
    return int(match.group(0)) if match else None


def parse_phone(value: str, region: str | None = None) -> str | None:
    """E.164 via the shared validator; `region` (the party's country) for local numbers."""
    result = normalize_phone(value, default_region=region)
    return result.value.e164 if result.ok and result.value is not None else None


def parse_email(value: str) -> str | None:
    result = normalize_email(value)
    return result.value.lower() if result.ok and result.value is not None else None


def classify_tax_id(country: str, value: str) -> tuple[str, str, bool]:
    """(type code, normalised value, valid) using the country pack's tax-id validators.

    A sheet's "GSTIN / VAT No." column doesn't say which kind each value is; the pack's
    validators do. Unrecognised values are kept as type "TAX" (the person can fix them later).
    """
    pack = get_pack(country)
    for tax_type in pack.tax_ids:
        result = tax_type.validate(value)
        if result.ok and result.value is not None:
            return tax_type.code, result.value, True
    return "TAX", normalize_tax_id(value) or value.strip(), False


def parse_bool(value: str) -> bool | None:
    word = value.strip().casefold()
    if word in _TRUE:
        return True
    if word in _FALSE:
        return False
    return None


def parse_number(value: str) -> str | None:
    """A decimal as text ("25,5 kg" -> "25.5", "1,250.5" -> "1250.5"), or None."""
    text = re.sub(r"[^\d.,-]", "", value)
    # Both separators: commas group thousands. A comma alone is a decimal comma.
    text = text.replace(",", "") if "," in text and "." in text else text.replace(",", ".")
    match = re.fullmatch(r"-?\d+(?:\.\d+)?", text)
    return match.group(0) if match else None


# ---------------------------------------------------------------- errors


@dataclass(frozen=True, slots=True)
class RowError:
    """One problem of a row: the field it concerns (None: the row as a whole), a stable code and
    the message a person reads."""

    field: ImportField | None
    code: str
    message: str

    def as_json(self) -> dict[str, str | None]:
        return {
            "field": self.field.value if self.field else None,
            "code": self.code,
            "message": self.message,
        }


def row_error(target: ImportField | None, code: str, **params: object) -> RowError:
    return RowError(
        target, code, copy.IMPORT_ROW_ERRORS[code].format(label=label(target), **params)
    )


def issue_error(target: ImportField, result: Result[Any]) -> RowError:
    """A shared validator's first error, with its own code and message."""
    issue: Issue = result.errors[0]
    return RowError(target, issue.code.value, issue.message)


def _detail(message: str) -> str:
    text = re.sub(r"^(?:Value error|Assertion failed), ", "", message).strip()
    return text if text.endswith(".") else f"{text}."


def _pydantic_errors(
    exc: ValidationError, fields: Mapping[str, ImportField], default: ImportField | None
) -> list[RowError]:
    out: list[RowError] = []
    for e in exc.errors():
        loc = e.get("loc", ())
        target = fields.get(str(loc[0]), default) if loc else default
        ctx = e.get("ctx") or {}
        kind = e.get("type")
        if kind == "string_too_long":
            out.append(row_error(target, "too_long", limit=ctx.get("max_length")))
        elif kind == "string_too_short" and ctx.get("min_length") == 1:
            out.append(row_error(target, "required"))
        else:
            out.append(row_error(target, "invalid", detail=_detail(str(e.get("msg", "")))))
    return out


def _validated[M: BaseModel](
    model: type[M],
    data: Mapping[str, Any],
    errors: list[RowError],
    fields: Mapping[str, ImportField],
    default: ImportField | None,
) -> M | None:
    try:
        return model.model_validate(data)
    except ValidationError as exc:
        errors.extend(_pydantic_errors(exc, fields, default))
        return None


# A schema built from a row's values, its errors mapped to the row's fields.
validated = _validated


# ---------------------------------------------------------------- values of a row


def mapped_values(
    mapping: Mapping[int, ImportField], cells: Sequence[str | None]
) -> dict[ImportField, str]:
    """The non-empty cells of a row, by the field their column is mapped to."""
    out: dict[ImportField, str] = {}
    for column, target in mapping.items():
        if target is F.IGNORE or column >= len(cells):
            continue
        value = cells[column]
        if value is not None and value.strip():
            out[target] = value.strip()
    return out


def effective_values(
    mapping: Mapping[int, ImportField],
    cells: Sequence[str | None],
    edits: Mapping[str, str | None],
) -> dict[ImportField, str]:
    """Mapped cells, overridden by a person's fixes (an empty fix clears the field)."""
    out = mapped_values(mapping, cells)
    for name, value in edits.items():
        target = F(name)
        text = (value or "").strip()
        if text:
            out[target] = text[:MAX_CELL_CHARS]
        else:
            out.pop(target, None)
    return out


def _phone(target: ImportField, raw: str, region: str | None, errors: list[RowError]) -> str | None:
    result: Result[PhoneNumber] = normalize_phone(raw, default_region=region)
    if not result.ok or result.value is None:
        errors.append(issue_error(target, result))
        return None
    return result.value.e164


def _email(raw: str, errors: list[RowError]) -> str | None:
    result = normalize_email(raw)
    if not result.ok or result.value is None:
        errors.append(issue_error(F.EMAIL, result))
        return None
    return result.value.lower()


def _country(target: ImportField, raw: str, errors: list[RowError]) -> str | None:
    country = parse_country(raw)
    if country is None:
        errors.append(row_error(target, "country_unknown", value=raw))
    return country


def _bool(target: ImportField, raw: str, errors: list[RowError]) -> bool:
    flag = parse_bool(raw)
    if flag is None:
        errors.append(row_error(target, "not_yes_no", value=raw))
    return bool(flag)


# ---------------------------------------------------------------- parties

_PARTY_FIELDS = {
    "legal_name": F.LEGAL_NAME,
    "display_name": F.DISPLAY_NAME,
    "roles": F.ROLES,
    "country": F.COUNTRY,
    "tax_ids": F.TAX_ID,
    "email_domains": F.EMAIL,
    "website": F.WEBSITE,
    "default_currency": F.DEFAULT_CURRENCY,
    "payment_terms_days": F.PAYMENT_TERMS_DAYS,
    "notes": F.NOTES,
}
_CONTACT_FIELDS = {
    "name": F.CONTACT_NAME,
    "title": F.TITLE,
    "email": F.EMAIL,
    "phone": F.PHONE,
    "whatsapp": F.WHATSAPP,
    "notes": F.NOTES,
}
_ADDRESS_FIELDS = {
    "line1": F.ADDRESS_LINE1,
    "line2": F.ADDRESS_LINE2,
    "city": F.CITY,
    "region": F.REGION,
    "postal_code": F.POSTAL_CODE,
}
TERMS_DAYS = (0, 365)


@dataclass
class PartyRow:
    party: PartyCreate | None = None
    contact: ContactCreate | None = None
    address: AddressCreate | None = None
    errors: list[RowError] = field(default_factory=list)


def check_party(v: Mapping[ImportField, str]) -> PartyRow:
    result = PartyRow()
    errors = result.errors
    if F.LEGAL_NAME not in v:
        errors.append(row_error(F.LEGAL_NAME, "required"))
    country = _country(F.COUNTRY, v[F.COUNTRY], errors) if F.COUNTRY in v else None
    if F.COUNTRY not in v:
        errors.append(row_error(F.COUNTRY, "required"))
    roles: list[PartyRole] = []
    if F.ROLES in v:
        roles = parse_roles(v[F.ROLES])
        if not roles:
            errors.append(row_error(F.ROLES, "role_unknown", value=v[F.ROLES]))
    email = _email(v[F.EMAIL], errors) if F.EMAIL in v else None
    currency: str | None = None
    if F.DEFAULT_CURRENCY in v:
        checked = validate_currency(v[F.DEFAULT_CURRENCY])
        if checked.ok:
            currency = checked.value
        else:
            errors.append(issue_error(F.DEFAULT_CURRENCY, checked))
    days: int | None = None
    if F.PAYMENT_TERMS_DAYS in v:
        days = parse_int(v[F.PAYMENT_TERMS_DAYS])
        if days is None:
            errors.append(
                row_error(F.PAYMENT_TERMS_DAYS, "not_a_number", value=v[F.PAYMENT_TERMS_DAYS])
            )
        elif not TERMS_DAYS[0] <= days <= TERMS_DAYS[1]:
            errors.append(
                row_error(
                    F.PAYMENT_TERMS_DAYS, "out_of_range", low=TERMS_DAYS[0], high=TERMS_DAYS[1]
                )
            )
    phone = whatsapp = None
    if country is not None:
        phone = _phone(F.PHONE, v[F.PHONE], country, errors) if F.PHONE in v else None
        whatsapp = _phone(F.WHATSAPP, v[F.WHATSAPP], country, errors) if F.WHATSAPP in v else None
    if errors or country is None:
        return result

    data: dict[str, Any] = {
        "legal_name": v[F.LEGAL_NAME],
        "country": country,
        "roles": roles or [PartyRole.OTHER],
        "default_currency": currency,
        "payment_terms_days": days,
    }
    if F.DISPLAY_NAME in v:
        data["display_name"] = v[F.DISPLAY_NAME][:200]
    if F.TAX_ID in v:
        tax_type, tax_value, _ = classify_tax_id(country, v[F.TAX_ID])
        data["tax_ids"] = [{"type": tax_type, "value": tax_value[:64]}]
    if email:
        data["email_domains"] = [email.rsplit("@", 1)[1]]
    if F.WEBSITE in v:
        data["website"] = v[F.WEBSITE][:300]
    if F.NOTES in v:
        data["notes"] = v[F.NOTES][:5000]
    result.party = _validated(PartyCreate, data, errors, _PARTY_FIELDS, F.LEGAL_NAME)
    if result.party is None:
        return result

    if F.CONTACT_NAME in v and not (email or phone or whatsapp):
        # A contact needs a way to reach them (ContactCreate); say so plainly.
        errors.append(row_error(F.EMAIL, "contact_unreachable"))
        return result
    if F.CONTACT_NAME in v or email or phone or whatsapp:
        result.contact = _validated(
            ContactCreate,
            {
                "name": (v.get(F.CONTACT_NAME) or v[F.LEGAL_NAME])[:200],
                "email": email,
                "phone": phone,
                "whatsapp": whatsapp,
                "is_primary": True,
            },
            errors,
            _CONTACT_FIELDS,
            F.CONTACT_NAME,
        )
    if F.ADDRESS_LINE1 in v and F.CITY in v:
        result.address = _validated(
            AddressCreate,
            {
                "kind": AddressKind.REGISTERED,
                "line1": v[F.ADDRESS_LINE1],
                "line2": v.get(F.ADDRESS_LINE2),
                "city": v[F.CITY],
                "region": v.get(F.REGION),
                "postal_code": v.get(F.POSTAL_CODE),
                "country": country,
                "is_default": True,
            },
            errors,
            _ADDRESS_FIELDS,
            F.ADDRESS_LINE1,
        )
    return result


def build_party(mapping: Mapping[int, ImportField], cells: tuple[str | None, ...]) -> PartyRow:
    return check_party(mapped_values(mapping, cells))


# ---------------------------------------------------------------- products

_PRODUCT_FIELDS = {
    "sku": F.SKU,
    "name": F.NAME,
    "description": F.DESCRIPTION,
    "category": F.CATEGORY,
    "hs_code": F.HS_CODE,
    "unit": F.UNIT,
    "net_weight_per_unit": F.NET_WEIGHT_PER_UNIT,
    "weight_unit": F.WEIGHT_UNIT,
    "origin_country": F.ORIGIN_COUNTRY,
    "default_packing": F.DEFAULT_PACKING,
    "is_dg": F.IS_DG,
}
# Tariff codes run 4 (heading) to 12 digits. 5 or 7 digits is a code that lost its leading zero
# in a spreadsheet ("0909.31" typed as a number), so it is refused rather than stored wrong.
HS_LENGTHS = (4, 6, 8, 9, 10, 11, 12)


@dataclass
class ProductRow:
    product: ProductCreate | None = None
    errors: list[RowError] = field(default_factory=list)


def check_product(v: Mapping[ImportField, str]) -> ProductRow:
    result = ProductRow()
    errors = result.errors
    for required in (F.SKU, F.NAME):
        if required not in v:
            errors.append(row_error(required, "required"))
    unit: str | None = "H87"
    if F.UNIT in v:
        unit = parse_unit(v[F.UNIT])
        if unit is None:
            errors.append(row_error(F.UNIT, "unit_unknown", value=v[F.UNIT]))
    hs_code: str | None = None
    if F.HS_CODE in v:
        checked = validate_hs_code(
            re.sub(r"[^0-9A-Za-z]", "", v[F.HS_CODE]),
            lengths=HS_LENGTHS,
            schedule="Tariff",
            allow_national_chapters=True,
        )
        if checked.ok:
            hs_code = checked.value
        else:
            errors.append(issue_error(F.HS_CODE, checked))
    origin = (
        _country(F.ORIGIN_COUNTRY, v[F.ORIGIN_COUNTRY], errors) if F.ORIGIN_COUNTRY in v else None
    )
    is_dg = _bool(F.IS_DG, v[F.IS_DG], errors) if F.IS_DG in v else False
    weight: str | None = None
    weight_unit: str | None = None
    if F.NET_WEIGHT_PER_UNIT in v:
        weight = parse_number(v[F.NET_WEIGHT_PER_UNIT])
        if weight is None:
            errors.append(
                row_error(F.NET_WEIGHT_PER_UNIT, "not_a_number", value=v[F.NET_WEIGHT_PER_UNIT])
            )
        weight_unit = parse_unit(v.get(F.WEIGHT_UNIT, "KGM"))
        if weight_unit is None:
            errors.append(row_error(F.WEIGHT_UNIT, "unit_unknown", value=v[F.WEIGHT_UNIT]))
    if errors:
        return result
    data: dict[str, Any] = {
        "sku": v[F.SKU].replace(" ", "-"),
        "name": v[F.NAME],
        "unit": unit,
        "hs_code": hs_code,
        "origin_country": origin,
        "is_dg": is_dg,
    }
    if F.DESCRIPTION in v:
        data["description"] = v[F.DESCRIPTION][:5000]
    if F.CATEGORY in v:
        data["category"] = CATEGORY_WORDS.get(v[F.CATEGORY].casefold(), ProductCategory.OTHER)
    if F.DEFAULT_PACKING in v:
        data["default_packing"] = v[F.DEFAULT_PACKING][:200]
    if weight is not None:
        data["net_weight_per_unit"] = weight
        data["weight_unit"] = weight_unit
    result.product = _validated(ProductCreate, data, errors, _PRODUCT_FIELDS, F.NAME)
    return result


def build_product(mapping: Mapping[int, ImportField], cells: tuple[str | None, ...]) -> ProductRow:
    return check_product(mapped_values(mapping, cells))


# ---------------------------------------------------------------- contacts (ADR 0107)


@dataclass(frozen=True, slots=True)
class PartyLink:
    party_id: uuid.UUID
    country: str
    label: str


class PartyResolver(Protocol):
    def resolve(
        self, *, name: str | None, tax_id: str | None, country: str | None
    ) -> PartyLink | RowError: ...


@dataclass
class ContactRow:
    link: PartyLink | None = None
    contact: ContactCreate | None = None
    errors: list[RowError] = field(default_factory=list)


def check_contact(v: Mapping[ImportField, str], parties: PartyResolver) -> ContactRow:
    result = ContactRow()
    errors = result.errors
    if F.CONTACT_NAME not in v:
        errors.append(row_error(F.CONTACT_NAME, "required"))
    country = _country(F.COUNTRY, v[F.COUNTRY], errors) if F.COUNTRY in v else None
    if F.LEGAL_NAME not in v and F.TAX_ID not in v:
        errors.append(row_error(F.LEGAL_NAME, "required"))
    elif F.COUNTRY not in v or country is not None:
        found = parties.resolve(name=v.get(F.LEGAL_NAME), tax_id=v.get(F.TAX_ID), country=country)
        if isinstance(found, RowError):
            errors.append(found)
        else:
            result.link = found
    region = result.link.country if result.link else country
    email = _email(v[F.EMAIL], errors) if F.EMAIL in v else None
    phone = whatsapp = None
    # Local numbers are read with the party's country; with a wrong country, fix that first.
    if F.COUNTRY not in v or country is not None:
        phone = _phone(F.PHONE, v[F.PHONE], region, errors) if F.PHONE in v else None
        whatsapp = _phone(F.WHATSAPP, v[F.WHATSAPP], region, errors) if F.WHATSAPP in v else None
    if not ({F.EMAIL, F.PHONE, F.WHATSAPP} & v.keys()):
        errors.append(row_error(F.EMAIL, "contact_unreachable"))
    primary = _bool(F.IS_PRIMARY, v[F.IS_PRIMARY], errors) if F.IS_PRIMARY in v else False
    if errors:
        return result
    data: dict[str, Any] = {
        "name": v[F.CONTACT_NAME],
        "title": v.get(F.TITLE),
        "email": email,
        "phone": phone,
        "whatsapp": whatsapp,
        "is_primary": primary,
        "notes": v[F.NOTES][:5000] if F.NOTES in v else None,
    }
    result.contact = _validated(ContactCreate, data, errors, _CONTACT_FIELDS, F.CONTACT_NAME)
    return result
