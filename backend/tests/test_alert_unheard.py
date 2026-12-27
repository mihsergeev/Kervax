"""Ни одна беда не остается неуслышанной: накопленное под снузом, замолчавший источник, лежащий Telegram,
общий сбой приема, мигающий сосед по списку. Молчаливое закрытие и "уже сказано" - только о том, что
человек действительно получил."""

import asyncio
from datetime import timedelta

import httpx
import pytest
from sqlalchemy import delete, select

from app import alert_delivery, alerts, checks as checks_exec, collector, settings_store, tg_bot
from app.config import Settings
from app.models import (
    AlertEvent, AuditLog, Check, Location, LocationResult, MaintenanceWindow, NotificationDelivery, NotificationEvent, Server,
    TgAlert,
)
from test_alert_mode import T0, Node, node  # noqa: F401 - фикстура

pytestmark = pytest.mark.pg


class Telegram:
    """Отправка, которую можно уронить."""

    def __init__(self, sent):
        self.sent, self.down = sent, False

    async def __call__(self, cfg, text, parse_mode=None):
        if self.down:
            raise ConnectionError("telegram")
        self.sent.append(text)
        return []


class Rich(Node):
    """Node, отчет которого можно дополнить."""

    extra = None

    def report(self) -> dict:
        r = super().report()
        if self.extra:
            self.extra(r, int(self.at.timestamp()))
        return r

    async def events(self) -> list[tuple[str, str]]:
        async with self.factory() as s:
            return [(e.payload["message"]["notice"]["stream"], e.phase)
                    for e in await s.scalars(select(NotificationEvent).order_by(NotificationEvent.id))]


@pytest.fixture
def n(node):  # noqa: F811
    node.__class__ = Rich
    return node


# --- накопленное под снузом сервера -----------------------------------------------------------------

@pytest.mark.parametrize("what,word", [("raid", "md0"), ("container", "app"), ("disk", "97%")])
async def test_trouble_gathered_under_a_held_snooze_is_told_once(n, what, word):
    """Диск 90% объявлен, сервер в снузе на сутки, под снузом ломается еще одно. Снуз удержался сам, потом
    упал юнит: приходит и юнит, и накопленное, по разу. О диске 90% второй раз не говорим."""
    n.disk = 90
    assert len(await n.run(60)) == 1
    until = n.at + timedelta(hours=24)
    quiet = await n.tick(snooze_until=until)
    quiet += await n.run(60)
    if what == "raid":
        n.raid = 1
    elif what == "container":
        n.docker = "exited"
    else:
        n.disk = 97
    for _ in range(20):
        quiet += await n.tick(60)
    n.at = until - timedelta(minutes=40)
    quiet += await n.run(90)
    assert quiet == [] and "" in (await n.state())["mute_over"]  # снуз кончился и держится сам
    n.unit = True
    out = await n.run(60)
    for _ in range(24):
        out += await n.tick(60)
    assert sum("app-worker.service" in x for x in out) == 1, out
    assert sum(word in x for x in out) >= 1, out
    assert len(await n.events()) == 3, await n.events()  # диск, юнит и накопленное
    assert what == "disk" or not any("90%" in x for x in out)
    n.raid, n.docker, n.disk, n.unit = 2, "running", 40, False
    out = await n.run(180)
    assert len([x for x in await n.events() if x[1] == "recovery"]) == (2 if what == "disk" else 3), out


async def test_new_member_of_an_announced_trouble_under_a_held_snooze(n):
    """Массив объявлен, под снузом сломался еще и диск - беда того же вида. После снятия снуза о нем скажут."""
    n.raid = 1
    assert len(await n.run(30)) == 1
    until = n.at + timedelta(hours=24)
    quiet = await n.tick(snooze_until=until)
    n.disks = [{"dev": "sdz", "serial": "Z1", "ok": False, "err": "Reallocated_Sector_Ct"}]
    n.at = until - timedelta(minutes=60)
    quiet += await n.run(120)
    assert quiet == []
    n.unit = True
    out = await n.run(120)
    assert sum("sdz" in x for x in out) == 1 and sum("app-worker" in x for x in out) == 1, out


async def _hold(n) -> None:
    """Диск 90% и упавший юнит объявлены, снуз сервера на сутки кончился и держится сам."""
    n.disk, n.unit = 90, True
    assert len(await n.run(60)) == 2
    until = n.at + timedelta(hours=24)
    await n.tick(snooze_until=until)
    n.at = until - timedelta(minutes=40)
    assert await n.run(90) == []
    assert "" in (await n.state())["mute_over"]


async def test_repaired_and_broken_again_under_a_held_snooze(n):
    """Снуз держит диск 90%. Юнит починили, отбой ушел, юнит упал снова: это новость, а не прежняя беда."""
    await _hold(n)
    n.unit = False
    out = await n.run(60)
    assert len(out) == 1 and out[0].startswith("✅"), out
    n.unit = True
    out = await n.run(360)
    assert sum("app-worker.service" in x for x in out) == 1 and not any("90%" in x for x in out), out


def _trouble(n, what: str, on: bool) -> None:
    if what == "raid":
        n.raid = 1 if on else 2
    elif what == "container":
        n.docker = "exited" if on else "running"
    elif what == "queue":
        n.queue = 500 if on else 0
    else:
        n.unit = on


async def _why_lifted(n) -> list[str]:
    async with n.factory() as s:
        return [a.detail for a in await s.scalars(select(AuditLog))]


