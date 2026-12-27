"""Молчащий сервер заглушен, а за ним лежат незаглушенные серверы и сайты: одна сводка (app/behind.py)."""
import re
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from sqlalchemy import select

from app import alert_delivery, alerts, behind, checks as checks_exec, collector, parents, settings_store, site_group
from app.config import Settings
from app.models import AlertEvent, Check, CheckIncident, MaintenanceWindow, NotificationEvent, Server, User
from tests.test_alert_delivery import Response, database, http  # noqa: F401

pytestmark = pytest.mark.pg

T0 = datetime(2026, 12, 18, 9, tzinfo=timezone.utc)
SETTINGS = Settings(alert_telegram_token="fixture-bot-token", alert_telegram_chat="-100", alert_flood_threshold=0)
GW = "gw-1"


def plain(text: str) -> str:
    return re.sub(r"<[^>]+>", "", text)


class Net:
    """gw-1 с node-a и node-b за ним и двумя сайтами: site-a - gw-1, site-b - node-a. far - сам по себе."""

    def __init__(self, factory, http):
        self.factory, self.http, self.at, self.down = factory, http, T0, set()
        self.srv: dict[str, int] = {}
        self.chk: dict[str, int] = {}

    async def fill(self):
        async with self.factory() as s:
            for old in await s.scalars(select(Server)):
                await s.delete(old)
            for name in (GW, "node-a", "node-b", "far"):
                row = Server(name=name, token_hash=name, enabled=True, group_name="fixture", backup_not_required=True,
                             last_seen=T0, first_report_at=T0 - timedelta(days=9), created_at=T0 - timedelta(days=9),
                             offline_after_seconds=120, parent_id=self.srv.get(GW) if "node" in name else None)
                s.add(row)
                await s.flush()
                self.srv[name] = row.id
            for name, parent in (("site-a", GW), ("site-b", "node-a")):
                row = Check(name=name, type="http", target=f"https://{name}.example.com", alert_after_failures=2,
                            group_name="fixture", parent_mode="server", parent_server_id=self.srv[parent], last_status="up")
                s.add(row)
                await s.flush()
                self.chk[name] = row.id
            await s.commit()

    async def set(self, name, **fields):
        async with self.factory() as s:
            model, ids = (Server, self.srv) if name in self.srv else (Check, self.chk)
            row = await s.get(model, ids[name])
            for k, v in fields.items():
                setattr(row, k, v)
            await s.commit()

    async def site(self, name, down: bool, fails: int = 2, at=None):
        """Проверка монитора: лежит уже fails раз подряд или работает."""
        await self.set(name, last_status="down" if down else "up", consecutive_fails=fails if down else 0)
        async with self.factory() as s:
            inc = await s.scalar(select(CheckIncident).where(CheckIncident.check_id == self.chk[name],
                                                             CheckIncident.ended_at.is_(None)))
            if down and inc is None:
                s.add(CheckIncident(check_id=self.chk[name], status="down", started_at=at or self.at))
            elif not down and inc is not None:
                inc.ended_at = self.at
            await s.commit()

    async def tick(self, minutes: int = 3) -> list[tuple[str, dict]]:
        self.at += timedelta(minutes=minutes)
        async with self.factory() as s:
            for name, sid in self.srv.items():
                if name not in self.down and (row := await s.get(Server, sid)) is not None:
                    row.last_seen = self.at
            await s.commit()
        start = len(self.http.calls)
        await collector.evaluate_servers(self.factory, SETTINGS, self.at)
        async with self.factory() as s:
            cfg = await settings_store.get_alert_config(s, SETTINGS)
        await alert_delivery.drain(self.factory, cfg, self.at)
        return [(url.rsplit("/", 1)[1], p) for url, p in self.http.calls[start:]
                if url.endswith(("/sendMessage", "/editMessageText"))]

    async def run(self, ticks: int = 4) -> list[tuple[str, str]]:
        out = []
        for _ in range(ticks):
            out += [(m, plain(p["text"])) for m, p in await self.tick()]
        return out

    async def groups(self) -> dict:
        async with self.factory() as s:
            return await site_group.load(s, site_group.BEHIND_KEY)

    async def rows(self, model):
        async with self.factory() as s:
            return list(await s.scalars(select(model).order_by(model.id)))

    async def fall(self, *names, sites=("site-a", "site-b")):
        self.down |= set(names or (GW, "node-a", "node-b"))
        for name in sites:
            await self.site(name, True)


