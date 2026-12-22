"""HS classification rows inserted directly, as the app role under RLS (synthetic data only)."""

from __future__ import annotations

import uuid
from datetime import date
from typing import Any

from app.core import clock
from app.core.constants import ActorType
from app.core.ids import new_id
from app.core.tenancy import TenantContext
from app.db.session import tenant_session
from app.models.hs_classification import HsClassificationDecision, HsClassificationRun
from app.models.product import Product
from app.rules.hs_facts import facts_hash, product_facts
from tests.integration.conftest import Workspace


def context(ws: Workspace) -> TenantContext:
    return TenantContext(tenant_id=ws.tenant_id, actor_type=ActorType.SYSTEM)


def option(code: str) -> dict[str, Any]:
    return {
        "line": {
            "country": "IN",
            "code": code,
            "formatted": f"{code[:4]}.{code[4:6]}.{code[6:]}",
            "schedule": "ITC-HS",
            "hs6": code[:6],
            "description": "Synthetic line",
            "unit": "KGM",
            "edition": "Synthetic edition",
            "valid_from": "2024-10-10",
            "valid_to": None,
        },
        "why": "The product states this species.",
        "supporting": ["f1"],
        "opposing": [],
        "unresolved": [],
        "confidence": 0.8,
    }


async def hs_run(
    ws: Workspace, product_id: str, *codes: str, on: date | None = None, **kw: Any
) -> str:
    """A run that offered `codes` for the product as it is now; returns its id."""
    run_id = new_id()
    async with tenant_session(context(ws), ws.sessions) as s:
        product = await s.get(Product, uuid.UUID(product_id))
        assert product is not None
        values: dict[str, Any] = {
            "id": run_id,
            "tenant_id": ws.tenant_id,
            "product_id": product.id,
            "country": "IN",
            "classified_on": on or clock.now().date(),
            "state": "options",
            "facts_hash": facts_hash(product_facts(product)),
            "facts": [{"id": "f1", "fact": "name", "value": product.name, "source": "product"}],
            "candidates": list(codes),
            "options": [option(c) for c in codes],
            **kw,
        }
        s.add(HsClassificationRun(**values))
    return str(run_id)


async def hs_decision(ws: Workspace, product_id: str, **kw: Any) -> str:
    """A decision row as given, past the service (for the database's own checks)."""
    decision_id = new_id()
    values: dict[str, Any] = {
        "id": decision_id,
        "tenant_id": ws.tenant_id,
        "product_id": uuid.UUID(product_id),
        "country": "IN",
        "classified_on": clock.now().date(),
        "outcome": "approved",
        "code": "03061720",
        "facts_hash": "0" * 64,
        **kw,
    }
    async with tenant_session(context(ws), ws.sessions) as s:
        s.add(HsClassificationDecision(**values))
    return str(decision_id)
