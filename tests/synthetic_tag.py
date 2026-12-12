"""The random tag in synthetic workspace names, letters only (#1090).

A hex tag held 9+ digits in a row about 2% of the time, which the money-at-risk draft guard
(`BANK_DETAILS`, `\\d{9,}`) reads as an account number and refuses.
"""

from __future__ import annotations

import secrets
import string


def synthetic_tag(length: int = 10) -> str:
    """A random lowercase-letters tag: never a run of digits, so never bank-detail-shaped."""
    return "".join(secrets.choice(string.ascii_lowercase) for _ in range(length))
