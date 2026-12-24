"""Исполнители мониторов: http / tcp_port / cert — выполняются с самой панели.

Каждый возвращает CheckOutcome (status up|degraded|down + latency/value/message).
Никаких SSH — только сеть (httpx / сокет / TLS).
"""

import asyncio
import codecs
import contextlib
import ipaddress
import re
import math
import json
import socket
import ssl
import time
import zlib
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
from types import SimpleNamespace
from urllib.parse import urlparse, urlunparse

import httpx

from app import check_dispatch, net_guard, report_data
from app.config import get_settings
from app.secret_masks import mask_probe_urls

# верхняя граница читаемого тела при поиске ключевого слова (защита от гигантских ответов):
# считается по распакованным байтам, дальше тело не качаем
_MAX_BODY = 2_000_000
# весь запрос с редиректами и телом - не дольше стольких таймаутов монитора: таймаут httpx
# считается на каждую операцию, и сервер, отдающий по байту, держал бы пробу бесконечно
_DEADLINE_TIMEOUTS = 2
# распаковываем только то, что умеем распаковать с потолком (br/zstd - нет)
_ACCEPT_ENCODING = "gzip, deflate"
_INFLATE_STEP = 64 * 1024
# у дополнительных путей важен только код ответа: тела читаем не больше этого
_PATH_BODY = 64 * 1024
_MAX_LAYERS = 2
# выход всех слоев распаковки вместе с промежуточными - не больше стольких _MAX_BODY,
# съеденный ими вход - не больше _INFLATE_INPUT _MAX_BODY; членов gzip на слой - не больше 32
_INFLATE_BUDGET = 4
_INFLATE_INPUT = 8
_MAX_MEMBERS = 32
# распаковка отдает ход циклу событий не реже чем раз в столько байт работы
_YIELD_EVERY = 1 << 20
# каждый кусок из сети - не меньше стольких байт работы; кусков на тело - не больше
_FEED_COST = 4096
_MAX_CHUNKS = 16384
# весь монитор (DNS, https->http, пути, повторы) - не дольше (повторы+1) x 3 таймаута, но не 5 минут
_CHECK_TIMEOUTS = 3
_CHECK_BUDGET_MAX = 300.0
# потолок вместе с ожиданием в очереди к origin - во столько раз больше срока, не больше 600 с
_HARD_BUDGETS = 2
# "проверять все адреса": не больше стольких A-записей, параллельно
_MAX_IPS = 8

# браузероподобный User-Agent — многие сайты режут запросы без него (403/429),
# из-за чего мониторинг ложно показывал бы «down»
_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36 KervaxMonitor/1.0"
)


@dataclass
class CheckOutcome:
    status: str  # up | degraded | down | unknown (no observation)
    latency_ms: int | None = None
    value: float | None = None  # напр. дней до истечения сертификата
    message: str = ""
    # разбивка по IP (режим «проверять все адреса»): [{ip,status,latency_ms,message}]
    ip_results: list | None = None
    # разбивка по дополнительным путям монитора: [{path,status,latency_ms,message}]
    path_results: list | None = None
    # dns: что ответил резолвер (нормализованные значения), None - не DNS или не дошли
    answers: list | None = None
    # фазы http-запроса из панели (_Phases.result): мс по фазам и где оборвался
    phases: dict | None = None

    def __setattr__(self, name: str, value) -> None:
        # заголовки, адреса и ответы резолвера пишет владелец чужого сайта: NUL в них ронял запись
        # проверки. Чистим здесь, чтобы не помнить об этом в каждом месте, где итог сохраняют
        object.__setattr__(self, name, report_data.nul_free(value))


def status_matches(code: int, spec: str) -> bool:
    """Проверяет HTTP-код против спеки вида '200-399' или '200-299,301,302'."""
    spec = (spec or "").strip() or "200-399"
    for part in spec.split(","):
        part = part.strip()
        if "-" in part:
            lo, _, hi = part.partition("-")
            if lo.strip().isdigit() and hi.strip().isdigit():
                if int(lo) <= code <= int(hi):
                    return True
        elif part.isdigit() and int(part) == code:
            return True
    return False


def redirect_only_status(spec: str) -> bool:
    """Mirror the agent's intentional redirect-only monitor semantics."""
    parts = (spec or "").strip().split(",")
    for part in parts:
        match = re.fullmatch(r"([0-9]{3})(?:\s*-\s*([0-9]{3}))?", part.strip())
        if not match:
            return False
        lo, hi = int(match[1]), int(match[2] or match[1])
        if not 300 <= lo <= hi <= 399:
            return False
    return True


def _cert_days_left(not_after: str) -> float:
    """Дней до истечения из notAfter (формат OpenSSL 'Jun  1 12:00:00 2026 GMT')."""
    expires = ssl.cert_time_to_seconds(not_after)
    now = datetime.now(timezone.utc).timestamp()
    return (expires - now) / 86400.0


def _allows_internal(check) -> bool:
    return getattr(check, "allow_internal_target", None) is not False


async def _open_address(addresses, port, **kwargs):
    last_error = OSError("DNS lookup failed")
    for address in addresses:
        try:
            return await asyncio.open_connection(address, port, flags=socket.AI_NUMERICHOST, **kwargs)
        except ssl.SSLError:
            raise
        except OSError as exc:
            last_error = exc
    raise last_error


async def _ssl_probe(host: str, port: int, timeout: float, allow_internal=True) -> tuple[float | None, str]:
    """TLS-хендшейк с проверкой цепочки. Возвращает (дней_до_истечения|None, сообщение).
    None + сообщение = сертификат невалиден/недоступен (истёк, mismatch, self-signed…)."""
    cls, addresses = await net_guard.classified_addresses(host, min(timeout, 2.0))
    if bad := net_guard.block_reason(cls, allow_internal):
        return None, bad
    ctx = ssl.create_default_context()

    try:
        _reader, writer = await asyncio.wait_for(
            _open_address(addresses, port, ssl=ctx, server_hostname=host.rstrip(".")), timeout
        )
    except ssl.SSLCertVerificationError as exc:
        return None, _short(f"сертификат невалиден: {exc.verify_message or exc}")
    except ssl.SSLError as exc:
        return None, _short(f"ошибка TLS: {exc}")
    except asyncio.TimeoutError:
        return None, "сайт недоступен (таймаут)"
    except OSError:
        return None, "сайт недоступен"  # DNS/сеть — SSL не проверить, пока сайт лежит
    try:
        cert = writer.get_extra_info("ssl_object").getpeercert()
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:  # noqa: BLE001
            pass
    not_after = cert.get("notAfter") if cert else None
    if not not_after:
        return None, "не удалось прочитать срок сертификата"
    return _cert_days_left(not_after), "ok"


# двухуровневые TLD, где регистрируемый домен — три последних метки
_MULTI_TLD = {
    "co.uk", "org.uk", "ac.uk", "gov.uk", "me.uk", "com.au", "net.au", "org.au",
    "co.nz", "com.cy", "co.il", "com.br", "com.tr", "co.jp", "com.sg", "com.hk",
    "com.ua", "co.za", "com.mx", "com.ar",
}


def _registrable_domain(target: str) -> str:
    host = target.strip()
    if "://" in host:
        host = urlparse(host).hostname or host
    host = host.split("/")[0].split(":")[0].strip().rstrip(".").lower()
    labels = [x for x in host.split(".") if x]
    if len(labels) <= 2:
        return ".".join(labels)
    last2 = ".".join(labels[-2:])
    return ".".join(labels[-3:]) if last2 in _MULTI_TLD else last2


def _parse_date(s: str) -> datetime | None:
    """Парсит дату истечения из RDAP/WHOIS: ISO8601 (часто с Z) или 'YYYY.MM.DD'."""
    s = s.strip()
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        try:
            dt = datetime.strptime(s[:10], "%Y.%m.%d")
        except ValueError:
            return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt


def _days_until(dt: datetime) -> int:
    """Полных суток до даты; отрицательное — уже прошла.

    Именно floor, а не int(): int усекает К НУЛЮ, поэтому дата, прошедшая пару
    часов назад, давала 0 — тот же результат, что и «истекает через 20 часов».
    Отличить «ещё не истекло» от «уже истекло» по такому числу невозможно."""
    return math.floor((dt - datetime.now(timezone.utc)).total_seconds() / 86400.0)


# зоны регистратуры RU-CENTER/TCI — RDAP нет, но есть авторитетный WHOIS
_RU_ZONES = (".ru", ".su", ".рф", ".xn--p1ai")
_RU_WHOIS = "whois.tcinet.ru"


def _to_ascii(domain: str) -> str:
    """IDN → punycode (для .рф и др. кириллических доменов)."""
    if domain.isascii():
        return domain
    try:
        return domain.encode("idna").decode("ascii")
    except Exception:  # noqa: BLE001 — на кривом IDN отдаём как есть
        return domain


async def _domain_days_rdap(domain: str, timeout: float) -> tuple[int | None, str]:
    """Дней до истечения регистрации домена через RDAP (rdap.org — bootstrap)."""
    try:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
            r = await client.get(f"https://rdap.org/domain/{domain}")
    except httpx.HTTPError:
        return None, "не удалось проверить срок домена"
    if r.status_code == 404:
        return None, "нет данных RDAP"
    if r.status_code != 200:
        return None, f"RDAP HTTP {r.status_code}"
    try:
        events = r.json().get("events", [])
    except ValueError:
        return None, "RDAP: некорректный ответ"
    exp = next(
        (e.get("eventDate") for e in events if e.get("eventAction") == "expiration"),
        None,
    )
    if not exp:
        return None, "нет даты истечения"
    dt = _parse_date(exp)
    return (_days_until(dt), "ok") if dt else (None, "не разобрать дату")


async def _domain_days_whois_ru(domain: str, timeout: float) -> tuple[int | None, str]:
    """Дней до истечения для .ru/.рф/.su — WHOIS whois.tcinet.ru, поле 'paid-till'."""
    query = _to_ascii(domain)
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(_RU_WHOIS, 43), timeout
        )
        writer.write((query + "\r\n").encode("ascii", "ignore"))
        await writer.drain()
        raw = await asyncio.wait_for(reader.read(65536), timeout)
    except (asyncio.TimeoutError, OSError) as exc:
        return None, humanize_error(str(exc) or type(exc).__name__)
    finally:
        try:
            writer.close()
        except Exception:  # noqa: BLE001
            pass
    text = raw.decode("utf-8", "replace")
    for line in text.splitlines():
        if line.lower().startswith("paid-till:"):
            dt = _parse_date(line.split(":", 1)[1])
            return (_days_until(dt), "ok") if dt else (None, "не разобрать дату")
    if "no entries found" in text.lower() or "not found" in text.lower():
        return None, "домен не зарегистрирован"
    return None, "нет данных WHOIS"


