"""Бот: повтор алерта группы мониторов, /status про контейнеры, юниты в цикле и очереди."""
from datetime import timedelta

import pytest

from app import collector, tg_bot
from app.models import Check, TgAlert
from test_alert_mode import node  # noqa: F401
from test_alert_streams import n  # noqa: F401
from test_tg_buttons import NOW, _esc_setup, _factory, tg  # noqa: F401


@pytest.mark.parametrize("first", ["up", "disabled", "muted", "snoozed"])
async def test_group_of_sites_is_repeated_until_all_are_back(client, tg, first):  # noqa: F811
    """Алерт "3 монитора не отвечают": первый поднялся (или заглушен), остальные лежат, никто не взял."""
    f = _factory(client)
    await _esc_setup(f, kinds=["down"])
    async with f() as s:
        rows = [Check(name=f"site-{i}", type="http", target=f"https://site-{i}.example.com", enabled=True,
                      last_status="down") for i in range(3)]
        if first == "up":
            rows[0].last_status = "up"
        elif first == "disabled":
            rows[0].enabled = False
        elif first == "muted":
            rows[0].alert_mutes = ["down"]
        else:
            rows[0].snooze_until = NOW + timedelta(hours=5)
        s.add_all(rows)
        await s.commit()
        row = TgAlert(ref="chk:" + ",".join(str(c.id) for c in rows), kind="down", target="site-0", section="sites",
                      text="3 монитора не отвечают", messages=[{"chat": "-100", "id": 7}],
                      ts=NOW - timedelta(minutes=20))
        s.add(row)
        await s.commit()
        aid = row.id
    sent = await tg_bot.escalate(f, collector.get_settings(), NOW)
    async with f() as s:
        row = await s.get(TgAlert, aid)
    assert (sent, row.resolved_at, row.esc_level) == (1, None, 1)


@pytest.mark.parametrize("what", ["container", "queue", "unit_loop"])
async def test_status_names_everything_that_was_alerted(n, what):  # noqa: F811
    await n.run(3)
    if what == "container":
        n.docker = "exited"
    elif what == "queue":
        n.queue = 500
    got = []
    for _ in range(8):
        n.spins += what == "unit_loop"
        got += await n.tick()
    assert got, "алерта не было"
    async with n.factory() as s:
        text = await tg_bot.status_text(s, None, n.at)
    assert "web-a" in text, (got, text)
    key = {"container": "docker_down:app", "queue": "qstuck:rabbitmq|//jobs", "unit_loop": "unit:app-loop.service"}[what]
    n.spins += what == "unit_loop"
    await n.tick(alert_mutes=[key])
    async with n.factory() as s:
        text = await tg_bot.status_text(s, None, n.at)
    assert "web-a" not in text or "🔕" in text, text
    n.docker, n.queue = "running", 0
    await n.run(60)
    async with n.factory() as s:
        assert "Все в порядке" in await tg_bot.status_text(s, None, n.at)


@pytest.mark.parametrize("states, want", [(["up", "up"], None), (["muted", "muted"], False), (["up", "muted"], None),
                                          (["muted", "down"], True)])
async def test_when_the_group_is_not_repeated(client, tg, states, want):  # noqa: F811
    f = _factory(client)
    async with f() as s:
        rows = [Check(name=f"site-{i}", type="http", target=f"https://site-{i}.example.com", enabled=True,
                      last_status="up" if x == "up" else "down", alert_mutes=["down"] if x == "muted" else [])
                for i, x in enumerate(states)]
        s.add_all(rows)
        await s.commit()
        row = TgAlert(ref="chk:" + ",".join(str(c.id) for c in rows), kind="down", target="site-0", section="sites",
                      text="", messages=[], ts=NOW)
        assert await tg_bot._still_wanted(s, row, NOW) is want
