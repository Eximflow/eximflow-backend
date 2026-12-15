"""Outbox dispatcher: delivers approved side effects, exactly once in effect (ADR 0027).

Per tenant, in three short steps so no transaction is held across a network call:

1. claim (one transaction): lock due items with `FOR UPDATE SKIP LOCKED` (pending ones past their
   undo window, plus items whose dispatch lease expired because a worker died). For each, re-check
   the recipients against master data and re-run the content scanner, hold it for quiet hours or
   the per-recipient rate limit, or mark it `dispatching` with a lease and a new attempt number.
   A notification email to a member (no approval of its own) is re-checked against membership
   data first (`notification_delivery`) and refused for good if the member left, changed their
   email or can no longer see the record.
2. send (no transaction): through `MessagingSender`, keyed by the item's idempotency key.
3. record (one transaction per item): `sent` + provider message id, or retry with exponential
   backoff + jitter, or `failed` after the last attempt. Only the attempt that owns the lease
   may record.

A worker killed between 1 and 2 leaves a `dispatching` item that is re-claimed when its lease ends;
killed between 2 and 3, the re-send carries the same idempotency key and the adapter returns the
first receipt instead of sending again.
"""

from __future__ import annotations

import secrets
import uuid
from collections.abc import Callable, Mapping
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from typing import Any

from pydantic import BaseModel, ValidationError

from app.clients.channels.base import MessagingSender as ActionSender
from app.clients.channels.base import SendError
from app.clients.messaging.base import MessagingError, MessagingSender, OutboundMessage
from app.clients.ratelimit.base import RateLimiter, RateLimiterUnavailableError
from app.core import clock, copy
from app.core.access_policy import cost_documents_visible
from app.core.approval_constants import MESSAGE_OUTBOX_KIND, RecipientClass
from app.core.autonomy import classify_recipient
from app.core.constants import ActorType, AuditAction, Channel
from app.core.delivery import backoff_delay, quiet_hours_end
from app.core.exceptions import ConflictError
from app.core.logging import get_logger
from app.core.outbound_scanner import ScanContext, scan_outbound
from app.core.tenancy import TenantContext
from app.db.session import SessionMaker, system_session
from app.models.outbox import OutboxItem
from app.repositories.approval import ApprovalRepositories, approval_repositories
from app.repositories.cost_documents import CostDocumentRepository
from app.repositories.records import MemberDirectory
from app.repositories.reliability import OutboxRepository
from app.services import ai_usage_emitters as emit
from app.services.ai_usage_service import UsageMeter
from app.services.approval_service import contact_address, link_domains
from app.services.notification_delivery import is_member_email, recipient_problem
from app.services.outbox_handlers import (
    ActionHandlerRegistry,
    SentHookRegistry,
    action_registry,
)
from app.services.outbox_handlers import sent_hooks as registered_sent_hooks
from app.services.report_schedule_external_delivery import (
    external_report_problem,
    is_external_report_email,
)
from app.services.report_schedule_external_delivery import parsed as parse_external_report

log = get_logger("outbox")

type RepositoryScope = Callable[[TenantContext], AbstractAsyncContextManager[ApprovalRepositories]]

SUBJECT = "outbox"
RATE_LIMITER_RETRY = timedelta(seconds=60)
ACTION_RETRY = timedelta(seconds=60)


@dataclass(frozen=True)
class DispatchSettings:
    batch_size: int = 50
    lease: timedelta = timedelta(minutes=5)
    max_attempts: int = 8
    backoff_base_s: float = 30.0
    backoff_cap_s: float = 3600.0
    quiet_start: time = time(20, 0)
    quiet_end: time = time(8, 0)
    rate_limit: int = 10
    rate_window_s: int = 3600
    app_link_domains: frozenset[str] = frozenset({"eximflow.online"})


@dataclass
class DispatchReport:
    claimed: int = 0
    sent: int = 0
    deferred: int = 0
    retried: int = 0
    failed: int = 0
    outcomes: dict[uuid.UUID, str] = field(default_factory=dict)


class _Recipient(BaseModel):
    party_id: uuid.UUID
    contact_ids: list[uuid.UUID]
    addresses: list[str]


