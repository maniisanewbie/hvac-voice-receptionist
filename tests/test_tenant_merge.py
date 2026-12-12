"""A shop record from the database merges into the deployment's shop, field by field.

Replacing the whole record let a partial row erase an OpenAI key and a number,
so the first time the database store actually worked the live line reported
"not_configured" and refused calls.
"""

from __future__ import annotations

import asyncio

from app.core.config import Settings
from app.preflight import check_phone_configuration
from app.tenants.db_registry import DbTenantRegistry, merge_tenant
from app.tenants.models import Tenant
from app.tenants.registry import InMemoryTenantRegistry


def configured_shop() -> Tenant:
    return Tenant.model_validate(
        {
            "id": "demo",
            "business": {
                "name": "River City Heating & Air",
                "service_area": "Indianapolis metro",
                "hours": "Mon-Sat 7-7",
                "timezone": "America/Indiana/Indianapolis",
                "services": ["Furnace repair"],
            },
            "phone_numbers": ["+13175587752"],
            "openai_api_key": "sk-file-key",
            "openai_webhook_secret": "whsec_file_secret",
            "owns_shared_line": True,
        }
    )


def settings() -> Settings:
    return Settings(_env_file=None, realtime_voice_api_key="synthetic")


def partial_row() -> dict:
    """What an admin-page edit writes: the shop's name and hours, nothing else."""
    return {
        "id": "demo",
        "business": {
            "name": "River City Heating & Air",
            "service_area": "",
            "hours": "Mon-Fri 8-5",
            "timezone": "America/Indiana/Indianapolis",
            "services": [],
        },
    }


def test_a_partial_row_keeps_the_credentials_and_the_number() -> None:
    merged = merge_tenant(configured_shop(), partial_row())
    assert merged.openai_api_key is not None
    assert merged.openai_api_key.get_secret_value() == "sk-file-key"
    assert merged.openai_webhook_secret is not None
    assert merged.phone_numbers == ("+13175587752",)
    assert merged.owns_shared_line is True


def test_a_real_override_wins_the_field_it_changed() -> None:
    merged = merge_tenant(configured_shop(), partial_row())
    assert merged.business.hours == "Mon-Fri 8-5"
    assert merged.business.name == "River City Heating & Air"


def test_the_merged_shop_still_reports_a_configured_line() -> None:
    """The readiness check the live app answers on: a partial row must not clear it."""
    merged = merge_tenant(configured_shop(), partial_row())
    report = check_phone_configuration(settings(), [merged])
    assert report.configured, report.blockers


def test_the_registry_merges_rather_than_replaces() -> None:
    class Store:
        async def list(self) -> list[dict]:
            return [partial_row()]

    registry = DbTenantRegistry(
        InMemoryTenantRegistry([configured_shop()], default_tenant_id="demo"), Store()
    )
    tenants = asyncio.run(registry.list_tenants())
    assert len(tenants) == 1
    assert tenants[0].phone_numbers == ("+13175587752",)
    assert tenants[0].openai_api_key is not None
    assert check_phone_configuration(settings(), tenants).configured


def test_a_shop_only_in_the_database_is_added() -> None:
    class Store:
        async def list(self) -> list[dict]:
            return [partial_row(), {
                "id": "northside",
                "business": {
                    "name": "Northside Heating",
                    "hours": "Mon-Fri 8-6",
                    "timezone": "America/Chicago",
                },
                "phone_numbers": ["+13125550188"],
            }]

    registry = DbTenantRegistry(
        InMemoryTenantRegistry([configured_shop()], default_tenant_id="demo"), Store()
    )
    tenants = asyncio.run(registry.list_tenants())
    assert {t.id for t in tenants} == {"demo", "northside"}
    northside = next(t for t in tenants if t.id == "northside")
    assert northside.business.name == "Northside Heating"
