"""Deciding a product's HS code, hermetic (ADR 0084 amendment 2): the real catalogue service on
in-memory repositories, so version checks, import code and notes are the real rules."""

from __future__ import annotations

import uuid
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any, cast

import pytest

from app.core import clock
from app.core.constants import ActorType, AuditAction
from app.core.exceptions import (
    AppError,
    ConflictError,
    NotFoundError,
    PreconditionFailedError,
    PreconditionRequiredError,
    UnprocessableError,
)
from app.core.ids import new_id
from app.core.tenancy import TenantContext
from app.models.hs_classification import HsClassificationDecision, HsClassificationRun
from app.models.product import Product
from app.models.product_catalog import ProductClassification
from app.models.reference import TariffLine
from app.rules.hs_facts import facts_hash, product_facts
from app.schemas.hs_classification import HsDecisionCreate
from app.services.hs_decision_service import HsDecisionService
from app.services.product_catalog_service import CatalogRepositories, ProductCatalogService

NOW = datetime(2026, 12, 22, 9, tzinfo=UTC)
TODAY = NOW.date()
OLD_DAY = date(2025, 4, 30)
SHRIMP, TIGER, OLD_BASMATI = "03061720", "03061740", "10063020"
CTX = TenantContext(tenant_id=uuid.uuid4(), actor_type=ActorType.HUMAN, actor_id=uuid.uuid4())


def _line(code: str, start: date, end: date | None = None) -> TariffLine:
    return TariffLine(
        country="IN",
        code=code,
        valid_from=start,
        valid_to=end,
        schedule="ITC-HS",
        hs6=code[:6],
        description=f"Synthetic line {code}",
        unit="KGM",
        edition="Synthetic edition",
    )


def _option(code: str) -> dict[str, Any]:
    return {
        "line": {
            "country": "IN",
            "code": code,
            "formatted": code,
            "schedule": "ITC-HS",
            "hs6": code[:6],
            "description": "Synthetic",
            "unit": "KGM",
            "edition": "Synthetic edition",
            "valid_from": "2024-10-10",
            "valid_to": None,
        },
        "why": "Fits",
        "supporting": [],
        "opposing": [],
        "unresolved": [],
        "confidence": 0.7,
    }


@dataclass
class World:
    product: Product
    saved: dict[str, ProductClassification] = field(default_factory=dict)
    runs: list[HsClassificationRun] = field(default_factory=list)
    decisions: list[HsClassificationDecision] = field(default_factory=list)
    lines: list[TariffLine] = field(default_factory=list)
    audits: list[dict[str, Any]] = field(default_factory=list)
    events: list[dict[str, Any]] = field(default_factory=list)
    locked: int = 0

    def run(self, *codes: str, on: date = TODAY, **kw: Any) -> HsClassificationRun:
        values: dict[str, Any] = {
            "id": new_id(),
            "tenant_id": CTX.tenant_id,
            "product_id": self.product.id,
            "country": "IN",
            "classified_on": on,
            "state": "options",
            "facts_hash": facts_hash(product_facts(self.product)),
            "facts": [],
            "candidates": list(codes),
            "options": [_option(c) for c in codes],
            "created_at": clock.now(),
            **kw,
        }
        run = HsClassificationRun(**values)
        self.runs.append(run)
        return run

    def save(self, code: str | None, **kw: Any) -> ProductClassification:
        row = ProductClassification(
            id=new_id(),
            tenant_id=CTX.tenant_id,
            product_id=self.product.id,
            country="IN",
            export_code=code,
            import_code=kw.get("import_code"),
            notes=kw.get("notes"),
            version=1,
            updated_at=NOW,
        )
        self.saved["IN"] = row
        return row


class Products:
    def __init__(self, w: World) -> None:
        self.w = w

    async def get(self, id: uuid.UUID) -> Product | None:
        return self.w.product if id == self.w.product.id else None

    async def get_for_update(self, id: uuid.UUID) -> Product | None:
        self.w.locked += 1
        return await self.get(id)


