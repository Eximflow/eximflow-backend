"""Approvals by button on the phone (#125, ADR 0210 §7) on the real database: approval cards
through the outbox and the fake owner WhatsApp port, one-time button tokens decided through the
#124 webhook with the normal `ApprovalService`, step-up links decided after re-verification (fake
auth `:mfa`), tier C never on the phone, free text inert, the member's phone limit, and binding to
the membership and the workspace."""

from __future__ import annotations

import asyncio
import json
import re
import secrets
import uuid
from collections.abc import Iterator
from datetime import timedelta
from decimal import Decimal
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import text

from app.api.deps.base import get_object_storage, get_queue
from app.api.deps.owner_channel import get_owner_whatsapp_port
from app.clients.messaging.fake import FakeMessagingSender
from app.clients.owner_whatsapp.fake import FakeOwnerWhatsApp, SentMessage
from app.clients.queue.fake import FakeTaskQueue
from app.clients.ratelimit.fake import MemoryRateLimiter
from app.clients.storage.fake import FakeStorage
from app.core import clock
from app.core.approval_constants import ActionType, AutomationKey
from app.core.config import get_settings
from app.core.constants import ActorType, Role
from app.core.owner_whatsapp_constants import OWNER_WHATSAPP_SEND_KIND
from app.core.tenancy import TenantContext
from app.db.session import tenant_session
from app.models.approval import Approval
from app.repositories.activity import EventRepository
from app.services import notification_rules
from app.services.outbox_dispatcher import DispatchReport, OutboxDispatcher
from app.services.owner_channel_delivery import OwnerWhatsAppSender
from app.services.phone_approval_service import PhoneApprovalCards
from tests.integration.approvals.conftest import (
    Recipient,
    make_recipient,
    mark_contacted,
    proposal,
    propose,
)
from tests.integration.conftest import Workspace

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("whatsapp_feature_enabled")]

API = "/api/v1"
LINK = f"{API}/me/channels/whatsapp"
VERIFY = f"{LINK}/verify"
PREFS = f"{LINK}/preferences"
HOOK = f"{API}/webhooks/owner-whatsapp"
APPROVALS = f"{API}/approvals"
SECRET = "synthetic-owner-whatsapp-secret"
STEP_UP = re.compile(r"/approvals/([0-9a-f-]{36})/step-up#token=([A-Za-z0-9_-]{43})")


@pytest.fixture
def owner_whatsapp(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeOwnerWhatsApp]:
    monkeypatch.setenv("OWNER_WHATSAPP_PROVIDER", "fake")
    monkeypatch.setenv("OWNER_WHATSAPP_WEBHOOK_SECRET", SECRET)
    get_settings.cache_clear()
    notification_rules.install()
    yield FakeOwnerWhatsApp(secret=SECRET.encode())
    monkeypatch.undo()
    get_settings.cache_clear()


@pytest.fixture
def app(app: FastAPI, owner_whatsapp: FakeOwnerWhatsApp) -> FastAPI:
    app.dependency_overrides[get_owner_whatsapp_port] = lambda: owner_whatsapp
    app.dependency_overrides[get_queue] = lambda: FakeTaskQueue()
    app.dependency_overrides[get_object_storage] = FakeStorage
    return app


@pytest.fixture
async def forwarder(ws: Workspace) -> Recipient:
    r = await make_recipient(ws)
    await mark_contacted(ws, r)
    return r


def _ctx(ws: Workspace) -> TenantContext:
    return TenantContext(tenant_id=ws.tenant_id, actor_type=ActorType.SYSTEM)


async def _rows(ws: Workspace, sql: str, **params: Any) -> list[Any]:
    async with tenant_session(_ctx(ws), ws.sessions) as s:
        return list((await s.execute(text(sql), params)).all())


