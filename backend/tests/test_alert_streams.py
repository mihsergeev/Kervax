"""Лента уведомлений после тихого закрытия: следующая такая же беда - новая, а не повтор."""
from datetime import timedelta

import pytest
from sqlalchemy import select

from app import alert_category, alerts, collector, settings_store
from app.models import AlertEvent, MaintenanceWindow, NotificationStream, Server
from test_alert_mode import Node, T0, node  # noqa: F401


class Rep(Node):
    extra = None

    def report(self):
        r = super().report()
        if self.extra:
            self.extra(r, int(self.at.timestamp()))
        return r


@pytest.fixture
def n(node):  # noqa: F811
    node.__class__ = Rep
    return node


async def test_control_unit_falls_again_after_recovery(n):
    await n.run(3)
    n.unit = True
    assert len(await n.run(30)) == 1
    n.unit = False
    assert len(await n.run(120)) == 1
    await n.run(60 * 4)
    n.unit = True
    assert len(await n.run(30)) == 1


async def test_unit_falls_again_after_its_mute(n):
    """упал -> алерт -> заглушили юнит -> починили -> сняли заглушку -> упал снова."""
    await n.run(3)
    n.unit = True
    assert len(await n.run(30)) == 1
    assert await n.run(30, alert_mutes=["unit:app-worker.service"]) == []
    assert not (await n.state()).get("units")
    n.unit = False
    assert await n.run(60 * 4) == []
    assert await n.run(60, alert_mutes=[]) == []
    n.unit = True
    got = await n.run(60)
    assert len(got) == 1, (got, {k: v for k, v in (await n.state()).items() if k.startswith("units")})


async def test_unit_still_down_when_its_mute_ends(n):
    await n.run(3)
    n.unit = True
    assert len(await n.run(30)) == 1
    until = (n.at + timedelta(hours=2)).isoformat()
    assert await n.run(60, alert_snoozes={"unit:app-worker.service": until}) == []
    got = await n.run(180)
    assert len(got) == 1, got


def _ro(state):
    def put(r, ts):
        for d in r["disks"]:
            d["ro"] = ""
        if state["v"] is not None:
            r["disks"].append({"mount": "/data", "used": 40, "total": 100, "ro": state["v"], "dev": "sdb1", "fs": "ext4"})
    return put


@pytest.mark.parametrize("mode", ["prod", "critical"])
async def test_readonly_again_after_unmount(n, mode):
    """/data закрылся на запись -> алерт -> отмонтировали на ночь -> вернули -> закрылся снова."""
    ro = {"v": ""}
    n.extra = _ro(ro)
    await n.run(6, alert_mode=mode)
    ro["v"] = "err"
    assert len(await n.run(6)) == 1
    ro["v"] = None
    assert await n.run(60 * 7) == []
    assert not (await n.state()).get("fs_readonly")
    ro["v"] = ""
    assert await n.run(60) == []
    ro["v"] = "err"
    got = await n.run(30)
    assert len(got) == 1, (got, (await n.state()).get("fs_readonly"))


async def test_readonly_again_after_mute(n):
    ro = {"v": ""}
    n.extra = _ro(ro)
    await n.run(6)
    ro["v"] = "err"
    assert len(await n.run(6)) == 1
    assert await n.run(30, alert_mutes=["rofs:/data"]) == []
    ro["v"] = ""
    assert await n.run(60) == []
    assert await n.run(60, alert_mutes=[]) == []
    ro["v"] = "err"
    got = await n.run(30)
    assert len(got) == 1, (got, (await n.state()).get("fs_readonly"))


def _bsrv(box):
    def put(r, ts):
        repos = [{"name": x, "valid": True, "last_activity": ts - 3600, "snapshots": 5, "locked": x in box["lock"],
                  "lock_ts": ts - 3 * 86400 if x in box["lock"] else 0} for x in ("a", "b", "c")]
        r["backup_server"] = {"present": True, "repos": repos}
        r["extras"]["backup-server"] = {"v": 1, "ts": ts, "helper": "0.43", "repos": {
            x: {"check_ts": ts - 3600, "check_ok": 0 if x in box["check"] else 1} for x in ("a", "b", "c")}}
    return put


