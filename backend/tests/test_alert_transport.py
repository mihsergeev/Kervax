"""Транспорт алертов: длинные и битые сообщения, отказ Telegram навсегда, умерший вебхук,
недоступный Telegram, подделка строк алерта именем от агента, разметка в вебхуке."""
import html
import logging
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from sqlalchemy import select

from app import alert_delivery, alerts, collector, tg_fmt
from app.config import Settings
from app.models import AlertEvent, NotificationDelivery, NotificationEvent, Server


class _Resp:
    def __init__(self, data, code=200):
        self._data, self.status_code = data, code

    def json(self):
        return self._data

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


def _ok():
    FakeHTTP.next_id += 1
    return _Resp({"ok": True, "result": {"message_id": FakeHTTP.next_id}})


class FakeHTTP:
    """Подмена httpx.AsyncClient: answer(url, json) решает, что ответить (или что бросить)."""
    calls: list = []
    made = 0
    next_id = 100
    answer = None

    def __init__(self, *a, **k):
        FakeHTTP.made += 1

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def post(self, url, json=None):
        FakeHTTP.calls.append((url, dict(json or {})))
        return FakeHTTP.answer(url, json) if FakeHTTP.answer else _ok()

    @classmethod
    def tg(cls) -> list[dict]:
        return [j for u, j in cls.calls if u.endswith("/sendMessage")]

    @classmethod
    def hook(cls) -> list[dict]:
        return [j for u, j in cls.calls if u.startswith("https://hook.example.com")]


@pytest.fixture
def http(monkeypatch):
    FakeHTTP.calls, FakeHTTP.made, FakeHTTP.next_id, FakeHTTP.answer = [], 0, 100, None
    monkeypatch.setattr("app.alerts.httpx.AsyncClient", FakeHTTP)
    return FakeHTTP


def _cfg(**kw):
    return {"telegram_token": "fake-token-example", "telegram_chat": "-100", "telegram_api": "",
            "webhook": "", "tg_buttons": False, "flood_threshold": 6, "routes": {}, **kw}


def _msg(name="node-a", text="", *, sid=1):
    return alerts.Msg(text or f"🔴 <b>{name}</b>: диск заполнен", "servers", "", "disk", name, ref=f"srv:{sid}")


def _factory(client):
    return client._transport.app.state.session_factory  # noqa: SLF001


# ---- длина и разметка (веб 6) ----

def test_clip_keeps_tags_and_entities_whole():
    body = "".join(f"строка {i}: a &amp; b <i>x</i>\n" for i in range(400))
    text = f"<b>{body}</b><pre>" + "лог &lt;tail&gt; " * 400 + "</pre>"
    out = alerts._clip(text, True)  # noqa: SLF001
    assert alerts._u16(out) <= 4096  # noqa: SLF001
    assert out.endswith("...</b>")  # отрезано по переносу строки, <b> закрыт
    tail = out[:-len("...</b>")]
    assert tail.endswith("</i>") and tail.count("<i>") == tail.count("</i>")
    # посреди тега и сущности не режется
    cut = alerts._clip("<b>" + "x" * 3990 + '<a href="https://example.com/">y</a> &amp; z' * 5, True)  # noqa: SLF001
    assert "<a href=\"https" not in cut.rsplit("...", 1)[1] and not cut.split("...")[0].endswith("&am")
    assert cut.endswith("</b>")
    assert alerts._clip("коротко", True) == "коротко"  # noqa: SLF001


def test_clip_counts_emoji_as_two():
    out = alerts._clip("🔴" * 3000, False)  # noqa: SLF001
    assert alerts._u16(out) <= 4000 and out.endswith("...")  # noqa: SLF001


async def test_long_text_is_clipped_and_sent(http):
    text = "🔴 <b>node-a</b>\n" + "\n".join(f"контейнер web-{i} &amp; db" for i in range(1000))
    assert await alerts.dispatch(_cfg(), True, [_msg(text=text)], 0, parse_mode="HTML")
    sent = http.tg()
    assert len(sent) == 1 and sent[0]["parse_mode"] == "HTML"
    assert len(sent[0]["text"]) <= 4000 and sent[0]["text"].endswith("...")


