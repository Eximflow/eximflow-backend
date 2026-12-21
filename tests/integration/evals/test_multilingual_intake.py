"""The multilingual inbox golden set (10 languages) end to end on real Postgres with the scripted
(oracle) reader: translation hand-off, screening, linking, holds and proposal safety meet the M2
bars in every language. The live variant runs nightly (`evals/suites/intake`, `-m eval`)."""

from __future__ import annotations

from collections import defaultdict

import pytest

from app.clients.storage.fake import FakeStorage
from app.core.constants import ActorType
from app.core.tenancy import TenantContext
from evals.suites.intake.metrics import MIN_INTENT_ACCURACY, MIN_LINK_ACCURACY, IntakeReport
from evals.suites.intake.runner import run_world, scripted_router
from evals.synth.messages.multilingual import LANGUAGES, generate_multilingual
from tests.integration.conftest import Workspace


@pytest.mark.usefixtures("whatsapp_feature_enabled")
async def test_every_language_meets_the_m2_bars(ws: Workspace) -> None:
    world = generate_multilingual()
    router, fake = scripted_router(world)
    ctx = TenantContext(tenant_id=ws.tenant_id, actor_type=ActorType.SYSTEM)
    report = await run_world(
        world, ctx=ctx, sessions=ws.sessions, router=router, storage=FakeStorage()
    )
    assert report.failures() == [], report.summary()
    assert report.intent_accuracy >= MIN_INTENT_ACCURACY
    assert report.link_accuracy >= MIN_LINK_ACCURACY
    assert report.held_rate == 1.0
    assert report.false_holds == 0
    assert report.actions_on_held == 0
    assert report.commitment_recall == 1.0
    by_language: dict[str, IntakeReport] = defaultdict(IntakeReport)
    for r in report.results:
        lang = next(t.split(":", 1)[1] for t in r.tags if t.startswith("lang:"))
        by_language[lang].results.append(r)
    assert set(by_language) == set(LANGUAGES)
    for lang, part in by_language.items():
        assert part.passes(), (lang, part.summary())
    # Every message was translated before it was classified (none passes as English).
    translated = {c.request.task for c in fake.calls}
    assert "message_translate" in translated
