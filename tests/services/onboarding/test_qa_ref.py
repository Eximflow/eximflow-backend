import pytest

from .test_reading_assemble import REF, assemble, draft, f


@pytest.mark.parametrize(
    "case",
    [
        "explicit",
        "conflict",
        "namesake",
        "other",
        "double",
        "vision",
        "multipage",
        "ambiguous",
        "missing",
        "unrelated",
    ],
)
def test_reference(case):
    name = "Aurora Trading"
    quote = "NOTIFY PARTY\nSame as buyer"
    text = "BUYER\nAurora Trading\nGermany\n" + quote
    fields = [
        f("parties.0.role", "buyer", "BUYER"),
        f("parties.0.legal_name", name, name),
        f("parties.0.country", "DE", "Germany"),
        f("parties.1.role", "notify_party", quote),
        f("parties.1.legal_name", name, name),
    ]
    blocks = {}
    if case == "conflict":
        text += "\nFrance"
        fields.append(f("parties.1.country", "FR", "France"))
    if case == "namesake":
        text += "\nRival Trading"
        fields[-1] = f("parties.1.legal_name", "Rival Trading", "Rival Trading")
    if case == "other":
        text += "\nParis"
        fields.append(f("parties.1.city", "Paris", "Paris"))
    if case == "double":
        text += "\nBUYER\nDelta"
    if case == "vision":
        fields[2] = f("parties.0.country", "DE", "DE")
        fields[3] = f("parties.1.role", "notify_party", "notify_party")
    if case == "multipage":
        blocks["file:F1#p2"] = "BUYER\nDelta"
    if case == "ambiguous":
        text += "\nNOTIFY PARTY\nBeta"
    if case == "missing":
        fields.pop(2)
    if case == "unrelated":
        text = text.replace(quote, "Notes about " + quote)
    rows, _ = assemble(
        draft(*fields),
        blocks={REF: text, **blocks},
        vision=case == "vision",
        company_names=[],
        home_country="IN",
    )
    if case == "explicit":
        assert len(rows) == 1
        assert rows[0].values["roles"] == "customer, notify_party"
        assert quote in [e.quote for e in rows[0].evidence]
    else:
        assert len(rows) == 2
