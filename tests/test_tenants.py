import json

import pytest
from pydantic import SecretStr

from app.business.profile import BusinessProfile
from app.core.config import Settings
from app.tenants import (
    InMemoryTenantRegistry,
    Tenant,
    TenantConfigError,
    load_tenant_registry,
    openai_api_key_for,
    openai_webhook_secret_for,
)


def _tenant_json(**overrides) -> dict:
    tenant = {
        "id": "acme",
        "business": {"name": "Acme Heating"},
        "phone_numbers": ["+15555550101"],
    }
    tenant.update(overrides)
    return tenant


def _write(tmp_path, tenants: list[dict]) -> str:
    path = tmp_path / "tenants.json"
    path.write_text(json.dumps({"tenants": tenants}))
    return str(path)


def test_legacy_single_tenant() -> None:
    settings = Settings(
        business_name="Polar Bear Heating",
        business_assistant_name="Sam",
        business_transfer_target_uri="tel:+15555550199",
    )
    registry = load_tenant_registry(settings)

    import asyncio

    tenant = asyncio.run(registry.get_default())
    assert tenant is not None
    assert tenant.id == "default"
    assert tenant.business.name == "Polar Bear Heating"
    assert tenant.business.assistant_name == "Sam"
    assert tenant.transfer_target_uri == "tel:+15555550199"
    assert asyncio.run(registry.get("default")) == tenant


def test_legacy_default_tenant_id_rename() -> None:
    settings = Settings(default_tenant_id="hq")
    registry = load_tenant_registry(settings)

    import asyncio

    tenant = asyncio.run(registry.get_default())
    assert tenant is not None and tenant.id == "hq"


def test_file_mode_two_tenants(tmp_path) -> None:
    path = _write(
        tmp_path,
        [
            _tenant_json(phone_numbers=["+1 (555) 555-0101"]),
            _tenant_json(id="breeze", business={"name": "Cool Breeze"}, phone_numbers=[]),
        ],
    )
    registry = load_tenant_registry(Settings(tenants_file=path))

    import asyncio

    assert asyncio.run(registry.get("acme")) is not None
    found = asyncio.run(registry.get_by_phone_number("+15555550101"))
    assert found is not None and found.id == "acme"
    # Two tenants, no DEFAULT_TENANT_ID: no implicit default.
    assert asyncio.run(registry.get_default()) is None


def test_file_mode_default_tenant_id(tmp_path) -> None:
    path = _write(
        tmp_path,
        [
            _tenant_json(),
            _tenant_json(id="breeze", business={"name": "Cool Breeze"}, phone_numbers=[]),
        ],
    )
    registry = load_tenant_registry(Settings(tenants_file=path, default_tenant_id="breeze"))

    import asyncio

    default = asyncio.run(registry.get_default())
    assert default is not None and default.id == "breeze"


def test_file_mode_single_tenant_implicit_default(tmp_path) -> None:
    path = _write(tmp_path, [_tenant_json()])
    registry = load_tenant_registry(Settings(tenants_file=path))

    import asyncio

    default = asyncio.run(registry.get_default())
    assert default is not None and default.id == "acme"


def _tenant(id: str = "a", **overrides) -> Tenant:
    return Tenant(id=id, business=BusinessProfile(name="B"), **overrides)


def test_duplicate_tenant_ids() -> None:
    with pytest.raises(TenantConfigError):
        InMemoryTenantRegistry([_tenant("a"), _tenant("a")])


def test_phone_number_on_two_tenants() -> None:
    with pytest.raises(TenantConfigError):
        InMemoryTenantRegistry(
            [
                _tenant("a", phone_numbers=("+15555550101",)),
                _tenant("b", phone_numbers=("+15555550101",)),
            ]
        )


def test_unknown_default_id() -> None:
    with pytest.raises(TenantConfigError):
        InMemoryTenantRegistry([_tenant()], default_tenant_id="nope")


def test_bad_timezone_rejected() -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="Unknown IANA timezone"):
        _tenant(business=BusinessProfile(name="B", timezone="Mars/Olympus"))


def test_bad_phone_number_rejected() -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        _tenant(phone_numbers=("not-a-number",))


def test_bad_transfer_uri_rejected() -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        _tenant(transfer_target_uri="http://x")


def test_missing_tenants_file(tmp_path) -> None:
    with pytest.raises(TenantConfigError, match="tenants"):
        load_tenant_registry(Settings(tenants_file=str(tmp_path / "nope.json")))


def test_invalid_tenants_json(tmp_path) -> None:
    path = tmp_path / "tenants.json"
    path.write_text("{not json")
    with pytest.raises(TenantConfigError):
        load_tenant_registry(Settings(tenants_file=str(path)))


def test_secret_never_appears_in_error(tmp_path) -> None:
    path = _write(tmp_path, [_tenant_json(openai_api_key="sk-live-secret")])
    # Make the file invalid in another field so validation fails after parsing secrets.
    data = json.loads((tmp_path / "tenants.json").read_text())
    data["tenants"][0]["phone_numbers"] = ["bogus"]
    (tmp_path / "tenants.json").write_text(json.dumps(data))

    with pytest.raises(TenantConfigError) as excinfo:
        load_tenant_registry(Settings(tenants_file=str(path)))
    assert "sk-live-secret" not in str(excinfo.value)


def test_blank_optional_strings_become_none() -> None:
    tenant = _tenant(
        voice="",
        transfer_target_uri="",
        openai_api_key="",
        openai_webhook_secret="",
    )
    assert tenant.voice is None
    assert tenant.transfer_target_uri is None
    assert tenant.openai_api_key is None
    assert tenant.openai_webhook_secret is None


def test_credential_helpers_fall_back() -> None:
    settings = Settings(
        realtime_voice_api_key="sk-platform", openai_webhook_secret="whsec_platform"
    )
    own = _tenant(
        openai_api_key=SecretStr("sk-tenant"),
        openai_webhook_secret=SecretStr("whsec_tenant"),
    )
    plain = _tenant()

    assert openai_api_key_for(own, settings).get_secret_value() == "sk-tenant"
    assert openai_api_key_for(plain, settings).get_secret_value() == "sk-platform"
    assert openai_api_key_for(None, settings).get_secret_value() == "sk-platform"
    assert openai_webhook_secret_for(own, settings).get_secret_value() == "whsec_tenant"
    assert openai_webhook_secret_for(plain, settings).get_secret_value() == "whsec_platform"


def test_phone_numbers_deduped_and_normalized() -> None:
    tenant = _tenant(phone_numbers=("+1 555-555-0101", "+15555550101"))
    assert tenant.phone_numbers == ("+15555550101",)


def test_legacy_bad_transfer_uri_raises_config_error() -> None:
    with pytest.raises(TenantConfigError, match="BUSINESS_TRANSFER_TARGET_URI"):
        load_tenant_registry(Settings(business_transfer_target_uri="http://x"))


def test_legacy_bad_default_tenant_id_raises_config_error() -> None:
    with pytest.raises(TenantConfigError, match="DEFAULT_TENANT_ID"):
        load_tenant_registry(Settings(default_tenant_id="Bad Id"))