@pytest.mark.parametrize("what", ["lock", "check"])
async def test_repo_breaks_again_while_another_is_broken(n, what):
    box = {"lock": set(), "check": set()}
    n.extra = _bsrv(box)
    await n.run(6)
    box[what] = {"a", "b"}
    got = await n.run(6)
    assert len(got) == 1, got
    box[what] = {"a"}
    assert await n.run(60) == []
    box[what] = {"a", "b"}
    assert await n.run(60) == []  # о b уже говорили, отбоя не было
    got = await n.run(60 * 5)
    assert len(got) == 1, (got, await n.state())


async def test_skipped_cleanup_is_not_a_working_one(n):
    """Пустая политика хранения: прогон "успешен", о пропуске говорит только блок helper'а, а он пропал.
    Отбой - когда чистка и правда заработала."""
    box = {"ext": True, "err": "SAFETY: every keep-* is 0 -> forget/prune SKIPPED"}

    def put(r, ts):
        r["backup_server"] = {"present": True, "repos": [{
            "name": "a", "valid": True, "last_activity": ts - 3600, "snapshots": 5, "rotation_ts": ts - ts % 86400,
            "rotation_ok": 1, "rotation_removed": 0}]}
        r["setup_versions"] = {"backupserver-setup": "0.63"}
        if box["ext"]:
            r["extras"]["backup-server"] = {"v": 1, "ts": ts, "helper": "0.63",
                                            "repos": {"a": {"cleaner": "script", "prune_err": box["err"]}}}
    n.extra = put
    assert len(await n.run(30)) == 1
    box["ext"] = False
    n.at += timedelta(hours=20)
    assert await n.run(60) == []
    box.update(ext=True, err="")
    out = await n.run(60)
    assert len(out) == 1 and out[0].startswith("✅"), out


@pytest.mark.parametrize("how", ["false", "absent"])
@pytest.mark.parametrize("back", ["same", "mended"])
async def test_backup_server_role_removed_and_returned(n, how, back):
    """Роль бэкап-сервера сняли при открытых алертах: они закрываются без отбоя, строкой в истории. Вернули -
    судим заново: что сломано, о том говорим, что цело, о том молчим."""
    box, on = {"lock": {"a"}, "check": {"b"}}, {"role": True}
    put = _bsrv(box)

    def report(r, ts):
        put(r, ts)
        if not on["role"]:
            r["extras"].pop("backup-server")
            r["backup_server"] = {"present": False}
            if how == "absent":
                del r["backup_server"]
    n.extra = report
    assert len(await n.run(30)) == 2
    on["role"] = False
    assert await n.run(30) == []
    assert (await n.state())["backup_locks"]["repos"] == ["a"]  # пересоздают контейнер: алерт ждет
    assert await n.run(60) == []
    st = await n.state()
    assert not any(st.get(k) for k in ("backup_locks", "backup_checks", "bsrv_gone_at")), st
    async with n.factory() as s:
        text = [e.text for e in await s.scalars(select(AlertEvent)) if "без отбоя" in e.text]
    assert len(text) == 2 and all("больше не бэкап-сервер" in x for x in text), text
    on["role"] = True
    if back == "mended":
        box["lock"] = box["check"] = set()
    got = await n.run(60)
    assert len(got) == (0 if back == "mended" else 2) and not any(x.startswith("✅") for x in got), got


async def test_backup_server_away_for_a_minute_keeps_its_alert(n):
    """rest-server пересоздали: алерт тот же, повтора нет, починили - отбой."""
    box, on = {"lock": {"a"}, "check": set()}, {"role": True}
    put = _bsrv(box)
    n.extra = lambda r, ts: put(r, ts) if on["role"] else r.update(backup_server={"present": False})
    assert len(await n.run(30)) == 1
    for _ in range(3):  # пропадает раз за разом, но каждый раз ненадолго
        on["role"] = False
        assert await n.run(40) == []
        on["role"] = True
        assert await n.run(10) == []
    assert not (await n.state()).get("bsrv_gone_at")
    box["lock"] = set()
    got = await n.run(30)
    assert len(got) == 1 and got[0].startswith("✅"), got


