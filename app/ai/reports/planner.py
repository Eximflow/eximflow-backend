"""A question about the business, answered as a catalogue report plus filters (ADR 0456, #99).

The model only picks among the reports this caller may open (`offered_catalogue`), as a typed
`ReportQuery`. There is no SQL path and no data in the answer: `convert` turns every filter,
group-by and sort the model returned into the report's own `parse_filters` / `parse_group` /
`parse_sort` input and validates each item alone, so a refused item is dropped with a reason and
the rest stands. The confidence is set here from what the validator kept, never by the model.
"""

from __future__ import annotations

import json
import re
import secrets
import uuid
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date

from app.ai.readers.base import UntrustedText, content_ref, wrap_untrusted
from app.ai.router.router import ModelRouter, RunContext
from app.ai.router.selector import narrow_choices
from app.ai.schemas.report_query import ReportFilterValue, ReportQuery
from app.clients.llm.base import LLMMessage, TextPart
from app.core import copy
from app.core.ai_assist_constants import ReportQuestionStatus
from app.core.exceptions import ValidationFailedError
from app.core.report_constants import FilterType, ReportKey
from app.core.reports import (
    FilterValue,
    Report,
    ReportRequest,
    parse_filters,
    parse_group,
    parse_sort,
)
from app.core.tenancy import TenantContext

TASK = "report_query_plan"
MAX_ALTERNATIVES = 3
# Filters on a record id: the model can't know ids, so they are never offered.
ID_FILTERS = frozenset({FilterType.PARTY, FilterType.PRODUCT, FilterType.SHIPMENT, FilterType.USER})

# Reason codes of a dropped item.
NOT_OFFERED = "not_offered"
DUPLICATE = "duplicate"
INVALID_FILTER = "invalid_filter"
UNKNOWN_FILTER = "unknown_filter"
UNKNOWN_GROUP = "unknown_group"
UNKNOWN_SORT = "unknown_sort"
NOT_A_NUMBER_FILTER = "not_a_number_filter"


@dataclass(frozen=True, slots=True)
class Dropped:
    key: str  # a filter key, or "group_by" / "sort"
    reason: str


@dataclass(frozen=True, slots=True)
class Alternative:
    report_key: ReportKey
    title: str
    explanation: str


@dataclass(frozen=True, slots=True)
class CheckedQuery:
    """The model's answer as code accepts it."""

    status: ReportQuestionStatus
    report_key: ReportKey | None
    filters: dict[str, object]
    group_by: str | None
    sort: str | None
    explanation: str
    confidence: float
    alternatives: tuple[Alternative, ...] = ()
    dropped: tuple[Dropped, ...] = ()
    # The report as offered, when answered (its title).
    title: str | None = None


@dataclass(frozen=True, slots=True)
class PlanOutcome:
    checked: CheckedQuery
    ai_run_id: uuid.UUID | None = None


# ---------------------------------------------------------------- what the model is offered


