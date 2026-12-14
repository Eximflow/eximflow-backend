"""#669 alert feed text: quotations approved below the margin floor, documents not ready

Moved from `app/core/copy.py` by #799; unchanged."""

from __future__ import annotations

from app.core.copy.alerts_feed import ALERT_FEED
from app.core.copy.base import PURSER_TOOL_LABELS

ALERT_FEED["quotation_below_margin_floor"] = {
    "title": "Quotation {ref} was approved below the margin floor",
    "message": "{customer} · {approver} approved {approved_pct}% (quoted margin {margin_pct}%)",
}
ALERT_FEED["documents_incomplete"] = {
    "title": "{ref} · {count} {noun} not ready · deadline {date}",
    "message": "{names}",
}
PURSER_TOOL_LABELS["list_alerts"] = "what needs attention"
