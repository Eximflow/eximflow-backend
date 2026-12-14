"""Notifications produced from domain events by a small rules table (ADR 0076).

`RULES` maps an event type to a rule that names the notification kind, its recipients, the record
it opens and the values its title/body need (texts in `copy.NOTIFICATION_TEXT`). The producer
then, per recipient: drops the actor (nobody is told about their own action) and anyone who may
not read that kind of record, applies the member's channel preferences, writes the notification
once (dedupe key), sends email through the outbox (never directly) and pushes in-app ones over
the live stream (a `notification.created` event whose audience is only the recipient).

It runs inside the transaction that wrote the event (an event hook, `app.repositories.
event_hooks`), so a rolled-back change notifies nobody.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime

from app.core import copy
from app.core.access_policy import cost_documents_visible
from app.core.config import get_settings
from app.core.constants import ActorType
from app.core.localization import copy_language
from app.core.permissions import Permission
from app.core.record_constants import (
    NOTIFICATION_EMAIL_KIND,
    NOTIFICATION_EMAIL_SUBJECT,
    NotificationKind,
)
from app.core.subjects import SubjectType, spec_for
from app.core.tenancy import TenantContext
from app.models.audit import DomainEvent
from app.models.notification import Notification
from app.repositories import event_hooks
from app.repositories.activity import EventRepository
from app.repositories.cost_documents import CostDocumentRepository
from app.repositories.event_hooks import HookScope
from app.repositories.notification import NotificationPreferenceRepository, NotificationRepository
from app.repositories.push_subscription import PushSubscriptionRepository
from app.repositories.records import (
    CommentRepository,
    Member,
    MemberDirectory,
    TaskRecordRepository,
)
from app.repositories.reliability import OutboxRepository
from app.repositories.subjects import SubjectRepository
from app.services.comment_service import excerpt
from app.services.notification_prefs import channels_for, push_enabled
from app.services.push_service import enqueue_pushes

HOOK_NAME = "notifications"


@dataclass(frozen=True)
class Draft:
    kind: NotificationKind
    recipients: Sequence[uuid.UUID]
    subject_type: str | None
    subject_id: uuid.UUID | None
    key: str
    params: dict[str, str] = field(default_factory=dict)
    # A member must hold this to be told (approvals), on top of reading the record.
    requires: Permission | None = None


class RuleContext:
    """Repositories on the event's own session."""

    def __init__(self, scope: HookScope) -> None:
        self.subjects = scope.repo(SubjectRepository)
        self.tasks = scope.repo(TaskRecordRepository)
        self.comments = scope.repo(CommentRepository)
        self.members = scope.repo(MemberDirectory)

    async def label(self, subject_type: str | None, subject_id: uuid.UUID | None) -> str:
        if subject_type is None or subject_id is None or subject_type not in SubjectType:
            return ""
        row = await self.subjects.get(SubjectType(subject_type), subject_id)
        if row is None:
            return ""
        return row.ref or row.title or copy.RECORDS["untitled"]

    async def roles_with(self, permission: Permission) -> list[Member]:
        """Members whose access grants `permission` (fixed or custom role, ADR 0145)."""
        return await self.members.with_permission(permission)


Rule = Callable[[RuleContext, DomainEvent], Awaitable[list[Draft]]]


def _uuid(value: object) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(value)) if value else None
    except ValueError:
        return None


def _when(value: object) -> str:
    if not isinstance(value, str) or not value:
        return copy.TASKS["reminder_body_no_due"]
    try:
        return datetime.fromisoformat(value).strftime("%Y-%m-%d %H:%M UTC")
    except ValueError:
        return value


# ---------------------------------------------------------------- rules


async def task_assigned(rc: RuleContext, event: DomainEvent) -> list[Draft]:
    payload = event.payload
    if event.type.endswith("updated") and "assignee_user_id" not in payload.get("fields", []):
        return []
    task_id = _uuid(payload.get("task_id")) or event.subject_id
    task = await rc.tasks.get_live(task_id) if task_id else None
    if task is None or task.assignee_user_id is None:
        return []
    return [
        Draft(
            NotificationKind.TASK_ASSIGNED,
            [task.assignee_user_id],
            task.record_type,
            task.record_id,
            key=f"task_assigned:{task.id}:{task.assignee_user_id}:{event.id}",
            params={
                "title": task.title,
                "record": await rc.label(task.record_type, task.record_id),
            },
        )
    ]


async def task_reminder(rc: RuleContext, event: DomainEvent) -> list[Draft]:
    payload = event.payload
    recipient = _uuid(payload.get("recipient_id"))
    record_id = _uuid(payload.get("record_id"))
    record_type = payload.get("record_type")
    if recipient is None or record_id is None or not isinstance(record_type, str):
        return []
    return [
        Draft(
            NotificationKind.TASK_REMINDER,
            [recipient],
            record_type,
            record_id,
            key=f"task_reminder:{event.subject_id}:{event.id}",
            params={
                "title": str(payload.get("title") or ""),
                "due": _when(payload.get("due_at")),
                "record": await rc.label(record_type, record_id),
            },
        )
    ]


