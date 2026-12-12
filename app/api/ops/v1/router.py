"""Aggregates the `/ops/v1` routers (#168, ADR 0269). The operator guard is a router-level
dependency, so every route included here (#169, #171 and later) is covered without remembering it.
Writes are deny-by-default: only `operator` may call a non-GET route unless the endpoint widens it
with `ops_write_roles(...)`."""

from fastapi import APIRouter, Depends

from app.api.ops.deps import get_operator, ops_write_guard
from app.api.ops.v1 import me

OPS_GUARDS = [Depends(get_operator), Depends(ops_write_guard)]
ops_router = APIRouter(tags=["ops"], dependencies=OPS_GUARDS)
ops_router.include_router(me.router)

# --- #711 ops credits
from app.api.ops.v1 import credits  # noqa: E402

ops_router.include_router(credits.router)
# --- end #711


# --- #708 platform insights
from app.api.ops.v1 import insights  # noqa: E402

ops_router.include_router(insights.router)
# --- end #708


# --- #715 ops workspaces
from app.api.ops.v1 import workspaces  # noqa: E402

ops_router.include_router(workspaces.router)
# --- end #715

# --- #741 credit policy
from app.api.ops.v1 import credit_policy  # noqa: E402

ops_router.include_router(credit_policy.router)
# --- end #741

# --- #713 sign-up approval
from app.api.ops.v1 import signups  # noqa: E402

ops_router.include_router(signups.router)
# --- end #713

# --- #717 usage limits
from app.api.ops.v1 import limits  # noqa: E402

ops_router.include_router(limits.router)
# --- end #717

# --- #716 platform AI override
from app.api.ops.v1 import ai_overrides  # noqa: E402

ops_router.include_router(ai_overrides.router)
# --- end #716

# --- #169 regulatory watch
from app.api.ops.v1 import reg_sources  # noqa: E402

ops_router.include_router(reg_sources.router)
# --- end #169
