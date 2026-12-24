"""Кнопки под алертами в Telegram и команды бота."""
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from sqlalchemy import select

from app import alerts, collector, settings_store, tg_bot, tg_buttons
from app.models import Check, MaintenanceWindow, Server, TgAlert, User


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
    next_id = 100
    updates: dict = {"ok": True, "result": []}

    def __init__(self, *a, **k):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def post(self, url, json=None):
        method = url.rsplit("/", 1)[1]
        FakeTG.calls.append((method, json))
        if method == "sendMessage":
            FakeTG.next_id += 1
            return _Resp({"ok": True, "result": {"message_id": FakeTG.next_id}})
        if method == "getUpdates":
            return _Resp(FakeTG.updates)
        if method == "getMe":
            return _Resp({"ok": True, "result": {"username": "kxbot"}})
        return _Resp({"ok": True, "result": True})

    @classmethod
    def of(cls, method):
        return [j for m, j in cls.calls if m == method]


@pytest.fixture
def tg(monkeypatch):
    FakeTG.calls, FakeTG.next_id = [], 100
    FakeTG.updates = {"ok": True, "result": []}
    monkeypatch.setattr("app.alerts.httpx.AsyncClient", FakeTG)
    return FakeTG


CFG = {"telegram_token": "T", "telegram_chat": "-100", "telegram_api": "", "webhook": "",
       "tg_buttons": True, "tz": "Europe/Moscow", "flood_threshold": 6}
NOW = datetime(2026, 10, 14, 12, 0, tzinfo=timezone.utc)  # 15:00 по Москве


def _factory(client):
    return client._transport.app.state.session_factory  # noqa: SLF001


async def _server(factory, **kw) -> int:
    async with factory() as s:
        srv = Server(name=kw.pop("name", "web-a"), token_hash="x", enabled=True, **kw)
        s.add(srv)
        await s.commit()
        return srv.id


async def _row(factory, ref, kind, chat="-100") -> int:
    async with factory() as s:
        row = TgAlert(ref=ref, kind=kind, target="web-a", text="🔴 web-a — диск 92%",
                      messages=[{"chat": chat, "id": 7}])
        s.add(row)
        await s.commit()
        return row.id


async def _linked(factory, uid="555", name="@petya", role="operator", **scope) -> None:
    """Глушить кнопкой может только привязанная учетка с правом правки: нажимающий по умолчанию -
    оператор "@petya" с привязанным Telegram (если чат 555 уже чей-то, оставляем как есть)."""
    async with factory() as s:
        if await s.scalar(select(User).where(User.tg_chat_id == uid)) is None:
            s.add(User(username=name, password_hash="x", role=role, tg_chat_id=uid, **scope))
            await s.commit()


async def _press(factory, aid, op, frm=None, chat="-100", message_id=7):
    if frm is None:
        await _linked(factory)
    cq = {"id": "q1", "data": f"kx:{aid}:{op}", "from": frm or {"id": 555, "username": "petya"},
          "message": {"chat": {"id": int(chat)}, "message_id": message_id}}
    await tg_bot.handle_callback(factory, CFG, cq, NOW)


async def test_callbacks_respect_live_scope_for_all_targets(client, tg):
    f = _factory(client)
    own = await _server(f, name="web-a", group_name="web")
    other = await _server(f, name="db-b", group_name="db")
    await _linked(f, sections=["servers"], server_groups=["web"])
    async with f() as s:
        check = Check(name="example", type="http", target="https://example.com", group_name="web")
        s.add(check)
        await s.commit()
        cid = check.id

    allowed = await _row(f, f"srv:{own}", "disk")
    grouped = await _row(f, f"srv:{own},{other}", "disk")
    website = await _row(f, f"chk:{cid}", "down")
    await _press(f, allowed, tg_buttons.OP_HOUR, message_id=8)
    assert tg.of("answerCallbackQuery")[-1]["text"] == "Алерт устарел"
    for aid in (grouped, website):
        await _press(f, aid, tg_buttons.OP_HOUR)
        assert "доступа" in tg.of("answerCallbackQuery")[-1]["text"]
    async with f() as s:
        assert not (await s.get(Server, own)).alert_snoozes
        assert not (await s.get(Server, other)).alert_snoozes
        assert (await s.get(Check, cid)).snooze_until is None

    await _press(f, allowed, tg_buttons.OP_HOUR)
    async with f() as s:
        node = await s.get(Server, own)
        assert "disk" in node.alert_snoozes
        node.group_name = "db"
        await s.commit()
    await _press(f, allowed, tg_buttons.OP_UNDO)
    assert "доступа" in tg.of("answerCallbackQuery")[-1]["text"]
    async with f() as s:
        assert "disk" in (await s.get(Server, own)).alert_snoozes


async def test_status_counts_and_maintenance_follow_chat_scope(client, tg):
    f = _factory(client)
    own = await _server(f, name="web-a", group_name="web")
    other = await _server(f, name="db-b", group_name="db")
    async with f() as s:
        s.add(Check(name="site", type="http", target="https://example.com", group_name="web"))
        for title, sid in [("Web maintenance", own), ("DB maintenance", other)]:
            s.add(MaintenanceWindow(title=title, server_ids=[sid],
                                    starts_at=NOW - timedelta(minutes=5), ends_at=NOW + timedelta(hours=1)))
        await s.commit()
    cfg = {**CFG, "routes": {"chats": [{"chat": "-200", "server_groups": ["web"], "site_groups": []}]}}
    await tg_bot.handle_message(f, cfg, {"text": "/status", "chat": {"id": -200}}, NOW)
    result = tg.of("sendMessage")[-1]["text"]
    assert "серверов 1, сайтов 0" in result
    assert "Web maintenance" in result and "DB maintenance" not in result


# --- отправка -------------------------------------------------------------------------------

