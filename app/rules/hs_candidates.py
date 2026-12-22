"""Which tariff lines a product could be (ADR 0084 amendment 2): deterministic keyword retrieval.

Pure. The words of the product's facts, widened by a small table of trade names, are matched
against each line's description and its 4-digit heading. Subheadings are ranked by their best
line, and a matching HS-6 subheading brings all its lines, so the "other" line next to a named one
is always a candidate. A model later chooses among these lines only.

A trade name widens the search; it never states a fact. Semantic (embedding) search is left out on
purpose for now: keywords are explainable, repeatable and need no index to keep in step with dated
lines. A product described in words our short descriptions don't use therefore finds nothing, and
the person enters the code by hand.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Final

MAX_CANDIDATES: Final = 20
MAX_TERMS: Final = 24

# Names for the same goods. Every name in a row finds the lines that use any other.
SYNONYMS: Final[tuple[tuple[str, ...], ...]] = (
    # With the genera exporters write alone; the species still has to be stated.
    (
        "prawn",
        "shrimp",
        "penaeus",
        "fenneropenaeus",
        "metapenaeus",
        "marsupenaeus",
        "parapenaeopsis",
    ),
    ("scampi", "macrobrachium"),
    ("vannamei", "whiteleg", "white leg", "litopenaeus"),
    ("black tiger", "monodon"),
    ("haldi", "turmeric"),
    ("jeera", "cumin"),
    ("elaichi", "cardamom"),
    ("kali mirch", "black pepper", "peppercorn"),
    ("kaju", "cashew"),
    ("chawal", "rice"),
    ("chai", "tea"),
    ("tire", "tyre"),
    ("shoe", "footwear"),
    ("isopropanol", "isopropyl alcohol", "propan 2 ol", "ipa"),
    ("methanol", "methyl alcohol"),
    ("methyl ethyl ketone", "butanone", "mek"),
    ("lldpe", "linear low density polyethylene"),
    ("ldpe", "low density polyethylene"),
    ("polythene", "polyethylene"),
    ("medicine", "medicament"),
)

# Say how goods are presented, not what they are: they order matches but never make one.
_ATTRIBUTES: Final = frozenset(
    [
        "accessory",
        "alleppey",
        "black",
        "blue",
        "bold",
        "broken",
        "brown",
        "bulk",
        "chilled",
        "cooked",
        "crushed",
        "cut",
        "dried",
        "dry",
        "engine",
        "finished",
        "flower",
        "form",
        "freeze",
        "freezing",
        "fresh",
        "frozen",
        "green",
        "ground",
        "indian",
        "iqf",
        "large",
        "leaf",
        "machine",
        "measured",
        "natural",
        "organic",
        "packed",
        "parboiled",
        "part",
        "peeled",
        "piece",
        "plain",
        "polished",
        "powder",
        "powdered",
        "premium",
        "primary",
        "processed",
        "quality",
        "raw",
        "red",
        "roasted",
        "small",
        "split",
        "warm",
        "water",
        "white",
        "whole",
        "worked",
        "woven",
        "yellow",
    ]
)
_IGNORED: Final = frozenset(
    [
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "bag",
        "be",
        "box",
        "brand",
        "by",
        "carton",
        "code",
        "country",
        "don",
        "exp",
        "export",
        "for",
        "from",
        "gram",
        "good",
        "grade",
        "hs",
        "import",
        "in",
        "india",
        "is",
        "it",
        "item",
        "kg",
        "kgm",
        "know",
        "made",
        "material",
        "new",
        "no",
        "not",
        "of",
        "on",
        "or",
        "origin",
        "other",
        "our",
        "pack",
        "packing",
        "pc",
        "per",
        "pkt",
        "product",
        "pure",
        "set",
        "size",
        "standard",
        "synthetic",
        "than",
        "that",
        "the",
        "this",
        "to",
        "type",
        "unit",
        "up",
        "use",
        "used",
        "we",
        "which",
        "with",
        "you",
        "your",
    ]
)
_IRREGULAR: Final = {
    "leaves": "leaf",
    "knives": "knife",
    "shelves": "shelf",
    "mangoes": "mango",
    "potatoes": "potato",
    "tomatoes": "tomato",
}
_WORD = re.compile(r"[^\W_]+")


@dataclass(frozen=True, slots=True)
class TariffCandidate:
    """One national line in force, with its heading's description; values only, no session."""

    country: str
    code: str
    hs6: str
    description: str
    heading: str
    schedule: str
    unit: str | None
    edition: str
    valid_from: date
    valid_to: date | None


@dataclass(frozen=True, slots=True)
class Term:
    """Interchangeable phrases, each normalised to single spaces and singular words."""

    phrases: tuple[str, ...]
    weight: int
    identity: bool  # says what the goods are; only these make a line match


def singular(word: str) -> str:
    if word in _IRREGULAR:
        return _IRREGULAR[word]
    if len(word) < 4 or not word.endswith("s") or word.endswith(("ss", "us", "is")):
        return word
    if word.endswith("ies") and len(word) > 4:
        return word[:-3] + "y"
    if word.endswith(("sses", "shes", "ches", "xes")):
        return word[:-2]
    return word[:-1]


