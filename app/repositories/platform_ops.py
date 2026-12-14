"""Platform operators and the regulatory-watch global tables (#168, ADR 0269).

The only module besides `app.models` that touches these tables. Use it in a `system_session`:
the tables are global (no RLS), and nothing here deletes a row (the app role has no DELETE).
`ops_audit` is append-only: this repository only inserts and reads it.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.models.platform_ops import OpsAudit, PlatformOperator
from app.models.user import User
from app.repositories.base import BaseRepository

ACTIVE_OPERATOR_INDEX = "uq_platform_operators_active"


class DuplicateOperatorError(Exception):
    """The person already has an active operator row (a concurrent grant won)."""


class PlatformOpsRepository(BaseRepository[PlatformOperator]):
    model = PlatformOperator

    async def active_operator(self, user_id: uuid.UUID) -> PlatformOperator | None:
        stmt = select(PlatformOperator).where(
            PlatformOperator.user_id == user_id, PlatformOperator.revoked_at.is_(None)
        )
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def active_operator_for_update(self, user_id: uuid.UUID) -> PlatformOperator | None:
        stmt = (
            select(PlatformOperator)
            .where(PlatformOperator.user_id == user_id, PlatformOperator.revoked_at.is_(None))
            .with_for_update()
        )
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def operator_by_email(self, email: str) -> PlatformOperator | None:
        """The active operator row of the user with this email, if any."""
        stmt = (
            select(PlatformOperator)
            .join(User, User.id == PlatformOperator.user_id)
            .where(User.email == email.strip().lower(), PlatformOperator.revoked_at.is_(None))
        )
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def grant(
        self,
        *,
        user_id: uuid.UUID,
        role: str,
        added_by: uuid.UUID | None,
        note: str | None,
    ) -> PlatformOperator:
        """Raises `DuplicateOperatorError` when a concurrent grant made them an operator first
        (`uq_platform_operators_active`); the transaction must then end."""
        row = PlatformOperator(user_id=user_id, role=role, added_by=added_by, note=note)
        self.db.add(row)
        try:
            await self.db.flush()
        except IntegrityError as exc:
            if ACTIVE_OPERATOR_INDEX in str(exc.orig):
                raise DuplicateOperatorError from exc
            raise
        await self.db.refresh(row)
        return row

    async def revoke(
        self, row: PlatformOperator, *, revoked_by: uuid.UUID | None, at: datetime
    ) -> PlatformOperator:
        row.revoked_by = revoked_by
        row.revoked_at = at
        await self.db.flush()
        return row

    async def add_audit(
        self,
        *,
        actor_user_id: uuid.UUID | None,
        actor_label: str,
        action: str,
        target_type: str,
        target_id: str,
        details: Mapping[str, Any],
        request_id: str | None,
        at: datetime,
    ) -> OpsAudit:
        row = OpsAudit(
            at=at,
            actor_user_id=actor_user_id,
            actor_label=actor_label,
            action=action,
            target_type=target_type,
            target_id=target_id,
            details=dict(details),
            request_id=request_id,
        )
        self.db.add(row)
        await self.db.flush()
        return row

    async def audit_for(self, target_type: str, target_id: str) -> list[OpsAudit]:
        stmt = (
            select(OpsAudit)
            .where(OpsAudit.target_type == target_type, OpsAudit.target_id == target_id)
            .order_by(OpsAudit.at, OpsAudit.id)
        )
        return list((await self.db.execute(stmt)).scalars())

    async def list_operators(
        self, *, include_revoked: bool = False
    ) -> list[tuple[PlatformOperator, User]]:
        stmt = select(PlatformOperator, User).join(User, User.id == PlatformOperator.user_id)
        if not include_revoked:
            stmt = stmt.where(PlatformOperator.revoked_at.is_(None))
        stmt = stmt.order_by(PlatformOperator.added_at, PlatformOperator.id)
        return [(o, u) for o, u in (await self.db.execute(stmt)).tuples()]


# --- #169 regulatory watch: sources, snapshots and proposals (global tables, no DELETE).
from sqlalchemy import func  # noqa: E402
from sqlalchemy.dialects.postgresql import insert as pg_insert  # noqa: E402

from app.core.ids import new_id  # noqa: E402
from app.models.platform_ops import (  # noqa: E402
    PackChangeProposal,
    RegSnapshot,
    RegSource,
)

REG_SOURCE_UNIQUE = "uq_reg_sources_pack_url"


class DuplicateRegSourceError(Exception):
    """The pack already watches that URL (`uq_reg_sources_pack_url`)."""


class RegWatchRepository(BaseRepository[RegSource]):
    model = RegSource

    async def list_sources(
        self, *, limit: int, pack: str | None = None, active: bool | None = None
    ) -> list[RegSource]:
        stmt = select(RegSource)
        if pack is not None:
            stmt = stmt.where(RegSource.pack == pack)
        if active is not None:
            stmt = stmt.where(RegSource.active.is_(active))
        stmt = stmt.order_by(RegSource.pack, RegSource.created_at, RegSource.id).limit(limit)
        return list((await self.db.execute(stmt)).scalars())

    async def get_source(self, source_id: uuid.UUID, *, lock: bool = False) -> RegSource | None:
        stmt = select(RegSource).where(RegSource.id == source_id)
        if lock:
            stmt = stmt.with_for_update()
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def add_source(self, row: RegSource) -> RegSource:
        """Raises `DuplicateRegSourceError` when the pack already watches the URL."""
        self.db.add(row)
        await self.flush_source()
        await self.db.refresh(row)
        return row

    async def flush_source(self) -> None:
        try:
            await self.db.flush()
        except IntegrityError as exc:
            if REG_SOURCE_UNIQUE in str(exc.orig):
                raise DuplicateRegSourceError from exc
            raise

    async def latest_snapshot(self, source_id: uuid.UUID) -> RegSnapshot | None:
        stmt = (
            select(RegSnapshot)
            .where(RegSnapshot.source_id == source_id)
            .order_by(RegSnapshot.fetched_at.desc(), RegSnapshot.id.desc())
            .limit(1)
        )
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def get_snapshot(self, snapshot_id: uuid.UUID) -> RegSnapshot | None:
        return await self.db.get(RegSnapshot, snapshot_id)

    async def add_snapshot(self, row: RegSnapshot) -> RegSnapshot:
        self.db.add(row)
        await self.db.flush()
        return row

    async def list_changes(
        self, *, limit: int, pack: str | None = None, source_id: uuid.UUID | None = None
    ) -> list[tuple[RegSnapshot, RegSource]]:
        """Snapshots that differ from the one before them, newest first, with their source."""
        stmt = (
            select(RegSnapshot, RegSource)
            .join(RegSource, RegSource.id == RegSnapshot.source_id)
            .where(RegSnapshot.changed.is_(True))
        )
        if pack is not None:
            stmt = stmt.where(RegSource.pack == pack)
        if source_id is not None:
            stmt = stmt.where(RegSource.id == source_id)
        stmt = stmt.order_by(RegSnapshot.fetched_at.desc(), RegSnapshot.id.desc()).limit(limit)
        return [(s, r) for s, r in (await self.db.execute(stmt)).tuples()]

    async def proposal_counts(self, snapshot_ids: list[uuid.UUID]) -> dict[uuid.UUID, int]:
        if not snapshot_ids:
            return {}
        stmt = (
            select(PackChangeProposal.snapshot_id, func.count())
            .where(PackChangeProposal.snapshot_id.in_(snapshot_ids))
            .group_by(PackChangeProposal.snapshot_id)
        )
        return {sid: int(n) for sid, n in (await self.db.execute(stmt)).tuples() if sid}

    async def insert_proposals(self, rows: list[dict[str, Any]]) -> int:
        """Insert proposals; one already there for the same snapshot and datum path
        (`uq_pack_change_proposals_snapshot_target`) is skipped. Returns how many were new."""
        if not rows:
            return 0
        stmt = (
            pg_insert(PackChangeProposal)
            .values([{"id": new_id(), **row} for row in rows])
            .on_conflict_do_nothing(
                index_elements=["snapshot_id", "target_key"],
                index_where=PackChangeProposal.snapshot_id.is_not(None),
            )
            .returning(PackChangeProposal.id)
        )
        return len((await self.db.execute(stmt)).all())

    async def proposals_for_snapshot(self, snapshot_id: uuid.UUID) -> list[PackChangeProposal]:
        stmt = (
            select(PackChangeProposal)
            .where(PackChangeProposal.snapshot_id == snapshot_id)
            .order_by(PackChangeProposal.created_at, PackChangeProposal.id)
        )
        return list((await self.db.execute(stmt)).scalars())


def new_reg_source(**values: Any) -> RegSource:
    return RegSource(**values)


def new_reg_snapshot(**values: Any) -> RegSnapshot:
    return RegSnapshot(**values)


# --- end #169
