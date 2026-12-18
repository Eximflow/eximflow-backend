"""Approvals, autonomy policies and feedback data access (tenant-scoped, RLS)."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Collection
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import ColumnElement, Select, and_, case, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.approval_constants import (
    ACTIONS,
    CRITICAL_REASON_CODES,
    MANUAL_AUTOMATION,
    ApprovalRoute,
    ApprovalStatus,
    ApprovalTab,
    AutonomyLevel,
)
from app.core.claim_constants import CLOSED_CLAIM_STATUSES, ClaimDirection
from app.core.compose_constants import FollowUpKind
from app.core.constants import CASE_ACTIVE_STATUSES
from app.core.ids import new_id
from app.core.intake_constants import PENDING_COMMITMENTS
from app.core.tenancy import TenantContext
from app.db.session import SessionFactory, tenant_session
from app.models.approval import Approval, AutonomyPolicy, Feedback
from app.models.case import Case, CaseLink
from app.models.claim import Claim
from app.models.desk import DeskCase
from app.models.follow_up import FollowUp
from app.models.intake import Commitment
from app.models.message import MessageThread
from app.models.party import Contact, Party
from app.models.payments import Invoice
from app.models.shadow import ShadowMatch
from app.repositories.activity import AuditRepository, EventRepository
from app.repositories.base import BaseRepository
from app.repositories.identity import TenantRepository
from app.repositories.membership import MembershipRepository
from app.repositories.party import ContactRepository, PartyRepository
from app.repositories.reliability import OutboxRepository, TimerRepository

DECISION_ACTIONS = sorted(t.value for t, spec in ACTIONS.items() if spec.is_decision)
DEADLINE_RISK_WINDOW = timedelta(hours=24)


def _tab_filter(tab: ApprovalTab, now: datetime) -> ColumnElement[bool] | None:
    match tab:
        case ApprovalTab.DEADLINE_RISK:
            return and_(
                Approval.expires_at.is_not(None),
                Approval.expires_at <= now + DEADLINE_RISK_WINDOW,
            )
        case ApprovalTab.MONEY:
            return Approval.money_amount.is_not(None)
        case ApprovalTab.DECISIONS:
            return Approval.action_type.in_(DECISION_ACTIONS)
        case _:
            return None


@dataclass(frozen=True)
class AutomationCounts:
    automation: str
    today: int
    pending: int
    decided: int
    approved_as_is: int
    edited: int
    rejected: int
    automatic: int


class ApprovalRepository(BaseRepository[Approval]):
    model = Approval

    async def _collection_disputed(self, invoice: Invoice) -> bool:
        claim_target = Claim.invoice_id == invoice.id
        case_target = and_(CaseLink.subject_type == "invoice", CaseLink.subject_id == invoice.id)
        if invoice.shipment_id is not None:
            claim_target = claim_target | (Claim.shipment_id == invoice.shipment_id)
            case_target = case_target | and_(
                CaseLink.subject_type == "shipment", CaseLink.subject_id == invoice.shipment_id
            )
        claim = select(Claim.id).where(
            claim_target,
            Claim.direction == ClaimDirection.RECEIVED.value,
            Claim.archived_at.is_(None),
            Claim.status.not_in([s.value for s in CLOSED_CLAIM_STATUSES]),
        )
        complaint = (
            select(Case.id)
            .join(CaseLink, CaseLink.case_id == Case.id)
            .where(
                case_target,
                Case.party_id == invoice.customer_id,
                Case.archived_at.is_(None),
                Case.status.in_(CASE_ACTIVE_STATUSES),
            )
        )
        return bool(await self.db.scalar(select(claim.exists() | complaint.exists())))

    async def _bank_advice_current(
        self, invoice: Invoice, approval: Approval, payment_id: uuid.UUID
    ) -> bool:
        from app.core.constants import PartyRole, TradeDirection
        from app.core.payment_constants import RealisationStatus
        from app.models.company import CompanyBankAccount
        from app.models.payments import PaymentReceived, RealisationRecord
        from app.packs.registry import get_pack
        from app.repositories.export_proceeds import ExportProceedsRepository
        from app.repositories.identity import TenantRepository
        from app.services.export_proceeds_rules import irm_rule_applies

        tenant = await TenantRepository(self.db).get(approval.tenant_id)
        if tenant is None or invoice.trade_direction != TradeDirection.EXPORT.value:
            return False
        pack = get_pack(tenant.country)
        scheme = pack.realisation_for(TradeDirection.EXPORT)
        if scheme is None or not irm_rule_applies(scheme, pack.remittance is not None):
            return False
        payment = await self.db.get(PaymentReceived, payment_id)
        if payment is None or payment.bank_account_id is None:
            return False
        account = await self.db.get(CompanyBankAccount, payment.bank_account_id)
        if account is None or account.bank_party_id != approval.recipient_party_id:
            return False
        bank = await self.db.get(Party, account.bank_party_id) if account.bank_party_id else None
        if not bank or not bank.is_active or PartyRole.BANK.value not in (bank.roles or []):
            return False
        stmt = select(RealisationRecord).where(
            RealisationRecord.invoice_id == invoice.id,
            RealisationRecord.payment_id == payment_id,
            RealisationRecord.status == RealisationStatus.OPEN.value,
            RealisationRecord.current_stage == scheme.stages[0].code,
        )
        records = (await self.db.scalars(stmt)).all()
        declarations = sorted(
            {r.customs_declaration_id for r in records if r.customs_declaration_id}
        )
        mapped = await ExportProceedsRepository(self.db).allocations([invoice.id], declarations)
        if any(a.invoice_id == invoice.id for a in mapped):
            return False
        covered = {a.customs_declaration_id for a in mapped}
        pending = [r for r in records if r.customs_declaration_id not in covered]
        return (
            bool(pending)
            and all(r.currency == approval.money_currency for r in pending)
            and (sum(r.amount for r in pending) == approval.money_amount)
        )

    async def message_block_reason(self, approval: Approval) -> str | None:
        if (
            approval.automation == "sales_desk"
            and approval.action_type == "send_document"
            and approval.subject_type == "quotation"
        ):
            from app.core import clock
            from app.core.order_constants import QuotationStatus
            from app.models.orders import Quotation
            from app.repositories.compose import GeneratedDocumentRepository

            quote = (
                await self.db.get(Quotation, approval.subject_id) if approval.subject_id else None
            )
            if (
                quote is None
                or quote.status != QuotationStatus.DRAFT.value
                or quote.archived_at is not None
                or quote.customer_id != approval.recipient_party_id
                or quote.valid_until is None
                or quote.valid_until < clock.now().date()
                or quote.total_amount != approval.money_amount
                or quote.currency != approval.money_currency
            ):
                return "quotation_changed"
            docs, _ = await GeneratedDocumentRepository(self.db).search(
                shipment_id=None,
                sales_order_id=None,
                document_type_code="QUOTATION",
                quotation_id=quote.id,
                cursor=None,
                limit=1,
            )
            if (
                not docs
                or docs[0].out_of_date
                or docs[0].created_at < quote.updated_at
                or approval.payload.get("attachments") != [str(docs[0].document_id)]
            ):
                return "quotation_changed"
        if (
            approval.automation == "sales_desk"
            and approval.action_type == "send_reminder"
            and approval.subject_type == "quotation"
        ):
            from app.core import clock
            from app.core.order_constants import QuotationStatus
            from app.models.orders import Quotation
            from app.models.sales import QuotationResponse

            # Recording a line response need not change the quotation status.
            answered = (
                select(QuotationResponse.id)
                .where(QuotationResponse.quotation_id == Quotation.id)
                .exists()
            )
            eligible = select(Quotation.id).where(
                Quotation.id == approval.subject_id,
                Quotation.customer_id == approval.recipient_party_id,
                Quotation.status == QuotationStatus.SENT.value,
                Quotation.archived_at.is_(None),
                Quotation.valid_until >= clock.now().date(),
                ~answered,
            )
            if await self.db.scalar(eligible) is None:
                return "quotation_closed"
        if approval.automation == "collections_desk" and approval.subject_type == "invoice":
            invoice = (
                await self.db.get(Invoice, approval.subject_id) if approval.subject_id else None
            )
            if invoice is None:
                return "collection_changed"
            # The desk candidate key identifies the payment even for older proposals.
            _, marker, suffix = (approval.dedupe_key or "").partition("bank_advice_missing:")
            if marker:
                try:
                    payment_id = uuid.UUID(suffix.split(":", 1)[0])
                except ValueError:
                    return "bank_advice_changed"
                if not await self._bank_advice_current(invoice, approval, payment_id):
                    return "bank_advice_changed"
                return None
            # Bank maturity and realisation enquiries can still be due after buyer settlement.
            buyer = approval.recipient_party_id == invoice.customer_id
            if approval.action_type == "send_payment_reminder" or buyer:
                if (
                    not buyer
                    or invoice.status not in ("open", "partially_paid")
                    or invoice.outstanding_amount != approval.money_amount
                    or invoice.currency != approval.money_currency
                ):
                    return "collection_changed"
                if await self._collection_disputed(invoice):
                    return "collection_disputed"
        if approval.subject_type == "follow_up":
            follow = (
                await self.db.get(FollowUp, approval.subject_id) if approval.subject_id else None
            )
            if follow is None:
                return "commitment_closed"
            if follow.kind != FollowUpKind.COMMITMENT:
                return None
            stmt = (
                select(Commitment.status, MessageThread.held)
                .join(MessageThread, MessageThread.id == Commitment.thread_id)
                .where(Commitment.id == follow.subject_id)
            )
            row = (await self.db.execute(stmt)).one_or_none()
            if row is None or row.status not in PENDING_COMMITMENTS:
                return "commitment_closed"
            return "thread_held" if row.held else None
        return "thread_held" if await self.thread_blocked(approval) else None

    async def thread_blocked(self, approval: Approval) -> bool:
        """A hold stops automation. People may verify with a known contact (ADR 0097)."""
        if approval.subject_type != "message_thread":
            return False
        if approval.subject_id is None:
            return True
        stmt = select(MessageThread.held).where(MessageThread.id == approval.subject_id)
        held = await self.db.scalar(stmt)
        if held is None:
            return True
        manual = (
            approval.automation == MANUAL_AUTOMATION
            and approval.route == ApprovalRoute.SENT_BY_PERSON.value
            and approval.decided_by is not None
        )
        return bool(held) and not manual

    async def by_dedupe_key(self, key: str) -> Approval | None:
        # Whatever the caller's entity scope (#631): the key is unique per workspace, so a
        # restricted proposer must find another entity's approval instead of inserting again.
        stmt = (
            select(Approval).where(Approval.dedupe_key == key).execution_options(entity_scope=False)
        )
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def get_locked(self, approval_id: uuid.UUID) -> Approval | None:
        # populate_existing (#1081): if this session already holds the approval, the row read
        # after waiting for the lock must replace its stale fields (a second concurrent decision
        # would otherwise still see `pending` and decide again).
        stmt = (
            select(Approval)
            .where(Approval.id == approval_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def pending_for_subject(self, subject_type: str, subject_id: uuid.UUID) -> list[Approval]:
        stmt = (
            select(Approval)
            .where(
                Approval.subject_type == subject_type,
                Approval.subject_id == subject_id,
                Approval.status == "pending",
            )
            .with_for_update()
            # Closing them when the record changes is a system effect (#631); populate_existing
            # so rows this session already holds are re-read under the lock (#1081).
            .execution_options(entity_scope=False, populate_existing=True)
        )
        return list((await self.db.execute(stmt)).scalars())

    async def desk_case_entity(self, desk_case_id: uuid.UUID) -> uuid.UUID | None:
        """The entity of a desk case, whatever the caller's entity scope (#631)."""
        stmt = (
            select(DeskCase.entity_id)
            .where(DeskCase.id == desk_case_id)
            .execution_options(entity_scope=False)
        )
        found: uuid.UUID | None = (await self.db.execute(stmt)).scalar_one_or_none()
        return found

    async def by_outbox_item(self, outbox_item_id: uuid.UUID) -> Approval | None:
        stmt = (
            select(Approval)
            .where(Approval.outbox_item_id == outbox_item_id)
            .with_for_update()
            .execution_options(populate_existing=True)  # fresh under the lock (#1081)
        )
        return (await self.db.execute(stmt)).scalar_one_or_none()

    def _filtered(
        self, *, status: str | None, automation: str | None, tab: ApprovalTab, now: datetime
    ) -> Select[Approval]:
        stmt = select(Approval)
        if status:
            stmt = stmt.where(Approval.status == status)
        if automation:
            stmt = stmt.where(Approval.automation == automation)
        condition = _tab_filter(tab, now)
        if condition is not None:
            stmt = stmt.where(condition)
        return stmt

    async def search(
        self,
        *,
        status: str | None,
        automation: str | None,
        tab: ApprovalTab,
        now: datetime,
        cursor: str | None,
        limit: int | None,
    ) -> tuple[list[Approval], str | None]:
        stmt = self._filtered(status=status, automation=automation, tab=tab, now=now)
        return await self.page(
            stmt,
            sort=[Approval.created_at, Approval.id],
            cursor=cursor,
            limit=limit,
            descending=True,
        )

    async def tab_counts(
        self, *, status: str | None, automation: str | None, now: datetime
    ) -> dict[ApprovalTab, int]:
        base = self._filtered(status=status, automation=automation, tab=ApprovalTab.ALL, now=now)
        columns = [func.count(Approval.id)]
        for tab in (ApprovalTab.DEADLINE_RISK, ApprovalTab.MONEY, ApprovalTab.DECISIONS):
            condition = _tab_filter(tab, now)
            assert condition is not None
            columns.append(func.count(case((condition, 1))))
        row = (await self.db.execute(base.with_only_columns(*columns))).one()
        return {
            ApprovalTab.ALL: int(row[0]),
            ApprovalTab.DEADLINE_RISK: int(row[1]),
            ApprovalTab.MONEY: int(row[2]),
            ApprovalTab.DECISIONS: int(row[3]),
        }

    async def automation_counts(
        self, *, today_from: datetime, window_from: datetime
    ) -> dict[str, AutomationCounts]:
        """Per automation: proposals today, pending now, and human decisions in the window."""
        human = Approval.decided_by.is_not(None)
        in_window = Approval.decided_at >= window_from

        def count_where(*conditions: ColumnElement[bool]) -> ColumnElement[int]:
            return func.count(case((and_(*conditions), 1)))

        stmt = select(
            Approval.automation,
            count_where(Approval.created_at >= today_from),
            count_where(Approval.status == ApprovalStatus.PENDING.value),
            count_where(human, in_window),
            count_where(human, in_window, Approval.status == ApprovalStatus.APPROVED.value),
            count_where(
                human, in_window, Approval.status == ApprovalStatus.EDITED_AND_APPROVED.value
            ),
            count_where(human, in_window, Approval.status == ApprovalStatus.REJECTED.value),
            count_where(
                Approval.autonomy_policy_id.is_not(None), Approval.created_at >= window_from
            ),
        ).group_by(Approval.automation)
        # Workspace-wide accuracy and volume per automation (#631 Decision 5).
        stmt = stmt.execution_options(entity_scope=False)
        out: dict[str, AutomationCounts] = {}
        for row in (await self.db.execute(stmt)).all():
            out[row[0]] = AutomationCounts(row[0], *(int(v) for v in row[1:]))
        return out

    async def recipient_names(
        self, party_ids: set[uuid.UUID], contact_ids: set[uuid.UUID]
    ) -> tuple[dict[uuid.UUID, str], dict[uuid.UUID, str]]:
        """Display names for approval recipients (soft-deleted ones included: history)."""
        parties: dict[uuid.UUID, str] = {}
        contacts: dict[uuid.UUID, str] = {}
        if party_ids:
            stmt = select(Party.id, Party.display_name, Party.legal_name).where(
                Party.id.in_(party_ids)
            )
            for pid, display, legal in (await self.db.execute(stmt)).all():
                parties[pid] = display or legal
        if contact_ids:
            cstmt = select(Contact.id, Contact.name).where(Contact.id.in_(contact_ids))
            for cid, name in (await self.db.execute(cstmt)).all():
                contacts[cid] = name
        return parties, contacts


