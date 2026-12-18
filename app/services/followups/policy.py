"""Pure follow-up decisions (ADR 0054): who to write to, on which channel and in which language,
in what tone, which escalation step comes next, and when. No I/O, no clock reads.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta

from app.core import channel_hold, copy
from app.core.approval_constants import RecipientClass
from app.core.compose_constants import ESCALATION_LADDER, EscalationStep, FollowUpKind, Tone
from app.core.constants import Channel
from app.core.delivery import quiet_hours_end
from app.services.followups.memory import MemoryFact

SENDABLE = (Channel.EMAIL, Channel.WHATSAPP)
LANGUAGES = frozenset(copy.FOLLOW_UP_MESSAGES)
MIN_STEP_GAP = timedelta(hours=1)


@dataclass(frozen=True, slots=True)
class ContactView:
    id: uuid.UUID
    name: str
    email: str | None = None
    whatsapp: str | None = None
    phone: str | None = None
    preferred_channel: str | None = None
    language: str | None = None
    is_primary: bool = False

    def address(self, channel: str) -> str | None:
        if channel == Channel.EMAIL:
            return self.email
        if channel == Channel.WHATSAPP:
            return self.whatsapp
        return None


@dataclass(frozen=True, slots=True)
class PartyView:
    id: uuid.UUID
    name: str
    roles: tuple[str, ...] = ()
    preferred_channel: str | None = None
    language: str | None = None
    country: str | None = None


@dataclass(frozen=True, slots=True)
class RecipientChoice:
    contact: ContactView
    channel: Channel
    language: str
    reasons: tuple[str, ...] = field(default_factory=tuple)


def _lang(code: str | None) -> str | None:
    if not code:
        return None
    short = code.strip()[:2].lower()
    return short or None


def choose_recipient(
    party: PartyView,
    contacts: Sequence[ContactView],
    facts: Sequence[MemoryFact],
    *,
    tenant_locale: str = "en",
) -> RecipientChoice | None:
    """Contact, channel and language from master data and CONFIRMED memory facts only."""
    confirmed = [f for f in facts if f.confirmed]
    sendable = tuple(ch for ch in SENDABLE if not channel_hold.blocked(ch))
    reachable = [c for c in contacts if any(c.address(ch) for ch in sendable)]
    if not reachable:
        return None
    by_id = {c.id: c for c in reachable}
    reasons: list[str] = []

    contact: ContactView | None = None
    for fact in confirmed:
        if fact.kind == "preferred_contact":
            try:
                wanted = uuid.UUID(fact.value)
            except ValueError:
                continue
            if wanted in by_id:
                contact = by_id[wanted]
                reasons.append(copy.FOLLOW_UPS["reason_memory"].format(fact=fact.text))
                break
    if contact is None:
        primary = [c for c in reachable if c.is_primary]
        contact = (primary or sorted(reachable, key=lambda c: (c.name.lower(), str(c.id))))[0]
        if contact.is_primary:
            reasons.append(copy.FOLLOW_UPS["reason_primary"].format(name=contact.name))

    channel: Channel | None = None
    for fact in confirmed:
        if (
            fact.kind == "preferred_channel"
            and fact.contact_id in (None, contact.id)
            and fact.value in sendable
            and contact.address(fact.value)
        ):
            channel = Channel(fact.value)
            reasons.append(copy.FOLLOW_UPS["reason_memory"].format(fact=fact.text))
            break
    if (
        channel is None
        and contact.preferred_channel in sendable
        and contact.address(contact.preferred_channel or "")
    ):
        channel = Channel(contact.preferred_channel)
        reasons.append(
            copy.FOLLOW_UPS["reason_contact_preferred"].format(
                name=contact.name, channel=channel.value
            )
        )
    if (
        channel is None
        and party.preferred_channel in sendable
        and contact.address(party.preferred_channel or "")
    ):
        channel = Channel(party.preferred_channel)
        reasons.append(
            copy.FOLLOW_UPS["reason_party_preferred"].format(
                party=party.name, channel=channel.value
            )
        )
    if channel is None:
        channel = Channel.EMAIL if contact.email else Channel.WHATSAPP
        reasons.append(
            copy.FOLLOW_UPS["reason_only_address"].format(name=contact.name, channel=channel.value)
        )

    language = None
    for fact in confirmed:
        if fact.kind == "language" and fact.contact_id in (None, contact.id):
            language = _lang(fact.value)
            if language:
                reasons.append(copy.FOLLOW_UPS["reason_memory"].format(fact=fact.text))
                break
    language = (
        language or _lang(contact.language) or _lang(party.language) or _lang(tenant_locale) or "en"
    )
    if language not in LANGUAGES:
        language = "en"
    reasons.append(copy.FOLLOW_UPS["reason_language"].format(language=language))
    return RecipientChoice(
        contact=contact, channel=channel, language=language, reasons=tuple(reasons)
    )


# ---------------------------------------------------------------- tone and escalation

# Customers and banks are written to courteously and never "urgently"; partners plainly.
_COURTEOUS = frozenset({RecipientClass.CUSTOMER, RecipientClass.BANK})
_TONE_ORDER = (Tone.WARM, Tone.NEUTRAL, Tone.FIRM, Tone.URGENT)


def choose_tone(
    recipient_class: RecipientClass,
    prior_reminders: int,
    *,
    hours_to_due: float | None = None,
) -> Tone:
    """Tone by relationship and by how many reminders went before (BUILD_PROMPT §8.7)."""
    courteous = recipient_class in _COURTEOUS
    if prior_reminders <= 0:
        tone = Tone.WARM if courteous else Tone.NEUTRAL
    elif prior_reminders == 1:
        tone = Tone.FIRM
    else:
        tone = Tone.URGENT
    if hours_to_due is not None and hours_to_due < 12:
        tone = max(tone, Tone.FIRM, key=_TONE_ORDER.index)
    if courteous and tone is Tone.URGENT:
        tone = Tone.FIRM
    return tone


def relationship_label(recipient_class: RecipientClass) -> str:
    return copy.RECIPIENT_CLASS_LABELS.get(recipient_class.value, recipient_class.value).lower()


def step_at(steps_taken: int) -> EscalationStep | None:
    """The next rung: reminder -> firmer -> notify owner -> suggest a call -> (done)."""
    if steps_taken < 0:
        raise ValueError("steps_taken can't be negative")
    return ESCALATION_LADDER[steps_taken] if steps_taken < len(ESCALATION_LADDER) else None


def next_due(now: datetime, interval: timedelta, due_at: datetime | None) -> datetime:
    """When to take the next step: after `interval`, sooner when the deadline is closer (halfway
    to it), never sooner than an hour."""
    candidate = now + interval
    if due_at is not None and due_at > now:
        candidate = min(candidate, now + (due_at - now) / 2)
    return max(candidate, now + MIN_STEP_GAP)


def quiet_until(now: datetime, tz_name: str, start: time, end: time) -> datetime | None:
    return quiet_hours_end(now, tz_name, start, end)


# ---------------------------------------------------------------- the message


def draft_message(
    *,
    kind: FollowUpKind,
    language: str,
    tone: Tone,
    contact_name: str,
    item: str,
    ref: str,
    due: str,
    sender: str,
) -> tuple[str, str]:
    """(subject, body) from the fixed, translated sentences; nothing here is free-written."""
    texts = copy.FOLLOW_UP_MESSAGES.get(language) or copy.FOLLOW_UP_MESSAGES["en"]
    values = {"name": contact_name, "item": item, "ref": ref, "due": due, "sender": sender}
    greeting = texts["greeting_warm" if tone is Tone.WARM else "greeting"].format(**values)
    situation = texts[kind.value].format(**values)
    ask = texts[f"ask_{tone.value}"].format(**values)
    sign_off = texts["sign_off"].format(**values)
    subject = texts["subject"].format(**values)
    return subject[:300], f"{greeting}\n\n{situation} {ask}\n\n{sign_off}"
