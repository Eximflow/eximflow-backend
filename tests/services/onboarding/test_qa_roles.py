from app.services.imports.values import parse_roles
from app.services.onboarding.grouping import Member, ProposalKind, merge_members


def test_role_set():
    rows = [
        Member({"roles": role}, {"roles": score}, [], "ai")
        for role, score in [
            ("customer", 0.9),
            ("consignee", 0.7),
            ("customer", 0.5),
            ("notify_party", 0.8),
        ]
    ]
    result = merge_members(ProposalKind.PARTY, rows)
    assert result.values["roles"] == "customer, consignee, notify_party"
    assert parse_roles(result.values["roles"]) == ["customer", "consignee", "notify_party"]
    assert result.field_confidence["roles"] == 0.7


def test_single_role():
    result = merge_members(ProposalKind.PARTY, [Member({"roles": "customer"}, {}, [], "rules")])
    assert result.values == {"roles": "customer"}
    assert result.field_confidence == {}
