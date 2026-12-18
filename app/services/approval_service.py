"""Approvals: every automation proposes through here; people decide here (ADR 0026, 0002).

`propose` resolves the recipient from master data, runs the outbound content scanner, and routes
the action with `decide_route`: either a pending approval, or (a policy allows it) an approval
decided by that policy plus an outbox item held for the undo window ("done for you").

`approve` / `reject` / `undo` / `expire` are the only ways an approval's status changes. Every
decision writes an audit entry and a domain event in the same transaction, and every human
decision also writes a feedback row and updates the earned-autonomy stats. An approval ends a
workflow run; approving writes the outbox item directly (ADR 0002).
"""

from __future__ import annotations

import builtins
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Protocol
from urllib.parse import urlsplit

from app.core import channel_hold, clock, copy, metrics
from app.core.access_constants import RISK_LARGE_PAYMENT
from app.core.access_policy import (
    AccessPolicy,
    FieldClass,
    SensitiveResource,
    field_visible,
)
from app.core.ai_usage import Meter
from app.core.approval_constants import (
    LEVEL_LADDER,
    MANUAL_AUTOMATION,
    ActionType,
    ApprovalRoute,
    ApprovalStatus,
    ApprovalTab,
    AutomationKey,
    AutonomyLevel,
    FeedbackKind,
    RecipientClass,
    RejectReasonCode,
    RiskFlag,
    RouteReason,
    action_spec,
)
from app.core.autonomy import (
    ActionView,
    EarnedStats,
    PolicyView,
    RecipientView,
    RouteDecision,
    classify_recipient,
    decide_route,
    effective_recipient_class,
    policy_violation,
    provenance_flags,
    record_decision,
)
from app.core.autonomy_gates import gate_for
from app.core.config import get_settings
from app.core.constants import AuditAction, Channel, OutboxStatus, Role
from app.core.delivery import recipient_time_zone
from app.core.edit_diff import edit_diff
from app.core.exceptions import (
    BadRequestError,
    ConflictError,
    NotFoundError,
    PermissionDeniedError,
)
from app.core.ids import new_id
from app.core.outbound_scanner import PriceFact, ScanContext, ScanResult, scan_outbound
from app.core.provenance import ContentProvenance, Provenance
from app.core.shadow import ShadowJob
from app.core.subjects import SubjectType
from app.core.tenancy import TenantContext
from app.models.approval import Approval, AutonomyPolicy, Feedback
from app.models.company import ApprovalLimitSettings
from app.models.membership import Membership
from app.models.party import Contact, Party
from app.repositories.ai_usage import AIUsageRepository
from app.repositories.approval import ApprovalRepositories
from app.repositories.company import ApprovalLimitSettingsRepository
from app.repositories.entity import LegalEntityRepository
from app.repositories.subjects import SubjectRepository, subject_entity
from app.schemas.approval import (
    ApprovalPage,
    ApprovalRead,
    ApproveRequest,
    ContactRef,
    FindingRead,
    MoneyIn,
    MoneyRead,
    OutboxItemRead,
    PersonSendCreate,
    PersonSendOutcome,
    ProposalCreate,
    ProposalOutcome,
    RecipientRead,
    RejectRequest,
    TabCounts,
    UndoResult,
)
from app.schemas.auth import CurrentUser
from app.schemas.shadow import ProposalShadowOutput, ShadowRunCreate
from app.services.approval_guards import ApprovalGuards
from app.services.approval_guards import guards as default_guards
from app.services.automation_readiness_service import (
    DbGateEvidence,
    GateEvidenceSource,
    require_gate,
)
from app.services.invoice_tax.send_gate import CODE as E_INVOICE_REFERENCE_MISSING
from app.services.invoice_tax.send_gate import EInvoiceSendGate
from app.services.payee_checks import PAYEE_RISK_LABELS, payee_risk_flags
from app.services.shadow.sink import ShadowSink
from app.services.subject_access import SubjectAccess

SUBJECT = "approval"
POLICY_SUBJECT = "autonomy_policy"
EXPIRY_TIMER = "approval.expire"
MAX_EXCERPT_CHARS = 4000


class PriceFactsSource(Protocol):
    """Prices quoted to parties, for the scanner's "other customers' prices" check."""

    async def price_facts(self, recipient_party_id: uuid.UUID | None) -> Sequence[PriceFact]: ...


@dataclass(frozen=True)
class InternalDecision:
    """An approved or rejected internal action (`ActionSpec.applies_internally`)."""

    approval_id: uuid.UUID
    action_type: ActionType
    subject_type: str | None
    subject_id: uuid.UUID | None
    payload: dict[str, Any]
    approved: bool


class ApprovalApplier(Protocol):
    """Carries out an internal action in the approval's own transaction (ADR 0058).

    Raises an `AppError` to refuse (the approval then stays pending)."""

    async def apply(self, decision: InternalDecision, actor: CurrentUser) -> None: ...


class NoPriceFacts:
    """Until quotations/PIs exist (Orders module), there are no price facts to compare against."""

    async def price_facts(self, recipient_party_id: uuid.UUID | None) -> Sequence[PriceFact]:
        return ()


@dataclass(frozen=True)
class ApprovalSettings:
    undo_window: timedelta = timedelta(seconds=30)
    raise_after: int = 20
    app_link_domains: frozenset[str] = frozenset({"eximflow.online"})

    @classmethod
    def from_config(cls) -> ApprovalSettings:
        settings = get_settings()
        return cls(
            undo_window=timedelta(seconds=settings.outbox_undo_window_s),
            raise_after=settings.approvals_raise_after,
            app_link_domains=frozenset(d.lower() for d in settings.app_link_domains),
        )


@dataclass(frozen=True)
class ResolvedRecipient:
    party: Party | None
    contacts: tuple[Contact, ...]
    addresses: tuple[str, ...]
    recipient_class: RecipientClass
    first_contact: bool
    time_zone: str
    allowed_link_domains: frozenset[str]


def website_host(website: str | None) -> str | None:
    if not website:
        return None
    url = website if "://" in website else f"https://{website}"
    host = urlsplit(url).hostname
    return host.lower().removeprefix("www.") if host else None


def link_domains(party: Party | None, app_domains: frozenset[str]) -> frozenset[str]:
    domains = set(app_domains)
    if party is not None:
        domains.update(d.lower() for d in party.email_domains)
        if host := website_host(party.website):
            domains.add(host)
    return frozenset(domains)


def contact_address(contact: Contact, channel: str) -> str | None:
    if channel == Channel.EMAIL:
        return contact.email
    if channel == Channel.WHATSAPP:
        return contact.whatsapp
    return None


def message_text(payload: dict[str, Any]) -> str:
    subject = payload.get("subject") or ""
    body = payload.get("body") or ""
    return f"{subject}\n{body}" if subject else str(body)