async def test_fire_gets_buttons_recovery_does_not(client, tg):
    """Срабатывание сервера уходит с кнопками и записью, куда ушло; отбой - без кнопок."""
    f = _factory(client)
    sid = await _server(f)
    fire = collector._server_alert_text("disk", "web-a", "занят на 92%", ref=f"srv:{sid}")
    rec = collector._server_alert_text("disk", "web-a", "снова в норме", recovery=True,
                                       ref=f"srv:{sid}")
    assert await alerts.dispatch(CFG, True, [fire], 6, parse_mode="HTML", session_factory=f)
    assert await alerts.dispatch(CFG, True, [rec], 6, parse_mode="HTML", session_factory=f)
    sends = tg.of("sendMessage")
    assert len(sends) == 2
    kb = sends[0]["reply_markup"]["inline_keyboard"]
    assert [b["text"] for b in kb[0]] == ["🔕 1 ч", "🔕 до утра", "🔕 насовсем"]
    assert kb[1][0]["text"] == "✋ Взял"
    assert "reply_markup" not in sends[1]
    async with f() as s:
        rows = (await s.scalars(select(TgAlert))).all()
    assert len(rows) == 1 and rows[0].ref == f"srv:{sid}" and rows[0].kind == "disk"
    assert rows[0].messages == [{"chat": "-100", "id": 101}]
    assert kb[0][0]["callback_data"] == f"kx:{rows[0].id}:h1"


async def test_no_buttons_when_disabled(client, tg):
    f = _factory(client)
    sid = await _server(f)
    fire = collector._server_alert_text("disk", "web-a", "92%", ref=f"srv:{sid}")
    await alerts.dispatch({**CFG, "tg_buttons": False}, True, [fire], 6, session_factory=f)
    assert "reply_markup" not in tg.of("sendMessage")[0]
    async with f() as s:
        assert (await s.scalars(select(TgAlert))).all() == []


async def test_digest_has_no_buttons(client, tg):
    f = _factory(client)
    ids = [await _server(f, name=f"web-{i}") for i in range(3)]
    msgs = [collector._server_alert_text("disk", f"web-{i}", f"9{i}%", ref=f"srv:{sid}")
            for i, sid in enumerate(ids)]
    await alerts.dispatch(CFG, True, msgs, 2, session_factory=f)
    assert len(tg.of("sendMessage")) == 1 and "reply_markup" not in tg.of("sendMessage")[0]
    # в пачке каждый алерт одной строкой
    text = tg.of("sendMessage")[0]["text"]
    assert text.split("\n") == [f"⚠️💽 web-{i}: 9{i}%" for i in range(3)]


async def test_personal_copy_gets_same_buttons(client, tg):
    """Личная копия через общего бота - с теми же кнопками, и ее тоже потом поправят."""
    f = _factory(client)
    sid = await _server(f)
    async with f() as s:
        s.add(User(username="ivan", password_hash="x", role="operator", tg_chat_id="777",
                   tg_alerts=True))
        await s.commit()
    fire = collector._server_alert_text("disk", "web-a", "92%", ref=f"srv:{sid}")
    await alerts.dispatch(CFG, True, [fire], 6, session_factory=f)
    chats = {j["chat_id"]: j for j in tg.of("sendMessage")}
    assert "reply_markup" in chats["777"] and "reply_markup" in chats["-100"]
    async with f() as s:
        row = (await s.scalars(select(TgAlert))).one()
    assert {m["chat"] for m in row.messages} == {"777", "-100"}


# --- нажатия ---------------------------------------------------------------------------------

async def test_hour_snooze_and_undo(client, tg):
    f = _factory(client)
    sid = await _server(f)
    aid = await _row(f, f"srv:{sid}", "disk")
    await _press(f, aid, "h1")
    async with f() as s:
        srv = await s.get(Server, sid)
        row = await s.get(TgAlert, aid)
    until = datetime.fromisoformat(srv.alert_snoozes["disk"])
    assert until == NOW + timedelta(hours=1)
    assert row.muted == "🔕 @petya: заглушено на 1 ч, до 16:00"
    edit = tg.of("editMessageText")[-1]
    assert "заглушено на 1 ч" in edit["text"]
    assert edit["reply_markup"]["inline_keyboard"][0][0]["text"] == "↩️ Вернуть алерты"
    assert tg.of("answerCallbackQuery")[-1]["text"] == "Заглушено на 1 ч"

    await _press(f, aid, "un")
    async with f() as s:
        srv = await s.get(Server, sid)
        row = await s.get(TgAlert, aid)
    assert "disk" not in (srv.alert_snoozes or {})
    assert row.muted.startswith("↩️ @petya вернул алерты")
    assert tg.of("editMessageText")[-1]["reply_markup"]["inline_keyboard"][0][0]["text"] == "🔕 1 ч"


async def test_forever_mute_and_undo_keeps_others(client, tg):
    f = _factory(client)
    sid = await _server(f, alert_mutes=["cpu"])
    aid = await _row(f, f"srv:{sid}", "disk")
    await _press(f, aid, "pm")
    async with f() as s:
        assert (await s.get(Server, sid)).alert_mutes == ["cpu", "disk"]
    await _press(f, aid, "un")
    async with f() as s:
        assert (await s.get(Server, sid)).alert_mutes == ["cpu"]


async def test_undo_does_not_drop_mute_set_by_hand(client, tg):
    """Вид уже был заглушен насовсем в панели: "вернуть" после кнопки его не снимает."""
    f = _factory(client)
    sid = await _server(f, alert_mutes=["disk"])
    aid = await _row(f, f"srv:{sid}", "disk")
    await _press(f, aid, "pm")
    await _press(f, aid, "un")
    async with f() as s:
        assert (await s.get(Server, sid)).alert_mutes == ["disk"]


async def test_morning_is_9am_panel_time(client, tg):
    assert tg_buttons.next_morning(NOW, "Europe/Moscow") == datetime(2026, 10, 15, 6, 0, tzinfo=timezone.utc)
    early = datetime(2026, 10, 14, 3, 0, tzinfo=timezone.utc)  # 06:00 МСК - еще сегодня
    assert tg_buttons.next_morning(early, "Europe/Moscow") == datetime(2026, 10, 14, 6, 0, tzinfo=timezone.utc)
    assert tg_buttons.next_morning(NOW, "Нет/Такого").hour == 9  # кривой пояс - UTC


