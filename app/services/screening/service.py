"""Screening parties against the official lists, holds and decisions (ADR 0235).

- **Screening** a party runs its legal and display names against the current version of every
  loaded list (`NameScreener`) and records one `screenings` row with a `screening_matches` row per
  listed entry hit. The newest screening of a party is its *latest*; undecided matches of the one
  it replaces become `superseded`. A decision made on the same entry (same fingerprint) for the
  same names is carried over, so a cleared false positive doesn't come back on every list update.
- **Triggers**: party created, changed (name or country) or restored (event hook), a list update
  (timer per workspace), by hand, and the holds below when a party isn't screened against the
  current versions yet.
- **Holds**: confirming a sales order or finalising a document or invoice answers 409
  `screening_unresolved` while any party of the record has a pending match.
- **Decisions**: an owner or finance person clears (not the listed party) or confirms (it is) a
  match with a reason; audited, with an event. Nothing is rejected or reported automatically.

Matching is deterministic; no model is involved (hard rule 6).
"""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any, Final

from app.core import clock, copy
from app.core.config import get_settings
from app.core.constants import AuditAction
from app.core.exceptions import (
    ConflictError,
    NotFoundError,
    PermissionDeniedError,
    ScreeningUnresolvedError,
    UnprocessableError,
)
from app.core.http import ensure_version
from app.core.permissions import Permission
from app.core.screening_constants import (
    DECISION_REASON_MIN,
    LISTS,
    MatchDecision,
    MatchStatus,
    ScreeningListCode,
    ScreeningStatus,
    ScreeningTrigger,
)
from app.core.tenancy import TenantContext
from app.db.session import DbSession, SessionMaker, tenant_session
from app.models.party import Party
from app.models.sanctions import Screening, ScreeningListVersion, ScreeningMatch
from app.repositories.activity import AuditRepository, EventRepository
from app.repositories.party import PartyRepository
from app.repositories.sanctions import (
    ScreeningContextRepository,
    ScreeningListRepository,
    ScreeningMatchRepository,
    ScreeningRepository,
    sibling_sessions,
)
from app.schemas.pagination import Page
from app.schemas.screening import (
    HeldParty,
    ListVersionRead,
    MatchDecisionRequest,
    NameHit,
    ScreenedList,
    ScreeningDetail,
    ScreeningListRead,
    ScreeningListsRead,
    ScreeningMatchRead,
    ScreeningRead,
)
from app.services.screening.engine import NameScreener, versions_key
from app.services.screening.names import normalise
from app.services.subject_access import ensure_not_archived

SUBJECT: Final = "party"
# Context types recorded on a screening started by a hold.
SALES_ORDER: Final = "sales_order"
DOCUMENT: Final = "document"
INVOICE: Final = "invoice"


@dataclass(frozen=True)
class PartyScreeningRepositories:
    lists: ScreeningListRepository
    screenings: ScreeningRepository
    matches: ScreeningMatchRepository
    context: ScreeningContextRepository
    parties: PartyRepository
    audit: AuditRepository
    events: EventRepository

    @classmethod
    def on(cls, db: DbSession) -> PartyScreeningRepositories:
        return cls(
            lists=ScreeningListRepository(db),
            screenings=ScreeningRepository(db),
            matches=ScreeningMatchRepository(db),
            context=ScreeningContextRepository(db),
            parties=PartyRepository(db),
            audit=AuditRepository(db),
            events=EventRepository(db),
        )


def party_names(party: Party) -> list[str]:
    """Legal name first, then a different display name."""
    names = [party.legal_name]
    if party.display_name and normalise(party.display_name) != normalise(party.legal_name):
        names.append(party.display_name)
    return names


def name_key(party: Party) -> str:
    """Changes when what is screened changes: the normalised names and the country."""
    parts = [normalise(n).sorted_text for n in party_names(party)] + [party.country or ""]
    return hashlib.sha256("|".join(parts).encode()).hexdigest()


def _list_name(code: str) -> str:
    return LISTS[ScreeningListCode(code)].name


