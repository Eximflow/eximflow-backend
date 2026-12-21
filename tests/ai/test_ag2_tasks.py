"""AG2 router tasks, output schemas and stub prompts (#588)."""

from __future__ import annotations

import contextlib
from decimal import Decimal

import pytest
from pydantic import BaseModel, ValidationError

from app.ai.prompts.registry import get_prompt_registry
from app.ai.router.config import get_router_config
from app.ai.router.selector import narrow_choices
from app.ai.schemas import resolve_output_schema
from app.ai.schemas.form_draft import FormDraft, FormDraftField
from app.ai.schemas.hs_suggestions import HsSuggestions
from app.ai.schemas.report_query import ReportQuery
from app.core.ai_features import AIFeature, FeatureReason
from app.core.config import get_settings
from app.core.tenancy import TenantContext
from app.services.ai_run_service import AIRunService
from evals.suites.ai_off import TaskOutcome, drive_every_task
from tests.ai_switches import StubFeatures
from tests.evals.test_ai_off import build, every_mode, no_database

SONNET = "claude-sonnet-5-5"
SONNET_FALLBACKS = ["gpt-6.1-terra", "gemini-3.8-flash"]

# task -> (tier, feature, schema, effort, max_tokens, timeout_s, ceiling, sonnet override)
PLAN = {
    "desk_plan_documentation": ("fast", "documentation_desk", "desk_selection.v1", "low", 2048, 30, "0.05", True),
    "desk_plan_logistics": ("fast", "logistics_desk", "desk_selection.v1", "low", 2048, 30, "0.05", True),
    "desk_plan_collections": ("fast", "collections_desk", "desk_selection.v1", "low", 2048, 30, "0.05", True),
    "desk_plan_sales": ("fast", "sales_desk", "desk_selection.v1", "low", 2048, 30, "0.05", True),
    "form_draft_text": ("fast", "form_drafts", "form_draft.v1", "low", 8192, 90, "0.20", True),
    "form_draft_vision": ("fast", "form_drafts", "form_draft.v1", "medium", 8192, 180, "0.15", False),
    "hs_suggest": ("fast", "form_drafts", "hs_suggestions.v1", "medium", 2048, 90, "0.05", False),
    "report_query_plan": ("decide", "report_questions", "report_query.v1", "low", 2048, 30, "0.02", False),
}  # fmt: skip

STUB_OWNERS = {
    "desk_plan_logistics": "#81",
    "desk_plan_collections": "#82",
    "desk_plan_sales": "#83",
    "form_draft_text": "#94",
    "form_draft_vision": "#94",
}


def test_ac1_eight_tasks_as_planned() -> None:
    cfg = get_router_config()
    for name, (
        tier,
        feature,
        schema,
        effort,
        max_tokens,
        timeout,
        ceiling,
        override,
    ) in PLAN.items():
        spec = cfg.task(name)
        assert spec.tier is not None, name
        assert spec.tier.value == tier, name
        assert spec.feature is AIFeature(feature), name
        assert spec.mode == "structured", name
        assert spec.prompt_version == {
            "report_query_plan": "v3",
            "form_draft_text": "v3",
            "form_draft_vision": "v2",
        }.get(name, "v1"), name
        assert spec.output_schema == schema, name
        assert spec.effort == effort, name
        assert spec.max_tokens == max_tokens, name
        assert spec.timeout_s == timeout, name
        assert spec.cost_ceiling_usd == Decimal(ceiling), name
        assert spec.second_opinion is False, name
        assert spec.allow_bank_details is False, name
        assert spec.temperature is None, name
        if override:
            assert cfg.candidates(name) == [SONNET, *SONNET_FALLBACKS], name
    assert cfg.candidates("desk_plan_sales")[0] == "claude-sonnet-5-5"
    low_cost = ["gemini-3.5-flash-lite", "gpt-6-luna", "claude-haiku-5-5"]
    assert cfg.candidates("hs_suggest") == low_cost
    assert cfg.candidates("form_draft_vision") == low_cost  # #625
    assert cfg.candidates("report_query_plan")[0] == "claude-haiku-5-5"
    assert list(cfg.candidates("report_query_plan")) == [
        "claude-haiku-5-5",
        "gemini-3.5-flash-lite",
        "gpt-6-luna",
    ]


def test_ac2_prompts_and_schemas_resolve() -> None:
    cfg = get_router_config()
    prompts = get_prompt_registry()
    for name, plan in PLAN.items():
        schema_name = plan[2]
        prompt = prompts.get(name, "v1")
        assert prompt.output_schema == schema_name == cfg.task(name).output_schema
        model = resolve_output_schema(schema_name)
        assert model.model_config.get("extra") == "forbid"
        assert "agent" not in prompt.body.lower(), name
        assert "agent" not in prompt.description.lower(), name
        if name in STUB_OWNERS:
            assert f"<!-- v1 stub from #588; replaced by {STUB_OWNERS[name]} -->" in prompt.body, (
                name
            )
            assert prompt.body.lstrip().startswith("<!-- v1 stub from #588"), name


