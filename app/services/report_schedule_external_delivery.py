"""Send-time check for report schedule runs emailed to outside addresses (#891, ADR 0393
"Outside recipients", ADR 0076 amendment 3).

A `report_schedule.external_email` outbox item is one run's file emailed to one outside address
through the workspace's connected mailbox, under the schedule's standing approval: approved once,
every later run whose fingerprint equals `approved_fingerprint` may send without a new approval.
Right before it is sent, inside the tenant's RLS transaction, the dispatcher asks this module
again. In order, the first failure wins, and every failure is final (not retried):

1. the payload has `to`, `subject`, `body_text`, `summary`, `document_id` (a UUID) and
   `fingerprint` as strings, and the item names an approval, else `report_email_malformed`;
2. the run's schedule exists in this workspace, else `report_schedule_changed`;
3. the schedule is not archived, else `report_schedule_archived`;
4. the schedule is `active` (a paused one never reaches outside recipients), else
   `report_schedule_changed`;
5. the schedule's approval is the item's and is `approved`, else `report_schedule_changed`;
6. the schedule's current fingerprint equals its `approved_fingerprint` and the payload's,
   else `report_schedule_changed`;
7. the payload's `to` (lower-cased) is still one of the schedule's outside recipients, else
   `recipient_changed`;
8. the run's `document_id` is the payload's and that document is not archived, else
   `attachment_not_allowed`.

Nothing here trusts the payload to name the recipient, the approval or the file: each is only
compared with our own rows.
"""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Mapping
from dataclasses import dataclass

from app.core.approval_constants import ApprovalStatus
from app.core.record_constants import REPORT_SCHEDULE_EXTERNAL_EMAIL_KIND
from app.models.outbox import OutboxItem
from app.models.report_schedule import ScheduleStatus
from app.repositories.approval import ApprovalRepositories
from app.repositories.document import DocumentRepository
from app.repositories.report_schedule import ReportScheduleRepository
from app.services.report_schedule_service import external_emails, schedule_fingerprint

REPORT_EMAIL_MALFORMED = "report_email_malformed"
REPORT_SCHEDULE_CHANGED = "report_schedule_changed"
REPORT_SCHEDULE_ARCHIVED = "report_schedule_archived"
RECIPIENT_CHANGED = "recipient_changed"
ATTACHMENT_NOT_ALLOWED = "attachment_not_allowed"

_TEXT_FIELDS = ("to", "subject", "body_text", "summary", "document_id", "fingerprint")


class MalformedReportEmailError(ValueError):
    """The item's payload misses a field or carries one of the wrong type."""


@dataclass(frozen=True)
class ExternalReportEmail:
    to: str
    subject: str
    body_text: str
    summary: str
    document_id: uuid.UUID
    fingerprint: str


def is_external_report_email(item: OutboxItem) -> bool:
    return item.kind == REPORT_SCHEDULE_EXTERNAL_EMAIL_KIND


def idempotency_key(run_id: uuid.UUID, address: str) -> str:
    """One item per run and outside address; the address is hashed, never in clear."""
    digest = hashlib.sha256(address.lower().encode()).hexdigest()[:16]
    return f"report_schedule_external:{run_id}:{digest}"


def parsed(item: OutboxItem) -> ExternalReportEmail:
    """The item's payload, typed. Raises `MalformedReportEmailError` when a field is missing or
    malformed."""
    payload = item.payload if isinstance(item.payload, Mapping) else None
    if payload is None:
        raise MalformedReportEmailError("payload is not an object")
    values: dict[str, str] = {}
    for name in _TEXT_FIELDS:
        value = payload.get(name)
        if not isinstance(value, str) or not value.strip():
            raise MalformedReportEmailError(f"missing or empty field: {name}")
        values[name] = value
    try:
        document_id = uuid.UUID(values["document_id"])
    except ValueError as exc:
        raise MalformedReportEmailError("document_id is not a UUID") from exc
    return ExternalReportEmail(
        to=values["to"],
        subject=values["subject"],
        body_text=values["body_text"],
        summary=values["summary"],
        document_id=document_id,
        fingerprint=values["fingerprint"],
    )


async def external_report_problem(repos: ApprovalRepositories, item: OutboxItem) -> str | None:
    """None when the email may go now; otherwise the outbox error code that refuses it."""
    try:
        email = parsed(item)
    except MalformedReportEmailError:
        return REPORT_EMAIL_MALFORMED
    if item.approval_id is None or item.subject_id is None:
        return REPORT_EMAIL_MALFORMED
    schedules = ReportScheduleRepository(repos.session)
    schedule = await schedules.schedule_for_run(item.subject_id)
    if schedule is None:
        return REPORT_SCHEDULE_CHANGED
    if schedule.archived_at is not None:
        return REPORT_SCHEDULE_ARCHIVED
    if schedule.status != ScheduleStatus.ACTIVE.value:
        return REPORT_SCHEDULE_CHANGED
    if schedule.approval_id is None or schedule.approval_id != item.approval_id:
        return REPORT_SCHEDULE_CHANGED
    approval = await repos.approvals.get(item.approval_id)
    if approval is None or approval.status != ApprovalStatus.APPROVED.value:
        return REPORT_SCHEDULE_CHANGED
    current = schedule_fingerprint(schedule)
    if current != schedule.approved_fingerprint or current != email.fingerprint:
        return REPORT_SCHEDULE_CHANGED
    if email.to.lower() not in external_emails(schedule.recipients):
        return RECIPIENT_CHANGED
    document_id = await schedules.run_document(item.subject_id)
    if document_id is None or document_id != email.document_id:
        return ATTACHMENT_NOT_ALLOWED
    document = await DocumentRepository(repos.session).get_doc(document_id)
    if document is None or document.archived_at is not None:
        return ATTACHMENT_NOT_ALLOWED
    return None
