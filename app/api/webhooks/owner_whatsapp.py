"""`POST /api/v1/webhooks/owner-whatsapp` — messages from members' own phones (#124).

No bearer auth: the provider signature over the raw body is the authentication (401 when it is
missing or wrong, or the channel is off). A redelivered message id is a 200 `duplicate`; a number
no member has linked is a 200 `ignored`.
"""

from __future__ import annotations

from typing import Any, Final

from fastapi import APIRouter, Depends, Request

from app.api.deps.owner_channel import get_owner_whatsapp_inbound
from app.api.ratelimits import webhook_limit
from app.core import channel_hold
from app.schemas.owner_channel import OwnerWebhookReceipt
from app.services.owner_channel_inbound import OwnerWhatsAppInbound

router = APIRouter(prefix="/webhooks", tags=["webhooks"])


@router.post(
    "/owner-whatsapp",
    response_model=OwnerWebhookReceipt,
    operation_id="owner_whatsapp_webhook",
    summary="Messages from members' own WhatsApp numbers (signed by the provider)",
)
async def owner_whatsapp_webhook(
    request: Request, service: OwnerWhatsAppInbound = Depends(get_owner_whatsapp_inbound)
) -> OwnerWebhookReceipt:
    channel_hold.require_available("whatsapp")
    status = await service.receive(await request.body(), dict(request.headers))
    return OwnerWebhookReceipt(status=status)


# Where app/api/v1/router.py includes this module's routers (#799): beside the other webhooks.
ROUTER_ORDER: Final[int] = 1045
ROUTER_INCLUDE: Final[dict[str, Any]] = {"dependencies": [Depends(webhook_limit("owner-whatsapp"))]}
