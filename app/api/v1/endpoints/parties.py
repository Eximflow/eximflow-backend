"""Party endpoints — thin: validate input, call the service, return the schema.

Writes to a party take `If-Match` (its ETag); creates accept an `Idempotency-Key`.
"""

from __future__ import annotations

import uuid
from typing import Annotated, Final

from fastapi import APIRouter, Depends, Header, Query, Request, Response, status

from app.api.deps import get_idempotency_service, get_party_service, require
from app.api.screens import screens
from app.core.access_constants import PartyGroupBy
from app.core.constants import PartyRole
from app.core.exceptions import BadRequestError
from app.core.http import etag_for, parse_if_match
from app.core.permissions import Permission
from app.core.setup_constants import TaxIdStatus
from app.schemas.common import CountryCode
from app.schemas.pagination import Page
from app.schemas.party import (
    AddressCreate,
    AddressRead,
    AddressUpdate,
    ContactCreate,
    ContactRead,
    ContactUpdate,
    PartyBoard,
    PartyCreate,
    PartyDetail,
    PartyRead,
    PartyUpdate,
)
from app.services.idempotency_service import IdempotencyService
from app.services.party_service import PartyService

router = APIRouter(prefix="/parties", tags=["parties"])

READ = [Depends(require(Permission.MASTER_READ))]
WRITE = [Depends(require(Permission.MASTER_WRITE))]


@router.get(
    "",
    response_model=Page[PartyRead] | PartyBoard,
    dependencies=READ,
    openapi_extra=screens("PTY-01", "PTY-02", "PTY-03"),
)
async def list_parties(
    role: PartyRole | None = None,
    country: CountryCode | None = None,
    q: Annotated[str | None, Query(max_length=100)] = None,
    include_inactive: bool = False,
    group_by: PartyGroupBy | None = None,
    show_empty: bool = False,
    include_archived: Annotated[
        bool, Query(description="Also list archived parties (workspace admins).")
    ] = False,
    tax_id_status: Annotated[
        TaxIdStatus | None,
        Query(description="Parties holding a tax id with this status (e.g. `invalid` to review)."),
    ] = None,
    cursor: str | None = None,
    limit: Annotated[int | None, Query(ge=1, le=200)] = None,
    service: PartyService = Depends(get_party_service),
) -> Page[PartyRead] | PartyBoard:
    """A page of parties, or with `group_by` a board (by role, country or status) whose groups
    hold their first parties; load more of a group with its filter and `cursor`."""
    if group_by is not None:
        if cursor is not None:
            raise BadRequestError("Use cursor without group_by, with the group's filter.")
        return await service.board(
            group_by=group_by,
            role=role,
            country=country,
            q=q,
            include_inactive=include_inactive,
            include_archived=include_archived,
            show_empty=show_empty,
        )
    return await service.list(
        role=role,
        country=country,
        q=q,
        include_inactive=include_inactive,
        include_archived=include_archived,
        tax_id_status=tax_id_status,
        cursor=cursor,
        limit=limit,
    )


@router.post(
    "",
    response_model=PartyRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=WRITE,
    openapi_extra=screens("PTY-01", "PTY-02", "PTY-03"),
)
async def create_party(
    body: PartyCreate,
    request: Request,
    response: Response,
    idempotency_key: Annotated[str | None, Header()] = None,
    service: PartyService = Depends(get_party_service),
    idempotency: IdempotencyService = Depends(get_idempotency_service),
) -> PartyRead:
    party = await idempotency.run(
        idempotency_key,
        method="POST",
        path=request.url.path,
        body=body,
        status=status.HTTP_201_CREATED,
        call=lambda: service.create(body),
        model=PartyRead,
        serialize=True,
    )
    response.headers["ETag"] = etag_for(party.version)
    return party


@router.get(
    "/{party_id}",
    response_model=PartyDetail,
    dependencies=READ,
    openapi_extra=screens("PTY-01", "PTY-02", "PTY-03"),
)
async def get_party(
    party_id: uuid.UUID, response: Response, service: PartyService = Depends(get_party_service)
) -> PartyDetail:
    party = await service.get(party_id)
    response.headers["ETag"] = etag_for(party.version)
    return party


@router.patch(
    "/{party_id}",
    response_model=PartyRead,
    dependencies=WRITE,
    openapi_extra=screens("PTY-01", "PTY-02", "PTY-03"),
)
async def update_party(
    party_id: uuid.UUID,
    body: PartyUpdate,
    response: Response,
    if_match: Annotated[str | None, Header()] = None,
    service: PartyService = Depends(get_party_service),
) -> PartyRead:
    party = await service.update(party_id, body, expected_version=parse_if_match(if_match))
    response.headers["ETag"] = etag_for(party.version)
    return party


@router.delete(
    "/{party_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=WRITE,
    summary="Archive a party (409 lists the open work that still uses it)",
    openapi_extra=screens("PTY-01", "PTY-02", "PTY-03"),
)
async def delete_party(
    party_id: uuid.UUID,
    if_match: Annotated[str | None, Header()] = None,
    service: PartyService = Depends(get_party_service),
) -> None:
    await service.delete(party_id, expected_version=parse_if_match(if_match))


@router.post(
    "/{party_id}/restore",
    response_model=PartyRead,
    dependencies=WRITE,
    summary="Restore an archived party",
    openapi_extra=screens("PTY-01", "PTY-02", "PTY-03"),
)
async def restore_party(
    party_id: uuid.UUID, response: Response, service: PartyService = Depends(get_party_service)
) -> PartyRead:
    party = await service.restore(party_id)
    response.headers["ETag"] = etag_for(party.version)
    return party


# ---------------------------------------------------------------- addresses