@pytest.fixture
async def net(database, http, monkeypatch):  # noqa: F811
    async def nobody(*_a, **_kw):
        return None

    async def lookup(_host):
        return frozenset({"203.0.113.7"})

    monkeypatch.setattr(http, "calls", [])
    monkeypatch.setattr("app.liveness.check", nobody)
    monkeypatch.setattr(parents, "_lookup", lookup)
    monkeypatch.setattr(collector, "_PANEL_STARTED", T0 - timedelta(days=1))
    out = Net(database[0], http)
    await out.fill()
    await out.tick()
    await out.set(GW, alert_mutes=["offline"])
    yield out


async def test_one_summary_one_recovery(net):
    """Главное: одно сообщение с молчащим сервером, числом и именами; дальше тишина; один отбой."""
    await net.fall()
    got = await net.run(8)
    assert got == [("sendMessage", f"🔴📡 {GW}\n"
                    "Не на связи (алерт заглушен), за ним недоступны 2 сервера и 2 сайта\n"
                    "Серверы: node-a, node-b\nСайты: site-a, site-b")]
    # в истории - по строке на упавшего, со своей группой и без имени молчащего
    events = await net.rows(AlertEvent)
    assert len(events) == 4 and all(GW not in e.text for e in events)
    net.down.clear()
    await net.site("site-a", False)
    await net.site("site-b", False)
    got = await net.run(6)
    assert got == [("sendMessage", f"✅ {GW}: за ним снова доступны 2 сервера и 2 сайта\n"
                    "Серверы: node-a, node-b\nСайты: site-a, site-b")]
    assert await net.groups() == {}
    # следующая авария - снова одно сообщение
    await net.fall()
    assert [m for m, _ in await net.run()] == ["sendMessage"]


async def test_without_the_mute_everything_is_as_before(net):
    await net.set(GW, alert_mutes=[])
    await net.fall()
    got = await net.run(6)
    assert len(got) == 1 and "заглушен" not in got[0][1] and "node-a" in got[0][1]


async def test_only_what_is_behind_the_silent_one(net):
    """Заглушенный молчит, за ним все работает: ничего. Лег посторонний - его обычный алерт."""
    await net.fall(GW, sites=())
    assert await net.run() == []
    await net.fall("far", sites=())
    got = await net.run()
    assert len(got) == 1 and "far" in got[0][1] and "заглушен" not in got[0][1]


async def test_new_ones_edit_the_message(net):
    await net.fall(GW, "node-a", sites=())
    first = await net.run()
    assert [m for m, _ in first] == ["sendMessage"] and "недоступен 1 сервер\nСерверы: node-a" in first[0][1]
    await net.fall("node-b", sites=("site-a",))
    got = await net.run()
    assert got and {m for m, _ in got} == {"editMessageText"}  # сайт дошел до порога раньше сервера
    assert "2 сервера и 1 сайт\nСерверы: node-a, node-b\nСайты: site-a" in got[-1][1]


async def test_deleted_message_is_replaced_by_a_new_one(net):
    await net.fall(GW, "node-a", sites=())
    await net.run()

    def gone(url, _payload):
        if url.endswith("/editMessageText"):
            return Response({"ok": False, "description": "Bad Request: message to edit not found"}, 400)
        return Response({"ok": True, "result": {"message_id": 900}})

    net.http.answer = gone
    await net.fall("node-b", sites=())
    got = await net.run()
    assert [m for m, _ in got] == ["editMessageText", "sendMessage"]
    assert "node-a, node-b" in got[-1][1]
    (group,) = (await net.groups()).values()
    assert [r["id"] for r in group["msgs"]] == [900]


async def test_names_are_cut_and_counted(net):
    async with net.factory() as s:
        for i in range(5):
            s.add(Check(name=f"t-{i}", type="http", target=f"https://t-{i}.example.com", last_status="down",
                        alert_after_failures=1, consecutive_fails=3, parent_mode="server",
                        parent_server_id=net.srv[GW]))
        await s.commit()
    await net.fall(GW, sites=())
    got = await net.run()
    assert len(got) == 1 and got[0][1].endswith("за ним недоступны 5 сайтов\nСайты: t-0, t-1, t-2 и еще 2")


# --- родитель вернулся, а за ним лежит ---