# Зоны без RDAP (.io, .me, .ws, .kg, .am, .gg: на 13.10.2026 rdap.org отвечает на них 404, у 19
# мониторов срок домена был неизвестен). WHOIS-сервер зоны берем у IANA (строка refer:), дату -
# из известных полей ответа. У .gg даты нет, есть ежегодный срок оплаты: "fee due on 30th June
# each year" - берем ближайший.
_IANA_WHOIS = "whois.iana.org"
_WHOIS_SERVERS: dict[str, str | None] = {}  # зона -> WHOIS-сервер регистратуры, на время процесса
_EXPIRY_LINE = re.compile(
    r"^\s*(?:Registry Expiry Date|Registrar Registration Expiration Date|Expiration Date|Expiry Date"
    r"|Expires(?: on)?|Record expires on|expire|paid-till)\s*:\s*(.+?)\s*$", re.I | re.M)
_FEE_DUE = re.compile(r"fee due on\s+(\d{1,2})(?:st|nd|rd|th)?\s+([A-Za-z]+)\s+each year", re.I)
_DATE_FORMATS = ("%a %b %d %H:%M:%S %Y", "%Y-%m-%d %H:%M:%S", "%d-%b-%Y", "%d.%m.%Y", "%Y/%m/%d", "%d/%m/%Y")


async def _whois_query(server: str, query: str, timeout: float) -> str:
    reader, writer = await asyncio.wait_for(asyncio.open_connection(server, 43), timeout)
    try:
        writer.write((query + "\r\n").encode("ascii", "ignore"))
        await writer.drain()
        chunks = []
        while sum(len(c) for c in chunks) < 262144:
            b = await asyncio.wait_for(reader.read(65536), timeout)
            if not b:
                break
            chunks.append(b)
        return b"".join(chunks).decode("utf-8", "replace")
    finally:
        writer.close()


def _whois_date(s: str) -> datetime | None:
    """Дата из строки WHOIS: ISO, 'YYYY.MM.DD' или один из форматов регистратур."""
    dt = _parse_date(s)
    if dt is not None:
        return dt
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(s.strip(), fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def _whois_expiry(text: str, now: datetime | None = None) -> datetime | None:
    """Срок регистрации из ответа WHOIS или None."""
    for m in _EXPIRY_LINE.finditer(text):
        dt = _whois_date(m.group(1))
        if dt is not None:
            return dt
    m = _FEE_DUE.search(text)
    if m:
        now = now or datetime.now(timezone.utc)
        try:
            due = datetime.strptime(f"{m.group(1)} {m.group(2)} {now.year}", "%d %B %Y").replace(tzinfo=timezone.utc)
        except ValueError:
            return None
        return due if due >= now.replace(hour=0, minute=0, second=0, microsecond=0) else due.replace(year=now.year + 1)
    return None


async def _domain_days_whois(domain: str, timeout: float) -> tuple[int | None, str]:
    """Срок через WHOIS регистратуры зоны (сервер - по ссылке IANA)."""
    query = _to_ascii(domain)
    tld = query.rsplit(".", 1)[-1]
    try:
        if tld not in _WHOIS_SERVERS:
            iana = await _whois_query(_IANA_WHOIS, tld, timeout)
            m = re.search(r"^(?:refer|whois):\s*(\S+)", iana, re.M)
            _WHOIS_SERVERS[tld] = m.group(1) if m else None
        server = _WHOIS_SERVERS[tld]
        if not server:
            return None, "нет данных RDAP и WHOIS"
        text = await _whois_query(server, query, timeout)
    except (asyncio.TimeoutError, OSError) as exc:
        return None, humanize_error(str(exc) or type(exc).__name__)
    dt = _whois_expiry(text)
    if dt is not None:
        return _days_until(dt), "ok"
    low = text.lower()
    if "no match" in low or "not found" in low or "no entries found" in low:
        return None, "домен не зарегистрирован"
    return None, "нет даты в WHOIS"


async def _domain_days(domain: str, timeout: float) -> tuple[int | None, str]:
    """Срок регистрации домена. RDAP по умолчанию; для российских зон (нет RDAP) —
    WHOIS-регистратуры, для остальных зон без RDAP - WHOIS по ссылке IANA. None = данных
    нет — не повод для алерта."""
    if not domain or "." not in domain:
        return None, "некорректный домен"
    if domain.rsplit(".", 1)[-1].isdigit():
        return None, "IP-адрес, не домен"
    if domain.endswith(_RU_ZONES):
        return await _domain_days_whois_ru(domain, timeout)
    days, msg = await _domain_days_rdap(domain, timeout)
    if days is None:
        # RDAP зоны нет или он лежит (у .kg rdap.org ведет на неотвечающий сервер) - спросим WHOIS
        wdays, wmsg = await _domain_days_whois(domain, timeout)
        if wdays is not None or msg == "нет данных RDAP":
            return wdays, wmsg
    return days, msg


# --- бережный доступ к регистратурам: кэш по registrable-домену + серийная
# очередь. Сотни мониторов на поддоменах одного домена = ОДИН RDAP/WHOIS-запрос;
# между реальными запросами пауза, чтобы rdap.org/whois не отвечали 429.
_DOMAIN_CACHE: dict[str, tuple[int | None, str, float]] = {}  # domain → (days, msg, ts)
_DOMAIN_TTL_OK = 6 * 3600.0   # успешный ответ живёт 6ч (срок меняется медленно)
_DOMAIN_TTL_ERR = 15 * 60.0   # ошибку (429/таймаут) переспрашиваем через 15 мин
# Пока до истечения далеко, 6 часов — правильная экономия запросов к регистратуре.
# Но когда домен на грани или уже просрочен, всё наоборот: его вот-вот продлят, и
# держать «истёк» ещё шесть часов после оплаты — врать в лицо. Живой случай:
# домен продлили в 12:38, реестр знал об этом сразу, панель показывала «истёк»
# до вечера. В этом состоянии переспрашиваем раз в полчаса.
_DOMAIN_TTL_HOT = 30 * 60.0
_DOMAIN_HOT_DAYS = 7  # «на грани»: осталось ≤7 дней либо уже просрочен
_domain_gate = asyncio.Lock()  # регистратуры опрашиваем строго по одному
_DOMAIN_GAP_S = 1.1            # межзапросная пауза
_domain_last_at = 0.0


def _domain_cache_get(domain: str) -> tuple[int | None, str] | None:
    hit = _DOMAIN_CACHE.get(domain)
    if hit is None:
        return None
    days, msg, ts = hit
    if days is None:
        ttl = _DOMAIN_TTL_ERR
    elif days <= _DOMAIN_HOT_DAYS:
        ttl = _DOMAIN_TTL_HOT
    else:
        ttl = _DOMAIN_TTL_OK
    if time.monotonic() - ts >= ttl:
        return None
    return days, msg


def forget_domain(target: str) -> None:
    """Забыть кэш срока для домена (ручной запуск монитора).

    Человек жмёт «Проверить сейчас» именно тогда, когда он что-то ПОМЕНЯЛ:
    оплатил домен, перевыпустил сертификат. Отвечать ему из кэша — ровно то,
    чего он не хотел."""
    host = (target or "").strip().lower()
    if "://" in host:
        host = host.split("://", 1)[1]
    host = host.split("/")[0].split(":")[0].strip(".")
    for key in list(_DOMAIN_CACHE):
        # ключ кэша — registrable-домен, а монитор может стоять на поддомене
        if host == key or host.endswith("." + key):
            _DOMAIN_CACHE.pop(key, None)


async def _domain_days_cached(domain: str, timeout: float) -> tuple[int | None, str]:
    cached = _domain_cache_get(domain)
    if cached is not None:
        return cached
    global _domain_last_at
    async with _domain_gate:
        # пока ждали очередь, домен мог уже спросить другой монитор
        cached = _domain_cache_get(domain)
        if cached is not None:
            return cached
        wait = _DOMAIN_GAP_S - (time.monotonic() - _domain_last_at)
        if wait > 0:
            await asyncio.sleep(wait)
        days, msg = await _domain_days(domain, timeout)
        _domain_last_at = time.monotonic()
        _DOMAIN_CACHE[domain] = (days, msg, _domain_last_at)
        return days, msg


@dataclass
class ExpiryInfo:
    ssl_days: int | None = None
    ssl_message: str = ""
    domain_days: int | None = None
    domain_message: str = ""


async def probe_expiry_domain_only(check) -> ExpiryInfo:
    """Только срок регистрации домена. Для сайтов, чей сертификат приносит агент:
    домен живёт в реестре, а не на сайте, и запрос к RDAP проходит и без доступа."""
    info = ExpiryInfo()
    if not getattr(check, "check_domain", False):
        return info
    timeout = max(check.timeout_ms, 1000) / 1000.0
    days, msg = await _domain_days_cached(
        _registrable_domain((check.target or "").strip()), max(timeout, 10.0)
    )
    info.domain_days, info.domain_message = days, msg
    return info


def x509_reason(err: str) -> tuple[str, int]:
    """Причина TLS-ошибки словами + unix-время окончания, если оно есть в тексте.

    Раньше любая x509-ошибка изнутри означала «сайт живёт по HTTP, укажите http://».
    Для самоподписанного сертификата это верно, а для ИСТЁКШЕГО — вранье: панель
    советовала переписать адрес монитора там, где надо выпускать новый сертификат.
    """
    low = (err or "").lower()
    # Go: «current time 2026-09-09T16:41:02+03:00 is after 2026-09-08T12:00:00Z»
    ts = 0
    m = re.search(r"is after (\S+)", err or "")
    if m:
        try:
            ts = int(datetime.fromisoformat(m.group(1).replace("Z", "+00:00")).timestamp())
        except ValueError:
            ts = 0
    # Go выдаёт одну и ту же фразу «has expired or is not yet valid», а какой это из
    # двух случаев, видно только по хвосту: «is after <дата>» — истёк, «is before» —
    # ещё не начал действовать. Поэтому сначала проверяем хвост.
    if "is before" in low:
        return "сертификат ещё не начал действовать — проверьте часы и дату выпуска", 0
    if "has expired" in low or "is after" in low:
        when = (f" {datetime.fromtimestamp(ts, tz=timezone.utc).strftime('%d.%m.%Y')}"
                if ts else "")
        return f"сертификат истёк{when} — выпустите новый", ts
    if "certificate is valid for" in low or "doesn't match" in low:
        return "сертификат выписан на другое имя — проверьте, тот ли это сайт", 0
    if "unknown authority" in low or "self-signed" in low or "self signed" in low:
        # Локальная проверка идёт на сам веб-сервер, и если у сайта нет TLS, тот
        # отдаёт свой внутренний сертификат — изнутри это читается как «подпись
        # неизвестного центра». Почти всегда это значит, что сайт живёт по HTTP.
        return ("сертификат не проверяется изнутри: похоже, сайт работает только по "
                "HTTP — укажите http:// в адресе монитора"), 0
    return "сертификат не прошёл проверку", 0


def expiry_from_agent(check, probe, now) -> ExpiryInfo:
    """Сроки для сайта, который проверяет агент: сертификат он уже видел сам.

    Своя проверка тут невозможна — сайт закрыт снаружи, и раньше в карточке висело
    «сайт недоступен (таймаут)», хотя сертификат живой. Срок домена по-прежнему
    считает панель: это запрос в RDAP/whois, а не к самому сайту, и он проходит.
    """
    info = ExpiryInfo()
    if not getattr(check, "check_ssl", False):
        return info
    url = (check.target or "").strip()
    if url.startswith("http://"):
        info.ssl_message = "не HTTPS"
        return info
    exp = getattr(probe, "cert_expires", 0) if probe is not None else 0
    if not exp:
        # Сертификата в ответе нет по разным причинам, и «не отдан» из них худшая:
        # у истёкшего рукопожатие обрывается ДО того, как агент успевает его снять,
        # и в карточке висело невнятное, хотя в ошибке прямо написано, что случилось.
        err = (getattr(probe, "error", "") or "") if probe is not None else ""
        if probe is None:
            info.ssl_message = "агент ещё не присылал сертификат"
        elif err:
            why, ts = x509_reason(err)
            info.ssl_message = why.split(" — ")[0]
            if ts:
                info.ssl_days = int((datetime.fromtimestamp(ts, tz=timezone.utc)
                                     - now).total_seconds() / 86400)
        else:
            info.ssl_message = "сертификат не отдан"
        return info
    left = (datetime.fromtimestamp(exp, tz=timezone.utc) - now).total_seconds() / 86400
    info.ssl_days = int(left)
    issuer = (getattr(probe, "cert_issuer", "") or "").strip()
    # Помечаем, что срок снят изнутри: «действителен ещё 60 дней» с локальной
    # проверки не то же самое, что тот же ответ снаружи — посетитель может видеть
    # другой сертификат, если перед сайтом стоит ещё один прокси.
    info.ssl_message = (f"{issuer}, проверено с сервера" if issuer
                        else "проверено с сервера")
    return info


async def probe_expiry(check) -> ExpiryInfo:
    """Медленные сигналы http-монитора: срок TLS-сертификата и срок регистрации домена.
    Считаются реже основной проверки; не влияют на up/degraded/down."""
    info = ExpiryInfo()
    url = check.target.strip()
    parsed = urlparse(url if "://" in url else "https://" + url)
    host = parsed.hostname or ""
    timeout = max(check.timeout_ms, 1000) / 1000.0
    if getattr(check, "check_ssl", False) and host:
        if parsed.scheme == "http":
            info.ssl_message = "не HTTPS"
        else:
            days, msg = await _ssl_probe(host, parsed.port or 443, timeout, _allows_internal(check))
            info.ssl_days = None if days is None else int(days)
            info.ssl_message = msg
    if getattr(check, "check_domain", False):
        days, msg = await _domain_days_cached(_registrable_domain(url), max(timeout, 10.0))
        info.domain_days = days
        info.domain_message = msg
    return info


def _parse_headers(raw: str) -> dict[str, str]:
    """Кастомные HTTP-заголовки монитора из JSON-текста (напр. {"x-token":"…"}).
    Толерантно: пусто/невалидный JSON/не-объект → {} (не роняем проверку)."""
    raw = (raw or "").strip()
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(k): str(v) for k, v in data.items()}