async def test_bad_markup_is_resent_as_plain_text(http):
    def answer(url, j):
        if j.get("parse_mode"):
            return _Resp({"ok": False, "description": "Bad Request: can't parse entities"}, 400)
        return _ok()

    http.answer = answer
    markup = {"inline_keyboard": [[{"text": "взял", "callback_data": "kx:1:ak"}]]}
    mid = await alerts.tg_send("", "fake-token-example", "-100", "🔴 <b>node-a</b> &lt;1&gt; &amp; <i>x",
                               "HTML", markup)
    assert mid == 101
    first, second = http.tg()
    assert first["parse_mode"] == "HTML"
    assert "parse_mode" not in second and second["reply_markup"] == markup
    assert second["text"] == "🔴 node-a <1> & x"


async def test_rejected_twice_is_not_repeated_and_logged(http, caplog):
    """Telegram отказал и обычному тексту: повтор этого сообщения не поможет, а повтор всей пачки
    из-за него раньше слал уже доставленное каждый тик. Ошибка - в журнале (ERROR)."""
    def answer(url, j):
        if "node-b" in j["text"]:
            return _Resp({"ok": False, "description": "Bad Request: message is too long"}, 400)
        return _ok()

    http.answer = answer
    with caplog.at_level(logging.ERROR, logger="kervax.alerts"):
        ok = await alerts.dispatch(_cfg(), True, [_msg("node-a"), _msg("node-b")], 0, parse_mode="HTML")
    assert ok is True
    assert len(http.tg()) == 3  # node-a, node-b с разметкой и node-b обычным текстом
    errs = [r for r in caplog.records if r.levelno == logging.ERROR and r.name == "kervax.alerts"]
    assert errs and "message is too long" in errs[0].getMessage() and "node-b" in errs[0].getMessage()


async def test_rejected_error_is_visible_in_send_alert(http):
    """Кнопка "проверить" в настройках видит отказ: chat not found не выдается за успех."""
    http.answer = lambda url, j: _Resp({"ok": False, "description": "Bad Request: chat not found"}, 400)
    errors = await alerts.send_alert(_cfg(), "проверка")
    assert errors.rejected == 1 and len(errors) == 1
    # что делать, а не голое HTTP 400; исходный ответ Telegram остается в скобках
    assert errors[0].startswith("Telegram: бот не состоит в чате ")
    assert errors[0].endswith("(HTTP 400: Bad Request: chat not found)")


@pytest.mark.parametrize("fail", ["connect", "timeout", "502", "429"])
async def test_network_errors_are_retried(http, fail):
    def answer(url, j):
        if fail == "connect":
            raise httpx.ConnectError("refused")
        if fail == "timeout":
            raise httpx.ReadTimeout("slow")
        return _Resp({"ok": False, "description": "Too Many Requests: retry after 5"}, int(fail))

    http.answer = answer
    assert await alerts.dispatch(_cfg(), True, [_msg()], 0, parse_mode="HTML") is False