class AutonomyPolicyRepository(BaseRepository[AutonomyPolicy]):
    model = AutonomyPolicy

    async def get_exact(
        self, automation: str, action_type: str, recipient_class: str, *, lock: bool = False
    ) -> AutonomyPolicy | None:
        stmt = select(AutonomyPolicy).where(
            AutonomyPolicy.automation == automation,
            AutonomyPolicy.action_type == action_type,
            AutonomyPolicy.recipient_class == recipient_class,
        )
        if lock:
            stmt = stmt.with_for_update()
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def get_or_create_locked(
        self,
        *,
        tenant_id: uuid.UUID,
        automation: str,
        action_type: str,
        recipient_class: str,
        actor_id: uuid.UUID | None,
    ) -> AutonomyPolicy:
        """The policy row for this exact key, locked; created at always_ask when missing."""
        await self.db.execute(
            insert(AutonomyPolicy)
            .values(
                id=new_id(),
                tenant_id=tenant_id,
                automation=automation,
                action_type=action_type,
                recipient_class=recipient_class,
                level=AutonomyLevel.ALWAYS_ASK.value,
                conditions={},
                consecutive_approved_as_is=0,
                approved_as_is_total=0,
                edited_total=0,
                rejected_total=0,
                version=1,
                created_by=actor_id,
                updated_by=actor_id,
            )
            .on_conflict_do_nothing(
                index_elements=["tenant_id", "automation", "action_type", "recipient_class"]
            )
        )
        policy = await self.get_exact(automation, action_type, recipient_class, lock=True)
        assert policy is not None
        return policy

    async def all(self) -> list[AutonomyPolicy]:
        stmt = select(AutonomyPolicy).order_by(
            AutonomyPolicy.automation,
            AutonomyPolicy.action_type,
            AutonomyPolicy.recipient_class,
        )
        return list((await self.db.execute(stmt)).scalars())