@pytest.mark.calm
@pytest.mark.parametrize("what,word", [("container", "app"), ("queue", "jobs"), ("loop", "app-loop"), ("deleted", "app")])
async def test_repaired_thing_breaks_again_under_a_held_snooze(n, what, word):
    """Контейнер, очередь и цикл юнита - алерты на каждую вещь. Починили под удержанным снузом - отбой, сломалось
    снова - алерт. Контейнер удалили и завели заново - закрыто строкой в истории."""
    n.disk = 90

    async def go(on: bool, minutes: int) -> list[str]:
        out = []
        n.extra = (lambda r, _ts: r["docker"].update(containers=[], containers_complete=True)) \
            if what == "deleted" and not on else None
        if what != "loop":
            _trouble(n, "queue" if what == "queue" else "container", on)
        for _ in range(minutes // 3):
            n.spins += what == "loop" and on
            out += await n.tick(3)
        return out

    n.spins = 1
    assert len(await go(True, 60)) == 2
    until = n.at + timedelta(hours=24)
    await n.tick(1, snooze_until=until)
    n.at, n.spins = until - timedelta(minutes=16), n.spins + (200 if what == "loop" else 0)
    assert await go(True, 30) == [] and "" in (await n.state())["mute_over"]
    out = await go(False, 90)
    if what == "deleted":
        async with n.factory() as s:
            closed = [e.text for e in await s.scalars(select(AlertEvent)) if "без отбоя" in e.text]
        assert out == [] and len(closed) == 1 and "контейнера больше нет" in closed[0], (out, closed)
    else:
        assert len(out) == 1 and out[0].startswith("✅") and word in out[0], out
    assert "" in (await n.state())["mute_over"]
    out = await go(True, 90)
    assert len(out) == 1 and word in out[0] and not out[0].startswith("✅"), (out, await _why_lifted(n))
    assert "" not in ((await n.state()).get("mute_over") or {})


@pytest.mark.calm
async def test_flapping_unit_under_a_held_snooze(n):
    """Юнит мигает быстрее, чем закрывается его алерт, или раз в час, и после отбоя это молчащий повтор: снуз
    держится, а сообщений не больше, чем без всякого снуза."""
    await _hold(n)
    for _ in range(20):
        n.unit = not n.unit
        assert await n.tick(3) == []
    assert "" in (await n.state())["mute_over"]

    async def slow() -> list[str]:
        out = []
        for _ in range(12):
            for n.unit in (False, True):
                for _ in range(10):
                    out += await n.tick(6)
        return [x for x in out if "юнит" in x or "app-worker" in x]

    held = await slow()
    assert "" in (await n.state())["mute_over"]
    n.unit = False
    await n.tick(snooze_until=None)
    n.at += timedelta(days=2)
    await n.run(60)
    plain = await slow()
    assert len(held) <= len(plain) + 1, (held, plain)


# --- часы панели --------------------------------------------------------------------------------------

@pytest.mark.parametrize("ahead", [timedelta(hours=5), timedelta(days=30)])
async def test_trouble_after_the_clock_of_the_panel_was_set_back(n, ahead):
    """Часы панели спешили, за это время была беда с отбоем. Часы поправили, и то же упало снова: алерт сразу,
    а не когда время догонит прежнюю отметку."""
    await n.run(6)
    skew, own = {"by": ahead}, n.report

    def report() -> dict:  # часы ноды идут верно
        at, n.at = n.at, n.at - skew["by"]
        try:
            return own()
        finally:
            n.at = at
    n.report = report
    n.at += ahead
    n.unit = True
    assert sum("app-worker" in x for x in await n.run(30)) == 1
    n.unit = False
    assert sum("юнит" in x for x in await n.run(120)) == 1
    n.at -= ahead
    skew["by"] = timedelta(0)
    assert await n.run(30) == []
    n.unit = True
    out = await n.run(30)
    assert sum("app-worker" in x for x in out) == 1, out


# --- пропавшее из отчета -----------------------------------------------------------------------------

@pytest.mark.parametrize("how", ["second_broker", "alone", "helper_stale", "truncated"])
async def test_silent_queue_source_does_not_close_its_alert(n, how):
    """Об очереди сказали, и ее источник три часа молчит (или список обрезан): алерт живет, повтора после
    возврата нет, а отбой приходит, когда очередь правда разобрали."""
    st = {"ok": True}

    def put(r, ts):
        jobs = r["services"][0]
        other = {"kind": "rabbitmq", "source": "контейнер mq2", "queues": [{"name": "small", "vhost": "/", "ready": 1}]}
        if how == "helper_stale":
            r["services"] = [other]
            if st["ok"]:
                st["block"] = {"v": 1, "ts": ts - 20, "brokers": [
                    {"system": "laravel", "where": "container redis-1", "db": 0, "ns": "", "total": 1,
                     "queues": [{"name": "jobs", "ready": n.queue}]}]}
            else:
                st["block"] = {**st["block"], "brokers": [{**st["block"]["brokers"][0], "queues": [{"name": "x", "ready": 0}]}]}
            r["extras"]["queues"] = st["block"]
        elif how == "truncated":
            if not st["ok"]:
                jobs.update(total=77, queues=[{"name": f"q{i}", "vhost": "/", "ready": 95} for i in range(40)])
        elif how == "second_broker":
            r["services"] = [jobs, other] if st["ok"] else [other]
        elif not st["ok"]:
            r["services"] = []
    n.extra = put
    await n.run(6)
    n.queue = 500
    assert len(await n.run(30)) == 1
    st["ok"] = False
    assert await n.run(180) == []
    st["ok"] = True
    assert await n.run(60) == []
    n.queue = 0
    got = await n.run(60)
    assert len(got) == 1 and got[0].startswith("✅"), got


@pytest.mark.parametrize("how", ["deleted", "broker_removed", "small_tail"])
async def test_queue_that_is_really_gone_closes(n, how):
    """Очередь удалили, сняли контейнер брокера, либо она уже среди мелких за пределом списка: алерт
    закрывается с пометкой в журнале, и новая беда той же очереди - новый алерт."""
    on = {"gone": False}

    def put(r, ts):
        r["services"][0]["source"] = "контейнер mq"
        r["docker"].update(containers_complete=True)
        if not on["gone"]:
            r["docker"]["containers"].append({"name": "mq", "state": "running", "restarts": 0, "policy": "always", "compose": {}})
        elif how == "broker_removed":
            r["services"] = []
        else:
            r["services"][0].update(queues=[{"name": f"q{i}", "vhost": "/", "ready": 0} for i in range(40)],
                                    total=40 if how == "deleted" else 77)
    n.extra = put
    await n.run(6)
    n.queue = 500
    assert len(await n.run(30)) == 1
    on["gone"] = True
    assert await n.run(120) == []
    assert (await n.state()).get("queues") == {}
    async with n.factory() as s:
        assert "закрыто без отбоя" in (await s.scalars(select(AlertEvent).order_by(AlertEvent.id.desc()))).first().text
    on["gone"] = False
    assert len(await n.run(30)) == 1


async def test_source_silent_for_days_does_not_swallow_a_new_trouble(n):
    """Брокер молчал неделю и вернулся с переполненной очередью: о ней скажут снова. О молчании - один раз."""
    st = {"ok": True}

    def put(r, ts):
        if not st["ok"]:
            r["services"] = []
    n.extra = put
    await n.run(6)
    n.queue = 500
    assert len(await n.run(30)) == 1
    st["ok"] = False
    out = []
    for _ in range(7 * 24):
        out += await n.tick(60)
    assert len(out) == 1 and "Нет данных 24 ч: очереди rabbitmq" in out[0], out
    assert (await n.state()).get("queues") == {}
    st["ok"] = True
    assert len(await n.run(30)) == 1


async def test_unread_container_list_keeps_the_alert(n):
    """Docker отвечает, а список не прочитан, потом сокета нет: лежащий контейнер не закрывается и не
    приходит повторно."""
    await n.run(6)
    n.docker = "exited"
    assert len(await n.run(30)) == 1
    n.extra = lambda r, ts: r["docker"].update(containers=[], containers_complete=False)
    assert await n.run(300) == []
    n.extra = lambda r, ts: r.update(docker={"present": True, "access": False})
    assert await n.run(180) == []
    n.extra = None
    assert await n.run(30) == []
    n.docker = "running"
    got = await n.run(30)
    assert len(got) == 1 and got[0].startswith("✅"), got


async def test_unit_past_the_end_of_a_cut_list_keeps_the_alert(n):
    """Helper отдает первые 50 юнитов по алфавиту: выпавший за край не "больше не перезапускается"."""
    many = {"on": False}

    def put(r, ts):
        if many["on"]:
            r["extras"]["units"]["restarting"] = [{"unit": f"a{i:02}.service", "n": 1} for i in range(50)]
    n.extra = put
    await n.run(6)
    out = []
    for _ in range(6):
        n.spins += 1
        out += await n.tick()
    assert len(out) == 1, out
    many["on"] = True
    assert await n.run(60) == []
    many["on"] = False
    n.spins = 0
    got = await n.run(30)
    assert len(got) == 1 and got[0].startswith("✅"), got


# --- Telegram лежал ------------------------------------------------------------------------------------

def _break(n, what: str, on: bool = True) -> None:
    n.docker = "exited" if on and what == "container" else "running"
    n.queue = 500 if on and what == "queue" else 0
    n.unit = on and what == "unit"
    n.disk = 91 if on and what == "disk" else 40


_KEYS = {"container": "docker_down:app", "queue": "qstuck:rabbitmq|//jobs", "unit": "unit:app-worker.service", "disk": "disk"}


@pytest.fixture
def tg(n, monkeypatch):
    t = Telegram(n.sent)
    monkeypatch.setattr("app.alerts.send_alert", t)
    return t


@pytest.mark.parametrize("minutes", [9, 60])
@pytest.mark.parametrize("how", ["snooze", "mute"])
@pytest.mark.parametrize("what", ["container", "queue", "unit", "disk"])
async def test_repaired_under_a_mute_while_telegram_was_down(n, tg, what, how, minutes):
    """Telegram лежит, вещь сломалась, ее заглушили и починили. Он вернулся - тревоги о починенном нет (самое
    большее - "восстановилось, пока уведомления не доходили"), а новая беда той же вещи приходит."""
    await n.run(6)
    tg.down = True
    _break(n, what)
    await n.run(minutes)
    key = _KEYS[what]
    if how == "snooze":
        await n.run(6, alert_snoozes={key: (n.at + timedelta(hours=1)).isoformat()})
    else:
        await n.run(6, alert_mutes=[key])
    _break(n, what, False)
    out = await n.run(30)
    tg.down = False
    if how == "mute":
        out += await n.run(3, alert_mutes=[])
    out += await n.run(360)
    assert len(out) <= 1 and all(x.startswith("✅") and "Пока уведомления не доходили" in x for x in out), out
    _break(n, what)
    got = [x for x in await n.run(30) if "не разбирается" not in x]  # у застрявшей очереди свой вид
    assert len(got) == 1 and not got[0].startswith("✅"), got


@pytest.mark.parametrize("what", ["container", "queue", "disk"])
async def test_still_broken_after_the_snooze_and_the_outage(n, tg, what):
    """То же, но не починили: после снуза о беде скажут один раз."""
    await n.run(6)
    tg.down = True
    _break(n, what)
    await n.run(9)
    out = await n.run(6, alert_snoozes={_KEYS[what]: (n.at + timedelta(hours=1)).isoformat()})
    tg.down = False
    out += await n.run(180)
    out = [x for x in out if "не разбирается" not in x]
    assert len(out) == 1 and not out[0].startswith("✅"), out


@pytest.mark.parametrize("snooze", [False, True])
@pytest.mark.parametrize("what,kind", [("unit", "units"), ("container", "docker_down"), ("disk", "disk"), ("queue", "queue")])
async def test_muted_while_telegram_was_down_is_told_after_the_mute(n, tg, what, kind, snooze):
    """Беда случилась при лежащем Telegram, вид заглушили насовсем и вернули. Ее никто не слышал: придет
    обычной тревогой, а починят - отбоем."""
    await n.run(6)
    tg.down = True
    _break(n, what)
    await n.run(30)
    if snooze:
        await n.tick(snooze_until=n.at + timedelta(hours=2))
    own = "не разбирается" if what == "queue" else "\0"  # queue_stuck - другой вид, он не заглушен
    await n.run(9, alert_mutes=[kind])
    tg.down = False
    assert [x for x in await n.run(30) if own not in x] == []
    out = [x for x in await n.run(30, alert_mutes=[]) + await n.run(180) if own not in x]
    assert len(out) == 1 and not out[0].startswith("✅") and "скачет" not in out[0], out
    _break(n, what, False)
    out = [x for x in await n.run(90) if "разбира" not in x]
    assert len(out) == 1 and out[0].startswith("✅"), out


async def test_muted_while_telegram_was_down_and_repaired_is_silent(n, tg):
    await n.run(6)
    tg.down = True
    _break(n, "unit")
    await n.run(9)
    await n.run(9, alert_mutes=["units"])
    tg.down = False
    _break(n, "unit", False)
    assert await n.run(60) + await n.run(60, alert_mutes=[]) == []


async def test_mute_when_only_one_of_two_chats_got_the_alarm(n, monkeypatch):
    """Основной чат тревогу получил, чат группы лежал, вид заглушили и вернули. Основному второй раз не
    говорим, отбой ему приходит. Чату группы не приходит "восстановилось" о том, чего он не слышал."""
    n.cfg = Settings(alert_telegram_token="fixture-bot-token", alert_telegram_chat="-100", alert_flood_threshold=0)
    async with n.factory() as s:
        (await s.get(Server, 1)).group_name = "g"
        await settings_store.set_routes(s, {"main": "all", "chats": [
            {"name": "g", "chat": "-200", "server_groups": ["g"], "check_groups": []}]})
        await s.commit()
    got, down = {"-100": [], "-200": []}, {"-200"}

    async def send(cfg, text, *_a, **_kw):
        chat = cfg["telegram_chat"]
        if chat in down:
            raise httpx.ConnectError("example")
        got[chat].append(text)
        res = alerts.SendErrors()
        res.receipts.append({"chat": chat, "id": 100 + len(got[chat])})
        return res
    monkeypatch.setattr(alerts, "send_alert", send)
    await n.run(6)
    _break(n, "unit")
    await n.run(30)
    assert len(got["-100"]) == 1 and got["-200"] == []
    await n.run(9, alert_mutes=["units"])
    down.clear()
    await n.run(30)
    await n.run(180, alert_mutes=[])
    assert len(got["-100"]) == 1 and got["-200"] == [], got
    _break(n, "unit", False)
    await n.run(90)
    assert len(got["-100"]) == 2 and got["-100"][1].startswith("✅"), got
    assert not any(x.startswith("✅") for x in got["-200"]), got


def _failed_units(n, units: set[str]) -> None:
    def put(r, ts):
        r["extras"]["units"]["units"] = [{"unit": u, "type": "simple", "result": "exit-code", "status": 1,
                                          "since": ts - 1200, "log": []} for u in sorted(units)]
    n.extra = put


async def test_growth_unheard_during_the_outage_is_told_after_the_mute(n, tg):
    """О диске 90% сказали, канал лег, стало 97%, вид заглушили и вернули: о 97% скажут, а освободят - отбой."""
    n.disk = 90
    assert len(await n.run(30)) == 1
    tg.down = True
    n.disk = 97
    await n.run(30)
    await n.run(3, alert_mutes=["disk"])
    tg.down = False
    assert await n.run(60) == []
    out = await n.run(60, alert_mutes=[]) + await n.run(180)
    assert len(out) == 1 and "97%" in out[0], out
    n.disk = 40
    out = await n.run(90)
    assert len(out) == 1 and out[0].startswith("✅"), out


async def test_second_unit_unheard_during_the_outage_is_told_after_the_mute(n, tg):
    """О юните A сказали, канал лег, упал B, вид заглушили и вернули: о B скажут, об A - не второй раз."""
    units = {"a.service"}
    _failed_units(n, units)
    assert len(await n.run(30)) == 1
    tg.down = True
    units.add("b.service")
    await n.run(30)
    await n.run(3, alert_mutes=["units"])
    tg.down = False
    assert await n.run(60) == []
    out = await n.run(60, alert_mutes=[]) + await n.run(180)
    assert len(out) == 1 and "Упал b.service" in out[0], out
    units.clear()
    out = await n.run(90)
    assert len(out) == 1 and out[0].startswith("✅"), out


async def test_second_unit_repaired_under_the_mute_leaves_the_recovery_of_the_first(n, tg):
    units = {"a.service"}
    _failed_units(n, units)
    assert len(await n.run(30)) == 1
    tg.down = True
    units.add("b.service")
    await n.run(30)
    await n.run(3, alert_mutes=["units"])
    tg.down = False
    units.discard("b.service")
    assert await n.run(60) + await n.run(60, alert_mutes=[]) == []
    units.clear()
    out = await n.run(90)
    assert len(out) == 1 and out[0].startswith("✅"), out


async def test_unit_muted_alone_during_the_outage_is_told_after_its_mute(n, tg):
    """Канал лежал, упали A и B, заглушили только A. Канал ожил: ушло о B. Заглушку A сняли - скажут и о нем."""
    units = {"a.service"}
    await n.run(6)
    tg.down = True
    _failed_units(n, units)
    await n.run(30)
    units.add("b.service")
    await n.run(30)
    await n.run(3, alert_mutes=["unit:a.service"])
    tg.down = False
    out = await n.run(60)
    assert len(out) == 1 and "b.service" in out[0], out
    out = await n.run(60, alert_mutes=[]) + await n.run(180)
    assert len(out) == 1 and "Упал a.service" in out[0], out


async def test_new_backup_client_unheard_during_the_outage_is_told_after_the_mute(n, tg):
    """У "нового клиента без агента" отбоя не бывает: не сказали сразу - не сказали бы никогда."""
    from tests.test_alert_streams import _bsrv
    put, names = _bsrv({"lock": set(), "check": set()}), ["a"]

    def extra(r, ts):
        put(r, ts)
        block = r["backup_server"]
        known = {x["name"] for x in block["repos"]}
        block["repos"] += [{**block["repos"][0], "name": x} for x in names if x not in known]
    n.extra = extra
    await n.run(6)
    tg.down = True
    names.append("fresh-client")
    await n.run(30)
    await n.run(3, alert_mutes=["backup_unmonitored"])
    tg.down = False
    assert await n.run(60) == []
    out = await n.run(60, alert_mutes=[]) + await n.run(120)
    assert len(out) == 1 and "fresh-client" in out[0], out


@pytest.mark.parametrize("again", ["down", "flaky"])
async def test_site_muted_while_telegram_was_down_is_told_after_the_mute(n, tg, again):
    """Сайт лег при лежащем Telegram, вид заглушили и вернули: о нем скажут, а поднимется - отбой."""
    async with n.factory() as s:
        s.add(Check(id=1, name="site-a", type="http", target="https://site-a.example", enabled=True))
        await s.commit()

    async def site(minutes: int, up=lambda _i: False, **fields) -> list[str]:
        start = len(n.sent)
        for i in range(minutes):
            n.at += timedelta(minutes=1)
            pending: list = []
            async with n.factory() as s:
                c = await s.get(Check, 1)
                for k, v in fields.items():
                    setattr(c, k, v)
                await collector.record_outcome(
                    s, c, checks_exec.CheckOutcome("up" if up(i) else "down", message="timeout"), n.at, pending)
                await s.commit()
            await collector._send_site_batch(n.factory, n.cfg, pending, n.at)
            async with n.factory() as s:
                cfg = await settings_store.get_alert_config(s, n.cfg)
            await alert_delivery.drain(n.factory, cfg, n.at)
        return n.sent[start:]

    bad = (lambda _i: False) if again == "down" else (lambda i: i % 3 > 0)
    assert await site(40, lambda _i: True) == []
    tg.down = True
    await site(30, bad)
    await site(2, bad, alert_mutes=[again])
    tg.down = False
    assert await site(60, bad) == []
    out = await site(120, bad, alert_mutes=[])
    assert len(out) == 1 and not out[0].startswith("✅"), out
    out = await site(90, lambda _i: True)
    assert len(out) == 1 and out[0].startswith("✅"), out


async def test_mute_while_the_other_channel_is_sending(n, monkeypatch):
    """Вебхук еще ждет ответа на тревогу, а Telegram ее отменил: вид заглушили. Вебхук тревогу получил, значит
    получит и отбой."""
    n.cfg = Settings(alert_webhook="http://hook", alert_telegram_token="fixture-bot-token", alert_telegram_chat="-100",
                     alert_flood_threshold=0)
    got: dict[str, list[str]] = {"hook": [], "tg": []}
    gate, entered = asyncio.Event(), asyncio.Event()
    slow, tg_down = False, True

    async def send(cfg, text, *_a, **_kw):
        if cfg.get("webhook"):
            if slow:
                entered.set()
                await gate.wait()
            got["hook"].append(text)
            return []
        if tg_down:
            raise httpx.ConnectError("example")
        got["tg"].append(text)
        res = alerts.SendErrors()
        res.receipts.append({"chat": "-100", "id": len(got["tg"]) + 5})
        return res
    monkeypatch.setattr(alerts, "send_alert", send)
    await n.run(6)
    slow, n.unit = True, True
    task = asyncio.create_task(n.run(12))
    await asyncio.wait_for(entered.wait(), 20)
    async with n.factory() as s:
        (await s.get(Server, 1)).alert_mutes = ["units"]
        await s.commit()
    async with n.factory() as s:
        cfg = await settings_store.get_alert_config(s, n.cfg)
    tg_down = False
    await alert_delivery.drain(n.factory, cfg, n.at + timedelta(seconds=45))
    assert (await n.state())["units"], "решено раньше, чем вебхук ответил"
    slow = False
    gate.set()
    await task
    await n.run(30)
    n.unit = False
    await n.run(90)
    assert len(got["hook"]) == 2 and got["hook"][1].startswith("✅") and got["tg"] == [], got


@pytest.mark.parametrize("how,where,back", [
    ("added", "-300", False), ("hook-added", "hook-1", False), ("replaced", "-300", True), ("moved", "-300", True),
    ("hook-moved", "hook-2", True), ("token", "-100", True), ("unknown", "-300", True)])
async def test_recovery_goes_where_the_alarm_was_or_to_nobody_else(n, monkeypatch, how, where, back):
    """Получателя завели между тревогой и отбоем: "восстановилось" о том, чего он не слышал, ему не приходит. Но если
    отбой не получил бы никто из слышавших (чат сменили, группа стала супергруппой с новым номером, сервер перенесли
    в другую группу, у вебхука новый адрес), он уходит на новое место. О доставке тревоги записей нет - тоже."""
    def cfg(chat="-100", token="fixture-bot-token", hook=""):
        return Settings(alert_telegram_token=token, alert_telegram_chat=chat, alert_webhook=hook, alert_flood_threshold=0)
    got: dict[str, list[str]] = {}

    async def send(cfg, text, *_a, **_kw):
        chat = cfg.get("webhook") or cfg["telegram_chat"]
        got.setdefault(chat, []).append(text)
        res = alerts.SendErrors()
        if not cfg.get("webhook"):
            res.receipts.append({"chat": chat, "id": 100 + len(got[chat])})
        return res

    async def routes(main: str, **chats: str):
        async with n.factory() as s:
            await settings_store.set_routes(s, {"main": main, "chats": [
                {"name": g, "chat": chat, "server_groups": [g], "check_groups": []} for g, chat in chats.items()]})
            await s.commit()
    monkeypatch.setattr(alerts, "send_alert", send)
    n.cfg = cfg(hook="hook-1" if how == "hook-moved" else "")
    if how == "moved":
        await routes("rest", g="-200", other="-300")
    await n.run(6, group_name="g")
    n.unit = True
    await n.run(30)
    assert sorted(got) == {"hook-moved": ["-100", "hook-1"], "moved": ["-200"]}.get(how, ["-100"])
    assert all(len(x) == 1 for x in got.values())
    if how == "added":
        await routes("all", g="-300")
    elif how == "moved":
        await n.tick(group_name="other")
    elif how == "unknown":
        async with n.factory() as s:
            await s.execute(delete(NotificationDelivery))
            await s.commit()
    n.cfg = {"replaced": cfg("-300"), "unknown": cfg("-300"), "token": cfg(token="fixture-other-token"),
             "hook-added": cfg(hook="hook-1"), "hook-moved": cfg(hook="hook-2")}.get(how, n.cfg)
    n.unit = False
    await n.run(90)
    assert (len([x for x in got.get(where, []) if x.startswith("✅")]) == 1) is back, got
    if how in ("added", "hook-added", "hook-moved"):
        assert len(got["-100"]) == 2, got  # прежнему чату отбой пришел


@pytest.mark.parametrize("what", ["container", "queue", "mount"])
async def test_thing_removed_while_telegram_was_down(n, tg, what):
    """Сломанное убрали, пока Telegram лежал: о нем никто не слышал - приходит сводка "восстановилось"."""
    n.mounts = {"/data": 40}
    await n.run(6)
    tg.down = True
    _break(n, what)
    if what == "mount":
        n.mounts = {"/data": 91}
    await n.run(30)
    if what == "container":
        n.extra = lambda r, ts: r["docker"].update(containers=[{"name": "x", "state": "running", "restarts": 0,
                                                                "policy": "always", "compose": {}}], containers_complete=True)
    elif what == "queue":
        n.extra = lambda r, ts: r["services"][0].update(queues=[{"name": "other", "vhost": "/", "ready": 0}])
    else:
        n.mounts = {}
    await n.run(90)
    tg.down = False
    got = await n.run(300)
    assert len(got) == 1 and got[0].startswith("✅") and "Пока уведомления не доходили" in got[0], got


# --- сбой приема отчетов ---------------------------------------------------------------------------------

@pytest.fixture
def fleet(n):
    collector._gap_said.clear()
    yield n
    collector._gap_said.clear()


async def _park(n, spec: dict[str, str | None], **fields) -> dict[str, int]:
    """Серверы вместо обычного: {имя: родитель}."""
    async with n.factory() as s:
        (await s.get(Server, 1)).enabled = False
        ids: dict[str, int] = {}
        for name, parent in spec.items():
            x = Server(name=name, token_hash="t" + name, enabled=True, backup_not_required=True, last_seen=n.at,
                       offline_after_seconds=120, created_at=T0 - timedelta(days=10), first_report_at=T0 - timedelta(days=10),
                       cpu_alert_percent=0, mem_alert_percent=0, last_report={"clock_unix": int(n.at.timestamp())},
                       parent_id=ids.get(parent), **fields)
            s.add(x)
            await s.flush()
            ids[name] = x.id
        await s.commit()
    return ids


async def _beat(n, up, minutes: int) -> list[str]:
    """Отчеты шлют только up."""
    start = len(n.sent)
    for _ in range(minutes // 3):
        n.at += timedelta(minutes=3)
        async with n.factory() as s:
            for x in await s.scalars(select(Server)):
                if x.name in up:
                    x.last_seen = n.at
                    x.last_report = {"clock_unix": int(n.at.timestamp()), "uptime_seconds": 10**6}
            await s.commit()
        await collector.evaluate_servers(n.factory, n.cfg, n.at)
        async with n.factory() as s:
            cfg = await settings_store.get_alert_config(s, n.cfg)
        await alert_delivery.drain(n.factory, cfg, n.at)
    return n.sent[start:]


@pytest.mark.parametrize("how", ["snooze", "maint"])
async def test_quieting_servers_does_not_end_an_intake_outage(fleet, how):
    """Сбой приема объявлен, половину серверов заглушили: прием от этого не ожил. Отбой - когда ожил."""
    n = fleet
    ids = await _park(n, {f"s{i}": None for i in range(8)})
    assert await _beat(n, ids, 15) == []
    got = await _beat(n, [], 30)
    assert len(got) == 1 and "не получает отчеты" in got[0], got
    async with n.factory() as s:
        half = [ids[f"s{i}"] for i in range(4)]
        if how == "snooze":
            for i in half:
                (await s.get(Server, i)).snooze_until = n.at + timedelta(hours=3)
        else:
            s.add(MaintenanceWindow(title="w", server_ids=half, check_ids=[], verify=False, starts_at=n.at,
                                    ends_at=n.at + timedelta(hours=3)))
        await s.commit()
    collector._gap_said.clear()  # и после рестарта панели
    assert await _beat(n, [], 60) == []
    got = await _beat(n, ids, 30)
    assert len(got) == 1 and "снова получает" in got[0], got


async def test_long_silent_muted_servers_do_not_hold_an_intake_outage(fleet):
    """Заглушенные и давно выключенные в счет сбоя не идут: он кончается, когда вернулись остальные."""
    n = fleet
    ids = await _park(n, {f"s{i}": None for i in range(20)})
    up = [f"s{i}" for i in range(6)]
    async with n.factory() as s:
        for i in range(6, 20):
            (await s.get(Server, ids[f"s{i}"])).alert_mutes = ["offline"]
        await s.commit()
    assert await _beat(n, up, 180) == []
    got = await _beat(n, [], 30)
    assert len(got) == 1 and "Замолчали разом 6 из 6" in got[0], got
    got = await _beat(n, up, 15)
    assert len(got) == 1 and "снова получает" in got[0], got


async def _return(n, ids, batch: int, dead: tuple = ()) -> list[str]:
    """Прием ожил: агенты возвращаются по batch штук раз в 15 с, dead не вернулись."""
    start, back = len(n.sent), [x for x in ids if x not in dead]
    for i in range(0, len(back) + batch, batch):
        n.at += timedelta(seconds=15)
        async with n.factory() as s:
            for x in back[:i + batch]:
                srv = await s.get(Server, ids[x])
                srv.last_seen, srv.last_report = n.at, {"clock_unix": int(n.at.timestamp()), "uptime_seconds": 10**6}
            await s.commit()
        await collector.evaluate_servers(n.factory, n.cfg, n.at)
    return n.sent[start:]


@pytest.mark.parametrize("size,batch", [(10, 1), (30, 10)])
async def test_agents_return_one_by_one_after_an_intake_outage(fleet, size, batch):
    """Прием ожил, а отчеты приходят не разом: о тех, чья очередь еще не дошла, "недоступен" не шлем."""
    n = fleet
    ids = await _park(n, {f"s{i}": None for i in range(size)})
    assert await _beat(n, ids, 15) == []
    assert len(await _beat(n, [], 30)) == 1
    out = await _return(n, ids, batch) + await _beat(n, ids, 30)
    assert len(out) == 1 and "снова получает" in out[0], out


async def test_server_lost_during_an_intake_outage_is_told_once(fleet):
    """Сервер лег, пока отчетов не было ни от кого: после паузы - один алерт, поднялся - один отбой."""
    n = fleet
    ids = await _park(n, {f"s{i}": None for i in range(10)})
    await _beat(n, ids, 15)
    await _beat(n, [], 30)
    out = await _return(n, ids, 3, dead=("s3",))
    assert len(out) == 1 and "снова получает" in out[0], out
    out = await _beat(n, [x for x in ids if x != "s3"], 180)
    assert len(out) == 1 and "s3" in out[0] and "Не на связи" in out[0], out
    out = await _beat(n, ids, 60)
    assert len(out) == 1 and "s3" in out[0] and out[0].startswith("✅"), out


async def test_repeated_intake_outages_do_not_hide_a_dead_server(fleet):
    """Прием пропадает каждые несколько минут. О сервере, который лежит с первого сбоя, скажут в первом же
    промежутке и один раз."""
    n = fleet
    ids = await _park(n, {f"s{i}": None for i in range(10)})
    await _beat(n, ids, 15)
    out, up = [], [x for x in ids if x != "s3"]
    for _ in range(6):
        out += await _beat(n, [], 9) + await _beat(n, up, 6)
    assert sum("не получает" in x for x in out) >= 3, out
    assert sum("s3" in x for x in out) == 1 and "Не на связи" in next(x for x in out if "s3" in x), out


@pytest.mark.parametrize("slow", [False, True])
async def test_intake_outage_of_hypervisors_and_their_guests(fleet, slow):
    """Три гипервизора и 24 ВМ: прием упал целиком - одно сообщение о приеме, а не о каждом гипервизоре.
    slow - у ВМ выдержка длиннее."""
    n = fleet
    ids = await _park(n, {**{f"h{i}": None for i in range(3)}, **{f"vm{i}": f"h{i % 3}" for i in range(24)}})
    if slow:
        async with n.factory() as s:
            for name, i in ids.items():
                if name.startswith("vm"):
                    (await s.get(Server, i)).offline_after_seconds = 600
            await s.commit()
    assert await _beat(n, ids, 15) == []
    got = await _beat(n, [], 60)
    assert len(got) == 1 and "не получает отчеты" in got[0], got
    got = await _beat(n, ids, 30)
    assert len(got) == 1 and "снова получает" in got[0], got


async def test_dead_hypervisor_is_not_an_intake_outage(fleet):
    """Умер один гипервизор с большинством серверов: сообщение о нем, а не о приеме."""
    n = fleet
    ids = await _park(n, {"h0": None, "h1": None, "h2": None, **{f"vm{i}": "h0" for i in range(20)}})
    assert await _beat(n, ids, 15) == []
    got = await _beat(n, ["h1", "h2"], 30)
    assert len(got) == 1 and "h0" in got[0] and "не получает" not in got[0], got


# --- одно и то же имя ------------------------------------------------------------------------------------

def _repos(box: dict):
    def put(r, ts):
        names = ("a", "b", "c")
        r["backup_server"] = {"present": True, "repos": [
            {"name": x, "valid": x not in box.get("bad", ()), "last_activity": ts - 3600, "snapshots": 5,
             "locked": x in box.get("lock", ()), "lock_ts": ts - 3 * 86400 if x in box.get("lock", ()) else 0}
            for x in names]}
        r["extras"]["backup-server"] = {"v": 1, "ts": ts, "helper": "0.43", "repos": {
            x: {"check_ts": ts - 3600, "check_ok": 0 if x in box.get("check", ()) else 1} for x in names}}
    return put


@pytest.mark.parametrize("what", ["lock", "check", "bad"])
async def test_flapping_repository_beside_a_broken_one(n, what):
    """Репозиторий c сломан постоянно, a мигает каждые полчаса почти сутки: первый раз - сразу, дальше не чаще
    раза в шесть часов. b сломался впервые - скажут тут же. Отбой - когда целы все."""
    box = {what: ("c",)}
    n.extra = _repos(box)
    assert len(await n.run(12)) == 1
    box[what] = ("a", "c")
    assert len(await n.run(27)) == 1
    out = []
    for _ in range(22):
        box[what] = ("c",)
        out += await n.run(27)
        box[what] = ("a", "c")
        out += await n.run(27)
    assert 2 <= len(out) <= 4, out
    box[what] = ("a", "b", "c")
    got = await n.run(9)
    assert len(got) == 1 and "b" in got[0], got
    box[what] = ()
    got = await n.run(30)
    assert len(got) == 1 and got[0].startswith("✅"), got


async def test_repository_broken_again_for_good_is_told(n):
    """a починился и через час сломался насовсем, пока лежит c: о нем скажут, когда выйдет выдержка; c починили
    раньше - отбоя нет, пока сломан a."""
    box = {"check": ("a", "c")}
    n.extra = _repos(box)
    assert len(await n.run(12)) == 1
    box["check"] = ("c",)
    assert await n.run(60) == []
    box["check"] = ("a", "c")
    assert await n.run(60) == []
    box["check"] = ("a",)
    got = await n.run(60 * 6)
    assert len(got) == 1 and not got[0].startswith("✅"), got
    box["check"] = ()
    got = await n.run(30)
    assert len(got) == 1 and got[0].startswith("✅"), got


# --- локации ------------------------------------------------------------------------------------------------

async def test_location_lost_again_beside_a_lost_one(n, monkeypatch):
    """Сайт не виден из A; из B пропал, вернулся и пропал снова: о втором разе скажут, но не на каждый заход."""
    async with n.factory() as s:
        s.add_all([Check(name="site", type="http", target="https://site.example.com", enabled=True, check_locations=True,
                         last_status="up"),
                   Location(name="Прямая", url="", enabled=True),
                   *(Location(name=x, url=f"http://{x}.example.com:1", enabled=True) for x in "AB")])
        await s.commit()

    async def ok(_url):
        return True, "", 1
    monkeypatch.setattr(collector.checks_exec, "test_proxy", ok)

    async def put(lid: int, down: bool) -> None:
        async with n.factory() as s:
            q = (await s.scalars(select(LocationResult).where(LocationResult.location_id == lid))).first()
            if q is None:
                s.add(q := LocationResult(check_id=1, location_id=lid))
            q.status, q.message, q.consecutive_fails = ("down", "x", 3) if down else ("up", "", 0)
            await s.commit()

    async def go(minutes: int) -> list[str]:
        k = len(n.sent)
        for _ in range(minutes // 10):
            n.at += timedelta(minutes=10)
            await collector.evaluate_location_alerts(n.factory, n.cfg, n.at)
        return n.sent[k:]

    await put(1, False)
    await put(2, True)
    await put(3, False)
    assert len(await go(60)) == 1
    await put(3, True)
    assert len(await go(60)) == 1
    out = []
    for _ in range(3):  # мигает два часа
        await put(3, False)
        out += await go(20)
        await put(3, True)
        out += await go(20)
    assert out == []
    got = await go(60 * 6)
    assert len(got) == 1 and "B" in got[0], got
    await put(2, False)
    await put(3, False)
    got = await go(30)
    assert len(got) == 1 and got[0].startswith("✅"), got


# --- повторы "никто не взял" --------------------------------------------------------------------------------

@pytest.mark.parametrize("how", ["deleted", "fixed_under_mute", "still_down"])
async def test_repeats_stop_when_the_container_is_gone(n, how):
    """"Никто не взял" не повторяется о контейнере, которого больше нет или который починили под заглушкой."""
    await n.run(6)
    n.docker = "exited"
    await n.run(30)
    async with n.factory() as s:
        row = TgAlert(ref="srv:1", kind="docker_down", target="web-a", section="servers", text="Не работает контейнер app",
                      messages=[{"chat": "-100", "id": 7}], ts=n.at, undo={"keys": ["docker_down:app"]})
        s.add(row)
        await s.commit()
        rid = row.id

    async def state() -> tuple:
        async with n.factory() as s:
            row = await s.get(TgAlert, rid)
            wait = getattr(tg_bot, "_paused", None)
            return await tg_bot._still_wanted(s, row, n.at), bool(wait and await wait(s, row))
    assert await state() == (True, False)
    if how == "deleted":
        n.extra = lambda r, ts: r["docker"].update(containers=[{"name": "x", "state": "running", "restarts": 0,
                                                                "policy": "always", "compose": {}}], containers_complete=True)
        await n.run(30)
        assert await state() == (True, True)  # час ждем, не пересоздадут ли
        await n.run(60)
        assert (await state())[0] is None
    elif how == "fixed_under_mute":
        await n.run(3, alert_mutes=["docker_down:app"])
        n.docker = "running"
        await n.run(6)
        await n.run(3, alert_mutes=[])
        assert (await state())[0] is None
    else:
        await n.run(90)
        assert await state() == (True, False)


# --- долгий сбой Telegram ---------------------------------------------------------------------------------------

@pytest.mark.parametrize("fixed", [False, True])
async def test_long_telegram_outage_does_not_lose_the_alert(node, monkeypatch, fixed):  # noqa: F811
    """Telegram лежит три часа, все попытки сгорели. Беда жива - тревога доходит сама после сбоя, один раз.
    Починили во время сбоя - одна сводка, старая тревога следом не приходит."""
    tg = Telegram(node.sent)
    monkeypatch.setattr("app.alerts.send_alert", tg)
    await node.run(6)
    tg.down = True
    node.raid = 1
    await node.run(180)
    if fixed:
        node.raid = 2
        await node.run(90)
    assert node.sent == []
    tg.down = False
    got = await node.run(120)
    assert len(got) == 1 and "md0" in got[0] and ("уведомления не доходили" in got[0]) is fixed, got


# --- канал лежал, источник молчал, снуз сняли раньше --------------------------------------------------

class Posts:
    """Канал с ответом по правилу: answer(text) - None (приняли), "HTTP 500" или исключение."""

    def __init__(self, sent):
        self.sent, self.answer, self.posts = sent, lambda _t: None, 0

    async def __call__(self, cfg, text, parse_mode=None):
        self.posts += 1
        bad = self.answer(str(text))
        if isinstance(bad, Exception):
            raise bad
        if bad:
            return alerts.SendErrors([bad])
        self.sent.append(text)
        return []


async def test_one_unacceptable_message_does_not_hold_the_channel(n, monkeypatch):
    """Канал не берет одно сообщение (md0). Остальные доходят сразу, а не через трое суток."""
    d = Posts(n.sent)
    d.answer = lambda t: "HTTP 500" if "md0" in t else None
    monkeypatch.setattr("app.alerts.send_alert", d)
    await n.run(6)
    n.raid = 1
    await n.run(180)
    n.docker = "exited"
    got = await n.run(60)
    assert any("app" in x for x in got), got
    n.disk = 91
    got = await n.run(60)
    assert any("91%" in x for x in got), got
    before = d.posts
    for _ in range(48):
        await n.tick(30)
    assert d.posts - before <= 30  # а само сообщение пробуем раз в час, не каждый проход
    d.answer = lambda _t: None
    got = await n.run(120)
    assert any("md0" in x for x in got), got


async def test_live_alarm_is_repeated_after_an_unclear_attempt(n, monkeypatch):
    """Ответа однажды не было, дальше Telegram лежал: массив все еще сломан - сообщение приходит. Починили -
    старое не повторяем."""
    d = Posts(n.sent)
    monkeypatch.setattr("app.alerts.send_alert", d)
    await n.run(6)
    state = {"n": 0}

    def down(_t):
        state["n"] += 1
        return httpx.ReadTimeout("x") if state["n"] == 1 else httpx.ConnectError("x")

    d.answer = down
    n.raid = 1
    for _ in range(40):
        await n.tick(12)
    d.answer = lambda _t: None
    got = await n.run(90)
    assert sum("md0" in x for x in got) == 1, got
    n.raid = 2
    got = await n.run(60)
    assert len(got) == 1 and got[0].startswith("✅")


async def test_long_outage_ends_with_one_reminder(n, monkeypatch):
    """Канал лежал четверо суток, три беды живы до сих пор: одно сообщение, а не тишина до починки."""
    d = Posts(n.sent)
    monkeypatch.setattr("app.alerts.send_alert", d)
    await n.run(6)
    d.answer = lambda _t: httpx.ConnectError("x")
    n.raid, n.disk, n.docker = 1, 91, "exited"
    for _ in range(4 * 12):
        await n.tick(120)
    before = d.posts
    for _ in range(24):
        await n.tick(30)
    assert d.posts - before <= 40
    d.answer = lambda _t: None
    got = await n.run(240)
    text = "\n".join(got)
    assert "md0" in text and "91%" in text and "app" in text and len(got) <= 2, got
    assert "раньше не доходило, еще не закрыто" in text
    assert await n.run(300) == []


async def test_snooze_lifted_early_releases_the_waiting_alarm(n, monkeypatch):
    d = Posts(n.sent)
    monkeypatch.setattr("app.alerts.send_alert", d)
    await n.run(6)
    d.answer = lambda _t: httpx.ConnectError("x")
    n.raid = 1
    await n.run(30)
    await n.tick(5, snooze_until=n.at + timedelta(hours=8))
    d.answer = lambda _t: None
    assert await n.run(60) == []  # под снузом молчит
    got = await n.tick(5, snooze_until=None)
    got += await n.run(12)
    assert sum("md0" in x for x in got) == 1, got


def test_digest_reads_in_the_order_of_events():
    """"Диск занят на 91%" не стоит над более поздним "диск снова в норме", и наоборот."""
    def msg(text, minute, recovery=False):
        m = alerts.Msg(text, "servers", "", kind="disk", target="web-a", recovery=recovery, line=text)
        m.notice = {"observed_at": (T0 + timedelta(minutes=minute)).isoformat()}
        return m

    fire, back = "⚠️ web-a: диск 91%", "✅ web-a: диск снова в норме"
    assert alerts._digest([msg(fire, 0), msg(back, 5, True)]).split("\n") == [fire, back]
    assert alerts._digest([msg(back, 0, True), msg(fire, 5)]).split("\n") == [back, fire]
    # случилось разом - по важности; критичное из длинной пачки не выпадает
    assert alerts._digest([msg(back, 0, True), msg(fire, 0)]).split("\n") == [fire, back]
    many = [msg(f"✅ {i}", i, True) for i in range(5)] + [msg("🚨 web-a: диск 99%", 9)]
    assert "🚨 web-a: диск 99%" in alerts._digest(many)


@pytest.mark.parametrize("how", ["broker", "list"])
async def test_stuck_queue_of_a_silent_broker_gets_no_recovery(n, how):
    """Очередь не разбирается, алерт открыт, брокер замолчал: ни "снова разбираются", ни вечной тревоги."""
    box = {"off": False, "d": 500}

    def extra(r, ts):
        r["services"][0]["source"] = "rabbitmq"
        q = r["services"][0]["queues"][0]
        if box["off"]:
            if how == "broker":
                r["services"] = []
            else:
                r["services"][0]["queues"] = []
            return
        box["d"] += 5
        q.update(ready=box["d"], consumers=0, delivered=0, published=box["d"])

    n.extra = extra
    await n.run(3, queue_alert_depth=0)
    got = await n.run(90)
    assert len(got) == 1 and "jobs" in got[0], got
    box["off"] = True
    assert await n.run(300) == []

    async def closed():
        async with n.factory() as s:
            return [e.text for e in await s.scalars(select(AlertEvent)) if "закрыто без отбоя" in e.text]

    if how == "list":  # брокер ответил, что очередей нет: ее удалили
        assert len(await closed()) == 1 and "очереди больше нет" in (await closed())[0]
        return
    got = []
    for _ in range(80):
        got += await n.tick(60)
    assert len(got) == 1 and "очереди rabbitmq" in got[0], got  # сутки молчания - сказали об источнике, раз
    assert [t for t in await closed() if "источник молчит" in t]
    box["off"] = False
    got = await n.run(120)
    assert len(got) == 1 and not got[0].startswith("✅"), got  # беда на месте - новая тревога


async def test_unheard_alarm_of_a_silent_source_is_not_recovered(n, monkeypatch):
    """Тревога об очереди не дошла (Telegram лежал), источник молчит четвертые сутки: "восстановилось" было бы
    ложью. Канал вернулся - приходит сама тревога."""
    d = Posts(n.sent)
    monkeypatch.setattr("app.alerts.send_alert", d)
    await n.run(6)
    d.answer = lambda _t: httpx.ConnectError("x")
    n.queue = 500
    await n.run(60)
    n.extra = lambda r, ts: r.update(services=[])
    for _ in range(90):
        await n.tick(60)
    d.answer = lambda _t: None
    got = await n.run(120)
    assert any("jobs" in x for x in got) and not any(x.startswith("✅") for x in got), got