@pytest.mark.parametrize("how", ["archive", "mute"])
async def test_repo_breaks_after_archive_and_back(n, how):
    stale = {"on": False}

    def put(r, ts):
        r["backup_server"] = {"present": True, "repos": [
            {"name": x, "valid": not (stale["on"] and x == "a"), "last_activity": ts - 3600, "snapshots": 5} for x in ("a", "b")]}
        r["extras"]["backup-server"] = {"v": 1, "ts": ts, "helper": "0.43", "repos": {}}
    n.extra = put

    async def said(minutes, **kw):
        return [x for x in await n.run(minutes, **kw) if "без агента" not in x]

    await said(6)
    stale["on"] = True
    assert len(await said(6)) == 1
    on, off = (({"backup_repo_archive": {"a": {}}}, {"backup_repo_archive": None}) if how == "archive"
               else ({"backup_repo_mutes": ["a"]}, {"backup_repo_mutes": []}))
    assert await said(30, **on) == []
    stale["on"] = False
    assert await said(60, **off) == []
    stale["on"] = True
    got = await said(60)
    assert len(got) == 1, (got, (await n.state()).get("backup_repos"))


async def test_disk_replaced_while_another_problem_remains(n):
    """Умирал sda (RAID собран), вид заглушили. Под заглушкой начал сыпаться sdb, а sda заменили: заглушка
    снята, о sdb приходит новый алерт, и один."""
    bad = {"dev": "sda", "serial": "A1", "ok": True, "health": "FAILED"}
    grow = {"dev": "sdb", "serial": "B1", "ok": True, "health": "PASSED", "grow": {"realloc": 3, "pending": 3}}
    await n.run(3)
    n.disks = [bad, {**grow, "grow": {}}]
    got = await n.run(9)
    assert len(got) == 1, got
    assert await n.run(30, alert_mutes=["disk_health"]) == []
    n.disks = [bad, grow]
    assert await n.run(30) == []
    n.disks = [{"dev": "sda", "serial": "A2", "ok": True, "health": "PASSED"}, grow]
    got = await n.run(30)
    assert len([x for x in got if "sdb" in x]) == 1, got
    assert await n.run(120) == []


async def test_container_falls_again_during_its_mute(n):
    """Контейнер упал -> алерт -> заглушили на день -> починили -> к концу дня упал снова: новая беда."""
    await n.run(3)
    n.docker = "exited"
    assert len(await n.run(9)) == 1
    until = (n.at + timedelta(hours=5)).isoformat()
    assert await n.run(60, alert_snoozes={"docker_down:app": until}) == []
    n.docker = "running"
    assert await n.run(60) == []
    n.docker = "exited"
    assert await n.run(60 * 2) == []
    got = await n.run(60 * 3)
    assert len(got) == 1 and "✅" not in got[0], (got, (await n.state()).get("docker"))


async def test_container_recovery_is_not_days_late(n):
    """Починили под заглушкой, заглушку сняли через двое суток: "снова работает" сейчас - неправда."""
    await n.run(3)
    n.docker = "exited"
    assert len(await n.run(9)) == 1
    await n.run(30, alert_mutes=["docker_down:app"])
    n.docker = "running"
    assert await n.run(60) == []
    got = await n.run(30, alert_mutes=[])
    assert got == [], got


@pytest.mark.parametrize("how", ["kind", "rule"])
async def test_queue_recovery_is_not_days_late(n, how):
    await n.run(3)
    n.queue = 500
    assert len(_own(await n.run(15))) == 1
    await _quiet(n, how, True, "queue")
    n.queue = 0
    assert _own(await n.run(30)) == []
    await _quiet(n, how, False, "queue")
    assert _own(await n.run(30)) == []


async def test_last_container_removed(n):
    """Единственный контейнер упал и его удалили: список пуст, алерт открыт навсегда."""
    await n.run(3)
    n.docker = "exited"
    assert len(await n.run(9)) == 1
    n.extra = lambda r, ts: r["docker"].update(containers=[], containers_complete=True)
    assert await n.run(90) == []
    assert not ((await n.state()).get("docker") or {}).get("app", {}).get("alerted_down")