async def _dispatch(ws: Workspace, fake: FakeOwnerWhatsApp) -> DispatchReport:
    return await OutboxDispatcher.on_sessions(
        ws.sessions,
        FakeMessagingSender(),
        MemoryRateLimiter(),
        actions={OWNER_WHATSAPP_SEND_KIND: OwnerWhatsAppSender(ws.sessions, fake, language="en")},
    ).dispatch_tenant(ws.tenant_id)


def _phone() -> str:
    return "+9198" + "".join(secrets.choice("0123456789") for _ in range(8))


async def _linked(
    client: httpx.AsyncClient,
    ws: Workspace,
    fake: FakeOwnerWhatsApp,
    headers: dict[str, str] | None = None,
) -> str:
    headers = headers or ws.headers()
    phone = _phone()
    r = await client.post(LINK, json={"phone": phone}, headers=headers)
    assert r.status_code == 202, r.text
    await _dispatch(ws, fake)
    code = [m for m in fake.sent if m.to == phone and m.template == "link_code"][-1].params[0]
    assert (await client.post(VERIFY, json={"code": code}, headers=headers)).status_code == 200
    r = await client.put(PREFS, json={"kinds": ["approval_waiting"]}, headers=headers)
    assert r.status_code == 200, r.text
    return phone


async def _card(ws: Workspace, fake: FakeOwnerWhatsApp, phone: str) -> SentMessage:
    await _dispatch(ws, fake)
    cards = [m for m in fake.sent if m.to == phone and m.template == "approval_card"]
    assert cards, fake.sent
    return cards[-1]


async def _tap(
    client: httpx.AsyncClient, fake: FakeOwnerWhatsApp, phone: str, **message: Any
) -> httpx.Response:
    body = json.dumps(
        {
            "messages": [
                {
                    "id": f"wamid.{uuid.uuid4().hex}",
                    "from": phone,
                    "timestamp": clock.now().isoformat(),
                    **message,
                }
            ]
        }
    ).encode()
    r = await client.post(HOOK, content=body, headers=fake.signed_headers(body))
    assert r.status_code == 200, r.text
    return r


async def _approval(ws: Workspace, approval_id: uuid.UUID | str) -> tuple[Any, ...]:
    [row] = await _rows(
        ws,
        "SELECT status, decided_via, decided_by, version FROM approvals WHERE id = :i",
        i=str(approval_id),
    )
    return tuple(row)


async def _tokens(ws: Workspace, approval_id: uuid.UUID | str) -> list[Any]:
    return await _rows(
        ws,
        "SELECT action, used_at, membership_id, token_hash FROM approval_action_tokens"
        " WHERE approval_id = :i ORDER BY action",
        i=str(approval_id),
    )


async def _replies(ws: Workspace, fake: FakeOwnerWhatsApp, phone: str) -> list[str]:
    await _dispatch(ws, fake)
    return [m.text or " ".join(m.params) for m in fake.sent if m.to == phone and m.template is None]


async def _audits(ws: Workspace, approval_id: uuid.UUID | str) -> list[dict[str, Any]]:
    rows = await _rows(
        ws,
        "SELECT changes FROM audit_log WHERE subject_type = 'approval' AND subject_id = :i"
        " ORDER BY created_at, id",
        i=str(approval_id),
    )
    return [r[0] for r in rows]


async def _tier_a(ws: Workspace, r: Recipient, **overrides: Any) -> uuid.UUID:
    return (await propose(ws, proposal(r, **overrides))).approval.id


async def _insert(ws: Workspace, action: ActionType, summary: str) -> uuid.UUID:
    """A pending decision of `action` (no proposal path needed for what the card shows), and the
    event `ApprovalService` writes for it."""
    ctx = _ctx(ws)
    async with tenant_session(ctx, ws.sessions) as s:
        approval = Approval(
            tenant_id=ws.tenant_id,
            automation=AutomationKey.PURSER.value,
            action_type=action.value,
            summary=summary,
            payload={},
            route="require_approval",
            route_reason="never_automatic",
        )
        s.add(approval)
        await s.flush()
        await EventRepository(s).append(
            TenantContext(tenant_id=ws.tenant_id, actor_type=ActorType.AI),
            type="approval.created",
            subject_type="approval",
            subject_id=approval.id,
            payload={"status": "pending", "summary": summary},
        )
        return approval.id


