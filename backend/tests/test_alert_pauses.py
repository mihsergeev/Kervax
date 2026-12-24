"""Стыки: общая пауза, подключение, снуз сервера, обслуживание, массовое молчание, правка сообщения группы."""
from datetime import timedelta

import pytest
from sqlalchemy import select

from app import alert_delivery, alerts, collector, settings_store, site_group
from app.models import MaintenanceWindow, NotificationDelivery, Server, TgAlert
from test_alert_mode import T0, node  # noqa: F401
from test_alert_streams import _own, n  # noqa: F401
from test_site_queue_admission import NOW, REAL_DRAIN, SETTINGS, fail, panel, values  # noqa: F401


async def _pause(n, on):  # noqa: F811
    async with n.factory() as s:
        await settings_store.set_muted(s, on)
        await s.commit()


@pytest.mark.parametrize("what", ["container", "queue", "unit", "unit_loop"])
async def test_broken_during_global_pause_is_announced_after_it(n, what):  # noqa: F811
    """"Не слать" включили на час, за это время сломалось и осталось сломанным."""
    await n.run(3)
    await _pause(n, True)

    def broken():
        if what == "container":
            n.docker = "exited"
        elif what == "queue":
            n.queue = 500
        elif what == "unit":
            n.unit = True

    broken()
    out = []
    for _ in range(12):
        n.spins += what == "unit_loop"
        out += await n.tick()
    assert out == []
    await _pause(n, False)
    for _ in range(8):
        n.spins += what == "unit_loop"
        out += await n.tick()
    assert len(_own(out)) == 1, (what, out, {k: v for k, v in (await n.state()).items() if k in ("docker", "queues", "unit_loops", "units")})


async def test_no_recovery_for_what_onboarding_kept_silent(n):  # noqa: F811
    async with n.factory() as s:
        srv = await s.get(Server, 1)
        srv.first_report_at, srv.onboard_done_at, srv.alert_state = T0, None, {"onboard": 1}
        await s.commit()
    await n.run(6)
    n.docker, n.queue = "exited", 500
    assert await n.run(30) == []
    async with n.factory() as s:
        (await s.get(Server, 1)).onboard_done_at = n.at
        await s.commit()
    assert await n.run(15) == []
    n.docker, n.queue = "running", 0
    got = await n.run(30)
    assert got == [], got


@pytest.mark.parametrize("what", ["container", "second_disk", "host_oom"])
async def test_held_server_snooze_lets_new_trouble_through(n, what):  # noqa: F811
    """Снуз сервера на сутки кончился, старая мелочь (диск 90%) осталась: панель держит снуз дальше "пока
    не станет хуже". Новое должно его снять."""
    n.disk = 90
    n.raid = 1
    await n.run(60)
    until = n.at + timedelta(hours=24)
    n.at = n.at + timedelta(minutes=3)
    await n.tick(snooze_until=until)
    n.at = until - timedelta(minutes=30)
    out = await n.run(60)
    async with n.factory() as s:
        assert (await s.get(Server, 1)).snooze_until is not None
    assert "" in ((await n.state()).get("mute_over") or {}), (await n.state()).get("mute_live")
    assert out == []
    if what == "container":
        n.docker = "exited"
    elif what == "second_disk":
        n.disks = [{"dev": "sde", "serial": "E1", "ok": False, "err": "dead"}]
    else:
        n.kill("global")
    got = await n.run(60)
    assert got, "молчит"


@pytest.mark.parametrize("what", ["container", "queue"])
async def test_maintenance_check_names_what_did_not_come_back(n, what):  # noqa: F811
    async with n.factory() as s:
        srv = await s.get(Server, 1)
        srv.alert_sustain_seconds = 900
        s.add(MaintenanceWindow(title="Плановое", server_ids=[1], check_ids=[], verify=True,
                                starts_at=T0 + timedelta(minutes=5), ends_at=T0 + timedelta(minutes=35)))
        await s.commit()
    await n.run(6)
    if what == "container":
        n.docker = "exited"
    else:
        n.queue = 5000
    await n.run(35)
    start = len(n.sent)
    await collector.maintenance_tick(n.factory, n.cfg, n.at)
    got = n.sent[start:]
    assert len(got) == 1 and "web-a" in got[0], got


