"""Approvals from the phone (#125, ADR 0210 §7): approval cards with one-time buttons, button taps
from the owner WhatsApp webhook (#124), and step-up links decided on the web.

**Tiers** (`phone_tier`, ADR 0210 §7 table; `ActionSpec` has no `phone_tier` field, so the table
is applied here, always choosing the stricter tier where the ADR and the ticket differ):

- **C, never on the phone**: `change_bank_details`, `move_money`, `government_filing`,
  `delete_data`, `verify_agent_endpoint`, and the LC and buyer-commitment decisions
  (`accept_lc_discrepancies`, `submit_lc_application`, `accept_lc_amendment`,
  `change_buyer_commitment`). The card says "Open EximFlow to decide"; no buttons, no
  step-up link, and `POST /approvals/{id}/step-up` answers 409 `not_phone_eligible`.
- **B, step-up**: anything `affects_money`; `send_payment_reminder`; any risk flag or a first
  contact; actions that are neither messages nor `finalize_document`; an amount above the member's
  `phone_approval_limit_*` (a NULL limit means step-up for any amount, or another currency). The
  card carries a step-up link instead of buttons.
- **A, buttons**: everything else (messages to known recipients with no risk flags,
  `finalize_document`). Approve / Reject buttons carry one-time tokens.

**Deciding by button** calls the same `ApprovalService.approve/reject` as the web, as the member
(their role, permissions and entities, read from the database at the tap), then records
`decided_via = whatsapp` and an audit line naming the token. A token is single use (row lock +
`used_at`), expires after 15 minutes, and is bound to the approval version, the membership and the
action; the tier is checked again at the tap. A refused token (unknown, reused, expired, another
member's, a changed approval) decides nothing; reuse and expiry are audited. Free text never
decides anything: only `button` events reach `PhoneApprovalButtons`.

**Step-up**: deciding through a step-up link needs the session's second factor verified within
`PHONE_STEP_UP_MAX_AGE_MINUTES` (Clerk's `fva` claim, read through the `AuthProvider` port; the
fake reports `:mfa` tokens as age 0). TODO(verify): Clerk reverification of a session within 5
minutes is reported by the `fva` claim age; the web app triggers it with Clerk's reverification
flow before calling the decide route.
"""

from __future__ import annotations

import hashlib
import uuid
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Literal

from app.clients.owner_whatsapp.base import TemplateButton
from app.core import clock, copy
from app.core.approval_constants import (
    ActionType,
    ApprovalStatus,
    DecidedVia,
    action_spec,
)
from app.core.config import Settings, get_settings
from app.core.constants import ActorType, AuditAction, MembershipStatus, Role
from app.core.copy.phone_approvals import PHONE_APPROVALS
from app.core.exceptions import (
    AppError,
    ConflictError,
    NotFoundError,
    PermissionDeniedError,
    UnprocessableError,
)
from app.core.logging import get_logger
from app.core.owner_channel_constants import ApprovalTokenAction
from app.core.owner_whatsapp_constants import (
    OWNER_WHATSAPP_SEND_KIND,
    OWNER_WHATSAPP_SUBJECT,
    OwnerTemplate,
    OwnerWhatsAppPurpose,
)
from app.core.permissions import Permission
from app.core.subjects import SubjectType
from app.core.tenancy import TenantContext
from app.db.session import SessionMaker, tenant_session
from app.models.approval import Approval
from app.models.membership import Membership
from app.models.owner_channel import ApprovalActionToken
from app.repositories.activity import AuditRepository
from app.repositories.approval import ApprovalRepositories
from app.repositories.approval_tokens import ApprovalTokenRepository
from app.repositories.identity import UserRepository
from app.repositories.membership import MembershipRepository
from app.repositories.owner_channel import UserChannelRepository
from app.repositories.platform_access import CustomRoleRepository
from app.repositories.reliability import OutboxRepository
from app.repositories.subjects import SubjectRepository
from app.schemas.approval import ApprovalRead, ApproveRequest, RejectRequest
from app.schemas.auth import CurrentUser
from app.schemas.phone_approval import StepUpDecision, StepUpLink
from app.services import approval_tokens as tokens
from app.services.approval_service import ApprovalService, ApprovalSettings
from app.services.auth_service import member_entities, membership_access
from app.services.payments.money import digits

log = get_logger("phone_approvals")

SUBJECT = "approval"


