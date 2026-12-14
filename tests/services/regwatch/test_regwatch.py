"""Regulatory watch, hermetic part (#169): proposals from readings (verbatim quotes, second
opinion), datum paths, change detection, and AI off before any model call. The database flows
(snapshots, timers, `/ops/v1`) are in tests/integration/ops/test_regwatch.py."""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime
from typing import Any

from app.ai.schemas.regwatch import PackChangeExtraction
from app.clients.web_fetch.base import ContentKind
from app.clients.web_fetch.text import page_text
from app.core.ai_features import AIFeature
from app.core.platform_ops_constants import ProposalKind, ProposalStatus, ProposalValueType
from app.core.tenancy import TenantContext
from app.services.regwatch.diff import (
    changed_lines,
    content_hash,
    quote_in,
    quote_supports,
    same_text,
)
from app.services.regwatch.extract import PageCopy, RegWatchAI, build_proposals
from app.services.regwatch.targets import pack_targets, resolve_target, same_value
from tests.services.regwatch.support import (
    AFTER,
    BEFORE,
    QUOTE,
    REGULATOR,
    TARGET,
    URL,
    change,
    extraction,
    models,
)

FETCHED = datetime(2026, 12, 12, 6, 0, tzinfo=UTC)


def page() -> PageCopy:
    return PageCopy(
        snapshot_id=uuid.uuid4(),
        source_id=uuid.uuid4(),
        pack="IN",
        regulator=REGULATOR,
        url=URL,
        content_hash=content_hash(AFTER),
        fetched_at=FETCHED,
        text=page_text(ContentKind.HTML, AFTER),
        previous_text=page_text(ContentKind.HTML, BEFORE),
    )


def read(*changes: dict[str, Any]) -> PackChangeExtraction:
    return PackChangeExtraction.model_validate(extraction(*changes))


def test_ac1_notice_to_proposal() -> None:
    p = page()
    run = uuid.uuid4()
    built = build_proposals(
        p, read(change()), read(change()), allowed_targets=[TARGET], ai_run_id=run,
        second_family="openai",
    )  # fmt: skip
    assert built.dropped == []
    [row] = built.proposals
    assert row["pack"] == "IN"
    assert row["target_key"] == TARGET
    assert row["kind"] == ProposalKind.PARAMETER.value
    assert row["value_type"] == ProposalValueType.MONTHS.value
    assert (row["current_value"], row["proposed_value"]) == ("9", "12")
    assert row["effective_from"] == date(2027, 4, 1)
    assert row["status"] == ProposalStatus.PROPOSED.value
    assert row["ai_run_id"] == run
    assert row["snapshot_id"] == p.snapshot_id
    [cite] = row["citations"]
    assert cite["url"] == URL
    assert cite["regulator"] == REGULATOR
    assert cite["sha256"] == content_hash(AFTER)
    assert len(cite["sha256"]) == 64
    assert cite["quote"] == QUOTE
    assert cite["quote_verified"] is True
    assert cite["locator"] == "Notice 57"
    assert row["second_opinion"]["agrees"] is True
    assert row["second_opinion"]["model_family"] == "openai"


def test_ac2_quote_verbatim() -> None:
    p = page()
    paraphrase = change(quote="realisation of export proceeds is now twelve months from April 2027")
    built = build_proposals(p, read(paraphrase), None, allowed_targets=[TARGET], ai_run_id=None)
    assert built.proposals == []
    assert built.dropped == [(TARGET, "quote_not_verbatim")]
    # Whitespace runs are the only thing forgiven (pages are re-flowed by text extraction).
    assert quote_in(QUOTE.replace(" ", "\n  "), p.text)
    assert not quote_in(QUOTE.upper(), p.text)
    assert not quote_in("", p.text)


def test_ac3_second_opinion() -> None:
    p = page()
    built = build_proposals(
        p, read(change("12")), read(change("15")), allowed_targets=[TARGET], ai_run_id=None
    )
    [row] = built.proposals
    # The first reading is proposed as is; the other model's reading is shown, not applied.
    assert row["proposed_value"] == "12"
    assert row["second_opinion"] == {
        "agrees": False,
        "proposed_value": "15",
        "effective_from": "2027-04-01",
        "note": "The second model read a different value or date.",
    }
    assert row["status"] == ProposalStatus.PROPOSED.value
    # A different date is a disagreement too; no second reading is never an agreement.
    other_date = build_proposals(
        p, read(change()), read(change(effective_from=date(2027, 1, 1))),
        allowed_targets=[TARGET], ai_run_id=None,
    ).proposals[0]  # fmt: skip
    assert other_date["second_opinion"]["agrees"] is False
    missing = build_proposals(p, read(change()), None, allowed_targets=[TARGET], ai_run_id=None)
    assert missing.proposals[0]["second_opinion"]["agrees"] is False
    silent = build_proposals(p, read(change()), read(), allowed_targets=[TARGET], ai_run_id=None)
    assert silent.proposals[0]["second_opinion"]["proposed_value"] is None


