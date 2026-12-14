"""Money row locks re-read the row (#1081): a session that already holds an invoice, a receipt or
an advance must see what another transaction committed before its locked read, so amounts are
never decided on stale figures. Synthetic data."""

from __future__ import annotations

import uuid
from collections.abc import Iterator

import httpx
import pytest
from sqlalchemy import update

from app.core import clock
from app.core.constants import ActorType
from app.core.tenancy import TenantContext
from app.db.session import tenant_session
from app.models.money import OrderAdvance
from app.models.payments import Invoice, PaymentReceived
from app.repositories.money import AdvanceRepository
from app.repositories.payments import InvoiceRepository, PaymentRepository
from tests.integration.conftest import Workspace
from tests.integration.money.support import receipt_as_advance
from tests.integration.payments.support import NOW, payment, receivable


@pytest.fixture(autouse=True)
def frozen() -> Iterator[None]:
    with clock.frozen_at(NOW):
        yield


def _ctx(ws: Workspace) -> TenantContext:
    return TenantContext(tenant_id=ws.tenant_id, actor_type=ActorType.SYSTEM)


async def _bump(
    ws: Workspace, model: type[Invoice | PaymentReceived | OrderAdvance], id: uuid.UUID
) -> None:
    """Another request changes the row and commits."""
    async with tenant_session(_ctx(ws), ws.sessions) as s:
        await s.execute(update(model).where(model.id == id).values(version=model.version + 1))


async def test_invoice_locks_see_a_change_committed_after_the_session_read_it(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    inv_id = uuid.UUID((await receivable(client, ws)).invoice["id"])
    async with tenant_session(_ctx(ws), ws.sessions) as s:
        repo = InvoiceRepository(s)
        held = await repo.get_one(inv_id)
        assert held is not None
        version = held.version
        await _bump(ws, Invoice, inv_id)
        locked = await repo.get_one(inv_id, lock=True)
        assert locked is held
        assert locked.version == version + 1
    # lock_many, in a fresh request (the lock above is held until its transaction ends).
    async with tenant_session(_ctx(ws), ws.sessions) as s:
        repo = InvoiceRepository(s)
        held = await repo.get_one(inv_id)
        assert held is not None
        await _bump(ws, Invoice, inv_id)
        many = await repo.lock_many([inv_id])
        assert many[inv_id] is held
        assert held.version == version + 2


async def test_receipt_lock_sees_a_change_committed_after_the_session_read_it(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    pay_id = uuid.UUID((await payment(client, ws, "500.00"))["id"])
    async with tenant_session(_ctx(ws), ws.sessions) as s:
        repo = PaymentRepository(s)
        held = await repo.get_one(pay_id)
        assert held is not None
        version = held.version
        await _bump(ws, PaymentReceived, pay_id)
        locked = await repo.get_one(pay_id, lock=True)
        assert locked is held
        assert locked.version == version + 1


async def test_advance_lock_sees_a_change_committed_after_the_session_read_it(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    so = (await receivable(client, ws)).so
    (adv,) = (await receipt_as_advance(client, ws, so["id"], "100.00"))["advances"]
    adv_id = uuid.UUID(adv["id"])
    async with tenant_session(_ctx(ws), ws.sessions) as s:
        repo = AdvanceRepository(s)
        # AdvanceService._locked reads the advance unlocked first, then locks it.
        held = await repo.get_one(adv_id)
        assert held is not None
        version = held.version
        await _bump(ws, OrderAdvance, adv_id)
        locked = await repo.get_one(adv_id, lock=True)
        assert locked is held
        assert locked.version == version + 1