async def _more(n, count, **fields):  # noqa: F811
    async with n.factory() as s:
        for i in range(count):
            s.add(Server(name=f"old-{i}", token_hash=f"t{i}{sorted(fields)}", enabled=True, backup_not_required=True,
                         last_seen=T0 - timedelta(days=i * 7), offline_after_seconds=120, created_at=T0 - timedelta(days=10),
                         cpu_alert_percent=0, mem_alert_percent=0, last_report={}, **fields))
        await s.commit()


@pytest.mark.parametrize("why", ["muted", "maintenance"])
async def test_known_silent_servers_do_not_hide_an_outage(n, why):  # noqa: F811
    """Пять старых серверов давно выключены и заглушены (или на обслуживании), рабочий упал: о нем скажут."""
    await n.run(3)
    await _more(n, 5, **({"alert_mutes": ["offline"]} if why == "muted" else {}))
    async with n.factory() as s:
        if why == "maintenance":
            s.add(MaintenanceWindow(title="Переезд", server_ids=[2, 3, 4, 5, 6], check_ids=[], verify=False,
                                    starts_at=T0, ends_at=T0 + timedelta(hours=9)))
        await s.commit()
    quiet = await n.run(30)
    n.online = False
    got = await n.run(30)
    assert any("web-a" in x for x in got), (quiet, got)
    assert quiet == [], quiet


@pytest.mark.parametrize("answer", ["message to edit not found", "message can't be edited"])
async def test_second_site_when_the_group_message_is_gone(panel, monkeypatch, answer):  # noqa: F811
    """Первое сообщение группы удалили из чата: сбой второго сайта должен прийти новым сообщением."""
    factory, ids = panel
    calls, alive = [], []

    class Response:
        def __init__(self, code, body):
            self.status_code, self.body, self.text, self.headers = code, body, str(body), {}

        def json(self):
            return self.body

        def raise_for_status(self):
            if self.status_code >= 400:
                raise RuntimeError(self.status_code)

    class HTTP:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def post(self, url, json=None):
            method = url.rsplit("/", 1)[-1]
            calls.append((method, json))
            if method == "editMessageText" and json["message_id"] not in alive:
                return Response(400, {"ok": False, "error_code": 400, "description": "Bad Request: " + answer})
            return Response(200, {"ok": True, "result": {"message_id": 90 + len(calls)}})

    monkeypatch.setattr(alerts.httpx, "AsyncClient", HTTP)
    monkeypatch.setattr(alert_delivery, "drain", REAL_DRAIN)
    async with factory() as s:
        await settings_store.set_alert_config(s, "fixture-token", "100", "", tg_buttons=True)
        await s.commit()
    await collector._send_alerts(factory, SETTINGS, await fail(factory, ids[:1]), NOW)
    other = {"chat": "200", "id": 5}  # копия в другом чате жива, ее не забываем
    async with factory() as s:
        groups = await site_group.load(s)
        group = next(iter(groups.values()))
        old = list(group["msgs"])
        group["msgs"].append(other)
        await site_group.save(s, groups)
        await s.commit()
    assert len(old) == 1
    at = NOW + timedelta(hours=5)
    await collector._send_alerts(factory, SETTINGS, await fail(factory, ids[1:2], at), at)
    for h in range(1, 4):
        await alert_delivery.drain(factory, await _cfg(factory), at + timedelta(hours=h))
    sent = [j["text"] for m, j in calls if m == "sendMessage"]
    assert any("site-1" in x for x in sent), ([m for m, _ in calls], [r.status for r in await values(factory, NotificationDelivery)])
    assert len(sent) == 2, sent
    async with factory() as s:
        msgs = next(iter((await site_group.load(s)).values()))["msgs"]
        buttons = [r for row in await s.scalars(select(TgAlert)) for r in row.messages or []]
    assert other in msgs and old[0] not in msgs and len(msgs) == 2, msgs
    # кнопки нового сообщения известны боту, о третьем сайте правится уже оно
    fresh = next(m for m in msgs if m != other)
    assert [str(r["id"]) for r in buttons].count(str(fresh["id"])) == 1, buttons
    alive.append(fresh["id"])
    late = at + timedelta(hours=4)
    await collector._send_alerts(factory, SETTINGS, await fail(factory, ids[2:3], late), late)
    await alert_delivery.drain(factory, await _cfg(factory), late)
    assert calls[-1][0] == "editMessageText" and calls[-1][1]["message_id"] == fresh["id"], calls[-1]
    assert "site-2" in calls[-1][1]["text"]


