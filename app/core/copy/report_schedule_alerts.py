"""#893 report schedule alerts: owners and admins are told when a schedule stopped or keeps
failing (ADR 0393 "Alerts and clean-up")."""

from __future__ import annotations

from typing import Final

from app.core.copy.base import (
    NOTIFICATION_KIND_LABELS,
    NOTIFICATION_TEXT,
    TIMER_KIND_LABELS,
)
from app.core.copy.web_push_notifications import NOTIFICATION_PUSH_TEXT

REPORT_SCHEDULE_ALERTS: Final[dict[str, str]] = {
    "paused_no_access": (
        "It was paused because the person who created it can no longer see the report. "
        "Take it over or archive it."
    ),
    "failing": "Its last {count} scheduled runs failed ({error}). Check the report and its filters.",
    "error_creator_no_access": "the person who created it can no longer see the report",
    "error_report_unavailable": "the report is no longer available",
    "error_saved_view_unavailable": "its saved view is gone",
    "error_too_many_rows": "too many rows",
    "error_target_not_supported": "dashboards can't be sent yet",
    "error_external_not_sent": "outside recipients can't be sent yet",
    "error_render_failed": "the file couldn't be made",
    "error_dashboard_unavailable": "the dashboard is no longer available",
}
NOTIFICATION_KIND_LABELS["report_schedule_problem"] = "Report schedules that stopped"
NOTIFICATION_TEXT["report_schedule_problem"] = {
    "title": "Report schedule {name} needs attention",
    "body": "{why}",
}
NOTIFICATION_PUSH_TEXT["report_schedule_problem"] = {
    "title": "EximFlow",
    "body": "A report schedule needs attention",
}
TIMER_KIND_LABELS.update(
    {"report_schedule.file_expire": "a sent report file reaching its keep time"}
)

from app.core.localization import localize_groups  # noqa: E402

localize_groups(globals())
