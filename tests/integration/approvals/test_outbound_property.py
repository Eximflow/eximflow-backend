"""Property-based: no outbound item without a person's approval or a matching policy, and never
one for a NEVER_AUTOMATIC action, whatever sequence of proposals, policies and decisions happens
(BUILD_PROMPT §16 M5 acceptance; CLAUDE.md rule 2)."""

from __future__ import annotations

import contextlib
import uuid
from decimal import Decimal

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy import select

from app.core.approval_constants import (
    AUTOMATION_ACTIONS,
    NEVER_AUTOMATIC,
    SENSITIVE_RECIPIENT_CLASSES,
    ActionType,
    ApprovalStatus,
    AutomationKey,
    AutonomyLevel,
    RecipientClass,
    action_spec,
)
from app.core.autonomy import policy_violation
from app.core.autonomy_gates import gate_allows, gate_for
from app.core.constants import ActorType
from app.core.exceptions import AppError
from app.core.provenance import ContentProvenance, Provenance
from app.core.tenancy import TenantContext
from app.db.session import tenant_session
from app.models.approval import Approval, AutonomyPolicy
from app.models.outbox import OutboxItem
from app.repositories.approval import ApprovalRepositories
from app.schemas.approval import ApproveRequest, RejectRequest
from app.services.approval_service import ApprovalService
from tests.integration.approvals.conftest import (
    Recipient,
    actor,
    human_ctx,
    make_recipient,
    mark_contacted,
    proposal,
    propose,
    set_policy,
)
from tests.integration.conftest import Workspace, WorkspaceFactory
from tests.integration.member_notifications import (
    active_member_emails,
    split_member_notifications,
)

ROLES = [("freight_forwarder",), ("customer",), ("supplier",), ("bank",)]
CLASSES = [c for c in RecipientClass if c is not RecipientClass.NEW_RECIPIENT]


def _payload(action: ActionType) -> dict[str, object]:
    if action_spec(action).sends_message:
        return {"subject": "Update", "body": "Hi, the SI draft is attached for review."}
    return {"note": "internal decision", "document_id": str(uuid.uuid4())}


async def _propose(ws: Workspace, data: st.DataObject, recipients: list[Recipient]) -> None:
    automation = data.draw(st.sampled_from(sorted(AutomationKey)), "automation")
    action = data.draw(st.sampled_from(sorted(AUTOMATION_ACTIONS[automation])), "action")
    spec = action_spec(action)
    r = data.draw(st.sampled_from(recipients), "recipient")
    body: dict[str, object] = {
        "automation": automation,
        "action_type": action,
        "payload": _payload(action),
        "confidence": data.draw(
            st.none() | st.decimals(min_value=0, max_value=1, places=2), "confidence"
        ),
        "risk_flags": data.draw(st.lists(st.sampled_from(["fraud_signal"]), max_size=1), "flags"),
        # Where it came from (ADR 0213): any stated provenance, or none at all.
        "trigger_provenance": data.draw(st.none() | st.sampled_from(sorted(Provenance)), "trig"),
        "content_provenance": data.draw(
            st.none() | st.sampled_from(sorted(ContentProvenance)), "content"
        ),
    }
    if spec.sends_message:
        body["channel"] = data.draw(st.sampled_from(["email", "whatsapp"]), "channel")
    else:
        body.update(channel=None, recipient_contact_ids=[])
        if not data.draw(st.booleans(), "with_party"):
            body["recipient_party_id"] = None
    if spec.affects_money:
        body["money"] = {"amount": "1500", "currency": "USD"}
    await propose(ws, proposal(r, **body))


async def _set_policy(ws: Workspace, data: st.DataObject) -> None:
    automation = data.draw(st.sampled_from(sorted(AutomationKey)), "p_automation")
    action = data.draw(st.sampled_from(sorted(AUTOMATION_ACTIONS[automation])), "p_action")
    cls = data.draw(st.sampled_from(CLASSES), "p_class")
    level = data.draw(st.sampled_from(sorted(AutonomyLevel)), "p_level")
    threshold = data.draw(st.none() | st.decimals(min_value=0, max_value=1, places=2), "thr")
    if policy_violation(action, cls, level) is not None:
        level = AutonomyLevel.ALWAYS_ASK  # the database refuses these (never list, sensitive)
    if data.draw(st.booleans(), "raw_row"):
        # A permissive row stored without the gate check, as rows from before gates existed:
        # routing must still refuse ungated pairs and levels (ADR 0213).
        ctx = TenantContext(tenant_id=ws.tenant_id, actor_type=ActorType.SYSTEM)
        async with tenant_session(ctx, ws.sessions) as s:
            repos = ApprovalRepositories.on(s)
            row = await repos.policies.get_or_create_locked(
                tenant_id=ws.tenant_id,
                automation=automation.value,
                action_type=action.value,
                recipient_class=cls.value,
                actor_id=None,
            )
            row.level = level.value
            row.confidence_threshold = threshold
            await repos.policies.flush()
        return
    # Through the service, levels the autonomy gate doesn't reach are refused (409, ADR 0213);
    # the helper seeds met evidence for the rest.
    if not gate_allows(action, cls, level):
        level = AutonomyLevel.ALWAYS_ASK
    await set_policy(
        ws,
        automation=automation,
        action_type=action,
        recipient_class=cls,
        level=level,
        threshold=threshold,
    )


