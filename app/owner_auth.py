"""Password hashes and short-lived, tenant-bound owner sessions.

No password is stored or logged. Session cookies are revoked by password
rotation, tenant disable/removal, expiration, logout or process restart.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import time
from collections import OrderedDict, deque
from dataclasses import dataclass

PREFIX = "scrypt-16384-8-1"


def _decode(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def valid_password_hash(value: str) -> bool:
    try:
        prefix, salt, digest = value.split("$")
        return prefix == PREFIX and len(_decode(salt)) == 16 and len(_decode(digest)) == 32
    except (ValueError, TypeError):
        return False


def hash_password(password: str) -> str:
    if not 12 <= len(password) <= 256:
        raise ValueError("Use a password between 12 and 256 characters")
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=16384, r=8, p=1, dklen=32)

    def encode(value):
        return base64.urlsafe_b64encode(value).decode().rstrip("=")

    return f"{PREFIX}${encode(salt)}${encode(digest)}"


def verify_password(password: str, encoded: str) -> bool:
    if not 12 <= len(password) <= 256 or not valid_password_hash(encoded):
        return False
    _, salt, expected = encoded.split("$")
    actual = hashlib.scrypt(password.encode(), salt=_decode(salt), n=16384, r=8, p=1, dklen=32)
    return hmac.compare_digest(actual, _decode(expected))


def fingerprint(encoded: str) -> str:
    return hashlib.sha256(encoded.encode()).hexdigest()


@dataclass(frozen=True)
class Session:
    tenant: str
    credential: str
    expires: float


class OwnerSessions:
    def __init__(self, *, ttl: int = 3600, capacity: int = 2048, clock=time.monotonic):
        self.ttl, self.capacity, self.clock = ttl, capacity, clock
        self.sessions: OrderedDict[str, Session] = OrderedDict()
        self.attempts: OrderedDict[tuple[str, str], deque[float]] = OrderedDict()

    def allow_login(self, tenant: str, ip: str) -> bool:
        now = self.clock()
        key = tenant, ip
        attempts = self.attempts.setdefault(key, deque())
        self.attempts.move_to_end(key)
        while attempts and attempts[0] <= now - 300:
            attempts.popleft()
        if len(self.attempts) > 512:
            self.attempts.popitem(last=False)
        if len(attempts) >= 8:
            return False
        attempts.append(now)
        return True

    def issue(self, tenant: str, encoded: str) -> str:
        now = self.clock()
        for key in [key for key, value in self.sessions.items() if value.expires <= now]:
            del self.sessions[key]
        while len(self.sessions) >= self.capacity:
            self.sessions.popitem(last=False)
        token = secrets.token_urlsafe(32)
        self.sessions[fingerprint(token)] = Session(tenant, fingerprint(encoded), now + self.ttl)
        return token

    def valid(self, token: str, tenant: str, encoded: str) -> bool:
        if len(token) > 128:
            return False
        value = self.sessions.get(fingerprint(token))
        return bool(
            value
            and value.tenant == tenant
            and value.expires > self.clock()
            and hmac.compare_digest(value.credential, fingerprint(encoded))
        )

    def revoke(self, token: str) -> None:
        self.sessions.pop(fingerprint(token), None)


if __name__ == "__main__":
    from getpass import getpass

    password = getpass("New client password (not echoed): ")
    if password != getpass("Repeat password: "):
        raise SystemExit("Passwords do not match")
    print(hash_password(password))
