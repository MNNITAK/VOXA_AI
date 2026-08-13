"""Development identity provider.

Exists so the tenancy work - scoped queries, the cross-tenant test matrix, the
admin/customer split - can be built and tested before an identity provider
account exists. It accepts *unsigned* tokens, so it is a complete
authentication bypass and is refused in production by
:attr:`Settings.auth_mode`.

Token format is a bare JSON object, base64url-encoded::

    {"sub": "user_a", "org_id": "org_a", "org_role": "admin",
     "email": "a@example.com", "name": "Ann"}

A plain JSON object is also accepted for readability when hand-testing with
curl. Both are unsigned by design: adding a signature would suggest a security
property this class does not have.
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
from typing import Any

from control_plane.auth.base import AuthError, AuthIdentity, AuthProvider

logger = logging.getLogger(__name__)


class StubAuthProvider(AuthProvider):
    name = "stub"

    def __init__(self) -> None:
        logger.warning(
            "identity provider is STUB - tokens are accepted without any "
            "signature check. Never enable this outside development."
        )

    async def verify(self, token: str) -> AuthIdentity:
        payload = self._decode(token)

        subject = payload.get("sub") or payload.get("external_id") or ""
        if not subject:
            raise AuthError("stub token has no 'sub'")

        org_id = payload.get("org_id")
        return AuthIdentity(
            external_id=str(subject),
            email=str(payload.get("email") or ""),
            name=str(payload.get("name") or ""),
            # An empty-string org is "no organisation", not an organisation
            # named "". Normalising here keeps the ambiguity out of callers.
            org_id=str(org_id) if org_id else None,
            org_role=str(payload.get("org_role") or ""),
        )

    @staticmethod
    def _decode(token: str) -> dict[str, Any]:
        raw = token.strip()
        if not raw:
            raise AuthError("empty token")

        if not raw.startswith("{"):
            try:
                # Tolerate missing padding: base64url in URLs and headers is
                # routinely stripped of '='.
                raw = base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)).decode()
            except (binascii.Error, UnicodeDecodeError, ValueError) as exc:
                raise AuthError(f"stub token is not valid base64url JSON: {exc}") from exc

        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise AuthError(f"stub token is not valid JSON: {exc}") from exc

        if not isinstance(payload, dict):
            raise AuthError("stub token must decode to a JSON object")
        return payload
