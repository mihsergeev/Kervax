"""Чаты по группам: алерты выбранных групп серверов и сайтов идут в свои чаты."""
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app import alert_delivery, alerts, collector, notification_store, settings_store, tg_bot
from app.models import Check, NotificationDelivery, Server, TgAlert


class _Resp:
    def __init__(self, data, code=200):
        self._data, self.status_code = data, code

    def json(self):
        return self._data

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class FakeTG:
    calls: list = []
    broken: set = set()  # 400: чат отказал навсегда (не найден, бот удален)
    down: set = set()  # 502: сбой Telegram, повторится на следующем тике
    next_id = 100

    def __init__(self, *a, **k):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def post(self, url, json=None):
        method = url.rsplit("/", 1)[1]
        if method == "sendMessage" and str(json.get("chat_id")) in FakeTG.broken:
            return _Resp({"ok": False}, 400)
        if method == "sendMessage" and str(json.get("chat_id")) in FakeTG.down:
            return _Resp({"ok": False}, 502)
        FakeTG.calls.append((method, json))
        FakeTG.next_id += 1
        return _Resp({"ok": True, "result": {"message_id": FakeTG.next_id}})

    @classmethod
    def sent(cls) -> list[tuple[str, str]]:
        return [(str(j["chat_id"]), j["text"]) for m, j in cls.calls if m == "sendMessage"]

    @classmethod
    def to(cls, chat: str) -> list[str]:
        return [t for c, t in cls.sent() if c == chat]


@pytest.fixture
def tg(monkeypatch):
    FakeTG.calls, FakeTG.broken, FakeTG.down, FakeTG.next_id = [], set(), set(), 100
    monkeypatch.setattr("app.alerts.httpx.AsyncClient", FakeTG)
    return FakeTG


ROUTE = {"name": "CS-deploy", "chat": "-200", "server_groups": ["web"], "site_groups": ["shop"]}


def _cfg(main="all", **kw):
    return {"telegram_token": "T", "telegram_chat": "-100", "telegram_api": "", "webhook": "",
            "tg_buttons": False, "tz": "Europe/Moscow", "flood_threshold": 6,
            "routes": {"main": main, "chats": [ROUTE]}, **kw}


def _srv(name, group, kind="disk", *, sid=1):
    return collector._server_alert_text(kind, name, "занят на 92%", group=group, ref=f"srv:{sid}")


def _site(name, group):
    return alerts.Msg(f"🔴 {name} — недоступен", "sites", group, "bad", name)


def _factory(client):
    return client._transport.app.state.session_factory  # noqa: SLF001


async def test_group_alerts_go_to_their_chat(client, tg):
    """Основной чат получает все, чат по группам - только свои группы серверов и сайтов."""
    msgs = [_srv("web-a", "web"), _srv("infra-a", "infra"), _site("shop", "shop"),
            _site("blog", "blog"), alerts.Msg("⚠️ панель: общий алерт")]
    assert await alerts.dispatch(_cfg(), True, msgs, 0, parse_mode="HTML")
    assert len(tg.to("-100")) == 5
    route = tg.to("-200")
    assert len(route) == 2 and "web-a" in route[0] and "shop" in route[1]


async def test_main_gets_only_the_rest(client, tg):
    """main=rest: в основной чат - только то, что не ушло в чаты по группам."""
    msgs = [_srv("web-a", "web"), _srv("infra-a", "infra"), _srv("lone-a", ""), _site("shop", "shop")]
    assert await alerts.dispatch(_cfg("rest"), True, msgs, 0, parse_mode="HTML")
    main = tg.to("-100")
    assert len(main) == 2 and "infra-a" in main[0] and "lone-a" in main[1]
    assert len(tg.to("-200")) == 2


