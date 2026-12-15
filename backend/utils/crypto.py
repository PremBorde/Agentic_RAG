import os
import base64
import hashlib
import logging
import secrets
from typing import Optional
from cryptography.fernet import Fernet, InvalidToken

logger = logging.getLogger("agentic_studio.crypto")

_PLACEHOLDER_MARKERS = (
    "your_fernet_encryption_key_here",
    "change-this",
    "your_secret_key",
)

_DEV_EPHEMERAL_SECRET: Optional[str] = None


def _is_placeholder(val: Optional[str]) -> bool:
    if not val or not val.strip():
        return True
    low = val.strip().lower()
    return any(m in low for m in _PLACEHOLDER_MARKERS)


def _derive_fernet_key(raw_secret: str) -> bytes:
    """Derives a valid 32-byte URL-safe base64 Fernet key from an arbitrary secret string."""
    stripped = raw_secret.strip()
    # If already a valid 44-char Fernet base64 key, validate and use directly
    if len(stripped) == 44 and stripped.endswith("="):
        try:
            Fernet(stripped.encode("utf-8"))
            return stripped.encode("utf-8")
        except Exception:
            pass
    key_bytes = hashlib.sha256(stripped.encode("utf-8")).digest()
    return base64.urlsafe_b64encode(key_bytes)


def _resolve_raw_secret() -> str:
    global _DEV_EPHEMERAL_SECRET
    env = os.getenv("ENVIRONMENT", "development").strip().lower()
    for var_name in ("TOKEN_ENCRYPTION_KEY", "ENCRYPTION_KEY", "SECRET_KEY", "SESSION_SECRET_KEY"):
        candidate = os.getenv(var_name, "")
        if not _is_placeholder(candidate):
            return candidate.strip()

    if env == "production":
        raise RuntimeError(
            "CRITICAL SECURITY ERROR: TOKEN_ENCRYPTION_KEY (or ENCRYPTION_KEY / SECRET_KEY) "
            "must be configured with a strong secret in production."
        )

    if _DEV_EPHEMERAL_SECRET is None:
        _DEV_EPHEMERAL_SECRET = secrets.token_hex(32)
        logger.warning(
            "[Crypto] No encryption secret configured; using ephemeral development key. "
            "Set ENCRYPTION_KEY or TOKEN_ENCRYPTION_KEY in .env to persist encrypted tokens across restarts."
        )
    return _DEV_EPHEMERAL_SECRET


def validate_crypto_config() -> None:
    """Validates encryption secret availability at startup."""
    _resolve_raw_secret()


def get_fernet() -> Fernet:
    return Fernet(_derive_fernet_key(_resolve_raw_secret()))


def encrypt_token(token: Optional[str]) -> Optional[str]:
    """Encrypts sensitive OAuth tokens before database storage using Fernet."""
    if not token:
        return None
    f = get_fernet()
    return f.encrypt(token.encode("utf-8")).decode("utf-8")


def decrypt_token(encrypted_token: Optional[str]) -> Optional[str]:
    """
    Decrypts Fernet-encrypted OAuth tokens.
    Supports safe migration from legacy SHA-256 derived keys and legacy plaintext tokens.
    """
    if not encrypted_token:
        return None

    # 1. Primary key decryption
    try:
        return get_fernet().decrypt(encrypted_token.encode("utf-8")).decode("utf-8")
    except InvalidToken:
        pass
    except Exception:
        pass

    # 2. Legacy migration: try SHA-256 of any configured secondary secret (e.g. SECRET_KEY vs ENCRYPTION_KEY)
    for var_name in ("TOKEN_ENCRYPTION_KEY", "ENCRYPTION_KEY", "SECRET_KEY", "SESSION_SECRET_KEY"):
        candidate = os.getenv(var_name, "")
        if not _is_placeholder(candidate):
            try:
                legacy_key = base64.urlsafe_b64encode(hashlib.sha256(candidate.strip().encode("utf-8")).digest())
                return Fernet(legacy_key).decrypt(encrypted_token.encode("utf-8")).decode("utf-8")
            except Exception:
                continue

    # 3. Non-Fernet legacy plaintext token migration
    if not str(encrypted_token).startswith("gAAAAA"):
        return encrypted_token

    logger.warning("[Crypto] Failed to decrypt stored OAuth token; re-authentication required.")
    return None
