"""Случайный ход событий: поломки, починки, снуз, заглушки, лежащий Telegram, замолчавший источник. Правило
одно: беда, которая держится дольше выдержки без заглушки при живом источнике и канале, не остается без
сообщения. Зерна постоянные, при падении в ответе - ход событий."""

import random
from datetime import datetime, timedelta

import pytest
from sqlalchemy import select

from app import notification_store
from app.models import NotificationDelivery, NotificationEvent, NotificationStream, Server
from test_alert_mode import node  # noqa: F401 - фикстура
from test_alert_unheard import _repos, Rich, Telegram

pytestmark = pytest.mark.pg

STEP = 6  # минут в тике
TICKS = 130
# вещь: (лента, имя в ней, чем глушат, сколько тиков ждем сообщения)
THINGS = {
    "disk": ("disk", "", ("disk",), 20),
    "raid": ("disk_health", "", ("disk_health",), 20),
    "unit": ("units", "", ("units", "unit:app-worker.service"), 20),
    "container": ("docker_down:app", "", ("docker_down", "docker_down:app"), 20),
    "queue": ("queue:rabbitmq|//jobs", "", ("queue", "qstuck:rabbitmq|//jobs"), 20),
    # имя, о котором уже говорили при открытом алерте, повторяется раз в шесть часов
    "lock a": ("backup_lock", "a", ("backup_lock",), 70),
    "lock b": ("backup_lock", "b", ("backup_lock",), 70),
    "check a": ("backup_check", "a", ("backup_check",), 70),
}


