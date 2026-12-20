"""What a ``scripted_tts`` call says, sealed for the worker (ARCHITECTURE §11.1).

The control plane writes the script and the worker speaks it. Between them it is
stored with the call's plan, so it is encrypted there: it holds a verification
code. Only a holder of ``SERVICE_TOKEN`` can read it.
"""

from __future__ import annotations

import base64

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives.hashes import SHA256
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from pydantic import BaseModel, ConfigDict, Field

#: The key that ends every call from us to this number. The script says so.
STOP_KEY = "9"


class Script(BaseModel):
    model_config = ConfigDict(extra="ignore")

    language: str
    #: Spoken in this order. The first says who is calling, and that it is a machine.
    lines: list[str] = Field(min_length=1, repr=False)
    #: Said after :data:`STOP_KEY`.
    stopped: str


class CannotOpen(Exception):
    """No script, or it was sealed with another ``SERVICE_TOKEN``."""


def _fernet(service_token: str) -> Fernet:
    key = HKDF(algorithm=SHA256(), length=32, salt=None, info=b"script").derive(service_token.encode())
    return Fernet(base64.urlsafe_b64encode(key))


def seal(script: Script, service_token: str) -> str:
    return _fernet(service_token).encrypt(script.model_dump_json().encode()).decode()


def unseal(ciphertext: str | None, service_token: str | None) -> Script:
    if not ciphertext or not service_token:
        raise CannotOpen("there is no script, or no SERVICE_TOKEN to read it with")
    try:
        return Script.model_validate_json(_fernet(service_token).decrypt(ciphertext.encode()))
    except (InvalidToken, ValueError):
        # Without the cause: a validation error quotes what it read.
        raise CannotOpen("the script cannot be read; is SERVICE_TOKEN the same on both sides?") from None


__all__ = ["STOP_KEY", "CannotOpen", "Script", "seal", "unseal"]
