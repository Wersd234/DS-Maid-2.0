"""Fernet credential encryption, masking and settings merge helpers.

Secrets are stored in SQLite JSON as ``{"__enc__": "<fernet token>"}``.
Outbound API payloads replace each sensitive field with
``{"configured": true, "masked": "****1234"}``.  When a settings update sends
``null``, an empty string, or a masked placeholder, the previously stored
ciphertext is preserved unchanged.

No function in this module logs plaintext credentials.  Error messages are
intentionally generic so ciphertexts and secrets never end up in logs.
"""

from __future__ import annotations

import copy
import logging
import os
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from cryptography.fernet import Fernet, InvalidToken

if TYPE_CHECKING:
    from app.config import Settings

logger = logging.getLogger(__name__)

ENCRYPTED_MARKER: Final[str] = "__enc__"
MASTER_KEY_FILENAME: Final[str] = ".master.key"
MASK_PREFIX: Final[str] = "****"

# Field names defined as sensitive by docs/02_BACKEND_SPEC.md.  Both Ezviz
# spellings are accepted because the card/config sections use slightly
# different names.
SENSITIVE_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "api_key",
        "password",
        "app_password",
        "bot_token",
        "rtsp_verification_code",
        "verification_code",
    }
)


class CryptoError(RuntimeError):
    """Base exception for credential infrastructure failures."""


class CryptoKeyError(CryptoError):
    """Raised when the Fernet master key is missing, invalid or unreadable."""


class CredentialDecryptionError(CryptoError):
    """Raised when stored ciphertext cannot be decrypted."""


class CryptoConfigError(CryptoError):
    """Raised for malformed credential configuration payloads."""


def mask_secret(secret: str | None) -> str:
    """Return a display-only mask such as ``****1234``."""
    if not secret:
        return ""
    if len(secret) <= 4:
        return MASK_PREFIX
    return MASK_PREFIX + secret[-4:]


def is_encrypted(value: Any) -> bool:
    """Whether ``value`` is an encrypted-field envelope."""
    return isinstance(value, Mapping) and isinstance(
        value.get(ENCRYPTED_MARKER), str
    )


def is_mask_placeholder(value: Any) -> bool:
    """Whether ``value`` means "leave the existing secret untouched"."""
    if value is None:
        return True
    if isinstance(value, str):
        return value == "" or value.startswith(MASK_PREFIX)
    if isinstance(value, Mapping):
        return ENCRYPTED_MARKER not in value and (
            "configured" in value or "masked" in value
        )
    return False