class PhoneTier(StrEnum):
    A = "A"  # buttons
    B = "B"  # step-up link
    C = "C"  # never on the phone


# Never decided from the phone (ADR 0210 §7 tier C, plus the ticket's money and filing actions).
TIER_C: frozenset[ActionType] = frozenset(
    {
        ActionType.CHANGE_BANK_DETAILS,
        ActionType.MOVE_MONEY,
        ActionType.GOVERNMENT_FILING,
        ActionType.DELETE_DATA,
        ActionType.VERIFY_AGENT_ENDPOINT,
        # Orchestrator decision (#125 review): LC and buyer-commitment decisions are web only.
        ActionType.ACCEPT_LC_DISCREPANCIES,
        ActionType.SUBMIT_LC_APPLICATION,
        ActionType.ACCEPT_LC_AMENDMENT,
        ActionType.CHANGE_BUYER_COMMITMENT,
    }
)
# Messages that always need step-up although they move no money themselves (new payment terms).
ALWAYS_STEP_UP: frozenset[ActionType] = frozenset({ActionType.SEND_PAYMENT_REMINDER})
# Decisions (not messages) that tier A allows (ADR 0210 §7).
TIER_A_DECISIONS: frozenset[ActionType] = frozenset({ActionType.FINALIZE_DOCUMENT})


def phone_tier(
    action_type: str,
    *,
    risk_flags: list[str] | tuple[str, ...] = (),
    first_contact: bool = False,
    money_amount: Decimal | None = None,
    money_currency: str | None = None,
    limit_amount: Decimal | None = None,
    limit_currency: str | None = None,
) -> PhoneTier:
    """How an approval may be decided from the member's phone (pure)."""
    try:
        action = ActionType(action_type)
    except ValueError:
        return PhoneTier.C
    if action in TIER_C:
        return PhoneTier.C
    spec = action_spec(action)
    if spec.affects_money or action in ALWAYS_STEP_UP:
        return PhoneTier.B
    if risk_flags or first_contact:
        return PhoneTier.B
    if not (spec.sends_message or action in TIER_A_DECISIONS):
        return PhoneTier.B
    if money_amount is not None and (
        limit_amount is None
        or limit_currency is None
        or limit_currency != money_currency
        or money_amount > limit_amount
    ):
        return PhoneTier.B
    return PhoneTier.A


def tier_of(approval: Approval, membership: Membership | None) -> PhoneTier:
    return phone_tier(
        approval.action_type,
        risk_flags=list(approval.risk_flags or []),
        first_contact=approval.first_contact,
        money_amount=approval.money_amount,
        money_currency=approval.money_currency,
        limit_amount=membership.phone_approval_limit_amount if membership else None,
        limit_currency=membership.phone_approval_limit_currency if membership else None,
    )


def step_up_url(settings: Settings, approval_id: uuid.UUID, token: str) -> str:
    # In the fragment: never sent to a server, so it stays out of access logs and referrers.
    return f"{settings.web_app_url.rstrip('/')}/approvals/{approval_id}/step-up#token={token}"


def money_text(amount: Decimal | None, currency: str | None) -> str:
    if amount is None or currency is None:
        return PHONE_APPROVALS["card_none"]
    return f"{currency} {amount:,.{digits(currency)}f}"


async def _issue(
    repo: ApprovalTokenRepository,
    key: bytes,
    approval: Approval,
    membership_id: uuid.UUID,
    action: ApprovalTokenAction,
    now: datetime,
) -> tuple[str, ApprovalActionToken]:
    raw = tokens.new_token()
    row = await repo.issue(
        tenant_id=approval.tenant_id,
        approval_id=approval.id,
        approval_version=approval.version,
        membership_id=membership_id,
        action=action.value,
        token_hash=tokens.hash_token(key, raw),
        expires_at=tokens.expiry(now),
    )
    return raw, row


type Refusal = Literal["invalid", "used", "expired", "decided", "not_allowed"]


def check_token(
    row: ApprovalActionToken | None,
    *,
    key: bytes,
    token: str,
    action: ApprovalTokenAction,
    membership_id: uuid.UUID,
    now: datetime,
    approval_id: uuid.UUID | None = None,
) -> Refusal | None:
    """Why `row` (found by the token's hash) may not be used now, or None. Binding is checked
    before use and expiry, so a token never tells another member whether it was used."""
    if row is None or not tokens.matches(key, token, row.token_hash):
        return "invalid"
    if row.action != action.value or row.membership_id != membership_id:
        return "invalid"
    if approval_id is not None and row.approval_id != approval_id:
        return "invalid"
    if row.used_at is not None:
        return "used"
    if row.expires_at <= now:
        return "expired"
    return None


