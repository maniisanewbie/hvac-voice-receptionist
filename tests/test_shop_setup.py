"""The shop setup checklist and the record of who did each step."""

from __future__ import annotations

import pytest

from app.admin.setup import (
    STEP_KEYS,
    InMemorySetupStore,
    checklist,
    normalise_status,
)


async def test_every_step_starts_undone_and_the_list_is_in_owner_order():
    store = InMemorySetupStore()
    rows = checklist(await store.load("shop-a"))

    assert [row["key"] for row in rows] == list(STEP_KEYS)
    assert rows[0]["key"] == "number_bought"
    assert rows[-1]["key"] == "forwarding_done" and rows[-1]["manual"] is True
    assert all(row["done"] is False for row in rows)


async def test_a_recorded_step_keeps_who_did_it_and_when():
    store = InMemorySetupStore()
    await store.record("shop-a", "number_bought", "done", detail="+13175550142", actor="owner")
    rows = {row["key"]: row for row in checklist(await store.load("shop-a"))}

    assert rows["number_bought"]["done"] is True
    assert rows["number_bought"]["detail"] == "+13175550142"
    assert rows["number_bought"]["actor"] == "owner"
    assert rows["number_bought"]["at"]
    assert rows["connection_attached"]["done"] is False


async def test_a_provider_status_is_kept_verbatim_but_never_counts_as_done():
    store = InMemorySetupStore()
    await store.record("shop-a", "verification_filed", "pending", detail="submitted 10 Dec")
    await store.record("shop-a", "connection_attached", "rejected", detail="unknown connection")

    rows = {row["key"]: row for row in checklist(await store.load("shop-a"))}
    assert rows["verification_filed"]["status"] == "pending"
    assert rows["verification_filed"]["done"] is False
    assert rows["connection_attached"]["done"] is False
    assert normalise_status("approved") == "done"
    assert normalise_status("Accepted") == "done"
    assert normalise_status("rejected") == "rejected"


async def test_the_setup_is_only_complete_when_every_step_including_forwarding_is_done():
    store = InMemorySetupStore()
    for key in STEP_KEYS[:-1]:
        await store.record("shop-a", key, "done", actor="owner")
    setup = await store.load("shop-a")
    assert setup.complete is False

    await store.record("shop-a", "forwarding_done", "done", actor="shop")
    assert (await store.load("shop-a")).complete is True


async def test_an_unknown_step_is_refused():
    store = InMemorySetupStore()
    with pytest.raises(ValueError):
        await store.record("shop-a", "bought_a_pony", "done")
