"""Per-call tokens (ARCHITECTURE §4.4).

Minted when a call is dispatched and handed to the worker in LiveKit job
metadata. It proves the holder is the worker running *that* call, so a worker
(or anyone holding the service token) cannot read or write another call. Only
the hash is stored, in ``calls.call_token_hash``.
"""

from __future__ import annotations

import hashlib
import secrets


def mint_call_token() -> tuple[str, str]:
    """A new token and the hash to store: ``(token, token_hash)``."""
    token = secrets.token_urlsafe(32)
    return token, hash_call_token(token)


def hash_call_token(token: str) -> str:
    # Unsalted is fine: the token is 32 random bytes, so there is nothing to
    # precompute.
    return hashlib.sha256(token.encode()).hexdigest()


def call_token_matches(presented: str | None, token_hash: str | None) -> bool:
    if not presented or not token_hash:
        return False
    return secrets.compare_digest(hash_call_token(presented), token_hash)
