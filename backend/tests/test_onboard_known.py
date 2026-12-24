"""Что лежало при подключении сервера и о чем промолчали (app/onboard.py): контейнеры, юниты в цикле и
очереди попадают в известные проблемы без сообщения, снимаются сами, а новое алертит как обычно."""

from datetime import timedelta

import pytest
from sqlalchemy import select

from app import collector, tg_bot
from app.models import NotificationEvent, Server
from test_alert_mode import T0, node  # noqa: F401 - фикстура
from test_alert_unheard import n  # noqa: F401 - фикстура

pytestmark = pytest.mark.pg

ITEM = {"docker_down": "app", "docker_loop": "app", "unit_loop": "app-loop.service", "queue": "rabbitmq|//jobs"}


async def _server(n) -> Server:  # noqa: F811
    async with n.factory() as s:
        return await s.get(Server, 1)


async def _onboard(n, **fields) -> None:  # noqa: F811
    async with n.factory() as s:
        srv = await s.get(Server, 1)
        srv.first_report_at, srv.onboard_done_at = n.at, None
        srv.alert_state = {**(srv.alert_state or {}), "onboard": 1}
        for k, v in fields.items():
            setattr(srv, k, v)
        await s.commit()


async def _close(n) -> list[str]:  # noqa: F811
    async with n.factory() as s:
        srv = await s.get(Server, 1)
        srv.onboard_done_at, srv.onboard_by = n.at, "admin"
        await s.commit()
    return await n.tick()


async def _broken(n, kind: str, ticks: int = 8, restarts: int = 0) -> list[str]:  # noqa: F811
    """Сломать и подержать дольше выдержки."""
    if kind == "docker_down":
        n.docker = "exited"
    elif kind == "queue":
        n.queue = 500
    out = []
    for _ in range(ticks):
        if kind == "unit_loop":
            n.spins += 1
        elif kind == "docker_loop":
            restarts += 1
            n.extra = lambda r, ts, k=restarts: r["docker"]["containers"][0].update(restarts=k)
        out += await n.tick()
    return out


@pytest.mark.parametrize("kind", list(ITEM))
async def test_broken_while_onboarding_becomes_known_and_clears_itself(n, kind):  # noqa: F811
    """Лежало при подключении: в известных, без сообщения, с началом и пометкой. Починилось - отметка снята
    без отбоя. Сломалось снова - обычный алерт."""
    await _onboard(n)
    out = await _broken(n, kind)
    out += await _close(n)
    if kind.endswith("_loop"):
        out += await _broken(n, kind, 2, 8)
    ent = (await _server(n)).known_issues[kind]
    assert ent["onboard"] and ent["by"] == "admin" and ent["sig"] == [ITEM[kind]], ent
    assert T0.isoformat()[:10] in ent["since"] and ent["since"] < ent["at"]
    assert out == [], out
    n.docker, n.queue = "running", 0  # циклы утихают сами: счетчик больше не растет
    assert [x for x in await n.run(60) if "не разбирается" not in x] == []
    assert not (await _server(n)).known_issues
    assert not (await n.state()).get("known_inst")
    if kind == "docker_loop":
        n.extra = None
        await n.run(3)
    got = [x for x in await _broken(n, kind) if "не разбирается" not in x]
    assert len(got) == 1 and not got[0].startswith("✅"), got
    assert not (await _server(n)).known_issues


async def test_known_container_does_not_hide_a_new_one(n):  # noqa: F811
    """app известен, упал db: о нем алерт. app подняли - он уходит из отметки, а упал снова - алерт."""
    box = {"app": "exited", "db": "running", "old": "exited"}
    n.extra = lambda r, ts: r["docker"].update(containers_complete=True, containers=[
        {"name": k, "state": v, "restarts": 0, "policy": "always", "compose": {}} for k, v in box.items()])
    await _onboard(n)
    assert await n.run(24) == [] and await _close(n) == []
    assert (await _server(n)).known_issues["docker_down"]["sig"] == ["app", "old"]
    box["db"] = "exited"
    got = await n.run(24)
    assert len(got) == 1 and "контейнер db" in got[0], got
    assert (await _server(n)).known_issues["docker_down"]["sig"] == ["app", "old"]
    async with n.factory() as s:
        assert "📌 контейнер" not in (await tg_bot.status_text(s, None, n.at)).lower()  # среди них есть новый
    box["app"] = "running"
    assert await n.run(24) == []
    assert (await _server(n)).known_issues["docker_down"]["sig"] == ["old"]
    box["app"] = "exited"
    got = await n.run(24)
    assert len(got) == 1 and "контейнер app" in got[0], got
    assert (await _server(n)).known_issues["docker_down"]["sig"] == ["old"]
    del box["old"]  # контейнер удалили
    assert await n.run(24) == []
    assert not (await _server(n)).known_issues


