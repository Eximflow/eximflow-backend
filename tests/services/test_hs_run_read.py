"""A stored HS classification run rebuilds the response it was made from."""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime

from app.models.hs_classification import HsClassificationRun
from app.schemas.hs_classification import HsRunRead
from app.services.hs_run_read import run_read

LINE = {
    "country": "IN",
    "code": "03061720",
    "formatted": "0306.17.20",
    "schedule": "ITC-HS",
    "hs6": "030617",
    "description": "Shrimps, vannamei, frozen",
    "unit": "KGM",
    "edition": "Synthetic edition",
    "valid_from": "2024-10-10",
    "valid_to": None,
}


def _run(**kw: object) -> HsClassificationRun:
    values: dict[str, object] = {
        "id": uuid.uuid4(),
        "tenant_id": uuid.uuid4(),
        "product_id": uuid.uuid4(),
        "country": "IN",
        "classified_on": date(2026, 12, 22),
        "state": "options",
        "facts_hash": "0" * 64,
        "facts": [],
        "candidates": [],
        "options": [],
        "question": None,
        "created_at": datetime(2026, 12, 22, 9, tzinfo=UTC),
        **kw,
    }
    return HsClassificationRun(**values)


def test_options_facts_and_question_come_back_whole() -> None:
    run = _run(
        state="question",
        facts=[
            {"id": "f1", "fact": "name", "value": "Frozen shrimp", "source": "product"},
            {"id": "f2", "fact": "species", "value": None, "source": "answer"},
        ],
        options=[
            {
                "line": LINE,
                "why": "Frozen vannamei shrimp",
                "supporting": ["f1"],
                "opposing": [],
                "unresolved": ["species"],
                "confidence": 0.6,
            }
        ],
        question={"fact": "species", "text": "Which species?", "choices": ["vannamei", "tiger"]},
    )
    read = run_read(run)
    assert (read.id, read.product_id, read.created_at) == (run.id, run.product_id, run.created_at)
    assert read.options[0].line.valid_from == date(2024, 10, 10)
    assert read.facts[1].value is None
    assert read.question is not None
    # Storing the answer and reading it back changes nothing.
    stored = read.model_dump(mode="json")
    again = _run(
        id=run.id,
        product_id=run.product_id,
        state="question",
        facts=stored["facts"],
        options=stored["options"],
        question=stored["question"],
    )
    assert run_read(again) == read


def test_unresolved_keeps_its_reason() -> None:
    read = run_read(_run(state="unresolved", reason="no_suitable_line"))
    assert isinstance(read, HsRunRead)
    assert (read.state, read.reason, read.options) == ("unresolved", "no_suitable_line", [])