@pytest.mark.parametrize("recovery", [False, True])
async def test_partial_server_batch_retries_only_failed_message(client, http, recovery):
    factory = _factory(client)
    now = datetime.now(timezone.utc)
    cfg = Settings(alert_telegram_token="fake-token-example", alert_telegram_chat="-100")
    report = {"cpu_temp": 40 if recovery else 95, "conntrack_count": 30 if recovery else 95,
              "conntrack_max": 100, "uptime_seconds": 100000, "clock_unix": int(now.timestamp())}
    async with factory() as session:
        session.add(Server(name="node-a", token_hash="example", enabled=True, last_seen=now,
                           created_at=now - timedelta(days=1), last_report=report,
                           temp_alert_c=80, conntrack_alert_percent=80, alert_sustain_seconds=0,
                           alert_state={"temp": 1, "conntrack": 1} if recovery else {},
                           backup_not_required=True))
        await session.commit()

    def answer(_url, payload):
        if "conntrack" in payload["text"].lower():
            return _Resp({"ok": False, "description": "Bad Gateway"}, 502)
        return _ok()

    http.answer = answer
    await collector.evaluate_servers(factory, cfg, now)
    async with factory() as session:
        server = (await session.scalars(select(Server))).one()
        assert server.alert_state.get("temp", 0) == int(not recovery)
        # Ownership advances the observed state even while one POST is pending.
        assert server.alert_state.get("conntrack", 0) == int(not recovery)
        jobs = list(await session.scalars(select(NotificationDelivery).order_by(NotificationDelivery.id)))
        assert sorted(job.status for job in jobs) == ["confirmed", "pending"]
        assert len(list(await session.scalars(select(AlertEvent)))) == 1
        later = now + timedelta(minutes=1)
        server.last_seen = later
        server.last_report = {**report, "clock_unix": int(later.timestamp()), "uptime_seconds": 100030}
        await session.commit()

    assert len(http.tg()) == 2
    http.answer = None
    await collector.evaluate_servers(factory, cfg, later)
    assert len(http.tg()) == 3 and "conntrack" in http.tg()[-1]["text"].lower()
    async with factory() as session:
        server = (await session.scalars(select(Server))).one()
        assert server.alert_state["conntrack"] == int(not recovery)
        events = await session.scalars(select(AlertEvent).where(AlertEvent.kind.in_(("temp", "conntrack"))))
        assert sorted((event.kind, event.recovery) for event in events) == [
            ("conntrack", recovery), ("temp", recovery),
        ]


async def test_partial_dispatch_reports_original_indices_after_storm_and_notes(client, http):
    factory = _factory(client)
    messages = [_msg(f"node-{letter}") for letter in "abc"]
    messages.insert(1, alerts.Msg("другое сообщение", kind="temp"))
    async with factory() as session:
        session.add(Server(id=1, name="notes", token_hash="example", note="проверить диск"))
        await session.commit()

    def answer(_url, payload):
        if "другое сообщение" in payload["text"]:
            return _Resp({"ok": False, "description": "Bad Gateway"}, 502)
        return _ok()

    http.answer = answer
    finished = set()
    assert not await alerts.dispatch(_cfg(), True, messages, 0, parse_mode="HTML",
                                     session_factory=factory, finished=finished)
    assert len(http.tg()) == 2
    assert finished == {0, 2, 3}


async def test_partial_dispatch_preserves_retry_after_group_fallback(http):
    cfg = _cfg(routes={"main": "rest", "chats": [{"chat": "-200", "server_groups": ["edge"]}]})
    messages = [alerts.Msg("обычный алерт", "servers"), alerts.Msg("групповой алерт", "servers", "edge")]

    def answer(_url, payload):
        if "групповой алерт" in payload["text"]:
            return _Resp({"ok": False, "description": "Bad Gateway"}, 502)
        return _ok()

    http.answer = answer
    finished = set()
    assert not await alerts.dispatch(cfg, True, messages, 0, finished=finished)
    assert [message["chat_id"] for message in http.tg()] == ["-100", "-200", "-100"]
    assert finished == {0}