async def mention(rc: RuleContext, event: DomainEvent) -> list[Draft]:
    recipients = [u for u in (_uuid(v) for v in event.payload.get("new_mentions", [])) if u]
    comment_id = _uuid(event.payload.get("comment_id"))
    if not recipients or comment_id is None:
        return []
    comment = await rc.comments.get_live(comment_id)
    if comment is None:
        return []
    return [
        Draft(
            NotificationKind.MENTION,
            recipients,
            event.subject_type,
            event.subject_id,
            key=f"mention:{comment.id}:{event.id}",
            params={
                "record": await rc.label(event.subject_type, event.subject_id),
                "excerpt": excerpt(comment.body),
            },
        )
    ]


async def approval_waiting(rc: RuleContext, event: DomainEvent) -> list[Draft]:
    if event.payload.get("status") != "pending":
        return []
    deciders = await rc.roles_with(Permission.APPROVALS_DECIDE)
    return [
        Draft(
            NotificationKind.APPROVAL_WAITING,
            [m.user_id for m in deciders],
            "approval",
            event.subject_id,
            key=f"approval_waiting:{event.subject_id}",
            params={"summary": str(event.payload.get("summary") or "")[:200], "record": ""},
            requires=Permission.APPROVALS_DECIDE,
        )
    ]


async def margin_approval_requested(rc: RuleContext, event: DomainEvent) -> list[Draft]:
    """A quotation's margin below the floor waits for an approver (QUO-07, ADR 0087). The
    requester is dropped like every actor; who may finally approve is checked on the quotation."""
    if event.subject_id is None:
        return []
    deciders = await rc.roles_with(Permission.APPROVALS_DECIDE)
    return [
        Draft(
            NotificationKind.APPROVAL_WAITING,
            [m.user_id for m in deciders],
            SubjectType.QUOTATION.value,
            event.subject_id,
            key=f"margin_approval:{event.subject_id}:{event.id}",
            params={
                "summary": str(event.payload.get("summary") or "")[:200],
                "record": await rc.label(SubjectType.QUOTATION.value, event.subject_id),
            },
            requires=Permission.APPROVALS_DECIDE,
        )
    ]


async def credit_hold_requested(rc: RuleContext, event: DomainEvent) -> list[Draft]:
    """A sales order over the customer's credit limit waits for a credit approval (SO-08,
    ADR 0132). Who may finally decide (limit, four eyes) is checked on the order."""
    if event.subject_id is None:
        return []
    deciders = await rc.roles_with(Permission.APPROVALS_DECIDE)
    return [
        Draft(
            NotificationKind.APPROVAL_WAITING,
            [m.user_id for m in deciders],
            SubjectType.SALES_ORDER.value,
            event.subject_id,
            key=f"credit_hold:{event.subject_id}:{event.id}",
            params={
                "summary": str(event.payload.get("summary") or "")[:200],
                "record": await rc.label(SubjectType.SALES_ORDER.value, event.subject_id),
            },
            requires=Permission.APPROVALS_DECIDE,
        )
    ]


async def expiry_reminder(rc: RuleContext, event: DomainEvent) -> list[Draft]:
    """A KYC file or a registration is about to expire, or has (ADRs 0078, 0131): members who
    keep that record up to date (master data for KYC files, settings for registrations)."""
    payload = event.payload
    kyc = event.type.startswith("party_kyc.")
    permission = Permission.MASTER_WRITE if kyc else Permission.SETTINGS_MANAGE
    members = await rc.roles_with(permission)
    record_type = SubjectType.PARTY.value if kyc else SubjectType.COMPANY_REGISTRATION.value
    record_id = _uuid(payload.get("party_id")) if kyc else event.subject_id
    if record_id is None:
        return []
    days = payload.get("days_left")
    expired = event.type.endswith(".expired")
    when = (
        copy.EXPIRY_WHEN["expired"].format(date=payload.get("valid_to") or "")
        if expired
        else copy.EXPIRY_WHEN["expiring"].format(days=days, date=payload.get("valid_to") or "")
    )
    return [
        Draft(
            NotificationKind.EXPIRY_REMINDER,
            [m.user_id for m in members],
            record_type,
            record_id,
            key=f"expiry:{event.subject_id}:{event.id}",
            params={
                "record": await rc.label(record_type, record_id),
                "what": str(payload.get("label") or payload.get("type_code") or ""),
                "when": when,
                "detail": str(payload.get("detail") or ""),
            },
            requires=permission,
        )
    ]


