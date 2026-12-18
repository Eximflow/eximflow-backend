"""The daily brief on the member's own WhatsApp (#130, AG3.4).

**When**: a timer per member (`owner_whatsapp.daily_brief`, ADR 0022) at `BRIEF_HOUR` in the
member's time zone (channel preference, else profile, else UTC), pushed to the end of their quiet
hours when it falls inside them. Linking a number or saving the WhatsApp choices (events
`owner_channel.linked` / `owner_channel.preferences_set`) schedules the next one when `digest` is
chosen; each brief schedules the next day's. A member who drops `digest`, unlinks or leaves gets
no brief and no further timer. The timer only decides and enqueues: the brief task runs after the
timer's transaction commits, because it may call a model.

**What**: facts computed by code from the owner dashboard (`OwnerDashboardService`) as the member
sees it (their permissions, entities, amounts only with `finance:read`): approvals waiting,
shipments at risk with their references, invoices overdue 60+ days per currency. The template
brief is the default. With Purser on, `brief_wording` may re-word the facts: it gets them as a
data block and returns one line per fact id; a missing or repeated fact, or any number not in its
own fact, discards the wording and the template goes (like the report summary, #107). Purser off:
template only, no model call.

**How**: one `owner_whatsapp.send` outbox item (alert kind `digest`), keyed by member and local
date, so a redelivered timer or task sends one brief a day. The sender re-checks the link and the
choice at send time and uses the `owner_alert` template outside WhatsApp's 24-hour window.
"""

from __future__ import annotations

import json
import secrets
import uuid
from collections import defaultdict
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import JsonValue

from app.ai.readers.base import UntrustedText, content_ref, wrap_untrusted
from app.ai.reports.summary import money, numbers_in
from app.ai.router.router import ModelRouter, RunContext
from app.ai.router.selector import narrow_choices
from app.ai.schemas.daily_brief import DailyBriefWording
from app.clients.llm.base import LLMMessage, TextPart
from app.clients.queue.base import TaskQueue
from app.core import channel_hold, clock
from app.core.ai_features import AIFeature
from app.core.config import get_settings
from app.core.constants import ActorType, TaskQueueName
from app.core.copy.owner_purser import OWNER_PURSER
from app.core.logging import get_logger
from app.core.money_constants import DashboardPeriod
from app.core.owner_purser_constants import (
    BRIEF_HOUR,
    BRIEF_NOTIFICATION_KIND,
    BRIEF_WORDING_TASK,
    DAILY_BRIEF_TASK,
    DAILY_BRIEF_TIMER,
)
from app.core.owner_whatsapp_constants import (
    ALERT_TEXT_MAX,
    OWNER_WHATSAPP_SEND_KIND,
    OWNER_WHATSAPP_SUBJECT,
    OwnerAlertKind,
    OwnerTemplate,
    OwnerWhatsAppPurpose,
)
from app.core.payment_constants import AgeingBucket
from app.core.permissions import Permission
from app.core.tenancy import TenantContext
from app.db.session import SessionMaker, tenant_session
from app.models.audit import DomainEvent
from app.repositories import event_hooks
from app.repositories.approval import ApprovalRepositories
from app.repositories.dashboard import DashboardRepository
from app.repositories.event_hooks import HookScope
from app.repositories.identity import TenantRepository
from app.repositories.owner_channel import (
    OwnerChannelDirectory,
    UserChannelRepository,
    WhatsAppTarget,
)
from app.repositories.owner_purser import OwnerPurserRepository
from app.repositories.payments import PaymentLookups, PaymentRepositories
from app.repositories.reliability import OutboxRepository, TimerRepository
from app.schemas.dashboard import OwnerDashboard
from app.services.ai_feature_service import AIFeatureGate
from app.services.alerts.feed import AlertFeedService
from app.services.owner_channel_service import quiet_hold_until
from app.services.owner_dashboard_service import OwnerDashboardService
from app.services.phone_approval_service import member_actor
from app.services.purser_service import human_ctx

