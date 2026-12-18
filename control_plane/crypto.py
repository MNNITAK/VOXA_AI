"""Encryption for the credential vault.

Provider API keys are the most sensitive data this platform holds - a leaked
ElevenLabs or OpenAI key is a direct financial loss. They are encrypted at rest
with Fernet (AES-128-CBC + HMAC-SHA256), keyed by ``MASTER_KEY``.

Design notes worth knowing before changing anything here:

* **Plaintext never leaves this module upward.** The REST API returns only a
  masked hint. There is deliberately no "reveal credential" endpoint - if an
  operator loses a key they rotate it at the provider, which is the correct
  security posture anyway.
* **The master key is not derived from anything guessable.** If ``MASTER_KEY``
  is unset the process generates an ephemeral one and logs loudly: the platform
  still runs for a local demo, but every stored credential becomes unreadable on
  restart. That is a deliberately obvious failure rather than a silent one.
"""

from __future__ import annotations

import base64
import functools
import hashlib
import logging

from cryptography.fernet import Fernet, InvalidToken

from core.config.settings import get_settings

logger = logging.getLogger(__name__)


class VaultError(Exception):
    """Encryption or decryption failed."""


@functools.lru_cache(maxsize=1)
def _fernet() -> Fernet:
    settings = get_settings()
    raw = settings.master_key

    if not raw:
        logger.error(
            "MASTER_KEY is not set. Generating an EPHEMERAL key: every credential "
            "stored during this process will be unreadable after a restart. "
            "Run 'python -m scripts.generate_key' and set MASTER_KEY before "
            "storing anything you care about."
        )
        return Fernet(Fernet.generate_key())

    return Fernet(_normalise_key(raw))


def _normalise_key(raw: str) -> bytes:
    """Accept either a real Fernet key or an arbitrary passphrase.

    Operators paste all sorts of things into ``MASTER_KEY``. A proper 32-byte
    urlsafe-base64 key is used directly; anything else is stretched with SHA-256
    so a short passphrase still yields a valid key rather than a crash on boot.
    """
    candidate = raw.strip().encode()
    try:
        if len(base64.urlsafe_b64decode(candidate)) == 32:
            return candidate
    except Exception:  # noqa: BLE001 - not a base64 key, fall through
        pass

    logger.warning(
        "MASTER_KEY is not a valid Fernet key; deriving one from it. "
        "For production use a generated key: python -m scripts.generate_key"
    )
    return base64.urlsafe_b64encode(hashlib.sha256(candidate).digest())


def hash_api_key(raw: str) -> str:
    """One-way hash of a workspace API key, for storage and comparison.

    Hashed rather than encrypted because there is never a reason to read one
    back: authentication only ever asks "does the presented key match", which a
    digest answers. A reversible store would turn a database leak into every
    tenant's live credential.

    Unsalted SHA-256 on purpose. These are long random tokens, not passwords, so
    there is no dictionary to defend against, and an unsalted digest is what
    makes the indexed ``WHERE api_key_hash = …`` lookup possible - the
    alternative is bcrypt-comparing against every workspace row on every
    request. 64 hex characters, matching ``Workspace.api_key_hash``.
    """
    return hashlib.sha256(raw.strip().encode()).hexdigest()


def encrypt(plaintext: str) -> str:
    """Encrypt a secret for storage."""
    if not plaintext:
        raise VaultError("cannot encrypt an empty secret")
    return _fernet().encrypt(plaintext.encode()).decode()


def decrypt(ciphertext: str) -> str:
    """Decrypt a stored secret."""
    try:
        return _fernet().decrypt(ciphertext.encode()).decode()
    except InvalidToken as exc:
        raise VaultError(
            "could not decrypt credential - MASTER_KEY does not match the one "
            "used to store it. Re-enter the credential, or restore the original key."
        ) from exc


def mask(secret: str) -> str:
    """Build the display hint shown in the dashboard.

    Keeps the provider's recognisable prefix (``sk-``, ``xi-``) and the last
    four characters, which is enough for an operator to tell two keys apart
    without exposing anything useful to an attacker.
    """
    if not secret:
        return ""
    if len(secret) <= 8:
        return "•" * len(secret)

    prefix = ""
    for marker in ("sk-", "xi-", "sk_", "pk_"):
        if secret.startswith(marker):
            prefix = marker
            break
    return f"{prefix}{'•' * 6}{secret[-4:]}"


def generate_master_key() -> str:
    """Generate a fresh Fernet key for ``MASTER_KEY``."""
    return Fernet.generate_key().decode()


@functools.lru_cache(maxsize=None)
def derive_key(purpose: str, *, length: int = 32) -> bytes:
    """A sub-key of ``MASTER_KEY`` for one purpose: ``HKDF-SHA256(MASTER_KEY, info=purpose)``.

    Used for HMACs that must never share a key with the credential vault, e.g.
    ``derive_key("dial-permit")`` signs DialPermits (ARCHITECTURE §6.1). Without
    ``MASTER_KEY`` a process-ephemeral secret is used - the same fallback the
    vault takes - so nothing signed survives a restart; production refuses.
    """
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    settings = get_settings()
    raw = settings.master_key
    if not raw:
        if settings.is_production:
            raise VaultError("MASTER_KEY is required in production")
        material = _ephemeral_material()
    else:
        material = raw.encode()
    return HKDF(
        algorithm=hashes.SHA256(), length=length, salt=None, info=purpose.encode()
    ).derive(material)


@functools.lru_cache(maxsize=1)
def _ephemeral_material() -> bytes:
    import secrets

    return secrets.token_bytes(32)