async def test_parent_is_back_and_a_server_still_lies(net):
    """Дальше обычный алерт этого сервера, а об остальных - отбой сводки без него."""
    await net.fall(GW, "node-a", "node-b", sites=())
    assert len(await net.run()) == 1
    net.down = {"node-b"}
    got = [t for _, t in await net.run(8)]
    own = [t for t in got if "node-b" in t]
    assert len(own) == 1 and own[0].startswith("🔴📡 node-b") and "заглушен" not in own[0]
    assert [t for t in got if t not in own] == [f"✅ {GW}: за ним снова доступен 1 сервер\nСерверы: node-a"]
    net.down.clear()
    got = [t for _, t in await net.run()]
    assert len(got) == 1 and got[0].startswith("✅ node-b")


async def test_parent_is_back_and_a_site_still_lies(net):
    await net.fall(GW, sites=("site-a",))
    assert len(await net.run()) == 1
    net.down.clear()
    assert await net.run(1) == []  # сайт лежит: ждем его алерта
    async with net.factory() as s:
        inc = await s.scalar(select(CheckIncident).where(CheckIncident.ended_at.is_(None)))
        row = await s.get(Check, net.chk["site-a"])
        pending = [collector.Pending("bad", row.name, "down", "HTTP 503", inc.id, row.id, None)]
    start, ticks = len(net.http.calls), 0
    while len(net.http.calls) == start and ticks < 10:  # первые минуты после возврата сервера сайт ждет его
        await net.tick()
        await collector._send_alerts(net.factory, SETTINGS, pending, net.at)
        ticks += 1
    assert "site-a" in plain(net.http.calls[start][1]["text"])
    assert await net.run() == [] and await net.groups() == {}


async def test_never_ending_wait_is_dropped(net):
    """Родитель вернулся, свой алерт не приходит и сайт не поднялся: сводка не висит вечно."""
    await net.fall(GW, sites=("site-a",))
    await net.run()
    net.down.clear()
    assert await net.run(25) == [] and await net.groups() == {}


async def test_recovery_behind_a_still_silent_parent_settles(net, monkeypatch):
    """Родитель молчит дальше, а сервер за ним вернулся: отбой после выдержки, мигание его не дает."""
    monkeypatch.setattr(collector, "_SETTLE_S", 900)
    await net.fall(GW, "node-a", sites=())
    await net.run()
    net.down = {GW}
    assert await net.run(2) == []
    net.down.add("node-a")
    assert await net.run(2) == []
    net.down = {GW}
    got = await net.run(8)
    assert got == [("sendMessage", f"✅ {GW}: за ним снова доступен 1 сервер\nСерверы: node-a")]


# --- настройки каждого упавшего ---

@pytest.mark.parametrize("fields", [
    {"alert_mutes": ["offline"]}, {"snooze_until": T0 + timedelta(days=1)},
    {"alert_snoozes": {"offline": (T0 + timedelta(days=1)).isoformat()}},
    {"known_issues": {"offline": {"text": "диск", "by": "ops", "at": T0.isoformat(), "until": None, "level": 2, "sig": None}}},
    {"enabled": False},
])
async def test_server_settings_are_respected(net, fields):
    await net.set("node-a", **fields)
    await net.fall(sites=())
    got = await net.run(6)
    assert len(got) == 1 and "1 сервер\nСерверы: node-b" in got[0][1]


@pytest.mark.parametrize("fields", [
    {"alert_mutes": ["down"]}, {"snooze_until": T0 + timedelta(days=1)}, {"enabled": False},
    {"known_issue": {"text": "переезд", "by": "ops", "at": T0.isoformat(), "until": None}},
])
async def test_site_settings_are_respected(net, fields):
    await net.set("site-a", **fields)
    await net.set("site-b", parent_server_id=net.srv[GW])
    await net.fall(GW)
    got = await net.run(6)
    assert len(got) == 1 and "1 сайт\nСайты: site-b" in got[0][1]


async def test_threshold_before_the_alert(net):
    await net.fall(GW, sites=())
    await net.site("site-a", True, fails=1)  # порог 2
    assert await net.run() == []
    await net.site("site-a", True, fails=2)
    assert len(await net.run()) == 1
    # сервер: выдержка своя
    await net.set("node-a", offline_after_seconds=3600)
    await net.fall("node-a", sites=())
    assert await net.run() == []