async def test_ack_once_and_status_line(client, tg):
    f = _factory(client)
    sid = await _server(f)
    aid = await _row(f, f"srv:{sid}", "disk")
    await _press(f, aid, "ak")
    await _press(f, aid, "ak", frm={"id": 1, "first_name": "Вася"})
    async with f() as s:
        row = await s.get(TgAlert, aid)
    assert row.acked_by == "@petya"
    assert tg.of("answerCallbackQuery")[-1]["text"] == "Уже взял @petya"
    edit = tg.of("editMessageText")[-1]
    assert "✋ взял @petya в 15:00" in edit["text"]
    assert all(b["text"] != "✋ Взял" for r in edit["reply_markup"]["inline_keyboard"] for b in r)


async def test_linked_viewer_can_only_ack(client, tg):
    f = _factory(client)
    async with f() as s:
        s.add(User(username="guest", password_hash="x", role="viewer", tg_chat_id="555"))
        await s.commit()
    sid = await _server(f)
    aid = await _row(f, f"srv:{sid}", "disk")
    await _press(f, aid, "pm")
    assert tg.of("answerCallbackQuery")[-1]["text"] == "Нужны права оператора"
    async with f() as s:
        assert not (await s.get(Server, sid)).alert_mutes
    await _press(f, aid, "ak")
    async with f() as s:
        assert (await s.get(TgAlert, aid)).acked_by == "guest"


async def test_this_is_us_acks_access_change(client, tg):
    f = _factory(client)
    sid = await _server(f, changes={"feed": []})
    aid = await _row(f, f"srv:{sid}", "access_change")
    await _press(f, aid, "us")
    async with f() as s:
        srv = await s.get(Server, sid)
    assert srv.changes["ack_by"] == "@petya" and srv.changes["ack_ts"] == NOW.isoformat()
    edit = tg.of("editMessageText")[-1]
    assert "✅ @petya: это мы" in edit["text"]
    assert all(b["text"] != "✅ Это мы" for r in edit["reply_markup"]["inline_keyboard"] for b in r)


async def test_press_from_foreign_chat_is_ignored(client, tg):
    f = _factory(client)
    sid = await _server(f)
    aid = await _row(f, f"srv:{sid}", "disk")
    await _press(f, aid, "pm", chat="-999")
    assert tg.of("answerCallbackQuery")[-1]["text"] == "Алерт устарел"
    async with f() as s:
        assert not (await s.get(Server, sid)).alert_mutes


async def test_monitor_buttons_cover_folded_monitors(client, tg):
    """Сообщение про домен с тремя мониторами: насовсем глушит все три, до утра - снуз всем."""
    f = _factory(client)
    async with f() as s:
        cs = [Check(name=f"m{i}", type="http", target=f"https://s{i}.example.com") for i in range(2)]
        s.add_all(cs)
        await s.commit()
        ids = [c.id for c in cs]
    aid = await _row(f, "chk:" + ",".join(map(str, ids)), "domain")
    await _press(f, aid, "pm")
    async with f() as s:
        for i in ids:
            assert "domain" in (await s.get(Check, i)).alert_mutes
    await _press(f, aid, "un")
    await _press(f, aid, "mo")
    async with f() as s:
        for i in ids:
            c = await s.get(Check, i)
            assert not c.alert_mutes
            snz = c.snooze_until if c.snooze_until.tzinfo else c.snooze_until.replace(tzinfo=timezone.utc)
            assert snz == datetime(2026, 10, 15, 6, 0, tzinfo=timezone.utc)


async def test_site_alert_carries_monitor_ref(client, monkeypatch, tg):
    """Сайтовый алерт несет ref монитора, а свернутые в него мониторы домена дописаны к нему."""
    from app.config import Settings

    f = _factory(client)
    async with f() as s:
        a = Check(name="a", type="http", target="https://a.example.com/")
        b = Check(name="b", type="http", target="https://b.example.com/")
        s.add_all([a, b])
        await s.commit()
        ia, ib = a.id, b.id
    sent = []

    async def fake_dispatch(cfg, can_send, texts, threshold, **kw):
        sent.extend(texts)
        return True

    monkeypatch.setattr("app.alerts.dispatch", fake_dispatch)
    pending = [("domain", "a", "", "истекает через 7 дн.", None, ia, None),
               ("domain", "b", "", "истекает через 7 дн.", None, ib, None),
               ("recovery", "a", "up", "ok", None, ia, None)]
    await collector._send_alerts(f, Settings(alert_webhook="http://hook"), pending, NOW)
    dom = [m for m in sent if m.kind == "domain"]
    assert len(dom) == 1 and dom[0].ref == f"chk:{ia},{ib}"
    assert all(not tg_buttons.wants_buttons(m) for m in sent if m.recovery)


# --- команды ---------------------------------------------------------------------------------

async def test_status_and_mutes_commands(client, tg):
    f = _factory(client)
    soon = (NOW + timedelta(hours=2)).isoformat()
    await _server(f, name="db-a", alert_state={"disk": 2, "units": 1, "cpu": 0},
                  alert_snoozes={"units": soon}, alert_mutes=["mem", "unit:foo.service"])
    await _server(f, name="ok-a", alert_state={"cpu": 0})
    async with f() as s:
        s.add(Check(name="shop", type="http", target="https://shop.example.com", last_status="down"))
        await s.commit()
        txt = await tg_bot.status_text(s, None, NOW)
        mut = await tg_bot.mutes_text(s, None, NOW, "Europe/Moscow")
    assert txt.startswith("🔴 Горит: серверов 1, сайтов 1")
    assert "<b>db-a</b>: Диск, 🔕 Systemd: упал юнит" in txt and "ok-a" not in txt
    assert "shop" in txt
    assert "<b>db-a</b>: Systemd: упал юнит до 17:00; насовсем: RAM; точечно: 1" in mut


