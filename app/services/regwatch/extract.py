"""The AI side of regulatory watch (#169, ADR 0269): relevance, extraction, second opinion.

Three batch steps, each submitted through `ModelRouter.submit_batch` in the platform workspace and
collected later from a `regwatch.collect` timer whose payload carries the step and its
`BatchTicket` (ids only):

1. `relevance`: `reg_relevance` reads the changed lines against the pack's datum paths
   (`targets`); not relevant ends the pipeline (the "source changed" item stays for a person).
2. `extract`: `reg_change_extract` proposes a value, effective date and verbatim quote per datum.
3. `second`: the same task again, `exclude_family=` the first answer's model family. Its reading
   is attached to each proposal (`second_opinion.agrees`); a disagreement is shown, never
   resolved by a model.

Then code builds the proposals: the target must resolve to a datum of the source's pack (current
value read from the pack), the quote must be in the stored page verbatim (`diff.quote_in`), and
the value must differ from the current one; anything else is dropped and logged. Rows are
`pack_change_proposals` in status `proposed`, written once per snapshot (a redelivered timer
writes nothing). With the feature off nothing is submitted (AC4); a batch already submitted is
still collected (the models already ran).
"""

from __future__ import annotations

import asyncio
import secrets
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal, Protocol

from pydantic import BaseModel, JsonValue
from sqlalchemy.exc import DBAPIError

from app.ai.readers.base import UntrustedText, wrap_untrusted
from app.ai.router.batch import BatchInput, BatchTicket
from app.ai.router.router import ModelRouter, Reason, RouterResult, RunContext
from app.ai.schemas.regwatch import PackChangeExtraction, ProposedPackChange, RegRelevance
from app.clients.llm.base import LLMMessage, TextPart
from app.clients.storage.base import ObjectStorage
from app.clients.web_fetch.base import ALLOWED_CONTENT_TYPES, ContentKind
from app.clients.web_fetch.text import page_text
from app.core import clock
from app.core.ai_features import AIFeature
from app.core.copy.regwatch import REG_SECOND_OPINION
from app.core.exceptions import AIFeatureDisabledError
from app.core.logging import get_logger
from app.core.platform_ops_constants import ProposalStatus
from app.core.tenancy import TenantContext
from app.db.session import SessionMaker, tenant_session
from app.repositories.platform_ops import RegWatchRepository
from app.repositories.reliability import TimerRepository
from app.services.platform_ops_service import PlatformOpsService
from app.services.regwatch import (
    COLLECT_TIMER,
    EXTRACT_TASK,
    RELEVANCE_TASK,
    SNAPSHOT_SUBJECT,
    WORKFLOW,
)
from app.services.regwatch.diff import changed_lines, quote_in, quote_supports
from app.services.regwatch.targets import PackTarget, pack_targets, resolve_target, same_value

log = get_logger("regwatch")

Stage = Literal["relevance", "extract", "second"]


class FeatureCheck(Protocol):
    async def enabled(self, ctx: TenantContext, feature: AIFeature) -> bool: ...


@dataclass(frozen=True, slots=True)
class PageCopy:
    """A stored snapshot with its source, as the pipeline needs it."""

    snapshot_id: uuid.UUID
    source_id: uuid.UUID
    pack: str
    regulator: str
    url: str
    content_hash: str
    fetched_at: datetime
    text: str
    previous_text: str


@dataclass(frozen=True, slots=True)
class Built:
    """What `build_proposals` keeps and drops."""

    proposals: list[dict[str, Any]]
    dropped: list[tuple[str, str]]  # (target_key, reason)


def kind_of(content_type: str) -> ContentKind:
    return ALLOWED_CONTENT_TYPES.get(content_type, ContentKind.HTML)


def snapshot_key(source_id: uuid.UUID, content_hash: str) -> str:
    return f"regwatch/{source_id}/{content_hash}"


def _message(block: str, ref: str) -> list[LLMMessage]:
    nonce = secrets.token_hex(8)
    wrapped = wrap_untrusted(UntrustedText(text=block, source="web", ref=ref), nonce)
    return [
        LLMMessage(
            "user",
            (TextPart(wrapped), TextPart("Read the data block above and return the JSON object.")),
        )
    ]


