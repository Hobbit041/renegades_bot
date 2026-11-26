import copy
from types import SimpleNamespace

import pytest

from bot.db import Store
from bot.foundry_sync import FoundrySync, apply_snapshot, bind_actor, stage_gold_change
from conftest import add_worker


def snapshot(gold=10000, operations=None):
    return {"ready": True, "world": "world", "partyId": "party", "partyName": "Общак",
            "syncedAt": "2026-11-26T12:00:00Z", "goldCp": gold, "operations": operations or [],
            "actors": [{"id": "actor", "name": "Тельга", "skills": {
                "crafting": {"rank": 2, "totalModifier": 10},
                "perception": {"rank": 1, "totalModifier": 8}}}]}


def connected(state):
    state["foundry_sync"] = {"enabled": True}
    apply_snapshot(state, snapshot())


def test_bind_updates_only_linked_grants_and_follows_actor_id(state):
    cid = add_worker(state, "components", 5)
    state["characters"][cid]["skills"]["components"]["source_skill"] = "crafting"
    state["characters"][cid]["skills"]["gold"] = {"rank": 1, "modifier": 5}
    connected(state)
    bind_actor(state, cid, "Тельга")
    c = state["characters"][cid]
    assert c["skills"]["components"]["modifier"] == 10
    updated = snapshot()
    updated["actors"][0]["name"] = "Новое имя"
    updated["actors"][0]["skills"]["crafting"] = {"rank": 3, "totalModifier": 15}
    apply_snapshot(state, updated)
    assert c["name"] == "Новое имя"
    assert c["skills"]["components"]["modifier"] == 15
    assert c["skills"]["gold"]["modifier"] == 5
    updated["actors"] = []
    apply_snapshot(state, updated, [1])
    assert c["foundry"]["status"] == "missing"
    assert c["skills"]["components"]["modifier"] == 15


def test_duplicates_require_id_and_one_actor_per_resident(state):
    connected(state)
    cid, second = add_worker(state, "components"), add_worker(state, "gold")
    state["foundry_sync"]["actors"].append({**state["foundry_sync"]["actors"][0], "id": "other"})
    with pytest.raises(ValueError, match="несколько"):
        bind_actor(state, cid, "Тельга")
    bind_actor(state, cid, "Actor.actor")
    with pytest.raises(ValueError, match="уже связан"):
        bind_actor(state, second, "Actor.actor")


def test_bidirectional_gold_ack_is_not_new_income_and_external_delta_is(state):
    connected(state)
    before = state["camp"]["gold"]
    state["camp"]["gold"] += 5
    stage_gold_change(state, before)
    operation = state["foundry_sync"]["pending"][0]
    apply_snapshot(state, snapshot())  # stale remote / unopened world
    assert state["camp"]["gold"] == 105
    count = len(state["events"])
    apply_snapshot(state, snapshot(10500, [{**operation, "status": "applied"}]))
    assert state["camp"]["gold"] == 105
    assert state["foundry_sync"]["pending"] == []
    assert len(state["events"]) == count
    apply_snapshot(state, snapshot(11500, [{**operation, "status": "applied"}]))
    assert state["camp"]["gold"] == 115
    assert state["events"][-1]["changes"]["gold"] == 10
    assert "camp_after" not in state["events"][-1]


def test_fractional_copper_survives_many_small_earnings_and_spending(state):
    connected(state)
    for delta in [.001] * 10 + [-.001] * 5:
        before = state["camp"]["gold"]
        state["camp"]["gold"] += delta
        stage_gold_change(state, before)
    expected = state["camp"]["gold"]
    apply_snapshot(state, snapshot())
    assert state["camp"]["gold"] == pytest.approx(expected)
    assert 0 <= state["foundry_sync"]["remainder_cp"] < 1


def test_insufficient_external_gold_blocks_new_spending_without_losing_queue(state):
    connected(state)
    state["camp"]["gold"] -= 90
    stage_gold_change(state, 100)
    apply_snapshot(state, snapshot(1000))
    assert state["foundry_sync"]["conflict"]
    assert len(state["foundry_sync"]["pending"]) == 1
    with pytest.raises(ValueError, match="сверки"):
        state["camp"]["gold"] -= 1
        stage_gold_change(state, 10)


async def test_durable_queue_network_retry_restart_and_store_hook(tmp_path, rules):
    store = Store(tmp_path / "state.sqlite3")
    await store.init(rules)
    remote = snapshot()
    posted = {}
    config = SimpleNamespace(masters=[1])

    async def request(method, path, payload=None):
        if method == "GET":
            return copy.deepcopy(remote)
        posted[payload["id"]] = payload
        raise TimeoutError()  # server accepted, response lost

    sync = FoundrySync(store, config, request)
    await sync.initialize()
    async with store.transaction() as state:
        state["camp"]["gold"] += 5
    await sync.sync()
    assert len(posted) == 1
    await store.close()
    store = Store(tmp_path / "state.sqlite3")
    await store.init(rules)
    sync = FoundrySync(store, config, request)
    await sync.sync()
    assert len(posted) == 1  # same id retried
    remote["goldCp"] = 10500
    remote["operations"] = [{**next(iter(posted.values())), "status": "applied"}]
    await sync.sync()
    state = await store.snapshot()
    assert state["camp"]["gold"] == 105
    assert not state["foundry_sync"]["pending"]
    await store.close()


async def test_uninitialized_gold_change_rolls_back_entire_session(tmp_path, rules):
    store = Store(tmp_path / "state.sqlite3")
    await store.init(rules)
    async with store.transaction(gold_source="foundry") as state:
        state["foundry_sync"] = {"enabled": True}
    before = await store.snapshot()
    with pytest.raises(ValueError, match="первого"):
        async with store.transaction() as state:
            state["camp"]["gold"] += 5
            state["camp"]["day"] += 7
    assert await store.snapshot() == before
    await store.close()