async def _set_phone_limit(ws: Workspace, amount: str | None, currency: str | None) -> None:
    async with tenant_session(_ctx(ws), ws.sessions) as s:
        await s.execute(
            text(
                "UPDATE memberships SET phone_approval_limit_amount = :a,"
                " phone_approval_limit_currency = :c WHERE user_id = :u"
            ),
            {"a": Decimal(amount) if amount else None, "c": currency, "u": ws.owner_id},
        )


def _mfa(ws: Workspace, subject: str | None = None) -> dict[str, str]:
    return {"Authorization": f"Bearer fake:{ws.org}:{subject or ws.owner_subject}:mfa"}


# ---------------------------------------------------------------------------------------- AC1


async def test_ac1_button_once(
    client: httpx.AsyncClient,
    ws: Workspace,
    owner_whatsapp: FakeOwnerWhatsApp,
    forwarder: Recipient,
) -> None:
    phone = await _linked(client, ws, owner_whatsapp)
    approval_id = await _tier_a(ws, forwarder, summary="Reminder to BlueWave: VGM for EXP-0418")
    card = await _card(ws, owner_whatsapp, phone)
    assert card.params[0] == "Reminder to BlueWave: VGM for EXP-0418"
    assert card.params[2].startswith("BlueWave Logistics Synthetic")
    assert [b.title for b in card.buttons] == ["Approve", "Reject"]
    approve_id = card.buttons[0].id
    assert approve_id.startswith("approve:")
    # Only HMACs are stored: the token in the button is in no column.
    rows = await _tokens(ws, approval_id)
    assert [r[0] for r in rows] == ["approve", "reject"]
    token = approve_id.split(":", 1)[1]
    assert all(token not in r[3] for r in rows)

    await _tap(client, owner_whatsapp, phone, type="button", button_id=approve_id)
    status, via, decided_by, version = await _approval(ws, approval_id)
    assert (status, via, decided_by) == ("approved", "whatsapp", ws.owner_id)
    # The normal approve path ran: the message is queued through the outbox.
    sent = await _rows(ws, "SELECT kind FROM outbox WHERE approval_id = :i", i=str(approval_id))
    assert [r[0] for r in sent] == ["message.send"]
    used = {r[0]: r[1] for r in await _tokens(ws, approval_id)}
    assert used["approve"] is not None
    assert used["reject"] is None
    audits = await _audits(ws, approval_id)
    assert any(a.get("decided_via") == "whatsapp" and a.get("token_id") for a in audits), audits
    assert any("Approved" in t for t in await _replies(ws, owner_whatsapp, phone))

    # Replay (a new message with the same button): refused, audited, nothing changes.
    await _tap(client, owner_whatsapp, phone, type="button", button_id=approve_id)
    assert await _approval(ws, approval_id) == (status, via, decided_by, version)
    audits = await _audits(ws, approval_id)
    assert audits[-1]["token_refused"]["reason"] == "used"
    assert "already used" in (await _replies(ws, owner_whatsapp, phone))[-1]
    # The other button of the same card can't decide it again either.
    await _tap(client, owner_whatsapp, phone, type="button", button_id=card.buttons[1].id)
    assert (await _approval(ws, approval_id))[0] == "approved"

    # Reject by button, on another approval.
    second = await _tier_a(ws, forwarder, summary="Reminder two")
    card = await _card(ws, owner_whatsapp, phone)
    await _tap(client, owner_whatsapp, phone, type="button", button_id=card.buttons[1].id)
    assert (await _approval(ws, second))[:2] == ("rejected", "whatsapp")


# ---------------------------------------------------------------------------------------- AC2


