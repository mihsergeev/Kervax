"""Первая запись настроек с двух вкладок сразу. Строки в app_settings еще нет, FOR UPDATE запирать нечего:
обе вкладки вставляли ее, одна получала 200, вторая - 500 на ключе, и ее правка терялась.
Файл *_pg.py: идет и в обычном прогоне на SQLite, и в прогоне pytest -m pg на PostgreSQL."""
import asyncio

import pytest

from app import settings_store
from app.models import AppSetting


def _factory(client):
    return client._transport.app.state.session_factory  # noqa: SLF001


async def _together(client, *writes):
    ready = asyncio.Barrier(len(writes))

    async def run(write):
        async with _factory(client)() as s:
            await s.connection()  # соединение заранее: обе записи начинаются разом
            await ready.wait()
            await write(s)

    return await asyncio.gather(*(run(w) for w in writes), return_exceptions=True)


async def test_two_first_channel_writes_both_land(client):
    res = await _together(
        client,
        lambda s: settings_store.update_alert_config(s, {"flood_threshold": 3}),
        lambda s: settings_store.update_alert_config(s, {"tz": "Asia/Almaty"}),
    )
    assert res == [None, None]
    async with _factory(client)() as s:
        data = await settings_store._locked_json(s, settings_store.ALERTS_KEY)  # noqa: SLF001
        assert data == {"flood_threshold": 3, "tz": "Asia/Almaty"}


async def test_two_first_rule_writes_both_land(client):
    a, b = list(settings_store.SERVER_ALERT_KINDS)[:2]
    res = await _together(client, *(
        lambda s, k=k: settings_store.set_server_alert_rules(s, {k: {"enabled": False}}) for k in (a, b)))
    assert res == [None, None]
    async with _factory(client)() as s:
        rules = await settings_store.get_server_alert_rules(s)
    assert (rules[a]["enabled"], rules[b]["enabled"]) == (False, False)


@pytest.mark.parametrize("kept", [True, False])
async def test_locked_read_leaves_no_broken_row(client, kept):
    async with _factory(client)() as s:
        assert await settings_store._locked_json(s, settings_store.SERVER_RULES_KEY) == {}  # noqa: SLF001
        await (s.commit() if kept else s.rollback())
    async with _factory(client)() as s:
        assert (await s.get(AppSetting, settings_store.SERVER_RULES_KEY) is not None) is kept
        # пустая строка читается как "не задано"
        rules = await settings_store.get_server_alert_rules(s)
        assert all(r["enabled"] for r in rules.values())