async def test_ac4_ai_off_diff_items() -> None:
    """Hermetic half: with the switch off the AI step returns before reading anything or calling a
    model; the router refuses the tasks too. (Fetch + snapshot items: integration test.)"""

    class Off:
        def __init__(self) -> None:
            self.asked: list[AIFeature] = []

        async def enabled(self, ctx: TenantContext, feature: AIFeature) -> bool:
            self.asked.append(feature)
            return False

    m = models()
    off = Off()
    ai = RegWatchAI(None, m.router, None, off)  # type: ignore[arg-type]
    assert await ai.start(uuid.uuid4()) == "ai_off"
    assert off.asked == [AIFeature.REGULATORY_WATCH]
    assert m.calls() == 0
    # Deterministic detection needs no model: hash and line diff.
    assert content_hash(BEFORE) != content_hash(AFTER)
    lines = changed_lines(page_text(ContentKind.HTML, BEFORE), page_text(ContentKind.HTML, AFTER))
    assert len(lines) == 1
    assert lines[0].startswith("+ Notice 57")


def test_proposals_drop_unknown_targets_and_unchanged_values() -> None:
    p = page()
    built = build_proposals(
        p,
        read(
            change(target="IN.realisation.invented"),
            change(target="AE.realisation.period_months"),
            change("9"),
        ),
        None,
        allowed_targets=[TARGET, "IN.realisation.invented"],
        ai_run_id=None,
    )
    assert built.proposals == []
    assert [r for _, r in built.dropped] == ["unknown_target", "unknown_target", "same_as_current"]


def test_datum_paths_resolve_from_the_pack() -> None:
    target = resolve_target(TARGET, date(2026, 12, 12))
    assert target is not None
    assert target.current == "9"
    assert target.unit == "months"
    keys = {t.key for t in pack_targets("IN", date(2026, 12, 12))}
    assert TARGET in keys
    assert any(k.startswith("IN.parameters.") for k in keys)
    assert pack_targets("_global", date(2026, 12, 12)) == []
    assert pack_targets("ZZ", date(2026, 12, 12)) == []
    assert resolve_target("IN.parameters.no_such_key", date(2026, 12, 12)) is None
    assert same_value("12", "12.0")
    assert not same_value("12", "15")
    assert same_value(None, None)


def test_timers_are_registered_and_labelled() -> None:
    from app.core import copy
    from app.services.regwatch import CHECK_TIMER, COLLECT_TIMER
    from app.services.timer_handlers import default_registry

    assert default_registry().kinds() >= {CHECK_TIMER, COLLECT_TIMER}
    for kind in (CHECK_TIMER, COLLECT_TIMER):
        assert copy.TIMER_KIND_LABELS[kind]
    for task in ("reg_relevance", "reg_change_extract"):
        assert copy.AI_RUN_TASK_SUMMARIES[task]
        assert "agent" not in copy.AI_RUN_TASK_SUMMARIES[task].lower()


def test_short_quotes_must_hold_the_value() -> None:
    p = page()
    # "twelve months" is on the page verbatim but too short to support "12" on its own.
    built = build_proposals(
        p, read(change("12", quote="twelve months")), None, allowed_targets=[TARGET], ai_run_id=None
    )
    assert built.dropped == [(TARGET, "quote_too_short")]
    assert quote_supports("twelve months", "12") is False
    assert quote_supports("12 months", "12") is True
    assert quote_supports(QUOTE, "12") is True
    assert quote_supports(" ", "") is False


def test_markup_only_changes_are_not_changes() -> None:
    a = b"<html><body><div id='x1'><p>Notice 41: nine months.</p></div><script>t=1</script></body></html>"
    b = b"<html><body>\n<section class='y'>\n  <p>Notice 41:   nine months.</p></section><script>t=2</script></body></html>"
    assert content_hash(a) != content_hash(b)
    assert same_text(page_text(ContentKind.HTML, a), page_text(ContentKind.HTML, b))
    c = b"<p>Notice 41: twelve months.</p>"
    assert not same_text(page_text(ContentKind.HTML, a), page_text(ContentKind.HTML, c))
    # Pages without text (a scanned PDF) fall back to the bytes: never "same text".
    assert not same_text("", "")


async def test_platform_only_feature_is_hidden_and_refused_for_workspaces(
    tenant_a: TenantContext,
) -> None:
    import pytest

    from app.core.ai_features import PLATFORM_ONLY_FEATURES
    from app.core.exceptions import NotFoundError
    from app.services.ai_feature_service import AIFeatureService
    from app.services.platform_ops_service import PlatformOpsService
    from tests.ai_switches import deployment
    from tests.services.test_ai_feature_service import FakeRepo, Recorder

    assert AIFeature.REGULATORY_WATCH in PLATFORM_ONLY_FEATURES

    def svc(ctx: TenantContext) -> AIFeatureService:
        return AIFeatureService(ctx, FakeRepo(), Recorder(), Recorder(), deployment=deployment())  # type: ignore[arg-type]

    tenant = svc(tenant_a)
    keys = [f.key for f in (await tenant.overview()).features]
    assert AIFeature.REGULATORY_WATCH not in keys
    assert AIFeature.SMART_INBOX in keys
    for enabled in (True, False):
        with pytest.raises(NotFoundError) as exc:
            await tenant.set("regulatory_watch", enabled)
        assert exc.value.details == {"code": "ai_feature_unknown"}

    platform = svc(PlatformOpsService.platform_context())
    assert AIFeature.REGULATORY_WATCH in [f.key for f in (await platform.overview()).features]
    view = await platform.set("regulatory_watch", False)
    row = next(f for f in view.features if f.key is AIFeature.REGULATORY_WATCH)
    assert row.workspace_enabled is False
