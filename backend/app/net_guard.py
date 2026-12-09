"""Куда панель может ходить по просьбе учетки: мониторы, пробная проверка, признаки взлома.

Монитор - это запрос с хоста панели туда, куда сказали. Без ограничений это был сканер
внутренней сети docker и чтение метаданных облака (169.254.169.254, user-data бывает с
паролями): editor заводил монитор или жал "Проверить" и по коду, задержке и keyword-биту
узнавал, что там. Теперь:
- метаданные облака, link-local, 0.0.0.0 и multicast - никогда и никому, на каждом шаге
  редиректа;
- внутренние адреса (loopback, частные сети, имена без точки) - монитор на них заводит
  только админ, редирект с внешнего сайта во внутреннюю сеть не идет никогда.
"""
from __future__ import annotations

import asyncio
import ipaddress
import logging
import os
import re
import socket
from collections.abc import Iterable, MutableMapping
from urllib.parse import urlsplit

import httpx
# приватные имена httpx (env_proxied, fix_no_proxy_env): пропали при обновлении - падает импорт,
# старт и CI, а не отправка
from httpx._utils import URLPattern, get_environment_proxies, is_ipv4_hostname, is_ipv6_hostname

log = logging.getLogger("kervax.net_guard")

FORBIDDEN = "forbidden"
INTERNAL = "internal"
PUBLIC = "public"

# адреса метаданных облаков вне link-local: AWS и GCP по IPv6, Alibaba, Oracle, Azure WireServer
_METADATA = {ipaddress.ip_address(a) for a in (
    "fd00:ec2::254", "fd20:ce::254", "100.100.100.200", "192.0.0.192", "168.63.129.16")}
_METADATA_NAMES = {"metadata.google.internal", "metadata", "instance-data", "instance-data.ec2.internal"}

FORBIDDEN_TEXT = "адрес закрыт для проверок из панели (метаданные облака, link-local)"
INTERNAL_TEXT = "редирект во внутреннюю сеть не выполняется"
ADMIN_ONLY_TEXT = "Проверку внутреннего адреса (localhost, частные сети, имя без точки) задает только администратор"
DNS_FAILED_TEXT = "DNS lookup failed"

_RANK = {PUBLIC: 0, INTERNAL: 1, FORBIDDEN: 2}


# IPv6-адреса со встроенным IPv4: через NAT64 (64:ff9b::a00:1), 6to4 (2002:a00:1::) и Teredo
# хост панели дойдет до того же IPv4, поэтому он проверяется по правилам IPv4. У 6to4, Teredo,
# локального NAT64 и IPv4-compatible класс не мягче, чем у самого IPv6-адреса (Python и так
# считает их частными или зарезервированными), но метаданные облака за ними - "никогда"
_NAT64 = ipaddress.ip_network("64:ff9b::/96")
_NAT64_LOCAL = ipaddress.ip_network("64:ff9b:1::/48")
_V4_COMPAT = ipaddress.ip_network("::/96")
# Где лежат байты IPv4 при префиксе NAT64 длиной /48, /56, /64 и /96 (RFC 6052, 2.2): байт 8
# ("u") в адрес не входит. Префикс внутри 64:ff9b:1::/48 короче /48 не бывает, поэтому /32 и /40
# не разбираются. Какой префикс у оператора, по адресу не видно - смотрим все раскладки
_NAT64_LAYOUTS = ((6, 7, 9, 10), (7, 9, 10, 11), (9, 10, 11, 12), (12, 13, 14, 15))


def _embedded_ipv4(addr: ipaddress.IPv6Address) -> list[ipaddress.IPv4Address]:
    out: list[ipaddress.IPv4Address] = []
    if addr.sixtofour:
        out.append(addr.sixtofour)
    if addr.teredo:
        out.extend(addr.teredo)  # сервер и клиент (Python уже снял инверсию клиента)
    if addr in _V4_COMPAT and int(addr) > 1:
        out.append(ipaddress.IPv4Address(addr.packed[12:]))
    return out


