"""Чаты групп и эскалация, которые правят двое сразу. Чтение запирает строку до записи: второй ждет и
кладет свою правку поверх записанной. Без FOR UPDATE он читал старое и стирал чат первого.
Файл *_pg.py: идет и в обычном прогоне на SQLite, и в прогоне pytest -m pg на PostgreSQL."""
import asyncio

import pytest

from app import settings_store
from app.models import AppSetting

EMPTY = {"main": "all", "main_by": {}, "chats": []}


def _factory(client):
    return client._transport.app.state.session_factory  # noqa: SLF001


def _chat(chat: str) -> dict:
    return {"name": chat, "chat": chat, "server_groups": ["a"], "site_groups": []}


async def test_second_writer_waits_and_keeps_the_first(client):
    f = _factory(client)
    async with f() as s:
        await settings_store.set_routes(s, EMPTY)  # строка уже есть: вставка никого не задержит

    async def second():
        async with f() as s:
            await settings_store.update_routes(s, {**EMPTY, "chats": [_chat("-2")]}, EMPTY)

    async with f() as s:
        now = await settings_store._locked_json(s, settings_store.ROUTES_KEY)  # noqa: SLF001
        task = asyncio.create_task(second())
        await asyncio.sleep(0.5)
        assert not task.done(), "второй не ждет первого"
        await settings_store.set_routes(s, settings_store.merge_routes({**EMPTY, "chats": [_chat("-1")]}, EMPTY, now))
    await task
    async with f() as s:
        assert [c["chat"] for c in (await settings_store.get_routes(s))["chats"]] == ["-1", "-2"]


@pytest.mark.parametrize("raw", ["{broken", "[]", ""])
async def test_broken_routes_and_escalation_are_written_over(client, auth_headers, raw):
    """Окно показывает испорченное как незаданное, и сохранить его можно: раньше запись отвечала 400 с
    текстом разбора JSON (маршруты) или 500 (эскалация)"""
    async with _factory(client)() as s:
        for key in (settings_store.ROUTES_KEY, settings_store.ESC_KEY):
            s.add(AppSetting(key=key, value=raw))
        await s.commit()
    was = (await client.get("/api/alerts", headers=auth_headers)).json()
    body = {"routes": {**was["routes"], "chats": [_chat("-1")]}, "routes_was": was["routes"],
            "escalation": {**was["escalation"], "after_min": 20}, "escalation_was": was["escalation"]}
    r = await client.put("/api/alerts", json=body, headers=auth_headers)
    assert r.status_code == 200, r.text
    got = (await client.get("/api/alerts", headers=auth_headers)).json()
    assert [c["chat"] for c in got["routes"]["chats"]] == ["-1"] and got["escalation"]["after_min"] == 20
