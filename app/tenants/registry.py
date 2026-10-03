"""Tenant registry: resolves which tenant owns an incoming call.

Two modes, decided at startup by `load_tenant_registry`:

- Single-tenant (default): one implicit tenant built from the `BUSINESS_*`
  env settings, always the default.
- Multi-tenant: a JSON file (`TENANTS_FILE`) validated as `TenantsFile`.
"""

from __future__ import annotations

from typing import Protocol

from pydantic import ValidationError

from app.business.profile import BusinessProfile
from app.core.config import Settings
from app.core.phone import normalize_e164
from app.tenants.models import Tenant, TenantsFile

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


def load_tenant_registry(settings: Settings) -> InMemoryTenantRegistry:
    """Build the tenant registry from settings; raises `TenantConfigError`."""
    if settings.tenants_file is None:
        try:
            tenant = Tenant(
                id=settings.default_tenant_id or DEFAULT_TENANT_ID,
                business=BusinessProfile.from_settings(settings),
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

    path = settings.tenants_file
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise TenantConfigError(f"Cannot read tenants file {path}: {exc.strerror}") from exc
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