class Classifications:
    def __init__(self, w: World) -> None:
        self.w = w

    async def get_for_country(
        self, product_id: uuid.UUID, country: str, *, lock: bool = False
    ) -> ProductClassification | None:
        return self.w.saved.get(country)

    async def add(self, row: ProductClassification) -> ProductClassification:
        row.version = 1
        row.updated_at = NOW
        self.w.saved[row.country] = row
        return row

    async def flush(self) -> None: ...

    async def refresh(self, row: ProductClassification) -> None: ...


class Reference:
    async def tariff_lines(self, country: str, codes: Sequence[str]) -> dict[str, TariffLine]:
        return {}


class Runs:
    def __init__(self, w: World) -> None:
        self.w = w

    async def get(self, run_id: uuid.UUID) -> HsClassificationRun | None:
        return next((r for r in self.w.runs if r.id == run_id), None)

    async def latest(self, product_id: uuid.UUID, country: str) -> HsClassificationRun | None:
        rows = [r for r in self.w.runs if (r.product_id, r.country) == (product_id, country)]
        return max(rows, key=lambda r: (r.created_at, r.id), default=None)


class Decisions:
    """Append and read only, like the real repository."""

    def __init__(self, w: World) -> None:
        self.w = w

    async def append(self, d: HsClassificationDecision) -> None:
        d.id = new_id()
        self.w.decisions.append(d)

    async def recent(
        self, product_id: uuid.UUID, country: str, *, limit: int
    ) -> list[HsClassificationDecision]:
        rows = [d for d in self.w.decisions if (d.product_id, d.country) == (product_id, country)]
        return sorted(rows, key=lambda d: (d.created_at, d.id), reverse=True)[:limit]

    async def latest_with_code(
        self, product_id: uuid.UUID, country: str
    ) -> HsClassificationDecision | None:
        rows = await self.recent(product_id, country, limit=10_000)
        return next((d for d in rows if d.code is not None), None)


class Lines:
    def __init__(self, w: World) -> None:
        self.w = w

    def _on(self, country: str, on: date) -> list[TariffLine]:
        return sorted(
            (
                x
                for x in self.w.lines
                if x.country == country
                and x.valid_from <= on
                and (x.valid_to is None or x.valid_to >= on)
            ),
            key=lambda x: x.code,
        )

    async def under_prefix(
        self, *, country: str, prefix: str, on: date, cursor: str | None, limit: int | None
    ) -> tuple[list[TariffLine], str | None]:
        return [x for x in self._on(country, on) if x.code.startswith(prefix)][:limit], None

    async def in_force(self, country: str, codes: Sequence[str], on: date) -> set[str]:
        return {x.code for x in self._on(country, on)} & set(codes)

    async def held_subheadings(self, country: str, hs6: Sequence[str]) -> set[str]:
        return {x.hs6 for x in self.w.lines if x.country == country} & set(hs6)


class Audit:
    def __init__(self, w: World) -> None:
        self.w = w

    async def record(self, ctx: TenantContext, **kw: Any) -> None:
        self.w.audits.append(kw)


class Events:
    def __init__(self, w: World) -> None:
        self.w = w

    async def append(self, ctx: TenantContext, **kw: Any) -> None:
        self.w.events.append(kw)


def _service(w: World) -> HsDecisionService:
    products, classifications = cast(Any, Products(w)), cast(Any, Classifications(w))
    audit, events = cast(Any, Audit(w)), cast(Any, Events(w))
    unused = cast(Any, None)
    catalog = ProductCatalogService(
        CTX,
        products,
        CatalogRepositories(classifications, unused, unused, cast(Any, Reference())),
        audit,
        events,
    )
    return HsDecisionService(
        CTX,
        products=products,
        classifications=classifications,
        catalog=catalog,
        runs=cast(Any, Runs(w)),
        decisions=cast(Any, Decisions(w)),
        lines=cast(Any, Lines(w)),
        audit=audit,
        events=events,
    )


@pytest.fixture(autouse=True)
def frozen() -> Iterator[None]:
    with clock.frozen_at(NOW):
        yield


@pytest.fixture
def w() -> World:
    start, renumbered = date(2024, 10, 10), date(2025, 5, 1)
    return World(
        product=Product(
            id=new_id(),
            tenant_id=CTX.tenant_id,
            sku="SHR-1",
            name="Frozen vannamei shrimp (synthetic)",
            unit="KGM",
            version=1,
        ),
        lines=[
            _line(SHRIMP, start),
            _line(TIGER, start),
            _line(OLD_BASMATI, start, OLD_DAY),
            _line("10063012", renumbered),
        ],
    )