async def _decide(ws: Workspace, data: st.DataObject) -> None:
    owner = await actor(ws)
    ctx = human_ctx(ws, owner)
    async with tenant_session(ctx, ws.sessions) as s:
        pending = list(
            (await s.execute(select(Approval.id).where(Approval.status == "pending"))).scalars()
        )
    if not pending:
        return
    approval_id = data.draw(st.sampled_from(sorted(pending)), "pending")
    choice = data.draw(st.sampled_from(["approve", "approve_similar", "reject"]), "choice")
    request = (
        RejectRequest(reason="no")
        if choice == "reject"
        else ApproveRequest(allow_similar=choice == "approve_similar")
    )
    # Refusals (never-automatic allow-similar, limits) are fine; they must change nothing.
    with contextlib.suppress(AppError):
        async with tenant_session(ctx, ws.sessions) as s:
            service = ApprovalService(ctx, ApprovalRepositories.on(s))
            if isinstance(request, RejectRequest):
                await service.reject(approval_id, request, owner)
            else:
                await service.approve(approval_id, request, owner)


async def _check_invariants(ws: Workspace) -> None:
    ctx = TenantContext(tenant_id=ws.tenant_id, actor_type=ActorType.SYSTEM)
    async with tenant_session(ctx, ws.sessions) as s:
        items = list((await s.execute(select(OutboxItem))).scalars())
        approvals = {a.id: a for a in (await s.execute(select(Approval))).scalars()}
        policies = {p.id: p for p in (await s.execute(select(AutonomyPolicy))).scalars()}
        members = await active_member_emails(s)
    # "Approval waiting" emails to the members who may decide carry no approval of their own;
    # they are checked to reach members only. Every other item owes an approval.
    for item in split_member_notifications(items, members):
        if item.idempotency_key.startswith("history:"):
            continue  # seeded "earlier message" rows
        assert item.approval_id is not None, "outbox item without an approval"
        approval = approvals[item.approval_id]
        assert approval.outbox_item_id == item.id
        assert approval.status in {
            ApprovalStatus.APPROVED,
            ApprovalStatus.EDITED_AND_APPROVED,
            ApprovalStatus.CANCELLED,
        }
        if approval.decided_by is None:
            # Decided by a policy: it must be the exact, permissive policy for this action.
            assert approval.autonomy_policy_id is not None
            policy = policies[approval.autonomy_policy_id]
            assert (policy.automation, policy.action_type, policy.recipient_class) == (
                approval.automation,
                approval.action_type,
                approval.recipient_class,
            )
            assert approval.action_type not in NEVER_AUTOMATIC
            assert approval.recipient_class not in SENSITIVE_RECIPIENT_CLASSES
            # Only a gated pair, a stated trigger it may act on, our template (ADR 0213).
            assert (
                gate_for(ActionType(approval.action_type), RecipientClass(policy.recipient_class))
                is not None
            )
            assert approval.content_provenance == "template"
            assert approval.trigger_provenance is not None
            assert approval.trigger_provenance != "ai_untrusted_input" or (
                approval.action_type == ActionType.SEND_REMINDER
            )
            assert not approval.first_contact
            assert approval.risk_flags == []
            assert item.not_before is not None, "automatic items always get an undo window"
        if approval.action_type in NEVER_AUTOMATIC:
            assert approval.decided_by is not None
        if item.kind == "message.send":
            assert item.payload["recipient"]["contact_ids"] == [
                str(c) for c in approval.recipient_contact_ids
            ]
    for policy in policies.values():
        if policy.level != AutonomyLevel.ALWAYS_ASK:
            assert (
                policy_violation(
                    ActionType(policy.action_type),
                    RecipientClass(policy.recipient_class),
                    AutonomyLevel(policy.level),
                )
                is None
            )


@settings(
    max_examples=20,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)
@given(data=st.data())
@pytest.mark.usefixtures("whatsapp_feature_enabled")
async def test_property_nothing_leaves_without_approval_or_policy(
    make_workspace: WorkspaceFactory, data: st.DataObject
) -> None:
    # A fresh workspace per example: draws must not depend on earlier examples' rows.
    ws = await make_workspace()
    recipients: list[Recipient] = []
    for roles in ROLES:
        r = await make_recipient(ws, roles=roles)
        if data.draw(st.booleans(), f"contacted {roles}"):
            await mark_contacted(ws, r)
        recipients.append(r)
    steps = data.draw(
        st.lists(st.sampled_from(["propose", "policy", "decide"]), min_size=3, max_size=10),
        "steps",
    )
    for step in steps:
        if step == "propose":
            await _propose(ws, data, recipients)
        elif step == "policy":
            await _set_policy(ws, data)
        else:
            await _decide(ws, data)
    await _check_invariants(ws)


async def test_the_database_refuses_automatic_never_automatic_approvals(ws: Workspace) -> None:
    """Defence in depth: even a buggy service can't store a policy-decided money movement."""
    import pytest
    from sqlalchemy.exc import IntegrityError

    await set_policy(ws)  # a real policy row to point at
    ctx = TenantContext(tenant_id=ws.tenant_id, actor_type=ActorType.SYSTEM)
    async with tenant_session(ctx, ws.sessions) as s:
        policy_id = (await s.execute(select(AutonomyPolicy.id))).scalar_one()

    async def insert(row: object) -> None:
        async with tenant_session(ctx, ws.sessions) as s:
            s.add(row)
            await s.flush()

    with pytest.raises(IntegrityError):
        await insert(
            Approval(
                tenant_id=ws.tenant_id,
                automation="purser",
                action_type="move_money",
                summary="x",
                payload={},
                route="auto_with_undo",
                route_reason="policy_allows",
                status="approved",
                recipient_class="bank",
                autonomy_policy_id=policy_id,
                money_amount=Decimal("1"),
                money_currency="USD",
            )
        )
    with pytest.raises(IntegrityError):
        await insert(
            AutonomyPolicy(
                tenant_id=ws.tenant_id,
                automation="purser",
                action_type="change_bank_details",
                recipient_class="bank",
                level="act_then_tell",
            )
        )
