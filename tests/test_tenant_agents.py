"""The backend reasoning agent is per shop, and a panel edit reaches it.

The voice session was already per call; the backend agent was built once at
startup with the platform prompt. These tests pin the two things that make a
per-shop agent safe: an edit changes that shop's agent on the next resolve, and
one shop's text can never reach another shop's agent.
"""

from __future__ import annotations

import asyncio

from pydantic_ai import Agent
from pydantic_ai.messages import ModelResponse, TextPart
from pydantic_ai.models.function import FunctionModel

from app.agent.agent import TenantAgents, create_agent
from app.agent.prompts import instructions_for
from app.core.config import Settings
from app.tenants.models import Tenant


def settings() -> Settings:
    return Settings(_env_file=None, realtime_voice_api_key="test")


def shop(tenant_id: str, name: str, instructions: str = "") -> Tenant:
    return Tenant.model_validate(
        {
            "id": tenant_id,
            "business": {"name": name, "timezone": "America/Chicago"},
            "phone_numbers": ["+13125550100"],
            "instructions": instructions,
        }
    )


def fallback_agent() -> Agent:
    model = FunctionModel(lambda messages, info: ModelResponse(parts=[TextPart("ok")]))
    return create_agent(settings(), model=model)


def text_of(agent: Agent) -> str:
    return "\n".join(item.instruction for item in agent._instructions)


def pool() -> TenantAgents:
    return TenantAgents(settings(), fallback_agent())


def test_a_shop_agent_carries_the_platform_prompt_and_the_shop_prompt():
    agents = pool()
    agent = agents.for_tenant(shop("demo", "Demo Heating", "Never quote a price."))
    text = text_of(agent)
    assert instructions_for("product") in text
    assert "Never quote a price." in text
    assert "Extra instructions from this shop" in text


def test_an_edit_reaches_the_agent_on_the_next_resolve():
    agents = pool()
    before = agents.for_tenant(shop("demo", "Demo Heating", "Be brief."))
    assert "Always confirm the address." not in text_of(before)
    after = agents.for_tenant(shop("demo", "Demo Heating", "Always confirm the address."))
    assert after is not before
    assert "Always confirm the address." in text_of(after)


def test_a_second_shop_is_untouched_by_the_first_shops_edit():
    agents = pool()
    other = shop("northside", "Northside Heating", "Speak Spanish first.")
    other_before = agents.for_tenant(other)
    agents.for_tenant(shop("demo", "Demo Heating", "One shop's secret wording."))
    agents.for_tenant(shop("demo", "Demo Heating", "One shop's changed wording."))
    other_after = agents.for_tenant(other)
    assert other_after is other_before
    assert "One shop's" not in text_of(other_after)
    assert "Speak Spanish first." in text_of(other_after)


def test_two_shops_resolving_at_once_never_share_an_agent():
    agents = pool()
    a = shop("demo", "Demo Heating", "Only shop A wording.")
    b = shop("northside", "Northside Heating", "Only shop B wording.")

    async def both():
        return await asyncio.gather(
            asyncio.to_thread(agents.for_tenant, a),
            asyncio.to_thread(agents.for_tenant, b),
        )

    first, second = asyncio.run(both())
    assert first is not second
    assert "Only shop A wording." in text_of(first)
    assert "Only shop B" not in text_of(first)
    assert "Only shop B wording." in text_of(second)
    assert "Only shop A" not in text_of(second)


def test_two_shops_with_the_same_wording_still_get_their_own_agent():
    """Isolation by shop id, not just by text: identical wording must not merge."""
    agents = pool()
    first = agents.for_tenant(shop("demo", "Demo Heating", "Same wording."))
    second = agents.for_tenant(shop("northside", "Northside Heating", "Same wording."))
    assert first is not second


def test_a_call_with_no_shop_gets_the_startup_agent():
    agents = pool()
    assert agents.for_tenant(None) is agents._fallback


def test_one_shop_keeps_one_entry_per_edit_not_a_pile():
    agents = pool()
    for wording in ("first", "second", "third"):
        agents.for_tenant(shop("demo", "Demo Heating", wording))
    assert len(agents._by_key) == 1