@router.get(
    "/{party_id}/addresses",
    response_model=list[AddressRead],
    dependencies=READ,
    openapi_extra=screens("PTY-03b", "PTY-03c", "PTY-04", "PTY-05"),
)
async def list_addresses(
    party_id: uuid.UUID, service: PartyService = Depends(get_party_service)
) -> list[AddressRead]:
    return await service.list_addresses(party_id)


@router.post(
    "/{party_id}/addresses",
    response_model=AddressRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=WRITE,
    openapi_extra=screens("PTY-03b", "PTY-03c", "PTY-04", "PTY-05"),
)
async def add_address(
    party_id: uuid.UUID,
    body: AddressCreate,
    request: Request,
    idempotency_key: Annotated[str | None, Header()] = None,
    service: PartyService = Depends(get_party_service),
    idempotency: IdempotencyService = Depends(get_idempotency_service),
) -> AddressRead:
    return await idempotency.run(
        idempotency_key,
        method="POST",
        path=request.url.path,
        body=body,
        status=status.HTTP_201_CREATED,
        call=lambda: service.add_address(party_id, body),
        model=AddressRead,
        reload=lambda address_id: service.get_address(party_id, address_id),
        serialize=True,
    )


@router.get(
    "/{party_id}/addresses/{address_id}",
    response_model=AddressRead,
    dependencies=READ,
    summary="Get one address of a party",
    openapi_extra=screens("PTY-03b", "PTY-03c", "PTY-04", "PTY-05"),
)
async def get_address(
    party_id: uuid.UUID, address_id: uuid.UUID, service: PartyService = Depends(get_party_service)
) -> AddressRead:
    return await service.get_address(party_id, address_id)


@router.patch(
    "/{party_id}/addresses/{address_id}",
    response_model=AddressRead,
    dependencies=WRITE,
    openapi_extra=screens("PTY-03b", "PTY-03c", "PTY-04", "PTY-05"),
)
async def update_address(
    party_id: uuid.UUID,
    address_id: uuid.UUID,
    body: AddressUpdate,
    service: PartyService = Depends(get_party_service),
) -> AddressRead:
    return await service.update_address(party_id, address_id, body)


@router.delete(
    "/{party_id}/addresses/{address_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=WRITE,
    openapi_extra=screens("PTY-03b", "PTY-03c", "PTY-04", "PTY-05"),
)
async def delete_address(
    party_id: uuid.UUID, address_id: uuid.UUID, service: PartyService = Depends(get_party_service)
) -> None:
    await service.delete_address(party_id, address_id)


# ---------------------------------------------------------------- contacts


@router.get(
    "/{party_id}/contacts",
    response_model=list[ContactRead],
    dependencies=READ,
    openapi_extra=screens("PTY-03b", "PTY-03c", "PTY-04", "PTY-05"),
)
async def list_contacts(
    party_id: uuid.UUID, service: PartyService = Depends(get_party_service)
) -> list[ContactRead]:
    return await service.list_contacts(party_id)


@router.post(
    "/{party_id}/contacts",
    response_model=ContactRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=WRITE,
    openapi_extra=screens("PTY-03b", "PTY-03c", "PTY-04", "PTY-05"),
)
async def add_contact(
    party_id: uuid.UUID,
    body: ContactCreate,
    request: Request,
    idempotency_key: Annotated[str | None, Header()] = None,
    service: PartyService = Depends(get_party_service),
    idempotency: IdempotencyService = Depends(get_idempotency_service),
) -> ContactRead:
    return await idempotency.run(
        idempotency_key,
        method="POST",
        path=request.url.path,
        body=body,
        status=status.HTTP_201_CREATED,
        call=lambda: service.add_contact(party_id, body),
        model=ContactRead,
        reload=lambda contact_id: service.get_contact(party_id, contact_id),
        serialize=True,
    )


@router.get(
    "/{party_id}/contacts/{contact_id}",
    response_model=ContactRead,
    dependencies=READ,
    summary="Get one contact of a party",
    openapi_extra=screens("PTY-03b", "PTY-03c", "PTY-04", "PTY-05"),
)
async def get_contact(
    party_id: uuid.UUID, contact_id: uuid.UUID, service: PartyService = Depends(get_party_service)
) -> ContactRead:
    return await service.get_contact(party_id, contact_id)


@router.patch(
    "/{party_id}/contacts/{contact_id}",
    response_model=ContactRead,
    dependencies=WRITE,
    openapi_extra=screens("PTY-03b", "PTY-03c", "PTY-04", "PTY-05"),
)
async def update_contact(
    party_id: uuid.UUID,
    contact_id: uuid.UUID,
    body: ContactUpdate,
    service: PartyService = Depends(get_party_service),
) -> ContactRead:
    return await service.update_contact(party_id, contact_id, body)


@router.delete(
    "/{party_id}/contacts/{contact_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=WRITE,
    openapi_extra=screens("PTY-03b", "PTY-03c", "PTY-04", "PTY-05"),
)
async def delete_contact(
    party_id: uuid.UUID, contact_id: uuid.UUID, service: PartyService = Depends(get_party_service)
) -> None:
    await service.delete_contact(party_id, contact_id)


@router.post(
    "/{party_id}/contacts/{contact_id}/restore",
    response_model=ContactRead,
    dependencies=WRITE,
    summary="Restore an archived contact",
    openapi_extra=screens("PTY-03b"),
)
async def restore_contact(
    party_id: uuid.UUID, contact_id: uuid.UUID, service: PartyService = Depends(get_party_service)
) -> ContactRead:
    return await service.restore_contact(party_id, contact_id)


# Where app/api/v1/router.py includes this module's routers (#799).
ROUTER_ORDER: Final[int] = 150
