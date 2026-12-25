"""Shared AES-GCM envelopes for persisted integration and mailbox secrets, and for values handed to a client to give back.

These use the data key itself, or a `key` derived from it for one purpose (auth.purpose_key)."""
import base64
import binascii
import re
import secrets

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM


def data_key_from_secret(value: str) -> bytes | None:
    if not value:
        return None
    try:
        key = (bytes.fromhex(value) if re.fullmatch(r"[0-9a-fA-F]{64}", value)
               else base64.b64decode(value, altchars=b"-_", validate=True))
        if len(key) != 32:
            raise ValueError
    except (ValueError, binascii.Error):
        raise RuntimeError("FMUC_DATA_KEY must be a 32-byte key encoded as base64 or 64 hexadecimal characters") from None
    return key


def configured_data_key(settings) -> bytes | None:
    return data_key_from_secret(settings.fmuc_data_key)


def _cipher(settings, key=None):
    key = key or configured_data_key(settings)
    if key is None:
        raise RuntimeError("FMUC_DATA_KEY requires a 32-byte key before storing or using secrets")
    return AESGCM(key)


def encrypt(value: str, context: bytes, settings, key: bytes | None = None) -> bytes:
    nonce = secrets.token_bytes(12)
    return nonce + _cipher(settings, key).encrypt(nonce, value.encode(), context)


def decrypt(value: bytes, context: bytes, settings, key: bytes | None = None) -> str:
    try:
        return _cipher(settings, key).decrypt(value[:12], value[12:], context).decode()
    except (InvalidTag, ValueError, UnicodeError):
        raise RuntimeError("Stored secret cannot be decrypted; restore the data key or reconnect") from None


def encrypt_secret(value: str, context: str, settings, key: bytes | None = None) -> str:
    return base64.urlsafe_b64encode(encrypt(value, context.encode(), settings, key)).decode()


def decrypt_secret(value: str, context: str, settings, key: bytes | None = None) -> str:
    try:
        envelope = base64.b64decode(value, altchars=b"-_", validate=True)
    except (ValueError, binascii.Error):
        raise RuntimeError("Stored secret cannot be decrypted; restore the data key or reconnect") from None
    return decrypt(envelope, context.encode(), settings, key)
