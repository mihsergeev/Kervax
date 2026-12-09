"""Сеть связи алертов (alerts._Link) с закреплением адреса: задержки при мертвом адресе, DNS через
прокси, keepalive и TLS - на настоящих сокетах, где это возможно.

Закрепленный транспорт перебирает адреса по очереди, а обычный httpx пробовал их параллельно (happy
eyeballs): мертвый IPv6 при AAAA у api.telegram.org стоил каждому сообщению и каждому вызову бота
весь connect. Теперь на адрес, кроме последнего, - TG_ADDRESS_CONNECT, семейства через одно, а
адрес, с которым вышло, идет первым."""

import asyncio
import datetime
import ssl
import time

import httpx
import pytest

from app import alerts, net_guard, tg_bot

TOKEN = "123456:TEST-token"
_V6A, _V6B, _V4 = "2001:db8::10", "2001:db8::11", "192.0.2.10"


@pytest.fixture(autouse=True)
def no_proxy(monkeypatch):
    for name in ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "NO_PROXY",
                 "https_proxy", "http_proxy", "all_proxy", "no_proxy"):
        monkeypatch.delenv(name, raising=False)


def _cfg(api="http://tg.example.test:8081", webhook=""):
    return {"telegram_token": TOKEN, "telegram_chat": "-1001234567890", "telegram_api": api, "webhook": webhook}


def _ok(request):
    return httpx.Response(200, json={"ok": True, "result": {"message_id": 7}}, request=request)


async def test_dead_ipv6_costs_one_short_attempt(monkeypatch):
    monkeypatch.setattr(alerts, "TG_ADDRESS_CONNECT", 0.3)
    tried = []

    async def resolve(host, timeout):
        return [_V6A, _V6B, _V4]

    async def send(self, request):
        connect = request.extensions["timeout"]["connect"]
        tried.append((request.url.host, connect))
        if ":" in request.url.host:  # IPv6 до хоста не доходит: молчит до таймаута
            await asyncio.sleep(connect)
            raise httpx.ConnectTimeout("timed out", request=request)
        return _ok(request)

    monkeypatch.setattr(net_guard, "_resolve", resolve)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    started = time.monotonic()
    async with alerts._link():
        for text in ("первое", "второе", "третье"):
            assert await alerts.send_alert(_cfg(), text) == []
    # бот: своя связь на каждый вызов, long polling с timeout=40
    assert (await tg_bot._call(_cfg(), "getUpdates", {"offset": 1, "timeout": 25}, timeout=40))["ok"]
    assert (await tg_bot._call(_cfg(), "getMe", {}))["ok"]
    elapsed = time.monotonic() - started
    # мертвый IPv6 - одна короткая попытка, вторым идет IPv4, а не соседний IPv6; дальше IPv4 первым
    assert tried[0] == (_V6A, 0.3)
    assert [host for host, _ in tried] == [_V6A, _V4, _V4, _V4, _V4, _V4]
    assert all(connect <= alerts.TG_TIMEOUT.connect for _, connect in tried)
    assert elapsed < 0.3 + 1.0


async def test_single_address_keeps_the_whole_connect(monkeypatch):
    """Единственный (или последний) адрес не урезается: медленный, но живой сервер доступен."""
    tried = []

    async def resolve(host, timeout):
        return [_V4]

    async def send(self, request):
        tried.append(request.extensions["timeout"]["connect"])
        return _ok(request)

    monkeypatch.setattr(net_guard, "_resolve", resolve)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    assert await alerts.send_alert(_cfg(), "диск заполнен") == []
    assert (await tg_bot._call(_cfg(), "getMe", {}, timeout=15))["ok"]
    assert tried == [alerts.TG_TIMEOUT.connect] * 2


async def test_monitor_transport_order_and_connect_are_unchanged(monkeypatch):
    """Мониторы (без address_connect) идут по адресам в порядке DNS с полным connect, как раньше."""
    tried = []

    async def resolve(host, timeout):
        return [_V6A, _V6B, _V4]

    async def send(self, request):
        tried.append((request.url.host, request.extensions["timeout"]["connect"]))
        if ":" in request.url.host:
            raise httpx.ConnectError("refused", request=request)
        return _ok(request)

    monkeypatch.setattr(net_guard, "_resolve", resolve)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    for _ in range(2):
        transport = net_guard.MonitorTransport(True, True, 2)
        async with httpx.AsyncClient(transport=transport, timeout=httpx.Timeout(5, connect=2)) as http:
            assert (await http.get("https://chat.example.test/")).status_code == 200
    assert tried == [(_V6A, 2), (_V6B, 2), (_V4, 2)] * 2


