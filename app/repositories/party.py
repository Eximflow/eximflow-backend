"""Party, address and contact data access (tenant-scoped)."""

from __future__ import annotations

import uuid

from sqlalchemy import ColumnElement, Subquery, case, func, or_, select

from app.models.party import Contact, Party, PartyAddress
from app.packs.base import normalize_tax_id
from app.repositories.base import BaseRepository


class PartyRepository(BaseRepository[Party]):
    model = Party

    async def get_live(self, party_id: uuid.UUID, *, lock: bool = False) -> Party | None:
        stmt = select(Party).where(Party.id == party_id, Party.archived_at.is_(None))
        if lock:
            stmt = stmt.with_for_update()
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def with_tax_ids_after(self, after: uuid.UUID | None, limit: int) -> list[Party]:
        """The next `limit` parties (archived too) that hold tax ids, by id, locked so a
        concurrent edit waits for the recheck instead of being overwritten (ADR 0119)."""
        stmt = select(Party).where(func.jsonb_array_length(Party.tax_ids) > 0)
        if after is not None:
            stmt = stmt.where(Party.id > after)
        stmt = stmt.order_by(Party.id).limit(limit).with_for_update()
        return list((await self.db.execute(stmt)).scalars())

    @staticmethod
    def _where(
        *,
        role: str | None,
        country: str | None,
        q: str | None,
        include_inactive: bool,
        include_archived: bool = False,
        tax_id_status: str | None = None,
    ) -> list[ColumnElement[bool]]:
        clauses: list[ColumnElement[bool]] = []
        if tax_id_status:
            # Statuses stored at write time / by the recheck (ADR 0119); containment uses no index,
            # but it runs inside the tenant's rows only.
            clauses.append(Party.tax_ids.contains([{"status": tax_id_status}]))
        if not include_archived:
            clauses.append(Party.archived_at.is_(None))
        if role:
            clauses.append(Party.roles.contains([role]))
        if country:
            clauses.append(Party.country == country)
        if not include_inactive:
            clauses.append(Party.is_active.is_(True))
        if q:
            pattern = f"%{q.strip()}%"
            clauses.append(
                or_(
                    Party.legal_name.ilike(pattern),
                    Party.display_name.ilike(pattern),
                    Party.tax_ids.contains([{"value": normalize_tax_id(q)}]),
                    func.similarity(Party.legal_name, q) > 0.3,
                )
            )
        return clauses

    async def search(
        self,
        *,
        role: str | None,
        country: str | None,
        q: str | None,
        include_inactive: bool,
        cursor: str | None,
        limit: int | None,
        include_archived: bool = False,
        tax_id_status: str | None = None,
    ) -> tuple[list[Party], str | None]:
        where = self._where(
            role=role,
            country=country,
            q=q,
            include_inactive=include_inactive,
            include_archived=include_archived,
            tax_id_status=tax_id_status,
        )
        stmt = select(Party).where(*where)
        return await self.page(stmt, sort=[Party.legal_name, Party.id], cursor=cursor, limit=limit)

    # ------------------------------------------------------------ board (ADR 0078)

    @staticmethod
    def _keyed(group: str, where: list[ColumnElement[bool]]) -> Subquery:
        """(party id, group key, legal name) per party and key; a party with several roles
        appears once per role."""
        key: ColumnElement[str]
        match group:
            case "role":
                key = func.unnest(Party.roles)
            case "country":
                key = Party.country.expression
            case _:
                key = case((Party.is_active.is_(True), "active"), else_="inactive")
        return (
            select(Party.id.label("pid"), key.label("key"), Party.legal_name.label("name"))
            .where(*where)
            .subquery()
        )

    async def group_counts(
        self,
        group: str,
        *,
        role: str | None,
        country: str | None,
        q: str | None,
        include_inactive: bool,
        include_archived: bool = False,
    ) -> list[tuple[str, int]]:
        keyed = self._keyed(
            group,
            self._where(
                role=role,
                country=country,
                q=q,
                include_inactive=include_inactive,
                include_archived=include_archived,
            ),
        )
        stmt = select(keyed.c.key, func.count()).group_by(keyed.c.key).order_by(keyed.c.key)
        return [(str(r[0]), int(r[1])) for r in (await self.db.execute(stmt)).all()]

    async def group_heads(
        self,
        group: str,
        per_group: int,
        *,
        role: str | None,
        country: str | None,
        q: str | None,
        include_inactive: bool,
        include_archived: bool = False,
    ) -> list[tuple[str, Party]]:
        """The first `per_group + 1` parties of every group, by name (one extra says "more")."""
        keyed = self._keyed(
            group,
            self._where(
                role=role,
                country=country,
                q=q,
                include_inactive=include_inactive,
                include_archived=include_archived,
            ),
        )
        rn = (
            func.row_number()
            .over(partition_by=keyed.c.key, order_by=(keyed.c.name, keyed.c.pid))
            .label("rn")
        )
        ranked = select(keyed.c.pid, keyed.c.key, rn).subquery()
        stmt = (
            select(Party, ranked.c.key)
            .join(ranked, ranked.c.pid == Party.id)
            .where(ranked.c.rn <= per_group + 1)
            .order_by(ranked.c.key, ranked.c.rn)
        )
        return [(str(r[1]), r[0]) for r in (await self.db.execute(stmt)).all()]

    async def find_by_email_domain(self, domain: str) -> list[Party]:
        stmt = select(Party).where(
            Party.archived_at.is_(None), Party.email_domains.contains([domain.lower()])
        )
        return list((await self.db.execute(stmt)).scalars())


