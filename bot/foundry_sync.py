"""Live camp data through the site's existing renegades-sync publisher."""
from __future__ import annotations

import asyncio
import copy
import json
from decimal import Decimal, ROUND_FLOOR

import aiohttp

from bot.domain import ident
from bot.foundry import parse_actor


def stage_gold_change(state, before):
    sync = state.get("foundry_sync", {})
    delta = Decimal(str(state["camp"]["gold"])) - Decimal(str(before))
    if not sync.get("enabled") or abs(delta) < Decimal("0.000000001"):
        return
    if not sync.get("initialized"):
        raise ValueError("Сначала дождитесь первого получения общака из Foundry")
    if sync.get("conflict"):
        raise ValueError("Общак требует сверки с Foundry. Откройте «Связь с Foundry»")
    # Copper coins are indivisible. Preserve sub-copper game calculations as a
    # nonnegative remainder instead of rounding every daily earning separately.
    copper = delta * 100 + Decimal(str(sync.get("remainder_cp", 0)))
    whole = int(copper.to_integral_value(rounding=ROUND_FLOOR))
    sync["remainder_cp"] = float(copper - whole)
    if whole:
        sync.setdefault("pending", []).append({"id": ident(), "deltaCp": whole})


def _apply_actor(character, actor, synced_at):
    skills = _actor_skills(actor)
    changed = character["name"] != actor["name"] or character["imported_skills"] != skills
    character["name"], character["imported_skills"] = actor["name"], skills
    for action, grant in character["skills"].items():
        source = grant.get("source_skill")
        if not source:
            continue  # Manual grants remain manual until the master selects a source.
        value = skills.get(source, {"rank": grant["rank"], "modifier": None})
        updated = {**value, "source_skill": source}
        changed |= grant != updated
        character["skills"][action] = updated
    link = character["foundry"]
    changed |= link.get("status") != "ready"
    link.update(status="ready", actor_name=actor["name"], last_seen=synced_at)
    return changed


def _actor_skills(actor):
    if actor["skills"] == {}:
        return {}
    return parse_actor(json.dumps({"name": actor["name"], "skills": actor["skills"]}).encode())[1]


def bind_actor(state, cid, name):
    sync = state.get("foundry_sync", {})
    if not sync.get("enabled") or not sync.get("initialized"):
        raise ValueError("Foundry ещё не подключена. Откройте «Управление → Связь с Foundry»")
    query = name.strip()
    actor_id = query.removeprefix("Actor.")
    matches = [a for a in sync.get("actors", []) if a["id"] == actor_id]
    if not matches:
        matches = [a for a in sync.get("actors", []) if a["name"].strip().casefold() == query.casefold()]
    if not matches:
        raise ValueError("Актёр не найден в последнем снимке Foundry. Проверьте имя и синхронизацию мира")
    if len(matches) > 1:
        raise ValueError("Найдено несколько актёров с этим именем. Введите Actor.ID: "
                         + ", ".join("Actor." + a["id"] for a in matches))
    actor = matches[0]
    for other in state["characters"].values():
        link = other.get("foundry", {})
        if other["id"] != cid and link.get("world") == sync["world"] and link.get("actor_id") == actor["id"]:
            raise ValueError("Этот актёр уже связан с жителем " + other["name"])
    character = state["characters"][cid]
    character["foundry"] = {"world": sync["world"], "actor_id": actor["id"]}
    _apply_actor(character, actor, sync["synced_at"])
    state["revision"] += 1
    return character