VALID_FORM_DRAFT = {
    "fields": [
        {
            "path": "lines.0.quantity",
            "value": "1200",
            "confidence": 0.93,
            "evidence": [{"source_ref": "msg_1", "page": None, "quote": "Qty: 1,200 cartons"}],
            "reasoning": None,
        }
    ],
    "missing": ["lines.0.unit_price", "incoterm"],
}
VALID_HS = {
    "suggestions": [
        {
            "code": "847130",
            "reason": "Portable laptop under 10 kg",
            "confidence": 0.82,
            "quote": "14-inch laptop, 1.4 kg",
        }
    ]
}
VALID_REPORT = {
    "report_key": "receivables_ageing",
    "filters": [{"key": "country", "value": "DE"}, {"key": "overdue_days_min", "value": 60}],
    "group_by": "party",
    "sort": "-overdue_amount",
    "explanation": "Receivables ageing for German buyers, 60 or more days overdue.",
    "alternatives": [{"report_key": "order_book", "explanation": "Open orders."}],
}


def test_ac3_schemas_validate_and_refuse() -> None:
    FormDraft.model_validate(VALID_FORM_DRAFT)
    HsSuggestions.model_validate(VALID_HS)
    ReportQuery.model_validate(VALID_REPORT)
    # Edge cases from the ticket.
    ReportQuery.model_validate(
        {
            "report_key": None,
            "filters": [],
            "explanation": "No report answers this.",
            "alternatives": [],
        }
    )
    FormDraft.model_validate({"fields": [], "missing": ["a", "b"]})

    def refused(model: type[BaseModel], data: dict[str, object]) -> None:
        with pytest.raises(ValidationError):
            model.model_validate(data)

    for model, valid in (
        (FormDraft, VALID_FORM_DRAFT),
        (HsSuggestions, VALID_HS),
        (ReportQuery, VALID_REPORT),
    ):
        refused(model, {**valid, "status": "auto_accept"})

    bad_conf = {**VALID_FORM_DRAFT["fields"][0], "confidence": 1.2}  # type: ignore[index]
    refused(FormDraft, {"fields": [bad_conf], "missing": []})
    long_value = {**VALID_FORM_DRAFT["fields"][0], "value": "x" * 2001}  # type: ignore[index]
    refused(FormDraft, {"fields": [long_value], "missing": []})
    with pytest.raises(ValidationError):
        FormDraftField.model_validate(long_value)

    one = VALID_HS["suggestions"][0]
    refused(HsSuggestions, {"suggestions": [{**one, "code": "8471.30"}]})
    refused(HsSuggestions, {"suggestions": [{**one, "confidence": 1.2}]})
    refused(HsSuggestions, {"suggestions": [one, one, one, one]})


def test_ac4_per_call_narrowing() -> None:
    narrowed = narrow_choices(ReportQuery, {"report_key": ["receivables_ageing", "order_book"]})
    ok = narrowed.model_validate({**VALID_REPORT, "report_key": "order_book"})
    assert ok.report_key == "order_book"
    with pytest.raises(ValidationError):
        narrowed.model_validate({**VALID_REPORT, "report_key": "sql"})
    assert narrowed.model_validate({**VALID_REPORT, "report_key": None}).report_key is None

    draft = narrow_choices(FormDraft, {"fields.path": ["lines.0.quantity"]})
    draft.model_validate(VALID_FORM_DRAFT)
    other = {**VALID_FORM_DRAFT["fields"][0], "path": "incoterm"}  # type: ignore[index]
    with pytest.raises(ValidationError):
        draft.model_validate({"fields": [other], "missing": []})


async def test_ac5_ai_off_never_calls_a_model(
    monkeypatch: pytest.MonkeyPatch,
    tenant_a: TenantContext,
) -> None:
    monkeypatch.setenv("AI_ENABLED", "false")
    get_settings.cache_clear()
    try:
        await _ai_off_case(tenant_a)
    finally:
        monkeypatch.delenv("AI_ENABLED")
        get_settings.cache_clear()


def _assert_disabled(outcomes: list[TaskOutcome], reason: FeatureReason) -> None:
    for o in outcomes:
        assert o.refused_cleanly, o
        assert o.error is not None
        assert o.error.details is not None
        assert o.error.details["code"] == "ai_feature_disabled", o
        assert o.error.details["reason"] == reason.value, o


async def _ai_off_case(tenant_a: TenantContext) -> None:
    assert get_settings().ai_enabled is False
    cfg = every_mode(get_router_config())
    names = sorted(PLAN)
    router, providers, speech, recorder = build(cfg, AIRunService(no_database))
    outcomes = await drive_every_task(
        router, tenant_a, providers=providers, speech=speech, recorder=recorder, tasks=names
    )
    assert {o.task for o in outcomes} == set(names)
    _assert_disabled(outcomes, FeatureReason.AI_OFF_FOR_DEPLOYMENT)
    assert all(p.calls == [] for p in providers.values())
    assert recorder.started == recorder.calls == 0


async def test_ac5_feature_off_never_calls_a_model(tenant_a: TenantContext) -> None:
    cfg = every_mode(get_router_config())
    router, providers, speech, recorder = build(cfg, StubFeatures(off=[AIFeature.REPORT_QUESTIONS]))
    names = sorted(PLAN)
    # Positive control: the other seven reached the fake provider.
    for name in names:
        if name == "report_query_plan":
            continue
        before = sum(len(p.calls) for p in providers.values())
        with contextlib.suppress(Exception):  # the fake's canned reply may not fit the schema
            await drive_every_task(
                router,
                tenant_a,
                providers=providers,
                speech=speech,
                recorder=recorder,
                tasks=[name],
            )
        assert sum(len(p.calls) for p in providers.values()) > before, name
    [off] = await drive_every_task(
        router,
        tenant_a,
        providers=providers,
        speech=speech,
        recorder=recorder,
        tasks=["report_query_plan"],
    )
    assert off.provider_calls == 0
    _assert_disabled([off], FeatureReason.FEATURE_OFF_FOR_WORKSPACE)