def _plural(word: str) -> str:
    if word.endswith("y") and word[-2:-1] not in "aeiou":
        return word[:-1] + "ies"
    return word + ("es" if word.endswith(("s", "x", "ch", "sh")) else "s")


def _normal(text: str) -> str:
    return " ".join(singular(w) for w in _WORD.findall(text.casefold()))


def _has(normal: str, phrase: str) -> bool:
    return f" {phrase} " in f" {normal} "


_GROUPS: Final = tuple(tuple(_normal(name) for name in row) for row in SYNONYMS)


def search_terms(texts: Sequence[tuple[str, int]]) -> tuple[Term, ...]:
    """The distinct terms of `(text, weight)` pairs, heaviest first, at most `MAX_TERMS`."""
    found: dict[tuple[str, ...], Term] = {}
    for text, weight in sorted(texts, key=lambda t: -t[1]):
        normal = _normal(text)
        for group in _GROUPS:
            names = [n for n in group if _has(normal, n)]
            if names:
                found.setdefault(group, Term(group, 3 * weight, True))
                for name in names:
                    normal = f" {normal} ".replace(f" {name} ", " | ").strip()
        for word in normal.split():
            if len(word) < 3 or word.isdigit() or word in _IGNORED:
                continue
            identity = word not in _ATTRIBUTES
            found.setdefault((word,), Term((word,), (3 if identity else 1) * weight, identity))
    ordered = sorted(found.values(), key=lambda t: -t.weight)  # stable: first stated first
    return tuple(ordered[:MAX_TERMS])


def sql_pattern(terms: Sequence[Term]) -> str | None:
    """A PostgreSQL regular expression for the lines `score` can match; None when nothing says
    what the goods are. Phrases hold letters and digits only, so nothing needs escaping."""
    alternatives: list[str] = []
    for term in terms:
        if not term.identity:
            continue
        for phrase in term.phrases:
            *head, last = phrase.split()
            irregular = [plural for plural, one in _IRREGULAR.items() if one == last]
            endings = "|".join(dict.fromkeys([last, _plural(last), *irregular]))
            alternatives.append("[^[:alnum:]]+".join([*head, f"({endings})"]))
    return rf"\m({'|'.join(alternatives)})\M" if alternatives else None


def score(line: TariffCandidate, terms: Sequence[Term]) -> int:
    """0 when no term names the goods. The line's own words count double its heading's."""
    own, heading = _normal(line.description), _normal(line.heading)
    total, named = 0, False
    for term in terms:
        in_line = any(_has(own, p) for p in term.phrases)
        if in_line or any(_has(heading, p) for p in term.phrases):
            total += term.weight * (2 if in_line else 1)
            named = named or term.identity
    return total if named else 0


def rank_subheadings(matches: Sequence[TariffCandidate], terms: Sequence[Term]) -> list[str]:
    """The HS-6 subheadings with a matching line, best first, ties by code."""
    best: dict[str, int] = {}
    for line in matches:
        points = score(line, terms)
        if points:
            best[line.hs6] = max(points, best.get(line.hs6, 0))
    return sorted(best, key=lambda hs6: (-best[hs6], hs6))[:MAX_CANDIDATES]


def pick_candidates(
    lines: Collection[TariffCandidate],
    terms: Sequence[Term],
    ranked: Sequence[str],
    held: str | None = None,
) -> list[TariffCandidate]:
    """At most `MAX_CANDIDATES` of `lines`: whole subheadings in ranked order, by code. `held` is
    the subheading of the product's present code: it is always represented, after the matches, and
    takes at most half the places when others match. A subheading that does not fit gives its
    best-scoring lines, "other" lines first among equals."""
    groups: dict[str, list[TariffCandidate]] = {}
    for line in sorted(lines, key=lambda c: c.code):
        groups.setdefault(line.hs6, []).append(line)

    def best_of(hs6: str, places: int) -> list[TariffCandidate]:
        group = groups.get(hs6, [])
        if len(group) <= places:
            return group
        order = sorted(
            group,
            key=lambda c: (-score(c, terms), not _has(_normal(c.description), "other"), c.code),
        )
        return sorted(order[:places], key=lambda c: c.code)

    extra = held is not None and held not in ranked
    others = any(groups.get(hs6) for hs6 in ranked)
    kept = (
        best_of(held, MAX_CANDIDATES // 2 if others else MAX_CANDIDATES)
        if extra and held is not None
        else []
    )
    picked: list[TariffCandidate] = []
    for hs6 in ranked:
        picked.extend(best_of(hs6, MAX_CANDIDATES - len(kept) - len(picked)))
    return [*picked, *kept]


def candidate_ids(candidates: Sequence[TariffCandidate]) -> Mapping[str, TariffCandidate]:
    """`c1`, `c2`...: the only names by which a model can choose a line."""
    return {f"c{n}": line for n, line in enumerate(candidates, start=1)}