class FeedbackRepository(BaseRepository[Feedback]):
    model = Feedback

    async def for_subject(self, subject_type: str, subject_id: uuid.UUID) -> list[Feedback]:
        stmt = (
            select(Feedback)
            .where(Feedback.subject_type == subject_type, Feedback.subject_id == subject_id)
            .order_by(Feedback.created_at, Feedback.id)
        )
        return list((await self.db.execute(stmt)).scalars())


@dataclass(frozen=True)
class ApprovalRepositories:
    """Everything the approval and outbox services touch, on one tenant session."""

    approvals: ApprovalRepository
    policies: AutonomyPolicyRepository
    feedback: FeedbackRepository
    outbox: OutboxRepository
    timers: TimerRepository
    parties: PartyRepository
    contacts: ContactRepository
    memberships: MembershipRepository
    tenants: TenantRepository
    audit: AuditRepository
    events: EventRepository
    # The tenant session itself, for handlers that need other modules' repositories in the same
    # transaction (outbox action handlers, approval guards).
    session: AsyncSession

    @classmethod
    def on(cls, session: AsyncSession) -> ApprovalRepositories:
        return cls(
            session=session,
            approvals=ApprovalRepository(session),
            policies=AutonomyPolicyRepository(session),
            feedback=FeedbackRepository(session),
            outbox=OutboxRepository(session),
            timers=TimerRepository(session),
            parties=PartyRepository(session),
            contacts=ContactRepository(session),
            memberships=MembershipRepository(session),
            tenants=TenantRepository(session),
            audit=AuditRepository(session),
            events=EventRepository(session),
        )


