"""#222 public share view (POR-01): the unauthenticated share page's service."""

from __future__ import annotations

from datetime import timedelta

from fastapi import Depends

from app.api.deps.base import get_object_storage, get_session_factory
from app.clients.storage.base import ObjectStorage
from app.core.config import get_settings
from app.db.session import SessionMaker
from app.services.public_share_service import PublicShareService


def get_public_share_service(
    sessions: SessionMaker = Depends(get_session_factory),
    storage: ObjectStorage = Depends(get_object_storage),
) -> PublicShareService:
    """No user: the service opens its own system and tenant sessions (the webhook pattern).
    Download URLs live as long as document downloads do, at most 5 minutes."""
    ttl = timedelta(seconds=get_settings().document_signed_url_ttl_s)
    return PublicShareService(sessions, storage, url_ttl=ttl)
