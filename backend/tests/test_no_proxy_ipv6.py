"""NO_PROXY с IPv6 в скобках ([2001:db8::1]) httpx 0.28 превращает в all://*[2001:db8::1] и падает
на этом в конструкторе любого клиента, читающего окружение (InvalidURL): отправка алертов падала
целиком. net_guard.fix_no_proxy_env переписывает такую запись в вид, который httpx понимает (или
выбрасывает неразборную), предупреждает в лог один раз и вызывается при старте панели и
планировщика и перед каждым решением "через прокси или напрямую"."""

import logging

import httpx
import pytest

from app import alerts, net_guard

_PROXY = "http://proxy.example.test:3128"
_VARS = ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "NO_PROXY", "https_proxy", "http_proxy", "all_proxy", "no_proxy")


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in _VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(net_guard, "_NO_PROXY_WARNED", set())


@pytest.mark.parametrize("raw, fixed", [
    ("[2001:db8::1]", "2001:db8::1"),
    ("[2001:db8::1]:8080", "all://[2001:db8::1]:8080"),
    # зона link-local: без скобок httpx ее принимает
    ("[fe80::1%eth0]", "fe80::1%eth0"),
    ("[fe80::1%eth0]:8080", "all://[fe80::1%eth0]:8080"),
    (".example.test, [2001:db8::2] ,192.0.2.10", ".example.test,2001:db8::2,192.0.2.10"),
    ("example.test,a:b:c,localhost", "example.test,localhost"),  # неразборная запись выброшена
    # подсеть IPv6 httpx не разбирает ни в скобках, ни без них (all://[2001:db8::/32]) - выброшена
    ("[2001:db8::/32],2001:db8::/48,example.test", "example.test"),
])
def test_bad_entries_are_rewritten_or_dropped(raw, fixed):
    env = {"NO_PROXY": raw}
    net_guard.fix_no_proxy_env(env)
    assert env == {"NO_PROXY": fixed}


@pytest.mark.parametrize("raw", ["", "*", " example.test , .internal.example.test ", "2001:db8::1,::1,fe80::1%eth0",
                                 "https://chat.example.test,chat.example.test:8443,192.0.2.0/24"])
def test_good_values_are_left_as_they_are(raw):
    env = {"no_proxy": raw}
    net_guard.fix_no_proxy_env(env)
    assert env == {"no_proxy": raw}


def test_every_spelling_of_the_variable_is_fixed():
    env = {"NO_PROXY": "[2001:db8::1]", "no_proxy": "[2001:db8::2]", "No_Proxy": "[2001:db8::3]", "PATH": "[x]"}
    net_guard.fix_no_proxy_env(env)
    assert env == {"NO_PROXY": "2001:db8::1", "no_proxy": "2001:db8::2", "No_Proxy": "2001:db8::3", "PATH": "[x]"}


def test_real_httpx_client_builds_and_routes_like_the_entry_says(monkeypatch):
    """Настоящий httpx (версия из requirements.txt): после правки клиент строится, и адрес из записи
    идет напрямую, а прочие - через прокси; net_guard.env_proxied решает так же."""
    monkeypatch.setenv("HTTPS_PROXY", _PROXY)
    monkeypatch.setenv("HTTP_PROXY", _PROXY)
    monkeypatch.setenv("NO_PROXY", "[2001:db8::1],[2001:db8::2]:8443,.example.test")
    net_guard.fix_no_proxy_env()
    client = httpx.AsyncClient()
    for url, direct in [("http://[2001:db8::1]/hooks/x", True), ("https://[2001:db8::1]:8443/x", True),
                        ("https://[2001:db8::2]:8443/x", True), ("https://[2001:db8::2]/x", False),
                        ("https://[2001:db8::3]/x", False), ("https://chat.example.test/x", True),
                        ("https://tg.example.org/x", False)]:
        assert (client._transport_for_url(httpx.URL(url)) is client._transport) is direct, url
        assert net_guard.env_proxied(url) is not direct, url


def test_warning_is_logged_once_per_entry(caplog, monkeypatch):
    caplog.set_level(logging.WARNING, logger="kervax.net_guard")
    for _ in range(3):
        monkeypatch.setenv("NO_PROXY", "[2001:db8::1],a:b:c")
        net_guard.fix_no_proxy_env()
    texts = [r.getMessage() for r in caplog.records if r.name == "kervax.net_guard"]
    assert len(texts) == 2, texts
    assert any("[2001:db8::1]" in t and "2001:db8::1" in t for t in texts)
    assert any("a:b:c" in t and "пропущена" in t for t in texts)


async def test_alerts_are_sent_with_a_bracketed_no_proxy(monkeypatch, caplog):
    """Случай из отчета: NO_PROXY=[2001:db8::1] при прокси в окружении - алерты в Telegram (через
    прокси) и вебхук на этот адрес (напрямую, с закреплением) уходят, клиент не падает."""
    routes = []
    real_init = httpx.AsyncHTTPTransport.__init__

    def init(self, *args, proxy=None, **kwargs):
        real_init(self, *args, proxy=proxy, **kwargs)
        self._kervax_route = "proxy" if proxy is not None else "direct"

    async def send(self, request):
        routes.append((self._kervax_route, request.url.host))
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 7}}, request=request)

    async def resolve(host, timeout):
        return ["192.0.2.10"]

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "__init__", init)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    monkeypatch.setattr(net_guard, "_resolve", resolve)
    monkeypatch.setenv("HTTPS_PROXY", _PROXY)
    monkeypatch.setenv("NO_PROXY", "[2001:db8::1]")
    caplog.set_level(logging.WARNING, logger="kervax.net_guard")
    cfg = {"telegram_token": "123456:TEST-token", "telegram_chat": "-1001234567890",
           "telegram_api": "https://tg.example.test", "webhook": "https://[2001:db8::1]:8065/hooks/x"}
    assert await alerts.send_alert(cfg, "диск заполнен") == []
    assert routes == [("proxy", "tg.example.test"), ("direct", "2001:db8::1")]
    assert any("[2001:db8::1]" in r.getMessage() for r in caplog.records)


@pytest.fixture
def bracketed_no_proxy(monkeypatch):
    monkeypatch.setenv("NO_PROXY", "[2001:db8::1],example.test")


async def test_panel_start_fixes_the_environment(bracketed_no_proxy, client):
    """create_app чинит окружение до первого клиента: фиды, геолокация и прочие клиенты с trust_env
    строятся без ошибки."""
    import os

    assert os.environ["NO_PROXY"] == "2001:db8::1,example.test"
    httpx.AsyncClient()
    assert (await client.get("/api/health")).status_code == 200