# ================================================================ autonomy gate evidence (ADR 0213)

# Approvals that were decided, by a person or a policy (an undo cancels an automatic one).
DECIDED_STATUSES = (
    ApprovalStatus.APPROVED.value,
    ApprovalStatus.EDITED_AND_APPROVED.value,
    ApprovalStatus.REJECTED.value,
    ApprovalStatus.CANCELLED.value,
)
# What a person decided on the approvals screen (examples on the readiness screen).
HUMAN_OUTCOMES = (
    ApprovalStatus.APPROVED.value,
    ApprovalStatus.EDITED_AND_APPROVED.value,
    ApprovalStatus.REJECTED.value,
)
# `ApprovalService.undo` marks an undone automatic action this way.
UNDONE_REASON = "undone"
_CRITICAL = sorted(c.value for c in CRITICAL_REASON_CODES)

PairKey = tuple[str, str]


@dataclass(frozen=True)
class ApprovalKeyCounts:
    """One (action type, recipient class) of one automation, from its approvals."""

    # Human decisions since the evidence window began.
    decided: int = 0
    approved_as_is: int = 0
    edited: int = 0
    rejected: int = 0
    # Automatic actions undone in the window.
    undone: int = 0
    # Proposals created since the volume window began.
    volume: int = 0


@dataclass(frozen=True)
class RecentCritical:
    """Among the last `recent` decided items of a pair: how many, how many critical, the last."""

    recent: int = 0
    critical: int = 0
    last_critical_at: datetime | None = None