def apply_snapshot(state, snapshot, masters=()):
    from bot.presentation import camp_change_text
    from bot.service import enqueue

    sync = state["foundry_sync"]
    if not snapshot.get("ready"):
        raise ValueError("Сайт ещё не получил навыки и тайник. Обновите модуль renegades-sync и откройте мир ГМом")
    world, party = snapshot["world"], snapshot["partyId"]
    if sync.get("initialized") and (sync["world"] != world or sync["party_id"] != party):
        raise ValueError("Канал Foundry подключён к другому миру или тайнику")
    if not isinstance(snapshot["goldCp"], int) or snapshot["goldCp"] < 0:
        raise ValueError("Foundry прислала некорректную сумму монет")
    # Validate actor skills before updating either side of the local state.
    actors = snapshot["actors"]
    if not isinstance(actors, list) or len(actors) > 500:
        raise ValueError("Некорректный список актёров Foundry")
    for actor in actors:
        _actor_skills(actor)
    operations = {row["id"]: row for row in snapshot.get("operations", [])}
    pending = [row for row in sync.get("pending", []) if operations.get(row["id"], {}).get("status") != "applied"]
    conflict = next((operations[row["id"]].get("error", "Требуется сверка тайника")
                     for row in pending if operations.get(row["id"], {}).get("status") == "blocked"), None)
    projected = (snapshot["goldCp"] + sum(row["deltaCp"] for row in pending)
                 + sync.get("remainder_cp", 0)) / 100
    if projected < -1e-9:
        conflict = "Золото изменилось в Foundry: его недостаточно для уже запланированных списаний бота"
    if conflict and sync.get("conflict") != conflict:
        for uid in masters:
            enqueue(state, uid, "⚠️ Общак Foundry требует сверки. " + conflict)
    sync.update(initialized=True, world=world, party_id=party, party_name=snapshot["partyName"],
                actors=actors, synced_at=snapshot["syncedAt"], pending=pending, conflict=conflict)
    before = copy.deepcopy(state["camp"])
    if not conflict:
        state["camp"]["gold"] = max(0, projected)
    delta = state["camp"]["gold"] - before["gold"]
    if abs(delta) > 1e-8:
        state["revision"] += 1
        state["events"].append({"day": state["camp"]["day"], "source": "foundry",
                                "text": "Обновление общака в Foundry", "changes": {"gold": delta}})
        enqueue(state, "camp", camp_change_text("Обновление в Foundry: тайник партии.", before,
                                                state["camp"], title="🔄 Обновление Foundry"))
    by_id = {a["id"]: a for a in actors}
    for character in state["characters"].values():
        link = character.get("foundry")
        if not link or link["world"] != world:
            continue
        actor = by_id.get(link["actor_id"])
        if actor:
            if _apply_actor(character, actor, snapshot["syncedAt"]):
                state["revision"] += 1
        elif link.get("status") != "missing":
            link["status"] = "missing"
            state["revision"] += 1
            for uid in masters:
                enqueue(state, uid, f"⚠️ Актёр {character['name']} больше не найден в Foundry. Сохранены последние известные навыки.")


class FoundrySync:
    def __init__(self, store, config, request=None):
        self.store, self.config = store, config
        self.request = request or self._request
        self.session = None
        self.lock = asyncio.Lock()

    async def _request(self, method, path, payload=None):
        if self.session is None:
            self.session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10))
        url = self.config.foundry_url.rstrip("/") + "/api/foundry/camp" + path
        async with self.session.request(method, url, json=payload,
                headers={"Authorization": "Bearer " + self.config.foundry_secret}) as response:
            if response.status != 200:
                raise ValueError(f"Связь с Foundry: HTTP {response.status}. Проверьте адрес сайта, ключ и обновление сервера")
            return await response.json()

    async def initialize(self):
        async with self.store.transaction(gold_source="foundry") as state:
            state.setdefault("foundry_sync", {}).update(enabled=True)
        await self.sync()

    async def sync(self):
        async with self.lock:
            try:
                remote = await self.request("GET", "")
                async with self.store.transaction(gold_source="foundry") as state:
                    apply_snapshot(state, remote, self.config.masters)
                    state["foundry_sync"]["error"] = None
                state = await self.store.snapshot()
                sync = state["foundry_sync"]
                known = {row["id"] for row in remote.get("operations", [])}
                posted = False
                for row in sync.get("pending", []):
                    if row["id"] in known:
                        continue
                    await self.request("POST", "/gold", {**row, "world": sync["world"], "partyId": sync["party_id"]})
                    posted = True
                if posted:
                    remote = await self.request("GET", "")
                    async with self.store.transaction(gold_source="foundry") as state:
                        apply_snapshot(state, remote, self.config.masters)
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, KeyError, TypeError):
                # Do not persist HTTP exceptions containing request details/credentials.
                async with self.store.transaction(gold_source="foundry") as state:
                    state.setdefault("foundry_sync", {})["error"] = "Нет свежего ответа Foundry. Проверьте настройки сайта и модуль. Изменения общака сохраняются в очереди."

    async def close(self):
        if self.session:
            await self.session.close()
