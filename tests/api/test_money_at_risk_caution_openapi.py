"""#998 AC7: `openapi.json` shows the `proceeds_caution_risk` kind, the
`chase_buyer_before_limit` action and `in_grand_total` on the kind totals."""

from __future__ import annotations

from tests.openapi_spec import openapi_spec


def test_openapi_shows_the_caution_kind_and_in_grand_total() -> None:
    schemas = openapi_spec()["components"]["schemas"]
    assert "proceeds_caution_risk" in schemas["MoneyAtRiskKind"]["enum"]
    assert "chase_buyer_before_limit" in schemas["SuggestedActionCode"]["enum"]
    total = schemas["MoneyAtRiskKindTotal"]
    assert total["properties"]["in_grand_total"]["type"] == "boolean"
    assert "in_grand_total" in total["required"]