if TYPE_CHECKING:
    from app.repositories.unit_of_work import UnitOfWork
    from app.services.timer_handlers import TimerHandler, TimerHandlerRegistry, TimerJob

log = get_logger("daily_brief")

HOOK_NAME = "owner_whatsapp_daily_brief"
SCHEDULE_EVENTS = frozenset({"owner_channel.linked", "owner_channel.preferences_set"})
DIGEST = OwnerAlertKind.DIGEST.value
OVERDUE_60 = (AgeingBucket.D61_90, AgeingBucket.D90_PLUS)
AT_RISK_REFS = 3
MAX_CURRENCIES = 3
INSTRUCTION = (
    "Word every fact above as one short line and answer with the JSON object: for each, its "
    "fact_id and the line. Copy every number exactly from that fact."
)


# ---------------------------------------------------------------- facts (pure)


@dataclass(frozen=True, slots=True)
class BriefFact:
    fact_id: str
    text: str


def brief_facts(dash: OwnerDashboard) -> list[BriefFact]:
    """The brief's facts, in a fixed order; nothing that is zero."""
    facts: list[BriefFact] = []
    waiting = dash.approvals.count
    if waiting == 1:
        facts.append(BriefFact("approvals", OWNER_PURSER["fact_approvals_one"]))
    elif waiting > 1:
        facts.append(BriefFact("approvals", OWNER_PURSER["fact_approvals"].format(count=waiting)))
    at_risk = dash.shipments_at_risk
    if at_risk.count > 0:
        refs = ", ".join(s.ref for s in at_risk.items[:AT_RISK_REFS] if s.ref)
        if at_risk.count > AT_RISK_REFS and refs:
            refs += ", …"
        key = "fact_at_risk_one" if at_risk.count == 1 else "fact_at_risk"
        text = OWNER_PURSER[key].format(count=at_risk.count, refs=refs or "-")
        facts.append(BriefFact("at_risk", text))
    amounts: dict[str, Decimal] = defaultdict(Decimal)
    count = 0
    for bucket in dash.overdue.buckets:
        if bucket.bucket not in OVERDUE_60:
            continue
        count += bucket.count
        for figure in bucket.figure.amounts:
            if figure.amount is not None and figure.amount > 0:
                amounts[figure.currency] += figure.amount
    if dash.amounts_visible and amounts:
        ranked = sorted(amounts, key=lambda c: (-amounts[c], c))[:MAX_CURRENCIES]
        listed = ", ".join(money(amounts[c], c) for c in ranked)
        facts.append(
            BriefFact("overdue_60", OWNER_PURSER["fact_overdue_money"].format(amounts=listed))
        )
    elif count == 1:
        facts.append(BriefFact("overdue_60", OWNER_PURSER["fact_overdue_one"]))
    elif count > 1:
        facts.append(BriefFact("overdue_60", OWNER_PURSER["fact_overdue"].format(count=count)))
    return facts


def compose(lines: Sequence[str], workspace: str | None = None) -> str:
    """The brief's text: greeting and workspace name (code, never the model), then the lines."""
    body = OWNER_PURSER["brief_separator"].join(lines) if lines else OWNER_PURSER["brief_nothing"]
    if not body.endswith((".", "…")):
        body += "."
    greeting = OWNER_PURSER["brief_greeting"]
    if workspace:
        return OWNER_PURSER["brief_text_named"].format(
            greeting=greeting, workspace=" ".join(workspace.split())[:80], body=body
        )
    return OWNER_PURSER["brief_text"].format(greeting=greeting, body=body)


def template_text(facts: Sequence[BriefFact], workspace: str | None = None) -> str:
    """The deterministic brief (Purser off, no facts to word, or the wording was refused)."""
    return compose([f.text for f in facts], workspace)


