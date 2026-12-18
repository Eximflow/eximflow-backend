"""Follow-up decisions (ADR 0054): contact, channel, language, tone, ladder, timing, wording."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, time, timedelta

import pytest

from app.core.approval_constants import RecipientClass
from app.core.compose_constants import EscalationStep, FollowUpKind, Tone
from app.core.constants import Channel
from app.services.followups.memory import MemoryFact, NoMemoryFacts, StaticMemoryFacts
from app.services.followups.policy import (
    ContactView,
    PartyView,
    choose_recipient,
    choose_tone,
    draft_message,
    next_due,
    quiet_until,
    step_at,
)

PARTY = PartyView(
    id=uuid.uuid4(), name="BlueWave Synthetic Logistics", roles=("freight_forwarder",)
)
RAVI = ContactView(
    id=uuid.uuid4(), name="Ravi", email="ravi@example.test", whatsapp="+919800000001"
)
ANNA = ContactView(
    id=uuid.uuid4(), name="Anna", email="anna@example.test", is_primary=True, language="de"
)
NOBODY = ContactView(id=uuid.uuid4(), name="No address")


def test_primary_contact_and_email_by_default() -> None:
    choice = choose_recipient(PARTY, [RAVI, ANNA], [])
    assert choice is not None
    assert choice.contact is ANNA
    assert choice.channel is Channel.EMAIL
    assert choice.language == "de"
    assert any("main contact" in r for r in choice.reasons)


@pytest.mark.usefixtures("whatsapp_feature_enabled")
def test_confirmed_memory_picks_contact_and_channel() -> None:
    facts = [
        MemoryFact("preferred_contact", str(RAVI.id), "Ravi handles our bookings", True),
        MemoryFact(
            "preferred_channel", "whatsapp", "Ravi answers faster on WhatsApp", True, RAVI.id
        ),
    ]
    choice = choose_recipient(PARTY, [RAVI, ANNA], facts)
    assert choice is not None
    assert (choice.contact, choice.channel) == (RAVI, Channel.WHATSAPP)
    assert "Ravi answers faster on WhatsApp (confirmed)" in choice.reasons


def test_proposed_memories_are_never_used() -> None:
    facts = [
        MemoryFact("preferred_contact", str(RAVI.id), "Ravi handles bookings", False),
        MemoryFact("preferred_channel", "whatsapp", "WhatsApp is faster", False, RAVI.id),
        MemoryFact("language", "es", "Writes in Spanish", False),
    ]
    with_unconfirmed = choose_recipient(PARTY, [RAVI, ANNA], facts)
    without = choose_recipient(PARTY, [RAVI, ANNA], [])
    assert with_unconfirmed == without


def test_memory_channel_needs_an_address_for_it() -> None:
    facts = [MemoryFact("preferred_channel", "whatsapp", "Prefers WhatsApp", True)]
    choice = choose_recipient(PARTY, [ANNA], facts)
    assert choice is not None
    assert choice.channel is Channel.EMAIL


@pytest.mark.usefixtures("whatsapp_feature_enabled")
def test_contact_then_party_preferred_channel() -> None:
    whatsapp_fan = ContactView(
        id=uuid.uuid4(),
        name="Wei",
        email="wei@example.test",
        whatsapp="+8613800000000",
        preferred_channel="whatsapp",
    )
    assert choose_recipient(PARTY, [whatsapp_fan], []).channel is Channel.WHATSAPP  # type: ignore[union-attr]
    party = PartyView(id=PARTY.id, name="P", preferred_channel="whatsapp")
    choice = choose_recipient(party, [RAVI], [])
    assert choice is not None
    assert choice.channel is Channel.WHATSAPP
    assert any("P prefers whatsapp" in r for r in choice.reasons)


@pytest.mark.usefixtures("whatsapp_feature_enabled")
def test_whatsapp_only_contact() -> None:
    only = ContactView(id=uuid.uuid4(), name="Only WA", whatsapp="+971500000000")
    choice = choose_recipient(PARTY, [only, NOBODY], [])
    assert choice is not None
    assert (choice.contact, choice.channel) == (only, Channel.WHATSAPP)


def test_no_reachable_contact_means_no_recipient() -> None:
    assert choose_recipient(PARTY, [NOBODY], []) is None
    assert choose_recipient(PARTY, [], []) is None


def test_malformed_memory_contact_is_ignored() -> None:
    facts = [MemoryFact("preferred_contact", "not-a-uuid", "?", True)]
    assert choose_recipient(PARTY, [ANNA], facts).contact is ANNA  # type: ignore[union-attr]


@pytest.mark.parametrize(
    ("contact_lang", "party_lang", "fact", "tenant", "expected"),
    [
        (None, None, None, "en", "en"),
        ("es-MX", None, None, "en", "es"),
        (None, "fr", None, "en", "fr"),
        (None, None, "de", "en", "de"),
        (None, None, None, "fr", "fr"),
        ("ja", None, None, "en", "en"),  # no Japanese wording yet: English
    ],
)
def test_language_choice(
    contact_lang: str | None, party_lang: str | None, fact: str | None, tenant: str, expected: str
) -> None:
    contact = ContactView(id=uuid.uuid4(), name="C", email="c@example.test", language=contact_lang)
    party = PartyView(id=uuid.uuid4(), name="P", language=party_lang)
    facts = [MemoryFact("language", fact, f"Writes in {fact}", True)] if fact else []
    choice = choose_recipient(party, [contact], facts, tenant_locale=tenant)
    assert choice is not None
    assert choice.language == expected


@pytest.mark.parametrize(
    ("recipient", "prior", "hours", "tone"),
    [
        (RecipientClass.CUSTOMER, 0, None, Tone.WARM),
        (RecipientClass.REGULAR_FORWARDER, 0, None, Tone.NEUTRAL),
        (RecipientClass.SUPPLIER, 1, None, Tone.FIRM),
        (RecipientClass.SUPPLIER, 2, None, Tone.URGENT),
        (RecipientClass.SUPPLIER, 5, None, Tone.URGENT),
        (RecipientClass.CUSTOMER, 3, None, Tone.FIRM),  # never urgent with a customer
        (RecipientClass.BANK, 2, None, Tone.FIRM),
        (RecipientClass.REGULAR_FORWARDER, 0, 6.0, Tone.FIRM),  # deadline close
        (RecipientClass.CUSTOMER, 0, 2.0, Tone.FIRM),
        (RecipientClass.REGULAR_FORWARDER, 0, 48.0, Tone.NEUTRAL),
    ],
)
def test_tone_by_relationship_and_prior_reminders(
    recipient: RecipientClass, prior: int, hours: float | None, tone: Tone
) -> None:
    assert choose_tone(recipient, prior, hours_to_due=hours) is tone


def test_escalation_ladder() -> None:
    assert [step_at(i) for i in range(5)] == [
        EscalationStep.REMINDER,
        EscalationStep.FIRMER,
        EscalationStep.NOTIFY_OWNER,
        EscalationStep.SUGGEST_CALL,
        None,
    ]
    with pytest.raises(ValueError, match="negative"):
        step_at(-1)


NOW = datetime(2031, 3, 3, 8, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("due", "expected"),
    [
        (None, NOW + timedelta(hours=24)),
        (NOW + timedelta(hours=100), NOW + timedelta(hours=24)),
        (NOW + timedelta(hours=10), NOW + timedelta(hours=5)),
        (NOW + timedelta(minutes=30), NOW + timedelta(hours=1)),
        (NOW - timedelta(hours=1), NOW + timedelta(hours=24)),
    ],
)
def test_next_due(due: datetime | None, expected: datetime) -> None:
    assert next_due(NOW, timedelta(hours=24), due) == expected


def test_quiet_hours_in_the_recipient_zone() -> None:
    late_in_mumbai = datetime(2031, 3, 3, 17, 0, tzinfo=UTC)  # 22:30 IST
    end = quiet_until(late_in_mumbai, "Asia/Kolkata", time(20, 0), time(8, 0))
    assert end == datetime(2031, 3, 4, 2, 30, tzinfo=UTC)  # 08:00 IST
    assert (
        quiet_until(datetime(2031, 3, 3, 6, 0, tzinfo=UTC), "Asia/Kolkata", time(20), time(8))
        is None
    )


@pytest.mark.parametrize("language", ["en", "es", "de", "fr", "xx"])
@pytest.mark.parametrize("tone", list(Tone))
@pytest.mark.parametrize("kind", list(FollowUpKind))
def test_every_message_variant_drafts(language: str, tone: Tone, kind: FollowUpKind) -> None:
    subject, body = draft_message(
        kind=kind,
        language=language,
        tone=tone,
        contact_name="Ravi",
        item="SI",
        ref="EXP-0001",
        due="2031-03-08 12:00 (Asia/Kolkata)",
        sender="Synthetic Exports",
    )
    assert "EXP-0001" in subject
    assert "Ravi" in body
    assert "Synthetic Exports" in body
    assert "{" not in body
    assert "agent" not in body.lower()


def test_tone_changes_the_ask() -> None:
    args = {
        "kind": FollowUpKind.MISSING_DOCUMENT,
        "language": "en",
        "contact_name": "Ravi",
        "item": "Certificate of origin",
        "ref": "EXP-1",
        "due": "",
        "sender": "S",
    }
    _, warm = draft_message(tone=Tone.WARM, **args)  # type: ignore[arg-type]
    _, urgent = draft_message(tone=Tone.URGENT, **args)  # type: ignore[arg-type]
    assert warm.startswith("Hello Ravi,")
    assert "urgent" in urgent
    assert "still waiting for the Certificate of origin for EXP-1" in urgent


async def test_memory_sources() -> None:
    pid = uuid.uuid4()
    fact = MemoryFact("language", "es", "Spanish", True)
    assert await NoMemoryFacts().confirmed_facts(pid) == ()
    assert await StaticMemoryFacts({pid: [fact]}).confirmed_facts(pid) == (fact,)
    assert await StaticMemoryFacts({}).confirmed_facts(pid) == ()


def test_hold_excludes_whatsapp_from_followups_and_reminders() -> None:
    from dataclasses import replace

    from app.models.party import Contact
    from app.services.payments_support import message_contact

    preferred = replace(RAVI, preferred_channel="whatsapp")
    choice = choose_recipient(PARTY, [preferred], [])
    assert choice is not None
    assert choice.channel == Channel.EMAIL
    assert choose_recipient(PARTY, [replace(preferred, email=None)], []) is None
    contact = Contact(name=RAVI.name, whatsapp=RAVI.whatsapp, preferred_channel="whatsapp")
    assert message_contact([contact]) is None
    contact.email = RAVI.email
    assert message_contact([contact]) == (contact, Channel.EMAIL)