def _targets_text(targets: Sequence[PackTarget]) -> str:
    return "\n".join(t.line() for t in targets)


def _second_opinion(
    first: ProposedPackChange, second: PackChangeExtraction | None
) -> dict[str, JsonValue]:
    if second is None:
        return {"agrees": False, "proposed_value": None, "note": REG_SECOND_OPINION["missing"]}
    other = next((c for c in second.changes if c.target_key == first.target_key), None)
    if other is None:
        return {"agrees": False, "proposed_value": None, "note": REG_SECOND_OPINION["no_change"]}
    agrees = (
        same_value(first.proposed_value, other.proposed_value)
        and first.effective_from == other.effective_from
    )
    return {
        "agrees": agrees,
        "proposed_value": other.proposed_value,
        "effective_from": other.effective_from.isoformat(),
        "note": None if agrees else REG_SECOND_OPINION["differs"],
    }


def build_proposals(
    page: PageCopy,
    first: PackChangeExtraction,
    second: PackChangeExtraction | None,
    *,
    allowed_targets: Sequence[str],
    ai_run_id: uuid.UUID | None,
    second_family: str | None = None,
) -> Built:
    """Proposal rows (as column values) from the first reading, checked by code; see the module
    docstring for what is dropped."""
    keep: list[dict[str, Any]] = []
    dropped: list[tuple[str, str]] = []
    seen: set[str] = set()
    for change in first.changes:
        key = change.target_key
        if key in seen:
            dropped.append((key, "duplicate_target"))
            continue
        seen.add(key)
        target = resolve_target(key, change.effective_from) if key in allowed_targets else None
        if target is None or not key.startswith(f"{page.pack}."):
            dropped.append((key, "unknown_target"))
            continue
        if not quote_in(change.quote, page.text):
            dropped.append((key, "quote_not_verbatim"))
            continue
        if not quote_supports(change.quote, change.proposed_value):
            dropped.append((key, "quote_too_short"))
            continue
        if change.effective_to is not None and change.effective_to < change.effective_from:
            dropped.append((key, "effective_range"))
            continue
        if same_value(change.proposed_value, target.current):
            dropped.append((key, "same_as_current"))
            continue
        opinion = _second_opinion(change, second)
        if second_family is not None:
            opinion["model_family"] = second_family
        keep.append(
            {
                "pack": page.pack,
                "kind": target.kind.value,
                "target_key": key,
                "target_label": target.label[:300],
                "value_type": target.value_type.value,
                "unit": target.unit,
                "current_value": target.current,
                "proposed_value": change.proposed_value.strip(),
                "effective_from": change.effective_from,
                "effective_to": change.effective_to,
                "summary": change.summary,
                "citations": [
                    {
                        "url": page.url,
                        "regulator": page.regulator,
                        "title": page.regulator,
                        "retrieved_at": page.fetched_at.isoformat(),
                        "sha256": page.content_hash,
                        "quote": change.quote,
                        "locator": change.locator or "",
                        "quote_verified": True,
                    }
                ],
                "second_opinion": opinion,
                "status": ProposalStatus.PROPOSED.value,
                "source_id": page.source_id,
                "snapshot_id": page.snapshot_id,
                "ai_run_id": ai_run_id,
                "detected_at": page.fetched_at,
            }
        )
    for key, reason in dropped:
        log.warning("regwatch_proposal_dropped", target_key=key, reason=reason)
    return Built(keep, dropped)


