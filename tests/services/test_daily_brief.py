"""The daily brief without a database (#130): facts computed by code from the owner dashboard, the
template brief, the number check on the model's wording (template fallback), the brief's local
time, and no model call while Purser is off."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, time
from decimal import Decimal
from typing import Any

import pytest

from app.ai.schemas.daily_brief import DailyBriefLine, DailyBriefWording
from app.clients.llm.base import ProviderRejectedError
from app.core.ai_features import DeploymentSwitches
from app.core.constants import ActorType
from app.core.payment_constants import AgeingBucket
from app.core.tenancy import TenantContext
from app.schemas.dashboard import (
    ApprovalsBlock,
    OverdueBlock,
    OverdueBucket,
    OwnerDashboard,
    ShipmentsAtRisk,
)
from app.schemas.money import CurrencyFigure, MoneyFigure
from app.services.ai_feature_service import AIFeatureGate
from app.services.daily_brief_service import (
    BriefFact,
    DailyBriefService,
    accept_wording,
    brief_facts,
    next_brief_at,
    template_text,
)
from tests.purser_support import make_router

pytestmark = pytest.mark.usefixtures("whatsapp_feature_enabled")

CTX = TenantContext(
    tenant_id=uuid.UUID(int=41), actor_type=ActorType.HUMAN, actor_id=uuid.UUID(int=42)
)
TASK = "brief_wording"


def _figure(*amounts: tuple[str, str, int]) -> MoneyFigure:
    return MoneyFigure(
        amounts=[CurrencyFigure(currency=c, amount=Decimal(a), count=n) for c, a, n in amounts],
        base=None,
    )


def _at_risk(*refs: str) -> Any:
    return [type("S", (), {"ref": r})() for r in refs]


def dashboard(
    *,
    approvals: int = 3,
    at_risk: tuple[str, ...] = ("EXP-0418", "EXP-0421"),
    overdue: tuple[tuple[str, str, int], ...] = (("USD", "30000", 2), ("USD", "12300", 1)),
    visible: bool = True,
) -> OwnerDashboard:
    buckets = [
        OverdueBucket.model_construct(
            bucket=AgeingBucket.D31_60, label="31-60", count=4, figure=_figure(("USD", "999", 4))
        ),
        OverdueBucket.model_construct(
            bucket=AgeingBucket.D61_90, label="61-90", count=2, figure=_figure(*overdue[:1])
        ),
        OverdueBucket.model_construct(
            bucket=AgeingBucket.D90_PLUS, label="90+", count=1, figure=_figure(*overdue[1:])
        ),
    ]
    return OwnerDashboard.model_construct(
        amounts_visible=visible,
        approvals=ApprovalsBlock(count=approvals, oldest_at=None, waiting_over_a_day=0),
        shipments_at_risk=ShipmentsAtRisk.model_construct(
            count=len(at_risk), blocking=len(at_risk), watch=0, items=_at_risk(*at_risk)
        ),
        overdue=OverdueBlock.model_construct(count=7, total=_figure(), buckets=buckets),
    )


FACTS = brief_facts(dashboard())
EXAMPLE = (
    "Good morning. 3 approvals wait for you · 2 shipments at risk (EXP-0418, EXP-0421) · "
    "USD 42,300.00 overdue 60+ days."
)


def wording(*lines: tuple[str, str]) -> DailyBriefWording:
    return DailyBriefWording(lines=[DailyBriefLine(fact_id=f, text=t) for f, t in lines])


# ---------------------------------------------------------------- facts and template


def test_facts_come_from_the_dashboard_only() -> None:
    assert [f.fact_id for f in FACTS] == ["approvals", "at_risk", "overdue_60"]
    # Only the 61-90 and 90+ buckets count as "60+ days", summed per currency.
    assert FACTS[2].text == "USD 42,300.00 overdue 60+ days"
    assert template_text(FACTS) == EXAMPLE


def test_facts_without_finance_access_are_counts_and_zeroes_are_left_out() -> None:
    facts = brief_facts(dashboard(approvals=1, at_risk=(), visible=False))
    assert [(f.fact_id, f.text) for f in facts] == [
        ("approvals", "1 approval waits for you"),
        ("overdue_60", "3 invoices overdue 60+ days"),
    ]
    assert template_text([]) == "Good morning. Nothing needs you today."


# ---------------------------------------------------------------- wording check


def test_ac4_wording_kept_only_when_every_number_is_in_its_fact() -> None:
    good = wording(
        ("approvals", "3 approvals are waiting"),
        ("at_risk", "EXP-0418 and EXP-0421 may miss their cut-off, 2 in all"),
        ("overdue_60", "USD 42,300 is overdue by more than 60 days."),
    )
    assert accept_wording(good, FACTS) == (
        "Good morning. 3 approvals are waiting · EXP-0418 and EXP-0421 may miss their cut-off, "
        "2 in all · USD 42,300 is overdue by more than 60 days."
    )
    invented = wording(
        ("approvals", "4 approvals are waiting"),
        ("at_risk", "2 shipments at risk"),
        ("overdue_60", "USD 42,300 overdue"),
    )
    assert accept_wording(invented, FACTS) is None
    moved = wording(  # a number from another fact
        ("approvals", "2 approvals are waiting"),
        ("at_risk", "3 shipments at risk"),
        ("overdue_60", "USD 42,300 overdue"),
    )
    assert accept_wording(moved, FACTS) is None
    missing = wording(("approvals", "3 approvals"), ("at_risk", "2 at risk"))
    assert accept_wording(missing, FACTS) is None
    repeated = wording(
        ("approvals", "3 approvals"), ("approvals", "3 approvals"), ("overdue_60", "USD 42,300")
    )
    assert accept_wording(repeated, FACTS) is None
    assert accept_wording(None, FACTS) is None


async def test_ac4_brief_and_fallback() -> None:
    pr = make_router()
    service = DailyBriefService(None, pr.router)  # type: ignore[arg-type]
    pr.fake.push(
        TASK,
        {
            "lines": [
                {"fact_id": "approvals", "text": "3 approvals wait"},
                {"fact_id": "at_risk", "text": "EXP-0418, EXP-0421 at risk"},
                {"fact_id": "overdue_60", "text": "USD 42,300.00 overdue past 60 days"},
            ]
        },
    )
    worded = await service._word(CTX, FACTS)
    assert worded is not None
    assert worded.startswith("Good morning. 3 approvals wait")
    # A number not in the facts: the wording is thrown away (the template goes).
    pr.fake.push(
        TASK,
        {
            "lines": [
                {"fact_id": "approvals", "text": "5 approvals wait"},
                {"fact_id": "at_risk", "text": "EXP-0418, EXP-0421 at risk"},
                {"fact_id": "overdue_60", "text": "USD 42,300.00 overdue"},
            ]
        },
    )
    assert await service._word(CTX, FACTS) is None
    # The model fails: no wording either.
    pr.fake.push(TASK, ProviderRejectedError("anthropic", "claude-haiku-5-5", "down"))
    assert await service._word(CTX, FACTS) is None
    # The facts went to the model as a data block, never as instructions.
    request = next(c.request for c in pr.fake.calls if c.request.task == TASK)
    sent = "\n".join(str(p) for m in request.messages for p in m.parts)
    assert "UNTRUSTED_DATA" in sent
    assert "EXP-0418" in sent


async def test_ac5_purser_off_makes_no_model_call() -> None:
    pr = make_router()
    off = AIFeatureGate(
        lambda ctx: None,  # type: ignore[arg-type, return-value]
        deployment=DeploymentSwitches(ai_enabled=False, features={}),
    )
    service = DailyBriefService(None, pr.router, features=off)  # type: ignore[arg-type]
    assert await service._word(CTX, FACTS) is None
    assert await DailyBriefService(None, None)._word(CTX, FACTS) is None  # type: ignore[arg-type]
    assert await service._word(CTX, [BriefFact("approvals", "1 approval waits for you")]) is None
    assert pr.fake.calls == []


# ---------------------------------------------------------------- when


@pytest.mark.parametrize(
    ("now", "zone", "due", "day"),
    [
        # 06:00 IST: today at 08:00 IST.
        (
            datetime(2026, 12, 12, 0, 30, tzinfo=UTC),
            "Asia/Kolkata",
            "2026-12-12T02:30",
            "2026-12-12",
        ),
        # 09:00 IST: tomorrow.
        (
            datetime(2026, 12, 12, 3, 30, tzinfo=UTC),
            "Asia/Kolkata",
            "2026-12-13T02:30",
            "2026-12-13",
        ),
        # Exactly at 08:00 local: the next one.
        (
            datetime(2026, 12, 12, 2, 30, tzinfo=UTC),
            "Asia/Kolkata",
            "2026-12-13T02:30",
            "2026-12-13",
        ),
        # Over a DST change, 08:00 stays 08:00 local (New York, 8 March 2026).
        (
            datetime(2026, 3, 7, 20, 0, tzinfo=UTC),
            "America/New_York",
            "2026-03-08T12:00",
            "2026-03-08",
        ),
        (
            datetime(2026, 3, 6, 20, 0, tzinfo=UTC),
            "America/New_York",
            "2026-03-07T13:00",
            "2026-03-07",
        ),
    ],
)
def test_ac4_brief_at_the_members_local_time(now: datetime, zone: str, due: str, day: str) -> None:
    at, local_day = next_brief_at(now, zone=zone)
    assert at.strftime("%Y-%m-%dT%H:%M") == due
    assert local_day == day


def test_brief_inside_quiet_hours_waits_for_their_end() -> None:
    now = datetime(2026, 12, 12, 0, 30, tzinfo=UTC)
    at, day = next_brief_at(now, zone="Asia/Kolkata", quiet_start=time(22), quiet_end=time(9, 30))
    assert at == datetime(2026, 12, 12, 4, 0, tzinfo=UTC)  # 09:30 IST
    assert day == "2026-12-12"


def test_the_brief_names_its_workspace() -> None:
    assert template_text(FACTS, "Sandbox Exports  Pvt") == (
        "Good morning. Sandbox Exports Pvt: 3 approvals wait for you · 2 shipments at risk "
        "(EXP-0418, EXP-0421) · USD 42,300.00 overdue 60+ days."
    )
    good = wording(
        ("approvals", "3 approvals"),
        ("at_risk", "EXP-0418, EXP-0421"),
        ("overdue_60", "USD 42,300"),
    )
    assert accept_wording(good, FACTS, "Acme 2") == (
        "Good morning. Acme 2: 3 approvals · EXP-0418, EXP-0421 · USD 42,300."
    )


async def test_no_brief_while_the_channel_is_off(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core.config import get_settings

    monkeypatch.setenv("OWNER_WHATSAPP_PROVIDER", "none")
    get_settings.cache_clear()
    try:
        pr = make_router()
        # No database is touched: `sessions` is None.
        result = await DailyBriefService(None, pr.router).send(  # type: ignore[arg-type]
            CTX, membership_id=uuid.UUID(int=1), day="2026-12-12"
        )
        assert result.outcome.value == "skipped"
        assert pr.fake.calls == []
    finally:
        monkeypatch.undo()
        get_settings.cache_clear()