async def test_maintenance_of_a_member(net):
    async with net.factory() as s:
        s.add(MaintenanceWindow(title="w", server_ids=[net.srv["node-a"]], check_ids=[net.chk["site-a"]],
                                starts_at=T0 - timedelta(hours=1), ends_at=T0 + timedelta(hours=9)))
        await s.commit()
    await net.fall()
    got = await net.run()
    # site-b стоит за node-a: окно действует и на него
    assert len(got) == 1 and got[0][1].endswith("за ним недоступен 1 сервер\nСерверы: node-b")


@pytest.mark.parametrize("patch, left", [
    ({"servers": {"offline": {"enabled": False}}}, "Сайты: site-a, site-b"),
    ({"sites": {"down": {"enabled": False}}}, "Серверы: node-a, node-b"),
])
async def test_rules(net, monkeypatch, patch, left):
    for part, name in (("servers", "get_server_alert_rules"), ("sites", "get_site_alert_rules")):
        real = getattr(settings_store, name)

        async def rules(session, real=real, part=part):
            out = await real(session)
            for key, fields in patch.get(part, {}).items():
                out[key] = {**out[key], **fields}
            return out

        monkeypatch.setattr(settings_store, name, rules)
    await net.fall()
    got = await net.run()
    assert len(got) == 1 and got[0][1].endswith("\n" + left) and got[0][1].count("\n") == 2


@pytest.mark.parametrize("mode", ["dev", "critical"])
async def test_quiet_modes_still_tell_an_outage(net, mode):
    """Недоступный сервер - авария в любом режиме, сайты режим сервера не касается."""
    for name in (GW, "node-a", "node-b"):
        await net.set(name, alert_mode=mode)
    await net.fall()
    got = await net.run(6)
    assert len(got) == 1 and "2 сервера и 2 сайта" in got[0][1]


async def test_mute_of_a_member_while_the_summary_is_open(net):
    """Заглушили упавшего: из сводки выбывает молча, отбой - об оставшихся."""
    await net.fall(sites=())
    await net.run()
    await net.set("node-a", alert_mutes=["offline"])
    assert await net.run() == []
    net.down.clear()
    assert [t for _, t in await net.run()] == [f"✅ {GW}: за ним снова доступен 1 сервер\nСерверы: node-b"]


# --- кто что видит ---

async def test_people_see_only_their_names(net):
    """Чаты по группам и личные чаты: только свои серверы и сайты, чужой молчащий не назван."""
    await net.set("node-b", group_name="other")
    await net.set("site-a", group_name="other")
    async with net.factory() as s:
        await settings_store.set_routes(s, {"main": "all", "chats": [
            {"name": "other", "chat": "-200", "server_groups": ["other"], "check_groups": []}]})
        for i, (sections, groups, checks) in enumerate((([], [], []), (["servers"], ["other"], []),
                                                        (["sites"], [], ["fixture"]), (["servers"], ["none"], []))):
            s.add(User(username=f"u{i}", password_hash="fixture", role="viewer", sections=sections,
                       server_groups=groups, site_groups=checks, tg_alerts=True, tg_chat_id=str(500 + i)))
        await s.commit()
    await net.fall()
    texts: dict[str, list[str]] = {}
    for _ in range(4):
        for _m, p in await net.tick():
            texts.setdefault(str(p["chat_id"]), []).append(plain(p["text"]))
    assert set(texts) == {"-100", "-200", "500", "501", "502"} and all(len(v) == 1 for v in texts.values())
    assert "2 сервера и 2 сайта" in texts["-100"][0] and texts["500"] == texts["-100"]
    hidden = "🔴📡 Сервер не из ваших групп\nНе на связи (алерт заглушен), за ним "
    assert texts["-200"] == texts["501"] == [hidden + "недоступен 1 сервер\nСерверы: node-b"]
    assert texts["502"] == [hidden + "недоступен 1 сайт\nСайты: site-b"]
    # правка и отбой - с теми же правами
    net.down.clear()
    await net.site("site-a", False)
    await net.site("site-b", False)
    back: dict[str, str] = {}
    for _ in range(4):
        for _m, p in await net.tick():
            back[str(p["chat_id"])] = plain(p["text"])
    assert back["501"] == "✅ Сервер не из ваших групп: за ним снова доступен 1 сервер\nСерверы: node-b"
    assert GW in back["-100"] and set(back) == set(texts)