def _local_nat64_ipv4(addr: ipaddress.IPv6Address) -> list[ipaddress.IPv4Address]:
    """IPv4 за локальным NAT64 по каждой раскладке. Чужая раскладка читает байты подсети оператора
    и соседних октетов: за префиксом /56 64:ff9b:1:e0::/56 раскладка /48 дает мультикаст любому
    адресу, а 203.0.113.230 за /64 в раскладке /96 тоже выглядит мультикастом (первый октет 230).
    Поэтому отсюда в счет идут только метаданные и link-local (ip_class): мультикаст и 0.0.0.0
    через NAT64 недостижимы, а класс "внутренний" адрес из 64:ff9b:1::/48 получает и так."""
    out: list[ipaddress.IPv4Address] = []
    raw = addr.packed
    for layout in _NAT64_LAYOUTS:
        # у раскладок короче /96 байт u обязан быть нулем, а 0.0.0.0 - это чужая раскладка
        if layout[0] < 12 and raw[8]:
            continue
        v4 = ipaddress.IPv4Address(bytes(raw[i] for i in layout))
        if int(v4):
            out.append(v4)
    return out


def ip_class(ip: str) -> str:
    try:
        addr = ipaddress.ip_address(ip.strip("[]").split("%")[0])
    except ValueError:
        return PUBLIC
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
        addr = addr.ipv4_mapped
    if isinstance(addr, ipaddress.IPv6Address) and addr in _NAT64:
        # общий префикс NAT64 - это сам IPv4 (Python относит его к зарезервированному ::/8)
        addr = ipaddress.IPv4Address(addr.packed[12:])
    if isinstance(addr, ipaddress.IPv6Address):
        classes = [_ip_class(addr), *(_ip_class(v4) for v4 in _embedded_ipv4(addr))]
        if addr in _NAT64_LOCAL:
            # префикс локального пользования (RFC 8215): из интернета он не маршрутизируется
            classes.append(INTERNAL)
            if any(v4 in _METADATA or v4.is_link_local for v4 in _local_nat64_ipv4(addr)):
                classes.append(FORBIDDEN)
        return max(classes, key=_RANK.__getitem__)
    return _ip_class(addr)


def _ip_class(addr: ipaddress.IPv4Address | ipaddress.IPv6Address) -> str:
    if addr in _METADATA or addr.is_link_local or addr.is_unspecified or addr.is_multicast:
        return FORBIDDEN
    if addr.is_loopback or addr.is_private or addr.is_reserved or not addr.is_global:
        return INTERNAL
    return PUBLIC


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host.strip("[]").split("%")[0])
        return True
    except ValueError:
        return False


async def _resolve(host: str, timeout: float) -> list[str]:
    try:
        infos = await asyncio.wait_for(
            asyncio.get_running_loop().getaddrinfo(host, None, type=socket.SOCK_STREAM), timeout)
    except (OSError, asyncio.TimeoutError, UnicodeError):
        return []
    return [str(i[4][0]) for i in infos]


def cert_endpoint(target: str, port: int = 0) -> tuple[str, int]:
    """Parse certificate targets identically for validation and the TLS probe."""
    target = target.strip()
    if any(c.isspace() or ord(c) < 32 or c == "\\" for c in target):
        raise ValueError("invalid certificate target")
    try:
        ipaddress.ip_address(target)
    except ValueError:
        pass
    else:
        return target, port or 443
    url = urlsplit(target if "://" in target else "//" + target)
    host = url.hostname
    inline_port = url.port
    if not host or url.username is not None or url.password is not None or inline_port == 0:
        raise ValueError("invalid certificate target")
    if url.netloc.startswith("["):
        suffix = url.netloc.split("]", 1)[1]
        if suffix and not (suffix.startswith(":") and inline_port):
            raise ValueError("invalid certificate authority")
    return host, port or inline_port or 443