class Walk:
    def __init__(self, n, tg, seed: int, days: bool = False):
        self.days, self.step = days, 30 if days else STEP  # days - суточные снузы сервера, канал и источники целы
        self.n, self.tg, self.rnd, self.box = n, tg, random.Random(seed), {}
        self.broken = dict.fromkeys(THINGS, False)
        self.age = dict.fromkeys(THINGS, 0)  # тиков подряд: сломана, видна, не заглушена, Telegram жив
        self.fine = dict.fromkeys(THINGS, 0)  # тиков цела и не под заглушкой
        self.heard = dict.fromkeys(THINGS, False)
        self.hidden: set[str] = set()  # чьи источники молчат
        self.open: set[str] = set()  # ленты с открытой тревогой
        self.until = n.at  # до этого времени новый снуз не ставим
        self.flap = -999  # тик сообщения "диск скачет через порог, дальше молчу, пока не устаканится"
        self.seen: set[int] = set()
        self.log: list[tuple] = []
        repos = _repos(self.box)

        def extra(r, ts):
            repos(r, ts)
            r["docker"]["containers_complete"] = True
            if "docker" in self.hidden:
                r["docker"].update(containers=[], containers_complete=False)
            r["services"].append({"kind": "rabbitmq", "source": "mq2", "queues": [{"name": "small", "vhost": "/", "ready": 1}]})
            if "queue" in self.hidden:
                r["services"].pop(0)
            if "units" in self.hidden:
                r["extras"].pop("units")
        n.extra = extra

    def put(self) -> None:
        on, n = self.broken, self.n
        n.disk, n.raid, n.unit = 91 if on["disk"] else 40, 1 if on["raid"] else 2, on["unit"]
        n.docker, n.queue = "exited" if on["container"] else "running", 500 if on["queue"] else 0
        self.box.update(lock=[x for x in "ab" if on[f"lock {x}"]], check=["a"] if on["check a"] else [])

    def shake(self, i: int) -> dict:
        """Что меняется на этом тике; поля сервера - то, что нажал человек."""
        rnd, fields = self.rnd, {}
        for k in THINGS:
            if rnd.random() < (0.05 if self.broken[k] and "lock" not in k else 0.025):
                self.broken[k] = not self.broken[k]
                self.log.append((i, k, self.broken[k]))
        if self.days:
            r = rnd.random()
            if self.n.at < self.until:
                return fields
            if r < 0.05:
                self.until = self.n.at + timedelta(hours=30)
                fields["snooze_until"] = self.n.at + timedelta(hours=24, minutes=35)  # тик попадает в его конец
                self.log.append((i, "снуз на сутки"))
            return fields
        if rnd.random() < (0.15 if self.tg.down else 0.02):
            self.tg.down = not self.tg.down
            self.log.append((i, "telegram", not self.tg.down))
        for src in ("docker", "queue", "units"):
            if rnd.random() < (0.1 if src in self.hidden else 0.015):
                self.hidden ^= {src}
                self.log.append((i, src, "молчит" if src in self.hidden else "виден"))
        keys = [k for _s, _n, ks, _t in THINGS.values() for k in ks]
        r = rnd.random()
        if r < 0.03:
            fields["alert_mutes"] = rnd.sample(keys, 2)
        elif r < 0.12:
            fields["alert_mutes"] = []
        elif r < 0.15:
            fields["alert_snoozes"] = {rnd.choice(keys): (self.n.at + timedelta(hours=rnd.choice([1, 3, 8]))).isoformat()}
        elif r < 0.18:
            fields["alert_snoozes"] = {}
        elif r < 0.19:
            fields["snooze_until"] = self.n.at + timedelta(hours=rnd.choice([1, 4]))
        elif r < 0.24:
            fields["snooze_until"] = None
        if fields:
            self.log.append((i, str(fields)))
        return fields

    async def listen(self, i: int) -> set[str]:
        """Учесть дошедшее; вернуть, что сейчас заглушено."""
        async with self.n.factory() as s:
            for e in await s.scalars(select(NotificationEvent).where(NotificationEvent.id.in_(
                    select(NotificationDelivery.event_id).where(NotificationDelivery.status == "confirmed")),
                    NotificationEvent.id.not_in(self.seen or {0})).order_by(NotificationEvent.id)):
                stream = e.payload["message"]["notice"]["stream"].removeprefix("server:1:")
                for k, (own, name, _keys, _t) in THINGS.items():
                    if own != stream:
                        continue
                    if e.phase == "event":
                        self.flap = i
                        self.heard[k] = True
                    elif e.phase == "recovery":
                        self.heard[k] = False
                    elif not name or any(m.split("|")[0] == name for m in e.members):
                        self.heard[k] = True
                self.seen.add(e.id)
            phases = dict((await s.execute(select(NotificationStream.key, NotificationStream.phase))).all())
            self.open = {own for own, *_ in THINGS.values() if phases.get(notification_store.key(f"server:1:{own}")) == "fire"}
            srv = await s.get(Server, 1)
            off = set(srv.alert_mutes or []) | {k for k, v in (srv.alert_snoozes or {}).items()
                                                if datetime.fromisoformat(str(v)) > self.n.at}
            until = srv.snooze_until
        if until is not None and until.replace(tzinfo=self.n.at.tzinfo) > self.n.at:
            return set(THINGS)
        return {k for k, (_s, _n, keys, _t) in THINGS.items() if off & set(keys)}

    async def sent_to(self, bad: list[tuple]) -> str:
        """Лента пропавшей беды: событие, когда, чем кончилась отправка."""
        async with self.n.factory() as s:
            rows = await s.execute(
                select(NotificationEvent.payload, NotificationEvent.phase, NotificationEvent.occurred_at,
                       NotificationDelivery.status, NotificationDelivery.attempts,
                       NotificationDelivery.last_error)
                .outerjoin(NotificationDelivery, NotificationDelivery.event_id == NotificationEvent.id)
                .order_by(NotificationEvent.id))
            own = f"server:1:{THINGS[bad[0][1]][0]}"
            return "\n".join(str(tuple(map(str, x[1:]))) for x in rows if x[0]["message"]["notice"]["stream"] == own)

    async def go(self) -> list[tuple]:
        bad = []
        src = {"container": "docker", "queue": "queue", "unit": "units"}
        for i in range(TICKS):
            fields = self.shake(i)
            self.put()
            await self.n.tick(self.step, **fields)
            muted = await self.listen(i)
            for k, (own, name, _keys, wait) in THINGS.items():
                if self.days:
                    wait = 6 if wait == 20 else 16
                    if k == "disk" and i - self.flap < 24:
                        wait = 16
                elif k == "disk" and i - self.flap < 120:
                    wait = 75  # скачущий молчит шесть часов от последнего захода, потом говорит, если держится
                live = self.broken[k] and k not in muted and not self.tg.down and src.get(k) not in self.hidden
                self.age[k] = self.age[k] + 1 if live else 0
                self.fine[k] = 0 if self.broken[k] else self.fine[k] + (k not in muted)
                # лента закрыта, хотя бы и молча, или имя давно цело: следующая поломка - новая беда. Пока
                # отбоя не было, человек считает вещь сломанной - повторять ему нечего
                if own not in self.open or (name and self.fine[k] > 20):
                    self.heard[k] = False
                if self.age[k] == wait and not self.heard[k]:
                    bad.append((i, k))
        return bad


@pytest.mark.parametrize("seed,days", [(12, False), (24, True), (44, True)])
async def test_no_trouble_stays_unheard(node, monkeypatch, seed, days):  # noqa: F811
    node.__class__ = Rich
    tg = Telegram(node.sent)
    monkeypatch.setattr("app.alerts.send_alert", tg)
    await node.run(6)
    walk = Walk(node, tg, seed, days)
    bad = await walk.go()
    trail = "\n".join(str(x) for x in walk.log if bad and x[0] <= bad[0][0])
    assert not bad, f"{bad}\n{trail}\n{await walk.sent_to(bad)}"