async def test_command_only_in_known_chats(client, tg):
    f = _factory(client)
    msg = {"text": "/status@kxbot", "chat": {"id": -100}}
    await tg_bot.handle_message(f, CFG, msg, NOW)
    assert tg.of("sendMessage")[-1]["chat_id"] == "-100"
    n = len(tg.of("sendMessage"))
    await tg_bot.handle_message(f, CFG, {"text": "/status", "chat": {"id": 42}}, NOW)
    assert len(tg.of("sendMessage")) == n  # чужому чату не отвечаем


async def test_link_code_handled_by_bot(client, tg):
    f = _factory(client)
    async with f() as s:
        s.add(User(username="ivan", password_hash="x", role="operator",
                   tg_link_code=tg_bot.link_code_store("ABC123", NOW - timedelta(minutes=2))))
        await s.commit()
    await tg_bot.handle_message(f, CFG, {"text": "/link abc123", "chat": {"id": 31337, "type": "private"}}, NOW)
    async with f() as s:
        u = await s.scalar(select(User).where(User.username == "ivan"))
    assert u.tg_chat_id == "31337" and u.tg_link_code == ""
    assert "Привязано к учетке ivan" in tg.of("sendMessage")[-1]["text"]


# --- опрос -----------------------------------------------------------------------------------

async def _set_cfg(f, on=True):
    async with f() as s:
        await settings_store.set_alert_config(s, "T", "-100", "", "", 6, on, "Europe/Moscow")


async def test_poll_off_by_default(client, tg):
    f = _factory(client)
    async with f() as s:
        await settings_store.set_alert_config(s, "T", "-100", "", "", 6)
    assert await tg_bot.poll_once(f, collector.get_settings()) == tg_bot._IDLE
    assert tg.of("getUpdates") == []


async def test_first_poll_skips_backlog_then_handles(client, tg):
    f = _factory(client)
    await _set_cfg(f)
    tg.updates = {"ok": True, "result": [{"update_id": 50, "message": {"text": "/status", "chat": {"id": -100}}}]}
    await tg_bot.poll_once(f, collector.get_settings())
    assert tg.of("getUpdates")[0]["offset"] == -1
    assert tg.of("sendMessage") == []  # старое в очереди не разбираем
    async with f() as s:
        st = await settings_store.get_tg_poll(s)
    assert st["offset"] == 51 and st["status"] == "ok" and st["bot"] == "@kxbot"

    tg.updates = {"ok": True, "result": [{"update_id": 51, "message": {"text": "/help", "chat": {"id": -100}}}]}
    await tg_bot.poll_once(f, collector.get_settings())
    assert tg.of("getUpdates")[-1]["offset"] == 51
    assert "Команды" in tg.of("sendMessage")[-1]["text"]
    async with f() as s:
        assert (await settings_store.get_tg_poll(s))["offset"] == 52


async def test_poll_conflict_shown_and_backs_off(client, tg):
    f = _factory(client)
    await _set_cfg(f)
    tg.updates = {"ok": False, "error_code": 409, "description": "Conflict: terminated by other getUpdates request"}
    assert await tg_bot.poll_once(f, collector.get_settings()) == tg_bot._BACKOFF_CONFLICT
    async with f() as s:
        st = await settings_store.get_tg_poll(s)
    assert st["status"] == "conflict" and "Conflict" in st["error"]


# --- API -------------------------------------------------------------------------------------

async def test_api_saves_buttons_and_checks_tz(client, auth_headers, tg):
    body = {"telegram_token": "T", "telegram_chat": "-100", "telegram_api": "", "webhook": "",
            "flood_threshold": 6, "muted": False, "tg_buttons": True, "tz": "Мир/Нигде"}
    r = await client.put("/api/alerts", json=body, headers=auth_headers)
    assert r.status_code == 400
    r = await client.put("/api/alerts", json={**body, "tz": "Asia/Almaty"}, headers=auth_headers)
    assert r.status_code == 200
    j = r.json()
    assert j["tg_buttons"] is True and j["tz"] == "Asia/Almaty" and j["tg_poll"]["status"] == "off"


async def test_link_confirm_while_bot_polls(client, auth_headers, tg):
    """Пока панель сама читает общего бота, "Проверить привязку" не дергает getUpdates."""
    f = _factory(client)
    await _set_cfg(f)
    r = await client.post("/api/auth/telegram/link", headers=auth_headers)
    assert r.status_code == 200
    r = await client.post("/api/auth/telegram/confirm", headers=auth_headers)
    assert r.status_code == 404 and "еще не дошел" in r.json()["detail"]
    async with f() as s:
        u = await s.scalar(select(User).where(User.username == "admin"))
        u.tg_chat_id, u.tg_link_code = "31337", ""
        await s.commit()
    r = await client.post("/api/auth/telegram/confirm", headers=auth_headers)
    assert r.status_code == 200 and r.json()["chat_id"] == "31337"


async def test_telegram_confirm_hides_shared_bot_token(client, auth_headers, monkeypatch):
    factory = _factory(client)
    token = "example-shared-bot"
    async with factory() as session:
        await settings_store.set_alert_config(session, token, "-100", "", "", 6)
        user = await session.scalar(select(User).where(User.username == "admin"))
        user.role = "viewer"
        user.tg_link_code = tg_bot.link_code_store("ABCDEF", datetime.now(timezone.utc))
        await session.commit()

    def upstream_error(request):
        assert token in request.url.path
        return httpx.Response(502)

    async_client = httpx.AsyncClient
    transport = httpx.MockTransport(upstream_error)
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: async_client(**{**kwargs, "transport": transport}))
    response = await client.post("/api/auth/telegram/confirm", headers=auth_headers)
    assert response.status_code == 502
    assert response.json()["detail"] == "Не удалось опросить бота"
    assert token not in response.text


# --- эскалация -------------------------------------------------------------------------------

async def _esc_setup(f, **kw):
    await _set_cfg(f)
    async with f() as s:
        await settings_store.set_tg_poll(s, {"status": "ok"})
        await settings_store.set_escalation(s, {"enabled": True, "after_min": 15, "repeat": 2,
                                                "chat": "-200", "kinds": ["offline", "down"], **kw})


