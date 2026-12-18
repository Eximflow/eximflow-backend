"""Alerts to a member's own WhatsApp (#124, ADR 0210 §7), always through the outbox (hard rule 4).

1. **Routing** (an event hook beside the in-app notifications, same rules table): for an event
   `notification_rules.RULES` handles, the rule's drafts whose notification kind maps to a
   WhatsApp alert kind (`ALERT_KIND_FOR`) go to every recipient who (a) passes the same checks as
   in-app notifications (not the actor, may read the record, may see cost documents), (b) is an
   active member of *this* workspace with a live verified number, and (c) chose that alert kind in
   this workspace's preferences. Each becomes one `owner_whatsapp.send` outbox item, keyed by the
   notification's dedupe key and the recipient, so a replay queues nothing new.
2. **Quiet hours**: inside the member's quiet hours (in their time zone) the item is not queued
   yet: a `owner_whatsapp.quiet_release` timer due at the window's end queues it then (same key).
3. **Sending** (`OwnerWhatsAppSender`, the outbox action sender): re-checks the link, the member
   and their choice inside the tenant transaction, then sends free text inside WhatsApp's 24-hour
   service window and the `owner_alert` template outside it. Link codes always go as the
   `link_code` template.

Messages to a member are internal (to a member, about their own work), not outward to a party:
no approval, but outbox + idempotency key like everything else. Not an AI feature: nothing here
reads a switch or calls a model, so alerts keep flowing with AI off.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, JsonValue, ValidationError

from app.clients.channels.base import SendError, SendResult
from app.clients.owner_whatsapp.base import OwnerWhatsApp, OwnerWhatsAppError, SendReceipt
from app.core import channel_hold, clock
from app.core.access_policy import cost_documents_visible
from app.core.config import get_settings
from app.core.copy.owner_whatsapp import OWNER_WHATSAPP
from app.core.localization import copy_language
from app.core.logging import get_logger
from app.core.owner_whatsapp_constants import (
    ALERT_KIND_FOR,
    ALERT_TEXT_MAX,
    OWNER_WHATSAPP_SEND_KIND,
    OWNER_WHATSAPP_SUBJECT,
    QUIET_RELEASE_TIMER,
    OwnerTemplate,
    OwnerWhatsAppPurpose,
)
from app.core.tenancy import TenantContext
from app.db.session import SessionMaker, tenant_session
from app.models.audit import DomainEvent
from app.repositories import event_hooks
from app.repositories.event_hooks import HookScope
from app.repositories.owner_channel import OwnerChannelDirectory, UserChannelRepository
from app.repositories.reliability import OutboxRepository, TimerRepository
from app.repositories.unit_of_work import UnitOfWork
from app.services.owner_channel_service import in_service_window, quiet_hold_until

if TYPE_CHECKING:
    from app.services.timer_handlers import TimerHandlerRegistry, TimerJob

log = get_logger("owner_whatsapp")

HOOK_NAME = "owner_whatsapp_alerts"


# ---------------------------------------------------------------- 1. routing


async def route_alerts(scope: HookScope, ctx: TenantContext, event: DomainEvent) -> int:
    """Queue (or hold for quiet hours) the WhatsApp alerts `event` calls for; returns how many."""
    if channel_hold.blocked("whatsapp"):
        return 0
    from app.services import notification_rules as nr

    if get_settings().owner_whatsapp_provider == "none":
        return 0
    rule = nr.RULES.get(event.type)
    if rule is None:
        return 0
    rc = nr.RuleContext(scope)
    drafts = [d for d in await rule(rc, event) if d.kind.value in ALERT_KIND_FOR]
    if not drafts:
        return 0
    wanted = list(dict.fromkeys(r for d in drafts for r in d.recipients))
    targets = await scope.repo(OwnerChannelDirectory).whatsapp_targets(wanted)
    if not targets:
        return 0
    lookup = set(targets) | ({event.actor_id} if event.actor_id else set())
    members = await rc.members.by_ids(list(lookup))
    actor = members.get(event.actor_id) if event.actor_id else None
    costly = await nr._cost_bearing(scope, drafts)
    outbox = scope.repo(OutboxRepository)
    timers = scope.repo(TimerRepository)
    now = clock.now()
    queued = 0
    for draft in drafts:
        alert_kind = ALERT_KIND_FOR[draft.kind.value]
        params = {**draft.params, "actor": nr._actor_name(actor, event)}
        for recipient in dict.fromkeys(draft.recipients):
            target = targets.get(recipient)
            member = members.get(recipient)
            if target is None or member is None or recipient == event.actor_id:
                continue
            if alert_kind.value not in target.kinds or not nr._may_read(member, draft):
                continue
            if draft.subject_id in costly and not cost_documents_visible(member.policy):
                continue
            with copy_language(member.language):
                title, body = nr.render(draft.kind, params)
                text = (
                    OWNER_WHATSAPP["alert_text_body"].format(title=title, body=body)
                    if body
                    else OWNER_WHATSAPP["alert_text"].format(title=title)
                )
            payload: dict[str, Any] = {
                "purpose": OwnerWhatsAppPurpose.ALERT.value,
                "user_channel_id": str(target.user_channel_id),
                "user_id": str(recipient),
                "membership_id": str(target.membership_id),
                "to": target.address,
                "alert_kind": alert_kind.value,
                "notification_kind": draft.kind.value,
                "template": OwnerTemplate.ALERT.value,
                "params": [title[:1024], (body or title)[:1024]],
                "text": text[:ALERT_TEXT_MAX],
                "summary": title[:300],
                # --- #125 phone approvals: the record, so an approval alert becomes a card.
                "subject_type": draft.subject_type,
                "subject_id": str(draft.subject_id) if draft.subject_id else None,
            }
            key = f"owner-whatsapp:{draft.key}:{recipient}"[:200]
            hold = quiet_hold_until(
                now,
                start=target.quiet_hours_start,
                end=target.quiet_hours_end,
                zone=target.timezone,
                fallback_zone=target.user_timezone,
            )
            if hold is not None:
                await timers.schedule(
                    tenant_id=ctx.tenant_id,
                    kind=QUIET_RELEASE_TIMER,
                    subject_type=OWNER_WHATSAPP_SUBJECT,
                    subject_id=target.user_channel_id,
                    due_at=hold,
                    payload={"idempotency_key": key, "item": payload},
                    dedupe_key=key,
                )
            else:
                await _enqueue(outbox, ctx, payload, key, target.user_channel_id)
            queued += 1
    return queued


async def _enqueue(
    outbox: OutboxRepository,
    ctx: TenantContext,
    payload: dict[str, Any],
    key: str,
    user_channel_id: uuid.UUID,
) -> None:
    await outbox.enqueue(
        tenant_id=ctx.tenant_id,
        kind=OWNER_WHATSAPP_SEND_KIND,
        payload=payload,
        idempotency_key=key,
        now=clock.now(),
        subject_type=OWNER_WHATSAPP_SUBJECT,
        subject_id=user_channel_id,
    )


async def _hook(scope: HookScope, ctx: TenantContext, event: DomainEvent) -> None:
    await route_alerts(scope, ctx, event)


def install() -> None:
    """Registered next to the in-app notifications (`notification_rules.install`), on the same
    event types; its own savepoint, so a failure here never undoes a notification."""
    from app.services.notification_rules import RULES

    event_hooks.register(HOOK_NAME, frozenset(RULES), _hook)


# ---------------------------------------------------------------- 2. quiet hours


async def release_quiet_alert(ctx: TenantContext, uow: UnitOfWork, job: TimerJob) -> None:
    """The member's quiet hours ended: queue the held alert (idempotent by its key)."""
    if channel_hold.blocked("whatsapp"):
        return
    key = job.payload.get("idempotency_key")
    item = job.payload.get("item")
    if not isinstance(key, str) or not isinstance(item, dict):
        log.warning("owner_whatsapp_quiet_release_malformed", timer_id=str(job.id))
        return
    await _enqueue(uow.repo(OutboxRepository), ctx, dict(item), key, job.subject_id)