def _match_read(match: ScreeningMatch) -> ScreeningMatchRead:
    read = ScreeningMatchRead.model_validate(match)
    return read.model_copy(update={"list_name": _list_name(match.list_code)})


def _count(screening: Screening, matches: Sequence[ScreeningMatch]) -> None:
    screening.pending_count = sum(m.status == MatchStatus.PENDING.value for m in matches)
    screening.confirmed_count = sum(m.status == MatchStatus.CONFIRMED.value for m in matches)


def _held(party: Party, matches: Sequence[ScreeningMatch]) -> HeldParty:
    pending = [m.id for m in matches if m.status == MatchStatus.PENDING.value]
    confirmed = [m.id for m in matches if m.status == MatchStatus.CONFIRMED.value]
    return HeldParty(
        party_id=party.id,
        name=party.legal_name,
        screening_id=matches[0].screening_id,
        pending_matches=len(pending),
        confirmed_matches=len(confirmed),
        match_ids=[m.id for m in matches],
        pending_match_ids=pending,
        confirmed_match_ids=confirmed,
    )


def _screening_read(screening: Screening, enabled: frozenset[str]) -> ScreeningRead:
    used = {item["list_code"] for item in screening.lists}
    data = {
        **{
            c: getattr(screening, c)
            for c in ScreeningRead.model_fields
            if c not in {"lists", "missing_list_codes"}
        },
        "missing_list_codes": sorted(enabled - used),
        "lists": [ScreenedList.model_validate(x) for x in screening.lists],
    }
    return ScreeningRead.model_validate(data)


