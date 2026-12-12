"""Purser's answer as WhatsApp text (#130 AC1), without a database: citations become numbered
record links to the web app, unknown markers vanish, prose is capped at 600 characters."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from app.ai.purser.tools import RecordRef
from app.core.owner_purser_constants import ANSWER_MAX_CHARS, bound_conversation_id
from app.core.owner_whatsapp_constants import ALERT_TEXT_MAX
from app.services.owner_purser_service import (
    channel_text,
    local_day,
    notice_key,
    reply_key,
)

APP = "https://app.example.test/"
S1 = RecordRef("shipment", uuid.UUID(int=1), "EXP-0418")
S2 = RecordRef("shipment", uuid.UUID(int=2), "EXP-0421")
THREAD = RecordRef("message_thread", uuid.UUID(int=3), "email 02 Dec")


def test_ac1_answer_with_links() -> None:
    text = (
        f"Two could miss the vessel: EXP-0418 [[shipment:{S1.id}]] (SI cut-off in 20 h) and "
        f"EXP-0421 [[shipment:{S2.id}]]. Again EXP-0418 [[shipment:{S1.id}]]. "
        f"Buyer note [[message_thread:{THREAD.id}]]. Ghost [[shipment:{uuid.UUID(int=9)}]]."
    )
    out = channel_text(text, [S1, S2, THREAD], APP)
    prose, links = out.split("\n\n")
    assert prose == (
        "Two could miss the vessel: EXP-0418 [1] (SI cut-off in 20 h) and EXP-0421 [2]. "
        "Again EXP-0418 [1]. Buyer note [3]. Ghost."
    )
    assert links.splitlines() == [
        f"[1] EXP-0418: https://app.example.test/shipments/{S1.id}",
        f"[2] EXP-0421: https://app.example.test/shipments/{S2.id}",
        "[3] email 02 Dec",
    ]
    assert str(uuid.UUID(int=9)) not in out


def test_long_answers_are_capped() -> None:
    refs = [RecordRef("shipment", uuid.UUID(int=i), f"EXP-{i:04d}") for i in range(1, 9)]
    text = "x" * 900 + " " + " ".join(f"[[shipment:{r.id}]]" for r in refs)
    out = channel_text(text, refs, APP)
    assert len(out.split("\n\n")[0]) == ANSWER_MAX_CHARS
    assert len(out) <= ALERT_TEXT_MAX
    assert (
        channel_text("   ", [], APP)
        == "I couldn't answer that just now. Try again, or open EximFlow."
    )


def test_keys_and_binding() -> None:
    tenant, link = uuid.UUID(int=5), uuid.UUID(int=6)
    assert bound_conversation_id(tenant, link) == bound_conversation_id(tenant, link)
    assert bound_conversation_id(tenant, link) != bound_conversation_id(uuid.UUID(int=7), link)
    assert reply_key("wamid.1") == reply_key("wamid.1") != reply_key("wamid.2")
    now = datetime(2026, 12, 12, 20, 0, tzinfo=UTC)
    assert local_day(now, None, "Asia/Kolkata") == "2026-12-13"
    assert local_day(now, "Nowhere/Else") == "2026-12-12"
    assert notice_key(link, "2026-12-13").endswith(":2026-12-13")