class CredentialCipher:
    """Fernet wrapper with an environment/file master key fallback."""

    def __init__(
        self,
        master_key: str | bytes | None = None,
        *,
        key_file: str | Path | None = None,
    ) -> None:
        self._key_file = Path(key_file) if key_file is not None else None
        key = self._resolve_key(master_key)
        try:
            self._fernet = Fernet(key)
        except (TypeError, ValueError):
            raise CryptoKeyError("invalid Fernet master key") from None

    @classmethod
    def from_settings(cls, settings: Settings) -> CredentialCipher:
        """Build a cipher from ``MAID_MASTER_KEY`` or the data key file."""
        master_key = settings.maid_master_key.get_secret_value().strip()
        key_file = settings.data_dir / "db" / MASTER_KEY_FILENAME
        return cls(master_key or None, key_file=key_file)

    @staticmethod
    def _normalise_key(value: str | bytes | None) -> bytes | None:
        if value is None:
            return None
        if isinstance(value, str):
            stripped = value.strip()
            return stripped.encode("utf-8") if stripped else None
        if isinstance(value, bytes):
            stripped_bytes = value.strip()
            return stripped_bytes or None
        raise CryptoKeyError("invalid Fernet master key")

    def _resolve_key(self, master_key: str | bytes | None) -> bytes:
        supplied = self._normalise_key(master_key)
        if supplied is not None:
            return supplied

        if self._key_file is None:
            # Ephemeral key for tests or explicitly ephemeral callers.
            return Fernet.generate_key()

        path = self._key_file
        if path.exists():
            stored = path.read_bytes().strip()
            if not stored:
                raise CryptoKeyError("master key file is empty")
            return stored

        path.parent.mkdir(parents=True, exist_ok=True)
        generated = Fernet.generate_key()
        try:
            fd = os.open(
                path,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                0o600,
            )
        except FileExistsError:
            stored = path.read_bytes().strip()
            if not stored:
                raise CryptoKeyError("master key file is empty") from None
            return stored
        except OSError as exc:
            raise CryptoKeyError("could not create master key file") from exc

        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(generated)
        except OSError as exc:
            raise CryptoKeyError("could not write master key file") from exc

        try:
            os.chmod(path, 0o600)
        except OSError:
            # Windows does not implement POSIX permission bits; the key file is
            # still created with the restrictive mode where supported.
            pass

        logger.info("Generated and persisted a new Fernet master key")
        return generated

    def encrypt(self, plaintext: str) -> str:
        """Encrypt a plaintext string into a Fernet token."""
        if not isinstance(plaintext, str):
            raise TypeError("plaintext must be a string")
        return self._fernet.encrypt(plaintext.encode("utf-8")).decode("ascii")

    def encrypt_secret(self, plaintext: str) -> dict[str, str]:
        """Encrypt a secret into the database envelope."""
        return {ENCRYPTED_MARKER: self.encrypt(plaintext)}

    def decrypt(self, token: str) -> str:
        """Decrypt a Fernet token without logging either value."""
        if not isinstance(token, str):
            raise CredentialDecryptionError("encrypted token must be a string")
        try:
            return self._fernet.decrypt(token.encode("ascii")).decode("utf-8")
        except (InvalidToken, UnicodeError, ValueError):
            raise CredentialDecryptionError(
                "stored credential could not be decrypted"
            ) from None

    def decrypt_secret(self, value: Any) -> str | None:
        """Decrypt an encrypted envelope, legacy plaintext or ``None``."""
        if value is None:
            return None
        if isinstance(value, Mapping):
            token = value.get(ENCRYPTED_MARKER)
            if isinstance(token, str):
                return self.decrypt(token)
            raise CredentialDecryptionError("credential payload is malformed")
        if isinstance(value, str):
            return value
        raise CredentialDecryptionError("credential value has unsupported type")


def encrypt_sensitive_config(
    config: Mapping[str, Any],
    cipher: CredentialCipher,
) -> dict[str, Any]:
    """Return a JSON-ready copy with all sensitive plaintext encrypted."""
    if not isinstance(config, Mapping):
        raise CryptoConfigError("config must be a mapping")
    return _encrypt_mapping(config, cipher)


def decrypt_sensitive_config(
    config: Mapping[str, Any],
    cipher: CredentialCipher,
) -> dict[str, Any]:
    """Return an internal plaintext copy of a stored config."""
    if not isinstance(config, Mapping):
        raise CryptoConfigError("config must be a mapping")
    return _decrypt_mapping(config, cipher)


def mask_sensitive_config(
    config: Mapping[str, Any],
    cipher: CredentialCipher,
) -> dict[str, Any]:
    """Return an API-safe copy where secrets are ``configured``/``masked``."""
    if not isinstance(config, Mapping):
        raise CryptoConfigError("config must be a mapping")
    return _mask_mapping(config, cipher)


def merge_config_preserving_secrets(
    existing: Mapping[str, Any] | None,
    incoming: Mapping[str, Any] | None,
    cipher: CredentialCipher,
) -> dict[str, Any]:
    """Merge a settings update while protecting stored ciphertext.

    ``incoming`` is treated as a partial update.  For sensitive fields:

    * a new plaintext value is encrypted and replaces the old ciphertext;
    * ``None``, ``""``, a ``****`` mask, or a ``{configured, masked}`` object
      preserves the existing ciphertext (or becomes ``None`` if none existed);
    * an already-encrypted envelope is validated and kept.
    """
    existing_map = {} if existing is None else existing
    incoming_map = {} if incoming is None else incoming
    if not isinstance(existing_map, Mapping) or not isinstance(incoming_map, Mapping):
        raise CryptoConfigError("existing and incoming configs must be mappings")
    return _merge_mapping(existing_map, incoming_map, cipher)


