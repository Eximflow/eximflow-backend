"""#222 public share view (POR-01): what someone outside the workspace reads on `/s/{token}`."""

from __future__ import annotations

from typing import Final

PUBLIC_SHARES: Final[dict[str, str]] = {
    "not_found": (
        "This link doesn't work. Check that you copied all of it, or ask the person who sent it "
        "for a new one."
    ),
    "expired": "This link has expired. Ask the person who sent it for a new one.",
    "revoked": (
        "This link was turned off by the person who sent it. Ask them for a new one if you still "
        "need it."
    ),
    "download_not_allowed": "This link lets you view the documents but not download them.",
    "document_not_shared": "This document isn't shared through this link.",
    "audit_downloaded": (
        "{recipient_name} downloaded a document through a share link (ending {hint})"
    ),
}


from app.core.localization import localize_groups  # noqa: E402

localize_groups(globals())