async def _esc_row(f, sid, kind="offline", minutes_ago=20, **kw) -> int:
    async with f() as s:
        row = TgAlert(ref=f"srv:{sid}", kind=kind, target="web-a", text="🔴 web-a — недоступен",
                      messages=[{"chat": "-100", "id": 7}], ts=NOW - timedelta(minutes=minutes_ago), **kw)
        s.add(row)
        await s.commit()
        return row.id


async def test_escalation_shortens_legacy_text_without_changing_original_or_buttons(client, tg):
    f = _factory(client)
    await _esc_setup(f)
    sid = await _server(f, alert_state={'offline': 1})
    aid = await _esc_row(f, sid)
    original = '🔴 web-a\nСервер недоступен\n'+('legacy diagnostic\n'*100)
    async with f() as session:
        row = await session.get(TgAlert, aid)
        row.text = original
        await session.commit()
    assert await tg_bot.escalate(f, collector.get_settings(), NOW) == 1
    sent = tg.of('sendMessage')[-1]
    assert len(sent['text']) <= 480 and len(sent['text'].splitlines()) <= 4
    assert 'Сервер недоступен' in sent['text'] and 'reply_markup' in sent
    async with f() as session:
        row = await session.get(TgAlert, aid)
        assert row.text == original and row.esc_level == 1


async def test_escalation_repeats_unacked_alert(client, tg):
    f = _factory(client)
    await _esc_setup(f)
    sid = await _server(f, alert_state={"offline": 1})
    aid = await _esc_row(f, sid)
    assert await tg_bot.escalate(f, collector.get_settings(), NOW) == 1
    msg = tg.of("sendMessage")[-1]
    assert msg["chat_id"] == "-200" and msg["text"].startswith("⏰ Никто не взял за 20 мин")
    assert msg["reply_markup"]["inline_keyboard"][1][0]["text"] == "✋ Взял"
    async with f() as s:
        row = await s.get(TgAlert, aid)
    assert row.esc_level == 1 and {m["chat"] for m in row.messages} == {"-100", "-200"}
    # второй повтор - только через 15 минут после первого
    assert await tg_bot.escalate(f, collector.get_settings(), NOW + timedelta(minutes=5)) == 0
    assert await tg_bot.escalate(f, collector.get_settings(), NOW + timedelta(minutes=16)) == 1
    # больше двух повторов не шлем
    assert await tg_bot.escalate(f, collector.get_settings(), NOW + timedelta(hours=2)) == 0


async def test_escalation_skips_acked_muted_and_early(client, tg):
    f = _factory(client)
    await _esc_setup(f)
    sid = await _server(f, alert_state={"offline": 1})
    await _esc_row(f, sid, acked_by="petya")
    await _esc_row(f, sid, undo={"mute": {"t": "snooze", "prev": None}})
    await _esc_row(f, sid, minutes_ago=5)
    await _esc_row(f, sid, kind="disk")  # вид не выбран для эскалации
    assert await tg_bot.escalate(f, collector.get_settings(), NOW) == 0


async def test_escalation_stops_when_muted_in_panel_or_gone(client, tg):
    f = _factory(client)
    await _esc_setup(f)
    muted = await _server(f, name="m", alert_state={"offline": 1}, alert_mutes=["offline"])
    gone = await _server(f, name="g", alert_state={"offline": 0})
    a1 = await _esc_row(f, muted)
    a2 = await _esc_row(f, gone)
    assert await tg_bot.escalate(f, collector.get_settings(), NOW) == 0
    async with f() as s:
        r1, r2 = await s.get(TgAlert, a1), await s.get(TgAlert, a2)
    assert r1.esc_level == 2           # заглушили руками - больше не повторяем
    assert r2.resolved_at is not None  # беда ушла без отбоя - отмечено решенным


async def test_escalation_to_linked_users(client, tg):
    f = _factory(client)
    async with f() as s:
        s.add_all([User(username="ivan", password_hash="x", role="operator", tg_chat_id="777"),
                   User(username="own", password_hash="x", role="operator", tg_chat_id="888",
                        tg_token="OTHER")])
        await s.commit()
    await _esc_setup(f, chat="", users=["ivan", "own"])
    sid = await _server(f, alert_state={"offline": 1})
    await _esc_row(f, sid)
    assert await tg_bot.escalate(f, collector.get_settings(), NOW) == 1
    # у "own" свой бот: кнопки там некому прочитать, туда не повторяем
    assert [m["chat_id"] for m in tg.of("sendMessage")] == ["777"]


async def test_escalation_off_or_paused(client, tg):
    f = _factory(client)
    await _esc_setup(f, enabled=False)
    sid = await _server(f, alert_state={"offline": 1})
    await _esc_row(f, sid)
    assert await tg_bot.escalate(f, collector.get_settings(), NOW) == 0
    await _esc_setup(f)
    async with f() as s:
        await settings_store.set_muted(s, True)
    assert await tg_bot.escalate(f, collector.get_settings(), NOW) == 0


async def test_recovery_resolves_and_strips_buttons(client, tg):
    """Отбой про тот же вид и сервер: запись решена, кнопки глушения убраны, "вернуть"
    остается, если вид заглушили кнопкой."""
    f = _factory(client)
    sid = await _server(f)
    plain = await _row(f, f"srv:{sid}", "disk")
    muted = await _row(f, f"srv:{sid}", "cpu")
    async with f() as s:
        r = await s.get(TgAlert, muted)
        r.undo = {"mute": {"t": "snooze", "prev": None}}
        await s.commit()
    rec = [collector._server_alert_text("disk", "web-a", "снова в норме", recovery=True),
           collector._server_alert_text("cpu", "web-a", "снова в норме", recovery=True)]
    await alerts.dispatch(CFG, True, rec, 6, session_factory=f)
    async with f() as s:
        assert (await s.get(TgAlert, plain)).resolved_at is not None
    edits = {e["message_id"]: e for e in tg.of("editMessageText")}
    assert len(tg.of("editMessageText")) == 2
    marks = [e["reply_markup"]["inline_keyboard"] for e in tg.of("editMessageText")]
    assert [] in marks and [[{"text": "↩️ Вернуть алерты", "callback_data": f"kx:{muted}:un"}]] in marks
    assert all("✅ снова в норме в" in e["text"] for e in edits.values())