def accept_wording(
    output: DailyBriefWording | None, facts: Sequence[BriefFact], workspace: str | None = None
) -> str | None:
    """The model's brief, or None: every fact worded exactly once, no unknown fact, and every
    number in a line is a number of that line's own fact."""
    if output is None or not facts:
        return None
    by_id = {f.fact_id: f for f in facts}
    seen: set[str] = set()
    lines: list[str] = []
    for line in output.lines:
        fact = by_id.get(line.fact_id)
        text = " ".join(line.text.split()).rstrip(".")
        if fact is None or fact.fact_id in seen or not text:
            return None
        if not numbers_in(text) <= numbers_in(fact.text):
            return None
        seen.add(fact.fact_id)
        lines.append(text)
    if seen != set(by_id):
        return None
    return compose(lines, workspace)


def facts_json(facts: Sequence[BriefFact]) -> str:
    return json.dumps(
        [{"fact_id": f.fact_id, "text": f.text} for f in facts],
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )


# ---------------------------------------------------------------- timing (pure)


def _zone(*names: str | None) -> str:
    for name in names:
        if not name:
            continue
        try:
            ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError):
            continue
        return name
    return "UTC"


def next_brief_at(
    after: datetime,
    *,
    zone: str,
    quiet_start: time | None = None,
    quiet_end: time | None = None,
) -> tuple[datetime, str]:
    """The next brief strictly after `after` (UTC) and its local date: `BRIEF_HOUR` local, built in
    the zone (DST-safe), then held to the end of quiet hours when it falls inside them."""
    tz = ZoneInfo(zone)
    local = after.astimezone(tz)
    slot = datetime.combine(local.date(), time(BRIEF_HOUR), tzinfo=tz)
    if slot <= after:
        slot = datetime.combine(local.date() + timedelta(days=1), time(BRIEF_HOUR), tzinfo=tz)
    day = slot.date().isoformat()
    due = slot.astimezone(ZoneInfo("UTC"))
    held = quiet_hold_until(due, start=quiet_start, end=quiet_end, zone=zone)
    return (held or due), day


def brief_key(membership_id: uuid.UUID, day: str) -> str:
    return f"owner-brief:{membership_id}:{day}"


async def schedule_next_brief(
    timers: TimerRepository, tenant_id: uuid.UUID, target: WhatsAppTarget, *, after: datetime
) -> datetime:
    due, day = next_brief_at(
        after,
        zone=_zone(target.timezone, target.user_timezone),
        quiet_start=target.quiet_hours_start,
        quiet_end=target.quiet_hours_end,
    )
    await timers.schedule(
        tenant_id=tenant_id,
        kind=DAILY_BRIEF_TIMER,
        subject_type=OWNER_WHATSAPP_SUBJECT,
        subject_id=target.user_channel_id,
        due_at=due,
        payload={
            "membership_id": str(target.membership_id),
            "user_id": str(target.user_id),
            "day": day,
        },
        dedupe_key=brief_key(target.membership_id, day),
    )
    return due


# ---------------------------------------------------------------- scheduling (hook + timer)


def _audience(event: DomainEvent) -> list[uuid.UUID]:
    raw = (event.payload or {}).get("audience_user_ids") or []
    out: list[uuid.UUID] = []
    for value in raw if isinstance(raw, list) else []:
        try:
            out.append(uuid.UUID(str(value)))
        except ValueError:
            continue
    return out


async def schedule_on_choice(scope: HookScope, ctx: TenantContext, event: DomainEvent) -> int:
    """A member linked a number or saved their choices: arm their next brief if `digest` is
    chosen (moving a pending one for the same day). Returns how many were armed."""
    if channel_hold.blocked("whatsapp"):
        return 0
    if get_settings().owner_whatsapp_provider == "none":
        return 0
    users = _audience(event)
    targets = await scope.repo(OwnerChannelDirectory).whatsapp_targets(users)
    armed = 0
    for target in targets.values():
        if DIGEST in target.kinds:
            await schedule_next_brief(
                scope.repo(TimerRepository), ctx.tenant_id, target, after=clock.now()
            )
            armed += 1
    return armed