async def test_name_through_proxy_is_checked_once_per_batch(monkeypatch):
    """Через прокси имя проверяет DNS панели один раз на пачку, а не на каждое сообщение."""
    asked = []

    async def resolve(host, timeout):
        asked.append(host)
        return ["192.0.2.10"]

    async def send(self, request):
        return _ok(request)

    monkeypatch.setattr(net_guard, "_resolve", resolve)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example.test:3128")
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.example.test:3128")
    cfg = _cfg("https://tg.example.test", "https://chat.example.test/hooks/x")
    async with alerts._link():
        for text in ("первое", "второе", "третье"):
            assert await alerts.send_alert(cfg, text) == []
    assert sorted(asked) == ["chat.example.test", "tg.example.test"]
    assert await alerts.send_alert(cfg, "следующая пачка") == []
    assert len(asked) == 4


# ---- настоящие сокеты --------------------------------------------------------------------------

def _server(tag, seen):
    async def serve(reader, writer):
        seen.append((tag, "conn"))
        while True:
            try:
                head = await reader.readuntil(b"\r\n\r\n")
            except (asyncio.IncompleteReadError, ConnectionError, ssl.SSLError):
                break
            lines = head.decode().split("\r\n")
            headers = {k.lower(): v.strip() for k, _, v in (x.partition(":") for x in lines[1:] if x)}
            await reader.readexactly(int(headers.get("content-length", "0")))
            seen.append((tag, "req", headers.get("host")))
            body = b'{"ok": true, "result": {"message_id": 7, "username": "kxbot"}}'
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: "
                         + str(len(body)).encode() + b"\r\n\r\n" + body)
            await writer.drain()
        writer.close()

    return serve


async def _two_servers(seen, ssl_a=None, ssl_b=None):
    a = await asyncio.start_server(_server("A", seen), "127.0.0.1", 0, ssl=ssl_a)
    port = a.sockets[0].getsockname()[1]
    try:
        b = await asyncio.start_server(_server("B", seen), "127.0.0.2", port, ssl=ssl_b)
    except OSError:
        a.close()
        pytest.skip("127.0.0.2 недоступен на этой машине")
    return a, b, port


async def test_keepalive_follows_the_pinned_address(monkeypatch):
    """Соединение держится только для адреса, проверенного для этого же запроса: имя сменило ответ
    на другой разрешенный адрес - новое соединение туда, на метаданные - отказ без соединения."""
    seen, answer = [], {"v": []}

    async def resolve(host, timeout):
        return list(answer["v"])

    monkeypatch.setattr(net_guard, "_resolve", resolve)
    a, b, port = await _two_servers(seen)
    url = f"http://tg.example.test:{port}/bot{TOKEN}/sendMessage"
    results = []
    try:
        async with alerts._link() as link:
            for step in (["127.0.0.1"], ["127.0.0.1"], ["127.0.0.2"], ["169.254.169.254"], ["127.0.0.1"]):
                answer["v"] = step
                try:
                    results.append((await alerts.tg_request(url, json={"a": 1}, link=link)).status_code)
                except httpx.ConnectError as exc:
                    assert TOKEN not in repr(exc)
                    results.append(str(exc))
    finally:
        a.close()
        b.close()
    assert results == [200, 200, 200, alerts.TG_FORBIDDEN_TEXT, 200]
    host = f"tg.example.test:{port}"
    assert seen == [("A", "conn"), ("A", "req", host), ("A", "req", host),
                    ("B", "conn"), ("B", "req", host), ("A", "req", host)]