class _WhatsAppTemplate(BaseModel):
    name: str
    language: str
    parameters: list[str] = []


class _InThread(BaseModel):
    connection_id: uuid.UUID | None = None
    external_thread_id: str | None = None


class _Message(BaseModel):
    subject: str | None = None
    body: str
    attachments: list[uuid.UUID] = []
    # A person's own send (ADR 0096): an approved WhatsApp template, the conversation it answers.
    whatsapp_template: _WhatsAppTemplate | None = None
    in_thread: _InThread | None = None


class MessageEnvelope(BaseModel):
    """The outbox payload of a `message.send` item, as `ApprovalService` writes it."""

    approval_id: uuid.UUID | None = None
    summary: str = ""
    channel: Channel
    recipient: _Recipient
    message: _Message
    time_zone: str = "UTC"
    respect_quiet_hours: bool = False


@dataclass(frozen=True)
class _Ready:
    item_id: uuid.UUID
    attempt: int
    idempotency_key: str
    message: OutboundMessage
    # What the audit line and events say, and the approval behind the send (#891: a ready
    # delivery without a party envelope carries them itself).
    summary: str
    approval_id: uuid.UUID | None
    envelope: MessageEnvelope | None = None


@dataclass(frozen=True)
class _ReadyAction:
    """A non-message outbox item a channel adapter carries out (connection revocation)."""

    item_id: uuid.UUID
    attempt: int
    idempotency_key: str
    kind: str
    payload: dict[str, Any]
    summary: str


def system_context(tenant_id: uuid.UUID) -> TenantContext:
    return TenantContext(tenant_id=tenant_id, actor_type=ActorType.SYSTEM)