@pytest.mark.parametrize("kind", ["docker_down", "queue"])
@pytest.mark.parametrize("how", ["dropped", "expired"])
async def test_dropped_mark_brings_the_alert(n, kind, how):  # noqa: F811
    """Отметку сняли в панели или у нее вышел срок, а беда осталась: приходит обычный алерт."""
    await _onboard(n)
    assert await _broken(n, kind) + await _close(n) + await n.run(9) == []
    async with n.factory() as s:
        srv = await s.get(Server, 1)
        known = dict(srv.known_issues)
        if how == "dropped":
            known.pop(kind)
        else:
            known[kind] = {**known[kind], "until": (n.at + timedelta(minutes=1)).isoformat()}
        srv.known_issues = known or None
        await s.commit()
    got = [x for x in await n.run(30) if "не разбирается" not in x]
    assert len(got) == 1 and not got[0].startswith("✅"), got
    assert kind not in ((await _server(n)).known_issues or {})


async def test_silent_source_keeps_the_known_mark(n):  # noqa: F811
    """Docker не отдал список: отметка не снимается и алерта нет."""
    await _onboard(n)
    assert await _broken(n, "docker_down") + await _close(n) == []
    n.extra = lambda r, ts: r["docker"].update(containers=[], containers_complete=False)
    assert await n.run(90) == []
    assert (await _server(n)).known_issues["docker_down"]["sig"] == ["app"]
    n.online = False
    assert all("на связи" in x.lower() for x in await n.run(3))
    n.online = True
    n.extra = None
    assert all("снова на связи" in x for x in await n.run(30))
    assert (await _server(n)).known_issues["docker_down"]["sig"] == ["app"]


@pytest.mark.parametrize("what,word", [("raid", "md0"), ("disk", "91%"), ("mem", "пам")])
async def test_critical_troubles_are_not_hidden_as_known(n, what, word):  # noqa: F811
    """Диск, RAID и память сервера известными не становятся: после подключения - обычный алерт."""
    await _onboard(n, mem_alert_percent=90)
    if what == "raid":
        n.raid = 1
    elif what == "disk":
        n.disk = 91
    else:
        n.extra = lambda r, ts: r.update(mem_used=int(r["mem_total"] * 0.97))
    assert await n.run(24) == []
    got = await _close(n) + await n.run(30)
    assert len(got) == 1 and word in got[0].lower(), got
    assert not (await _server(n)).known_issues


async def test_connected_servers_are_left_alone(n):  # noqa: F811
    """Сервер подключили на прежней версии, о контейнере промолчали: обновление ничего не меняет."""
    n.docker = "exited"
    await _onboard(n)
    await n.run(24)
    async with n.factory() as s:
        srv = await s.get(Server, 1)
        srv.alert_state = {**srv.alert_state, "onboard": 0}
        srv.onboard_done_at = n.at
        await s.commit()
    assert await n.run(60) == []
    assert not (await _server(n)).known_issues
    async with n.factory() as s:
        assert not list(await s.scalars(select(NotificationEvent)))
    n.docker = "running"
    assert await n.run(30) == []
    n.docker = "exited"
    assert len(await n.run(30)) == 1


async def test_known_item_and_a_new_one_in_the_problem_list(n):  # noqa: F811
    """Список "Что сломано": известная очередь и новая - разными строками, новая помечена."""
    box = {"jobs": 500, "mail": 0}
    n.extra = lambda r, ts: r["services"][0].update(
        queues=[{"name": k, "vhost": "/", "ready": v} for k, v in box.items()])
    await _onboard(n)
    await n.run(24)
    await _close(n)
    box["mail"] = 700
    await n.run(24)
    rows = [p for p in collector.server_problems(await _server(n), n.at) if p["kind"] == "queue"]
    assert [("jobs" in p["text"], "mail" in p["text"], bool(p.get("fresh"))) for p in rows] == [
        (False, True, True), (True, False, False)], rows


async def test_weekly_reminder_names_the_containers(n):  # noqa: F811
    """Раз в неделю напоминание, как у остальных известных проблем: одно и с именами."""
    await _onboard(n)
    assert await _broken(n, "docker_down") + await _close(n) == []
    async with n.factory() as s:
        srv = await s.get(Server, 1)
        old = (n.at - timedelta(days=8)).isoformat()
        srv.known_issues = {"docker_down": {**srv.known_issues["docker_down"], "at": old}}
        await s.commit()
    got = await n.run(30)
    assert len(got) == 1 and "📌" in got[0] and "app" in got[0] and "Висит 8 дн" in got[0], got