class RegWatchAI:
    def __init__(
        self,
        sessions: SessionMaker,
        router: ModelRouter,
        storage: ObjectStorage,
        features: FeatureCheck,
        *,
        collect_delay: timedelta = timedelta(minutes=15),
    ) -> None:
        self._sessions = sessions
        self._router = router
        self._storage = storage
        self._features = features
        self._delay = collect_delay
        self._ctx = PlatformOpsService.platform_context()

    # ------------------------------------------------------------------ inputs

    async def _page(self, snapshot_id: uuid.UUID) -> PageCopy | None:
        async with tenant_session(self._ctx, self._sessions) as db:
            repo = RegWatchRepository(db)
            snap = await repo.get_snapshot(snapshot_id)
            if snap is None:
                return None
            source = await repo.get_source(snap.source_id)
            prev = await repo.get_snapshot(snap.diff_from) if snap.diff_from else None
            if source is None:
                return None
            facts = (
                snap.id,
                source.id,
                source.pack,
                source.regulator,
                source.url,
                snap.content_hash,
                snap.fetched_at,
                snap.object_key,
                snap.content_type,
                prev.object_key if prev else None,
                prev.content_type if prev else None,
            )
        sid, src_id, pack, regulator, url, digest, fetched_at, key, ctype, pkey, pctype = facts
        body = await self._storage.get(self._ctx, key)
        before = await self._storage.get(self._ctx, pkey) if pkey else b""
        return PageCopy(
            snapshot_id=sid,
            source_id=src_id,
            pack=pack,
            regulator=regulator,
            url=url,
            content_hash=digest,
            fetched_at=fetched_at,
            text=page_text(kind_of(ctype), body),
            previous_text=page_text(kind_of(pctype or ctype), before) if pkey else "",
        )

    async def enabled(self) -> bool:
        return await self._features.enabled(self._ctx, AIFeature.REGULATORY_WATCH)

    # ------------------------------------------------------------------ steps

    async def start(self, snapshot_id: uuid.UUID) -> str:
        """After a change was detected: submit the relevance step, unless AI is off."""
        if not await self.enabled():
            log.info("regwatch_ai_off", snapshot_id=str(snapshot_id))
            return "ai_off"
        page = await self._page(snapshot_id)
        if page is None:
            return "missing"
        lines = changed_lines(page.previous_text, page.text)
        if not lines:
            log.info("regwatch_no_text_change", snapshot_id=str(snapshot_id))
            return "no_text_change"
        targets = pack_targets(page.pack, clock.now().date())
        if not targets:
            return "no_targets"
        block = "Changed lines:\n" + "\n".join(lines)
        async with tenant_session(self._ctx, self._sessions) as db:
            timers = TimerRepository(db)
            key = f"{COLLECT_TIMER}:{snapshot_id}:relevance"
            if not await timers.try_claim_timer_step(f"{self._ctx.tenant_id}:{key}"):
                return "already_collecting"
            if await timers.unresolved_submission(f"{key}:0"):
                return "needs_reconciliation"
            if await timers.has_scheduled([f"{key}:0"]):
                return "already_scheduled"
            return await self._submit(
                "relevance",
                page,
                RELEVANCE_TASK,
                RegRelevance,
                block,
                targets,
                extra={"targets": [t.key for t in targets]},
            )

    async def _submit(
        self,
        stage: Stage,
        page: PageCopy,
        task: str,
        output_type: type[BaseModel],
        block: str,
        targets: Sequence[PackTarget],
        *,
        extra: Mapping[str, JsonValue],
        exclude_family: str | None = None,
    ) -> str:
        item = BatchInput(
            key=str(page.snapshot_id),
            messages=_message(block, f"sha256:{page.content_hash}"),
            input_refs={"snapshot": str(page.snapshot_id), "sha256": page.content_hash},
        )
        # Commit intent under the outer stage claim before any provider side effect.
        key = f"{COLLECT_TIMER}:{page.snapshot_id}:{stage}:0"
        async with tenant_session(self._ctx, self._sessions) as db:
            await TimerRepository(db).schedule(
                tenant_id=self._ctx.tenant_id,
                kind=COLLECT_TIMER,
                subject_type=SNAPSHOT_SUBJECT,
                subject_id=page.snapshot_id,
                due_at=clock.now() + timedelta(minutes=15),
                payload={"stage": stage, "attempt": 0, "awaiting_ticket": True, **extra},
                dedupe_key=key,
            )
        try:
            ticket = await self._router.submit_batch(
                self._ctx,
                task,
                items=[item],
                output_type=output_type,
                meta=RunContext(WORKFLOW, stage, {"source": str(page.source_id)}),
                prompt_vars={"pack": page.pack, "targets": _targets_text(targets)},
                exclude_family=exclude_family,
            )
        except AIFeatureDisabledError:
            async with tenant_session(self._ctx, self._sessions) as db:
                await TimerRepository(db).clear_submission(key)
            log.info("regwatch_ai_off", snapshot_id=str(page.snapshot_id), stage=stage)
            return "ai_off"
        if ticket.reason == Reason.SUBMISSION_UNKNOWN:
            log.warning(
                "regwatch_submission_unknown", snapshot_id=str(page.snapshot_id), stage=stage
            )
            return "needs_reconciliation"
        if ticket.status != "submitted":
            async with tenant_session(self._ctx, self._sessions) as db:
                await TimerRepository(db).clear_submission(key)
            log.warning(
                "regwatch_batch_not_submitted",
                stage=stage,
                status=ticket.status,
                reason=ticket.reason,
            )
            return ticket.status
        await self._persist_timer(
            page.snapshot_id,
            {"stage": stage, "ticket": ticket.model_dump(mode="json"), "attempt": 0, **extra},
        )
        return "submitted"

    async def _persist_timer(self, snapshot_id: uuid.UUID, payload: dict[str, JsonValue]) -> None:
        # A lost commit acknowledgement is ambiguous. Retry the same timer key and
        # provider ticket on a fresh transaction, without submitting a new batch.
        for attempt in range(3):
            try:
                await self._arm(snapshot_id, payload)
                return
            except asyncio.CancelledError:
                # A graceful shutdown can interrupt persistence after provider acceptance.
                # Finish one idempotent save while the stage claim is still held.
                await self._arm(snapshot_id, payload)
                raise
            except DBAPIError as exc:
                if not exc.connection_invalidated or attempt == 2:
                    raise
                await asyncio.sleep(0.1 * 2**attempt)

    async def _arm(self, snapshot_id: uuid.UUID, payload: dict[str, JsonValue]) -> None:
        due = clock.now() + self._delay
        async with tenant_session(self._ctx, self._sessions) as db:
            if payload["attempt"] == 0 and await TimerRepository(db).attach_ticket(
                f"{COLLECT_TIMER}:{snapshot_id}:{payload['stage']}:0", dict(payload), due
            ):
                return
            await TimerRepository(db).schedule(
                tenant_id=self._ctx.tenant_id,
                kind=COLLECT_TIMER,
                subject_type=SNAPSHOT_SUBJECT,
                subject_id=snapshot_id,
                due_at=due,
                payload=dict(payload),
                dedupe_key=(
                    f"{COLLECT_TIMER}:{snapshot_id}:{payload['stage']}:{payload['attempt']}"
                ),
            )

    async def collect(self, snapshot_id: uuid.UUID, payload: Mapping[str, Any]) -> str:
        """One poll of the step in `payload` (a `regwatch.collect` timer's)."""
        stage: Stage = payload["stage"]
        # A retry may arrive after the next poll or stage has already been scheduled.
        prefix = f"{COLLECT_TIMER}:{snapshot_id}:"
        keys = [f"{prefix}{stage}:{int(payload['attempt']) + 1}"]
        successor = {"relevance": "extract", "extract": "second"}.get(stage)
        if successor:
            keys.append(f"{prefix}{successor}:0")
        async with tenant_session(self._ctx, self._sessions) as db:
            timers = TimerRepository(db)
            claim = f"{self._ctx.tenant_id}:{prefix}{stage}"
            if not await timers.try_claim_timer_step(claim):
                return "already_collecting"
            if successor and await timers.unresolved_submission(keys[-1]):
                return "needs_reconciliation"
            if await timers.has_scheduled(keys):
                return "already_scheduled"
            if stage == "second" and await RegWatchRepository(db).proposals_for_snapshot(
                snapshot_id
            ):
                return "already_proposed"
            return await self._collect_claimed(snapshot_id, payload, stage)

    async def _collect_claimed(
        self, snapshot_id: uuid.UUID, payload: Mapping[str, Any], stage: Stage
    ) -> str:
        ticket = BatchTicket.model_validate(payload["ticket"])
        output_type: type[BaseModel] = (
            RegRelevance if stage == "relevance" else PackChangeExtraction
        )
        collected = await self._router.collect_batch(self._ctx, ticket, output_type=output_type)
        if not collected.done:
            await self._persist_timer(
                snapshot_id, {**payload, "attempt": int(payload["attempt"]) + 1}
            )
            return "pending"
        result = collected.results.get(str(snapshot_id))
        page = await self._page(snapshot_id)
        if page is None:
            return "missing"
        if stage == "relevance":
            return await self._after_relevance(page, result, payload)
        if stage == "extract":
            return await self._after_extract(page, result, payload, ticket)
        return await self._after_second(page, result, payload)

    async def _after_relevance(
        self, page: PageCopy, result: RouterResult[Any] | None, payload: Mapping[str, Any]
    ) -> str:
        if result is None or not result.ok or not isinstance(result.output, RegRelevance):
            log.warning("regwatch_relevance_failed", snapshot_id=str(page.snapshot_id))
            return "relevance_failed"
        allowed = set(payload.get("targets", []))
        wanted = [k for k in result.output.targets if k in allowed]
        if not result.output.relevant or not wanted:
            log.info("regwatch_not_relevant", snapshot_id=str(page.snapshot_id))
            return "not_relevant"
        targets = [t for t in pack_targets(page.pack, clock.now().date()) if t.key in wanted]
        block = (
            "Changed lines:\n"
            + "\n".join(changed_lines(page.previous_text, page.text))
            + "\n\nPage text:\n"
            + page.text
        )
        return await self._submit(
            "extract",
            page,
            EXTRACT_TASK,
            PackChangeExtraction,
            block,
            targets,
            extra={"targets": [t.key for t in targets]},
        )

    async def _after_extract(
        self,
        page: PageCopy,
        result: RouterResult[Any] | None,
        payload: Mapping[str, Any],
        ticket: BatchTicket,
    ) -> str:
        if result is None or not result.ok or not isinstance(result.output, PackChangeExtraction):
            log.warning("regwatch_extract_failed", snapshot_id=str(page.snapshot_id))
            return "extract_failed"
        if not result.output.changes:
            return "no_changes"
        model = result.model or ticket.model
        family = self._router.config.family_of(model) if model else None
        targets = [
            t
            for t in pack_targets(page.pack, clock.now().date())
            if t.key in set(payload.get("targets", []))
        ]
        block = (
            "Changed lines:\n"
            + "\n".join(changed_lines(page.previous_text, page.text))
            + "\n\nPage text:\n"
            + page.text
        )
        extra: dict[str, JsonValue] = {
            "targets": [t.key for t in targets],
            "first": result.output.model_dump(mode="json"),
            "first_run_id": str(result.run.id),
        }
        outcome = await self._submit(
            "second",
            page,
            EXTRACT_TASK,
            PackChangeExtraction,
            block,
            targets,
            extra=extra,
            exclude_family=family,
        )
        if outcome == "needs_reconciliation":
            return outcome
        if outcome != "submitted":
            # No second reading possible: the proposals carry that, never a silent agreement.
            return await self._write(page, result.output, None, extra, None)
        return outcome

    async def _after_second(
        self, page: PageCopy, result: RouterResult[Any] | None, payload: Mapping[str, Any]
    ) -> str:
        first = PackChangeExtraction.model_validate(payload["first"])
        second = (
            result.output
            if result is not None and result.ok and isinstance(result.output, PackChangeExtraction)
            else None
        )
        family = (
            self._router.config.family_of(result.model)
            if second is not None and result is not None and result.model
            else None
        )
        return await self._write(page, first, second, payload, family)

    async def _write(
        self,
        page: PageCopy,
        first: PackChangeExtraction,
        second: PackChangeExtraction | None,
        payload: Mapping[str, Any],
        second_family: str | None,
    ) -> str:
        run = payload.get("first_run_id")
        built = build_proposals(
            page,
            first,
            second,
            allowed_targets=list(payload.get("targets", [])),
            ai_run_id=uuid.UUID(run) if run else None,
            second_family=second_family,
        )
        async with tenant_session(self._ctx, self._sessions) as db:
            repo = RegWatchRepository(db)
            if await repo.proposals_for_snapshot(page.snapshot_id):
                return "already_proposed"
            # ON CONFLICT DO NOTHING: two workers finishing the same step write each datum once.
            created = await repo.insert_proposals(built.proposals)
        log.info(
            "regwatch_proposals_created",
            snapshot_id=str(page.snapshot_id),
            created=created,
            dropped=len(built.dropped),
        )
        return f"proposed:{created}"
