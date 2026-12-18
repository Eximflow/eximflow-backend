"""The caller's own channels: link a WhatsApp number with a one-time code and choose which alerts
arrive there, and when (AI-15, #124, ADR 0210 §7). Every member manages only their own link; no
permission beyond being a signed-in member is needed."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Response, status

from app.api.deps.owner_channel import get_owner_channel_service
from app.api.screens import screens
from app.core import channel_hold
from app.core.problem_codes import problems
from app.core.problem_codes.owner_channel import (
    LINK_CODE_ATTEMPTS_EXCEEDED,
    LINK_CODE_EXPIRED,
    LINK_CODE_INVALID,
    LINK_CODE_RATE_LIMITED,
    OWNER_WHATSAPP_NOT_LINKED,
    OWNER_WHATSAPP_NUMBER_TAKEN,
    OWNER_WHATSAPP_PREFS_INVALID,
    OWNER_WHATSAPP_UNAVAILABLE,
)
from app.schemas.owner_channel import (
    ChannelRead,
    WhatsAppLinkCreate,
    WhatsAppLinkStarted,
    WhatsAppPreferencesUpdate,
    WhatsAppVerify,
)
from app.services.owner_channel_service import OwnerChannelService

router = APIRouter(prefix="/me/channels", tags=["workspace"])

Service = Annotated[OwnerChannelService, Depends(get_owner_channel_service)]


@router.get(
    "",
    response_model=list[ChannelRead],
    operation_id="list_my_channels",
    summary="My linked channels (WhatsApp) and what I get on them",
    openapi_extra={**screens("AI-15"), **problems()},
)
async def list_my_channels(service: Service) -> list[ChannelRead]:
    return await service.list_channels()


@router.post(
    "/whatsapp",
    response_model=WhatsAppLinkStarted,
    status_code=status.HTTP_202_ACCEPTED,
    operation_id="link_whatsapp",
    summary="Send a one-time code to my WhatsApp number to link it",
    openapi_extra={
        **screens("AI-15"),
        **problems(OWNER_WHATSAPP_UNAVAILABLE, OWNER_WHATSAPP_NUMBER_TAKEN, LINK_CODE_RATE_LIMITED),
    },
)
async def link_whatsapp(body: WhatsAppLinkCreate, service: Service) -> WhatsAppLinkStarted:
    channel_hold.require_available("whatsapp")
    return await service.link(body)


@router.post(
    "/whatsapp/verify",
    response_model=ChannelRead,
    operation_id="verify_whatsapp",
    summary="Confirm my WhatsApp number with the code it received",
    openapi_extra={
        **screens("AI-15"),
        **problems(
            OWNER_WHATSAPP_UNAVAILABLE,
            OWNER_WHATSAPP_NUMBER_TAKEN,
            LINK_CODE_INVALID,
            LINK_CODE_EXPIRED,
            LINK_CODE_ATTEMPTS_EXCEEDED,
        ),
    },
)
async def verify_whatsapp(body: WhatsAppVerify, service: Service) -> ChannelRead:
    channel_hold.require_available("whatsapp")
    return await service.verify(body)


@router.delete(
    "/whatsapp",
    status_code=status.HTTP_204_NO_CONTENT,
    operation_id="unlink_whatsapp",
    summary="Unlink my WhatsApp number",
    openapi_extra={**screens("AI-15"), **problems()},
)
async def unlink_whatsapp(service: Service) -> Response:
    await service.unlink()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.put(
    "/whatsapp/preferences",
    response_model=ChannelRead,
    operation_id="set_whatsapp_preferences",
    summary="Choose which alerts I get on WhatsApp, and my quiet hours",
    openapi_extra={
        **screens("AI-15"),
        **problems(OWNER_WHATSAPP_NOT_LINKED, OWNER_WHATSAPP_PREFS_INVALID),
    },
)
async def set_whatsapp_preferences(
    body: WhatsAppPreferencesUpdate, service: Service
) -> ChannelRead:
    channel_hold.require_available("whatsapp")
    return await service.set_preferences(body)
