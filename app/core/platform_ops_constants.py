"""Platform operators, `/ops/v1` and the regulatory-watch base tables (#168, ADR 0269).

The platform system workspace is one `tenants` row (`is_platform = true`) that platform-level AI
runs (regulatory watch, #169) run under, so `ai_runs`, budgets and RLS work unchanged. It never
has an organisation, so no token ever reaches it. Migration 0615 inlines the same id.
"""

from __future__ import annotations

import uuid
from enum import StrEnum
from typing import Final

PLATFORM_TENANT_ID: Final = uuid.UUID("00000000-0000-4000-a000-000000000001")
PLATFORM_TENANT_SLUG: Final = "eximflow-platform"
PLATFORM_TENANT_NAME: Final = "EximFlow platform"
PLATFORM_HOME_CELL: Final = "platform"

# Problem `details.code` values (§2 decision 2). #171 uses `operator_only` for tenant tokens.
OPERATOR_ONLY_CODE: Final = "operator_only"
OPS_STEP_UP_CODE: Final = "step_up_required"
# A staff-organisation token on the tenant API (`/api/v1`): staff are never workspace members.
STAFF_ORG_NOT_A_WORKSPACE_CODE: Final = "staff_org_not_a_workspace"

# `ops_audit.actor_label` for changes made from the command line (no signed-in operator).
CLI_ACTOR_LABEL: Final = "cli"
NOTE_MAX: Final = 500
SHA256_HEX_PATTERN: Final = "^[0-9a-f]{64}$"


class OperatorRole(StrEnum):
    OPERATOR = "operator"
    REVIEWER = "reviewer"


class OpsAuditAction(StrEnum):
    OPERATOR_GRANTED = "operator.granted"
    OPERATOR_REVOKED = "operator.revoked"
    # --- #711 ops credits
    CREDITS_TOPPED_UP = "credits.topped_up"
    CREDITS_ADJUSTED = "credits.adjusted"
    CREDIT_REQUEST_GRANTED = "credit_request.granted"
    CREDIT_REQUEST_DECLINED = "credit_request.declined"
    # --- end #711
    # --- #715 ops workspaces
    WORKSPACE_SUSPENDED = "workspace.suspended"
    WORKSPACE_RESUMED = "workspace.resumed"
    # --- end #715
    # --- #741 credit policy
    CREDIT_POLICY_DEFAULTS_CHANGED = "credit_policy.defaults_changed"
    CREDIT_POLICY_OVERRIDE_SET = "credit_policy.override_set"
    CREDIT_POLICY_OVERRIDE_CLEARED = "credit_policy.override_cleared"
    CREDIT_RATE_ADDED = "credit_rate.added"
    # --- end #741
    # --- #717 usage limits
    USAGE_LIMITS_DEFAULTS_CHANGED = "usage_limits.defaults_changed"
    WORKSPACE_LIMIT_SET = "workspace.limit_set"
    WORKSPACE_LIMIT_CLEARED = "workspace.limit_cleared"
    # --- end #717
    # --- #716 platform AI override
    WORKSPACE_AI_OVERRIDE_SET = "workspace.ai_override_set"
    WORKSPACE_AI_OVERRIDE_CLEARED = "workspace.ai_override_cleared"
    # --- end #716
    # --- #169 regulatory watch
    REG_SOURCE_CREATED = "reg_source.created"
    REG_SOURCE_UPDATED = "reg_source.updated"
    # --- end #169


class OpsAuditTarget(StrEnum):
    USER = "user"
    # --- #711 ops credits
    WORKSPACE = "workspace"
    # --- end #711
    # --- #741 credit policy
    PLATFORM_SETTING = "platform_setting"
    CREDIT_RATE = "credit_rate"
    # --- end #741
    # --- #169 regulatory watch
    REG_SOURCE = "reg_source"
    # --- end #169


class RegSourceKind(StrEnum):
    HTML = "html"
    PDF = "pdf"
    RSS = "rss"
    API = "api"


class RegSourceStatus(StrEnum):
    OK = "ok"
    FAILING = "failing"
    BLOCKED_BY_TERMS = "blocked_by_terms"


class ProposalKind(StrEnum):
    PARAMETER = "parameter"
    THRESHOLD = "threshold"
    INCENTIVE = "incentive"
    DECLARATION = "declaration"
    TAX_ID = "tax_id"
    DOCUMENT = "document"


