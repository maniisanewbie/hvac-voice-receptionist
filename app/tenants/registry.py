"""Tenant registry: resolves which tenant owns an incoming call.

Two modes, decided at startup by `load_tenant_registry`:

- Single-tenant (default): one implicit tenant built from the `BUSINESS_*`
  env settings, always the default.
- Multi-tenant: a JSON file (`TENANTS_FILE`) validated as `TenantsFile`.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from typing import TYPE_CHECKING, Protocol
from uuid import uuid4

from pydantic import ValidationError

from app.business.profile import BusinessProfile
from app.core.config import Settings
from app.core.phone import normalize_e164
from app.tenants.models import Tenant, TenantsFile

if TYPE_CHECKING:
    from pathlib import Path

logger = logging.getLogger(__name__)

DEFAULT_TENANT_ID = "default"


class TenantConfigError(ValueError):
    """Invalid tenant configuration (bad file, duplicates, unknown default)."""


class TenantRegistry(Protocol):
    """Lookup boundary between call routing and tenant storage."""

    async def get(self, tenant_id: str) -> Tenant | None:
        """Return the tenant with this id, or None."""
        ...

    async def get_by_phone_number(self, number: str) -> Tenant | None:
        """Return the tenant owning this dialed number (E.164-ish input)."""
        ...

    async def get_default(self) -> Tenant | None:
        """Return the fallback tenant for calls that match nothing else."""
        ...

    async def list_tenants(self) -> list[Tenant]:
        """Return all configured tenants."""
        ...


class InMemoryTenantRegistry:
    """Process-local registry used for both single- and multi-tenant modes."""

    def __init__(self, tenants: list[Tenant], *, default_tenant_id: str | None = None) -> None:
        self.session_generation = uuid4().hex
        self._by_id: dict[str, Tenant] = {}
        self._by_number: dict[str, Tenant] = {}
        for tenant in tenants:
            if tenant.id in self._by_id:
                raise TenantConfigError(f"Duplicate tenant id: {tenant.id!r}")
            self._by_id[tenant.id] = tenant
            for number in tenant.phone_numbers:
                owner = self._by_number.get(number)
                if owner is not None:
                    raise TenantConfigError(
                        f"Phone number {number!r} is assigned to both {owner.id!r} "
                        f"and {tenant.id!r}."
                    )
                self._by_number[number] = tenant
        sms_numbers = {}
        sms_profiles = set()
        for tenant in tenants:
            profile = tenant.owner_sms.messaging_profile_id
            if profile and tenant.owner_sms.enabled:
                if profile in sms_profiles:
                    raise TenantConfigError("Owner SMS messaging profiles must be shop-isolated")
                sms_profiles.add(profile)
            number = tenant.owner_sms.sms_number
            if not number:
                continue
            if number in sms_numbers:
                raise TenantConfigError("Shop SMS numbers must be unique")
            voice_owner = self._by_number.get(number)
            if voice_owner is not None and voice_owner.id != tenant.id:
                raise TenantConfigError("SMS and voice number ownership must agree")
            sms_numbers[number] = tenant.id
        if any(t.owner_sms.owner_number in sms_numbers for t in tenants):
            raise TenantConfigError("An owner cannot be another configured SMS bot number")
        if default_tenant_id is not None and default_tenant_id not in self._by_id:
            raise TenantConfigError(f"Unknown default tenant id: {default_tenant_id!r}")
        self._default_id = default_tenant_id

    async def get(self, tenant_id: str) -> Tenant | None:
        return self._by_id.get(tenant_id)

    async def get_by_phone_number(self, number: str) -> Tenant | None:
        normalized = normalize_e164(number, allow_missing_plus=True)
        if normalized is None:
            return None
        return self._by_number.get(normalized)

    async def get_default(self) -> Tenant | None:
        if self._default_id is None:
            return None
        return self._by_id.get(self._default_id)

    async def list_tenants(self) -> list[Tenant]:
        return list(self._by_id.values())


def _file_error(path: str, exc: ValidationError) -> TenantConfigError:
    # include_input=False keeps secret values out of the error text.
    details = "; ".join(
        f"{'.'.join(str(part) for part in err['loc'])}: {err['msg']}"
        for err in exc.errors(include_url=False, include_input=False)
    )
    return TenantConfigError(f"Invalid tenants file {path}: {details}")


class ReloadingTenantRegistry:
    """File-backed registry that hot-reloads `TENANTS_FILE` when it changes.

    Lookups delegate to the current `InMemoryTenantRegistry`, swapped
    atomically (single attribute assignment) after a successful reload, so
    readers always see a consistent snapshot. In-flight calls keep the frozen
    `Tenant` they resolved with; only new lookups see the new config. A
    failed reload keeps the previous registry.
    """

    def __init__(self, settings: Settings) -> None:
        if settings.tenants_file is None:
            raise TenantConfigError("ReloadingTenantRegistry requires TENANTS_FILE")
        self._settings = settings
        self._path = settings.tenants_file
        # Stat before reading: a write landing in between is then seen as a
        # change on the next poll instead of being masked by a newer mtime.
        try:
            stat = self._path.stat()
        except OSError as exc:
            raise TenantConfigError(
                f"Cannot read tenants file {self._path}: {exc.strerror}"
            ) from exc
        raw = _read_file(self._path)
        self._current = _registry_from_file(raw, self._path, settings)
        self._content_hash = hashlib.sha256(raw).digest()
        self._mtime_ns = stat.st_mtime_ns
        self._size = stat.st_size
        self._failed_hash: bytes | None = None

    @property
    def session_generation(self) -> str:
        return self._current.session_generation

    async def get(self, tenant_id: str) -> Tenant | None:
        return await self._current.get(tenant_id)

    async def get_by_phone_number(self, number: str) -> Tenant | None:
        return await self._current.get_by_phone_number(number)

    async def get_default(self) -> Tenant | None:
        return await self._current.get_default()

    async def list_tenants(self) -> list[Tenant]:
        return await self._current.list_tenants()

    async def reload_if_changed(self) -> bool:
        """Re-load the file when it changed since the last check; never raises."""
        try:
            stat = self._path.stat()
        except OSError as exc:
            logger.error("Tenants reload failed: cannot stat %s: %s", self._path, exc.strerror)
            return False
        if (stat.st_mtime_ns, stat.st_size) == (self._mtime_ns, self._size):
            return False
        try:
            raw = self._path.read_bytes()
        except OSError as exc:
            logger.error("Tenants reload failed: cannot read %s: %s", self._path, exc.strerror)
            return False
        self._mtime_ns, self._size = stat.st_mtime_ns, stat.st_size
        content_hash = hashlib.sha256(raw).digest()
        # Same content as loaded, or the same content that already failed:
        # nothing to do and nothing new to log.
        if content_hash in (self._content_hash, self._failed_hash):
            return False
        try:
            new = _registry_from_file(raw, self._path, self._settings)
        except TenantConfigError as exc:
            logger.error("Tenants reload failed: %s", exc)
            self._failed_hash = content_hash
            return False
        old = {tenant.id: tenant for tenant in await self._current.list_tenants()}
        new_tenants = {tenant.id: tenant for tenant in await new.list_tenants()}
        added = sorted(new_tenants.keys() - old.keys())
        removed = sorted(old.keys() - new_tenants.keys())
        changed = sorted(
            tenant_id
            for tenant_id in old.keys() & new_tenants.keys()
            if old[tenant_id] != new_tenants[tenant_id]
        )
        self._current = new
        self._content_hash = content_hash
        self._failed_hash = None
        logger.info(
            "Tenants reloaded: %d tenants (added=%s, removed=%s, changed=%s)",
            len(new_tenants),
            added,
            removed,
            changed,
        )
        return True

    async def watch(self, interval: float) -> None:
        """Poll the file every `interval` seconds until cancelled."""
        while True:
            await asyncio.sleep(interval)
            try:
                await self.reload_if_changed()
            except Exception:
                logger.exception("Tenant reload check failed")


def _read_file(path: Path) -> bytes:
    try:
        return path.read_bytes()
    except OSError as exc:
        raise TenantConfigError(f"Cannot read tenants file {path}: {exc.strerror}") from exc


def _registry_from_file(raw: bytes, path: Path, settings: Settings) -> InMemoryTenantRegistry:
    """Validate tenants-file bytes into a registry; raises `TenantConfigError`."""
    try:
        parsed = TenantsFile.model_validate_json(raw)
    except ValidationError as exc:
        raise _file_error(str(path), exc) from exc

    if settings.default_tenant_id is not None:
        default_id: str | None = settings.default_tenant_id
    elif len(parsed.tenants) == 1:
        default_id = parsed.tenants[0].id
    else:
        default_id = None
    try:
        return InMemoryTenantRegistry(parsed.tenants, default_tenant_id=default_id)
    except TenantConfigError as exc:
        raise TenantConfigError(f"Invalid tenants file {path}: {exc}") from exc


def load_tenant_registry(settings: Settings) -> TenantRegistry:
    """Build the tenant registry from settings; raises `TenantConfigError`."""
    if settings.tenants_file is None:
        try:
            tenant = Tenant(
                id=settings.default_tenant_id or DEFAULT_TENANT_ID,
                business=BusinessProfile.from_settings(settings),
                coverage=settings.business_coverage,
                emergency_alerts=settings.business_emergency_alerts,
                dashboard_password_hash=settings.business_dashboard_password_hash,
                owner_sms=settings.business_owner_sms,
                transfer_target_uri=settings.business_transfer_target_uri,
            )
        except ValidationError as exc:
            # The implicit tenant is built from env settings; name them so the
            # operator knows where to fix it. include_input=False keeps secret
            # values out of the error text.
            details = "; ".join(
                f"{'.'.join(str(part) for part in err['loc'])}: {err['msg']}"
                for err in exc.errors(include_url=False, include_input=False)
            )
            raise TenantConfigError(
                "Invalid single-tenant configuration (BUSINESS_*, "
                "BUSINESS_TRANSFER_TARGET_URI, DEFAULT_TENANT_ID): " + details
            ) from exc
        return InMemoryTenantRegistry([tenant], default_tenant_id=tenant.id)

    return ReloadingTenantRegistry(settings)
