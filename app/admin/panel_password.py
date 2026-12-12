"""The admin panel's own password and its sessions.

The password lives as a scrypt hash in the database, not in the deployment
environment: a stored hash survives a revision, and changing it from the panel
needs no redeploy. The deployment's `OWNER_DASHBOARD_TOKEN` stays the initial
password and the fallback while no hash has been stored, so a fresh deploy is
reachable with the value the operator already has.

Sessions are signed tokens, not the password. A cookie carries
`v1.<expiry>.<epoch>.<mac>`, an HMAC under a signing key that is itself stored
next to the hash, which is why a session outlives a revision. There is no
session list: instead one stored epoch number is part of every signature, and
signing out or changing the password bumps it, which ends every session signed
before that moment. Changing the password then issues a fresh cookie to the
browser that made the change, so that one stays signed in.

The epoch is cached in memory and written through on the change, so this
assumes one process serving the panel. With several replicas the others would
keep accepting the old epoch until they reloaded.

There is deliberately no reset path: no email, no recovery link, no "forgot
password". Anyone who can reach the login page must not be able to take the
panel. A locked-out owner asks whoever runs the deployment to change the
password there: the fingerprint of the deploy token is stored with the hash, so
a token that has changed since the password was set is read as a deliberate
reset, the stored hash is dropped, and the new token becomes the password.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
import time
from typing import Any

from app.owner_auth import hash_password, valid_password_hash, verify_password

logger = logging.getLogger(__name__)

PASSWORD_KEY = "panel_password_hash"
SIGNING_KEY = "panel_session_key"
EPOCH_KEY = "panel_session_epoch"
FINGERPRINT_KEY = "panel_deploy_fingerprint"
SESSION_TTL_SECONDS = 30 * 24 * 3600
SESSION_VERSION = "v1"

SCHEMA = """
CREATE TABLE IF NOT EXISTS panel_settings (
    key text PRIMARY KEY,
    value text NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now()
);
"""


class InMemoryPanelStore:
    """Same interface as the Postgres store, for tests and single-process runs."""

    def __init__(self) -> None:
        self._rows: dict[str, str] = {}

    async def initialize(self) -> None:
        return None

    async def get(self, key: str) -> str | None:
        return self._rows.get(key)

    async def put(self, key: str, value: str) -> None:
        self._rows[key] = value


class PostgresPanelStore:
    """Durable panel settings: one row per key, in the call-state database."""

    def __init__(self, dsn: str) -> None:
        self._dsn = dsn

    async def _connection(self):
        import asyncpg

        return await asyncpg.connect(self._dsn, timeout=10)

    async def initialize(self) -> None:
        conn = await self._connection()
        try:
            await conn.execute(SCHEMA)
        finally:
            await conn.close()

    async def get(self, key: str) -> str | None:
        conn = await self._connection()
        try:
            row = await conn.fetchrow("SELECT value FROM panel_settings WHERE key=$1", key)
        finally:
            await conn.close()
        return None if row is None else str(row["value"])

    async def put(self, key: str, value: str) -> None:
        conn = await self._connection()
        try:
            await conn.execute(
                "INSERT INTO panel_settings (key, value) VALUES ($1, $2) "
                "ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value, updated_at=now()",
                key,
                value,
            )
        finally:
            await conn.close()


class PanelPassword:
    """Who may sign in, and what a signed-in cookie looks like.

    Reads on the request path are plain attribute reads (`stored_hash`,
    `signing_key`) so the admin guards stay synchronous; the database is touched
    only at startup and when the password changes.
    """

    def __init__(self, store: Any, *, deploy_token, clock=time.time) -> None:
        self._store = store
        self._token_source = deploy_token if callable(deploy_token) else (lambda: deploy_token)
        self._clock = clock
        self.stored_hash: str | None = None
        self.session_epoch: int = 0
        self.signing_key: bytes = self._fallback_key()

    @property
    def deploy_token(self) -> str:
        """The deployment's own token, read live so a settings swap is honoured."""
        return self._token_source() or ""

    def _fallback_key(self) -> bytes:
        # No database: sessions still survive a restart, as long as the deploy
        # token is unchanged. Rotating the token then signs everyone out, which
        # is the behaviour an operator expects from rotating a password.
        return hashlib.sha256(f"panel-session|{self.deploy_token}".encode()).digest()

    async def initialize(self) -> None:
        """Load the stored hash and signing key, creating the key once."""
        if self.deploy_token == "":
            logger.warning("Panel password: no deploy token and no stored password")
        try:
            stored = await self._store.get(PASSWORD_KEY)
            if stored is not None and not valid_password_hash(stored):
                logger.error("Panel password: stored hash is not readable; using the deploy token")
                stored = None
            fingerprint = await self._store.get(FINGERPRINT_KEY)
            if stored is not None and self._deploy_token_changed(fingerprint):
                logger.warning(
                    "Panel password: the deployment token changed; it is the password again"
                )
                await self._store.put(PASSWORD_KEY, "")
                stored = None
                await self.end_sessions()
            self.stored_hash = stored
            epoch = await self._store.get(EPOCH_KEY)
            self.session_epoch = int(epoch) if epoch else 0
            key = await self._store.get(SIGNING_KEY)
            if not key:
                key = secrets.token_hex(32)
                await self._store.put(SIGNING_KEY, key)
            self.signing_key = bytes.fromhex(key)
        except Exception as exc:
            logger.error(
                "Panel password: settings unavailable (%s); using the deploy token",
                type(exc).__name__,
            )
            self.stored_hash = None
            self.signing_key = self._fallback_key()

    def _fingerprint(self) -> str:
        return hashlib.sha256(self.deploy_token.encode()).hexdigest()

    def _deploy_token_changed(self, stored: str | None) -> bool:
        """A deploy token that moved since the password was set means a reset."""
        if not self.deploy_token:
            return False
        return stored != self._fingerprint()

    def verify(self, provided: str) -> bool:
        """A password, against the stored hash, or the deploy token before one exists."""
        if not provided:
            return False
        if self.stored_hash:
            return verify_password(provided, self.stored_hash)
        return hmac.compare_digest(provided.encode(), self.deploy_token.encode())

    def uses_deploy_token(self) -> bool:
        return self.stored_hash is None

    def issue(self) -> str:
        """A signed session token that expires in 30 days."""
        expires = int(self._clock()) + SESSION_TTL_SECONDS
        return f"{SESSION_VERSION}.{expires}.{self.session_epoch}.{self._mac(expires)}"

    def accepts(self, token: str) -> bool:
        try:
            version, expires_text, epoch_text, mac = token.split(".", 3)
            expires = int(expires_text)
            epoch = int(epoch_text)
        except (AttributeError, ValueError):
            return False
        if version != SESSION_VERSION or expires <= int(self._clock()):
            return False
        if epoch != self.session_epoch:
            return False
        return hmac.compare_digest(mac, self._mac(expires))

    def _mac(self, expires: int) -> str:
        message = (
            f"panel-session|{SESSION_VERSION}|{expires}|{self.session_epoch}".encode()
        )
        return hmac.new(self.signing_key, message, hashlib.sha256).hexdigest()[:32]

    async def end_sessions(self) -> None:
        """End every session signed so far: the caller issues a new one if it wants to stay."""
        self.session_epoch += 1
        try:
            await self._store.put(EPOCH_KEY, str(self.session_epoch))
        except Exception as exc:
            logger.error(
                "Panel password: could not store the session epoch (%s)",
                type(exc).__name__,
            )

    async def change(self, current: str, new: str, confirm: str) -> None:
        """Store a new password hash. Raises ValueError with the reason it cannot."""
        if not self.verify(current):
            raise ValueError("That is not the current password.")
        if new != confirm:
            raise ValueError("The two new passwords do not match.")
        if current == new:
            raise ValueError("The new password is the same as the current one.")
        try:
            encoded = hash_password(new)
        except ValueError:
            raise ValueError("Use a password between 12 and 256 characters.") from None
        await self._store.put(PASSWORD_KEY, encoded)
        await self._store.put(FINGERPRINT_KEY, self._fingerprint())
        self.stored_hash = encoded
        # Every browser signed in with the old password stops here; the caller
        # issues a fresh cookie so the one that made the change stays in.
        await self.end_sessions()
        logger.info("panel password changed")