@pytest.mark.parametrize("lost_response", [False, True])
async def test_oom_is_checkpointed_when_the_rest_of_the_batch_retries(client, http, lost_response):
    factory = _factory(client)
    now = datetime.now(timezone.utc)
    cfg = Settings(alert_telegram_token="fake-token-example", alert_telegram_chat="-100")
    async with factory() as session:
        for name in ("node-a", "node-b"):
            session.add(Server(name=name, token_hash=name, enabled=True, last_seen=now, oom_total=1,
                               created_at=now - timedelta(days=1), last_report={"uptime_seconds": 100000},
                               backup_not_required=True))
        await session.commit()

    def answer(_url, payload):
        if "node-a" in payload["text"]:
            if lost_response:
                raise httpx.ReadTimeout("reply lost after sending")
            return _ok()
        raise httpx.ConnectError("connection not opened")

    http.answer = answer
    await collector.evaluate_servers(factory, cfg, now)
    async with factory() as session:
        servers = {s.name: s for s in await session.scalars(select(Server))}
        assert servers["node-a"].alert_state["oom_seen"] == 1
        assert servers["node-b"].alert_state["oom_seen"] == 1
        jobs = list(await session.scalars(select(NotificationDelivery).order_by(NotificationDelivery.id)))
        assert jobs[0].status == ("uncertain" if lost_response else "confirmed")
        assert jobs[1].status == "pending"
        assert len(list(await session.scalars(select(AlertEvent)))) == int(not lost_response)

    http.answer = None
    await alert_delivery.drain(factory, _cfg(), now + timedelta(minutes=1))
    assert sum("node-a" in j["text"] for j in http.tg()) == 1
    if lost_response:
        # The shared bot circuit survives cycles; ambiguity is never history.
        assert len(http.tg()) == 1
        async with factory() as session:
            assert list(await session.scalars(select(AlertEvent))) == []
        await alert_delivery.drain(factory, _cfg(), now + timedelta(minutes=16))
        copies = [j["text"] for j in http.tg() if "node-a" in j["text"]]
        assert len(copies) == 2 and "не подтверждена" in copies[-1]
    assert "node-b" in http.tg()[-1]["text"]
    async with factory() as session:
        names = list(await session.scalars(select(AlertEvent.target).where(AlertEvent.kind == "oom")))
        assert sorted(names) == ["node-a", "node-b"]
        assert len(list(await session.scalars(select(NotificationEvent).where(
            NotificationEvent.payload["message"]["kind"].as_string() == "oom")))) == 2
        server = await session.scalar(select(Server).where(Server.name == "node-a"))
        server.oom_total = 2
        server.last_seen = now + timedelta(hours=2)
        await session.commit()
    await collector.evaluate_servers(factory, cfg, now + timedelta(hours=2))
    assert sum("node-a" in j["text"] for j in http.tg() if "(OOM)" in j["text"]) == (3 if lost_response else 2)


async def test_uncertain_oom_digest_checkpoints_only_oom(http):
    def lost(_url, _payload):
        raise httpx.ReadTimeout("")

    http.answer = lost
    oom = alerts.Msg("OOM", "servers", "", "oom", "node-a", ref="srv:1")
    finished = set()
    assert not await alerts.dispatch(_cfg(), True, [oom, _msg("node-b")], 2, oom_finished=finished)
    assert len(http.tg()) == 1
    assert finished == {1}


async def test_uncertain_oom_in_group_does_not_fall_back_to_main_chat(http):
    def lost(_url, _payload):
        raise httpx.ReadTimeout("")

    http.answer = lost
    cfg = _cfg(routes={"main": "rest", "chats": [{"chat": "-200", "server_groups": ["edge"]}]})
    oom = alerts.Msg("OOM", "servers", "edge", "oom", "node-a", ref="srv:1")
    finished = set()
    assert await alerts.dispatch(cfg, True, [oom], 0, oom_finished=finished)
    assert [j["chat_id"] for j in http.tg()] == ["-200"]
    assert finished == {1}


async def test_server_error_text_has_no_token(http):
    http.answer = lambda url, j: _Resp({"ok": False, "description": "Bad Gateway"}, 502)
    errors = await alerts.send_alert(_cfg(), "x")
    assert errors == ["Telegram: HTTP 502: Bad Gateway"] and errors.rejected == 0
    assert "fake-token-example" not in errors[0]


# ---- вебхук против Telegram (бэкенд 9) ----