async def cutoff_near(rc: RuleContext, event: DomainEvent) -> list[Draft]:
    task_id = _uuid(event.payload.get("task_id"))
    task = await rc.tasks.get_live(task_id) if task_id else None
    owner = task.assignee_user_id if task else None
    if owner is None and event.subject_id is not None:
        owner = await rc.subjects.shipment_owner(event.subject_id)
    if owner is None:
        return []
    cutoff = str(event.payload.get("cutoff") or "")
    return [
        Draft(
            NotificationKind.CUTOFF_NEAR,
            [owner],
            SubjectType.SHIPMENT.value,
            event.subject_id,
            key=f"cutoff_near:{task_id or event.id}",
            params={
                "record": await rc.label(SubjectType.SHIPMENT.value, event.subject_id),
                "cutoff": copy.CUTOFF_LABELS.get(cutoff, cutoff),
                "hours": str(event.payload.get("hours_before") or ""),
                "cutoff_at": _when(event.payload.get("cutoff_at")),
            },
        )
    ]


async def payment_overdue(rc: RuleContext, event: DomainEvent) -> list[Draft]:
    finance = await rc.roles_with(Permission.FINANCE_READ)
    return [
        Draft(
            NotificationKind.PAYMENT_OVERDUE,
            [m.user_id for m in finance],
            SubjectType.INVOICE.value,
            event.subject_id,
            key=f"payment_overdue:{event.subject_id}:{event.id}",
            params={
                "record": str(event.payload.get("ref") or ""),
                "label": str(event.payload.get("label") or ""),
            },
        )
    ]


async def shipment_alert(rc: RuleContext, event: DomainEvent) -> list[Draft]:
    if event.subject_id is None:
        return []
    owner = await rc.subjects.shipment_owner(event.subject_id)
    if owner is None:
        return []
    return [
        Draft(
            NotificationKind.SHIPMENT_ALERT,
            [owner],
            SubjectType.SHIPMENT.value,
            event.subject_id,
            key=f"shipment_alert:{event.id}",
            params={
                "record": str(event.payload.get("ref") or ""),
                "alert": str(event.payload.get("title") or ""),
            },
        )
    ]


async def shipment_status_changed(rc: RuleContext, event: DomainEvent) -> list[Draft]:
    """A person put the shipment on hold, resumed, cancelled or closed it (ADR 0071) → its owner
    (a shipment alert; the actor is dropped like everywhere else). Track moves don't notify: the
    facts behind them already do (tracking alerts, cut-offs, overdue invoices)."""
    to = event.payload.get("to")
    if event.subject_id is None or not isinstance(to, str):
        return []
    alert = copy.SHIPMENT_STATUS_ALERTS.get(to)
    owner = await rc.subjects.shipment_owner(event.subject_id)
    if alert is None or owner is None:
        return []
    if reason := excerpt(str(event.payload.get("reason") or "")):
        alert = copy.SHIPMENT_STATUS_ALERT_REASON.format(alert=alert, reason=reason)
    return [
        Draft(
            NotificationKind.SHIPMENT_ALERT,
            [owner],
            SubjectType.SHIPMENT.value,
            event.subject_id,
            key=f"shipment_status:{event.id}",
            params={
                "record": await rc.label(SubjectType.SHIPMENT.value, event.subject_id),
                "alert": alert,
            },
        )
    ]


async def export_ready(rc: RuleContext, event: DomainEvent) -> list[Draft]:
    requester = _uuid(event.payload.get("requested_by"))
    if requester is None:
        return []
    return [
        Draft(
            NotificationKind.EXPORT_READY,
            [requester],
            "export",
            event.subject_id,
            key=f"export_ready:{event.subject_id}",
            params={
                "resource": str(event.payload.get("resource_label") or ""),
                "rows": str(event.payload.get("rows") or 0),
            },
        )
    ]


async def ai_allowance(rc: RuleContext, event: DomainEvent) -> list[Draft]:
    """An AI meter reached 80% or 100% of this month's allowance (ADR 0214) → owners and admins,
    once per meter and period (the meter writes the event once; the key dedupes as well)."""
    payload = event.payload
    meter = str(payload.get("meter") or "")
    if meter not in copy.AI_USAGE_METER_NAMES:
        return []
    exhausted = event.type.endswith("exhausted")
    behaviour = payload.get("behaviour")
    if behaviour == "continue":
        follow = copy.AI_USAGE["next_continue"]
    else:
        follow = copy.AI_USAGE["next_paused" if exhausted else "next_pause"]
    admins = await rc.roles_with(Permission.SETTINGS_MANAGE)
    state = "exhausted" if exhausted else "warning"
    return [
        Draft(
            NotificationKind.AI_ALLOWANCE,
            [m.user_id for m in admins],
            "ai_usage",
            event.subject_id,
            key=f"ai_allowance:{meter}:{payload.get('period')}:{state}",
            params={
                "meter": copy.AI_USAGE_METER_NAMES[meter],
                "state": copy.AI_USAGE[state],
                "used": str(payload.get("used") or "0"),
                "included": str(payload.get("included") or "0"),
                "unit": copy.AI_USAGE_UNITS.get(str(payload.get("unit")), ("", ""))[1],
                "next": follow,
            },
            requires=Permission.SETTINGS_MANAGE,
        )
    ]


