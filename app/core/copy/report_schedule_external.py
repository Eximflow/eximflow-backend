"""#891 report schedule runs to outside recipients: the outbox kind and its send-time refusals."""

from __future__ import annotations

from app.core.copy.base import OUTBOX_ERRORS, OUTBOX_KIND_LABELS

OUTBOX_KIND_LABELS.update(
    {"report_schedule.external_email": "Scheduled report to an outside address"}
)
OUTBOX_ERRORS.update(
    {
        "report_schedule_changed": (
            "The report schedule changed, was paused or lost its approval after this email was"
            " queued, so it was not sent."
        ),
        "report_email_malformed": "This scheduled report email was incomplete, so it was not sent.",
    }
)


from app.core.localization import localize_groups  # noqa: E402

localize_groups(globals())