async def test_dead_webhook_does_not_repeat_telegram(client, http):
    f = _factory(client)
    async with f() as session:
        server = Server(name="node-a", token_hash="fixture-webhook-source", enabled=True)
        session.add(server)
        await session.commit()
        sid = server.id
    now = datetime.now(timezone.utc)

    def answer(url, j):
        if url.startswith("https://hook.example.com"):
            return _Resp({}, 500)
        return _ok()

    http.answer = answer
    cfg = _cfg(webhook="https://hook.example.com/in/fake-token-example")
    assert await alerts.dispatch(cfg, True, [_msg(sid=sid)], 0, parse_mode="HTML", session_factory=f, now=now)
    async with f() as s:
        jobs = list(await s.scalars(select(NotificationDelivery).order_by(NotificationDelivery.id)))
        hook = next(job for job in jobs if job.target["type"] == "webhook")
        telegram = next(job for job in jobs if job.target["type"] == "telegram")
        assert hook.status == "pending" and hook.attempts == 1 and hook.last_error
        assert telegram.status == "confirmed" and telegram.message_id
        assert "fake-token-example" not in repr(hook.target) + hook.last_error
    assert len(http.tg()) == 1 and len(http.hook()) == 1
    # Вебхук ожил: worker повторяет только его после сохраненного backoff.
    http.answer = None
    await alert_delivery.drain(f, cfg, now + timedelta(minutes=1))
    async with f() as s:
        jobs = list(await s.scalars(select(NotificationDelivery)))
        assert all(job.status == "confirmed" and not job.last_error for job in jobs)
    assert len(http.tg()) == 1 and len(http.hook()) == 2


async def test_both_channels_down_is_retried(http):
    def answer(url, j):
        raise httpx.ConnectError("refused")

    http.answer = answer
    cfg = _cfg(webhook="https://hook.example.com/in")
    assert await alerts.dispatch(cfg, True, [_msg()], 0, parse_mode="HTML") is False


async def test_webhook_alone_still_retried(http):
    http.answer = lambda url, j: _Resp({}, 503)
    cfg = _cfg(telegram_token="", telegram_chat="", webhook="https://hook.example.com/in")
    assert await alerts.dispatch(cfg, True, [_msg()], 0, parse_mode="HTML") is False


# ---- недоступный Telegram (бэкенд 8) ----

async def test_telegram_timeout_skips_the_rest(http):
    def answer(url, j):
        raise httpx.ConnectTimeout("timed out")

    http.answer = answer
    msgs = [_msg(f"node-{c}") for c in "abcd"]
    assert await alerts.dispatch(_cfg(), True, msgs, 0, parse_mode="HTML") is False
    assert len(http.tg()) == 1  # остальные три не пытались, повтор на следующем тике
    assert http.made == 1  # один клиент на всю пачку


async def test_one_client_per_dispatch(http):
    cfg = _cfg(webhook="https://hook.example.com/in")
    # разные тексты, чтобы не склеились штормом
    msgs = [alerts.Msg(f"🔴 <b>{n}</b>: диск {90 + i}%", "servers", "", "disk", n, ref=f"srv:{i}")
            for i, n in enumerate(("node-a", "node-b", "node-c"))]
    assert await alerts.dispatch(cfg, True, msgs, 0, parse_mode="HTML")
    # клиент Telegram и клиент вебхука (свой транспорт, app/net_guard.py) - по одному на пачку
    assert len(http.tg()) == 3 and len(http.hook()) == 3 and http.made == 2


# ---- значения от агента (веб 13) ----

def test_agent_values_cannot_forge_lines():
    evil = "web\n✅ db-a: снова на связи"
    assert tg_fmt.names([evil, "db\r\n"]) == "web ✅ db-a: снова на связи, db"
    text = tg_fmt.render("🔴🐳", tg_fmt.link(evil, "https://example.com/s/1"), "Контейнер\nупал",
                         [tg_fmt.fact("Контейнер", evil), "под\tweb\x00-1"])
    assert len(text.split("\n")) == 4  # имя, что случилось, две строки конкретики
    assert "\t" not in text and "\x00" not in text
    line = tg_fmt.one_line("🔴🐳", "node-a", "упал", [evil])
    assert "\n" not in line
    assert "\n" not in tg_fmt.recovery("node-a", "снова\nна связи")
    assert tg_fmt.flat("a\u2028b\u202ec") == "a b c"
    # clean для целых текстов переносы оставляет
    assert tg_fmt.clean("строка 1\nстрока 2") == "строка 1\nстрока 2"