async def webhook_disabled(rc: RuleContext, event: DomainEvent) -> list[Draft]:
    """A webhook subscription turned off after repeated failures (ADR 0147): the people who
    manage integrations hear of it. One they turned off themselves needs no notice."""
    if event.payload.get("reason") != "failing" or event.subject_id is None:
        return []
    managers = await rc.roles_with(Permission.INTEGRATIONS_MANAGE)
    return [
        Draft(
            NotificationKind.INTEGRATION_FAILED,
            [m.user_id for m in managers],
            "webhook_subscription",
            event.subject_id,
            key=f"webhook_disabled:{event.subject_id}:{event.id}",
            params={
                "integration": copy.WEBHOOK_INTEGRATION_NAME,
                "detail": copy.WEBHOOK_DISABLED_DETAIL.format(
                    url=str(event.payload.get("url") or "")[:200],
                    failures=str(event.payload.get("failures") or ""),
                ),
            },
            requires=Permission.INTEGRATIONS_MANAGE,
        )
    ]


RULES: dict[str, Rule] = {
    "task.created": task_assigned,
    "task.updated": task_assigned,
    "shipment.task_added": task_assigned,
    "shipment.task_updated": task_assigned,
    "task.reminder_due": task_reminder,
    "comment.created": mention,
    "comment.updated": mention,
    "approval.created": approval_waiting,
    "quotation.margin_approval_requested": margin_approval_requested,
    "sales_order.credit_hold_requested": credit_hold_requested,
    "party_kyc.expiring": expiry_reminder,
    "party_kyc.expired": expiry_reminder,
    "registration.expiring": expiry_reminder,
    "registration.expired": expiry_reminder,
    "shipment.cutoff_reminder": cutoff_near,
    "invoice.overdue": payment_overdue,
    "tracking.alert": shipment_alert,
    "shipment.status_changed": shipment_status_changed,
    "export.completed": export_ready,
    "ai_usage.allowance_warning": ai_allowance,
    "ai_usage.allowance_exhausted": ai_allowance,
    "webhook_subscription.disabled": webhook_disabled,
}


# ---------------------------------------------------------------- producer


class _Format(dict[str, str]):
    def __missing__(self, key: str) -> str:
        return ""


def render(kind: NotificationKind, params: dict[str, str]) -> tuple[str, str | None]:
    text = copy.NOTIFICATION_TEXT[kind.value]
    values = _Format(params)
    title = text["title"].format_map(values).strip()
    body = text["body"].format_map(values).strip(" ·:") or None
    return title[:300], (body[:1000] if body else None)


def _may_read(member: Member, draft: Draft) -> bool:
    permissions = member.permissions
    if draft.requires is not None and draft.requires not in permissions:
        return False
    try:
        spec = spec_for(SubjectType(draft.subject_type or ""))
    except ValueError:
        return True  # approvals, exports: decided by `requires` / the recipient being the owner
    return spec.inherits_access or spec.read in permissions


def _actor_name(ctx_actor: Member | None, event: DomainEvent) -> str:
    if event.actor_type == ActorType.AI.value:
        return copy.NOTIFICATION_AI_ACTOR
    if ctx_actor is not None:
        return ctx_actor.full_name
    return copy.NOTIFICATION_ACTOR_FALLBACK


async def _cost_bearing(scope: HookScope, drafts: Sequence[Draft]) -> set[uuid.UUID]:
    ids = [
        d.subject_id
        for d in drafts
        if d.subject_id is not None and d.subject_type == SubjectType.DOCUMENT.value
    ]
    return await scope.repo(CostDocumentRepository).cost_bearing(ids) if ids else set()