def _encrypt_secret_value(
    value: Any,
    cipher: CredentialCipher,
    field_name: str,
) -> dict[str, str] | None:
    if value is None or value == "":
        return None
    if isinstance(value, Mapping):
        if is_encrypted(value):
            cipher.decrypt_secret(value)
            return copy.deepcopy(dict(value))
        if is_mask_placeholder(value):
            return None
        raise CryptoConfigError(
            f"sensitive field {field_name!r} must be a string or masked placeholder"
        )
    if isinstance(value, str):
        if value.startswith(MASK_PREFIX):
            return None
        return cipher.encrypt_secret(value)
    raise CryptoConfigError(
        f"sensitive field {field_name!r} must be a string or masked placeholder"
    )


def _encrypt_mapping(
    mapping: Mapping[str, Any],
    cipher: CredentialCipher,
) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in mapping.items():
        if key in SENSITIVE_FIELDS:
            result[key] = _encrypt_secret_value(value, cipher, key)
        elif isinstance(value, Mapping):
            result[key] = _encrypt_mapping(value, cipher)
        elif isinstance(value, list):
            result[key] = [_encrypt_any(item, cipher) for item in value]
        else:
            result[key] = copy.deepcopy(value)
    return result


def _encrypt_any(value: Any, cipher: CredentialCipher) -> Any:
    if isinstance(value, Mapping):
        if is_encrypted(value):
            cipher.decrypt_secret(value)
            return copy.deepcopy(dict(value))
        return _encrypt_mapping(value, cipher)
    if isinstance(value, list):
        return [_encrypt_any(item, cipher) for item in value]
    return copy.deepcopy(value)


def _decrypt_mapping(
    mapping: Mapping[str, Any],
    cipher: CredentialCipher,
) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in mapping.items():
        if key in SENSITIVE_FIELDS:
            result[key] = cipher.decrypt_secret(value)
        elif isinstance(value, Mapping):
            result[key] = _decrypt_mapping(value, cipher)
        elif isinstance(value, list):
            result[key] = [_decrypt_any(item, cipher) for item in value]
        else:
            result[key] = copy.deepcopy(value)
    return result


def _decrypt_any(value: Any, cipher: CredentialCipher) -> Any:
    if isinstance(value, Mapping):
        return _decrypt_mapping(value, cipher)
    if isinstance(value, list):
        return [_decrypt_any(item, cipher) for item in value]
    return copy.deepcopy(value)


def _mask_value(value: Any, cipher: CredentialCipher) -> dict[str, Any]:
    if value is None or value == "":
        return {"configured": False, "masked": ""}
    if isinstance(value, Mapping):
        if is_encrypted(value):
            plaintext = cipher.decrypt_secret(value) or ""
            configured = bool(plaintext)
            return {
                "configured": configured,
                "masked": mask_secret(plaintext) if configured else "",
            }
        if is_mask_placeholder(value):
            configured = bool(value.get("configured", False))
            masked = value.get("masked", "")
            return {
                "configured": configured,
                "masked": str(masked) if configured else "",
            }
        raise CryptoConfigError("sensitive field payload is malformed")
    if isinstance(value, str):
        configured = bool(value)
        return {
            "configured": configured,
            "masked": mask_secret(value) if configured else "",
        }
    raise CryptoConfigError("sensitive field payload is malformed")


def _mask_mapping(
    mapping: Mapping[str, Any],
    cipher: CredentialCipher,
) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in mapping.items():
        if key in SENSITIVE_FIELDS:
            result[key] = _mask_value(value, cipher)
        elif isinstance(value, Mapping):
            result[key] = _mask_mapping(value, cipher)
        elif isinstance(value, list):
            result[key] = [_mask_any(item, cipher) for item in value]
        else:
            result[key] = copy.deepcopy(value)
    return result


def _mask_any(value: Any, cipher: CredentialCipher) -> Any:
    if isinstance(value, Mapping):
        return _mask_mapping(value, cipher)
    if isinstance(value, list):
        return [_mask_any(item, cipher) for item in value]
    return copy.deepcopy(value)