# --- беда -> способ помолчать -> та же беда ---

def _own(out):
    """Рост очереди дает второй алерт своего вида (queue_stuck): здесь он не при чем."""
    return [x for x in out if "не разбирается" not in x]


async def _srv(n, **kw):
    async with n.factory() as s:
        srv = await s.get(Server, 1)
        for k, v in kw.items():
            setattr(srv, k, v)
        await s.commit()


async def _rule(n, kind, on):
    async with n.factory() as s:
        rules = await settings_store.get_server_alert_rules(s)
        rules[kind] = {**rules[kind], "enabled": on}
        await settings_store.set_server_alert_rules(s, rules)
        await s.commit()


async def _quiet(n, how, on, kind):
    if how == "services":
        async with n.factory() as s:
            srv = await s.get(Server, 1)
            alert_category.turn_on(srv, n.at, "ivan", 24) if on else alert_category.turn_off(srv)
            await s.commit()
    elif how == "kind":
        await _srv(n, alert_mutes=[kind] if on else [])
    elif how == "mode":
        await _srv(n, alert_mode="critical" if on else "prod")
    elif how == "server":
        await _srv(n, snooze_until=n.at + timedelta(hours=5) if on else None)
    elif how == "rule":
        await _rule(n, kind, not on)
    elif how == "maint":
        async with n.factory() as s:
            if on:
                s.add(MaintenanceWindow(title="Окно", server_ids=[1], check_ids=[], verify=False,
                                        starts_at=n.at, ends_at=n.at + timedelta(hours=5)))
            else:
                w = await s.get(MaintenanceWindow, 1)
                w.ends_at = n.at
            await s.commit()


CASES = [(w, h) for w in ("units", "docker_down", "disk", "queue") for h in ("services", "kind", "mode", "server", "rule", "maint")
         if not (w == "disk" and h in ("services", "mode"))]


@pytest.mark.parametrize("what,how", CASES)
async def test_new_trouble_after_a_quiet_time(n, what, how):
    """Беда -> алерт -> замолчали (how) -> починили под заглушкой -> заглушка снята -> сломалось снова."""
    def put(bad):
        if what == "units":
            n.unit = bad
        elif what == "docker_down":
            n.docker = "exited" if bad else "running"
        elif what == "disk":
            n.disk = 91 if bad else 40
        else:
            n.queue = 500 if bad else 0

    await n.run(3)
    put(True)
    got = await n.run(30)
    assert len(got) == 1, got
    await _quiet(n, how, True, what)
    during = await n.run(30)
    put(False)
    during += await n.run(120)
    await _quiet(n, how, False, what)
    after = await n.run(60)
    put(True)
    again = await n.run(30)
    fires = [x for x in _own(again) if not x.startswith("✅")]
    assert len(fires) == 1, {"во время": during, "после": after, "снова": again}


@pytest.mark.parametrize("how", ["services", "kind", "server", "maint"])  # режим: старое не придет, так задумано
@pytest.mark.parametrize("what", ["units", "docker_down", "queue"])
async def test_still_broken_when_the_quiet_time_ends(n, what, how):
    """Сломалось под заглушкой и лежит, когда ее сняли: алерт обязан прийти."""
    await n.run(3)
    await _quiet(n, how, True, what)
    await n.run(6)
    if what == "units":
        n.unit = True
    elif what == "docker_down":
        n.docker = "exited"
    else:
        n.queue = 500
    assert _own(await n.run(60)) == []
    await _quiet(n, how, False, what)
    got = _own(await n.run(60))
    assert len(got) == 1, got