async def produce(scope: HookScope, ctx: TenantContext, event: DomainEvent) -> int:
    """Write the notifications `event` calls for; returns how many were created."""
    rule = RULES.get(event.type)
    if rule is None:
        return 0
    rc = RuleContext(scope)
    drafts = await rule(rc, event)
    if not drafts:
        return 0
    wanted = {r for d in drafts for r in d.recipients}
    lookup = set(wanted) | ({event.actor_id} if event.actor_id else set())
    members = await rc.members.by_ids(list(lookup))
    prefs = await scope.repo(NotificationPreferenceRepository).for_users(list(wanted))
    notifications = scope.repo(NotificationRepository)
    outbox = scope.repo(OutboxRepository)
    events = scope.repo(EventRepository)
    email_on = get_settings().mailer_provider != "none"
    # --- #98 web push: devices of the recipients, only when push is configured (ADR 0432).
    push_on = get_settings().web_push_enabled
    devices = (
        await scope.repo(PushSubscriptionRepository).active_for_users(list(wanted))
        if push_on
        else {}
    )
    # --- end #98
    actor = members.get(event.actor_id) if event.actor_id else None
    created = 0
    costly = await _cost_bearing(scope, drafts)
    for draft in drafts:
        params = {**draft.params, "actor": _actor_name(actor, event)}
        for recipient in dict.fromkeys(draft.recipients):
            member = members.get(recipient)
            if member is None or recipient == event.actor_id or not _may_read(member, draft):
                continue
            if draft.subject_id in costly and not cost_documents_visible(member.policy):
                # A note on a supplier-cost document reaches only who may open it (ADR 0145).
                continue
            in_app, email = channels_for(prefs.get(recipient), draft.kind)
            email = email and email_on
            subscriptions = (
                devices.get(recipient, []) if push_enabled(prefs.get(recipient), draft.kind) else []
            )
            if not (in_app or email or subscriptions):
                continue
            # --- #338 languages: in the recipient's language, never the actor's (ADR 0419).
            with copy_language(member.language):
                title, body = render(draft.kind, params)
                footer = copy.NOTIFICATIONS["email_footer"]
            row = await notifications.add_once(
                Notification(
                    tenant_id=ctx.tenant_id,
                    recipient_id=recipient,
                    kind=draft.kind.value,
                    subject_type=draft.subject_type,
                    subject_id=draft.subject_id,
                    title=title,
                    body=body,
                    actor_id=event.actor_id,
                    source_event_id=event.id,
                    dedupe_key=f"{draft.key}:{recipient}"[:200],
                    in_app=in_app,
                    emailed=email,
                )
            )
            if row is None:
                continue
            created += 1
            await enqueue_pushes(
                outbox,
                tenant_id=ctx.tenant_id,
                kind=draft.kind,
                notification_id=row.id,
                subscriptions=subscriptions,
                now=row.created_at,
            )
            if email:
                await outbox.enqueue(
                    tenant_id=ctx.tenant_id,
                    kind=NOTIFICATION_EMAIL_KIND,
                    payload={
                        "to": member.email,
                        "subject": title,
                        "body_text": "\n\n".join(p for p in (title, body, footer) if p),
                        "summary": title,
                        "notification_id": str(row.id),
                    },
                    idempotency_key=f"notification:{row.id}",
                    now=row.created_at,
                    subject_type=NOTIFICATION_EMAIL_SUBJECT,
                    subject_id=row.id,
                )
            if in_app:
                await events.append(
                    ctx,
                    type="notification.created",
                    subject_type="notification",
                    subject_id=row.id,
                    payload={
                        "notification_id": str(row.id),
                        "kind": row.kind,
                        "title": row.title,
                        "record_type": row.subject_type,
                        "record_id": str(row.subject_id) if row.subject_id else None,
                        "audience_user_ids": [str(recipient)],
                    },
                )
    return created


async def _hook(scope: HookScope, ctx: TenantContext, event: DomainEvent) -> None:
    await produce(scope, ctx, event)


def install() -> None:
    """Called at app and worker start-up (idempotent)."""
    event_hooks.register(HOOK_NAME, frozenset(RULES), _hook)


# --- #36 access requests
from app.core.constants import Role  # noqa: E402


async def access_requested(rc: RuleContext, event: DomainEvent) -> list[Draft]:
    """A member asked for access to a page (ST-03): every active owner and admin is told; the
    requester is dropped like every actor. Not a role change; they decide in Settings → Users."""
    payload = event.payload
    path = str(payload.get("path") or "")
    if event.subject_id is None or not path:
        return []
    deciders = await rc.members.with_roles([Role.OWNER, Role.ADMIN])
    return [
        Draft(
            NotificationKind.ACCESS_REQUEST,
            [m.user_id for m in deciders],
            "membership",
            event.subject_id,
            key=f"access_request:{event.id}",
            params={
                "requester": str(payload.get("requester_name") or copy.NOTIFICATION_ACTOR_FALLBACK),
                "what": str(payload.get("what") or path),
                "message": str(payload.get("message") or ""),
            },
        )
    ]


RULES["access.requested"] = access_requested


# --- #316 leads
async def lead_received(rc: RuleContext, event: DomainEvent) -> list[Draft]:
    """A lead became an enquiry: the source's default owner is told in the app (no email by
    default); a source without an owner tells the workspace's owners and admins. The texts name
    the source and the enquiry, never the lead's own (untrusted) words beyond the buyer's name."""
    payload = event.payload
    if event.subject_id is None:
        return []
    owner = _uuid(payload.get("default_owner_id"))
    if owner is not None:
        recipients = [owner]
    else:
        recipients = [m.user_id for m in await rc.members.with_roles([Role.OWNER, Role.ADMIN])]
    return [
        Draft(
            NotificationKind.LEAD_RECEIVED,
            recipients,
            SubjectType.REQUIREMENT.value,
            event.subject_id,
            key=f"lead_received:{event.subject_id}",
            params={
                "source": str(payload.get("lead_source_name") or ""),
                "record": str(payload.get("ref") or ""),
                "who": str(payload.get("who") or ""),
            },
        )
    ]