async def _hook(scope: HookScope, ctx: TenantContext, event: DomainEvent) -> None:
    await schedule_on_choice(scope, ctx, event)


def install() -> None:
    """Called with the notification hooks at app and worker start-up (idempotent)."""
    event_hooks.register(HOOK_NAME, SCHEDULE_EVENTS, _hook)


def make_brief_handler(
    queue: Callable[[], TaskQueue],
) -> TimerHandler:
    async def handle(ctx: TenantContext, uow: UnitOfWork, job: TimerJob) -> None:
        """Still chosen: arm tomorrow's, then queue today's brief once this commits."""
        if channel_hold.blocked("whatsapp"):
            return
        try:
            user_id = uuid.UUID(str(job.payload.get("user_id")))
            membership_id = uuid.UUID(str(job.payload.get("membership_id")))
        except ValueError:
            log.warning("daily_brief_timer_malformed", timer_id=str(job.id))
            return
        day = str(job.payload.get("day") or job.due_at.date().isoformat())
        target = (await uow.repo(OwnerChannelDirectory).whatsapp_targets([user_id])).get(user_id)
        if target is None or target.membership_id != membership_id or DIGEST not in target.kinds:
            return
        after = max(clock.now(), job.due_at) + timedelta(minutes=1)
        await schedule_next_brief(uow.timers, ctx.tenant_id, target, after=after)
        payload: dict[str, JsonValue] = {"membership_id": str(membership_id), "day": day}

        async def enqueue() -> None:
            await queue().enqueue(DAILY_BRIEF_TASK, ctx, payload, queue=TaskQueueName.AI_FAST)

        uow.repo(OwnerPurserRepository).after_commit(enqueue)

    return handle


def register_daily_brief_timers(
    registry: TimerHandlerRegistry, queue: Callable[[], TaskQueue] | None = None
) -> None:
    if queue is None:
        from app.clients.queue.factory import get_task_queue

        queue = get_task_queue
    registry.register(DAILY_BRIEF_TIMER, make_brief_handler(queue))


# ---------------------------------------------------------------- the brief


class BriefOutcome(StrEnum):
    SENT = "sent"
    DUPLICATE = "duplicate"
    SKIPPED = "skipped"


@dataclass(frozen=True)
class BriefResult:
    outcome: BriefOutcome
    text: str | None = None
    worded: bool = False