def _body(outcome: str, code: str | None = None, **kw: Any) -> HsDecisionCreate:
    if outcome != "approved":
        kw.setdefault("reason", "Broker's advice")
    return HsDecisionCreate.model_validate(
        {"country": "IN", "outcome": outcome, "code": code, **kw}
    )


async def _decide(
    w: World, outcome: str, code: str | None = None, *, version: int | None = None, **kw: Any
) -> Any:
    return await _service(w).decide(
        w.product.id, _body(outcome, code, **kw), expected_version=version
    )


async def _refused(
    w: World, error: type[AppError], code: str | None, *args: Any, **kw: Any
) -> AppError:
    """The decision is refused with `code`, and nothing at all was written."""
    saved = w.saved.get("IN")
    before = (saved.export_code, saved.version) if saved else None
    counts = (len(w.decisions), len(w.audits), len(w.events))
    with pytest.raises(error) as caught:
        await _decide(w, *args, **kw)
    if code is not None:
        assert (caught.value.details or {}).get("code") == code
    after = w.saved.get("IN")
    assert ((after.export_code, after.version) if after else None) == before
    assert (len(w.decisions), len(w.audits), len(w.events)) == counts
    return caught.value


# ---------------------------------------------------------------- approve and correct


async def test_approve_saves_the_code_and_appends_the_decision(w: World) -> None:
    run = w.run(SHRIMP, TIGER)
    result = await _decide(w, "approved", "0306.17.20", run_id=run.id)

    assert result.classification.export_tariff.code == SHRIMP
    assert w.saved["IN"].export_code == SHRIMP
    assert w.locked >= 1
    (d,) = w.decisions
    assert (d.outcome, d.code, d.previous_code, d.run_id) == ("approved", SHRIMP, None, run.id)
    assert (d.tenant_id, d.decided_by, d.classified_on) == (CTX.tenant_id, CTX.actor_id, TODAY)
    assert d.facts_hash == run.facts_hash
    assert d.line == {
        "code": SHRIMP,
        "description": f"Synthetic line {SHRIMP}",
        "edition": "Synthetic edition",
        "valid_from": "2024-10-10",
        "valid_to": None,
    }
    read = result.decision
    assert (read.formatted, read.edition, read.decided_at) == (
        "0306.17.20",
        "Synthetic edition",
        NOW,
    )
    assert [a["action"] for a in w.audits] == [AuditAction.UPDATE, AuditAction.APPROVE]
    assert [e["type"] for e in w.events] == ["product.classified", "product.hs_decided"]
    assert w.events[1]["payload"]["code"] == SHRIMP


async def test_correct_keeps_import_code_and_notes(w: World) -> None:
    w.save(SHRIMP, import_code=SHRIMP, notes="As per broker")
    result = await _decide(w, "corrected", TIGER, version=1)
    row = w.saved["IN"]
    assert (row.export_code, row.import_code, row.notes, row.version) == (
        TIGER,
        SHRIMP,
        "As per broker",
        2,
    )
    assert (result.decision.previous_code, result.decision.run_id) == (SHRIMP, None)


async def test_correct_may_use_a_code_outside_the_run(w: World) -> None:
    run = w.run(SHRIMP)
    await _decide(w, "corrected", TIGER, run_id=run.id)
    assert w.saved["IN"].export_code == TIGER


async def test_approving_a_code_outside_the_run_is_refused(w: World) -> None:
    run = w.run(SHRIMP)
    await _refused(w, UnprocessableError, "hs_code_not_offered", "approved", TIGER, run_id=run.id)


@pytest.mark.parametrize("prefix", ["030617", "0306.17", "0306"])
async def test_a_prefix_cannot_be_saved(w: World, prefix: str) -> None:
    w.save(TIGER)
    # Even if a run offered it.
    run = w.run("030617")
    await _refused(
        w, UnprocessableError, "hs_code_not_full", "approved", prefix, run_id=run.id, version=1
    )
    await _refused(w, UnprocessableError, "hs_code_not_full", "corrected", prefix, version=1)