RULES["lead.received"] = lead_received


# --- #30 autonomy demotion (ADR 0459)
async def automation_demoted(rc: RuleContext, event: DomainEvent) -> list[Draft]:
    """A policy was lowered to "always ask" on its own (a critical report or a scan block):
    owners and admins (`settings:manage`) are told in the app; the actor is dropped as always."""
    payload = event.payload
    if event.subject_id is None:
        return []
    admins = await rc.roles_with(Permission.SETTINGS_MANAGE)
    automation = str(payload.get("automation") or "")
    action = str(payload.get("action_type") or "")
    reason = str(payload.get("reason") or "")
    return [
        Draft(
            NotificationKind.AUTOMATION_DEMOTED,
            [m.user_id for m in admins],
            "autonomy_policy",
            event.subject_id,
            key=f"automation_demoted:{event.subject_id}:{event.id}",
            params={
                "automation": copy.AUTOMATION_NAMES.get(automation, automation),
                "action": copy.ACTION_LABELS.get(action, action),
                "why": copy.DEMOTION_REASON_LABELS.get(reason, reason),
            },
            requires=Permission.SETTINGS_MANAGE,
        )
    ]


RULES["automation.demoted"] = automation_demoted
# --- end #30


# --- #589 autonomy digest (ADR 0459 part 2c)
async def autonomy_digest(rc: RuleContext, event: DomainEvent) -> list[Draft]:
    """What ran on its own since the last digest → owners and admins (`settings:manage`), once
    per slot (the key names the window's end)."""
    from app.services.autonomy_digest import DIGEST_BODY_LINES

    payload = event.payload
    if event.subject_id is None:
        return []
    raw_items = payload.get("items")
    items = raw_items if isinstance(raw_items, list) else []
    lines = "; ".join(
        str(i.get("summary") or "") for i in items[:DIGEST_BODY_LINES] if isinstance(i, dict)
    )
    admins = await rc.roles_with(Permission.SETTINGS_MANAGE)
    return [
        Draft(
            NotificationKind.AUTONOMY_DIGEST,
            [m.user_id for m in admins],
            "autonomy_digest",
            event.subject_id,
            key=f"autonomy_digest:{event.subject_id}:{payload.get('until')}",
            # `period` is the body of #30's text; it holds the first summaries.
            params={"count": str(payload.get("count") or 0), "lines": lines, "period": lines},
            requires=Permission.SETTINGS_MANAGE,
        )
    ]


RULES["autonomy.digest_ready"] = autonomy_digest
# --- end #589


# --- #653 enquiry owner
async def enquiry_assigned(rc: RuleContext, event: DomainEvent) -> list[Draft]:
    """An enquiry's owner changed to someone else: the new owner is told (the producer drops the
    actor and members who can't read enquiries). A cleared owner tells no one."""
    payload = event.payload
    recipient = _uuid(payload.get("to"))
    if event.subject_id is None or recipient is None:
        return []
    return [
        Draft(
            NotificationKind.ENQUIRY_ASSIGNED,
            [recipient],
            SubjectType.REQUIREMENT.value,
            event.subject_id,
            key=f"enquiry_assigned:{event.id}",
            params={"record": str(payload.get("ref") or "")},
        )
    ]


RULES["requirement.owner_changed"] = enquiry_assigned
# --- end #653


# --- #706 AI credits (ADR 0702)
from decimal import Decimal, InvalidOperation  # noqa: E402

_AI_CREDIT_STATES = {
    "ai_credits.low": "low",
    "ai_credits.exhausted": "exhausted",
    "ai_credits.topped_up": "topped_up",
}


def _credits(value: object) -> str:
    """A payload amount ("1500.5") for people ("1,500.5")."""
    try:
        return format(Decimal(str(value)).normalize(), ",f")
    except (InvalidOperation, ValueError):
        return "0"


def _credit_scope(payload: dict[str, object]) -> str:
    """Low / exhausted: when the notice armed (once per arming); a top-up: its entry."""
    return str(
        payload.get("armed_at") or payload.get("cycle_started_at") or payload.get("entry_id")
    )


async def _pauses_at_zero(rc: RuleContext) -> bool:
    """#709: the workspace's effective credit policy pauses AI at 0 (ADR 0760)."""
    from app.services.ai_credit_policy_service import load_effective_policy

    return (await load_effective_policy(rc.members.db)).pauses_at_zero