def offered_catalogue(reports: Mapping[ReportKey, Report]) -> str:
    """The reports as compact, deterministic JSON: key, title, description, the filters the model
    may use (id-typed ones left out, option codes only), group-bys, sortable columns, default sort."""
    items: list[dict[str, object]] = []
    for key in sorted(reports, key=lambda k: k.value):
        report = reports[key]
        filters: list[dict[str, object]] = []
        for f in report.filters:
            if f.type in ID_FILTERS:
                continue
            line: dict[str, object] = {
                "key": f.key,
                "label": f.title,
                "type": f.type.value,
                "parameter": f.parameter,
                "multiple": f.type is FilterType.ENUM and (f.multiple or not f.parameter),
            }
            if f.options is not None:
                line["options"] = list(f.options)
            filters.append(line)
        item: dict[str, object] = {
            "key": key.value,
            "title": report.title,
            "description": report.description,
            "filters": filters,
            "group_by": [g.key for g in report.groups],
            "sort": [c.key for c in report.columns if c.sortable],
        }
        if report.column(report.default_sort.column) is not None:
            item["default_sort"] = str(report.default_sort)
        items.append(item)
    return json.dumps(items, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


# ---------------------------------------------------------------- validation of the answer


def _failure_code(error: ValidationFailedError, fallback: str) -> str:
    code = (error.details or {}).get("code")
    return code if code in {INVALID_FILTER, UNKNOWN_FILTER} else fallback


def _raw_value(report: Report, key: str, value: object) -> tuple[object | None, str | None]:
    """The model's value as `parse_filters` takes it, or the reason it is refused (never both).

    Booleans are checked before numbers (`True` is an `int`). Numbers are always refused: no
    catalogue filter takes one, and money is never compared as a float."""
    spec = report.filter(key)
    assert spec is not None
    if isinstance(value, bool):
        return (value, None) if spec.type is FilterType.FLAG else (None, INVALID_FILTER)
    if isinstance(value, int | float):
        return None, NOT_A_NUMBER_FILTER
    match spec.type:
        case FilterType.ENUM:
            if isinstance(value, str) or (
                isinstance(value, list) and all(isinstance(v, str) for v in value)
            ):
                return value, None
        case FilterType.DATE_RANGE:
            if (
                isinstance(value, list)
                and len(value) == 2
                and all(isinstance(v, str) for v in value)
            ):
                start, end = value
                return {k: v for k, v in (("from", start), ("to", end)) if v}, None
        case FilterType.CURRENCY | FilterType.COUNTRY | FilterType.PORT | FilterType.TEXT:
            if isinstance(value, str):
                return value, None
        case _:
            pass
    return None, INVALID_FILTER


def _check_filters(
    report: Report, filters: list[ReportFilterValue]
) -> tuple[dict[str, FilterValue], list[Dropped]]:
    dropped: list[Dropped] = []
    candidates: list[ReportFilterValue] = []
    for item in filters:
        spec = report.filter(item.key)
        if spec is None:
            dropped.append(Dropped(item.key, UNKNOWN_FILTER))
        elif spec.type in ID_FILTERS:
            dropped.append(Dropped(item.key, NOT_OFFERED))
        elif item.value is not None:
            candidates.append(item)
    seen = Counter(i.key for i in candidates)
    parsed: dict[str, FilterValue] = {}
    for item in candidates:
        if seen[item.key] > 1:
            dropped.append(Dropped(item.key, DUPLICATE))
            continue
        raw, reason = _raw_value(report, item.key, item.value)
        if reason is not None:
            dropped.append(Dropped(item.key, reason))
            continue
        try:
            # Each filter alone, so one bad value never spoils the others.
            parsed.update(parse_filters(report, {item.key: raw}))
        except ValidationFailedError as error:
            dropped.append(Dropped(item.key, _failure_code(error, INVALID_FILTER)))
    return parsed, dropped


def confidence_of(*, dropped: bool, alternatives: int) -> float:
    """The validator's confidence for an answered question: 1.0 when everything the model
    proposed was kept and nothing else was offered, 0.75 with alternatives, 0.5 after a drop."""
    if dropped:
        return 0.5
    return 0.75 if alternatives else 1.0


def _alternatives(
    output: ReportQuery, reports: Mapping[ReportKey, Report], answered: ReportKey | None
) -> tuple[Alternative, ...]:
    out: list[Alternative] = []
    seen: set[ReportKey] = set() if answered is None else {answered}
    for alt in output.alternatives:
        try:
            key = ReportKey(alt.report_key)
        except ValueError:
            continue
        if key not in reports or key in seen:
            continue
        seen.add(key)
        out.append(Alternative(key, reports[key].title, alt.explanation))
        if len(out) == MAX_ALTERNATIVES:
            break
    return tuple(out)


def unsupported(explanation: str, alternatives: tuple[Alternative, ...] = ()) -> CheckedQuery:
    return CheckedQuery(
        status=ReportQuestionStatus.UNSUPPORTED,
        report_key=None,
        filters={},
        group_by=None,
        sort=None,
        explanation=explanation,
        confidence=0.0,
        alternatives=alternatives,
    )


def failed() -> CheckedQuery:
    return CheckedQuery(
        status=ReportQuestionStatus.FAILED,
        report_key=None,
        filters={},
        group_by=None,
        sort=None,
        explanation=copy.REPORT_QUESTIONS["failed"],
        confidence=0.0,
    )


def convert(
    output: ReportQuery, reports: Mapping[ReportKey, Report], *, question: str = ""
) -> CheckedQuery:
    """The model's `ReportQuery` as a checked answer. `reports` are the reports as offered to this
    caller (resolved for the pack, narrowed to what they see)."""
    if output.report_key is None:
        return unsupported(output.explanation, _alternatives(output, reports, None))
    try:
        key = ReportKey(output.report_key)
    except ValueError:
        return failed()
    report = reports.get(key)
    if report is None:
        return failed()
    filters, dropped = _check_filters(report, output.filters)
    group_by: str | None = None
    if output.group_by:
        try:
            group = parse_group(report, output.group_by)
            group_by = group.key if group is not None else None
        except ValidationFailedError:
            dropped.append(Dropped("group_by", UNKNOWN_GROUP))
    sort: str | None = None
    sort_column = None
    if output.sort:
        try:
            requested = output.sort
            # Only change an unqualified balance ranking. Preserve explicit conversions.
            if (
                question
                and output.report_key == "order-book"
                and requested.lstrip("-") == "balance_value_base"
                and re.search(r"\bbalances?\b", question, re.I)
                and not re.search(
                    r"\b(base|converted?|conversion|currency|equivalent|in [a-z]{3})\b",
                    question,
                    re.I,
                )
            ):
                requested = requested.removesuffix("_base")
            sort_column = parse_sort(report, requested)
            sort = str(sort_column)
        except ValidationFailedError:
            dropped.append(Dropped("sort", UNKNOWN_SORT))
    # The canonical filters, exactly as an export or a saved view stores them.
    request = ReportRequest(report, filters, None, report.default_sort)
    alternatives = _alternatives(output, reports, key)
    return CheckedQuery(
        status=ReportQuestionStatus.ANSWERED,
        report_key=key,
        filters=request.filters_json(),
        group_by=group_by,
        sort=sort,
        explanation=output.explanation,
        confidence=confidence_of(dropped=bool(dropped), alternatives=len(alternatives)),
        alternatives=alternatives,
        dropped=tuple(dropped),
        title=report.title,
    )


# ---------------------------------------------------------------- the model call


INSTRUCTION = (
    "Answer with the JSON object: the report that answers the question, its filters, group_by "
    "and sort, one plain sentence of explanation and up to 3 alternatives."
)


def build_message(
    *,
    catalogue: str,
    question: str,
    today: date,
    time_zone: str,
    base_currency: str,
    fiscal_year_start_month: int,
    nonce: str,
) -> LLMMessage:
    """One user message: trusted catalogue and facts, the question as an untrusted data block."""
    trusted = (
        f"Report catalogue (JSON):\n{catalogue}\n\n"
        f"Today: {today.isoformat()}\n"
        f"Time zone: {time_zone}\n"
        f"Base currency: {base_currency}\n"
        f"Fiscal year starts in month: {fiscal_year_start_month}"
    )
    block = wrap_untrusted(UntrustedText(text=question, source="question"), nonce)
    return LLMMessage("user", (TextPart(trusted), TextPart(block), TextPart(INSTRUCTION)))


class ReportQueryPlanner:
    """Holds the router; one `plan` call per question."""

    def __init__(self, router: ModelRouter) -> None:
        self._router = router

    async def plan(
        self,
        ctx: TenantContext,
        question: str,
        *,
        reports: Mapping[ReportKey, Report],
        today: date,
        time_zone: str,
        base_currency: str,
        fiscal_year_start_month: int,
    ) -> PlanOutcome:
        if not reports:
            return PlanOutcome(unsupported(copy.REPORT_QUESTIONS["no_report"]))
        keys = sorted(k.value for k in reports)
        item = UntrustedText(text=question, source="question")
        message = build_message(
            catalogue=offered_catalogue(reports),
            question=question,
            today=today,
            time_zone=time_zone,
            base_currency=base_currency,
            fiscal_year_start_month=fiscal_year_start_month,
            nonce=secrets.token_hex(8),
        )
        result = await self._router.run(
            ctx,
            TASK,
            messages=[message],
            output_type=narrow_choices(
                ReportQuery, {"report_key": keys, "alternatives.report_key": keys}
            ),
            meta=RunContext(
                workflow="report_questions",
                node="plan",
                input_refs={"question": content_ref(item)},
            ),
        )
        run_id = result.run.id
        if not result.ok or result.output is None:
            return PlanOutcome(failed(), run_id)
        return PlanOutcome(convert(result.output, reports, question=question), run_id)
