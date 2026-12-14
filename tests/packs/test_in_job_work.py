"""India job work (#485, ADR 0414 Amendment 1): the CGST s.143 return periods, the `tools` class
with no deadline, the job-work challan as the required document, and the nine sourced facts,
each still to verify and anchored in the verify register."""

from __future__ import annotations

import re
from urllib.parse import urlparse

from app.packs.registry import get_pack
from scripts import verify_report as vr
from tests.packs.pack_contents import document_types, problems

JOB_WORK_KEYS = (
    "job_work_return_period_inputs",
    "job_work_return_period_capital_goods",
    "job_work_return_exempt_goods",
    "job_work_return_period_extension",
    "job_work_challan_contents",
    "job_work_itc04_frequency",
    "job_work_itc04_due_day",
    "job_work_eway_bill_interstate",
    "job_work_waste_and_scrap",
)
REGISTER_IDS = (
    "IN-JOB-WORK-RETURN",
    "IN-JOB-WORK-CHALLAN",
    "IN-ITC04",
    "IN-EWB-JOB-WORK",
    "IN-JOB-WORK-WASTE",
)
AGENT_WORD = re.compile(r"\bagents?\b", re.IGNORECASE)


def _official(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return host.endswith(".gov.in") or host.endswith(".nic.in")


# ---------------------------------------------------------------- AC1: the periods


def test_ac1_india_return_periods_and_documents() -> None:
    pack = get_pack("IN")
    assert pack.job_work_return_period("input") == 365
    assert pack.job_work_return_period("capital_goods") == 1095
    assert pack.job_work_return_period("tools") is None
    assert pack.job_work_documents() == ["JOB_WORK_CHALLAN"]


def test_ac1_periods_match_their_parameters() -> None:
    pack = get_pack("IN")
    params = {p.key: p for p in pack.parameters}
    inputs = params["job_work_return_period_inputs"]
    capital = params["job_work_return_period_capital_goods"]
    assert pack.job_work_return_period("input") == int(inputs.value)
    assert pack.job_work_return_period("capital_goods") == int(capital.value)
    assert inputs.unit == capital.unit == "days"


def test_ac1_global_pack_unchanged() -> None:
    pack = get_pack(None)
    assert pack.job_work_return_period("input") is None
    assert pack.job_work_return_period("capital_goods") is None
    assert pack.job_work_return_period("tools") is None
    assert pack.job_work_documents() == []


# ---------------------------------------------------------------- AC2: sourced facts


def test_ac2_parameters_sourced_and_to_verify() -> None:
    pack = get_pack("IN")
    params = {p.key: p for p in pack.parameters}
    assert set(JOB_WORK_KEYS) <= set(params)
    for key in JOB_WORK_KEYS:
        p = params[key]
        assert p.verify, key
        assert p.verify.strip(), key
        assert any(_official(s) for s in p.sources), key
        text = " ".join(filter(None, (p.label, p.value, p.applies_to, p.verify)))
        assert not AGENT_WORD.search(text), key
    # Published in the ticket's order, after the parameters published before.
    keys = [p.key for p in pack.parameters]
    assert [k for k in keys if k in JOB_WORK_KEYS] == list(JOB_WORK_KEYS)
    before = {"customs_duty_waiver_max", "import_igst_input_tax_credit", "ebrc_self_certification"}
    assert before <= set(params)
    assert params["job_work_return_exempt_goods"].value == "moulds, dies, jigs, fixtures, tools"
    assert params["job_work_return_period_extension"].value == "365 / 730"
    assert params["job_work_itc04_due_day"].value == "25"
    assert params["job_work_itc04_frequency"].effective_from is not None
    assert params["job_work_itc04_frequency"].effective_from.isoformat() == "2021-10-01"
    assert problems(pack) == []


def test_ac2_register_covers_every_job_work_parameter() -> None:
    items = {i.id: i for i in vr.load_register().items}
    anchored: dict[str, str] = {}
    for item_id in REGISTER_IDS:
        assert item_id in items, item_id
        item = items[item_id]
        assert item.country == "IN"
        assert item.expert == "tax adviser"
        assert "read 2026-12-12" in item.source
        assert any(_official(u) for u in re.findall(r"https?://[^\s)'\"]+", item.source))
        for anchor in item.anchors:
            if anchor.data:
                anchored[anchor.data] = item_id
    _, result, _ = vr.build()
    for key in JOB_WORK_KEYS:
        data = f"pack:IN:parameter:{key}"
        assert data in anchored, key
        assert f"pack data `{data}`" in result.marked_in.get(anchored[data], []), key


# ---------------------------------------------------------------- AC6: the helper


def test_ac6_helper_lists_job_work_documents() -> None:
    assert "JOB_WORK_CHALLAN" in set(document_types(get_pack("IN")))
    assert "JOB_WORK_CHALLAN" not in set(document_types(get_pack(None)))