async def test_edit_keeps_the_rights_and_reaches_personal_chats(net):
    await net.set("node-b", group_name="other")
    async with net.factory() as s:
        s.add(User(username="u", password_hash="fixture", role="viewer", sections=["servers"], server_groups=["fixture"],
                   tg_alerts=True, tg_chat_id="500"))
        await s.commit()
    await net.fall(GW, "node-a", sites=())
    await net.run()
    async with net.factory() as s:
        s.add(Server(name="node-c", token_hash="c", enabled=True, group_name="fixture", last_seen=T0,
                     first_report_at=T0 - timedelta(days=9), created_at=T0 - timedelta(days=9),
                     offline_after_seconds=120, parent_id=net.srv[GW]))
        await s.commit()
    net.down.add("node-b")
    got = {str(p["chat_id"]): (m, plain(p["text"])) for _ in range(4) for m, p in await net.tick()}
    assert got["-100"][0] == got["500"][0] == "editMessageText"
    assert "3 сервера" in got["-100"][1] and "node-b" in got["-100"][1]
    assert "Серверы: node-a, node-c" in got["500"][1] and "node-b" not in got["500"][1]


# --- как заглушен родитель ---

@pytest.mark.parametrize("fields", [
    {"alert_mutes": [], "snooze_until": T0 + timedelta(days=1)},
    {"alert_mutes": [], "alert_snoozes": {"offline": (T0 + timedelta(days=1)).isoformat()}},
    {"alert_mutes": [], "known_issues": {"offline": {"text": "x", "by": "ops", "at": T0.isoformat(), "until": None,
                                                    "level": 2, "sig": None}}},
])
async def test_any_silence_about_the_parent_only(net, fields):
    """Снуз сервера, снуз вида и известная проблема - про сам сервер: за ним скажут сводкой."""
    await net.set(GW, **fields)
    await net.fall()
    got = await net.run()
    assert len(got) == 1 and "2 сервера и 2 сайта" in got[0][1]


async def test_parent_under_maintenance_keeps_everything_quiet(net):
    async with net.factory() as s:
        s.add(MaintenanceWindow(title="w", server_ids=[net.srv[GW]], check_ids=[], verify=False,
                                starts_at=T0 - timedelta(hours=1), ends_at=T0 + timedelta(hours=9)))
        await s.commit()
    await net.fall()
    assert await net.run(6) == [] and await net.groups() == {}


async def test_unwatched_parent_does_not_hold_the_rest(net):
    """Снят с наблюдения: не считается молчащим, стоящие за ним алертят сами."""
    await net.set(GW, enabled=False)
    await net.fall(sites=())
    got = await net.run()
    assert got and all("заглушен" not in t for _, t in got)
    assert {"node-a", "node-b"} <= set(re.findall(r"node-\w", " ".join(t for _, t in got)))


async def test_mute_after_the_alert_does_not_repeat_it(net):
    """О сервере уже сказали вместе с его сайтами, потом заглушили: сводки о том же нет, о новом есть."""
    await net.set(GW, alert_mutes=[])
    await net.fall(GW, "node-a", sites=())
    assert len(await net.run()) == 1
    await net.set(GW, alert_mutes=["offline"])
    assert await net.run() == []
    await net.fall("node-b", sites=())
    got = await net.run()
    assert len(got) == 1 and "1 сервер\nСерверы: node-b" in got[0][1]


async def test_mute_is_lifted_while_the_summary_is_open(net):
    """Заглушку сняли: приходит обычный "не на связи" с теми же именами, отбой один - его."""
    await net.fall(sites=())
    await net.run()
    await net.set(GW, alert_mutes=[])
    got = await net.run()
    assert len(got) == 1 and "заглушен" not in got[0][1] and await net.groups() == {}
    net.down.clear()
    assert len([t for _, t in await net.run() if t.startswith("✅")]) == 1


async def test_chain_gives_one_summary_at_the_root(net):
    """gw-1 <- node-a (тоже заглушен) <- node-b, site-b: одна сводка у gw-1."""
    await net.set("node-b", parent_id=net.srv["node-a"])
    await net.set("node-a", alert_mutes=["offline"])
    await net.fall()
    got = await net.run(6)
    assert got == [("sendMessage", f"🔴📡 {GW}\n"
                    "Не на связи (алерт заглушен), за ним недоступны 1 сервер и 2 сайта\n"
                    "Серверы: node-b\nСайты: site-a, site-b")]