async def test_webhook_opens_a_connection_per_message(monkeypatch):
    """У вебхука keepalive нет: закрытое сервером простаивающее соединение не потеряет сообщение."""
    seen = []

    async def resolve(host, timeout):
        return ["127.0.0.1"]

    monkeypatch.setattr(net_guard, "_resolve", resolve)
    server = await asyncio.start_server(_server("A", seen), "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        async with alerts._link():
            for text in ("первое", "второе"):
                cfg = {"telegram_token": "", "telegram_chat": "", "webhook": f"http://chat.example.test:{port}/hooks/x"}
                assert await alerts.send_alert(cfg, text) == []
    finally:
        server.close()
    assert [s for s in seen if s[1] == "conn"] == [("A", "conn")] * 2


def _tls(tmp_path):
    """Свой CA (в SSL_CERT_FILE) и серверные контексты для имени. Расширения - те, что требует
    VERIFY_X509_STRICT контекста по умолчанию с Python 3.13."""
    x509 = pytest.importorskip("cryptography.x509")
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    now = datetime.datetime.now(datetime.timezone.utc)

    def name(cn):
        return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])

    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca = (x509.CertificateBuilder().subject_name(name("Kervax Test CA")).issuer_name(name("Kervax Test CA"))
          .public_key(ca_key.public_key()).serial_number(1)
          .not_valid_before(now - datetime.timedelta(days=1)).not_valid_after(now + datetime.timedelta(days=2))
          .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
          .add_extension(x509.KeyUsage(digital_signature=False, content_commitment=False, key_encipherment=False,
                                       data_encipherment=False, key_agreement=False, key_cert_sign=True,
                                       crl_sign=True, encipher_only=False, decipher_only=False), critical=True)
          .add_extension(x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), critical=False)
          .sign(ca_key, hashes.SHA256()))
    (tmp_path / "ca.pem").write_bytes(ca.public_bytes(serialization.Encoding.PEM))

    def server(host):
        key = ec.generate_private_key(ec.SECP256R1())
        cert = (x509.CertificateBuilder().subject_name(name(host)).issuer_name(ca.subject)
                .public_key(key.public_key()).serial_number(x509.random_serial_number())
                .not_valid_before(now - datetime.timedelta(days=1)).not_valid_after(now + datetime.timedelta(days=2))
                .add_extension(x509.SubjectAlternativeName([x509.DNSName(host)]), critical=False)
                .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
                .add_extension(x509.KeyUsage(digital_signature=True, content_commitment=False, key_encipherment=False,
                                             data_encipherment=False, key_agreement=False, key_cert_sign=False,
                                             crl_sign=False, encipher_only=False, decipher_only=False), critical=True)
                .add_extension(x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
                .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
                .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False)
                .sign(ca_key, hashes.SHA256()))
        pem = tmp_path / f"{host}.pem"
        pem.write_bytes(cert.public_bytes(serialization.Encoding.PEM) + key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
        ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        ctx.load_cert_chain(pem)
        return ctx

    return tmp_path / "ca.pem", server


async def test_tls_to_a_pinned_address_checks_the_name(monkeypatch, tmp_path):
    """Соединение идет на закрепленный IP, а сертификат проверяется по имени из адреса (SNI): сервер
    с чужим сертификатом на этом IP - отказ."""
    ca, server = _tls(tmp_path)
    monkeypatch.setenv("SSL_CERT_FILE", str(ca))
    seen, answer = [], {"v": []}

    async def resolve(host, timeout):
        return list(answer["v"])

    monkeypatch.setattr(net_guard, "_resolve", resolve)
    a, b, port = await _two_servers(seen, server("tg.example.test"), server("evil.example.test"))
    results = []
    try:
        async with alerts._link() as link:
            for host, step in (("tg", ["127.0.0.1"]), ("tg", ["127.0.0.2"]), ("other", ["127.0.0.1"]),
                               ("tg", ["127.0.0.1"])):
                answer["v"] = step
                try:
                    r = await alerts.tg_request(f"https://{host}.example.test:{port}/bot{TOKEN}/getMe", method="GET",
                                                link=link)
                    results.append(r.status_code)
                except httpx.ConnectError as exc:
                    assert TOKEN not in repr(exc)
                    results.append("refused")
    finally:
        a.close()
        b.close()
    assert results == [200, "refused", "refused", 200]
    assert [s for s in seen if s[1] == "req"] == [("A", "req", f"tg.example.test:{port}")] * 2