async def test_ac2_expired(
    client: httpx.AsyncClient,
    ws: Workspace,
    owner_whatsapp: FakeOwnerWhatsApp,
    forwarder: Recipient,
) -> None:
    phone = await _linked(client, ws, owner_whatsapp)
    approval_id = await _tier_a(ws, forwarder)
    card = await _card(ws, owner_whatsapp, phone)
    with clock.frozen_at(clock.now() + timedelta(minutes=15, seconds=1)):
        await _tap(client, owner_whatsapp, phone, type="button", button_id=card.buttons[0].id)
        replies = await _replies(ws, owner_whatsapp, phone)
    assert (await _approval(ws, approval_id))[0] == "pending"
    assert "expired" in replies[-1]
    assert "Open EximFlow" in replies[-1]
    assert (await _audits(ws, approval_id))[-1]["token_refused"]["reason"] == "expired"
    assert all(r[1] is None for r in await _tokens(ws, approval_id))


# ---------------------------------------------------------------------------------------- AC3


async def test_ac3_step_up(
    client: httpx.AsyncClient,
    ws: Workspace,
    owner_whatsapp: FakeOwnerWhatsApp,
    forwarder: Recipient,
) -> None:
    phone = await _linked(client, ws, owner_whatsapp)
    approval_id = await _tier_a(
        ws,
        None,  # type: ignore[arg-type]
        automation=AutomationKey.FREIGHT_QUOTES,
        action_type=ActionType.SELECT_FREIGHT_QUOTE,
        channel=None,
        recipient_party_id=forwarder.party_id,
        payload={"quote_ref": "FQ-9"},
        money={"amount": "1200.50", "currency": "USD"},
        summary="Book FQ-9 with BlueWave",
    )
    card = await _card(ws, owner_whatsapp, phone)
    # No buttons: a step-up link instead.
    assert card.buttons == ()
    assert card.params[1] == "USD 1,200.50"
    found = STEP_UP.search(card.params[4])
    assert found is not None
    assert found.group(1) == str(approval_id)
    token = found.group(2)
    assert [r[0] for r in await _tokens(ws, approval_id)] == ["step_up"]
    # A step-up token never works as a button.
    await _tap(client, owner_whatsapp, phone, type="button", button_id=f"approve:{token}")
    assert (await _approval(ws, approval_id))[0] == "pending"

    decide = f"{APPROVALS}/{approval_id}/step-up/decide"
    body = {"token": token, "action": "approve"}
    # Without a re-verified second factor: refused, and the link still works afterwards.
    r = await client.post(decide, json=body, headers=ws.headers())
    assert r.status_code == 403, r.text
    assert r.json()["details"]["code"] == "phone_step_up_required"
    assert (await _tokens(ws, approval_id))[0][1] is None
    # Re-verified (fake auth `:mfa`): decided through the normal approve path.
    r = await client.post(decide, json=body, headers=_mfa(ws))
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "approved"
    assert r.json()["decided_via"] == "web"
    kinds = await _rows(ws, "SELECT kind FROM outbox WHERE approval_id = :i", i=str(approval_id))
    assert [k[0] for k in kinds] == ["approval.select_freight_quote"]
    assert any(a.get("token_id") for a in await _audits(ws, approval_id))
    # Single use.
    r = await client.post(decide, json=body, headers=_mfa(ws))
    assert r.status_code == 409
    assert r.json()["details"]["code"] == "phone_token_invalid"

    # The web asks for a link itself (the app's "decide with step-up").
    other = await _tier_a(
        ws,
        None,  # type: ignore[arg-type]
        automation=AutomationKey.FREIGHT_QUOTES,
        action_type=ActionType.SELECT_FREIGHT_QUOTE,
        channel=None,
        recipient_party_id=forwarder.party_id,
        payload={"quote_ref": "FQ-10"},
        money={"amount": "900", "currency": "USD"},
    )
    r = await client.post(f"{APPROVALS}/{other}/step-up", headers=ws.headers())
    assert r.status_code == 200, r.text
    link = STEP_UP.search(r.json()["url"])
    assert link is not None
    assert r.json()["expires_at"]
    # Rejecting needs a reason, as on the web.
    reject = f"{APPROVALS}/{other}/step-up/decide"
    r = await client.post(
        reject, json={"token": link.group(2), "action": "reject"}, headers=_mfa(ws)
    )
    assert r.status_code == 422
    r = await client.post(
        reject,
        json={"token": link.group(2), "action": "reject", "reason": "Too slow"},
        headers=_mfa(ws),
    )
    assert r.status_code == 200, r.text
    assert (r.json()["status"], r.json()["decided_via"]) == ("rejected", "web")
    # A token for one approval never decides another.
    r = await client.post(f"{APPROVALS}/{approval_id}/step-up", headers=ws.headers())
    assert r.status_code == 409  # already decided


