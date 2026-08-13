"""Identity verification contract.

Nothing above this module knows which identity provider is in use, for the same
reason nothing above ``core/providers/`` knows which speech vendor is: the
choice is deployment configuration, not application logic. A self-hosted install
runs with no provider at all and authenticates with a workspace API key.

The contract is deliberately one method. Everything else an identity provider
offers - sign-up, password reset, OAuth, sessions, invitations - happens in the
provider's own UI and never reaches this process. All the API needs from a
request is: who is this, and which organisation are they acting for.
"""

from __future__ import annotations

import abc
from dataclasses import dataclass


class AuthError(Exception):
    """A token was present but could not be verified.

    Distinct from "no token", which is not an error - it is an anonymous
    request, and whether that is allowed is the route's decision, not the
    verifier's.
    """


@dataclass(frozen=True)
class AuthIdentity:
    """A verified caller.

    Organisation membership is carried here rather than read from the database
    because the token is the only copy that cannot be stale. A cached membership
    row that disagrees with the provider is an access-control bug, and it fails
    in the dangerous direction - access outliving its revocation.
    """

    #: Provider's stable subject id. Joins to ``User.external_id``.
    external_id: str
    email: str = ""
    name: str = ""
    #: Provider's organisation id, mapping to ``Workspace.clerk_org_id``. None
    #: means the caller is signed in but has not selected an organisation, which
    #: is a real state during onboarding - not an error.
    org_id: str | None = None
    #: Role within that organisation, as the provider spells it.
    org_role: str = ""

    def __post_init__(self) -> None:
        if not self.external_id:
            raise AuthError("verified token carried no subject")


class AuthProvider(abc.ABC):
    """Verifies a bearer token and returns who it belongs to."""

    #: Short name, for logging and the settings page.
    name: str = "base"

    @abc.abstractmethod
    async def verify(self, token: str) -> AuthIdentity:
        """Return the identity a token proves, or raise :class:`AuthError`.

        Implementations must treat every failure - bad signature, expired,
        wrong issuer, malformed - as :class:`AuthError`. Returning ``None`` or
        letting a library exception escape would make "unverifiable" hard to
        distinguish from "internal error" at the call site, and those must not
        be conflated: one is a 401, the other a 500.
        """

    async def close(self) -> None:
        """Release any held resources. Safe to call more than once."""