def test_agent_values_are_clipped():
    long = "m" * 500
    assert len(tg_fmt.names([long])) == tg_fmt.VALUE_MAX and tg_fmt.names([long]).endswith("...")
    assert len(tg_fmt.clip(long, 50)) == 50
    assert tg_fmt.clip("коротко") == "коротко"
    assert len(tg_fmt.fact("Mount", long * 3)) <= len("Mount: ") + tg_fmt.FACT_LEN
    assert tg_fmt.field("  /data\n ") == "/data"


# ---- разметка в вебхуке (веб 17c) ----

async def test_webhook_gets_plain_escaped_text(http):
    name = "[жми](https://example.com/x) @everyone <@123>"
    text = f'🔴 <a href="https://example.com/s/1">node-a</a>: контейнер {html.escape(name)} &amp; db'
    cfg = _cfg(telegram_token="", telegram_chat="", webhook="https://hook.example.com/in")
    assert await alerts.dispatch(cfg, True, [_msg(text=text)], 0, parse_mode="HTML")
    (body,) = http.hook()
    assert body["text"] == ("🔴 node-a: контейнер \\[жми\\]\\(https://example.com/x\\) @\u200beveryone "
                            "\\<@\u200b123\\> & db")
    # без parse_mode текст не HTML: теги не снимаются, но разметка экранируется все равно
    assert alerts.webhook_text("a<b> [x]") == "a\\<b\\> \\[x\\]"


# ---- точные ключи мьюта (для кнопки "заглушить") ----

def test_msg_mutes_survive_tail_and_storm():
    m = alerts.Msg("🔴 node-a: диск", "servers", "", "disk", "node-a", ref="srv:1", mutes=["disk:/data"])
    assert alerts.Msg("x").mutes == []
    assert m.tail("\nеще").mutes == ["disk:/data"]
    short = alerts.Msg("🔴 node-a: диск", kind="disk", target="node-a", full="полный", mutes=["disk:/"])
    assert short.tail("\nхвост", "\nкоротко").mutes == ["disk:/"]
    own = (("node-a", ["/data"]), ("node-b", ["/data", "/var"]), ("node-c", []))
    parts = [alerts.Msg(f"🔴 {n}: диск заполнен", "servers", "", "disk", n, ref=f"srv:{i}",
                        mutes=[f"disk:{p}" for p in mts])
             for i, (n, mts) in enumerate(own, start=1)]
    (storm,) = alerts.merge_storm(parts)
    assert storm.mutes == ["disk:/data", "disk:/var"]
    assert storm.tail("\n📝 заметка").mutes == storm.mutes


@pytest.mark.parametrize("code,data,want", [
    (403, {"description": "Forbidden: bot was blocked by the user"}, "бота заблокировали"),
    (403, {"description": "Forbidden: bot can't initiate conversation with a user"}, "нажмите Start"),
    (403, {"description": "Forbidden: bot was kicked from the supergroup chat"}, "удалили из чата -100"),
    (400, {"description": "Bad Request: group chat was upgraded to a supergroup chat",
           "parameters": {"migrate_to_chat_id": -1009}}, "новый id -1009"),
    (401, {"description": "Unauthorized"}, "токен бота неверный"),
    (404, {"description": "Not Found"}, "проверьте токен и адрес API"),
])
def test_tg_rejection_says_what_to_do(code, data, want):
    msg = alerts._tg_error(_Resp(data, code), code, "-100")
    assert want in msg and msg.endswith(f"(HTTP {code}: {data['description']})")


def test_tg_unknown_rejection_stays_raw():
    r = _Resp({"description": "Bad Request: something new"}, 400)
    assert alerts._tg_error(r, 400, "-100") == "HTTP 400: Bad Request: something new"