async def test_api_escalation_roundtrip(client, auth_headers, tg):
    body = {"telegram_token": "T", "telegram_chat": "-100", "telegram_api": "", "webhook": "",
            "flood_threshold": 6, "muted": False, "tg_buttons": True, "tz": "",
            "escalation": {"enabled": True, "after_min": 30, "repeat": 3, "chat": "-5",
                           "users": ["admin"], "kinds": ["down"]}}
    r = await client.put("/api/alerts", json=body, headers=auth_headers)
    assert r.status_code == 200
    j = r.json()
    assert j["escalation"] == {"enabled": True, "after_min": 30, "repeat": 3, "chat": "-5",
                               "users": ["admin"], "kinds": ["down"]}
    assert {"username": "admin", "linked": False} in j["esc_candidates"]
    # без поля escalation настройки эскалации не трогаем
    r = await client.put("/api/alerts", json={k: v for k, v in body.items() if k != "escalation"},
                         headers=auth_headers)
    assert r.json()["escalation"]["after_min"] == 30


async def test_no_escalation_while_bot_unread(client, tg):
    """Бота не читаем (409): нажатие "взял" до панели не дойдет - не повторяем."""
    f = _factory(client)
    await _esc_setup(f)
    async with f() as s:
        await settings_store.set_tg_poll(s, {"status": "conflict"})
    sid = await _server(f, alert_state={"offline": 1})
    await _esc_row(f, sid)
    assert await tg_bot.escalate(f, collector.get_settings(), NOW) == 0


async def test_storm_one_message_buttons_cover_all(client, tg):
    """Один сбой на трех серверах - одно сообщение; кнопка глушит у всех, "вернуть" - у всех;
    история по каждому серверу; запись решена, когда вернулись все."""
    f = _factory(client)
    ids = [await _server(f, name=f"web-{c}") for c in "abc"]
    fires = [collector._server_alert_text("units", f"web-{c}", f"упал x.service: ошибка, {n} мин назад",
                                          "https://kx/s", ref=f"srv:{i}")
             for c, n, i in zip("abc", (2, 3, 2), ids)]
    assert await alerts.dispatch(CFG, True, fires, 6, parse_mode="HTML", session_factory=f)
    sends = tg.of("sendMessage")
    assert len(sends) == 1
    # коротко: сколько серверов, что случилось, последней строкой - какие серверы (ссылками)
    assert sends[0]["text"].startswith("⚠️⚙️ <b>3 сервера</b>\n<b>Упал x.service</b>\n")
    assert sends[0]["text"].count('<a href="https://kx/s">web-') == 3 and "↳" not in sends[0]["text"]
    async with f() as s:
        row = (await s.scalars(select(TgAlert))).one()
        hist = (await s.scalars(select(alerts.AlertEvent))).all()
    assert row.ref == "srv:" + ",".join(map(str, ids))
    assert sorted(h.target for h in hist) == ["web-a", "web-b", "web-c"]
    # в историю - полный текст каждого сервера, с его временем
    assert sorted(h.text for h in hist) == [f"⚠️⚙️ web-{c} — упал x.service: ошибка, {n} мин назад"
                                            for c, n in zip("abc", (2, 3, 2))]
    message_id = row.messages[0]["id"]
    await _press(f, row.id, "h1", message_id=message_id)
    async with f() as s:
        assert all("units" in srv.alert_snoozes for srv in [await s.get(Server, i) for i in ids])
    await _press(f, row.id, "un", message_id=message_id)
    async with f() as s:
        assert all("units" not in (srv.alert_snoozes or {}) for srv in [await s.get(Server, i) for i in ids])
    # отбои в разные тики: первый не решает, последний решает (у вернувшегося уровень 0)
    async with f() as s:
        for i in ids[:2]:
            (await s.get(Server, i)).alert_state = {"units": 0}
        (await s.get(Server, ids[2])).alert_state = {"units": 2}
        await s.commit()
    rec = [collector._server_alert_text("units", f"web-{c}", "упавших юнитов больше нет",
                                       recovery=True, ref=f"srv:{sid}") for c, sid in zip("ab", ids[:2])]
    await alerts.dispatch(CFG, True, rec, 6, session_factory=f)
    async with f() as s:
        assert (await s.get(TgAlert, row.id)).resolved_at is None
    rec = collector._server_alert_text("units", "web-c", "упавших юнитов больше нет", recovery=True,
                                       ref=f"srv:{ids[2]}")
    await alerts.dispatch(CFG, True, [rec], 6, session_factory=f)
    async with f() as s:
        assert (await s.get(TgAlert, row.id)).resolved_at is not None


async def test_storm_old_undo_records_still_work(client, tg):
    """Записи до 1.4.246: prev и added про один сервер, без словаря."""
    f = _factory(client)
    sid = await _server(f, alert_mutes=["disk"])
    aid = await _row(f, f"srv:{sid}", "disk")
    async with f() as s:
        (await s.get(TgAlert, aid)).undo = {"mute": {"t": "mute", "added": True}}
        await s.commit()
    await _press(f, aid, "un")
    async with f() as s:
        assert "disk" not in ((await s.get(Server, sid)).alert_mutes or [])


# --- кнопка "сервисные сутки" (app/alert_category.py) ---

def _texts(kb: dict) -> list[str]:
    return [b["text"] for r in kb["inline_keyboard"] for b in r]


def test_services_button_only_for_service_kinds():
    kb = tg_buttons.keyboard(5, "kube_restarts")
    assert "🔕 сервисные сутки" in _texts(kb)
    assert kb["inline_keyboard"][1] == [{"text": "🔕 сервисные сутки", "callback_data": "kx:5:sv"}]
    assert all(len(r) <= 3 for r in kb["inline_keyboard"])
    assert "↩️ Вернуть сервисные" in _texts(tg_buttons.keyboard(5, "web_5xx", svc=True))
    for kind in ("disk", "offline", "cpu", "oom", "access_change", "down", "ssl"):
        assert not any("сервисн" in t for t in _texts(tg_buttons.keyboard(5, kind))), kind
    assert all(len(f"kx:{2**31}:{op}".encode()) <= 64 for op in tg_buttons.OPS)