async def test_broken_route_falls_back_to_main_without_retry(client, tg):
    """Чат по группам не принял: сообщение в основном чате с припиской, повтора нет (иначе
    основной чат получал бы его каждый цикл), а ошибка видна в настройках."""
    f = _factory(client)
    async with f() as session:
        server = Server(name="web-a", token_hash="fixture-route-source", enabled=True, group_name="web")
        session.add(server)
        await session.commit()
        sid = server.id
    now = datetime.now(timezone.utc)
    tg.broken = {"-200"}
    ok = await alerts.dispatch(_cfg("rest"), True, [_srv("web-a", "web", sid=sid)], 0, parse_mode="HTML",
                               session_factory=f, now=now)
    assert not ok and tg.to("-100") == []
    async with f() as s:
        jobs = list(await s.scalars(select(NotificationDelivery).order_by(NotificationDelivery.id)))
        assert jobs[0].status == "rejected" and jobs[0].last_error
        assert jobs[1].status == "pending" and jobs[1].target["route"] == "fallback"
        rejected_id = jobs[0].id
    # Permanent group rejection queues an independent main job for the next drain.
    await alert_delivery.drain(f, _cfg("rest"), now + timedelta(seconds=1))
    main = tg.to("-100")
    assert len(main) == 1 and "web-a" in main[0] and "чат группы отклонил" in main[0]
    assert await alerts.dispatch(_cfg("rest"), True, [_srv("web-a", "web", sid=sid)], 0,
                                 session_factory=f, now=now + timedelta(seconds=2))
    assert len(tg.to("-100")) == 1
    # Rejected jobs remain visible and require explicit retry after route repair.
    tg.broken = set()
    assert await notification_store.retry(f, [rejected_id], now + timedelta(minutes=1)) == [rejected_id]
    await alert_delivery.drain(f, _cfg("rest"), now + timedelta(minutes=1))
    async with f() as s:
        assert all(job.status == "confirmed" and not job.last_error
                   for job in await s.scalars(select(NotificationDelivery)))
    assert len(tg.to("-200")) == 1 and len(tg.to("-100")) == 1


async def test_broken_route_no_second_copy_when_main_has_it(client, tg):
    tg.broken = {"-200"}
    assert await alerts.dispatch(_cfg("all"), True, [_srv("web-a", "web")], 0)
    assert len(tg.to("-100")) == 1 and "не дошло" not in tg.to("-100")[0]


async def test_broken_main_is_retried(client, tg):
    # сбой Telegram (5xx), а не отказ навсегда: 400 повтора больше не вызывает (test_alert_transport)
    tg.down = {"-100"}
    assert not await alerts.dispatch(_cfg("rest"), True, [_srv("infra-a", "infra")], 0)
    # то, что принял чат по группам, считается доставленным, но основной сбоит - повтор
    assert not await alerts.dispatch(_cfg("all"), True, [_srv("web-a", "web")], 0)
    assert len(tg.to("-200")) == 1


async def test_digest_per_chat(client, tg):
    msgs = [_srv(f"web-{i}", "web", k) for i, k in enumerate(("disk", "cpu", "mem"))] + [_srv("infra-a", "infra")]
    assert await alerts.dispatch(_cfg("rest"), True, msgs, 3, parse_mode="HTML")
    route = tg.to("-200")
    assert len(route) == 1 and len(route[0].split("\n")) == 3 and "алерт" not in route[0].split("\n")[0]
    main = tg.to("-100")
    assert len(main) == 1 and "infra-a" in main[0]


async def test_buttons_work_in_route_chat(client, tg):
    """Кнопки под алертом в чате по группам: отправка записана, нажатие оттуда принимается."""
    f = _factory(client)
    async with f() as s:
        srv = Server(name="web-a", token_hash="x", enabled=True, group_name="web")
        s.add(srv)
        await s.commit()
        sid = srv.id
    fire = collector._server_alert_text("disk", "web-a", "92%", group="web", ref=f"srv:{sid}")
    cfg = _cfg("rest", tg_buttons=True)
    assert await alerts.dispatch(cfg, True, [fire], 6, parse_mode="HTML", session_factory=f)
    async with f() as s:
        row = (await s.scalars(select(TgAlert))).one()
    assert [m["chat"] for m in row.messages] == ["-200"]
    cq = {"id": "q1", "data": f"kx:{row.id}:ak", "from": {"id": 555, "username": "petya"},
          "message": {"chat": {"id": -200}, "message_id": row.messages[0]["id"]}}
    await tg_bot.handle_callback(f, cfg, cq, datetime.now(timezone.utc))
    async with f() as s:
        row = await s.get(TgAlert, row.id)
    assert row.acked_by == "@petya"


async def test_bot_commands_in_route_chat(client, tg):
    """/status в чате по группам - только про его группы; /id отвечает в любом чате."""
    f = _factory(client)
    async with f() as s:
        s.add(Server(name="web-a", token_hash="x", enabled=True, group_name="web",
                     alert_state={"disk": 2}))
        s.add(Server(name="infra-a", token_hash="y", enabled=True, group_name="infra",
                     alert_state={"disk": 2}))
        s.add(Check(name="blog", type="http", target="https://blog.example.com", last_status="down",
                    group_name="blog"))
        await s.commit()
    cfg = _cfg()
    now = datetime.now(timezone.utc)
    await tg_bot.handle_message(f, cfg, {"text": "/status", "chat": {"id": -200}}, now)
    txt = tg.to("-200")[-1]
    assert "web-a" in txt and "infra-a" not in txt and "blog" not in txt
    await tg_bot.handle_message(f, cfg, {"text": "/id@kxbot", "chat": {"id": -555}}, now)
    assert tg.to("-555")[-1] == "id этого чата: <code>-555</code>"


