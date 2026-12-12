"""The tax-return upload route alone accepts a 25 MB workbook (#882); every other route keeps
its body limit."""

from __future__ import annotations

from app.core.config import Settings
from app.core.http_security import limit_for
from app.main import body_limits
from app.services.tax_returns.service import MAX_BYTES, WORKBOOK_MAX_BYTES


def test_only_the_tax_return_upload_route_takes_a_workbook() -> None:
    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    rules = body_limits(settings)
    p, extra = settings.api_v1_prefix, settings.multipart_overhead_bytes
    default = settings.request_max_bytes
    assert WORKBOOK_MAX_BYTES == 25 * 1024 * 1024
    assert limit_for(rules, default, "POST", f"{p}/tax-returns/uploads") == (
        WORKBOOK_MAX_BYTES + extra
    )
    # Other routes: unchanged, below the 6.7 MiB official template.
    official_template = 7_027_516
    for path in (f"{p}/gov-files/import", f"{p}/tax-returns/checks", f"{p}/shipments"):
        assert limit_for(rules, default, "POST", path) < official_template, path
    assert limit_for(rules, default, "POST", f"{p}/gov-files/import") == MAX_BYTES + extra
    assert limit_for(rules, default, "POST", f"{p}/tax-returns/uploads/x") == default
    assert limit_for(rules, default, "PUT", f"{p}/tax-returns/uploads") == default
