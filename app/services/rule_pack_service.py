"""Rule packs (versioned, publish-to-freeze), the required-documents preview and rule suggestions.

Required documents are computed only by the rule engine (CLAUDE.md hard rule 6). The preview uses
the workspace's published packs; a workspace with no packs of its own gets the starter packs, as
shipped, until it installs and edits them (ADR 0032).
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from typing import Literal

from app.core import clock, copy
from app.core.constants import AuditAction
from app.core.diff import changes_between
from app.core.exceptions import BadRequestError, ConflictError, NotFoundError, UnprocessableError
from app.core.http import ensure_version
from app.core.rules_constants import (
    RuleOrigin,
    RulePackStatus,
    RulePackVersionStatus,
    RuleSuggestionStatus,
)
from app.core.tenancy import TenantContext
from app.models.rule_pack import (
    DocRequirementRule,
    DocumentDependency,
    RulePack,
    RulePackVersion,
    RuleSuggestion,
)
from app.repositories.activity import AuditRepository, EventRepository
from app.repositories.identity import TenantRepository
from app.repositories.rule_pack import (
    DocRequirementRuleRepository,
    DocumentDependencyRepository,
    RulePackRepository,
    RulePackVersionRepository,
    RuleSuggestionRepository,
)
from app.rules.requirements import (
    DependencySpec,
    PackSnapshot,
    RuleSpec,
    ShipmentFacts,
    pack_problems,
    required_documents,
)
from app.rules.starter import starter_packs, starter_snapshots
from app.schemas.pagination import Page
from app.schemas.rule_pack import (
    PackUsed,
    RequiredDocumentsPreview,
    RulePackCreate,
    RulePackDetail,
    RulePackRead,
    RulePackUpdate,
    RulePackVersionRead,
    RuleSuggestionAccept,
    RuleSuggestionCreate,
    RuleSuggestionRead,
    RuleSuggestionReject,
)
from app.services.tenant_time import tenant_today

SUBJECT = "rule_pack"
SUGGESTION = "rule_suggestion"


def rule_spec(row: DocRequirementRule) -> RuleSpec:
    return RuleSpec.model_validate(
        {
            "rule_key": row.rule_key,
            "name": row.name,
            "document_type_code": row.document_type_code,
            "side": row.side,
            "conditions": row.conditions,
            "provider": row.provider,
            "needed_by_stage": row.needed_by_stage,
            "level": row.level,
            "lead_time_days": row.lead_time_days,
            "priority": row.priority,
            "note": row.note,
            "source_citation": row.source_citation,
            "is_active": row.is_active,
            # --- #128 destination requirements (ADR 0285)
            "requirement_kind": row.requirement_kind,
            "reference_label": row.reference_label,
            "reference_pattern": row.reference_pattern,
            "registration_type": row.registration_type,
            "statement_text": row.statement_text,
            "statement_documents": row.statement_documents or [],
            "blocks_stage": row.blocks_stage,
            "effective_from": row.effective_from,
            "effective_to": row.effective_to,
            # Rules stored before #128 have no status: the default (to_verify) applies.
            **({"status": row.fact_status} if row.fact_status else {}),
            "verify": row.fact_verify,
        }
    )


def rule_columns(rule: RuleSpec) -> dict[str, object]:
    """A rule's values as `doc_requirement_rules` stores them (the inverse of `rule_spec`)."""
    dates = {"effective_from", "effective_to"}
    return {
        **rule.model_dump(mode="json", exclude={"conditions", "status", "verify", *dates}),
        "conditions": rule.conditions.model_dump(mode="json", exclude_defaults=True),
        "effective_from": rule.effective_from,
        "effective_to": rule.effective_to,
        "fact_status": rule.status.value,
        "fact_verify": rule.verify,
    }


def dependency_spec(row: DocumentDependency) -> DependencySpec:
    return DependencySpec.model_validate(
        {
            "document_type_code": row.document_type_code,
            "depends_on_type_code": row.depends_on_type_code,
            "kind": row.kind,
        }
    )