class PartyScreeningService:
    def __init__(
        self,
        ctx: TenantContext,
        repos: PartyScreeningRepositories,
        *,
        permissions: frozenset[Permission] = frozenset(),
        sessions: SessionMaker | None = None,
        candidate_limit: int | None = None,
        enabled_lists: Iterable[str] | None = None,
    ) -> None:
        settings = get_settings()
        self._ctx = ctx
        self._r = repos
        self._permissions = permissions
        # For a screening a hold records in a transaction of its own (survives the 409).
        self._sessions = sessions
        self._screener = NameScreener(
            repos.lists,
            candidate_limit=candidate_limit or settings.screening_candidate_limit,
        )
        self._enabled = frozenset(
            settings.screening_list_codes if enabled_lists is None else enabled_lists
        )

    @classmethod
    def on(
        cls,
        ctx: TenantContext,
        db: DbSession,
        *,
        permissions: frozenset[Permission] = frozenset(),
    ) -> PartyScreeningService:
        """On a caller's session; holds record their screenings on the same engine apart."""
        return cls(
            ctx,
            PartyScreeningRepositories.on(db),
            permissions=permissions,
            sessions=sibling_sessions(db),
        )

    # ================================================================ reads

    async def lists(self) -> ScreeningListsRead:
        current = {v.list_code: v for v in await self._r.lists.current_versions()}
        out = []
        for code, info in LISTS.items():
            if code is ScreeningListCode.FAKE and code.value not in current:
                continue
            version = current.get(code.value)
            out.append(
                ScreeningListRead(
                    list_code=code,
                    name=info.name,
                    publisher=info.publisher,
                    source_url=info.source_url,
                    licence=info.licence,
                    licence_verified=info.licence_verified,
                    enabled=code.value in self._enabled,
                    current=ListVersionRead.model_validate(version) if version else None,
                )
            )
        return ScreeningListsRead(lists=out, notice=copy.SCREENING["check_official"])

    async def list(
        self,
        *,
        party_id: uuid.UUID | None = None,
        status: ScreeningStatus | None = None,
        unresolved: bool = False,
        latest_only: bool = False,
        cursor: str | None = None,
        limit: int | None = None,
    ) -> Page[ScreeningRead]:
        rows, next_cursor = await self._r.screenings.search(
            party_id=party_id,
            statuses=[status.value] if status else None,
            unresolved=unresolved,
            latest_only=latest_only,
            cursor=cursor,
            limit=limit,
        )
        return Page(
            items=[_screening_read(s, self._enabled) for s in rows], next_cursor=next_cursor
        )

    async def party_screenings(
        self, party_id: uuid.UUID, *, cursor: str | None = None, limit: int | None = None
    ) -> Page[ScreeningRead]:
        await self._party(party_id)
        return await self.list(party_id=party_id, cursor=cursor, limit=limit)

    async def get(self, screening_id: uuid.UUID) -> ScreeningDetail:
        screening = await self._r.screenings.get(screening_id)
        if screening is None:
            raise NotFoundError(
                copy.SCREENING["screening_not_found"],
                context={"screening_id": str(screening_id)},
            )
        return await self._detail(screening)

    async def _detail(self, screening: Screening) -> ScreeningDetail:
        matches = await self._r.matches.for_screenings([screening.id])
        return ScreeningDetail(
            **_screening_read(screening, self._enabled).model_dump(),
            matches=[_match_read(m) for m in matches],
        )

    # ================================================================ screening

    async def screen_by_hand(self, party_id: uuid.UUID) -> ScreeningDetail:
        """PTY-10: screen now against the current lists (the manual twin of every trigger)."""
        party = await self._party(party_id)
        ensure_not_archived(party.archived_at)
        versions = await self._r.lists.current_versions()
        if not versions:
            raise ConflictError(copy.SCREENING["no_lists"], details={"code": "no_lists"})
        screening = await self._screen(party, versions, ScreeningTrigger.MANUAL)
        return await self._detail(screening)

    async def screen_party(
        self,
        party_id: uuid.UUID,
        *,
        trigger: ScreeningTrigger,
        context_type: str | None = None,
        context_id: uuid.UUID | None = None,
    ) -> Screening | None:
        """Screen one party; None when no list is loaded (nothing to screen against) or the
        party is gone."""
        versions = await self._r.lists.current_versions()
        if not versions:
            return None
        party = await self._r.parties.get(party_id)
        if party is None:
            return None
        return await self._screen(
            party, versions, trigger, context_type=context_type, context_id=context_id
        )

    async def _screen(
        self,
        party: Party,
        versions: Sequence[ScreeningListVersion],
        trigger: ScreeningTrigger,
        *,
        context_type: str | None = None,
        context_id: uuid.UUID | None = None,
    ) -> Screening:
        names = party_names(party)
        result = await self._screener.screen_names(names, versions=versions)
        key = name_key(party)
        carried = await self._carried(party.id, key)
        await self._r.screenings.retire_latest(party.id)
        now = clock.now()
        screening = Screening(
            tenant_id=self._ctx.tenant_id,
            party_id=party.id,
            trigger=trigger.value,
            context_type=context_type,
            context_id=context_id,
            screened_names=names,
            screened_country=party.country,
            name_key=key,
            lists=[x.model_dump(mode="json") for x in result.lists],
            versions_key=versions_key(versions),
            status=ScreeningStatus.POTENTIAL_MATCH.value
            if result.hits
            else ScreeningStatus.CLEAR.value,
            match_count=len(result.hits),
            pending_count=0,
            is_latest=True,
            screened_at=now,
            screened_by=self._ctx.actor_id,
        )
        await self._r.screenings.add(screening)
        matches = [self._match(screening, party, hit, carried) for hit in result.hits]
        await self._r.matches.add_all(matches)
        _count(screening, matches)
        await self._r.screenings.flush()
        lists_text = ", ".join(x.list_name for x in result.lists)
        summary = (
            copy.SCREENING["screened_hits"].format(
                name=party.legal_name, lists=lists_text, count=len(matches)
            )
            if matches
            else copy.SCREENING["screened_clear"].format(name=party.legal_name, lists=lists_text)
        )
        missing = sorted(self._enabled - {x.list_code.value for x in result.lists})
        if missing:
            warning = copy.SCREENING["partial"].format(lists=", ".join(missing))
            summary = f"{summary[: 499 - len(warning)]} {warning}"
        await self._r.audit.record(
            self._ctx,
            action=AuditAction.CREATE,
            subject_type=SUBJECT,
            subject_id=party.id,
            summary=summary[:500],
            changes={
                f"screening.{screening.id}.status": {"from": None, "to": screening.status},
                f"screening.{screening.id}.matches": {"from": None, "to": len(matches)},
            },
        )
        await self._r.events.append(
            self._ctx,
            type="party.screened",
            subject_type=SUBJECT,
            subject_id=party.id,
            payload={
                "screening_id": str(screening.id),
                "trigger": trigger.value,
                "status": screening.status,
                "match_count": screening.match_count,
                "pending_count": screening.pending_count,
                "lists": [
                    {"list_code": x.list_code.value, "version_label": x.version_label}
                    for x in result.lists
                ],
            },
        )
        return screening

    async def _carried(
        self, party_id: uuid.UUID, key: str
    ) -> dict[tuple[str, str, str], ScreeningMatch]:
        """Decisions that still apply: same names, same listed entry, same entry contents."""
        out: dict[tuple[str, str, str], ScreeningMatch] = {}
        for match, _ in await self._r.matches.decided_for(party_id, name_key=key):
            out.setdefault((match.list_code, match.entry_ref, match.entry_fingerprint), match)
        return out

    def _match(
        self,
        screening: Screening,
        party: Party,
        hit: NameHit,
        carried: dict[tuple[str, str, str], ScreeningMatch],
    ) -> ScreeningMatch:
        prior = carried.get((hit.list_code.value, hit.entry_ref, hit.entry_fingerprint))
        return ScreeningMatch(
            tenant_id=self._ctx.tenant_id,
            screening_id=screening.id,
            party_id=party.id,
            list_code=hit.list_code.value,
            list_version_id=hit.version_id,
            version_label=hit.version_label,
            entry_ref=hit.entry_ref,
            entry_fingerprint=hit.entry_fingerprint,
            entity_type=hit.entity_type.value,
            listed_name=hit.listed_name,
            matched_name=hit.matched_name[:500],
            matched_name_kind=hit.matched_name_kind.value,
            screened_name=hit.screened_name[:500],
            sub_list=hit.sub_list,
            programmes=hit.programmes,
            countries=hit.countries,
            listed_on=hit.listed_on,
            score=hit.score,
            match_type=hit.match_type.value,
            status=prior.status if prior else MatchStatus.PENDING.value,
            decided_by=prior.decided_by if prior else None,
            decided_at=prior.decided_at if prior else None,
            decision_reason=prior.decision_reason if prior else None,
            authorisation_reference=prior.authorisation_reference if prior else None,
            carried_from_id=prior.id if prior else None,
            version=1,
        )

    # ================================================================ holds

    async def ensure_clear(
        self,
        party_ids: Iterable[uuid.UUID],
        *,
        trigger: ScreeningTrigger,
        action: str,
        context_type: str | None = None,
        context_id: uuid.UUID | None = None,
        versions: Sequence[ScreeningListVersion] | None = None,
    ) -> None:
        """409 `screening_unresolved` while any of these parties has an undecided match. A party
        not screened against the current list versions (or renamed since) is screened first."""
        if versions is None:
            versions = await self._r.lists.current_versions()
        if not versions:
            return
        parties = await self._r.context.parties(party_ids)
        if not parties:
            return
        key = versions_key(versions)
        latest = await self._r.screenings.latest_for(p.id for p in parties)
        stale = [
            p
            for p in parties
            if (current := latest.get(p.id)) is None
            or current.versions_key != key
            or current.name_key != name_key(p)
        ]
        if stale:
            await self._screen_apart(
                [p.id for p in stale], trigger, context_type=context_type, context_id=context_id
            )
        holding = await self._r.matches.holding_by_party(p.id for p in parties)
        if not holding:
            return
        held = [_held(p, holding[p.id]) for p in parties if p.id in holding]
        pending = ", ".join(h.name for h in held if h.pending_matches)
        confirmed = ", ".join(h.name for h in held if h.confirmed_matches)
        messages = []
        if pending:
            messages.append(copy.SCREENING["unresolved"].format(names=pending, action=action))
        if confirmed:
            messages.append(copy.SCREENING["confirmed_hold"].format(names=confirmed, action=action))
        raise ScreeningUnresolvedError(
            " ".join(messages), parties=[h.model_dump(mode="json") for h in held]
        )

    async def _screen_apart(
        self,
        party_ids: Sequence[uuid.UUID],
        trigger: ScreeningTrigger,
        *,
        context_type: str | None,
        context_id: uuid.UUID | None,
    ) -> None:
        """Screen these parties in a short transaction of their own, committed before the
        hold answers, so the screening and its matches outlive a 409 (ADR 0235 §3). Without a
        session factory (a session bound to a connection) they are screened in place."""
        if self._sessions is None:
            parties = await self._r.context.parties(party_ids)
            versions = await self._r.lists.current_versions()
            for party in parties:
                await self._screen(
                    party, versions, trigger, context_type=context_type, context_id=context_id
                )
            return
        async with tenant_session(self._ctx, self._sessions) as session:
            apart = PartyScreeningService(self._ctx, PartyScreeningRepositories.on(session))
            for party_id in party_ids:
                await apart.screen_party(
                    party_id, trigger=trigger, context_type=context_type, context_id=context_id
                )

    async def ensure_sales_order_clear(self, sales_order_id: uuid.UUID) -> None:
        versions = await self._r.lists.current_versions()
        if not versions:
            return
        await self.ensure_clear(
            await self._r.context.sales_order_parties(sales_order_id),
            trigger=ScreeningTrigger.ORDER_CONFIRMATION,
            action=copy.SCREENING["action_confirm_order"],
            context_type=SALES_ORDER,
            context_id=sales_order_id,
            versions=versions,
        )

    async def ensure_document_clear(self, document_id: uuid.UUID) -> None:
        """The parties of the document's shipment, else its sales or purchase order, and its
        issuer."""
        versions = await self._r.lists.current_versions()
        if not versions:
            return
        links = await self._r.context.document_links(document_id)
        if links is None:
            return
        shipment_id, sales_order_id, purchase_order_id, issuer_id = links
        parties: list[uuid.UUID] = []
        if shipment_id is not None:
            parties += await self._r.context.shipment_parties(shipment_id)
        elif sales_order_id is not None:
            parties += await self._r.context.sales_order_parties(sales_order_id)
        if purchase_order_id is not None:
            parties += await self._r.context.purchase_order_parties(purchase_order_id)
        if issuer_id is not None:
            parties.append(issuer_id)
        await self.ensure_clear(
            dict.fromkeys(parties),
            trigger=ScreeningTrigger.DOCUMENT_FINALIZATION,
            action=copy.SCREENING["action_finalize_document"],
            context_type=DOCUMENT,
            context_id=document_id,
            versions=versions,
        )

    async def ensure_invoice_clear(
        self,
        invoice_id: uuid.UUID,
        *,
        sales_order_id: uuid.UUID | None,
        shipment_id: uuid.UUID | None,
        customer_id: uuid.UUID | None,
    ) -> None:
        versions = await self._r.lists.current_versions()
        if not versions:
            return
        parties: list[uuid.UUID] = [customer_id] if customer_id else []
        if shipment_id is not None:
            parties += await self._r.context.shipment_parties(shipment_id)
        if sales_order_id is not None:
            parties += await self._r.context.sales_order_parties(sales_order_id)
        await self.ensure_clear(
            dict.fromkeys(parties),
            trigger=ScreeningTrigger.DOCUMENT_FINALIZATION,
            action=copy.SCREENING["action_finalize_invoice"],
            context_type=INVOICE,
            context_id=invoice_id,
            versions=versions,
        )

    # ================================================================ decisions

    async def decide(
        self, match_id: uuid.UUID, data: MatchDecisionRequest, *, expected_version: int
    ) -> ScreeningMatchRead:
        """Clear, confirm or (owners) authorise a match of the party's latest screening.
        Answers in order: 404, 403 (authorise), 409 superseded, 412/428, 422."""
        match = await self._r.matches.get_for_update(match_id)
        if match is None:
            raise NotFoundError(
                copy.SCREENING["match_not_found"], context={"match_id": str(match_id)}
            )
        authorise = data.decision is MatchDecision.AUTHORISED
        if authorise and Permission.SCREENING_AUTHORISE not in self._permissions:
            raise PermissionDeniedError(
                copy.SCREENING["authorise_owner_only"],
                details={"code": "authorise_owner_only"},
            )
        screening = await self._r.screenings.get(match.screening_id)
        if (
            screening is None
            or not screening.is_latest
            or match.status == MatchStatus.SUPERSEDED.value
        ):
            raise ConflictError(
                copy.SCREENING["match_superseded"], details={"code": "match_superseded"}
            )
        ensure_version(expected_version, match.version)
        reason = data.reason.strip()
        if len(reason) < DECISION_REASON_MIN:
            raise UnprocessableError(
                copy.SCREENING["reason_short"].format(min=DECISION_REASON_MIN),
                details={"code": "reason_short"},
            )
        reference = (data.authorisation_reference or "").strip() or None
        if authorise and reference is None:
            raise UnprocessableError(
                copy.SCREENING["authorisation_reference_required"],
                details={"code": "authorisation_reference_required"},
            )
        before = {
            "status": match.status,
            "decision_reason": match.decision_reason,
            "authorisation_reference": match.authorisation_reference,
        }
        match.status = data.decision.value
        match.decided_by = self._ctx.actor_id
        match.decided_at = clock.now()
        match.decision_reason = reason
        match.authorisation_reference = reference if authorise else None
        match.carried_from_id = None
        match.version += 1
        await self._r.matches.flush()
        _count(screening, await self._r.matches.for_screenings([screening.id]))
        await self._r.screenings.flush()
        party = await self._r.parties.get(match.party_id)
        summary = copy.SCREENING[f"decided_{data.decision.value}"].format(
            list=_list_name(match.list_code),
            ref=match.entry_ref,
            listed=match.listed_name,
            name=party.legal_name if party else match.screened_name,
            reason=reason,
            reference=reference or "",
        )
        after = {
            "status": match.status,
            "decision_reason": match.decision_reason,
            "authorisation_reference": match.authorisation_reference,
        }
        changes: dict[str, Any] = {
            f"screening_match.{match.id}.{field}": {"from": before[field], "to": after[field]}
            for field in after
            if before[field] != after[field]
        }
        await self._r.audit.record(
            self._ctx,
            action=AuditAction.UPDATE,
            subject_type=SUBJECT,
            subject_id=match.party_id,
            summary=summary[:500],
            changes=changes,
        )
        await self._r.events.append(
            self._ctx,
            type="screening_match.decided",
            subject_type=SUBJECT,
            subject_id=match.party_id,
            payload={
                "match_id": str(match.id),
                "screening_id": str(screening.id),
                "decision": match.status,
                "list_code": match.list_code,
                "entry_ref": match.entry_ref,
                "pending_count": screening.pending_count,
                "confirmed_count": screening.confirmed_count,
            },
        )
        return _match_read(match)

    # ================================================================ re-screening

    async def rescreen_stale(self, *, limit: int) -> int:
        """Screen up to `limit` live parties not yet screened against the current versions
        (after a list update). Returns how many were screened; fewer than `limit` means done."""
        versions = await self._r.lists.current_versions()
        if not versions:
            return 0
        parties = await self._r.screenings.stale_parties(versions_key(versions), limit=limit)
        for party in parties:
            await self._screen(party, versions, ScreeningTrigger.LIST_UPDATE)
        return len(parties)

    # ================================================================ helpers

    async def _party(self, party_id: uuid.UUID) -> Party:
        party = await self._r.parties.get(party_id)
        if party is None:
            raise NotFoundError("Party not found.", context={"party_id": str(party_id)})
        return party
