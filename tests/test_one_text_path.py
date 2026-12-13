"""One process answers texts on one stack.

The tree still carries three SMS stacks (unified_sms, owner_sms, sms_chat).
This deployment runs unified_sms. A stray legacy flag used to be able to put a
second reader on the same carrier traffic, so startup now refuses that instead
of answering a customer twice.
"""

from __future__ import annotations

import pytest

from app.core.config import Settings
from app.main import assert_one_text_path, enabled_text_stacks


def settings(**kwargs) -> Settings:
    return Settings(_env_file=None, realtime_voice_api_key="synthetic", **kwargs)


def test_the_live_deployment_shape_is_allowed():
    assert assert_one_text_path(settings(unified_sms_enabled=True)) == "unified_sms"


def test_no_text_path_is_still_allowed():
    assert assert_one_text_path(settings()) is None


@pytest.mark.parametrize(
    "second",
    [{"sms_chat_enabled": True}, {"owner_sms_enabled": True}],
)
def test_a_second_stack_on_top_of_unified_refuses_to_boot(second):
    with pytest.raises(RuntimeError) as excinfo:
        assert_one_text_path(settings(unified_sms_enabled=True, **second))
    message = str(excinfo.value)
    assert "More than one SMS stack" in message
    assert "unified_sms" in message


def test_two_legacy_stacks_refuse_to_boot():
    with pytest.raises(RuntimeError):
        assert_one_text_path(settings(owner_sms_enabled=True, sms_chat_enabled=True))


@pytest.mark.parametrize("flag", ["owner_sms_enabled", "sms_chat_enabled"])
def test_one_legacy_stack_on_its_own_is_left_alone(flag):
    """A deployment that has not moved to unified_sms keeps working."""
    assert assert_one_text_path(settings(**{flag: True})) == flag.replace("_enabled", "")


def test_the_stack_list_is_stable_and_named():
    assert enabled_text_stacks(settings(unified_sms_enabled=True)) == ["unified_sms"]