async def test_an_invented_ending_under_a_real_heading_is_refused(w: World) -> None:
    run = w.run("03061799")
    code = "hs_code_not_in_force"
    await _refused(w, UnprocessableError, code, "corrected", "03061799")
    await _refused(w, UnprocessableError, code, "approved", "03061799", run_id=run.id)


async def test_a_withdrawn_code_is_refused_today_but_allowed_for_its_last_day(w: World) -> None:
    await _refused(w, UnprocessableError, "hs_code_not_in_force", "corrected", OLD_BASMATI)
    run = w.run(OLD_BASMATI, on=OLD_DAY)
    await _decide(w, "approved", OLD_BASMATI, run_id=run.id, on=OLD_DAY)
    (d,) = w.decisions
    assert d.line is not None
    assert (d.classified_on, d.line["valid_to"]) == (OLD_DAY, "2025-04-30")
    # The code that replaced it did not exist yet.
    await _refused(
        w,
        UnprocessableError,
        "hs_code_not_in_force",
        "corrected",
        "10063012",
        on=OLD_DAY,
        version=1,
    )


async def test_a_code_we_hold_no_lines_for_points_to_the_manual_way(w: World) -> None:
    error = await _refused(w, UnprocessableError, "hs_code_unconfirmed", "corrected", "29054400")
    assert "Classification tab" in str(error)


async def test_the_saved_version_is_checked(w: World) -> None:
    w.save(SHRIMP)
    await _refused(w, PreconditionRequiredError, None, "corrected", TIGER)
    await _refused(w, PreconditionFailedError, None, "corrected", TIGER, version=7)


async def test_the_same_approval_twice_makes_one_decision(w: World) -> None:
    run = w.run(SHRIMP)
    await _decide(w, "approved", SHRIMP, run_id=run.id)
    await _refused(w, PreconditionRequiredError, None, "approved", SHRIMP, run_id=run.id)

    await _decide(w, "corrected", TIGER, version=1)
    await _refused(w, PreconditionFailedError, None, "corrected", TIGER, version=1)


# ---------------------------------------------------------------- product and run


async def test_unknown_product(w: World) -> None:
    with pytest.raises(NotFoundError):
        await _service(w).decide(uuid.uuid4(), _body("corrected", SHRIMP), expected_version=None)
    with pytest.raises(NotFoundError):
        await _service(w).overview(uuid.uuid4(), "IN", on=None)


async def test_archived_product(w: World) -> None:
    run = w.run(SHRIMP)
    w.product.archived_at = NOW
    await _refused(w, ConflictError, "subject_archived", "approved", SHRIMP, run_id=run.id)
    await _refused(w, ConflictError, "subject_archived", "rejected", run_id=run.id)


async def test_the_run_must_be_of_this_product_country_and_date(w: World) -> None:
    await _refused(w, NotFoundError, "hs_run_not_found", "approved", SHRIMP, run_id=uuid.uuid4())
    other = w.run(SHRIMP, product_id=uuid.uuid4())
    await _refused(w, NotFoundError, "hs_run_not_found", "rejected", run_id=other.id)
    us = w.run(SHRIMP, country="US")
    await _refused(
        w, UnprocessableError, "hs_run_country_mismatch", "approved", SHRIMP, run_id=us.id
    )
    old = w.run(SHRIMP, on=OLD_DAY)  # the decision's date is today when left out
    await _refused(w, UnprocessableError, "hs_run_date_mismatch", "approved", SHRIMP, run_id=old.id)


async def test_stale_facts_refuse_every_outcome(w: World) -> None:
    run = w.run(SHRIMP)
    w.product.description = "Actually black tiger"
    await _refused(w, ConflictError, "hs_run_stale", "approved", SHRIMP, run_id=run.id)
    await _refused(w, ConflictError, "hs_run_stale", "corrected", TIGER, run_id=run.id)
    await _refused(w, ConflictError, "hs_run_stale", "rejected", run_id=run.id)
    # Spacing and capitals are not a change of fact.
    w.product.description = None
    w.product.name = w.product.name.upper().replace(" ", "  ")
    await _decide(w, "approved", SHRIMP, run_id=run.id)


