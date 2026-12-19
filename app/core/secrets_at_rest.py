"""Seal a value that is kept only until a job is done.

Emergency retry needs the owner's number and the alert body after the process
that wrote them is gone, so they are kept in the alert row, encrypted with a
key derived from the messaging credential the send already needs. Nothing else
uses this, and the row clears both as soon as the alert reaches a final state.
"""

from __future__ import annotations

import os

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

NONCE_BYTES = 12
SALT = b"servicering-at-rest"


def _key(secret: str, purpose: str) -> bytes:
    return HKDF(
        algorithm=hashes.SHA256(), length=32, salt=SALT, info=purpose.encode()
    ).derive(secret.encode())


def seal(secret: str, value: str, *, purpose: str) -> bytes:
    """Ciphertext with its nonce in front; unreadable without the same secret."""
    nonce = os.urandom(NONCE_BYTES)
    return nonce + AESGCM(_key(secret, purpose)).encrypt(nonce, value.encode(), None)


def open_sealed(secret: str, blob: bytes | None, *, purpose: str) -> str | None:
    """The sealed value, or None when there is nothing usable to open."""
    if not blob or len(blob) <= NONCE_BYTES:
        return None
    nonce, body = blob[:NONCE_BYTES], blob[NONCE_BYTES:]
    return AESGCM(_key(secret, purpose)).decrypt(nonce, body, None).decode()
