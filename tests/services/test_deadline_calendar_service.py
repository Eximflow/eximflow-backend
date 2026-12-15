"""Deadlines calendar service (#41) with a fake source: no database."""

from __future__ import annotations

import uuid
from collections.abc import Collection, Iterable, Sequence
from datetime import UTC, date, datetime, timedelta, timezone
from typing import Any, cast

import pytest

from app.core.constants import Role
from app.core.exceptions import UnprocessableError
from app.core.permissions import ROLE_PERMISSIONS, Permission
from app.core.subjects import SubjectType
from app.repositories.deadline_calendar import DeadlineRow, date_bounds
from app.repositories.subjects import SubjectRepository, SubjectRow
from app.schemas.deadline_calendar import CalendarEventKind
from app.services.deadline_calendar_service import DeadlineCalendarService
from app.services.subject_access import SubjectAccess

START = datetime(2031, 3, 1, tzinfo=UTC)
END = START + timedelta(days=30)
IST = timezone(timedelta(hours=5, minutes=30))


class FakeSource:
    def __init__(self, rows: list[DeadlineRow] | None = None) -> None:
        self.rows = rows or []
        self.calls: list[dict[str, Any]] = []

    async def deadlines(
        self,
        *,
        start: datetime,
        end: datetime,
        kinds: Collection[str],
        task_record_types: Sequence[str],
    ) -> list[DeadlineRow]:
        self.calls.append(
            {"start": start, "end": end, "kinds": set(kinds), "types": list(task_record_types)}
        )
        return self.rows


class FakeSubjects:
    def __init__(self, documents: dict[uuid.UUID, str] | None = None) -> None:
        self.documents = documents or {}

    async def cost_bearing_documents(self, ids: Iterable[uuid.UUID]) -> set[uuid.UUID]:
        return set()

    async def describe(
        self, pairs: Iterable[tuple[SubjectType, uuid.UUID]]
    ) -> dict[tuple[SubjectType, uuid.UUID], SubjectRow]:
        return {
            (t, i): SubjectRow(t, i, self.documents[i], None, None)
            for t, i in pairs
            if i in self.documents
        }


def service(
    source: FakeSource, role: Role = Role.OWNER, documents: dict[uuid.UUID, str] | None = None
) -> DeadlineCalendarService:
    access = SubjectAccess(ROLE_PERMISSIONS[role], cast(SubjectRepository, FakeSubjects(documents)))
    return DeadlineCalendarService(source, access)


def row(kind: str, at: datetime, **kw: Any) -> DeadlineRow:
    fields: dict[str, Any] = {
        "kind": kind,
        "sub": None,
        "record_id": uuid.uuid4(),
        "subject_type": "shipment",
        "subject_id": uuid.uuid4(),
        "at": at,
        "all_day": False,
        "time_zone": None,
        "ref": "EXP-0001",
        "detail": "Synthetic Buyer",
    }
    fields.update(kw)
    return DeadlineRow(**fields)


async def test_cutoff_event_id_label_and_fields() -> None:
    booking = uuid.uuid4()
    shipment = uuid.uuid4()
    source = FakeSource(
        [
            row(
                "cutoff",
                START + timedelta(days=3),
                sub="vgm",
                record_id=booking,
                subject_id=shipment,
                time_zone="Asia/Kolkata",
            )
        ]
    )
    out = await service(source).list(START, END)
    [event] = out.items
    assert event.id == f"cutoff:vgm:{booking}"
    assert event.kind is CalendarEventKind.CUTOFF
    assert event.label == "VGM cut-off"
    assert event.time_zone == "Asia/Kolkata"
    assert event.subject_id == shipment
    assert event.done is False


@pytest.mark.parametrize(
    ("sub", "label"),
    [
        ("si", "SI cut-off"),
        ("vgm", "VGM cut-off"),
        ("dg", "DG cut-off"),
        ("cy", "CY cut-off"),
        ("doc", "Doc cut-off"),
    ],
)
async def test_every_cutoff_has_its_label(sub: str, label: str) -> None:
    out = await service(FakeSource([row("cutoff", START, sub=sub)])).list(START, END)
    assert out.items[0].label == label


@pytest.mark.parametrize(
    ("kind", "label"),
    [
        ("etd", "ETD"),
        ("eta", "ETA"),
        ("guarantee_expiry", "Bank guarantee expiry"),
        ("bank_maturity", "Bank submission maturity"),
        ("lc_expiry", "LC expiry"),
        ("lc_presentation", "LC last presentation day"),
        ("realisation_due", "Realisation due"),
        ("payment_due", "Payment due"),
        ("certificate_expiry", "Certificate expiry"),
    ],
)
async def test_labels_come_from_server_copy(kind: str, label: str) -> None:
    out = await service(FakeSource([row(kind, START)])).list(START, END)
    assert out.items[0].label == label
    assert out.items[0].id.startswith(f"{kind}:")


async def test_unknown_time_zone_is_dropped() -> None:
    out = await service(FakeSource([row("cutoff", START, sub="si", time_zone="Mars/Base")])).list(
        START, END
    )
    assert out.items[0].time_zone is None


async def test_sorted_by_time_then_kind_then_id() -> None:
    later = START + timedelta(days=5)
    source = FakeSource(
        [
            row("payment_due", later),
            row("etd", later),
            row("eta", START),
            row("cutoff", later, sub="si"),
        ]
    )
    out = await service(source).list(START, END)
    assert [(e.at, e.kind.value) for e in out.items] == [
        (START, "eta"),
        (later, "cutoff"),
        (later, "etd"),
        (later, "payment_due"),
    ]