async def test_services_button_mutes_day_audits_and_undo(client, auth_headers, tg):
    f = _factory(client)
    sid = await _server(f, name="srv-a")
    aid = await _row(f, f"srv:{sid}", "kube_restarts")
    await _press(f, aid, tg_buttons.OP_SVC)
    assert tg.of("answerCallbackQuery")[-1]["text"].startswith("Сервисные алерты сервера молчат сутки")
    async with f() as s:
        m = (await s.get(Server, sid)).services_mute
        row = await s.get(TgAlert, aid)
    assert datetime.fromisoformat(m["until"]) == NOW + timedelta(hours=24) and m["by"] == "@petya"
    assert not row.muted and row.undo["svc_line"] == "🔕 сервисные алерты сервера молчат до 15:00 15.10 · @petya"
    edit = tg.of("editMessageText")[-1]
    assert "сервисные алерты сервера молчат до 15:00 15.10 · @petya" in edit["text"]
    assert "↩️ Вернуть сервисные" in _texts(edit["reply_markup"])
    r = await client.get("/api/audit", headers=auth_headers)
    assert any(a["action"] == "server_services_mute" and a["username"] == "tg:@petya" for a in r.json())
    await _press(f, aid, tg_buttons.OP_SVC_UNDO)
    assert tg.of("answerCallbackQuery")[-1]["text"] == "Сервисные алерты вернулись"
    async with f() as s:
        assert (await s.get(Server, sid)).services_mute is None
    assert "🔕 сервисные сутки" in _texts(tg.of("editMessageText")[-1]["reply_markup"])
    r = await client.get("/api/audit", headers=auth_headers)
    assert any(a["action"] == "server_services_unmute" and a["username"] == "tg:@petya" for a in r.json())


async def test_services_undo_keeps_mute_reset_in_panel(client, tg):
    f = _factory(client)
    sid = await _server(f, name="srv-a")
    aid = await _row(f, f"srv:{sid}", "db_health")
    await _press(f, aid, tg_buttons.OP_SVC)
    async with f() as s:
        (await s.get(Server, sid)).services_mute = {"until": None, "by": "admin", "at": NOW.isoformat() + "x"}
        await s.commit()
    await _press(f, aid, tg_buttons.OP_SVC_UNDO)
    assert "уже сняли или поменяли" in tg.of("answerCallbackQuery")[-1]["text"]
    async with f() as s:
        assert (await s.get(Server, sid)).services_mute["by"] == "admin"


async def test_services_button_does_not_shorten_longer_mute(client, tg):
    f = _factory(client)
    sid = await _server(f, name="srv-a", services_mute={"until": None, "by": "admin", "at": NOW.isoformat()})
    aid = await _row(f, f"srv:{sid}", "web_5xx")
    await _press(f, aid, tg_buttons.OP_SVC)
    assert tg.of("answerCallbackQuery")[-1]["text"] == "Уже молчат бессрочно"
    async with f() as s:
        assert (await s.get(Server, sid)).services_mute == {"until": None, "by": "admin", "at": NOW.isoformat()}
        assert "svc" not in ((await s.get(TgAlert, aid)).undo or {})


async def test_services_button_refused_for_viewer_foreign_group_and_devops(client, tg):
    f = _factory(client)
    async with f() as s:
        s.add(User(username="guest", password_hash="x", role="viewer", tg_chat_id="555"))
        await s.commit()
    sid = await _server(f, name="srv-a", group_name="web")
    aid = await _row(f, f"srv:{sid}", "kube_restarts")
    await _press(f, aid, tg_buttons.OP_SVC)
    assert tg.of("answerCallbackQuery")[-1]["text"] == "Нужны права оператора"
    other = await _server(f, name="srv-b", group_name="db")
    await _linked(f, uid="556", name="@ops", sections=["servers"], server_groups=["web"])
    foreign = await _row(f, f"srv:{other}", "kube_restarts")
    await _press(f, foreign, tg_buttons.OP_SVC, frm={"id": 556, "username": "ops"})
    assert "доступа" in tg.of("answerCallbackQuery")[-1]["text"]
    devops = await _row(f, f"srv:{sid}", "disk")
    await _press(f, devops, tg_buttons.OP_SVC, frm={"id": 556, "username": "ops"})
    assert tg.of("answerCallbackQuery")[-1]["text"] == "Не к чему применить"
    async with f() as s:
        assert (await s.get(Server, sid)).services_mute is None
        assert (await s.get(Server, other)).services_mute is None


async def test_services_undo_redraws_when_reset_in_panel(client, auth_headers, tg):
    # заглушку сняли в панели: "вернуть" ничего не трогает и в журнал не пишет, но сообщение
    # перерисовывается - старой строки "молчат до" и кнопки "вернуть" в нем не остается
    f = _factory(client)
    sid = await _server(f, name="srv-a")
    aid = await _row(f, f"srv:{sid}", "web_5xx")
    await _press(f, aid, tg_buttons.OP_SVC)
    async with f() as s:
        (await s.get(Server, sid)).services_mute = None
        await s.commit()
    edits = len(tg.of("editMessageText"))
    await _press(f, aid, tg_buttons.OP_SVC_UNDO)
    assert "уже сняли или поменяли" in tg.of("answerCallbackQuery")[-1]["text"]
    assert len(tg.of("editMessageText")) == edits + 1
    edit = tg.of("editMessageText")[-1]
    assert "молчат до" not in edit["text"] and "уже сняли или поменяли в панели" in edit["text"]
    assert "↩️ Вернуть сервисные" not in _texts(edit["reply_markup"])
    assert "🔕 сервисные сутки" in _texts(edit["reply_markup"])
    async with f() as s:
        assert (await s.get(Server, sid)).services_mute is None
    r = await client.get("/api/audit", headers=auth_headers)
    assert not any(a["action"] == "server_services_unmute" for a in r.json())