# ---------------------------------------------------------------------------------------- AC4


async def test_ac4_tier_c_never(
    client: httpx.AsyncClient, ws: Workspace, owner_whatsapp: FakeOwnerWhatsApp
) -> None:
    phone = await _linked(client, ws, owner_whatsapp)
    for action in (
        ActionType.CHANGE_BANK_DETAILS,
        ActionType.MOVE_MONEY,
        ActionType.ACCEPT_LC_AMENDMENT,
        ActionType.CHANGE_BUYER_COMMITMENT,
    ):
        approval_id = await _insert(ws, action, f"Decide {action.value}")
        card = await _card(ws, owner_whatsapp, phone)
        assert card.params[0] == f"Decide {action.value}"
        assert card.buttons == ()
        assert card.params[4] == "Open EximFlow to decide."
        assert "step-up" not in " ".join(card.params)
        assert await _tokens(ws, approval_id) == []
        r = await client.post(f"{APPROVALS}/{approval_id}/step-up", headers=ws.headers())
        assert r.status_code == 409
        assert r.json()["details"]["code"] == "not_phone_eligible"
        assert await _tokens(ws, approval_id) == []


# ---------------------------------------------------------------------------------------- AC5


async def test_ac5_text_inert(
    client: httpx.AsyncClient,
    ws: Workspace,
    owner_whatsapp: FakeOwnerWhatsApp,
    forwarder: Recipient,
) -> None:
    phone = await _linked(client, ws, owner_whatsapp)
    approval_id = await _tier_a(ws, forwarder)
    card = await _card(ws, owner_whatsapp, phone)
    token = card.buttons[0].id
    for typed in ("yes", "approve", "Approve", token):
        r = await _tap(client, owner_whatsapp, phone, type="text", text=typed)
        assert r.json() == {"status": "processed"}
    assert (await _approval(ws, approval_id))[0] == "pending"
    assert all(r[1] is None for r in await _tokens(ws, approval_id))
    assert await _replies(ws, owner_whatsapp, phone) == []


# ---------------------------------------------------------------------------------------- AC6


async def test_ac6_phone_limit(
    client: httpx.AsyncClient,
    ws: Workspace,
    owner_whatsapp: FakeOwnerWhatsApp,
    forwarder: Recipient,
) -> None:
    phone = await _linked(client, ws, owner_whatsapp)
    money = {"amount": "500", "currency": "USD"}
    # No phone limit: any amount needs step-up.
    await _tier_a(ws, forwarder, money=money)
    card = await _card(ws, owner_whatsapp, phone)
    assert card.buttons == ()
    assert STEP_UP.search(card.params[4])
    # Within the limit: buttons.
    await _set_phone_limit(ws, "1000", "USD")
    within = await _tier_a(ws, forwarder, money=money)
    card = await _card(ws, owner_whatsapp, phone)
    assert [b.title for b in card.buttons] == ["Approve", "Reject"]
    # Lowered after the card went out: the tap is refused (the tier is checked again).
    await _set_phone_limit(ws, "100", "USD")
    await _tap(client, owner_whatsapp, phone, type="button", button_id=card.buttons[0].id)
    assert (await _approval(ws, within))[0] == "pending"
    assert "can't be decided from the phone" in (await _replies(ws, owner_whatsapp, phone))[-1]
    # Above the limit: step-up.
    await _tier_a(ws, forwarder, money=money)
    card = await _card(ws, owner_whatsapp, phone)
    assert card.buttons == ()
    assert STEP_UP.search(card.params[4])


