"""When is a promise due? Deterministic parsing of the promise text (hard rule 6, ADR 0050).

"Will send the BL draft by 6 pm" -> today 18:00 in the sender's zone; "kal shaam tak bhej
denge" -> tomorrow 18:00; "by EOD Monday" -> next Monday 18:00. The reader also suggests a local
due time; it is used only when this parser finds nothing (and is sanity-bounded either way). The
check fires `CHECK_GRACE` after the due time ("check at 18:15 if not received").
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone, tzinfo
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

CHECK_GRACE = timedelta(minutes=15)
DEFAULT_DUE_TIME = time(18, 0)  # "by tomorrow" with no hour means close of business
MAX_HORIZON = timedelta(days=60)

_WEEKDAYS = {
    "monday": 0, "mon": 0, "tuesday": 1, "tue": 1, "tues": 1, "wednesday": 2, "wed": 2,
    "thursday": 3, "thu": 3, "thur": 3, "thurs": 3, "friday": 4, "fri": 4, "saturday": 5,
    "sat": 5, "sunday": 6, "sun": 6,
}  # fmt: skip
_DAY_OFFSETS: tuple[tuple[re.Pattern[str], int], ...] = (
    (re.compile(r"\b(?:day\s+after\s+tomorrow|parso|parson)\b"), 2),
    (
        re.compile(
            r"\b(?:tomorrow|tmrw|tmr|tomorow|kal|ghada|ghadan|mañana|manana|demain|morgen)\b"
        ),
        1,
    ),
    (re.compile(r"\b(?:today|tonight|aaj|abhi|this\s+(?:evening|afternoon|morning)|hoy)\b"), 0),
)
_EXPLICIT_ZONE = re.compile(
    r"\b(?:utc|gmt)\b(?:\s*([+-])\s*(\d{1,2})(?::?(\d{2}))?)?(?![\d:])",
    re.IGNORECASE,
)
_AMPM = re.compile(
    r"\b(?P<h>1[0-2]|0?[1-9])(?:[:.](?P<m>[0-5]\d))?\s*(?P<ap>a\.?\s?m\.?|p\.?\s?m\.?)(?![a-z])"
)
_H24 = re.compile(r"\b(?P<h>[01]?\d|2[0-3])[:.](?P<m>[0-5]\d)\s*(?:h|hrs|hours)?\b")
_BAJE = re.compile(r"\b(?P<h>1[0-2]|0?[1-9])\s*baje\b")
_IN_HOURS = re.compile(r"\b(?:in|within|next)\s+(?P<n>\d{1,2})\s*(?:hours?|hrs?)\b")
_NAMED_TIMES: tuple[tuple[re.Pattern[str], time], ...] = (
    (re.compile(r"\b(?:noon|midday|dopahar)\b"), time(12, 0)),
    (re.compile(r"\b(?:eod|end\s+of\s+(?:the\s+)?day|cob|close\s+of\s+business|evening|shaam|sham)\b"), time(18, 0)),
    (re.compile(r"\btonight\b|\braat\b"), time(21, 0)),
    (re.compile(r"\b(?:morning|subah)\b"), time(10, 0)),
    (re.compile(r"\bafternoon\b"), time(15, 0)),
)  # fmt: skip
_WEEKDAY = re.compile(r"\b(?:by|on|before|till|until|next)?\s*(" + "|".join(_WEEKDAYS) + r")\b")


@dataclass(frozen=True, slots=True)
class DueTime:
    due_at: datetime  # aware, in the sender's zone
    source: str  # "text" | "reader"

    @property
    def check_at(self) -> datetime:
        return self.due_at + CHECK_GRACE


def zone(name: str | None) -> ZoneInfo:
    try:
        return ZoneInfo(name or "UTC")
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("UTC")


def _hour_of_day(text: str) -> time | None:
    if m := _AMPM.search(text):
        hour = int(m.group("h")) % 12
        if m.group("ap").replace(".", "").replace(" ", "").startswith("p"):
            hour += 12
        return time(hour, int(m.group("m") or 0))
    if m := _H24.search(text):
        return time(int(m.group("h")), int(m.group("m")))
    if m := _BAJE.search(text):
        hour = int(m.group("h"))
        # Business hours: "6 baje" is 6 pm, "10 baje" is 10 am.
        return time(hour + 12 if hour <= 7 else hour, 0)
    for pattern, at in _NAMED_TIMES:
        if pattern.search(text):
            return at
    return None


def _day_offset(text: str, today: date) -> int | None:
    for pattern, offset in _DAY_OFFSETS:
        if pattern.search(text):
            return offset
    if m := _WEEKDAY.search(text):
        wanted = _WEEKDAYS[m.group(1)]
        ahead = (wanted - today.weekday()) % 7
        return ahead or 7
    return None


def parse_due(text: str, sent_at: datetime, tz_name: str | None) -> DueTime | None:
    """The promised time, or None when the text names no day and no time."""
    tz: tzinfo = zone(tz_name)
    # Resolve relative dates in the explicitly promised zone. Strip the offset
    # before looking for a clock time so UTC+05:30 cannot become 05:30.
    matches = list(_EXPLICIT_ZONE.finditer(text))
    if matches:
        if len(matches) != 1:
            return None
        match = matches[0]
        sign, hours, minutes = match.groups()
        h, m = int(hours or 0), int(minutes or 0)
        if m >= 60 or h * 60 + m > 840 or text[match.end() :].lstrip().startswith(("+", "-")):
            return None
        tz = timezone(timedelta(minutes=(h * 60 + m) * (-1 if sign == "-" else 1)))
        text = _EXPLICIT_ZONE.sub(" ", text)
    local_sent = sent_at.astimezone(tz)
    lowered = text.casefold()
    if duration := _IN_HOURS.search(lowered):
        return DueTime(local_sent + timedelta(hours=int(duration.group("n"))), "text")
    at = _hour_of_day(lowered)
    offset = _day_offset(lowered, local_sent.date())
    if at is None and offset is None:
        return None
    day = local_sent.date() + timedelta(days=offset or 0)
    due = datetime.combine(day, at or DEFAULT_DUE_TIME, tzinfo=tz)
    if offset is None and due <= local_sent:
        due += timedelta(days=1)  # "by 6 pm" sent at 7 pm means tomorrow
    return DueTime(due, "text")


def from_reader(due_local: str | None, sent_at: datetime, tz_name: str | None) -> DueTime | None:
    """The reader's `YYYY-MM-DDTHH:MM` suggestion, if it is plausible (after the message was sent
    and within `MAX_HORIZON`)."""
    if not due_local:
        return None
    try:
        naive = datetime.strptime(due_local, "%Y-%m-%dT%H:%M")  # noqa: DTZ007 - zone applied below
    except ValueError:
        return None
    due = naive.replace(tzinfo=zone(tz_name))
    if due <= sent_at or due - sent_at > MAX_HORIZON:
        return None
    return DueTime(due, "reader")


def resolve_due(
    texts: list[str], due_local: str | None, sent_at: datetime, tz_name: str | None
) -> DueTime | None:
    """Deterministic parse of the promise texts first, then the reader's suggestion."""
    for text in texts:
        found = parse_due(text, sent_at, tz_name) if text else None
        if found is not None and timedelta(0) < found.due_at - sent_at <= MAX_HORIZON:
            return found
    return from_reader(due_local, sent_at, tz_name)