async def test_finance_kinds_are_not_asked_for_without_finance_read() -> None:
    source = FakeSource()
    await service(source, Role.VIEWER).list(START, END)
    kinds = source.calls[0]["kinds"]
    assert "guarantee_expiry" not in kinds
    assert "bank_maturity" not in kinds
    assert "payment_due" not in kinds
    assert "realisation_due" not in kinds
    assert "etd" in kinds
    owner = FakeSource()
    await service(owner, Role.OWNER).list(START, END)
    assert {"payment_due", "realisation_due"} <= owner.calls[0]["kinds"]


async def test_asking_only_for_finance_kinds_without_permission_reads_nothing() -> None:
    source = FakeSource()
    out = await service(source, Role.VIEWER).list(START, END, [CalendarEventKind.PAYMENT_DUE])
    assert out.items == []
    assert source.calls[0]["kinds"] == set()


async def test_licence_expiry_is_accepted_and_never_read() -> None:
    source = FakeSource()
    out = await service(source).list(START, END, [CalendarEventKind.LICENCE_EXPIRY])
    assert out.items == []
    assert "licence_expiry" not in source.calls[0]["kinds"]


async def test_kind_filter_is_passed_to_the_source() -> None:
    source = FakeSource()
    await service(source).list(START, END, [CalendarEventKind.ETD, CalendarEventKind.ETA])
    assert source.calls[0]["kinds"] == {"etd", "eta"}


async def test_task_record_types_follow_the_callers_permissions() -> None:
    owner, viewer = FakeSource(), FakeSource()
    await service(owner).list(START, END)
    await service(viewer, Role.VIEWER).list(START, END)
    assert "invoice" in owner.calls[0]["types"]
    assert "invoice" not in viewer.calls[0]["types"]
    assert "shipment" in viewer.calls[0]["types"]


async def test_task_without_a_readable_record_is_dropped() -> None:
    gone = row(
        "task_due", START, subject_type="task", ref=None, on_type="shipment", on_id=uuid.uuid4()
    )
    seen = row(
        "task_due", START, subject_type="task", ref="EXP-9", on_type="shipment", on_id=uuid.uuid4()
    )
    out = await service(FakeSource([gone, seen])).list(START, END)
    assert [e.ref for e in out.items] == ["EXP-9"]


async def test_document_tasks_are_resolved_through_access() -> None:
    doc = uuid.uuid4()
    task = row("task_due", START, subject_type="task", ref=None, on_type="document", on_id=doc)
    out = await service(FakeSource([task]), documents={doc: "PL-7"}).list(START, END)
    assert [e.ref for e in out.items] == ["PL-7"]
    unknown = row(
        "task_due", START, subject_type="task", ref=None, on_type="document", on_id=uuid.uuid4()
    )
    assert (await service(FakeSource([unknown])).list(START, END)).items == []


async def test_naive_datetimes_are_read_as_utc() -> None:
    source = FakeSource()
    await service(source).list(
        datetime(2031, 3, 1),  # noqa: DTZ001 - the point: no zone given
        datetime(2031, 3, 2),  # noqa: DTZ001
    )
    assert source.calls[0]["start"] == START
    assert source.calls[0]["end"] == START + timedelta(days=1)


@pytest.mark.parametrize("days", [93, 92])
async def test_range_up_to_93_days_is_allowed(days: int) -> None:
    out = await service(FakeSource()).list(START, START + timedelta(days=days))
    assert out.items == []


async def test_range_over_93_days_is_refused() -> None:
    with pytest.raises(UnprocessableError) as err:
        await service(FakeSource()).list(START, START + timedelta(days=93, seconds=1))
    assert err.value.details["code"] == "calendar_range_too_long"


@pytest.mark.parametrize("delta", [timedelta(0), timedelta(hours=-1)])
async def test_end_not_after_start_is_refused(delta: timedelta) -> None:
    with pytest.raises(UnprocessableError) as err:
        await service(FakeSource()).list(START, START + delta)
    assert err.value.details["code"] == "calendar_range_invalid"


@pytest.mark.parametrize(
    ("start", "end", "lo", "hi"),
    [
        # midnight bounds: [1 Mar, 1 Apr)
        (
            datetime(2031, 3, 1, tzinfo=UTC),
            datetime(2031, 4, 1, tzinfo=UTC),
            date(2031, 3, 1),
            date(2031, 4, 1),
        ),
        # a start after midnight excludes that day's midnight; an end after midnight includes it
        (
            datetime(2031, 3, 1, 0, 0, 1, tzinfo=UTC),
            datetime(2031, 4, 1, 9, tzinfo=UTC),
            date(2031, 3, 2),
            date(2031, 4, 2),
        ),
        # other offsets are read in UTC
        (
            datetime(2031, 3, 1, 0, 0, tzinfo=IST),
            datetime(2031, 3, 5, 0, 0, tzinfo=IST),
            date(2031, 3, 1),
            date(2031, 3, 5),
        ),
    ],
)
def test_date_bounds(start: datetime, end: datetime, lo: date, hi: date) -> None:
    assert date_bounds(start, end) == (lo, hi)


def test_viewer_lacks_finance_read_but_has_trade_read() -> None:
    perms = ROLE_PERMISSIONS[Role.VIEWER]
    assert Permission.TRADE_READ in perms
    assert Permission.FINANCE_READ not in perms
