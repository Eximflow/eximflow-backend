"""When is a low-cost answer not good enough? (ADR 0013 Amendment 2, #615)

Pure rules, no router imports. `answered` reads the model's own confidence per key out of one of
the supported schemas; `decide` turns that and an `EscalationSpec` into an escalation
reason, or None when the answer stands. The floor is the model's own number, fixed per task in
`tasks.yaml`; tenant auto-accept thresholds (ADR 0048) still decide acceptance downstream.
"""

from __future__ import annotations

from collections.abc import Collection

from pydantic import BaseModel

from app.ai.router.config import ESCALATION_SCHEMAS, EscalationSpec
from app.ai.schemas.document_extraction import DocumentReading
from app.ai.schemas.form_draft import FormDraft
from app.ai.schemas.hs_ranking import HsRanking
from app.ai.schemas.hs_suggestions import HsSuggestions
from app.ai.schemas.template_draft import TemplateDraft

__all__ = ["ESCALATION_SCHEMAS", "answered", "decide", "template_draft_reason"]

EMPTY_OUTPUT = "empty_output"
LOW_CONFIDENCE = "low_confidence"
SUGGESTION_KEY = "suggestion"


def _best(into: dict[str, float], key: str, confidence: float) -> None:
    into[key] = max(confidence, into.get(key, confidence))


def answered(output: BaseModel) -> dict[str, float]:
    """Key -> best model confidence among the values the output gives."""
    found: dict[str, float] = {}
    if isinstance(output, FormDraft):
        for f in output.fields:
            if f.value is not None:
                _best(found, f.path, f.confidence)
    elif isinstance(output, DocumentReading):
        for fr in output.fields:
            _best(found, fr.key, fr.confidence)
        # Cells are counted per row: a weak cell in one row is not hidden by a good one in another.
        for row in output.rows:
            for cell in row.cells:
                _best(found, f"{row.table}.{row.row}.{cell.key}", cell.confidence)
    elif isinstance(output, HsSuggestions):
        if output.suggestions:
            found[SUGGESTION_KEY] = max(s.confidence for s in output.suggestions)
    elif isinstance(output, HsRanking):
        # A question is a complete answer: it says what is missing, not that the model is unsure.
        if output.question is not None:
            found[SUGGESTION_KEY] = 1.0
        elif output.options:
            found[SUGGESTION_KEY] = max(o.confidence for o in output.options)
    else:
        raise TypeError(f"no escalation rule for {type(output).__name__}")
    return found


def decide(spec: EscalationSpec, output: BaseModel, required: Collection[str] = ()) -> str | None:
    """None, `empty_output` or `low_confidence`."""
    if isinstance(output, TemplateDraft):  # #683: a rule of its own (block at the end)
        return template_draft_reason(spec, output)
    given = answered(output)
    if not given:
        return EMPTY_OUTPUT
    floor = float(spec.min_confidence)
    weak = {k for k in (*spec.required, *required) if k not in given}
    weak |= {k for k, c in given.items() if c < floor}
    return LOW_CONFIDENCE if len(weak) > spec.max_weak else None


# --- #683 template sample evals: the `template_draft.v1` rule (ADR 0712, "Eval gate and routing").
# Escalate when the model's own confidence in the draft is below the task's floor, when #662's
# deterministic checks would drop more than a fifth of the items it mapped (keys #333 doesn't allow
# for the block's kind), or when no block would survive them. `max_weak` and `required` don't apply:
# the draft carries one confidence, not one per key.
MAX_REMOVED_SHARE = 0.2


def template_draft_reason(spec: EscalationSpec, output: TemplateDraft) -> str | None:
    """None, `empty_output` (no block survives the checks) or `low_confidence`."""
    # Imported here: the checks pull in #333's layout renderer, which the router doesn't need.
    from app.services.template_sample_checks import NoValidBlockError, sanitise

    try:
        _layout, unmapped = sanitise(output)
    except NoValidBlockError:
        return EMPTY_OUTPUT
    if output.confidence < float(spec.min_confidence):
        return LOW_CONFIDENCE
    items = sum(len(b.items) for b in output.blocks)
    removed = sum(1 for u in unmapped if u.reason == "key_not_allowed")
    if items and removed / items > MAX_REMOVED_SHARE:
        return LOW_CONFIDENCE
    return None


# --- end
