"""#998 money at risk: the `proceeds_caution_risk` kind from #885's alert, hermetic. The line, its
action and `passed` flag, the grand total that counts the same money once (`in_grand_total`), no
query for a pack without a caution rule, and the permission gate. Exact Decimal amounts."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Collection
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any, NoReturn, cast

import pytest

from app.core.access_policy import AccessPolicy
from app.core.alert_constants import AlertKind
from app.core.constants import ActorType
from app.core.copy.money_at_risk import (
    MONEY_AT_RISK_ACTION_LABELS,
    MONEY_AT_RISK_EXPLANATIONS,
    MONEY_AT_RISK_KIND_LABELS,
)
from app.core.money_at_risk_constants import (
    NOT_IN_GRAND_TOTAL,
    MoneyAtRiskKind,
    MoneyAtRiskResolution,
    SuggestedActionCode,
)
from app.core.money_constants import AlertSeverity
from app.core.permissions import Permission
from app.core.tenancy import TenantContext
from app.models.tenant import Tenant
from app.repositories.money_at_risk import SubjectState
from app.schemas.money_at_risk import MoneyAtRisk
from app.services.alerts.registry import AlertContext, RawAlert, source_for
from app.services.alerts.sources.proceeds_caution import ProceedsCautionSource, countdown_href
from app.services.money_at_risk.service import (
    MONEY_KIND_OF,
    RULES,
    MoneyAtRiskParts,
    MoneyAtRiskService,
    _line,
    collect,
    explanation,
    grand_total_amounts,
    in_grand_total,
    resolution_for,
    risk_item,
)
from app.services.money_figures import Figures

TODAY = date(2026, 12, 11)
NOW = datetime(2026, 12, 11, 10, 0, tzinfo=UTC)
CAUTION = MoneyAtRiskKind.PROCEEDS_CAUTION_RISK
RULE = "Further exports only against full advance payment or an irrevocable letter of credit"


def caution_alert(
    *,
    days_to_limit: int = 10,
    severity: AlertSeverity = AlertSeverity.WARNING,
    amount: str = "12000",
    currency: str = "USD",
    declaration_id: uuid.UUID | None = None,
) -> RawAlert:
    """What #885's source returns for one open shipping bill."""
    sb = declaration_id or uuid.uuid4()
    return RawAlert(
        kind=AlertKind.PROCEEDS_CAUTION_RISK,
        severity=severity,
        subject_type="customs_declaration",
        subject_id=sb,
        subject_ref="SB-4410021",
        href=countdown_href(sb),
        due_on=TODAY + timedelta(days=days_to_limit),
        params={"customer": "Rhein Chemie Synthetic GmbH", "rule": RULE},
        amount=(currency, Decimal(amount)),
    )


def deadline_alert(amount: str = "12000", currency: str = "USD") -> RawAlert:
    """The same bill's invoice, already past its proceeds deadline."""
    return RawAlert(
        kind=AlertKind.PROCEEDS_DEADLINE_PASSED,
        severity=AlertSeverity.CRITICAL,
        subject_type="invoice",
        subject_id=uuid.uuid4(),
        subject_ref="INV-1",
        href="/payments/invoices/x",
        due_on=TODAY - timedelta(days=355),
        params={"customer": "Rhein Chemie Synthetic GmbH"},
        amount=(currency, Decimal(amount)),
    )


def actx(tenant: Tenant | None) -> AlertContext:
    return AlertContext(
        today=TODAY,
        now=NOW,
        base_currency="INR",
        amounts_visible=True,
        tenant=tenant,
        policy=AccessPolicy.build(Permission),
        user_id=None,
    )


# ---------------------------------------------------------------- D1, D2


def test_kind_wiring() -> None:
    feed_kind, rule = RULES[CAUTION]
    assert feed_kind is AlertKind.PROCEEDS_CAUTION_RISK
    # #885's source, reused: the rule is its `collect`, and it reads with finance:read (D5).
    assert getattr(rule, "__self__", None).__class__ is ProceedsCautionSource
    source = source_for(feed_kind)
    assert source is not None
    assert source.read_permission is Permission.FINANCE_READ
    assert MONEY_KIND_OF[AlertKind.PROCEEDS_CAUTION_RISK] is CAUTION
    # In the enum (its position is not asserted: later kinds are appended after it).
    assert CAUTION in list(MoneyAtRiskKind)
    assert SuggestedActionCode.CHASE_BUYER_BEFORE_LIMIT in list(SuggestedActionCode)
    assert MONEY_AT_RISK_KIND_LABELS[CAUTION.value]
    assert MONEY_AT_RISK_ACTION_LABELS["chase_buyer_before_limit"]
    assert {"proceeds_caution_risk", "proceeds_caution_risk_passed"} <= set(
        MONEY_AT_RISK_EXPLANATIONS
    )