async def test_services_undo_restores_previous_mute(client, tg):
    # в панели стояла на 1 ч, кнопкой - сутки, "вернуть" - снова тот же 1 ч, а не без заглушки
    f = _factory(client)
    prev = {"until": (NOW + timedelta(hours=1)).isoformat(), "by": "admin", "at": (NOW - timedelta(minutes=5)).isoformat()}
    sid = await _server(f, name="srv-a", services_mute=prev)
    aid = await _row(f, f"srv:{sid}", "db_health")
    await _press(f, aid, tg_buttons.OP_SVC)
    async with f() as s:
        assert (await s.get(Server, sid)).services_mute["by"] == "@petya"
    await _press(f, aid, tg_buttons.OP_SVC_UNDO)
    assert tg.of("answerCallbackQuery")[-1]["text"] == "Вернул прежнюю заглушку: сервисные молчат до 16:00"
    async with f() as s:
        assert (await s.get(Server, sid)).services_mute == prev
    assert "вернул прежнюю заглушку сервисных (до 16:00)" in tg.of("editMessageText")[-1]["text"]


async def test_services_undo_drops_previous_mute_that_expired(client, tg):
    f = _factory(client)
    prev = {"until": (NOW - timedelta(minutes=1)).isoformat(), "by": "admin", "at": NOW.isoformat()}
    sid = await _server(f, name="srv-a")
    aid = await _row(f, f"srv:{sid}", "db_health")
    await _press(f, aid, tg_buttons.OP_SVC)
    async with f() as s:
        row = await s.get(TgAlert, aid)
        row.undo = {**row.undo, "svc": {**row.undo["svc"], "prev": {str(sid): prev}}}
        await s.commit()
    await _press(f, aid, tg_buttons.OP_SVC_UNDO)
    assert tg.of("answerCallbackQuery")[-1]["text"] == "Сервисные алерты вернулись"
    async with f() as s:
        assert (await s.get(Server, sid)).services_mute is None


async def test_services_mute_infra_unit_alert_repeats_and_escalates(client, tg):
    # под заглушкой сервисных docker.service в цикле перезапусков: первый алерт ушел, повтор "никто не
    # взял" и эскалация тоже идут (unit_loop без поштучных ключей - юнит из экземпляра в undo["infra"]).
    # Юнит приложения под той же заглушкой не повторяется
    f = _factory(client)
    await _esc_setup(f, kinds=["unit_loop", "units"])
    mute = {"until": (NOW + timedelta(hours=24)).isoformat(), "by": "admin", "at": NOW.isoformat()}
    sid = await _server(f, name="srv-a", services_mute=mute, alert_state={
        "units": 2, "units_sig": ["app-worker.service"], "unit_loops": {"docker.service": {"alerted": True}}})
    loop = alerts.Msg("🔴 srv-a: docker.service перезапускается в цикле", "servers", "", "unit_loop", "srv-a",
                      ref=f"srv:{sid}")
    loop.notice = {"stream": f"server:{sid}:unit_loop:docker.service", "instance": "docker.service",
                   "members": [], "level": 2}
    app = alerts.Msg("🔴 srv-a: упал app-worker.service", "servers", "", "units", "srv-a", ref=f"srv:{sid}",
                     mutes=["unit:app-worker.service"])
    app.notice = {"stream": f"server:{sid}:units", "members": ["app-worker.service|level:2"], "level": 2}
    ids = await tg_buttons.prepare(f, [loop, app])
    async with f() as s:
        for aid in ids.values():
            row = await s.get(TgAlert, aid)
            row.messages, row.ts = [{"chat": "-100", "id": 7}], NOW - timedelta(minutes=20)
        await s.commit()
        assert (await s.get(TgAlert, ids[0])).undo == {"infra": ["unit:docker.service"]}
        assert "infra" not in (await s.get(TgAlert, ids[1])).undo
    assert await tg_bot.escalate(f, collector.get_settings(), NOW) == 1
    sent = tg.of("sendMessage")[-1]
    assert sent["chat_id"] == "-200" and "docker.service" in sent["text"]
    assert not any("app-worker" in m["text"] for m in tg.of("sendMessage"))
    async with f() as s:
        assert (await s.get(TgAlert, ids[0])).esc_level == 1
        assert (await s.get(TgAlert, ids[1])).esc_level == 2  # заглушен сервисными - не повторяем
    # второй повтор - тоже идет
    assert await tg_bot.escalate(f, collector.get_settings(), NOW + timedelta(minutes=16)) == 1
    assert "docker.service" in tg.of("sendMessage")[-1]["text"]


async def test_services_mute_status_keeps_units_with_infra_unit(client, tg):
    f = _factory(client)
    mute = {"until": None, "by": "admin", "at": NOW.isoformat()}
    await _server(f, name="srv-a", services_mute=mute,
                  alert_state={"units": 2, "units_sig": ["docker.service", "app.service"], "web_5xx": 2})
    await _server(f, name="srv-b", services_mute=mute, alert_state={"units": 2, "units_sig": ["app.service"]})
    async with f() as s:
        text = await tg_bot.status_text(s, None, NOW)
        muted = await tg_bot.mutes_text(s, None, NOW, "Europe/Moscow")
    lines = {ln.split("</b>")[0].removeprefix("<b>"): ln for ln in text.splitlines() if ln.startswith("<b>")}
    assert "🔕 Systemd: упал юнит" not in lines["srv-a"] and "Systemd: упал юнит" in lines["srv-a"]
    assert "🔕 " in lines["srv-a"]  # 5xx молчит
    assert "🔕 " in lines["srv-b"]
    assert "srv-a</b>: сервисные алерты бессрочно (юниты алертят: лежит инфраструктурный)" in muted
    assert "srv-b</b>: сервисные алерты бессрочно" in muted and "srv-b</b>: сервисные алерты бессрочно (" not in muted
