"""Document deadlines can precede sailing, including on rolled bookings."""

from datetime import date
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

import pytest

from app.core.copy.alerts_feed import ALERT_FEED
from app.repositories.alert_margin_docs import IncompleteDocsRow, SalesDocsAlertQueries
from app.services.alerts.sources.sales_docs import DocumentsIncompleteAlertSource


@pytest.mark.parametrize("today", [14, 18, 19])
async def test_document_deadline_never_claims_departure(today: int) -> None:
    deadline = date(2026, 12, 18)
    row = IncompleteDocsRow(uuid4(), "EXP-0004", deadline, 2, ["SI", "VGM"])
    ctx = Mock(today=date(2026, 12, today), tenant=None)
    with patch.object(
        SalesDocsAlertQueries, "shipments_with_pending_documents", return_value=[row]
    ):
        (alert,) = await DocumentsIncompleteAlertSource().collect(AsyncMock(), ctx)
    assert alert.due_on == deadline
    title = ALERT_FEED[alert.kind.value]["title"].format_map(alert.params)
    assert title == "EXP-0004 · 2 documents not ready · deadline 18 Dec 2026"
