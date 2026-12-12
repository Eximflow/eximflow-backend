"""Import side contracts (#78, ADR 0283), hermetic: the models carry the exact table contract, the
schemas validate their own examples (money as 4-decimal strings, levy rates as percentages with 4
decimals), refuse bad input, and no route exists yet (the wave-1 tickets own them)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi import FastAPI
from pydantic import BaseModel, ValidationError
from sqlalchemy import CHAR, Index, Numeric, SmallInteger

import app.models
from app.core.constants import AdvanceFilingStatus, DutySource
from app.models.import_side import AdvanceFilingRecord, CustomsDutyLine, ShipmentPreAlert
from app.packs.facts import AdvanceFiling, FactStatus, FilingParty
from app.schemas.import_side import (
    AdvanceFilingRead,
    AdvanceFilingUpdate,
    DutyComputeResult,
    DutyLineRead,
    LandedCostRead,
    PreAlertCreate,
    PreAlertDocument,
    PreAlertRead,
)
from tests.openapi_spec import openapi_spec

T0 = datetime(2026, 12, 1, 9, 30, tzinfo=UTC)
READS: list[type[BaseModel]] = [
    PreAlertRead,
    AdvanceFilingRead,
    DutyLineRead,
    DutyComputeResult,
    LandedCostRead,
]

# The ticket's example duty line, with the rate as a percentage (orchestrator correction on #78).
TICKET_DUTY_LINE = {
    "levy_code": "BCD",
    "levy_name": "Basic customs duty",
    "position": 1,
    "base_amount": "1000000.0000",
    "rate": "7.5000",
    "amount": "75000.0000",
    "currency": "INR",
    "recoverable": False,
    "source": "pack",
}


def _examples(model: type[BaseModel]) -> list[dict[str, Any]]:
    extra = model.model_config.get("json_schema_extra")
    assert isinstance(extra, dict)
    examples = extra["examples"]
    assert isinstance(examples, list)
    assert examples
    return examples


# ---------------------------------------------------------------- models (AC1, AC3)


def _columns(model: type[Any]) -> set[str]:
    return set(model.__table__.columns.keys())


AUDIT = {"id", "tenant_id", "created_at", "updated_at", "created_by", "updated_by"}


def test_models_are_registered_under_their_contract_names() -> None:
    assert app.models.ShipmentPreAlert is ShipmentPreAlert
    assert app.models.AdvanceFilingRecord is AdvanceFilingRecord
    assert app.models.CustomsDutyLine is CustomsDutyLine
    # Not to be confused with the pack fact it is created from.
    assert AdvanceFilingRecord is not AdvanceFiling
    assert {
        ShipmentPreAlert.__tablename__,
        AdvanceFilingRecord.__tablename__,
        CustomsDutyLine.__tablename__,
    } == {"shipment_pre_alerts", "advance_filings", "customs_duty_lines"}


def test_pre_alert_columns_match_the_contract() -> None:
    assert _columns(ShipmentPreAlert) == AUDIT | {
        "shipment_id",
        "received_at",
        "from_party_id",
        "transport_doc_no",
        "etd",
        "eta",
        "vessel_or_flight",
        "documents",
        "notes",
        "archived_at",
    }
    table = ShipmentPreAlert.__table__
    assert not table.c.received_at.nullable
    assert not table.c.documents.nullable
    assert str(table.c.documents.server_default.arg) == "'[]'::jsonb"  # type: ignore[union-attr]
    [shipment_fk] = table.c.shipment_id.foreign_keys
    assert (shipment_fk.column.table.name, shipment_fk.ondelete) == ("shipments", "RESTRICT")
    [party_fk] = table.c.from_party_id.foreign_keys
    assert party_fk.column.table.name == "parties"


def test_advance_filing_columns_and_live_unique_index() -> None:
    assert _columns(AdvanceFilingRecord) == AUDIT | {
        "shipment_id",
        "pack",
        "code",
        "name",
        "mode",
        "variant",
        "event",
        "filer",
        "filer_party_id",
        "due_at",
        "due_rule",
        "time_zone",
        "status",
        "reference",
        "filed_at",
        "reason",
        "version",
        "fact_status",
        "fact_verify",
        "archived_at",
    }
    table = AdvanceFilingRecord.__table__
    lengths = {c.name: getattr(c.type, "length", None) for c in table.columns}
    assert (lengths["pack"], lengths["code"], lengths["name"]) == (4, 48, 200)
    assert (lengths["mode"], lengths["variant"], lengths["event"]) == (16, 32, 16)
    assert (lengths["filer"], lengths["status"], lengths["fact_status"]) == (24, 16, 16)
    [unique] = [i for i in table.indexes if isinstance(i, Index) and i.unique]
    assert [c.name for c in unique.columns] == ["tenant_id", "shipment_id", "code", "variant"]
    assert str(unique.dialect_options["postgresql"]["where"]) == "archived_at IS NULL"
    checks = {c.name: str(c.sqltext) for c in table.constraints if c.name and "ck_" in str(c.name)}
    assert all(f"'{p.value}'" in checks["ck_advance_filings_filer_valid"] for p in FilingParty)
    assert "filer IS NULL" in checks["ck_advance_filings_filer_valid"]
    assert checks["ck_advance_filings_status_valid"] == (
        "status IN ('pending', 'filed', 'not_required', 'late')"
    )


def test_duty_line_columns_types_and_unique_index() -> None:
    assert _columns(CustomsDutyLine) == AUDIT | {
        "declaration_line_id",
        "levy_code",
        "levy_name",
        "position",
        "base_amount",
        "rate",
        "amount",
        "currency",
        "recoverable",
        "source",
        "fact_status",
    }
    c = CustomsDutyLine.__table__.c
    assert isinstance(c.rate.type, Numeric)
    assert (c.rate.type.precision, c.rate.type.scale) == (9, 4)
    assert isinstance(c.amount.type, Numeric)
    assert c.amount.type.scale == 4
    assert isinstance(c.base_amount.type, Numeric)
    assert c.base_amount.type.precision == 18
    assert isinstance(c.currency.type, CHAR)
    assert c.currency.type.length == 3
    assert isinstance(c.position.type, SmallInteger)
    assert c.rate.nullable
    assert c.recoverable.nullable
    assert c.fact_status.nullable
    [fk] = c.declaration_line_id.foreign_keys
    assert (fk.column.table.name, fk.ondelete) == ("customs_declaration_lines", "CASCADE")
    [unique] = [i for i in CustomsDutyLine.__table__.indexes if i.unique]
    assert [col.name for col in unique.columns] == ["tenant_id", "declaration_line_id", "levy_code"]


def test_status_and_source_enums() -> None:
    assert [s.value for s in AdvanceFilingStatus] == ["pending", "filed", "not_required", "late"]
    assert [s.value for s in DutySource] == ["pack", "entered"]


# ---------------------------------------------------------------- examples (AC3)


@pytest.mark.parametrize("model", READS, ids=lambda m: m.__name__)
def test_every_read_example_validates_and_round_trips(model: type[BaseModel]) -> None:
    for example in _examples(model):
        assert model.model_validate(example).model_dump(mode="json") == example


@pytest.mark.parametrize("model", READS, ids=lambda m: m.__name__)
def test_examples_appear_in_the_json_schema(model: type[BaseModel]) -> None:
    assert model.model_json_schema()["examples"] == _examples(model)


def test_ticket_duty_line_example_validates_with_rate_as_a_percentage() -> None:
    body = {
        **TICKET_DUTY_LINE,
        "id": str(uuid.uuid4()),
        "declaration_line_id": str(uuid.uuid4()),
        "fact_status": None,
        "created_at": T0.isoformat(),
        "updated_at": T0.isoformat(),
    }
    line = DutyLineRead.model_validate(body)
    assert line.rate == Decimal("7.5")
    assert line.amount == line.base_amount * line.rate / 100  # type: ignore[operator]
    dumped = line.model_dump(mode="json")
    assert {k: dumped[k] for k in TICKET_DUTY_LINE} == TICKET_DUTY_LINE


def test_money_and_rates_serialise_as_fixed_decimal_strings() -> None:
    line = DutyLineRead(
        id=uuid.uuid4(),
        declaration_line_id=uuid.uuid4(),
        levy_code="SWS",
        levy_name="Social Welfare Surcharge",
        position=2,
        base_amount=Decimal("75000"),
        rate=Decimal("10"),
        amount=Decimal("7500.5"),
        currency="INR",
        recoverable=None,
        source=DutySource.PACK,
        fact_status=FactStatus.VERIFIED,
        created_at=T0,
        updated_at=T0,
    )
    dumped = line.model_dump(mode="json")
    assert (dumped["base_amount"], dumped["rate"], dumped["amount"]) == (
        "75000.0000",
        "10.0000",
        "7500.5000",
    )
    assert (
        DutyLineRead.model_validate({**dumped, "rate": None}).model_dump(mode="json")["rate"]
        is None
    )
    # Python keeps exact Decimals.
    assert isinstance(line.amount, Decimal)
    assert isinstance(line.rate, Decimal)


def test_landed_cost_totals_carry_the_money_keys_of_a_line() -> None:
    [example] = _examples(LandedCostRead)
    line_keys = set(example["lines"][0])
    assert set(example["totals"]) == line_keys - {
        "line_id",
        "description",
        "landed_unit_cost",
        "unit",
    }
    parts = [k for k in example["totals"] if k != "landed_total"]
    assert sum(Decimal(example["totals"][k]) for k in parts) == Decimal(
        example["totals"]["landed_total"]
    )


@pytest.mark.parametrize(
    ("field", "value"),
    [("basis", "volume"), ("currency", "RUPEES")],
)
def test_landed_cost_refuses_unknown_basis_and_bad_currency(field: str, value: str) -> None:
    [example] = _examples(LandedCostRead)
    with pytest.raises(ValidationError):
        LandedCostRead.model_validate({**example, field: value})


def test_landed_cost_source_kinds_are_the_four_named() -> None:
    [example] = _examples(LandedCostRead)
    source = example["sources"][0]
    for kind in ("customs_job_charge", "freight_quote", "vendor_bill", "outgoing_payment"):
        LandedCostRead.model_validate({**example, "sources": [{**source, "kind": kind}]})
    with pytest.raises(ValidationError):
        LandedCostRead.model_validate({**example, "sources": [{**source, "kind": "invoice"}]})


@pytest.mark.parametrize(
    ("model", "field", "value"),
    [
        (AdvanceFilingRead, "status", "submitted"),
        (AdvanceFilingRead, "filer", "customs"),
        (AdvanceFilingRead, "fact_status", "guessed"),
        (DutyLineRead, "source", "ai"),
        (DutyLineRead, "fact_status", "maybe"),
    ],
)
def test_reads_refuse_values_outside_their_enums(
    model: type[BaseModel], field: str, value: str
) -> None:
    [example] = _examples(model)
    with pytest.raises(ValidationError):
        model.model_validate({**example, field: value})


# ---------------------------------------------------------------- pre-alert input


def _pre_alert(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "shipment_id": str(uuid.uuid4()),
        "received_at": T0.isoformat(),
        "transport_doc_no": " SYNU1234567 ",
        "etd": (T0 + timedelta(days=1)).isoformat(),
        "eta": (T0 + timedelta(days=20)).isoformat(),
        "documents": [{"document_type": "ci", "received": True}, {"document_type": "PL"}],
    }
    body.update(overrides)
    return body


def test_pre_alert_create_normalises_and_defaults() -> None:
    created = PreAlertCreate.model_validate(_pre_alert())
    assert created.transport_doc_no == "SYNU1234567"
    assert created.documents == [
        PreAlertDocument(document_type="CI", document_id=None, received=True),
        PreAlertDocument(document_type="PL", document_id=None, received=False),
    ]
    minimal = PreAlertCreate(shipment_id=uuid.uuid4(), received_at=T0)
    assert minimal.documents == []
    assert minimal.etd is None
    assert minimal.notes is None


@pytest.mark.parametrize(
    ("overrides", "match"),
    [
        ({"eta": T0.isoformat()}, "arrival date"),
        (
            {"documents": [{"document_type": "CI"}, {"document_type": "ci"}]},
            "each document type once",
        ),
        ({"received_at": "2026-12-01T09:30:00"}, "timezone"),
        ({"transport_doc_no": "X" * 65}, "at most 64"),
        ({"vessel_or_flight": "V" * 101}, "at most 100"),
        ({"documents": [{"document_type": "commercial invoice"}]}, "pattern"),
        ({"documents": [{"document_type": "CI", "extra": 1}]}, "Extra inputs"),
        ({"tenant_id": str(uuid.uuid4())}, "Extra inputs"),
    ],
)
def test_pre_alert_create_refuses_bad_input(overrides: dict[str, Any], match: str) -> None:
    with pytest.raises(ValidationError, match=match):
        PreAlertCreate.model_validate(_pre_alert(**overrides))


# ---------------------------------------------------------------- advance filing update


def test_advance_filing_update_needs_a_field() -> None:
    with pytest.raises(ValidationError, match="at least one field"):
        AdvanceFilingUpdate()


def test_advance_filing_update_keeps_only_what_was_sent() -> None:
    update = AdvanceFilingUpdate.model_validate(
        {"status": "filed", "reference": " BE-1234567 ", "filed_at": T0.isoformat()}
    )
    assert update.status is AdvanceFilingStatus.FILED
    assert update.reference == "BE-1234567"
    assert update.model_dump(exclude_unset=True) == {
        "status": AdvanceFilingStatus.FILED,
        "reference": "BE-1234567",
        "filed_at": T0,
    }
    # An explicit null clears the filer.
    cleared = AdvanceFilingUpdate.model_validate({"filer": None})
    assert cleared.model_dump(exclude_unset=True) == {"filer": None}


@pytest.mark.parametrize(
    "body",
    [
        {"status": "submitted"},
        {"filer": "customs"},
        {"reason": "   "},
        {"filed_at": "2026-12-01T09:30:00"},
        # status is NOT NULL: leave it out to keep it, never send null (a 422, not a DB error).
        {"status": None},
        {"status": None, "reference": "BE-1234567"},
        {"version": 2},
        {"code": "OTHER"},
    ],
)
def test_advance_filing_update_refuses_bad_input(body: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        AdvanceFilingUpdate.model_validate(body)


def test_levy_rate_and_currencies_use_the_shared_input_types() -> None:
    """A rate sent as a JSON number is refused (it can't be exact); currencies are the shared
    `CurrencyCode`, normalised to upper case like `LandedCostRead.currency`."""
    [duty] = _examples(DutyLineRead)
    with pytest.raises(ValidationError, match="so it stays exact"):
        DutyLineRead.model_validate({**duty, "rate": 7.5})
    assert DutyLineRead.model_validate({**duty, "currency": "inr"}).currency == "INR"
    [result] = _examples(DutyComputeResult)
    with pytest.raises(ValidationError):
        DutyComputeResult.model_validate({**result, "currency": "RUPEES"})
    assert DutyComputeResult.model_validate({**result, "currency": "inr"}).currency == "INR"


def test_reads_carry_who_created_and_last_changed_the_record() -> None:
    for model in (PreAlertRead, AdvanceFilingRead, DutyLineRead):
        assert {"created_by", "updated_by"} <= set(model.model_fields), model.__name__


# ---------------------------------------------------------------- no routes (AC6)


def test_no_import_side_route_exists(app: FastAPI) -> None:
    schema = openapi_spec()
    paths = list(schema["paths"])
    assert paths  # the app is built
    # Pre-alerts (#86), declaration duties (#93) and landed cost (#103) are served now; advance
    # filings are not yet.
    words = ("advance-filing", "advance_filing")
    assert [p for p in paths if any(w in p for w in words)] == []
    # None of the other new schemas is served yet (the pack facts' own AdvanceFilingRead is).
    components = set(schema["components"]["schemas"])
    new = {"DutyLineRead", "DutyComputeResult"}
    assert components.isdisjoint(new)
    assert not any("import_side" in name for name in components)


# ---------------------------------------------------------------- the columns fit the packs' facts


def test_every_pack_import_fact_fits_the_record_columns() -> None:
    """Records copy these values from the packs; a longer one would fail at insert."""
    from app.packs.registry import list_packs

    filings = AdvanceFilingRecord.__table__.c
    duties = CustomsDutyLine.__table__.c

    def fits(column: Any, value: str) -> bool:
        return len(value) <= column.type.length

    seen = 0
    for pack in list_packs():
        # Filings are made from a destination pack's facts; `_global` states none.
        if pack.advance_filings:
            assert fits(filings.pack, pack.code), pack.code
        for rule in pack.customs_value:
            for levy in rule.levies:
                seen += 1
                assert fits(duties.levy_code, levy.code), levy.code
                assert fits(duties.levy_name, levy.name), levy.name
                if levy.rate is not None:
                    assert levy.rate == levy.rate.quantize(Decimal("0.0001")), levy.code
        for fact in pack.advance_filings:
            seen += 1
            assert fits(filings.code, fact.code), fact.code
            assert fits(filings.name, fact.name), fact.name
            for d in fact.deadlines:
                assert fits(filings.mode, d.mode.value), d.mode
                assert fits(filings.variant, d.variant), d.variant
                assert fits(filings.event, d.event.value), d.event
            for party in fact.filed_by:
                assert fits(filings.filer, party.value), party
    assert seen > 0