async def test_critical_disk_under_services_mute_and_restart(n, monkeypatch):
    """Режим "только аварии" + заглушка сервисных + диск до критического + рестарт панели: один алерт, один отбой."""
    await n.run(3, alert_mode="critical")
    await _quiet(n, "services", True, "")
    n.disk = 91
    assert await n.run(30) == []
    n.disk = 97
    got = await n.run(9)
    assert len(got) == 1, got
    monkeypatch.setattr(collector, "_PANEL_STARTED", n.at)
    assert await n.run(60) == []
    n.disk = 40
    monkeypatch.setattr(collector, "_PANEL_STARTED", n.at)
    got = await n.run(120)
    assert len(got) == 1 and got[0].startswith("✅"), got


async def test_outage_over_a_panel_restart(n, monkeypatch):
    await n.run(6)
    n.online = False
    await n.tick()
    monkeypatch.setattr(collector, "_PANEL_STARTED", n.at)
    got = await n.run(45)
    assert len(got) == 1, got
    n.online = True
    monkeypatch.setattr(collector, "_PANEL_STARTED", n.at)
    got = await n.run(45)
    assert len(got) == 1 and got[0].startswith("✅"), got


async def test_threshold_switched_off_while_alert_is_open(n):
    await n.run(3)
    n.queue = 500
    assert len(await n.run(15)) == 1
    await _srv(n, queue_alert_depth=0)
    n.queue = 0
    await n.run(60)
    st = (await n.state()).get("queues") or {}
    assert not any(v for v in st.values()), st


# --- беда длится, ничего не менялось: второго сообщения нет ---

def _break(n, what, on=True):
    if what == "units":
        n.unit = on
    elif what == "container":
        n.docker = "exited" if on else "running"
    elif what == "queue":
        n.queue = 500 if on else 0
    elif what == "fs_readonly":
        n.extra = _ro({"v": "err" if on else ""})
    elif what in ("lock", "check"):
        n.extra = _bsrv({"lock": set(), "check": set(), what: {"a", "b"} if on else set()})
    elif what == "backup_repo":
        n.extra = lambda r, ts: r.update(backup_server={"present": True, "repos": [
            {"name": x, "valid": not on, "last_activity": ts - 3600, "snapshots": 5} for x in ("a", "b")]})


ALL = ["units", "container", "unit_loop", "queue", "fs_readonly", "lock", "check", "backup_repo"]


async def _go(n, what, ticks, **kw):
    out = []
    for _ in range(ticks):
        n.spins += what == "unit_loop"
        out += await n.tick(**kw)
        kw = {}
    return [x for x in _own(out) if "без агента" not in x]


@pytest.mark.parametrize("what", ALL)
async def test_nothing_changed_nothing_is_repeated(n, what):
    """Беда висит сутки, панель дважды перезапускали, тик повторяли с тем же временем: сообщение одно."""
    await n.run(6)
    _break(n, what)
    assert len(await _go(n, what, 8)) == 1
    for _ in range(3):
        assert await _go(n, what, 1) == []
        start = len(n.sent)
        await collector.evaluate_servers(n.factory, n.cfg, n.at)
        await collector.evaluate_servers(n.factory, n.cfg, n.at)
        assert n.sent[start:] == []
    assert await _go(n, what, 60) == []


@pytest.mark.parametrize("what", ALL)
@pytest.mark.parametrize("again", [False, True])
async def test_restart_between_queue_and_state(n, monkeypatch, what, again):
    """Панель упала, когда сообщение уже в очереди, а состояние тика не записано. again - беда не первая:
    прежнюю закрыли молча, и лента вида осталась открытой."""
    await n.run(6)
    if again:
        _break(n, what)
        assert len(await _go(n, what, 8)) == 1
        kind = {"container": "docker_down", "lock": "backup_lock", "check": "backup_check"}.get(what, what)
        _break(n, what, False)
        await _go(n, "", 20, alert_mutes=[kind])
        await _go(n, "", 20, alert_mutes=[])
    _break(n, what)
    real, left = alerts.dispatch, [1]

    async def crash(cfg, can_send, messages, *a, **kw):
        ok = await real(cfg, can_send, messages, *a, **kw)
        if messages and left and not messages[0].recovery and "без агента" not in messages[0]:
            left.clear()
            raise RuntimeError("панель остановили")
        return ok

    monkeypatch.setattr(alerts, "dispatch", crash)
    out = []
    for _ in range(12):
        try:
            out += await _go(n, what, 1)
        except RuntimeError:
            pass
    assert not left
    assert len([x for x in _own(n.sent) if "без агента" not in x and not x.startswith("✅")]) == 1 + again, n.sent