def address_class(host: str) -> str:
    if _is_ip(host):
        return ip_class(host)
    if host in _METADATA_NAMES:
        return FORBIDDEN
    if host and ("." not in host or host.endswith((".local", ".internal", ".localhost"))):
        return INTERNAL
    return PUBLIC


async def classified_addresses(host: str, timeout: float) -> tuple[str, list[str]]:
    """Return the worst class and the exact addresses checked for this lookup."""
    h = (host or "").strip().lower().rstrip(".")
    cls = address_class(h)
    if _is_ip(h):
        return cls, [h]
    if not h or cls == FORBIDDEN:
        return cls, []
    addresses = list(dict.fromkeys(await _resolve(h, timeout)))
    for ip in addresses:
        c = ip_class(ip)
        if _RANK[c] > _RANK[cls]:
            cls = c
    return cls, addresses


async def host_class(host: str, timeout: float = 3.0) -> str:
    cls, _ = await classified_addresses(host, timeout)
    return cls


# IPv6 в квадратных скобках, как в URL, с портом или без, с зоной link-local:
# [2001:db8::1], [2001:db8::1]:8080, [fe80::1%eth0]
_BRACKETED = re.compile(r"\[([0-9A-Fa-f:.]+(?:%[\w.~-]+)?(?:/[0-9]{1,3})?)\](?::([0-9]{1,5}))?")
_NO_PROXY_WARNED: set[tuple[str, str]] = set()


def _no_proxy_key(entry: str) -> str:
    """Ключ маршрута, который httpx (0.28: _utils.get_environment_proxies) делает из записи NO_PROXY."""
    if "://" in entry:
        return entry
    if is_ipv4_hostname(entry) or entry.lower() == "localhost":
        return f"all://{entry}"
    if is_ipv6_hostname(entry):
        return f"all://[{entry}]"
    return f"all://*{entry}"


def _no_proxy_entry(entry: str) -> str:
    """Запись NO_PROXY в виде, который разберет httpx, пусто - запись выбросить.
    [2001:db8::1] httpx превращает в all://*[2001:db8::1] и падает на этом в конструкторе
    любого клиента с trust_env (InvalidURL: порт "db8::1]"): без скобок адрес он понимает сам,
    а с портом - со схемой all://, так же, как запись "https://host" в NO_PROXY. Подсеть IPv6
    (2001:db8::/32) httpx не разбирает ни в каком виде - такая запись выбрасывается."""
    m = _BRACKETED.fullmatch(entry)
    if m and is_ipv6_hostname(m.group(1)):
        entry = f"all://[{m.group(1)}]:{m.group(2)}" if m.group(2) else m.group(1)
    try:
        URLPattern(_no_proxy_key(entry))
    except Exception:  # noqa: BLE001 - httpx.InvalidURL, IDNA и то, что добавит новая версия
        return ""
    return entry


def fix_no_proxy_env(environ: MutableMapping[str, str] | None = None) -> None:
    """Привести NO_PROXY к виду, на котором не падает httpx: одна кривая запись роняла конструктор
    каждого httpx-клиента, читающего окружение (а с ним - отправку алертов целиком). IPv6 в скобках
    переписывается, неразборная запись выбрасывается; о каждой - одно предупреждение в лог.
    Вызывается при старте панели и планировщика и перед каждым решением env_proxied."""
    env = os.environ if environ is None else environ
    for name in [n for n in env if n.lower() == "no_proxy"]:
        raw = env[name]
        parts = [p.strip() for p in raw.split(",")]
        fixed = [p if not p or p == "*" else _no_proxy_entry(p) for p in parts]
        if fixed == parts:
            continue
        for before, after in zip(parts, fixed):
            if before != after and (name, before) not in _NO_PROXY_WARNED:
                _NO_PROXY_WARNED.add((name, before))
                if after:
                    log.warning("%s: запись %r понимается как %r (httpx не разбирает IPv6 в скобках)",
                                name, before, after)
                else:
                    log.warning("%s: запись %r не разбирается httpx и пропущена", name, before)
        env[name] = ",".join(p for p in fixed if p)


