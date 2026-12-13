"""The shop that owns the live number has to answer as a real receptionist.

The deployment also runs with PROMPT_MODE=demo as its default, so this file
pins the two things that decide what a caller actually gets: the shop's own
mode, and the greeting spoken first. It fails if the production shop file ever
ships again with a demo persona, an intake-free prompt, no trial, or no owner
email.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.agent.prompts import instructions_for, prompt_mode_for, shop_instructions
from app.core.config import Settings
from app.tenants.models import Tenant, TenantsFile
from app.tenants.registry import ReloadingTenantRegistry
from app.voice.openai_live import (
    build_initial_input,
    greeting_discloses,
    greeting_instruction,
    live_instructions,
    resolve_greeting_fixture,
)

PROD_FILE = Path(__file__).resolve().parents[1] / "app" / "deploy" / "tenants.prod.json"
DEMO_DEFAULT = Settings(_env_file=None, realtime_voice_api_key="synthetic", prompt_mode="demo")


def live_shop() -> Tenant:
    parsed = TenantsFile.model_validate(json.loads(PROD_FILE.read_text()))
    owners = [tenant for tenant in parsed.tenants if tenant.owns_shared_line]
    assert len(owners) == 1, "exactly one shop owns the shared line"
    return owners[0]


def test_the_live_shop_answers_as_a_receptionist_even_on_a_demo_default_deployment():
    shop = live_shop()

    assert shop.mode == "product"
    assert prompt_mode_for(shop, DEMO_DEFAULT) == "product"
    assert prompt_mode_for(None, DEMO_DEFAULT) == "demo"
    assert "Demo line" not in live_instructions(DEMO_DEFAULT, shop)


def test_the_live_shop_never_tells_a_caller_it_cannot_take_details():
    shop = live_shop()
    text = live_instructions(DEMO_DEFAULT, shop).lower()

    assert "do not run any intake" not in text
    assert "you are not a receptionist" not in text
    assert "never improvise shop details" not in text
    assert "river city heating and air" in text
    # The receptionist rules still arrive with the shop's own words appended.
    assert "call 911" in text
    assert "extra instructions from this shop" in text


def test_the_reasoning_agent_gets_the_same_shop_notes_on_top_of_its_rules():
    shop = live_shop()
    text = shop_instructions(shop, DEMO_DEFAULT)

    assert "call flag_safety_emergency" in text
    assert "River City Heating and Air is a real HVAC contractor" in text
    assert text.rstrip().endswith("never replace them.")


def test_the_greeting_a_caller_hears_first_names_the_virtual_assistant():
    shop = live_shop()

    greeting = greeting_instruction(shop, DEMO_DEFAULT)

    assert greeting_discloses(greeting), "the spoken greeting must disclose the assistant"
    assert "River City Heating and Air" in greeting
    assert "virtual assistant" in greeting
    assert greeting == shop.greeting


def test_the_first_turn_of_a_phone_call_is_that_greeting():
    shop = live_shop()

    first = build_initial_input(
        shop.business,
        greeting_played_externally=resolve_greeting_fixture(DEMO_DEFAULT, shop) is not None,
        mode=prompt_mode_for(shop, DEMO_DEFAULT),
        greeting_override=greeting_instruction(shop, DEMO_DEFAULT),
    )

    assert "virtual assistant" in first[0]["content"][0]["text"]
    assert "role-play" not in first[0]["content"][0]["text"]


def test_a_shop_greeting_that_drops_the_disclosure_is_not_spoken():
    shop = live_shop().model_copy(update={"greeting": "Say exactly: Hello."})

    greeting = greeting_instruction(shop, DEMO_DEFAULT)

    assert greeting_discloses(greeting)
    assert "Say exactly: Hello." not in greeting


def test_the_live_shop_carries_a_trial_cap_and_an_owner_email():
    shop = live_shop()

    assert shop.trial is not None, "a shop without a trial can burn minutes uncapped"
    assert shop.trial.max_minutes > 0
    assert shop.trial.max_call_seconds > 0
    assert shop.owner_email.enabled, "the owner has to hear about a call somehow"
    assert shop.owner_email.recipients(), "an enabled owner email needs an address"


def test_the_product_prompt_is_unchanged_for_a_shop_that_asks_for_it():
    assert instructions_for("product").startswith("You are the reasoning backend")
    with pytest.raises(ValueError):
        instructions_for("nonsense")


def test_the_prod_file_ships_one_shop_and_nothing_else():
    """A placeholder second shop used to load on the live deployment.

    It had no number, no mode and its own env-var keys, so it could never answer
    a call, but it showed up in the shop list next to the real one.
    """
    parsed = TenantsFile.model_validate(json.loads(PROD_FILE.read_text()))
    assert [tenant.id for tenant in parsed.tenants] == ["demo"]
    assert [tenant.business.name for tenant in parsed.tenants] == ["River City Heating & Air"]
    assert "Placeholder" not in PROD_FILE.read_text()
    assert "env:CLIENT_" not in PROD_FILE.read_text()


async def test_one_shop_still_routes_as_the_default():
    """Dropping to a single shop must not orphan number routing."""
    registry = ReloadingTenantRegistry(
        Settings(_env_file=None, tenants_file=str(PROD_FILE))
    )
    default = await registry.get_default()
    assert default is not None and default.id == "demo"
    by_number = await registry.get_by_phone_number("+13175587752")
    assert by_number is not None and by_number.id == "demo"
    assert len(await registry.list_tenants()) == 1


async def test_the_shop_list_renders_one_row_from_the_prod_file():
    """What the operator actually sees, built from the file the app mounts."""
    from datetime import UTC, datetime

    from app.admin.screens import _today_by_shop, _verdict

    registry = ReloadingTenantRegistry(
        Settings(_env_file=None, tenants_file=str(PROD_FILE))
    )
    tenants = await registry.list_tenants()
    table = _today_by_shop(tenants, [], datetime(2026, 12, 13, tzinfo=UTC))
    assert table.count("/admin/shops/") == 1
    assert "/admin/shops/demo" in table
    assert "Placeholder" not in table
    assert _verdict(len(tenants), None, [], "ok").startswith("1 shop,")