# ---------------------------------------------------------------- reject


async def test_reject_changes_nothing_on_the_product(w: World) -> None:
    w.save(TIGER, import_code=TIGER, notes="Keep")
    run = w.run(SHRIMP)
    result = await _decide(w, "rejected", run_id=run.id)
    row = w.saved["IN"]
    assert (row.export_code, row.import_code, row.notes, row.version) == (TIGER, TIGER, "Keep", 1)
    assert result.classification.export_tariff.code == TIGER
    (d,) = w.decisions
    assert (d.outcome, d.code, d.line, d.previous_code) == ("rejected", None, None, TIGER)
    assert [a["action"] for a in w.audits] == [AuditAction.REJECT]
    assert [e["type"] for e in w.events] == ["product.hs_decided"]


async def test_reject_without_a_saved_code(w: World) -> None:
    result = await _decide(w, "rejected", run_id=w.run(SHRIMP).id)
    assert result.classification is None
    assert w.saved == {}


async def test_rejecting_the_same_run_twice_is_a_conflict(w: World) -> None:
    first, second = w.run(SHRIMP), w.run(TIGER)
    await _decide(w, "rejected", run_id=first.id)
    await _refused(w, ConflictError, "hs_run_already_rejected", "rejected", run_id=first.id)
    clock.advance(timedelta(minutes=1))
    await _decide(w, "rejected", run_id=second.id)
    assert len(w.decisions) == 2


# ---------------------------------------------------------------- overview


async def test_overview_of_a_product_never_classified(w: World) -> None:
    o = await _service(w).overview(w.product.id, "IN", on=None)
    assert (o.classification, o.latest_run, o.decisions, o.review_reasons) == (None, None, [], [])


async def test_overview_shows_code_latest_run_and_history(w: World) -> None:
    run = w.run(SHRIMP)
    await _decide(w, "approved", SHRIMP, run_id=run.id)
    clock.advance(timedelta(minutes=1))
    latest = w.run(TIGER)
    await _decide(w, "rejected", run_id=latest.id)
    o = await _service(w).overview(w.product.id, "IN", on=None)
    assert o.classification is not None
    assert o.classification.version == 1
    assert o.latest_run is not None
    assert o.latest_run.id == latest.id
    assert [d.outcome for d in o.decisions] == ["rejected", "approved"]
    assert o.review_reasons == []


async def test_history_is_capped_and_review_looks_past_rejections(w: World) -> None:
    await _decide(w, "approved", SHRIMP, run_id=w.run(SHRIMP).id)
    for _ in range(51):
        clock.advance(timedelta(minutes=1))
        await _decide(w, "rejected", run_id=w.run(TIGER).id)
    w.product.grade = "A"
    o = await _service(w).overview(w.product.id, "IN", on=None)
    assert [d.outcome for d in o.decisions] == ["rejected"] * 50
    assert o.review_reasons == ["facts_changed"]


async def test_changed_facts_and_a_withdrawn_line_reopen_review(w: World) -> None:
    run = w.run(OLD_BASMATI, on=OLD_DAY)
    await _decide(w, "approved", OLD_BASMATI, run_id=run.id, on=OLD_DAY)
    service = _service(w)
    assert (await service.overview(w.product.id, "IN", on=OLD_DAY)).review_reasons == []
    assert (await service.overview(w.product.id, "IN", on=None)).review_reasons == [
        "line_not_in_force"
    ]
    w.product.technical_name = "Oryza sativa"
    assert (await service.overview(w.product.id, "IN", on=None)).review_reasons == [
        "facts_changed",
        "line_not_in_force",
    ]


async def test_a_code_set_another_way_since_is_not_reviewed(w: World) -> None:
    await _decide(w, "approved", SHRIMP, run_id=w.run(SHRIMP).id)
    w.product.grade = "A"
    w.saved["IN"].export_code = TIGER
    assert (await _service(w).overview(w.product.id, "IN", on=None)).review_reasons == []
    w.saved["IN"].export_code = None
    assert (await _service(w).overview(w.product.id, "IN", on=None)).review_reasons == []
