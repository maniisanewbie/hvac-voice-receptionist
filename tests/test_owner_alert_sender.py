"""Every shop's owner alert leaves from the deployment's shared texting line."""

from __future__ import annotations

from app.core.config import Settings
from app.reporting.sms import alert_sender
from app.tenants.models import Tenant

SHOP = Tenant(
    id="shop-a",
    business={"name": "Synthetic Shop"},
    owner_sms={
        "enabled": True,
        "number": "+15555550100",
        "owner_number": "+15555550101",
        "messaging_profile_id": "profile-own",
    },
)
SHARED = ("+18776900871", "4001a25d-89f3-45d5-96ce-e747cf8c29e7")


def settings(**values) -> Settings:
    base = dict(_env_file=None, call_state_database_url=None)
    base.update(values)
    return Settings(**base)


def test_the_shared_pair_sends_every_shops_alert():
    config = settings(sms_shared_number=SHARED[0], sms_shared_profile_id=SHARED[1])

    assert alert_sender(config, SHOP.owner_sms) == SHARED


def test_a_shop_with_its_own_number_keeps_it_when_nothing_is_shared():
    assert alert_sender(settings(), SHOP.owner_sms) == ("+15555550100", "profile-own")


def test_a_shop_with_no_number_of_its_own_uses_the_shared_pair():
    route = SHOP.owner_sms.model_copy(update={"number": None, "messaging_profile_id": None})
    config = settings(sms_shared_number=SHARED[0], sms_shared_profile_id=SHARED[1])

    assert alert_sender(config, route) == SHARED


def test_a_half_configured_shared_line_never_takes_over():
    only_number = settings(sms_shared_number=SHARED[0])
    only_profile = settings(sms_shared_profile_id=SHARED[1])

    assert alert_sender(only_number, SHOP.owner_sms) == ("+15555550100", "profile-own")
    assert alert_sender(only_profile, SHOP.owner_sms) == ("+15555550100", "profile-own")
