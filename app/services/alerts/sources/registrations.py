"""Company registrations expiring or expired (IEC, LUT, RCMC, GSTIN...; ADR 0078)."""

from __future__ import annotations

from datetime import timedelta

from app.core.access_constants import REGISTRATION_REMINDER_DAYS
from app.core.alert_constants import REGISTRATION_WARNING_DAYS, AlertKind
from app.core.money_constants import AlertSeverity
from app.core.subjects import SubjectType, spec_for
from app.db.session import DbSession
from app.packs.registry import get_pack
from app.repositories.alerts import AlertQueries
from app.services.alerts.registry import AlertContext, RawAlert, register

_SPEC = spec_for(SubjectType.COMPANY_REGISTRATION)


class RegistrationAlertSource:
    kinds: tuple[AlertKind, ...] = (AlertKind.REGISTRATION_EXPIRING,)
    read_permission = _SPEC.read
    write_permission = _SPEC.write

    async def collect(self, db: DbSession, actx: AlertContext) -> list[RawAlert]:
        horizon = actx.today + timedelta(days=max(REGISTRATION_REMINDER_DAYS))
        out: list[RawAlert] = []
        for r in await AlertQueries(db).expiring_registrations(horizon):
            days_left = (r.valid_to - actx.today).days
            if days_left < 0:
                severity = AlertSeverity.CRITICAL
            elif days_left <= REGISTRATION_WARNING_DAYS:
                severity = AlertSeverity.WARNING
            else:
                severity = AlertSeverity.INFO
            rtype = get_pack(r.country).registration_type(r.type_code)
            out.append(
                RawAlert(
                    kind=AlertKind.REGISTRATION_EXPIRING,
                    severity=severity,
                    subject_type=SubjectType.COMPANY_REGISTRATION.value,
                    subject_id=r.id,
                    subject_ref=r.number,
                    href=f"/settings/registrations?id={r.id}",
                    due_on=r.valid_to,
                    params={
                        "name": rtype.name if rtype is not None else r.type_code,
                        "number": r.number,
                        "verb": "expired" if days_left < 0 else "expires",
                        "date": r.valid_to.strftime("%d %b %Y"),
                    },
                )
            )
        return out


register(RegistrationAlertSource())