async def test_streams_left_open_by_the_previous_version(n):
    """Прежняя версия закрывала алерт молча, а ленту оставляла открытой. После обновления тихо, а новая
    беда приходит, и один раз."""
    await n.run(6)
    n.unit, n.docker, n.queue = True, "exited", 500
    assert len(_own(await n.run(30))) == 3
    n.unit, n.docker, n.queue = False, "running", 0
    async with n.factory() as s:
        st = dict((await s.get(Server, 1)).alert_state)
        for k in [k for k in st if k.startswith("units")]:
            st.pop(k)
        st["docker"] = {}
        st["queues"] = {}
        (await s.get(Server, 1)).alert_state = st
        await s.commit()
        assert {x.phase for x in await s.scalars(select(NotificationStream))} == {"fire"}
    # лента контейнера и очереди помнит объявленное: отбой о них еще не сказан, он и приходит
    got = _own(await n.run(60))
    assert len(got) == 2 and all(x.startswith("✅") for x in got), got
    n.unit, n.docker, n.queue = True, "exited", 500
    got = _own(await n.run(60))
    assert len(got) == 3 and not any(x.startswith("✅") for x in got), got


async def test_removed_container_closes_without_a_message(n):
    """Упавший контейнер удалили: через час алерт закрыт строкой в истории. Вернулся с тем же именем и
    упал - новая беда; пересоздан за минуту - обычный отбой."""
    await n.run(3)
    n.docker = "exited"
    assert len(await n.run(9)) == 1
    gone = lambda r, ts: r["docker"].update(containers=[], containers_complete=True)  # noqa: E731
    n.extra = gone
    assert await n.run(9) == []
    n.extra, n.docker = None, "running"
    got = await n.run(9)
    assert len(got) == 1 and got[0].startswith("✅"), got
    n.docker = "exited"
    assert len(await n.run(9)) == 1
    n.extra = gone
    assert await n.run(90) == []
    async with n.factory() as s:
        text = [e.text for e in await s.scalars(select(AlertEvent)) if "без отбоя" in e.text]
    assert len(text) == 1 and "контейнера больше нет" in text[0], text
    n.extra = None
    assert len(await n.run(9)) == 1


async def test_unread_docker_does_not_close_the_alert(n):
    """Список контейнеров не прочитан: пустота - не "удалили"."""
    await n.run(3)
    n.docker = "exited"
    assert len(await n.run(9)) == 1
    n.extra = lambda r, ts: r["docker"].update(containers=[], containers_complete=False)
    assert await n.run(120) == []
    n.extra = None
    assert await n.run(30) == []


@pytest.mark.parametrize("how", ["no_access", "no_block"])
async def test_docker_removed_leaves_no_broken_container(n, how):
    """Docker с сервера удалили, пока контейнер лежал: через трое суток нет ни алерта, ни "лежит" в карточке.
    Docker вернули, контейнер снова упал - новая беда."""
    from app.api.servers import _docker_alerts

    async def card() -> dict:
        async with n.factory() as s:
            return _docker_alerts(await s.get(Server, 1))

    await n.run(3)
    n.docker = "exited"
    assert len(await n.run(9)) == 1
    n.extra = lambda r, ts: r.pop("docker") if how == "no_block" else r.update(docker={"present": False, "access": False})
    out = []
    for _ in range(2 * 24):
        out += await n.tick(60)
    assert await card() == {"app": "down"}  # Docker мог просто не отвечать
    for _ in range(26):
        out += await n.tick(60)
    assert not any("app" in x for x in out), out
    st = await n.state()
    assert await card() == {} and not st.get("docker") and not st.get("docker_lost"), st
    n.extra, n.docker = None, "running"
    await n.run(30)
    n.docker = "exited"
    got = [x for x in await n.run(9) if "app" in x]
    assert len(got) == 1 and "Не работает контейнер" in got[0], got
