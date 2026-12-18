"""Constant-time comparison of shared secrets."""

from __future__ import annotations

import secrets


def secret_matches(presented: str | None, expected: str | None) -> bool:
    """True only when both are set and equal.

    An unset ``expected`` never matches, so a missing setting closes the door
    rather than opening it. Compared as bytes because ``compare_digest``
    raises on non-ASCII strings, which a client can put in any header.
    """
    if not presented or not expected:
        return False
    return secrets.compare_digest(presented.encode(), expected.encode())