async def ai_credits(rc: RuleContext, event: DomainEvent) -> list[Draft]:
    """AI credits ran low (20% left), ran out, or were topped up (ADR 0702) → the members who
    manage settings (owners, admins). Low and exhausted once per grant cycle (key), a top-up
    once per entry; the key carries when the notice armed (`armed_at`), so a re-armed one is told
    again while a repeated delivery of the same event is not. Reuses the `ai_allowance` kind and its texts."""
    state = _AI_CREDIT_STATES.get(event.type)
    if state is None:
        return []
    # #707 (owner, #709): in the default mode (AI carries on at 0) customers see no low or
    # used-up warning; the events stay on record. #709: in `pause` mode (the workspace's
    # effective credit policy, read now) they are told, as AI stops at 0.
    if state in ("low", "exhausted") and not await _pauses_at_zero(rc):
        return []
    payload = event.payload
    balance = _credits(payload.get("balance"))
    credited = _credits(payload.get("cycle_credited") or payload.get("balance"))
    sentence = copy.AI_CREDITS[state].format(
        balance=balance, credited=credited, amount=_credits(payload.get("amount"))
    )
    admins = await rc.roles_with(Permission.SETTINGS_MANAGE)
    return [
        Draft(
            NotificationKind.AI_ALLOWANCE,
            [m.user_id for m in admins],
            "ai_credits",
            event.subject_id,
            key=f"ai_credits:{_credit_scope(payload)}:{state}",
            params={
                "meter": copy.AI_CREDITS["name"],
                "state": copy.AI_CREDITS[f"state_{state}"],
                "used": balance,
                "included": credited,
                "unit": copy.AI_CREDITS["unit"],
                "next": sentence,
            },
            requires=Permission.SETTINGS_MANAGE,
        )
    ]


RULES["ai_credits.low"] = ai_credits
RULES["ai_credits.exhausted"] = ai_credits
RULES["ai_credits.topped_up"] = ai_credits
# --- end #706


# --- #711 ops credits: an operator answered a credit request
async def ai_credit_request_resolved(rc: RuleContext, event: DomainEvent) -> list[Draft]:
    """An operator granted or declined a workspace's request for AI credits → the person who
    asked and the members who manage settings (once each, by request). A grant tells the requester only: the
    top-up it posts already sends #706's notice to the settings managers."""
    payload = event.payload
    status = payload.get("status")
    if status not in ("granted", "declined") or event.subject_id is None:
        return []
    balance = _credits(payload.get("balance"))
    credited = _credits(payload.get("cycle_credited") or payload.get("balance"))
    sentence = copy.OPS_CREDITS[f"request_{status}"].format(
        amount=_credits(payload.get("granted_amount")),
        balance=balance,
        reference=str(payload.get("reference") or ""),
    )
    params = {
        "meter": copy.AI_CREDITS["name"],
        "state": copy.OPS_CREDITS[f"state_{status}"],
        "used": balance,
        "included": credited,
        "unit": copy.AI_CREDITS["unit"],
        "next": sentence,
    }
    key = f"ai_credit_request:{event.subject_id}:{status}"
    requester = _uuid(payload.get("requested_by"))
    admins = [m.user_id for m in await rc.roles_with(Permission.SETTINGS_MANAGE)]
    drafts = []
    if requester is not None:
        drafts.append(
            Draft(
                NotificationKind.AI_ALLOWANCE,
                [requester],
                "ai_credits",
                event.subject_id,
                key=f"{key}:requester",
                params=params,
            )
        )
    if status == "granted":
        # #706's "credits added" notice already tells the settings managers.
        return drafts
    drafts.append(
        Draft(
            NotificationKind.AI_ALLOWANCE,
            [u for u in admins if u != requester],
            "ai_credits",
            event.subject_id,
            key=f"{key}:admins",
            params=params,
            requires=Permission.SETTINGS_MANAGE,
        )
    )
    return drafts


RULES["ai_credit_request.resolved"] = ai_credit_request_resolved
# --- end #711


# --- #651 alerts feed
async def alert_assigned(rc: RuleContext, event: DomainEvent) -> list[Draft]:
    """An alert was handed to a member: they are told in the app (the producer drops the actor),
    only when they hold the permission to read the source's records. A cleared assignee tells no
    one."""
    payload = event.payload
    recipient = _uuid(payload.get("assignee_user_id"))
    required = payload.get("permission")
    if event.subject_id is None or recipient is None or not isinstance(required, str):
        return []
    return [
        Draft(
            NotificationKind.ALERT_ASSIGNED,
            [recipient],
            event.subject_type,
            event.subject_id,
            key=f"alert_assigned:{event.id}",
            params={"title": str(payload.get("title") or "")},
            requires=Permission(required),
        )
    ]


RULES["alert.assigned"] = alert_assigned
# --- end #651


