"""Tenant registry: which HVAC company each call belongs to."""

from app.tenants.models import (
    Tenant,
    TenantId,
    TenantsFile,
    openai_api_key_for,
    openai_webhook_secret_for,
)
from app.tenants.registry import (
    DEFAULT_TENANT_ID,
    InMemoryTenantRegistry,
    TenantConfigError,
    TenantRegistry,
    load_tenant_registry,
)

__all__ = [
    "DEFAULT_TENANT_ID",
    "InMemoryTenantRegistry",
    "Tenant",
    "TenantConfigError",
    "TenantId",
    "TenantRegistry",
    "TenantsFile",
    "load_tenant_registry",
    "openai_api_key_for",
    "openai_webhook_secret_for",
]