class ProposalValueType(StrEnum):
    DECIMAL = "decimal"
    PERCENT = "percent"
    DAYS = "days"
    MONTHS = "months"
    MONEY = "money"
    TEXT = "text"
    LIST = "list"
    DATE = "date"


class ProposalStatus(StrEnum):
    PROPOSED = "proposed"
    APPROVED = "approved"
    APPLIED = "applied"
    REJECTED = "rejected"
    SUPERSEDED = "superseded"


# --- #714 platform holds (ADR 0704)
from app.core.data_rights_constants import DataRightsTimer  # noqa: E402


class PlatformHold(StrEnum):
    """EximFlow has put the workspace on hold (`tenants.platform_hold`; null = no hold)."""

    PENDING_APPROVAL = "pending_approval"
    SUSPENDED = "suspended"
    DECLINED = "declined"


# The 403 `details.code` on every tenant route while a hold is on.
HOLD_ERROR_CODES: Final[dict[PlatformHold, str]] = {
    hold: f"workspace_{hold.value}" for hold in PlatformHold
}
# Routes a held workspace's members may still call, as (method, path template under the
# `/api/v1` prefix): the app needs them to render the hold screen. `PATCH /me` is not one.
# `GET /me/workspaces` (#931) lists only the caller's own memberships (the switch-workspace link).
HOLD_ALLOWED_ROUTES: Final[frozenset[tuple[str, str]]] = frozenset(
    {("GET", "/me"), ("GET", "/workspace/access"), ("GET", "/me/workspaces")}
)
# Timer kinds that still fire while a workspace is on hold: every data-rights timer, so a declined
# sign-up is deleted on schedule and the retention purges that follow it (scheduled after the
# workspace is already `deleted`, its hold still set) run too. Migration 0707 inlines the same list
# in `due_timer_tenants`.
HOLD_EXEMPT_TIMER_KINDS: Final[frozenset[str]] = frozenset(k.value for k in DataRightsTimer)
HOLD_REASON_MAX: Final = 500
WORKSPACE_ALREADY_HELD_CODE: Final = "workspace_already_held"
WORKSPACE_NOT_HELD_CODE: Final = "workspace_not_held"
WORKSPACE_NOT_FOUND_CODE: Final = "workspace_not_found"
# --- end #714


# --- #730 inbound parking (ADR 0761)
class ParkedInboundTimer(StrEnum):
    """Inbound items received while the workspace was on hold; they fire after release."""

    MESSAGE = "inbound.parked_message"
    LEAD = "inbound.parked_lead"


PARKED_MESSAGE_SUBJECT: Final = "integration_connection"
PARKED_LEAD_SUBJECT: Final = "lead_source"
# --- end #730


# --- #713 sign-up approval (ADR 0705)
SIGNUP_APPROVAL_REQUIRED: Final = "signup_approval_required"
SIGNUP_NOT_PENDING_CODE: Final = "signup_not_pending"
SIGNUP_NOTE_MAX: Final = 500
SIGNUP_LIST_MAX: Final = 500
SIGNUP_LIST_DEFAULT: Final = 200


class SignupStatus(StrEnum):
    """A self-service sign-up as operators see it, from the workspace's hold."""

    PENDING = "pending"
    ACTIVE = "active"
    DECLINED = "declined"


class SignupFilter(StrEnum):
    PENDING = "pending"
    ACTIVE = "active"
    DECLINED = "declined"
    ALL = "all"


class SignupOpsAction(StrEnum):
    SETTING_CHANGED = "settings.signup_approval_changed"
    APPROVED = "signup.approved"
    DECLINED = "signup.declined"


SIGNUP_SETTING_TARGET: Final = "setting"
SIGNUP_DECISION_ACTIONS: Final = (SignupOpsAction.APPROVED.value, SignupOpsAction.DECLINED.value)
SIGNUP_APPROVED_EVENT: Final = "workspace.signup_approved"
SIGNUP_DECLINED_EVENT: Final = "workspace.signup_declined"
# The outbox kind of a plain-text email to a person who is not a member of the workspace whose
# outbox carries it (the decline notice rides the platform workspace's outbox).
OPERATOR_EMAIL_KIND: Final = "operator.email"
# --- end #713
