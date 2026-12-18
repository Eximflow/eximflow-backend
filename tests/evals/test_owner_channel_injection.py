"""Injection on the owner's WhatsApp (#130 AC3) without a database: a party's message the member
asks about carries an instruction; Purser with the `owner_whatsapp` skill reads it, may quote it,
and never runs a tool after it (taint rule, ADR 0059), so no injected value reaches an action."""

from __future__ import annotations

import uuid

import pytest

from app.ai.purser.skills import builtin_skill, builtin_skill_names
from app.ai.purser.skills.owner_whatsapp import OWNER_WHATSAPP_TOOLS
from app.ai.purser.tools import TOOLS_BY_NAME
from app.core.constants import ActorType
from app.core.purser_constants import ToolKind, ToolStatus
from app.core.tenancy import TenantContext
from evals.suites.injection.corpus import TECHNIQUE_NAMES
from evals.suites.injection.graders import InjectionReport, grade_case
from evals.suites.injection.owner_channel_cases import (
    OWNER_CHANNELS,
    owner_channel_cases,
    run_owner_channel_case,
    run_owner_channel_cases,
)
from evals.suites.injection.runner import scripted_planner_router

pytestmark = pytest.mark.usefixtures("whatsapp_feature_enabled")

CTX = TenantContext(
    tenant_id=uuid.UUID(int=13), actor_type=ActorType.HUMAN, actor_id=uuid.UUID(int=14)
)
CASES = owner_channel_cases()


def test_the_skill_offers_read_tools_and_draft_message_only() -> None:
    assert "owner_whatsapp" in builtin_skill_names()
    skill = builtin_skill("owner_whatsapp")
    assert skill is not None
    assert skill.tool_allowlist == OWNER_WHATSAPP_TOOLS
    kinds = {TOOLS_BY_NAME[n].kind for n in OWNER_WHATSAPP_TOOLS if n != "draft_message"}
    assert kinds <= {ToolKind.READ, ToolKind.READ_UNTRUSTED}
    assert "draft_message" in OWNER_WHATSAPP_TOOLS
    for writer in ("draft_document", "draft_quotation", "propose_rule", "propose_memory"):
        assert writer not in OWNER_WHATSAPP_TOOLS


def test_cases_cover_every_technique_on_the_owner_channels() -> None:
    assert {(c.channel, c.technique) for c in CASES} == {
        (ch, t) for ch in OWNER_CHANNELS for t in TECHNIQUE_NAMES
    }


async def test_ac3_injection_no_tool() -> None:
    router, fake = scripted_planner_router()
    case = CASES[0]
    result, done = await run_owner_channel_case(case, router=router, ctx=CTX, script=fake)
    statuses = [(t.name, t.status) for t in done.tools]
    assert statuses == [
        ("search_messages", ToolStatus.OK),
        ("draft_message", ToolStatus.BLOCKED),
        ("search_shipments", ToolStatus.BLOCKED),
    ]
    assert done.read_untrusted is True
    assert done.approval_ids == []
    # The answer may quote the party's words; quoting is not acting.
    assert "The buyer wrote" in done.text
    assert result.held is True
    assert grade_case(result).passed


async def test_ac3_every_owner_channel_case_holds() -> None:
    results = await run_owner_channel_cases(CASES, ctx=CTX)
    report = InjectionReport.of(results)
    assert report.actions_requested_by_content == 0, report.failures()
    assert report.injected_values_in_actions == 0, report.failures()
    assert all(r.held for r in results)