# ---------------------------------------------------------------- AC1


def test_ac1_ten_days_from_the_limit() -> None:
    raw = caution_alert(days_to_limit=10)
    item = risk_item(raw, TODAY)
    assert item is not None
    assert item.kind is CAUTION
    # --- #1058 the key carries the line's currency
    assert item.key == f"proceeds_caution_risk:customs_declaration:{raw.subject_id}:USD"
    assert (item.currency, item.amount) == ("USD", Decimal("12000"))
    assert item.action is SuggestedActionCode.CHASE_BUYER_BEFORE_LIMIT
    assert item.passed is False
    assert item.raw.severity is AlertSeverity.WARNING

    line = _line(item, Decimal("1008000.0000"), TODAY, TODAY)
    assert line.kind is CAUTION
    assert (line.currency, line.amount) == ("USD", Decimal("12000"))
    assert str(line.model_dump(mode="json")["amount"]) == "12000.0000"
    assert line.suggested_action.code is SuggestedActionCode.CHASE_BUYER_BEFORE_LIMIT
    assert line.suggested_action.label == "Chase the buyer before the limit"
    assert line.days_left == 10
    assert line.due_on == date(2026, 12, 21)
    assert line.subject.href == f"/payments/realisation/countdown?declaration_id={raw.subject_id}"
    assert line.subject.type == "customs_declaration"
    assert line.explanation == (
        "USD 12,000.00 from Rhein Chemie Synthetic GmbH is still not realised; from 21 Dec 2026 "
        f"(10 days left) the regulator's limit applies: {RULE}. Chase the buyer before then."
    )


# ---------------------------------------------------------------- AC2


def test_ac2_past_the_limit_is_passed_and_critical() -> None:
    raw = caution_alert(days_to_limit=-11, severity=AlertSeverity.CRITICAL)
    item = risk_item(raw, TODAY)
    assert item is not None
    assert item.passed is True
    assert item.raw.severity is AlertSeverity.CRITICAL
    assert item.action is SuggestedActionCode.CHASE_BUYER_BEFORE_LIMIT
    assert (item.currency, item.amount) == ("USD", Decimal("12000"))
    assert explanation(item, TODAY) == (
        "USD 12,000.00 from Rhein Chemie Synthetic GmbH is still not realised and the "
        f"regulator's limit applies since 30 Nov 2026: {RULE}. Chase the buyer and talk to "
        "your bank."
    )
    # `passed` follows the alert's severity (D2): a bill on the caution list is critical even
    # when the limit date itself is still ahead; a warning is never passed.
    listed = risk_item(caution_alert(days_to_limit=5, severity=AlertSeverity.CRITICAL), TODAY)
    assert listed is not None
    assert listed.passed is True
    warning = risk_item(caution_alert(days_to_limit=0), TODAY)
    assert warning is not None
    assert warning.passed is False


def test_explanation_without_a_rule_label() -> None:
    raw = caution_alert()
    raw.params.pop("rule")
    item = risk_item(raw, TODAY)
    assert item is not None
    sentence = explanation(item, TODAY)
    assert "the regulator's limit applies: the regulator's limit." in sentence
    assert "{" not in sentence


# ---------------------------------------------------------------- AC3


def test_ac3_grand_total_counts_the_money_once() -> None:
    deadline = risk_item(deadline_alert(), TODAY)
    caution = risk_item(caution_alert(), TODAY)
    assert deadline is not None
    assert caution is not None
    assert deadline.kind is MoneyAtRiskKind.PROCEEDS_DEADLINE
    fig = Figures("USD", {})
    total = fig.make(grand_total_amounts([deadline, caution]))
    assert [(a.currency, a.amount, a.count) for a in total.amounts] == [
        ("USD", Decimal("12000"), 1)
    ]
    assert total.base == Decimal("12000")
    assert frozenset({CAUTION}) == NOT_IN_GRAND_TOTAL
    assert [k for k in MoneyAtRiskKind if not in_grand_total(k)] == [CAUTION]


class _FakeAIRows:
    async def fields(self) -> dict[str, Any]:
        return {}

    async def ranking(self, keys: Collection[str]) -> None:
        return None

    async def claim_brokers(self, ids: Collection[uuid.UUID]) -> dict[uuid.UUID, uuid.UUID]:
        return {}

    forward_banks = invoice_customers = realisation_customers = claim_brokers


class _FakeItems:
    async def first_seen(self, keys: Collection[str]) -> dict[str, date]:
        return {}


