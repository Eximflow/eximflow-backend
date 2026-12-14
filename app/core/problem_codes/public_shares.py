"""Problem codes of the public share page (POR-01, #222, #972).

Raise sites: `app/services/public_share_service.py`. The 410s (`share_expired`, `share_revoked`)
can't be declared here (410 isn't a problem-code status); the routes document them and answer
them outside the declaration check (`app/api/v1/endpoints/public_shares.py`).
"""

from __future__ import annotations

from typing import Final

from app.core.problem_codes import ProblemCode

SHARE_NOT_FOUND: Final = ProblemCode(
    "share_not_found",
    404,
    "The token is malformed or unknown, its secret is wrong, the link waits for approval, or "
    "its workspace is closed.",
)
DOWNLOAD_NOT_ALLOWED: Final = ProblemCode(
    "download_not_allowed", 403, "The link lets its recipient view documents, not download them."
)
DOCUMENT_NOT_SHARED: Final = ProblemCode(
    "document_not_shared", 404, "The document isn't among those the link shows."
)
