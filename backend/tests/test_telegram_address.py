"""Адрес Bot API (свой сервер из настроек или env панели, по умолчанию api.telegram.org) проверяется
и закрепляется на каждом запросе, как адрес вебхука (test_webhook_address.py): раньше его смотрели
только при сохранении, и имя, сменившее ответ DNS, или адрес из env уводили запрос с токеном бота к
метаданным облака. Все клиенты Telegram (алерты, правки, бот, привязка чата, само-проверка канала)
идут одним путем - alerts.tg_request."""

import re
import types

import httpx
import pytest

from app import alerts, heartbeat, net_guard, tg_bot
from app.api import auth as auth_api

TOKEN = "123456:TEST-token"
CHAT = "-1001234567890"
API = "http://tg.example.test:8081"
_PROXY = "http://proxy.example.test:3128"


@pytest.fixture(autouse=True)
def no_proxy(monkeypatch):
    for name in ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "NO_PROXY",
                 "https_proxy", "http_proxy", "all_proxy", "no_proxy"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def net(monkeypatch):
    """DNS панели (answers) и соединения транспорта (sent): куда ушел запрос, Host и SNI."""
    state = types.SimpleNamespace(answers={"tg.example.test": ["192.0.2.10"]}, sent=[], resolved=[])

    async def resolve(host, timeout):
        state.resolved.append(host)
        return list(state.answers.get(host, []))

    async def send(self, request):
        state.sent.append((request.url.host, request.headers.get("host"), request.extensions.get("sni_hostname"),
                           request.url.path.rsplit("/", 1)[-1]))
        method = request.url.path.rsplit("/", 1)[-1]
        if method == "getMe":
            return httpx.Response(200, json={"ok": True, "result": {"username": "kxbot"}}, request=request)
        if method == "getUpdates":
            return httpx.Response(200, json={"ok": True, "result": []}, request=request)
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 7}}, request=request)

    async def no_sleep(_):
        return None

    monkeypatch.setattr(net_guard, "_resolve", resolve)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    monkeypatch.setattr(heartbeat, "asyncio", types.SimpleNamespace(sleep=no_sleep))  # повтор само-проверки
    return state


def _cfg(api=API):
    return {"telegram_token": TOKEN, "telegram_chat": CHAT, "telegram_api": api, "webhook": ""}


# каждый клиент Telegram в панели: (имя, вызов)
_CALLERS = [
    ("send_alert", lambda cfg: alerts.send_alert(cfg, "диск заполнен")),
    ("tg_send", lambda cfg: alerts.tg_send(cfg["telegram_api"], TOKEN, CHAT, "проверка чата")),
    ("tg_edit", lambda cfg: alerts.tg_edit(cfg, CHAT, 7, "✅ снова в норме", None)),
    ("bot", lambda cfg: tg_bot._call(cfg, "getMe", {})),
    ("bot_poll", lambda cfg: tg_bot._call(cfg, "getUpdates", {"offset": 1, "timeout": 25}, timeout=40)),
    ("probe", lambda cfg: heartbeat.probe_alert_channel(cfg)),
    ("link_bot", lambda cfg: auth_api._bot_name(alerts.tg_base(cfg["telegram_api"]), TOKEN)),
    ("link_confirm", lambda cfg: alerts.tg_request(f"{alerts.tg_base(cfg['telegram_api'])}/bot{TOKEN}/getUpdates",
                                                   params={"limit": 100}, method="GET", timeout=15)),
]


async def _call(caller, cfg):
    try:
        return await caller(cfg)
    except Exception as exc:  # noqa: BLE001 - ошибка вызова проверяется отдельно
        return exc


@pytest.mark.parametrize("name, caller", _CALLERS, ids=[n for n, _ in _CALLERS])
async def test_every_telegram_client_is_pinned(net, name, caller):
    result = await _call(caller, _cfg())
    assert not isinstance(result, Exception), result
    assert net.sent and all(s[:3] == ("192.0.2.10", "tg.example.test:8081", "tg.example.test") for s in net.sent)
    assert "tg.example.test" in net.resolved


@pytest.mark.parametrize("name, caller", _CALLERS, ids=[n for n, _ in _CALLERS])
async def test_every_telegram_client_refuses_rebinding_to_metadata(net, name, caller):
    net.answers["tg.example.test"] = ["169.254.169.254"]
    result = await _call(caller, _cfg())
    assert net.sent == []
    if isinstance(result, Exception):
        assert str(result) == alerts.TG_FORBIDDEN_TEXT
        assert TOKEN not in repr(result)


@pytest.mark.parametrize("api", ["http://169.254.169.254", "http://[fd00:ec2::254]:8081",
                                 "http://metadata.google.internal", "http://[::ffff:169.254.169.254]"])
async def test_metadata_api_from_env_is_refused_without_a_request(net, api):
    """Адрес из env (KERVAX_ALERT_TELEGRAM_API) мимо проверки при сохранении: закрыт при отправке."""
    assert await alerts.send_alert(_cfg(api), "диск заполнен") == [f"Telegram: {alerts.TG_FORBIDDEN_TEXT}"]
    assert await heartbeat.probe_alert_channel(_cfg(api)) is False
    assert net.sent == []