async def test_api_routes_roundtrip(client, auth_headers, tg):
    f = _factory(client)
    async with f() as s:
        s.add(Server(name="web-a", token_hash="x", enabled=True, group_name="web"))
        s.add(Check(name="shop", type="http", target="https://shop.example.com", group_name="shop"))
        await s.commit()
    body = {"telegram_token": "T", "telegram_chat": "-100", "telegram_api": "", "webhook": "",
            "flood_threshold": 6, "muted": False, "tg_buttons": False, "tz": "",
            "routes": {"main": "rest", "chats": [
                {"name": " CS-deploy ", "chat": " -200 ", "server_groups": ["web", "web", " "],
                 "site_groups": ["shop"]},
                {"name": "empty", "chat": "  ", "server_groups": ["web"]}]}}
    r = await client.put("/api/alerts", json=body, headers=auth_headers)
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["routes"] == {"main": "rest", "main_by": {}, "chats": [
        {"name": "CS-deploy", "chat": "-200", "server_groups": ["web"], "site_groups": ["shop"]}]}
    assert j["route_groups"] == {"servers": ["web"], "sites": ["shop"]}
    # без поля routes чаты по группам не трогаем
    r = await client.put("/api/alerts", json={k: v for k, v in body.items() if k != "routes"},
                         headers=auth_headers)
    assert r.json()["routes"]["chats"][0]["chat"] == "-200"
    r = await client.post("/api/alerts/routes/test", json={"chat": "-200"}, headers=auth_headers)
    assert r.json()["sent"] is True
    assert "групп web, shop" in tg.to("-200")[-1]
    tg.broken = {"-300"}
    r = await client.post("/api/alerts/routes/test", json={"chat": "-300"}, headers=auth_headers)
    assert r.json()["sent"] is False and "HTTP 400" in r.json()["errors"][0]


def _chat(chat, groups, name="", **kw):
    return {"name": name or chat, "chat": chat, "server_groups": groups, "site_groups": [], **kw}


async def _saved(client, auth_headers, was, *chats):
    """Окно, открытое при маршрутах was, сохраняет чаты chats. Ответ - {чат: группы} из настроек"""
    mine = {**was, "chats": list(chats)}
    r = await client.put("/api/alerts", json={"routes": mine, "routes_was": was}, headers=auth_headers)
    assert r.status_code == 200, r.text
    got = (await client.get("/api/alerts", headers=auth_headers)).json()["routes"]["chats"]
    return {c["chat"]: c["server_groups"] for c in got}


@pytest.mark.parametrize(("elsewhere", "here", "want"), [
    # добавили в другом месте
    ([_chat("-1", ["a"]), _chat("-2", ["b"]), _chat("-3", ["c"])], [_chat("-1", ["a", "x"]), _chat("-2", ["b"])],
     {"-1": ["a", "x"], "-2": ["b"], "-3": ["c"]}),
    # удалили в другом месте: не возвращается, даже если здесь его правили
    ([_chat("-1", ["a"])], [_chat("-1", ["a", "x"]), _chat("-2", ["b"])], {"-1": ["a", "x"]}),
    ([_chat("-1", ["a"])], [_chat("-1", ["a"]), _chat("-2", ["b", "x"])], {"-1": ["a"]}),
    # удалили здесь
    ([_chat("-1", ["a"]), _chat("-2", ["b"]), _chat("-3", ["c"])], [_chat("-1", ["a"])], {"-1": ["a"], "-3": ["c"]}),
    # один и тот же чат: группы сливаются, убранная здесь или там не возвращается
    ([_chat("-1", ["a", "c"]), _chat("-2", ["b"])], [_chat("-1", ["a", "x"]), _chat("-2", ["b"])],
     {"-1": ["a", "c", "x"], "-2": ["b"]}),
    ([_chat("-1", ["c"]), _chat("-2", ["b"])], [_chat("-1", ["a", "x"]), _chat("-2", [])],
     {"-1": ["c", "x"], "-2": []}),
])
async def test_routes_edited_in_two_windows(client, auth_headers, tg, elsewhere, here, want):
    """Сохранение окна алертов стирало чаты групп, которые добавили, пока окно было открыто"""
    was = {"main": "all", "main_by": {}, "chats": [_chat("-1", ["a"]), _chat("-2", ["b"])]}
    for chats in (was["chats"], elsewhere):
        r = await client.put("/api/alerts", json={"routes": {**was, "chats": chats}}, headers=auth_headers)
        assert r.status_code == 200, r.text
    assert await _saved(client, auth_headers, was, *here) == want