async def member_actor(s_repos: ApprovalRepositories, membership: Membership) -> CurrentUser | None:
    """The member as the web would resolve them (role, custom role, entities), or None when the
    membership or user is no longer active. Call inside the tenant transaction."""
    if membership.status != MembershipStatus.ACTIVE.value:
        return None
    user = await UserRepository(s_repos.session).get(membership.user_id)
    if user is None or not user.is_active:
        return None
    scope, chosen = await member_entities(s_repos.session, membership)
    policy, custom_name = await membership_access(CustomRoleRepository(s_repos.session), membership)
    return CurrentUser(
        user_id=user.id,
        tenant_id=membership.tenant_id,
        membership_id=membership.id,
        role=Role(membership.role),
        email=user.email,
        permissions=policy.permissions,
        entity_ids=scope,
        entity_id=chosen,
        custom_role_id=membership.custom_role_id if custom_name else None,
        custom_role_name=custom_name,
        hidden_fields=policy.hidden,
    )


async def _audit_refusal(
    sessions: SessionMaker,
    ctx: TenantContext,
    *,
    approval_id: uuid.UUID,
    token_id: uuid.UUID,
    reason: str,
    via: str,
) -> None:
    """Recorded in its own transaction: the refused request's own transaction rolls back."""
    async with tenant_session(ctx, sessions) as s:
        approval = await ApprovalRepositories.on(s).approvals.get(approval_id)
        summary = approval.summary if approval else str(approval_id)
        await AuditRepository(s).record(
            ctx,
            action=AuditAction.UPDATE,
            subject_type=SUBJECT,
            subject_id=approval_id,
            summary=PHONE_APPROVALS["audit_refused"].format(summary=summary, reason=reason)[:500],
            changes={"token_refused": {"token_id": str(token_id), "reason": reason, "via": via}},
        )
    log.info("phone_approval_token_refused", token_id=str(token_id), reason=reason, via=via)


# ---------------------------------------------------------------- cards


@dataclass(frozen=True)
class ApprovalCard:
    """The `approval_card` template: params summary, amount, recipient, record ref, what to do;
    buttons only in tier A."""

    tier: PhoneTier
    params: tuple[str, ...]
    buttons: tuple[TemplateButton, ...]


class PhoneApprovalCards:
    """Builds the card for an `approval_waiting` alert at send time (the outbox sender), minting
    the tokens it carries in their own committed transaction before the message goes out."""

    def __init__(self, sessions: SessionMaker, *, settings: Settings | None = None) -> None:
        self._sessions = sessions
        self._settings = settings or get_settings()

    async def card(
        self,
        ctx: TenantContext,
        *,
        approval_id: uuid.UUID,
        membership_id: uuid.UUID,
        user_channel_id: uuid.UUID,
    ) -> ApprovalCard | None:
        """None when the approval is unknown or no longer pending (the plain alert goes)."""
        key = tokens.token_key(self._settings)
        now = clock.now()
        async with tenant_session(ctx, self._sessions) as s:
            repos = ApprovalRepositories.on(s)
            approval = await repos.approvals.get(approval_id)
            if approval is None or approval.status != ApprovalStatus.PENDING.value:
                return None
            membership = await repos.memberships.get(membership_id)
            link = await UserChannelRepository(s).get(user_channel_id)
            tier = tier_of(approval, membership)
            paused = bool(link and link.suspended_until and link.suspended_until > now)
            buttons: tuple[TemplateButton, ...] = ()
            if paused:
                line = PHONE_APPROVALS["card_paused"]
            elif tier is PhoneTier.C:
                line = PHONE_APPROVALS["card_tier_c"]
            elif tier is PhoneTier.B:
                raw, _ = await _issue(
                    ApprovalTokenRepository(s),
                    key,
                    approval,
                    membership_id,
                    ApprovalTokenAction.STEP_UP,
                    now,
                )
                line = PHONE_APPROVALS["card_tier_b"].format(
                    url=step_up_url(self._settings, approval.id, raw)
                )
            else:
                repo = ApprovalTokenRepository(s)
                yes, _ = await _issue(
                    repo, key, approval, membership_id, ApprovalTokenAction.APPROVE, now
                )
                no, _ = await _issue(
                    repo, key, approval, membership_id, ApprovalTokenAction.REJECT, now
                )
                buttons = (
                    TemplateButton(
                        id=tokens.button_id(ApprovalTokenAction.APPROVE, yes),
                        title=PHONE_APPROVALS["button_approve"],
                    ),
                    TemplateButton(
                        id=tokens.button_id(ApprovalTokenAction.REJECT, no),
                        title=PHONE_APPROVALS["button_reject"],
                    ),
                )
                line = PHONE_APPROVALS["card_tier_a"]
            recipient = PHONE_APPROVALS["card_none"]
            if approval.recipient_party_id is not None:
                party = await repos.parties.get(approval.recipient_party_id)
                if party is not None:
                    recipient = party.legal_name
            record = PHONE_APPROVALS["card_none"]
            kind = approval.subject_type
            if kind is not None and kind in SubjectType and approval.subject_id is not None:
                row = await SubjectRepository(s).get(SubjectType(kind), approval.subject_id)
                if row is not None:
                    record = row.ref or row.title or record
        params = (
            approval.summary[:1024],
            money_text(approval.money_amount, approval.money_currency),
            recipient[:1024],
            record[:1024],
            line[:1024],
        )
        return ApprovalCard(tier=PhoneTier.C if paused else tier, params=params, buttons=buttons)