# --- #329 accounting: the provider refused our sign-in (ADR 0395)
async def accounting_needs_reconnect(rc: RuleContext, event: DomainEvent) -> list[Draft]:
    """The workspace's books stopped accepting EximFlow's sign-in: the people who manage
    integrations are told (entries wait until someone reconnects)."""
    if event.subject_id is None:
        return []
    managers = await rc.roles_with(Permission.INTEGRATIONS_MANAGE)
    label = str(event.payload.get("provider_label") or event.payload.get("provider") or "")
    return [
        Draft(
            NotificationKind.INTEGRATION_FAILED,
            [m.user_id for m in managers],
            "accounting_connection",
            event.subject_id,
            key=f"accounting_needs_reconnect:{event.id}",
            params={
                "integration": label,
                "detail": copy.ACCOUNTING_NEEDS_RECONNECT_DETAIL.format(provider=label),
            },
            requires=Permission.INTEGRATIONS_MANAGE,
        )
    ]


RULES["accounting.needs_reconnect"] = accounting_needs_reconnect
# --- end #329


# --- #893 report schedule alerts
async def report_schedule_paused(rc: RuleContext, event: DomainEvent) -> list[Draft]:
    """A schedule was paused because its creator lost access: the people who manage the
    workspace are told. A person pausing it by hand has another reason and tells nobody."""
    from app.core.copy.report_schedule_alerts import REPORT_SCHEDULE_ALERTS

    payload = event.payload
    if payload.get("reason") != "creator_no_access" or event.subject_id is None:
        return []
    managers = await rc.roles_with(Permission.SETTINGS_MANAGE)
    return [
        Draft(
            NotificationKind.REPORT_SCHEDULE_PROBLEM,
            [m.user_id for m in managers],
            "report_schedule",
            event.subject_id,
            key=f"report_schedule_paused:{event.id}",
            params={
                "name": str(payload.get("name") or ""),
                "why": REPORT_SCHEDULE_ALERTS["paused_no_access"],
            },
            requires=Permission.SETTINGS_MANAGE,
        )
    ]


async def report_schedule_failing(rc: RuleContext, event: DomainEvent) -> list[Draft]:
    """The third scheduled run in a row failed (the runner counts): the workspace's managers and
    the schedule's creator are told, once. Manual runs and runs refused for lost access (the
    pause notice covers those) never alert."""
    from app.core.copy.report_schedule_alerts import REPORT_SCHEDULE_ALERTS
    from app.services.report_schedule_runner import FAILURES_BEFORE_ALERT

    payload = event.payload
    error = str(payload.get("error") or "")
    if (
        event.subject_id is None
        or payload.get("trigger") != "schedule"
        or payload.get("consecutive_failures") != FAILURES_BEFORE_ALERT
        or error == "creator_no_access"
    ):
        return []
    managers = await rc.roles_with(Permission.SETTINGS_MANAGE)
    creator = _uuid(payload.get("created_by"))
    recipients = list(
        dict.fromkeys([*(m.user_id for m in managers), *([creator] if creator else [])])
    )
    label = REPORT_SCHEDULE_ALERTS.get(f"error_{error}", error)
    return [
        Draft(
            NotificationKind.REPORT_SCHEDULE_PROBLEM,
            recipients,
            "report_schedule",
            event.subject_id,
            key=f"report_schedule_failing:{event.subject_id}:{payload.get('run_id')}",
            params={
                "name": str(payload.get("name") or ""),
                "why": REPORT_SCHEDULE_ALERTS["failing"].format(
                    count=FAILURES_BEFORE_ALERT, error=label
                ),
            },
            requires=None,
        )
    ]


RULES["report_schedule.paused"] = report_schedule_paused
RULES["report_schedule.run_failed"] = report_schedule_failing
# --- end #893


# --- #124 owner WhatsApp: a WhatsApp delivery beside the in-app notifications. The same rules
# feed `owner_channel_delivery.route_alerts`, registered as its own hook (own savepoint) by
# `install`, so the API and the workers pick it up wherever notifications are installed.
_install_notifications = install


def install() -> None:  # type: ignore[no-redef]
    """Called at app and worker start-up (idempotent)."""
    _install_notifications()
    from app.services.owner_channel_delivery import install as install_owner_whatsapp

    install_owner_whatsapp()


# --- end #124


# --- #130 daily brief: linking a number or saving WhatsApp choices arms the member's next brief;
# owner Purser: a member's own transcribed WhatsApp voice note queues Purser's answer.
_install_before_daily_brief = install


def install() -> None:  # type: ignore[no-redef]
    """Called at app and worker start-up (idempotent)."""
    _install_before_daily_brief()
    from app.services.daily_brief_service import install as install_daily_brief

    install_daily_brief()
    # A member's own transcribed WhatsApp voice note is a question for Purser.
    from app.services.owner_purser_service import install as install_owner_purser

    install_owner_purser()


# --- end #130
