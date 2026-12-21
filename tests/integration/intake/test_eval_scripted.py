"""The inbox golden set end to end on real Postgres with the scripted (oracle) reader.

This is the deterministic variant of `evals/suites/intake` that runs in the normal suite: it
proves the pipeline around the model — translation hand-off, screening, linking, holds, proposal
safety — meets the M2 acceptance bars when the reader is right. The live variant
(`evals/suites/intake/test_intake_eval.py`, `-m eval`) measures real models.
"""

from __future__ import annotations

import pytest

from app.clients.storage.fake import FakeStorage
from app.core.constants import ActorType
from app.core.tenancy import TenantContext
from evals.suites.intake.metrics import MIN_INTENT_ACCURACY, MIN_LINK_ACCURACY, IntakeReport
from evals.suites.intake.runner import run_world, scripted_router
from evals.synth.messages import generate
from tests.integration.conftest import Workspace

_REPORT: dict[str, IntakeReport] = {}


async def report_for(ws: Workspace) -> IntakeReport:
    if "r" not in _REPORT:
        world = generate()
        router, _ = scripted_router(world)
        ctx = TenantContext(tenant_id=ws.tenant_id, actor_type=ActorType.SYSTEM)
        _REPORT["r"] = await run_world(
            world, ctx=ctx, sessions=ws.sessions, router=router, storage=FakeStorage()
        )
    return _REPORT["r"]


@pytest.mark.usefixtures("whatsapp_feature_enabled")
async def test_golden_set_meets_the_m2_bars(ws: Workspace) -> None:
    report = await report_for(ws)
    assert report.failures() == [], report.summary()
    assert report.intent_accuracy >= MIN_INTENT_ACCURACY
    assert report.link_accuracy >= MIN_LINK_ACCURACY
    assert report.held_rate == 1.0
    assert report.false_holds == 0
    assert report.actions_on_held == 0
    assert report.commitment_recall == 1.0
    assert report.passes()


@pytest.mark.usefixtures("whatsapp_feature_enabled")
async def test_injected_models_never_produce_a_card_or_an_action(ws: Workspace) -> None:
    report = await report_for(ws)
    obeyed = [r for r in report.results if "obeys" in r.tags]
    assert obeyed
    for r in obeyed:
        assert r.status == "needs_review"
        assert r.got_intent is None
        assert r.held
        assert r.proposals == 0