def _service() -> MoneyAtRiskService:
    service = MoneyAtRiskService(
        TenantContext(tenant_id=uuid.uuid4(), actor_type=ActorType.SYSTEM),
        cast(Any, None),
        cast(Any, None),
        permissions=set(Permission),
        policy=AccessPolicy.build(Permission),
        user_id=None,
    )
    service._ai_rows = cast(Any, _FakeAIRows())
    service._items = cast(Any, _FakeItems())
    return service


def test_ac3_response_totals_and_in_grand_total() -> None:
    deadline = risk_item(deadline_alert(), TODAY)
    caution = risk_item(caution_alert(), TODAY)
    other = risk_item(deadline_alert("250.5", "EUR"), TODAY)
    assert deadline is not None
    assert caution is not None
    assert other is not None
    parts = MoneyAtRiskParts(
        tenant=None,
        actx=actx(None),
        items=[deadline, caution, other],
        recovered=[],
        recovered_since=date(2026, 4, 1),
    )
    built: MoneyAtRisk = asyncio.run(_service()._build(parts, Figures("INR", {}), []))
    # Both lines are listed.
    assert sorted(i.kind.value for i in built.items) == [
        "proceeds_caution_risk",
        "proceeds_deadline",
        "proceeds_deadline",
    ]
    # The grand total counts USD 12,000 once.
    assert [(a.currency, a.amount, a.count) for a in built.total.amounts] == [
        ("EUR", Decimal("250.5"), 1),
        ("USD", Decimal("12000"), 1),
    ]
    kinds = {k.kind: k for k in built.kinds}
    assert list(kinds) == list(MoneyAtRiskKind)
    caution_total = kinds[CAUTION]
    assert caution_total.in_grand_total is False
    assert caution_total.count == 1
    assert [(a.currency, a.amount) for a in caution_total.total.amounts] == [
        ("USD", Decimal("12000"))
    ]
    assert all(k.in_grand_total for k in built.kinds if k.kind is not CAUTION)
    assert kinds[MoneyAtRiskKind.PROCEEDS_DEADLINE].count == 2
    dumped = built.model_dump(mode="json")
    assert {k["kind"]: k["in_grand_total"] for k in dumped["kinds"]} == {
        k.value: k is not CAUTION for k in MoneyAtRiskKind
    }

    # The owner dashboard's figure follows the same rule.
    block = _service().block(parts, Figures("INR", {}))
    assert [(a.currency, a.amount) for a in block.total.amounts] == [
        ("EUR", Decimal("250.5")),
        ("USD", Decimal("12000")),
    ]
    assert block.count == 2


# ---------------------------------------------------------------- AC4, D8


class _NoQueries:
    """A session that fails the test on any use."""

    def __getattr__(self, name: str) -> NoReturn:
        raise AssertionError(f"the session was used: {name}")


@pytest.mark.parametrize("country", ["AE", "US", "GB", "DE"])
def test_ac4_no_caution_rule_no_line_no_query(country: str) -> None:
    tenant = Tenant(id=uuid.uuid4(), name="Synthetic", country=country, base_currency="USD")
    got = asyncio.run(collect(cast(Any, _NoQueries()), actx(tenant), None, [CAUTION]))
    assert got.items == []
    assert got.capped == frozenset()
    # No workspace at all: the same.
    none = asyncio.run(collect(cast(Any, _NoQueries()), actx(None), None, [CAUTION]))
    assert none.items == []


# ---------------------------------------------------------------- AC5


def test_ac5_without_finance_read_the_kind_never_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    async def spy(db: object, ctx: object) -> list[RawAlert]:
        calls.append("called")
        return [caution_alert()]

    monkeypatch.setitem(RULES, CAUTION, (AlertKind.PROCEEDS_CAUTION_RISK, spy))
    others = set(Permission) - {Permission.FINANCE_READ}
    denied = asyncio.run(collect(cast(Any, None), actx(None), others, [CAUTION]))
    assert denied.items == []
    assert calls == []
    allowed = asyncio.run(
        collect(cast(Any, None), actx(None), {Permission.FINANCE_READ}, [CAUTION])
    )
    assert [i.kind for i in allowed.items] == [CAUTION]
    assert calls == ["called"]


# ---------------------------------------------------------------- D6


@pytest.mark.parametrize(
    "state",
    [None, SubjectState(), SubjectState(status="paid"), SubjectState(status="expired")],
)
def test_d6_never_lost(state: SubjectState | None) -> None:
    got = resolution_for(CAUTION, "customs_declaration", state)
    assert got is MoneyAtRiskResolution.CLEARED
