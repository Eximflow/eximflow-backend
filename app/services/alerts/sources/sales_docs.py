"""Quotations approved below the margin floor, and shipments about to leave with required
documents not ready (#669). Two sources: the permissions differ."""

from __future__ import annotations

from datetime import timedelta
from typing import Final

from app.core.access_policy import FieldClass, SensitiveResource, field_visible
from app.core.alert_constants import AlertKind
from app.core.money_constants import AlertSeverity
from app.core.subjects import SubjectType, spec_for
from app.db.session import DbSession
from app.repositories.alert_margin_docs import SalesDocsAlertQueries
from app.repositories.records import MemberDirectory
from app.services.alerts.registry import AlertContext, RawAlert, register

# An approval older than this is history, not an alert.
MARGIN_LOOKBACK_DAYS: Final = 30
# Shipments leaving within this many days (or already late) are checked for documents.
DOCS_WINDOW_DAYS: Final = 7
# Departing within this many days (or passed) is critical.
DOCS_CRITICAL_DAYS: Final = 2
_NAMES_SHOWN: Final = 3


def _pct(value: object) -> str:
    return f"{value:.1f}" if value is not None else "n/a"


class QuotationMarginAlertSource:
    kinds: tuple[AlertKind, ...] = (AlertKind.QUOTATION_BELOW_MARGIN_FLOOR,)
    read_permission = spec_for(SubjectType.QUOTATION).read
    write_permission = spec_for(SubjectType.QUOTATION).write

    async def collect(self, db: DbSession, actx: AlertContext) -> list[RawAlert]:
        # Margin is a sensitive field: a member who can't see it gets none of these.
        if not field_visible(actx.policy, FieldClass.MARGIN, SensitiveResource.QUOTATION):
            return []
        rows = await SalesDocsAlertQueries(db).approved_low_margin_quotations(
            actx.now - timedelta(days=MARGIN_LOOKBACK_DAYS)
        )
        approver_ids = list({r.approved_by for r in rows if r.approved_by is not None})
        approvers = await MemberDirectory(db).by_ids(approver_ids)
        out: list[RawAlert] = []
        for r in rows:
            approver = approvers.get(r.approved_by) if r.approved_by is not None else None
            ref = f"{r.ref} r{r.revision}"
            out.append(
                RawAlert(
                    kind=AlertKind.QUOTATION_BELOW_MARGIN_FLOOR,
                    severity=(
                        AlertSeverity.WARNING if r.status == "accepted" else AlertSeverity.INFO
                    ),
                    subject_type=SubjectType.QUOTATION.value,
                    subject_id=r.id,
                    subject_ref=ref,
                    href=f"/sales/quotations/{r.id}",
                    due_on=r.valid_until,
                    params={
                        "ref": ref,
                        "customer": r.customer,
                        "margin_pct": _pct(r.margin_pct),
                        "approved_pct": _pct(r.approved_pct),
                        "approver": approver.full_name if approver is not None else "a manager",
                        "status": r.status,
                    },
                    amount=(r.currency, r.total_amount) if r.total_amount is not None else None,
                )
            )
        return out


class DocumentsIncompleteAlertSource:
    kinds: tuple[AlertKind, ...] = (AlertKind.DOCUMENTS_INCOMPLETE,)
    read_permission = spec_for(SubjectType.SHIPMENT).read
    write_permission = spec_for(SubjectType.SHIPMENT).write

    async def collect(self, db: DbSession, actx: AlertContext) -> list[RawAlert]:
        tz = actx.tenant.timezone if actx.tenant is not None else "UTC"
        rows = await SalesDocsAlertQueries(db).shipments_with_pending_documents(
            time_zone=tz, until=actx.today + timedelta(days=DOCS_WINDOW_DAYS)
        )
        out: list[RawAlert] = []
        for r in rows:
            days_left = (r.departs_on - actx.today).days
            noun = "document" if r.count == 1 else "documents"
            out.append(
                RawAlert(
                    kind=AlertKind.DOCUMENTS_INCOMPLETE,
                    severity=(
                        AlertSeverity.CRITICAL
                        if days_left <= DOCS_CRITICAL_DAYS
                        else AlertSeverity.WARNING
                    ),
                    subject_type=SubjectType.SHIPMENT.value,
                    subject_id=r.shipment_id,
                    subject_ref=r.ref,
                    href=f"/shipments/{r.shipment_id}/documents",
                    due_on=r.departs_on,
                    params={
                        "ref": r.ref,
                        "date": r.departs_on.strftime("%d %b %Y"),
                        "count": str(r.count),
                        "noun": noun,
                        "names": ", ".join(r.names[:_NAMES_SHOWN]),
                    },
                )
            )
        return out


register(QuotationMarginAlertSource())
register(DocumentsIncompleteAlertSource())
