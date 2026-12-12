import asyncio
import json
import logging
import os

import pytest
from pydantic import SecretStr

from app.business.profile import BusinessProfile
from app.core.config import Settings
from app.tenants import (
    InMemoryTenantRegistry,
    ReloadingTenantRegistry,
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


def _touch(path) -> None:
    """Bump mtime_ns so a rewrite is never hidden by timestamp granularity."""
    stat = path.stat()
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))


def _write_file(path, tenants: list[dict]) -> None:
    path.write_text(json.dumps({"tenants": tenants}))
    _touch(path)


def _reloading(tmp_path, tenants: list[dict], **settings_kwargs) -> ReloadingTenantRegistry:
    path = tmp_path / "tenants.json"
    _write_file(path, tenants)
    registry = load_tenant_registry(Settings(tenants_file=str(path), **settings_kwargs))
    assert isinstance(registry, ReloadingTenantRegistry)
    return registry


async def test_file_mode_returns_reloading_registry(tmp_path) -> None:
    registry = _reloading(tmp_path, [_tenant_json()])
    assert (await registry.get_default()).id == "acme"


async def test_reload_swaps_on_valid_change(tmp_path, caplog) -> None:
    path = tmp_path / "tenants.json"
    registry = _reloading(
        tmp_path,
        [
            _tenant_json(),
            _tenant_json(id="breeze", business={"name": "Breeze"}, phone_numbers=[]),
        ],
        default_tenant_id="acme",
    )
    _write_file(
        path,
        [
            _tenant_json(phone_numbers=["+15555550999"]),
            _tenant_json(id="polar", business={"name": "Polar"}, phone_numbers=["+15555550102"]),
        ],
    )
    with caplog.at_level(logging.INFO):
        assert await registry.reload_if_changed() is True

    assert await registry.get("breeze") is None
    assert (await registry.get("polar")).id == "polar"
    assert (await registry.get_by_phone_number("+15555550102")).id == "polar"
    assert (await registry.get_by_phone_number("+15555550101")) is None
    assert (await registry.get_by_phone_number("+15555550999")).id == "acme"
    assert (await registry.get_default()).id == "acme"
    record = next(r for r in caplog.records if "Tenants reloaded" in r.message)
    assert "added=['polar']" in record.message
    assert "removed=['breeze']" in record.message
    assert "changed=['acme']" in record.message


async def test_reload_invalid_json_keeps_old(tmp_path, caplog) -> None:
    path = tmp_path / "tenants.json"
    registry = _reloading(tmp_path, [_tenant_json()])
    path.write_text("{not json")
    _touch(path)
    with caplog.at_level(logging.ERROR):
        assert await registry.reload_if_changed() is False
    assert "Tenants reload failed" in caplog.text
    assert (await registry.get("acme")).id == "acme"


async def test_reload_rejects_removing_default_tenant(tmp_path) -> None:
    path = tmp_path / "tenants.json"
    registry = _reloading(
        tmp_path,
        [
            _tenant_json(),
            _tenant_json(id="breeze", business={"name": "B"}, phone_numbers=[]),
        ],
        default_tenant_id="acme",
    )
    _write_file(path, [_tenant_json(id="breeze", business={"name": "B"}, phone_numbers=[])])
    assert await registry.reload_if_changed() is False
    assert (await registry.get_default()).id == "acme"


async def test_reload_unchanged_file_does_not_reparse(tmp_path, monkeypatch) -> None:
    registry = _reloading(tmp_path, [_tenant_json()])
    calls = 0

    from app.tenants.registry import TenantsFile

    original = TenantsFile.model_validate_json

    def counting(*args, **kwargs):
        nonlocal calls
        calls += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(TenantsFile, "model_validate_json", counting)
    assert await registry.reload_if_changed() is False
    assert calls == 0


async def test_reload_same_failed_content_not_relogged(tmp_path, caplog) -> None:
    path = tmp_path / "tenants.json"
    registry = _reloading(tmp_path, [_tenant_json()])
    path.write_text("{not json")
    _touch(path)
    with caplog.at_level(logging.ERROR):
        assert await registry.reload_if_changed() is False
    failures = [r for r in caplog.records if "Tenants reload failed" in r.message]
    assert len(failures) == 1

    # Rewriting the same bad content (new mtime) must not log again.
    path.write_text("{not json")
    _touch(path)
    caplog.clear()
    assert await registry.reload_if_changed() is False
    assert "Tenants reload failed" not in caplog.text


async def test_watch_survives_errors_and_is_cancellable(tmp_path, monkeypatch) -> None:
    registry = _reloading(tmp_path, [_tenant_json()])
    calls = 0

    async def flaky_reload() -> bool:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("transient")
        return False

    monkeypatch.setattr(registry, "reload_if_changed", flaky_reload)
    task = asyncio.create_task(registry.watch(0.01))
    await asyncio.sleep(0.05)
    assert calls >= 2
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_reloading_registry_requires_tenants_file() -> None:
    with pytest.raises(TenantConfigError):
        ReloadingTenantRegistry(Settings())



def test_the_shipped_prod_shops_file_loads() -> None:
    """The file the live app mounts is checked here, so a bad edit fails CI."""
    path = os.path.join("app", "deploy", "tenants.prod.json")
    registry = ReloadingTenantRegistry(Settings(_env_file=None, tenants_file=path))

    tenants = asyncio.run(registry.list_tenants())
    by_id = {tenant.id: tenant for tenant in tenants}
    assert "demo" in by_id
    # The demo line: the number Telnyx has on the openai-sip voice connection.
    assert by_id["demo"].phone_numbers == ("+13175587752",)
    # The toll-free line (live on the Telnyx account) is not claimed by a shop,
    # so no call to it is answered as the demo shop.
    claimed = {number for tenant in tenants for number in tenant.phone_numbers}
    assert "+18776900871" not in claimed


def test_two_shops_cannot_share_one_number() -> None:
    """Sharing a number is refused when the shops load, before any readiness check.

    That is the deliberate choice for a genuinely shared number: routing would
    have two answers for one dialled number, so the file is rejected outright
    rather than warned about.
    """
    first = Tenant(
        id="a", business=BusinessProfile(name="A"), phone_numbers=("+15555550001",)
    )
    second = Tenant(
        id="b", business=BusinessProfile(name="B"), phone_numbers=("+15555550001",)
    )
    with pytest.raises(TenantConfigError) as excinfo:
        InMemoryTenantRegistry([first, second])
    assert "assigned to both" in str(excinfo.value)