# ---- additional paths of one monitor ----
# A site often has more than one thing worth checking: the main page is the site itself,
# /health is its API. Two monitors on one domain doubled the certificate and domain checks
# together with their alerts, so the paths live inside the monitor. Every path is checked
# the same way as the main address (from the panel, from inside the server, through the
# locations) with the same expected code, headers and auth. Keywords belong to the main page.

MAX_EXTRA_PATHS = 10


def extra_paths_of(check) -> list[str]:
    """Paths the monitor checks besides its main address (only http monitors have them)."""
    if (getattr(check, "type", "http") or "http") != "http":
        return []
    return [x for x in (getattr(check, "extra_paths", None) or []) if isinstance(x, str) and x.startswith("/")]


def path_url(base: str, path: str) -> str:
    """A path on the same site: scheme, host and port come from the monitor address."""
    raw = (base or "").strip()
    u = urlparse(raw if "://" in raw else "https://" + raw)
    only, _, query = path.partition("?")
    return urlunparse((u.scheme, u.netloc, only, "", query, ""))


_VIEW_FIELDS = (
    "id", "type", "method", "timeout_ms", "interval_seconds", "degraded_ms", "retries",
    "expected_status", "http_headers", "auth_method", "auth_user", "auth_pass", "ignore_tls",
    "probe_local", "probe_server_id",
)


def path_view(check, path: str) -> SimpleNamespace:
    """The monitor as seen by one of its paths: same settings, the path address, no keywords."""
    fields = {f: getattr(check, f, None) for f in _VIEW_FIELDS}
    return SimpleNamespace(
        **fields, target=path_url(check.target, path), keyword_up="", keyword_down="",
        check_all_ips=False, extra_paths=[],
    )


def combine_paths(main: CheckOutcome, items: list) -> CheckOutcome:
    """The monitor verdict from its main address and paths: [(path, outcome or None)].

    None means the path was not checked because the main address is down. A path with the
    status pending has no result yet (right after it was added) and does not count. The
    latency stays the main one: the response time chart is about the site itself."""
    results = []
    for path, out in items:
        if out is None:
            results.append({"path": path, "status": "skipped", "latency_ms": None,
                            "message": "не проверялся: основной адрес недоступен"})
        else:
            results.append({"path": path, "status": out.status, "latency_ms": out.latency_ms,
                            "message": (out.message or "")[:256]})
    status, message = main.status, main.message
    if main.status != "down":
        bad = [r for r in results if r["status"] == "down"]
        missing = [r for r in results if r["status"] == "unknown"]
        slow = [r for r in results if r["status"] == "degraded"]
        if bad:
            status = "down"
            message = f"{bad[0]['path']}: {bad[0]['message']}"
            if len(bad) > 1:
                message += f" (и ещё путей: {len(bad) - 1})"
        elif missing:
            status = "unknown"
            message = f"{missing[0]['path']}: {missing[0]['message']}"
        elif slow and main.status == "up":
            status = "degraded"
            message = f"{slow[0]['path']}: {slow[0]['message']}"
    return CheckOutcome(status, main.latency_ms, main.value, message,
                        ip_results=main.ip_results, path_results=results)


def outcome_with_agent_paths(check, main: CheckOutcome, rows: dict, now,
                             degraded_ms: int, warming: bool) -> CheckOutcome:
    """Local monitor: paths come from the agent as separate results (rows: path -> result).

    A path without a result right after it was added is waiting, not down: the agent gets
    the task with its next report and answers with the one after."""
    paths = extra_paths_of(check)
    if not paths:
        return main
    if main.status == "down":
        return combine_paths(main, [(x, None) for x in paths])
    items = []
    for x in paths:
        row = rows.get(x)
        if row is None and warming:
            items.append((x, CheckOutcome("pending", message="ждём первый результат агента")))
            continue
        items.append((x, outcome_from_agent(path_view(check, x), row, now, degraded_ms)))
    return combine_paths(main, items)


def eval_parts(check, code: int, kw_up_ok: bool, kw_down_found: bool,
               latency: int, degraded_ms: int) -> CheckOutcome:
    """Вердикт по «разобранному» ответу: код, попадание ключевых слов, задержка.

    Отдельно от _eval_http, потому что источник ответа бывает разный: панель держит
    в руках сам ответ, а от агента приходят только факты (тело закрытой страницы
    наружу не отдаём). Правила должны остаться ОДНИ, иначе один и тот же сайт
    получал бы разный вердикт в зависимости от того, кто его проверил."""
    if not status_matches(code, check.expected_status):
        return CheckOutcome("down", latency, message=http_status_text(code))
    if check.keyword_up and not kw_up_ok:
        return CheckOutcome("down", latency, message=f"нет ключевого слова «{check.keyword_up}»")
    if check.keyword_down and kw_down_found:
        return CheckOutcome("down", latency, message=f"найдено запрещённое «{check.keyword_down}»")
    if latency > degraded_ms:
        return CheckOutcome("degraded", latency, message=f"медленно: {latency} мс")
    return CheckOutcome("up", latency, message=f"HTTP {code} · {latency} мс")


# Сколько интервалов монитора можно не получать результат от агента, прежде чем
# считать это отказом. Два: один пропуск бывает от совпадения расписаний (агент
# отчитывается своим тактом), а вот два подряд — это уже молчание.
AGENT_PROBE_STALE_INTERVALS = 2


def _target_port(check) -> int:
    """Порт, на который идёт http-монитор: явный из адреса либо по схеме."""
    target = (getattr(check, "target", "") or "").strip()
    if "://" not in target:
        target = "https://" + target
    try:
        parsed = urlparse(target)
        return parsed.port or (80 if parsed.scheme == "http" else 443)
    except ValueError:
        return 443


def probe_from_before(probe, since: datetime) -> bool:
    """Результат агента прислан раньше since (до паузы панели) - свежего после нее еще нет."""
    if probe is None:
        return False
    ts = probe.ts if probe.ts.tzinfo else probe.ts.replace(tzinfo=timezone.utc)
    return ts < since