# ---------------------------------------------------------------------------------------- AC7


async def test_ac7_binding(
    client: httpx.AsyncClient,
    ws: Workspace,
    other_ws: Workspace,
    owner_whatsapp: FakeOwnerWhatsApp,
    forwarder: Recipient,
) -> None:
    owner_phone = await _linked(client, ws, owner_whatsapp)
    admin = await ws.add_member(Role.ADMIN)
    admin_phone = await _linked(client, ws, owner_whatsapp, headers=admin)
    approval_id = await _tier_a(ws, forwarder)
    await _dispatch(ws, owner_whatsapp)
    owner_card = [
        m for m in owner_whatsapp.sent if m.to == owner_phone and m.template == "approval_card"
    ][-1]
    # The admin taps the owner's button: bound to the owner's membership, refused.
    await _tap(
        client, owner_whatsapp, admin_phone, type="button", button_id=owner_card.buttons[0].id
    )
    assert (await _approval(ws, approval_id))[0] == "pending"
    assert all(r[1] is None for r in await _tokens(ws, approval_id))
    # The owner's step-up link is not the admin's either.
    r = await client.post(f"{APPROVALS}/{approval_id}/step-up", headers=ws.headers())
    token = STEP_UP.search(r.json()["url"])
    assert token is not None
    admin_subject = admin["Authorization"].split(":")[2]
    r = await client.post(
        f"{APPROVALS}/{approval_id}/step-up/decide",
        json={"token": token.group(2), "action": "approve"},
        headers=_mfa(ws, admin_subject),
    )
    assert r.status_code == 409
    assert r.json()["details"]["code"] == "phone_token_invalid"

    # Another workspace's approval: its card token is invisible here (RLS), refused.
    there = await make_recipient(other_ws)
    await mark_contacted(other_ws, there)
    foreign = await _tier_a(other_ws, there)
    async with tenant_session(_ctx(other_ws), other_ws.sessions) as s:
        [member] = list(
            (
                await s.execute(
                    text("SELECT id FROM memberships WHERE user_id = :u"), {"u": other_ws.owner_id}
                )
            ).scalars()
        )
    link_id = await _rows(ws, "SELECT id FROM user_channels WHERE address = :a", a=owner_phone)
    foreign_card = await PhoneApprovalCards(other_ws.sessions).card(
        _ctx(other_ws), approval_id=foreign, membership_id=member, user_channel_id=link_id[0][0]
    )
    assert foreign_card is not None
    assert foreign_card.buttons
    await _tap(
        client, owner_whatsapp, owner_phone, type="button", button_id=foreign_card.buttons[0].id
    )
    assert (await _approval(other_ws, foreign))[0] == "pending"
    # Nor can the step-up route reach it from this workspace.
    r = await client.post(f"{APPROVALS}/{foreign}/step-up", headers=ws.headers())
    assert r.status_code == 404
    # The owner's own button still works afterwards.
    await _tap(
        client, owner_whatsapp, owner_phone, type="button", button_id=owner_card.buttons[0].id
    )
    assert (await _approval(ws, approval_id))[:2] == ("approved", "whatsapp")


async def test_viewer_cannot_start_step_up(
    client: httpx.AsyncClient, ws: Workspace, forwarder: Recipient
) -> None:
    approval_id = await _tier_a(ws, forwarder)
    viewer = await ws.add_member(Role.VIEWER)
    r = await client.post(f"{APPROVALS}/{approval_id}/step-up", headers=viewer)
    assert r.status_code == 403
    r = await client.post(f"{APPROVALS}/{uuid.uuid4()}/step-up", headers=ws.headers())
    assert r.status_code == 404


# ------------------------------------------------------------------- review round (#125)