@dataclass(frozen=True)
class DecisionExample:
    approval_id: uuid.UUID
    at: datetime
    summary: str
    status: str


class AutonomyEvidenceRepository:
    """What the autonomy gates and the readiness screen read (ADR 0210 §5.1, §5.4): grouped by
    (action type, recipient class) in one query each, never one query per pair."""

    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    @staticmethod
    def _pairs(action_type: str | None, recipient_class: str | None) -> list[ColumnElement[bool]]:
        """Filters narrowing a query to one action type and/or recipient class."""
        out: list[ColumnElement[bool]] = []
        if action_type is not None:
            out.append(Approval.action_type == action_type)
        if recipient_class is not None:
            out.append(Approval.recipient_class == recipient_class)
        return out

    async def counts(
        self,
        automation: str,
        *,
        decided_from: datetime,
        volume_from: datetime,
        action_type: str | None = None,
        recipient_class: str | None = None,
    ) -> dict[PairKey, ApprovalKeyCounts]:
        human = and_(Approval.decided_by.is_not(None), Approval.decided_at >= decided_from)

        def count_where(*conditions: ColumnElement[bool]) -> ColumnElement[int]:
            return func.count(case((and_(*conditions), 1)))

        stmt = (
            select(
                Approval.action_type,
                Approval.recipient_class,
                count_where(human),
                count_where(human, Approval.status == ApprovalStatus.APPROVED.value),
                count_where(human, Approval.status == ApprovalStatus.EDITED_AND_APPROVED.value),
                count_where(human, Approval.status == ApprovalStatus.REJECTED.value),
                count_where(
                    Approval.autonomy_policy_id.is_not(None),
                    Approval.status == ApprovalStatus.CANCELLED.value,
                    Approval.reject_reason == UNDONE_REASON,
                    Approval.decided_at >= decided_from,
                ),
                count_where(Approval.created_at >= volume_from),
            )
            .where(
                Approval.automation == automation,
                Approval.recipient_class.is_not(None),
                *self._pairs(action_type, recipient_class),
            )
            .group_by(Approval.action_type, Approval.recipient_class)
            # Policy evidence is workspace-wide (#631 Decision 5).
            .execution_options(entity_scope=False)
        )
        return {
            (row[0], str(row[1])): ApprovalKeyCounts(*(int(v) for v in row[2:]))
            for row in (await self.db.execute(stmt)).all()
        }

    async def rejects_by_reason(
        self,
        automation: str,
        *,
        decided_from: datetime,
        action_type: str | None = None,
        recipient_class: str | None = None,
    ) -> dict[PairKey, dict[str, int]]:
        stmt = (
            select(
                Approval.action_type,
                Approval.recipient_class,
                Approval.reject_reason_code,
                func.count(),
            )
            .where(
                Approval.automation == automation,
                Approval.reject_reason_code.is_not(None),
                Approval.decided_at >= decided_from,
                *self._pairs(action_type, recipient_class),
            )
            .group_by(Approval.action_type, Approval.recipient_class, Approval.reject_reason_code)
            # Policy evidence is workspace-wide (#631 Decision 5).
            .execution_options(entity_scope=False)
        )
        out: dict[PairKey, dict[str, int]] = {}
        for at, rc, code, n in (await self.db.execute(stmt)).all():
            out.setdefault((at, str(rc)), {})[str(code)] = int(n)
        return out

    async def recent_critical(
        self,
        automation: str,
        *,
        recent: int,
        action_type: str | None = None,
        recipient_class: str | None = None,
    ) -> dict[PairKey, RecentCritical]:
        """Critical errors (a critical reason code) among each pair's last `recent` decided
        items, human or automatic."""
        ranked = (
            select(
                Approval.action_type,
                Approval.recipient_class,
                Approval.reject_reason_code,
                Approval.decided_at,
                func.row_number()
                .over(
                    partition_by=(Approval.action_type, Approval.recipient_class),
                    order_by=(Approval.decided_at.desc(), Approval.id.desc()),
                )
                .label("rn"),
            ).where(
                Approval.automation == automation,
                Approval.recipient_class.is_not(None),
                Approval.decided_at.is_not(None),
                Approval.status.in_(DECIDED_STATUSES),
                *self._pairs(action_type, recipient_class),
            )
        ).subquery()
        critical = ranked.c.reject_reason_code.in_(_CRITICAL)
        stmt = (
            select(
                ranked.c.action_type,
                ranked.c.recipient_class,
                func.count(),
                func.count(case((critical, 1))),
                func.max(case((critical, ranked.c.decided_at))),
            )
            .where(ranked.c.rn <= recent)
            .group_by(ranked.c.action_type, ranked.c.recipient_class)
        )
        return {
            (row[0], row[1]): RecentCritical(int(row[2]), int(row[3]), row[4])
            for row in (await self.db.execute(stmt)).all()
        }

    async def shadow_recent_critical(
        self,
        action_types: Collection[str],
        *,
        jobs: Collection[str],
        recent: int,
        verdicts: Collection[str],
        recipient_class: str | None = None,
    ) -> dict[PairKey, RecentCritical]:
        """The same over shadow comparisons (ADR 0212): critical errors among each pair's last
        `recent` graded matches, newest first as `ShadowMatchRepository.recent` orders them."""
        if not action_types or not jobs:
            return {}
        base = select(
            ShadowMatch.action_type,
            ShadowMatch.recipient_class,
            ShadowMatch.critical_error,
            ShadowMatch.run_created_at,
            func.row_number()
            .over(
                partition_by=(ShadowMatch.action_type, ShadowMatch.recipient_class),
                order_by=(ShadowMatch.run_created_at.desc(), ShadowMatch.id.desc()),
            )
            .label("rn"),
        ).where(
            ShadowMatch.action_type.in_(list(action_types)),
            ShadowMatch.job.in_(list(jobs)),
            ShadowMatch.recipient_class.is_not(None),
            ShadowMatch.verdict.in_(list(verdicts)),
        )
        if recipient_class is not None:
            base = base.where(ShadowMatch.recipient_class == recipient_class)
        ranked = base.subquery()
        stmt = (
            select(
                ranked.c.action_type,
                ranked.c.recipient_class,
                func.count(),
                func.count(case((ranked.c.critical_error, 1))),
                func.max(case((ranked.c.critical_error, ranked.c.run_created_at))),
            )
            .where(ranked.c.rn <= recent)
            .group_by(ranked.c.action_type, ranked.c.recipient_class)
        )
        return {
            (row[0], row[1]): RecentCritical(int(row[2]), int(row[3]), row[4])
            for row in (await self.db.execute(stmt)).all()
        }

    async def examples(
        self, automation: str, *, per_pair: int, decided_from: datetime
    ) -> dict[PairKey, list[DecisionExample]]:
        """Each pair's latest decisions by a person (newest first, at most `per_pair`)."""
        ranked = (
            select(
                Approval.id,
                Approval.action_type,
                Approval.recipient_class,
                Approval.summary,
                Approval.status,
                Approval.decided_at,
                func.row_number()
                .over(
                    partition_by=(Approval.action_type, Approval.recipient_class),
                    order_by=(Approval.decided_at.desc(), Approval.id.desc()),
                )
                .label("rn"),
            )
            .where(
                Approval.automation == automation,
                Approval.recipient_class.is_not(None),
                Approval.decided_by.is_not(None),
                Approval.decided_at >= decided_from,
                Approval.status.in_(HUMAN_OUTCOMES),
            )
            .subquery()
        )
        stmt = (
            select(
                ranked.c.id,
                ranked.c.action_type,
                ranked.c.recipient_class,
                ranked.c.summary,
                ranked.c.status,
                ranked.c.decided_at,
            )
            .where(ranked.c.rn <= per_pair)
            .order_by(ranked.c.decided_at.desc(), ranked.c.id.desc())
        )
        out: dict[PairKey, list[DecisionExample]] = {}
        for aid, at, rc, summary, status, decided_at in (await self.db.execute(stmt)).all():
            out.setdefault((at, rc), []).append(DecisionExample(aid, decided_at, summary, status))
        return out


@asynccontextmanager
async def approval_repositories(
    ctx: TenantContext, factory: async_sessionmaker[AsyncSession] = SessionFactory
) -> AsyncIterator[ApprovalRepositories]:
    """One tenant transaction with every approval/outbox repository (commits on exit)."""
    async with tenant_session(ctx, factory) as session:
        yield ApprovalRepositories.on(session)