@pytest.mark.parametrize(("was", "elsewhere", "here", "want"), [
    # здесь группе вернули копию в основной чат, а общий выбор в другом месте сменили: копия остается
    (("all", {"srv:a": False}), ("rest", {}), ("all", {}), ("rest", {"srv:a": True})),
    (("rest", {"srv:a": True}), ("rest", {}), ("all", {}), ("all", {"srv:a": False})),
    # сменили только общий выбор: группа без своего идет за ним
    (("all", {}), ("rest", {}), ("all", {}), ("rest", {})),
    # свой выбор у разных групп складывается
    (("all", {}), ("all", {"srv:a": False}), ("all", {"site:b": False}), ("all", {"srv:a": False, "site:b": False})),
    (("all", {"srv:a": False}), ("all", {"srv:a": False}), ("rest", {}), ("rest", {})),
])
def test_copy_to_main_is_merged_by_what_is_in_force(was, elsewhere, here, want):
    def cfg(x):
        return {"main": x[0], "main_by": x[1], "chats": []}

    assert settings_store.merge_routes(cfg(here), cfg(was), cfg(elsewhere)) == cfg(want)


async def test_two_windows_over_the_limit_keep_what_is_saved(client, auth_headers, tg):
    """Чатов вместе больше предела - отказ: молча отрезался бы последний. Остальное окно не записано"""
    was = {"main": "all", "main_by": {}, "chats": []}
    full = [_chat(f"-{i}", ["a"]) for i in range(1, 21)]
    await client.put("/api/alerts", json={"routes": {**was, "chats": full}}, headers=auth_headers)
    r = await client.put("/api/alerts", json={"routes": {**was, "chats": [_chat("-99", ["b"])]}, "routes_was": was,
                                             "tz": "Asia/Almaty"}, headers=auth_headers)
    assert r.status_code == 400 and "не больше 20" in r.json()["detail"]
    got = (await client.get("/api/alerts", headers=auth_headers)).json()
    assert [c["chat"] for c in got["routes"]["chats"]] == [c["chat"] for c in full] and got["tz"] != "Asia/Almaty"


async def test_escalation_edited_in_two_windows(client, auth_headers, tg):
    was = (await client.get("/api/alerts", headers=auth_headers)).json()["escalation"]
    ints = [k for k, v in was.items() if type(v) is int][:2]
    assert len(ints) == 2, was
    there, here = {**was, ints[0]: was[ints[0]] + 1}, {**was, ints[1]: was[ints[1]] + 1}
    await client.put("/api/alerts", json={"escalation": there}, headers=auth_headers)
    r = await client.put("/api/alerts", json={"escalation": here, "escalation_was": was}, headers=auth_headers)
    assert r.status_code == 200, r.text
    got = (await client.get("/api/alerts", headers=auth_headers)).json()["escalation"]
    assert (got[ints[0]], got[ints[1]]) == (there[ints[0]], here[ints[1]])


async def test_dispatch_reads_routes_from_settings(client, tg):
    """Коллектор берет конфиг из get_alert_config: чаты по группам должны в нем быть."""
    f = _factory(client)
    async with f() as s:
        await settings_store.set_routes(s, {"main": "rest", "chats": [ROUTE]})
        await s.commit()
        from app.config import get_settings
        cfg = await settings_store.get_alert_config(s, get_settings())
    assert cfg["routes"]["main"] == "rest" and cfg["routes"]["chats"][0]["chat"] == "-200"


def test_server_alerts_carry_group():
    """Отбой без группы уходил только в основной чат: в чат по группам и людям с доступом лишь к
    этой группе он не доходил, хотя сам алерт туда приходил. Каждый вызов _server_alert_text
    обязан передать группу сервера."""
    import inspect
    import re

    from app import collector

    src = inspect.getsource(collector)
    missing = []
    for m in re.finditer(r"_server_alert_text\(", src):
        if src[max(0, m.start() - 4):m.start()] == "def ":
            continue
        i, depth = m.end(), 1
        while depth:
            depth += src[i] == "("
            depth -= src[i] == ")"
            i += 1
        if "group=" not in src[m.start():i]:
            missing.append(src.count("\n", 0, m.start()) + 1)
    assert not missing, f"серверный алерт без группы, строки collector.py: {missing}"


def test_recovery_goes_to_group_chat():
    """Отбой серверного алерта с группой уходит в чат этой группы, как и сам алерт."""
    from app import collector

    cfg = _cfg("all")
    msg = collector._server_alert_text("kube_restarts", "web-a", "поды восстановлены", recovery=True, group="web")
    assert msg.group == "web" and msg.recovery
    assert "-200" in alerts.chats_for(cfg, msg)
