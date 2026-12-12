"""Request rate limits for auth-sensitive and webhook endpoints (ADR 0066, ASVS V2.2.1/V11.1.4).

Built on the `RateLimiter` port (fixed windows in Redis). Keys carry the scope and either the
client IP (before authentication: webhooks, sign-in failures) or the tenant and user (after it).
`HTTP_RATE_LIMITS=false` turns them off (the hermetic test suite does, so hundreds of requests from
one test client don't trip them; the limits have their own tests).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from enum import StrEnum

from fastapi import Depends, Request

from app.clients.ratelimit.base import RateLimiter, RateLimiterUnavailableError
from app.clients.ratelimit.factory import get_rate_limiter
from app.core import copy
from app.core.config import get_settings
from app.core.exceptions import TooManyRequestsError
from app.core.logging import get_logger
from app.schemas.auth import CurrentUser

log = get_logger("ratelimit")


class LimitScope(StrEnum):
    AUTH_FAILURE = "auth-failure"
    WEBHOOK = "webhook"
    SENSITIVE = "sensitive"
    # --- #222 public share
    PUBLIC_SHARE = "public-share"


def get_request_rate_limiter() -> RateLimiter:
    """Overridden in tests."""
    return get_rate_limiter()


def client_ip(request: Request) -> str:
    # uvicorn --proxy-headers already resolved X-Forwarded-For from trusted proxies only.
    return request.client.host if request.client else "unknown"


async def enforce(
    limiter: RateLimiter,
    key: str,
    *,
    limit: int,
    window_s: int,
    fail_open: bool,
    message: str = copy.SECURITY["too_many_requests"],
) -> None:
    """Count one use of `key`; raise 429 once `limit` is passed in the window. When the counter
    store is down, `fail_open` lets the request through (logged); otherwise it is refused."""
    if not get_settings().http_rate_limits:
        return
    try:
        decision = await limiter.hit(key, limit=limit, window_s=window_s)
    except RateLimiterUnavailableError:
        log.warning("rate_limiter_unavailable", limit_key=key, fail_open=fail_open)
        if fail_open:
            return
        raise TooManyRequestsError(
            copy.SECURITY["too_many_requests"].format(seconds=window_s), retry_after_s=window_s
        ) from None
    if not decision.allowed:
        log.warning("rate_limited", limit_key=key, retry_after_s=decision.retry_after_s)
        raise TooManyRequestsError(
            message.format(seconds=decision.retry_after_s),
            retry_after_s=decision.retry_after_s,
            context={"limit_key": key},
        )


def webhook_limit(provider: str) -> Callable[..., Awaitable[None]]:
    """Per provider and client IP. Fails open: deliveries are signed, and dropping them loses data."""

    async def _limit(
        request: Request, limiter: RateLimiter = Depends(get_request_rate_limiter)
    ) -> None:
        await enforce(
            limiter,
            f"{LimitScope.WEBHOOK}:{provider}:{client_ip(request)}",
            limit=get_settings().webhook_requests_per_minute,
            window_s=60,
            fail_open=True,
        )

    return _limit


async def record_auth_failure(request: Request, limiter: RateLimiter) -> None:
    """Called when a bearer token is refused. Past the limit the client gets 429 instead of 401
    until the window ends, which throttles token guessing and JWKS/DB load from one address."""
    await enforce(
        limiter,
        f"{LimitScope.AUTH_FAILURE}:{client_ip(request)}",
        limit=get_settings().auth_failures_per_minute,
        window_s=60,
        fail_open=True,
        message=copy.SECURITY["too_many_sign_in_failures"],
    )


def sensitive_action_limit(action: str) -> Callable[..., Awaitable[None]]:
    """Per tenant and user, per hour, for owner-level actions (export, delete, member changes,
    connecting integrations). Fails closed: these are never urgent."""
    from app.api.deps import get_current_user

    async def _limit(
        current: CurrentUser = Depends(get_current_user),
        limiter: RateLimiter = Depends(get_request_rate_limiter),
    ) -> None:
        await enforce(
            limiter,
            f"{LimitScope.SENSITIVE}:{action}:{current.tenant_id}:{current.user_id}",
            limit=get_settings().sensitive_actions_per_hour,
            window_s=3600,
            fail_open=False,
        )

    return _limit


# --- #222 public share
# The public share page and its downloads (POR-01): per client IP, counted before the token is
# looked at, so unknown tokens are throttled too.
PUBLIC_SHARE_REQUESTS_PER_MINUTE = 60


async def public_share_limit(
    request: Request, limiter: RateLimiter = Depends(get_request_rate_limiter)
) -> None:
    """Fails open like the invitation preview: a token carries 256 random bits, so guessing is
    hopeless anyway, and a counter outage should not break a link someone was sent."""
    await enforce(
        limiter,
        f"{LimitScope.PUBLIC_SHARE}:{client_ip(request)}",
        limit=PUBLIC_SHARE_REQUESTS_PER_MINUTE,
        window_s=60,
        fail_open=True,
    )


# --- end #222
