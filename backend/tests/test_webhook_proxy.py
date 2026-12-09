"""Вебхук через прокси из окружения: панель решает "через прокси или напрямую" так же, как решит
httpx. Через прокси - общий клиент (адрес резолвит прокси, имя проверяется по DNS панели),
напрямую - свой транспорт с проверкой и закреплением адреса (net_guard.MonitorTransport).
Раньше решение принимал urllib, и NO_PROXY он читает иначе: вебхук, который httpx отправил бы
через прокси, шел напрямую и не доходил там, где выход только через прокси, а с NO_PROXY со
схемой или портом шел напрямую без закрепления адреса.

net_guard.env_proxied повторяет приватную логику httpx (_utils.get_environment_proxies,
URLPattern): сравнение с самим клиентом ниже ловит ее изменение при обновлении httpx."""

import httpx
import pytest

from app import alerts, net_guard

_PROXY_VARS = ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "NO_PROXY",
               "https_proxy", "http_proxy", "all_proxy", "no_proxy")
_PROXY = "http://proxy.example.test:3128"

_ENVS = [
    {},
    {"HTTPS_PROXY": _PROXY},
    {"HTTP_PROXY": _PROXY},
    {"ALL_PROXY": _PROXY},
    {"HTTP_PROXY": _PROXY, "HTTPS_PROXY": _PROXY},
    {"HTTP_PROXY": _PROXY, "HTTPS_PROXY": _PROXY, "NO_PROXY": ".example.test"},
    {"HTTP_PROXY": _PROXY, "HTTPS_PROXY": _PROXY, "NO_PROXY": "example.test"},
    {"HTTP_PROXY": _PROXY, "HTTPS_PROXY": _PROXY, "NO_PROXY": "https://chat.example.test"},
    {"HTTP_PROXY": _PROXY, "HTTPS_PROXY": _PROXY, "NO_PROXY": "chat.example.test:8443"},
    {"HTTP_PROXY": _PROXY, "HTTPS_PROXY": _PROXY, "NO_PROXY": "*"},
    {"HTTP_PROXY": _PROXY, "HTTPS_PROXY": _PROXY, "NO_PROXY": "192.0.2.10,localhost,::1"},
    {"HTTP_PROXY": _PROXY, "HTTPS_PROXY": _PROXY, "NO_PROXY": " mattermost , .internal.example.test"},
    {"ALL_PROXY": _PROXY, "NO_PROXY": "chat.example.test"},
]
_URLS = [
    "http://example.test/hooks/x", "https://example.test/hooks/x", "https://chat.example.test/hooks/x",
    "http://chat.example.test/hooks/x", "https://chat.example.test:8443/hooks/x",
    "http://chat.example.test:8443/hooks/x", "https://notexample.test/hooks/x",
    "http://192.0.2.10/hooks/x", "http://[::1]:8065/hooks/x", "http://localhost:8065/hooks/x",
    "http://mattermost:8065/hooks/x", "https://hook.internal.example.test/x",
]


def _set_env(monkeypatch, env: dict) -> None:
    for name in _PROXY_VARS:
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)


@pytest.mark.parametrize("env", _ENVS, ids=lambda e: ",".join(f"{k}={v}" for k, v in e.items()) or "none")
def test_env_proxied_matches_httpx(monkeypatch, env):
    _set_env(monkeypatch, env)
    client = httpx.AsyncClient()
    for url in _URLS:
        httpx_proxied = client._transport_for_url(httpx.URL(url)) is not client._transport
        assert net_guard.env_proxied(url) == httpx_proxied, url


async def _hook_client(url: str):
    link = alerts._Link()
    try:
        http = await link.client(url)
        return net_guard.env_proxied(url), isinstance(http._transport, net_guard.MonitorTransport)
    finally:
        await link.close()


@pytest.mark.parametrize("no_proxy, url, proxied", [
    # NO_PROXY=.example.test не снимает прокси с самого example.test (у httpx это all://*.example.test)
    (".example.test", "http://example.test/hooks/x", True),
    # со схемой и с портом httpx снимает прокси - значит, вебхук идет напрямую и с закреплением адреса
    ("https://chat.example.test", "https://chat.example.test/hooks/x", False),
    ("chat.example.test:8443", "https://chat.example.test:8443/hooks/x", False),
])
async def test_webhook_follows_httpx_proxy_choice(monkeypatch, no_proxy, url, proxied):
    _set_env(monkeypatch, {"HTTP_PROXY": _PROXY, "HTTPS_PROXY": _PROXY, "NO_PROXY": no_proxy})
    assert await _hook_client(url) == (proxied, not proxied)


async def test_webhook_through_proxy_is_posted_to_the_proxy(monkeypatch):
    """Случай из ревью: NO_PROXY=.example.test, вебхук http://example.test/... уходит в прокси."""
    _set_env(monkeypatch, {"HTTP_PROXY": _PROXY, "HTTPS_PROXY": _PROXY, "NO_PROXY": ".example.test"})
    seen = []

    async def resolve(host, timeout):
        return ["192.0.2.10"]

    async def via_proxy(self, request):
        seen.append(("proxy", str(request.url)))
        return httpx.Response(200, request=request)

    async def direct(self, request):
        seen.append(("direct", str(request.url)))
        raise httpx.ConnectError("no route", request=request)

    monkeypatch.setattr(net_guard, "_resolve", resolve)
    async def send(self, request):
        return await self._kervax_send(self, request)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "__init__", _proxy_aware_init(via_proxy, direct))
    cfg = {"telegram_token": "", "telegram_chat": "", "webhook": "http://example.test/hooks/x"}
    assert await alerts.send_alert(cfg, "диск заполнен") == []
    assert seen == [("proxy", "http://example.test/hooks/x")]


def _proxy_aware_init(via_proxy, direct):
    real_init = httpx.AsyncHTTPTransport.__init__

    def init(self, *args, proxy=None, **kwargs):
        real_init(self, *args, proxy=proxy, **kwargs)
        self._kervax_send = via_proxy if proxy is not None else direct

    return init
