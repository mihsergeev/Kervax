"""Ни одна беда не остается неуслышанной: накопленное под снузом, замолчавший источник, лежащий Telegram,
общий сбой приема, мигающий сосед по списку. Молчаливое закрытие и "уже сказано" - только о том, что
человек действительно получил."""

from datetime import timedelta

import pytest
from sqlalchemy import select

from app.models import AlertEvent, NotificationEvent
from test_alert_mode import Node, node  # noqa: F401 - фикстура

pytestmark = pytest.mark.pg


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
    for _ in range(40):
        quiet += await n.tick(30)
    n.at = until - timedelta(minutes=40)
    quiet += await n.run(90)
    assert quiet == [] and "" in (await n.state())["mute_over"]  # снуз кончился и держится сам
    n.unit = True
    out = await n.run(60)
    for _ in range(48):
        out += await n.tick(30)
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
            r["docker"]["containers"].append({"name": "mq", "state": "running", "restarts": 0, "policy": "always"})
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
    """Брокер молчал неделю и вернулся с переполненной очередью: о ней скажут снова."""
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
    assert out == [] and (await n.state()).get("queues") == {}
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