async def test_default_api_keeps_working_pinned(net):
    net.answers["api.telegram.org"] = ["192.0.2.20"]
    assert await alerts.send_alert(_cfg(""), "диск заполнен") == []
    assert net.sent == [("192.0.2.20", "api.telegram.org", "api.telegram.org", "sendMessage")]
    assert alerts.tg_base("") == alerts.tg_base(None) == "https://api.telegram.org"


async def test_rebinding_mid_batch_stops_the_rest_with_a_reason(net, monkeypatch):
    real_class = net_guard.ip_class
    monkeypatch.setattr(net_guard, "ip_class",
                        lambda ip: net_guard.PUBLIC if ip == "198.51.100.10" else real_class(ip))
    net.answers["tg.example.test"] = ["198.51.100.10"]
    async with alerts._link():
        first = await alerts.send_alert(_cfg(), "первое")
        net.answers["tg.example.test"] = ["192.0.2.10"]  # публичное имя посреди пачки ушло во внутреннюю сеть
        second = await alerts.send_alert(_cfg(), "второе")
        third = await alerts.send_alert(_cfg(), "третье")
    assert first == []
    assert second == third == [f"Telegram: {alerts.TG_INTERNAL_TEXT}"]
    assert len(net.sent) == 1


async def test_name_without_dns_answer_is_explained(net):
    net.answers.clear()
    assert await alerts.send_alert(_cfg(), "диск заполнен") == [f"Telegram: {alerts.TG_DNS_TEXT}"]
    assert net.sent == []


def _proxy_aware_init():
    real_init = httpx.AsyncHTTPTransport.__init__

    def init(self, *args, proxy=None, **kwargs):
        real_init(self, *args, proxy=proxy, **kwargs)
        self._kervax_route = "proxy" if proxy is not None else "direct"

    return init


async def test_env_proxy_still_carries_telegram_and_checks_the_name(net, monkeypatch):
    """С прокси из окружения адрес резолвит прокси: запрос идет туда, как раньше, а имя
    проверяется по DNS панели. NO_PROXY снимает прокси так же, как у httpx, - тогда с закреплением."""
    routes = []

    async def send(self, request):
        routes.append((self._kervax_route, request.url.host))
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 7}}, request=request)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "__init__", _proxy_aware_init())
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    monkeypatch.setenv("HTTP_PROXY", _PROXY)
    monkeypatch.setenv("HTTPS_PROXY", _PROXY)
    assert await alerts.send_alert(_cfg(), "диск заполнен") == []
    assert routes == [("proxy", "tg.example.test")]

    net.answers["tg.example.test"] = ["169.254.169.254"]
    assert await alerts.send_alert(_cfg(), "диск заполнен") == [f"Telegram: {alerts.TG_FORBIDDEN_TEXT}"]
    with pytest.raises(httpx.ConnectError, match=re.escape(alerts.TG_FORBIDDEN_TEXT)):
        await tg_bot._call(_cfg(), "getMe", {})
    assert len(routes) == 1

    net.answers["tg.example.test"] = ["192.0.2.10"]
    monkeypatch.setenv("NO_PROXY", "tg.example.test")
    assert await alerts.send_alert(_cfg(), "диск заполнен") == []
    assert routes[-1] == ("direct", "192.0.2.10")


async def test_dispatch_keeps_one_client_per_address(net):
    """Пачка: Telegram и вебхук - по клиенту на адрес, сообщения пачки идут через них."""
    made = []
    real = httpx.AsyncClient

    def client(*args, **kwargs):
        made.append(kwargs.get("trust_env", True))
        return real(*args, **kwargs)

    net.answers["chat.example.test"] = ["192.0.2.11"]
    cfg = {**_cfg(), "webhook": "https://chat.example.test/hooks/x"}
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(httpx, "AsyncClient", client)
        async with alerts._link():
            for text in ("первое", "второе", "третье"):
                assert await alerts.send_alert(cfg, text) == []
    assert made == [False, False]  # без прокси: свой транспорт с закреплением, окружение не читается
    assert [s[0] for s in net.sent] == ["192.0.2.10", "192.0.2.11"] * 3


async def test_real_connection_is_pinned_and_kept_for_the_batch(monkeypatch):
    """Настоящий httpx и сокет: имя закреплено за проверенным адресом (Host - имя), а соединение
    одно на пачку - клиент на один адрес держит его между сообщениями."""
    import asyncio

    seen = {"connections": 0, "hosts": []}

    async def serve(reader, writer):
        seen["connections"] += 1
        while True:
            try:
                head = await reader.readuntil(b"\r\n\r\n")
            except (asyncio.IncompleteReadError, ConnectionError):
                break
            lines = head.decode().split("\r\n")
            headers = {k.lower(): v.strip() for k, _, v in (x.partition(":") for x in lines[1:] if x)}
            seen["hosts"].append(headers.get("host"))
            await reader.readexactly(int(headers.get("content-length", "0")))
            body = b'{"ok": true, "result": {"message_id": 7}}'
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: "
                         + str(len(body)).encode() + b"\r\n\r\n" + body)
            await writer.drain()
        writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]

    async def resolve(host, timeout):
        return ["127.0.0.1"] if host == "tg.example.test" else []

    monkeypatch.setattr(net_guard, "_resolve", resolve)
    try:
        async with alerts._link():
            for text in ("первое", "второе", "третье"):
                assert await alerts.send_alert(_cfg(f"http://tg.example.test:{port}"), text) == []
    finally:
        server.close()
    assert seen["hosts"] == [f"tg.example.test:{port}"] * 3
    assert seen["connections"] == 1
