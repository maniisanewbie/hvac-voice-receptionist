"""Product and demo prompt modes: same code, one setting."""

import pytest

from app.agent.prompts import DEMO_INSTRUCTIONS, RECEPTIONIST_INSTRUCTIONS, instructions_for
from app.business.profile import BusinessProfile
from app.core.config import Settings
from app.voice.openai_live import (
    LIVE_DEMO_ADDENDUM,
    build_greeting,
    build_live_instructions,
    resolve_greeting_fixture,
)


def _business() -> BusinessProfile:
    return BusinessProfile(name="Acme HVAC", assistant_name="Sam")


def test_default_mode_is_product() -> None:
    assert Settings().prompt_mode == "product"
    assert Settings(prompt_mode="").prompt_mode == "product"


def test_invalid_mode_is_rejected() -> None:
    with pytest.raises(ValueError):
        Settings(prompt_mode="sales")
    with pytest.raises(ValueError):
        instructions_for("sales")
    with pytest.raises(ValueError):
        build_live_instructions(_business(), "sales")


def test_product_agent_prompt_is_unchanged() -> None:
    assert instructions_for("product") == RECEPTIONIST_INSTRUCTIONS
    assert "Demo mode" not in instructions_for("product")


def test_demo_agent_prompt_keeps_every_product_rule() -> None:
    demo = instructions_for("demo")
    assert demo.startswith(RECEPTIONIST_INSTRUCTIONS)
    assert demo.endswith(DEMO_INSTRUCTIONS)
    assert "do not announce it" in demo
    assert "Never imply a real dispatch" in demo
    assert "do not relax in a demo" in demo


def test_live_prompt_modes() -> None:
    business = _business()
    product = build_live_instructions(business)
    assert product == build_live_instructions(business, "product")
    assert "Demo line" not in product
    demo = build_live_instructions(business, "demo")
    assert demo.startswith(product)
    assert demo.endswith(LIVE_DEMO_ADDENDUM)


def test_greetings_differ_by_mode() -> None:
    business = _business()
    product_greeting = build_greeting(business)
    demo_greeting = build_greeting(business, "demo")
    assert "demo line" not in product_greeting
    assert demo_greeting != product_greeting
    # Demo opens with a bare live "Hello"; the demo host does the disclosure.
    assert "Say exactly: Hello." in demo_greeting
    assert "demo line" not in demo_greeting


def test_demo_mode_skips_recorded_product_greeting(tmp_path) -> None:
    from app.tenants.models import Tenant

    clip = tmp_path / "greeting.pcm"
    clip.write_bytes(b"\x00\x01" * 100)
    tenant = Tenant(id="default", business=_business())
    product = Settings(phone_greeting_fixture_file=str(clip))
    demo = Settings(phone_greeting_fixture_file=str(clip), prompt_mode="demo")
    assert resolve_greeting_fixture(product, tenant) is not None
    assert resolve_greeting_fixture(demo, tenant) is None