async def _member_user(ws: Workspace, headers: dict[str, str]) -> str:
    subject = headers["Authorization"].split(":")[2]
    [row] = await _rows(ws, "SELECT id FROM users WHERE email = :e", e=f"{subject}@example.test")
    return str(row[0])


async def _card_for(ws: Workspace, fake: FakeOwnerWhatsApp, phone: str) -> SentMessage:
    cards = [m for m in fake.sent if m.to == phone and m.template == "approval_card"]
    assert cards, fake.sent
    return cards[-1]


async def test_two_members_tapping_at_once_decide_once(
    client: httpx.AsyncClient,
    ws: Workspace,
    owner_whatsapp: FakeOwnerWhatsApp,
    forwarder: Recipient,
) -> None:
    owner_phone = await _linked(client, ws, owner_whatsapp)
    admin = await ws.add_member(Role.ADMIN)
    admin_phone = await _linked(client, ws, owner_whatsapp, headers=admin)
    approval_id = await _tier_a(ws, forwarder)
    await _dispatch(ws, owner_whatsapp)
    owner_card = await _card_for(ws, owner_whatsapp, owner_phone)
    admin_card = await _card_for(ws, owner_whatsapp, admin_phone)
    await asyncio.gather(
        _tap(
            client, owner_whatsapp, owner_phone, type="button", button_id=owner_card.buttons[0].id
        ),
        _tap(
            client, owner_whatsapp, admin_phone, type="button", button_id=admin_card.buttons[0].id
        ),
    )
    status, via, _, _ = await _approval(ws, approval_id)
    assert (status, via) == ("approved", "whatsapp")
    items = await _rows(ws, "SELECT kind FROM outbox WHERE approval_id = :i", i=str(approval_id))
    assert [r[0] for r in items] == ["message.send"]
    decided = [a for a in await _audits(ws, approval_id) if a.get("decided_via") == "whatsapp"]
    assert len(decided) == 1
    used = [r for r in await _tokens(ws, approval_id) if r[1] is not None]
    assert len(used) == 1


async def test_a_malformed_step_up_token_is_refused_not_a_500(
    client: httpx.AsyncClient, ws: Workspace, forwarder: Recipient
) -> None:
    approval_id = await _tier_a(ws, forwarder)
    decide = f"{APPROVALS}/{approval_id}/step-up/decide"
    r = await client.post(decide, json={"token": "tökén-é", "action": "approve"}, headers=_mfa(ws))
    assert r.status_code == 422, r.text
    r = await client.post(decide, json={"token": "abc", "action": "approve"}, headers=_mfa(ws))
    assert r.status_code == 409, r.text
    assert r.json()["details"]["code"] == "phone_token_invalid"
    assert (await _approval(ws, approval_id))[0] == "pending"


@pytest.mark.parametrize(
    ("column", "value"), [("role", "viewer"), ("status", "disabled")], ids=["demoted", "disabled"]
)
async def test_a_member_demoted_or_disabled_after_the_card_cannot_decide(
    client: httpx.AsyncClient,
    ws: Workspace,
    owner_whatsapp: FakeOwnerWhatsApp,
    forwarder: Recipient,
    column: str,
    value: str,
) -> None:
    admin = await ws.add_member(Role.ADMIN)
    phone = await _linked(client, ws, owner_whatsapp, headers=admin)
    approval_id = await _tier_a(ws, forwarder)
    card = await _card(ws, owner_whatsapp, phone)
    assert card.buttons
    user_id = await _member_user(ws, admin)
    async with tenant_session(_ctx(ws), ws.sessions) as s:
        await s.execute(
            text(f"UPDATE memberships SET {column} = :v WHERE user_id = :u"),
            {"v": value, "u": user_id},
        )
    await _tap(client, owner_whatsapp, phone, type="button", button_id=card.buttons[0].id)
    assert (await _approval(ws, approval_id))[0] == "pending"
    assert all(r[1] is None for r in await _tokens(ws, approval_id))