class RulePackService:
    def __init__(
        self,
        ctx: TenantContext,
        packs: RulePackRepository,
        versions: RulePackVersionRepository,
        rules: DocRequirementRuleRepository,
        dependencies: DocumentDependencyRepository,
        suggestions: RuleSuggestionRepository,
        audit: AuditRepository,
        events: EventRepository,
    ) -> None:
        self._ctx = ctx
        self._packs = packs
        self._versions = versions
        self._rules = rules
        self._deps = dependencies
        self._suggestions = suggestions
        self._audit = audit
        self._events = events

    # ------------------------------------------------------------ reads

    async def list_packs(
        self,
        *,
        status: str | None = None,
        jurisdiction: str | None = None,
        cursor: str | None = None,
        limit: int | None = None,
    ) -> Page[RulePackRead]:
        rows, next_cursor = await self._packs.search(
            status=status, jurisdiction=jurisdiction, cursor=cursor, limit=limit
        )
        return Page(items=[RulePackRead.model_validate(r) for r in rows], next_cursor=next_cursor)

    async def get(self, pack_id: uuid.UUID) -> RulePackDetail:
        return await self._detail(await self._require(pack_id))

    async def versions(self, pack_id: uuid.UUID) -> list[RulePackVersionRead]:
        await self._require(pack_id)
        return [await self._version_read(v) for v in await self._versions.for_pack(pack_id)]

    async def version(self, pack_id: uuid.UUID, version_no: int) -> RulePackVersionRead:
        await self._require(pack_id)
        version = await self._versions.get_no(pack_id, version_no)
        if version is None:
            raise NotFoundError(copy.RULE_PACKS["not_found"])
        return await self._version_read(version)

    # ------------------------------------------------------------ writes

    async def create(self, data: RulePackCreate) -> RulePackDetail:
        self._validate(data.rules, data.dependencies)
        if await self._packs.get_by_code(data.code) is not None:
            raise ConflictError(copy.RULE_PACKS["code_taken"], details={"code": data.code})
        pack = await self._packs.add(
            RulePack(
                tenant_id=self._ctx.tenant_id,
                code=data.code,
                name=data.name,
                description=data.description,
                jurisdiction=data.jurisdiction,
                origin=RuleOrigin.CUSTOM,
                created_by=self._ctx.actor_id,
                updated_by=self._ctx.actor_id,
            )
        )
        version = await self._new_version(pack, 1, data.notes)
        await self._write_content(version, data.rules, data.dependencies)
        await self._record(pack, AuditAction.CREATE, f"Added rule pack {pack.code}", "created")
        return await self._detail(pack)

    async def update(
        self, pack_id: uuid.UUID, data: RulePackUpdate, *, expected_version: int
    ) -> RulePackDetail:
        pack = await self._require(pack_id, lock=True)
        ensure_version(expected_version, pack.version)
        self._validate(data.rules, data.dependencies)
        before = RulePackRead.model_validate(pack).model_dump(mode="json")
        draft = await self._versions.draft(pack.id)
        if draft is None:
            draft = await self._new_version(
                pack, await self._versions.latest_no(pack.id) + 1, data.notes
            )
        else:
            draft.notes = data.notes
            draft.updated_by = self._ctx.actor_id
        await self._write_content(draft, data.rules, data.dependencies)
        pack.name, pack.description, pack.jurisdiction = (
            data.name,
            data.description,
            data.jurisdiction,
        )
        await self._bump(pack)
        after = RulePackRead.model_validate(pack).model_dump(mode="json")
        changes = changes_between(before, after, fields=["name", "description", "jurisdiction"])
        changes["draft_version_no"] = {"from": None, "to": draft.version_no}
        changes["rules"] = {"from": None, "to": len(data.rules)}
        await self._record(
            pack,
            AuditAction.UPDATE,
            f"Edited draft v{draft.version_no} of {pack.code}",
            "updated",
            changes,
        )
        return await self._detail(pack)

    async def publish(
        self, pack_id: uuid.UUID, *, expected_version: int, notes: str | None = None
    ) -> RulePackDetail:
        pack = await self._require(pack_id, lock=True)
        ensure_version(expected_version, pack.version)
        if pack.status == RulePackStatus.ARCHIVED:
            raise ConflictError(copy.RULE_PACKS["archived"])
        draft = await self._versions.draft(pack.id)
        if draft is None:
            raise ConflictError(copy.RULE_PACKS["nothing_to_publish"])
        rules = [rule_spec(r) for r in await self._rules.for_versions([draft.id])]
        deps = [dependency_spec(d) for d in await self._deps.for_versions([draft.id])]
        self._validate(rules, deps)
        draft.status = RulePackVersionStatus.PUBLISHED
        draft.published_at = clock.now()
        draft.published_by = self._ctx.actor_id
        if notes is not None:
            draft.notes = notes
        previous = pack.published_version_no
        pack.published_version_no = draft.version_no
        await self._bump(pack)
        await self._record(
            pack,
            AuditAction.UPDATE,
            f"Published {pack.code} v{draft.version_no}",
            "published",
            {"published_version_no": {"from": previous, "to": draft.version_no}},
        )
        return await self._detail(pack)

    async def archive(self, pack_id: uuid.UUID, *, expected_version: int) -> None:
        pack = await self._require(pack_id, lock=True)
        ensure_version(expected_version, pack.version)
        pack.status = RulePackStatus.ARCHIVED
        pack.archived_at = clock.now()
        await self._bump(pack)
        await self._record(
            pack,
            AuditAction.ARCHIVE,
            f"Archived rule pack {pack.code}",
            "archived",
            {"archived_at": {"from": None, "to": pack.archived_at.isoformat()}},
        )

    async def restore(self, pack_id: uuid.UUID) -> RulePackDetail:
        """Bring an archived pack back (ADR 0074); its code must still be free."""
        pack = await self._packs.get_for_update(pack_id)
        if pack is None or pack.archived_at is None:
            raise NotFoundError(
                copy.RULE_PACKS["not_found"], context={"rule_pack_id": str(pack_id)}
            )
        if await self._packs.get_by_code(pack.code) is not None:
            raise ConflictError(copy.ARCHIVE["code_taken"], details={"code": pack.code})
        before = pack.archived_at.isoformat()
        pack.status = RulePackStatus.ACTIVE
        pack.archived_at = None
        await self._bump(pack)
        await self._record(
            pack,
            AuditAction.RESTORE,
            f"Restored rule pack {pack.code}",
            "restored",
            {"archived_at": {"from": before, "to": None}},
        )
        return await self._detail(pack)

    async def install_starter(self) -> list[RulePackDetail]:
        """Copy every starter pack the workspace doesn't have yet, published as v1. Idempotent."""
        installed = []
        for starter in starter_packs():
            if await self._packs.get_by_code(starter.code) is not None:
                continue
            pack = await self._packs.add(
                RulePack(
                    tenant_id=self._ctx.tenant_id,
                    code=starter.code,
                    name=starter.name,
                    description=starter.description,
                    jurisdiction=starter.jurisdiction,
                    origin=RuleOrigin.STARTER,
                    published_version_no=1,
                    created_by=self._ctx.actor_id,
                    updated_by=self._ctx.actor_id,
                )
            )
            version = await self._new_version(pack, 1, copy.RULES["starter_unverified"])
            await self._write_content(version, starter.rules, starter.dependencies)
            version.status = RulePackVersionStatus.PUBLISHED
            version.published_at = clock.now()
            version.published_by = self._ctx.actor_id
            await self._versions.flush()
            await self._record(
                pack, AuditAction.CREATE, f"Installed starter rule pack {pack.code}", "created"
            )
            installed.append(await self._detail(pack))
        return installed

    # ------------------------------------------------------------ preview

    async def snapshots(self) -> tuple[Literal["tenant", "starter"], list[PackSnapshot]]:
        """The published packs the engine runs on, or the starter packs for a new workspace."""
        if await self._packs.count_live() == 0:
            return "starter", starter_snapshots()
        packs = await self._packs.active_published()
        versions = {}
        for pack in packs:
            assert pack.published_version_no is not None
            version = await self._versions.get_no(pack.id, pack.published_version_no)
            if version is not None:
                versions[version.id] = (pack, version)
        rules = await self._rules.for_versions(list(versions))
        deps = await self._deps.for_versions(list(versions))
        out = []
        for version_id, (pack, version) in versions.items():
            out.append(
                PackSnapshot(
                    pack_code=pack.code,
                    jurisdiction=pack.jurisdiction,
                    version_no=version.version_no,
                    rules=[rule_spec(r) for r in rules if r.rule_pack_version_id == version_id],
                    dependencies=[
                        dependency_spec(d) for d in deps if d.rule_pack_version_id == version_id
                    ],
                )
            )
        return "tenant", out

    async def preview(
        self, facts: ShipmentFacts, *, buyer: PackSnapshot | None = None
    ) -> RequiredDocumentsPreview:
        if facts.on_date is None:
            tenant = await TenantRepository(self._packs.db).get(self._ctx.tenant_id)
            facts = facts.model_copy(update={"on_date": tenant_today(tenant)})
        source, snapshots = await self.snapshots()
        if buyer is not None:
            snapshots = [*snapshots, buyer]
        return RequiredDocumentsPreview(
            source=source,
            packs=[
                PackUsed(code=s.pack_code, jurisdiction=s.jurisdiction, version_no=s.version_no)
                for s in sorted(snapshots, key=lambda s: s.pack_code)
            ],
            documents=required_documents(facts, snapshots),
            on_date=facts.on_date,
        )

    # ------------------------------------------------------------ suggestions

    async def list_suggestions(
        self, *, status: str | None = None, cursor: str | None = None, limit: int | None = None
    ) -> Page[RuleSuggestionRead]:
        rows, next_cursor = await self._suggestions.search(
            status=status, cursor=cursor, limit=limit
        )
        return Page(
            items=[RuleSuggestionRead.model_validate(r) for r in rows], next_cursor=next_cursor
        )

    async def get_suggestion(self, suggestion_id: uuid.UUID) -> RuleSuggestionRead:
        return RuleSuggestionRead.model_validate(await self._require_suggestion(suggestion_id))

    async def create_suggestion(self, data: RuleSuggestionCreate) -> RuleSuggestionRead:
        if data.rule_pack_id is not None:
            await self._require(data.rule_pack_id)
        row = await self._suggestions.add(
            RuleSuggestion(
                tenant_id=self._ctx.tenant_id,
                title=data.title,
                rule_pack_id=data.rule_pack_id,
                proposed_rule=data.proposed_rule.model_dump(mode="json"),
                evidence=[e.model_dump(mode="json") for e in data.evidence],
                source=data.source,
                confidence=data.confidence,
                created_by=self._ctx.actor_id,
                updated_by=self._ctx.actor_id,
            )
        )
        await self._audit.record(
            self._ctx,
            action=AuditAction.CREATE,
            subject_type=SUGGESTION,
            subject_id=row.id,
            summary=f"Rule suggested: {row.title}",
        )
        await self._events.append(
            self._ctx,
            type="rule_suggestion.proposed",
            subject_type=SUGGESTION,
            subject_id=row.id,
            payload={"title": row.title, "source": row.source},
        )
        return RuleSuggestionRead.model_validate(row)

    async def accept_suggestion(
        self, suggestion_id: uuid.UUID, data: RuleSuggestionAccept
    ) -> RuleSuggestionRead:
        """Adds the rule to the pack's draft. Publishing stays a separate, deliberate step."""
        suggestion = await self._require_suggestion(suggestion_id, lock=True)
        self._ensure_proposed(suggestion)
        pack_id = data.rule_pack_id or suggestion.rule_pack_id
        if pack_id is None:
            raise BadRequestError("Choose the rule pack this rule goes into.")
        pack = await self._require(pack_id, lock=True)
        rule = RuleSpec.model_validate(suggestion.proposed_rule)
        if data.edited_rule is not None:
            if data.edited_rule.rule_key != rule.rule_key:
                raise BadRequestError("Keep the suggested rule key.")
            rule = data.edited_rule
        draft = await self._draft_from_published(pack)
        rules = [rule_spec(r) for r in await self._rules.for_versions([draft.id])]
        deps = [dependency_spec(d) for d in await self._deps.for_versions([draft.id])]
        if any(r.rule_key == rule.rule_key for r in rules):
            raise ConflictError(
                copy.RULE_PACKS["duplicate_rule_key"].format(key=rule.rule_key),
                details={"rule_key": rule.rule_key},
            )
        await self._write_content(draft, [*rules, rule], deps)
        await self._bump(pack)
        suggestion.status = RuleSuggestionStatus.ACCEPTED
        suggestion.rule_pack_id = pack.id
        suggestion.accepted_version_id = draft.id
        await self._decide(suggestion, data.note)
        await self._record(
            pack,
            AuditAction.UPDATE,
            f"Added suggested rule {rule.rule_key} to draft v{draft.version_no} of {pack.code}",
            "updated",
        )
        return RuleSuggestionRead.model_validate(suggestion)

    async def reject_suggestion(
        self, suggestion_id: uuid.UUID, data: RuleSuggestionReject
    ) -> RuleSuggestionRead:
        suggestion = await self._require_suggestion(suggestion_id, lock=True)
        self._ensure_proposed(suggestion)
        suggestion.status = RuleSuggestionStatus.REJECTED
        await self._decide(suggestion, data.reason)
        return RuleSuggestionRead.model_validate(suggestion)

    # ------------------------------------------------------------ helpers

    async def _require(self, pack_id: uuid.UUID, *, lock: bool = False) -> RulePack:
        pack = await self._packs.get_live(pack_id, lock=lock)
        if pack is None:
            raise NotFoundError(
                copy.RULE_PACKS["not_found"], context={"rule_pack_id": str(pack_id)}
            )
        return pack

    async def _require_suggestion(
        self, suggestion_id: uuid.UUID, *, lock: bool = False
    ) -> RuleSuggestion:
        getter = self._suggestions.get_for_update if lock else self._suggestions.get
        row = await getter(suggestion_id)
        if row is None:
            raise NotFoundError(copy.RULE_PACKS["suggestion_not_found"])
        return row

    @staticmethod
    def _ensure_proposed(suggestion: RuleSuggestion) -> None:
        if suggestion.status != RuleSuggestionStatus.PROPOSED:
            raise ConflictError(
                copy.RULE_PACKS["suggestion_decided"], details={"status": suggestion.status}
            )

    async def _decide(self, suggestion: RuleSuggestion, note: str | None) -> None:
        suggestion.decided_by = self._ctx.actor_id
        suggestion.decided_at = clock.now()
        suggestion.decision_note = note
        suggestion.version += 1
        suggestion.updated_by = self._ctx.actor_id
        await self._suggestions.flush()
        action = (
            AuditAction.APPROVE
            if suggestion.status == RuleSuggestionStatus.ACCEPTED
            else AuditAction.REJECT
        )
        await self._audit.record(
            self._ctx,
            action=action,
            subject_type=SUGGESTION,
            subject_id=suggestion.id,
            summary=f"Rule suggestion {suggestion.status}: {suggestion.title}",
        )
        await self._events.append(
            self._ctx,
            type=f"rule_suggestion.{suggestion.status}",
            subject_type=SUGGESTION,
            subject_id=suggestion.id,
            payload={
                "rule_pack_id": str(suggestion.rule_pack_id) if suggestion.rule_pack_id else None
            },
        )

    @staticmethod
    def _validate(rules: Sequence[RuleSpec], deps: Sequence[DependencySpec]) -> None:
        problems = pack_problems(rules, deps)
        if problems:
            raise UnprocessableError(problems[0], details={"problems": problems})

    async def _new_version(self, pack: RulePack, number: int, notes: str | None) -> RulePackVersion:
        return await self._versions.add(
            RulePackVersion(
                tenant_id=self._ctx.tenant_id,
                rule_pack_id=pack.id,
                version_no=number,
                notes=notes,
                created_by=self._ctx.actor_id,
                updated_by=self._ctx.actor_id,
            )
        )

    async def _draft_from_published(self, pack: RulePack) -> RulePackVersion:
        draft = await self._versions.draft(pack.id)
        if draft is not None:
            return draft
        draft = await self._new_version(pack, await self._versions.latest_no(pack.id) + 1, None)
        if pack.published_version_no is not None:
            published = await self._versions.get_no(pack.id, pack.published_version_no)
            if published is not None:
                rules = [rule_spec(r) for r in await self._rules.for_versions([published.id])]
                deps = [dependency_spec(d) for d in await self._deps.for_versions([published.id])]
                await self._write_content(draft, rules, deps)
        return draft

    async def _write_content(
        self, version: RulePackVersion, rules: Sequence[RuleSpec], deps: Sequence[DependencySpec]
    ) -> None:
        await self._rules.replace_for_version(
            version.id,
            [
                DocRequirementRule(
                    tenant_id=self._ctx.tenant_id,
                    rule_pack_version_id=version.id,
                    position=i,
                    **rule_columns(r),  # --- #128: every field round-trips
                )
                for i, r in enumerate(rules)
            ],
        )
        await self._deps.replace_for_version(
            version.id,
            [
                DocumentDependency(
                    tenant_id=self._ctx.tenant_id,
                    rule_pack_version_id=version.id,
                    **d.model_dump(mode="json"),
                )
                for d in deps
            ],
        )

    async def _bump(self, pack: RulePack) -> None:
        pack.version += 1
        pack.updated_by = self._ctx.actor_id
        await self._packs.flush()
        await self._packs.refresh(pack)

    async def _record(
        self,
        pack: RulePack,
        action: AuditAction,
        summary: str,
        event: str,
        changes: dict[str, dict[str, object]] | None = None,
    ) -> None:
        await self._audit.record(
            self._ctx,
            action=action,
            subject_type=SUBJECT,
            subject_id=pack.id,
            summary=summary,
            changes=changes,
        )
        await self._events.append(
            self._ctx,
            type=f"rule_pack.{event}",
            subject_type=SUBJECT,
            subject_id=pack.id,
            payload={"code": pack.code, "published_version_no": pack.published_version_no},
        )

    async def _version_read(self, version: RulePackVersion) -> RulePackVersionRead:
        return RulePackVersionRead(
            id=version.id,
            version_no=version.version_no,
            status=RulePackVersionStatus(version.status),
            notes=version.notes,
            published_at=version.published_at,
            published_by=version.published_by,
            created_at=version.created_at,
            rules=[rule_spec(r) for r in await self._rules.for_versions([version.id])],
            dependencies=[dependency_spec(d) for d in await self._deps.for_versions([version.id])],
        )

    async def _detail(self, pack: RulePack) -> RulePackDetail:
        published = None
        if pack.published_version_no is not None:
            row = await self._versions.get_no(pack.id, pack.published_version_no)
            published = await self._version_read(row) if row is not None else None
        draft_row = await self._versions.draft(pack.id)
        draft = await self._version_read(draft_row) if draft_row is not None else None
        return RulePackDetail.model_validate(
            {
                **RulePackRead.model_validate(pack).model_dump(),
                "published": published,
                "draft": draft,
            }
        )