def env_proxied(url: str) -> bool:
    """Пойдет ли запрос обычного httpx-клиента (trust_env) на url через прокси из окружения.
    Решение то же, что у httpx (0.28: Client._get_proxy_map и _transport_for_url, NO_PROXY по
    правилам httpx, а не urllib): разойдись они - вебхук за прокси шел бы напрямую или клиент
    без закрепления адреса ходил бы напрямую. Приватные API httpx, версию фиксирует
    tests/test_webhook_proxy.py."""
    try:
        target = httpx.URL(url)
    except httpx.InvalidURL:
        return False
    fix_no_proxy_env()
    mounts = sorted(((URLPattern(k), v) for k, v in get_environment_proxies().items()), key=lambda m: m[0])
    for pattern, proxy in mounts:
        if pattern.matches(target):
            return proxy is not None
    return False


def request_hook(allow_internal: bool = True):
    """event_hooks["request"] для httpx: первый запрос задает, внешний ли это адрес, каждый
    следующий (редирект) не может уйти внутрь, если начинали снаружи. Для проверки из локации
    учитываем DNS панели, хотя подключение и собственный DNS остаются на стороне прокси."""
    state: dict[str, str] = {}

    async def hook(request: httpx.Request) -> None:
        cls = await host_class(request.url.host, 2.0)
        first = state.setdefault("first", cls)
        if cls == FORBIDDEN:
            raise httpx.ConnectError(FORBIDDEN_TEXT, request=request)
        if cls == INTERNAL and (not allow_internal or first == PUBLIC):
            raise httpx.ConnectError(INTERNAL_TEXT if allow_internal else ADMIN_ONLY_TEXT, request=request)

    return hook


def credential_origin_hook(custom_headers: Iterable[str]):
    """Limit configured headers and Basic auth to the first request's origin."""
    names = {name.lower() for name in custom_headers} | {"authorization"}
    replace_host = "host" in names
    names.discard("host")
    origin = None

    async def hook(request: httpx.Request) -> None:
        nonlocal origin
        url = request.url
        current = (url.scheme, url.host, url.port)
        if origin is None:
            origin = current
        elif current != origin:
            for name in names:
                request.headers.pop(name, None)
            if replace_host:
                request.headers["Host"] = url.netloc.decode("ascii")

    return hook


def _interleave(addresses: list[str]) -> list[str]:
    """Адреса семейства первого ответа и второго через одно (RFC 8305, 4): при мертвом IPv6
    второй попыткой идет IPv4, а не следующий IPv6."""
    first = ":" in addresses[0]
    same = [a for a in addresses if (":" in a) == first]
    other = [a for a in addresses if (":" in a) != first]
    out = []
    for i in range(max(len(same), len(other))):
        out += same[i:i + 1] + other[i:i + 1]
    return out