# ---------------------------------------------------------------- buttons (webhook)


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()[:40]


class _RefusedError(Exception):
    def __init__(self, reason: Refusal, token: ApprovalActionToken | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.token_id = token.id if token else None
        self.approval_id = token.approval_id if token else None


REPLY_FOR: dict[Refusal, str] = {
    "invalid": "reply_invalid",
    "used": "reply_used",
    "expired": "reply_expired",
    "decided": "reply_decided",
    "not_allowed": "reply_not_allowed",
}


class PhoneApprovalButtons:
    """A tapped approval button from the owner WhatsApp webhook: decide once, reply."""

    def __init__(self, sessions: SessionMaker, *, settings: Settings | None = None) -> None:
        self._sessions = sessions
        self._settings = settings

    async def handle(
        self,
        *,
        tenant_id: uuid.UUID,
        user_id: uuid.UUID,
        user_channel_id: uuid.UUID,
        address: str,
        suspended_until: datetime | None,
        button_id: str | None,
        provider_message_id: str,
    ) -> str:
        """Returns the reply's copy key (also queued to the member through the outbox)."""
        settings = self._settings or get_settings()
        system = TenantContext(tenant_id=tenant_id, actor_type=ActorType.SYSTEM)
        reply, summary = await self._decide(settings, system, user_id, suspended_until, button_id)
        text = PHONE_APPROVALS[reply].format(summary=summary or "")
        async with tenant_session(system, self._sessions) as s:
            await OutboxRepository(s).enqueue(
                tenant_id=tenant_id,
                kind=OWNER_WHATSAPP_SEND_KIND,
                payload={
                    "purpose": OwnerWhatsAppPurpose.REPLY.value,
                    "user_channel_id": str(user_channel_id),
                    "user_id": str(user_id),
                    "to": address,
                    "template": OwnerTemplate.ALERT.value,
                    "params": [text[:1024], text[:1024]],
                    "text": text[:1000],
                },
                idempotency_key=f"owner-whatsapp:reply:{_digest(provider_message_id)}",
                now=clock.now(),
                subject_type=OWNER_WHATSAPP_SUBJECT,
                subject_id=user_channel_id,
            )
        return reply

    async def _decide(
        self,
        settings: Settings,
        system: TenantContext,
        user_id: uuid.UUID,
        suspended_until: datetime | None,
        button_id: str | None,
    ) -> tuple[str, str | None]:
        tap = tokens.parse_button(button_id)
        if tap is None:
            return "reply_invalid", None
        key = tokens.token_key(settings)
        now = clock.now()
        async with tenant_session(system, self._sessions) as s:
            repos = ApprovalRepositories.on(s)
            membership = await MembershipRepository(s).get_by_user(user_id)
            actor = await member_actor(repos, membership) if membership else None
        if actor is None:
            return "reply_not_allowed", None
        ctx = TenantContext(
            tenant_id=system.tenant_id,
            actor_type=ActorType.HUMAN,
            actor_id=actor.user_id,
            entity_id=actor.entity_id,
            entity_scope=actor.entity_ids,
        )
        try:
            async with tenant_session(ctx, self._sessions) as s:
                return await self._decide_in(
                    s_repos=ApprovalRepositories.on(s),
                    ctx=ctx,
                    actor=actor,
                    tap=tap,
                    key=key,
                    now=now,
                    suspended_until=suspended_until,
                )
        except _RefusedError as refused:
            if refused.reason in ("used", "expired") and refused.token_id and refused.approval_id:
                await _audit_refusal(
                    self._sessions,
                    ctx,
                    approval_id=refused.approval_id,
                    token_id=refused.token_id,
                    reason=refused.reason,
                    via=DecidedVia.WHATSAPP.value,
                )
            return REPLY_FOR[refused.reason], None
        except AppError as exc:
            log.info("phone_approval_failed", error=exc.message)
            return "reply_failed", None

    async def _decide_in(
        self,
        *,
        s_repos: ApprovalRepositories,
        ctx: TenantContext,
        actor: CurrentUser,
        tap: tokens.ButtonTap,
        key: bytes,
        now: datetime,
        suspended_until: datetime | None,
    ) -> tuple[str, str | None]:
        token_repo = ApprovalTokenRepository(s_repos.session)
        row = await token_repo.by_hash(tokens.hash_token(key, tap.token), lock=True)
        refusal = check_token(
            row,
            key=key,
            token=tap.token,
            action=tap.action,
            membership_id=actor.membership_id,
            now=now,
        )
        if refusal is not None:
            raise _RefusedError(refusal, row)
        assert row is not None
        approval = await s_repos.approvals.get(row.approval_id)  # entity-scoped read
        if approval is None:
            raise _RefusedError("invalid", row)
        # Lock and re-read the row: two taps (or a tap and the web) must not both decide; the
        # identity map would otherwise keep the status read before the lock.
        await s_repos.session.refresh(approval, with_for_update=True)
        if (
            approval.status != ApprovalStatus.PENDING.value
            or approval.version != row.approval_version
        ):
            raise _RefusedError("decided", row)
        membership = await s_repos.memberships.get(actor.membership_id)
        if (
            (suspended_until is not None and suspended_until > now)
            or tier_of(approval, membership) is not PhoneTier.A
            or Permission.APPROVALS_DECIDE not in actor.permissions
        ):
            raise _RefusedError("not_allowed", row)
        row.used_at = now
        await token_repo.flush()
        service = ApprovalService(
            ctx, s_repos, settings=ApprovalSettings.from_config(), policy=actor.policy
        )
        if tap.action is ApprovalTokenAction.APPROVE:
            await service.approve(approval.id, ApproveRequest(), actor)
            reply = "reply_approved"
        else:
            await service.reject(
                approval.id, RejectRequest(reason=PHONE_APPROVALS["reject_reason"]), actor
            )
            reply = "reply_rejected"
        await _mark_decided(s_repos, ctx, approval.id, row.id, DecidedVia.WHATSAPP)
        return reply, approval.summary


async def _mark_decided(
    repos: ApprovalRepositories,
    ctx: TenantContext,
    approval_id: uuid.UUID,
    token_id: uuid.UUID,
    via: DecidedVia,
) -> None:
    approval = await repos.approvals.get(approval_id)
    if approval is None:  # pragma: no cover - decided in this transaction
        return
    approval.decided_via = via.value
    await repos.approvals.flush()
    line = "audit_decided" if via is DecidedVia.WHATSAPP else "audit_step_up"
    await repos.audit.record(
        ctx,
        action=AuditAction.UPDATE,
        subject_type=SUBJECT,
        subject_id=approval.id,
        summary=PHONE_APPROVALS[line].format(summary=approval.summary)[:500],
        changes={"decided_via": via.value, "token_id": str(token_id)},
    )


# ---------------------------------------------------------------- step-up (web)


class StepUpService:
    """`POST /approvals/{id}/step-up` and deciding through the link, in the request's
    transaction (the same `ApprovalService` as the web routes)."""

    def __init__(
        self,
        ctx: TenantContext,
        repos: ApprovalRepositories,
        approvals: ApprovalService,
        *,
        sessions: SessionMaker,
        settings: Settings | None = None,
    ) -> None:
        self._ctx = ctx
        self._r = repos
        self._approvals = approvals
        self._sessions = sessions
        self._settings = settings or get_settings()

    async def _visible(self, approval_id: uuid.UUID) -> Approval:
        await self._approvals.get(approval_id)  # 404 for one the member can't see
        approval = await self._r.approvals.get(approval_id)
        if approval is None:  # pragma: no cover - just read
            raise NotFoundError(copy.APPROVAL_ERRORS["not_found"])
        return approval

    @staticmethod
    def _not_eligible() -> ConflictError:
        return ConflictError(
            PHONE_APPROVALS["not_phone_eligible"], details={"code": "not_phone_eligible"}
        )

    async def start(self, approval_id: uuid.UUID, actor: CurrentUser) -> StepUpLink:
        approval = await self._visible(approval_id)
        if approval.status != ApprovalStatus.PENDING.value:
            raise ConflictError(
                copy.APPROVAL_ERRORS["already_decided"], details={"status": approval.status}
            )
        membership = await self._r.memberships.get(actor.membership_id)
        if tier_of(approval, membership) is PhoneTier.C:
            raise self._not_eligible()
        raw, row = await _issue(
            ApprovalTokenRepository(self._r.session),
            tokens.token_key(self._settings),
            approval,
            actor.membership_id,
            ApprovalTokenAction.STEP_UP,
            clock.now(),
        )
        return StepUpLink(
            url=step_up_url(self._settings, approval.id, raw), expires_at=row.expires_at
        )

    async def decide(
        self,
        approval_id: uuid.UUID,
        body: StepUpDecision,
        actor: CurrentUser,
        *,
        second_factor_age_minutes: int | None,
    ) -> ApprovalRead:
        max_age = self._settings.phone_step_up_max_age_minutes
        age = second_factor_age_minutes
        if age is None or not 0 <= age <= max_age:
            # Checked before the token, so the link still works after re-verifying.
            raise PermissionDeniedError(
                PHONE_APPROVALS["step_up_required"],
                details={"code": "phone_step_up_required", "max_age_minutes": max_age},
            )
        if body.action == "reject" and not body.reason:
            raise UnprocessableError(PHONE_APPROVALS["reason_required"])
        key = tokens.token_key(self._settings)
        now = clock.now()
        if not tokens.well_formed(body.token):
            raise ConflictError(
                PHONE_APPROVALS["token_invalid"], details={"code": "phone_token_invalid"}
            )
        token_repo = ApprovalTokenRepository(self._r.session)
        row = await token_repo.by_hash(tokens.hash_token(key, body.token), lock=True)
        refusal = check_token(
            row,
            key=key,
            token=body.token,
            action=ApprovalTokenAction.STEP_UP,
            membership_id=actor.membership_id,
            now=now,
            approval_id=approval_id,
        )
        approval = await self._visible(approval_id)
        # Lock and re-read: a concurrent decision (web, phone, another link) is seen here.
        await self._r.session.refresh(approval, with_for_update=True)
        if refusal is None and row is not None and approval.status != ApprovalStatus.PENDING.value:
            refusal = "decided"
        if refusal is None and row is not None and approval.version != row.approval_version:
            refusal = "decided"
        if refusal is not None:
            if row is not None and refusal in ("used", "expired", "decided"):
                await _audit_refusal(
                    self._sessions,
                    self._ctx,
                    approval_id=row.approval_id,
                    token_id=row.id,
                    reason=refusal,
                    via=DecidedVia.WEB.value,
                )
            raise ConflictError(
                PHONE_APPROVALS["token_invalid"], details={"code": "phone_token_invalid"}
            )
        assert row is not None
        membership = await self._r.memberships.get(actor.membership_id)
        if tier_of(approval, membership) is PhoneTier.C:
            raise self._not_eligible()
        row.used_at = now
        await token_repo.flush()
        if body.action == "approve":
            await self._approvals.approve(approval_id, ApproveRequest(), actor)
        else:
            assert body.reason is not None
            await self._approvals.reject(
                approval_id,
                RejectRequest(reason=body.reason, reason_code=body.reason_code),
                actor,
            )
        await _mark_decided(self._r, self._ctx, approval_id, row.id, DecidedVia.WEB)
        return await self._approvals.get(approval_id)
