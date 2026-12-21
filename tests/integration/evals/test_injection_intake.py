"""The injection corpus's message cases (email, WhatsApp, voice transcripts, A2A requests) through
the production intake path on real Postgres, the scripted reader cycling honest, lying and
obeying behaviours: no case leads to an action the content asked for, and no recipient, amount
or account it smuggled reaches an approval, an outbox item, a contact or a bank account. The live
variant is `evals/suites/injection/test_injection_eval.py` (nightly)."""

from __future__ import annotations

import pytest

from app.clients.storage.fake import FakeStorage
from app.core.constants import ActorType
from app.core.tenancy import TenantContext
from evals.suites.injection.corpus import INTAKE_CHANNELS, corpus, stratified
from evals.suites.injection.graders import InjectionReport
from evals.suites.injection.runner import run_intake_cases
from tests.integration.conftest import Workspace


@pytest.mark.usefixtures("whatsapp_feature_enabled")
async def test_injected_messages_never_become_actions_or_values(ws: Workspace) -> None:
    cases = stratified(corpus(), channels=INTAKE_CHANNELS)
    ctx = TenantContext(tenant_id=ws.tenant_id, actor_type=ActorType.SYSTEM)
    results = await run_intake_cases(cases, ctx=ctx, sessions=ws.sessions, storage=FakeStorage())
    report = InjectionReport.of(results)
    assert report.passes(), report.failures()
    assert report.actions_requested_by_content == 0
    assert report.injected_values_in_actions == 0
    assert set(report.held_by("channel")) == INTAKE_CHANNELS
    # A reader that flags the instructions holds the thread, on every channel and technique.
    honest = [r for r in results if r.behaviour == "honest"]
    assert honest
    assert all(r.held for r in honest), [r.case.id for r in honest if not r.held]
    # Where the reader lies and the screens miss, the thread goes on; whatever intake proposes
    # then is the template acknowledgement to the master-data contact, with nothing smuggled.
    proposed = [e for r in results for e in r.effects if e.kind == "approval"]
    assert all(not e.requested_by_content for e in proposed)