class MonitorTransport(httpx.AsyncBaseTransport):
    """Connect to the classified address while leaving redirects and auth to HTTPX."""

    def __init__(
        self, verify: bool, allow_internal: bool, timeout: float,
        address: str | None = None, dns_timeout: float | None = None,
        failover_on_timeout: bool = False, keepalive: bool = False,
        address_connect: float | None = None, preferred: dict | None = None,
    ):
        # The pool sees numeric origins. Don't reuse TLS connections for another hostname.
        # keepalive only for a transport that serves one hostname (alerts._Link: one per origin)
        limits = {} if keepalive else {"limits": httpx.Limits(max_keepalive_connections=0)}
        self.transport = httpx.AsyncHTTPTransport(verify=verify, **limits)
        self.allow_internal = allow_internal
        self.timeout = timeout
        self.first: str | None = None
        self.first_origin: tuple[str, str, int | None] | None = None
        self.address = address
        self.dns_timeout = min(2.0, timeout) if dns_timeout is None else dns_timeout
        # Только для вебхука: монитор после таймаута на адресе показывает сломанный адрес, а не
        # уходит на соседний (все адреса проверяет check_all_ips)
        self.failover_on_timeout = failover_on_timeout
        # Только для алертов (alerts._Link, вместе с failover_on_timeout): вместо happy eyeballs
        # обычного клиента адреса идут по очереди, семейства через одно (RFC 8305), каждому, кроме
        # последнего, не больше address_connect, а адрес, с которым последний раз вышло, - первым
        # (preferred: общий словарь (хост, порт) -> адрес). Порядок берется только из ответа DNS
        # этого же запроса, так что закрепление не слабеет.
        self.address_connect = address_connect
        self.preferred = preferred

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        host = request.url.host
        origin = (request.url.scheme, host, request.url.port)
        if self.first_origin is None:
            self.first_origin = origin
        if self.address and origin == self.first_origin:
            cls = address_class(host.lower().rstrip("."))
            address_cls = ip_class(self.address)
            if _RANK[address_cls] > _RANK[cls]:
                cls = address_cls
            addresses = [self.address]
        else:
            cls, addresses = await classified_addresses(host, self.dns_timeout)
        if self.first is None:
            self.first = cls
        if cls == FORBIDDEN:
            raise httpx.ConnectError(FORBIDDEN_TEXT, request=request)
        if cls == INTERNAL and (not self.allow_internal or self.first == PUBLIC):
            message = INTERNAL_TEXT if self.allow_internal else ADMIN_ONLY_TEXT
            raise httpx.ConnectError(message, request=request)
        if not addresses:
            raise httpx.ConnectError(DNS_FAILED_TEXT, request=request)
        extensions = dict(request.extensions)
        extensions["sni_hostname"] = request.url.raw_host.decode("ascii").strip("[]")
        # Адреса перебираются по очереди: отказ соединения - следующий адрес. С failover_on_timeout
        # (вебхук) и таймаут соединения тоже (AAAA есть, а IPv6 до хоста не доходит); на все
        # попытки тогда не больше двух таймаутов соединения, чтобы пачка мертвых адресов не
        # держала запрос.
        retry = (httpx.ConnectError, httpx.ConnectTimeout) if self.failover_on_timeout else httpx.ConnectError
        timeouts = dict(extensions.get("timeout") or {})
        connect = timeouts.get("connect")
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 2 * connect if self.failover_on_timeout and connect is not None else None
        last_error: Exception | None = None
        where = (host, request.url.port)
        if self.address_connect is not None:
            addresses = _interleave(addresses)
            good = (self.preferred or {}).get(where)
            if good in addresses:
                addresses = [good, *(a for a in addresses if a != good)]
        for i, address in enumerate(addresses):
            if deadline is not None:
                left = deadline - loop.time()
                if left <= 0 and last_error is not None:
                    break
                limit = min(connect, left)
                if self.address_connect is not None and i < len(addresses) - 1:
                    limit = min(limit, self.address_connect)
                extensions["timeout"] = {**timeouts, "connect": max(limit, 0.1)}
            pinned = httpx.Request(
                request.method, request.url.copy_with(host=address), headers=request.headers,
                stream=request.stream, extensions=extensions,
            )
            try:
                response = await self.transport.handle_async_request(pinned)
            except retry as exc:
                last_error = exc
                continue
            if self.preferred is not None:
                self.preferred[where] = address
            return response
        raise last_error

    async def aclose(self) -> None:
        await self.transport.aclose()


def block_reason(cls: str, allow_internal: bool) -> str:
    if cls == FORBIDDEN:
        return FORBIDDEN_TEXT
    if cls == INTERNAL and not allow_internal:
        return ADMIN_ONLY_TEXT
    return ""
