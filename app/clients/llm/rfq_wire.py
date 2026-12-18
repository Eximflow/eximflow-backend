"""Compact Anthropic representation for RFQ fields. Keep the domain parser authoritative."""

from typing import Literal

from pydantic import BaseModel, ConfigDict


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class _Value(_Strict):
    key: str
    value: str


class _Field(_Strict):
    name: Literal[
        "product",
        "grade",
        "quantity",
        "packing",
        "incoterm",
        "delivery_window",
        "payment_terms",
        "documents_requested",
        "destination",
        "currency",
    ]
    status: Literal["stated", "not_stated", "inferred"]
    confidence: float
    evidence: str | None
    values: list[_Value]


class CompactRFQ(_Strict):
    fields: list[_Field]


INSTRUCTION = """
Return one entry per field in fields, including absent ones exactly once.
Each entry has name, status, confidence, evidence and values (a list of key/value pairs).
Use strings for values. Omit null pairs. For not_stated use empty values and null evidence.
Allowed keys by name:
product, grade, packing: value
quantity: amount, unit
incoterm: code, place
delivery_window: earliest, latest
payment_terms: text, days, method
documents_requested: repeat the key "items" once for each requested document
destination: country, place
currency: code
"""


def expand(raw: str) -> str:
    import json

    result: dict[str, dict[str, object]] = {}
    for field in CompactRFQ.model_validate_json(raw).fields:
        if field.name in result:
            raise ValueError("Duplicate RFQ field")
        row: dict[str, object] = field.model_dump(exclude={"name", "values"})
        if field.status == "not_stated" and (field.values or field.evidence is not None):
            raise ValueError("Unexpected unstated RFQ data")
        if field.name == "documents_requested":
            if any(pair.key not in {"value", "item", "items"} for pair in field.values):
                raise ValueError("Unknown document key")
            row["items"] = [pair.value for pair in field.values]
        else:
            for pair in field.values:
                if pair.key in row:
                    raise ValueError("Duplicate or reserved RFQ key")
                if field.name == "payment_terms" and pair.key == "days":
                    if not pair.value.isascii() or not pair.value.isdigit():
                        raise ValueError("Invalid credit period")
                    row[pair.key] = int(pair.value)
                else:
                    row[pair.key] = pair.value
        result[field.name] = row
    return json.dumps(result)