class PartyAddressRepository(BaseRepository[PartyAddress]):
    model = PartyAddress

    async def for_party(self, party_id: uuid.UUID) -> list[PartyAddress]:
        stmt = (
            select(PartyAddress)
            .where(PartyAddress.party_id == party_id, PartyAddress.archived_at.is_(None))
            .order_by(PartyAddress.is_default.desc(), PartyAddress.kind, PartyAddress.id)
        )
        return list((await self.db.execute(stmt)).scalars())

    async def get_for_party(
        self, party_id: uuid.UUID, address_id: uuid.UUID
    ) -> PartyAddress | None:
        stmt = select(PartyAddress).where(
            PartyAddress.id == address_id,
            PartyAddress.party_id == party_id,
            PartyAddress.archived_at.is_(None),
        )
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def clear_default(self, party_id: uuid.UUID, kind: str) -> None:
        for address in await self.for_party(party_id):
            if address.kind == kind and address.is_default:
                address.is_default = False
        await self.db.flush()


class ContactRepository(BaseRepository[Contact]):
    model = Contact

    async def for_party(self, party_id: uuid.UUID) -> list[Contact]:
        stmt = (
            select(Contact)
            .where(Contact.party_id == party_id, Contact.archived_at.is_(None))
            .order_by(Contact.is_primary.desc(), Contact.name, Contact.id)
        )
        return list((await self.db.execute(stmt)).scalars())

    async def get_for_party(self, party_id: uuid.UUID, contact_id: uuid.UUID) -> Contact | None:
        stmt = select(Contact).where(
            Contact.id == contact_id, Contact.party_id == party_id, Contact.archived_at.is_(None)
        )
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def get_archived(self, party_id: uuid.UUID, contact_id: uuid.UUID) -> Contact | None:
        stmt = select(Contact).where(
            Contact.id == contact_id, Contact.party_id == party_id, Contact.archived_at.is_not(None)
        )
        return (await self.db.execute(stmt.with_for_update())).scalar_one_or_none()

    async def clear_primary(self, party_id: uuid.UUID) -> None:
        for contact in await self.for_party(party_id):
            contact.is_primary = False
        await self.db.flush()