class DailyBriefService:
    def __init__(
        self,
        sessions: SessionMaker,
        router: ModelRouter | None,
        *,
        features: AIFeatureGate | None = None,
    ) -> None:
        self._sessions = sessions
        self._router = router
        self._features = features

    async def send(self, ctx: TenantContext, *, membership_id: uuid.UUID, day: str) -> BriefResult:
        if channel_hold.blocked("whatsapp"):
            return BriefResult(BriefOutcome.SKIPPED)
        if get_settings().owner_whatsapp_provider == "none":
            # The channel is off in this deployment (as for alerts, `route_alerts`).
            return BriefResult(BriefOutcome.SKIPPED)
        system = TenantContext(tenant_id=ctx.tenant_id, actor_type=ActorType.SYSTEM)
        key = brief_key(membership_id, day)
        async with tenant_session(system, self._sessions) as s:
            repos = ApprovalRepositories.on(s)
            membership = await repos.memberships.get(membership_id)
            user = await member_actor(repos, membership) if membership is not None else None
            if user is None:
                return BriefResult(BriefOutcome.SKIPPED)
            target = (await OwnerChannelDirectory(s).whatsapp_targets([user.user_id])).get(
                user.user_id
            )
            if (
                target is None
                or target.membership_id != membership_id
                or DIGEST not in target.kinds
            ):
                return BriefResult(BriefOutcome.SKIPPED)
            # A number is answered by one workspace at a time (its link's active workspace): a
            # member of several gets the brief of that one only.
            link = await UserChannelRepository(s).get(target.user_channel_id)
            if link is None or link.active_tenant_id != ctx.tenant_id:
                return BriefResult(BriefOutcome.SKIPPED)
            tenant = await TenantRepository(s).get(ctx.tenant_id)
            workspace = tenant.name if tenant is not None else None
            if await OwnerPurserRepository(s).queued(key):
                return BriefResult(BriefOutcome.DUPLICATE)
        if not ({Permission.TRADE_READ, Permission.FINANCE_READ} & set(user.permissions)):
            return BriefResult(BriefOutcome.SKIPPED)
        hctx = human_ctx(user)
        async with tenant_session(hctx, self._sessions) as s:
            dashboard = await OwnerDashboardService(
                hctx,
                DashboardRepository(s),
                PaymentRepositories.on(s),
                PaymentLookups.on(s),
                amounts_visible=Permission.FINANCE_READ in user.permissions,
                alerts=AlertFeedService(hctx, s, user),
            ).dashboard(DashboardPeriod.MONTH)
        facts = brief_facts(dashboard)
        worded = await self._word(hctx, facts, workspace)
        text = (worded or template_text(facts, workspace))[:ALERT_TEXT_MAX]
        title = (
            OWNER_PURSER["brief_title_named"].format(workspace=" ".join(workspace.split())[:80])
            if workspace
            else OWNER_PURSER["brief_title"]
        )
        async with tenant_session(system, self._sessions) as s:
            await OutboxRepository(s).enqueue(
                tenant_id=ctx.tenant_id,
                kind=OWNER_WHATSAPP_SEND_KIND,
                payload={
                    "purpose": OwnerWhatsAppPurpose.ALERT.value,
                    "user_channel_id": str(target.user_channel_id),
                    "user_id": str(user.user_id),
                    "membership_id": str(membership_id),
                    "to": target.address,
                    "alert_kind": DIGEST,
                    "notification_kind": BRIEF_NOTIFICATION_KIND,
                    "template": OwnerTemplate.ALERT.value,
                    "params": [title, text[:1024]],
                    "text": text,
                    "summary": title[:300],
                },
                idempotency_key=key,
                now=clock.now(),
                subject_type=OWNER_WHATSAPP_SUBJECT,
                subject_id=target.user_channel_id,
            )
        return BriefResult(BriefOutcome.SENT, text, worded is not None)

    async def _word(
        self, ctx: TenantContext, facts: Sequence[BriefFact], workspace: str | None = None
    ) -> str | None:
        """The model's wording, or None (Purser off: no call at all)."""
        if self._router is None or not facts:
            return None
        if self._features is not None and not await self._features.enabled(ctx, AIFeature.PURSER):
            return None
        item = UntrustedText(text=facts_json(facts), source="facts")
        message = LLMMessage(
            "user",
            (
                TextPart(wrap_untrusted(item, secrets.token_hex(8))),
                TextPart(INSTRUCTION),
            ),
        )
        try:
            result = await self._router.run(
                ctx,
                BRIEF_WORDING_TASK,
                messages=[message],
                output_type=narrow_choices(
                    DailyBriefWording, {"lines.fact_id": [f.fact_id for f in facts]}
                ),
                meta=RunContext(
                    workflow="daily_brief",
                    node="wording",
                    input_refs={"facts": content_ref(item)},
                ),
            )
        except Exception as exc:  # noqa: BLE001 - the template brief always goes
            log.warning("daily_brief_wording_failed", error=type(exc).__name__)
            return None
        if not result.ok or result.output is None:
            return None
        return accept_wording(result.output, facts, workspace)


__all__ = [
    "BriefFact",
    "BriefOutcome",
    "BriefResult",
    "DailyBriefService",
    "accept_wording",
    "brief_facts",
    "brief_key",
    "install",
    "next_brief_at",
    "register_daily_brief_timers",
    "schedule_next_brief",
    "template_text",
]