def test_parents_in_a_ring_do_not_hang():
    assert behind.chain(1, {1: 2, 2: 1}, {1, 2}, set()) == [1, 2]
    assert behind.chain(1, {1: 2}, {1}, set()) == [1]
    assert behind.chain(1, {1: 2}, {1}, {2}) == []


# --- повтор, рестарт, обновление ---

async def test_upgrade_during_a_long_outage(net):
    """База, где заглушенный молчит вторые сутки: одна сводка, а не по одной на тик."""
    await net.fall()
    for name in (GW, "node-a", "node-b"):
        await net.set(name, last_seen=T0 - timedelta(days=2))
    assert [m for m, _ in await net.run(10)] == ["sendMessage"]


async def test_repeated_tick_and_restart_before_delivery(net, monkeypatch):
    """Принято в очередь и панель упала до отправки: новый процесс шлет одно, повтор того же тика - ничего."""
    async def crashed(*_a, **_kw):
        return None

    real = alert_delivery.drain
    monkeypatch.setattr(alert_delivery, "drain", crashed)
    await net.fall()
    await net.run()
    for _ in range(3):
        await net.tick(0)
    assert net.http.sent() == [] and len(await net.rows(NotificationEvent)) == 4
    monkeypatch.setattr(alert_delivery, "drain", real)
    await net.run()
    assert len(net.http.sent()) == 1
    assert len(await net.rows(NotificationEvent)) == 4


async def test_state_and_events_commit_together(net, monkeypatch):
    """Запись состояния сорвалась: событий тоже нет, следующий тик говорит один раз."""
    await net.fall()
    real = behind._store
    broken = [True]

    async def store(session, changes):
        await real(session, changes)
        if broken[0]:
            raise RuntimeError("fixture: storage failed")

    monkeypatch.setattr(behind, "_store", store)
    assert await net.run(2) == [] and await net.rows(NotificationEvent) == [] and await net.groups() == {}
    broken[0] = False
    assert [m for m, _ in await net.run()] == ["sendMessage"]


async def test_not_right_after_start_and_not_without_a_channel(net, monkeypatch):
    await net.fall()
    monkeypatch.setattr(collector, "_PANEL_STARTED", net.at + timedelta(minutes=3))
    await net.tick()
    assert net.http.sent() == [] and await net.groups() == {}


async def test_edit_uses_only_its_own_copy(net):
    """Личный бот и общий пишут в один чат: каждый правит свое сообщение."""
    row = {"recipient_key": "me", "target": {"chat": "5"}}
    msg = alerts.Msg("x")
    msg.notice = {"edit_group": "sp-1"}
    async with net.factory() as s:
        await site_group.save(s, {"sp-1": {"members": {}, "msgs": [{"chat": "5", "id": 1, "to": "other"}]}},
                              site_group.BEHIND_KEY)
        await s.commit()
    cfg = {"telegram_chat": "5", "telegram_token": "fixture-bot-token", "telegram_api": ""}
    assert await alert_delivery._edit_group(net.factory, cfg, [(row, msg, cfg)], msg) is None


# --- шлюз объявлен раньше, чем заглушен -------------------------------------------------------------

@pytest.mark.parametrize("what", ["site", "server"])
@pytest.mark.parametrize("how", ["mute", "snooze", "known"])
async def test_first_to_fall_after_the_gateway_was_told(net, how, what):
    """Шлюз упал один, о нем сказали, потом его заглушили. Первое, что упало за ним позже, не теряется."""
    await net.set(GW, alert_mutes=[])
    await net.fall(GW, sites=())
    assert len(await net.run(6)) == 1
    await net.set(GW, **{"mute": {"alert_mutes": ["offline"]}, "snooze": {"snooze_until": net.at + timedelta(days=3)},
                         "known": {"known_issues": {"offline": {"text": "x", "by": "ops", "at": net.at.isoformat(),
                                                                "until": None, "level": 2, "sig": None}}}}[how])
    assert await net.run(6) == []
    await net.fall(*(["node-a"] if what == "server" else [GW]), sites=("site-a",) if what == "site" else ())
    got = await net.run(20)
    assert len(got) == 1 and ("node-a" if what == "server" else "site-a") in got[0][1], got
    net.down.clear()
    await net.site("site-a", False)
    back = await net.run(8)
    assert sum("снова доступен" in t for _m, t in back) == 1, back