def register_owner_whatsapp_timers(registry: TimerHandlerRegistry) -> None:
    registry.register(QUIET_RELEASE_TIMER, release_quiet_alert)


# ---------------------------------------------------------------- 3. sending


class _Item(BaseModel):
    purpose: OwnerWhatsAppPurpose
    user_channel_id: uuid.UUID
    user_id: uuid.UUID
    to: str
    template: str
    params: list[str] = []
    text: str | None = None
    alert_kind: str | None = None
    # --- #125 phone approvals
    membership_id: uuid.UUID | None = None
    notification_kind: str | None = None
    subject_type: str | None = None
    subject_id: uuid.UUID | None = None


class OwnerWhatsAppSender:
    """Carries `owner_whatsapp.send` outbox items (an outbox action sender, like web push).

    No transaction is held across the network call: check (one transaction), send, done. Any
    "no" in the check fails the item for good (`recipient_changed`), nothing is sent."""

    def __init__(self, sessions: SessionMaker, port: OwnerWhatsApp, *, language: str) -> None:
        self._sessions = sessions
        self._port = port
        self._language = language
        # --- #125 phone approvals: an approval alert goes as an approval card.
        from app.services.phone_approval_service import PhoneApprovalCards

        self._cards = PhoneApprovalCards(sessions)

    @property
    def kinds(self) -> frozenset[str]:
        return frozenset({OWNER_WHATSAPP_SEND_KIND})

    async def send(
        self,
        ctx: TenantContext,
        kind: str,
        payload: Mapping[str, JsonValue],
        *,
        idempotency_key: str,
    ) -> SendResult:
        if channel_hold.blocked("whatsapp"):
            raise SendError("channel_disabled", retryable=False, code="channel_disabled")
        try:
            item = _Item.model_validate(dict(payload))
        except ValidationError as exc:
            raise SendError("malformed owner whatsapp item", retryable=False) from exc
        free_text = await self._check(ctx, item)
        try:
            receipt = await self._card(ctx, item, idempotency_key) or await self._deliver(
                item, free_text, idempotency_key
            )
        except OwnerWhatsAppError as exc:
            raise SendError(str(exc), retryable=exc.retryable) from exc
        return SendResult(provider=None, provider_message_id=receipt.provider_message_id)

    async def _card(self, ctx: TenantContext, item: _Item, key: str) -> SendReceipt | None:
        """--- #125 phone approvals: an `approval_waiting` alert about a pending approval goes as
        the `approval_card` template (buttons or a step-up link by tier); None: the plain alert."""
        if (
            item.purpose is not OwnerWhatsAppPurpose.ALERT
            or item.notification_kind != "approval_waiting"
            or item.subject_type != "approval"
            or item.subject_id is None
            or item.membership_id is None
        ):
            return None
        card = await self._cards.card(
            ctx,
            approval_id=item.subject_id,
            membership_id=item.membership_id,
            user_channel_id=item.user_channel_id,
        )
        if card is None:
            return None
        return await self._port.send_template(
            item.to,
            OwnerTemplate.APPROVAL_CARD.value,
            card.params,
            card.buttons,
            language=self._language,
            idempotency_key=key,
        )

    async def _deliver(self, item: _Item, free_text: bool, key: str) -> SendReceipt:
        if (
            item.purpose in (OwnerWhatsAppPurpose.ALERT, OwnerWhatsAppPurpose.REPLY)
            and free_text
            and item.text
        ):
            return await self._port.send_text_in_window(item.to, item.text, idempotency_key=key)
        return await self._port.send_template(
            item.to,
            item.template,
            item.params,
            language=self._language,
            idempotency_key=key,
        )

    async def _check(self, ctx: TenantContext, item: _Item) -> bool:
        """Raise unless the item may go now; True when free text is allowed (service window)."""
        async with tenant_session(ctx, self._sessions) as s:
            link = await UserChannelRepository(s).get(item.user_channel_id)
            if (
                link is None
                or link.revoked_at is not None
                or link.user_id != item.user_id
                or link.address != item.to
            ):
                raise SendError("recipient_changed", retryable=False, code="recipient_changed")
            if item.purpose is OwnerWhatsAppPurpose.LINK_CODE:
                if link.verification_hash is None:
                    raise SendError("link_code_stale", retryable=False, code="recipient_changed")
                return False
            if item.purpose is OwnerWhatsAppPurpose.REPLY:  # --- #125: answer to a tapped button
                return in_service_window(link.last_inbound_at, clock.now())
            target = (await OwnerChannelDirectory(s).whatsapp_targets([item.user_id])).get(
                item.user_id
            )
            if (
                target is None
                or target.user_channel_id != link.id
                or item.alert_kind not in target.kinds
            ):
                raise SendError("recipient_changed", retryable=False, code="recipient_changed")
            return in_service_window(link.last_inbound_at, clock.now())