def _existing_secret_for_storage(
    value: Any,
    cipher: CredentialCipher,
    field_name: str,
) -> dict[str, str] | None:
    if value is None or value == "":
        return None
    if isinstance(value, Mapping):
        if is_encrypted(value):
            cipher.decrypt_secret(value)
            return copy.deepcopy(dict(value))
        if is_mask_placeholder(value):
            # A mask can never be turned back into plaintext.
            return None
        raise CryptoConfigError(
            f"existing sensitive field {field_name!r} is malformed"
        )
    if isinstance(value, str):
        if value.startswith(MASK_PREFIX):
            return None
        # Upgrade legacy plaintext stored before encryption was introduced.
        return cipher.encrypt_secret(value)
    raise CryptoConfigError(
        f"existing sensitive field {field_name!r} is malformed"
    )


def _encrypt_existing_value(
    value: Any,
    cipher: CredentialCipher,
) -> Any:
    if isinstance(value, Mapping):
        if is_encrypted(value):
            cipher.decrypt_secret(value)
            return copy.deepcopy(dict(value))
        return {
            key: _encrypt_existing_entry(key, item, cipher)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_encrypt_existing_value(item, cipher) for item in value]
    return copy.deepcopy(value)


def _encrypt_existing_entry(
    key: str,
    value: Any,
    cipher: CredentialCipher,
) -> Any:
    if key in SENSITIVE_FIELDS:
        return _existing_secret_for_storage(value, cipher, key)
    return _encrypt_existing_value(value, cipher)


def _merge_secret(
    existing_value: Any,
    incoming_value: Any,
    cipher: CredentialCipher,
    field_name: str,
) -> dict[str, str] | None:
    if isinstance(incoming_value, Mapping) and is_encrypted(incoming_value):
        cipher.decrypt_secret(incoming_value)
        return copy.deepcopy(dict(incoming_value))
    if is_mask_placeholder(incoming_value):
        return _existing_secret_for_storage(existing_value, cipher, field_name)
    if isinstance(incoming_value, str):
        return cipher.encrypt_secret(incoming_value)
    raise CryptoConfigError(
        f"sensitive field {field_name!r} must be a string or masked placeholder"
    )


def _merge_list(
    existing: list[Any],
    incoming: list[Any],
    cipher: CredentialCipher,
) -> list[Any]:
    result: list[Any] = []
    for index, item in enumerate(incoming):
        previous = existing[index] if index < len(existing) else None
        if isinstance(item, Mapping):
            if is_encrypted(item):
                cipher.decrypt_secret(item)
                result.append(copy.deepcopy(dict(item)))
            else:
                previous_map = (
                    previous
                    if isinstance(previous, Mapping) and not is_encrypted(previous)
                    else {}
                )
                result.append(_merge_mapping(previous_map, item, cipher))
        elif isinstance(item, list):
            previous_list = previous if isinstance(previous, list) else []
            result.append(_merge_list(previous_list, item, cipher))
        else:
            result.append(copy.deepcopy(item))
    return result


def _merge_mapping(
    existing: Mapping[str, Any],
    incoming: Mapping[str, Any],
    cipher: CredentialCipher,
) -> dict[str, Any]:
    result: dict[str, Any] = {}

    # Keep fields not mentioned in a partial update, upgrading any legacy
    # plaintext secret that might still be present in older rows.
    for key, existing_value in existing.items():
        if key not in incoming:
            result[key] = _encrypt_existing_entry(key, existing_value, cipher)

    for key, incoming_value in incoming.items():
        existing_value = existing.get(key)
        if key in SENSITIVE_FIELDS:
            result[key] = _merge_secret(
                existing_value,
                incoming_value,
                cipher,
                key,
            )
        elif isinstance(incoming_value, Mapping):
            if is_encrypted(incoming_value):
                cipher.decrypt_secret(incoming_value)
                result[key] = copy.deepcopy(dict(incoming_value))
            else:
                previous_map = (
                    existing_value
                    if isinstance(existing_value, Mapping)
                    and not is_encrypted(existing_value)
                    else {}
                )
                result[key] = _merge_mapping(previous_map, incoming_value, cipher)
        elif isinstance(incoming_value, list):
            previous_list = (
                existing_value if isinstance(existing_value, list) else []
            )
            result[key] = _merge_list(previous_list, incoming_value, cipher)
        else:
            result[key] = copy.deepcopy(incoming_value)

    return result
