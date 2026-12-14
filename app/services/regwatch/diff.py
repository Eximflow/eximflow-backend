"""Deterministic change detection and quote checks for regulatory watch (#169).

A page changed when its normalised text (`app.clients.web_fetch.text.page_text`) differs from the
last stored copy's; identical bytes (SHA-256) are the cheap first check, and a page without text
falls back to the bytes. What changed is a line diff of the pages' text (`app.clients.web_fetch.text.page_text`). A model's quote counts only
when it is in the stored page's text verbatim; whitespace runs count as one space (pages are
re-flowed by text extraction), nothing else is forgiven."""

from __future__ import annotations

import difflib
import hashlib
import re

MAX_DIFF_LINES = 400
# A quote shorter than this must contain the proposed value itself to support it.
MIN_QUOTE_CHARS = 20
_SPACES = re.compile(r"\s+")


def content_hash(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()


def changed_lines(before: str, after: str, *, limit: int = MAX_DIFF_LINES) -> list[str]:
    """Lines added (`+ `) and removed (`- `) from `before` to `after`, in page order."""
    out: list[str] = []
    for line in difflib.ndiff(before.splitlines(), after.splitlines()):
        if line.startswith(("+ ", "- ")):
            out.append(line)
            if len(out) >= limit:
                break
    return out


def _flat(text: str) -> str:
    return _SPACES.sub(" ", text).strip()


def quote_in(quote: str, text: str) -> bool:
    """Is `quote` in `text` verbatim (whitespace runs as one space)? An empty quote never is."""
    q = _flat(quote)
    return bool(q) and q in _flat(text)


def quote_supports(quote: str, value: str) -> bool:
    """A quote supports a value when it holds the value, or is long enough to state it in words
    (a two-word quote such as "12 months" elsewhere on the page proves nothing on its own)."""
    q, v = _flat(quote), _flat(value)
    return len(q) >= MIN_QUOTE_CHARS or (bool(v) and v in q)


def same_text(before: str, after: str) -> bool:
    """The pages say the same thing: identical normalised text (markup, scripts and layout
    changes don't count). Pages without any text are never "the same" by text."""
    return bool(after) and before == after
