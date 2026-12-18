"""Inbox endpoints — thin: threads, messages, bodies, manual linking."""

from __future__ import annotations

import uuid
from typing import Annotated, Final

from fastapi import APIRouter, Depends, Header, Query

from app.api.deps import get_inbox_service, require
from app.api.screens import screens
from app.core.http import parse_if_match
from app.core.integration_constants import ThreadChannel
from app.core.permissions import Permission
from app.schemas.inbox import InboxFilter, MessageBody, ThreadDetail, ThreadLink, ThreadSummary
from app.schemas.pagination import Page
from app.services.inbox_service import InboxService

router = APIRouter(prefix="/inbox", tags=["inbox"])

READ = [Depends(require(Permission.TRADE_READ))]
WRITE = [Depends(require(Permission.TRADE_WRITE))]


@router.get(
    "/threads",
    response_model=Page[ThreadSummary],
    dependencies=READ,
    openapi_extra=screens("INB-01", "INB-02", "INB-03"),
)
async def list_threads(
    filter: InboxFilter = InboxFilter.ALL,
    channel: ThreadChannel | None = None,
    cursor: str | None = None,
    limit: Annotated[int | None, Query(ge=1, le=200)] = None,
    service: InboxService = Depends(get_inbox_service),
) -> Page[ThreadSummary]:
    return await service.list_threads(
        filter=filter, channel=channel.value if channel else None, cursor=cursor, limit=limit
    )


@router.get(
    "/threads/{thread_id}",
    response_model=ThreadDetail,
    dependencies=READ,
    openapi_extra=screens("INB-01", "INB-02", "INB-03"),
)
async def get_thread(
    thread_id: uuid.UUID, service: InboxService = Depends(get_inbox_service)
) -> ThreadDetail:
    return await service.get_thread(thread_id)


@router.post(
    "/threads/{thread_id}/link",
    response_model=ThreadSummary,
    dependencies=WRITE,
    openapi_extra=screens("INB-01", "INB-02", "INB-03"),
)
async def link_thread(
    thread_id: uuid.UUID,
    body: ThreadLink,
    service: InboxService = Depends(get_inbox_service),
    if_match: Annotated[str | None, Header()] = None,
) -> ThreadSummary:
    return await service.link(
        thread_id, body, expected_version=parse_if_match(if_match) if if_match is not None else None
    )


@router.get(
    "/messages/{message_id}/body",
    response_model=MessageBody,
    dependencies=READ,
    openapi_extra=screens("INB-01", "INB-02", "INB-03"),
)
async def message_body(
    message_id: uuid.UUID, service: InboxService = Depends(get_inbox_service)
) -> MessageBody:
    return await service.message_body(message_id)


# Where app/api/v1/router.py includes this module's routers (#799).
ROUTER_ORDER: Final[int] = 590