class ApprovalService:
    def __init__(
        self,
        ctx: TenantContext,
        repos: ApprovalRepositories,
        *,
        settings: ApprovalSettings | None = None,
        prices: PriceFactsSource | None = None,
        guards: ApprovalGuards | None = None,
        appliers: Mapping[ActionType, ApprovalApplier] | None = None,
        shadow: ShadowSink | None = None,
        shadow_job: ShadowJob | None = None,
        policy: AccessPolicy | None = None,
        reviewer: CurrentUser | None = None,
        gate_evidence: GateEvidenceSource | None = None,
    ) -> None:
        self._ctx = ctx
        self._r = repos
        # What "allow similar" checks before raising a policy (ADR 0213).
        self._gate_evidence: GateEvidenceSource = gate_evidence or DbGateEvidence.on(repos)
        # Shadow mode (ADR 0212): `propose` records what it would have done in this sink and
        # writes no approval, timer or outbox item. Only code running a job in shadow gets one.
        if (shadow is None) != (shadow_job is None):
            raise ValueError("a shadow sink needs the job it records for, and the other way round")
        self._shadow = shadow
        self._shadow_job = shadow_job
        # The reader's field policy (ADR 0145): amounts that are costs are hidden from roles
        # that can't see them. None: system callers, which see everything.
        self._policy = policy
        self._reviewer = reviewer
        self._settings = settings or ApprovalSettings()
        self._prices: PriceFactsSource = prices or NoPriceFacts()
        # Module conditions checked before a person's approval is accepted (finalize document:
        # no blocking discrepancy). Automatic actions are re-checked by their outbox handler.
        self._guards = guards if guards is not None else default_guards
        self._appliers: Mapping[ActionType, ApprovalApplier] = appliers or {}

    # ================================================================ propose

    async def propose(self, data: ProposalCreate) -> ProposalOutcome:
        channel_hold.require_available(data.channel)
        if data.dedupe_key is not None and self._shadow is None:
            existing = await self._r.approvals.by_dedupe_key(data.dedupe_key)
            if existing is not None:
                return await self._outcome(existing)
        now = clock.now()
        if data.expires_at is not None and data.expires_at <= now:
            raise BadRequestError("This proposal has already expired.")
        spec = action_spec(data.action_type)
        recipient = await self._resolve(
            party_id=data.recipient_party_id,
            contact_ids=data.recipient_contact_ids,
            channel=data.channel.value if data.channel else None,
            action_type=data.action_type,
            sends_message=spec.sends_message,
            error=BadRequestError,
        )
        payload: dict[str, Any] = dict(data.payload)
        excerpts = self._excerpts(data.inbound_excerpts)
        scan = (
            await self._scan(payload, recipient, excerpts) if spec.sends_message else ScanResult()
        )
        flags = set(data.risk_flags) | set(scan.codes)
        if scan.blocked:
            flags.add(RiskFlag.SCAN_BLOCKED.value)
        if recipient.first_contact:
            flags.add(RiskFlag.FIRST_CONTACT.value)
        if data.action_type is ActionType.MOVE_MONEY:
            flags |= set(await self._money_flags(data.recipient_party_id, payload, data.money))
        if spec.sends_message and await self._carries_gated_invoice(payload):
            # An automation's message carrying an invoice that lacks its e-invoice reference is
            # flagged, never refused (that would break its job): a person always decides, and
            # approving refuses until the reference is recorded (#496, ADR 0453).
            flags.add(E_INVOICE_REFERENCE_MISSING)
        # Where it came from (ADR 0213): shown as flags; routing answers them with its own
        # reasons (an unstated provenance is routed to a person too).
        # Routing sees every flag the caller and the checks raised (a caller's own
        # `untrusted_trigger` included); only the ones added here for provenance are left to
        # `decide_route`'s own provenance checks.
        routing_flags = sorted(flags)
        flags |= set(
            provenance_flags(data.action_type, data.trigger_provenance, data.content_provenance)
        )

        policy = await self._r.policies.get_exact(
            data.automation.value, data.action_type.value, recipient.recipient_class.value
        )
        decision = decide_route(
            ActionView(
                automation=data.automation,
                action_type=data.action_type,
                channel=data.channel.value if data.channel else None,
                party_id=data.recipient_party_id,
                money_amount=data.money.amount if data.money else None,
                money_currency=data.money.currency if data.money else None,
                trigger_provenance=data.trigger_provenance,
                content_provenance=data.content_provenance,
            ),
            _policy_view(policy),
            data.confidence,
            routing_flags,
            RecipientView(recipient.recipient_class, recipient.first_contact),
        )
        if decision.automatic and await self._automatic_paused():
            # This month's automatic-actions allowance is used up and the workspace chose to
            # pause (ADR 0214): the manual twin is a person approving it.
            decision = RouteDecision(
                ApprovalRoute.REQUIRE_APPROVAL, RouteReason.ALLOWANCE_EXHAUSTED
            )
        # --- #590 caps: daily caps and the anomaly hold route it to a person (ADR 0459 Part 2b)
        if decision.automatic:
            from app.services.autonomy_caps import AutonomyCaps

            assert policy is not None  # decide_route never automates without one
            held = await AutonomyCaps(self._ctx, self._r.session).hold_reason(policy, now)
            if held is not None:
                decision = RouteDecision(ApprovalRoute.REQUIRE_APPROVAL, held)
        # --- end #590
        if self._shadow is not None:
            # Shadow mode (ADR 0212): record the route it would really have taken (a paused
            # allowance included) and stop here; nothing is written.
            return await self._propose_in_shadow(data, payload, flags, recipient, decision, now)
        entity_id = await self._entity_for(data)
        approval = await self._r.approvals.add(
            Approval(
                tenant_id=self._ctx.tenant_id,
                automation=data.automation.value,
                action_type=data.action_type.value,
                summary=data.summary,
                subject_type=data.subject_type,
                subject_id=data.subject_id,
                channel=data.channel.value if data.channel else None,
                recipient_party_id=data.recipient_party_id,
                recipient_contact_ids=list(data.recipient_contact_ids),
                recipient_class=recipient.recipient_class.value,
                first_contact=recipient.first_contact,
                target_system=data.target_system,
                payload=payload,
                reasoning=data.reasoning.model_dump(),
                confidence=data.confidence,
                risk_flags=sorted(flags),
                scan_findings=_findings_json(scan),
                inbound_excerpts=excerpts,
                money_amount=data.money.amount if data.money else None,
                money_currency=data.money.currency if data.money else None,
                expires_at=data.expires_at,
                route=decision.route.value,
                route_reason=decision.reason.value,
                status=ApprovalStatus.PENDING.value,
                ai_run_id=data.ai_run_id,
                dedupe_key=data.dedupe_key,
                desk_case_id=data.desk_case_id,
                desk_turn_id=data.desk_turn_id,
                trigger_provenance=_value(data.trigger_provenance),
                content_provenance=_value(data.content_provenance),
                entity_id=entity_id,
            )
        )
        # --- #30 autonomy demotion: a scan block on what would have run on its own (ADR 0459)
        if scan.blocked:
            await self._demote_if_scan_blocked(
                data, policy, routing_flags, scan, recipient, approval.id
            )
        if decision.automatic:
            assert policy is not None  # decide_route never automates without one
            return await self._run_automatically(approval, policy, recipient, now)

        if approval.expires_at is not None:
            await self._r.timers.schedule(
                tenant_id=self._ctx.tenant_id,
                kind=EXPIRY_TIMER,
                subject_type=SUBJECT,
                subject_id=approval.id,
                due_at=approval.expires_at,
                dedupe_key=f"{EXPIRY_TIMER}:{approval.id}",
            )
        await self._record(approval, AuditAction.CREATE, "approval.created", "approval_created")
        return ProposalOutcome(
            route=ApprovalRoute.REQUIRE_APPROVAL,
            route_reason=decision.reason,
            approval=await self._read(approval),
        )

    async def _propose_in_shadow(
        self,
        data: ProposalCreate,
        payload: dict[str, Any],
        flags: set[str],
        recipient: ResolvedRecipient,
        decision: RouteDecision,
        now: datetime,
    ) -> ProposalOutcome:
        """Shadow mode (ADR 0212): record the approval this proposal would have been, and how it
        would have been routed, in the shadow sink. Nothing is written: no approval, no expiry
        timer, no outbox item, no audit entry or event. The returned approval is not stored (its
        id is the shadow run's) and must not be kept anywhere."""
        assert self._shadow is not None
        assert self._shadow_job is not None
        route = (
            ApprovalRoute.AUTO_WITH_UNDO if decision.automatic else ApprovalRoute.REQUIRE_APPROVAL
        )
        output = ProposalShadowOutput(
            automation=data.automation.value,
            action_type=data.action_type.value,
            summary=data.summary,
            channel=data.channel.value if data.channel else None,
            recipient_party_id=data.recipient_party_id,
            recipient_contact_ids=list(data.recipient_contact_ids),
            recipient_class=recipient.recipient_class.value,
            first_contact=recipient.first_contact,
            route=route.value,
            route_reason=decision.reason.value,
            risk_flags=sorted(flags),
            payload=payload,
        )
        ref = await self._shadow.record(
            ShadowRunCreate(
                job=self._shadow_job,
                subject_type=(data.subject_type or SUBJECT)[:40],
                subject_id=data.subject_id or new_id(),
                output=output.model_dump(mode="json"),
                context={
                    "recipient_party_id": str(data.recipient_party_id)
                    if data.recipient_party_id
                    else None,
                    "proposed_at": now.isoformat(),
                    "desk_case_id": str(data.desk_case_id) if data.desk_case_id else None,
                    "desk_turn_id": str(data.desk_turn_id) if data.desk_turn_id else None,
                },
                action_type=data.action_type.value,
                recipient_class=recipient.recipient_class.value,
                ai_run_ids=[data.ai_run_id] if data.ai_run_id else [],
                confidence=data.confidence,
                dedupe_key=f"{self._shadow_job.value}:{data.dedupe_key or new_id()}"[:200],
            )
        )
        approval = Approval(
            id=ref.id,
            created_at=now,
            tenant_id=self._ctx.tenant_id,
            automation=data.automation.value,
            action_type=data.action_type.value,
            summary=data.summary,
            subject_type=data.subject_type,
            subject_id=data.subject_id,
            channel=data.channel.value if data.channel else None,
            recipient_party_id=data.recipient_party_id,
            recipient_contact_ids=list(data.recipient_contact_ids),
            recipient_class=recipient.recipient_class.value,
            first_contact=recipient.first_contact,
            target_system=data.target_system,
            payload=payload,
            reasoning=data.reasoning.model_dump(),
            confidence=data.confidence,
            risk_flags=sorted(flags),
            scan_findings=[],
            inbound_excerpts=[],
            expires_at=data.expires_at,
            route=route.value,
            route_reason=decision.reason.value,
            status=ApprovalStatus.PENDING.value,
            ai_run_id=data.ai_run_id,
            desk_case_id=data.desk_case_id,
            desk_turn_id=data.desk_turn_id,
            trigger_provenance=_value(data.trigger_provenance),
            content_provenance=_value(data.content_provenance),
            version=1,
        )
        return ProposalOutcome(
            route=route,
            route_reason=decision.reason,
            approval=await self._read(approval),
            shadow_run_id=ref.id,
        )

    async def _entity_for(self, data: ProposalCreate) -> uuid.UUID | None:
        """The legal entity an approval belongs to (ADR 0130 §3, #631), first match: the
        proposer's, the desk case's, the subject's; else None (belongs to no entity). Every
        lookup ignores the caller's entity scope."""
        if data.entity_id is not None:
            # Foreign-key checks bypass RLS: the entity must be one of this workspace's.
            if await LegalEntityRepository(self._r.session).get_live(data.entity_id) is None:
                raise BadRequestError(
                    copy.ENTITIES["not_found"], details={"code": "entity_not_found"}
                )
            return data.entity_id
        if data.desk_case_id is not None:
            found = await self._r.approvals.desk_case_entity(data.desk_case_id)
            if found is not None:
                return found
        return await subject_entity(self._r.session, data.subject_type, data.subject_id)

    async def _automatic_paused(self) -> bool:
        paused = await AIUsageRepository(self._r.session).paused_meters(clock.now())
        if Meter.AUTONOMOUS_ACTIONS in paused:
            return True
        # --- #709: AI credits at 0 in `pause` mode, or the runaway cap, treat the automatic-
        # actions meter as paused (same route reason; no new one in V1).
        from app.repositories.ai_feature import AIFeatureSettingRepository
        from app.services.ai_feature_service import credit_pause

        credits = await credit_pause(AIFeatureSettingRepository(self._r.session))
        return credits.exhausted or credits.cap_reached

    async def _run_automatically(
        self,
        approval: Approval,
        policy: AutonomyPolicy,
        recipient: ResolvedRecipient,
        now: datetime,
    ) -> ProposalOutcome:
        undo_until = now + self._settings.undo_window
        item_id = await self._enqueue(
            approval, approval.payload, recipient, not_before=undo_until, automatic=True
        )
        approval.status = ApprovalStatus.APPROVED.value
        approval.decided_at = now
        approval.autonomy_policy_id = policy.id
        approval.final_payload = dict(approval.payload)
        approval.outbox_item_id = item_id
        await self._r.approvals.flush()
        await self._record(approval, AuditAction.APPROVE, "approval.auto_approved", "approval_auto")
        # --- #589 autonomy digest
        await self._schedule_digest(now)
        # --- end #589
        return ProposalOutcome(
            route=ApprovalRoute.AUTO_WITH_UNDO,
            route_reason=RouteReason(approval.route_reason),
            approval=await self._read(approval),
            outbox_item_id=item_id,
            undo_until=undo_until,
        )

    # --- #589 autonomy digest
    async def _schedule_digest(self, now: datetime) -> None:
        """The "done for you" digest of the next slot (ADR 0459 part 2c): one timer write."""
        from app.repositories.ai_workspace_settings import AIWorkspaceSettingsRepository
        from app.repositories.autonomy_digest import AutonomyDigestRepository
        from app.services.autonomy_digest import schedule_digest

        tenant = await self._r.tenants.get(self._ctx.tenant_id)
        row = await AIWorkspaceSettingsRepository(self._r.session).current()
        await schedule_digest(
            self._ctx,
            AutonomyDigestRepository(self._r.session),
            tenant.timezone if tenant is not None else None,
            now,
            row.digest if row is not None else None,
        )

    # --- end #589

    async def _outcome(self, approval: Approval) -> ProposalOutcome:
        undo_until = None
        if approval.outbox_item_id is not None and approval.autonomy_policy_id is not None:
            item = await self._r.outbox.get(approval.outbox_item_id)
            undo_until = item.not_before if item is not None else None
        return ProposalOutcome(
            route=ApprovalRoute(approval.route),
            route_reason=RouteReason(approval.route_reason),
            approval=await self._read(approval),
            outbox_item_id=approval.outbox_item_id,
            undo_until=undo_until,
        )

    # ================================================================ read

    async def get(self, approval_id: uuid.UUID) -> ApprovalRead:
        approval = await self._r.approvals.get(approval_id)
        if approval is None:
            raise NotFoundError(copy.APPROVAL_ERRORS["not_found"])
        return await self._read(approval)

    async def list(
        self,
        *,
        status: ApprovalStatus | None = ApprovalStatus.PENDING,
        automation: AutomationKey | None = None,
        tab: ApprovalTab = ApprovalTab.ALL,
        cursor: str | None = None,
        limit: int | None = None,
    ) -> ApprovalPage:
        now = clock.now()
        rows, next_cursor = await self._r.approvals.search(
            status=status.value if status else None,
            automation=automation.value if automation else None,
            tab=tab,
            now=now,
            cursor=cursor,
            limit=limit,
        )
        counts = await self._r.approvals.tab_counts(
            status=status.value if status else None,
            automation=automation.value if automation else None,
            now=now,
        )
        return ApprovalPage(
            items=await self._read_many(rows),
            next_cursor=next_cursor,
            counts=TabCounts(**{tab.value: n for tab, n in counts.items()}),
        )

    # ================================================================ decide

    async def approve(
        self, approval_id: uuid.UUID, request: ApproveRequest, actor: CurrentUser
    ) -> ApprovalRead:
        approval = await self._pending(approval_id)
        spec = action_spec(ActionType(approval.action_type))
        if spec.affects_money:
            await self._check_limit(approval, actor)
        if request.allow_similar:
            self._check_allow_similar(approval, actor)
            await self._check_allow_similar_gate(approval)
        await self._guards.check(self._ctx, self._r, approval)

        channel_hold.require_available(approval.channel)
        final, diff = self._apply_edits(approval, request)
        if spec.sends_message:
            await self._check_attachments(final, actor)
        recipient = await self._resolve(
            party_id=approval.recipient_party_id,
            contact_ids=approval.recipient_contact_ids,
            channel=approval.channel,
            action_type=ActionType(approval.action_type),
            sends_message=spec.sends_message,
            error=ConflictError,
        )
        if spec.sends_message:
            scan = await self._scan(final, recipient, approval.inbound_excerpts)
            if scan.blocked:
                labels = [copy.SCAN_FINDING_LABELS[c].lower() for c in scan.codes]
                raise ConflictError(
                    copy.APPROVAL_ERRORS["blocked"].format(reasons="; ".join(labels)),
                    details={"findings": scan.codes},
                )

        now = clock.now()
        if spec.applies_internally:
            # Applied here, in this transaction; nothing leaves the company, so no outbox item.
            await self._apply_internal(approval, actor, approved=True)
        else:
            approval.outbox_item_id = await self._enqueue(
                approval, final, recipient, not_before=None, automatic=False
            )
        approval.status = (
            ApprovalStatus.EDITED_AND_APPROVED.value if diff else ApprovalStatus.APPROVED.value
        )
        approval.decided_by = actor.user_id
        approval.decided_at = now
        approval.final_payload = final
        approval.edit_diff = diff or None
        approval.version += 1
        await self._r.approvals.flush()

        kind = FeedbackKind.EDIT if diff else FeedbackKind.APPROVE_AS_IS
        await self._feedback(approval, kind, actor, diff=diff or None)
        policy = await self._learn(approval, kind, now)
        if request.allow_similar:
            await self._allow_similar(approval, policy)
        await self._r.timers.cancel_for_subject(SUBJECT, approval.id)
        await self._record(
            approval,
            AuditAction.APPROVE,
            "approval.approved",
            "approval_approved",
            changes={"status": {"from": "pending", "to": approval.status}},
        )
        return await self._read(approval)

    async def reject(
        self, approval_id: uuid.UUID, request: RejectRequest, actor: CurrentUser
    ) -> ApprovalRead:
        approval = await self._pending(approval_id)
        if action_spec(ActionType(approval.action_type)).applies_internally:
            await self._apply_internal(approval, actor, approved=False)
        now = clock.now()
        approval.status = ApprovalStatus.REJECTED.value
        approval.decided_by = actor.user_id
        approval.decided_at = now
        approval.reject_reason = request.reason
        approval.reject_reason_code = request.reason_code.value if request.reason_code else None
        approval.version += 1
        await self._r.approvals.flush()
        await self._feedback(approval, FeedbackKind.REJECT, actor, reason=request.reason)
        await self._learn(approval, FeedbackKind.REJECT, now)
        # --- #30 autonomy demotion: a critical code lowers the exact policy (ADR 0459)
        await self._demote_on_critical_reject(approval)
        await self._r.timers.cancel_for_subject(SUBJECT, approval.id)
        await self._record(
            approval,
            AuditAction.REJECT,
            "approval.rejected",
            "approval_rejected",
            changes={"status": {"from": "pending", "to": approval.status}},
        )
        return await self._read(approval)

    async def undo(self, outbox_item_id: uuid.UUID, actor: CurrentUser) -> UndoResult:
        """Cancel an automatic action inside its undo window (BUILD_PROMPT §8.7)."""
        item = await self._r.outbox.get_for_update(outbox_item_id)
        if item is None:
            raise NotFoundError(copy.APPROVAL_ERRORS["outbox_not_found"])
        if (
            self._ctx.entity_scope is not None
            and item.approval_id is not None
            and await self._r.approvals.by_outbox_item(item.id) is None
        ):
            # The action's approval is about another entity's record (#631): not this member's
            # to undo, and cancelling it would leave its approval approved.
            raise NotFoundError(copy.APPROVAL_ERRORS["outbox_not_found"])
        now = clock.now()
        if (
            item.status != OutboxStatus.PENDING.value
            or item.not_before is None
            or item.not_before <= now
            or not await self._r.outbox.cancel(item.id)
        ):
            raise ConflictError(copy.APPROVAL_ERRORS["undo_closed"])
        await self._r.outbox.refresh(item)
        approval = await self._r.approvals.by_outbox_item(item.id)
        if approval is not None:
            approval.status = ApprovalStatus.CANCELLED.value
            approval.reject_reason = "undone"
            approval.version += 1
            await self._r.approvals.flush()
            if approval.automation != MANUAL_AUTOMATION:
                # A person taking back their own message teaches no automation anything.
                await self._feedback(approval, FeedbackKind.REJECT, actor, reason="undone")
                await self._learn(approval, FeedbackKind.REJECT, now)
            await self._record(
                approval,
                AuditAction.UPDATE,
                "approval.undone",
                "approval_undone",
                changes={"status": {"from": "approved", "to": approval.status}},
            )
        return UndoResult(
            outbox_item=OutboxItemRead.model_validate(item),
            approval_id=approval.id if approval else None,
            approval_status=ApprovalStatus(approval.status) if approval else None,
        )

    async def settle_internal(
        self,
        subject_type: str,
        subject_id: uuid.UUID,
        *,
        approved: bool,
        actor: CurrentUser,
        reason: str | None = None,
    ) -> builtins.list[uuid.UUID]:
        """The subject was decided on its own screen (e.g. a memory confirmed on Parties): close
        its pending internal approvals the same way, without applying them again."""
        settled: builtins.list[uuid.UUID] = []
        for approval in await self._r.approvals.pending_for_subject(subject_type, subject_id):
            if not action_spec(ActionType(approval.action_type)).applies_internally:
                continue
            now = clock.now()
            approval.status = (
                ApprovalStatus.APPROVED.value if approved else ApprovalStatus.REJECTED.value
            )
            approval.decided_by = actor.user_id
            approval.decided_at = now
            if approved:
                approval.final_payload = dict(approval.payload)
            else:
                approval.reject_reason = reason or "rejected"
            approval.version += 1
            await self._r.approvals.flush()
            kind = FeedbackKind.APPROVE_AS_IS if approved else FeedbackKind.REJECT
            await self._feedback(approval, kind, actor, reason=None if approved else reason)
            await self._learn(approval, kind, now)
            await self._r.timers.cancel_for_subject(SUBJECT, approval.id)
            await self._record(
                approval,
                AuditAction.APPROVE if approved else AuditAction.REJECT,
                "approval.approved" if approved else "approval.rejected",
                "approval_approved" if approved else "approval_rejected",
                changes={"status": {"from": "pending", "to": approval.status}},
            )
            settled.append(approval.id)
        return settled

    # ================================================================ a person's own send

    async def record_person_send(
        self,
        data: PersonSendCreate,
        actor: CurrentUser,
        *,
        confirm_first_contact: bool,
        send_at: datetime | None = None,
    ) -> PersonSendOutcome:
        """A message a person wrote and sends themselves (composer, inbox reply; ADR 0096).

        Their send is the approval (hard rule 2): it is recorded as an approval decided by them
        (route `sent_by_person`, automation `manual`, never a policy), so every outbox item still
        traces to a person. Recipients are resolved from master data; a first message to a contact
        needs `confirm_first_contact`; the outbound scanner runs as for any draft and every
        finding refuses the send (edit it first). The outbox item waits for the undo window, or
        until `send_at`; the dispatcher re-checks recipients and content when it sends."""
        channel_hold.require_available(data.channel)
        if data.dedupe_key is not None:
            existing = await self._r.approvals.by_dedupe_key(data.dedupe_key)
            if existing is not None and existing.outbox_item_id is not None:
                item = await self._r.outbox.get(existing.outbox_item_id)
                return PersonSendOutcome(
                    approval=await self._read(existing),
                    outbox_item_id=existing.outbox_item_id,
                    undo_until=(item.not_before if item and item.not_before else clock.now()),
                )
        recipient = await self._resolve(
            party_id=data.recipient_party_id,
            contact_ids=data.recipient_contact_ids,
            channel=data.channel.value,
            action_type=data.action_type,
            sends_message=True,
            error=ConflictError,
        )
        if recipient.first_contact and not confirm_first_contact:
            already = await self._r.outbox.contacts_already_sent_to(
                [c.id for c in recipient.contacts]
            )
            new = [c for c in recipient.contacts if c.id not in already]
            raise ConflictError(
                copy.MESSAGES["first_contact"].format(names=", ".join(c.name for c in new)),
                details={
                    "code": "first_contact_unconfirmed",
                    "contacts": [{"id": str(c.id), "name": c.name} for c in new],
                },
            )
        payload: dict[str, Any] = dict(data.payload)
        excerpts = self._excerpts(data.inbound_excerpts)
        scan = await self._scan(payload, recipient, excerpts)
        if scan.blocked:
            labels = [copy.SCAN_FINDING_LABELS[c].lower() for c in scan.codes]
            raise ConflictError(
                copy.APPROVAL_ERRORS["blocked"].format(reasons="; ".join(labels)),
                details={"code": "scan_blocked", "findings": scan.codes},
            )
        now = clock.now()
        undo_until = now + self._settings.undo_window
        if send_at is not None and send_at > undo_until:
            undo_until = send_at
        flags = [RiskFlag.FIRST_CONTACT.value] if recipient.first_contact else []
        approval = await self._r.approvals.add(
            Approval(
                tenant_id=self._ctx.tenant_id,
                automation=MANUAL_AUTOMATION,
                action_type=data.action_type.value,
                summary=data.summary,
                subject_type=data.subject_type,
                subject_id=data.subject_id,
                channel=data.channel.value,
                recipient_party_id=data.recipient_party_id,
                recipient_contact_ids=list(data.recipient_contact_ids),
                recipient_class=recipient.recipient_class.value,
                first_contact=recipient.first_contact,
                payload=payload,
                reasoning=data.reasoning.model_dump(),
                risk_flags=flags,
                scan_findings=[],
                inbound_excerpts=excerpts,
                route=ApprovalRoute.SENT_BY_PERSON.value,
                route_reason=RouteReason.SENT_BY_PERSON.value,
                status=ApprovalStatus.APPROVED.value,
                decided_by=actor.user_id,
                decided_at=now,
                final_payload=dict(payload),
                dedupe_key=data.dedupe_key,
                # A person's own message: they are the trigger and they chose the words.
                trigger_provenance=Provenance.PERSON.value,
                content_provenance=ContentProvenance.PERSON.value,
                entity_id=await subject_entity(self._r.session, data.subject_type, data.subject_id),
            )
        )
        item_id = await self._enqueue(
            approval, payload, recipient, not_before=undo_until, automatic=False
        )
        approval.outbox_item_id = item_id
        await self._r.approvals.flush()
        await self._record(
            approval, AuditAction.APPROVE, "approval.sent_by_person", "approval_sent_by_person"
        )
        return PersonSendOutcome(
            approval=await self._read(approval), outbox_item_id=item_id, undo_until=undo_until
        )

    async def close_pending(
        self,
        subject_type: str,
        subject_id: uuid.UUID,
        action_type: ActionType,
        *,
        actor: CurrentUser | None,
        done: bool,
        reason: str,
    ) -> builtins.list[uuid.UUID]:
        """The subject was dealt with on its own screen, so its pending approvals of this action
        are closed without carrying them out again (ADR 0095): `done=True` (a person finalized
        the document themselves) records them approved by that person; `done=False` (the document
        was archived) cancels them. No outbox item is written either way."""
        closed: builtins.list[uuid.UUID] = []
        for approval in await self._r.approvals.pending_for_subject(subject_type, subject_id):
            if approval.action_type != action_type.value:
                continue
            now = clock.now()
            before = approval.status
            if done and actor is not None:
                approval.status = ApprovalStatus.APPROVED.value
                approval.decided_by = actor.user_id
                approval.decided_at = now
                approval.final_payload = dict(approval.payload)
            else:
                approval.status = ApprovalStatus.CANCELLED.value
                approval.reject_reason = reason[:1000]
            approval.version += 1
            await self._r.approvals.flush()
            if done and actor is not None:
                await self._feedback(approval, FeedbackKind.APPROVE_AS_IS, actor)
                await self._learn(approval, FeedbackKind.APPROVE_AS_IS, now)
            await self._r.timers.cancel_for_subject(SUBJECT, approval.id)
            await self._record(
                approval,
                AuditAction.APPROVE if done else AuditAction.UPDATE,
                "approval.approved" if done else "approval.cancelled",
                "approval_approved" if done else "approval_cancelled",
                changes={"status": {"from": before, "to": approval.status}},
            )
            closed.append(approval.id)
        return closed

    async def _apply_internal(
        self, approval: Approval, actor: CurrentUser, *, approved: bool
    ) -> None:
        action = ActionType(approval.action_type)
        applier = self._appliers.get(action)
        if applier is None:
            raise ConflictError(copy.APPROVAL_ERRORS["no_applier"])
        await applier.apply(
            InternalDecision(
                approval_id=approval.id,
                action_type=action,
                subject_type=approval.subject_type,
                subject_id=approval.subject_id,
                payload=dict(approval.payload),
                approved=approved,
            ),
            actor,
        )

    # ================================================================ expiry (timers)

    async def expire(self, approval_id: uuid.UUID) -> bool:
        approval = await self._r.approvals.get_locked(approval_id)
        now = clock.now()
        if (
            approval is None
            or approval.status != ApprovalStatus.PENDING.value
            or approval.expires_at is None
            or approval.expires_at > now
        ):
            return False
        approval.status = ApprovalStatus.EXPIRED.value
        approval.version += 1
        await self._r.approvals.flush()
        await self._record(
            approval,
            AuditAction.UPDATE,
            "approval.expired",
            "approval_expired",
            changes={"status": {"from": "pending", "to": approval.status}},
        )
        return True

    async def expire_due(self, *, limit: int = 100) -> int:
        """Fire due expiry timers for this tenant; returns how many approvals expired."""
        now = clock.now()
        expired = 0
        for timer in await self._r.timers.claim_due(now=now, limit=limit, kinds=[EXPIRY_TIMER]):
            if await self.expire(timer.subject_id):
                expired += 1
            await self._r.timers.mark_fired(timer, now=now)
        return expired

    # ================================================================ helpers: decisions

    async def _pending(self, approval_id: uuid.UUID) -> Approval:
        approval = await self._r.approvals.get_locked(approval_id)
        if approval is None:
            raise NotFoundError(copy.APPROVAL_ERRORS["not_found"])
        if approval.status != ApprovalStatus.PENDING.value:
            raise ConflictError(
                copy.APPROVAL_ERRORS["already_decided"], details={"status": approval.status}
            )
        if approval.expires_at is not None and approval.expires_at <= clock.now():
            raise ConflictError(copy.APPROVAL_ERRORS["expired"], details={"status": "expired"})
        return approval

    async def _money_flags(
        self, party_id: uuid.UUID | None, payload: dict[str, Any], money: MoneyIn | None
    ) -> builtins.list[str]:
        """Risk flags of a payment (ADR 0079): the payee's bank account, and size over the
        workspace's payment threshold."""
        flags = await payee_risk_flags(self._r, party_id=party_id, payload=payload)
        limits = await ApprovalLimitSettingsRepository(self._r.session).current()
        if (
            money is not None
            and limits is not None
            and limits.payment_threshold_amount is not None
            and limits.payment_threshold_currency == money.currency
            and money.amount >= limits.payment_threshold_amount
        ):
            flags.append(RISK_LARGE_PAYMENT)
        return flags

    async def _check_limit(self, approval: Approval, actor: CurrentUser) -> None:
        """Money actions above the member's approval limit are refused (403). Without a limit of
        their own, the member's role limit from the approval-limit settings applies (SET-08);
        payments at or over the workspace's payment threshold need an owner."""
        limits = await ApprovalLimitSettingsRepository(self._r.session).current()
        membership = await self._r.memberships.get(actor.membership_id)
        self._validate_limit(approval, actor, limits, membership)

    @staticmethod
    def _validate_limit(
        approval: Approval,
        actor: CurrentUser,
        limits: ApprovalLimitSettings | None,
        membership: Membership | None,
    ) -> None:
        if (
            approval.action_type == ActionType.MOVE_MONEY.value
            and limits is not None
            and limits.payment_threshold_amount is not None
            and approval.money_currency == limits.payment_threshold_currency
            and approval.money_amount is not None
            and approval.money_amount >= limits.payment_threshold_amount
            and actor.role is not Role.OWNER
        ):
            raise PermissionDeniedError(
                copy.ACCESS["payment_threshold_owner"].format(
                    amount=f"{limits.payment_threshold_currency} "
                    f"{limits.payment_threshold_amount:,.2f}"
                )
            )
        limit = membership.approval_limit_amount if membership else None
        currency = membership.approval_limit_currency if membership else None
        if limit is None and limits is not None and actor.role is not Role.OWNER:
            role_limit = next(
                (r for r in limits.role_limits if r.get("role") == actor.role.value), None
            )
            if role_limit is not None:
                limit = Decimal(str(role_limit["amount"]))
                currency = str(role_limit["currency"])
        if limit is None:
            # No limit set: only an owner may approve money actions.
            if actor.role is Role.OWNER:
                return
            raise PermissionDeniedError(copy.APPROVAL_ERRORS["over_limit"])
        if approval.money_amount is None or approval.money_currency is None:
            raise PermissionDeniedError(copy.APPROVAL_ERRORS["over_limit"])
        if currency != approval.money_currency:
            raise PermissionDeniedError(
                copy.APPROVAL_ERRORS["limit_currency"].format(currency=approval.money_currency)
            )
        if approval.money_amount > limit:
            raise PermissionDeniedError(
                copy.APPROVAL_ERRORS["over_limit"],
                details={"limit": format(limit, "f"), "currency": currency},
            )

    def _check_allow_similar(self, approval: Approval, actor: CurrentUser) -> None:
        if actor.role not in (Role.OWNER, Role.ADMIN):
            raise PermissionDeniedError(copy.APPROVAL_ERRORS["allow_similar_role"])
        violation = policy_violation(
            ActionType(approval.action_type),
            RecipientClass(approval.recipient_class or RecipientClass.OTHER),
            AutonomyLevel.ASK_IF_UNSURE,
        )
        if violation is not None:
            raise BadRequestError(copy.APPROVAL_ERRORS["allow_similar_never"])

    async def _check_allow_similar_gate(self, approval: Approval) -> None:
        """ "Allow similar" raises an always_ask policy to ask_if_unsure: only where the pair's
        autonomy gate is met on this workspace's evidence (ADR 0210 §5.1), else 409."""
        cls = RecipientClass(approval.recipient_class or RecipientClass.OTHER)
        policy = await self._r.policies.get_exact(
            approval.automation, approval.action_type, cls.value
        )
        current = AutonomyLevel(policy.level) if policy else AutonomyLevel.ALWAYS_ASK
        if LEVEL_LADDER.index(current) >= LEVEL_LADDER.index(AutonomyLevel.ASK_IF_UNSURE):
            return  # nothing is raised: allow similar only widens the party scope
        await require_gate(
            self._gate_evidence,
            AutomationKey(approval.automation),
            ActionType(approval.action_type),
            cls,
            AutonomyLevel.ASK_IF_UNSURE,
            current_level=current,
            max_auto_per_day=policy.max_auto_per_day if policy else None,
        )

    async def _check_attachments(self, final: Mapping[str, Any], actor: CurrentUser) -> None:
        """A person sends only documents they may read, as in the composer (ADR 0096, 0108):
        record access and, for supplier-cost documents, cost visibility (403 `costs_hidden`)."""
        ids = final.get("attachments") or []
        if not ids:
            return
        access = SubjectAccess(
            actor.permissions, SubjectRepository(self._r.session), policy=actor.policy
        )
        for raw in ids:
            await access.require(SubjectType.DOCUMENT, uuid.UUID(str(raw)))
        # On the edited payload, before any write: an approver can't send (or add in an edit)
        # an invoice that lacks its e-invoice reference (#496, ADR 0453).
        await self._send_gate().require_documents([uuid.UUID(str(raw)) for raw in ids])

    def _send_gate(self) -> EInvoiceSendGate:
        return EInvoiceSendGate(self._r.session)

    async def _carries_gated_invoice(self, payload: Mapping[str, Any]) -> bool:
        raw = payload.get("attachments") or []
        if not isinstance(raw, list) or not raw:
            return False
        ids: list[uuid.UUID] = []
        for value in raw:
            try:
                ids.append(uuid.UUID(str(value)))
            except ValueError:
                continue
        return await self._send_gate().documents_problem(ids) is not None

    def _apply_edits(
        self, approval: Approval, request: ApproveRequest
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        before = dict(approval.payload)
        if request.edits is None:
            return before, {}
        fields = request.edits.model_fields_set
        allowed = action_spec(ActionType(approval.action_type)).editable_fields
        not_allowed = sorted(fields - allowed)
        if not_allowed:
            raise BadRequestError(
                copy.APPROVAL_ERRORS["edit_not_allowed"].format(fields=", ".join(not_allowed))
            )
        edits = request.edits.model_dump(mode="json", include=fields)
        if "body" in edits and edits["body"] is None:
            raise BadRequestError(copy.APPROVAL_ERRORS["edit_not_allowed"].format(fields="body"))
        after = {**before, **edits}
        return after, edit_diff(before, after)

    async def _feedback(
        self,
        approval: Approval,
        kind: FeedbackKind,
        actor: CurrentUser,
        *,
        diff: dict[str, Any] | None = None,
        reason: str | None = None,
    ) -> None:
        await self._r.feedback.add(
            Feedback(
                tenant_id=self._ctx.tenant_id,
                subject_type=SUBJECT,
                subject_id=approval.id,
                kind=kind.value,
                diff=diff,
                reason=reason,
                user_id=actor.user_id,
                automation=approval.automation,
                action_type=approval.action_type,
                ai_run_id=approval.ai_run_id,
            )
        )

    async def _learn(self, approval: Approval, kind: FeedbackKind, at: datetime) -> AutonomyPolicy:
        """Update the earned-autonomy stats of this exact (automation, action, class)."""
        policy = await self._r.policies.get_or_create_locked(
            tenant_id=self._ctx.tenant_id,
            automation=approval.automation,
            action_type=approval.action_type,
            recipient_class=approval.recipient_class or RecipientClass.OTHER.value,
            actor_id=self._ctx.actor_id,
        )
        stats = record_decision(_stats(policy), kind, at)
        policy.consecutive_approved_as_is = stats.consecutive_approved_as_is
        policy.approved_as_is_total = stats.approved_as_is_total
        policy.edited_total = stats.edited_total
        policy.rejected_total = stats.rejected_total
        policy.last_rejection_at = stats.last_rejection_at
        policy.last_decision_at = stats.last_decision_at
        await self._r.policies.flush()
        return policy

    async def _allow_similar(self, approval: Approval, policy: AutonomyPolicy) -> None:
        """ "Allow similar from now on": at least ask_if_unsure, scoped to this party when the
        policy wasn't automatic yet. A person asked for it; nothing is ever raised on its own."""
        before = {"level": policy.level, "conditions": dict(policy.conditions)}
        current = AutonomyLevel(policy.level)
        conditions = dict(policy.conditions)
        party = str(approval.recipient_party_id) if approval.recipient_party_id else None
        if current is AutonomyLevel.ALWAYS_ASK:
            conditions = {"party_ids": [party]} if party else {}
        elif party and isinstance(conditions.get("party_ids"), list):
            conditions["party_ids"] = sorted({*conditions["party_ids"], party})
        target = max(current, AutonomyLevel.ASK_IF_UNSURE, key=LEVEL_LADDER.index)
        gate = gate_for(ActionType(policy.action_type), RecipientClass(policy.recipient_class))
        if policy.max_auto_per_day is None and gate is not None:
            # The gate's daily cap, as a raise through PUT /automations/{key}/policy sets it.
            policy.max_auto_per_day = gate.cap_per_day
        policy.level = target.value
        policy.conditions = conditions
        policy.version += 1
        policy.updated_by = self._ctx.actor_id
        await self._r.policies.flush()
        after = {"level": policy.level, "conditions": conditions}
        await self._r.audit.record(
            self._ctx,
            action=AuditAction.UPDATE,
            subject_type=POLICY_SUBJECT,
            subject_id=policy.id,
            summary=f"Allowed similar: {copy.ACTION_LABELS[policy.action_type]}",
            changes={
                k: {"from": before[k], "to": after[k]} for k in after if before[k] != after[k]
            },
        )
        await self._r.events.append(
            self._ctx,
            type="autonomy_policy.updated",
            subject_type=POLICY_SUBJECT,
            subject_id=policy.id,
            payload={
                "automation": policy.automation,
                "action_type": policy.action_type,
                "recipient_class": policy.recipient_class,
                "level": policy.level,
                "line": copy.ACTIVITY["policy_updated"].format(
                    automation=copy.AUTOMATION_NAMES[policy.automation],
                    level=copy.LEVEL_LABELS[policy.level],
                    action=copy.ACTION_LABELS[policy.action_type].lower(),
                ),
            },
        )

    async def _record(
        self,
        approval: Approval,
        action: AuditAction,
        event_type: str,
        line_key: str,
        *,
        changes: dict[str, Any] | None = None,
    ) -> None:
        line = copy.ACTIVITY[line_key].format(summary=approval.summary)
        if action in (AuditAction.APPROVE, AuditAction.REJECT) and approval.decided_at:
            # created_at is a server default: never lazy-load it here (async session).
            proposed = approval.__dict__.get("created_at") or approval.decided_at
            metrics.record_approval_latency(
                (approval.decided_at - proposed).total_seconds(),
                action_type=approval.action_type,
                outcome=approval.status,
            )
        await self._r.audit.record(
            self._ctx,
            action=action,
            subject_type=SUBJECT,
            subject_id=approval.id,
            summary=line[:500],
            changes=changes,
            ai_run_id=approval.ai_run_id,
        )
        await self._r.events.append(
            self._ctx,
            type=event_type,
            subject_type=SUBJECT,
            subject_id=approval.id,
            payload={
                "automation": approval.automation,
                "action_type": approval.action_type,
                "status": approval.status,
                "summary": approval.summary,
                "route_reason": approval.route_reason,
                "outbox_item_id": str(approval.outbox_item_id) if approval.outbox_item_id else None,
                "line": line,
            },
        )

    # ================================================================ helpers: recipients

    async def _resolve(
        self,
        *,
        party_id: uuid.UUID | None,
        contact_ids: Sequence[uuid.UUID],
        channel: str | None,
        action_type: ActionType,
        sends_message: bool,
        error: type[BadRequestError] | type[ConflictError],
    ) -> ResolvedRecipient:
        """Recipients come from master data only (CLAUDE.md rule 3)."""
        tenant = await self._r.tenants.get(self._ctx.tenant_id)
        tenant_tz = tenant.timezone if tenant is not None else "UTC"
        party: Party | None = None
        if party_id is not None:
            party = await self._r.parties.get_live(party_id)
            if party is None or not party.is_active:
                raise error(copy.APPROVAL_ERRORS["recipient_gone"])
        contacts: builtins.list[Contact] = []
        addresses: builtins.list[str] = []
        if sends_message:
            # ProposalCreate guarantees both for messages.
            assert party is not None
            assert channel is not None
            for contact_id in contact_ids:
                contact = await self._r.contacts.get_for_party(party.id, contact_id)
                if contact is None:
                    raise error(copy.APPROVAL_ERRORS["recipient_gone"])
                address = contact_address(contact, channel)
                if not address:
                    raise error(
                        copy.APPROVAL_ERRORS["recipient_no_address"].format(
                            name=contact.name, channel=channel
                        )
                    )
                contacts.append(contact)
                addresses.append(address)
        if action_type is ActionType.GOVERNMENT_FILING:
            recipient_class = RecipientClass.GOVERNMENT
        elif action_type is ActionType.SAVE_TO_DRIVE:  # --- #332 drives: our own drive (ADR 0418)
            recipient_class = RecipientClass.OWN_STORAGE
        elif party is not None:
            recipient_class = classify_recipient(party.roles)
        else:
            recipient_class = RecipientClass.OTHER
        first_contact = False
        if sends_message:
            already = await self._r.outbox.contacts_already_sent_to([c.id for c in contacts])
            first_contact = any(c.id not in already for c in contacts)
        return ResolvedRecipient(
            party=party,
            contacts=tuple(contacts),
            addresses=tuple(addresses),
            recipient_class=recipient_class,
            first_contact=first_contact,
            time_zone=recipient_time_zone(party.country if party else None, tenant_tz),
            allowed_link_domains=link_domains(party, self._settings.app_link_domains),
        )

    async def _scan(
        self, payload: dict[str, Any], recipient: ResolvedRecipient, excerpts: Sequence[str]
    ) -> ScanResult:
        party_id = recipient.party.id if recipient.party else None
        return scan_outbound(
            message_text(payload),
            ScanContext(
                recipient_party_id=party_id,
                recipient_is_bank=recipient.recipient_class is RecipientClass.BANK,
                allowed_link_domains=recipient.allowed_link_domains,
                price_facts=await self._prices.price_facts(party_id),
                inbound_excerpts=excerpts,
            ),
        )

    @staticmethod
    def _excerpts(excerpts: Sequence[str]) -> builtins.list[str]:
        kept: builtins.list[str] = []
        budget = MAX_EXCERPT_CHARS
        for excerpt in excerpts:
            if budget <= 0:
                break
            kept.append(excerpt[:budget])
            budget -= len(kept[-1])
        return kept

    async def _enqueue(
        self,
        approval: Approval,
        final: dict[str, Any],
        recipient: ResolvedRecipient,
        *,
        not_before: datetime | None,
        automatic: bool,
    ) -> uuid.UUID:
        spec = action_spec(ActionType(approval.action_type))
        payload: dict[str, Any] = {
            "approval_id": str(approval.id),
            "automation": approval.automation,
            "action_type": approval.action_type,
            "summary": approval.summary,
            "automatic": automatic,
        }
        if spec.sends_message:
            payload.update(
                {
                    "channel": approval.channel,
                    "recipient": {
                        "party_id": str(approval.recipient_party_id),
                        "contact_ids": [str(c.id) for c in recipient.contacts],
                        "addresses": list(recipient.addresses),
                    },
                    "message": {
                        "subject": final.get("subject"),
                        "body": final["body"],
                        "attachments": [str(a) for a in final.get("attachments") or []],
                        **(
                            {"whatsapp_template": final["whatsapp_template"]}
                            if final.get("whatsapp_template")
                            else {}
                        ),
                        **({"in_thread": final["in_thread"]} if final.get("in_thread") else {}),
                    },
                    "time_zone": recipient.time_zone,
                    # Quiet hours hold automatic sends; a person approving chose "now".
                    "respect_quiet_hours": automatic,
                }
            )
        else:
            payload.update(
                {
                    "target_system": approval.target_system,
                    "subject_type": approval.subject_type,
                    "subject_id": str(approval.subject_id) if approval.subject_id else None,
                    "payload": final,
                }
            )
        item = await self._r.outbox.enqueue(
            tenant_id=self._ctx.tenant_id,
            kind=spec.outbox_kind,
            payload=payload,
            idempotency_key=f"approval:{approval.id}",
            now=clock.now(),
            not_before=not_before,
            approval_id=approval.id,
            subject_type=approval.subject_type,
            subject_id=approval.subject_id,
        )
        return item.id

    # ================================================================ helpers: reads

    async def _read(self, approval: Approval) -> ApprovalRead:
        return (await self._read_many([approval]))[0]

    async def _read_many(self, approvals: Sequence[Approval]) -> builtins.list[ApprovalRead]:
        party_ids = {a.recipient_party_id for a in approvals if a.recipient_party_id}
        contact_ids = {c for a in approvals for c in a.recipient_contact_ids}
        parties, contacts = await self._r.approvals.recipient_names(party_ids, contact_ids)
        deliveries = await self._r.outbox.delivery_states(
            {a.outbox_item_id for a in approvals if a.outbox_item_id}
        )
        reviewer = self._reviewer
        limits = membership = None
        if reviewer and any(
            action_spec(ActionType(a.action_type)).affects_money for a in approvals
        ):
            limits = await ApprovalLimitSettingsRepository(self._r.session).current()
            membership = await self._r.memberships.get(reviewer.membership_id)
        result = []
        for approval in approvals:
            row = to_read(approval, parties, contacts)
            if reviewer and action_spec(row.action_type).affects_money:
                try:
                    self._validate_limit(approval, reviewer, limits, membership)
                    row.within_reviewer_limit = True
                except PermissionDeniedError:
                    row.within_reviewer_limit = False
            if approval.outbox_item_id:
                row.outbox_status, row.outbox_not_before = deliveries.get(
                    approval.outbox_item_id, (None, None)
                )
            result.append(self._visible(row))
        return result

    def _visible(self, read: ApprovalRead) -> ApprovalRead:
        if (
            self._policy is None
            or read.action_type not in COST_ACTIONS
            or field_visible(self._policy, FieldClass.COST, SensitiveResource.APPROVAL)
        ):
            return read
        return read.model_copy(update={"money": None})

    # --- #30 autonomy demotion and "report wrong" (ADR 0210 §5.3, ADR 0459)

    async def report_wrong(
        self, outbox_item_id: uuid.UUID, body: ReportWrongCreate, actor: CurrentUser
    ) -> ReportWrongRead:
        """A person reports an item that ran on its own as wrong. The code is stored on its
        approval (the autonomy gate counts it); a critical code lowers the policy it ran under to
        `always_ask`. Status, `reject_reason` and the decision stay as they are."""
        item = await self._r.outbox.get(outbox_item_id)
        if item is None:
            raise NotFoundError(copy.APPROVAL_ERRORS["outbox_not_found"])
        approval = await self._r.approvals.by_outbox_item(item.id)
        if approval is None and item.approval_id is not None and self._ctx.entity_scope is not None:
            # Its approval is about another entity's record (#631): not this member's to report.
            raise NotFoundError(copy.APPROVAL_ERRORS["outbox_not_found"])
        if (
            approval is None
            or approval.autonomy_policy_id is None
            or approval.decided_by is not None
            or approval.status
            not in (ApprovalStatus.APPROVED.value, ApprovalStatus.CANCELLED.value)
        ):
            raise ConflictError(
                copy.APPROVAL_ERRORS["not_automatic"], details={"code": "not_automatic"}
            )
        if approval.reject_reason_code is not None:
            raise ConflictError(
                copy.APPROVAL_ERRORS["already_reported"], details={"code": "already_reported"}
            )
        code = body.reason_code
        critical = code in CRITICAL_REASON_CODES
        approval.reject_reason_code = code.value
        approval.version += 1
        await self._r.approvals.flush()
        # The undo (if any) already counted one reject in the stats: no `_learn` here.
        await self._feedback(
            approval, FeedbackKind.THUMBS_DOWN, actor, reason=body.note or code.value
        )
        line = copy.ACTIVITY["approval_reported_wrong"].format(summary=approval.summary)
        await self._r.audit.record(
            self._ctx,
            action=AuditAction.UPDATE,
            subject_type=SUBJECT,
            subject_id=approval.id,
            summary=line[:500],
            changes={"reject_reason_code": {"from": None, "to": code.value}},
            ai_run_id=approval.ai_run_id,
        )
        await self._r.events.append(
            self._ctx,
            type="approval.reported_wrong",
            subject_type=SUBJECT,
            subject_id=approval.id,
            payload={
                "automation": approval.automation,
                "action_type": approval.action_type,
                "status": approval.status,
                "summary": approval.summary,
                "route_reason": approval.route_reason,
                "outbox_item_id": str(item.id),
                "line": line,
                "reason_code": code.value,
                "critical": critical,
                **({"note": body.note} if body.note else {}),
            },
        )
        demoted = False
        if critical:
            demoted = await AutonomyDemotion(self._ctx, self._r).demote(
                approval.autonomy_policy_id,
                reason=DemotionReason.CRITICAL_ERROR,
                reason_code=code,
                approval_id=approval.id,
            )
        return ReportWrongRead(
            outbox_item_id=item.id,
            approval_id=approval.id,
            reason_code=code,
            demoted=demoted,
            policy_id=approval.autonomy_policy_id,
        )

    async def _demote_on_critical_reject(self, approval: Approval) -> None:
        """A person rejected with a critical code: lower the exact policy (no-op at always_ask)."""
        code = approval.reject_reason_code
        if code is None or RejectReasonCode(code) not in CRITICAL_REASON_CODES:
            return
        if approval.recipient_class is None:
            return
        policy = await self._r.policies.get_exact(
            approval.automation, approval.action_type, approval.recipient_class
        )
        if policy is None:
            return
        await AutonomyDemotion(self._ctx, self._r).demote(
            policy.id,
            reason=DemotionReason.CRITICAL_ERROR,
            reason_code=RejectReasonCode(code),
            approval_id=approval.id,
        )

    async def _demote_if_scan_blocked(
        self,
        data: ProposalCreate,
        policy: AutonomyPolicy | None,
        routing_flags: Sequence[str],
        scan: ScanResult,
        recipient: ResolvedRecipient,
        approval_id: uuid.UUID,
    ) -> None:
        """The scanner blocked a message: if the same proposal without the scan's own flags would
        have run on its own (a policy allowing it, and this month's allowance not paused), the
        policy is lowered (`scan_blocked`). Routing is unchanged. Never in shadow mode, which
        returns before any approval is written."""
        if policy is None or policy.level == AutonomyLevel.ALWAYS_ASK.value:
            return
        scan_added = (set(scan.codes) | {RiskFlag.SCAN_BLOCKED.value}) - {
            str(f) for f in data.risk_flags
        }
        without_scan = [f for f in routing_flags if f not in scan_added]
        counterfactual = decide_route(
            ActionView(
                automation=data.automation,
                action_type=data.action_type,
                channel=data.channel.value if data.channel else None,
                party_id=data.recipient_party_id,
                money_amount=data.money.amount if data.money else None,
                money_currency=data.money.currency if data.money else None,
                trigger_provenance=data.trigger_provenance,
                content_provenance=data.content_provenance,
            ),
            _policy_view(policy),
            data.confidence,
            without_scan,
            RecipientView(recipient.recipient_class, recipient.first_contact),
        )
        if not counterfactual.automatic or await self._automatic_paused():
            # It would have waited for a person anyway (a paused allowance included).
            return
        await AutonomyDemotion(self._ctx, self._r).demote(
            policy.id,
            reason=DemotionReason.SCAN_BLOCKED,
            reason_code=None,
            approval_id=approval_id,
        )

    # --- end #30


def _policy_view(policy: AutonomyPolicy | None) -> PolicyView | None:
    if policy is None:
        return None
    return PolicyView(
        automation=AutomationKey(policy.automation),
        action_type=ActionType(policy.action_type),
        recipient_class=RecipientClass(policy.recipient_class),
        level=AutonomyLevel(policy.level),
        confidence_threshold=policy.confidence_threshold,
        conditions=dict(policy.conditions),
    )


def _stats(policy: AutonomyPolicy) -> EarnedStats:
    return EarnedStats(
        consecutive_approved_as_is=policy.consecutive_approved_as_is,
        approved_as_is_total=policy.approved_as_is_total,
        edited_total=policy.edited_total,
        rejected_total=policy.rejected_total,
        last_rejection_at=policy.last_rejection_at,
        last_decision_at=policy.last_decision_at,
    )


def _findings_json(scan: ScanResult) -> builtins.list[dict[str, Any]]:
    return [{"code": f.code.value, "excerpt": f.excerpt} for f in scan.findings]


# Approvals whose amount is what we pay: a freight quote's landed cost, money paid out.
COST_ACTIONS: frozenset[ActionType] = frozenset(
    {ActionType.SELECT_FREIGHT_QUOTE, ActionType.MOVE_MONEY}
)


def to_read(
    approval: Approval, parties: dict[uuid.UUID, str], contacts: dict[uuid.UUID, str]
) -> ApprovalRead:
    action = ActionType(approval.action_type)
    manual = approval.automation == MANUAL_AUTOMATION
    recipient_class = RecipientClass(approval.recipient_class) if approval.recipient_class else None
    effective = (
        effective_recipient_class(recipient_class, approval.first_contact)
        if recipient_class
        else None
    )
    money = (
        MoneyRead(amount=approval.money_amount, currency=approval.money_currency)
        if approval.money_amount is not None and approval.money_currency is not None
        else None
    )
    return ApprovalRead(
        id=approval.id,
        automation=None if manual else AutomationKey(approval.automation),
        automation_name=copy.MESSAGES["sent_by_person"]
        if manual
        else copy.AUTOMATION_NAMES[approval.automation],
        sent_by_person=manual,
        action_type=action,
        action_label=copy.ACTION_LABELS[action.value],
        summary=approval.summary,
        subject_type=approval.subject_type,
        subject_id=approval.subject_id,
        channel=Channel(approval.channel) if approval.channel else None,
        recipient=RecipientRead(
            party_id=approval.recipient_party_id,
            party_name=parties.get(approval.recipient_party_id)
            if approval.recipient_party_id
            else None,
            contacts=[
                ContactRef(id=c, name=contacts.get(c)) for c in approval.recipient_contact_ids
            ],
            recipient_class=recipient_class,
            effective_class=effective,
            class_label=copy.RECIPIENT_CLASS_LABELS[effective.value] if effective else None,
            first_contact=approval.first_contact,
        ),
        target_system=approval.target_system,
        payload=approval.payload,
        reasoning=approval.reasoning,
        confidence=approval.confidence,
        risk_flags=list(approval.risk_flags),
        risk_labels=[
            PAYEE_RISK_LABELS.get(f, copy.SCAN_FINDING_LABELS.get(f, f))
            for f in approval.risk_flags
        ],
        scan_findings=[
            FindingRead(
                code=f["code"],
                label=copy.SCAN_FINDING_LABELS.get(f["code"], f["code"]),
                excerpt=f["excerpt"],
            )
            for f in approval.scan_findings
        ],
        money=money,
        expires_at=approval.expires_at,
        route=ApprovalRoute(approval.route),
        route_reason=RouteReason(approval.route_reason),
        route_reason_label=copy.ROUTE_REASON_LABELS[approval.route_reason],
        status=ApprovalStatus(approval.status),
        status_label=copy.APPROVAL_STATUS_LABELS[approval.status],
        decided_by=approval.decided_by,
        decided_at=approval.decided_at,
        decided_by_policy=approval.autonomy_policy_id is not None,
        final_payload=approval.final_payload,
        edit_diff=approval.edit_diff,
        reject_reason=approval.reject_reason,
        ai_run_id=approval.ai_run_id,
        outbox_item_id=approval.outbox_item_id,
        never_automatic=action_spec(action).never_automatic,
        desk_case_id=approval.desk_case_id,
        desk_turn_id=approval.desk_turn_id,
        trigger_provenance=(
            Provenance(approval.trigger_provenance) if approval.trigger_provenance else None
        ),
        content_provenance=(
            ContentProvenance(approval.content_provenance) if approval.content_provenance else None
        ),
        reject_reason_code=(
            RejectReasonCode(approval.reject_reason_code) if approval.reject_reason_code else None
        ),
        decided_via=approval.decided_via,
        created_at=approval.created_at,
        version=approval.version,
    )


def _value(v: Provenance | ContentProvenance | None) -> str | None:
    return v.value if v is not None else None


# --- #30 autonomy demotion (ADR 0459)
from app.core.approval_constants import CRITICAL_REASON_CODES, DemotionReason  # noqa: E402
from app.schemas.outbox import ReportWrongCreate, ReportWrongRead  # noqa: E402
from app.services.autonomy_demotion import AutonomyDemotion  # noqa: E402