@pytest.mark.parametrize("what", ["site", "server"])
async def test_named_in_the_alert_then_back_then_down_again(net, what):
    """Названное в тревоге шлюза поднялось и упало снова: это новость, шлюз уже заглушен."""
    await net.set(GW, alert_mutes=[])
    await net.fall(GW, *(["node-a"] if what == "server" else []), sites=("site-a",) if what == "site" else ())
    first = await net.run(6)
    assert len(first) == 1 and ("node-a" if what == "server" else "site-a") in first[0][1]
    await net.set(GW, alert_mutes=["offline"])
    assert await net.run(20) == []  # названо там же, сводки о нем нет
    net.down.discard("node-a")
    await net.site("site-a", False)
    assert await net.run(40) == []
    await net.fall(GW, *(["node-a"] if what == "server" else []), sites=("site-a",) if what == "site" else ())
    got = await net.run(20)
    assert len(got) == 1 and "за ним недоступен" in got[0][1], got


async def test_switched_off_rule_is_the_same_as_a_mute(net, monkeypatch):
    """Правило "недоступен" выключено: о шлюзе не скажут, а сайты за ним не должны пропасть молча."""
    real = settings_store.get_server_alert_rules

    async def rules(session):
        out = await real(session)
        return {**out, "offline": {**out["offline"], "enabled": False}}

    monkeypatch.setattr(settings_store, "get_server_alert_rules", rules)
    await net.set(GW, alert_mutes=[])
    await net.fall()
    got = await net.run(8)
    assert len(got) == 1 and "2 сайта" in got[0][1], got


@pytest.mark.parametrize("minutes", [90, 300])
async def test_older_summary_does_not_follow_a_newer_one(net, minutes):
    """Telegram лежал, пока за шлюзом падали один за другим. Придет одна полная сводка, и старая, где
    меньше имен, следом за ней не идет. Отбой - один, обо всех."""
    down = {"on": True}

    def answer(_url, _payload):
        if down["on"]:
            raise httpx.ConnectError("x")
        net.http.next_id += 1
        return Response({"ok": True, "result": {"message_id": net.http.next_id}})

    net.http.answer = staticmethod(answer)
    try:
        await net.fall(GW, "node-a", sites=("site-a",))
        await net.run(30)
        net.down.add("node-b")
        await net.run(minutes // 3)
        down["on"] = False
        got = await net.run(60)
        assert len(got) == 1 and "2 сервера и 1 сайт" in got[0][1], got
        net.down.clear()
        await net.site("site-a", False)
        back = await net.run(20)
        assert len(back) == 1 and "снова доступны 2 сервера и 1 сайт" in back[0][1], back
        assert "Раньше не сообщали" not in back[0][1]
        async with net.factory() as s:
            assert len(list(await s.scalars(select(AlertEvent).where(AlertEvent.text.like("%Не на связи%"))))) == 2
    finally:
        net.http.answer = None


async def test_site_behind_a_silent_server_is_not_repeated_after_restart(net, monkeypatch):
    """О молчащем сервере и его сайте сказали. Панель перезапустили: повтора о сайте нет. Сервер вернулся, а
    сайт так и лежит - о нем скажут."""
    await net.set(GW, alert_mutes=[])
    net.down |= {GW}

    async def site() -> None:
        pending = []
        async with net.factory() as s:
            await collector.record_outcome(s, await s.get(Check, net.chk["site-a"]),
                                           checks_exec.CheckOutcome("down", message="timeout"), net.at, pending)
            await s.commit()
        await collector._send_site_batch(net.factory, SETTINGS, pending, net.at)
        async with net.factory() as s:
            cfg = await settings_store.get_alert_config(s, SETTINGS)
        await alert_delivery.drain(net.factory, cfg, net.at)

    def said(start: int) -> list[str]:
        return [p["text"] for u, p in net.http.calls[start:] if u.endswith("/sendMessage")]

    for _ in range(4):
        await net.tick()
        await site()
    assert any("gw" in x or GW in x for x in said(0)), said(0)
    n = len(net.http.calls)
    net.at += timedelta(minutes=1)
    monkeypatch.setattr(collector, "_PANEL_STARTED", net.at)
    await site()
    for _ in range(3):
        await net.tick()
        await site()
    assert said(n) == []