def outcome_from_agent(check, probe, now, degraded_ms: int) -> CheckOutcome:
    """Вердикт по результату, присланному агентом с самого сервера."""
    if probe is None:
        # Две разные беды с одинаковым симптомом «данных нет»: либо проверять
        # НЕКОМУ (ни один сервер парка не держит этот домен), либо агент есть, но
        # молчит. Первое чинится галочкой или установкой агента, второе — самой
        # нодой, и путать их значит отправить человека искать не там.
        if not getattr(check, "probe_server_id", None):
            return CheckOutcome(
                "unknown",
                message="не найден сервер для локальной проверки",
            )
        return CheckOutcome("unknown", message="ждем результат локальной проверки от агента")
    ts = probe.ts if probe.ts.tzinfo else probe.ts.replace(tzinfo=timezone.utc)
    age = (now - ts).total_seconds()
    limit = max(check.interval_seconds, 30) * AGENT_PROBE_STALE_INTERVALS
    if age > limit:
        mins = int(age // 60)
        return CheckOutcome(
            "unknown",
            message=f"агент не присылает результат {mins} мин — проверка с сервера не идёт",
        )
    if (not probe.error and 300 <= probe.code <= 399
            and not redirect_only_status(check.expected_status)):
        # Agents before 2.70 reported the redirect without reaching the application.
        # During rollout that incomplete result must not resolve an existing outage.
        return CheckOutcome("unknown", message=f"HTTP {probe.code}: нет конечного ответа приложения, обновите агент до 2.70")
    via = getattr(probe, "via", "") or ""
    if via.startswith("cluster:"):
        return _outcome_via_cluster(check, probe, degraded_ms, via[len("cluster:"):])
    if via.startswith("proxy:"):
        return _outcome_via_proxy(check, probe, degraded_ms, via)
    out = _outcome_local(check, probe, degraded_ms, via[len("addr:"):] if via.startswith("addr:") else "")
    if via.startswith("addr:"):
        out.message = f"{out.message} · {via_text(via)}"
    return out


def via_text(via: str) -> str:
    """Каким путем агент проверил сайт изнутри, словами: для монитора и мастера доменов.

    "" - как всегда, через localhost; "addr:<ip>" - через свой адрес сервера (агент 2.59: прокси
    опубликован не на localhost); "proxy:<caddy|nginx> <container|addr> <имя:порт>" - бэкенд
    прокси напрямую, в обход его белого списка (агент 2.59); "cluster:<ns>/<сервис>:<порт>" -
    сервис кластера в обход шлюза (агент 2.9)."""
    if via.startswith("cluster:"):
        return f"сервис {via[len('cluster:'):]} в обход шлюза"
    if via.startswith("addr:"):
        return f"через адрес {via[len('addr:'):]}"
    if via.startswith("proxy:"):
        proxy, _, target = via[len("proxy:"):].partition(" ")
        kind, _, name = target.partition(" ")
        what = {"container": "контейнер", "addr": "адрес"}.get(kind, kind)
        return f"{what} {name} в обход {proxy}"
    return ""


def _outcome_local(check, probe, degraded_ms: int, own: str) -> CheckOutcome:
    """Вердикт по ответу через localhost или через свой адрес сервера own."""
    if probe.error:
        error = mask_probe_urls(probe.error)
        low = error.lower()
        # У несостоявшегося запроса задержки нет. Агент присылает 0, и в журнале
        # стояло «0 мс сервер оборвал соединение», а в графике времени ответа этот
        # ноль тянул среднее вниз — сбой выглядел как самый быстрый ответ за день.
        lat = probe.latency_ms or None
        # Локальная проверка идёт на сам веб-сервер, и если у сайта нет TLS, тот
        # отдаёт свой внутренний сертификат — снаружи это выглядело бы иначе, а
        # изнутри читается как «подпись неизвестного центра». Почти всегда это
        # значит, что сайт живёт по HTTP, а в мониторе записан https.
        if "unknown authority" in low or "x509" in low:
            why, _ = x509_reason(error)
            return CheckOutcome("down", lat, message=f"{why} ({error[:200]})")
        if "connection refused" in low:
            # «Отказано в соединении» — это НЕ белый список: тот рвёт уже принятое
            # соединение, а здесь на localhost этот порт вообще никто не слушает.
            # Живой случай: Kubernetes-нода, где ingress принимает трафик только на
            # внешнем адресе (hostPort, LoadBalancer). Раньше сюда шла подсказка
            # «добавьте 127.0.0.1 в белый список» — человек правил то, что не сломано.
            # До тире причина, она и уходит в алерт (app/srv_short.site); пояснение и
            # ошибка как есть - для панели и истории алертов.
            return CheckOutcome(
                "down", None,
                message=f"изнутри сервера порт {_target_port(check)} закрыт — веб-сервер "
                        "не слушает localhost (так бывает у Kubernetes), локальная "
                        "проверка здесь не сработает, проверяйте из панели "
                        f"({error[:200]})",
            )
        if "eof" in low or "reset by peer" in low:
            # Обрыв уже принятого соединения на локальной проверке почти всегда
            # означает белый список сайта, не пускающий локальный запрос. Сразу
            # говорим, ЧТО добавить: через docker-proxy веб-сервер видит не loopback,
            # а адрес шлюза своей docker-сети, поэтому одного 127.0.0.1 не хватает.
            # Советуем ОДИН адрес шлюза, а не подсеть 172.16.0.0/12: в сети без IPv6
            # с того же адреса приходят все клиенты по IPv6, и подсеть в белом списке
            # открыла бы сайт любому из них.
            if own:
                # агент 2.59 сам ищет бэкенд в конфиге прокси, и раз дошло до совета, бэкенд не
                # нашелся. Запрос шел с адреса сервера, его белый список и не пускает
                return CheckOutcome(
                    "down", lat,
                    message=f"сервер оборвал запрос изнутри: похоже, белый список сайта - "
                            f"добавьте в него адрес сервера {own} ({error[:200]})",
                )
            return CheckOutcome(
                "down", lat,
                message="сервер оборвал запрос изнутри: похоже, белый список сайта — "
                        "добавьте в него 127.0.0.1/32, "
                        "::1/128 и адрес шлюза docker-сети прокси (docker network "
                        "inspect caddy -f '{{(index .IPAM.Config 0).Gateway}}'), "
                        "подсеть целиком добавлять не надо "
                        f"({error[:200]})",
            )
        # Остальное прогоняем через тот же словарь подсказок, что и свои ошибки:
        # «connection refused» инженеру понятно, дежурному — нет, а читают одни люди.
        return CheckOutcome("down", lat, message=humanize_error(error))
    return eval_parts(check, probe.code, probe.kw_up_found, probe.kw_down_found,
                      probe.latency_ms or 0, degraded_ms)


def _outcome_via_proxy(check, probe, degraded_ms: int, via: str) -> CheckOutcome:
    """Сайт проверен в обход caddy или nginx: их белый список не пускает и сам сервер (агент 2.59).

    Бэкенд, куда прокси отправляет домен, агент нашел в конфиге прокси на сервере и спросил
    напрямую с тем же Host. Как и с кластером, в сообщении это сказано явно: зеленый статус
    значит "приложение отвечает". Прокси проверен TLS-рукопожатием, с него и сертификат."""
    where = via_text(via)
    if probe.error:
        err = mask_probe_urls(probe.error)
        if err.startswith("front "):
            # приложение отвечает, а прокси не принимает соединения - посетители сайт не видят
            addr = err[len("front "):].split(": ", 1)[0]
            return CheckOutcome("down", None,
                                message=f"прокси {addr} не принимает соединения: {humanize_error(err)}")
        return CheckOutcome("down", probe.latency_ms or None,
                            message=f"{humanize_error(err)} · {where}")
    out = eval_parts(check, probe.code, probe.kw_up_found, probe.kw_down_found,
                     probe.latency_ms or 0, degraded_ms)
    out.message = f"{out.message} · {where}"
    return out


def _outcome_via_cluster(check, probe, degraded_ms: int, svc: str) -> CheckOutcome:
    """Сайт проверен через сервис кластера в обход шлюза (агент 2.9+).

    Так агент поступает, когда сайт в Kubernetes: на localhost шлюз не слушает, а его белый
    список не пускает саму ноду. Приложение спрашивают напрямую, поэтому в сообщении это
    сказано явно — зелёный статус здесь значит «приложение отвечает», а не «сайт открылся
    через шлюз». Сам шлюз всё же проверен: сертификат снят TLS-рукопожатием с него."""
    where = f"сервис {svc} в обход шлюза"
    if probe.error:
        err = mask_probe_urls(probe.error)
        if err.startswith("gateway "):
            # приложение отвечает, а шлюз не принимает соединения — посетители сайт не видят
            addr = err[len("gateway "):].split(": ", 1)[0]
            return CheckOutcome("down", None, message=f"шлюз {addr} не отвечает: {humanize_error(err)}")
        return CheckOutcome("down", probe.latency_ms or None,
                            message=f"{humanize_error(err)} — {where}")
    out = eval_parts(check, probe.code, probe.kw_up_found, probe.kw_down_found,
                     probe.latency_ms or 0, degraded_ms)
    out.message = f"{out.message} · {where}"
    return out


def _eval_http(check, r, body: str, latency: int, fell_back: bool, degraded_ms: int) -> CheckOutcome:
    """Оценивает ответ http-проверки → CheckOutcome (общая логика для одиночной
    проверки и для проверки каждого IP в режиме «все адреса»)."""
    if not status_matches(r.status_code, check.expected_status):
        return CheckOutcome("down", latency, message=http_status_text(r.status_code))
    if check.keyword_up and check.keyword_up not in body:
        return CheckOutcome("down", latency, message=f"нет ключевого слова «{check.keyword_up}»")
    if check.keyword_down and check.keyword_down in body:
        return CheckOutcome("down", latency, message=f"найдено запрещённое «{check.keyword_down}»")
    if fell_back:
        return CheckOutcome(
            "degraded", latency,
            message=f"⚠ HTTPS недоступен, отвечает только HTTP · {latency} мс",
        )
    if latency > degraded_ms:
        return CheckOutcome("degraded", latency, message=f"медленно: {latency} мс")
    return CheckOutcome("up", latency, message=f"HTTP {r.status_code} · {latency} мс")


_STATUS_ORDER = {"down": 0, "degraded": 1, "up": 2}


async def _run_http_all_ips(check, url: str, timeout, degraded_ms, attempt):
    """Проверяет КАЖДЫЙ IP домена (Host+SNI = домен, TLS проверяется по домену).
    Возвращает агрегат: худший статус побеждает; None → у домена ≤1 адрес (тогда
    вызывающий делает обычную одиночную проверку, а разбивку оставляет пустой: адрес один).
    Ловит мёртвый бэкенд за LB."""
    parsed = urlparse(url)
    host = parsed.hostname
    if not host:
        return None
    cls, addresses = await net_guard.classified_addresses(host, min(timeout, 2.0))
    if bad := net_guard.block_reason(cls, _allows_internal(check)):
        return CheckOutcome("down", message=bad)
    # Только A-записи: без IPv6-маршрута AAAA давали бы ложный down в агрегате.
    found = [ip for ip in addresses if ":" not in ip]
    ips = found[:_MAX_IPS]
    # адресов больше потолка - честно говорим, сколько проверили
    cut = f" (проверены {len(ips)} из {len(found)})" if len(found) > len(ips) else ""
    if len(ips) <= 1:
        return None  # один адрес (или не зарезолвилось) → обычная проверка

    # адреса - параллельно: подряд срок монитора делился бы на их число
    async def one(ip: str) -> CheckOutcome:
        t0 = check_dispatch.probe_clock()
        try:
            r, body = await attempt(url, address=ip)
        except httpx.HTTPError as exc:
            return CheckOutcome("down", message=humanize_error(str(exc) or type(exc).__name__))
        latency = int((check_dispatch.probe_clock() - t0) * 1000)
        return _eval_http(check, r, body, latency, False, degraded_ms)

    results = list(zip(ips, await _gather_all(one(ip) for ip in ips)))

    total = len(results)
    n_up = sum(1 for _, o in results if o.status == "up")
    worst = min(results, key=lambda kv: _STATUS_ORDER[kv[1].status])[1]
    # разбивка по IP — для показа в детали монитора (какой адрес что отдал)
    breakdown = [
        {"ip": ip, "status": o.status, "latency_ms": o.latency_ms, "message": o.message}
        for ip, o in results
    ]
    if worst.status == "up":
        lat = max((o.latency_ms or 0) for _, o in results)
        return CheckOutcome("up", lat, message=f"все {total} адреса OK · {lat} мс{cut}", ip_results=breakdown)
    bad = [f"{ip} — {o.message}" for ip, o in results if o.status != "up"]
    return CheckOutcome(
        worst.status, worst.latency_ms,
        message=_short(f"{n_up}/{total} адресов OK{cut}; " + "; ".join(bad[:4])),
        ip_results=breakdown,
    )


class _Phases:
    """Фазы HTTP-запроса по событиям httpcore (extensions["trace"]): подключение, TLS,
    ожидание ответа, загрузка тела. Через редиректы складываются; fail - фаза, на которой
    запрос оборвался. DNS меряется отдельно (_dns_time): httpcore резолвит адрес внутри
    подключения, и своего события у этого нет."""

    _OF = {
        "connection.connect_tcp": "connect", "connection.start_tls": "tls",
        "http11.receive_response_headers": "wait", "http2.receive_response_headers": "wait",
        "http11.receive_response_body": "body", "http2.receive_response_body": "body",
    }

    def __init__(self) -> None:
        self.ms: dict[str, float] = {}
        self.fail = ""
        self.dns_ms: float | None = None
        self.dns_ok = True
        self._t0: dict[str, float] = {}

    def ext(self) -> dict:
        return {"trace": self._trace}

    async def _trace(self, name: str, info: dict) -> None:
        base, _, ev = name.rpartition(".")
        ph = self._OF.get(base)
        if ph is None:
            return
        now = time.perf_counter()
        if ev == "started":
            self._t0[ph] = now
        elif ph in self._t0:
            self.ms[ph] = self.ms.get(ph, 0.0) + (now - self._t0.pop(ph)) * 1000
            if ev == "failed":
                self.fail = ph

    def _failed_at(self) -> str:
        # адрес не нашелся - подключение падает на резолве: это DNS, а не TCP
        return "dns" if self.fail == "connect" and not self.dns_ok else self.fail

    def result(self, exc: Exception | None = None) -> dict | None:
        out: dict = {k: int(round(v)) for k, v in self.ms.items()}
        if self.dns_ms is not None:
            out["dns"] = int(round(self.dns_ms))
        if exc is not None and (f := self._failed_at()):
            out["fail"] = f
        return out or None

    def why(self, exc: Exception) -> str:
        """Где завис запрос - вместо общего "истекло время ожидания". Только таймауты и обрыв
        посреди ответа: отказ в соединении, сертификат и прочее говорят сами за себя."""
        f = self._failed_at()
        sec = _secs((self.dns_ms or 0) if f == "dns" else self.ms.get(f, 0.0))
        if isinstance(exc, TotalTimeout) and f in _LEAD:
            # общий срок, а не сумма фазы: по редиректам фаза складывается и врала бы
            return f"{_LEAD[f]}: весь запрос не уложился в {_secs(exc.seconds * 1000)}"
        if isinstance(exc, httpx.TimeoutException):
            return {
                "dns": f"DNS не ответил за {sec}",
                "connect": f"сервер не принимает соединение: {sec} без ответа",
                "tls": f"соединение есть, но TLS-рукопожатие висит: {sec} без ответа",
                "wait": f"сервер принял запрос, но не ответил за {sec}",
                "body": f"ответ начал приходить, но не догрузился за {sec}",
            }.get(f, "")
        if f == "body":
            return _short(f"ответ оборвался на середине ({(str(exc) or type(exc).__name__)[:120]})")
        return ""


_LEAD = {
    "dns": "DNS не ответил", "connect": "сервер не принимает соединение",
    "tls": "соединение есть, но TLS-рукопожатие висит", "wait": "сервер принял запрос, но не ответил",
    "body": "ответ начал приходить, но не догрузился",
}


def _secs(ms: float) -> str:
    s = ms / 1000
    return f"{s:.0f} с" if s >= 10 else f"{s:.1f} с".replace(".0 с", " с")


async def _dns_time(url: str, timeout: float) -> tuple[float | None, bool]:
    """Сколько резолвится домен сайта: (мс, нашелся ли). У адреса-IP DNS нет: (None, True)."""
    host = urlparse(url).hostname or ""
    if not host:
        return None, True
    try:
        ipaddress.ip_address(host)
        return None, True
    except ValueError:
        pass
    t0 = time.perf_counter()
    try:
        await asyncio.wait_for(
            asyncio.get_running_loop().getaddrinfo(host, None, type=socket.SOCK_STREAM), timeout
        )
        ok = True
    except (OSError, asyncio.TimeoutError, UnicodeError):
        ok = False
    return (time.perf_counter() - t0) * 1000, ok


class _Inflate:
    """Один слой Content-Encoding (gzip/deflate): за вызов не больше шага на входе и на выходе."""

    def __init__(self, gzip: bool):
        self.gzip = gzip
        self.d = zlib.decompressobj(zlib.MAX_WBITS | 16 if gzip else zlib.MAX_WBITS)
        self.fresh = True  # еще ничего не распаковано: deflate может оказаться без zlib-заголовка
        self.members = 1  # члены gzip: пустой член - 20 байт без выхода, их число ограничено
        self.done = False  # дальше вход отбрасываем

    def take(self, data: memoryview) -> tuple[bytes, int]:
        """(выход не больше _INFLATE_STEP, сколько входа съедено). Остаток не копируем."""
        if self.done:
            return b"", len(data)
        head = data[:_INFLATE_STEP]
        try:
            out = self.d.decompress(head, _INFLATE_STEP)
        except zlib.error as exc:
            if self.members > 1:  # мусор после члена gzip - конец тела, как у urllib3
                self.done = True
                return b"", len(data)
            if self.gzip or not self.fresh:
                raise httpx.DecodingError(str(exc)) from exc
            # deflate без zlib-заголовка, как его принимает httpx
            self.d, self.fresh = zlib.decompressobj(-zlib.MAX_WBITS), False
            return self.take(data)
        self.fresh = False
        used = len(head) - len(self.d.unconsumed_tail)
        if self.d.eof:
            # в завершенный объект вход не подаем: gzip - следующий член, deflate - конец
            used -= len(self.d.unused_data)
            if self.gzip and self.members < _MAX_MEMBERS:
                self.d = zlib.decompressobj(zlib.MAX_WBITS | 16)
                self.members += 1
            else:
                self.done = True
                used = len(data)
        return out, used


class _Body:
    """Тело с бюджетом: из сети не больше limit сырых байт, выход всех слоев вместе с
    промежуточными - не больше _INFLATE_BUDGET x limit, съеденный вход всех слоев - не больше
    _INFLATE_INPUT x limit. Бюджет кончился - отдаем, что есть, как при обрезке по лимиту:
    память и CPU не зависят от того, что прислал сайт. Раз в _YIELD_EVERY байт работы
    отдаем ход циклу событий: распаковка не стопорит планировщик и API. Кусок из сети стоит
    не меньше _FEED_COST (chunked по байту - это сотни тысяч событий h11), кусков - не больше
    _MAX_CHUNKS."""

    def __init__(self, layers: list[_Inflate], limit: int):
        self.layers, self.limit = layers, limit
        self.out = bytearray()
        self.raw = 0
        self.made = 0
        self.used = 0
        self.work = 0
        self.chunks = 0
        self.stop = False

    async def feed(self, data: bytes) -> bool:
        """True - читать дальше незачем."""
        view = memoryview(data)[: self.limit - self.raw]
        self.raw += len(view)
        self.chunks += 1
        await self._push(0, view)
        if self.raw >= self.limit or self.chunks >= _MAX_CHUNKS:
            self.stop = True
        await self._spend(_FEED_COST + len(view))
        return self.stop

    async def _spend(self, work: int) -> None:
        self.work += work
        if self.work >= _YIELD_EVERY:
            self.work = 0
            await asyncio.sleep(0)

    async def _push(self, i: int, data: memoryview) -> None:
        if i == len(self.layers):
            self.out += data[: self.limit - len(self.out)]
            self.stop = self.stop or len(self.out) >= self.limit
            return
        layer = self.layers[i]
        pos = 0
        while not self.stop:
            chunk, used = layer.take(data[pos:])
            pos += used
            self.used += used
            self.made += len(chunk)
            if chunk:
                await self._push(i + 1, memoryview(chunk))
            stuck = pos < len(data) and not (used or chunk)  # zlib не двинулся - не крутимся
            if (layer.done or stuck or self.made > _INFLATE_BUDGET * self.limit
                    or self.used > _INFLATE_INPUT * self.limit):
                self.stop = True
            await self._spend(used + len(chunk))
            # полный шаг - в zlib может остаться придержанный выход, спрашиваем еще
            if pos >= len(data) and len(chunk) < _INFLATE_STEP:
                return


async def _read_body(resp: httpx.Response, limit: int = _MAX_BODY) -> bytes | bytearray:
    """Тело ответа: не больше limit распакованных байт, дальше не качаем.

    Распаковка своя: httpx распаковывает пришедший кусок целиком, и 64 КБ gzip из нулей
    дают 64 МБ, а двойной gzip - гигабайты в памяти планировщика."""
    if resp.is_stream_consumed:  # ответ уже в памяти (MockTransport)
        return resp.content[:limit]
    layers = []
    for enc in reversed(resp.headers.get_list("content-encoding", split_commas=True)):
        enc = enc.strip().lower()
        if enc in ("gzip", "deflate"):  # прочее httpx без brotli/zstandard тоже отдает как есть
            layers.append(_Inflate(enc == "gzip"))
    if len(layers) > _MAX_LAYERS:
        raise httpx.DecodingError(f"слишком много слоев сжатия: {len(layers)}")
    body = _Body(layers, limit)
    async with contextlib.aclosing(resp.aiter_raw()) as raw:
        async for chunk in raw:
            if await body.feed(chunk):
                return body.out  # без лишней копии: потребители только декодируют и меряют
    await body.feed(b"")  # хвост, придержанный zlib
    return body.out


# текстовые кодеки, которые декодировать страницу нельзя: punycode квадратичен (2 МБ - больше
# минуты синхронно), idna на нем же и бросает UnicodeError. Остальные текстовые кодеки на 2 МБ
# укладываются в доли секунды (замерено по всем кодекам encodings)
_SLOW_CODECS = frozenset({"punycode", "idna"})


def _body_text(resp: httpx.Response, body: bytes | bytearray) -> str:
    """Как resp.text: кодировка из Content-Type, иначе utf-8, битые байты заменяются.
    Не текстовый кодек (rot13, base64, zlib) или _SLOW_CODECS - как utf-8."""
    enc = resp.encoding or "utf-8"
    try:
        info = codecs.lookup(enc)
        if info._is_text_encoding and info.name not in _SLOW_CODECS:
            return body.decode(enc, errors="replace")
    except (LookupError, UnicodeError):
        pass
    return body.decode("utf-8", errors="replace")


async def _send(client: httpx.AsyncClient, request: httpx.Request) -> httpx.Response:
    """client.send с редиректами, но без чтения тела 3xx: httpx при follow_redirects делает
    aread() каждому промежуточному ответу, и бомба в теле редиректа раскрылась бы целиком.
    Хуки запроса (guard, credential_origin_hook, очередь) client.send вызывает на каждом хопе."""
    history: list[httpx.Response] = []
    while True:
        resp = await client.send(request, stream=True, follow_redirects=False)
        resp.history = list(history)
        if resp.next_request is None:
            return resp
        await resp.aclose()
        history.append(resp)
        request = resp.next_request
        if len(history) > client.max_redirects:
            raise httpx.TooManyRedirects("Exceeded maximum allowed redirects.", request=request)


async def _fetch(client: httpx.AsyncClient, method: str, url: str, limit: int = _MAX_BODY,
                 **kw) -> tuple[httpx.Response, bytes | bytearray]:
    """Запрос с редиректами и тело не больше limit распакованных байт; ответ закрыт."""
    resp = await _send(client, client.build_request(method, url, **kw))
    try:
        return resp, await _read_body(resp, limit)
    finally:
        await resp.aclose()


class TotalTimeout(httpx.TimeoutException):
    """Истек общий срок запроса (_Deadline), а не таймаут одной операции httpx."""

    def __init__(self, seconds: float):
        super().__init__(f"истекло время ожидания: ответ не пришел целиком за {_secs(seconds * 1000)}")
        self.seconds = seconds


class _Budget:
    """Срок всего монитора (within_budget). Пока хоть один его запрос стоит в очереди к origin
    (check_dispatch.request_gate), срок стоит: очередь - чужая нагрузка, а не медленный сайт.
    Счетчик - в самом объекте: дочерние задачи gather видят копию контекста, но тот же объект."""

    def __init__(self, cm: asyncio.Timeout):
        self.cm = cm
        self.queued = 0
        self.left: float | None = None
        # запросов монитора разом - не больше квоты ворот: иначе он стоял бы в очереди сам за собой
        self.slots = asyncio.Semaphore(check_dispatch._ORIGIN_CONCURRENCY)

    def pause(self) -> None:
        self.queued += 1
        if self.queued == 1 and not self.cm.expired() and (when := self.cm.when()) is not None:
            self.left = when - asyncio.get_running_loop().time()
            self.cm.reschedule(None)

    def resume(self) -> None:
        self.queued -= 1
        if self.queued == 0 and self.left is not None and not self.cm.expired():
            self.cm.reschedule(asyncio.get_running_loop().time() + self.left)
            self.left = None


_MONITOR: ContextVar[_Budget | None] = ContextVar("monitor_budget", default=None)


@contextlib.asynccontextmanager
async def _own_turn(mon: _Budget | None):
    """Место в квоте монитора. Ожидание своей очереди, как и очереди ворот, в задержку сайта
    не входит (check_dispatch.probe_clock)."""
    if mon is None:
        yield
        return
    started = time.perf_counter()
    async with mon.slots:
        check_dispatch.add_queue_wait(time.perf_counter() - started)
        yield


async def _gather_all(coros) -> list:
    """gather, но при исключении соседи отменяются, а не висят до своего срока."""
    tasks = [asyncio.ensure_future(c) for c in coros]
    try:
        return await asyncio.gather(*tasks)
    except BaseException:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise


class _Deadline:
    """Общий срок запроса с редиректами и телом; по истечении - httpx.TimeoutException,
    как у обычного таймаута. Очередь к origin (check_dispatch.request_gate) в срок не входит:
    pause/resume - хуки до и после ворот."""

    def __init__(self, seconds: float):
        self.seconds = seconds
        self.left = seconds
        self._cm: asyncio.Timeout | None = None
        self._since: float | None = None
        self._monitor: _Budget | None = None

    async def __aenter__(self):
        self._cm = asyncio.timeout(None)
        await self._cm.__aenter__()
        self._run()
        return self

    async def __aexit__(self, et, exc, tb):
        try:
            return await self._cm.__aexit__(et, exc, tb)
        except TimeoutError as err:
            raise TotalTimeout(self.seconds) from err

    def _run(self) -> None:
        self._since = asyncio.get_running_loop().time()
        self._cm.reschedule(self._since + self.left)

    async def pause(self, _request) -> None:
        if self._since is not None:
            self.left -= asyncio.get_running_loop().time() - self._since
            self._since = None
        self._cm.reschedule(None)
        self._monitor = _MONITOR.get()
        if self._monitor is not None:
            self._monitor.pause()

    async def resume(self, _request) -> None:
        if self._monitor is not None:
            self._monitor.resume()
            self._monitor = None
        self._run()


def _with_phases(out: CheckOutcome, phases: dict | None, one_ip: bool = False) -> CheckOutcome:
    out.phases = phases
    if one_ip and out.ip_results is None:
        out.ip_results = []  # "проверять все адреса", а у домена один: карточка так и скажет
    return out


async def _run_http(
    check, proxy: str | None = None, degraded_ms: int | None = None,
    timeout_ms: int | None = None,
) -> CheckOutcome:
    raw = check.target.strip()
    # схему не указали → приоритет https, с авто-фолбэком на http если https не поднялся
    auto_scheme = not urlparse(raw).scheme
    url = ("https://" + raw) if auto_scheme else raw
    timeout = max(timeout_ms or check.timeout_ms, 1000) / 1000.0
    degraded_ms = check.degraded_ms if degraded_ms is None else degraded_ms
    # если заданы ключевые слова — нужен GET (у HEAD нет тела)
    method = "GET" if (check.keyword_up or check.keyword_down) else (check.method or "GET")
    # HTTP Basic auth для сайтов за 401 (логин/пароль заданы в мониторе)
    auth = (
        httpx.BasicAuth(getattr(check, "auth_user", "") or "", getattr(check, "auth_pass", "") or "")
        if getattr(check, "auth_method", "") == "basic"
        else None
    )
    # кастомные заголовки монитора (напр. x-application-token для сайтов за 401)
    custom_headers = _parse_headers(getattr(check, "http_headers", ""))
    verify = not getattr(check, "ignore_tls", False)  # игнор TLS-ошибок (самоподпис./mismatch)
    allow_internal = _allows_internal(check)

    async def attempt(u: str, extensions: dict | None = None, *, address: str | None = None,
                      path: bool = False):
        # свой Accept-Encoding пользователя в любом регистре заменяет наш, а не дублирует
        headers = httpx.Headers({"User-Agent": _USER_AGENT, "Accept-Encoding": _ACCEPT_ENCODING})
        headers.update(custom_headers)
        transport = net_guard.MonitorTransport(verify, allow_internal, timeout, address) if proxy is None else None
        hooks = [net_guard.credential_origin_hook(custom_headers)]
        if proxy:
            # Внутренний адрес через локацию - это сеть прокси, а не панели: только с явным
            # одобрением админа, старый NULL сюда не пускает. Имя прокси резолвит сам, и ответ его
            # DNS может отличаться от проверенного здесь - это остается риском локации
            # (закрывается запретом на самом прокси, docs/security.md, раздел 3c)
            hooks.append(net_guard.request_hook(
                allow_internal=getattr(check, "allow_internal_target", None) is True))
        deadline = _Deadline(timeout * _DEADLINE_TIMEOUTS)
        gate = check_dispatch.request_gate()
        mon = _MONITOR.get() if gate is not None else None
        if gate is not None:
            async def queue(request: httpx.Request) -> None:
                # одним хуком: отмена в очереди все равно снимает паузу сроков
                await deadline.pause(request)
                try:
                    await gate.before_send(request)
                finally:
                    await deadline.resume(request)

            hooks.append(queue)
        try:
            async with _own_turn(mon):
                async with deadline, httpx.AsyncClient(
                    timeout=timeout, follow_redirects=False, proxy=proxy,
                    headers=headers, auth=auth, verify=verify, transport=transport, trust_env=False,
                    event_hooks={"request": hooks},
                ) as client:
                    # тело читаем и без ключевого слова: latency, как и раньше, - до конца
                    # ответа (но не дальше _MAX_BODY). Путям ключевое слово не нужно (eval_parts)
                    resp, body = await _fetch(client, method, u, _PATH_BODY if path else _MAX_BODY,
                                              extensions=extensions or {})
            text = _body_text(resp, body) if not path and (check.keyword_up or check.keyword_down) else ""
            return resp, text
        finally:
            if gate is not None:
                gate.close()

    # опция «проверять все адреса домена» (по умолчанию выкл.) — только для прямых
    # проверок; через прокси адреса резолвит сам прокси, пинить IP смысла нет
    one_ip = False
    if getattr(check, "check_all_ips", False) and proxy is None:
        multi = await _run_http_all_ips(check, url, timeout, degraded_ms, attempt)
        if multi is not None:
            return await _check_paths(check, multi, url, attempt, degraded_ms)
        # ≤1 адрес → падаем в обычную одиночную проверку ниже. Разбивка пустая, а не None: иначе
        # карточка не отличит "у домена один адрес" от "еще не проверяли"
        one_ip = True

    # HTTPS не поднялся, а схему подставили сами и пришлось откатиться на http —
    # это не «всё ок»: сайт задумывался как https, но по факту доступен только http.
    fell_back = False
    base = url
    # фазы запроса - только у прямой проверки: через прокси подключение и TLS идут к самому
    # прокси, и фазы рассказывали бы про него, а не про сайт
    ph = _Phases() if proxy is None else None
    if ph is not None:
        ph.dns_ms, ph.dns_ok = await _dns_time(url, timeout)
    t0 = check_dispatch.probe_clock()
    try:
        r, body = await attempt(url, extensions=ph.ext() if ph is not None else None)
        phases = ph.result() if ph is not None else None
    except httpx.HTTPError as exc:
        phases = ph.result(exc) if ph is not None else None
        # любой сбой https (не подключился / SSL / оборвал соединение / таймаут) —
        # и схему подставили сами → пробуем http. Поднялся → «только HTTP» (degraded).
        if auto_scheme and url.startswith("https://"):
            ph2 = _Phases() if ph is not None else None
            try:
                r, body = await attempt("http://" + raw, extensions=ph2.ext() if ph2 is not None else None)
                fell_back = True
                base = "http://" + raw
                if ph2 is not None:
                    ph2.dns_ms, ph2.dns_ok = ph.dns_ms, ph.dns_ok
                    phases = ph2.result()
            except httpx.HTTPError as exc2:
                return _with_phases(await _check_paths(check, CheckOutcome(
                    "down", message=_short(str(exc2) or type(exc2).__name__)
                ), base, attempt, degraded_ms), phases, one_ip)
        else:
            why = ph.why(exc) if ph is not None else ""
            return _with_phases(await _check_paths(check, CheckOutcome(
                "down", message=why or humanize_error(str(exc) or type(exc).__name__)
            ), base, attempt, degraded_ms), phases, one_ip)
    latency = int((check_dispatch.probe_clock() - t0) * 1000)
    return _with_phases(await _check_paths(
        check, _eval_http(check, r, body, latency, fell_back, degraded_ms), base, attempt, degraded_ms
    ), phases, one_ip)


async def _check_paths(check, main: CheckOutcome, base: str, attempt, degraded_ms: int) -> CheckOutcome:
    """Additional paths after the main address, over the same client settings and scheme.

    With the main address down the paths are not requested: the site is down either way,
    and every path would only add its own timeout to the check."""
    paths = extra_paths_of(check)
    if not paths:
        return main
    if main.status == "down":
        return combine_paths(main, [(x, None) for x in paths])

    async def one(path: str) -> CheckOutcome:
        t0 = check_dispatch.probe_clock()
        try:
            r, _ = await attempt(path_url(base, path), path=True)
        except httpx.HTTPError as exc:
            return CheckOutcome("down", message=humanize_error(str(exc) or type(exc).__name__))
        lat = int((check_dispatch.probe_clock() - t0) * 1000)
        return eval_parts(check, r.status_code, True, False, lat, degraded_ms)

    got = await _gather_all(one(x) for x in paths)
    return combine_paths(main, list(zip(paths, got)))


async def _run_tcp_port(check) -> CheckOutcome:
    host = check.target.strip()
    port = check.port or 80
    timeout = max(check.timeout_ms, 1000) / 1000.0
    cls, addresses = await net_guard.classified_addresses(host, min(timeout, 2.0))
    if bad := net_guard.block_reason(cls, _allows_internal(check)):
        return CheckOutcome("down", message=bad)
    t0 = time.perf_counter()
    try:
        reader, writer = await asyncio.wait_for(
            _open_address(addresses, port), timeout
        )
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:  # noqa: BLE001 — закрытие не критично
            pass
    except (asyncio.TimeoutError, OSError) as exc:
        return CheckOutcome("down", message=_short(f"порт {port}: {exc or 'недоступен'}"))
    latency = int((time.perf_counter() - t0) * 1000)
    if latency > check.degraded_ms:
        return CheckOutcome("degraded", latency, message=f"порт {port} открыт, медленно: {latency} мс")
    return CheckOutcome("up", latency, message=f"порт {port} открыт · {latency} мс")


async def _run_cert(check) -> CheckOutcome:
    try:
        host, port = net_guard.cert_endpoint(check.target, check.port)
    except ValueError:
        return CheckOutcome("down", message="неверный адрес для проверки сертификата")
    timeout = max(check.timeout_ms, 1000) / 1000.0
    days, msg = await _ssl_probe(host, port, timeout, _allows_internal(check))
    if days is None:
        return CheckOutcome("down", message=_short(f"сертификат {msg}"))
    rdays = round(days, 1)
    warn = max(check.ssl_warn_days) if check.ssl_warn_days else 7
    if days <= 0:
        return CheckOutcome("down", value=rdays, message="сертификат истёк")
    if days < warn:
        return CheckOutcome("degraded", value=rdays, message=f"сертификат истекает через {int(days)} дн.")
    return CheckOutcome("up", value=rdays, message=f"сертификат: {int(days)} дн. до истечения")


def _dur(sec: float) -> str:
    """Длительность по-человечески: 5 мин, 3 ч, 2 дн."""
    sec = int(sec)
    if sec < 3600:
        return f"{max(sec // 60, 1)} мин"
    if sec < 86400 * 2:
        h, m = divmod(sec // 60, 60)
        return f"{h} ч" + (f" {m} мин" if m and h < 6 else "")
    return f"{sec // 86400} дн"


def push_limits(check) -> tuple[int, int]:
    """(период, допуск) push-монитора в секундах. Допуск по умолчанию - десятая часть
    периода, но не меньше 2 минут: крон стартует не в нулевую секунду, скрипт идет не мгновенно."""
    period = max(int(getattr(check, "push_period", 0) or 0), 60)
    grace = int(getattr(check, "push_grace", 0) or 0) or max(120, period // 10)
    return period, grace


async def _run_push(check) -> CheckOutcome:
    """Push-монитор никуда не ходит: смотрит, когда скрипт стучался в последний раз."""
    now = datetime.now(timezone.utc)
    period, grace = push_limits(check)
    last = getattr(check, "push_at", None)
    if last is not None and last.tzinfo is None:
        last = last.replace(tzinfo=timezone.utc)
    if last is None:
        born = getattr(check, "created_at", None) or now
        born = born if born.tzinfo else born.replace(tzinfo=timezone.utc)
        if (now - born).total_seconds() > period + grace:
            return CheckOutcome("down", message=f"сигнала от скрипта не было ни разу, ждали каждые {_dur(period)}")
        return CheckOutcome("up", message="ждем первый сигнал")
    age = (now - last).total_seconds()
    if age > period + grace:
        return CheckOutcome("down", message=f"нет сигнала {_dur(age)}, ждали каждые {_dur(period)}")
    if getattr(check, "push_fail", ""):
        return CheckOutcome("down", message=f"скрипт сообщил об ошибке: {check.push_fail}")
    return CheckOutcome("up", message=f"сигнал {_dur(age)} назад")


DNS_TYPES = ("A", "AAAA", "CNAME", "MX", "NS", "TXT")


def dns_value(rtype: str, rdata) -> str:
    """Запись как ее видит человек: адрес, имя без точки на конце, "10 mx.example.com", текст."""
    if rtype in ("A", "AAAA"):
        return str(rdata.address)
    if rtype == "MX":
        return f"{rdata.preference} {str(rdata.exchange).rstrip('.').lower()}"
    if rtype in ("CNAME", "NS"):
        return str(rdata.target).rstrip(".").lower()
    if rtype == "TXT":
        # NUL в TXT пишет владелец чужого домена, а PostgreSQL такой текст не принимает
        return b"".join(rdata.strings).decode("utf-8", "replace").replace("\x00", report_data.NUL_SUB)
    return str(rdata)


def dns_key(rtype: str, value: str) -> str:
    """Ключ сравнения: у MX без приоритета имя сравниваем одно (ждали mx.example.com - годится
    и "10 mx.example.com"), регистр важен только в TXT, точка на конце имени не важна."""
    v = value.strip()
    if rtype == "TXT":
        return v.strip('"')
    v = v.lower().rstrip(".")
    if rtype == "MX":
        parts = v.split()
        return parts[-1] if parts else v
    return v


def dns_expected(text: str, rtype: str) -> list[str]:
    out: list[str] = []
    for line in (text or "").splitlines():
        line = line.strip()
        if line and line not in out:
            out.append(line)
    return out


DOH_UNSUPPORTED = "резолвер DoH (https://...) не поддерживается: укажите IP-адрес DNS-сервера, например 1.1.1.1"
DNS_SERVER_NOT_IP = "DNS-сервер монитора - не IP-адрес: укажите IP-адрес DNS-сервера, например 1.1.1.1"


async def _run_dns(check) -> CheckOutcome:
    """DNS-монитор: запись в ожидаемое значение, а без ожидаемого - не изменилась с первого
    ответа (его запоминает record_outcome). Сменился A у домена, пропал MX, уехал NS к другому
    регистратору - алерт; принять новый ответ можно кнопкой в карточке."""
    import dns.asyncresolver
    import dns.exception
    import dns.resolver

    rtype = (getattr(check, "dns_type", "") or "A").upper()
    name = (check.target or "").strip()
    server = (getattr(check, "dns_server", "") or "").strip()
    timeout = max(check.timeout_ms, 1000) / 1000.0
    if server:
        try:
            ipaddress.ip_address(server)
        except ValueError:
            # резолвер - только IP (_dns_defaults при сохранении). Старые записи с DoH-адресом
            # dnspython спрашивал по https на любой хост, мимо net_guard: ip_class не IP считает
            # внешним. Такой запрос не уходит, монитор объясняет, что поправить
            return CheckOutcome("down", message=DOH_UNSUPPORTED if "/" in server else DNS_SERVER_NOT_IP)
        blocked = net_guard.block_reason(net_guard.ip_class(server), _allows_internal(check))
        if blocked:
            return CheckOutcome("down", message=blocked)
    res = dns.asyncresolver.Resolver(configure=not server)
    if server:
        res.nameservers = [server]
    res.lifetime = timeout
    t0 = time.monotonic()
    try:
        ans = await res.resolve(name, rtype, raise_on_no_answer=False)
    except dns.resolver.NXDOMAIN:
        return CheckOutcome("down", message=f"домен {name} не существует (NXDOMAIN)", answers=[])
    except dns.resolver.NoNameservers:
        return CheckOutcome("down", message="DNS-серверы отказали (SERVFAIL или REFUSED)")
    except dns.exception.Timeout:
        return CheckOutcome("down", message=f"DNS не ответил за {timeout:g} с")
    except Exception as e:  # noqa: BLE001 - любая беда резолвера это сбой монитора, а не панели
        return CheckOutcome("down", message=_short(f"ошибка DNS: {e}"))
    latency = int((time.monotonic() - t0) * 1000)
    vals = sorted({dns_value(rtype, r) for r in ans.rrset}) if ans.rrset is not None else []
    if not vals:
        return CheckOutcome("down", latency_ms=latency, message=f"записей {rtype} нет", answers=[])
    shown = _short(f"{rtype}: " + ", ".join(vals))
    keys = {dns_key(rtype, v) for v in vals}
    expect = dns_expected(getattr(check, "dns_expect", ""), rtype)
    if expect:
        want = {dns_key(rtype, e) for e in expect}
        ok = want <= keys if getattr(check, "dns_match", "equal") == "contains" else keys == want
        if not ok:
            return CheckOutcome("down", latency_ms=latency, answers=vals,
                                message=_short(f"{shown}; ждали {', '.join(expect)}"))
        return CheckOutcome("up", latency_ms=latency, message=shown, answers=vals)
    base = getattr(check, "dns_baseline", None) or []
    if not base:
        return CheckOutcome("up", latency_ms=latency, message=shown + " (запомнили)", answers=vals)
    if keys != {dns_key(rtype, b) for b in base}:
        return CheckOutcome("down", latency_ms=latency, answers=vals,
                            message=_short(f"ответ изменился: было {', '.join(base)}, стало {', '.join(vals)}"))
    return CheckOutcome("up", latency_ms=latency, message=shown, answers=vals)


_RUNNERS = {"http": _run_http, "tcp_port": _run_tcp_port, "cert": _run_cert, "push": _run_push, "dns": _run_dns}


def _budget_secs(timeout_ms: int | None, attempts: int, delay: float = 0.0, check=None) -> float:
    """Срок монитора: на попытку _CHECK_TIMEOUTS таймаутов плюс волны собственной квоты
    (пути и "все адреса" идут по _ORIGIN_CONCURRENCY разом, каждая волна - срок запроса), плюс
    паузы между повторами. Живой, но медленный сайт с путями получает свой вердикт, а не срок."""
    t = max(timeout_ms or 10000, 1000) / 1000
    one = _CHECK_TIMEOUTS * t
    if check is not None:
        q, req = check_dispatch._ORIGIN_CONCURRENCY, _DEADLINE_TIMEOUTS * t
        if n := len(extra_paths_of(check)):
            one += math.ceil(n / q) * req
        if getattr(check, "check_all_ips", False):
            one += (math.ceil(_MAX_IPS / q) - 1) * req
    return min(_CHECK_BUDGET_MAX, attempts * one + (attempts - 1) * delay)


async def within_budget(run, timeout_ms: int | None, attempts: int,
                        done: list[CheckOutcome] | None = None, *, delay: float = 0.0,
                        check=None) -> CheckOutcome:
    """Весь монитор - не дольше _budget_secs: срок запроса (_Deadline) не покрывает DNS,
    https->http, пути и повторы. Очередь к origin в
    срок не входит (_Budget), но жесткий потолок - _HARD_BUDGETS сроков вместе с очередью - не
    ставится на паузу никогда. По истечении недоделанное отменено, а результат - последняя
    завершенная попытка из done (с фазами, адресами, путями) или обычный down по таймауту."""
    secs = _budget_secs(timeout_ms, attempts, delay, check)
    hard = asyncio.timeout(secs * _HARD_BUDGETS)
    cm = asyncio.timeout(secs)
    token = _MONITOR.set(_Budget(cm))
    try:
        async with hard, cm:
            return await run
    except TimeoutError:
        if not (cm.expired() or hard.expired()):
            raise
        took = _secs(secs * 1000) if cm.expired() else f"{_secs(secs * _HARD_BUDGETS * 1000)} с очередью"
        if done:
            out = done[-1]
            out.message = _short(f"{out.message} · повтор прерван: проверка не уложилась в {took}")
            return out
        return CheckOutcome("down", message=f"таймаут: истекло время ожидания, проверка не уложилась в {took}")
    finally:
        _MONITOR.reset(token)


async def _run_once(check) -> CheckOutcome:
    runner = _RUNNERS.get(check.type)
    if runner is None:
        return CheckOutcome("down", message=f"неизвестный тип: {check.type}")
    try:
        return await runner(check)
    except Exception as exc:  # noqa: BLE001 — не роняем планировщик
        return CheckOutcome("down", message=humanize_error(str(exc) or type(exc).__name__))


async def probe_via_proxy(check, proxy_url: str) -> CheckOutcome:
    """Http-проверка сайта через локацию. Пустой proxy_url = напрямую (без прокси).
    Через прокси проверка СМЯГЧЕНА: даль + оверхед прокси делают её медленнее и
    флапнее, поэтому даём (а) больший таймаут, (б) повышенный порог «медленно» и
    (в) внутренние повторы перед «недоступен» — чтобы далёкий, но живой сайт (напр.
    бразильский через KZ-прокси) не мигал ложным down."""
    if not proxy_url:  # прямая проверка — без послаблений
        try:
            return await within_budget(_run_http(check), check.timeout_ms, 1, check=check)
        except Exception as exc:  # noqa: BLE001
            return CheckOutcome("down", message=humanize_error(str(exc) or type(exc).__name__))

    s = get_settings()
    degraded = check.degraded_ms + max(s.location_degraded_extra_ms, 0)
    timeout_ms = check.timeout_ms + max(s.location_timeout_extra_ms, 0)  # запас на даль/прокси
    attempts = 1 + max(s.location_retries, 0)
    delay = max(s.check_retry_delay_ms, 0) / 1000.0

    done: list[CheckOutcome] = []

    async def tries() -> CheckOutcome:
        outcome = CheckOutcome("down", message="проба не выполнилась")
        for i in range(attempts):
            try:
                outcome = await _run_http(
                    check, proxy=proxy_url, degraded_ms=degraded, timeout_ms=timeout_ms
                )
            except Exception as exc:  # noqa: BLE001
                outcome = CheckOutcome("down", message=humanize_error(str(exc) or type(exc).__name__))
            done.append(outcome)
            if outcome.status in ("up", "degraded"):
                return outcome  # живой (пусть и медленный) — не ретраим
            if i + 1 < attempts:
                await asyncio.sleep(delay)
        return outcome

    return await within_budget(tries(), timeout_ms, attempts, done, delay=delay, check=check)


# нейтральные лёгкие эндпоинты для проверки, что через прокси идёт трафик
# (отдают 204/маленькое тело); успех на любом = прокси работает
_PROXY_TEST_TARGETS = (
    "https://www.gstatic.com/generate_204",
    "https://cloudflare.com/cdn-cgi/trace",
    "https://www.google.com/generate_204",
)


async def test_proxy(proxy_url: str, timeout_s: float = 10.0) -> tuple[bool, str, int | None]:
    """Проверяет доступность прокси: делает запрос к нейтральному эндпоинту ЧЕРЕЗ
    него. Любой HTTP-ответ = прокси принимает и форвардит трафик (ok). Исключение
    на всех целях = прокси недоступен/битый. Пустой url = «напрямую» → ok."""
    if not proxy_url.strip():
        return True, "напрямую (без прокси)", None
    last = ""
    for target in _PROXY_TEST_TARGETS:
        t0 = time.perf_counter()
        try:
            async with httpx.AsyncClient(
                timeout=timeout_s, proxy=proxy_url.strip(),
                headers={"User-Agent": _USER_AGENT}, follow_redirects=True,
            ) as client:
                r = await client.get(target)
            lat = int((time.perf_counter() - t0) * 1000)
            return True, f"прокси работает · HTTP {r.status_code} · {lat} мс", lat
        except Exception as exc:  # noqa: BLE001 — пробуем следующую цель
            last = humanize_error(str(exc) or type(exc).__name__)
    return False, last or "прокси недоступен", None


_EXIT_TRACE = "https://cloudflare.com/cdn-cgi/trace"


async def proxy_exit(proxy_url: str, timeout_s: float = 6.0) -> tuple[str, str]:
    """Куда выходит в интернет прокси, а с пустым адресом - сама панель: (адрес, ISO-код
    страны). Cloudflare trace отдает и то и другое, страну без loc= берем из офлайн-таблицы по
    адресу. Это подсказка в окне локаций, а не проверка: не вышло - ('', '')."""
    from app import geoip

    try:
        async with httpx.AsyncClient(
            timeout=timeout_s, proxy=proxy_url.strip() or None, headers={"User-Agent": _USER_AGENT},
        ) as client:
            r = await client.get(_EXIT_TRACE)
        text = str(getattr(r, "text", "") or "")
    except Exception:  # noqa: BLE001 - выход не узнали, прокси при этом может работать
        return "", ""
    kv = dict(line.split("=", 1) for line in text.splitlines() if "=" in line)
    ip = kv.get("ip", "").strip()[:64]
    cc = kv.get("loc", "").strip().upper()
    if not re.fullmatch(r"[A-Z]{2}", cc) or cc in ("XX", "T1"):
        cc = geoip.country_of(ip)
    return ip, cc


async def run_check(check) -> CheckOutcome:
    """Исполняет монитор с повторами при неуспехе: до (1 + retries) попыток.
    Возвращает первый успех (up); если успеха не было — исход последней попытки.
    Так одиночный сетевой блип не приводит к ложному инциденту/алерту."""
    attempts = 1 + max(getattr(check, "retries", 0) or 0, 0)
    delay = max(get_settings().check_retry_delay_ms, 0) / 1000.0

    done: list[CheckOutcome] = []

    async def tries() -> CheckOutcome:
        outcome = await _run_once(check)
        done.append(outcome)
        for _ in range(1, attempts):
            if outcome.status == "up":
                return outcome
            await asyncio.sleep(delay)
            outcome = await _run_once(check)
            done.append(outcome)
        return outcome

    return await within_budget(tries(), getattr(check, "timeout_ms", None), attempts, done,
                               delay=delay, check=check)


def _short(s: str) -> str:
    return s[:500]


# Что панель ловит на практике и что это значит для человека. Ключ ищем в тексте
# исключения (без учёта регистра); первое совпадение выигрывает, поэтому более
# частные строки идут раньше общих.
#
# «[Errno -2] Name or service not known» инженеру ещё понятно, дежурному — нет,
# а в алерте это первое, что он читает. Техническую суть не выбрасываем: она
# остаётся в скобках, чтобы по сообщению можно было гуглить и сверять с логом.
_ERROR_HINTS: tuple[tuple[str, str], ...] = (
    # --- DNS
    ("dns lookup failed", "домен не находится в DNS"),
    ("name or service not known", "домен не находится в DNS"),
    ("nodename nor servname provided", "домен не находится в DNS"),
    ("temporary failure in name resolution", "DNS временно не отвечает"),
    ("no address associated with hostname", "у домена нет IP-адреса"),
    ("no such host", "домен не находится в DNS"),  # Go (агент)
    # --- соединение
    ("connection refused", "сервер отклонил соединение — порт закрыт"),
    ("all connection attempts failed", "не удалось подключиться ни по одному адресу"),
    ("network is unreachable", "сеть недоступна с этой точки проверки"),
    ("no route to host", "нет маршрута до сервера"),
    ("connection reset by peer", "сервер оборвал соединение"),
    ("server disconnected", "сервер разорвал соединение, не ответив"),
    ("connecttimeout", "сервер не ответил на попытку соединения"),
    ("readtimeout", "сервер принял запрос, но не прислал ответ вовремя"),
    ("writetimeout", "не удалось отправить запрос — сервер не принимал данные"),
    ("pooltimeout", "не дождались свободного соединения"),
    ("timeout", "истекло время ожидания"),
    # --- TLS
    ("certificate has expired", "TLS-сертификат истёк"),
    ("certificate verify failed", "TLS-сертификат не прошёл проверку"),
    ("self signed certificate", "TLS-сертификат самоподписанный"),
    ("hostname mismatch", "TLS-сертификат выписан на другое имя"),
    ("doesn't match", "TLS-сертификат выписан на другое имя"),
    ("sslv3", "ошибка TLS-рукопожатия"),
    ("wrong version number", "на порту не TLS — возможно, обычный HTTP"),
    ("http response to https client", "на порту не TLS — возможно, обычный HTTP"),  # Go
    ("ssl", "ошибка TLS"),
    ("tls:", "ошибка TLS"),  # Go: «remote error: tls: handshake failure»
    # --- протокол
    ("too many redirects", "слишком много перенаправлений"),
    ("stopped after", "слишком много перенаправлений"),  # Go: «stopped after 10 redirects»
    ("invalid url", "адрес записан неверно"),
    ("proxy", "точка проверки не смогла пройти через прокси"),
)


# Что означает код ответа — словами. Берём только то, что реально встречается у
# мониторинга сайтов; остальное покажем как есть («HTTP 418» без пересказа).
_HTTP_REASON: dict[int, str] = {
    400: "сервер не понял запрос",
    401: "нужна авторизация",
    402: "требуется оплата",
    403: "доступ запрещён",
    404: "страница не найдена",
    405: "метод запроса не разрешён",
    407: "прокси требует авторизации",
    408: "сервер не дождался запроса",
    409: "конфликт запроса",
    410: "страница удалена навсегда",
    413: "запрос слишком большой",
    418: "я чайник",
    421: "запрос пришёл не на тот сервер",
    422: "сервер не смог обработать данные",
    429: "слишком много запросов — нас ограничивают",
    431: "заголовки запроса слишком велики",
    451: "закрыто по требованию правообладателя или закона",
    500: "внутренняя ошибка сервера",
    501: "сервер не умеет такой запрос",
    502: "плохой ответ от бэкенда",
    503: "сервис недоступен — перегружен или на обслуживании",
    504: "бэкенд не ответил вовремя",
    505: "версия HTTP не поддерживается",
    507: "на сервере кончилось место",
    508: "сервер зациклился",
    # Cloudflare и подобные прокси: коды нестандартные, но встречаются постоянно
    520: "прокси получил непонятный ответ от сервера",
    521: "сервер за прокси не отвечает",
    522: "прокси не смог подключиться к серверу",
    523: "прокси не видит сервер",
    524: "сервер за прокси не ответил вовремя",
    525: "не удалось установить TLS между прокси и сервером",
    526: "у сервера за прокси недействительный сертификат",
    530: "ошибка на стороне прокси",
}


def http_status_text(code: int) -> str:
    """«403» → «доступ запрещён (HTTP 403)». Незнакомый код — просто «HTTP 418»."""
    reason = _HTTP_REASON.get(code)
    return f"{reason} (HTTP {code})" if reason else f"HTTP {code}"


def humanize_error(text: str) -> str:
    """«[Errno -2] Name or service not known» → «домен не находится в DNS (…)».

    Неизвестную ошибку не выдумываем — отдаём как есть: лучше непонятный текст,
    чем уверенное враньё о причине."""
    raw = (text or "").strip()
    low = raw.lower()
    for needle, human in _ERROR_HINTS:
        if needle in low:
            # скобка с оригиналом нужна для диагностики, но не должна распухать
            return _short(f"{human} ({raw[:120]})")
    return _short(raw)
