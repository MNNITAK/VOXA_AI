"""What every Google connector shares: one OAuth app (ARCHITECTURE §7.4).

Disconnecting does not revoke the grant at Google. Revoking removes every scope
the user gave this app, which would also cut off their other Google connectors.
"""

from __future__ import annotations

from control_plane.connectors.oauth2 import OAuth2Connector
from core.config.settings import get_settings


class GoogleConnector(OAuth2Connector):
    authorize_url = "https://accounts.google.com/o/oauth2/v2/auth"
    token_url = "https://oauth2.googleapis.com/token"
    #: A refresh token only comes with offline access, and only reliably with the consent screen.
    authorize_params = {"access_type": "offline", "prompt": "consent"}

    def client_id(self) -> str | None:
        return get_settings().google_oauth_client_id

    def client_secret(self) -> str | None:
        return get_settings().google_oauth_client_secret

    def configured(self, account=None) -> bool:  # noqa: ANN001
        return bool(self.client_id() and self.client_secret())