class OutboxDispatcher:
    def __init__(
        self,
        scope: RepositoryScope,
        sender: MessagingSender,
        limiter: RateLimiter,
        *,
        settings: DispatchSettings | None = None,
        rand: Callable[[], float] | None = None,
        actions: Mapping[str, ActionSender] | None = None,
        internal_actions: ActionHandlerRegistry | None = None,
        sent_hooks: SentHookRegistry | None = None,
    ) -> None:
        self._scope = scope
        self._sender = sender
        self._limiter = limiter
        self._settings = settings or DispatchSettings()
        self._rand = rand or secrets.SystemRandom().random
        # Outbox kinds other than messages, by kind (ADR 0040: integration.disconnect).
        self._actions = dict(actions or {})
        # Internal effects of approved decisions (ADR 0053: finalize a document), run in the claim
        # transaction; kinds in `_actions` above are external sends instead.
        self._internal = internal_actions if internal_actions is not None else action_registry
        # Post-send hooks by approval subject type (ADR 0750), run after a message is delivered.
        self._sent_hooks = sent_hooks if sent_hooks is not None else registered_sent_hooks

    @classmethod
    def on_sessions(
        cls,
        sessions: SessionMaker,
        sender: MessagingSender,
        limiter: RateLimiter,
        *,
        settings: DispatchSettings | None = None,
        rand: Callable[[], float] | None = None,
        actions: Mapping[str, ActionSender] | None = None,
        internal_actions: ActionHandlerRegistry | None = None,
        sent_hooks: SentHookRegistry | None = None,
    ) -> OutboxDispatcher:
        def scope(ctx: TenantContext) -> AbstractAsyncContextManager[ApprovalRepositories]:
            return approval_repositories(ctx, sessions)

        return cls(
            scope,
            sender,
            limiter,
            settings=settings,
            rand=rand,
            actions=actions,
            internal_actions=internal_actions,
            sent_hooks=sent_hooks,
        )

    async def dispatch_tenant(self, tenant_id: uuid.UUID) -> DispatchReport:
        ctx = system_context(tenant_id)
        report = DispatchReport()
        ready: list[_Ready | _ReadyAction] = []
        async with self._scope(ctx) as repos:
            now = clock.now()
            items = await repos.outbox.claim_for_dispatch(now=now, limit=self._settings.batch_size)
            report.claimed = len(items)
            for item in items:
                prepared: _Ready | _ReadyAction | None
                # --- #891 outside recipients: re-check the standing approval right before sending.
                if is_external_report_email(item):
                    problem = await external_report_problem(repos, item)
                    if problem is not None:
                        # Ids and the code only: never the address, subject, body or file name.
                        log.info(
                            "outbox.external_report_refused",
                            item_id=str(item.id),
                            run_id=str(item.subject_id),
                            code=problem,
                        )
                        await self._fail(ctx, repos, item, problem, report)
                        continue
                    prepared = await self._prepare_external_report(ctx, repos, item, now, report)
                    if prepared is not None:
                        ready.append(prepared)
                    continue
                # --- end #891
                if is_member_email(item):
                    # No approval to lean on: re-check the member right before sending.
                    problem = await recipient_problem(repos, item)
                    if problem is not None:
                        await self._fail(ctx, repos, item, problem, report)
                        continue
                if item.kind != MESSAGE_OUTBOX_KIND and item.kind in self._actions:
                    prepared = await self._prepare_action(repos, item, now)
                else:
                    prepared = await self._prepare(ctx, repos, item, now, report)
                if prepared is not None:
                    ready.append(prepared)
        for prepared in ready:
            if isinstance(prepared, _ReadyAction):
                await self._carry_out(ctx, prepared, report)
            else:
                await self._deliver(ctx, prepared, report)
        return report

    # ---------------------------------------------------------------- non-message actions

    async def _prepare_action(
        self, repos: ApprovalRepositories, item: OutboxItem, now: datetime
    ) -> _ReadyAction:
        attempt = await repos.outbox.begin_attempt(item, lease_until=now + self._settings.lease)
        summary = item.payload.get("summary") if isinstance(item.payload, dict) else None
        return _ReadyAction(
            item_id=item.id,
            attempt=attempt,
            idempotency_key=item.idempotency_key,
            kind=item.kind,
            payload=dict(item.payload),
            summary=str(summary or copy.OUTBOX_KIND_LABELS.get(item.kind, item.kind)),
        )

    async def _carry_out(
        self, ctx: TenantContext, ready: _ReadyAction, report: DispatchReport
    ) -> None:
        sender = self._actions[ready.kind]
        envelope_summary = ready.summary
        try:
            result = await sender.send(
                ctx, ready.kind, ready.payload, idempotency_key=ready.idempotency_key
            )
        except SendError as exc:
            await self._action_error(
                ctx,
                ready,
                "provider_rejected" if not exc.retryable else "provider_unavailable",
                retryable=exc.retryable,
                report=report,
            )
            return
        except Exception as exc:  # noqa: BLE001 - an adapter bug is retried, never lost
            await self._action_error(ctx, ready, type(exc).__name__, retryable=True, report=report)
            return
        async with self._scope(ctx) as repos:
            item = await repos.outbox.mark_sent(
                ready.item_id,
                attempt=ready.attempt,
                provider_message_id=result.provider_message_id,
                now=clock.now(),
            )
            if item is None:
                return
            self._note(report, item.id, "sent")
            await self._meter(ctx, repos, item)
            line = copy.ACTIVITY["action_done"].format(summary=envelope_summary)
            await repos.audit.record(
                ctx,
                action=AuditAction.UPDATE,
                subject_type=SUBJECT,
                subject_id=item.id,
                summary=line[:500],
                changes={"status": {"from": "dispatching", "to": "sent"}},
            )
            await repos.events.append(
                ctx,
                type="outbox.sent",
                subject_type=SUBJECT,
                subject_id=item.id,
                payload=self._event_payload(item, item.approval_id, line),
            )

    async def _action_error(
        self,
        ctx: TenantContext,
        ready: _ReadyAction,
        code: str,
        *,
        retryable: bool,
        report: DispatchReport,
    ) -> None:
        async with self._scope(ctx) as repos:
            if retryable and ready.attempt < self._settings.max_attempts:
                delay = backoff_delay(
                    ready.attempt,
                    base_s=self._settings.backoff_base_s,
                    cap_s=self._settings.backoff_cap_s,
                    rand=self._rand,
                )
                if await repos.outbox.retry_later(
                    ready.item_id, attempt=ready.attempt, at=clock.now() + delay, error=code[:500]
                ):
                    self._note(report, ready.item_id, "retried")
                return
            item = await repos.outbox.mark_failed(ready.item_id, attempt=ready.attempt, error=code)
            if item is not None:
                await self._failed_event(ctx, repos, item, ready.summary, code)
                self._note(report, item.id, "failed")

    # ---------------------------------------------------------------- step 1: claim

    async def _prepare(
        self,
        ctx: TenantContext,
        repos: ApprovalRepositories,
        item: OutboxItem,
        now: datetime,
        report: DispatchReport,
    ) -> _Ready | None:
        if item.kind != MESSAGE_OUTBOX_KIND:
            await self._run_action(ctx, repos, item, now, report)
            return None
        try:
            envelope = MessageEnvelope.model_validate(item.payload)
        except ValidationError:
            await self._fail(ctx, repos, item, "recipient_changed", report)
            return None
        party = await repos.parties.get_live(envelope.recipient.party_id)
        if party is None or not party.is_active:
            await self._fail(ctx, repos, item, "recipient_changed", report)
            return None
        # Re-resolve every address from master data; anything changed since approval -> not sent.
        current: list[str] = []
        for contact_id in envelope.recipient.contact_ids:
            contact = await repos.contacts.get_for_party(party.id, contact_id)
            address = contact_address(contact, envelope.channel) if contact else None
            if address is None:
                break
            current.append(address)
        if current != envelope.recipient.addresses or not current:
            await self._fail(ctx, repos, item, "recipient_changed", report)
            return None
        scan = scan_outbound(
            f"{envelope.message.subject or ''}\n{envelope.message.body}",
            ScanContext(
                recipient_party_id=party.id,
                recipient_is_bank=classify_recipient(party.roles) is RecipientClass.BANK,
                allowed_link_domains=link_domains(party, self._settings.app_link_domains),
            ),
        )
        if scan.blocked:
            # --- #30 autonomy demotion: an automatic item blocked here lowers its policy.
            await self._demote_blocked(ctx, repos, item)
            await self._fail(ctx, repos, item, "blocked", report)
            return None
        if envelope.message.attachments and await self._attachments_hidden(repos, envelope):
            await self._fail(ctx, repos, item, "costs_hidden", report)
            return None
        if envelope.respect_quiet_hours:
            resume = quiet_hours_end(
                now, envelope.time_zone, self._settings.quiet_start, self._settings.quiet_end
            )
            if resume is not None:
                await repos.outbox.defer(item, until=resume, reason="quiet_hours")
                self._note(report, item.id, "deferred")
                return None
        try:
            decision = await self._limiter.hit(
                f"outbox:{ctx.tenant_id}:party:{party.id}",
                limit=self._settings.rate_limit,
                window_s=self._settings.rate_window_s,
            )
        except RateLimiterUnavailableError:
            await repos.outbox.defer(
                item, until=now + RATE_LIMITER_RETRY, reason="rate_limiter_down"
            )
            self._note(report, item.id, "deferred")
            return None
        if not decision.allowed:
            until = now + timedelta(seconds=max(decision.retry_after_s, 1))
            await repos.outbox.defer(item, until=until, reason="rate_limited")
            self._note(report, item.id, "deferred")
            return None
        attempt = await repos.outbox.begin_attempt(item, lease_until=now + self._settings.lease)
        template = envelope.message.whatsapp_template
        thread = envelope.message.in_thread
        return _Ready(
            item_id=item.id,
            attempt=attempt,
            idempotency_key=item.idempotency_key,
            envelope=envelope,
            summary=envelope.summary,
            approval_id=envelope.approval_id,
            message=OutboundMessage(
                tenant_id=ctx.tenant_id,
                channel=envelope.channel,
                to=tuple(current),
                subject=envelope.message.subject,
                body=envelope.message.body,
                attachments=tuple(envelope.message.attachments),
                whatsapp_template_name=template.name if template else None,
                whatsapp_language=template.language if template else None,
                whatsapp_parameters=tuple(template.parameters) if template else (),
                reply_connection_id=thread.connection_id if thread else None,
                reply_thread_id=thread.external_thread_id if thread else None,
            ),
        )

    # --- #891 outside recipients (ADR 0393 "Outside recipients", ADR 0076 amendment 3)
    async def _prepare_external_report(
        self,
        ctx: TenantContext,
        repos: ApprovalRepositories,
        item: OutboxItem,
        now: datetime,
        report: DispatchReport,
    ) -> _Ready | None:
        """A report schedule run to one outside address, after `external_report_problem` passed:
        the content scanner (only our own link domains), then the per-address rate limit. No
        quiet hours: the person chose the send time."""
        email = parse_external_report(item)
        address = email.to.lower()
        scan = scan_outbound(
            f"{email.subject}\n{email.body_text}",
            ScanContext(allowed_link_domains=self._settings.app_link_domains),
        )
        if scan.blocked:
            await self._fail(ctx, repos, item, "blocked", report)
            return None
        try:
            decision = await self._limiter.hit(
                f"outbox:{ctx.tenant_id}:email:{address}",
                limit=self._settings.rate_limit,
                window_s=self._settings.rate_window_s,
            )
        except RateLimiterUnavailableError:
            await repos.outbox.defer(
                item, until=now + RATE_LIMITER_RETRY, reason="rate_limiter_down"
            )
            self._note(report, item.id, "deferred")
            return None
        if not decision.allowed:
            until = now + timedelta(seconds=max(decision.retry_after_s, 1))
            await repos.outbox.defer(item, until=until, reason="rate_limited")
            self._note(report, item.id, "deferred")
            return None
        attempt = await repos.outbox.begin_attempt(item, lease_until=now + self._settings.lease)
        log.info(
            "outbox.external_report_ready",
            item_id=str(item.id),
            run_id=str(item.subject_id),
            attempt=attempt,
        )
        return _Ready(
            item_id=item.id,
            attempt=attempt,
            idempotency_key=item.idempotency_key,
            summary=email.summary,
            approval_id=item.approval_id,
            message=OutboundMessage(
                tenant_id=ctx.tenant_id,
                channel=Channel.EMAIL,
                to=(address,),
                subject=email.subject,
                body=email.body_text,
                attachments=(email.document_id,),
            ),
        )

    # --- end #891

    @staticmethod
    async def _attachments_hidden(repos: ApprovalRepositories, envelope: MessageEnvelope) -> bool:
        """The person who decided this send must still be allowed to see the supplier-cost
        documents it attaches (ADR 0025, 0108): a scheduled send can outlive their role, and the
        channel adapter reads documents as the system. A policy-decided send has no person; the
        owner who set the policy chose that action."""
        if envelope.approval_id is None:
            return False
        approval = await repos.approvals.get(envelope.approval_id)
        decider = approval.decided_by if approval is not None else None
        if decider is None:
            return False
        costly = await CostDocumentRepository(repos.session).cost_bearing(
            envelope.message.attachments
        )
        if not costly:
            return False
        member = (await MemberDirectory(repos.session).by_ids([decider])).get(decider)
        return member is None or not cost_documents_visible(member.policy)

    async def _run_action(
        self,
        ctx: TenantContext,
        repos: ApprovalRepositories,
        item: OutboxItem,
        now: datetime,
        report: DispatchReport,
    ) -> None:
        """An approved internal action (not a message): run its handler in this transaction."""
        handler = self._internal.get(item.kind)
        if handler is None:
            await self._fail(ctx, repos, item, "no_handler", report)
            return
        try:
            async with repos.session.begin_nested():
                await handler(ctx, repos, item)
        except ConflictError as exc:
            # A handler may name its refusal with a known code (#632), else it is `refused`.
            code = (exc.details or {}).get("code")
            known = code if isinstance(code, str) and code in copy.OUTBOX_ERRORS else None
            await self._fail(ctx, repos, item, known or "refused", report)
            return
        except Exception:
            log.exception("outbox_action_failed", kind=item.kind, item_id=str(item.id))
            await repos.outbox.defer(item, until=now + ACTION_RETRY, reason="handler_error")
            self._note(report, item.id, "deferred")
            return
        attempt = await repos.outbox.begin_attempt(item, lease_until=now + self._settings.lease)
        done = await repos.outbox.mark_sent(
            item.id, attempt=attempt, provider_message_id=f"internal:{item.kind}", now=now
        )
        if done is None:  # pragma: no cover - we hold the row lock
            return
        self._note(report, item.id, "sent")
        await self._meter(ctx, repos, done)
        summary = str(item.payload.get("summary") or item.kind)
        line = copy.ACTIVITY["action_done"].format(summary=summary)
        await repos.audit.record(
            ctx,
            action=AuditAction.UPDATE,
            subject_type=SUBJECT,
            subject_id=item.id,
            summary=line[:500],
            changes={"status": {"from": "pending", "to": "sent"}},
        )
        approval_id = item.payload.get("approval_id")
        await repos.events.append(
            ctx,
            type="outbox.sent",
            subject_type=SUBJECT,
            subject_id=item.id,
            payload=self._event_payload(
                item, uuid.UUID(str(approval_id)) if approval_id else None, line
            ),
        )

    # ---------------------------------------------------------------- steps 2 + 3

    async def _deliver(self, ctx: TenantContext, ready: _Ready, report: DispatchReport) -> None:
        try:
            receipt = await self._sender.send(ready.message, idempotency_key=ready.idempotency_key)
        except MessagingError as exc:
            await self._after_error(ctx, ready, exc.code, retryable=exc.retryable, report=report)
            return
        except Exception as exc:  # noqa: BLE001 - an adapter bug is retried, never lost
            await self._after_error(ctx, ready, type(exc).__name__, retryable=True, report=report)
            return
        async with self._scope(ctx) as repos:
            item = await repos.outbox.mark_sent(
                ready.item_id,
                attempt=ready.attempt,
                provider_message_id=receipt.provider_message_id,
                now=clock.now(),
            )
            if item is None:
                return  # another worker took over this item after our lease ended
            self._note(report, item.id, "sent")
            await self._meter(ctx, repos, item)
            line = copy.ACTIVITY["message_sent"].format(summary=ready.summary)
            await repos.audit.record(
                ctx,
                action=AuditAction.SEND,
                subject_type=SUBJECT,
                subject_id=item.id,
                summary=line[:500],
                changes={"provider_message_id": {"from": None, "to": receipt.provider_message_id}},
            )
            await repos.events.append(
                ctx,
                type="outbox.sent",
                subject_type=SUBJECT,
                subject_id=item.id,
                payload=self._event_payload(item, ready.approval_id, line),
            )
            if ready.approval_id is not None:
                await self._run_sent_hook(ctx, repos, item, ready.approval_id)

    async def _run_sent_hook(
        self,
        ctx: TenantContext,
        repos: ApprovalRepositories,
        item: OutboxItem,
        approval_id: uuid.UUID,
    ) -> None:
        """The post-send hook for the approval's subject type (ADR 0750), in a savepoint of the
        `mark_sent` transaction. The message has left: a failing hook rolls back only its own
        writes, is logged and recorded as an event, and never un-sends the delivery."""
        approval = await repos.approvals.get(approval_id)
        if approval is None or approval.subject_type is None:
            return
        subject_type = approval.subject_type
        hook = self._sent_hooks.get(subject_type)
        if hook is None:
            return
        # Read before the hook runs: a rolled-back savepoint expires what the hook touched.
        item_id = item.id
        try:
            async with repos.session.begin_nested():
                await hook(ctx, repos, approval, item)
        except Exception as exc:  # noqa: BLE001 - a hook bug must not undo a delivered message
            fields = {
                "item_id": str(item_id),
                "approval_id": str(approval_id),
                "subject_type": subject_type,
                "error": type(exc).__name__,
            }
            # The type only: an exception message can carry SQL parameters (payload, PII).
            log.error("outbox.sent_hook_failed", **fields)
            await repos.events.append(
                ctx,
                type="outbox.sent_hook_failed",
                subject_type=SUBJECT,
                subject_id=item_id,
                payload=fields,
            )

    async def _after_error(
        self,
        ctx: TenantContext,
        ready: _Ready,
        code: str,
        *,
        retryable: bool,
        report: DispatchReport,
    ) -> None:
        async with self._scope(ctx) as repos:
            if retryable and ready.attempt < self._settings.max_attempts:
                delay = backoff_delay(
                    ready.attempt,
                    base_s=self._settings.backoff_base_s,
                    cap_s=self._settings.backoff_cap_s,
                    rand=self._rand,
                )
                if await repos.outbox.retry_later(
                    ready.item_id, attempt=ready.attempt, at=clock.now() + delay, error=code[:500]
                ):
                    self._note(report, ready.item_id, "retried")
                return
            item = await repos.outbox.mark_failed(ready.item_id, attempt=ready.attempt, error=code)
            if item is not None:
                await self._failed_event(ctx, repos, item, ready.summary, code)
                self._note(report, item.id, "failed")

    async def _fail(
        self,
        ctx: TenantContext,
        repos: ApprovalRepositories,
        item: OutboxItem,
        code: str,
        report: DispatchReport,
    ) -> None:
        await repos.outbox.fail(item, error=code)
        summary = item.payload.get("summary") if isinstance(item.payload, dict) else None
        await self._failed_event(ctx, repos, item, str(summary or item.kind), code)
        self._note(report, item.id, "failed")

    async def _failed_event(
        self,
        ctx: TenantContext,
        repos: ApprovalRepositories,
        item: OutboxItem,
        summary: str,
        code: str,
    ) -> None:
        line = copy.ACTIVITY["message_failed"].format(summary=summary)
        await repos.audit.record(
            ctx,
            action=AuditAction.UPDATE,
            subject_type=SUBJECT,
            subject_id=item.id,
            summary=line[:500],
            changes={"status": {"from": "pending", "to": "failed"}, "error": {"to": code}},
        )
        payload = self._event_payload(item, item.approval_id, line)
        payload["reason"] = copy.OUTBOX_ERRORS.get(code, code)
        await repos.events.append(
            ctx, type="outbox.failed", subject_type=SUBJECT, subject_id=item.id, payload=payload
        )

    @staticmethod
    def _event_payload(
        item: OutboxItem, approval_id: uuid.UUID | None, line: str
    ) -> dict[str, Any]:
        return {
            "kind": item.kind,
            "status": item.status,
            "attempts": item.attempts,
            "approval_id": str(approval_id) if approval_id else None,
            "line": line,
        }

    @staticmethod
    async def _meter(ctx: TenantContext, repos: ApprovalRepositories, item: OutboxItem) -> None:
        """An automatic approval's item is sent: its undo window passed without an undo, so it
        counts as one autonomous action (ADR 0214), in the transaction that marks it sent."""
        payload = item.payload if isinstance(item.payload, dict) else {}
        if payload.get("automatic") is not True:
            return
        automation = payload.get("automation")
        await emit.autonomous_action(
            UsageMeter.on(ctx, repos.session),
            outbox_item_id=item.id,
            approval_id=item.approval_id,
            automation=str(automation)[:40] if automation else None,
        )

    @staticmethod
    def _note(report: DispatchReport, item_id: uuid.UUID, outcome: str) -> None:
        report.outcomes[item_id] = outcome
        setattr(report, outcome, getattr(report, outcome) + 1)

    # --- #30 autonomy demotion (ADR 0210 §5.3, ADR 0459)
    @staticmethod
    async def _demote_blocked(
        ctx: TenantContext, repos: ApprovalRepositories, item: OutboxItem
    ) -> None:
        """The re-scan blocked an item a policy sent on its own: that policy goes back to
        "always ask", in the claim transaction that fails the item. A person's send demotes
        nothing."""
        payload = item.payload if isinstance(item.payload, dict) else {}
        if payload.get("automatic") is not True or item.approval_id is None:
            return
        approval = await repos.approvals.get(item.approval_id)
        if approval is None or approval.autonomy_policy_id is None:
            return
        await AutonomyDemotion(ctx, repos).demote(
            approval.autonomy_policy_id,
            reason=DemotionReason.SCAN_BLOCKED,
            reason_code=None,
            approval_id=approval.id,
        )

    # --- end #30


async def tenants_with_due_outbox(
    sessions: SessionMaker, *, now: datetime, max_tenants: int
) -> list[uuid.UUID]:
    """Cross-tenant lookup through the SECURITY DEFINER function (tenant ids only)."""
    async with system_session(sessions) as session:
        return await OutboxRepository(session).tenants_with_due(now=now, max_tenants=max_tenants)


# --- #30 autonomy demotion (ADR 0459)
from app.core.approval_constants import DemotionReason  # noqa: E402
from app.services.autonomy_demotion import AutonomyDemotion  # noqa: E402