async def _cfg(factory):
    async with factory() as s:
        return await settings_store.get_alert_config(s, SETTINGS)


async def test_several_containers_after_a_pause(n):  # noqa: F811
    """За паузу легли три контейнера: после нее о каждом скажут один раз."""
    await n.run(3)
    await _pause(n, True)
    n.extra = lambda r, ts: r["docker"].update(containers=[
        {"name": x, "state": "exited", "restarts": 0, "policy": "always"} for x in ("app", "db", "web")])
    assert await n.run(30) == []
    await _pause(n, False)
    got = "\n".join(await n.run(15))
    assert all(got.count(f"контейнер {x}<") == 1 for x in ("app", "db", "web")), got
    assert await n.run(120) == []


async def _hold(n):  # noqa: F811
    until = n.at + timedelta(hours=24, minutes=3)
    n.at += timedelta(minutes=3)
    await n.tick(snooze_until=until)
    n.at = until - timedelta(minutes=30)
    out = await n.run(60)
    assert "" in ((await n.state()).get("mute_over") or {})
    return out


async def test_released_hold_tells_what_nobody_heard(n):  # noqa: F811
    """Диск 90% объявлен, под снузом сервера легли контейнер и юнит. Кончилось место - снуз снят: скажут о
    диске, контейнере и юните по разу, о них никто не слышал. Поднялся и упал снова - уже новая беда."""
    n.disk = 90
    assert len(await n.run(30)) == 1
    until = n.at + timedelta(hours=24, minutes=3)
    await n.tick(snooze_until=until)
    n.unit, n.docker = True, "exited"
    n.at = until - timedelta(minutes=60)
    assert await n.run(120) == []
    assert "" in ((await n.state()).get("mute_over") or {})
    n.disk = 97
    got = await n.run(120)
    assert len(got) == 3 and all(sum(w in x for x in got) == 1 for w in ("97%", "app-worker", "контейнер app")), got
    n.docker = "running"
    got = await n.run(60)
    assert len(got) == 1 and got[0].startswith("✅"), got
    n.docker = "exited"
    got = await n.run(60)
    assert len(got) == 1 and "app" in got[0], got


async def test_hold_started_by_the_previous_version(n):  # noqa: F811
    """В записи удержания прежней версии нет состава: он берется сейчас, снуз не снимается."""
    await n.run(3)
    n.unit, n.docker = True, "exited"
    await n.run(30)
    assert await _hold(n) == []
    async with n.factory() as s:
        srv = await s.get(Server, 1)
        over = dict(srv.alert_state["mute_over"])
        over[""] = {k: v for k, v in over[""].items() if k in ("at", "ext", "kinds", "unk")}
        srv.alert_state = {**srv.alert_state, "mute_over": over}
        await s.commit()
    assert await n.run(60) == []
    assert "" in (await n.state())["mute_over"]


@pytest.mark.parametrize("what", ["unit_loop", "queue"])
async def test_hold_released_by_a_loop_or_a_queue(n, what):  # noqa: F811
    n.disk = 90
    await n.run(30)
    assert await _hold(n) == []
    out = []
    for _ in range(12):
        n.spins += what == "unit_loop"
        n.queue = 500 if what == "queue" else 0
        out += await n.tick()
    assert out and not any("90%" in x for x in out), out


async def test_reports_of_all_servers_lost_and_back(n):  # noqa: F811
    """Прием отчетов лежал два часа: одно сообщение и один отбой, без "недоступен" по каждому."""
    await n.run(3)
    async with n.factory() as s:
        for i in range(6):
            s.add(Server(name=f"node-{i}", token_hash=f"g{i}", enabled=True, backup_not_required=True, last_seen=n.at,
                         offline_after_seconds=120, created_at=T0 - timedelta(days=10), cpu_alert_percent=0,
                         mem_alert_percent=0, last_report={}))
        await s.commit()
    n.online = False
    got = await n.run(120)
    assert len(got) == 1 and "не получает отчеты" in got[0], got
    n.online = True
    n.at += timedelta(minutes=3)
    async with n.factory() as s:
        for i in range(2, 8):
            (await s.get(Server, i)).last_seen = n.at + timedelta(minutes=3)
        await s.commit()
    got = await n.tick()
    assert len(got) == 1 and got[0].startswith("✅"), got
