"""The public share page (POR-01, #222): `/api/v1/public/shares/{token}`, with no login — thin.

No auth dependency: the token in the path is the only credential (`PublicShareService`). Every
request from one client IP counts towards 60 a minute (429 past that), before the token is looked
at. Every response, errors included, carries `Cache-Control: no-store`, `Referrer-Policy:
no-referrer` and `X-Robots-Tag: noindex`. Neither problem bodies (`instance`) nor the request's log
lines carry the token's secret, only its public key id (`shl_<key_id>.***`); the routes have no
trace span (`OTEL_EXCLUDED_URLS`, `app/main.py`).
"""

from __future__ import annotations

from collections.abc import Callable, Coroutine
from typing import Annotated, Any, Final

import structlog
from fastapi import APIRouter, Depends, Request, Response
from fastapi.routing import APIRoute

from app.api.deps.public_shares import get_public_share_service
from app.api.ratelimits import public_share_limit
from app.api.screens import screens
from app.core.exceptions import (
    AppError,
    app_error_handler,
    problem,
    unhandled_error_handler,
)
from app.core.logging import get_logger
from app.core.problem_codes import problems
from app.core.problem_codes.public_shares import (
    DOCUMENT_NOT_SHARED,
    DOWNLOAD_NOT_ALLOWED,
    SHARE_NOT_FOUND,
)
from app.schemas.document import SignedUrlRead
from app.schemas.public_shares import PublicShareRead
from app.services.public_share_service import PublicShareService, redacted_token

log = get_logger("public_shares")
PREFIX: Final = "/public/shares"
GONE: Final = 410

PRIVATE_HEADERS: Final[dict[str, str]] = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-Robots-Tag": "noindex",
}


def redact_path(path: str) -> str:
    """The path with the segment after `/public/shares/` replaced by its redacted form."""
    head, sep, rest = path.partition(f"{PREFIX}/")
    if not sep:
        return path
    token, slash, tail = rest.partition("/")
    return f"{head}{sep}{redacted_token(token)}{slash}{tail}"


def _redacted(request: Request) -> Request:
    """The same request with the token's secret gone from its path (problem `instance`)."""
    path = redact_path(request.scope["path"])
    return Request({**request.scope, "path": path, "raw_path": path.encode()}, request.receive)


class PublicShareRoute(APIRoute):
    """Answers every error of these routes itself, from a request whose path carries no secret,
    and adds the private headers to every response, problems included."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handler = super().get_route_handler()

        async def private(request: Request) -> Response:
            try:
                response = await handler(request)
            except AppError as exc:
                safe = _redacted(request)
                if exc.http_status == GONE:
                    # 410 can't be a declared problem code (#972): answered as the app would,
                    # without the declaration check.
                    log.warning("app_error", error_class=exc.error_class.value, status=GONE)
                    extra = {"details": exc.details} if exc.details else None
                    response = problem(exc.error_class, GONE, exc.safe_message, safe, extra)
                else:
                    response = await app_error_handler(safe, exc)
            except Exception as exc:  # noqa: BLE001 - answered like the app, path redacted
                response = await unhandled_error_handler(_redacted(request), exc)
            response.headers.update(PRIVATE_HEADERS)
            return response

        return private


async def redact_token_in_logs() -> None:
    """The request's log lines carry the path; replace the token in it with its public id."""
    path = structlog.contextvars.get_contextvars().get("http_path")
    if isinstance(path, str):
        structlog.contextvars.bind_contextvars(http_path=redact_path(path))


router = APIRouter(prefix=PREFIX, tags=["public"], route_class=PublicShareRoute)

# Redaction first, so even the rate limiter's log line never carries the token.
GUARDS = [Depends(redact_token_in_logs), Depends(public_share_limit)]
SCREENS = screens("POR-01")
VIEW_EXTRA = {**SCREENS, **problems(SHARE_NOT_FOUND)}
DOWNLOAD_EXTRA = {
    **SCREENS,
    **problems(SHARE_NOT_FOUND, DOWNLOAD_NOT_ALLOWED, DOCUMENT_NOT_SHARED),
}
PublicShareSvc = Annotated[PublicShareService, Depends(get_public_share_service)]


@router.get(
    "/{token}",
    response_model=PublicShareRead,
    dependencies=GUARDS,
    summary="A shared shipment, for someone with the link",
    openapi_extra=VIEW_EXTRA,
)
async def get_public_share(token: str, service: PublicShareSvc) -> PublicShareRead:
    """No sign-in. The shipment's status (route, dates, vessel, containers, milestones) and the
    documents the link shows; the invoice value only when the link shows commercial values. Each
    view is counted. 404 `share_not_found` for a malformed or unknown token, a wrong secret or a
    link waiting for approval; 410 `share_expired` / `share_revoked` (only for the right secret);
    429 past 60 requests a minute from one address."""
    return await service.view(token)


@router.get(
    "/{token}/documents/{document_id}/download",
    response_model=SignedUrlRead,
    dependencies=GUARDS,
    summary="Download a shared document (a link valid for at most 5 minutes)",
    openapi_extra=DOWNLOAD_EXTRA,
)
async def download_public_share_document(
    token: str, document_id: str, service: PublicShareSvc
) -> SignedUrlRead:
    """No sign-in. A signed URL valid for at most 5 minutes, only when the link allows downloads
    (else 403 `download_not_allowed`) and shows this document (else 404 `document_not_shared`).
    Each download is recorded on the shipment's history. The token errors are those of the page:
    404 `share_not_found`, 410 `share_expired` / `share_revoked`, 429."""
    return await service.download(token, document_id)


# Where app/api/v1/router.py includes this module's routers (#799).
ROUTER_ORDER: Final[int] = 10_000
