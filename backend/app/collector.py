"""Фоновый планировщик мониторов: гоняет «созревшие» проверки, пишет тайм-серии,
ведёт инциденты (up→down переходы) и шлёт пороговые алерты.

Тик каждые settings.scheduler_tick секунд. Прунит старые снимки по retention.
"""

import asyncio
import html
import ipaddress
import json
import logging
import math
import random
import re
import statistics
import time
from collections import Counter
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from functools import partial
from types import SimpleNamespace
from typing import NamedTuple
from urllib.parse import quote, urlparse
from weakref import WeakKeyDictionary

from sqlalchemy import and_, case, delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app import alerts, audit, backup, backup_growth, checks as checks_exec, custom_backups, docker_exposure, flaky, heartbeat, settings_store
from app import backup_command_result, backup_state, backup_verify
from app import bg_tasks, instance_lock
from app.dump_lifecycle import dump_paused, paused_dump_targets
from app import report_data, report_progress
from app import backup_transfer, bsrv_mirror
from app import home_mute, kube_coverage, os_support
from app import mute_watch
from app import request_watch
from app import impersonate as impersonate_mod
from app import panel_errors
from app import inside_probe
from app import probe_scope
from app import site_flap
from app import site_group
from app import job_logs, kube_cron
from app import retention as retention_mod
from app import db_health
from app import access_audit
from app.compose_cmd import KUBE_NAME, uninspected
from app import docker_risk
from app import gpu as gpu_mod
from app import windows_services
from app import llm_lat
from app import report_refused, unobserved
from app import qdrant_watch
from app import queue_watch
from app import workers as workers_mod
from app import cron_watch
from app import log_errors
from app import fpm_pools
from app import vpn_flow
from app import gre as gre_mod
from app import gitlab as gitlab_mod
from app import web_upstream
from app import listen_watch
from app import podnames
from app import mem_trend
from app import mem_limit
from app import fs_readonly
from app import mem_starve
from app import oom as oom_mod
from app import fixed as fixed_mod
from app import restarts as srv_restarts
from app import ssh_audit
from app import known as known_mod
from app import alert_category, alert_mode
from app import onboard as onboard_mod
from app import liveness
from app import disk_wear
from app import disk_mute
from app import drive_mute
from app import kube_expiry as kube_expiry_mod
from app import expiry_snooze
from app import check_dispatch
from app import fill_alert
from app import software as software_mod
from app import tamper as tamper_mod
from app import webfiles as webfiles_mod
from app import parents as parents_mod
from app import net_guard
from app import behind, boot_warmup, helper_watch
from app import going_down
from app import maint
from app import tg_bot
from app import web_certs
from app import web_config
from app import cf_realip
from app import autoban as autoban_mod
from app import changes as srv_changes
from app import timeline as timeline_mod
from app import open_ports
from app import vulns as vulns_mod
from app import netlinks
from app import traffic as traffic_mod
from app import usage as usage_mod
from app import disk_forecast as dfc
from app import flux_notice, forecast_notice
from app import tg_buttons
from app import uncollected
from app import tg_fmt
from app import srv_short
from app.setup_scripts import current_setup_versions, gaps
from app.config import Settings, get_settings
from app.models import (
    AgentPathProbe,
    AutobanBan,
    AuditLog,
    MaintenanceWindow,
    AgentProbe,
    Check,
    CheckIncident,
    CheckIpSample,
    CheckSample,
    BackupCommand,
    DockerCommand,
    DomainProbe,
    KubeCommand,
    Location,
    LocationResult,
    LocationSample,
    OomEvent,
    AlertEvent,
    AppSetting,
    LinkSample,
    ProbeRequest,
    RequestStat,
    Server,
    ServerEvent,
    ServerMetric,
    ServerTraffic,
    ServerUsage,
    WebErrorSample,
)

log = logging.getLogger("kervax.collector")


_REC_RETRY_MAX = timedelta(days=1)
_RECOVERY_KINDS = ("recovery", "recstable")
_site_alert_locks: WeakKeyDictionary[async_sessionmaker, asyncio.Lock] = WeakKeyDictionary()
_server_alert_locks: WeakKeyDictionary[async_sessionmaker, asyncio.Lock] = WeakKeyDictionary()
# Прошлый тик серверных алертов и разрывы перед последними тиками: (время, секунды)
_server_ticks: WeakKeyDictionary[async_sessionmaker, tuple[datetime, tuple[float, ...]]] = WeakKeyDictionary()
_TICK_GAP_CAP = 10 * 60
_TICK_GAP_N = 10


def _report_gap(session_factory, now: datetime) -> float:
    """Какой разрыв между наблюдениями отчета еще непрерывен (report_progress.step max_gap). На
    медленной панели тик дольше report_progress.MAX_SAME_SECONDS, и каждый тик был новой эпохой:
    выдержки отбоя (_cool, _calm, _hold, web_5xx_since) стирались каждый тик, CPU, RAM и 5xx не
    закрывались никогда. Мерка - самый длинный из последних _TICK_GAP_N разрывов плюс минута, от
    MAX_SAME_SECONDS до _TICK_GAP_CAP: неровный шаг (150 и 270 с) - не разрыв, а зависший на час
    планировщик (или первый тик процесса) - по-прежнему разрыв, а не наблюдение"""
    last = _server_ticks.get(session_factory)
    gaps = last[1] if last else ()
    gap = (now - last[0]).total_seconds() if last else None
    if last is None:
        _server_ticks[session_factory] = (now, ())
    elif gap is not None and gap > 0:
        _server_ticks[session_factory] = (now, (*gaps, gap)[-_TICK_GAP_N:])
    if not gaps:
        return report_progress.MAX_SAME_SECONDS
    return max(report_progress.MAX_SAME_SECONDS, min(max(gaps) + 60, _TICK_GAP_CAP))


class Pending(NamedTuple):
    """Элемент очереди сайтовых алертов.

    Именно NamedTuple, а не голый кортеж: раньше длина была частью контракта, и
    добавление поля разом ломало каждое место распаковки. Новое поле с дефолтом
    в конце безопасно — старые семиэлементные вызовы продолжают работать."""

    kind: str
    name: str
    status: str
    msg: str
    inc_id: int | None
    check_id: int | None
    # None (инцидент) либо (атрибут, значение) или список таких пар — что выставить на
    # мониторе при успехе. Для отбоя — ожидаемое состояние в БД перед очисткой.
    flag: tuple[str, object] | list[tuple[str, object]] | None
    icon: str = ""  # готовая ведущая иконка (сроки: 🔥 истекло / ⚠️ предупреждение)


def _aware(dt: datetime) -> datetime:
    """SQLite отдаёт naive datetime; трактуем как UTC для сравнения с now."""
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _parse_iso(v: object) -> datetime | None:
    """ISO-строка → aware datetime (или None). Для точечных снузов алертов."""
    if not isinstance(v, str):
        return None
    try:
        return _aware(datetime.fromisoformat(v))
    except ValueError:
        return None


# Момент старта процесса. Пока панель лежала (деплой, рестарт контейнера), агенты
# получали 502 и last_seen не обновлялся — после подъёма ВСЕ ноды выглядят молчащими.
# Слать за это «недоступен» нельзя: сервера-то работали, лежала панель.
# После заморозки процесса или машины (часы прыгнули вперед, тиков не было) метка
# сдвигается на момент пробуждения: см. note_pause.
_PANEL_STARTED = datetime.now(timezone.utc)
# сколько после старта не судить об оффлайне: агент шлёт раз в ~15с, берём с запасом
_START_GRACE_SECONDS = 180
# Как часто процесс сверяет часы и какой провал между сверками считать паузой: обычная
# задержка цикла событий - секунды, а минута без единого пробуждения - это заморозка
# (машину ставили на паузу, процесс висел), и агентов в это время никто не слушал.
_PAUSE_POLL_SECONDS = 10.0
_PAUSE_GAP_SECONDS = 60.0


def panel_just_started(now: datetime) -> bool:
    return (now - _PANEL_STARTED).total_seconds() < _START_GRACE_SECONDS


def panel_started_at() -> datetime:
    """С какого момента панель слушает агентов (старт процесса или пробуждение после паузы)."""
    return _PANEL_STARTED


def note_pause(now: datetime, gap: float) -> None:
    """Процесс проспал gap секунд: льготу считаем заново с момента пробуждения."""
    global _PANEL_STARTED
    if now > _PANEL_STARTED:
        _PANEL_STARTED = now
    log.warning("панель не работала %d с: оффлайн и молчание агентов не судим %d с",
                int(gap), _START_GRACE_SECONDS)


async def pause_watch() -> None:
    """Сверяет часы раз в _PAUSE_POLL_SECONDS; провал больше _PAUSE_GAP_SECONDS - пауза."""
    prev = time.time()
    while True:
        await asyncio.sleep(_PAUSE_POLL_SECONDS)
        cur = time.time()
        if cur - prev > _PAUSE_POLL_SECONDS + _PAUSE_GAP_SECONDS:
            note_pause(datetime.now(timezone.utc), cur - prev)
        prev = cur


def awaiting_after_pause(s: Server, now: datetime) -> bool:
    """Сервер молчит только потому, что панель лежала: льгота идет, после подъема панели он
    еще не отчитался, а до паузы недоступным не был (алерт "недоступен" по нему не висел).
    Такой сервер не показываем оффлайном: его отчет просто еще в пути. Не пришел за льготу -
    дальше обычный оффлайн с алертом."""
    if s.last_seen is None or not panel_just_started(now):
        return False
    if int((s.alert_state or {}).get("offline", 0) or 0):
        return False
    return _aware(s.last_seen) < _PANEL_STARTED


def seen_online(s: Server, now: datetime) -> bool:
    """Сервер на связи: агент присылал метрики не позже offline-порога назад."""
    return s.last_seen is not None and (now - _aware(s.last_seen)).total_seconds() <= max(
        s.offline_after_seconds, 30
    )


def effective_locations(check: Check, enabled: list[Location]) -> list[Location]:
    """Локации, из которых проверять этот монитор: None = все включённые (дефолт),
    [] = ни одной, [id,…] = выбранное подмножество (в порядке enabled)."""
    ids = check.location_ids
    if ids is None:
        return list(enabled)
    idset = set(ids)
    return [loc for loc in enabled if loc.id in idset]


# Сколько мониторов должно проверяться через локацию, чтобы "недоступны все" значило "сломан
# прокси": при одном-двух сайтах это с той же вероятностью блокировка их обоих в той стране
_BROKEN_MIN_CHECKS = 3


def broken_location_ids(
    probing: list[Location], checks: list[Check], results: dict, min_fails: int = 1
) -> set[int]:
    """Локации, у которых, похоже, сломан сам прокси: через нее проверяется не меньше трех
    мониторов, все они отсюда недоступны (каждый - не меньше min_fails раз подряд), а с самой
    панели хоть один отвечает. Тогда "недоступен из ..." по каждому сайту - шум, а не беда сайтов."""
    out: set[int] = set()
    for loc in probing:
        if not loc.url:
            continue
        got = [
            (c, r)
            for c in checks
            if c.enabled and c.check_locations and c.type == "http"
            and loc in effective_locations(c, probing)
            and (r := results.get((c.id, loc.id))) is not None
        ]
        if (
            len(got) >= _BROKEN_MIN_CHECKS
            and all(r.status == "down" and (r.consecutive_fails or 0) >= min_fails for _c, r in got)
            and any(c.last_status in ("up", "degraded") for c, _r in got)
        ):
            out.add(loc.id)
    return out


async def _gather_capped(coros, limit: int, jitter_s: float):
    """asyncio.gather с потолком одновременности и лёгким джиттером старта — чтобы
    исходящие проверки не летели все разом (снижает пик трафика/нагрузки). Порядок
    результатов сохраняется; исключения возвращаются как значения (не роняют пачку).
    limit<=0 и jitter<=0 → обычный gather."""
    if limit <= 0 and jitter_s <= 0:
        return await asyncio.gather(*coros, return_exceptions=True)
    sem = asyncio.Semaphore(limit) if limit > 0 else None

    async def run(coro):
        if jitter_s > 0:  # разброс старта — до захвата слота, чтобы не занимать его сном
            await asyncio.sleep(random.uniform(0, jitter_s))
        if sem is not None:
            async with sem:
                return await coro
        return await coro

    # return_exceptions=True: сбой одной проверки не роняет пачку (как раньше)
    return await asyncio.gather(*[run(c) for c in coros], return_exceptions=True)


# Допуск "пора": тик просыпается к сроку ближайшего монитора (_next_tick_in), а время проверки -
# начало прошлой пачки; без допуска доли секунды отправляли монитор на целый тик позже
_DUE_SLACK_S = 1.0


def _is_due(check: Check, now: datetime) -> bool:
    if check.last_checked_at is None:
        return True
    return (now - _aware(check.last_checked_at)).total_seconds() >= max(check.interval_seconds, 5) - _DUE_SLACK_S


def _needs_expiry(check: Check, now: datetime, settings: Settings) -> bool:
    """Пора ли обновить «медленные» сроки (TLS/домен) http-монитора."""
    if check.type != "http" or not (check.check_ssl or check.check_domain):
        return False
    if check.expiry_checked_at is None:
        return True
    return (now - check.expiry_checked_at).total_seconds() >= max(
        settings.expiry_refresh_hours * 3600, 60
    )


_SCHEME_RE = re.compile(r"^[a-z][a-z0-9+.\-]*://", re.I)


def _display_host(target: str, ctype: str, port: int) -> str:
    """Короткий адрес монитора для заголовка алерта: http → host[/path] БЕЗ схемы,
    БЕЗ query-строки (там бывают токены/пароли — их нельзя светить в алерте!) и без
    user:pass@; tcp_port → host:port; cert → host."""
    t = (target or "").strip()
    if ctype == "http":
        parsed = urlparse(t if _SCHEME_RE.match(t) else "//" + t)
        host = parsed.hostname or _SCHEME_RE.sub("", t).split("/")[0].split("?")[0]
        if parsed.port:
            host = f"{host}:{parsed.port}"
        return (host + parsed.path).rstrip("/")  # query отброшен
    if ctype == "tcp_port":
        return f"{t}:{port}" if port else t
    return t


_ALERT_ICON = {
    "recovery": "✅", "recstable": "✅", "locrec": "✅", "ssl": "🔐", "domain": "🌐", "locpart": "🌍",
    "flaky": "🟠", "flakyrec": "✅", "tamper": "🚨", "tamperrec": "✅",
}


def _expiry_icon(kind: str, days: int) -> str:
    """Ведущая иконка срока: 🔥 — уже истекло (авария), ⚠️ — пока предупреждение.

    Замок и глобус говорят, ЧТО истекает, но не насколько всё плохо: «остались
    сутки» и «просрочено» выглядели в ленте одинаково. Ноль дней — ещё
    предупреждение: до самой даты может оставаться почти сутки (см. _expiry_text)."""
    return ("🔥" if days < 0 else "⚠️") + _ALERT_ICON.get(kind, "")


# Куда ведёт ссылка алерта (deep-link ?server=id&sec=…). Целимся в КОНКРЕТНУЮ метрику,
# а не в раздел: фронт сперва ищет карточку mcard-<sec> и только потом раздел msec-<sec>.
# Раньше ссылка на переполненный диск открывала раздел «Диск» с его начала — а там
# графики ввода-вывода, тогда как заполнение лежит в самом низу.
# offline/reboot — без цели (верх страницы): там смотреть нечего.
_SRV_SECTION = {
    "cpu": "cpu", "throttle": "throttle", "cpu_cap": "freq", "temp": "temp",
    "mem": "mem", "oom": "oom",
    "conntrack": "conntrack", "disk": "diskfill", "disktemp": "disktemp",
    "kube_expiry": "kube", "flux_down": "kube", "flux_stale": "kube", "kube_pod": "kube", "web_5xx": "web",
    "windows_service": "units",
    "clock": "clock", "disk_health": "diskhealth", "inode": "diskfill", "fs_readonly": "diskfill", "disk_forecast": "diskfill", "units": "units",
    "unit_loop": "unitloop",
    "cpu_spin": "cpueat",
    "exposed": "exposure", "port_new": "exposure", "cf_realip": "exposure", "pressure": "pressure",
    "net_health": "nethealth",
    "link": "links", "traffic": "traffic", "vpn_torrent": "vpnflow", "vpn_heavy": "vpnflow", "gre_down": "gre",
    "access_change": "changes", "mem_leak": "memleak", "mem_limit": "memlimit", "ssh_risk": "ssh", "access_risk": "access",
    "listen_gone": "exposure", "disk_slow": "disklat", "backup_transfer": "diskio",
    "gpu": "gpu", "gpu_heat": "gpu", "autoban": "web",
}



# Раздел панели, к которому относится алерт — по нему персональная рассылка
# понимает, кого он касается (у учётки может не быть, скажем, «Бэкапов»).
# Вкладка карточки кластера в разделе "Кубер", куда ведет ссылка алерта.
# раздел карточки Docker-ноды по алерту: контейнеры или ключи от хоста
_DOCKER_SEC = {"docker_loop": "containers", "docker_down": "containers", "docker_restarts": "containers",
               "docker_sock": "host", "docker_risk": "host"}
# раздел окна бэкапа ноды по алерту
_BACKUP_SEC = {"backup_failed": "runs", "backup_stale": "runs", "backup_growth": "runs", "backup_dump": "coverage",
               "backup_dump_space": "coverage", "backup_cron": "coverage", "backup_restore": "restore",
               "backup_custom": "own"}
# раздел окна сервера бэкапов по алерту и по проблеме
_BSRV_SEC = {"backup_repo": "repos", "backup_lock": "repos", "backup_unmonitored": "repos", "backup_check": "repos",
             "backup_prune": "cleanup", "backup_rotation": "cleanup", "backup_mirror": "mirror"}
# раздел карточки сервисов ноды по алерту и по проблеме
_SVC_SEC = {"queue": "queues", "queue_stuck": "queues", "queue_failed": "queues", "workers": "workers", "cron_stuck": "cron", "log_errors": "logs", "fpm": "fpm", "gitlab": "gitlab", "db_conn": "db", "db_health": "db", "web_config": "web", "web_cert": "certs", "webfiles": "files",
            "llm": "llm", "qdrant": "db"}
_KUBE_TAB = {"kube_expiry": "expiry", "flux_down": "flux", "flux_stale": "flux", "kube_pod": "pods",
             "kube_cron": "cron", "kube_node": "nodes", "kube_job": "cron", "kube_restarts": "restarts"}

_ALERT_SECTION = {
    "docker_loop": "docker",
    "docker_down": "docker",
    "docker_sock": "docker",
    "docker_risk": "docker",
    "queue": "services",
    "queue_stuck": "services",
    "queue_failed": "services",
    "workers": "services",
    "cron_stuck": "services",
    "log_errors": "services",
    "fpm": "services",
    "gitlab": "services",
    "backup_repo": "backups",
    "backup_rotation": "backups",
    "backup_lock": "backups",
    "backup_unmonitored": "backups",
    "backup_check": "backups",
    "backup_prune": "backups",
    "backup_mirror": "backups",
    "kube_pod": "kuber",
    "kube_cron": "kuber",
    "kube_node": "kuber",
    "kube_job": "kuber",
    "backup_restore": "backups",
    "docker_restarts": "docker",
    "kube_restarts": "kuber",
    "db_health": "services",
    "web_config": "services", "webfiles": "services",
    "web_cert": "services",
    "llm": "services",
    "qdrant": "services",
}


def _server_alert_text(
    kind: str, name: str, detail: str, link_url: str = "",
    recovery: bool = False, icon: str = "", group: str = "", ref: str = "",
    level: int = 1, short: tuple[str, list[str]] | None = None,
) -> alerts.Msg:
    """Серверный алерт в коротком формате (app/tg_fmt.py): эмодзи уровня и темы, имя сервера
    ссылкой в нужный раздел панели, что случилось и одна-две строки конкретики (short; без
    него - разбор detail). detail - полный текст, он идет в историю. Весь динамический
    контент экранируется.

    group — группа сервера: нужна персональной доставке, чтобы не слать алерт про
    чужую инфраструктуру тому, кто её и в панели не видит."""
    linked = tg_fmt.link(name, link_url)
    section = _ALERT_SECTION.get(kind, "servers")
    if recovery:
        # отбой - одна строка: "✅ сервер: что снова в норме"
        return alerts.Msg(tg_fmt.recovery(linked, detail), section, group, kind=kind, target=name,
                          recovery=True, ref=ref)
    icon = icon or srv_short.icon(kind, level)
    # полный текст - в историю алертов и для разбора "что шумит" (app/alert_what.py), в чат -
    # короткий (app/tg_fmt.py)
    full = f"{icon} {linked}" + (f" — {html.escape(detail)}" if detail else "")
    what, facts = short if short is not None else tg_fmt.split_detail(detail)
    return alerts.Msg(
        tg_fmt.render(icon, linked, what, facts), section, group, kind=kind, target=name, ref=ref,
        full=full, line=tg_fmt.one_line(icon, linked, what, facts),
    )


def _site_url(target: str, ctype: str) -> str:
    """URL для ссылки «открыть сам сайт» из алерта: scheme://host/path БЕЗ query
    (там бывают токены/пароли — не тащим их в ссылку) и без user:pass@. Только для
    http-мониторов; для tcp/cert — пусто (нечего открывать в браузере)."""
    if ctype != "http":
        return ""
    t = (target or "").strip()
    parsed = urlparse(t if _SCHEME_RE.match(t) else "https://" + t)
    host = parsed.hostname or ""
    if not host:
        return ""
    if parsed.port:
        host = f"{host}:{parsed.port}"
    return f"{parsed.scheme or 'https'}://{host}{parsed.path}"


_MENTION_RE = re.compile(r"@[A-Za-z0-9_]+")


def _alert_text(
    kind: str, name: str, status: str, msg: str,
    host: str = "", link_url: str = "", site_url: str = "", icon: str = "",
) -> str:
    """Дефолтный формат сайтового алерта — коротко и по делу: «<иконка> <адрес> —
    <текст> · монитор». Две ссылки: адрес → открыть сам сайт (site_url без query,
    токены не светятся), «монитор» → открыть монитор в панели (link_url). Имя монитора
    как таковое НЕ показываем (не нужно), но @упоминания из него добавляем в конец —
    чтобы Telegram тегал людей. Весь динамический контент экранируется."""
    icon = icon or _ALERT_ICON.get(kind) or ("🔴" if status == "down" else "🟡")
    h = html.escape(host)
    m = html.escape(msg)
    detail = html.escape("снова доступен из всех локаций") if kind == "locrec" else m

    def a(href: str, inner_html: str) -> str:
        return f'<a href="{html.escape(href, quote=True)}">{inner_html}</a>' if href else inner_html

    addr = a(site_url, h) if h else ""  # адрес — ссылка на сам сайт
    lead = f"{icon} {addr}" if addr else icon
    tail = f" · {a(link_url, 'монитор')}" if link_url else ""  # ссылка на монитор в панели
    # @упоминания из имени монитора — для тегов в Telegram (само имя не показываем)
    ments = " ".join(_MENTION_RE.findall(name or ""))
    ment = f" · {html.escape(ments)}" if ments else ""

    if kind == "locpart":  # msg — многострочный список локаций (уже с 🟢/🔴)
        return f"{lead}{tail}{ment}\n{m}"
    return lead + (f" — {detail}" if detail else "") + tail + ment


# «уже истекло» — виртуальный порог теснее любого настроенного. Без него самый
# последний сигнал приходился на «остался 1 день», а факт истечения проходил молча:
# следующий bucket не становился теснее, и напоминание не отправлялось.
_EXPIRED_BUCKET = -1


def _expiry_bucket(days: int, thresholds: list[int], alerted: int | None) -> int | None:
    """Порог для НОВОГО напоминания или None. Алертим при входе в очередной (более
    тесный) порог — по одному на порог. thresholds — дни, напр. [14,7,1]."""
    crossed = [thr for thr in thresholds if days <= thr]
    if days < 0:
        crossed.append(_EXPIRED_BUCKET)
    if not crossed:
        return None
    bucket = min(crossed)  # самый тесный достигнутый порог
    return bucket if alerted is None or bucket < alerted else None


def _expiry_text(what: str, days: int, expired: str) -> str:
    """Текст напоминания. Ноль дней — это «истекает сегодня»: до самой даты может
    оставаться почти сутки, называть такое «истёк» — враньё и лишняя паника."""
    if days > 0:
        return f"{what} истекает через {days} дн."
    if days == 0:
        return f"{what} истекает сегодня"
    return expired


class DomainAlerts:
    """Срок регистрации - один на домен, а мониторов на его поддоменах бывает десяток: на одном
    домене их 10, и напоминание пришло бы десять раз. Шлем одно на домен и порог, остальным
    мониторам порог отмечаем молча. Состояние - из всех мониторов на начало прохода."""

    def __init__(self, rows) -> None:
        # домен -> {id монитора: [alerted_days, domain_days]}
        self.by: dict[str, dict[int, list]] = {}
        for cid, target, name, alerted, days in rows:
            self.by.setdefault(checks_exec._registrable_domain(target or name or ""), {})[cid] = [alerted, days]

    def count(self, dom: str) -> int:
        return len(self.by.get(dom) or {})

    def keep(self, check) -> tuple[str, dict | None]:
        """Снимок домена монитора: его запись откатится, если результат не сохранился (restore)."""
        dom = checks_exec._registrable_domain(check.target or check.name or "")
        return dom, {c: list(v) for c, v in self.by[dom].items()} if dom in self.by else None

    def restore(self, kept: tuple[str, dict | None]) -> None:
        dom, was = kept
        if was is None:
            self.by.pop(dom, None)
        else:
            self.by[dom] = was

    def should_alert(self, dom: str, cid: int, bucket: int) -> bool:
        """Порог по домену еще не отмечен ни у одного другого монитора."""
        others = [a for c, (a, _) in (self.by.get(dom) or {}).items() if c != cid and a is not None]
        self.by.setdefault(dom, {}).setdefault(cid, [None, None])[0] = bucket
        return not any(a <= bucket for a in others)

    def first_renewed(self, dom: str, cid: int, days: int, limit: int) -> bool:
        """Продление еще не объявлено: ни у одного другого монитора домена эскалация не сброшена
        со свежим сроком за порогами."""
        others = [(a, d) for c, (a, d) in (self.by.get(dom) or {}).items() if c != cid]
        self.by.setdefault(dom, {})[cid] = [None, days]
        return not any(a is None and d is not None and d > limit for a, d in others)


def _apply_expiry(row: Check, info, now: datetime, pending: list, doms: DomainAlerts | None = None) -> None:
    """Сохраняет сроки TLS/домена и ставит эскалационные напоминания (по одному
    на каждый порог из ssl_warn_days/domain_warn_days). Невалидный/истёкший TLS
    на https уже даёт down основной проверки — здесь только про сроки. Срок домена -
    одним сообщением на домен (doms)."""
    row.expiry_checked_at = now
    # издателя пишет сервер сайта, ответ whois - регистратор: NUL базу не роняет
    ssl_message, domain_message = (report_data.nul_free(x)[:256] for x in (info.ssl_message, info.domain_message))
    # проба вернула дни → сохраняем; вернула None (таймаут/сбой) → НЕ затираем ранее
    # полученную валидную дату транзиентной ошибкой (иначе «домен: ConnectTimeout»).
    if info.ssl_days is not None:
        row.ssl_days = info.ssl_days
        row.ssl_message = ssl_message
    elif row.ssl_days is None:
        row.ssl_message = ssl_message
    if info.domain_days is not None:
        row.domain_days = info.domain_days
        row.domain_message = domain_message
    elif row.domain_days is None:
        row.domain_message = domain_message
    # Отложенные сроки (app/expiry_snooze.py): продлили - отложка снята, дальше обычные пороги.
    # Пока отложено, напоминание не уходит и порог не отмечается: на пороге отложки оно придет
    expiry_snooze.sync(row)

    if row.check_ssl and info.ssl_days is not None:
        thr = expiry_snooze.thresholds(row, "ssl", row.ssl_warn_days or [])
        quiet = expiry_snooze.hidden(row, "ssl")
        if thr and info.ssl_days > max(thr):
            # Перевыпустили → сбрасываем эскалацию И сообщаем об этом. Раньше тут
            # была тишина: человек продлевал по нашему же алерту и не понимал,
            # увидела ли это панель. Закрытие темы стоит одного сообщения.
            if row.ssl_alerted_days is not None and not quiet:
                pending.append((
                    "ssl", row.name, "",
                    f"SSL-сертификат перевыпущен, до истечения {info.ssl_days} дн.",
                    None, row.id, None, "✅",
                ))
            row.ssl_alerted_days = None
        bucket = _expiry_bucket(info.ssl_days, thr, row.ssl_alerted_days)
        if bucket is not None and not quiet:
            txt = _expiry_text("SSL-сертификат", info.ssl_days, "SSL-сертификат истёк")
            pending.append(
                ("ssl", row.name, "", txt, None, row.id, ("ssl_alerted_days", bucket),
                 _expiry_icon("ssl", info.ssl_days))
            )

    if row.check_domain and info.domain_days is not None:
        thr = expiry_snooze.thresholds(row, "domain", row.domain_warn_days or [])
        quiet = expiry_snooze.hidden(row, "domain")
        dom = checks_exec._registrable_domain(row.target or row.name or "")
        n = doms.count(dom) if doms else 1
        more = f" (мониторов на нем: {n})" if n > 1 else ""
        if thr and info.domain_days > max(thr):
            if row.domain_alerted_days is not None and not quiet and (
                    doms is None or doms.first_renewed(dom, row.id, info.domain_days, max(thr))):
                pending.append((
                    "domain", row.name, "",
                    f"регистрация домена {dom} продлена, до истечения {info.domain_days} дн.",
                    None, row.id, None, "✅",
                ))
            elif doms is not None:
                doms.first_renewed(dom, row.id, info.domain_days, max(thr))
            row.domain_alerted_days = None
        bucket = _expiry_bucket(info.domain_days, thr, row.domain_alerted_days)
        if bucket is not None and not quiet:
            if doms is None or doms.should_alert(dom, row.id, bucket):
                txt = _expiry_text(
                    f"регистрация домена {dom}", info.domain_days, f"регистрация домена {dom} истекла"
                ) + more
                pending.append(
                    ("domain", row.name, "", txt, None, row.id, ("domain_alerted_days", bucket),
                     _expiry_icon("domain", info.domain_days))
                )
            else:
                row.domain_alerted_days = bucket  # о домене уже сказано по другому монитору


def _probe_node(cands: list[int], current: int | None, group_of: dict[int, str]) -> int | None:
    """Нода для монитора среди серверов, у которых домен в web_services (по имени сервера).

    Список сайтов присылает сам агент, и взломанная нода могла вписать себе чужой домен:
    раньше брался первый по имени сервер, и монитор (с его заголовками и паролем) уезжал к ней,
    а она слала "up" за чужой сайт. Теперь привязка держится, пока прежняя нода домен
    обслуживает, а из нескольких новых выбираем, только если все они в одной группе
    серверов (балансируемые узлы одного хозяина). Иначе - никого: монитор скажет, что
    проверять некому, и человек разберется."""
    if not cands:
        return None
    if current in cands:
        return current
    if len({group_of.get(i, "") for i in cands}) == 1:
        return cands[0]
    return None


async def rebind_local_probes(session_factory) -> int:
    """Привязывает мониторы с галочкой «локально» к ноде, обслуживающей их домен.

    Человек ставит галочку, а не выбирает сервер: панель и так знает, чьи веб-серверы
    держат этот домен (агенты присылают их в web_services). Пересчитываем каждый цикл,
    потому что сайт переезжает с ноды на ноду, а галочка остаётся — при жёсткой
    привязке монитор молча ушёл бы проверяться туда, где сайта уже нет.

    Остановка контейнера убирает домен из отчета, но прежний сервер остается местом
    проверки. Привязку меняем при подтвержденном переезде или отзыве доступа."""
    async with session_factory() as session:
        checks = list(
            await session.scalars(
                select(Check).where(Check.enabled.is_(True), Check.probe_local.is_(True))
                .order_by(Check.id).with_for_update()
            )
        )
        if not checks:
            return 0
        servers = sorted(await session.scalars(select(Server).where(Server.enabled.is_(True))), key=lambda x: x.name)
        servers_by_id = {srv.id: srv for srv in servers}
        previous = {cid: (sid, ts) for cid, sid, ts in (await session.execute(
            select(AgentProbe.check_id, AgentProbe.server_id, AgentProbe.ts)
            .where(AgentProbe.check_id.in_([c.id for c in checks]))
        )).all()}
        edited = dict((await session.execute(
            select(AuditLog.target, func.max(AuditLog.ts))
            .where(AuditLog.action == "check_update", AuditLog.target.in_([c.name for c in checks]))
            .group_by(AuditLog.target)
        )).all())
        group_of = {srv.id: srv.group_name or "" for srv in servers}
        claims: dict[str, list[int]] = {}
        for srv in servers:
            with report_data.apart(srv, "привязка локальных проверок"):
                for _web, raw in probe_scope.report_sites(srv.last_report):
                    host = probe_scope.target_host(raw)
                    if host and srv.id not in claims.setdefault(host, []):
                        claims[host].append(srv.id)
        changed = 0
        now = datetime.now(timezone.utc)
        for c in checks:
            candidates = claims.get(probe_scope.target_host(c.target), [])
            if probe_scope.requires_trusted_server(c):
                trusted = probe_scope.trusted_server(c)
                candidates = [trusted] if trusted in candidates and probe_scope.server_allowed(
                    c, servers_by_id[trusted]
                ) else []
            want = _probe_node(candidates, c.probe_server_id, group_of)
            if want is None:
                # Older releases kept results after retargeting. A later user edit makes
                # that cache unsuitable for reconstructing a missing binding.
                prior_id = c.probe_server_id
                old_probe = previous.get(c.id)
                if not prior_id and old_probe is not None:
                    touched = edited.get(c.name)
                    if touched is None or _aware(touched) <= _aware(old_probe[1]):
                        prior_id = old_probe[0]
                prior = servers_by_id.get(prior_id)
                if (prior is not None and probe_scope.server_allowed(c, prior)
                        and probe_scope.site_group_allowed(prior.token_site_groups, c)):
                    want = prior.id
            # Отметку ставим и при первом взгляде на монитор, и при смене ноды: в
            # обоих случаях результата от агента ещё нет, и это не падение сайта.
            if c.probe_server_id != want or c.probe_bound_at is None:
                c.probe_server_id = want
                c.probe_bound_at = now
                changed += 1
        if changed:
            await session.commit()
        return changed


# Сколько интервалов монитора ждать первый результат от агента, прежде чем считать
# его отсутствие падением. Задание агент забирает своим отчётом, результат присылает
# следующим — то есть до двух его циклов; берём три интервала и не меньше трёх минут.
_PROBE_WARMUP_INTERVALS = 3


def _probe_warming_up(c: Check, now: datetime) -> bool:
    """Локальный монитор только что привязан к ноде — данных ещё быть не может."""
    since = c.probe_bound_at or c.created_at
    if since is None:
        return False
    limit = max(c.interval_seconds * _PROBE_WARMUP_INTERVALS, 180)
    return (now - _aware(since)).total_seconds() < limit


def _paths_warming_up(c: Check, now: datetime) -> bool:
    """The same for the additional paths: they were just added or the monitor just bound."""
    stamps = [_aware(x) for x in (c.paths_changed_at, c.probe_bound_at, c.created_at) if x is not None]
    if not stamps:
        return False
    limit = max(c.interval_seconds * _PROBE_WARMUP_INTERVALS, 180)
    return (now - max(stamps)).total_seconds() < limit


def _sample_phases(ph: dict | None) -> dict:
    """Фазы запроса в колонки снимка (CheckSample.ph_*): из них график времени ответа."""
    if not isinstance(ph, dict):
        return {}
    return {f"ph_{k}": ph[k] for k in ("dns", "connect", "tls", "wait") if isinstance(ph.get(k), int)}


async def record_outcome(
    session: AsyncSession,
    row: Check,
    outcome: "checks_exec.CheckOutcome",
    now: datetime,
    pending: list,
    *,
    manual: bool = False,
) -> None:
    """Записывает результат проверки: снимок, статус монитора, инцидент, алерты.

    Одна дорожка и для планировщика, и для кнопки «Проверить сейчас». Раньше ручная
    проверка писала снимок и статус, а инциденты не трогала вовсе: монитор зеленел,
    а в карточке рядом висело «идёт сейчас», на главной — красное «Проблемы: 0» и
    «1 откр. инцидентов». Человек не мог понять, работает сайт или нет.

    manual=True отличается в одном: неудача не двигает счётчик «N неудачных подряд»
    и сама алерт не шлёт. Порог задуман как «сбой держится ~N интервалов», а три
    нажатия за пять секунд — это не три минуты простоя, и дежурный чат не должен
    узнавать о сайте от того, кто на него сейчас и так смотрит. Успех же закрывает
    инцидент по-настоящему — с отбоем, если о падении уже написали."""
    # Serialize with retirement before changing incident state. An in-flight result may
    # finish after the user disabled the monitor; retain that sample without reopening it.
    enabled = await session.scalar(select(Check.enabled).where(Check.id == row.id).with_for_update())
    for part in ("message", "answers", "path_results", "ip_results"):
        # ответ сайта с NUL PostgreSQL не примет, и запись результата упала бы
        setattr(outcome, part, report_data.nul_free(getattr(outcome, part)))
    msg = outcome.message[:512]
    session.add(
        CheckSample(
            check_id=row.id,
            status=outcome.status,
            latency_ms=outcome.latency_ms,
            value=outcome.value,
            message=msg,
            ts=now,
            **_sample_phases(outcome.phases),
        )
    )
    if not enabled:
        return
    new_status = outcome.status
    if new_status == "unknown":
        # No observation opens or resolves an incident. Keep any existing failure episode
        # until a real answer arrives, and do not bridge a failure streak across the gap.
        row.consecutive_fails = 0
        row.last_status = new_status
        row.last_message = msg
        row.last_latency_ms = None
        row.last_value = None
        row.last_checked_at = now
        row.last_path_results = outcome.path_results
        row.last_ip_results = outcome.ip_results
        row.last_phases = outcome.phases
        return
    if new_status == "up":
        row.consecutive_fails = 0
    elif not manual:
        row.consecutive_fails = (row.consecutive_fails or 0) + 1
    if new_status == "down" and not manual and row.consecutive_fails == 1:
        # первый сбой сайта из панели: спросить его сервер, открывается ли он изнутри. Порог
        # алерта обычно две неудачи, и к алерту ответ уже будет - строкой в том же сообщении
        inside_probe.later(session, row)

    # The monitor row remains locked through commit, including manual and scheduler writes.
    open_inc = await session.scalar(
        select(CheckIncident).where(
            CheckIncident.check_id == row.id,
            CheckIncident.ended_at.is_(None),
        )
    )
    # мигающий сайт (app/site_flap.py): о нем уже сказали, отбоя не было - не повторяемся.
    # Проверок не было дольше STABLE (монитор выключали, панель стояла) - эпизод забыт
    ep = site_flap.level(row.flap_state)
    if ep and row.last_checked_at is not None and now - _aware(row.last_checked_at) > site_flap.STABLE:
        row.flap_state, ep = None, None
    if new_status != "up":
        if open_inc is None:
            open_inc = CheckIncident(
                check_id=row.id, status=new_status,
                started_at=now, last_message=msg, notified=False,
            )
            session.add(open_inc)
            await session.flush()  # получить id
        else:
            open_inc.status = new_status
            open_inc.last_message = msg
        # деградация («медленно») шумнее — свой, обычно больший порог
        threshold = max(
            row.degraded_after_failures if new_status == "degraded"
            else row.alert_after_failures,
            1,
        )
        if not manual and not (open_inc.notified or getattr(open_inc, "notice_queued", False)) \
                and row.consecutive_fails >= threshold:
            if ep == "down":
                # снова упал, а отбоя мигавшему сайту еще не было: тот же эпизод, молчим
                open_inc.notice_queued = True
            elif ep == "flaky" and now - _aware(open_inc.started_at) < site_flap.WORSE:
                pass  # отвечал через раз, теперь лежит: пишем, если падение продержится
            else:
                pending.append(Pending("bad", row.name, new_status, msg, open_inc.id, row.id,
                                       ("flap_state", {**site_flap.opened("down", now),
                                                       "incident_id": open_inc.id}), ""))
    elif open_inc is not None:
        open_inc.ended_at = now
        if open_inc.notified or getattr(open_inc, "notice_queued", False):
            if row.flaky_since is not None or site_flap.flapping(await _flap_hist(session, row, now, new_status), now):
                # мигает: отбой, когда продержится (ниже, на следующих проверках)
                if ep != "down":
                    row.flap_state = site_flap.opened("down", now)
            else:
                # несём up-сообщение («HTTP 200 · N мс» / «порт открыт …») —
                # чтобы в восстановлении был виден код/латентность, а не пусто
                _queue_site_recovery(row, pending, "recovery", msg, now,
                                     (row.flap_state or {}).get("incident_id") or open_inc.id)
    elif ep == "down" and site_flap.stable(await _flap_hist(session, row, now, new_status), now):
        _queue_site_recovery(row, pending, "recstable", f"снова отвечает стабильно: {msg}", now)
        # "через раз" этого эпизода закрыт тем же отбоем
        row.flaky_since, row.flaky_notified = None, False
    if not manual:
        await _flaky_step(session, row, new_status, msg, now, pending)
    if row.known_issue and not manual:
        # известная проблема монитора: закрыть, когда он поднялся и держится, или по сроку
        new_k, what = known_mod.step_check(row.known_issue, new_status == "up" and row.flaky_since is None, now)
        if new_k != row.known_issue:
            row.known_issue = new_k
        if what in ("closed", "expired"):
            session.add(AuditLog(username="авто", action="known_" + what, target=row.name[:255], detail=""))
        if what == "remind" and new_k is not None:
            pending.append(Pending("known", row.name, new_status,
                                   known_mod.remind_text(msg or new_status, new_k, now), None, row.id,
                                   ("known_issue", new_k), "📌"))

    if row.type == "dns" and outcome.answers is not None:
        # последний ответ - для кнопки "принять"; первый удачный без ожидаемого - запоминаем
        row.dns_last = outcome.answers
        if outcome.status == "up" and outcome.answers and not row.dns_baseline and not (row.dns_expect or "").strip():
            row.dns_baseline = outcome.answers

    row.last_status = new_status
    row.last_message = msg
    row.last_latency_ms = outcome.latency_ms
    row.last_value = outcome.value
    row.last_checked_at = now
    # Монитор ТИПА «сертификат» сам и есть проверка срока: дни приходят в
    # value. Отдельный проход по срокам (probe_expiry) ходит только к
    # http-мониторам, поэтому ssl_days у cert оставался пустым — а на нём
    # держится всё остальное: чип срока в списке, блок «истекает» на
    # главной, группировка по домену. Данные были, показать их было нечем.
    if row.type == "cert" and outcome.value is not None:
        row.ssl_days = int(outcome.value)
        row.expiry_checked_at = now
    # разбивка по IP (режим «все адреса») — снимок для детали + точки в
    # тайм-серию по каждому адресу (для графика времени ответа по IP)
    # split by additional paths: the card shows which path failed (None: the monitor has no paths)
    row.last_path_results = outcome.path_results
    row.last_phases = outcome.phases
    if outcome.ip_results is not None:
        row.last_ip_results = outcome.ip_results
        for ipr in outcome.ip_results:
            session.add(CheckIpSample(
                check_id=row.id, ip=ipr["ip"], status=ipr["status"],
                latency_ms=ipr.get("latency_ms"), ts=now,
            ))


def _queue_site_recovery(row: Check, pending: list, kind: str, msg: str, now: datetime,
                         incident_id: int | None = None) -> None:
    # Инцидент закрывается в этой же транзакции. Отбой должен пережить падение
    # канала, паузу и перезапуск, даже если результат записал веб-воркер.
    incident_id = incident_id or (row.flap_state or {}).get("incident_id")
    recovery = {"kind": kind, "msg": msg}
    if incident_id is not None:
        recovery["incident_id"] = incident_id
    row.flap_state = {**site_flap.closed(now), "recovery": recovery}
    pending.append(Pending(kind, row.name, "up", msg, incident_id, row.id, ("flap_state", row.flap_state)))


async def _flap_hist(session: AsyncSession, row: Check, now: datetime, status: str) -> site_flap.Hist:
    """Проверки монитора за FLAP_WINDOW (и не меньше STABLE_N последних) вместе с нынешней:
    мигает ли сайт и пришел ли в норму. Нынешний снимок уже в сессии и попадает в выборку
    при автофлаше, поэтому берем строго раньше now и дописываем его сами."""
    lim = max(site_flap.STABLE_N, int(site_flap.FLAP_WINDOW.total_seconds() // max(row.interval_seconds, 1)) + 2)
    prev = (
        await session.execute(
            select(CheckSample.ts, CheckSample.status)
            .where(CheckSample.check_id == row.id, CheckSample.ts < now)
            .order_by(CheckSample.ts.desc())
            .limit(min(lim, 400))
        )
    ).all()
    return [(_aware(ts), st) for ts, st in reversed(prev)] + [(now, status)]


async def _flaky_step(
    session: AsyncSession, row: Check, new_status: str, msg: str, now: datetime, pending: list
) -> None:
    """Сайт отвечает через раз (flaky.py): сбои вперемешку с успешными проверками, которых
    алерт "N неудач подряд" не видит. Ручная проверка сюда не попадает, как и в счетчик подряд.

    Состояние (flaky_since) меняем сразу, а алерт и отбой ставим в очередь, пока они не уйдут:
    flaky_notified выставит _send_alerts только после доставки."""
    thr = max(row.alert_after_failures, 1)
    # нынешний снимок уже в сессии и может попасть в выборку при автофлаше
    cond = [CheckSample.check_id == row.id, CheckSample.ts < now]
    # сбои закрытого эпизода (app/site_flap.py) уже объявлены и отбиты: второй раз не считаем
    if (cut := site_flap.cutoff(row.flap_state)) is not None:
        cond.append(CheckSample.ts > cut)
    prev = (
        await session.execute(
            select(CheckSample.status, CheckSample.message)
            .where(*cond)
            .order_by(CheckSample.ts.desc())
            .limit(flaky.WINDOW + thr)
        )
    ).all()
    hist = [(st, m) for st, m in reversed(prev)] + [(new_status, msg)]
    missing = next((i for i in range(len(hist) - 1, -1, -1) if hist[i][0] == "unknown"), None)
    if missing is not None:
        hist = hist[missing + 1:]
        if row.flaky_notified and len(hist) < flaky.WINDOW:
            return  # An observation gap cannot confirm recovery of an announced episode.
    statuses = [st for st, _ in hist]
    was = row.flaky_since is not None
    now_flaky = flaky.is_flaky(statuses, thr, was)
    if now_flaky and not was:
        row.flaky_since = now
    elif was and not now_flaky:
        row.flaky_since = None
    ep = site_flap.level(row.flap_state)
    if now_flaky and not row.flaky_notified and ep is not None:
        # о сайте уже сказали (лежит или через раз), отбоя не было: это тот же эпизод
        row.flaky_notified = True
    elif not now_flaky and row.flaky_notified and ep == "down":
        row.flaky_notified = False  # отбой придет один, когда сайт продержится (site_flap.stable)
    elif now_flaky and not row.flaky_notified:
        fails, _ = flaky.short_failures(statuses, thr)
        last_err = next((m for st, m in reversed(hist) if st == "down" and m), "")
        text = (
            f"отвечает через раз: {fails} из {min(len(statuses), flaky.WINDOW)} "
            f"последних проверок не прошли"
        )
        if last_err:
            text += f", последняя ошибка: {last_err}"
        pending.append(
            Pending("flaky", row.name, new_status, text, None, row.id,
                    [("flaky_notified", True), ("flap_state", site_flap.opened("flaky", now))], "")
        )
    elif not now_flaky and row.flaky_notified:
        pending.append(
            Pending(
                "flakyrec", row.name, "up", "снова отвечает стабильно", None, row.id,
                ("flaky_notified", False), "",
            )
        )
        if ep == "flaky":
            row.flap_state = site_flap.closed(now)


async def send_alerts_soon(session_factory, pending: list, now: datetime) -> None:
    """Отправка алертов из веб-запроса (ручная проверка, отчёт агента): ошибка канала
    не должна превращаться в ошибку кнопки — результат проверки уже записан."""
    if not pending:
        return
    try:
        await _send_alerts(session_factory, get_settings(), pending, now)
    except Exception:  # noqa: BLE001
        log.exception("ошибка отправки алертов ручной проверки")


# Решение по мониторам до 0147 (_settle_legacy_targets): имя, которое не разрешилось, пробуем
# снова не раньше чем через DNS_RETRY; одновременно не больше SETTLE_PARALLEL запросов, и тик ждет
# их не дольше SETTLE_BUDGET секунд. Начатый и не успевший резолв не отменяется: он доделывается в
# фоне (_legacy_inflight, до SETTLE_LOOKUP_TIMEOUT на имя), а результат забирает следующий тик.
# Раньше его отменяли и начинали заново, и имя, которое резолвится дольше SETTLE_BUDGET, не
# получало решения никогда - монитор так и оставался с NULL, а NULL пускает во внутреннюю сеть
SETTLE_PARALLEL = 8
SETTLE_BUDGET = 1.0
SETTLE_LOOKUP_TIMEOUT = 10.0
_legacy_retry: dict[int, float] = {}
_legacy_inflight: dict[int, tuple[asyncio.Task, Check]] = {}


async def _legacy_internal_target(check: Check, timeout: float = 3.0) -> tuple[bool | None, list[str]]:
    """Решение по монитору, заведенному до 0147 (allow_internal_target = NULL), - то же, что
    _target_ok при сохранении админом: внутренний адрес одобрен, внешний закреплен как внешний.
    None - имя пока не разрешилось. Второе - имена, которые одобрены только по ответу DNS."""
    hosts = [parents_mod.target_host(check)]
    if check.type == "dns":
        server = (check.dns_server or "").strip()
        # резолвер не IP (DoH-адрес и имена в старых записях) исполнитель не спрашивает вовсе
        # (checks._run_dns): по нему нечего одобрять и незачем занимать резолвом место
        try:
            ipaddress.ip_address(server)
        except ValueError:
            server = ""
        hosts.append(server)
    internal, by_dns = False, []
    for host in filter(None, hosts):
        cls, addresses = await net_guard.classified_addresses(host, timeout)
        if cls == net_guard.PUBLIC and not addresses:
            return None, []
        if cls == net_guard.FORBIDDEN:
            return False, []
        if cls == net_guard.INTERNAL and net_guard.address_class(host) == net_guard.PUBLIC:
            by_dns.append(f"{host} -> {', '.join(addresses)}")
        internal |= cls == net_guard.INTERNAL
    return internal, by_dns


async def _settle_legacy_targets(session_factory: async_sessionmaker[AsyncSession], due: list[Check]) -> None:
    """NULL у старых мониторов разрешал внутренние адреса всегда: внешний сайт, имя которого
    потом стало указывать во внутреннюю сеть (DNS rebinding), панель пускала туда. Решение
    записываем один раз, дальше монитор живет как заведенный после 0147. Одобрение имени только по
    ответу DNS неотличимо от одобрения админом, поэтому оно попадает в журнал действий."""
    mono = time.monotonic()
    loop = asyncio.get_running_loop()
    for cid, (task, _c) in list(_legacy_inflight.items()):
        if task.get_loop() is not loop:  # другой цикл событий (перезапуск): не дождемся
            del _legacy_inflight[cid]
    busy = sum(not task.done() for task, _c in _legacy_inflight.values())
    legacy = [c for c in due if c.allow_internal_target is None and c.id not in _legacy_inflight
              and _legacy_retry.get(c.id, 0) <= mono]
    finished: list[tuple[asyncio.Task, Check]] = []
    if legacy and busy < SETTLE_PARALLEL:
        # вместе с фоновыми - не больше SETTLE_PARALLEL резолвов разом
        sem = asyncio.Semaphore(SETTLE_PARALLEL - busy)
        started: set[int] = set()

        async def one(c: Check) -> tuple[bool | None, list[str]]:
            async with sem:
                started.add(c.id)
                return await _legacy_internal_target(c, SETTLE_LOOKUP_TIMEOUT)

        tasks = {asyncio.ensure_future(one(c)): c for c in legacy}
        done, pending = await asyncio.wait(tasks, timeout=SETTLE_BUDGET)
        finished += [(task, tasks[task]) for task in done]
        for task in pending:
            c = tasks[task]
            if c.id in started:
                _legacy_inflight[c.id] = (task, c)
            else:
                # очередь до резолва не дошла: это не попытка, следующий тик начнет заново
                task.cancel()
    for cid, (task, c) in list(_legacy_inflight.items()):
        if task.done():
            del _legacy_inflight[cid]
            finished.append((task, c))
    if not finished:
        return
    now_due = {c.id: c for c in due}
    async with session_factory() as session:
        for task, c in finished:
            exc = None if task.cancelled() else task.exception()
            if exc is not None:
                log.warning("решение по внутренним адресам монитора %s: резолв упал", c.id, exc_info=exc)
            allow, by_dns = (None, []) if task.cancelled() or exc is not None else task.result()
            if allow is None:
                _legacy_retry[c.id] = mono + parents_mod.DNS_RETRY
                continue
            _legacy_retry.pop(c.id, None)
            # монитор успели поправить: решение уже записала правка
            res = await session.execute(update(Check).where(
                Check.id == c.id, Check.allow_internal_target.is_(None), Check.target == c.target,
            ).values(allow_internal_target=allow))
            await session.commit()
            if not res.rowcount:
                continue
            c.allow_internal_target = allow
            # решение из фона: у этого тика своя копия монитора, и проверка идет уже с ним
            if (now_c := now_due.get(c.id)) is not None:
                now_c.allow_internal_target = allow
            if allow and by_dns:
                await audit.record(session, "system", "internal_target_auto", c.name, "; ".join(by_dns))


async def run_due_checks(
    session_factory: async_sessionmaker[AsyncSession], settings: Settings
) -> int:
    now = datetime.now(timezone.utc)
    async with session_factory() as session:
        enabled = list(
            await session.scalars(select(Check).where(Check.enabled.is_(True)).order_by(Check.id))
        )
    due = [c for c in enabled if _is_due(c, now)]
    try:
        await _settle_legacy_targets(session_factory, due)
    except Exception:  # noqa: BLE001 - проверки идут и без этого, NULL пока остается прежним
        log.exception("не удалось записать решение по внутренним адресам старых мониторов")
    if not due:
        try:
            await _send_alerts(session_factory, settings, [], now)
        except Exception:  # noqa: BLE001 — алерты не должны ронять цикл
            log.exception("ошибка отправки алертов")
        return 0

    cap = settings.check_max_concurrency
    jitter = max(settings.check_jitter_ms, 0) / 1000.0
    # Сайт за белым списком панель проверить не может — снаружи соединение просто
    # рвут. За неё это делает агент НА САМОМ СЕРВЕРЕ и присылает сырой результат;
    # здесь мы его только оцениваем — теми же порогами, что и всё остальное.
    local = [c for c in due if probe_scope.uses_agent(c)]
    remote = [c for c in due if not probe_scope.uses_agent(c)]
    outcomes_map: dict[int, object] = {}
    probes: dict[int, AgentProbe] = {}
    if remote:
        jobs = [
            check_dispatch.Probe(partial(checks_exec.run_check, c),
                                 check_dispatch.http_origin(c.target) if c.type == "http" else None,
                                 c.interval_seconds or 5)
            for c in remote
        ]
        backends = None
        if any(job.origin is not None for job in jobs):
            async with session_factory() as session:
                backends = await _http_probe_backends(session)
        got = await check_dispatch.gather(jobs, cap, jitter, backends)
        for c, outcome in zip(remote, got):
            if isinstance(outcome, checks_exec.CheckOutcome):
                probe_scope.explain_panel_fallback(c, outcome)
        outcomes_map.update(dict(zip((c.id for c in remote), got)))
    if local:
        assigned = {c.id: c.probe_server_id for c in local if c.probe_server_id is not None}
        protected = [c for c in local if c.id in assigned and probe_scope.requires_trusted_server(c)]
        async with session_factory() as session:
            if protected:
                parent_ids = {c.probe_server_id for c in protected}
                parents = {row.id: row for row in await session.execute(
                    select(Server.id, Server.token_site_groups).where(Server.id.in_(parent_ids))
                )}
                for c in protected:
                    srv = parents.get(c.probe_server_id)
                    if srv is None or not probe_scope.server_allowed(c, srv):
                        assigned.pop(c.id)
            probes = {
                r.check_id: r
                for r in await session.scalars(
                    select(AgentProbe).where(AgentProbe.check_id.in_(assigned))
                )
                if r.server_id == assigned[r.check_id]
            }
        # Молчание агента в первые минуты после привязки — это не «сайт лежит», а
        # «результат ещё в пути». Раньше монитор успевал покраснеть, открыть инцидент
        # и обнулить суточный аптайм, а через минуту зеленел сам: человек видел ровно
        # ту картину, ради которой мониторинг и заводят, и она была ложной.
        warming = {c.id for c in local if probes.get(c.id) is None and _probe_warming_up(c, now)}
        # То же после паузы панели: агент не мог прислать результат, пока ее не было, и
        # "агент не присылает результат 52 мин" открывало инциденты по всем таким сайтам
        # и съедало им аптайм. Ждем свежий результат льготу; не пришел - тогда уже down.
        if panel_just_started(now):
            warming |= {c.id for c in local
                        if checks_exec.probe_from_before(probes.get(c.id), _PANEL_STARTED)}
        if warming:
            due = [c for c in due if c.id not in warming]
            local = [c for c in local if c.id not in warming]
        # additional paths come from the agent as separate results, one row per path
        path_rows: dict[int, dict[str, AgentPathProbe]] = {}
        with_paths = [c.id for c in local if checks_exec.extra_paths_of(c)]
        if with_paths:
            async with session_factory() as session:
                for r in await session.scalars(
                    select(AgentPathProbe).where(AgentPathProbe.check_id.in_(with_paths))
                ):
                    path_rows.setdefault(r.check_id, {})[r.path] = r
        for c in local:
            main = checks_exec.outcome_from_agent(c, probes.get(c.id), now, c.degraded_ms)
            rows = {p: r for p, r in path_rows.get(c.id, {}).items() if r.server_id == assigned.get(c.id)}
            outcomes_map[c.id] = checks_exec.outcome_with_agent_paths(
                c, main, rows, now, c.degraded_ms, _paths_warming_up(c, now)
            )
    outcomes = [outcomes_map.get(c.id) for c in due]
    # «медленные» сроки (TLS/домен) обновляем только у созревших для этого мониторов
    refresh = [c for c in due if _needs_expiry(c, now, settings)]
    # У сайта за белым списком своя проверка сертификата невозможна: панель до него
    # не дотягивается, и в карточке висело «сайт недоступен (таймаут)» при живом
    # сертификате. Агент видел его на том же соединении, которым проверял сайт, —
    # берём оттуда. Срок ДОМЕНА при этом считает панель как обычно: это запрос в
    # RDAP, а не к самому сайту, и он проходит.
    exp_local = [c for c in refresh if probe_scope.uses_agent(c)]
    exp_remote = [c for c in refresh if not probe_scope.uses_agent(c)]
    exp_results = await _gather_capped(
        [checks_exec.probe_expiry(c) for c in exp_remote], cap, jitter
    )
    exp_map: dict[int, checks_exec.ExpiryInfo] = {
        c.id: r
        for c, r in zip(exp_remote, exp_results)
        if isinstance(r, checks_exec.ExpiryInfo)
    }
    if exp_local:
        dom_results = await _gather_capped(
            [checks_exec.probe_expiry_domain_only(c) for c in exp_local], cap, jitter
        )
        for c, dom in zip(exp_local, dom_results):
            info = checks_exec.expiry_from_agent(c, probes.get(c.id), now)
            if isinstance(dom, checks_exec.ExpiryInfo):
                info.domain_days, info.domain_message = dom.domain_days, dom.domain_message
            exp_map[c.id] = info

    # (kind, name, status, message, incident_id, check_id, flag)
    #   kind: "bad" | "recovery" | "ssl" | "domain"
    pending: list[Pending] = []
    failed: list[str] = []

    async with session_factory() as session:
        doms = None
        if exp_map:
            doms = DomainAlerts((await session.execute(
                select(Check.id, Check.target, Check.name, Check.domain_alerted_days, Check.domain_days)
                .where(Check.check_domain.is_(True)))).all())
        for check, res in zip(due, outcomes):
            outcome = (
                res
                if isinstance(res, checks_exec.CheckOutcome)
                else checks_exec.CheckOutcome("down", message=str(res)[:500])
            )
            # Каждый монитор в своей точке сохранения: ответ, который не записался, раньше откатывал
            # весь проход, и так на каждом тике - упавшие рядом сайты оставались без инцидента
            kept, dom_kept = len(pending), doms.keep(check) if doms is not None else None
            try:
                async with session.begin_nested():
                    row = await session.get(Check, check.id)
                    if row is None:
                        continue
                    await record_outcome(session, row, outcome, now, pending)
                    if check.id in exp_map:
                        _apply_expiry(row, exp_map[check.id], now, pending, doms)
            except Exception as exc:
                if getattr(exc, "connection_invalidated", False):
                    raise  # нет соединения с базой: дело не в мониторе
                log.exception("результат монитора %s не записан, монитор пропущен", check.name)
                failed.append(check.name)
                del pending[kept:]
                if doms is not None:
                    doms.restore(dom_kept)
        await session.commit()
    if failed:
        heartbeat.stage_partial("мониторы", ", ".join(failed[:5]) + (
            f" и еще {len(failed) - 5}" if len(failed) > 5 else ""))

    try:
        await inside_probe.request_all(session_factory, session.info.pop(inside_probe.QUEUE, []), now)
    except Exception:  # noqa: BLE001 - без строки "изнутри открывается" алерт все равно нужен
        log.exception("не попросил проверки изнутри серверов")
    try:
        await _send_alerts(session_factory, settings, pending, now)
    except Exception:  # noqa: BLE001 — алерты не должны ронять цикл
        log.exception("ошибка отправки алертов")
    return len(due)


# pending-kind → тип правила (recovery локаций считаем частью locpart)
_SITE_RULE_KIND = {
    "bad": "down", "recovery": "recovery", "recstable": "recovery", "ssl": "ssl",
    "domain": "domain", "locpart": "locpart", "locrec": "locpart",
    "flaky": "flaky", "flakyrec": "flaky", "tamper": "tamper", "tamperrec": "tamper",
}
# раздел карточки монитора по алерту: сроки - в "Сертификат и домен", частичная доступность - в
# "Локации"; лежит и через раз - на сводку, там строка что и где оборвалось
_SITE_SEC = {"ssl": "exp", "domain": "exp", "locpart": "loc", "locrec": "loc",
             "tamper": "tamper", "tamperrec": "tamper"}
# История алертов: отбой - под видом самой беды, чтобы фильтр показывал ее целиком
_SITE_HISTORY_KIND = {"bad": "down", "recovery": "down", "recstable": "down", "tamperrec": "tamper"}
_SITE_RECOVERY = frozenset({"recovery", "recstable", "locrec", "flakyrec", "tamperrec"})


def _site_scope_ok(rule: dict, check_id: int | None, group: str) -> bool:
    st = rule.get("scope_type", "all")
    if st == "all":
        return True
    scope = rule.get("scope") or []
    if st == "groups":
        return group in scope
    if st == "checks":
        return check_id in scope
    return True


def _fmt_site(template: str, name: str, group: str, status: str, msg: str) -> str:
    try:
        return template.format(name=name, group=group, message=msg, status=status)
    except (KeyError, IndexError, ValueError):
        return template


def _as_pending(item) -> Pending:
    """Элемент очереди → именованный кортеж (на вход бывает и голый tuple)."""
    return item if isinstance(item, Pending) else Pending(*item)


def _site_notice(item: Pending, now: datetime) -> dict:
    """Identity comes from the observed source, never from rendered text or counters."""
    kind = _SITE_HISTORY_KIND.get(item.kind, _SITE_RULE_KIND.get(item.kind, item.kind))
    phase = "recovery" if item.kind in _SITE_RECOVERY or (
        item.kind in ("ssl", "domain") and item.icon == "✅"
    ) else "fire"
    facts = []
    flags = dict(item.flag if isinstance(item.flag, list) else [item.flag] if item.flag else [])
    if item.kind == "locpart":
        facts = [f"location:{lid}" for lid in flags.get("loc_notified") or []]
    elif item.kind == "tamper":
        facts = [str(x) for x in flags.get("tamper_sent") or []]
    elif item.kind == "bad":
        facts = [item.status]
    level = 0 if phase == "recovery" else 2 if item.kind == "bad" and item.status == "down" else 1
    if item.kind in ("ssl", "domain") and phase == "fire":
        bucket = flags.get(f"{item.kind}_alerted_days")
        facts = [f"threshold:{bucket}"] if bucket is not None else []
    notice = {"stream": f"check:{item.check_id}:{kind}", "phase": phase,
              "observed_at": _aware(now).astimezone(timezone.utc).isoformat(),
              "members": sorted(facts), "level": level, "check_id": item.check_id}
    if kind == "down" and item.inc_id is not None:
        notice["occurrence"] = f"incident:{item.inc_id}:{phase}"
        notice["incident_id"] = item.inc_id
    if item.kind == "known":
        reminder = flags.get("known_issue") or {}
        notice["phase"] = "event"
        if at := reminder.get("reminded_at"):
            notice["occurrence"] = str(at)
    return notice


def _site_news(item: Pending, notice: dict, was: dict) -> dict:
    """Отметки для ленты по состоянию монитора, прочитанному под блокировкой отправки: "через раз",
    сроки, локации и взлом закрываются и молча (упал совсем, продлили под снузом, проверку из локаций
    выключили), и лента об этом не знает. was - колонки монитора до этой отправки."""
    if notice["phase"] != "fire" or item.kind not in _SITE_SAID:
        return notice
    said = was.get(_SITE_SAID[item.kind])
    if said is None or said is False or said == []:
        return {**notice, "closed": True}
    if item.kind in ("tamper", "locpart") and set(dict([item.flag]).get(_SITE_SAID[item.kind]) or []) - set(said):
        return {**notice, "news": True}
    return notice


# где у монитора записано, что о беде этого вида уже сказали
_SITE_SAID = {"flaky": "flaky_notified", "ssl": "ssl_alerted_days", "domain": "domain_alerted_days",
              "locpart": "loc_notified", "tamper": "tamper_sent"}


async def _with_before(session_factory, msg: "alerts.Msg", s, end: datetime,
                       exclude: frozenset = frozenset(), cache: dict | None = None) -> "alerts.Msg":
    """Дописывает к алерту, что менялось на сервере за час до сбоя (app/timeline.py). cache - на тик:
    у контейнеров, упавших разом, события одни и те же."""
    try:
        cache = {} if cache is None else cache
        what = cache.get((s.id, end))
        if what is None:
            ch = s.changes.get("log") if isinstance(getattr(s, "changes", None), dict) else []
            async with session_factory() as ses:
                what = cache[(s.id, end)] = await timeline_mod.before(ses, {s.id: ch or []}, end - timeline_mod.BEFORE, end)
        tail = what.text(exclude)
    except Exception:
        log.warning("не собрал, что менялось перед сбоем на %s", getattr(s, "name", "?"), exc_info=True)
        return msg
    if not tail:
        return msg
    return msg.tail("\n" + html.escape(tail))


async def _site_recoveries(session: AsyncSession, now: datetime) -> tuple[list[Pending], dict[int, dict]]:
    rows = await session.execute(select(Check.id, Check.name, Check.enabled, Check.last_status, Check.flap_state)
                                 .where(Check.flap_state["recovery"]["kind"].as_string().is_not(None)))
    pending = []
    stale = {}
    for cid, name, enabled, status, state in rows:
        recovery = state["recovery"]
        kind, msg = recovery.get("kind"), recovery.get("msg")
        at = site_flap.cutoff(state)
        if enabled and status == "unknown" and at is not None and now - at < _REC_RETRY_MAX:
            continue  # Hold an undelivered recovery until a real successful observation.
        if (enabled and status == "up" and at is not None and now - at < _REC_RETRY_MAX
                and kind in _RECOVERY_KINDS and isinstance(msg, str)):
            pending.append(Pending(kind, name, "up", msg, recovery.get("incident_id"), cid,
                                   ("flap_state", state)))
        else:
            stale[cid] = state
    return pending, stale


async def _clear_site_recoveries(session: AsyncSession, recs: dict[int, dict]) -> None:
    for cid, state in sorted(recs.items()):
        row = await session.get(Check, cid, with_for_update=True)
        if row is not None and row.flap_state == state:
            row.flap_state = {key: value for key, value in state.items() if key != "recovery"}


async def _send_alerts(
    session_factory, settings: Settings, pending, now: datetime
) -> None:
    # Ручная проверка и планировщик могут забрать один отбой одновременно. Держим
    # общую блокировку до записи результата доставки, включая состояние групп. Локальная
    # очередь не дает ожиданиям занять весь пул, который нужен текущей отправке.
    lock = _site_alert_locks.get(session_factory)
    if lock is None:
        lock = _site_alert_locks[session_factory] = asyncio.Lock()
    async with lock:
        async with session_factory() as lock_session:
            if lock_session.get_bind().dialect.name == "postgresql":
                await lock_session.execute(select(func.pg_advisory_xact_lock(
                    func.hashtextextended("kervax/site_alerts", 0))))
            await _send_site_batch(session_factory, settings, pending, now)


async def _send_site_batch(session_factory, settings: Settings, pending, now: datetime) -> None:
    async with session_factory() as session:
        recoveries, stale_recoveries = await _site_recoveries(session, now)
        if stale_recoveries:
            await _clear_site_recoveries(session, stale_recoveries)
            await session.commit()
        # Ручная проверка передает сигнал об отбое, но читаем сам отбой из БД:
        # другой воркер мог уже его отправить, а монитор мог снова перестать отвечать.
        pending = [p for p in map(_as_pending, pending) if p.kind not in _RECOVERY_KINDS or p.flag is None]
        pending.extend(recoveries)
        if not pending and not await site_group.load(session):
            return
        cfg = await settings_store.get_alert_config(session, settings)
        muted = await settings_store.get_muted(session)
        rules = await settings_store.get_site_alert_rules(session)
        # по ИМЕНИ поля, а не позиционной распаковкой с конца: раньше здесь было
        # (*_, cid, _f) — добавление восьмого элемента (иконки) сдвинуло разбор,
        # и вместо check_id бралcя flag: алерты теряли адрес сайта, ссылку на
        # монитор и проверку снуза/мьютов
        ids = [p.check_id for p in map(_as_pending, pending) if p.check_id is not None]
        groups: dict[int, str] = {}
        mutes: dict[int, set] = {}  # заглушённые типы алертов по монитору
        meta: dict[int, tuple[str, str, int]] = {}  # id → (target, type, port) для хоста
        snoozed: set[int] = set()  # мониторы с активным снузом — алерты не шлём
        quiet_failures: set[int] = set()  # известная проблема или заглушенный истекший домен
        # окна обслуживания: монитор в идущем окне молчит, как под снузом
        _ms, maint_chk = maint.active(list(await session.scalars(select(MaintenanceWindow))), now,
                                      cfg.get("tz") or "Europe/Moscow")
        snoozed.update(i for i in ids if i in maint_chk)
        # Зависимости (app/parents.py): родитель монитора молчит - сбой придерживаем, он строкой в
        # сообщении про сервер; родитель на обслуживании - молчим, как в самом окне. Не помечаем:
        # родитель вернулся, а монитор все еще лежит - алерт придет следующим тиком.
        held: set[int] = set()
        fail_ids = {p.check_id for p in map(_as_pending, pending)
                    if p.check_id is not None and p.kind in ("bad", "flaky", "locpart")}
        # сайт лег - что менялось за час до этого на сервере, от которого он зависит
        down_ids = {p.check_id for p in map(_as_pending, pending) if p.check_id is not None and p.kind == "bad"}
        before_by: dict[int, str] = {}
        # сайт лег снаружи - открывается ли он изнутри своего сервера (app/inside_probe.py)
        inside_by: dict[int, str] = {}
        # где монитор: сервер панели или адрес (app/site_group.py) - сбои одного места одним сообщением
        places: dict[int, tuple] = {}
        said_by: dict[int, dict] = {}  # о чем по монитору уже сказано (_site_news)
        if ids:
            rows = await session.execute(
                select(
                    Check.id, Check.group_name, Check.alert_mutes,
                    Check.target, Check.type, Check.port, Check.snooze_until, Check.known_issue,
                    Check.probe_local, Check.probe_server_id, Check.parent_mode, Check.parent_server_id,
                    Check.last_inside, Check.domain_days, Check.expiry_snooze,
                    *(getattr(Check, x) for x in _SITE_SAID.values()),
                ).where(Check.id.in_(ids), Check.enabled.is_(True))
            )
            lite: list[SimpleNamespace] = []
            for i, g, m, tgt, typ, prt, snz, kn, pl, ps, pm, pp, li, days, expiry, *said in rows.all():
                said_by[i] = dict(zip(_SITE_SAID.values(), said))
                if i in down_ids and (line := inside_probe.alert_line(li, now)):
                    inside_by[i] = line
                groups[i] = g
                mutes[i] = set(m or [])
                meta[i] = (tgt, typ, prt)
                if snz is not None and _aware(snz) > now:
                    snoozed.add(i)
                if (isinstance(kn, dict) and not known_mod.expired(kn, now)
                        or expiry_snooze.expired_domain_muted(days, expiry)):
                    quiet_failures.add(i)
                if i in fail_ids:
                    lite.append(SimpleNamespace(id=i, target=tgt, type=typ, probe_local=pl, probe_server_id=ps,
                                                parent_mode=pm, parent_server_id=pp))
            if lite:
                psrv = await parents_mod.load_servers(session)
                pidx = await parents_mod.resolve_for(parents_mod.Index(psrv), lite)
                # не только молчащий, но и опоздавший с отчетом: сайт упал в ту же минуту, что
                # замолчал его сервер, - ждем, пока не станет ясно, лежит ли сервер. Лежит - сайт
                # строкой в его "не на связи", а не отдельным сообщением раньше него. И сразу после старта
                # панели: живой сервер отчитается за секунды, а о сайтах лежащего уже сказали до перезапуска
                silent = parents_mod.late_ids(psrv, now)
                # родитель только что включился или вернулся на связь: его сайты еще поднимаются,
                # ждем конца прогрева (app/boot_warmup.py). Не поднялся - алерт придет после
                warm = await boot_warmup.warming_ids(session, psrv, now)
                pids_by: dict[int, set[int]] = {}
                for c in lite:
                    pids = {pid for pid, _w in parents_mod.parents_of(c, pidx)}
                    if pids & silent:
                        held.add(c.id)
                    elif pids & _ms:
                        snoozed.add(c.id)
                    elif pids & warm:
                        held.add(c.id)
                    elif c.id in down_ids and pids:
                        pids_by[c.id] = pids
                for c in lite:
                    if c.id not in held and c.id not in snoozed and (pl := site_group.place(c, pidx)):
                        places[c.id] = pl
                if pids_by:
                    try:
                        all_p = set().union(*pids_by.values())
                        b_start = now - timeline_mod.BEFORE
                        chl = {sid: (ch or {}).get("log") or [] for sid, ch in (await session.execute(
                            select(Server.id, Server.changes).where(Server.id.in_(all_p)))).all()
                            if isinstance(ch, dict)}
                        tails: dict[frozenset[int], str] = {}  # у сайтов одного сервера строка общая
                        for cid, pids in pids_by.items():
                            who = frozenset(pids)
                            if who not in tails:
                                tails[who] = (await timeline_mod.before(
                                    session, {p_: chl.get(p_) or [] for p_ in who}, b_start, now)).text()
                            tail = tails[who]
                            if tail:
                                before_by[cid] = tail
                    except Exception:
                        log.warning("не собрал, что менялось перед падением сайтов", exc_info=True)
    if muted or not alerts.alerts_enabled(cfg):
        return
    base = settings.panel_url.rstrip("/")
    threshold = int(cfg.get("flood_threshold", 6))

    def notice_of(item: Pending) -> dict:
        return _site_news(item, _site_notice(item, now), said_by.get(item.check_id) or {})

    # Собираем сообщения тика + отложенные отметки, затем шлём с антифлудом.
    texts: list[alerts.Msg] = []
    primary_notices: dict[int, dict] = {}
    commits: list[tuple] = []  # (text index, kind, inc_id, check_id, flag)
    # Домен продлевают целиком, поэтому истекает ОДНО имя, а мониторов на его
    # поддоменах бывает много: без свёртки в чат прилетало пять одинаковых
    # «регистрация домена истекает через 4 дн.» про один и тот же example.com.
    # Флаги эскалации при этом ставим КАЖДОМУ монитору (иначе на следующем тике
    # остальные напишут по второму разу), а сообщение отправляем одно.
    dom_at: dict[tuple[str, str], int] = {}  # группа и домен → индекс текста
    dom_n: dict[tuple[str, str], int] = {}   # сколько мониторов он покрывает
    # Сайт и его www (или два поддомена за одним фронтом) падают и поднимаются одним тиком и
    # одинаково: было по сообщению на монитор, с отбоями четыре вместо двух. Одинаковый вид и
    # статус на одном домене в одном тике - одно сообщение, остальные адреса дописаны.
    same_at: dict[tuple, int] = {}
    same_hosts: dict[tuple, list[str]] = {}
    # мониторы, свернутые в чужое сообщение: кнопки под ним глушат их все
    more_ids: dict[int, list[int]] = {}
    # их имена - в историю алертов строкой на каждый: иначе у свернутого в истории была тревога
    # без отбоя или отбой без тревоги
    more_names: dict[int, list[str]] = {}
    more_notices: dict[int, list[dict]] = {}
    # сбои, которые можно свернуть с соседями по серверу или адресу: индекс в texts -> (группа,
    # монитор, строка для списка); grp_fold - мониторы, уже свернутые в это сообщение по домену
    grp_src: dict[int, tuple[str, int, dict]] = {}
    grp_fold: dict[int, list[tuple[int, dict]]] = {}
    # Pending(*p): на вход может прийти и голый кортеж (в т.ч. из тестов) —
    # приводим к именованному, недостающий icon подставит дефолт
    for kind, name, status, msg, inc_id, check_id, flag, icon in map(_as_pending, pending):
        if kind in _RECOVERY_KINDS:
            flag = None  # сохраненное состояние отбоя сравним отдельно перед очисткой
        if check_id is not None and check_id not in meta:
            continue  # Retired or deleted after the result was recorded.
        rk = _SITE_RULE_KIND.get(kind)
        rule = rules.get(rk) if rk else None
        grp = groups.get(check_id) or ""
        if check_id is not None and check_id in snoozed and kind not in _RECOVERY_KINDS:
            # монитор временно приглушён (снуз) — не шлём, но и не помечаем. Кроме отбоя
            # объявленного падения: снуз ставят, чтобы не слышать повторов, а не чтобы не узнать,
            # что поднялось (на одной ноде: "лежит", снуз, через час поднялся - отбоя не было вовсе)
            continue
        if rk and check_id is not None and rk in mutes.get(check_id, set()):
            continue  # тип заглушён именно для этого монитора
        if rule is not None and (not rule["enabled"] or not _site_scope_ok(rule, check_id, grp)):
            continue  # фильтруем до свёртки, иначе адрес и кнопки попадут в чужое сообщение
        if kind == "known":
            # напоминание об известной проблеме монитора: без кнопок и без свертки по домену
            k_what, k_facts = known_mod.remind_short(msg)
            texts.append(alerts.Msg(tg_fmt.render(icon or "📌", f"<b>{html.escape(name)}</b>", k_what, k_facts),
                                    "sites", grp or "", kind="known", target=name,
                                    full=f"{icon or '📌'} <b>{html.escape(name)}</b> — {html.escape(msg)}"))
            texts[-1].notice = _site_notice(Pending(kind, name, status, msg, inc_id, check_id, flag, icon), now)
            primary_notices[len(texts) - 1] = texts[-1].notice
            continue
        if check_id in quiet_failures and kind in ("bad", "flaky", "locpart"):
            continue
        if check_id is not None and check_id in held and kind in ("bad", "flaky", "locpart"):
            continue  # родитель молчит или прогревается: лежит из-за него, ждем
        tgt, typ, prt = meta.get(check_id, ("", "http", 0))
        # у push-монитора нет адреса: в заголовке алерта его имя
        host = name if typ == "push" else _display_host(tgt, typ, prt)
        site_url = _site_url(tgt, typ)  # ссылка «открыть сам сайт» (без query/токена)
        link_url = (f"{base}/?check={check_id}" + (f"&sec={_SITE_SEC[kind]}" if kind in _SITE_SEC else "")
                    if base and check_id is not None else "")
        domain_key = None
        if kind == "domain":
            # в шапке показываем САМО истекающее имя, а не поддомен одного из
            # мониторов; ссылку на сайт убираем — она вела бы не туда, куда текст
            zone = checks_exec._registrable_domain(tgt or name)
            host, site_url = zone, ""
            domain_key = (grp, zone)
            if domain_key in dom_at:
                dom_n[domain_key] += 1
                if check_id is not None:
                    more_ids.setdefault(dom_at[domain_key], []).append(check_id)
                more_names.setdefault(dom_at[domain_key], []).append(name)
                more_notices.setdefault(dom_at[domain_key], []).append(
                    notice_of(Pending(kind, name, status, msg, inc_id, check_id, flag, icon)))
                commits.append((dom_at[domain_key], kind, inc_id, check_id, flag))
                continue
        same = None
        # push и dns в один заголовок не сворачиваем: у каждого свой смысл, а не "тот же сайт"
        if kind in ("bad", "recovery", "recstable") and tgt and typ not in ("push", "dns"):
            same = (grp, kind, status, checks_exec._registrable_domain(tgt))
            if same in same_at:
                same_hosts[same].append(host or name)
                if check_id is not None:
                    more_ids.setdefault(same_at[same], []).append(check_id)
                    # причина своя: свернут он по домену, а в группе места его строка своя
                    # (26.10 у двух свернутых соседей в группе причины не было вовсе)
                    grp_fold.setdefault(same_at[same], []).append(
                        (check_id, _grp_member(name, host, link_url, _site_why(kind, status, msg))))
                more_names.setdefault(same_at[same], []).append(name)
                more_notices.setdefault(same_at[same], []).append(
                    notice_of(Pending(kind, name, status, msg, inc_id, check_id, flag, icon)))
                commits.append((same_at[same], kind, inc_id, check_id, flag))
                continue
        if rule is not None:
            default = settings_store.SITE_ALERT_KINDS[rk][1]
            is_default = (
                rule["text"] == default
                or rule["text"] in settings_store.LEGACY_SITE_DEFAULTS
            )
        else:
            is_default = True
        full, line = "", ""
        if is_default:
            # Короткий формат (app/tg_fmt.py): адрес ссылкой на сам сайт, в конце строки с именем
            # "· монитор" ссылкой в панель, что случилось, причина. Полный (адрес ссылкой на сайт,
            # "монитор", задержка) - в историю
            full = _alert_text(kind, name, status, msg, host, link_url, site_url, icon)
            head = tg_fmt.link(host or name, site_url or link_url)
            # без адреса сайта имя и так ведет в монитор: второй ссылки туда же не нужно
            mon = tg_fmt.monitor_link(link_url) if site_url else ""
            ments = " ".join(_MENTION_RE.findall(name or ""))  # @упоминания тегают людей
            sh = srv_short.site(kind, status, msg)
            if isinstance(sh, str) or icon == "✅":
                # отбой и "сертификат перевыпущен" - одной строкой
                text = tg_fmt.recovery(head, sh if isinstance(sh, str) else msg) + mon
            else:
                s_ico, s_what, s_facts = sh
                text = tg_fmt.render(s_ico, head + mon, s_what, s_facts)
                line = tg_fmt.one_line(s_ico, head, s_what, s_facts) + mon
            if ments:
                text += " " + html.escape(ments)
        else:
            custom = _fmt_site(rule["text"], name, grp, status, msg)
            full = html.escape(custom)
            what, facts = tg_fmt.split_detail(custom)
            head = tg_fmt.link(name, link_url)
            if kind in _SITE_RECOVERY:
                text = tg_fmt.recovery(head, what)
            else:
                text = tg_fmt.render(icon or '⚠️🌐', head, what, facts)
            line = tg_fmt.one_line(icon or '⚠️🌐', head, what, facts)
        if domain_key is not None:
            dom_at[domain_key] = len(texts)
            dom_n[domain_key] = 1
        if same is not None:
            same_at[same] = len(texts)
            same_hosts[same] = []
        # открывается ли изнутри и что менялось перед падением - подробности для панели
        if kind == "bad" and check_id in inside_by:
            full = (full or text) + "\n" + html.escape(inside_by[check_id])
        if kind == "bad" and check_id in before_by:
            full = (full or text) + "\n" + html.escape(before_by[check_id])
        if not is_default and full:
            text, full = full, ""
        # в истории отбой лежит под тем же видом, что и сама беда: фильтр по виду
        # показывает историю целиком
        texts.append(alerts.Msg(text, "sites", grp or "", kind=_SITE_HISTORY_KIND.get(kind, rk or kind),
                                target=name, recovery=kind in _SITE_RECOVERY,
                                ref=f"chk:{check_id}" if check_id is not None and rk else "",
                                full=full, line=line))
        texts[-1].notice = notice_of(Pending(kind, name, status, msg, inc_id, check_id, flag, icon))
        primary_notices[len(texts) - 1] = texts[-1].notice
        commits.append((len(texts) - 1, kind, inc_id, check_id, flag))
        if is_default and check_id in places and (g_lvl := site_group.lvl_of(kind, status)):
            grp_src[len(texts) - 1] = (g_lvl, check_id, _grp_member(name, host, link_url, _site_why(kind, status, msg)))

    # дописываем счётчик только там, где мониторов реально больше одного (в полный текст)
    for domain_key, idx in dom_at.items():
        n = dom_n[domain_key]
        if n > 1:
            texts[idx] = texts[idx].tail(f" · мониторов: {n}")

    for key, idx in same_at.items():
        more = same_hosts.get(key) or []
        if more:
            # тот же сайт с www или соседний поддомен: в чат - строкой "Еще: ..."
            short_more = "" if texts[idx].recovery else "\n" + html.escape(tg_fmt.fact("Еще", tg_fmt.names(more)))
            texts[idx] = texts[idx].tail(f"\n↳ и {html.escape(', '.join(more))}", short_more)

    for idx, ids in more_ids.items():
        old = texts[idx]
        if old.ref:
            texts[idx] = alerts.Msg(
                str(old), old.section, old.group, kind=old.kind, target=old.target,
                recovery=old.recovery, ref=old.ref + "".join(f",{i}" for i in ids),
                full=old.full, line=old.line,
            )
    for idx, notice in primary_notices.items():
        texts[idx].notice = notice
    for idx, names in more_names.items():
        old = texts[idx]
        # история (record_history) и снятие кнопок по отбою (tg_resolve) идут по частям
        first = alerts.Msg(str(old))
        first.__dict__.update(old.__dict__)
        first.__dict__.pop("parts", None)
        parts = [first]
        for name, notice in zip(names, more_notices[idx]):
            part = alerts.Msg(str(old), old.section, old.group, kind=old.kind, target=name,
                              recovery=old.recovery, full=old.full, line=old.line)
            part.notice = notice
            parts.append(part)
        texts[idx].parts = parts

    # мониторы одного сервера или адреса - одним сообщением, отбой - когда в норме все
    grp_after = None
    try:
        texts, grp_after = await _site_groups(session_factory, cfg, texts, grp_src, grp_fold, places, pending,
                                              now, base)
    except Exception:  # noqa: BLE001 - без свертки, но алерты уходят
        log.warning("не свернул мониторы по серверу и адресу", exc_info=True)

    # parse_mode=HTML: имя монитора идёт ссылкой <a href>. Весь контент экранирован.
    accepted: set[int] = set()
    finished: set[int] = set()
    patched: set[int] = set()
    callback_called = False

    async def admitted(session, owned_indices=None):
        nonlocal callback_called
        callback_called = True
        owned = set(range(len(texts))) if owned_indices is None else set(owned_indices)
        if grp_after is not None:
            owned = await grp_after(owned, session=session)
        fresh = owned - patched
        closed = {p.check_id: p.flag[1] for p in recoveries
                  if any(index in fresh and cid == p.check_id and kind in _RECOVERY_KINDS
                         for index, kind, _iid, cid, _flag in commits)}
        await _clear_site_recoveries(session, closed)
        for index, kind, inc_id, check_id, flag in commits:
            if index not in fresh:
                continue
            if kind == "bad" and inc_id is not None:
                incident = await session.get(CheckIncident, inc_id, with_for_update=True)
                if incident is not None:
                    incident.notice_queued = True
            if flag and check_id is not None:
                row = await session.get(Check, check_id, with_for_update=True)
                if row is not None:
                    for attr, value in flag if isinstance(flag, list) else [flag]:
                        setattr(row, attr, value)
        patched.update(fresh)

    delivered = await alerts.dispatch(cfg, True, texts, threshold, parse_mode="HTML",
                                     session_factory=session_factory, finished=finished, accepted=accepted,
                                     on_accept=admitted, now=now)
    # Compatibility with dispatcher adapters that confirm without invoking the
    # admission hook. The real queue always owns observer patches before POST.
    if not callback_called:
        owned = accepted | finished | (set(range(len(texts))) if delivered else set())
        async with session_factory() as session:
            await admitted(session, owned)
            await session.commit()


def _site_why(kind: str, status: str, msg: str) -> str:
    """Причина сбоя монитора из короткого текста алерта: первая строка конкретики."""
    sh = srv_short.site(kind, status, msg)
    return sh[2][0] if isinstance(sh, tuple) and sh[2] else ""


def _grp_member(name: str, host: str, url: str, why: str) -> dict:
    """Монитор в группе места: строка списка в сообщении и имя для истории."""
    return {"name": name, "host": host or name, "url": url, "why": site_group.short_why(why) if why else "",
            "ments": _MENTION_RE.findall(name or "")}


# отбои, которые придерживает группа места
_GROUP_REC = ("recovery", "recstable", "flakyrec")


async def _site_groups(session_factory, cfg: dict, texts: list, src: dict, fold: dict, places: dict,
                       pending: list, now: datetime, base: str):
    """Мониторы одного сервера или адреса (app/site_group.py).

    Сбои одного места в этом тике - одно сообщение. Новый сбой открытой группы передается
    в очередь со снимком полного текста: worker правит известное сообщение, а историю
    пишет после подтверждения. Отбои членов группы молчат, пока в норму не придут все,
    тогда одно сообщение. Возвращает сообщения и атомарную запись состояния при admission."""
    async with session_factory() as session:
        state = await site_group.load(session)
    if not src and not state:
        return texts, None
    groups = json.loads(json.dumps(state))
    p_all = list(map(_as_pending, pending))
    notice_by_check = {(p.check_id, _SITE_HISTORY_KIND.get(p.kind, _SITE_RULE_KIND.get(p.kind, p.kind))):
                       _site_notice(p, now) for p in p_all}
    fails = {p.check_id for p in p_all if p.check_id is not None and p.kind in ("bad", "flaky")}
    recs = {p.check_id for p in p_all if p.check_id is not None and p.kind in _GROUP_REC}
    drop: set[int] = set()
    swap: dict[int, alerts.Msg] = {}
    quiet: dict[str, list[alerts.Msg]] = {}  # новые участники: durable update отправленного сообщения
    fresh: dict[str, alerts.Msg] = {}  # группы, чье сообщение уходит сейчас: запомнить, куда ушло
    grouped: dict[int, set[str]] = {}  # какие группы подтверждают каждый исходный алерт
    # править отправленное умеет только Telegram: без него id сообщений не нужны
    track = bool(cfg.get("telegram_token"))

    def envelope(message, gid, *, edit=False):
        receipts = list((state.get(gid) or {}).get("msgs") or [])
        message.notice = {**getattr(message, "notice", {}), "site_group": gid, "group_messages": receipts}
        if edit:
            message.notice["edit_group"] = gid

        def mark(part):
            children = getattr(part, "parts", None)
            if children:
                for child in children:
                    mark(child)
                return
            part.notice = {**getattr(part, "notice", {}), "site_group": gid}
            if edit:
                part.notice["edit_group"] = gid

        mark(message)
        return message

    want = {int(c) for g in groups.values() for c in g.get("members") or {}}
    for i, (_lvl, cid, _member) in src.items():
        want.add(cid)
        want.update(c for c, _ in fold.get(i, []))
    db: dict[int, tuple] = {}
    active: set[int] = set()
    if want:
        async with session_factory() as session:
            db = {i: (en, fs, fn, grp or "", status) for i, en, fs, fn, grp, status in (await session.execute(
                select(Check.id, Check.enabled, Check.flap_state, Check.flaky_notified,
                       Check.group_name, Check.last_status)
                .where(Check.id.in_(want)))).all()}
            active = set(await session.scalars(select(CheckIncident.check_id).where(
                CheckIncident.check_id.in_(want), CheckIncident.ended_at.is_(None),
                (CheckIncident.notified.is_(True) | CheckIncident.notice_queued.is_(True)))))
        active.update(i for i, row in db.items() if site_flap.level(row[1]) is not None or row[2])
        active = {i for i in active if i in db and db[i][0]}
    # Retirement is not recovery. Remove disabled/deleted members silently, retaining history.
    for gid, g in list(groups.items()):
        for cid in list(g.get("members") or {}):
            if int(cid) not in db or not db[int(cid)][0]:
                g["members"].pop(cid, None)
                g.get("ok", {}).pop(cid, None)
        if not g.get("members"):
            groups.pop(gid)
    # Группы старых версий могли смешивать разные маршруты. Их нельзя дописывать или отправлять
    # повторно. Это же относится к мониторам, перемещённым в другую группу после отправки.
    for gid, g in list(groups.items()):
        group = g.get("grp") or ""
        members = (db.get(int(c)) for c in g.get("members") or {})
        if any(row[3] != group if row is not None else not g.get("group_scoped") for row in members):
            groups.pop(gid)

    by_place: dict[tuple, list[int]] = {}
    for i, (lvl, cid, _m) in src.items():
        by_place.setdefault((places[cid][0], lvl, texts[i].group), []).append(i)
    srv_ids = {places[src[i][1]][2] for idxs in by_place.values() for i in idxs} - {None}
    srv_ids |= {g.get("srv") for g in groups.values() if g.get("srv")}
    cause: dict[int, list[str]] = {}
    if srv_ids:
        try:
            async with session_factory() as session:
                for sid, st in (await session.execute(
                        select(Server.id, Server.alert_state).where(Server.id.in_(srv_ids)))).all():
                    got = [site_group.SERVER_CAUSE[k] for k, v in (st or {}).items()
                           if k in site_group.SERVER_CAUSE and isinstance(v, int) and not isinstance(v, bool) and v > 0]
                    if got:
                        cause[sid] = list(dict.fromkeys(got))
        except Exception:  # noqa: BLE001 - без строки про сервер
            log.warning("не прочитал тревоги серверов для группы мониторов", exc_info=True)

    for (key, lvl, grp), idxs in by_place.items():
        g = site_group.open_for(groups, key, lvl, grp, now, active)
        new = g is None
        if new:
            _k, label, srv = places[src[idxs[0]][1]]
            g = site_group.new_group(key, lvl, await site_group.label_for(key, label), srv, now)
            first = texts[idxs[0]]
            g.update(first=first.target, kind=first.kind, grp=grp, group_scoped=True)
            groups[g["id"]] = g
        for i in idxs:
            _lvl, cid, mem = src[i]
            for c, mm in [(cid, mem)] + fold.get(i, []):
                member = g["members"].setdefault(str(c), dict(mm))
                if notice := notice_by_check.get((c, g["kind"])):
                    member["notice"] = notice
        g["last"] = now.isoformat()
        for i in idxs:
            grouped[i] = {g["id"]}
        if not new:
            # Новые участники владеют отдельными переходами. Рабочий процесс
            # поправит известный message_id, либо пошлет envelope после сбоя.
            drop.update(idxs)
            quiet.setdefault(g["id"], []).extend(texts[i] for i in idxs)
            g["solo"] = False
        elif len(idxs) > 1:
            g["solo"] = False
            text, full, line = site_group.alert_text(g, base, cause.get(g.get("srv")))
            m = alerts.Msg(text, "sites", g["grp"], kind=g["kind"], target=g["first"],
                           ref="chk:" + ",".join(g["members"]), full=full, line=line)
            m.parts = [p for i in idxs for p in getattr(texts[i], "parts", None) or [texts[i]]]
            if track:
                m.sent_to = []
            swap[idxs[0]] = m
            drop.update(idxs[1:])
            fresh[g["id"]] = m
        else:
            if track:
                texts[idxs[0]].sent_to = []
            fresh[g["id"]] = texts[idxs[0]]

    updates: dict[str, alerts.Msg] = {}
    for gid, messages in quiet.items():
        g = groups[gid]
        text, full, line = site_group.alert_text(g, base, cause.get(g.get("srv")))
        message = alerts.Msg(text, "sites", g.get("grp", ""), kind=g.get("kind", ""),
                             target=g.get("first", ""), ref="chk:" + ",".join(g.get("members") or {}),
                             full=full, line=line)
        message.parts = [part for item in messages for part in getattr(item, "parts", None) or [item]]
        updates[gid] = envelope(message, gid, edit=True)
    for gid, message in fresh.items():
        envelope(message, gid)

    # отбои членов объявленной группы молчат: придет один на всех
    for i, m in enumerate(texts):
        if i in drop or not getattr(m, "recovery", False):
            continue
        obj, ids = alerts._ref_ids(getattr(m, "ref", ""))  # noqa: SLF001
        memberships = [{g["id"] for g in site_group.member_of(groups, c, m.group) if g.get("kind") == m.kind}
                       for c in ids] if obj == "chk" else []
        if memberships and all(memberships):
            drop.add(i)
            grouped[i] = set().union(*memberships)

    def is_ok(c: int) -> bool:
        if c in fails:
            return False
        if c in recs:
            return True
        row = db.get(c)
        return bool(row and row[0] and row[4] == "up" and c not in active)

    backs: dict[str, alerts.Msg] = {}
    for gid, g in list(groups.items()):
        oks = {c: site_group.ok_since(g, c, is_ok(int(c)), now) for c in g.get("members") or {}}
        if g.get("solo"):
            # одиночное сообщение: отбой у него свой, обычный
            if all(v is not None for v in oks.values()):
                groups.pop(gid)
            continue
        good = [c for c, v in oks.items() if v is not None]
        ready = good if len(good) == len(oks) else [c for c in good if now - oks[c] >= site_group.PARTIAL]
        if not ready:
            continue
        mem = g["members"]
        left = [mem[c] for c in mem if c not in ready]
        text = site_group.back_text(g, base, [mem[c]["host"] for c in ready], left)
        m = alerts.Msg(text, "sites", g.get("grp", ""), kind=g.get("kind", ""), target=g.get("first", ""),
                       recovery=True, full=text)
        back = site_group.verb(1, site_group.LVL_BACK.get(g.get("lvl"), "снова отвечают"))
        m.parts = [alerts.Msg(tg_fmt.recovery(html.escape(mem[c]["host"]), back), "sites", g.get("grp", ""),
                              kind=g.get("kind", ""), target=mem[c]["name"], recovery=True) for c in ready]
        for c, part in zip(ready, m.parts):
            notice = notice_by_check.get((int(c), g.get("kind", ""))) or mem[c].get("notice")
            part.notice = {**(notice or _site_notice(Pending("recovery", mem[c]["name"], "up", "", None,
                                                           int(c), None), now)),
                           "phase": "recovery", "level": 0, "members": [],
                           "stream": f"check:{c}:{g.get('kind', '')}",
                           "observed_at": _aware(now).astimezone(timezone.utc).isoformat()}
            if incident_id := part.notice.get("incident_id"):
                part.notice["occurrence"] = f"incident:{incident_id}:recovery"
        if left:
            m.resolves = []  # сообщение группы еще не решено: часть лежит
            for c in ready:
                mem.pop(c, None)
                g["ok"].pop(c, None)
        else:
            m.resolves = [(g.get("kind", ""), g.get("first", ""))] + [(p.kind, p.target) for p in m.parts]
            groups.pop(gid)
        backs[gid] = envelope(m, gid)

    for gid in [k for k, g in groups.items() if site_group.stale(g, now, active)]:
        groups.pop(gid)

    direct = {i: swap.get(i, m) for i, m in enumerate(texts) if i not in drop}
    out = list(direct.values()) + list(updates.values()) + list(backs.values())
    indices = {id(m): i for i, m in enumerate(out)}

    planned = json.loads(json.dumps(groups))

    async def after(finished: set[int], session=None) -> set[int]:
        staged = json.loads(json.dumps(planned))
        failed = {gid for batch in (fresh, updates, backs) for gid, m in batch.items()
                  if indices[id(m)] not in finished}
        for gid in failed:
            if gid in state:
                staged[gid] = json.loads(json.dumps(state[gid]))
            else:
                staged.pop(gid, None)
        for gid, m in fresh.items():
            if gid not in failed and gid in staged:
                sent = list(getattr(m, "sent_to", None) or [])
                if sent:
                    staged[gid]["msgs"] = sent

        async def save(target_session):
            setting = await target_session.get(AppSetting, site_group.STATE_KEY, with_for_update=True)
            current = await site_group.load(target_session)
            # An earlier HTTP result may have populated receipts after this
            # observation snapshot. Ownership must never erase those IDs.
            for gid, group in staged.items():
                receipts = list(group.get("msgs") or [])
                for receipt in (current.get(gid) or {}).get("msgs") or []:
                    if receipt not in receipts:
                        receipts.append(receipt)
                if receipts:
                    group["msgs"] = receipts
            value = json.dumps(staged, ensure_ascii=False) if staged else ""
            if setting is None:
                target_session.add(AppSetting(key=site_group.STATE_KEY, value=value))
            else:
                setting.value = value

        if session is not None:
            await save(session)
        elif staged != state:
            async with session_factory() as own_session:
                await save(own_session)
                await own_session.commit()
        return ({i for i, m in direct.items() if indices[id(m)] in finished and i not in grouped}
                | {i for i, gids in grouped.items() if not gids & failed})

    return out, after


async def tamper_alerts(session_factory, settings: Settings, now: datetime) -> None:
    """Признаки взлома (app/tamper.py): похоже на взлом - алерт, новый сильный признак - еще
    один, признаков не осталось - отбой. Один слабый признак - только строка на главной."""
    pending: list[Pending] = []
    async with session_factory() as session:
        rows = (await session.execute(
            select(Check.id, Check.name, Check.enabled, Check.tamper_state, Check.tamper_sent,
                   Check.probe_local, Check.probe_server_id, Check.probe_bound_at, Check.target,
                   Check.parent_mode, Check.parent_server_id, Check.http_headers)
            .where(Check.type == "http"))).all()
        quiet = False
        for check in rows:
            got = tamper_mod.check_alert(check, now) if check.enabled else None
            if got is None:
                continue
            kind, keep, msg = got
            if not kind:
                # спустилось до одного слабого признака: молча забываем отправленное
                row = await session.get(Check, check.id)
                if row is not None:
                    row.tamper_sent = keep or None
                    quiet = True
                continue
            pending.append(Pending(kind, check.name, "down" if kind == "tamper" else "up", msg, None, check.id,
                                   ("tamper_sent", keep or None)))
        if quiet:
            await session.commit()
    if pending:
        await _send_alerts(session_factory, settings, pending, now)


async def _http_probe_backends(session: AsyncSession) -> dict[bytes, int]:
    servers = await parents_mod.load_servers(session)
    return check_dispatch.known_backends(parents_mod.Index(s for s in servers if s.enabled))


async def run_location_probes(
    session_factory: async_sessionmaker[AsyncSession], settings: Settings
) -> int:
    """Гоняет http-мониторы (с check_locations) через каждую включённую прокси-локацию
    на своей каденции; хранит ПОСЛЕДНИЙ результат по паре (монитор, локация)."""
    now = datetime.now(timezone.utc)
    interval = max(settings.location_probe_interval, 30)
    async with session_factory() as session:
        enabled = list(
            await session.scalars(select(Location).where(Location.enabled.is_(True), Location.monitors.is_(True))
                                  .order_by(Location.id))
        )
        checks = list(
            await session.scalars(
                select(Check).where(
                    Check.enabled.is_(True),
                    Check.check_locations.is_(True),
                    Check.type == "http",
                ).order_by(Check.id)
            )
        )
        existing = {
            (r.check_id, r.location_id): r
            for r in await session.scalars(select(LocationResult))
        }
    if not enabled or not checks:
        return 0

    jobs = [
        (c, loc)
        for c in checks
        for loc in effective_locations(c, enabled)
        if loc.url  # прямые локации (url="") не гоняем — это основная проверка
        and (
            (r := existing.get((c.id, loc.id))) is None
            or (now - _aware(r.checked_at)).total_seconds() >= interval
        )
    ]
    if not jobs:
        return 0

    async with session_factory() as session:
        backends = await _http_probe_backends(session)
    outcomes = await check_dispatch.gather(
        [check_dispatch.Probe(partial(checks_exec.probe_via_proxy, c, loc.url),
                              check_dispatch.http_origin(c.target), interval) for c, loc in jobs],
        settings.check_max_concurrency,
        max(settings.check_jitter_ms, 0) / 1000.0,
        backends,
    )
    async with session_factory() as session:
        for (c, loc), res in zip(jobs, outcomes):
            outcome = (
                res
                if isinstance(res, checks_exec.CheckOutcome)
                else checks_exec.CheckOutcome("down", message=str(res)[:500])
            )
            row = await session.scalar(
                select(LocationResult).where(
                    LocationResult.check_id == c.id,
                    LocationResult.location_id == loc.id,
                )
            )
            if row is None:
                row = LocationResult(check_id=c.id, location_id=loc.id, consecutive_fails=0)
                session.add(row)
            row.status = outcome.status
            row.latency_ms = outcome.latency_ms
            row.message = report_data.nul_free(outcome.message)[:512]
            # у только что созданной строки consecutive_fails ещё None (default=0
            # применяется лишь при flush) → берём (… or 0), иначе None+1 роняет пачку
            row.consecutive_fails = (
                0 if outcome.status in ("up", "degraded")
                else (row.consecutive_fails or 0) + 1
            )
            row.checked_at = now
            # + точка в тайм-серию локации (для графика по локации)
            session.add(
                LocationSample(
                    check_id=c.id,
                    location_id=loc.id,
                    status=outcome.status,
                    latency_ms=outcome.latency_ms,
                    ts=now,
                )
            )
        await session.commit()
    return len(jobs)


async def _forget_stale_locations(session_factory, enabled: list[Location]) -> None:
    """Убирает вердикты локаций, которые монитору больше не назначены.

    Два случая, и оба живые: у монитора сняли галочку «проверять из локаций» —
    тогда прошлое «недоступен из Алматы» висело бы вечно; либо список локаций
    сузили, и результат по убранной точке застыл (видели запись с 4646 сбоями
    подряд по локации, через которую монитор давно не проверяется — включи её
    снова, и панель мгновенно сочла бы это аварией).

    Не выбираем по `loc_alerted IS NOT NULL`: JSON-колонка со значением None
    хранит JSON-null, для SQL это НЕ NULL, и такой запрос находил одни и те же
    строки на каждом тике — сброс крутился каждые 30 секунд впустую.
    """
    async with session_factory() as session:
        checks = list(await session.scalars(select(Check)))
        rows = list(await session.scalars(select(LocationResult)))
    have: dict[int, set[int]] = {}
    for r in rows:
        have.setdefault(r.check_id, set()).add(r.location_id)
    drop: list[tuple[int, int]] = []  # (check_id, location_id) — лишние результаты
    forget: dict[int, bool] = {}       # монитор -> у него больше нет назначенных локаций
    for c in checks:
        want = (
            {loc.id for loc in effective_locations(c, enabled)}
            if c.enabled and c.check_locations
            else set()
        )
        drop += [(c.id, lid) for lid in have.get(c.id, set()) - want]
        if not want and (c.loc_alerted is not None or c.loc_notified is not None or c.loc_partial_since is not None):
            forget[c.id] = True
        elif c.loc_alerted and not (set(c.loc_alerted) & want):
            forget[c.id] = False
    if not drop and not forget:
        return
    async with session_factory() as session:
        for cid, lid in drop:
            await session.execute(
                delete(LocationResult).where(
                    LocationResult.check_id == cid, LocationResult.location_id == lid
                )
            )
        for cid, no_locations in forget.items():
            row = await session.get(Check, cid)
            if row is not None:
                row.loc_alerted = None
                if no_locations:
                    row.loc_notified = None
                    row.loc_partial_since = None
        await session.commit()
    log.info(
        "локации: снято вердиктов %d, удалено устаревших результатов %d",
        len(forget), len(drop),
    )


async def evaluate_location_alerts(
    session_factory: async_sessionmaker[AsyncSession], settings: Settings, now: datetime
) -> None:
    """Алерт о частичной доступности: если монитор доступен из одних локаций и
    НЕ доступен из других — шлём разбивку (откуда работает, откуда нет). При
    возврате к полной доступности — recovery. Полная недоступность отдельно не
    алертится тут (её покрывает основной инцидент)."""
    from app import notification_store
    async with session_factory() as session:
        enabled = list(
            await session.scalars(select(Location).where(Location.enabled.is_(True), Location.monitors.is_(True)))
        )
        checks = list(
            await session.scalars(
                select(Check).where(
                    Check.enabled.is_(True),
                    Check.check_locations.is_(True),
                    Check.type == "http",
                )
            )
        )
        results = {
            (r.check_id, r.location_id): r
            for r in await session.scalars(select(LocationResult))
        }
    await _forget_stale_locations(session_factory, enabled)
    # прокси, который лег целиком, - один алерт про него, а не "недоступен из ..." по каждому сайту
    broken = await _confirm_broken(
        broken_location_ids(enabled, checks, results, min_fails=2), enabled, now
    )

    pending: list = []
    # (check_id, откуда не виден, с какого момента) — новое состояние. Копится
    # отдельно от pending: его надо сохранить независимо от того, ушёл алерт или
    # нет (см. ниже).
    state_updates: list[tuple[int, list[int] | None, datetime | None]] = []
    for c in checks:
        lines: list[str] = []  # строка на локацию: «🟢/🔴 Имя — доступен/недоступен»
        down_ids: list[int] = []
        n_up = n_down = 0
        n_blind = 0  # сломанные прокси, про которые сайту нечего сказать: в отбое не считаются
        thr = max(c.alert_after_failures, 1)  # столько же подряд-сбоев, как для основного алерта
        locations = effective_locations(c, enabled)
        for loc in locations:
            if loc.id in broken:
                # о сломанном прокси - отдельный алерт. Уже объявленную "недоступен отсюда" не
                # трогаем: ни нового алерта, ни ложного "снова доступен отовсюду"
                if c.loc_alerted and loc.id in c.loc_alerted:
                    lines.append(f"🔴 {loc.name} — недоступен")
                    down_ids.append(loc.id)
                    n_down += 1
                else:
                    n_blind += 1
                continue
            if not loc.url:  # прямая = основная проверка
                st, cf = c.last_status, c.consecutive_fails
            else:
                r = results.get((c.id, loc.id))
                st = r.status if r is not None else "unknown"
                cf = r.consecutive_fails if r is not None else 0
            if st in ("up", "degraded"):
                lines.append(f"🟢 {loc.name} — доступен")
                n_up += 1
            elif st == "down":
                # дебаунс: считаем локацию упавшей только после N подряд-сбоев,
                # иначе — транзиент (флап прокси), не двигаем набор и не алертим
                if cf < thr:
                    continue
                lines.append(f"🔴 {loc.name} — недоступен")
                down_ids.append(loc.id)
                n_down += 1
            # unknown (ещё не проверялось) — пропускаем
        down_ids.sort()
        prev = sorted(c.loc_alerted) if c.loc_alerted is not None else None
        # О чём уже уведомили — отдельно от того, что показываем: алерт может быть
        # придержан выдержкой или не доставлен, а интерфейс должен знать правду сразу.
        notified = sorted(c.loc_notified) if c.loc_notified is not None else None

        if n_up and n_down:  # частичная доступность → список локаций с кружками
            # Отсчёт ведём от НАЧАЛА состояния, а не от смены набора: если сперва
            # отвалилась одна точка, а через минуту вторая — сайт всё это время
            # виден не отовсюду, и заново ждать выдержку незачем.
            # _aware: sqlite отдаёт время без зоны, вычитать такое из now нельзя
            since = _aware(c.loc_partial_since) if c.loc_partial_since else now
            if down_ids != prev or c.loc_partial_since is None:
                state_updates.append((c.id, down_ids, since))
            tell = down_ids
            if (now - since).total_seconds() >= _LOC_PARTIAL_SUSTAIN and notified and set(down_ids) - set(notified):
                # Точка поднялась и упала снова, пока сайт не виден из другой: новость, но не на каждый
                # заход мигающего прокси (_NAME_AGAIN_S). Держится дольше - скажем
                async with session_factory() as session:
                    said = await notification_store.members_said(session, f"check:{c.id}:locpart")
                tell = [i for i in down_ids if i in notified or f"location:{i}" not in said
                        or (now - said[f"location:{i}"]).total_seconds() >= _NAME_AGAIN_S]
            if (now - since).total_seconds() >= _LOC_PARTIAL_SUSTAIN and tell != notified:
                pending.append(
                    ("locpart", c.name, "", "\n".join(lines), None, c.id,
                     ("loc_notified", tell), "")
                )
        elif n_up and n_up == len(locations) - n_blind:
            # все точки, которым можно верить, подтвердили, что сайт доступен. Сломанный прокси
            # другой страны отбой не держит: раньше "недоступен из RU" висел, пока не починят KZ
            if prev is not None or c.loc_partial_since is not None:
                state_updates.append((c.id, None, None))
            # Отбой — только по алерту, который действительно был отправлен.
            if notified is not None:
                pending.append(("locrec", c.name, "", "", None, c.id, ("loc_notified", None), ""))
        elif n_down and not n_up and c.loc_partial_since is not None:
            # Не виден ниоткуда: полное падение ведёт основной инцидент, а здесь
            # важно обнулить отсчёт. Точки поднимаются по одной, и без сброса
            # выдержка была бы уже выдержана к моменту, когда встала первая из них —
            # то есть ровно на восстановлении и прилетал бы лишний алерт.
            state_updates.append((c.id, c.loc_alerted, None))

    # Состояние сохраняем ДО отправки и независимо от неё. loc_alerted — это не
    # только дедупликация алерта: на нём держатся счётчик «частично», чип с
    # именем точки в списке и сводка проблемных точек. Раньше оно применялось
    # внутри отправки, а та выходит в самом начале, если канал не настроен ИЛИ
    # алерты приглушены, — и панель молчала о том, что сайт не виден из части
    # точек, хотя все данные у неё были. Приглушить уведомления и ослепить
    # интерфейс — разные вещи.
    if state_updates:
        async with session_factory() as session:
            for check_id, value, since in state_updates:
                row = await session.get(Check, check_id)
                if row is not None:
                    row.loc_alerted = value
                    row.loc_partial_since = since
            await session.commit()

    if pending:
        try:
            await _send_alerts(session_factory, settings, pending, now)
        except Exception:  # noqa: BLE001
            log.exception("ошибка отправки локационных алертов")
    try:
        await _proxy_alerts(session_factory, settings, enabled, checks, results, broken, now)
    except Exception:  # noqa: BLE001
        log.exception("ошибка алерта о сломанном прокси локации")


# Подтверждение "сломан прокси": сам прокси проверяем запросом через него. Отвечает - значит,
# сайты недоступны из той страны по-настоящему (блокировка), и про них нужны обычные алерты.
# Ответ помним 5 минут, чтобы не дергать прокси каждый тик
_PROXY_CONFIRM_TTL = 300
_proxy_confirm: dict[int, tuple[float, bool]] = {}


async def _confirm_broken(suspect: set[int], enabled: list[Location], now: datetime) -> set[int]:
    out: set[int] = set()
    ts = now.timestamp()
    for loc in enabled:
        if loc.id not in suspect:
            _proxy_confirm.pop(loc.id, None)
            continue
        hit = _proxy_confirm.get(loc.id)
        if hit is None or ts - hit[0] >= _PROXY_CONFIRM_TTL:
            ok, _msg, _lat = await checks_exec.test_proxy(loc.url)
            hit = (ts, ok)
            _proxy_confirm[loc.id] = hit
        if not hit[1]:
            out.add(loc.id)
    return out


async def _proxy_alerts(
    session_factory, settings: Settings, enabled: list[Location], checks: list[Check],
    results: dict, broken: set[int], now: datetime,
) -> None:
    """Один алерт "прокси локации не отвечает" после выдержки и отбой, когда заработал.
    Подчиняется правилу "Частичная доступность (локации)": это его алерты он заменяет."""
    async with session_factory() as session:
        raw = await settings_store.get_raw(session, settings_store.LOC_BROKEN_KEY)
        if not broken and raw in (None, "", "{}"):
            return  # все прокси живы и не было - нечего ни слать, ни запоминать
        cfg = await settings_store.get_alert_config(session, settings)
        muted = await settings_store.get_muted(session)
        rule = (await settings_store.get_site_alert_rules(session)).get("locpart") or {}
    try:
        state = json.loads(raw) if raw else {}
    except ValueError:
        state = {}
    names = {loc.id: loc.name for loc in enabled}
    new: dict[str, dict] = {}
    fires: list[tuple[str, str, str]] = []  # (id, текст, полный текст)
    recs: list[tuple[str, str]] = []
    for lid in broken:
        key, cur = str(lid), state.get(str(lid)) or {}
        got = [r for c in checks if (r := results.get((c.id, lid))) is not None and r.status == "down"]
        err = Counter(r.message for r in got).most_common(1)[0][0] if got else ""
        since = cur.get("since") or now.isoformat()
        item = {"since": since, "err": err[:200], "notified": bool(cur.get("notified"))}
        new[key] = item
        if not item["notified"] and (now - datetime.fromisoformat(since)).total_seconds() >= _LOC_PARTIAL_SUSTAIN:
            name = html.escape(names.get(lid, "?"))
            full = (
                f"🧭 Прокси локации «{name}» не отвечает: недоступны все сайты ({len(got)}), "
                f"которые через нее проверяются, а с самой панели часть из них отвечает."
                + (f"\nОшибка: {html.escape(err[:200])}" if err else "")
                + f"\nАлерты «недоступен из {name}» по сайтам не шлются, пока прокси не заработает."
            )
            # коротко: какая локация и ошибка; что алерты по ее сайтам придержаны - в полном тексте
            fires.append((key, tg_fmt.render("🔴🌍", f"<b>{name}</b>", "Не отвечает прокси локации",
                                             [err[:70]] if err else []), full))
    for key, cur in state.items():
        if key in new or not cur.get("notified"):
            continue
        if int(key) in names:
            recs.append((key, tg_fmt.recovery(f"<b>{html.escape(names[int(key)])}</b>", "прокси снова работает")))
        # локацию убрали или выключили - отбой не нужен
    can_send = bool(rule.get("enabled", True)) and not muted and alerts.alerts_enabled(cfg)
    msgs = [alerts.Msg(t, "sites", "", kind="locpart", target=names.get(int(k), ""), recovery=False, full=f)
            for k, t, f in fires]
    msgs += [alerts.Msg(t, "sites", "", kind="locpart", target=names.get(int(k), ""), recovery=True)
             for k, t in recs]
    for (key, _text, _full), message in zip(fires, msgs):
        message.notice = {"stream": f"location:{key}:proxy", "phase": "fire", "members": [], "level": 2,
                          "closed": True,  # локацию выключали: о ней забыли молча, лента осталась открытой
                          "observed_at": _aware(now).astimezone(timezone.utc).isoformat(),
                          "since": new[key]["since"]}
    for (key, _text), message in zip(recs, msgs[len(fires):]):
        message.notice = {"stream": f"location:{key}:proxy", "phase": "recovery", "members": [], "level": 0,
                          "observed_at": _aware(now).astimezone(timezone.utc).isoformat(),
                          "since": state[key]["since"]}
    accepted: set[int] = set()

    async def admitted(session):
        queued = {key: dict(value) for key, value in new.items()}
        for key, _text, _full in fires:
            queued[key]["notified"] = True
        await session.merge(AppSetting(key=settings_store.LOC_BROKEN_KEY, value=json.dumps(queued)))

    delivered = bool(msgs) and can_send and await alerts.dispatch(
        cfg, True, msgs, int(cfg.get("flood_threshold", 6)), parse_mode="HTML",
        session_factory=session_factory, accepted=accepted, on_accept=admitted, now=now,
    )
    if delivered or len(accepted) == len(msgs) and msgs:
        for key, _t, _f in fires:
            new[key]["notified"] = True
    else:
        for key, _t in recs:  # отбой не дошел - попробуем на следующем тике
            new[key] = state[key]
    if new != state and not accepted:
        async with session_factory() as session:
            await settings_store.set_raw(session, settings_store.LOC_BROKEN_KEY, json.dumps(new))


_SRV_LABEL = {
    "offline": "на связи", "cpu": "CPU", "mem": "RAM", "disk": "диск",
    "temp": "температура", "throttle": "троттлинг", "cpu_cap": "частота CPU",
    "conntrack": "conntrack", "disktemp": "температура диска",
    "db_conn": "коннекты СУБД",
    "backup_missing": "бэкап", "backup_failed": "бэкап", "backup_stale": "свежесть бэкапа",
    "backup_dump": "дамп СУБД", "backup_dump_space": "место под дампы",
    "backup_cron": "дамп-CronJob", "backup_custom": "свой бэкап", "clock": "время", "dns": "DNS",
    "kube_expiry": "сроки Kubernetes", "flux_down": "доставка Flux", "flux_stale": "репозиторий чартов",
    "kube_pod": "поды kubernetes",
    "kube_cron": "CronJob kubernetes",
    "web_5xx": "ошибки 5xx",
    "disk_health": "диски",
    "fs_readonly": "запись на раздел",
    "inode": "inode",
    "disk_forecast": "прогноз заполнения",
    "windows_service": "службы Windows",
    "units": "юниты systemd",
    "cpu_spin": "процессы в пустом цикле",
    "mem_limit": "у лимита памяти",
    "backup_growth": "прирост бэкапа",
    "docker_sock": "docker-сокет у внешнего прокси",
    "docker_risk": "контейнеры с ключами от хоста",
    "access_risk": "второй root или пустой пароль",
    "exposed": "открытые в интернет сервисы",
    "cf_realip": "обход белых списков подменой заголовка",
    "pressure": "давление на ресурсы",
    "net_health": "сеть ноды",
    "link": "связь между серверами",
    "gre_down": "GRE до панели",
    uncollected.KIND: "данные с сервера",
    "traffic": "трафик",
    "kube_node": "ноды kubernetes",
    "backup_restore": "проверка восстановления",
    "gpu": "GPU",
    "gpu_heat": "перегрев GPU",
    "llm": "LLM-сервисы",
    "qdrant": "Qdrant",
    "queue_stuck": "очереди",
    "queue_failed": "упавшие задачи",
}

# Единицы пороговых метрик. Нужны отбою: голое «снова в норме» не отвечает на
# первый вопрос инженера — сколько освободилось. Показываем «диск снова в норме:
# 82% (было 90%)», где «было» — значение на момент срабатывания.
_SRV_UNIT = {"cpu_cap": " МГц", "cpu": "%", "mem": "%", "disk": "%", "inode": "%", "conntrack": "%", "db_conn": "%",
             "temp": "°C", "disktemp": "°C"}


# Поды, которые контроллер ОБЯЗАН держать живыми. Поды Job/CronJob сюда не берём: они
# на то и одноразовые, а их ImagePullBackOff - обычный мусор отработавших кронов (на
# stats-dev таких 19 штук). Поды без контроллера - ручные, их никто не поднимет.
_POD_OWNERS = frozenset({"Deployment", "StatefulSet", "ReplicaSet", "DaemonSet"})
_POD_FINISHED = frozenset({"Succeeded", "Failed"})


_POD_NEED = {"ns", "name", "ctrl", "phase", "ready"}  # без них о поде не судить (app/unobserved.py)


def kube_bad_pods(rep: dict) -> list[dict]:
    """Поды, которые должны работать и не работают: не поднялись, падают в цикле или
    работают, но не готовы. Выдержка (alert_sustain_seconds) отсекает обычный выкат:
    новый под несколько минут не готов, и это не авария."""
    out = []
    for p in podnames.inventory(rep):
        if p.get("owner") not in _POD_OWNERS or p.get("phase") in _POD_FINISHED or unobserved.lost(p) & _POD_NEED:
            continue
        # ready is False, а не falsy: агент, который поля не шлёт, иначе дал бы алерт
        # про каждый работающий под
        if p.get("phase") == "Running" and p.get("ready") is not False:
            continue
        out.append(p)
    return out


def bad_pods_text(pods: list[dict], limit: int = 4) -> str:
    """«default/postgres-0 (CrashLoopBackOff, 83 рестарта), и ещё 2». Причина обязательна:
    CreateContainerConfigError и ImagePullBackOff чинятся совершенно по-разному."""
    items = []
    for p in pods[:limit]:
        why = p.get("reason") or p.get("phase") or "?"
        if p.get("msg"):
            # почему не встает в расписание (агент 2.26): "0/3 nodes are available: ..."
            why += ": " + str(p["msg"])[:140]
        restarts = int(p.get("restarts") or 0)
        tail = f", {restarts} {_plural(restarts, 'рестарт', 'рестарта', 'рестартов')}" if restarts >= 5 else ""
        items.append(f"{p.get('ns', '?')}/{p.get('name', '?')} ({why}{tail})")
    if len(pods) > limit:
        items.append(f"и ещё {len(pods) - limit}")
    return ", ".join(items)


def _recovery_detail(key: str, st: dict, ctx: dict) -> str:
    """Текст отбоя порогового алерта. Прежнее значение берём из alert_state
    («<тип>_val», кладётся вместе с самим срабатыванием); если его нет — алерт
    объявлен ещё старой версией, тогда показываем хотя бы текущее."""
    if key == "web_5xx":
        return "ошибок 5xx нет уже час, доля ниже порога"
    if key == "disk_health":
        return "диски снова в порядке: RAID собран, неисправных и пропавших дисков нет"
    if key == fs_readonly.KIND:
        return fs_readonly.recovery_text(ctx.get("back") or [])
    if key == "gpu":
        return "GPU снова в порядке: драйвер отвечает, все карты на месте, свежих ошибок Xid нет"
    if key == "gpu_heat":
        return "GPU остыли, замедления из-за температуры нет"
    if key == "qdrant":
        return "Qdrant снова в порядке"
    if key == "windows_service":
        return "выбранные службы Windows снова работают"
    if key == "llm":
        return "LLM-сервисы снова отвечают"
    if key == "queue_stuck":
        return "очереди снова разбираются"
    if key == "queue_failed":
        return "задачи больше не падают пачками: за час упало меньше половины порога"
    if key == "workers":
        return "воркеры снова работают"
    if key == "cron_stuck":
        return "кроны больше не наслаиваются и не висят"
    if key == "log_errors":
        return "ошибок в логах снова обычно: за час меньше половины порога"
    if key == "gitlab":
        return "GitLab в порядке: патчи стоят, остановки пройдены, автообновление и фоновые миграции не стоят"
    if key == "autoban":
        return "автобан снова в порядке: свои адреса не банит, баны держатся, лавины нет"
    if key == "fpm":
        return "PHP-FPM снова в норме: запросы не ждут воркеров и не убиваются по таймауту, воркеры не падают"
    if key == "vpn_torrent":
        return "клиенты VPN больше не похожи на торрент: сотен пиров на высоких портах нет"
    if key == uncollected.KIND:
        return uncollected.recovery_text(ctx)
    if key == "gre_down":
        return "GRE до панели снова работает: агент ходит в панель через туннель"
    if key == "vpn_heavy":
        return "клиенты VPN больше не качают помногу: за 3 часа меньше половины порога"
    if key == "disk_forecast":
        return "диски больше не грозят заполниться в ближайшие дни: рост замедлился или место освободили"
    if key == "units":
        return "упавших юнитов больше нет"
    if key == "cpu_spin":
        return "процессов, крутивших CPU вхолостую, больше нет"
    if key == "backup_growth":
        return "прирост бэкапа снова обычный"
    if key == "docker_sock":
        return "внешний прокси больше не держит docker-сокет"
    if key == "docker_risk":
        return "контейнеров с ключами от хоста больше нет"
    if key == "flux_stale":
        return "репозиторий чартов снова отвечает"
    if key == "kube_cron":
        return "CronJob кластера снова отрабатывают"
    if key == "exposed":
        if ctx.get("own"):
            return ("проверка шла с адреса панели, а файрвол ноды может пускать панель и закрывать "
                    "порты для остальных: по такой проверке панель больше не алертит, нужна "
                    "локация-прокси в другой сети")
        return "опасных и служебных портов, открытых в интернет, больше нет"
    if key == "pressure":
        return "сервер снова дышит: процессы не ждут память и диск, зависших нет"
    if key == "net_health":
        return "сеть ноды снова в порядке: потерь, переполнений и ошибок нет"
    if key == "link":
        return "связь с другими серверами снова в порядке"
    if key == "traffic":
        return "трафик снова в пределах лимита тарифа"
    if key == "kube_node":
        return "ноды кластера снова Ready, давления нет"
    if key == "mem_leak":
        return "память больше не растет день за днем"
    if key == "mem_limit":
        return "контейнеры и поды больше не упираются в свой лимит памяти"
    if key == "listen_gone":
        return "пропавшие порты снова слушаются или сняты с наблюдения"
    if key == "disk_slow":
        return "задержка диска снова в норме"
    if key == "backup_transfer":
        return "просадка скорости бэкапа больше не наблюдается"
    if key == "web_cert":
        return "сертификаты веб-серверов снова в сроке"
    if key == "web_config":
        return "конфиги веб-серверов снова проходят проверку"
    if key == "cf_realip":
        return ("белые списки больше не обходятся подменой заголовка: порт закрыт для всех, кроме "
                "Cloudflare, или веб-сервер верит заголовку только от него")
    if key == "webfiles":
        return "признаков взлома в файлах сайтов больше нет"
    if key == "db_health":
        return "базы снова в порядке: реплики догнали, долгих транзакций и блокировок нет"
    if key == "ssh_risk":
        return "SSH больше не пускает root по паролю, перебора без защиты нет"
    if key == "access_risk":
        return "второго root и учеток с пустым паролем больше нет"
    if key in ("kube_restarts", "docker_restarts"):
        # "частых перезапусков нет" при 45 за сутки противоречило счетчику: перезапуски
        # прекратились, а сутки еще помнят. Число - по объявленному
        n = _restarts_day(st, key)
        what = "поды" if key == "kube_restarts" else "контейнеры"
        return f"{what} больше не перезапускаются" + (f" (за сутки было {n})" if n else "")
    if key == "backup_restore":
        return "проверка восстановления снова проходит: файлы и дампы из снапшота читаются"
    label = _SRV_LABEL[key]
    unit, val = _SRV_UNIT.get(key), ctx.get("value")
    if not unit or val is None:
        return f"снова в норме ({label})"
    was = st.get(f"{key}_val")
    return f"{label} снова в норме: {val}{unit}" + (
        f" (было {was}{unit})" if was is not None else ""
    )


def _restarts_day(st: dict, key: str) -> int:
    """Сколько перезапусков за сутки у объявленного в алерте (по sig: ворклоад или контейнер)."""
    told = {podnames.pod_key(str(k)) for k in (st.get(f"{key}_told") or st.get(f"{key}_sig") or [])}
    now = datetime.now(timezone.utc)
    rst = st.get("restarts") if isinstance(st.get("restarts"), dict) else {}
    return sum(srv_restarts.count(cs, now)[0] for k, cs in rst.items()
               if isinstance(cs, dict) and podnames.pod_key(str(k)) in told)


def _recovery_short(key: str, st: dict, ctx: dict, s=None) -> str:
    """Отбой одной строкой для чата: "диск снова в норме, 82%". Полный (_recovery_detail) - про
    то же подробно, он остается для старых шаблонов."""
    if key in ("backup_dump", "backup_dump_space") and paused_dump_targets(getattr(s, "last_report", None) or {}):
        return "для остановленных баз контроль свежести дампов приостановлен"
    if key == "exposed" and ctx.get("own"):
        return "больше не алертим: проверка шла с адреса панели, нужна локация в другой сети"
    if key == "backup_missing" and getattr(s, "backup_not_required", False):
        return "бэкап больше не требуется"
    if key == "docker_risk" and ctx.get("pending"):
        return "ранее подтвержденных контейнеров с root на хосте больше нет"
    if key in ("kube_restarts", "docker_restarts"):
        # "частых перезапусков нет" при 45 за сутки противоречило счетчику: перезапуски
        # прекратились, а сутки их еще помнят. Число - по объявленному
        n = _restarts_day(st, key)
        what = "поды" if key == "kube_restarts" else "контейнеры"
        return f"{what} больше не перезапускаются" + (f" (за сутки было {n})" if n else "")
    if key == uncollected.KIND and ctx.get("was") == [uncollected.FIELDS]:
        return uncollected.recovery_text(ctx)
    rec = srv_short.RECOVERY.get(key) or f"{_SRV_LABEL.get(key, key)} снова в норме"
    if ctx.get("_below_crit"):
        rec = f"{_SRV_LABEL.get(key, key)} ниже критичного порога"  # до нормы еще далеко
    unit, val = _SRV_UNIT.get(key), ctx.get("value")
    return f"{rec}, {val}{unit}" if unit and val is not None else rec

# Тепловой троттлинг: алертим только на УСТОЙЧИВЫЙ (недоохлаждение), а не на
# одиночные микро-спайки счётчика. Интервал засчитывается, лишь если ядро горячее
# (≥ FLOOR °C — троттлинг при 49-77°C это не тепловая проблема), и нужно ≥ STREAK
# таких интервалов подряд, чтобы отправить алерт.
_THROTTLE_TEMP_FLOOR = 80.0  # °C: ниже — «холодный» троттлинг из счётчика = шум
_THROTTLE_MIN_STREAK = 3  # интервалов подряд с реальным троттлингом до алерта
# Отбой троттлинга - только после стольких секунд без горячего троттлинга. Под нагрузкой
# счетчик ядра растет рывками: интервал с нулем посреди перегрева давал "снова в норме", а
# следующие три горячих - новый алерт. Заход внутри выдержки - та же история, без сообщения.
_THROTTLE_CALM_S = 900
# Частота CPU занижена (cpu_cap): питание или BMC урезали процессор (сервер потерял второй ввод
# питания - минимальная частота вместо пиковой часами), а тепловой троттлинг молчит: счетчик 0,
# CPU холодный. Беда - процессор занят, а частота сидит на половине пика ноды и ниже. Пик учим по
# отчетам (alert_state "cpu_cap_peak"). На недельной истории парка такое без беды держалось не
# дольше 10 минут: простаивающее железо сидит на минимальной частоте при CPU ~1% (отсекает
# порог загрузки), у VM частота постоянная
_CPU_CAP_LOAD = 30  # % CPU: ниже - простой, низкая частота там штатная
_CPU_CAP_RATIO = 0.5  # частота не выше этой доли пика
_CPU_CAP_HOLD_S = 20 * 60  # столько подряд до алерта
_CPU_CAP_NEAR = 0.9  # частота у пика: пик еще достижим
_CPU_CAP_RELEARN_S = 30 * 86400  # у пика не была столько - учим пик заново (заменили железо)
_CPU_CAP_TOUCH_S = 3600  # отметку "была у пика" обновляем не чаще, чтобы не писать состояние каждый тик


def _cpu_cap_peak(prev, freq: float, now: datetime, hold: bool = False) -> dict:
    """Пик частоты ноды для cpu_cap: {"mhz": пик, "at": когда частота последний раз была у пика}.
    Растет с каждым отчетом выше. Не была у пика _CPU_CAP_RELEARN_S - учим заново с текущей, но не
    пока висит алерт (hold): месяц урезания, которое ждет блок питания, не делает 800 МГц нормой."""
    mhz = prev.get("mhz") if isinstance(prev, dict) else None
    at = _parse_iso(str(prev.get("at") or "")) if isinstance(prev, dict) else None
    cur = round(freq)
    if (not isinstance(mhz, (int, float)) or mhz <= 0 or at is None or cur > mhz
            or (not hold and (now - at).total_seconds() > _CPU_CAP_RELEARN_S)):
        return {"mhz": cur, "at": now.isoformat()}
    if freq >= _CPU_CAP_NEAR * mhz and (now - at).total_seconds() >= _CPU_CAP_TOUCH_S:
        return {"mhz": mhz, "at": now.isoformat()}
    return prev


# Дебаунс «мгновенных» метрик (CPU/RAM/темп/conntrack/темп диска): алертим, только
# если превышение ДЕРЖИТСЯ дольше alert_sustain_seconds (по умолч. 15 мин). Считаем
# ПО ВРЕМЕНИ (а не по тикам) — устойчиво к частоте отчётов/тиков: запоминаем момент
# начала «жарки» ({тип}_since), сбрасываем как только метрика вернулась в норму или
# сервер оффлайн (данные протухли). Одиночные спайки «моргнуло и прошло» не шлём.
_SUSTAIN_DEFAULT = 900
# Сколько должна продержаться частичная доступность, прежде чем о ней сообщать.
# Точки проверки ходят каждая на своей каденции, поэтому сайт, поднявшийся после
# падения, какое-то время виден из одних и не виден из других — это фаза
# восстановления, а не проблема с регионом. Без выдержки каждое восстановление
# давало лишнюю пару «недоступен из N» + «снова доступен отовсюду».
_LOC_PARTIAL_SUSTAIN = 300

# Как назвать истекающую сущность в алерте. Путь к файлу инженеру мало что говорит,
# пока не сказано, что именно этот файл держит.
_KUBE_KIND = {
    "cluster-cert": "сертификат control-plane",
    "kubeconfig": "kubeconfig",
    "kubelet-cert": "сертификат kubelet",
    "flux-token": "токен Flux в секрете",
    "secret-cert": "TLS-сертификат в секрете",
}

# Что делать — отдельно для «ещё не истёк» и «уже истёк». Одной короткой строкой:
# алерт без действия бесполезен, но и объяснять в нём, почему кластер ещё жив, тоже
# не нужно — за этим идут в панель, а в сообщении важны срок и следующий шаг.
_KUBE_ADVICE = {
    ("cluster-cert", False): "перевыпустите заранее",
    ("cluster-cert", True): "перевыпускайте: control-plane не переживёт рестарт",
    ("kubeconfig", False): "перевыпустите",
    ("kubeconfig", True): "этим файлом в кластер уже не зайти — перевыпустите",
    ("kubelet-cert", False): "должен ротироваться сам: если дата близко, ротация встала",
    ("kubelet-cert", True): "нода отвалится от кластера — чините kubelet",
    ("flux-token", False): "выпустите новый токен и обновите секрет",
    ("flux-token", True): "Flux уже не тянет изменения — новый токен в секрет",
    # До срока совета нет: "обновите до этой даты" повторяло саму дату и только
    # удлиняло сообщение.
    ("secret-cert", False): "",
    # Прежний текст обещал поломку «при рестарте пода» — неправда для главного
    # случая: секрет из ingress/gateway контроллер читает сам и отдаёт клиентам
    # как есть, поэтому браузер ругается сразу, задолго до всякого рестарта.
    ("secret-cert", True): "TLS уже не проходит проверку — обновите или удалите",
}
# Ready=False с этими причинами — не поломка, а работа: Flux тянет артефакт или
# докатывает релиз. Алертить на них — гарантированно приучить игнорировать канал.
_FLUX_TRANSIENT = frozenset({"Progressing", "Reconciling", "ProgressingWithRetry", "Unknown"})

# Причина отказа Flux по-русски и куда смотреть. Английский reason сам по себе инженеру
# мало что даёт: «InstallFailed» не говорит, чинить чарт, кластер или права. Пары
# (что случилось, где смотреть) собраны по тому, что реально прилетало с парка.
_FLUX_REASON = {
    "GitOperationFailed": ("не удается получить изменения из Git",
                           "проверьте доступность Git и ошибку источника"),
    "AuthenticationFailed": ("отказ в доступе к источнику",
                             "проверьте секрет с доступом у источника"),
    "InstallFailed": ("Helm не смог поставить релиз", "kubectl -n {ns} get pods"),
    "UpgradeFailed": ("Helm не смог обновить релиз", "kubectl -n {ns} get pods"),
    "TestFailed": ("тесты чарта не прошли", "kubectl -n {ns} get pods"),
    "RemediationFailed": ("откат после неудачного выката тоже не удался",
                          "kubectl -n {ns} get helmrelease {name}"),
    "HealthCheckFailed": ("ресурсы не поднялись после выката",
                          "kubectl -n {ns} describe kustomization {name}"),
    "BuildFailed": ("не собираются манифесты", "проверьте kustomization в репозитории"),
    "ArtifactFailed": ("не смог скачать артефакт источника",
                       "kubectl -n {ns} get gitrepositories,ocirepositories"),
    "ReconciliationFailed": ("не смог применить изменения в кластер",
                             "kubectl -n {ns} describe kustomization {name}"),
    "DependencyNotReady": ("ждёт другую сборку", ""),
    "PostRenderingFailed": ("не отработал post-renderer", "проверьте патчи релиза"),
}

# Преамбулы, которые Flux ставит перед собственно причиной. Они уже сказаны в
# заголовке алерта («Helm не смог обновить релиз») и в строке с именем ресурса,
# поэтому в тексте это просто шум, съедающий место до сути.
_FLUX_STRIP = (
    re.compile(r"^Helm (?:install|upgrade|uninstall|rollback) failed for release \S+ "
               r"with chart \S+:\s*"),
    re.compile(r"^health check failed after [\d.]+[a-z]*s:\s*"),
    re.compile(r"^failed early due to stalled resources:\s*"),
    re.compile(r"^failed to checkout and determine revision:\s*"),
    re.compile(r"^unable to clone [^:]*:\s*"),
    re.compile(r"^reconciliation failed:\s*"),
)

# «[Job/demo-cluster-prod/demo-cluster-migrations status: 'Failed']» — так Flux называет объект,
# который не поднялся. Человеку нужнее «Job demo-cluster-migrations: Failed».
_FLUX_OBJ = re.compile(r"\[(\w+)/[^/\]]+/([^\s\]]+) status: '([^']+)'\]")


# Подсказка по тексту ошибки. reason у источников бывает общий ("Failed"), и по нему не понять,
# что чинить: 07.10.2026 HelmRepository cert-manager на двух РФ-нодах упал с "dial tcp
# 8.6.112.0:443: i/o timeout", и алерт пришел без единого слова о причине. Побеждает первое
# совпадение, поэтому узкие образцы стоят выше общих.
_FLUX_MSG_HINTS = (
    # Cloudflare отдает российским резолверам эти адреса, а из РФ они недоступны
    (re.compile(r"dial tcp (?:8\.6\.112|8\.47\.69)\.\d+:\d+"),
     "это адреса Cloudflare, из РФ они недоступны: переведите источник на OCI вне Cloudflare "
     "(чарты cert-manager - oci://quay.io/jetstack/charts)"),
    (re.compile(r"no such host"), "имя источника не резолвится на ноде, проверьте DNS"),
    (re.compile(r"\b(?:401|403)\b|unauthorized|authentication required|access denied", re.I),
     "источник отказал в доступе, проверьте токен в секрете источника"),
    (re.compile(r"x509|certificate", re.I), "не прошла проверка TLS-сертификата источника"),
    (re.compile(r"i/o timeout|connection timed out|connection refused|context deadline exceeded", re.I),
     "источник не отвечает с ноды: проверьте, открыт ли он из этой сети"),
)


def _flux_msg_hint(msg: str) -> str:
    """Что делать, судя по тексту ошибки Flux. Пусто, если текст ни на что не похож."""
    for rx, hint in _FLUX_MSG_HINTS:
        if rx.search(msg or ""):
            return hint
    return ""


def _flux_detail(msg: str, limit: int = 150) -> str:
    """Сообщение Flux без преамбул, обрезанное ПО ГРАНИЦЕ СЛОВА.

    Резать вслепую нельзя: в ленте висело «would exceed context de.» — обрывок,
    похожий на опечатку и не объясняющий ничего."""
    msg = " ".join((msg or "").split())
    changed = True
    while changed:  # преамбулы бывают вложены одна в другую
        changed = False
        for pat in _FLUX_STRIP:
            new = pat.sub("", msg)
            if new != msg:
                msg, changed = new, True
    msg = _FLUX_OBJ.sub(lambda m: f"{m.group(1)} {m.group(2)}: {m.group(3)}", msg)
    if len(msg) <= limit:
        return msg
    cut = msg[:limit].rsplit(" ", 1)[0]
    return (cut or msg[:limit]) + "…"
# Сколько молчания СВЕРХ offline_after нужно для алерта (в интерфейсе нода посереет
# сразу, а в Telegram уйдёт только устойчивый обрыв). 3 минуты = 12 пропущенных
# отчётов подряд: разовая перегрузка канала столько не держится.
_OFFLINE_ALERT_EXTRA = 180
# Нода ходит к панели через ретранслятор (relay_via_id): путь длиннее и за DPI рвется чаще, отчет
# опаздывает на минуту-другую. Две такие ноды "недоступны" одним тиком и через полминуты обе
# снова на связи - это опоздание, а не беда
_OFFLINE_RELAY_EXTRA = 180


def offline_extra(s, quick: bool = False) -> int:
    """Выдержка алерта "недоступен" сверх offline_after. quick - в последнем отчете кончалась
    память (mem_starve.on_edge): молчание - не перегруженный канал, а встающий сервер, ждать
    лишние три минуты незачем."""
    return (0 if quick else _OFFLINE_ALERT_EXTRA) + (_OFFLINE_RELAY_EXTRA if getattr(s, "relay_via_id", None) else 0)


# Замолчали разом больше _GAP_SHARE нод (не меньше _GAP_MIN): это не беда на нодах, а сбой приема
# отчетов на стороне панели (backend лежит, висит на миграции, рестартится, сеть панели). Вместо
# "недоступен" по всему парку и потом отбоев - одно сообщение. Отметка - в памяти планировщика
_GAP_MIN = 5
_GAP_SHARE = 0.6
_GAP_SPAN = 900  # сбой приема обрывает отчеты у всех сразу, а не у одного утром и у другого вечером
_GAP_WITH = 120  # замолчал вместе с родителем: последний отчет не позже его последнего на столько
_gap_said: dict[str, object] = {}
# Прием ожил, а отчеты возвращаются не разом (агент шлет раз в 15 с и реже): столько после сбоя новых
# "недоступен" не шлем, как после старта панели. Скрыть лежащий сервер частыми сбоями пауза не может:
# сбой считается с 210 с молчания (30 с и _OFFLINE_ALERT_EXTRA), до следующего она всегда кончается
_GAP_AFTER = _START_GRACE_SECONDS


def _gap_after(now: datetime) -> bool:
    back = _gap_said.get("back")
    return isinstance(back, datetime) and 0 <= (now - back).total_seconds() < _GAP_AFTER


def ingest_gap(servers, now: datetime, expected: set[int] | frozenset[int] = frozenset(),
               behind: set[int] | frozenset[int] = frozenset(), said_at: datetime | None = None) -> tuple[int, int]:
    """(сколько нод замолчали дольше выдержки и еще не объявлены, сколько всего было на связи);
    первое 0 - массового молчания нет. Замолчать должны в одном окне _GAP_SPAN.
    expected - чье молчание и так не алертится (заглушено, снуз, обслуживание): о приеме отчетов оно не
    говорит. behind - стоящие за молчащим родителем: одни они сбоем приема не считаются (умер
    гипервизор), но замолчавшие вместе с большинством остальных - он и есть.
    said_at - когда о сбое уже сказали: до его конца окно не нужно, иначе беда рассыпалась бы на
    "недоступен" по каждому, и заглушенные посреди сбоя из счета не уходят: прием от этого не ожил."""
    talking = 0
    since: list[tuple[float, bool]] = []
    by_id = {s.id: s for s in servers if s.id is not None} if behind else {}
    for s in servers:
        if s.last_seen is None:
            continue
        # стоящий за молчащим замолчал вместе с ним: своя выдержка ему не нужна, она бывает длиннее
        # родительской, и о родителях успели бы написать по одному
        kid = bool(behind) and s.id in behind
        parent = by_id.get(s.parent_id) if kid else None
        with_it = parent is not None and parent.last_seen is not None and (
            _aware(s.last_seen) - _aware(parent.last_seen)).total_seconds() <= _GAP_WITH
        if seen_online(s, now) and not with_it:
            talking += 1
            continue
        wait = max(s.offline_after_seconds, 30) + offline_extra(s)
        if expected and s.id in expected and (said_at is None or (_aware(said_at) - _aware(s.last_seen)).total_seconds()
                                 > wait + _GAP_SPAN):
            continue  # молчал еще до сбоя
        silent = (now - _aware(s.last_seen)).total_seconds()
        if not int((s.alert_state or {}).get("offline", 0) or 0) and (silent > wait or kid):
            since.append((silent, kid))
    total = len(since) + talking
    if said_at is not None:
        return (len(since), total) if len(since) >= _GAP_MIN and len(since) > total * _GAP_SHARE else (0, total)
    roots = sum(not kid for _, kid in since)
    best = 0
    for x, _ in since:
        near = [kid for y, kid in since if x <= y <= x + _GAP_SPAN]
        own = len(near) - sum(near)
        if own > (roots + talking) * _GAP_SHARE and (own > 1 or len(near) == own):
            best = max(best, len(near))
    return (best if best >= _GAP_MIN and best > total * _GAP_SHARE else 0), total

# Отбой "снова на связи" ждет, пока лежавшие из-за сервера мониторы проверят после его
# возврата (интервал обычно минута), чтобы назвать поднявшиеся одним сообщением
_KIDS_WAIT = 180
# подпись мониторов по виду в сообщении про сервер
_KID_LABEL = {"http": "сайты", "tcp_port": "порты", "cert": "сертификаты", "dns": "DNS", "push": "push"}
# Что поднимается вместе с сервером и в первые минуты после включения еще не встало: юниты,
# контейнеры, поды, воркеры, базы, очереди, сеть до соседей. Пока идет прогрев (app/boot_warmup.py),
# их новые беды молчат. Диски, бэкапы, сроки и доступы от загрузки не зависят - их не держим
_BOOT_HOLD = frozenset({
    "windows_service",
    "units", "kube_pod", "kube_node", "kube_restarts", "docker_restarts", "flux_down", "flux_stale",
    "workers", "fpm", "cron_stuck", "log_errors", "queue_stuck", "queue_failed", "db_conn", "db_health",
    "web_5xx", "listen_gone", "link", "net_health", "dns", "llm", "gpu", "pressure", "cpu", "mem",
})

# Docker-контейнеры. Crash-loop: сколько РАЗ RestartCount должен вырасти за окно,
# чтобы счесть «постоянно ребутается» (одиночный рестарт при деплое не в счёт).
# «Упал»: алертим только у контейнеров с restart-policy — намеренно остановленные
# и one-shot (policy=no) не трогаем, это и есть защита от ложных срабатываний.
_DOCKER_LOOP_WINDOW = 900  # сек: окно подсчёта рестартов (15 мин)
_DOCKER_LOOP_MIN = 3  # приростов RestartCount за окно → crash-loop
_DOCKER_RESTART_POLICIES = frozenset({"always", "unless-stopped", "on-failure"})
_DOCKER_DOWN_STATES = frozenset({"exited", "dead"})
# С какими кодами контейнер обычно выходит по docker stop: 0 - сам корректно завершился по
# SIGTERM, 143 - убит SIGTERM, 137 - добит SIGKILL после таймаута остановки
_DOCKER_STOP_CODES = frozenset({0, 137, 143})
_EXITED_RE = re.compile(r"^Exited \((-?\d+)\)")


def docker_exit_code(c: dict) -> int | None:
    """Код выхода остановленного контейнера: поле агента (2.22) или строка статуса docker
    ("Exited (0) 17 minutes ago")."""
    if isinstance(c.get("exit"), int):
        return c["exit"]
    m = _EXITED_RE.match(str(c.get("status") or ""))
    return int(m.group(1)) if m else None


def docker_down_why(c: dict) -> str | None:
    """Почему лежащий контейнер - авария (текст для алерта), или None, если это не авария.

    docker stop не снимает restart-policy, поэтому "не работает при policy=always" само по себе
    не авария: упавший контейнер с такой политикой докер поднимает сам за секунды. Долго лежать
    он может, если его остановили руками (разработчик погасил воркеры на время работы, а панель
    подняла тревогу) или если докер не смог его запустить - причину докер
    пишет в State.Error, агент 2.22 отдает ее в err. У on-failure:N - еще когда кончились
    перезапуски. Контейнеры без restart-policy (one-shot, policy=no) не трогаем вовсе."""
    state = (c.get("state") or "").lower()
    policy = (c.get("policy") or "").lower()
    if policy not in _DOCKER_RESTART_POLICIES:
        return None
    err = str(c.get("err") or "").strip()
    # created с ошибкой: compose up не смог его запустить (порт занят, нет каталога для mount)
    if state not in _DOCKER_DOWN_STATES and not (state == "created" and err):
        return None
    if state == "dead":
        return "состояние dead: докер не смог его остановить или убрать"
    if err:
        return f"докер не смог его запустить: {err}"
    code = docker_exit_code(c)
    if policy == "on-failure" and code == 0:
        return None  # отработал и вышел сам: on-failure перезапускает только после ошибки
    if "exit" in c:
        # Агент 2.22+ видит State.Error, и ее нет. При always/unless-stopped это остановка
        # руками; при on-failure тоже, пока перезапуски не кончились: иначе докер поднимал бы его.
        mx, rc = int(c.get("max_retry") or 0), int(c.get("restarts") or 0)
        if policy == "on-failure" and mx and rc >= mx:
            oom = ", убит OOM" if c.get("oom") else ""
            return f"перезапуски кончились ({rc} из {mx}), код выхода {code}{oom}"
        return None
    # агент старше 2.22: ошибку запуска не видно, судим по коду выхода
    if code in _DOCKER_STOP_CODES:
        return None
    return f"остановился с кодом {code}" if code is not None else "не работает"

# Бэкап считается «не свежим», если последний успешный прогон старше этого порога.
# Бэкапы обычно ежедневные → 2 дня = ≥2 пропуска подряд, это уже требует внимания.
_BACKUP_STALE_SECONDS = 2 * 86400
# «бэкап не настроен» — не инцидент, а задача «на сделать»: даём сутки и на настройку
# новой ноды, и на переконфигурацию существующей, прежде чем беспокоить инженера
_BACKUP_MISSING_GRACE = 86400
# Тишина для только что добавленного сервера (см. evaluate_servers): helper'ы ставятся, отчеты неполные
_NEW_SERVER_QUIET = 900
# Сколько недоступных серверов за тик панель проверяет сама (app/liveness.py): каждая проверка -
# до нескольких секунд, а при обрыве сети у самой панели молчат все разом
_LIVENESS_PER_TICK = 6
# Репозиторий на бэкап-сервере «устарел», если в него давно не принимали бэкап.
# 3 дня для ежедневных бэкапов; разовые/неактуальные репо глушатся мьютом.
_BACKUP_REPO_STALE_SECONDS = 3 * 86400
# Лок в репозитории — НОРМА, пока идёт бэкап: restic держит его от начала до конца и
# освежает раз в 5 минут. Проблема — лок, который перестали освежать (процесс умер,
# репо осталось заблокированным). Порог с большим запасом к интервалу освежения.
# Без этого каждый бэкап, попавший в момент опроса, давал алерт «требуют внимания»
# и через минуту «снова в норме».
_BACKUP_LOCK_STUCK_SECONDS = 30 * 60
# Дамп СУБД снимается ПЕРЕД каждым файловым бэкапом (ExecStartPre). Значит после
# успешного бэкапа дамп должен быть почти таким же свежим. Если последний бэкап
# новее дампа больше чем на этот порог — дамп падает при каждом прогоне (сломался
# движок, сменился пароль, упал контейнер), а файловый бэкап это НЕ ловит: дамп
# цепляется через ExecStartPre=- («минус» = провал дампа бэкап не отменяет).
# ПОРОГ НЕ ДОЛЖЕН СОВПАДАТЬ С ПЕРИОДОМ БЭКАПА. Было ровно 86400 при суточных бэкапах —
# и панель ловила ложняк на стыке циклов: last_backup_ts агент читает ЖИВЬЁМ из systemd,
# а дампы — из /var/lib/kervax/backup-config.json, который root-cron обновляет раз в минуту.
# В окне «бэкап уже стартовал, конфиг ещё вчерашний» лаг = сутки + джиттер (на одной ноде
# 24ч07м) → алерт, а через минуту cron обновил файл → «снова в норме». Двое суток дают
# запас в целый цикл; поломка дампа — процесс медленный, ловить её за минуты незачем.
_BACKUP_DUMP_LAG_SECONDS = 2 * 86400

# Нода без файлового бэкапа: helper снимает дамп своим таймером раз в сутки (03:00 плюс до
# 15 минут разброса), и сверить дамп можно только с часами. Двое суток — чтобы одиночный
# пропуск (ночная перезагрузка, под в рестарте) не будил: следующей ночью дамп снимется
# сам. Час сверху — на разброс таймера, иначе при одном пропуске возраст на пару минут
# переходил бы порог прямо перед следующим удачным запуском, и алерт мигал бы.
_DUMP_LOCAL_LAG_SECONDS = 2 * 86400 + 3600

# Почему дамп считается сломанным — хвост текста алерта backup_dump ({reason}).
_DUMP_REASON_BACKUP = "бэкап идёт, а дамп не обновился — файловый снапшот живой базы может не восстановиться"
_DUMP_REASON_LOCAL = "свежего дампа нет больше двух суток, а файлового бэкапа на ноде нет"


# Дамп контейнера не запускался: helper бэкапа (0.59) не делает docker exec в контейнер, у которого
# слишком мало памяти до лимита (дамп внутри мог бы вызвать OOM самой базы) или который на паузе.
DUMP_ERROR_WHY = {
    "memory": "дамп не снимался: у контейнера слишком мало памяти до лимита, дамп внутри него мог вызвать OOM базы",
    "frozen": "дамп не снимался: контейнер приостановлен (pause)",
    # backup-setup 0.61: дамп Grafana не нашел базу своей цели (контейнер, под на этой ноде, том)
    "nodb": "дамп не снимался: база Grafana этой цели не найдена, причина в журнале дампов",
    # backup-setup 0.62
    "stopped": "дамп не снимался: контейнер остановлен",
    "gone": "дамп не снимался: контейнера больше нет",
    "busy": "дамп не снимался: предыдущий запуск не закончился за час",
    "space": "дамп не снят: на диске почти кончилось место, старые дампы целы",
}
_DUMP_REASON_ERROR = "последний запуск дампа завершился ошибкой, проверьте журнал дампов"


def dump_error_reason(dumps: list[dict]) -> str:
    """Почему упали дампы с error_ts: причины helper'а, у разных дампов - через точку с запятой."""
    whys = sorted({str(d.get("error_why") or "") for d in dumps if d.get("error_ts")}, reverse=True)
    return "; ".join(dump_error_text(w) for w in whys[:3]) or _DUMP_REASON_ERROR


def dump_error_text(word: str) -> str:
    """Незнакомое слово (helper новее панели) не прячем: по нему ищут в журнале дампов."""
    return DUMP_ERROR_WHY.get(word) or _DUMP_REASON_ERROR + (f" ({word})" if word else "")


def _dump_label(d: dict) -> str:
    eng = d.get("engine") or "?"
    cont = d.get("container") or ""
    return f"{eng}@{cont}" if cont else eng


def dump_local_stale(d: dict, now_ts: float) -> bool:
    """Сломан ли дамп на ноде без файлового бэкапа (k8s-c, 17.09.2026): свежего
    файла нет дольше _DUMP_LOCAL_LAG_SECONDS ни с последнего дампа, ни с включения.
    Включение (enabled_ts — mtime скрипта дампа, он переписывается и при перенастройке)
    даёт отсрочку: первый дамп снимется только ближайшей ночью. Пропуск из-за места —
    отдельный алерт, здесь он не считается. Раньше такие дампы не проверялись вовсе:
    проверка шла только от времени бэкапа, а бэкапа на ноде нет."""
    if d.get("skipped"):
        return False
    last = (d.get("last_ts") or 0) if (d.get("files") or 0) > 0 else 0
    ref = max(last, d.get("enabled_ts") or 0)
    return ref > 0 and now_ts - ref > _DUMP_LOCAL_LAG_SECONDS


def backup_run_start(bk: dict) -> int:
    """Когда стартовал последний ЗАВЕРШЕННЫЙ бэкап. Дампы снимаются в самом начале прогона
    (ExecStartPre), поэтому дамп, включенный посреди долгого бэкапа, в этот прогон не попал. По
    концу прогона (last_backup_ts) судить нельзя: на одной ноде бэкап шел 52 минуты, дампы
    включили через 3 и 9 минут после его старта, и панель решила, что бэкап после включения
    прошел, а файлов нет - алерт "дамп не обновляется" и оранжевое в покрытии.
    started_ts - старт последнего запуска; если он позже конца, идет новый прогон, и старт
    завершенного оцениваем по длительности restic."""
    last = bk.get("last_backup_ts") or 0
    if not last:
        return 0
    st = bk.get("started_ts") or 0
    if st and st <= last:
        return st
    return max(0, last - (bk.get("duration_sec") or 0))


def _dump_problems(bk: dict) -> list[str]:
    """Движки, чей дамп настроен, но не снимается. Два признака поломки: файлов нет
    вовсе (ни один дамп не удался) либо дамп отстал от последнего успешного бэкапа
    (перестал сниматься). НАМЕРЕННЫЙ пропуск из-за места сюда НЕ входит — для него
    отдельный алерт с actionable-текстом (_dump_skipped). Возвращает метки «движок»
    (с контейнером, если баз одного типа несколько). Пусто, если всё свежо."""
    last_backup = bk.get("last_backup_ts") or 0
    run_start = backup_run_start(bk)
    out: list[str] = []
    for d in bk.get("dumps") or []:
        if d.get("skipped"):
            continue  # пропущен намеренно (мало места) — это отдельный сигнал, не «падает»
        label = _dump_label(d)
        files = d.get("files") or 0
        dts = d.get("last_ts") or 0
        enabled = d.get("enabled_ts") or 0
        # «файлов нет» — проблема ТОЛЬКО если бэкап уже проходил ПОСЛЕ включения дампа,
        # а файла всё равно нет (дамп реально падает). Сразу после включения файлов ещё
        # нет законно: первый дамп снимется в ближайший бэкап. enabled_ts — mtime скрипта
        # дампа. Без этой проверки панель ныла «файлов нет» в первые же секунды. Сравниваем
        # со стартом прогона, а не с концом: дампы снимаются в начале (backup_run_start).
        if files == 0 or dts == 0:
            if enabled and run_start > enabled:
                out.append(label)  # бэкап начался после включения, а дампа нет → падает
            # иначе: только включили, расписание ещё не наступило — молчим
        elif last_backup and (last_backup - dts) > _BACKUP_DUMP_LAG_SECONDS:
            out.append(label)  # бэкап прошёл, а дамп остался старым → падает
    return sorted(out)


def _dump_skipped(bk: dict) -> tuple[list[str], int]:
    """Дампы, пропущенные из-за нехватки места (helper выставил флаг skipped). Возвращает
    (метки движков, минимальный % свободного среди пропущенных) — процент идёт в текст
    алерта. Это НЕ поломка дампа, а защита от переполнения: диск надо расчистить."""
    labels: list[str] = []
    min_free = 100
    for d in bk.get("dumps") or []:
        if not d.get("skipped"):
            continue
        labels.append(_dump_label(d))
        fp = d.get("skip_free_pct")
        if isinstance(fp, int) and 0 <= fp < min_free:
            min_free = fp
    return sorted(labels), (min_free if labels else 0)


# ключи образов СУБД — синхронны _DB_IMAGES в api/servers.py: опознаём тот же набор
# дамп-CronJob'ов, что аудит показывает как «дамп настроен» (иначе мониторили бы не то).
_DUMP_CRON_DB_KEYS = (
    "postgres", "postgis", "timescale", "mysql", "mariadb", "percona", "mongo",
    "clickhouse", "elasticsearch", "opensearch", "redis", "valkey", "influxdb",
    "victoriametrics", "etcd", "cockroach", "cassandra", "zookeeper", "kafka",
    "neo4j", "rabbitmq", "couchdb", "mssql", "sqlserver", "prometheus", "minio",
    "vault", "consul", "grafana",
)
# Сама Grafana: grafana/grafana, grafana-oss, grafana-enterprise, bitnami/grafana. По подстроке
# "grafana" базой Grafana считались grafana/loki, promtail, alloy, tempo, mimir, k6 - у них нет
# grafana.db, находка и кнопка дампа там ни к чему (то же правило у агента: grafanaImage).
GRAFANA_IMAGE = re.compile(r"(?:^|/)(?:grafana|grafana-oss|grafana-enterprise)(?::[^/]*)?(?:@.*)?$")


def db_image_is(key: str, img: str) -> bool:
    """Образ img (в нижнем регистре) - СУБД с ключом key из _DB_IMAGES / _DUMP_CRON_DB_KEYS."""
    return bool(GRAFANA_IMAGE.search(img)) if key == "grafana" else key in img


def _looks_dump_cron(cj: dict) -> bool:
    """Тот же матч, что _backup_coverage.existing: образ СУБД + намёк на дамп в имени/образе."""
    nm = (cj.get("name") or "").lower()
    img = (cj.get("image") or "").lower()
    looks_backup = any(w in nm for w in ("backup", "dump", "pgdump", "mysqldump"))
    return any(db_image_is(k, img) and (looks_backup or k in nm) for k in _DUMP_CRON_DB_KEYS)


def cron_job_items(rep: dict, now: datetime, dumps: bool, state: dict | None = None) -> dict[str, dict]:
    """Проблемные CronJob кластера с разбором: {ns/имя: {"kind", "why", "detail", "log"}}
    (app/kube_cron.py). dumps=True - только дамп-CronJob'ы (у них и "приостановлен" - проблема:
    бэкап встал), иначе все остальные (приостановленный обычный крон - чье-то решение, не
    поломка). state - alert_state сервера: по нему видно, что расписание недавно сменилось."""
    out: dict[str, dict] = {}
    for cj in kube_cron.cronjobs(rep):
        if unobserved.lost(cj) & kube_cron.NEED or _looks_dump_cron(cj) != dumps:
            continue
        try:
            it = kube_cron.issue(rep, cj, now, state, dumps)
        except Exception:  # noqa: BLE001
            # Странное поле одного CronJob (новый агент, свой отчет) стоит только его признака.
            # Раньше исключение уходило в one_server, и у сервера молчали все алерты, даже диск
            _cron_bad_once(kube_cron.key(cj))
            continue
        if it is not None:
            out[kube_cron.key(cj)] = it
    return out


_CRON_BAD_LOGGED: set[str] = set()


def _cron_bad_once(name: str) -> None:
    """В лог один раз на CronJob: разбор идет каждый тик и из карточки сервера."""
    if name not in _CRON_BAD_LOGGED and len(_CRON_BAD_LOGGED) < 1000:
        _CRON_BAD_LOGGED.add(name)
        log.exception("CronJob %s: не разобрать, признак пропущен", name)


def cron_job_issues(rep: dict, now: datetime, dumps: bool, state: dict | None = None) -> dict[str, str]:
    """Проблемные CronJob кластера: {ns/имя: причина}. Идущий прямо сейчас прогон не трогаем,
    если он не завис: идет дольше двух интервалов (минимум сутки), а новых запусков нет. Так
    стоял descheduler раз в 5 минут, у которого прогон "шел" 132 дня.
    Порог несвежести - 2 интервала расписания (минимум 2ч). Запуски идут и падают - "упал" с
    причиной, запусков нет - "не запускается" с причиной из событий CronJob."""
    return {k: v["why"] for k, v in cron_job_items(rep, now, dumps, state).items()}


def _cron_dump_problems(rep: dict, now: datetime, state: dict | None = None) -> list[str]:
    """Проблемные дамп-CronJob'ы строками "ns/имя (причина)". Панель их раньше только
    детектила - теперь мониторит (правило: любой настроенный бэкап должен алертить)."""
    return sorted(f"{n} ({why})" for n, why in cron_job_issues(rep, now, True, state).items())


def _backup_problem_repos(
    bs: dict, muted: set, now: datetime, extra: dict | None = None,
    names: set[str] | None = None, archive: dict | None = None,
) -> list[str]:
    """Имена НЕ заглушенных репо бэкап-сервера, требующих внимания: битые (нет config)
    или устаревшие (давно не принимали бэкап). Отсортировано.
    Висячий лок сюда больше не входит: у него свой алерт backup_lock и свой порог (сутки).
    Остался только лок от helper'а без времени лока: сколько он висит, не узнать.
    Репозитории в архиве не в счет: новых бэкапов в них и не ждут."""
    out = []
    for r in bs.get("repos") or []:
        name = r.get("name") or ""
        if not name or name in muted or archived_repo(archive, name):
            continue
        if repo_reason(r, now, extra, names):
            out.append(name)
    return sorted(out)


def _backup_repo_reason(r: dict, now: datetime, cadence: int = 0, monitored: bool = True) -> str:
    """Что с репозиторием, словами для алерта backup_repo. Пусто - все в порядке.

    cadence - обычный интервал между бэкапами (backup_cadence), 0 - не известен. Тогда порог
    прежний, 3 дня. С известным ритмом бэкап считается опоздавшим через интервал и еще
    четверть его (не меньше 2 часов): ежедневный - через 30 часов. У клиента с агентом в
    панели (monitored) сломанный бэкап раньше заметит сам агент, там ритм только раздвигает
    порог для редких бэкапов: недельный не устаревает через 3 дня."""
    if not r.get("valid"):
        return "нет config"
    last = r.get("last_activity") or 0
    age = now.timestamp() - last if last > 0 else 0
    if cadence > 0:
        late_after = cadence + max(cadence // 4, 2 * 3600)
        limit = max(_BACKUP_REPO_STALE_SECONDS, late_after) if monitored else late_after
    else:
        limit = _BACKUP_REPO_STALE_SECONDS
    if last > 0 and age > limit:
        if cadence > 0:
            return f"бэкап опоздал: обычно {_every(cadence)}, последний {_ago(age)} назад"
        return f"нет новых бэкапов {int(age // 86400)} дн"
    if r.get("locked") and not (r.get("lock_ts") or 0):
        return "залочен"
    return ""


def repo_reason(r: dict, now: datetime, extra: dict | None = None, names: set[str] | None = None) -> str:
    """_backup_repo_reason с ритмом из блока helper'а (0.28+) и с тем, есть ли клиент в панели.
    names - имена нод панели (panel_server_names); None - не знаем, считаем клиента своим."""
    name = r.get("name") or ""
    o = ((extra or {}).get("repos") or {}).get(name)
    cadence = backup_cadence(o.get("recent") if isinstance(o, dict) else None)
    monitored = names is None or name.lower() in names
    return _backup_repo_reason(r, now, cadence, monitored)


# Снапшоты одного прогона (файлы и дампы отдельными снапшотами, повтор после сбоя) ближе
# друг к другу, чем на полчаса: это один бэкап.
_RUN_GAP = 30 * 60


def backup_cadence(recent: list | None) -> int:
    """Обычный интервал между бэкапами репозитория по временам последних снапшотов, секунды;
    0 - ритм не ясен (мало снапшотов или интервалы не сходятся).

    Только голова списка: старше политика хранения уже проредила снапшоты (на серверах после
    7 суточных идут 72, 168, 480 часов). Прореживание склеивает соседние интервалы, поэтому
    ритм - самые свежие интервалы, пока они сходятся с самым новым, и таких нужно хотя бы
    два. Иначе ритм не ясен: при keep-daily 2 за одним суточным идут недельные, и два
    недельных подряд выдали бы ритм "раз в неделю", а бэкап с ним заметили бы позже, чем по
    прежним 3 дням. Ручной бэкап посреди дня тоже делает ритм неясным, пока не уйдет вглубь."""
    ts = sorted({int(t) for t in (recent or []) if isinstance(t, (int, float)) and t > 0}, reverse=True)
    runs: list[int] = []
    for t in ts:
        if not runs or runs[-1] - t > _RUN_GAP:
            runs.append(t)
    iv = [runs[i] - runs[i + 1] for i in range(min(len(runs) - 1, 6))]
    head: list[int] = []
    for x in iv:
        if head and not 0.8 * iv[0] <= x <= 1.25 * iv[0]:
            break
        head.append(x)
    if len(head) < 2:
        return 0
    return sorted(head)[(len(head) - 1) // 2]


def _every(sec: int) -> str:
    """Интервал бэкапов словами: раз в сутки, раз в 6 ч, раз в неделю."""
    h = sec / 3600
    if abs(h - 24) <= 2:
        return "раз в сутки"
    if abs(h - 168) <= 12:
        return "раз в неделю"
    if abs(h - 1) <= 0.25:
        return "раз в час"
    if h < 48:
        return f"раз в {round(h)} ч"
    return f"раз в {round(h / 24)} дн"


def _ago(sec: float) -> str:
    return f"{int(sec // 3600)} ч" if sec < 2 * 86400 else f"{int(sec // 86400)} дн"


# Архив репозиториев и старых групп снапшотов (Server.backup_repo_archive): сервера больше нет,
# бэкапить больше не нужно, разовый бэкап, проект заморожен. Данные остаются как есть: чистка
# по политике у репозитория без новых снапшотов ничего не удаляет (keep-daily считает дни с
# бэкапами, а не календарные), а удалить группу можно только руками. Архив не устаревает, не
# попадает в ротацию и в "клиенты без агента", но проверка целостности и висячий лок
# остаются: архив должен читаться. Ключ - имя репозитория или "репозиторий|хост" для группы.
def archived_repo(archive: dict | None, name: str) -> bool:
    return bool(archive) and name in archive


def archived_hosts(archive: dict | None, repo: str) -> set[str]:
    """Хосты групп репозитория, убранных в архив."""
    pre = repo + "|"
    return {k[len(pre):] for k in (archive or {}) if k.startswith(pre)}


# Группы снапшотов пишет prune-скрипт раз в сутки. Старше трех суток он, похоже, не
# запускается, и по таким группам уже не судим.
_GROUPS_MAX_AGE = 3 * 86400


def repo_groups(extra: dict | None, name: str, now_ts: float) -> list[dict]:
    """Группы снапшотов репозитория (хост и теги) от helper'а 0.28, свежие; иначе пусто."""
    o = ((extra or {}).get("repos") or {}).get(name)
    g = o.get("groups") if isinstance(o, dict) else None
    if not isinstance(g, dict) or now_ts - float(g.get("ts") or 0) > _GROUPS_MAX_AGE:
        return []
    return [x for x in g.get("groups") or [] if isinstance(x, dict)]


def _live_view(r: dict, extra: dict | None, archive: dict | None, now_ts: float) -> tuple[int, int]:
    """(снапшотов, старейший) репозитория без групп, убранных в архив. Без архивных групп или
    без сведений о группах - как есть."""
    snaps = int(r.get("snapshots") or 0)
    oldest = int(r.get("oldest_snapshot") or 0)
    name = r.get("name") or ""
    hosts = archived_hosts(archive, name)
    groups = repo_groups(extra, name, now_ts) if hosts else []
    if not groups:
        return snaps, oldest
    live = [g for g in groups if (g.get("host") or "") not in hosts]
    gone = sum(int(g.get("n") or 0) for g in groups if (g.get("host") or "") in hosts)
    firsts = [int(g.get("first") or 0) for g in live if int(g.get("first") or 0) > 0]
    return max(snaps - gone, 0), (min(firsts) if firsts else oldest)


# Висячий лок держит prune, forget и check. Чистка Kervax, клиенты Kervax и ansible снимают
# висячие локи сами (restic unlock перед работой), поэтому лок моложе суток почти всегда
# уходит без человека. Старше суток - значит, ежедневная чистка на нем уже споткнулась и
# дальше будет так же. Старый общий скрипт /etc/systemd-rest.conf unlock не делает, и на
# backup-a чистка app-a так простояла 23 дня.
_BACKUP_LOCK_ALERT_SECONDS = 86400


def lock_age(r: dict, now_ts: float) -> float:
    """Сколько секунд репозиторий держит висячий лок, 0 - лока нет, он живой или время
    неизвестно. helper 0.23 отдает в lock_ts самый старый висячий лок, так что это время,
    с которого репозиторий заблокирован, даже если рядом идет бэкап."""
    ts = r.get("lock_ts") or 0
    if not r.get("locked") or ts <= 0:
        return 0.0
    age = now_ts - ts
    return age if age > _BACKUP_LOCK_STUCK_SECONDS else 0.0


def long_locked_repos(bs: dict, muted: set, now: datetime) -> list[tuple[str, int]]:
    """Не заглушенные репозитории с висячим локом дольше суток: (имя, полных суток)."""
    out = []
    for r in bs.get("repos") or []:
        name = r.get("name") or ""
        age = lock_age(r, now.timestamp())
        if name and name not in muted and age > _BACKUP_LOCK_ALERT_SECONDS:
            out.append((name, int(age // 86400)))
    return sorted(out)


# Недельная проверка целостности (restic check в нашем prune-скрипте, helper 0.25): старый общий
# скрипт проверял каждый день и слал ошибку в Telegram, переезд на свой скрипт не должен ее
# терять. Результат старше двух недель не считаем: скрипт с проверкой, похоже, больше не
# запускается, и про это скажет ротация.
_BACKUP_CHECK_FRESH = 14 * 86400


def failed_checks(bs: dict, extra: dict, muted: set, now: datetime, archive: dict | None = None) -> list[str]:
    """Репозитории, у которых последняя недельная проверка не прошла. Без заглушенных и без
    архива: архив хранится как есть и без алертов, в списке репозиториев его нет, а плитка
    считала бы беду, которую негде увидеть. Правило то же, что у bsrvRepoProblems фронта."""
    out = []
    for r in bs.get("repos") or []:
        name = r.get("name") or ""
        o = ((extra or {}).get("repos") or {}).get(name)
        if not name or name in muted or archived_repo(archive, name) or not isinstance(o, dict):
            continue
        ts = int(o.get("check_ts") or 0)
        if int(o.get("check_ok") if o.get("check_ok") is not None else -1) == 0 \
                and ts > 0 and now.timestamp() - ts < _BACKUP_CHECK_FRESH:
            out.append(name)
    return sorted(out)


def server_backup_names(server) -> set[str]:
    """Имена, которыми агент или панель могут назвать репозиторий клиента."""
    names = {
        name.strip().lower()
        for name in (server.name, server.hostname, (server.last_report or {}).get("hostname"))
        if name and name.strip()
    }
    return names | {name.split(".", 1)[0] for name in names}


def panel_server_names(servers) -> set[str]:
    """Имена включенных нод панели для сверки с репозиториями бэкап-серверов: имя сервера,
    hostname и его короткая часть до точки. Репозиторий назван по клиенту (так его заводят и
    ansible-роль, и панель), поэтому совпадение по имени надежное."""
    out: set[str] = set()
    for s in servers:
        if not getattr(s, "enabled", True):
            continue
        out.update(server_backup_names(s))
    return out


def backup_unmonitored(
    bs: dict, muted: set, names: set[str], now: datetime, archive: dict | None = None,
) -> list[str]:
    """Репозитории со свежими бэкапами, чьих клиентов нет в панели. Если такой бэкап сломается,
    панель узнает только через 3 дня, когда репозиторий устареет, а агент на самой ноде сказал
    бы в тот же день. Так прошли 23 дня у app-a. Заглушенные и устаревшие (клиента,
    похоже, уже нет) не считаем."""
    out = []
    for r in bs.get("repos") or []:
        name = r.get("name") or ""
        last = r.get("last_activity") or 0
        if not name or name in muted or archived_repo(archive, name) or not last                 or now.timestamp() - last > _BACKUP_REPO_STALE_SECONDS:
            continue
        if name.lower() not in names:
            out.append(name)
    return sorted(out)


# Блок helper'а backupserver-setup 0.23 (report.d/backup-server.json): кто чистит каждый
# репозиторий (свой prune-скрипт, старый общий скрипт, никто) и когда из него последний раз
# пропадали снапшоты. Пишется раз в минуту, старше 15 минут - helper встал, судить не по чему.
BSRV_EXTRA_KEY = "backup-server"
_BSRV_EXTRA_MAX_AGE = 15 * 60


def bsrv_extra(rep: dict) -> dict:
    """Свежий блок backup-server из отчета или пустой словарь."""
    block = ((rep.get("extras") or {}).get(BSRV_EXTRA_KEY)) or {}
    if not isinstance(block, dict) or block.get("v") != 1:
        return {}
    ts = float(block.get("ts") or 0)
    ref = float(rep.get("clock_unix") or 0) or datetime.now(timezone.utc).timestamp()
    if ts <= 0 or ref - ts > _BSRV_EXTRA_MAX_AGE:
        return {}
    return block


def prune_off(extra: dict | None, name: str) -> bool:
    """Чистку репозитория выключили (helper 0.34): строка в /etc/cron.d/kervax-prune-<имя>
    закомментирована, с меткой # kervax-prune-off или руками, либо скрипт ничего не запускает.
    Это решение, а не поломка: такой репозиторий не идет ни в ротацию, ни в "чистка не работает",
    его видно во вкладке "Чистка" как выключенный."""
    o = ((extra or {}).get("repos") or {}).get(name)
    return isinstance(o, dict) and int(o.get("prune_off") or 0) == 1


def prune_broken(extra: dict | None, name: str) -> int:
    """Чистку испортил полный диск (helper 0.49): 1 - обрезан скрипт, 2 - ждет подтверждения, прежняя
    политика точно не известна, 3 - обрезан файл cron.d. При 2 и 3 helper отдает и prune_off=1: чистка не
    идет, но выключал ее не владелец."""
    v = (((extra or {}).get("repos") or {}).get(name) or {}).get("prune_broken")
    return v if v in (1, 2, 3) else 0


# словами одинаковы в карточке и в алерте backup_prune
_PRUNE_BROKEN = {
    1: ("broken", "скрипт чистки испорчен, когда на диске кончалось место: снапшоты не удаляются"),
    2: ("unsure", "чистка ждет подтверждения: место на диске кончалось, и прежняя политика хранения точно не известна"),
    3: ("cron_cut", "чистка ждет решения: место на диске кончалось, файл cron испорчен, и не видно, была ли она включена"),
}


def bsrv_restic_old(rep: dict) -> str:
    """Версия restic сервера бэкапов, если она старше целевой, иначе "".

    Обе версии из блока helper'а (backupserver-setup 0.27+): он знает, до какой версии
    обновляет restic, и панели не нужно держать свою копию этого числа. restic-update
    берет самую старую из тех, что сервер запускает, ее же helper и сообщает."""
    b = bsrv_extra(rep)
    cur, want = str(b.get("restic") or ""), str(b.get("restic_target") or "")
    if not _ver_tuple(cur) or not _ver_tuple(want):
        return ""
    return cur if _ver_tuple(cur) < _ver_tuple(want) else ""


def _muted(key: str, level: int, mutes: set) -> bool:
    """Заглушён ли алерт. Кроме простого «весь тип» (`disk`) поддерживаем УРОВЕНЬ:
    `disk@1` = молчать про предупреждения, но алертить проблему и критику. Нужно там,
    где у порога несколько ступеней: диск на 86% при пороге предупреждения 85 шумит
    каждый день, а вот 95% пропускать нельзя. Формат `<тип>@<макс. заглушённый уровень>`.
    """
    if key in mutes:
        return True
    for m in mutes:
        if not m.startswith(key + "@"):
            continue
        try:
            if level <= int(m.split("@", 1)[1]):
                return True
        except ValueError:
            continue  # мусорный ключ игнорируем, а не роняем сбор алертов
    return False


# Подавление «мигания» связи. Нода на перегруженном канале может уходить и
# возвращаться каждые несколько минут: каждое переключение — два сообщения, и лента
# превращается в шум, за которым не видно настоящих аварий. Считаем переключения в
# скользящем окне; после порога шлём ОДНО «связь нестабильна» и молчим, пока не
# успокоится (тогда — одно «снова стабильна»).
_FLAP_WINDOW = 30 * 60  # окно наблюдения, с
_FLAP_LIMIT = 4         # столько переключений в окне = «мигает»


# Сколько дней снапшоты вправе жить по политике: суточные + недельные + месячные.
# Плюс запас: prune ходит раз в сутки, а месяц бывает длиннее 30 дней.
_ROT_GRACE_DAYS = 10


def rotation_max_age_days(repo: dict) -> int:
    """Верхняя граница возраста САМОГО СТАРОГО снапшота по политике репозитория."""
    d = int(repo.get("keep_daily") or 0)
    w = int(repo.get("keep_weekly") or 0)
    m = int(repo.get("keep_monthly") or 0)
    span = d + w * 7 + m * 31
    if span <= 0:
        return 0  # политики нет — судить не о чем
    return span + _ROT_GRACE_DAYS


# Второй, БЫСТРЫЙ признак. Возраст старейшего снапшота честен, но нетороплив: при
# keep-monthly 6 он терпит 231 день, а диск активного бэкап-сервера кончается за
# недели. Прямой признак виден на вторые сутки — снапшотов больше, чем оставляет
# политика, и при этом ни один прогон ничего не удаляет.
#
# Почему нужны ОБА условия. Переполнение само по себе законно: forget группирует по
# host+tags и применяет политику к каждой группе, так что репозиторий с двумя
# клиентами держит два комплекта. Но в такой группе ротация ЖИВАЯ — прогоны что-то
# удаляют. Мёртвая ротация даёт ноль удалений подряд, сколько бы групп ни было, и
# число групп панели знать не нужно.
_ROT_DEAD_DAYS = 3


def rotation_policy_max(repo: dict) -> int:
    """Сколько снапшотов оставляет политика ОДНОЙ группы. 0 = политики нет."""
    return sum(
        int(repo.get(f"keep_{k}") or 0) for k in ("last", "daily", "weekly", "monthly")
    )


def rotation_overflow(
    bsrv: dict, seen: dict, now: datetime, extra: dict | None = None, archive: dict | None = None,
) -> tuple[list[str], dict]:
    """Репозитории, где ротация не отрабатывает: переполнение + ноль удалений.

    seen — карта «репозиторий → когда это заметили впервые» из состояния сервера.
    Возвращает (список для алерта, новая карта). Пока не выдержан _ROT_DEAD_DAYS,
    репозиторий копится в карте, но в алерт не идёт: единичный лок на репозитории
    или прогон, которому нечего было удалять, — обычное дело.

    extra - блок helper'а backup-server (bsrv_extra). Метрики удалений пишут только наши
    prune-скрипты, а репозиторий, который чистит старый общий скрипт или никто, сюда
    раньше не попадал вовсе. Для него удаления видит helper по пропавшим файлам
    снапшотов, и отсчет идет от последнего удаления (или от начала наблюдения).

    archive - архив репозиториев и групп (Server.backup_repo_archive): репозиторий в архиве не
    проверяем, снапшоты групп в архиве не считаем.
    """
    fresh: dict = {}
    out: list[str] = []
    observed = (extra or {}).get("repos") or {}
    for r in bsrv.get("repos") or []:
        name = r.get("name") or ""
        if archived_repo(archive, name) or prune_off(extra, name) or prune_broken(extra, name):
            continue
        snaps, _oldest = _live_view(r, extra, archive, now.timestamp())
        limit = rotation_policy_max(r)
        removed = int(r.get("rotation_removed") if r.get("rotation_removed") is not None else -1)
        if not name or limit <= 0 or snaps <= limit:
            continue  # нет политики или все в пределах
        last = r.get("last_activity") or 0
        if last > 0 and now.timestamp() - last > _BACKUP_REPO_STALE_SECONDS:
            # новых снапшотов нет, значит и удалять нечего: это не ротация встала, а бэкап
            # перестал приходить, про это алерт backup_repo
            continue
        if removed < 0:
            o = observed.get(name)
            mark = 0
            if isinstance(o, dict):
                mark = max(int(o.get("removed_ts") or 0), int(o.get("seen_since") or 0))
            if mark <= 0:
                continue  # ни метрик, ни наблюдений helper'а (он старше 0.23)
            idle = (now.timestamp() - mark) / 86400
            if idle >= _ROT_DEAD_DAYS:
                out.append(f"{name} ({snaps} снапшотов при политике {limit}, удалений нет {int(idle)} дн)")
            continue
        if removed != 0:
            continue  # ротация что-то убирает
        since = seen.get(name) or now.isoformat()
        fresh[name] = since
        started = _parse_iso(since)
        held = (now - started).total_seconds() / 86400 if started else 0
        if held >= _ROT_DEAD_DAYS:
            out.append(f"{name} ({snaps} снапшотов при политике {limit}, удалений нет)")
    return sorted(out), fresh


def rotation_stale_repos(
    bsrv: dict, now: datetime, extra: dict | None = None, archive: dict | None = None,
) -> list[str]:
    """Репозитории, где старейший снапшот пережил собственную политику хранения.

    Главный признак мёртвой ротации, инвариантный к причине: неважно, сломалась ли
    группировка forget, упал prune или снят cron — старьё просто перестаёт исчезать.
    Именно этого сигнала не хватало, когда 17 дней все было зеленым.

    extra - блок helper'а backup-server: по нему видно, что чистка при этом идет.
    archive - архив: репозиторий в архиве не проверяем, группы в архиве не считаем (старая
    группа, которую решили хранить, больше не выглядит встающей ротацией)."""
    out: list[str] = []
    observed = (extra or {}).get("repos") or {}
    for r in bsrv.get("repos") or []:
        if archived_repo(archive, r.get("name") or "") or prune_off(extra, r.get("name") or "") \
                or prune_broken(extra, r.get("name") or ""):
            continue
        snaps, oldest = _live_view(r, extra, archive, now.timestamp())
        limit = rotation_max_age_days(r)
        if oldest <= 0 or limit <= 0:
            continue  # нет метрики (старый helper) или нет политики — молчим
        # Снапшотов не больше, чем политика вообще может оставить, - значит, их она и
        # оставила: keep-daily считает дни, в которые были бэкапы, а не календарные. У
        # клиента, который бэкапится раз в месяц, 7 снапшотов законно держатся больше
        # года (app-d: 458 дней, и все семь на своем месте).
        if snaps <= rotation_policy_max(r):
            continue
        age = (now.timestamp() - oldest) / 86400
        if age > limit:
            # чистка при этом идет - тогда старье почти наверняка другая группа: forget
            # группирует по хосту и тегам, и последние снапшоты старой группы держит вечно.
            # helper 0.28 знает группы, тогда называем её прямо.
            name = r.get("name") or ""
            old = old_groups(extra, archive, name, now.timestamp())
            if old:
                # причина словами вместо "233 дн. > 231": чья это история и что ее держит
                out.append(f"{name or '?'} ({old_group_text(old, repo_groups(extra, name, now.timestamp()))})")
                continue
            if rotation_alive(r, observed.get(name), now):
                hint = ", похоже на старую группу: менялись хост или пути"
            else:
                hint = ""
            out.append(f"{name or '?'} (старейшему снапшоту {int(age)} дн. при политике до {limit}{hint})")
    return sorted(out)


def group_rotation(items: list[str]) -> dict[str, list[str]]:
    """Строки rotation_stale_repos и rotation_overflow ("repo-a (причина)") по репозиториям:
    имя -> причины, по имени."""
    by: dict[str, list[str]] = {}
    for x in items:
        name = x.split(" (")[0]
        why = x[len(name) + 2:-1] if x.endswith(")") and len(x) > len(name) + 2 else ""
        got = by.setdefault(name, [])
        if why and why not in got:
            got.append(why)
    return dict(sorted(by.items()))


def merge_rotation(items: list[str]) -> list[str]:
    """Одна строка на репозиторий: "repo-a (причина 1, причина 2)". Старье пережило политику и
    ротация ничего не удаляет - обычно одна и та же беда (чистку никто не запускает), а в "Чистке",
    на главной и в алерте она шла двумя строками про один репозиторий."""
    return [f"{n} ({', '.join(w)})" if w else n for n, w in group_rotation(items).items()]


# Чистка репозитория (prune-скрипт helper'а) не работает: нет ни ротации, ни недельной проверки
# целостности, а алерт ротации скажет об этом только через несколько дней и не о причине. Агент
# отдает итог последнего прогона: rotation_ok 0 - команды упали, а rotation_removed -1 при этом
# значит, что скрипт не открыл репозиторий (обычно не тот пароль в env). helper 0.30 отдает и
# строку ошибки (prune_err). Итогу старше трех суток не верим: тогда чистка не запускается.
_PRUNE_FRESH = 3 * 86400


def _prune_reason(err: str) -> str:
    """Суть ошибки restic из строки лога: с "Fatal:", иначе строка как есть. Строка старого
    helper'а без причины ("repo not accessible at <путь>") ничего не добавляет."""
    err = (err or "").strip()
    if "Fatal:" in err:
        return err[err.index("Fatal:"):][:160]
    if err.startswith("ERROR: repo not accessible"):
        return ""
    return err[:160]


def prune_problems(
    bs: dict, extra: dict | None, now: datetime, muted: set | None = None, archive: dict | None = None,
) -> dict[str, tuple[str, str]]:
    """Репозитории, у которых не работает чистка: имя -> (вид, причина словами). Виды: access -
    не открывает репозиторий, failed - команды упали, skipped - пропущена (пустая политика),
    broken, unsure, cron_cut - испортил полный диск (_PRUNE_BROKEN), idle - не запускается. Без
    заглушенных и архива."""
    out: dict[str, tuple[str, str]] = {}
    nowts = now.timestamp()
    obs = (extra or {}).get("repos") or {}
    for r in bs.get("repos") or []:
        name = r.get("name") or ""
        broken = prune_broken(extra, name)
        if not name or name in (muted or set()) or archived_repo(archive, name) \
                or (broken < 2 and prune_off(extra, name)):
            continue
        o = obs.get(name) if isinstance(obs.get(name), dict) else {}
        ts = int(r.get("rotation_ts") or 0)
        ok = int(r.get("rotation_ok") if r.get("rotation_ok") is not None else -1)
        removed = int(r.get("rotation_removed") if r.get("rotation_removed") is not None else -1)
        err = str(o.get("prune_err") or "")
        fresh = ts > 0 and nowts - ts < _PRUNE_FRESH
        if broken:
            # пустой скрипт выходит с 0 и метрик не пишет: итог последнего прогона остался от целого
            out[name] = _PRUNE_BROKEN[broken]
        elif fresh and err.startswith("SAFETY:"):
            out[name] = ("skipped", "чистка пропущена: политика хранения пустая, все keep-* = 0")
        elif fresh and ok == 0 and removed < 0:
            out[name] = ("access", "чистка не открывает репозиторий: "
                         + (_prune_reason(err) or "не подходит пароль в env или env нет"))
        elif fresh and ok == 0:
            why = _prune_reason(err)
            out[name] = ("failed", f"чистка падает: {why}" if why else "чистка падает, подробности в логе prune-скрипта")
        elif o.get("cleaner") == "script" and ts > 0 and not fresh:
            out[name] = ("idle", f"чистка не запускается {int((nowts - ts) // 86400)} дн")
        elif o.get("cleaner") == "script" and ts <= 0 and int(o.get("prune_mtime") or 0) > 0 \
                and nowts - int(o.get("prune_mtime") or 0) >= _PRUNE_FRESH:
            # от того, когда скрипт сгенерирован (helper 0.30), а не от начала наблюдения: только
            # что перенесенный со старого скрипта репозиторий просто ждет ночи
            out[name] = ("idle", "чистка ни разу не запускалась")
    return out


# Упавшую чистку (failed) алертим, только если упал и следующий прогон: единичный сбой, например
# лок, который не дождался 20 минут, проходит сам. Не открывает репозиторий или не запускается -
# сразу: это само не пройдет.
_PRUNE_FAIL_HOLD = 26 * 3600


# Группа старая, если в нее не бэкапились неделю: столько же ждет и forget-group, прежде чем
# согласиться её удалить.
_OLD_GROUP_SECONDS = 7 * 86400


def old_groups(extra: dict | None, archive: dict | None, name: str, now_ts: float) -> list[dict]:
    """Старые группы репозитория, не убранные в архив, свежие сначала. Группа, в которую
    бэкапились последней, старой не бывает, даже если бэкапы встали: это сам клиент."""
    groups = repo_groups(extra, name, now_ts)
    if len(groups) < 2:
        return []
    hosts = archived_hosts(archive, name)
    newest = max(int(g.get("last") or 0) for g in groups)
    return [g for g in groups
            if int(g.get("last") or 0) < newest and now_ts - int(g.get("last") or 0) > _OLD_GROUP_SECONDS
            and (g.get("host") or "") not in hosts]


# Переименование, а не ушедший сервер: самая свежая группа началась не позже чем через неделю
# после последнего снапшота старой, с теми же путями и тегами (репозиторий у клиента свой)
_RENAME_GAP = 7 * 86400


def renamed_to(groups: list[dict], g: dict) -> str:
    """Под каким именем бэкапится сервер, если старая группа g - его прежнее имя; иначе пусто."""
    if not groups:
        return ""
    cur = max(groups, key=lambda x: int(x.get("last") or 0))
    if (cur.get("host") or "") in ("", g.get("host") or ""):
        return ""
    gap = int(cur.get("first") or 0) - int(g.get("last") or 0)
    same = (sorted(cur.get("paths") or []) == sorted(g.get("paths") or [])
            and sorted(cur.get("tags") or []) == sorted(g.get("tags") or []))
    return str(cur.get("host")) if same and abs(gap) <= _RENAME_GAP else ""


def old_group_text(old: list[dict], groups: list[dict]) -> str:
    """Чье старье держится, по первой старой группе: "сервер переименовали из X: 15 снапшотов под
    старым именем, по 19.07.2026" или "группа X больше не бэкапится: 15 снапшотов, по 19.07.2026"."""
    g = old[0]
    host = g.get("host") or "?"
    n = int(g.get("n") or 0)
    last = datetime.fromtimestamp(int(g.get("last") or 0), timezone.utc).strftime("%d.%m.%Y")
    snaps = f"{n} {_plural(n, 'снапшот', 'снапшота', 'снапшотов')}"
    if renamed_to(groups, g):
        text = f"сервер переименовали из {host}: {snaps} под старым именем, по {last}"
    else:
        text = f"группа {host} больше не бэкапится: {snaps}, по {last}"
    if len(old) > 1:
        text += f", и еще старых групп: {len(old) - 1}"
    return text


def rotation_reasons(s: Server, now: datetime) -> dict[str, list[str]]:
    """Что сейчас сказал бы алерт backup_rotation, по репозиториям: имя -> причины (старье
    пережило политику, ротация ничего не удаляет). Заглушенные репозитории не в счет, как в алерте."""
    rep = s.last_report or {}
    bs = rep.get("backup_server") or {}
    if not bs.get("present"):
        return {}
    ext = bsrv_extra(rep)
    arch = getattr(s, "backup_repo_archive", None) or {}
    over, _seen = rotation_overflow(bs, dict((s.alert_state or {}).get("rotation_over") or {}), now, ext, arch)
    muted = set(s.backup_repo_mutes or [])
    return group_rotation([x for x in rotation_stale_repos(bs, now, ext, arch) + over
                           if x.split(" (")[0] not in muted])


def backup_rotation_items(s: Server, now: datetime) -> list[str]:
    """То же одной строкой на репозиторий ("repo-a (причина 1, причина 2)"): для "Что сломано" на
    главной и замечаний карточки."""
    return [f"{n} ({', '.join(w)})" if w else n for n, w in rotation_reasons(s, now).items()]


def rotation_alive(r: dict, observed: dict | None, now: datetime) -> bool:
    """Удаляет ли что-то чистка: по метрике своего prune-скрипта (снято за последний прогон)
    или по удалениям, которые видел helper за последние _ROT_DEAD_DAYS суток."""
    if int(r.get("rotation_removed") or 0) > 0:
        return True
    ts = int((observed or {}).get("removed_ts") or 0) if isinstance(observed, dict) else 0
    return ts > 0 and now.timestamp() - ts < _ROT_DEAD_DAYS * 86400


# --- «почему» в тексте алерта -------------------------------------------------
# «CPU 92%» не отвечает на единственный нужный вопрос: из-за чего. 18.09.2026 на
# stand-a рекламная сеть залила 2.3 млн переходов в сутки вместо обычных шести
# тысяч. Пришёл алерт по CPU, разбор занял вечер, хотя всё нужное панель уже
# знала: топ процессов лежит в том же отчёте, трафик и соединения - в минутной
# истории. Теперь это дописывается в сам алерт ({cause} в шаблоне).
_CAUSE_MIN_CPU = 5.0        # % одного ядра: процессы мельче не упоминаем
_CAUSE_TOP_N = 3
_CAUSE_RATIO = 3.0          # во столько раз выше нормы = стоит сказать
_BASE_DAYS = 7              # по скольким суткам считаем норму того же времени
_BASE_HALF = timedelta(minutes=30)  # окно вокруг того же времени в каждом из тех суток
_BASE_MIN_SAMPLES = 20      # меньше замеров - истории мало, молчим
# Пороги «это настоящий поток, а не проснувшаяся из нуля нода»: ночью на простое
# базой бывают байты в секунду, и тогда любой бэкап дал бы «трафик x900».
_SURGE_MIN_NET = 1_000_000  # байт/сек
_SURGE_MIN_CONN = 200
_SURGE_MIN_RPM = 600        # запросов в минуту: 10 в секунду это уже поток


def _fmt_size(b: float) -> str:
    return f"{b / 1024 ** 3:.1f} ГБ" if b >= 1024 ** 3 else f"{b / 1024 ** 2:.0f} МБ"


# Разбор места helper'а diskusage-setup: блок есть, пока раздел заполняется (от 75%),
# helper обновляет его раз в 10 минут. Старше двух часов - helper встал, не показываем.
_DISK_USAGE_MAX_AGE = 2 * 3600
# "Без риска освобождается" упоминаем в алерте, только если это заметная величина
_DISK_SAFE_MIN = 256 * 1024 ** 2


def disk_usage_block(rep: dict) -> dict | None:
    """Блок "на что ушло место" из отчета (report.d/disk-usage.json, агент отдает как есть).
    Возраст меряем часами самой ноды, как у блока веба: при сдвинутых часах живые данные
    иначе пропадали бы."""
    block = ((rep.get("extras") or {}).get("disk-usage")) or {}
    if not isinstance(block, dict) or not isinstance(block.get("fs"), list) or not block["fs"]:
        return None
    ts = float(block.get("ts") or 0)
    ref = float(rep.get("clock_unix") or 0) or datetime.now(timezone.utc).timestamp()
    if ts <= 0 or ref - ts > _DISK_USAGE_MAX_AGE:
        return None
    return block


def disk_top_dirs(fs: dict, n: int = 2) -> list[tuple[str, float]]:
    """Самые большие каталоги раздела без матрешки: /var не называем, если почти все в нем -
    это /var/lib/docker. Каталог пропускаем, когда его потомок из списка держит больше 60%
    его объема, - тогда назван будет потомок."""
    top = [(str(t.get("path") or ""), float(t.get("bytes") or 0))
           for t in fs.get("top") or [] if isinstance(t, dict)]
    keep = []
    for p, b in top:
        if not p or b <= 0:
            continue
        pre = p.rstrip("/") + "/"
        if any(q.startswith(pre) and qb >= 0.6 * b for q, qb in top):
            continue
        keep.append((p, b))
    keep.sort(key=lambda x: -x[1])
    return keep[:n]


def disk_cause(rep: dict, forecast: dict | None = None, mount: str | None = None,
               now: datetime | None = None) -> str:
    """Хвост к дисковому алерту: когда при нынешнем росте раздел заполнится (прогноз
    планировщика), на что ушло место и сколько освобождается без риска на самом
    заполненном разделе. Пусто без прогноза и блока helper'а - тогда алерт как раньше."""
    parts = []
    eta = dfc.mount_eta(forecast, mount, "space", now or datetime.now(timezone.utc)) if mount else None
    if eta is not None:
        parts.append(f"заполнится примерно {dfc.eta_text(eta)}")
    block = disk_usage_block(rep)
    fss = [f for f in (block or {}).get("fs") or [] if isinstance(f, dict)]
    if fss:
        worst = max(fss, key=lambda f: float(f.get("pct") or 0))
        dirs = disk_top_dirs(worst)
        if dirs:
            parts.append("больше всего места: " + ", ".join(f"{p} {_fmt_size(b)}" for p, b in dirs))
        safe = sum(float(i.get("free") or 0) for i in block.get("items") or []
                   if isinstance(i, dict) and i.get("level") == "safe"
                   and i.get("mount") == worst.get("mount"))
        if safe >= _DISK_SAFE_MIN:
            parts.append(f"без риска освобождается ~{_fmt_size(safe)}")
    return " - " + "; ".join(parts) if parts else ""


def disk_top_short(rep: dict, mount: str | None, what: str = "disk") -> str:
    """Главный каталог раздела для короткого алерта: "/var/lib/containerd (58гб)", для inode -
    просто каталог. Пусто без разбора helper'а diskusage-setup."""
    block = disk_usage_block(rep) or {}
    fss = [f for f in block.get("fs") or [] if isinstance(f, dict)]
    if not fss:
        return ""
    fs = next((f for f in fss if mount and f.get("mount") == mount), None)
    if fs is None:
        fs = max(fss, key=lambda f: float(f.get("pct") or 0))
    if what == "inode":
        top = [{"path": t.get("path"), "bytes": t.get("files")} for t in fs.get("itop") or [] if isinstance(t, dict)]
        dirs = disk_top_dirs({"top": top}, 1)
        return dirs[0][0] if dirs else ""
    dirs = disk_top_dirs(fs, 1)
    return f"{dirs[0][0]} ({tg_fmt.size(dirs[0][1])})" if dirs else ""


def _with_fast(fast: dict | None, cause: str) -> str:
    """Быстрое заполнение - первым в хвосте алерта: из-за него алерт пришел без выдержки."""
    ft = fill_alert.fast_text(fast)
    if not ft:
        return cause
    return f" - {ft}" + (f"; {cause[3:]}" if cause.startswith(" - ") else cause)


_DISK_CRIT_DEFAULT = 95  # критичный порог в режиме "только аварии", когда свой выключен


def _disk_crit(s: Server) -> int:
    """Критичный порог места и inode, 0 - выключен. В режиме "только аварии" он единственный, о котором
    приходит алерт: с нулем о кончившемся диске не узнал бы никто, поэтому там вместо нуля 95%."""
    return s.disk_crit_percent or (_DISK_CRIT_DEFAULT if alert_mode.of(s) == alert_mode.CRITICAL else 0)


def _fill_raw(s: Server, value: float) -> int:
    """Уровень по порогам прямо сейчас, без выдержки: 0-3."""
    crit, prob, warn = _disk_crit(s), s.disk_alert_percent, s.disk_warn_percent
    return 3 if crit and value >= crit else 2 if prob and value >= prob else 1 if warn and value >= warn else 0


def _fill_low(s: Server) -> float | None:
    """Нижний из включенных порогов диска: от него считается выдержка и линия отбоя."""
    on = [x for x in (s.disk_warn_percent, s.disk_alert_percent, _disk_crit(s)) if x]
    return float(min(on)) if on else None


_BACKUP_DISK_FREE_LIMIT = 2 * 1024**4  # ТБ в панели отображаются по 1024


def _backup_disk_space(s: Server, disks: list[dict], now: datetime) -> dict[str, tuple[int, int]]:
    """Тома с основными репозиториями или их копиями: точка монтирования -> (всего, доступно)."""
    primary = (s.last_report or {}).get("backup_server") or {}
    mirror = bsrv_mirror.mirror_report(s, now)
    out: dict[str, tuple[int, int]] = {}
    for storage in (primary if primary.get("present") else None, mirror):
        if not storage:
            continue
        total, path = storage.get("disk_total"), storage.get("data_dir")
        if not isinstance(total, int) or total <= 0:
            continue
        path = path if isinstance(path, str) and path.startswith("/") else ""
        free = storage.get("disk_free")
        # df каталога уже разыменовал симлинки. При разных путях ищем тот же том по размеру.
        matches = [d for d in disks if d["total"] == total and d.get("mount")]
        mount_disk = max((d for d in matches if path == d["mount"] or path.startswith(d["mount"].rstrip("/") + "/")),
                         key=lambda d: len(d["mount"]), default=None)
        if mount_disk is None and len(matches) == 1:
            mount_disk = matches[0]
        if free is None and mount_disk is not None:
            free = mount_disk.get("avail")
        used = storage.get("disk_used")
        if free is None and isinstance(used, int):
            free = max(total - used, 0)
        mount = mount_disk["mount"] if mount_disk else path
        if mount and isinstance(free, int):
            out[mount] = (total, free)
    return out


def _disk_fill_samples(s: Server, now: datetime) -> list[tuple[float, str | None, bool]]:
    """Заполнение подходящих разделов: (%, точка монтирования, том бэкапов). Для томов бэкапов важны
    оба порога."""
    rep = s.last_report or {}
    disks = list(dfc.disk_inventory(rep.get("disks")))
    storage = _backup_disk_space(s, disks, now)
    samples = [(d["used"] / d["total"] * 100, d.get("mount"), False)
               for d in disks if d.get("mount") not in storage]
    samples.extend((100 - max(free, 0) / total * 100, mount, True) for mount, (total, free) in storage.items()
                   if free * 10 < total and free < _BACKUP_DISK_FREE_LIMIT)
    return samples


def _disk_fill_sample(s: Server, now: datetime) -> tuple[float, str | None, bool]:
    """Худший из подходящих разделов."""
    return max(_disk_fill_samples(s, now), key=lambda x: x[0], default=(0.0, None, False))


def _inode_samples(rep: dict) -> list[tuple[float, str]]:
    """Занятые inode по разделам: (%, точка монтирования)."""
    return [((d.get("inodes_used") or 0) / d["inodes"] * 100, d.get("mount") or "?")
            for d in dfc.disk_inventory(rep.get("disks")) if d.get("inodes")]


def _fmt_files(n: float) -> str:
    return f"{n / 1e6:.1f} млн" if n >= 1e6 else f"{n / 1e3:.0f} тыс." if n >= 1e3 else str(int(n))


def inode_cause(rep: dict, forecast: dict | None, mount: str | None, now: datetime) -> str:
    """Хвост к алерту по inode: где скопились файлы (дерево helper'а diskusage-setup 0.5)
    и когда inode кончатся при нынешнем росте."""
    parts = []
    eta = dfc.mount_eta(forecast, mount, "inode", now) if mount else None
    if eta is not None:
        parts.append(f"кончатся примерно {dfc.eta_text(eta)}")
    block = disk_usage_block(rep) or {}
    for fs in block.get("fs") or []:
        if not isinstance(fs, dict) or fs.get("mount") != mount:
            continue
        top = [{"path": t.get("path"), "bytes": t.get("files")} for t in fs.get("itop") or []
               if isinstance(t, dict)]
        dirs = disk_top_dirs({"top": top})
        if dirs:
            parts.append("больше всего файлов: " + ", ".join(f"{p} {_fmt_files(n)}" for p, n in dirs))
    return " - " + "; ".join(parts) if parts else ""


# Здоровье физических дисков (helper diskhealth-setup): блок обновляется раз в 2 минуты.
# Старше получаса - helper встал, и судить о дисках не по чему: живой развалившийся RAID
# не должен "выздоравливать" оттого, что отчеты перестали приходить.
_DISK_HEALTH_MAX_AGE = 30 * 60
# Ошибок ввода-вывода в журнале ядра за 10 минут (окно helper'а), меньше - не повод:
# одиночные строки бывают при загрузке и у исправного железа
_DISK_IO_MIN = 10
# Пачки ошибок в пределах часа - одна история, а не алерт и отбой на каждую пачку
_DISK_IO_HOLD = timedelta(hours=1)
# Запас ячеек NVMe (Available Spare): ниже - пора менять, даже если до порога вендора еще есть
_DISK_SPARE_LOW = 20
# Биты Critical Warning NVMe
_NVME_CRIT_BITS = (
    (0x01, "запас ячеек ниже порога"),
    (0x02, "перегрев"),
    (0x04, "надежность снижена из-за ошибок носителя или внутренних"),
    (0x08, "диск перешел в режим только чтения"),
    (0x10, "отказ резервного питания кэша"),
    (0x20, "постоянная память только для чтения"),
)
# Атрибуты SATA SSD с остатком ресурса записи: SMART FAILED только по ним - это износ
_WEAR_ATTRS = {"Wear_Leveling_Count", "SSD_Life_Left", "Media_Wearout_Indicator", "Percent_Lifetime_Remain",
               "Percent_Life_Remaining", "Remaining_Lifetime_Perc"}
# Прогноз заполнения: за сколько часов до конца места или inode предупреждать и бить тревогу.
# Тот же срок, с которого пункт есть в "Что сломано": раньше там он висел с 10 дней, а алерт
# приходил за трое суток, и было непонятно, почему "сломано", а тишина.
_FORECAST_WARN_H = 5 * 24
_FORECAST_CRIT_H = 24
# Счетчики, рост которых за сутки значит, что диск умирает сейчас (статичное число,
# оставшееся с давних времен, - не новость)
_DISK_GROW_LABEL = {
    "realloc": "переназначенные сектора",
    "pending": "нечитаемые сектора",
    "uncorr": "неисправимые ошибки",
    "media": "ошибки носителя",
}


def disk_health_block(rep: dict) -> dict | None:
    """Блок здоровья дисков из отчета (report.d/disk-health.json, агент отдает как есть).
    Возраст - по часам самой ноды, как у остальных блоков helper'ов."""
    block = ((rep.get("extras") or {}).get("disk-health")) or {}
    if not isinstance(block, dict) or block.get("v") != 1:
        return None
    ts = float(block.get("ts") or 0)
    ref = float(rep.get("clock_unix") or 0) or datetime.now(timezone.utc).timestamp()
    if ts <= 0 or ref - ts > _DISK_HEALTH_MAX_AGE:
        return None
    return block


def _dnum(v) -> float | None:
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def nvme_crit_text(cw: int) -> str:
    """Critical Warning NVMe словами: "запас ячеек ниже порога, перегрев"."""
    parts = [txt for bit, txt in _NVME_CRIT_BITS if cw & bit]
    return ", ".join(parts) or "неизвестное предупреждение"


def wear_only_failed(d: dict) -> bool:
    """SMART FAILED у SATA SSD только по атрибуту остатка ресурса (helper 0.5, failnow): диск
    выработал паспортный ресурс, ошибок нет - не поломка."""
    names = {x for x in str(d.get("failnow") or "").split(",") if x}
    return bool(names) and names <= _WEAR_ATTRS


def _disk_title(d: dict) -> str:
    """Имя диска с моделью и серийником: nvme1n1 (Samsung SSD 990 PRO 2TB, DEMO-NVME-DEAD-01).
    В ЦОД диск меняют по серийнику, а имя устройства после перезагрузки может уехать на
    соседний."""
    extra = ", ".join(x for x in (str(d.get("model") or "").strip(),
                                  str(d.get("serial") or "").strip()) if x)
    dev = str(d.get("dev") or "?")
    return f"{dev} ({extra})" if extra else dev


def _int(v) -> int:
    try:
        return int(v or 0)
    except (TypeError, ValueError):
        return 0


def disk_health_problems(block: dict, short: bool = False) -> list[tuple[int, str, str]]:
    """Поломки дисков: (уровень, ключ, текст), серьезные первыми. Ключ стабилен между
    отчетами: по нему алерт понимает, что сломалось НОВОЕ (второй диск при уже
    развалившемся RAID), а не то, о чем уже сказано. Склеенные в одну строку массивы
    дают по записи на массив без текста и одну запись с текстом без ключа: досинхронизи-
    ровавшийся первым md42 не должен выглядеть новой поломкой md43. Ошибки журнала ядра
    сюда не входят, у них своя выдержка (см. _server_conditions). short - диск только по
    имени, без модели и серийника: для сводки на главной. Износа здесь нет: см. ниже."""
    out: list[tuple[int, str, str]] = []
    # RAID с одинаковой бедой склеиваем: оба массива на двух дисках теряют разделы одного
    # и того же умершего диска, и "md42: 1 из 2; md43: 1 из 2" - это одна новость
    degraded: dict[str, list[str]] = {}
    for r in block.get("raid") or []:
        if not isinstance(r, dict) or unobserved.lost(r) & {"dev", "state", "total", "active"}:
            continue
        dev = str(r.get("dev") or "md?")
        tot, act = _int(r.get("total")), _int(r.get("active"))
        failed = str(r.get("failed") or "").strip()
        if r.get("state") == "inactive":
            out.append((3, f"raid:{dev}", f"RAID {dev} не собран (inactive)"))
        elif tot and act < tot:
            tail = (f" ({r['level']})" if r.get("level") else "") + f": работает {act} из {tot} дисков"
            if failed:
                tail += f", сбойный {failed}"
            m = re.match(r"(recovery|resync|reshape)=([\d.]+)%", str(r.get("sync") or ""))
            if m:
                tail += f", идет восстановление {m.group(2)}%"
            degraded.setdefault(tail, []).append(dev)
        elif failed:
            out.append((2, f"raidf:{dev}",
                        f"RAID {dev}: выпал {failed}, работу взял запасной диск"))
    for tail, devs in degraded.items():
        for dev in devs:
            out.append((3, f"raid:{dev}", ""))
        out.append((3, "", f"RAID {', '.join(devs)}{tail}"))

    for d in block.get("disks") or []:
        # имя или серийник выброшены: о каком диске речь, неизвестно, и старая беда пришла бы как новая
        if not isinstance(d, dict) or unobserved.lost(d) & {"dev", "serial"}:
            continue
        name = str(d.get("dev") or "?") if short else _disk_title(d)
        ser = str(d.get("serial") or d.get("dev") or "?")
        err = str(d.get("err") or "")
        if err == "virtual":  # диск ВМ (helper 0.2): SMART нет, здоровье железа видит хостер
            continue
        if d.get("ok") is False:
            if err == "dead":
                why = "не определяется (размер 0)"
            elif err.startswith("no_namespace"):
                why = "не определяется: контроллер есть, диска нет"
            elif err.startswith("state_"):
                why = f"отключен ядром ({err[6:]})"
            else:
                why = "не отвечает"
            out.append((3, f"dead:{ser}", f"диск {name} {why}"))
            continue
        health = str(d.get("health") or "").upper()
        failing = "FAIL" in health or d.get("failing") is True
        crit = str(d.get("crit") or "")
        try:
            cw = int(crit, 16) if crit else 0
        except ValueError:
            cw = 0
        # Износ (у NVMe Percentage Used, у SATA остаток ресурса) - оценка вендора, сколько
        # израсходовано паспортного ресурса записи, а не поломка: за 100% диск выходит из гарантии,
        # а не из строя. Сам по себе он не алертит (заметка в карточке); тревога - по признакам:
        # запас ячеек, ошибки носителя, журнал ошибок, предупреждения NVMe, вердикт SMART
        if failing and not cw and not wear_only_failed(d):
            if d.get("failnow") is None and (_dnum(d.get("wear")) or 0) >= 100:
                # helper до 0.5 не говорит, какой атрибут провален: выработавший ресурс SATA SSD
                # тоже FAILED, будить ночью не за что
                out.append((2, f"smart:{ser}", f"диск {name}: SMART считает диск неисправным, "
                                               f"ресурс выработан (износ {d['wear']}%)"))
            else:
                out.append((3, f"smart:{ser}", f"диск {name}: SMART считает диск неисправным"))
        if cw & ~0x02:
            out.append((3, f"crit:{ser}", f"диск {name}: NVMe сообщает - {nvme_crit_text(cw)} ({crit})"))
        elif cw & 0x02:
            out.append((2, f"hot:{ser}", f"диск {name}: NVMe сообщает о перегреве"))
        spare, thr = _dnum(d.get("spare")), _dnum(d.get("spare_thr"))
        if spare is not None and not cw & 0x01:  # ниже порога диск сам ставит бит 0 (строка выше)
            if thr is not None and spare <= thr:
                out.append((3, f"spare:{ser}", f"диск {name}: запас ячеек {spare:g}% при пороге {thr:g}% - менять"))
            elif spare <= _DISK_SPARE_LOW:
                out.append((2, f"spare:{ser}", f"диск {name}: запас ячеек {spare:g}%"
                                               + (f" (порог {thr:g}%)" if thr is not None else "") + " - пора менять"))
        grow = d.get("grow") if isinstance(d.get("grow"), dict) else {}
        bad = [f"{lbl} +{_int(grow.get(k))}" for k, lbl in _DISK_GROW_LABEL.items() if _int(grow.get(k)) > 0]
        if bad:
            out.append((2, f"grow:{ser}", f"диск {name}: за сутки выросли ошибки - " + ", ".join(bad)))
        elif d.get("type") == "nvme" and _int(d.get("media")) > 0:
            # у NVMe ошибка носителя - данные однажды не прочитались, переназначения секторов он
            # не показывает: это и есть признак, даже давний
            out.append((2, f"media:{ser}", f"диск {name}: ошибок носителя {_int(d.get('media'))} "
                                           "(данные не прочитались) - пора менять"))
        if _int(grow.get("ioerr")) > 0:
            out.append((2, f"errlog:{ser}", f"диск {name}: за сутки в журнале ошибок NVMe новые ошибки "
                                            "чтения или записи"))
        if _int(grow.get("crc")) > 0:
            out.append((1, f"crc:{ser}", f"диск {name}: за сутки +{_int(grow.get('crc'))} ошибок "
                                         "передачи (CRC), проверьте кабель или разъем"))

    ts = _int(block.get("ts"))
    for m in block.get("missing") or []:
        if not isinstance(m, dict):
            continue
        ser = str(m.get("serial") or "?")
        ago = max(0, ts - _int(m.get("last")))
        when = f"{ago // 3600} ч назад" if ago >= 3600 else f"{max(1, ago // 60)} мин назад"
        title = str(m.get("dev") or "?") if short else _disk_title(m)
        out.append((3, f"missing:{ser}", f"пропал диск {title}, последний раз виден {when}"))
    out.sort(key=lambda p: -p[0])
    return out


# DNS ноды (агент 2.25): через какие резолверы нода ходит и как быстро они отвечают, фоновый
# замер. Повод - сбой рекурсивных DNS Hetzner 08.10.2026: имена резолвились по 5 секунд, k8s не
# мог скачать образы. Медленно - дольше 1,5 с: для программы это уже подвисание, а glibc ждет
# резолвер до 5 секунд. Проблема - когда медленно или совсем не резолвится имя не из кэша (то,
# что почувствуют программы) или когда тормозят все резолверы ноды разом. Один медленный из
# нескольких - видно в карточке, но не алерт: systemd-resolved уйдет на соседний.
_DNS_SLOW_MS = 1500
# Имя не из кэша резолвер ищет у авторитетных серверов домена панели, и путь до них бывает
# длинным: с нод в Hetzner новые имена example.com и example.org (их DNS в России) резолвятся
# 0,5-1,5 с и в обычный день. Поломка - 3 с и больше: при сбое Hetzner было 5 с.
_DNS_MISS_SLOW_MS = 3000
_DNS_FRESH = 5 * 60       # снимок старше - агент его не обновляет, не судим
_DNS_MISS_FRESH = 12 * 60  # резолв не из кэша мерится раз в 5 минут
_DNS_HOLD = 10 * 60       # держится 10 минут - алерт: разовый медленный ответ бывает у любого


def dns_block(rep: dict) -> dict | None:
    """Свежий снимок DNS ноды из отчета или None."""
    d = rep.get("dns")
    if not isinstance(d, dict):
        return None
    resolvers = d.get("servers")
    if resolvers is not None and not isinstance(resolvers, list):
        return None
    try:
        ref = float(rep.get("clock_unix") or 0) or datetime.now(timezone.utc).timestamp()
        if ref - float(d.get("ts") or 0) > _DNS_FRESH:
            return None
        miss_ts = float(d.get("miss_ts") or 0)
        miss_ms = int(d.get("miss_ms") or 0)
        valid_resolvers = []
        for resolver in resolvers or []:
            if isinstance(resolver, dict) and resolver.get("addr"):
                if not isinstance(resolver["addr"], str):
                    return None
                ms = int(resolver["ms"]) if resolver.get("ms") is not None else -1
                valid_resolvers.append({**resolver, "ms": ms})
    except (TypeError, ValueError, OverflowError):
        return None
    return {**d, "miss_ts": miss_ts, "miss_ms": miss_ms, "servers": valid_resolvers}


def _dns_answer(x: dict) -> str:
    ms = int(x.get("ms") if x.get("ms") is not None else -1)
    if ms >= 0:
        return f"{ms} мс"
    err = str(x.get("err") or "")
    return "нет ответа" if err in ("", "timeout") else err


def dns_slow_servers(d: dict) -> list[dict]:
    """Резолверы, которые отвечают дольше порога или не отвечают."""
    out = []
    for x in d.get("servers") or []:
        if not isinstance(x, dict) or not x.get("addr") or "ms" in unobserved.lost(x):
            continue
        ms = int(x.get("ms") if x.get("ms") is not None else -1)
        if ms < 0 or ms > _DNS_SLOW_MS:
            out.append(x)
    return out


def dns_problem(rep: dict) -> str:
    """Что не так с DNS ноды, словами; пусто - все в порядке или судить не по чему."""
    d = dns_block(rep)
    if d is None:
        return ""
    ref = float(rep.get("clock_unix") or 0) or datetime.now(timezone.utc).timestamp()
    servers = [x for x in d.get("servers") or [] if isinstance(x, dict) and x.get("addr")]
    slow = dns_slow_servers(d)
    miss_ts = float(d.get("miss_ts") or 0)
    miss = int(d.get("miss_ms") if d.get("miss_ms") is not None else 0)
    # Быстрый ответ ошибкой (SERVFAIL, REFUSED) на несуществующее имя - не поломка: так отвечает
    # DNS меша 100.100.100.100, и systemd-resolved отдает SERVFAIL, хотя корпоративный резолвер
    # рядом сказал NXDOMAIN, а настоящие имена резолвятся (corp-ai-dev). Поломка -
    # ответа нет совсем или он дольше 3 с.
    miss_err = str(d.get("miss_err") or "")
    miss_bad = miss_ts > 0 and ref - miss_ts <= _DNS_MISS_FRESH and (
        miss > _DNS_MISS_SLOW_MS or (miss < 0 and miss_err in ("", "timeout")))
    all_bad = bool(servers) and len(slow) == len(servers)
    if not miss_bad and not all_bad:
        return ""
    parts = []
    if miss_bad:
        parts.append("имя не из кэша " + (
            f"не резолвится ({_dns_answer({'ms': -1, 'err': d.get('miss_err')})})" if miss < 0
            else f"резолвится {miss} мс"))
    if slow:
        parts.append("резолверы: " + ", ".join(f"{x['addr']} {_dns_answer(x)}" for x in slow))
    return "; ".join(parts)


def dns_suspects(rep: dict) -> set[str]:
    """Резолверы, на которые падает подозрение при поломке DNS ноды: медленные, а если на прямые
    запросы все отвечают быстро (из кэша), а не резолвится имя не из кэша, - все резолверы ноды.
    Так было вечером 08.10.2026 у Hetzner: кэш отвечал мгновенно, новые имена не резолвились у
    четырех нод, а подсказка про сбой у провайдера не сработала ни разу. Свои резолверы ноды
    (127.0.0.1, DNS меша 100.100.100.100) у каждой ноды свои, по ним ноды не сравниваем."""
    d = dns_block(rep) or {}
    slow = {x["addr"] for x in dns_slow_servers(d)}
    every = {x["addr"] for x in d.get("servers") or [] if isinstance(x, dict) and x.get("addr")}
    return {a for a in (slow or every) if not a.startswith("127.") and a != "100.100.100.100"}


def dns_others_hint(sid: int, slow_by: dict[int, set[str]]) -> str:
    """У скольких еще нод сейчас тормозят те же резолверы: тогда это сбой у провайдера."""
    mine = slow_by.get(sid) or set()
    if not mine:
        return ""
    n = sum(1 for other, addrs in slow_by.items() if other != sid and addrs & mine)
    return f". Так же у {n} других нод с теми же резолверами, похоже на сбой у провайдера" if n >= 2 else ""


def dns_dead_resolvers(rep: dict, tracked: dict | None, now: datetime) -> list[tuple[dict, str]]:
    """Резолверы, которые тормозят или молчат дольше _DNS_HOLD подряд: [(замер, с какого
    момента)]. tracked - alert_state dns_res, его ведет цикл алертов."""
    d = dns_block(rep)
    if d is None or not isinstance(tracked, dict):
        return []
    out = []
    for x in dns_slow_servers(d):
        since = tracked.get(x["addr"])
        t0 = _parse_iso(since) if isinstance(since, str) else None
        if t0 is not None and (now - t0).total_seconds() >= _DNS_HOLD:
            out.append((x, since))
    return out


def _dns_res_text(x: dict) -> str:
    ans = _dns_answer(x)
    if ans == "нет ответа":
        return "не отвечает"
    return f"отвечает {ans}" if ans.endswith(" мс") else f"отвечает ошибкой {ans}"


# Сдвиг часов панель меряет по отчету: свое время на приеме минус время ноды на отправке. В
# разницу входит и дорога отчета, а агент шлет каждый отчет новым соединением и перед ним
# резолвит имя панели: когда резолверы Hetzner тормозили (08.10.2026, по 4-6 с), у нод с
# точными часами набегал такой же "сдвиг", и карточка советовала синхронизировать время.
# Дорога только прибавляет, поэтому сдвиг - минимум за 5 минут: хоть один отчет за это время
# доходит быстро. Отчет идет не дольше 15 с (таймаут агента), и два отчета подряд выше минимума
# больше чем на 20 с - это часы перевели назад: окно начинаем заново.
_CLOCK_WIN = 300
_CLOCK_JUMP = 20


def clock_skew_window(prev: dict | None, raw: int, ts: float) -> dict:
    """Окно сдвига часов после нового отчета: {"win": [[время, сдвиг], ...] по возрастанию
    сдвига, первый - минимум за _CLOCK_WIN; "last": сырой сдвиг прошлого отчета}."""
    p = prev if isinstance(prev, dict) else {}
    win = [w for w in p.get("win") or []
           if isinstance(w, list) and len(w) == 2 and ts - w[0] < _CLOCK_WIN]
    last = p.get("last")
    if win and raw - win[0][1] > _CLOCK_JUMP and isinstance(last, int) and last - win[0][1] > _CLOCK_JUMP:
        win = []
    while win and win[-1][1] >= raw:
        win.pop()
    win.append([int(ts), raw])
    return {"win": win, "last": raw}


# Сервер задыхается (агент 2.26). PSI из /proc/pressure - доля времени, когда процессы ждали
# ресурс: some - хоть один, full - все разом (сервер ничего не делал). Берем среднее за минуту,
# сверху выдержка алерта (alert_sustain_seconds): ночной бэкап на пару минут - не повод.
# Пороги - для того, что видно глазами: memory full 10% - уже свопится и тормозит.
_PSI_MEM_FULL = 10.0
_PSI_MEM_SOME = 40.0
_PSI_IO_FULL = 50.0
_PSI_IO_SOME = 80.0
# На хранилище бэкапов ожидание диска видно на графике. Алертим по просадке передачи
# (backup_transfer), зависшим задачам и реальным ошибкам дисков.
# Пока свой бэкап идет на обычном сервере (backup_busy): холодная копия на сетевом хранилище каждый
# час тянет к себе бэкапы других серверов, и процессы ждали хранилище по 3-4 часа каждое утро -
# красная тревога и отбой на его обычной работе. Свое задание запущено или стартовало за последний
# час (_BK_RECENT_S), в базе идет дамп. Задания чаще чем раз в полчаса (метрики раз в 5 минут) - не
# окно бэкапа, иначе окно было бы всегда. Бэкап кончился, а диск все ждут - выдержка снова обычная
_BACKUP_JOB_IO_HOLD_S = 6 * 3600
_BK_RECENT_S = 3600
_BK_FREQ_S = 1800
# Зависшие процессы (агент 2.40, dstate.stuck) - как их видит ядро (hung_task): тот же процесс в D
# отчет за отчетом и ни одного переключения контекста дольше двух минут. Само число процессов в D
# не беда: под тяжелым чтением в D каждую секунду другие процессы на миллисекунды, на базе их было
# 2-23 сутками, а не висел ни один (алерт держался три дня). Число остается в карточке справкой и
# у старых агентов тоже не алертит. hung_new - на сколько за 10 минут вырос hung_task_detect_count
# ядра: он растет на каждой проверке, пока задача висит.
_FDS_WARN, _FDS_PROB = 80.0, 90.0


def _stuck_dur(sec: int) -> str:
    if sec >= 3600:
        return f"{sec // 3600} ч {sec % 3600 // 60} мин"
    return f"{max(sec // 60, 1)} мин"


def dstate_stuck(rep: dict) -> tuple[list[dict], int]:
    """Зависшие процессы (дольше всех первыми) и рост счетчика hung_task ядра за 10 минут."""
    ds = rep.get("dstate") if isinstance(rep.get("dstate"), dict) else {}
    raw = ds.get("stuck")
    stuck = [x for x in raw if isinstance(x, dict)] if isinstance(raw, list) else []
    stuck.sort(key=lambda x: -_int(x.get("sec")))
    return stuck, max(_int(ds.get("hung_new")), 0)


def _stuck_text(stuck: list[dict], hung: int) -> str:
    """"завис postgres (PID 4242) в ожидании диска или сети 7 мин, wchan ..." или перечень."""
    def who(x: dict) -> tuple[str, int, str, str]:
        return (str(x.get("comm") or "?"), _int(x.get("pid")), str(x.get("wchan") or ""),
                _stuck_dur(_int(x.get("sec"))))

    if len(stuck) == 1:
        c, pid, w, d = who(stuck[0])
        return f"завис {c} (PID {pid}) в ожидании диска или сети {d}" + (f", wchan {w}" if w else "")
    if stuck:
        n = len(stuck)
        items = [f"{c} (PID {pid}{f', wchan {w}' if w else ''}) {d}" for c, pid, w, d in map(who, stuck[:3])]
        return (f"зависли в ожидании диска или сети {n} {_plural(n, 'процесс', 'процесса', 'процессов')}: "
                + ", ".join(items) + (f" и еще {n - 3}" if n > 3 else ""))
    return f"ядро видит зависшие задачи: hung_task сработал {hung} {_plural(hung, 'раз', 'раза', 'раз')} за 10 мин"


def pressure_hint(rep: dict) -> str:
    """Вторая строка алерта про зависшие: что это значит и куда смотреть."""
    stuck, hung = dstate_stuck(rep)
    if stuck:
        who = "процесс дольше 2 мин в D и ни разу не проснулся" if len(stuck) == 1 else \
            "процессы дольше 2 мин в D и ни разу не проснулись"
        return (f"{who}: так висят на умирающем диске, подвисшем NFS или хранилище. "
                f"На чем висит: sudo cat /proc/{_int(stuck[0].get('pid'))}/stack и dmesg")
    if hung:
        return ("ядро видит задачу в D дольше hung_task_timeout_secs: процесс и стек в dmesg "
                "(blocked for more than)")
    return ""


def pressure_problems(rep: dict, going: bool = False, *, disk_io: bool = True) -> list[tuple[int, str, str]]:
    """(уровень, ресурс, текст) по свежему отчету: память и диск по PSI, зависшие процессы,
    файловые дескрипторы. Пусто - все в норме или агент старше 2.26.
    Память кончилась на всем сервере (app/mem_starve.py) - ресурс "thrash" вместо "mem", у него
    своя короткая выдержка; going - такой эпизод уже идет (pressure_res), пороги ниже."""
    out: list[tuple[int, str, str]] = []
    psi = rep.get("psi") if isinstance(rep.get("psi"), dict) else {}

    def val(k: str) -> float:
        try:
            return float(psi.get(k) or 0)
        except (TypeError, ValueError):
            return 0.0

    mf, ms = val("mem_full_60"), val("mem_some_60")
    if mem_starve.starving(rep, going):
        out.append((2, "thrash", mem_starve.text(rep)))
    elif mf >= _PSI_MEM_FULL:
        out.append((2, "mem", f"не хватает памяти: все процессы разом стоят {mf:.0f}% времени"))
    elif ms >= _PSI_MEM_SOME:
        out.append((1, "mem", f"не хватает памяти: процессы ждут память {ms:.0f}% времени"))
    io_f, io_s = val("io_full_60"), val("io_some_60")
    if disk_io and io_f >= _PSI_IO_FULL:
        out.append((2, "io", f"диск не успевает: все процессы разом ждут диск {io_f:.0f}% времени"))
    elif disk_io and io_s >= _PSI_IO_SOME:
        out.append((1, "io", f"диск не успевает: процессы ждут диск {io_s:.0f}% времени"))
    stuck, hung = dstate_stuck(rep)
    if stuck or hung:
        out.append((2, "dstate", _stuck_text(stuck, hung)))
    fd = rep.get("fds") if isinstance(rep.get("fds"), dict) else {}
    used, lim = _int(fd.get("used")), _int(fd.get("max"))
    if lim > 0:
        pct = used / lim * 100
        if pct >= _FDS_WARN:
            out.append((2 if pct >= _FDS_PROB else 1, "fds",
                        f"файловые дескрипторы заняты на {pct:.0f}% ({used} из {lim})"))
    out.sort(key=lambda x: -x[0])
    return out


def _bsrv_role(rep: dict, s: Server | None) -> bool:
    """Сервер бэкапов: rest-server или резервный сервер бэкапов"""
    return bool((rep.get("backup_server") or {}).get("present")) or bool(getattr(s, "backup_mirror_role", False))


def _alert_cpu(cpu: float, iowait: float | None, backup_host: bool) -> float:
    # Агент считает cpu_percent как 100 - idle, включая iowait. На бэкап-серверах
    # ожидание диска проверяется отдельно по состоянию бэкапа и ошибкам диска.
    if backup_host and isinstance(iowait, (int, float)) and 0 < iowait <= cpu:
        return cpu - iowait
    return cpu


def backup_busy(rep: dict) -> str:
    """Какой бэкап сейчас идет на самом сервере ("" - никакой): свое задание (custom-backups) запущено
    или стартовало за последний час, или в базе идет дамп"""
    now_ts = float(rep.get("clock_unix") or 0) or time.time()
    blk = (rep.get("extras") or {}).get(custom_backups.EXTRA_KEY)
    for j in (blk.get("jobs") or []) if isinstance(blk, dict) else []:
        if not isinstance(j, dict) or j.get("kind") not in ("systemd", "cron"):
            continue
        run, nxt = _int(j.get("run_ts")), _int(j.get("next_ts"))
        if j.get("kind") == "systemd" and run and 0 < nxt - run < _BK_FREQ_S:
            continue
        if j.get("kind") == "cron" and custom_backups.cron_interval(str(j.get("schedule") or "")) < _BK_FREQ_S:
            continue
        if j.get("running") or (run and 0 <= now_ts - run <= _BK_RECENT_S):
            return str(j.get("name") or j.get("unit") or "бэкап")
    for x in db_health.block({**rep, "clock_skew_sec": 0}, datetime.fromtimestamp(now_ts, timezone.utc)) or []:
        for f in ("xact_app", "idle_xmin_app", "idle_app"):
            if db_health.is_dump(str(x.get(f) or "")):
                return str(x.get(f))
    return ""


def pressure_hold_s(rep: dict, pr: list[tuple[int, str, str]], s: Server | None = None) -> float | None:
    """Своя выдержка алерта о давлении: пока на сервере идет свой бэкап, когда ждут
    только диск; кончилась память на всем сервере - mem_starve.HOLD_S, если общая
    выдержка сервера не короче. None - общая выдержка сервера."""
    if any(r == "thrash" for _l, r, _t in pr):
        ss = getattr(s, "alert_sustain_seconds", None)
        return float(min(mem_starve.HOLD_S, _SUSTAIN_DEFAULT if ss is None else max(int(ss), 0)))
    if pr and all(r == "io" for _l, r, _t in pr) and backup_busy(rep):
        return _BACKUP_JOB_IO_HOLD_S
    return None


def bsrv_io_note(hold_s: float, rep: dict) -> str:
    """Пояснение к длительному ожиданию диска во время собственного бэкапа."""
    job = backup_busy(rep)
    return f"во время бэкапа{f' ({job})' if job else ''} так бывает, но не дольше {hold_s // 3600:.0f} ч"


# Ноды кластера (агент 2.26 отдает условия): kubelet под давлением уже выселяет поды или не
# пускает новые, NotReady - на ноде не работает ничего нового
_KUBE_NODE_COND = {
    "MemoryPressure": "не хватает памяти (MemoryPressure)",
    "DiskPressure": "мало места на диске (DiskPressure)",
    "PIDPressure": "кончаются PID (PIDPressure)",
    "NetworkUnavailable": "сеть не настроена (NetworkUnavailable)",
}


def kube_node_problems(rep: dict) -> list[str]:
    """'нода w1 не готова (NotReady)', 'нода w2: мало места на диске (DiskPressure)'."""
    kube = rep.get("kube") or {}
    if not kube.get("access"):
        return []
    out = []
    for n in kube.get("nodes") or []:
        if not isinstance(n, dict):
            continue
        if "name" in unobserved.lost(n):
            continue
        name = n.get("name") or "?"
        if n.get("ready") is False:
            out.append(f"нода {name} не готова (NotReady)")
        conds = [_KUBE_NODE_COND.get(str(c), str(c)) for c in n.get("pressure") or []]
        if conds:
            out.append(f"нода {name}: " + ", ".join(conds))
    return out


def kube_jobs_complete(rep: dict) -> bool:
    """Список Job известен целиком: пустой failed_jobs агент не шлет (omitempty), и при 403 или
    таймауте его тоже нет. Различает их jobs_complete (агент 2.78), старый агент - как раньше"""
    kube = rep.get("kube") or {}
    return bool(kube.get("access")) and kube.get("jobs_complete", True) is True


# Виды, которые панель знает только из kube-api: без доступа к кластеру о них не известно ничего
_KUBE_API_KINDS = frozenset({"kube_cron", "backup_cron", "kube_job", "kube_node", "kube_pod", "kube_restarts"})


def kube_pods_unknown(rep: dict) -> bool:
    """Список подов не прочитан (403, таймаут): поля pods нет, а агент сказал pods_complete=false.
    Урезанный список большого кластера (все проблемные и добор здоровыми) - не то: pods в нем есть,
    и беды в нем видны. Старый агент без признака - как раньше, без поля - пусто."""
    kube = rep.get("kube") or {}
    return bool(kube.get("access")) and kube.get("pods_complete", True) is False and not kube.get("pods")


def mute_unknown(rep: dict) -> set[str]:
    """Виды, источник которых в этом отчете не прочитан (app/mute_watch.py): заглушка на них не "тихая".
    Кластер есть, а доступа нет - все виды kube-api; список CronJob или Job не прочитан - свои виды.
    Нет блока kube - кластера нет, его беды правда кончились. Плюс виды, чьи поля выбросил прием или
    не узнал сам агент (app/unobserved.py)."""
    kube, out = rep.get("kube"), set(unobserved.kinds(rep))
    if not isinstance(kube, dict):
        return out
    if not kube.get("access"):
        return out | _KUBE_API_KINDS
    if not kube_cron.complete(rep):
        out |= {"kube_cron", "backup_cron"}
    if not kube_jobs_complete(rep):
        out.add("kube_job")
    if kube_pods_unknown(rep):
        out.add("kube_pod")
    return out


def kube_failed_jobs(rep: dict, now: datetime | None = None, hours: int | None = None) -> list[dict]:
    """Упавшие разовые Job кластера (агент 2.26, за неделю); hours - только свежее."""
    kube = rep.get("kube") or {}
    if not kube.get("access"):
        return []
    out = []
    for j in kube.get("failed_jobs") or []:
        if not isinstance(j, dict):
            continue
        ts = _int(j.get("ts"))
        if hours is not None and now is not None and (not ts or now.timestamp() - ts > hours * 3600):
            continue
        out.append(j)
    return out


def failed_jobs_text(jobs: list[dict], limit: int = 3) -> str:
    items = [f"{j.get('ns', '?')}/{j.get('name', '?')}" + (f" ({j['reason']})" if j.get("reason") else "")
             for j in jobs[:limit]]
    if len(jobs) > limit:
        items.append(f"и еще {len(jobs) - limit}")
    return ", ".join(items)


# Выдержка нового упавшего разового Job до алерта. Пробный Job (миграция, проверка бэкапа) падает,
# его удаляют, правят и запускают заново (-v2, -v3...): алерт на каждый приходил раньше, чем
# успевали поправить. Алерт - только если Job провисел упавшим в свежих отчетах столько; пропавший
# раньше (удален, пересоздан, снесли namespace) уходит молча. Отсчет - с первой встречи панелью, а
# не от ts агента: после перерыва агент мог прислать давний провал
_KUBE_JOB_HOLD_S = 15 * 60


def kube_job_hold(pending: dict | None, keys: list[str], tick: object, now: datetime,
                  observed: bool) -> tuple[dict[str, str], list[str]]:
    """Выдержка упавших Job: ({ключ: начало выдержки}, дозревшие ключи). pending - alert_state
    "kube_jobs_pending", keys - новые упавшие, которым положен алерт: остальные из pending уходят.
    tick - прошлый учтенный тик ("kube_jobs_tick"), observed - этот тик видит свежий отчет при
    включенном правиле. Время без наблюдения (нода молчит, отчет несвежий, вид заглушен) выдержку не
    засчитывает и не сбрасывает: начало сдвигается на него вперед. Тиков не было дольше
    report_progress.MAX_SAME_SECONDS (перезапуск, тяжелый тик) - засчитывается не больше него: на
    медленной панели каждый тик дольше, и сдвиг на весь промежуток не дал бы Job дозреть никогда."""
    last = _parse_iso(tick)
    gap = max((now - last).total_seconds(), 0.0) if last is not None else 0.0
    shift = gap if not observed else max(gap - report_progress.MAX_SAME_SECONDS, 0.0)
    out: dict[str, str] = {}
    for k in keys:
        at = _parse_iso((pending or {}).get(k))
        out[k] = (now if at is None else at + timedelta(seconds=shift)).isoformat()
    ripe = [k for k in keys if observed and (now - _parse_iso(out[k])).total_seconds() >= _KUBE_JOB_HOLD_S]
    return out, ripe


# Сеть ноды. TCP - агент 2.26, ошибки и дропы интерфейсов агент шлет давно. Все в секунду,
# с той же выдержкой, что у CPU и RAM.
_RETRANS_PCT = 10.0       # % сегментов, ушедших повторно: потери на пути
_RETRANS_MIN_OUT = 100.0  # сегментов/с: на тихой ноде доля прыгает от пары потерь
_LISTEN_OVF_MIN = 1.0     # переполнений очереди accept: сервис не успевает принимать
_CT_DROP_MIN = 1.0        # новых соединений, выброшенных conntrack
_IF_ERRS_MIN = 1.0
# Единицы дропов в секунду бывают и у здоровой ноды (чужие протоколы, LLDP), поэтому порог
# высокий; виртуальные мосты и туннели Docker и Kubernetes не считаем
_IF_DROPS_MIN = 100.0
_IF_VIRTUAL = ("docker", "br-", "cali", "flannel", "cni", "kube-", "vxlan", "tunl", "lxc", "virbr", "weave")
# К кому уходят повторы (агент 2.32 смотрит ss -ti, когда их много). Почти все к одному адресу -
# это канал до него, а не сеть сервера: одна большая выгрузка через плохую сеть давала "18%
# сегментов уходят повторно" при здоровом сервере. Такое не алертим, видно в карточке.
_PEER_DOMINANT = 0.8
_PEER_MIN_TOTAL = 30  # повторов за просмотр: по меньшему числу о получателях не судим


def _num(v) -> float:
    try:
        f = float(v or 0)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    return f if math.isfinite(f) else 0.0


def retrans_peers(tcp: dict) -> tuple[list[dict], float]:
    """Получатели повторов TCP из отчета (агент 2.32) и доля главного из них. Пусто - агент
    старый или повторов слишком мало, чтобы судить."""
    peers = [p for p in (tcp.get("peers") or []) if isinstance(p, dict) and p.get("ip")]
    total = _num(tcp.get("peers_total"))
    if not peers or total < _PEER_MIN_TOTAL:
        return [], 0.0
    return peers, min(_num(peers[0].get("retrans")) / total, 1.0)


def peer_label(p: dict) -> str:
    """'198.51.100.7 (caddy:443)': адрес, процесс и локальный порт, если агент их узнал."""
    what = str(p.get("proc") or "")
    if p.get("port"):
        what = f"{what}:{p['port']}" if what else f"порт {p['port']}"
    return f"{p.get('ip')} ({what})" if what else str(p.get("ip"))


def net_problems(rep: dict) -> list[tuple[int, str, str]]:
    """(уровень, что, текст) по свежему отчету: потери TCP, переполнения очереди accept,
    дропы conntrack, ошибки и дропы интерфейсов."""
    out: list[tuple[int, str, str]] = []
    tcp = rep.get("tcp") if isinstance(rep.get("tcp"), dict) else {}
    ct = _num(tcp.get("ct_drop"))
    if ct >= _CT_DROP_MIN:
        out.append((2, "conntrack", f"conntrack выбрасывает новые соединения: {ct:.0f} в секунду"))
    sent, again = _num(tcp.get("out")), _num(tcp.get("retrans"))
    # Повторы SYN - подключения, на которые никто не ответил, а не потери на пути: торрент-клиент
    # за VPN на ноде-входе давал "28% сегментов уходят повторно" при чистой сети (агент 2.30+)
    syn = min(_num(tcp.get("syn_retrans")), again)
    sent, again = max(sent - syn, 0.0), again - syn
    # без адреса или счета получателя не понять, не один ли он дает все потери
    who = not unobserved.nameless(rep, "tcp.peers", "ip", "retrans")
    if who and sent >= _RETRANS_MIN_OUT and again / sent * 100 >= _RETRANS_PCT:
        peers, top = retrans_peers(tcp)
        if not (peers and top >= _PEER_DOMINANT):
            txt = f"TCP теряет пакеты: {again / sent * 100:.0f}% уходит повторно"
            if peers:
                txt += ", больше всего к " + ", ".join(peer_label(p) for p in peers[:2])
            out.append((1, "retrans", txt))
    ovf = _num(tcp.get("listen_ovf"))
    if ovf >= _LISTEN_OVF_MIN:
        n = round(ovf)
        out.append((1, "listen", f"сервис не успевает принимать соединения: очередь accept "
                                 f"переполняется {n} {_plural(n, 'раз', 'раза', 'раз')} в секунду"))
    for i in rep.get("net_ifaces") or []:
        if not isinstance(i, dict) or "if" in unobserved.lost(i):
            continue
        name = str(i.get("if") or "?")
        errs, drops = _num(i.get("errs")), _num(i.get("drops"))
        if errs >= _IF_ERRS_MIN:
            n = round(errs)
            out.append((1, "iface", f"{name}: {n} {_plural(n, 'ошибка', 'ошибки', 'ошибок')} в секунду"))
        if drops >= _IF_DROPS_MIN and not name.startswith(_IF_VIRTUAL):
            n = round(drops)
            out.append((1, "iface", f"{name}: {n} {_plural(n, 'дроп', 'дропа', 'дропов')} в секунду"))
    out.sort(key=lambda x: -x[0])
    return out


def net_hint(rep: dict, nets: list[tuple[int, str, str]]) -> str:
    """Вторая строка алерта: что это значит и куда смотреть - по главной причине."""
    if not nets:
        return ""
    _lvl, kind, text = nets[0]
    if kind == "retrans":
        if retrans_peers(rep.get("tcp") if isinstance(rep.get("tcp"), dict) else {})[0]:
            return "потери у разных получателей сразу: похоже на канал или сетевую карту сервера, стоит спросить хостера"
        return "соединения тормозят; к кому уходят повторы: ss -ti | grep retrans"
    if kind == "conntrack":
        return "новые подключения к серверу теряются: таблица conntrack забита"
    if kind == "listen":
        return "клиенты ловят таймауты подключения: сервис перегружен или у него мал backlog"
    if "ошиб" in text:
        return "битые пакеты на карте: кабель, порт или драйвер, это к хостеру"
    return "карта не успевает принимать пакеты: мало буферов (ethtool -G) или CPU на прерывания"


# Диск тормозит: задержка ввода-вывода (await) устойчиво высокая. За неделю истории парка
# (13.10.2026) задержка выше 100 мс не держалась нигде даже 5 минут подряд, выше 50 мс - только на
# дисках серверов бэкапов во время бэкапа: порог 100 мс с выдержкой алерта шума не дает.
_DISK_SLOW_MS = 100
_DISK_SLOW_CRIT_MS = 500
_DISK_GLITCH_MS = 60000  # счетчик сбросился или перевалил: 717 секунд на NVMe - не задержка
_DISK_SKIP = ("loop", "ram", "sr", "zram", "fd")


def disk_slow(rep: dict) -> tuple[int, str]:
    """(уровень, текст) по самому медленному диску сейчас; выдержку добавляют вызывающие"""
    worst = None
    for d in (rep or {}).get("disk_devs") or []:
        if not isinstance(d, dict):
            continue
        dev = str(d.get("dev") or "")
        if not dev or dev.startswith(_DISK_SKIP):
            continue
        try:
            aw, util = float(d.get("await") or 0), float(d.get("util") or 0)
        except (TypeError, ValueError):
            continue
        if aw >= _DISK_GLITCH_MS:
            continue
        if worst is None or aw > worst[0]:
            worst = (aw, dev, util)
    if worst is None or worst[0] < _DISK_SLOW_MS:
        return 0, ""
    aw, dev, util = worst
    return (2 if aw >= _DISK_SLOW_CRIT_MS else 1,
            f"диск {dev} тормозит: задержка {round(aw)} мс, загружен на {round(util)}%")


def _held_long(s: Server, state: dict, key: str, now: datetime, hold_s: float | None = None) -> bool:
    """Держится ли "<вид>_since" дольше выдержки алерта: главная показывает то же, что алертит.
    hold_s - своя выдержка вида вместо общей."""
    since = _parse_iso(state.get(f"{key}_since") or "")
    ss = getattr(s, "alert_sustain_seconds", None)
    hold = (_SUSTAIN_DEFAULT if ss is None else max(int(ss), 0)) if hold_s is None else hold_s
    return since is not None and (now - since).total_seconds() >= hold


def _routine_tail(state: dict, key: str, now: datetime) -> str:
    """Хвост к беде, которую цикл алертов узнал как распорядок (alert_state "<вид>_quiet")"""
    try:
        q = float(state.get(f"{key}_quiet") or 0)
    except (TypeError, ValueError):
        return ""
    usual = str(state.get(f"{key}_usual") or "")
    return f" (так каждый день в {usual}, алерт не шлем)" if q > now.timestamp() and usual else ""


_IO_BUSY = 20  # диск занят меньше - не он причина, называть его нечестно


def io_cause(rep: dict) -> str:
    """Хвост к давлению на диск: какой диск занят и с какой задержкой. Процессы ждут, а локальные
    диски свободны (ждут сетевую файловую систему или хранилище гипервизора) - так и сказать: строка
    "sda занят на 0%" показывала не туда"""
    devs = [d for d in rep.get("disk_devs") or [] if isinstance(d, dict) and d.get("util") is not None]
    if not devs:
        return ""
    d = max(devs, key=lambda x: float(x.get("util") or 0))
    aw = float(d.get("await") or 0)
    if float(d["util"]) < _IO_BUSY:
        return f" - при этом локальные диски почти свободны (самый занятый {d.get('dev') or '?'} на {float(d['util']):.0f}%)"
    return f" - {d.get('dev') or '?'} занят на {float(d['util']):.0f}%" + (f", задержка {aw:.0f} мс" if aw else "")


# Строки метрик в "Что сломано": подпись, единица, порог алерта. Линия снятия (порог минус _HYST) -
# только у CPU и RAM, у остальных алерт снимается сразу под порогом.
_METRIC_ROW = {"cpu": ("CPU", "%", "cpu_alert_percent"), "mem": ("RAM", "%", "mem_alert_percent"),
               "temp": ("CPU", "°C", "temp_alert_c"), "conntrack": ("conntrack", "%", "conntrack_alert_percent"),
               "disktemp": ("диск", "°C", "disk_temp_alert_c")}


def _metric_row(s: Server, state: dict, now: datetime, kind: str, value: float, *,
                cpu_without_iowait: bool = False) -> str:
    """Строка CPU, RAM, температур и conntrack для "Что сломано": что держит алерт - среднее за
    последние полчаса ("<вид>_avg", ведет цикл алертов), а сейчас - если заметно отличается. Под
    порогом CPU и RAM еще и когда алерт снимется: строка "CPU 52%" рядом со "сломано" выглядела
    ложной, хотя нода часами сидела выше порога и просела на минуту."""
    label, unit, attr = _METRIC_ROW[kind]
    if cpu_without_iowait:
        label = "CPU без ожидания I/O"
    cur = round(value)
    text = f"{label} {cur}{unit}"
    avg = state.get(f"{kind}_avg")
    if isinstance(avg, dict) and isinstance(avg.get("v"), (int, float)) and abs(avg["v"] - value) >= _METRIC_ROW_DIFF:
        text = f"{label} {round(avg['v'])}{unit} за {int(avg.get('min') or _METRIC_AVG_S // 60)} мин, сейчас {cur}{unit}"
    thr = getattr(s, attr, 0) or 0
    if kind not in ("cpu", "mem") or not thr or value >= thr:
        return text
    line = round(thr - _HYST)
    ss = getattr(s, "alert_sustain_seconds", None)
    hold = _SUSTAIN_DEFAULT if ss is None else max(int(ss), 0)
    cool = _parse_iso(str(state.get(f"{kind}_cool") or "")) if value < line else None
    # после выдержки - еще общая выдержка отбоя цикла алертов (_SETTLE_S)
    left = hold + _SETTLE_S - ((now - cool).total_seconds() if cool else 0)
    mins = max(1, -(-int(left) // 60))
    return text + f" - снимется, если продержится ниже {line}{unit} {'еще ' if cool else ''}{mins} мин"


def server_problems(s: Server, now: datetime, pod_names: dict[str, str] | None = None,
                    web_err: tuple[float, float, int, dict, float] | None = None,
                    keep_fixed: bool = False) -> list[dict]:
    """См. _server_problems. Вид, который отметили "починили" и сборщик еще не закрыл (app/fixed.py),
    уже не показываем: отметку принимают, только когда беды нет, а объявленный алерт держит строку
    до отбоя. keep_fixed - показать (проверка самой отметки)"""
    out = _server_problems(s, now, pod_names, web_err)
    if keep_fixed or not getattr(s, "alert_fixed", None):
        return out
    def pending_clean(p):
        kind = p.get("kind") or ""
        if not fixed_mod.pending(s, kind):
            return False
        ent = fixed_mod.entry(s, kind) or {}
        # A verified recovery only skips the old hold. A new bad observation
        # remains visible even before the normal alert collector's next tick.
        if ent.get("verified"):
            return not fixed_mod.left(s, kind, now, web_err, pod_names)
        return True
    return [p for p in out if not pending_clean(p)]


def _server_problems(s: Server, now: datetime, pod_names: dict[str, str] | None = None,
                     web_err: tuple[float, float, int, dict, float] | None = None) -> list[dict]:
    """Что сломано на сервере коротко, для сводки "Что сломано" на главной и значков в списке
    серверов: все, о чем шлют алерты, кроме того, что главная считает сама (заполнение диска,
    Docker, поды, бэкапы клиентов и репозитории). Уровни те же, что у
    алертов: 2-3 - проблема, 1 - предупреждение. Выдержки алерта здесь нет там, где она гасит
    только повторы сообщений: главная показывает, что сейчас. Прогноз виден с того же срока, что
    и алерт (_FORECAST_WARN_H, пять суток). У молчащей ноды пусто, про нее говорит "оффлайн".

    section и srv - куда вести, если не в карточку сервера: "kuber" (sec - вкладка кластера),
    "services", "backups" (srv - окно бэкап-сервера, иначе клиента). web_err - окно ошибок 5xx
    этой ноды (web_error_window); без него про 5xx молчим."""
    if not seen_online(s, now):
        return []
    rep = s.last_report or {}
    out: list[dict] = []
    state = s.alert_state or {}

    def add(kind: str, level: int, text: str, sec: str, mute: str, since: str | None = None,
            **route) -> None:
        # since - с какого момента это видно (для "Что сломано": "2 дня"); по умолчанию -
        # когда панель впервые увидела проблему этого вида (alert_state "<вид>_from")
        out.append({"kind": kind, "level": level, "text": text, "sec": sec, "mute": mute,
                    "since": since or state.get(f"{kind}_from"), **route})

    def known_names(kind: str) -> set[str]:
        ent = (getattr(s, "known_issues", None) or {}).get(kind)
        return set((state.get(onboard_mod.INST) or {}).get(kind) or []) if isinstance(ent, dict) else set()

    for svc in windows_services.sample(s, now)[0]:
        add("windows_service", 2, f"{svc['name']}: служба не работает", "units",
            windows_services.PREFIX + svc["name"].casefold())
    hb = disk_health_block(rep)
    if hb is not None:
        # заглушенный диск (app/drive_mute.py), пока не стало хуже, - не поломка: он виден в карточке
        for lvl, _key, txt in drive_mute.split(s.alert_mutes, state.get(drive_mute.STATE), hb,
                                               disk_health_problems(hb, short=True), now).kept:
            if txt:
                add("disk_health", lvl, txt, "diskhealth", "disk_health")
        n = _int((hb.get("io") or {}).get("count"))
        if n >= _DISK_IO_MIN and fixed_mod.io_counts(s, now)[0]:
            add("disk_health", 2, f"ошибки ввода-вывода: {n} за 10 минут", "diskhealth", "disk_health")
    ro = fs_readonly.look(rep, state, item_mutes(s, now, fs_readonly.MUTE_PREFIX), now)
    for r in ro["rows"] if ro else ():
        add("fs_readonly", fs_readonly.LEVEL, r["text"], "diskfill", fs_readonly.MUTE_PREFIX + r["key"])
    ub = units_block(rep)
    if ub is not None:
        ref = float(rep.get("clock_unix") or 0) or now.timestamp()
        muted = units_muted(s, now)
        oom_b = oom_mod.block(rep, now.timestamp())
        oom_eps = oom_mod.episodes(oom_mod.records(oom_b))
        # упавший сервис бэкапа - это упавший прогон, про него пункт бэкапа с причиной (как и в алерте)
        covered = backup_units(s, rep)
        # проходы kubeexpiry-setup запускаются каждые 5 минут и каждый час, и каждый запуск обновляет
        # since: с выдержкой строка мигала бы. Данные давно не читаются - строка по времени последнего чтения
        unread = {flux_notice.UNIT: (flux_notice.lost_since(rep, ref), "состояние Flux не читается"),
                  kube_expiry_mod.UNIT: (kube_expiry_mod.stale_since(rep, ref), "сроки из секретов кластера не читаются")}
        for name, (read_at, why) in unread.items():
            if read_at is not None and name not in muted:
                add("units", 1, f"{name}: {why}", "units", f"unit:{name}",
                    datetime.fromtimestamp(read_at, timezone.utc).isoformat())
        for u in ub.get("units") or []:
            if not isinstance(u, dict) or not u.get("unit") or u["unit"] in muted or benign_unit(str(u["unit"])) \
                    or u["unit"] in covered:
                continue
            if u["unit"] in unread:
                if unread[u["unit"]][0] is not None:
                    continue
                if u["unit"] == flux_notice.UNIT:
                    u = {**u, "since": flux_notice.snapshot_at(rep) or u.get("since")}
            elif ref - float(u.get("since") or 0) < _UNIT_MIN_AGE:
                continue
            if oom_mod.unit_pending(u, oom_b, ref):
                continue
            # убит OOM: про это пункт OOM, менеджер сессии пользователя не служба вовсе
            oom_lk = oom_mod.unit_link(u, oom_eps)
            if oom_lk is not None and oom_mod.quiet_unit(str(u["unit"])):
                continue
            u_since = datetime.fromtimestamp(float(u["since"]), timezone.utc).isoformat() if u.get("since") else None
            why = "убит OOM killer" if oom_lk is not None else unit_why(u)
            add("units", unit_level(u), f"{u['unit']}: {why}", "units", f"unit:{u['unit']}", u_since)
    oom_p = oom_mod.problem(s, now, pod_names)
    if oom_p is not None:
        add("oom", oom_p[0], oom_p[1], "oom", oom_p[2], host=oom_mod.problem_on_host(s, now, pod_names))
    # Юниты в цикле перезапусков: приросты счетчика ведет цикл алертов (alert_state unit_loops)
    rs = units_restarting(rep)
    loops = state.get("unit_loops") if isinstance(state.get("unit_loops"), dict) else {}
    for u in rs or []:
        name = str(u["unit"])
        hits = unit_loop_hits(loops.get(name), now, fixed_mod.after(s, "unit_loop"))
        if len(hits) < _UNIT_LOOP_MIN or name in units_muted(s, now):
            continue
        count, why = unit_loop_text(u, hits)
        add("unit_loop", 2, f"{name} перезапускается в цикле: {count} за {_UNIT_LOOP_WINDOW // 60} минут{why}",
            "unitloop", f"unit:{name}", str(hits[0][0]), unit=name,
            log=[str(x)[:200] for x in (u.get("log") or [])[-5:]],
            **({"fresh": True} if (old := known_names("unit_loop")) and name not in old else {}))
    for g in spin_groups(rep):
        # крутится почти всю жизнь (так он и попал в группу), поэтому начало - возраст процесса
        age = int(g.get("spin_age") or 0)
        add("cpu_spin", 1, spin_text([g], pod_names, with_age=False), "cpueat", "cpu_spin",
            (now - timedelta(seconds=age)).isoformat() if age > 0 else None)
    for i in dfc.fresh_items(s.disk_forecast, now) or []:
        eta = float(i["eta_h"])
        if eta > _FORECAST_WARN_H:
            continue
        what = (f"inode на {i['mount']} кончатся" if i.get("kind") == "inode"
                else f"{i['mount']} заполнится")
        add("disk_forecast", 2 if eta <= _FORECAST_CRIT_H else 1,
            f"{what} {dfc.eta_text(eta)}", "diskfill", "disk_forecast")
    # Место и inode - с выдержкой алерта (app/fill_alert.py): двухминутный скачок на распаковке
    # образа, о котором алерта не будет, зажигал строку на главной. Объявленный держится до отбоя.
    # Выдержку судим по "<вид>_since", а не по уровню алерта: тот у заглушенного не растет, а
    # заглушенное тоже должно быть видно (в "Заглушено")

    def fill_lvl(key: str, value: float, *, hold: bool = True) -> int:
        raw = _fill_raw(s, value)
        told = int(state.get(key, 0) or 0) if hold else 0
        if told:
            return max(told, raw)
        return raw if raw >= fill_alert.CRIT or (raw and _held_long(s, state, key, now, fill_alert.HOLD_S)) else 0

    dpct, mount, _ = _disk_fill_sample(s, now)
    announced_mounts = state.get("disk_who") or []
    backup_host = _bsrv_role(rep, s) or bsrv_mirror.is_mirror(s)
    hold_disk = not backup_host or not announced_mounts or mount in announced_mounts
    lvl = fill_lvl("disk", dpct, hold=hold_disk)
    if lvl and (dpct or mount):
        add("disk", lvl, f"Диск {round(dpct)}%" + (" 🚨" if lvl >= 3 else ""), "diskfill",
            "disk" if lvl >= 3 else f"disk@{lvl}")
    if ino := _inode_samples(rep):
        ipct, imount = max(ino, key=lambda x: x[0])
        lvl = fill_lvl("inode", ipct)
        if lvl:
            add("inode", lvl, f"inode {imount} {round(ipct)}%", "diskfill",
                f"inode@{lvl}" if lvl < 3 else "inode")
    # CPU, RAM, температуры, conntrack и троттлинг - по уровню алерта (его выдержка, гистерезис и
    # отбой после затишья), а не по последнему отчету: минутный всплеск, о котором алерта не будет,
    # зажигал строку на главной, и через минуту она пропадала. В тексте - что держит алерт (_metric_row).
    alerted = {k for k in ("cpu", "mem", "temp", "conntrack", "disktemp", "throttle", "cpu_cap")
               if int(state.get(k, 0) or 0) >= 1}
    early = alert_since(s) if alerted else {}

    def metric(kind: str, level: int, text: str) -> None:
        # уровень - тот, с которым ушел алерт (в Telegram CPU был желтым, а на главной красным)
        if kind in alerted:
            add(kind, int(state.get(kind, 0) or 0) or level, text, kind, kind, early.get(kind))

    cpu = rep.get("cpu_percent")
    if getattr(s, "cpu_alert_percent", 0) and cpu is not None:
        value = _alert_cpu(cpu, rep.get("cpu_iowait"), backup_host)
        metric("cpu", 2, _metric_row(s, state, now, "cpu", value, cpu_without_iowait=backup_host))
    if getattr(s, "mem_alert_percent", 0) and rep.get("mem_total"):
        metric("mem", 2, _metric_row(s, state, now, "mem", (rep.get("mem_used") or 0) / rep["mem_total"] * 100))
    temp = rep.get("cpu_temp")
    if getattr(s, "temp_alert_c", 0) and temp is not None:
        metric("temp", 2, _metric_row(s, state, now, "temp", temp))
    ctmax = rep.get("conntrack_max") or 0
    if getattr(s, "conntrack_alert_percent", 0) and ctmax > 0:
        metric("conntrack", 2, _metric_row(s, state, now, "conntrack", (rep.get("conntrack_count") or 0) / ctmax * 100))
    dtemps = [d["temp"] for d in rep.get("disk_devs") or [] if isinstance(d, dict) and d.get("temp") is not None]
    was_hot = state.get("disktemp_hot")
    late = [str(d.get("dev")) for d in rep.get("disk_devs") or [] if isinstance(d, dict) and d.get("temp_late") is True
            and (was_hot is None or str(d.get("dev")) in was_hot)]
    if getattr(s, "disk_temp_alert_c", 0) and late and max(dtemps, default=0) < s.disk_temp_alert_c:
        metric("disktemp", 2, f"датчик температуры не отвечает: {', '.join(late)}")
    elif getattr(s, "disk_temp_alert_c", 0) and dtemps:
        metric("disktemp", 2, _metric_row(s, state, now, "disktemp", max(dtemps)))
    if rep.get("cpu_throttle") is not None:
        metric("throttle", 1, "троттлинг CPU от перегрева")
    # частота CPU занижена: сейчас и пик ноды, которым мерили
    cap_f, cap_peak = rep.get("cpu_freq"), state.get("cpu_cap_peak")
    if isinstance(cap_f, (int, float)) and cap_f > 0:
        cap_max = cap_peak.get("mhz") if isinstance(cap_peak, dict) else None
        if "cpu_cap" in alerted:
            # раздел - карточка частоты, как у ссылки из алерта (_SRV_SECTION); частота уже поднялась
            # и ждет отбоя - так и сказать, а не выдавать исправную частоту за беду
            text = (f"частота CPU снова {round(cap_f)} МГц, отбой после выдержки" if state.get("cpu_cap_cool")
                    else f"частота CPU {round(cap_f)}" + (f" из {cap_max} МГц" if cap_max else " МГц"))
            add("cpu_cap", int(state.get("cpu_cap", 0) or 0) or 2, text, "freq", "cpu_cap", early.get("cpu_cap"))
    # Часы: пороги алерта (5 с, 30 с, 5 минут) без его выдержки. Сдвиг уже очищен от дороги
    # отчета (clock_skew_window), а сами часы за минуту не уходят и не возвращаются.
    skew = rep.get("clock_skew_sec")
    if isinstance(skew, (int, float)):
        a = abs(int(skew))
        lvl = 3 if a >= 300 else 2 if a >= 30 else 1 if a >= 5 else 0
        if lvl:
            disp = f"{a} с" if a < 120 else f"{a // 60} мин"
            add("clock", lvl, f"часы разошлись с панелью на {disp}", "clock",
                "clock" if lvl >= 3 else f"clock@{lvl}", state.get("clock_since"))
    # DNS: поломка видна сразу предупреждением, проблемой - после выдержки алерта (начало ведет
    # цикл алертов, dns_since). Резолвер, который лежит дольше выдержки, пока соседние отвечают, -
    # предупреждение: имена резолвятся, но запасного нет.
    why = dns_problem(rep)
    if why:
        d_since = _parse_iso(state.get("dns_since") or "")
        held = d_since is not None and (now - d_since).total_seconds() >= _DNS_HOLD
        add("dns", 2 if held else 1, f"DNS: {why}", "", "dns" if held else "dns@1", state.get("dns_since"))
    else:
        dead = dns_dead_resolvers(rep, state.get("dns_res"), now)
        if len(dead) == 1:
            add("dns", 1, f"DNS: резолвер {dead[0][0]['addr']} {_dns_res_text(dead[0][0])}", "", "dns@1",
                dead[0][1], sub="resolver")
        elif dead:
            add("dns", 1, "DNS: резолверы " + ", ".join(f"{x['addr']} {_dns_answer(x)}" for x, _ in dead),
                "", "dns@1", min(since for _, since in dead), sub="resolver")
    # Коннекты СУБД: по уровню алерта, как CPU и RAM - всплеск коннектов на один отчет у пулеров
    # обычное дело, строка мигала; значение текущее, начало - с начала превышения
    conn_thr = getattr(s, "db_conn_alert_percent", 0) or 0
    worst = db_conn_worst(rep) if conn_thr and int(state.get("db_conn", 0) or 0) >= 1 else None
    if worst is not None:
        pct, db = worst
        add("db_conn", 2, f"{db.get('container') or db.get('engine') or 'СУБД'}: занято "
            f"{db.get('conn_used') or 0} из {db.get('conn_max') or 0} подключений ({round(pct)}%)",
            "db", "db_conn", state.get("db_conn_since"), section="services")
    # Ошибки 5xx: окно алерта (15 минут), без часа после него, который держит алерт одной историей
    w5 = web_5xx_now(s, web_err, now)
    if w5 is not None and w5[0] and w5[2]:
        # почему - по последней минуте, если helper 0.26 ее назвал
        cause = web_upstream.main_cause(web_upstream.block_where(
            rep.get("extras"), web_muted_keys(s, now), lambda x: web_label_key(web_log_label(x))))
        why = web_upstream.item_text(cause) if cause else ""
        add("web_5xx", 2, f"ошибки 5xx: {w5[1] / w5[2] * 100:.1f}% запросов за 15 минут"
            + (f" - в последнем замере: {why}" if why else ""), "web", "web_5xx")
    # Очереди выше своего порога (RabbitMQ и Redis), как у алерта queue; заглушенные не в счет
    hot = []
    qmuted = queue_watch.muted_keys(s, now)
    for b in queue_watch.brokers(rep):
        for q in b["queues"]:
            if not isinstance(q, dict):
                continue
            key = queue_key(b["source"], q)
            thr = queue_threshold(s, key)
            # как у алерта: выше порога дольше выдержки или уже объявлена
            q_from = _parse_iso(str((state.get("queues_since") or {}).get(key) or ""))
            q_held = bool((state.get("queues") or {}).get(key)) or (
                q_from is not None and (now - q_from).total_seconds() >= _QUEUE_HOLD_S)
            if thr > 0 and queue_depth(q) >= thr and key not in qmuted and q_held:
                hot.append((key, f"{q.get('name') or '?'} ({queue_depth(q)})"))
    # fresh - сломалось после отметки "известная проблема" (лежало при подключении): она его не прячет
    old = known_names("queue")
    for part, fresh in (([t for k, t in hot if k not in old], bool(old)), ([t for k, t in hot if k in old], False)):
        if part:
            add("queue", 2, "переполнены очереди: " + ", ".join(part[:3])
                + (f" и еще {len(part) - 3}" if len(part) > 3 else ""), "queues", "queue", section="services",
                **({"fresh": True} if fresh else {}))
    # Очередь растет и не разбирается (ход - в alert_state qwatch, ведет цикл алертов)
    for x in queue_watch.problems(s, now):
        add("queue_stuck", x["level"], x["text"], "queues", queue_watch.MUTE_PREFIX + x["key"], x["since"],
            section="services")
    # Всплеск упавших задач (helper queues-setup 0.4): за час в разы больше обычного
    for x in queue_watch.failed_problems(s, now):
        add("queue_failed", x["level"], x["text"], "queues", queue_watch.FAIL_PREFIX + x["key"], section="services")
    # Воркеры под supervisor и pm2 (helper workers-setup): не запускается, падает и поднимается
    for x in workers_mod.problems(s, now):
        add("workers", x["level"], x["text"], "workers", workers_mod.MUTE_PREFIX + x["key"], x["since"],
            section="services")
    # Кроны (helper cron-setup): копии наслаиваются или одна висит в разы дольше обычного
    for x in cron_watch.problems(s, now):
        add("cron_stuck", x["level"], x["text"], "cron", cron_watch.MUTE_PREFIX + x["key"], x["since"],
            section="services")
    # Всплеск ошибок в логах контейнеров и подов (helper logerr-setup): за час в разы больше обычного
    for x in log_errors.problems(s, now):
        add("log_errors", x["level"], x["text"], "logs", log_errors.MUTE_PREFIX + x["key"], section="services")
    # PHP-FPM (helper fpm-setup): пул подолгу упирается в pm.max_children или рвет запросы по таймауту
    for x in fpm_pools.problems(s, now):
        add("fpm", x["level"], x["text"], "fpm", fpm_pools.MUTE_PREFIX + x["key"], section="services")
    # Клиенты VPN (helper vpnflow-setup и список клиентов vpn-setup): похоже на торрент, качает очень много
    for x in vpn_flow.torrent_problems(s, now):
        add("vpn_torrent", x["level"], x["text"], "vpnflow", vpn_flow.MUTE_T + x["key"])
    for x in vpn_flow.heavy_problems(s, now):
        add("vpn_heavy", x["level"], x["text"], "vpnflow", vpn_flow.MUTE_H + x["key"])
    # Автобан сканеров (helper autoban-setup): бан своего адреса, не может банить, бан не действует, лавина
    for x in autoban_mod.problems(s, now):
        add("autoban", x["level"], x["text"], "web", autoban_mod.MUTE_PREFIX + x["key"])
    # GitLab (helper gitlab-setup): отстал от патча или остановки, автообновление встало, упали миграции
    for x in gitlab_mod.problems(s, now):
        add("gitlab", x["level"], x["text"], "gitlab", gitlab_mod.MUTE_PREFIX + x["key"], section="services")
    # Сроки кластера: ближайший в пределах дальнего порога. За последний порог и истекший - проблема
    wd = kube_warn_days(s) if getattr(s, "kube_expiry_warn_days", None) else []
    soon = kube_expiry_soon(rep, wd, now, s) if wd else None
    if soon is not None:
        c = kube_expiry_ctx(*soon)
        add("kube_expiry", 3 if soon[1] < 0 else 2 if soon[1] <= wd[-1] else 1,
            f"{c['what']} {c['where']}: {c['value']}{c['more']}", "expiry", "kube_expiry", section="kuber")
    # Flux: после выдержки алерта (<вид>_from) - пока идет выкат, зависимые сборки минутами
    # отвечают DependencyNotReady, и строка мигала бы на каждый деплой
    fx = flux_state(rep) if rep.get("flux") is not None else None
    if fx is not None and state.get(f"{fx[0]}_from"):
        kind, c = fx
        what = "доставка встала" if kind == "flux_down" else "недоступен репозиторий чартов"
        add(kind, 2 if kind == "flux_down" else 1, f"Flux: {what}, {c['what']} {c['where']} - {c['reason']}{c['more']}",
            "flux", kind, state.get(f"{kind}_since"), section="kuber")
    # Дампы СУБД: сломанный - после выдержки алерта (на стыке прогонов бывает тик без свежего
    # дампа), пропущенный из-за места - сразу
    broken, _why, skipped, free = dump_issues(rep, now)
    if broken and state.get("backup_dump_from"):
        add("backup_dump", 2, "дамп СУБД не обновляется: " + ", ".join(broken), "coverage", "backup_dump",
            state.get("backup_dump_since"), section="backups", srv=False)
    if skipped:
        add("backup_dump_space", 2, f"дамп пропущен, мало места (свободно {free}%): " + ", ".join(skipped),
            "coverage", "backup_dump_space", section="backups", srv=False)
    if (rep.get("kube") or {}).get("access"):
        cron = _cron_dump_problems(rep, now, state)
        if cron:
            add("backup_cron", 2, "дамп-CronJob не отрабатывает: " + "; ".join(cron[:3])
                + (f" и еще {len(cron) - 3}" if len(cron) > 3 else ""), "coverage", "backup_cron",
                section="backups", srv=False)
        cm = item_mutes(s, now, "kube_cron:")
        kc = sorted(f"{n} ({why})" for n, why in cron_job_issues(rep, now, False, state).items() if n not in cm)
        if kc:
            add("kube_cron", 1, ("CronJob не отрабатывает: " if len(kc) == 1 else "CronJob не отрабатывают: ")
                + "; ".join(kc[:3]) + (f" и еще {len(kc) - 3}" if len(kc) > 3 else ""), "cron", "kube_cron",
                section="kuber")
        kn = kube_node_problems(rep)
        if kn and _held_long(s, state, "kube_node", now):
            add("kube_node", 2, "; ".join(kn[:3]) + (f" и еще {len(kn) - 3}" if len(kn) > 3 else ""),
                "nodes", "kube_node", state.get("kube_node_since"), section="kuber")
        # Поды, которые должны работать и не работают: то же правило и та же выдержка, что у алерта
        # kube_pod (главная считала их своими правилами: Pending и NotReady уходили в Telegram, а
        # на главной было пусто). С именами: "проблемных подов 1" не говорил, какой
        pm = item_mutes(s, now, "kube_pod:")
        ph = srv_restarts.rollout_hold(s, now)
        bp = [p for p in kube_bad_pods(rep) if pod_item(p) not in pm and pod_ref(p) not in ph]
        if bp and _held_long(s, state, "kube_pod", now):
            add("kube_pod", 2, ("под не работает: " if len(bp) == 1 else "поды не работают: ") + bad_pods_text(bp, 3),
                "pods", "kube_pod", state.get("kube_pod_since"), section="kuber")
        jm = item_mutes(s, now, "kube_job:")
        # отметили "починили" (app/fixed.py): упавшие до отметки больше не беда
        j_after = fixed_mod.after_ts(s, "kube_job")
        fj = [j for j in kube_failed_jobs(rep, now, 24) if job_item(j) not in jm and (not j_after or _int(j.get("ts")) > j_after)]
        if fj:
            add("kube_job", 1, ("упал Job: " if len(fj) == 1 else "упали Job: ") + failed_jobs_text(fj),
                "cron", "kube_job", section="kuber")
    # Бэкап-сервер: не прошла проверка целостности репозитория
    bsrv = rep.get("backup_server") or {}
    if bsrv.get("present"):
        bad = failed_checks(bsrv, bsrv_extra(rep), set(getattr(s, "backup_repo_mutes", None) or []), now,
                            getattr(s, "backup_repo_archive", None))
        if bad:
            add("backup_check", 2, "не прошла проверка целостности: " + ", ".join(bad[:3])
                + (f" и еще {len(bad) - 3}" if len(bad) > 3 else ""), _BSRV_SEC["backup_check"], "backup_check",
                section="backups", srv=True)
    # Резервный сервер бэкапов: копия отстала, заморожена или в ней испортились файлы
    mirror_problems = bsrv_mirror.problems(s, now)
    if mirror_problems:
        lvl = max(x[0] for x in mirror_problems.values())
        txt = [t for _l, t in sorted(mirror_problems.values(), key=lambda x: -x[0])]
        add("backup_mirror", lvl, "; ".join(txt[:2]) + (f" и еще {len(txt) - 2}" if len(txt) > 2 else ""),
            _BSRV_SEC["backup_mirror"], "backup_mirror", section="backups", srv=True)
    # Сервер задыхается: как и у алерта, только то, что держится дольше выдержки
    pr = pressure_problems(rep, state.get("pressure_res") == "thrash", disk_io=not backup_host)
    pr_hold = pressure_hold_s(rep, pr, s)
    if pr and _held_long(s, state, "pressure", now, pr_hold):
        add("pressure", pr[0][0], "; ".join(t for _l, _r, t in pr[:3])
            + (f" ({bsrv_io_note(pr_hold, rep)})" if pr_hold and pr[0][1] != "thrash" else "") + _routine_tail(state, "pressure", now),
            "pressure", "pressure", state.get("pressure_since"), res=pr[0][1])
    nets = net_problems(rep)
    if nets and _held_long(s, state, "net_health", now):
        add("net_health", nets[0][0], "; ".join(t for _l, _r, t in nets[:3]),
            "neterr" if nets[0][1] == "iface" else "nethealth", "net_health", state.get("net_health_since"))
    lk = netlinks.problems(getattr(s, "links_state", None))
    if lk and _held_long(s, state, "link", now):
        add("link", lk[0][0], "; ".join(t for _l, _i, t in lk[:3]), "links", "link", state.get("link_since"))
    # GRE до панели лежит у живого сервера: как и у алерта, когда держится дольше выдержки
    gd = gre_mod.down(s, now)
    if gd and _held_long(s, state, gre_mod.DOWN_KIND, now, gre_mod.DOWN_HOLD):
        add("gre_down", gd["level"], gd["text"], "gre", "gre_down", state.get("gre_down_since"))
    if blind := uncollected.problem(rep):
        add("agent_blind", 1, blind, "", "agent_blind")
    for text, at in uncollected.stopped(s, now.timestamp()):
        add("agent_blind", 1, text, "", "agent_blind", at, untold=True)
    tl, tt = traffic_mod.problem(getattr(s, "traffic_sum", None), now)
    if tl and _held_long(s, state, "traffic", now):
        add("traffic", tl, tt, "traffic", "traffic", state.get("traffic_since"))
    # Проверка восстановления бэкапа (helper backup-setup 0.34): ведет в "Бэкапы" клиента
    bv = backup_verify.problems(rep, now)
    if bv:
        add("backup_restore", bv[0][0], "; ".join(t for _l, t in bv[:2]), "restore", "backup_restore",
            section="backups", srv=False)
    # Пропал порт, который слушался неделями
    for x in listen_watch.problems(s, now):
        add("listen_gone", 1, x["text"], "exposure", listen_watch.MUTE_PREFIX + x["port"],
            since=x["miss"], listen_port=int(x["port"]))
    # Диск тормозит: как и у алерта, только то, что держится дольше выдержки
    if backup_host:
        sample, complete = backup_transfer.observe(s, now, state.get(backup_transfer.STATE))
        level, detail, since = backup_transfer.problem(sample) if complete else (0, "", None)
        if level:
            add("backup_transfer", level, detail, "diskio", "backup_transfer", since)
    else:
        dl, dtext = disk_slow(rep)
        if dl and _held_long(s, state, "disk_slow", now):
            add("disk_slow", dl, dtext + _routine_tail(state, "disk_slow", now), "disklat", "disk_slow",
                state.get("disk_slow_since"))
    # GPU (helper gpu-setup): драйвер, пропавшая карта, Xid и сбойная память - сразу, перегрев -
    # как у алерта, когда держится дольше выдержки
    for lv, txt, _k, g_since in gpu_mod.problems(rep, now):
        add("gpu", lv, txt, "gpu", "gpu", g_since)
    for lv, txt, _k, _s in gpu_mod.gone(rep) if state.get("gpu") or _held_long(s, state, "gpu", now) else ():
        add("gpu", lv, txt, "gpu", "gpu", state.get("gpu_since"))
    hl, htext = gpu_mod.heat(rep, now)
    if hl and _held_long(s, state, "gpu_heat", now):
        add("gpu_heat", hl, htext, "gpu", "gpu_heat", state.get("gpu_heat_since"))
    # LLM-сервисы (агент 2.36): ведут в "Сервисы" ноды; как и алерт - то, что держится дольше выдержки
    if gpu_mod.llm_list(rep) and _held_long(s, state, "llm", now):
        for lv, txt, _k in gpu_mod.llm_problems(rep, state.get("llm_base"), state.get("llm_lat"), now):
            add("llm", lv, txt, "llm", "llm", state.get("llm_since"), section="services")
    if getattr(s, "qdrant_monitor_enabled", False) and _held_long(s, state, "qdrant", now):
        for lv, text, _key in qdrant_watch.observe(rep)[0]:
            add("qdrant", lv, text, "db", "qdrant", state.get("qdrant_since"), section="services")
    # Сертификат nginx истекает: ведет в "Сервисы" ноды
    for lv, txt, _key in web_certs.problems(rep, now):
        add("web_cert", lv, txt, "certs", "web_cert", section="services")
    # Конфиг веб-сервера не проходит проверку: ведет в "Сервисы" ноды
    for lv, txt, _key in web_config.problems(rep, now):
        add("web_config", lv, txt, "web", "web_config", section="services")
    # Улики взлома в веб-корне без своего монитора (app/webfiles.py): ведет в "Сервисы" ноды,
    # раздел "Файлы сайтов"
    for lv, txt, _key in webfiles_mod.problems(getattr(s, "webfiles", None)):
        add("webfiles", lv, txt, "files", "webfiles", section="services")
    # Здоровье баз: ведет в "Сервисы" ноды, где инвентарь СУБД
    for lv, txt, _key in db_health_problems(s, rep, now):
        add("db_health", lv, txt, "db", "db_health", section="services")
    # SSH: root по паролю на открытом порту, перебор паролей без fail2ban
    for lv, txt in ssh_audit.problems(s, now):
        add("ssh_risk", lv, txt, "ssh", "ssh_risk")
    # Второй root, пустой пароль (helper changes-setup): ведет в "Доступы" карточки
    for lv, txt in access_audit.problems(s):
        add("access_risk", lv, txt, "access", "access_risk")
    # Утечка памяти: контейнер ведет в "Докер", под - в "Кубер", процесс - в "Память" карточки
    for x in mem_trend.problems(s, now):
        if not x["level"]:
            continue  # растет, но памяти сервера хватит надолго: видно в карточке, не беда
        mute = mem_trend.MUTE_PREFIX + x["key"]
        if x["kind"] == "docker":
            add("mem_leak", x["level"], x["text"], "containers", mute, section="docker")
        elif x["kind"] == "pod":
            add("mem_leak", x["level"], x["text"], "pods", mute, section="kuber")
        else:
            add("mem_leak", x["level"], x["text"], "memleak", mute)
    # Уперся в лимит памяти и тормозит: ведет в раздел "Память" карточки, там кнопка "так задумано"
    for x in mem_limit.problems(s, now):
        add("mem_limit", x["level"], x["text"], "memlimit", mem_limit.MUTE_PREFIX + x["key"], x["since"])
    # Часто перезапускается (медленный цикл): контейнер ведет в "Докер", под - в "Кубер"
    for x in srv_restarts.problems(s, now):
        # ежедневный эпизод в одно и то же время (распорядок, алерта нет) - с пометкой "обычно в ..."
        if x["kind"] == "docker":
            add("docker_restarts", 1, x["text"] + _routine_tail(state, "docker_restarts", now), "containers",
                srv_restarts.MUTE_PREFIX + x["key"], section="docker")
        else:
            add("kube_restarts", 1, x["text"] + _routine_tail(state, "kube_restarts", now), "restarts",
                srv_restarts.MUTE_PREFIX + x["key"], section="kuber")
    # Изменился доступ: держится сутки, пока не отметили "это мы"
    acc = srv_changes.unacked_alerts(s, now)
    if acc:
        add("access_change", 2, "изменился доступ: " + srv_changes.events_text(acc, 3), "changes", "access_change",
            acc[-1].get("ts"))
    # Что открыто в интернет: внешняя проверка портов (open_ports, раз в 6 часов)
    ex = open_ports.exposed(s, now)
    if ex:
        add("exposed", open_ports.exposed_level(ex), open_ports.exposure_text(ex, 3), "exposure", "exposed")
    # новый порт в интернет - красное: открытый только белому списку с адресом проверки сюда уже
    # не попадает (open_ports.only_allowlist), остальное открыто всем
    fresh = open_ports.new_ports(s, now)
    if fresh:
        add("port_new", 2, "в интернет открылся новый порт: " + open_ports.new_text(fresh), "exposure", "port_new",
            open_ports.new_since(s))
    if stuck := open_ports.acme_stuck(s, now):
        add("port_new", 2, open_ports.acme_text(stuck), "exposure", "port_new", untold=True)
    # веб-сервер верит CF-Connecting-IP или X-Forwarded-For от всех, а 80/443 открыты в обход
    # Cloudflare: белые списки обходятся поддельным заголовком (app/cf_realip.py)
    for lv, txt, _key in cf_realip.problems(s, now):
        add("cf_realip", lv, txt, "exposure", "cf_realip")
    # Объявленная проблема - с уровнем алерта в Telegram (srv_short.level): один источник. Раньше
    # web_config, перебор SSH, Job и пропавший порт на главной были желтыми, а в Telegram красными.
    # Еще не объявленное (идет выдержка, справка за сутки) остается желтым: красное на главной без
    # алерта - шум
    for p in out:
        kind = p["kind"]
        announced = state.get(kind)
        if kind == "backup_mirror" and isinstance(announced, dict):
            # У второй копии хранится список объявленных репозиториев. Запись о другой
            # копии могла остаться до следующего тика и не относится к текущей проблеме.
            keys = announced.get("keys")
            announced = isinstance(keys, list) and any(isinstance(k, str) and k in mirror_problems for k in keys)
        if _int(announced):
            p["level"] = srv_short.level(kind, p["level"])
    out.sort(key=lambda p: -p["level"])
    return out


def disk_health_text(probs: list[tuple[int, str, str]], limit: int = 5) -> str:
    """Первая беда - в строке алерта, остальные - строками ниже: "RAID md42, md43 (raid1):
    работает 1 из 2 дисков\n↳ диск nvme1n1 (...) не определяется"."""
    lines = [txt for _lvl, _key, txt in probs if txt]
    if len(lines) > limit:
        lines = lines[:limit] + [f"и еще {len(lines) - limit}"]
    return "\n↳ ".join(lines)


# Упавшие юниты systemd (helper units-setup, раз в минуту). Старше 10 минут - helper
# встал, судить не по чему.
_UNITS_MAX_AGE = 10 * 60
# Юнит, упавший только что, могут как раз чинить руками: ждем пару минут
_UNIT_MIN_AGE = 120
_UNIT_MUTE_PREFIX = "unit:"
# Почему упал: Result из systemd словами
_UNIT_RESULT = {
    "timeout": "не уложился во время", "core-dump": "упал с дампом памяти",
    "start-limit-hit": "слишком часто перезапускался", "resources": "не хватило ресурсов",
    "oom-kill": "убит из-за нехватки памяти", "watchdog": "перестал отвечать watchdog",
    "exit-code": "", "signal": "", "protocol": "нарушил протокол запуска",
}
_SIGNALS = {6: "ABRT", 9: "KILL", 11: "SEGV", 15: "TERM"}

# Свои helper'ы панели: снимки для отчета по таймеру и обработчики кнопок (*-req). Упавший
# helper - ошибка Kervax, а не сервера: в "Что сломано" он виден, алерта нет. changes-setup 0.5,
# который не укладывался во время на нодах с большим журналом, прислал алерт с каждой такой
# ноды, и каждые 10 минут снова. kervax-agent, kervax-dumps (дампы баз для бэкапа) и kervax-relay
# (ретранслятор, через него ходят агенты других серверов) не тут: их падение - повод для алерта.
# kervax-mirror-pull (перекачка копий на резервном) тут: отставшую копию ловит алерт backup_mirror.
_OWN_HELPER_UNIT = re.compile(
    r"kervax-(autoban|changes|cron|db-stats|disk-health|disk-usage|docker-origin|fpm|gitlab|gpu|kube-expiry|kube-flux|logerr|gre|gre-sync|mirror-pull|queues|recheck|relay-sync|sockfix|units|vpn|vpnflow|web-rate|web-sites|webfiles|workers"
    r"|[a-z]+-req)\.service")

# Задание по таймеру, которое падает на каждом запуске, между падениями несколько минут
# работает и в failed не числится: уходили "упавших юнитов больше нет" и через пару минут
# снова "упал". Юнит, про который уже сказали, считается упавшим еще 20 минут после того,
# как пропал из упавших.
_UNIT_RECOVER_HOLD = 1200


def own_helper_unit(name: str) -> bool:
    return bool(_OWN_HELPER_UNIT.fullmatch(name))


# Служебные таймеры дистрибутива, упавший прогон которых ни на что не влияет и никто на него не
# реагирует: метаданные прошивок fwupd (на виртуалке и за закрытым CDN падает всегда), новости для
# motd, кэш ESM, ежедневная пересборка индекса man (man-db падает на битой странице или нехватке
# места в /var/cache и сам повторит на следующий день). fwupd-refresh приходил алертом "упал юнит" с ноды, откуда не открывается
# cdn.fwupd.org. Не алертят и в "Что сломано" не попадают; в разделе юнитов видны как есть.
_BENIGN_UNITS = frozenset({
    "fwupd-refresh.service", "motd-news.service", "apt-news.service", "esm-cache.service",
    "update-notifier-download.service", "update-notifier-motd.service", "man-db.service",
})


def benign_unit(name: str) -> bool:
    return name in _BENIGN_UNITS


# Юниты бэкапа: про упавший прогон уже говорят алерты бэкапа ("последний бэкап завершился с
# ошибкой", свои бэкапы ноды), второй алерт по тому же прогону не нужен. Основной сервис - тот
# же список, по которому его ищет агент.
_BACKUP_SERVICES = ("systemd-rest.service", "restic-backup.service", "restic.service")


def backup_units(s: Server, rep: dict) -> set[str]:
    out = set(_BACKUP_SERVICES) if (rep.get("backup") or {}).get("configured") else set()
    for j in custom_backups.jobs_of(s):
        u = str(j.get("unit") or "")
        if u:
            out.add(u)
    return out


# Медленные счетчики за сутки: новый объект в той же беде в течение часа после сообщения -
# та же история, отдельного сообщения нет (см. цикл алертов). CronJob при общем сбое (упал
# registry, общая база) падают каждый в свою минуту: без окна - сообщение на каждый
_SIG_STORY = frozenset({"docker_restarts", "kube_restarts", "db_health", "kube_cron", "kube_pod", "kube_node",
                        "backup_cron"})
_SIG_STORY_S = 3600
# Виды, у которых перечень (sig/told) появился, когда алерты уже бывали открыты: первый тик после
# обновления считает объявленным то, что видно сейчас
# Члены, которые при открытом алерте становятся новостью только после выдержки вида (по каждому
# отдельно, первое появление - <вид>_seen) и не теряются в окне _SIG_STORY
_MEMBER_HOLD = frozenset({"kube_pod", "kube_node"})
_MEMBER_SEEN_MAX = 100
_SIG_LATE = ("kube_cron", "kube_pod", "kube_node", "backup_cron", "cpu_spin", "docker_sock")

# Распорядок: давление, тормозящий диск или CPU каждый день в одно и то же время (плановый бэкап,
# проверка репозитория) - не новость. На сервере бэкапов "диск не успевает" приходил каждый день в
# 13:13 и отбивался к 15:00. Эпизод, который начался в то же время (плюс-минус _ROUTINE_SLACK) в
# каждый из _ROUTINE_DAYS прошлых дней и каждый раз прошел сам не дольше чем за _ROUTINE_MAX, не
# алертит, и отбоя у него нет. Держится на _ROUTINE_OVER дольше обычного конца - алерт с пометкой.
# История эпизодов - alert_state "<вид>_hist" ([начало, конец] в unix, за _ROUTINE_KEEP)
# Перезапуски подов и контейнеров - тоже: ежедневная выкладка, после которой ворклоад час крутится
# в crashloop, давала каждый день тревогу и отбой; со второго дня это строка в "Что сломано"
_ROUTINE_KINDS = frozenset({"pressure", "disk_slow", "cpu", "kube_restarts", "docker_restarts"})
# Алерты без отбоя в телеграм: событие уже прошло, делать по "снова обычно" нечего. Прирост бэкапа -
# один прогон добавил в разы больше обычного; следующий обычный прогон закрывает алерт молча
_SILENT_RECOVERY = frozenset({"backup_growth"})

# Дребезг тревога-отбой (неделя 18-24.10 на трех панелях): под ClickHouse у лимита памяти четыре
# пары за вечер, свой бэкап walg-pull пять пар, GitLab отбой и тревога в одну минуту, PHP-FPM и 5xx
# раз в два-три часа, юнит с таймаутом дважды за час. У каждого вида своя выдержка, но волна
# длиннее выдержки все равно давала пару сообщений. Общее правило для всех видов цикла:
# - отбой только после _SETTLE_S подряд без проблемы (alert_state "<вид>_calm" - с какого момента
#   чисто); вернулось раньше - это все та же тревога, сообщений нет;
# - то же самое (уровень не выше и ничего нового в перечне) в течение _AGAIN_S после отбоя - не
#   новая тревога, а продолжение прежней: молча ("<вид>_hush"), и отбой у такой волны молчаливый.
#   Цепочка таких волн тянется не дольше _AGAIN_MAX от первого отбоя, держится повтор дольше
#   _AGAIN_TELL - это уже не волна, сообщение уходит с пометкой. Что сказали в прошлый раз -
#   "<вид>_was": {ts отбоя, first - первый отбой цепочки, lvl, sig}
# Свои правила у offline (мигание связи) и у видов без отбоя
_SETTLE_S = 15 * 60
_AGAIN_S = 6 * 3600
_AGAIN_MAX = 24 * 3600
_AGAIN_TELL = 3 * 3600
# В режиме "только аварии" отбой диска приходит уже ниже критичного порога, а до нормы еще далеко:
# вернулось - последним человек видел хорошую новость, и трех часов у почти полного диска нет
_AGAIN_TELL_CRIT = 30 * 60
# раздел снова закрылся на запись через час после возврата - ФС или диск сыплются, а не та же волна
_NO_SETTLE = frozenset({"offline", fs_readonly.KIND}) | _SILENT_RECOVERY
# Своя выдержка отбоя по каждому объекту, которая держит его, пока он в <вид>_sig (units_hold,
# restarts_hold): общая поверх нее перезапускала бы ее по кругу. Повтор после отбоя - общий
_OWN_SETTLE = frozenset({"units", "docker_restarts", "kube_restarts"})


def _who(ctx: dict) -> list[str]:
    """О ком тревога - чтобы повтор с другим объектом не сошел за ту же волну: перечень (sig), у
    видов без него - "who" (задания своего бэкапа) или точка монтирования диска."""
    if "sig" in ctx:
        return sorted({str(x) for x in ctx.get("sig") or []})
    if "who" in ctx:
        return sorted({str(x) for x in ctx.get("who") or []})
    return [str(ctx["mount"])] if ctx.get("mount") else []


def _held_only(ctx: dict) -> bool:
    """Уровень держит только выдержка отбоя: в свежем отчете беды уже нет (sustain и sustain_lvl
    ведут "cool", restarts_hold и units_hold держат объявленное при пустом перечне). Такой уровень -
    не новость: "держится дольше обычного" и "вернулось и держится" о нем были бы сообщением без
    самой беды, одной припиской"""
    items = ctx.get("items")
    return bool(ctx.get("cool")) or (isinstance(items, list) and not items)


# Виды об одном на сервер (CPU, память, часы, диск по точке монтирования): пустой перечень "о ком"
# у них и есть "о том же". У остальных пустой перечень - вещи вида не названы (под, нода, дамп), и
# повтором после отбоя тревогу не считаем: новая беда того же вида до 3 ч шла бы тихой волной
_ONE_THING_KINDS = frozenset({
    "cpu", "mem", "temp", "throttle", "cpu_cap", "conntrack", "pressure", "clock", "traffic", "web_5xx",
    "gpu_heat", "disk_slow", "disktemp", "dns", "disk", "inode", "backup_stale", "backup_failed",
    "backup_missing", "backup_transfer", "db_conn", "gre_down", "backup_dump_space",
})


def _again_of(st: dict, key: str, level: int, sig, now: datetime) -> dict | None:
    """Прошлый отбой, продолжением которого будет эта тревога, или None (тревога новая)."""
    was = st.get(f"{key}_was")
    if not isinstance(was, dict) or _AGAIN_S <= 0:
        return None
    if not sig and key not in _ONE_THING_KINDS:
        return None  # о ком тревога - неизвестно: не волна, а новость
    ts, first = _parse_iso(str(was.get("ts") or "")), _parse_iso(str(was.get("first") or ""))
    if ts is None or first is None or not -60 <= (now - ts).total_seconds() <= _AGAIN_S \
            or (now - first).total_seconds() > _AGAIN_MAX:
        return None  # отбой "из будущего" - часы панели перевели назад, давно он был или нет, неизвестно
    if level > int(was.get("lvl") or 0) or not set(sig or []) <= set(was.get("sig") or []):
        return None  # хуже, чем было, или сломалось новое - это новость
    return was


def _repeat_of(st: dict, key: str, level: int, ctx: dict, mode: str, now: datetime) -> dict | None:
    """Прошлый отбой, продолжением которого будет это условие, или None.

    В режиме "только аварии" повтор - лишь та же авария: неаварийное там молчит и так (с отметкой), о новом разделе и
    о памяти после зависших процессов не говорили."""
    crit = mode == alert_mode.CRITICAL
    if ctx.get("_new_mount") or crit and alert_mode.quiet(mode, key, level, ctx):
        return None
    return _again_of(st, key, level, _who(ctx) or (["thrash"] if crit and key == "pressure" else []), now)


def _was_after(st: dict, key: str, prev: int, now: datetime, below: bool = False) -> dict:
    """"<вид>_was" для отбоя: что было сказано (уровень и перечень) и начало цепочки повторов.
    below - последний отбой, который видел человек, был "ниже критичного порога" (_AGAIN_TELL_CRIT)."""
    old = st.get(f"{key}_was") if isinstance(st.get(f"{key}_was"), dict) else {}
    first = _parse_iso(str(old.get("first") or ""))
    ts = _parse_iso(str(old.get("ts") or ""))
    if first is None or ts is None or (now - ts).total_seconds() > _AGAIN_S:
        first = now
    sig = set(st.get(f"{key}_told") or []) | set(st.get(f"{key}_sig") or []) | set(st.get(f"{key}_who") or [])
    lvl = max(int(st.get(f"{key}_told_lvl") or 0), prev, int(old.get("lvl") or 0) if first != now else 0)
    if first != now:
        sig |= set(old.get("sig") or [])
    return {"ts": now.isoformat(), "first": first.isoformat(), "lvl": lvl, "sig": sorted(sig),
            **({"below": True} if below else {})}
# Медленные признаки - только днем по поясу панели (_DAY_FROM.._DAY_TO): утечка памяти и прогноз
# заполнения диска (кроме "заполнится за сутки")
_DAYTIME_KINDS = frozenset({"mem_leak", "disk_forecast"})
_DAY_FROM, _DAY_TO = 9, 21


def _daytime(now: datetime, tz: str) -> bool:
    return _DAY_FROM <= now.astimezone(tg_buttons.zone(tz)).hour < _DAY_TO


_ROUTINE_DAYS = 2
_ROUTINE_SLACK = 45 * 60
_ROUTINE_MAX = 6 * 3600
_ROUTINE_OVER = 3600
_ROUTINE_KEEP = 8 * 86400


def _hist_pairs(hist: object) -> list[tuple[float, float | None]]:
    out = []
    for x in hist if isinstance(hist, list) else []:
        try:
            out.append((float(x[0]), None if x[1] is None else float(x[1])))
        except (TypeError, ValueError, IndexError):
            continue
    return out


def routine_start(hist: object, now_ts: float) -> list:
    """История с новым эпизодом, без старше _ROUTINE_KEEP"""
    keep = [[a, b] for a, b in _hist_pairs(hist) if a > now_ts - _ROUTINE_KEEP]
    return (keep + [[now_ts, None]])[-40:]


def routine_end(hist: object, now_ts: float) -> list:
    """История, где у последнего эпизода есть конец"""
    h = [[a, b] for a, b in _hist_pairs(hist)]
    if h and h[-1][1] is None:
        h[-1][1] = now_ts
    return h


def routine_open(hist: object, begun: datetime | None) -> list:
    """История, где последний эпизод снова идет: беда вернулась, пока уровень держала выдержка
    отбоя. begun - с какого момента без перерыва держится уровень ("<вид>_from"): эпизод, который
    кончился раньше, - прошлый, его не трогаем"""
    h = [[a, b] for a, b in _hist_pairs(hist)]
    if begun is not None and h and h[-1][1] is not None and h[-1][1] >= begun.timestamp():
        h[-1][1] = None
    return h


def routine_of(hist: object, now_ts: float) -> tuple[float, float] | None:
    """Обычные начало и конец такого эпизода сегодня (unix), если он был в это же время в каждый из
    _ROUTINE_DAYS прошлых дней и проходил сам; иначе None"""
    pairs = _hist_pairs(hist)
    spans = []
    for d in range(1, _ROUTINE_DAYS + 1):
        t = now_ts - d * 86400
        hit = [(a, b) for a, b in pairs if b is not None and abs(a - t) <= _ROUTINE_SLACK and 0 < b - a <= _ROUTINE_MAX]
        if not hit:
            return None
        a, b = min(hit, key=lambda x: abs(x[0] - t))
        spans.append((a + d * 86400, b + d * 86400))
    return min(a for a, _ in spans), max(b for _, b in spans)


def _news_first(ctx: dict, fresh: set[str]) -> dict:
    """Сообщение о новом при открытом алерте (еще один лог, второй упавший воркер): сначала новое, о
    сказанном раньше - одной строкой. Перечень шел по порядку вида, и первой строкой каждый раз стояло
    уже объявленное: пять сообщений за 40 минут начинались одинаково и выглядели повтором без отбоя, а
    новое было ниже или вовсе пряталось в "и еще N". ctx["parts"] - (ключ из sig, текст) по порядку"""
    ctx = {**ctx, "fresh": fresh}  # короткому тексту: новое - первым (app/srv_short.py)
    if ctx.get("_flux_notice"):
        items = [item for item in ctx.get("items") or [] if flux_notice.identity(item) in fresh]
        fx = flux_state({"flux": items})
        if fx:
            return {**ctx, **fx[1]}
    if ctx.get("_forecast_notice"):
        items = [item for item in ctx.get("items") or []
                 if item.get("kind", "space") + ":" + item["mount"] in set(ctx.get("_notice_sig") or fresh)]
        if items:
            return {**ctx, "items": items, "detail": dfc.forecast_text(items, _FORECAST_WARN_H)}
    parts = ctx.get("parts") or []
    new = [t for k, t in parts if k in fresh]
    old = len(parts) - len(new)
    if not new or not old:
        return ctx
    sep = ctx.get("sep") or "; "
    more = len(new) - 3 if len(new) > 3 else 0
    tail = (f"и еще {more + old}, о {old} из них уже сообщали" if more
            else f"и еще {old}, о них уже сообщали")
    return {**ctx, ctx.get("_news_field") or "detail": sep.join(new[:3]) + sep + tail}


def _sig_all_quiet(s: Server, key: str, sig: set[str], now: datetime) -> bool:
    """Все, о чем сказал алерт, теперь заглушено человеком или не алертит по замыслу (свой
    helper): уровень упал не потому, что стихло, и отбой слать нельзя."""
    if key == "windows_service":
        quiet = windows_services.muted(s, now)
        selected = windows_services.names(s)
        return all(k not in selected or k in quiet for k in sig)
    if key == "units":
        muted = units_muted(s, now)
        return all(own_helper_unit(u) or benign_unit(u) or u in muted for u in sig)
    if key in ("docker_restarts", "kube_restarts"):
        muted = srv_restarts.muted_keys(s)
        return all(podnames.muted(muted, k) for k in sig)
    if key == "queue_stuck":
        muted = set(s.alert_mutes or [])
        return all(queue_watch.MUTE_PREFIX + k in muted for k in sig)
    if key == "docker_risk":
        muted = set(s.alert_mutes or [])
        return key in muted or all(docker_risk.MUTE_PREFIX + k.rsplit(":", 1)[0] in muted for k in sig)
    if key == uncollected.KIND:
        return uncollected.not_back(s, sig)
    if key == "queue_failed":
        return all(k in queue_watch.failed_muted(s, now) for k in sig)
    if key == "workers":
        return all(k in workers_mod.muted_keys(s, now) for k in sig)
    if key == "cron_stuck":
        return all(k in cron_watch.muted_keys(s, now) for k in sig)
    if key == "log_errors":
        return all(k in log_errors.muted_keys(s, now) for k in sig)
    if key == "fpm":
        return all(k in fpm_pools.muted_keys(s, now) for k in sig)
    if key == fs_readonly.KIND:
        muted = item_mutes(s, now, fs_readonly.MUTE_PREFIX)
        return bool(sig) and all(k in muted for k in sig)
    if key in ("kube_cron", "kube_pod"):
        muted = item_mutes(s, now, key + ":")
        return all(k in muted for k in sig)
    if key == "vpn_torrent":
        return all(k in vpn_flow.muted_torrent(s, now) for k in sig)
    if key == "vpn_heavy":
        return all(k in vpn_flow.muted_heavy(s, now) for k in sig)
    if key == "gitlab":
        return all(k in gitlab_mod.muted_keys(s, now) for k in sig)
    if key == "autoban":
        done = autoban_mod.muted_keys(s)
        return all(k in done or k.split(":")[0] in done for k in sig)
    if key == "mem_leak":
        # растет как росло, но памяти теперь хватает (или правило 1.4.278: раньше алертил любой
        # рост): "память больше не растет" было бы неправдой
        muted = {m[len(mem_trend.MUTE_PREFIX):] for m in (s.alert_mutes or []) if m.startswith(mem_trend.MUTE_PREFIX)}
        growing = {x["key"] for x in mem_trend.problems(s, now)}
        return all(k in growing or podnames.muted(muted, k) for k in sig)
    if key == "mem_limit":
        return all(podnames.muted(mem_limit.decided(s), k) for k in sig)
    if key == "disk_health":
        # износ без ошибок или диск заглушили поштучно (app/drive_mute.py)
        wear, drives = _disk_wear_keys(s, sig), drive_mute.serials(s.alert_mutes)
        return bool(sig) and all(k in wear or k.split(":", 1)[-1] in drives for k in sig)
    return False


def _disk_wear_keys(s: Server, sig: set[str]) -> set[str]:
    """Ключи алерта о дисках, которые были только про износ: раньше износ от 90% и прогноз до
    90% (wear:, wearsoon:) шли в алерт, SMART FAILED SATA SSD по атрибуту ресурса - тоже. Теперь
    это не поломка, и "диски снова в порядке" на них было бы неправдой."""
    block = disk_health_block(s.last_report or {}) or {}
    worn = {str(d.get("serial")) for d in block.get("disks") or [] if isinstance(d, dict) and wear_only_failed(d)}
    return {k for k in sig if k.startswith(("wear:", "wearsoon:")) or (k.startswith("smart:") and k[6:] in worn)}


def _sig_rule_why(s: Server, key: str, sig: set[str], now: datetime) -> str:
    """Почему объявленное больше не алертит, если это правило панели, а не мьют человека: свой
    helper, служебный юнит, рост памяти, которого хватит надолго. Пусто - заглушил человек."""
    if key == "windows_service" and any(k not in windows_services.names(s) for k in sig):
        return "службы исключены из контроля"
    if key == "units":
        muted = units_muted(s, now)
        if any((own_helper_unit(u) or benign_unit(u)) and u not in muted for u in sig):
            return "служебный юнит, его сбой виден в карточке сервера"
    if key == "mem_leak":
        muted = {m[len(mem_trend.MUTE_PREFIX):] for m in (s.alert_mutes or []) if m.startswith(mem_trend.MUTE_PREFIX)}
        if any(not podnames.muted(muted, k) for k in sig):
            return "растет, но памяти сервера хватит надолго"
    if key == "disk_health" and _disk_wear_keys(s, sig):
        return "износ по паспорту без ошибок - не поломка, он виден в карточке сервера"
    if key == uncollected.KIND:
        return uncollected.why_closed(s, sig)
    return ""


def _closed_tail(key: str, st: dict) -> list[tuple[str, object]]:
    """Что сбросить в состоянии вместе с отбоем вида: уровень и хвосты (sig, объявленное, офлайн)."""
    out: list[tuple[str, object]] = [(key, 0)]
    for suf, empty in (("_sig", []), ("_told", []), ("_told_lvl", None)):
        if st.get(key + suf):
            out.append((key + suf, empty))
    for suf in ("_calm", "_hush", "_who", "_wait"):
        if st.get(key + suf):
            out.append((key + suf, None))
    if st.get(key + "_ver") is not None:  # версия helper'а при открытии своего бэкапа, бывает ""
        out.append((key + "_ver", None))
    if key == "offline":
        out += [("offline_said", 0), ("offline_probe", None), ("offline_kids", None), ("offline_back", None),
                ("offline_before", None)]
    return out


def unannounced(st: dict, kind: str, name: str | None) -> dict:
    """Состояние, как будто об этой беде еще не говорили (alert_delivery._forget_unsaid): вид целиком или одна
    вещь из него - контейнер, юнит в цикле, очередь."""
    if name is not None:
        where, flag = _INST_STATE[kind]
        box = dict(st.get(where) or {})
        if name in box:
            box[name] = {**(box[name] or {}), flag: False} if flag else False
        return {**st, where: box}
    if key := alert_mode._STATE.get(kind):  # noqa: SLF001
        return {**st, key: 0 if key == "rotation_stale" else {}}
    out = {**st, **dict(_closed_tail(kind, st))}
    if (cnt := int(st.get(f"flap_{kind}_count") or 0)) and kind in _FLAP_METRIC_KINDS:
        out |= {f"flap_{kind}_count": cnt - 1, f"flap_{kind}_muted": 0}  # иначе первое же сообщение - "скачет"
    return out


def partly_unannounced(st: dict, kind: str, names: set[str], level: int, said: int) -> dict:
    """То же, когда о виде сказано, а не дошло только, что сломалось еще и names или что уровень вырос с said до
    level."""
    out = dict(st)
    key = alert_mode._STATE.get(kind) or {"backup_unmonitored": "bsrv_clients"}.get(kind, kind)  # noqa: SLF001
    rec = st.get(key)
    if isinstance(rec, dict):  # names_step
        out[key] = {f: [n for n in v if n not in names] if isinstance(v, list)
                    else {n: t for n, t in v.items() if n not in names} if isinstance(v, dict) else v
                    for f, v in rec.items()}
    elif isinstance(rec, list):
        out[key] = [n for n in rec if n not in names]
    else:
        for suf in ("_sig", "_told"):
            if names & set(st.get(key + suf) or []):
                out[key + suf] = [n for n in st[key + suf] if n not in names]
                out[f"{key}_said"] = None  # иначе вернувшееся сошло бы за ту же историю (_SIG_STORY)
        if level > said:
            for k in (key, f"{key}_told_lvl"):
                if int(st.get(k) or 0) > said:
                    out[k] = said
    return out


async def site_unannounced(session: AsyncSession, row: Check, notice: dict, names: set[str], partly: bool) -> bool:
    """То же для монитора. False - состояние не менялось."""
    kind = str(notice.get("stream") or "").rpartition(":")[2]
    if kind == "down" and not partly:
        inc = await session.get(CheckIncident, notice.get("incident_id") or 0)
        if inc is None or inc.ended_at is not None:
            return False
        inc.notified = inc.notice_queued = False
        row.flap_state = None
        return True
    field = _SITE_SAID.get({"tamper": "tamper", "locpart": "locpart"}.get(kind, kind)) if not partly or kind in (
        "tamper", "locpart") else None
    if field is None or not getattr(row, field):
        return False
    if partly:
        ids = {n.removeprefix("location:") for n in names}
        setattr(row, field, [x for x in getattr(row, field) if str(x) not in ids])
        return True
    setattr(row, field, False if field == "flaky_notified" else None)
    if kind == "flaky" and site_flap.level(row.flap_state) == "flaky":
        row.flap_state = None
    return True


_OWN_GONE_WHY = "задания больше нет среди своих бэкапов ноды"


def _own_backup_gone(s: Server, key: str, st: dict, now: datetime) -> bool:
    """Свой бэкап: задания, о которых был алерт, больше не считаются бэкапом (автодеплой с pg_dump
    перед миграциями, custom_backups.gone). Ничего не починилось - закрываем после обычной выдержки
    без отбоя "свои бэкапы снова отрабатывают", с записью в историю. Версия helper'а при открытии
    алерта - backup_custom_ver"""
    return key == "backup_custom" and custom_backups.gone(s, now, st.get(f"{key}_who"), st.get(f"{key}_ver"))


def _gone_why(s: Server, key: str, st: dict, ctx: dict, now: datetime) -> str:
    """Уровень упал не потому, что починилось: причина закрыть алерт без отбоя или пусто."""
    return ctx.get("_unknown") or (_OWN_GONE_WHY if _own_backup_gone(s, key, st, now) else "")


def units_hold(s: Server, bad: list[dict], now: datetime, muted: set[str]) -> dict[str, list]:
    """Юниты для алерта с выдержкой отбоя: {юнит: [с какого момента его нет среди упавших
    или None, уровень]}. Пропавший держится, пока не прошла выдержка; держим только те, про
    которые алерт уже ушел (units_sig). Заглушенный уходит сразу."""
    st = s.alert_state or {}
    prev = st.get("units_hold") if isinstance(st.get("units_hold"), dict) else {}
    out: dict[str, list] = {u["unit"]: [None, unit_level(u)] for u in bad}
    for name in sorted(set(st.get("units_sig") or []) - out.keys()):
        if name in muted or own_helper_unit(name) or benign_unit(name):
            continue
        p = prev.get(name)
        p = p if isinstance(p, list) and len(p) == 2 else [None, 1]
        gone = _parse_iso(str(p[0])) if p[0] else None
        gone = gone or now
        if (now - gone).total_seconds() < _UNIT_RECOVER_HOLD:
            out[name] = [gone.isoformat(), int(p[1] or 1)]
    return out


# Упавший юнит алертит, только когда лег всерьез, а не на первое падение: задание по таймеру
# webservices-autodeploy упало один раз, следующий прогон прошел, а в чат ушли "упал" и через 20
# минут "упавших юнитов нет". По истории продов сами проходили только задания по таймеру (через
# 7-11 минут, со следующим прогоном), лежащие демоны поднимали руками через 49 минут и позже.
# Алерт, когда юнит в failed дольше выдержки (демон, маунт, сокет - _UNIT_DOWN_S, задание -
# _UNIT_RUN_S) или упал второй раз подряд: не пробыл вне failed _UNIT_GAP_S и упал снова (новый
# since). Не может стартовать вообще (start-limit-hit) - сразу, как раньше. Раздел и "Что сломано"
# показывают упавший юнит сразу. Эпизоды - alert_state units_eps: {юнит: {from, runs, since,
# gone}}, время по часам сервера (since и clock_unix отчета).
_UNIT_DOWN_S = 10 * 60
_UNIT_RUN_S = 30 * 60
_UNIT_GAP_S = 30 * 60
_UNIT_NOW_RESULTS = frozenset({"start-limit-hit"})


def units_confirm(prev: object, cands: list[dict], ref: float, told: set[str]) -> tuple[list[dict], dict]:
    """Какие из упавших юнитов уже для алерта и новые эпизоды. told - о каких алерт уже ушел:
    они остаются в нем, пока лежат."""
    prev = prev if isinstance(prev, dict) else {}
    eps: dict[str, dict] = {}
    ok: list[dict] = []
    for u in cands:
        name, since = str(u["unit"]), float(u.get("since") or 0)
        p = prev.get(name) if isinstance(prev.get(name), dict) else None
        if name not in told and unobserved.lost(u) & {"since", "type"}:  # когда упал или задание ли это - неизвестно
            if p is not None:
                eps[name] = p
            continue
        if p is None:
            e = {"from": since or ref, "runs": 1, "since": since, "gone": None}
        else:
            e = {**p, "gone": None}
            if since and since != float(p.get("since") or 0):
                e.update(runs=int(p.get("runs") or 1) + 1, since=since)
        eps[name] = e
        hold = _UNIT_DOWN_S if unit_level(u) >= 2 else _UNIT_RUN_S
        if (name in told or u.get("result") in _UNIT_NOW_RESULTS or e["runs"] >= 2
                or ref - float(e["from"]) >= hold):
            ok.append(u)
    # пропал из упавших: прогон прошел, юнит подняли или сбросили. Вернулся в failed раньше
    # _UNIT_GAP_S - то же падение подряд
    for name, p in prev.items():
        if name in eps or not isinstance(p, dict):
            continue
        gone = float(p.get("gone") or ref)
        if ref - gone < _UNIT_GAP_S:
            eps[name] = {**p, "gone": gone}
    return ok, eps


# Перезапуски считаются за сутки по каждому поду, а на выкладке старые поды уходят вместе со своей
# историей: алерт гас на следующем же отчете ("поды восстановлены"), и все повторялось на следующей
# выкладке. Объявленное (kube_restarts_sig) держится еще полчаса после того, как пропало.
_RESTARTS_RECOVER_HOLD = 1800


def restarts_hold(s: Server, key: str, now_keys: set[str], now: datetime) -> dict[str, str]:
    """Объявленные перезапуски, которых сейчас нет среди проблем, но выдержка отбоя еще идет:
    {ключ: с какого момента пропал}. Заглушенный уходит сразу."""
    st = s.alert_state or {}
    prev = st.get(f"{key}_hold") if isinstance(st.get(f"{key}_hold"), dict) else {}
    muted = srv_restarts.muted_keys(s)
    sig = set(st.get(f"{key}_sig") or [])
    if key == "kube_restarts":
        sig = {podnames.pod_key(x) for x in sig}  # sig старых панелей - по подам
    out: dict[str, str] = {}
    for k in sorted(sig - now_keys):
        if podnames.muted(muted, k):
            continue
        gone = _parse_iso(str(prev.get(k) or "")) or now
        if (now - gone).total_seconds() < _RESTARTS_RECOVER_HOLD:
            out[k] = gone.isoformat()
    return out


def units_block(rep: dict) -> dict | None:
    """Блок упавших юнитов из отчета (report.d/units.json, агент отдает как есть)."""
    block = ((rep.get("extras") or {}).get("units")) or {}
    if not isinstance(block, dict) or block.get("v") != 1:
        return None
    ts = float(block.get("ts") or 0)
    ref = float(rep.get("clock_unix") or 0) or datetime.now(timezone.utc).timestamp()
    if ts <= 0 or ref - ts > _UNITS_MAX_AGE:
        return None
    return block


# Сервис, который systemd перезапускает сам (Restart=), падает и поднимается и никогда не
# бывает failed: растет только счетчик перезапусков (helper units-setup 0.2, "restarting").
# Цикл - три прироста счетчика за 15 минут, как у контейнеров Docker; отбой - 15 минут без
# новых перезапусков.
_UNITS_RESTART_MAX = 50  # столько юнитов helper кладет в "restarting" (MAX_RESTARTING)
_UNIT_LOOP_WINDOW = 900
_UNIT_LOOP_MIN = 3


def units_restarting(rep: dict) -> list[dict] | None:
    """Сервисы со счетчиком перезапусков из свежего блока helper'а. None - helper старше 0.2
    или блок протух: судить не по чему."""
    ub = units_block(rep)
    if ub is None or not isinstance(ub.get("restarting"), list):
        return None
    return [u for u in ub["restarting"] if isinstance(u, dict) and u.get("unit")]


def unit_loop_hits(cs: dict | None, now: datetime, after: datetime | None = None) -> list[list]:
    """Приросты счетчика перезапусков за окно: [[время, сколько перезапусков], ...]. after - отметка
    "починили" (app/fixed.py): что до нее, не в счет."""
    out = []
    for h in (cs or {}).get("hits") or []:
        if isinstance(h, list) and len(h) == 2:
            t = _parse_iso(str(h[0]))
            if t is not None and (now - t).total_seconds() <= _UNIT_LOOP_WINDOW and (after is None or t > after):
                out.append(h)
    return out


def unit_loop_step(prev: dict | None, n: int, now: datetime) -> dict:
    """Состояние цикла юнита после нового отчета: {"n": счетчик, "hits": приросты за окно,
    "alerted": ушел ли алерт}. Считаем только рост: ручной restart обнуляет счетчик, а первый
    отчет о юните прироста не дает (неизвестно, когда набежало)."""
    p = prev if isinstance(prev, dict) else {}
    hits = unit_loop_hits(p, now)
    last = p.get("n")
    if isinstance(last, int) and n > last:
        hits.append([now.isoformat(), n - last])
    return {"n": n, "hits": hits, "alerted": bool(p.get("alerted"))}


def unit_loop_text(u: dict, hits: list[list]) -> tuple[str, str]:
    """("5 перезапусков", ", последний раз: код 3") для текста алерта и строки на главной."""
    total = sum(int(h[1]) for h in hits)
    why = unit_why(u) if u.get("result") not in (None, "", "success") else ""
    return (f"{total} {_plural(total, 'перезапуск', 'перезапуска', 'перезапусков')}",
            f", последний раз: {why}" if why else "")


def units_muted(s: Server, now: datetime) -> set[str]:
    """Юниты, по которым сейчас не алертят: "не следить" насовсем или на время."""
    keys = {m[len(_UNIT_MUTE_PREFIX):] for m in (s.alert_mutes or []) if m.startswith(_UNIT_MUTE_PREFIX)}
    for k, until in (s.alert_snoozes or {}).items():
        u = _parse_iso(until)
        if k.startswith(_UNIT_MUTE_PREFIX) and u is not None and u > now:
            keys.add(k[len(_UNIT_MUTE_PREFIX):])
    return keys


def item_mutes(s: Server, now: datetime, prefix: str) -> set[str]:
    """Вещи вида, заглушенные поштучно насовсем или на время: ключи "<prefix><вещь>" в alert_mutes
    и в действующих alert_snoozes (их ставят кнопки под алертом, tg_buttons.ITEM_MUTE)."""
    keys = {m[len(prefix):] for m in (s.alert_mutes or []) if m.startswith(prefix)}
    for k, until in (s.alert_snoozes or {}).items():
        u = _parse_iso(until)
        if k.startswith(prefix) and u is not None and u > now:
            keys.add(k[len(prefix):])
    return keys


def pod_ref(p: dict) -> str:
    """Под как ключ состояния перезапусков: "pod:<ns>/<под>"."""
    return f"pod:{p.get('ns') or '?'}/{p.get('name') or ''}"


def pod_item(p: dict) -> str:
    """Под как вещь для мьюта: ns/ворклоад (копии и пересозданные поды - одно и то же)."""
    return f"{p.get('ns') or '?'}/{podnames.workload(str(p.get('name') or ''), str(p.get('ctrl') or ''))}"


_JOB_RUN = re.compile(r"-\d{8,}$")


def job_item(j: dict) -> str:
    """Упавший Job как вещь для мьюта: ns/имя без хвоста прогона CronJob (<cronjob>-<минуты>)."""
    return f"{j.get('ns') or '?'}/{_JOB_RUN.sub('', str(j.get('name') or ''))}"


def tg_mute_keys(key: str, ctx: dict) -> list[str]:
    """Что глушить кнопкой под алертом: поштучные ключи вещей этого сообщения (новое - если алерт
    про новое при открытом). Пусто - вещей у вида нет, кнопка глушит вид (cpu, диск, офлайн)."""
    spec = tg_buttons.ITEM_MUTE.get(key)
    if spec is None:
        return []
    if key == "kube_cron":
        items = [str(x.get("name") or "") for x in ctx.get("items") or [] if isinstance(x, dict)]
        items = [x for x in items if x in (ctx.get("fresh") or ())] or items
    elif key == "kube_pod":
        items = [pod_item(p) for p in ctx.get("items") or [] if isinstance(p, dict)]
        items = [x for x in items if x in (ctx.get("fresh") or ())] or items
    elif key == "kube_job":
        items = [job_item(j) for j in ctx.get("items") or [] if isinstance(j, dict)]
    elif key in ("docker_down", "docker_loop"):
        items = [str(ctx.get("container") or "")]
    elif key == "kube_expiry":
        items = [str(ctx.get("ikey") or "")]
    else:
        items = [str(x) for x in (ctx.get("fresh") or ctx.get("sig") or [])]
        if key == "listen_gone":
            items = [x.split(":", 1)[-1] for x in items]  # "tcp:8080" -> "listen:8080"
        elif key == "docker_risk":
            items = [x.rsplit(":", 1)[0] for x in items]  # "<имя>:<флаги>" -> "dockrisk:<имя>"
    return list(dict.fromkeys(spec[0] + x for x in sorted(items) if x))


def unit_level(u: dict) -> int:
    """Упавший демон (nginx, postgres) или пропавший маунт - сервис лежит, это проблема.
    Упавшее задание по расписанию (oneshot: certbot, бэкап) - работа не сделана,
    предупреждение."""
    name = str(u.get("unit") or "")
    if name.endswith(".service"):
        return 1 if u.get("type") == "oneshot" else 2
    return 2 if name.endswith((".mount", ".automount", ".swap", ".socket")) else 1


def unit_why(u: dict) -> str:
    """Причина словами: код 1, убит сигналом KILL, не уложился во время."""
    res = str(u.get("result") or "")
    st = u.get("status")
    if res == "exit-code":
        return f"код {st}" if st not in (None, 0) else "ошибка запуска"
    if res == "signal":
        return f"убит сигналом {_SIGNALS.get(st, st)}" if st else "убит сигналом"
    return _UNIT_RESULT.get(res) or res or "упал"


# Строки в логе юнита, которые о причине не говорят: журнал user@N.service - это и сообщения
# менеджера сессии про его собственные юниты ("launchpadlib-cache-clean.service - ... was skipped
# because of an unmet condition check"), такая строка под "упал user@1001.service" - мусор
_UNIT_LOG_NOISE = re.compile(
    r"^(Reached target|Startup finished|Listening on|Created slice|Removed slice|Closed |Started |Stopped "
    r"|Starting |Stopping |Finished |Queued start job|Condition check resulted)"
    r"|was skipped because|unmet condition check")
_UNIT_LOG_OTHER = re.compile(
    r"^([\w@.:\\-]+\.(?:service|socket|timer|target|mount|automount|swap|path|scope|slice))(?::| - |\s)")


def unit_log_line(u: dict) -> str:
    """Последняя строка лога юнита, которая что-то говорит о нем самом. Строки про другие юниты и
    рутину systemd пропускаем: лучше без строки, чем с чужой."""
    name = str(u.get("unit") or "")
    for x in reversed(u.get("log") or []):
        line = str(x or "").strip()
        if not line or _UNIT_LOG_NOISE.search(line):
            continue
        m = _UNIT_LOG_OTHER.match(line)
        if m and m.group(1) != name:
            continue
        return line
    return ""


def units_text(units: list[dict], ref: float, limit: int = 4) -> str:
    """Один юнит: "упал certbot.service: код 1, 3 ч назад" и строка лога ниже. Несколько -
    списком, строка лога - у самого серьезного."""
    def ago(u: dict) -> str:
        since = float(u.get("since") or 0)
        if since <= 0:
            return ""
        d = max(0.0, ref - since)
        return (f", {int(d // 86400)} дн назад" if d >= 86400 else f", {int(d // 3600)} ч назад"
                if d >= 3600 else f", {max(1, int(d // 60))} мин назад")
    units = sorted(units, key=lambda u: -unit_level(u))
    if len(units) == 1:
        txt = f"упал {units[0]['unit']}: {unit_why(units[0])}{ago(units[0])}"
    else:
        shown = ", ".join(f"{u['unit']} ({unit_why(u)})" for u in units[:limit])
        more = f" и еще {len(units) - limit}" if len(units) > limit else ""
        txt = f"упали юниты: {shown}{more}"
    line = unit_log_line(units[0])
    if line:
        txt += f"\n↳ {units[0]['unit'] + ': ' if len(units) > 1 else ''}{line[:200]}"
    return txt


def top_eaters(rep: dict, kind: str) -> str:
    """Кто ест ресурс - из снимка top_cpu/top_mem последнего отчёта. Процессы с
    одним именем складываем: у php-fpm полсотни воркеров, по отдельности каждый
    мелкий, и в топе от них толку нет."""
    rows = rep.get("top_cpu" if kind == "cpu" else "top_mem") or []
    by: dict[str, float] = {}
    for p in rows:
        if not isinstance(p, dict):
            continue
        name = str(p.get("comm") or "?").strip() or "?"
        if kind == "cpu":
            by[name] = by.get(name, 0.0) + float(p.get("cpu") or 0)
        else:
            priv = max(float(p.get("rss") or 0) - float(p.get("shared") or 0), 0.0)
            by[name] = by.get(name, 0.0) + priv
    top = sorted(by.items(), key=lambda kv: kv[1], reverse=True)[:_CAUSE_TOP_N]
    if kind == "cpu":
        return ", ".join(f"{n} {v:.0f}%" for n, v in top if v >= _CAUSE_MIN_CPU)
    return ", ".join(f"{n} {_fmt_size(v)}" for n, v in top if v > 0)


def _plural(n: int, one: str, few: str, many: str) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return one
    return few if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14 else many


def _cores(pct: float) -> str:
    """% одного ядра словами: 4510 -> "45 ядер", 250 -> "2.5 ядра"."""
    v = pct / 100
    if v >= 10:
        n = round(v)
        return f"{n} {_plural(n, 'ядро', 'ядра', 'ядер')}"
    return f"{v:.1f} ядра"


# Группа одинаковых процессов одного владельца, которые давно крутят по ядру каждый (агент
# 2.21, cpu_groups[].spin). Одиночный занятой демон (containerd на 1.3 ядра за 84 дня на
# k8s-a-prc) сюда не попадает: нужно хотя бы три одинаковых процесса.
_SPIN_MIN = 3


def pod_uid_names(servers) -> dict[str, str]:
    """Начало uid пода -> ns/имя по отчетам всех нод с доступом к kube-api (агент 2.21+).
    Агент воркера без доступа к kube-api знает свои поды только по uid из cgroup."""
    out: dict[str, str] = {}
    for s in servers:
        for p in podnames.inventory(s.last_report):
            if p.get("u"):
                out[str(p["u"])] = f"{p.get('ns') or '?'}/{p.get('name') or '?'}"
    return out


def group_owner(g: dict, pod_names: dict[str, str] | None = None) -> str:
    """Владелец группы процессов словами: "под ns/имя", "контейнер x", "юнит x.service"."""
    owner, kind = str(g.get("owner") or ""), g.get("kind")
    if kind == "pod":
        if owner.startswith("pod "):
            owner = (pod_names or {}).get(owner[4:], owner[4:])
        return f"под {owner}"
    if kind == "container":
        return f"контейнер {owner}"
    if kind == "unit":
        return f"юнит {owner}"
    return ""


def spin_groups(rep: dict) -> list[dict]:
    return [g for g in (rep.get("cpu_groups") or [])
            if isinstance(g, dict) and int(g.get("spin") or 0) >= _SPIN_MIN
            and not unobserved.lost(g) & {"comm", "kind", "owner"}]


def spin_text(groups: list[dict], pod_names: dict[str, str] | None = None, with_age: bool = True) -> str:
    """"47 процессов chrome (под ns/имя) крутят по ядру вхолостую: 45 ядер, старшему 186 дн".
    В "Что сломано" возраст не пишем: там длительность и так стоит в конце строки."""
    parts = []
    for g in groups:
        n, age = int(g.get("spin") or 0), int(g.get("spin_age") or 0)
        own = group_owner(g, pod_names)
        age_t = f"{age // 86400} дн" if age >= 86400 else f"{age // 3600} ч"
        parts.append(f"{n} {_plural(n, 'процесс', 'процесса', 'процессов')} {g.get('comm') or '?'}"
                     + (f" ({own})" if own else "")
                     + f" крутят по ядру вхолостую: {_cores(float(g.get('cpu') or 0))}"
                     + (f", старшему {age_t}" if with_age else ""))
    return "; ".join(parts)


def groups_text(groups: list[dict], pod_names: dict[str, str] | None = None) -> str:
    """"chrome x47 (под ns/имя) 45 ядер, containerd (юнит k0sworker.service) 1.3 ядра"."""
    items = []
    for g in groups[:_CAUSE_TOP_N]:
        cpu = float(g.get("cpu") or 0)
        if cpu < _CAUSE_MIN_CPU:
            continue
        n, own = int(g.get("n") or 1), group_owner(g, pod_names)
        items.append(f"{g.get('comm') or '?'}{f' x{n}' if n > 1 else ''}{f' ({own})' if own else ''} {_cores(cpu)}")
    return ", ".join(items)


# Что из alert_state отдать как "с какого момента проблема": "<вид>_from" ставит цикл алертов
# для любого вида, а у пороговых метрик точнее "<вид>_since" - начало превышения, а не алерта.
_SINCE_KEYS = ("cpu", "mem", "temp", "conntrack", "disktemp", "db_conn", "cpu_cap", "web_5xx", "clock",
               "backup_missing", "dns", "pressure", "net_health", "kube_node", "link", "traffic",
               "disk", "inode")


def alert_since(s: Server) -> dict[str, str]:
    """Только активные проблемы ("<вид>_from" снимается при отбое). "<вид>_since" бывает
    устаревшим - backup_missing_since живет и после того, как бэкап настроили, - поэтому
    берем его, только пока проблема активна и только если он раньше начала алерта."""
    st = s.alert_state or {}
    out: dict[str, str] = {}
    for key, v in st.items():
        if not (key.endswith("_from") and isinstance(v, str) and v):
            continue
        k = key[:-5]
        early = st.get(f"{k}_since") if k in _SINCE_KEYS else None
        out[k] = early if isinstance(early, str) and early and early < v else v
    return out


def docker_state_slim(state: dict) -> dict:
    """Состояние контейнеров (alert_state["docker"]) без пустых полей (и для миграции 0164). Счетчик перезапусков остается и нулевой:
    от него считается следующий перезапуск, а без записи первый падавший под снузом был бы "новым"."""
    out = {}
    for name, cs in state.items():
        if isinstance(cs, dict) and (cs := {k: v for k, v in cs.items() if v or k == "rc" and v is not None}):
            out[name] = cs
    return out


def docker_since(s: Server) -> dict[str, str]:
    """С какого момента лежит каждый упавший контейнер (alert_state["docker"][имя]["down_since"])."""
    out = {}
    for name, cs in ((s.alert_state or {}).get("docker") or {}).items():
        if isinstance(cs, dict) and isinstance(cs.get("down_since"), str):
            out[name] = cs["down_since"]
    return out


def needed_pod_names(s: Server, names: dict[str, str] | None) -> dict[str, str]:
    """Имена только тех подов, которые этот сервер знает по uid ("pod 56279ecf" в cpu_groups)."""
    if not names:
        return {}
    out = {}
    for g in ((s.last_report or {}).get("cpu_groups") or []):
        own = str(g.get("owner") or "") if isinstance(g, dict) else ""
        if g.get("kind") == "pod" and own.startswith("pod ") and own[4:] in names:
            out[own[4:]] = names[own[4:]]
    return out


async def hour_baseline(session: AsyncSession, server_id: int, now: datetime) -> dict[str, float]:
    """Норма для ЭТОГО времени суток: медиана трафика и TCP-соединений в том же часе
    предыдущих _BASE_DAYS суток (плюс-минус полчаса от текущего времени).

    Час суток важен - у трафика своя суточная кривая, и сравнение со средним за
    неделю объявляло бы наплывом каждый вечерний пик. Берём именно медиану: наплыв,
    который идёт вторые сутки, попадает в окно вчерашнего дня, но медиану семи дней
    не сдвигает. Сегодняшние замеры не берём вовсе - в них уже сам наплыв."""
    windows = [
        and_(ServerMetric.ts >= day - _BASE_HALF, ServerMetric.ts <= day + _BASE_HALF)
        for day in (now - timedelta(days=d) for d in range(1, _BASE_DAYS + 1))
    ]
    rows = list(await session.execute(
        select(ServerMetric.net_rx, ServerMetric.net_tx, ServerMetric.sock_tcp,
               ServerMetric.web_rpm).where(
            ServerMetric.server_id == server_id, or_(*windows)
        )
    ))
    if len(rows) < _BASE_MIN_SAMPLES:
        return {}
    out = {"net": statistics.median([float(r[0] or 0) + float(r[1] or 0) for r in rows])}
    conn = [float(r[2]) for r in rows if r[2] is not None]
    if len(conn) >= _BASE_MIN_SAMPLES:
        out["conn"] = statistics.median(conn)
    rpm = [float(r[3]) for r in rows if r[3] is not None]
    if len(rpm) >= _BASE_MIN_SAMPLES:
        out["rpm"] = statistics.median(rpm)
    return out


def web_rate_field(extras: dict | None, now: datetime, clock_unix: float = 0,
                   field: str = "rpm", max_age: int = 600) -> float | None:
    """Запросов в минуту по всем access-логам ноды. Блок кладёт helper webserver-setup
    (report.d/web-rate.json), агент отдаёт его как есть. Протухший блок игнорируем:
    хелпер мог встать, а вчерашний поток выглядел бы как сегодняшний.

    Возраст меряем по часам САМОЙ ноды (clock_unix из отчёта): её часы бывают сдвинуты
    относительно панели - на это есть отдельный алерт, - и живые данные из-за сдвига
    терялись бы. Часов ноды нет (старый агент) - сверяемся со своими."""
    block = ((extras or {}).get("web-rate")) or {}
    if not isinstance(block, dict):
        return None
    ts = _num(block.get("ts"))
    ref = _num(clock_unix) or now.timestamp()
    if ts <= 0 or ref - ts > max_age:
        return None
    v = block.get(field)
    return float(v) if isinstance(v, (int, float)) else None


def web_rate_total(extras: dict | None, now: datetime, clock_unix: float = 0,
                   max_age: int = 600) -> float | None:
    """Запросов в минуту по всем логам ноды."""
    return web_rate_field(extras, now, clock_unix, "rpm", max_age)


def web_5xx_total(extras: dict | None, now: datetime, clock_unix: float = 0,
                  max_age: int = 600) -> float | None:
    """Ответов 5xx в минуту по всем логам ноды. Считает тот же helper: код ответа он
    берёт из той же строки лога, которую и так прочитал для счёта запросов."""
    return web_rate_field(extras, now, clock_unix, "e5", max_age)


def _times(cur: float, base: float, floor: float) -> str:
    """«x40», если сейчас во столько раз выше нормы. Пусто, если нормы нет, поток
    сам по себе мелкий или превышение в пределах _CAUSE_RATIO."""
    if base <= 0 or cur < floor or cur / base < _CAUSE_RATIO:
        return ""
    return f"x{min(cur / base, 999):.0f}"


def cause_text(rep: dict, kind: str, base: dict[str, float], now: datetime | None = None,
               pod_names: dict[str, str] | None = None) -> str:
    """Хвост к тексту алерта: кто ест ресурс и не наплыв ли это. Пусто, если
    сказать нечего - тогда алерт выглядит как раньше."""
    parts = []
    # CPU у агентов 2.21+ - группами с владельцем: в топе всего 8 процессов, и 47 зависших
    # chrome выглядели бы как "chrome 800%", а не 45 ядер одного пода
    groups = [g for g in (rep.get("cpu_groups") or []) if isinstance(g, dict)] if kind == "cpu" else []
    eaters = groups_text(groups, pod_names) if groups else top_eaters(rep, kind)
    if eaters:
        # «сверху» читалось непонятно: это те, кто больше всего ест ресурс
        parts.append(f"больше всего {'CPU' if kind == 'cpu' else 'памяти'} у {eaters}")
    if kind == "mem":
        # процессы контейнера в топе не подписаны, а перезапускают контейнер (агент 2.14+)
        conts = sorted(
            ((str(c.get("name") or "?"), float(c.get("mem") or 0))
             for c in ((rep.get("docker") or {}).get("containers") or [])
             if isinstance(c, dict) and c.get("mem")),
            key=lambda x: -x[1],
        )[:2]
        if conts:
            parts.append("контейнеры: " + ", ".join(f"{n} {_fmt_size(m)}" for n, m in conts))
        # и поды Kubernetes этой ноды (агент 2.16+): у k8s-нод docker пустой, а память
        # держат поды, и перезапускают их деплоймент
        pods = sorted(
            ((f"{p.get('ns') or '?'}/{p.get('name') or '?'}", float(p.get("mem") or 0))
             for p in podnames.inventory(rep) if p.get("mem")),
            key=lambda x: -x[1],
        )[:2]
        if pods:
            parts.append("поды: " + ", ".join(f"{n} {_fmt_size(m)}" for n, m in pods))
    surge = []
    # Запросы точнее байтов: 2.3 млн редиректов по 300 байт канал почти не шевелят.
    # Их считает helper webserver-setup; нет его - остаются трафик и соединения.
    cur_rpm = web_rate_total(rep.get("extras"), now, rep.get("clock_unix") or 0) if now else None
    rpm = _times(cur_rpm or 0, base.get("rpm") or 0, _SURGE_MIN_RPM) if cur_rpm else ""
    if rpm:
        surge.append(f"запросов к веб-серверу {rpm}")
    else:
        net = _times(float(rep.get("net_rx") or 0) + float(rep.get("net_tx") or 0),
                     base.get("net") or 0, _SURGE_MIN_NET)
        if net:
            surge.append(f"трафик {net}")
        conn = _times(float(rep.get("sock_tcp") or 0), base.get("conn") or 0, _SURGE_MIN_CONN)
        if conn:
            surge.append(f"соединений {conn}")
    if surge:
        parts.append(" и ".join(surge) + " к обычному для этого часа")
    return " - " + "; ".join(parts) if parts else ""


# Метрики, которые умеют ходить вокруг порога. Наплыв трафика держится сутками, CPU
# то выше порога, то ниже, и на каждый заход прилетала пара «сработало - отбой».
# После _FLAP_METRIC_LIMIT заходов за окно шлём одно сообщение и замолкаем.
# Эскалации (диск warn -> crit) не считаем: там растёт проблема, а не мигает метрика.
_FLAP_METRIC_KINDS = frozenset({"cpu", "mem", "disk", "inode", "temp", "conntrack", "db_conn", "disktemp",
                                "web_5xx"})
_FLAP_METRIC_WINDOW = 6 * 3600

# Отбой "сервер задыхается", сети и медленного диска - только после часа спокойствия. Ночной
# pg_dump на одной ноде дал три пары "сработало - отбой" за два часа: диск то не успевал, то
# успевал, а история одна.
_CALM_S = 3600
_TRAFFIC_CALM_S = 12 * 3600
# Под в CrashLoopBackOff между падениями на минуту становится Running: без выдержки отбоя
# приходило "снова в норме" посреди цикла падений.
_POD_CALM_S = 900
# Репозиторий чартов недоступен: развернутое работает, не придут только новые версии чартов.
# Час-другой сети до репозитория нет - это не повод писать (три пары за неделю на одной ноде).
_FLUX_STALE_HOLD = 2 * 3600

# Гистерезис CPU и RAM: алерт снимается, только когда значение ниже порога на _HYST пунктов и
# держится там выдержку. Нода, которая каждый день сидит на 80-100% CPU, переходила 90%, через
# 15 минут получала "снова в норме: 89%", а через час новый алерт: до восьми сообщений в день о
# том, что сервер просто загружен.
_HYST = 10
_FLAP_METRIC_LIMIT = 3
# Диску и inode хватает второго захода: с выдержкой и отбоем по полчаса (app/fill_alert.py) один
# заход - это уже час, второй за 6 ч - не случайность, а временные файлы, которые приходят и уходят
_FLAP_METRIC_LIMIT_OF = {"disk": 2, "inode": 2}



# Ошибки 5xx по логам веб-сервера. Синтетический монитор такую долю не видит: 0.1-0.3%
# это один запрос из трёхсот. Окно 15 минут - и выдержка, и знаменатель сразу. Нижний
# порог по числу ошибок страхует мелкие ноды: на ноде с тысячей запросов в час одна
# случайная 503 - это уже 0.1%, и будить из-за неё нельзя.
_WEB_ERR_WINDOW = timedelta(minutes=15)
_WEB_ERR_MIN = 20           # ошибок за окно, меньше - не повод
_WEB_ERR_MIN_POINTS = 10    # минут с данными в окне, меньше - окно не набралось
# Минут с ошибками в окне. Живой случай 26.09.2026: деплой панели на минуту роняет бэкенд,
# фронт отвечает 502 на запросы агентов - 100-130 ошибок за одну минуту, и алерт уходил на
# каждый деплой, а через час отбой. Рестарт дает минуту-две ошибок и проходит сам, а
# поломка, на которую надо реагировать, идет дольше.
_WEB_ERR_MIN_MINUTES = 3

# Пробы сканеров: пути, которые живой посетитель не запрашивает никогда. Служебные файлы с
# точкой в начале (/.env, /.git/config, /.aws/credentials), чтение файлов через dev-сервер
# Vite (/@fs/...), выход за корень сайта, известные эксплойты. Приложение иногда отвечает на
# них 500 вместо 404, и пачки от сканеров давали алерт: 07.10.2026 на stand-a dreamsite-nginx
# отдал 22 ответа 500 на /@fs/.env и соседей при 30 тыс. запросов (0.07%), каждая пачка с
# одного адреса под видом Googlebot и GPTBot. Сайт при этом работал.
_PROBE_PATH = re.compile(
    r"(?:^|/)\.(?!well-known(?:/|$))[^/]"  # точка в начале части пути, кроме /.well-known/
    r"|/@fs/"
    r"|\.\./|%2e%2e|\.\.%2f"
    r"|/vendor/phpunit/"
    r"|/etc/passwd",
    re.I,
)


def probe_only(paths: list | None) -> bool:
    """Все пути с ошибками минуты - пробы сканера. Helper присылает пять самых частых путей:
    если среди них есть хоть один настоящий, минута считается целиком, как раньше."""
    items = [x for x in (paths or []) if isinstance(x, dict) and x.get("p")]
    return bool(items) and all(_PROBE_PATH.search(str(x["p"])) for x in items)


# Выкладка. Пока docker пересоздает контейнер, nginx перед ним отдает 502: имя не
# резолвится, порт еще не слушают, старый контейнер рвет соединения. Это секунды, и чинить
# после них нечего. Живой случай 19.10.2026: две выкладки панели за восемь минут дали три
# минуты с ошибками (одна пачка в 15 секунд легла на две минуты helper'а), и
# _WEB_ERR_MIN_MINUTES не спас - ушел алерт "1.6% запросов закончились ошибкой". Минута не
# считается сбоем, если ее 5xx почти все - отказы связи с контейнером, который выкатили в
# эти минуты: в хронологии сервера новый образ, "перезапущен или пересоздан", новый или
# удаленный контейнер. Упал и поднялся сам (crash) - не выкладка, такие минуты считаются,
# а падения подряд ловят docker_loop и docker_restarts.
_RESTART_KINDS = frozenset({"refused", "resolve", "reset", "closed", "nofile", "unreach", "ctimeout", "nolive"})
_DEPLOY_KINDS = ("image", "restart", "new", "gone")
_DEPLOY_NEAR = timedelta(minutes=3)
_DEPLOY_SHARE = 0.8
# адрес контейнера в сети docker: после пересоздания его уже нет в docker ps, и helper не
# может назвать контейнер по адресу
_DOCKER_IP = re.compile(r"(10|172\.(1[6-9]|2\d|3[01])|192\.168)(\.\d{1,3}){2,3}(:\d+)?")


def _upstream_is(it: dict, obj: str) -> bool:
    """Upstream из error-лога - этот контейнер? По имени, которое дал helper, или по имени из
    конфига nginx: backend - это и backend, и kervax-backend-1 (compose: проект-сервис-номер).
    Адрес сети docker без имени - контейнер, которого уже нет, считаем выкаченным."""
    c = str(it.get("c") or "")
    if c:
        return c == obj
    u = str(it.get("u") or "")
    if _DOCKER_IP.fullmatch(u):
        return True
    host = u.split(":", 1)[0]
    return bool(host) and (host == obj or re.fullmatch(rf".+[-_]{re.escape(host)}[-_]\d+", obj) is not None)


def restart_blip(ups, e5, ts: datetime, deploys: list[tuple[datetime, str]] | None) -> bool:
    """5xx минуты - это выкладка: не меньше 80% из них - отказы связи с контейнером, который
    выкатили в пределах трех минут от нее (deploys - события хронологии: время, контейнер)."""
    if not deploys or not isinstance(ups, list) or not e5:
        return False
    near = [obj for t, obj in deploys if obj and abs(t - _aware(ts)) <= _DEPLOY_NEAR]
    if not near:
        return False
    n = sum(int(it.get("n") or 0) for it in ups
            if isinstance(it, dict) and it.get("k") in _RESTART_KINDS and any(_upstream_is(it, o) for o in near))
    return n >= _DEPLOY_SHARE * int(e5)


# Нет живых подов. Пока у сервиса нет ни одного готового пода, ingress-nginx отвечает 503 сам
# (helper 0.28: вид noep). При выкатке это минуты: 27.10.2026 на одной ноде Flux впервые
# создал namespace с Ingress на два новых хоста, первый под четыре минуты не мог скачать образ, и
# 503 получили сканеры, пришедшие по логам CT за новым сертификатом, и cert-manager. Ушел алерт
# "2.42% запросов закончились ошибкой 5xx", а аварии не было. По парку за неделю таких
# эпизодов было пять, все от одной до пяти минут: выкатки и временные поды ACME. Такие минуты
# считаются, только если сервис без подов уже _NOEP_HOLD (от первой такой минуты в окне до
# последней): дольше - это не выкатка, а сломанный сервис, и алерт уходит с причиной.
_NOEP_HOLD = timedelta(minutes=10)


def noep_held(rows) -> set[str]:
    """Upstream'ы ingress-nginx, у которых нет живых подов дольше _NOEP_HOLD. rows - минуты
    с ошибками одного сервера: (src_ts, ups, e5)."""
    seen: dict[str, list[int]] = {}
    for src, ups, e5 in rows:
        for name in web_upstream.noep_services(ups, e5):
            seen.setdefault(name, []).append(int(src))
    return {n for n, ts in seen.items() if max(ts) - min(ts) >= _NOEP_HOLD.total_seconds()}


def noep_short(ups, e5, held: set[str]) -> bool:
    """5xx минуты - короткий переходный период без подов: выкатка, а не сбой."""
    names = web_upstream.noep_services(ups, e5)
    return bool(names) and not set(names) & held


async def web_deploys(session: AsyncSession, since: datetime,
                      server_id: int | None = None) -> dict[int, list[tuple[datetime, str]]]:
    """Выкладки контейнеров с since минус три минуты: {server_id: [(время, контейнер)]}."""
    q = select(ServerEvent.server_id, ServerEvent.ts, ServerEvent.obj).where(
        ServerEvent.ts >= since - _DEPLOY_NEAR, ServerEvent.cat == "deploy", ServerEvent.kind.in_(_DEPLOY_KINDS))
    if server_id is not None:
        q = q.where(ServerEvent.server_id == server_id)
    out: dict[int, list[tuple[datetime, str]]] = {}
    for sid, ts, obj in await session.execute(q):
        out.setdefault(sid, []).append((_aware(ts), obj or ""))
    return out


_SERVER_STAGE = "серверные алерты"


async def fill_history(session: AsyncSession, servers: list[Server],
                       now: datetime) -> dict[int, dict[str, list[tuple[float, float]]]]:
    """{server_id: {"disk"|"inode": [(unix, %)]}} худшего раздела за окно быстрого заполнения -
    только для серверов, у которых что-то уже выше нижнего порога: остальным выдержка не грозит.
    Один запрос на тик по истории метрик (ServerMetric.disks пишется с каждым отчетом)."""
    ids = []
    disk_mounts = {}
    for s in servers:
        with report_data.apart(s, _SERVER_STAGE):
            low = _fill_low(s)
            if low is None:
                continue
            rep = s.last_report or {}
            pct, mount, _ = _disk_fill_sample(s, now)
            ino = max(((d.get("inodes_used") or 0) / d["inodes"] * 100
                       for d in dfc.disk_inventory(rep.get("disks")) if d.get("inodes")), default=0.0)
            if max(pct, ino) >= low:
                ids.append(s.id)
                if _bsrv_role(rep, s) or bsrv_mirror.is_mirror(s):
                    disk_mounts[s.id] = mount
    out: dict[int, dict[str, list[tuple[float, float]]]] = {}
    if not ids:
        return out
    rows = await session.execute(
        select(ServerMetric.server_id, ServerMetric.ts, ServerMetric.disks)
        .where(ServerMetric.server_id.in_(ids),
               ServerMetric.ts >= now - timedelta(seconds=fill_alert.FAST_WINDOW_S))
        .order_by(ServerMetric.ts))
    for sid, ts, disks in rows.all():
        ds = [d for d in disks or [] if isinstance(d, dict)]
        t = _aware(ts).timestamp()
        h = out.setdefault(sid, {"disk": [], "inode": []})
        sp = [float(d["pct"]) for d in ds if d.get("pct") is not None
              and (sid not in disk_mounts or d.get("mount") == disk_mounts[sid])]
        ip = [float(d["ipct"]) for d in ds if d.get("ipct") is not None]
        if sp:
            h["disk"].append((t, max(sp)))
        if ip:
            h["inode"].append((t, max(ip)))
    return out


# Среднее за последние полчаса держит алерт CPU, RAM, температур и conntrack: и в алерте, и в "Что
# сломано" раньше было значение последнего отчета, и нода, которая часами сидит выше порога, в
# минуту провала показывала "CPU 52%" рядом со "сломано" (на одной ноде 22.10.2026, load 54 на 12 ядрах)
_METRIC_AVG_S = 1800
_METRIC_AVG_KINDS = ("cpu", "mem", "temp", "conntrack", "disktemp")
# На сколько сейчас должно отличаться от среднего, чтобы назвать оба
_METRIC_ROW_DIFF = 5


async def metric_history(session: AsyncSession, servers: list[Server],
                         now: datetime) -> dict[int, list[tuple[float, dict[str, float]]]]:
    """{server_id: [(unix, {"cpu"|"mem"|"temp"|"conntrack"|"disktemp": значение})]} за последние
    полчаса - только у серверов, где превышение уже идет ("<вид>_since"): остальным среднее не
    нужно. Один запрос на тик по истории метрик, как fill_history."""
    active = [s for s in servers
              if any((s.alert_state or {}).get(f"{k}_since") for k in _METRIC_AVG_KINDS)]
    out: dict[int, list[tuple[float, dict[str, float]]]] = {}
    if not active:
        return out
    backup_ids = set()
    for s in active:
        with report_data.apart(s, _SERVER_STAGE):
            if _bsrv_role(s.last_report or {}, s) or bsrv_mirror.is_mirror(s):
                backup_ids.add(s.id)
    rows = await session.execute(
        select(ServerMetric.server_id, ServerMetric.ts, ServerMetric.cpu_percent, ServerMetric.cpu_iowait, ServerMetric.mem_percent,
               ServerMetric.cpu_temp, ServerMetric.conntrack_count, ServerMetric.conntrack_max,
               ServerMetric.disk_devs)
        .where(ServerMetric.server_id.in_([s.id for s in active]), ServerMetric.ts >= now - timedelta(seconds=_METRIC_AVG_S))
        .order_by(ServerMetric.ts))
    for sid, ts, cpu, iowait, mem, temp, ct, ctmax, devs in rows.all():
        v: dict[str, float] = {}
        if cpu is not None:
            v["cpu"] = _alert_cpu(cpu, iowait, sid in backup_ids)
        if mem is not None:
            v["mem"] = float(mem)
        if temp is not None:
            v["temp"] = float(temp)
        if ctmax:
            v["conntrack"] = float(ct or 0) / float(ctmax) * 100
        dt = [float(d["temp"]) for d in devs or [] if isinstance(d, dict) and d.get("temp") is not None]
        if dt:
            v["disktemp"] = max(dt)
        out.setdefault(sid, []).append((_aware(ts).timestamp(), v))
    return out


def metric_avg(hist: list[tuple[float, dict[str, float]]] | None, kind: str, since: str | None,
               now: datetime) -> dict | None:
    """Среднее вида kind с начала превышения, но не дальше получаса: {"v": значение, "min": за
    сколько минут}. None - превышения нет или истории за это время нет."""
    start = _parse_iso(since or "")
    if start is None:
        return None
    t0 = max(start.timestamp(), now.timestamp() - _METRIC_AVG_S)
    vals = [v[kind] for t, v in hist or [] if t >= t0 and v.get(kind) is not None]
    if not vals:
        return None
    return {"v": round(sum(vals) / len(vals)), "min": max(1, round((now.timestamp() - t0) / 60))}


async def web_error_window(session: AsyncSession, now: datetime, after: dict[int, datetime] | None = None
                           ) -> dict[int, tuple[float, float, int, dict, float]]:
    """{server_id: (запросов, ошибок 5xx, минут с данными, {ключ лога: {минута: ошибок}},
    ошибок не в счет)} за последние 15 минут. Три запроса на тик, а не по запросу на ноду.
    Разбивка по логам - чтобы вычесть заглушенные и посчитать минуты с ошибками без них.
    Минуты, где ошибки только на пробах (probe_only) или от выкладки (restart_blip), в
    разбивку не попадают, их ошибки идут отдельной суммой: ее вычитают из общего числа так
    же, как заглушенные.
    after - {server_id: отметка "починили"} (app/fixed.py): у этих серверов окно начинается с нее.
    Пустое окно - нули, а не пропуск: без ключа сборщик заморозил бы объявленный алерт"""
    since = now - _WEB_ERR_WINDOW
    out = await _web_window(session, since)
    for sid, at in (after or {}).items():
        if at > since:
            one = await _web_window(session, at, sid)
            out[sid] = one.get(sid) or (0.0, 0.0, 0, {}, 0.0)
    return out


async def _web_window(session: AsyncSession, since: datetime, sid_only: int | None = None
                      ) -> dict[int, tuple[float, float, int, dict, float]]:
    """Окно ошибок 5xx с since: всех серверов или одного (sid_only)."""
    one_m = [ServerMetric.server_id == sid_only] if sid_only is not None else []
    one_s = [WebErrorSample.server_id == sid_only] if sid_only is not None else []
    rows = await session.execute(
        select(ServerMetric.server_id, func.sum(ServerMetric.web_rpm),
               func.sum(ServerMetric.web_5xx), func.count())
        .where(ServerMetric.ts >= since, ServerMetric.web_5xx.is_not(None), *one_m)
        .group_by(ServerMetric.server_id)
    )
    deploys = await web_deploys(session, since)
    # Минуты с ошибками - по минутам helper'а (src_ts), а не по точкам истории: одна и та
    # же минута helper'а может попасть в две точки подряд.
    per: dict[int, dict[str, dict[int, int]]] = {}
    probes: dict[int, dict[tuple[str, int], int]] = {}
    samples = (await session.execute(
        select(WebErrorSample.server_id, WebErrorSample.label, WebErrorSample.log,
               WebErrorSample.src_ts, WebErrorSample.e5, WebErrorSample.paths, WebErrorSample.ups,
               WebErrorSample.ts)
        .where(WebErrorSample.ts >= since, WebErrorSample.e5 > 0, *one_s)
    )).all()
    by_sid: dict[int, list] = {}
    for sid, _label, _log, src, e5, _paths, ups, _ts in samples:
        by_sid.setdefault(sid, []).append((src, ups, e5))
    held = {sid: noep_held(rows) for sid, rows in by_sid.items()}
    for sid, label, log, src, e5, paths, ups, ts in samples:
        key = web_label_key(label or log)
        # Несколько логов с одним ключом (поды одного ingress-контроллера) в одну минуту
        # складываются: раньше последний затирал остальных
        if (probe_only(paths) or restart_blip(ups, e5, ts, deploys.get(sid))
                or noep_short(ups, e5, held[sid])):
            pk = probes.setdefault(sid, {})
            pk[(key, int(src))] = pk.get((key, int(src)), 0) + int(e5 or 0)
            continue
        pl = per.setdefault(sid, {}).setdefault(key, {})
        pl[int(src)] = pl.get(int(src), 0) + int(e5 or 0)
    return {sid: (float(t or 0), float(e or 0), int(n or 0), per.get(sid, {}),
                  float(sum((probes.get(sid) or {}).values())))
            for sid, t, e, n in rows}


def web_error_level(total: float, errs: float, points: int, threshold: float,
                    minutes: int | None = None) -> bool:
    """Пошли ли ошибки: окно набралось, ошибок больше случайных, их доля выше порога и шли
    они не одну-две минуты (minutes - минут с ошибками; None - не проверять)."""
    if not threshold or points < _WEB_ERR_MIN_POINTS or total <= 0:
        return False
    if minutes is not None and minutes < _WEB_ERR_MIN_MINUTES:
        return False
    return errs >= _WEB_ERR_MIN and errs / total * 100 >= threshold


def web_log_label(entry: dict) -> str:
    """Как назвать лог человеку: под kubernetes, контейнер с доменами в скобках, домены,
    имя контейнера или файла. Путь json-лога докера - это хеш, он ни о чем не говорит.

    Несколько доменов в одной подписи - это один лог: nginx пишет запросы всех своих
    server_name в общий access-лог, и разделить их по сайтам можно, только если в формате
    лога есть $host. Имя контейнера впереди объясняет, откуда такая группа. "+N", а не
    "и еще N": подпись попадает и в легенду графика английского интерфейса."""
    name = str(entry.get("name") or "")
    sites = [str(x) for x in (entry.get("sites") if isinstance(entry.get("sites"), list) else []) if x]
    if "/" in name:
        # под kubernetes - по контроллеру (имя пода меняется с каждым выкатом), с
        # доменами из его nginx, если helper их нашел (у ingress-nginx - хосты Ingress)
        name = _pod_controller(name)
        if not sites:
            return name
    if sites:
        doms = ", ".join(sites[:2]) + (f" +{len(sites) - 2}" if len(sites) > 2 else "")
        return f"{name} ({doms})" if name else doms
    return name or str(entry.get("log") or "?").split("/")[-1]


def web_label_key(label: str) -> str:
    """По чему сводить записи одного лога. Ключ лога у контейнера менялся (путь json-лога
    до хелпера 0.13, docker:имя после), подпись тоже ("домены и еще N" раньше, "контейнер
    (домены +N)" теперь), и один nginx показывался двумя строками. Общее у них - домены."""
    s = label.strip()
    m = re.fullmatch(r"([^()]*) \((.+)\)", s)
    head = m.group(1) if m else s
    # Под kubernetes - по его контроллеру: имя пода меняется при каждом выкате
    # (ns/app-5c67cd68dd-djg5j), и без этого строки одного деплоймента множились, а
    # заглушенный лог снова начинал алертить после первого же рестарта. Домены пода
    # (хосты Ingress у ingress-nginx) в ключ не идут: их список меняется чаще.
    if "/" in head:
        return _pod_controller(head)
    if m:
        s = m.group(2)
    return re.sub(r" и ещё (\d+)$", r" +\1", s)


_K8S_RAND = "[bcdfghjklmnpqrstvwxz2456789]"


def _pod_controller(name: str) -> str:
    """ns/app-5c67cd68dd-djg5j -> ns/app. Хвосты пода kubernetes берет из алфавита без
    гласных, поэтому живые слова (ns/web-12345, ns/postgres-0) не срезаются."""
    m = re.fullmatch(rf"([a-z0-9.-]+/.+?)(?:-{_K8S_RAND}{{6,10}})?-{_K8S_RAND}{{5}}", name.strip())
    return m.group(1) if m else name.strip()

# Заглушить 5xx одного лога (домена): ключ web_5xx:<ключ лога> в alert_snoozes (на время)
# или alert_mutes (насовсем). Заглушенный лог выпадает из расчета: ошибки прочих логов
# ноды алертят как раньше. Так боты, которым приложение отдает 500 на robots.txt, не
# держат в тишине весь сервер.
_WEB_MUTE_PREFIX = "web_5xx:"


def web_muted_keys(s: Server, now: datetime) -> set[str]:
    """Ключи логов, по которым 5xx сейчас не алертят."""
    keys = {m[len(_WEB_MUTE_PREFIX):] for m in (s.alert_mutes or []) if m.startswith(_WEB_MUTE_PREFIX)}
    for k, until in (s.alert_snoozes or {}).items():
        u = _parse_iso(until)
        if k.startswith(_WEB_MUTE_PREFIX) and u is not None and u > now:
            keys.add(k[len(_WEB_MUTE_PREFIX):])
    return keys


def web_breakdown(extras: dict | None, now: datetime, clock_unix: float = 0,
                  top: int = 5) -> tuple[list | None, list | None]:
    """Для графиков стеком: самые нагруженные логи минуты и ошибки 5xx по кодам (сумма
    по всем логам). (None, None), если блока нет или он протух."""
    if web_rate_total(extras, now, clock_unix) is None:
        return None, None
    logs = ((extras or {}).get("web-rate") or {}).get("logs")
    logs = [x for x in logs if isinstance(x, dict)] if isinstance(logs, list) else []
    # Полоса графика - по подписи, и одинаковые подписи складываются. Поды одного
    # деплоймента - одна полоса (имя пода меняется с каждым выкатом, и полоса менялась бы
    # вместе с ним), два контейнера одного приложения Coolify - тоже.
    agg: dict[str, list[int]] = {}
    for x in logs:
        name = web_log_label(x)
        if "/" in name and "(" not in name:
            name = web_label_key(name)
        rpm, e5 = int(_num(x.get("rpm"))), int(_num(x.get("e5")))
        # Общий лог нескольких сайтов, у которого helper (0.21) разложил поток по доменам
        # (в формате есть $host): полоса на каждый сайт. Что не разложилось - под подписью лога.
        for h in (x.get("hosts") if isinstance(x.get("hosts"), list) else []):
            if not isinstance(h, dict) or not h.get("h") or h.get("h") == "-":
                continue
            hr, he = int(_num(h.get("rpm"))), int(_num(h.get("e5")))
            slot = agg.setdefault(str(h["h"])[:120], [0, 0])
            slot[0] += hr
            slot[1] += he
            rpm, e5 = rpm - hr, e5 - he
        if rpm <= 0 and e5 <= 0 and x.get("hosts"):
            continue
        slot = agg.setdefault(name[:120], [0, 0])
        slot[0] += max(rpm, 0)
        slot[1] += max(e5, 0)
    busiest = sorted(((k, r, e) for k, (r, e) in agg.items() if r > 0), key=lambda t: -t[1])
    tops = [{"k": k, "r": r, "e": e} for k, r, e in busiest[:top]]
    codes: dict[str, float] = {}
    for x in logs:
        e5 = int(_num(x.get("e5")))
        if e5 <= 0:
            continue
        c5 = x.get("c5") if isinstance(x.get("c5"), dict) else {}
        got = sum(int(_num(n)) for n in c5.values())
        if got <= 0:  # хелпер до 0.12 кодов не присылает
            codes["5xx"] = codes.get("5xx", 0) + e5
            continue
        # На большом потоке helper считает выборку и домножает число ошибок, а коды - нет
        # (они про то, какие ошибки). Растягиваем коды до числа ошибок, иначе полосы по
        # кодам не доставали бы до общей линии.
        for c, n in c5.items():
            codes[str(c)] = codes.get(str(c), 0) + int(_num(n)) * e5 / got
    return tops, [{"c": c, "n": round(n, 1)} for c, n in sorted(codes.items())]


# Ошибки кончились - но это ещё не отбой. У web-a 5xx шли пачками: 15 минут
# есть, 15 нет, и за 45 минут пришло две пары «ошибки - снова в норме». Отбой только
# после часа подряд ниже порога: пачки внутри часа - это одна история, а не четыре.
_WEB_ERR_CLEAR = timedelta(hours=1)


async def web_error_where(session: AsyncSession, server_id: int, now: datetime,
                          muted: set[str] | frozenset = frozenset()) -> dict:
    """Где ошибки за окно алерта: логи по убыванию, коды, частые пути. Берём из минут с
    ошибками, а не из последнего отчёта: ошибки могли кончиться минуту назад, а за
    окно их было сорок, и алерт без «где» (так было в первом сообщении) бесполезен."""
    rows = list(await session.scalars(
        select(WebErrorSample).where(WebErrorSample.server_id == server_id,
                                     WebErrorSample.ts >= now - _WEB_ERR_WINDOW)
    ))
    deploys = (await web_deploys(session, now - _WEB_ERR_WINDOW, server_id)).get(server_id)
    held = noep_held((r.src_ts, getattr(r, "ups", None), r.e5) for r in rows)
    by_log: dict[str, list] = {}
    codes: dict[str, int] = {}
    paths: dict[str, int] = {}
    hosts: dict[str, int] = {}
    ups: dict = {}  # почему 502/504: до какого upstream nginx не достучался (helper 0.26)
    ups_by_log: dict = {}
    hosts_by_log: dict = {}  # те же домены по логам: в коротком алерте - сайты именно его лога
    for r in sorted(rows, key=lambda x: x.ts):
        if web_label_key(r.label or r.log) in muted:
            continue  # заглушенный лог: про него не пишем, даже если он и шумит
        if probe_only(r.paths):
            continue  # минута, где 500 только сканерам: в алерт она не входит
        if restart_blip(getattr(r, "ups", None), r.e5, r.ts, deploys):
            continue  # секунды выкладки контейнера: тоже не сбой
        if noep_short(getattr(r, "ups", None), r.e5, held):
            continue  # сервис без подов пару минут: выкатка
        acc = by_log.setdefault(web_label_key(r.label or r.log), [r.label, 0])
        acc[0] = r.label or acc[0]  # подпись - самая свежая
        acc[1] += int(r.e5 or 0)
        for c, n in (r.codes or {}).items():
            codes[str(c)] = codes.get(str(c), 0) + int(n or 0)
        for it in (r.paths or []):
            if isinstance(it, dict) and it.get("p"):
                paths[str(it["p"])] = paths.get(str(it["p"]), 0) + int(it.get("n") or 0)
        for it in (r.hosts or []):
            if isinstance(it, dict) and it.get("h") and it.get("h") != "-":
                hosts[str(it["h"])] = hosts.get(str(it["h"]), 0) + int(it.get("n") or 0)
                mine = hosts_by_log.setdefault(web_label_key(r.label or r.log), {})
                mine[str(it["h"])] = mine.get(str(it["h"]), 0) + int(it.get("n") or 0)
        web_upstream.add(ups, getattr(r, "ups", None))
        web_upstream.add(ups_by_log.setdefault(web_label_key(r.label or r.log), {}), getattr(r, "ups", None))
    logs = sorted(by_log.values(), key=lambda x: -x[1])
    return {"logs": logs, "codes": codes, "paths": paths, "hosts": hosts, "ups": ups,
            "ups_by_log": {label: ups_by_log[key] for key, (label, _) in by_log.items()},
            "hosts_by_log": {label: hosts_by_log.get(key, {}) for key, (label, _) in by_log.items()}}


def _where_label(label: str) -> str:
    """Подпись лога для "больше всего". У ingress-контроллера в скобках первые хосты из всех его
    Ingress - не те, что падают: 27.10.2026 503 отдавал новый сервис, а в алерте стояли два
    соседних сайта. Домены пода с несколькими сайтами не пишем, какой сервис - скажет "почему"."""
    m = re.fullmatch(r"([^()]*/[^()]*) \((.+)\)", str(label or ""))
    return m.group(1) if m and ("," in m.group(2) or " +" in m.group(2)) else str(label or "")


def _where_log(where: dict, label, routes) -> str:
    """Лог в "больше всего": подпись, а у пода без своих доменов - сайты маршрутов кластера к его
    сервису, те же, что в коротком алерте (srv_short.route_sites): "shop-prod/web-7d9f8b6c5d-x2kqz
    (shop.example.test, www.shop.example.test)"."""
    sites = srv_short.route_sites(str(label or ""), srv_short.log_hosts(where, label), routes)
    return f"{_where_label(label)} ({sites})" if sites else _where_label(label)


def web_where_text(where: dict, routes=None) -> str:
    """"Больше всего: nginx (form.shop.example, mobile.shop.example +2) - 41. Коды: 502 - 30, 504 - 11. Чаще всего
    падает: /api/v1/form - 38.» Каждый кусок - только если данные есть: коды и пути
    шлёт helper с 0.12. routes - kube.route_hosts отчета (агент 2.79): домены пода без своих."""
    out = []
    logs = [x for x in where.get("logs") or [] if x[1] > 0]
    if logs:
        top = ", ".join(f"{_where_log(where, label, routes)} - {n}" for label, n in logs[:2])
        more = f" и ещё {len(logs) - 2} лог(а)" if len(logs) > 2 else ""
        out.append(f"больше всего: {top}{more}")
    # общий лог нескольких сайтов, разложенный по доменам (helper 0.21): какой сайт падает
    hosts = sorted((where.get("hosts") or {}).items(), key=lambda kv: -kv[1])
    if hosts:
        out.append("по доменам: " + ", ".join(f"{h} - {n}" for h, n in hosts[:3]))
    codes = sorted((where.get("codes") or {}).items(), key=lambda kv: -kv[1])
    if codes:
        out.append("коды: " + ", ".join(f"{c} - {n}" for c, n in codes[:4]))
    # почему 502/504 (helper 0.26): за причиной больше не надо идти в error-лог на сервер
    why = web_upstream.text(where.get("ups") or {})
    if why:
        out.append(("почему: " if web_upstream.main_cause(where) else "в журнале nginx: ") + why)
    paths = sorted((where.get("paths") or {}).items(), key=lambda kv: -kv[1])
    if paths:
        out.append("чаще всего падает: " + ", ".join(f"{p} - {n}" for p, n in paths[:2]))
    return ". " + ". ".join(s[0].upper() + s[1:] for s in out) if out else ""


def _flapping(s: Server, st: dict, now: datetime, apply, note: list, url: str = "") -> bool:
    """True, если про это переключение писать НЕ нужно. Побочно ведёт счётчик и,
    один раз на серию, кладёт в note сообщение о нестабильности.

    url приходит ПАРАМЕТРОМ: srv_url — вложенная функция цикла алертов, отсюда она не
    видна. Обращение к ней по имени роняло весь проход NameError'ом ровно на пороге
    _FLAP_LIMIT, и панель переставала слать любые серверные алерты."""
    if st.get("flap_muted"):
        # серия уже заглушена: каждое переключение отодвигает ее конец (как у метрик, _flap_metric).
        # Раньше счет шел заново через 30 минут от начала серии, и посреди мигания уходили обычные
        # "недоступен" и "снова на связи", а "стабильна" - пока нода еще мигала
        apply(s.id, "flap_last", now.isoformat())
        return True
    first = _parse_iso(st.get("flap_since") or "") or now
    cnt = int(st.get("flap_count", 0))
    if (now - first).total_seconds() > _FLAP_WINDOW:  # окно истекло — считаем заново
        first, cnt = now, 0
    cnt += 1
    apply(s.id, "flap_since", first.isoformat())
    apply(s.id, "flap_count", cnt)
    apply(s.id, "flap_last", now.isoformat())  # окно отбоя "стабильна" - от последнего переключения
    if cnt < _FLAP_LIMIT:
        return False  # редкие переключения — обычные алерты, всё как раньше
    if not st.get("flap_muted"):
        apply(s.id, "flap_muted", 1)
        note.append(_flap_event(
            _server_alert_text(
                "offline", s.name,
                f"связь нестабильна: {cnt} обрыва(ов) за {_FLAP_WINDOW // 60} мин — "
                "дальше молчу, пока не устаканится",
                url, group=s.group_name or "", level=2,
                short=("Связь то есть, то нет", ["молчу, пока не утихнет"]),
            ), s, "offline", first, now))
    return True


def _flap_event(msg: alerts.Msg, s: Server, key: str, first: datetime, now: datetime) -> alerts.Msg:
    """Сообщение о мигании - разовое событие потока вида, а не его срабатывание: иначе обычный алерт
    после серии (нода легла и лежит, метрика застряла выше порога) поток счел бы повтором того же
    срабатывания и не доставил"""
    msg.notice = {"stream": f"server:{s.id}:{key}", "phase": "event", "observed_at": now.isoformat(),
                  "source_id": s.id, "members": [], "level": 1, "occurrence": f"flap:{first.isoformat()}"}
    return msg



async def _fill_swing(session_factory, s: Server, st: dict, key: str,
                      now: datetime) -> tuple[float, float] | None:
    """От и до скольких ходило заполнение худшего раздела с начала серии заходов - для текста
    "диск скачет 61-88%". Только при заходе, который может стать сообщением про мигание."""
    if st.get(f"flap_{key}_muted"):
        return None
    first = _parse_iso(st.get(f"flap_{key}_since") or "")
    if first is None or (now - first).total_seconds() > _FLAP_METRIC_WINDOW:
        return None
    try:
        async with session_factory() as ses:
            rows = (await ses.execute(select(ServerMetric.disks).where(
                ServerMetric.server_id == s.id, ServerMetric.ts >= first - timedelta(hours=1)))).scalars().all()
    except Exception:
        log.warning("не собрал размах заполнения %s", s.name, exc_info=True)
        return None
    f = "pct" if key == "disk" else "ipct"
    vals = [max(v) for v in ([float(d[f]) for d in ds or [] if isinstance(d, dict) and d.get(f) is not None]
                             for ds in rows) if v]
    return (min(vals), max(vals)) if vals else None


def _flap_metric(s: Server, st: dict, now: datetime, apply, note: list, url: str,
                 key: str, title: str, swing: tuple[float, float] | None = None,
                 ctx: dict | None = None) -> bool:
    """True, если про это срабатывание писать НЕ нужно: метрика ходит вокруг порога.
    Устроено как гаситель мигания у обрывов связи, но окно длиннее: с выдержкой в
    15 минут один и тот же порог чаще раза в пару часов не пересечь. Пока серия заглушена,
    каждый заход отодвигает ее конец ("_last"): отбой мигания - после окна без заходов, иначе
    метрика, которая скачет весь день, раз в 6 ч получала "снова в норме" и новую серию.
    swing - от и до сколько ходило значение за окно (для диска: "скачет 61-88%")."""
    pre = f"flap_{key}"
    if st.get(f"{pre}_muted"):
        apply(s.id, f"{pre}_last", now.isoformat())
        return True
    first = _parse_iso(st.get(f"{pre}_since") or "") or now
    cnt = int(st.get(f"{pre}_count", 0))
    if (now - first).total_seconds() > _FLAP_METRIC_WINDOW:  # окно истекло - считаем заново
        first, cnt = now, 0
    cnt += 1
    apply(s.id, f"{pre}_since", first.isoformat())
    apply(s.id, f"{pre}_count", cnt)
    apply(s.id, f"{pre}_last", now.isoformat())
    if cnt < _FLAP_METRIC_LIMIT_OF.get(key, _FLAP_METRIC_LIMIT):
        return False
    apply(s.id, f"{pre}_muted", 1)
    if key in ("disk", "inode"):
        what = "диск" if key == "disk" else "inode"
        rng = f" {round(swing[0])}-{round(swing[1])}%" if swing and round(swing[1]) > round(swing[0]) else ""
        text = (f"{what} скачет{rng}: {cnt}-й заход за порог за {_FLAP_METRIC_WINDOW // 3600} ч\n"
                "↳ похоже на временные файлы (сборки, образы, дампы). Дальше молчу, пока не успокоится, "
                "критичное или быстрое заполнение придет сразу")
    else:
        text = (f"{title} ходит вокруг порога: {cnt} срабатывания за "
                f"{_FLAP_METRIC_WINDOW // 3600} ч - дальше молчу, пока не устаканится")
    # В чат - текущий раздел и порог; подробности подавления повторов - в историю.
    rng = (f", {round(swing[0])}-{round(swing[1])}%" if key in ("disk", "inode") and swing
           and round(swing[1]) > round(swing[0]) else "")
    short = (f"{'Диск' if key == 'disk' else 'Inode' if key == 'inode' else title} скачет около порога{rng}",
             ["молчу, пока не утихнет"])
    if key == "disk" and ctx is not None:
        short = (f"Раздел {ctx.get('mount') or '?'}: занято {ctx['value']}%, порог {ctx['threshold']}%", [])
    note.append(_flap_event(_server_alert_text(key, s.name, text, url, group=s.group_name or "", short=short),
                            s, key, first, now))
    return True


# Очередь по порогу (вид queue): тревога, когда держится выше порога _QUEUE_HOLD_S, отбой - когда
# опустилась ниже _QUEUE_CLEAR от порога
_QUEUE_HOLD_S = 10 * 60
_QUEUE_CLEAR = 0.8


def queue_key(source: str, q: dict) -> str:
    """Ключ очереди: источник обязателен — на ноде бывает несколько инстансов
    RabbitMQ (dev/stage), и имена очередей в них совпадают."""
    vh = (q.get("vhost") or "/").strip()
    return f"{source}|{vh}/{q.get('name') or ''}"


def queue_depth(q: dict) -> int:
    """Глубина = неразобранные + взятые, но не подтверждённые: залипший консьюмер
    держит сообщения в unacked, и по одному ready проблема не видна."""
    return int(q.get("ready") or 0) + int(q.get("unacked") or 0)


def queue_threshold(s: Server, key: str) -> int:
    """Порог для очереди: переопределение важнее общего по ноде. 0 = не алертить."""
    over = s.queue_alert_over or {}
    if key in over:
        try:
            return max(int(over[key]), 0)
        except (TypeError, ValueError):
            return 0
    return max(int(s.queue_alert_depth or 0), 0)


def _fallback_rule(key: str) -> dict:
    """Правило для вида алерта, которого нет в реестре SERVER_ALERT_KINDS.

    Раньше отсутствие правила означало `continue` — новое условие, забытое в
    реестре, НИКОГДА не срабатывало, и заметить это можно было только по факту
    пропущенной аварии. Сырой текст в ленте виден сразу и чинится за минуту,
    а молчание не видно вообще — поэтому по умолчанию всё-таки шлём."""
    log.warning("алерт «%s» не описан в SERVER_ALERT_KINDS — шлём сырым текстом", key)
    return {
        "enabled": True,
        "text": key + ": {value} (порог {threshold})",
        "scope_type": "all",
        "scope": [],
    }


def db_health_problems(s: Server, rep: dict, now: datetime) -> list[tuple[int, str, str]]:
    """Проблемы баз; отказы в подключении (MySQL, dbstat-setup 0.11) у экземпляра, по которому уже горит
    алерт коннектов, не повторяем: та же беда, строка "занято N из M" о ней уже говорит"""
    dh = db_health.problems(rep, now, (s.alert_state or {}).get(db_health.DUMP_STATE))
    thr = getattr(s, "db_conn_alert_percent", 0) or 0
    worst = db_conn_worst(rep) if thr else None
    if worst is None or worst[0] < thr:
        return dh
    drop = f"{worst[1].get('engine')}:{worst[1].get('container') or ''}:conn"
    return [p for p in dh if p[2] != drop]


def db_conn_worst(rep: dict) -> tuple[float, dict] | None:
    """Самый нагруженный по коннектам движок ноды: (процент занятых, блок СУБД) или None."""
    worst = None
    for db in rep.get("db_stats") or []:
        limit = db.get("conn_max") or 0
        if limit <= 0:  # движок не отдал лимит — считать процент не из чего
            continue
        pct = (db.get("conn_used") or 0) / limit * 100
        if worst is None or pct > worst[0]:
            worst = (pct, db)
    return worst


def kube_warn_days(s: Server) -> list[int]:
    """Пороги сроков кластера в днях, от дальнего к ближнему; пусто - сроки не сторожим."""
    return sorted({int(d) for d in (s.kube_expiry_warn_days or []) if int(d) > 0}, reverse=True)


def kube_expiry_soon(rep: dict, warn_days: list[int], now: datetime,
                     s: Server | None = None) -> tuple[float, float, dict, int] | None:
    """Самый ранний срок кластера в пределах дальнего порога: (истекает, дней осталось,
    запись helper'а, сколько всего сроков в пределах порога) или None. Пункты с отметкой
    "не следить" (app/kube_expiry.py) не в счет."""
    soon, near = None, 0
    items = kube_expiry_mod.live(s, rep) if s is not None else [
        it for it in rep.get("kube_expiry") or [] if not kube_expiry_mod.unused(it, rep)]
    for it in items:
        exp = it.get("expires") or 0
        if exp <= 0:
            continue
        days = (exp - now.timestamp()) / 86400
        if days > warn_days[0]:
            continue
        near += 1
        if soon is None or exp < soon[0]:
            soon = (exp, days, it)
    return (*soon, near) if soon is not None else None


def kube_expiry_ctx(exp: float, days: float, it: dict, near: int) -> dict:
    """Контекст текста про истекающий срок: что, где, когда и что делать."""
    # К ближайшему, а не вниз: «через 4 дн.» при остатке 4 дня 23 часа —
    # формально верно и практически обман, до срока почти пять дней.
    left = round(days)
    phrase = (f"истекает через {left} дн." if left >= 1
              else "истекает сегодня" if days >= 0
              else f"ИСТЁК {abs(left) or 1} дн. назад")
    # Уточнение из хелпера показываем, только если его нет в самом пути:
    # у сертификата note — это имя файла, и «server.crt (server)» — шум.
    note, where = it.get("note") or "", it.get("where") or ""
    if note in ("tls.crt", "config"):
        note = ""  # «TLS-сертификат … (tls.crt)» — повтор самого себя
    if note and note not in where:
        where = f"{where} ({note})"
    kind = it.get("kind") or ""
    advice = _KUBE_ADVICE.get((kind, days < 0), "")
    # helper 0.3: TLS-секрет не указан ни в одном Ingress - скорее всего его просто забыли удалить.
    # С 0.4 такой (ссылок нет совсем) сюда не доходит: kube_expiry.live его не пропускает
    unused = kind == "secret-cert" and it.get("ingress") is False
    if unused:
        advice = "не используется ни одним ingress: удалите секрет или отметьте \"не следить\""
    return {
        "value": phrase,
        "what": _KUBE_KIND.get(kind, "срок"),
        "where": where,
        "advice": f" · {advice}" if advice else "",
        # не для текста, а для иконки: «истекает через 6 дн.» и «ИСТЁК» —
        # разные новости, и в ленте они должны различаться с первого взгляда
        "expired": days < 0,
        "days": days,
        "date": datetime.fromtimestamp(exp, tz=timezone.utc).strftime("%d.%m.%Y"),
        "more": f" (и ещё {near - 1} на этом сервере)" if near > 1 else "",
        "unused": unused,
        # пункт для кнопки "заглушить насовсем": отметка "не следить" именно у него
        "ikey": kube_expiry_mod.key(it),
    }


def flux_state(rep: dict) -> tuple[str, dict] | None:
    """Сломанный Flux: ("flux_down" или "flux_stale", контекст текста) или None."""
    broken = [f for f in (rep.get("flux") or [])
              if not f.get("ready") and (f.get("reason") or "") not in _FLUX_TRANSIENT]
    if not broken:
        return None
    # Корень, а не первый по алфавиту. Одна упавшая сборка тянет за собой все
    # зависимые, и те отвечают «DependencyNotReady» — это следствие. В ленте
    # висело именно оно, и инженеру приходилось самому искать, что же упало.
    roots = [f for f in broken if (f.get("reason") or "") != "DependencyNotReady"]
    waiting = len(broken) - len(roots)
    pool = roots or broken
    f = sorted(pool, key=lambda x: (x.get("kind") or "", x.get("where") or ""))[0]
    reason = f.get("reason") or "Ready=False"
    why, hint = _FLUX_REASON.get(reason, ("", ""))
    where = f.get("where") or ""
    ns, _, name = where.partition("/")
    # текст ошибки точнее reason: "проверьте секрет" при недоступном адресе увел бы не туда
    hint = _flux_msg_hint(f.get("message") or "") or hint
    if hint:
        # имена из отчета идут в команду kubectl: не похоже на имя Kubernetes - вместо него подсказка
        hint = hint.format(ns=ns if KUBE_NAME.fullmatch(ns) else "namespace", name=name if KUBE_NAME.fullmatch(name) else "имя")
    tail = []
    if len(pool) > 1:
        tail.append(f"ещё {len(pool) - 1} сломано")
    if waiting:
        tail.append(f"{waiting} ждут этого")
    ctx = {
        "what": f.get("kind") or "ресурс Flux",
        "where": where,
        # человеческая причина, а сырой reason — в скобках: по нему гуглят
        "reason": f"{why} ({reason})" if why else reason,
        "message": _flux_detail(f.get("message") or "") or "без пояснения",
        "more": f" [{', '.join(tail)}]" if tail else "",
    }
    # Упали только репозитории чартов, а все сборки и релизы в Ready: развернутое
    # работает на закешированном чарте, не придут лишь новые версии чартов. Это
    # предупреждение, а не "доставка встала": изменения из Git по-прежнему
    # применяются. Упавший GitRepository, наоборот, останавливает все выкаты.
    if all((x.get("kind") or "") == "HelmRepository" for x in broken):
        return "flux_stale", dict(ctx, hint=f"\n{hint}" if hint else "")
    return "flux_down", dict(ctx, hint=f"\n↳ {hint}" if hint else "")


def web_5xx_now(s: Server, web_err: tuple[float, float, int, dict, float] | None,
                now: datetime) -> tuple[bool, float, float, float] | None:
    """Пошли ли ошибки 5xx за окно в 15 минут: (да или нет, ошибок, запросов, порог %).
    Без заглушенных логов и ответов сканерам. None - порога нет или не по чему судить."""
    thr5 = float(getattr(s, "web_5xx_alert_percent", 0) or 0)
    if not thr5 or web_err is None:
        return None
    total, errs, points, per_log, probe_errs = web_err
    muted = web_muted_keys(s, now)
    if muted:
        errs = max(0.0, errs - sum(sum(m.values()) for k, m in per_log.items() if k in muted))
    # ответы сканерам на /.env, /@fs/ и подобное и секунды выкладки контейнера: сайт не сломан
    errs = max(0.0, errs - probe_errs)
    err_minutes = len({src for k, m in per_log.items() if k not in muted for src in m})
    return web_error_level(total, errs, points, thr5, err_minutes), errs, total, thr5


def dump_issues(rep: dict, now: datetime) -> tuple[list[str], str, list[str], int]:
    """Дампы СУБД так, как их видят алерты backup_dump и backup_dump_space: (сломанные, почему,
    пропущенные из-за места, % свободного). Упал сам бэкап - дампы не судим, это backup_failed."""
    bk = rep.get("backup") or {}
    # Keep configured dumps and their saved files intact. A graceful stop suspends
    # monitoring; a missing/crashed target and a subsequent restart do not.
    bk = {**bk, "dumps": [d for d in bk.get("dumps") or []
                          if not dump_paused(rep, d) and not unobserved.lost(d) - {"dir", "size_bytes", "keep"}]}
    failed = sorted(_dump_label(d) for d in bk.get("dumps", []) if d.get("error_ts"))
    error_reason = dump_error_reason(bk.get("dumps", []))
    from_systemd = bk.get("ts_source") == "systemd"
    # метрика без restic и таймера - следы старого бэкапа: дампы тогда сверяем по часам, как без
    # файлового бэкапа (одно правило с разделом "Бэкапы", app/backup_state.py)
    if backup_state.backup_alive(bk) and (bk.get("metric_present") or from_systemd):
        if backup_state.backup_failed(bk):
            return [], "", [], 0
        skipped, free = _dump_skipped(bk)
        return sorted(set(failed + _dump_problems(bk))), error_reason if failed else _DUMP_REASON_BACKUP, skipped, free
    if bk.get("dumps"):
        now_ts = now.timestamp()
        broken = sorted(_dump_label(d) for d in bk["dumps"] if dump_local_stale(d, now_ts))
        skipped, free = _dump_skipped(bk)
        return sorted(set(failed + broken)), error_reason if failed else _DUMP_REASON_LOCAL, skipped, free
    return [], "", [], 0


def _pending(cx: dict) -> bool:
    """Беда видна, но ее выдержка еще идет: общая (since) или своя у каждого юнита (eps)."""
    return bool(cx.get("since") or cx.get("eps"))


def _calm_resumed(st: dict, blind: frozenset[str], now: datetime) -> dict:
    """Выдержки отбоя видов, данные которых снова целые, сдвинутые на время паузы (<вид>_blind)."""
    out: dict = {}
    # agent_blind - сам алерт (app/uncollected.py), а не отметка паузы
    for token in [x for x in st if x.endswith("_blind") and st[x] and x[:-6] not in blind
                  and x[:-6] in settings_store.SERVER_ALERT_KINDS]:
        kind, since = token[:-6], _parse_iso(str(st[token])) or now
        out[token] = None

        def moved(v):
            at = _parse_iso(str(v or ""))
            return (at + (now - max(at, since))).isoformat() if at else v

        for key in (f"{kind}_cool", f"{kind}_calm"):
            if st.get(key):
                out[key] = moved(st[key])
        hold = st.get(f"{kind}_hold")
        if kind in _OWN_SETTLE and isinstance(hold, dict):  # у юнита [с какого момента, уровень]
            out[f"{kind}_hold"] = {n: [moved(v[0]), *v[1:]] if isinstance(v, list) and v else moved(v) for n, v in hold.items()}
    return out


def _server_conditions(s: Server, now: datetime,
                       web_err: tuple[float, float, int, dict, float] | None = None,
                       pod_names: dict[str, str] | None = None,
                       fill_hist: dict[str, list[tuple[float, float]]] | None = None,
                       metric_hist: list[tuple[float, dict[str, float]]] | None = None, *,
                       report_epoch: bool = False, report_fresh: bool = True,
                       notice_observed: bool = True) -> dict[str, tuple[int, dict]]:
    """Пороги сервера: ключ → (уровень, контекст для шаблона текста). Уровень 0 =
    норма; для диска 1=предупреждение(≥warn), 2=проблема(≥alert), 3=критично(≥crit).
    fill_hist - заполнение худшего раздела за последние минуты ({"disk"|"inode": [(unix, %)]},
    fill_history): по нему видно быстрое заполнение, которое алертит без выдержки.
    metric_hist - CPU, RAM, температуры и conntrack за полчаса (metric_history): из нее среднее,
    которое держит алерт (ctx["avg"]); None - не считать."""
    out: dict[str, tuple[int, dict]] = {}
    state = s.alert_state or {}
    seen = s.last_seen is not None
    online = seen and (now - _aware(s.last_seen)).total_seconds() <= max(
        s.offline_after_seconds, 30
    )
    if seen and not panel_just_started(now):
        # Оффлайн алертим только если сервер был на связи и замолчал. Первые минуты
        # после подъёма панели пропускаем: там «молчат» все, и это наша пауза, не их.
        #
        # ДЕБАУНС. Порог offline_after (120с) отвечает на вопрос «показывать ли ноду
        # серой в интерфейсе» — для алерта он слишком чуткий: нода с занятым каналом
        # (докер тянет образ, идёт бэкап) промахивается мимо пары отчётов и уходит в
        # ленту, через полминуты возвращается, и так по кругу. Живьём наблюдалось
        # 8 сообщений за 30 минут по одной ноде. Для АЛЕРТА молчание должно продержаться
        # ещё _OFFLINE_ALERT_EXTRA сверх порога.
        silent = (now - _aware(s.last_seen)).total_seconds()
        starve = mem_starve.on_edge(mem_starve.signs(s.last_report), state.get("pressure_res") == "thrash")
        alert_off = silent > max(s.offline_after_seconds, 30) + offline_extra(s, starve)
        # агент предупредил о штатной перезагрузке (app/going_down.py): сервер грузится, ждем его
        # до going_down.WAIT, а не обычную выдержку. Не вернулся - алерт, что не вернулся
        if alert_off and going_down.holds(s.last_report, now):
            alert_off = False
        gd = going_down.notice(s.last_report) if not online else None
        out["offline"] = (0 if online else (1 if alert_off else int(state.get("offline", 0))),
                          {"down": gd} if gd else {})

    # 0 = слать сразу (валидное значение!) → fallback на дефолт ТОЛЬКО при None
    _ss = getattr(s, "alert_sustain_seconds", None)
    sustain_s = _SUSTAIN_DEFAULT if _ss is None else max(int(_ss), 0)

    def sustain(key: str, breach: bool, ctx: dict, below: bool | None = None,
                cool_s: float | None = None, hold_s: float | None = None) -> None:
        """Пороговую метрику алертим лишь если превышение ДЕРЖИТСЯ ≥ sustain_s секунд
        (гасим кратковременные спайки). Момент начала «жарки» пишем в ctx["since"]
        (persist каждый тик); None = вернулось в норму / оффлайн → сброс.
        below - значение уже ниже линии снятия (порог минус _HYST). Пока алерт висит, а до
        линии не дошло, это все еще превышение; снимаем, когда ниже нее пробыло выдержку
        (ctx["cool"] - с какого момента). cool_s и hold_s - своя выдержка отбоя и срабатывания
        вместо общей."""
        alerted = below is not None and int(state.get(key, 0) or 0) >= 1
        cool = None
        if online and (breach or (alerted and not below)):
            since = state.get(f"{key}_since") or now.isoformat()
            started = _parse_iso(since)
            held = (now - started).total_seconds() if started else 0.0
            lvl = 1 if held >= (sustain_s if hold_s is None else hold_s) else 0
        elif online and alerted:
            started = _parse_iso(str(state.get(f"{key}_cool") or "")) or now
            if (now - started).total_seconds() < (sustain_s if cool_s is None else cool_s):
                since, lvl, cool = state.get(f"{key}_since"), 1, started.isoformat()
            else:
                # выдержка вышла, а уровень в состоянии держит общая выдержка отбоя (_SETTLE_S):
                # "_cool" не сбрасываем, иначе следующий тик начал бы выдержку заново и отбой не
                # пришел бы никогда
                since, lvl, cool = None, 0, started.isoformat()
        else:
            since, lvl = None, 0
        ctx["since"] = since
        if below is not None:
            ctx["cool"] = cool
        if key in _METRIC_AVG_KINDS and metric_hist is not None:
            ctx["avg"] = metric_avg(metric_hist, key, since, now)
        out[key] = (lvl, ctx)

    def sustain_lvl(key: str, lvl: int, ctx: dict, cool_s: float | None = None,
                    hold_s: float | None = None) -> None:
        """Как sustain, но с уровнем: худшая причина сейчас, если беда держится дольше выдержки.
        cool_s - отбой ушедшего алерта только после стольких секунд спокойствия: заходы внутри
        этого времени - одна история, уровень держится прежний. hold_s - своя выдержка срабатывания."""
        alerted = int(state.get(key, 0) or 0) if cool_s is not None else 0
        cool = None
        if lvl and online:
            since = state.get(f"{key}_since") or now.isoformat()
            started = _parse_iso(since)
            held = (now - started).total_seconds() if started else 0.0
            lvl = lvl if held >= (sustain_s if hold_s is None else hold_s) else 0
            if alerted and not lvl:
                lvl = alerted  # снова пошло внутри истории: уровень тот же, без нового сообщения
        elif online and alerted:
            started = _parse_iso(str(state.get(f"{key}_cool") or "")) or now
            if (now - started).total_seconds() < cool_s:
                since, lvl, cool = state.get(f"{key}_since"), alerted, started.isoformat()
            else:
                since, lvl, cool = None, 0, started.isoformat()  # как в sustain: "_cool" до отбоя
        else:
            since, lvl = None, 0
        ctx["since"] = since
        if cool_s is not None:
            ctx["cool"] = cool
        out[key] = (lvl, ctx)

    def sustain_hot(key: str, lvl: int, ctx: dict, levels: dict[str, int | None], term: float, why: str,
                    judge: Callable[[dict], None]) -> None:
        """Перегрев карт и дисков: "остыло" - только когда видно, что остыли те, кто грелся
        (unobserved.watch_hot). Кого-то из них не видно - алерт ждет, но не дольше term секунд: потом
        закрывается без отбоя, с причиной why. judge - обычный суд вида"""
        opened = int(state.get(key, 0) or 0)
        ctx["hot"] = unobserved.watch_hot(state.get(f"{key}_hot"), bool(opened), levels, now,
                                            state.get(f"{key}_hot_tick"))
        ctx["hot_tick"] = now.isoformat() if any((ctx["hot"] or {}).values()) else None
        wait, lost = unobserved.hot_unseen(ctx["hot"], now, term)
        if opened and not lvl and wait:
            out[key] = (opened, {**ctx, "items": [], "since": state.get(f"{key}_since"), "cool": None})
        elif opened and not lvl and lost:
            out[key] = (0, {**ctx, "hot": None, "hot_tick": None, "items": [], "since": None, "cool": None, "_unknown": why})
        else:
            judge(ctx)

    rep = s.last_report or {}
    blind = unobserved.kinds(rep, state, now)  # источник молчит: ни срабатываний, ни отбоев
    if rep.get("platform") == "windows" and (windows_services.names(s) or state.get("windows_service_sig")):
        out["windows_service"] = windows_services.conditions(s, now)
    backup_host = _bsrv_role(rep, s) or bsrv_mirror.is_mirror(s)
    cpu = rep.get("cpu_percent")
    if s.cpu_alert_percent and cpu is not None:
        cpu = _alert_cpu(cpu, rep.get("cpu_iowait"), backup_host)
        # cause заполняется в момент отправки (нужна история метрик), но в ctx он
        # обязан быть всегда: без него шаблон с {cause} не отрендерится
        sustain("cpu", cpu >= s.cpu_alert_percent,
                {"value": round(cpu), "threshold": s.cpu_alert_percent, "cause": "",
                 "cpu_without_iowait": backup_host},
                below=cpu < s.cpu_alert_percent - _HYST)
    if s.mem_alert_percent and rep.get("mem_total"):
        memp = rep.get("mem_used", 0) / rep["mem_total"] * 100
        sustain("mem", memp >= s.mem_alert_percent,
                {"value": round(memp), "threshold": s.mem_alert_percent, "cause": ""},
                below=memp < s.mem_alert_percent - _HYST)
    worst, worst_mount, backup_storage = _disk_fill_sample(s, now)
    disks = list(dfc.disk_inventory(rep.get("disks")))
    if disks or worst_mount or (state.get("disk") and backup_host):
        crit, prob, warn = _disk_crit(s), s.disk_alert_percent, s.disk_warn_percent
        only_crit = alert_mode.of(s) == alert_mode.CRITICAL

        def fill(key: str, value: float, ctx: dict, *, storage: bool = False,
                 mounts: list[tuple[float, str | None]] = ()) -> None:
            """Уровень по порогам сейчас -> уровень алерта: выдержка, гистерезис отбоя, критичное и
            быстрое заполнение без выдержки (app/fill_alert.py). Пока алерт висит, уровень не
            снижается, поэтому порог в тексте - по уровню алерта, а не по текущему значению.
            В режиме "только аварии" алерт был о критичном пороге, по нему и закрывается: иначе
            почистили с 97% до 85%, эпизод висел открытым, и о следующих 98% никто бы не узнал.
            mounts - все разделы: там же критичный раздел, о котором еще не говорили, - новая авария."""
            raw = _fill_raw(s, value)
            told = only_crit and int(state.get(key, 0) or 0) >= fill_alert.CRIT
            who, ctx["_who_low"] = state.get(f"{key}_who") or [], {}
            if told:
                # раздел, который надолго ушел ниже критичного, пока держится другой: заполнится снова -
                # новая авария. Выдержка та же, что у отбоя, иначе у порога алерт шел бы на каждый заход
                full, was_low = {m for p, m in mounts if p >= crit - fill_alert.HYST}, state.get(f"{key}_who_low") or {}
                low_at = {m: was_low.get(m) or now.isoformat() for m in who if m not in full}
                gone = {m for m, at in low_at.items() if (now - (_parse_iso(str(at)) or now)).total_seconds()
                        >= fill_alert.CALM_S + _SETTLE_S}
                if gone and set(who) - low_at.keys():
                    who = ctx["_who_left"] = [m for m in who if m not in gone]
                    low_at = {m: at for m, at in low_at.items() if m not in gone}
                ctx["_who_low"] = low_at
            new = [(p, m) for p, m in mounts if told and who and p >= crit and m and m not in who]
            if new:
                value, ctx["mount"] = max(new, key=lambda x: x[0])
                ctx.update(value=round(value), _new_mount=True, _notice_sig=[ctx["mount"]])
            low = float(crit) if told else _fill_low(s)
            step_value = value
            if (key == "disk" and backup_host and not raw
                    and state.get("disk_who") and ctx.get("mount") not in state["disk_who"]):
                step_value = 0
                ctx["value"] = None  # процент другого тома нельзя сравнивать с объявленным
            lvl, extra = fill_alert.step(state, key, step_value, raw, low, now, (fill_hist or {}).get(key))
            if told and not lvl and raw:
                # ниже критичного, но выше других порогов: в панели остается, выдержка для нее уже прошла
                extra["since"], ctx["_below_crit"] = state.get(f"{key}_since") or now.isoformat(), True
            thr = {3: crit, 2: prob, 1: warn}.get(lvl) or 0
            # raw - что на диске прямо сейчас: известным проблемам и закрытию подключения нужна
            # сама беда, а не алерт с выдержкой, иначе в выдержке отметка решила бы, что беда ушла
            ctx.update(threshold=max(90, thr) if storage and thr else thr,
                       level=lvl, since=extra["since"], cool=extra["cool"], fast=extra["fast"],
                       raw=raw)
            if key == "disk":
                ctx["severity"] = {3: "критично", 2: "проблема", 1: "предупреждение"}.get(lvl, "")
            out[key] = (lvl, ctx)

        fill("disk", worst, {"value": round(worst), "cause": "", "mount": worst_mount}, storage=backup_storage,
             mounts=[(p, m) for p, m, _b in _disk_fill_samples(s, now)])
        # Inode кончаются отдельно от места: миллионы мелких файлов (сессии PHP, кэш) забивают
        # ФС, когда df показывает свободные гигабайты, и ничего нового не создать. Пороги те
        # же, что у места. Считают агенты 2.15+, у btrfs inode нет вовсе.
        if ino := _inode_samples(rep):
            ipct, imount = max(ino, key=lambda x: x[0])
            fill("inode", ipct, {"value": round(ipct), "mount": imount, "cause": ""}, mounts=ino)
    temp = rep.get("cpu_temp")
    if s.temp_alert_c and temp is not None:
        sustain("temp", temp >= s.temp_alert_c,
                {"value": round(temp), "threshold": s.temp_alert_c})
    thr = rep.get("cpu_throttle")
    if thr is not None:  # только если сервер УМЕЕТ мерить троттлинг (на VM обычно нет)
        # Троттлинг алертим ТОЛЬКО когда он реально требует вмешательства:
        # процессор горячий И тормозит НЕСКОЛЬКО интервалов подряд (недоохлаждение).
        # Счётчик ядра дёргается и при 49-77°C на 4-10% CPU (наблюдалось) — это
        # микро-спайки на доли секунды, само-восстановление за тик; такое — шум,
        # не алерт. Гейт по t° отсекает «холодный» троттлинг, стрик — одиночные пики.
        tnow = rep.get("cpu_temp")
        real = thr > 0 and (tnow is None or tnow >= _THROTTLE_TEMP_FLOOR)
        prev_streak = int(state.get("throttle_streak", 0))
        streak = prev_streak + 1 if real else 0
        alerted = int(state.get("throttle", 0) or 0) >= 1
        cool = None
        if streak >= _THROTTLE_MIN_STREAK or (alerted and real):
            lvl = 1
        elif alerted:
            # объявленный троттлинг снимаем после _THROTTLE_CALM_S спокойствия ("_cool" - с какого момента)
            started = _parse_iso(str(state.get("throttle_cool") or "")) or now
            calm = (now - started).total_seconds() >= _THROTTLE_CALM_S
            lvl, cool = (0 if calm else 1), started.isoformat()  # "_cool" до отбоя, как в sustain
        else:
            lvl = 0
        out["throttle"] = (lvl, {"value": round(thr), "streak": streak, "cool": cool})
    # Частота CPU занижена (см. _CPU_CAP_LOAD): не зависит ни от счетчика троттлинга, ни от
    # температуры - при урезанном питании оба молчат. Пик ноды - в ctx["peak"], его пишет цикл
    # алертов. Только что выученный пик и есть текущая частота: алерта до пика не бывает.
    # Загрузка - без iowait: ждущие диска ядра простаивают на минимальной частоте законно
    cap_f, cap_load = rep.get("cpu_freq"), rep.get("cpu_percent")
    if isinstance(cap_f, (int, float)) and cap_f > 0 and isinstance(cap_load, (int, float)):
        cap_on = int(state.get("cpu_cap", 0) or 0) >= 1
        cap_peak = _cpu_cap_peak(state.get("cpu_cap_peak"), float(cap_f), now, hold=cap_on)
        cap_busy = cap_load - (rep.get("cpu_iowait") or 0)
        cap_low = cap_f <= _CPU_CAP_RATIO * cap_peak["mhz"]
        # "_cool" - с какого момента после алерта частота уже поднималась. Отбой ведет общая выдержка
        # (_SETTLE_S): урезали снова внутри нее - уровень в состоянии еще 1, алерт не снимается
        cap_since, cap_cool, cap_lvl = None, None, 0
        if online and cap_busy >= _CPU_CAP_LOAD and cap_low:
            cap_since = state.get("cpu_cap_since") or now.isoformat()
            held = (now - (_parse_iso(cap_since) or now)).total_seconds()
            # алерт уже есть - та же история, без новой выдержки
            cap_lvl = 1 if cap_on or held >= _CPU_CAP_HOLD_S else 0
        elif online and cap_on and not cap_low:
            cap_cool = state.get("cpu_cap_cool") or now.isoformat()
        elif online and cap_on and not state.get("cpu_cap_cool"):
            # Простой при урезанной частоте от простоя на исправном железе не отличить: держим, пока
            # частота хоть раз не поднимется. "Частота восстановилась" без этого было бы неправдой
            cap_since, cap_lvl = state.get("cpu_cap_since"), 1
        elif online and cap_on:
            cap_cool = state.get("cpu_cap_cool")  # частота уже поднималась: простой после - не беда
        cap_from = _parse_iso(str(cap_since or ""))
        out["cpu_cap"] = (cap_lvl, {
            "value": round(cap_f), "max": round(cap_peak["mhz"]), "cpu": round(cap_busy), "since": cap_since,
            "cool": cap_cool, "minutes": int((now - cap_from).total_seconds() // 60) if cap_from else 0,
            "peak": cap_peak})
    ctmax = rep.get("conntrack_max") or 0
    if s.conntrack_alert_percent and ctmax > 0:  # только если conntrack есть
        fill = (rep.get("conntrack_count") or 0) / ctmax * 100
        sustain("conntrack", fill >= s.conntrack_alert_percent,
                {"value": round(fill), "threshold": s.conntrack_alert_percent})

    # Коннекты СУБД. Слоты кончаются задолго до того, как что-то заметно по CPU или
    # памяти самой базы: она жива, отвечает, метрики зелёные — а приложение уже
    # получает «sorry, too many clients already». Берём САМЫЙ нагруженный движок ноды:
    # алерт на сервер один, а инстансов на нём бывает несколько, и молчать из-за того,
    # что второй свободен, нельзя. Дебаунс общий (sustain): всплеск коннектов на один
    # интервал — обычное дело у пулеров, инцидент — только удержание.
    if s.db_conn_alert_percent:
        worst = db_conn_worst(rep)
        if worst is not None:
            pct, db = worst
            name = db.get("container") or db.get("engine") or "СУБД"
            sustain("db_conn", pct >= s.db_conn_alert_percent, {
                "value": round(pct),
                "threshold": s.db_conn_alert_percent,
                "engine": name,
                "used": db.get("conn_used") or 0,
                "limit": db.get("conn_max") or 0,
            })
    # Сроки Kubernetes и Flux. Отдельный класс отказов: он не проявляется ни ростом
    # метрик, ни падением подов. Истёкший токен Flux просто перестаёт привозить новое —
    # запущенное продолжает работать, дашборды остаются зелёными, и пропажу замечают
    # через дни, по недоехавшей выкатке. Сертификаты control-plane отказывают резче, но
    # так же без предупреждения. Берём САМЫЙ ранний срок: алерт на сервер один, а
    # датируемых сущностей на ноде десятки.
    warn_days = kube_warn_days(s)
    if warn_days:
        soon = kube_expiry_soon(rep, warn_days, now, s)
        if soon is not None:
            days = soon[1]
            sustain("kube_expiry", True, kube_expiry_ctx(*soon))
            # Уровень - сколько порогов пройдено, и истекший сверх них: за 7 дней, за
            # 1 день и в день истечения - по сообщению. Раньше было одно, за две недели,
            # и к сроку о нем успевали забыть.
            lvl, ctx = out["kube_expiry"]
            ctx["kinds"] = kube_expiry_mod.near_kinds(
                s, rep, now.timestamp() + warn_days[0] * 86400, state.get("kube_expiry_kinds"))
            if lvl:
                ctx["level"] = sum(1 for d in warn_days if days <= d) + (1 if days < 0 else 0)
                out["kube_expiry"] = (ctx["level"], ctx)
        elif state.get("kube_expiry"):
            # срок пропал, потому что секреты не читаются, - это не "все в порядке"
            sustain("kube_expiry", False, kube_expiry_mod.quiet_ctx(rep, state.get("kube_expiry_kinds"), now))
        else:
            sustain("kube_expiry", False, {"kinds": []})

    # В чат попадает устойчивый отказ конкретного ресурса, а не короткий retry.
    # Unknown прерывает pending, но не доказывает восстановление объявленного.
    flux_items = rep.get("flux")
    if "flux_down" in blind and isinstance(flux_items, list):
        # ресурс, о котором не судить, - как непрочитанный: остальные открываются и закрываются сами
        flux_items = [None if unobserved.lost(f) - {"message"} else f for f in flux_items]
        flux_items += [None] * unobserved.nameless(rep, "flux", "kind", "where")
    if flux_items is not None or state.get("flux_down") or state.get("flux_stale") \
            or state.get("flux_down_eps") or state.get("flux_stale_eps"):
        for key, helm_only, hold in (("flux_down", False, flux_notice.DOWN_HOLD),
                                     ("flux_stale", True, flux_notice.STALE_HOLD)):
            inventory = ([f for f in flux_items if not isinstance(f, dict)
                          or (f.get("kind") == "HelmRepository") == helm_only]
                         if isinstance(flux_items, list) else None)
            cx = flux_notice.step(state.get(f"{key}_eps"), inventory, now, hold_seconds=max(hold, sustain_s),
                                  observed=online and report_fresh and notice_observed, reset=report_epoch,
                                  sample_at=flux_notice.snapshot_at(rep), clock=rep.get("clock_unix"))
            roots = [f for f in inventory or [] if isinstance(f, dict) and f.get("ready") is False
                     and (f.get("reason") is None or isinstance(f.get("reason"), str))
                     and f.get("reason") not in flux_notice.TRANSIENT | {"DependencyNotReady"}]
            if roots:
                cx["items"] = [f for f in cx["items"] if f.get("reason") != "DependencyNotReady"]
                cx["sig"] = [flux_notice.identity(f) for f in cx["items"]]
                cx["_complete"] = cx["_complete"] and bool(cx["items"])
            display = list(cx["items"] or inventory or [])
            if cx["items"]:
                display += [f for f in inventory or [] if isinstance(f, dict)
                            and f.get("reason") == "DependencyNotReady" and f not in display]
            display = [f for f in display if isinstance(f, dict)
                       and isinstance(f.get("kind"), str) and isinstance(f.get("where"), str)
                       and type(f.get("ready")) is bool]
            fx = flux_state({"flux": [{**f, "reason": str(f.get("reason") or ""),
                                       "message": str(f.get("message") or "")} for f in display]})
            out[key] = (int(bool(cx["items"])), {**(fx[1] if fx else {}), **cx, "_flux_notice": True})
        if out["flux_down"][1]["raw"]:
            # Пока Git/выкат сломан, сбой репозитория чартов не отдельная новость.
            out["flux_stale"] = (0, {**out["flux_stale"][1], "_complete": False})

    # Пошли ошибки 5xx. Выдержка тут - само окно в 15 минут, поэтому уровень ставим сразу,
    # без sustain: иначе к окну добавились бы ещё 15 минут ожидания.
    w5 = web_5xx_now(s, web_err, now) if online else None
    if w5 is not None:
        bad5, errs, total, thr5 = w5
        # Отбой - только после часа подряд без превышения (_WEB_ERR_CLEAR): пачки ошибок
        # внутри часа остаются одной историей. «since» здесь - с какого момента чисто.
        lvl5, since5 = (1, None) if bad5 else (0, None)
        if not bad5 and int(state.get("web_5xx", 0)) > 0:
            since5 = state.get("web_5xx_since") or now.isoformat()
            clean_from = _parse_iso(since5)
            if clean_from is None or now - clean_from < _WEB_ERR_CLEAR:
                lvl5 = 1
        out["web_5xx"] = (lvl5, {
            "value": f"{errs / total * 100:.2f}" if total else "0",
            "errs": int(errs), "total": int(total),
            "where": "",  # заполняется при отправке: нужна история минут с ошибками
            "threshold": thr5, "since": since5,
        })

    # Поды, которые контроллер обязан держать живыми. Повод - k8s-b 23.09.2026:
    # ClickHouse (нет секрета) и PostgreSQL (нет сертификата) лежали по семь часов, и
    # панель об этом не сказала ни разу: в «Кубере» их видно, только если открыть.
    # Шума не будет: по парку в 26 нод таких подов было ровно четыре, все на этой ноде.
    kube = rep.get("kube") or {}
    if online and kube_pods_unknown(rep):
        # список подов не прочитан: не "все поды работают", открытый алерт ждет
        out["kube_pod"] = (0, {"pods": "", "n": 0, "items": [], "sig": [], "parts": [], "sep": ", ",
                               "_news_field": "pods", "_complete": False})
    elif online and kube.get("access") and ("pods" not in kube or podnames.inventory_known(kube)):
        # заглушенные поштучно (кнопкой под алертом): kube_pod:<ns>/<ворклоад>
        pm = item_mutes(s, now, "kube_pod:")
        # новая ревизия, пока рядом работает прошлая, - идет выкатка, сервис жив: ждем час
        # (restarts.rollout_hold), зависшая выкатка придет алертом после
        ph = srv_restarts.rollout_hold(s, now)
        bad_pods = [p for p in kube_bad_pods(rep) if pod_item(p) not in pm and pod_ref(p) not in ph]
        # sig - ворклоады (ns/имя, как у заглушки): второй под, упавший при открытом алерте, - новость
        sustain("kube_pod", bool(bad_pods),
                {"pods": bad_pods_text(bad_pods), "n": len(bad_pods),
                 "items": [{**p, "key": pod_item(p)} for p in bad_pods],
                 "sig": sorted({pod_item(p) for p in bad_pods}),
                 "parts": [(pod_item(p), bad_pods_text([p])) for p in bad_pods], "sep": ", ",
                 "_news_field": "pods"},
                below=not bad_pods, cool_s=_POD_CALM_S)

    if s.disk_temp_alert_c:  # макс по устройствам с датчиком (на VM датчика обычно нет)
        temps = {str(d.get("dev")): d["temp"] for d in (rep.get("disk_devs") or []) if d.get("temp") is not None}
        # датчик не отвечает (агент 2.84): диск завис, а не остыл
        late = [str(d.get("dev")) for d in (rep.get("disk_devs") or []) if d.get("temp") is None and d.get("temp_late") is True]
        if temps or late and state.get("disktemp"):
            hottest = max(temps.values(), default=0)
            hot = hottest >= s.disk_temp_alert_c
            # диска нет в отчете совсем - уровень 0, как раньше
            levels = {**dict.fromkeys(state.get("disktemp_hot") or (), 0), **dict.fromkeys(late),
                      **{d: int(t >= s.disk_temp_alert_c) for d, t in temps.items()}}
            sustain_hot("disktemp", int(hot), {"value": round(hottest), "threshold": s.disk_temp_alert_c}, levels,
                        unobserved.LOST, "датчик горячего диска так и не ответил: остыл ли он, неизвестно",
                        lambda c: sustain("disktemp", hot, c))

    # Поломка физического диска (helper diskhealth-setup). Повод - k8s-d 05.10.2026:
    # NVMe умер, оба RAID1 работали на одном диске, а панель молчала. Нет свежего блока -
    # ключ не отдаем вовсе: молчание helper'а не повод объявлять, что RAID починился, а у
    # недоступной ноды свой алерт. Выдержки нет: развалившийся массив сам не соберется.
    hb = disk_health_block(rep) if online else None
    if hb is not None:
        probs = disk_health_problems(hb)
        # Заглушенные поштучно диски (app/drive_mute.py): пока не хуже, их поломки не алертят. Стало
        # хуже - поломки идут как обычно, а сборщик снимает заглушку
        drv = drive_mute.split(s.alert_mutes, state.get(drive_mute.STATE), hb, probs, now)
        probs = drv.kept
        for ser, why in drv.worse.items():
            dev = str(((state.get(drive_mute.STATE) or {}).get(ser) or {}).get("dev") or ser)
            lv_w = max((p[0] for p in probs if p[1].endswith(":" + ser)), default=2)
            probs.append((lv_w, "", f"диск {dev} был заглушен, стало хуже: {why}"))
        probs.sort(key=lambda p: -p[0])
        # Ошибки ввода-вывода: окно helper'а 10 минут, сверху держим час с последней пачки
        # (since), чтобы пачки внутри часа были одной историей. Момент пачки обновляем раз
        # в 5 минут: иначе alert_state переписывался бы каждый тик, пока сыплются ошибки.
        io = hb.get("io") if isinstance(hb.get("io"), dict) else {}
        io_n = _int(io.get("count"))
        prev_io = state.get("disk_health_since")
        last_io = _parse_iso(prev_io or "")
        io_since = None
        # отметили "починили" (app/fixed.py): окно helper'а в счет, когда оно целиком после отметки,
        # пачка до отметки часа не держит
        io_win, io_hold = fixed_mod.io_counts(s, now, last_io)
        if io_n >= _DISK_IO_MIN and io_win:
            fresh = last_io is not None and now - last_io < timedelta(minutes=5)
            io_since = prev_io if fresh else now.isoformat()
        elif last_io is not None and now - last_io < _DISK_IO_HOLD and io_hold:
            io_since = prev_io
        if io_since:
            txt = (f"ошибки ввода-вывода в журнале ядра: {io_n} за 10 минут" if io_n >= _DISK_IO_MIN
                   else "ошибки ввода-вывода в журнале ядра, последние меньше часа назад")
            line = next((str(x) for x in reversed(io.get("last") or []) if x), "")
            if line:
                txt += f" ({line[:160]})"
            probs.append((2, "", txt))
            probs.sort(key=lambda p: -p[0])
        lvl = max((p[0] for p in probs), default=0)
        out["disk_health"] = (lvl, {
            "detail": disk_health_text(probs), "level": lvl, "items": probs,
            # что именно сломано: новая поломка при том же уровне - повод для сообщения
            "sig": sorted({k for _l, k, _t in probs if k}),
            "since": io_since,
            "drive": drv,
        })

    # Раздел только для чтения (app/fs_readonly.py): агент о записи не говорит - ключа нет, ни алерта,
    # ни отбоя. Выдержки нет: сама запись не вернется
    ro = fs_readonly.condition(rep, state, item_mutes(s, now, fs_readonly.MUTE_PREFIX), now) if online else None
    if ro is not None:
        out[fs_readonly.KIND] = ro

    # Прогноз заполнения (планировщик, раз в полчаса по истории): место или inode кончатся
    # через пять суток - предупреждение, через сутки - проблема. Обычные пороги говорят,
    # насколько полно сейчас, прогноз - сколько осталось. Гистерезис по часам: прогноз
    # дышит вместе с ростом, и без запаса алерт мигал бы на границе. Протухший прогноз
    # ключа не дает: молчание - не повод объявлять, что рост прекратился.
    forecast = s.disk_forecast if isinstance(s.disk_forecast, dict) else {}
    fitems = (forecast.get("items") if online and report_fresh and notice_observed
              and "disk_forecast" not in blind else None)
    observed = {(d["mount"], "space") for d in disks}
    observed.update((d["mount"], "inode") for d in disks if d.get("inodes"))
    decision = forecast_notice.evaluate(state.get(forecast_notice.STATE), fitems,
        forecast.get("ts"), now,
        announced_level=int(state.get("disk_forecast", 0)), observed=observed, restart=report_epoch)
    if fitems is not None or state.get(forecast_notice.STATE) or state.get("disk_forecast"):
        f_lvl = decision.level if decision.level is not None else int(state.get("disk_forecast", 0))
        out["disk_forecast"] = (f_lvl, {
            "detail": dfc.forecast_text(decision.items, _FORECAST_WARN_H), "items": decision.items,
            "level": f_lvl, "_complete": decision.complete, "_forecast_notice": True,
            "sig": [item.get("kind", "space") + ":" + item["mount"] for item in decision.items],
            "notice": decision.state,
        })

    # Упавшие юниты systemd (helper units-setup). certbot, упавший на продлении, молчит до
    # истечения сертификата, бэкап по таймеру - до дня, когда понадобится восстановление.
    # Юниты, которые человек велел не замечать, в счет не идут. Нет свежего блока - ключа
    # нет: молчание helper'а не повод объявлять, что все починилось.
    ub = units_block(rep) if online else None
    if ub is not None:
        ref = float(rep.get("clock_unix") or 0) or now.timestamp()
        muted_u = units_muted(s, now)
        covered = backup_units(s, rep)
        # убитые OOM - в алерте OOM (app/oom.py), отдельного сообщения по юниту нет. Убитый KILL
        # ждет, пока helper дочитает журнал ядра за окно вокруг падения: строки ядра под нехваткой
        # приходят позже отметок systemd, и без ожидания "упал юнит" обгонял бы привязку к OOM
        oom_b = oom_mod.block(rep, now.timestamp())
        oom_eps = oom_mod.episodes(oom_mod.records(oom_b))
        bad = [u for u in ub.get("units") or []
               if isinstance(u, dict) and u.get("unit") and u["unit"] not in muted_u
               and not own_helper_unit(str(u["unit"])) and not benign_unit(str(u["unit"])) and u["unit"] not in covered
               and ref - float(u.get("since") or 0) >= _UNIT_MIN_AGE and oom_mod.unit_link(u, oom_eps) is None
               and not oom_mod.unit_pending(u, oom_b, ref)]
        # в алерт - только лежащие всерьез (units_confirm); раздел и "Что сломано" видят всех
        bad, u_eps = units_confirm(state.get("units_eps"), bad, ref, set(state.get("units_sig") or []))
        hold = units_hold(s, bad, now, muted_u)
        u_lvl = max((h[1] for h in hold.values()), default=0)
        out["units"] = (u_lvl, {
            "detail": units_text(bad, ref) if bad else "", "level": u_lvl, "items": bad,
            # какие юниты лежат: новый упавший при том же уровне - повод для сообщения
            "sig": sorted(hold), "hold": hold, "eps": u_eps,
        })

    # Одинаковые процессы, которые давно крутят по ядру каждый (агент 2.21). На k8s-a-prc 47
    # зависших chrome жгли 45 ядер из 96, а CPU-алерт молчал: до порога не доходило. Агент
    # старше 2.21 групп не шлет - None, как у юнитов без helper'а.
    if online and rep.get("cpu_groups") is not None:
        # sig - программа и чья она (как ее назвал агент: имя пода по uid панель узнает не всегда, и
        # от этого ключ не меняется): новая группа при открытом алерте - новость
        spin = [{**g, "key": f"{g.get('comm') or '?'}|{g.get('kind') or ''}|{g.get('owner') or ''}",
                 "owner_text": group_owner(g, pod_names)} for g in spin_groups(rep)]
        out["cpu_spin"] = (1 if spin else 0, {"detail": spin_text(spin, pod_names) if spin else "", "items": spin,
                                           "owner": group_owner(spin[0], pod_names) if spin else "",
                                           "sig": sorted({g["key"] for g in spin}),
                                           "parts": [(g["key"], spin_text([g], pod_names)) for g in spin]})

    # Прогон бэкапа добавил в разы больше обычного (helper backup-setup 0.32). Без блока helper'а
    # ключа нет: молчание не значит, что прирост стал обычным.
    if online and backup_growth.EXTRA_KEY in (rep.get("extras") or {}):
        g = backup_growth.jump(s, now)
        out["backup_growth"] = (1 if g else 0, {"detail": g["text"] if g else "", "items": g})

    # Внешний прокси (caddy-docker-proxy, traefik) с docker-сокетом: взлом прокси - root на
    # хосте. Только при доступе к докеру: без списка контейнеров молчание ничего не значит.
    # sig - какие контейнеры: новый такой же прокси на ноде - повод для нового сообщения.
    if online and (rep.get("docker") or {}).get("access"):
        ex = docker_exposure.exposed(rep)
        # тома прокси в отчете непонятны - состояние неизвестно, открытый алерт не закрываем
        if ex or docker_exposure.known(rep):
            out["docker_sock"] = (1 if ex else 0, {"detail": docker_exposure.text(ex),
                                                   "items": [{**e, "key": e["name"]} for e in ex],
                                                   "sig": sorted(e["name"] for e in ex)})
    # Подтверждение на приеме отчета видит и исчезновения между тиками сборщика.
    if online and docker_risk.observed(rep):
        confirmed, pending = docker_risk.split(s)
        dr = docker_risk.advice(s, confirmed)
        out["docker_risk"] = (1 if dr else 0, {"detail": docker_risk.text(dr), "items": dr,
                                               "sig": sorted(docker_risk.signature(x) for x in dr),
                                               "pending": bool(pending),
                                               "_complete": docker_risk.complete(rep)})

    # Сдвиг часов: локальное время ноды (clock_unix) vs время панели на приёме. По модулю;
    # порог warn 5с / проблема 30с / крит 5мин. Дебаунс (как sustain): разовый спайк —
    # медленный отчёт/GC — не шлёт алерт, ждём удержания ≥ sustain_s (пишем clock_since).
    skew = rep.get("clock_skew_sec")
    if online and isinstance(skew, (int, float)):
        a = abs(int(skew))
        raw = 3 if a >= 300 else 2 if a >= 30 else 1 if a >= 5 else 0
        if raw > 0:
            c_since = state.get("clock_since") or now.isoformat()
            c_started = _parse_iso(c_since)
            c_held = (now - c_started).total_seconds() if c_started else 0.0
            c_lvl = raw if c_held >= sustain_s else 0
        else:
            c_since, c_lvl = None, 0
        disp = f"{a} с" if a < 120 else f"{a // 60} мин"
        out["clock"] = (c_lvl, {"value": disp, "since": c_since})

    # DNS ноды (агент 2.25): медленно или не резолвит дольше _DNS_HOLD - проблема. Без снимка
    # (агент старше или замер встал) ключа нет: молчание не значит, что DNS в порядке.
    if online and dns_block(rep) is not None:
        why = dns_problem(rep)
        if why:
            d_since = state.get("dns_since") or now.isoformat()
            d_started = _parse_iso(d_since)
            d_held = (now - d_started).total_seconds() if d_started else 0.0
            d_lvl = 2 if d_held >= _DNS_HOLD else 0
        else:
            d_since, d_lvl = None, 0
        # С какого момента подряд тормозит или молчит каждый резолвер (alert_state dns_res): в
        # "Что сломано" попадает тот, что лежит дольше выдержки, пока соседние отвечают
        prev_res = state.get("dns_res") if isinstance(state.get("dns_res"), dict) else {}
        res = {x["addr"]: prev_res.get(x["addr"]) or now.isoformat()
               for x in dns_slow_servers(dns_block(rep) or {})}
        out["dns"] = (d_lvl, {"details": why, "since": d_since, "res": res})

    # Бэкап (restic): алертим только по РЕАЛЬНОЙ метрике и только пока сервер онлайн
    # (у оффлайна свои алерты; данные протухли). Это устойчивые состояния (не спайки),
    # поэтому уровень выставляем напрямую, без дебаунса.
    bk = rep.get("backup") or {}
    # «Бэкап не настроен»: по умолчанию у каждого сервера должен быть бэкап. Не алертим
    # на бэкап-серверах (себя не бэкапят). Галочка «не требуется» → level 0 (даём
    # восстановиться, а не убираем условие — иначе прошлый алерт не закроется).
    if online and (rep.get("backup_server") or {}).get("present"):
        # Бэкап-сервер себя не бэкапит → условие снято. Ключ отдаём ЯВНО (0), а не молчим:
        # цикл разбора алертов ходит только по присутствующим условиям, поэтому пропуск
        # ключа оставлял бы ранее сработавший алерт висеть вечно (нода стала бэкап-сервером
        # — алерт «бэкап не настроен» уже не закрывался никогда).
        out["backup_missing"] = (0, {})
    elif online:
        # свой файловый бэкап ноды (restic/borg/rsync, настроенный без панели) — тоже бэкап
        # живой бэкап - то же правило, что у раздела "Бэкапы" и формы настройки (app/backup_state.py)
        ok = (backup_state.backup_alive(bk) or bool(getattr(s, "backup_not_required", False))
              or custom_backups.has_file_backup(s, now))
        if ok:
            out["backup_missing"] = (0, {})
        else:
            # Отсрочка суток. Алерт НЕ срочный, а без неё он бил дважды впустую:
            # (1) сразу после заведения новой ноды — до того, как её вообще успели
            # настроить; (2) в окно переконфигурации бэкапа на уже живой ноде.
            # Считаем И длительность состояния, И возраст ноды: молчим, пока мал любой.
            since = state.get("backup_missing_since") or now.isoformat()
            started = _parse_iso(since)
            held = (now - started).total_seconds() if started else 0.0
            created = getattr(s, "created_at", None)
            # нет created_at (старые записи) → возрастом не ограничиваем, хватит held
            age = (now - _aware(created)).total_seconds() if created else _BACKUP_MISSING_GRACE
            # УЖЕ висящий алерт отсрочкой не гасим: иначе на переходе к этой логике ушло бы
            # ложное «восстановлено», хотя бэкапа как не было, так и нет. Отсрочка гейтит
            # только ПЕРВОЕ срабатывание.
            already = int(state.get("backup_missing", 0) or 0) >= 1
            lvl = 1 if already or (held >= _BACKUP_MISSING_GRACE and age >= _BACKUP_MISSING_GRACE) else 0
            # упавшая настройка из панели - причиной: иначе "не настроен" читалось как "никто не
            # пробовал"
            err = backup_state.setup_error(s)
            why = f". Настройка из панели не прошла: {err.get('msg') or 'без причины'}" if err else ""
            out["backup_missing"] = (lvl, {"since": since, "why": why})
    # Метрика restic — основной источник. Ноды со старой ансибл-раскладкой её не пишут:
    # там агент (1.49+) берёт время прогона из systemd (ts_source=systemd), а успех — из
    # Result юнита. Иначе полностью рабочий бэкап был бы для алертов невидим: протух —
    # никто не узнает.
    # Метрика без restic и таймера (следы снесенного бэкапа) - не бэкап: она годами говорила
    # "упал", хотя бэкапа нет, а раздел "Бэкапы" считал ноду "без бэкапа" (app/backup_state.py).
    # Висящий по ней алерт закроется: условие придет с нулем
    from_systemd = bk.get("ts_source") == "systemd"
    if online and not backup_state.backup_alive(bk):
        # бэкапа нет (или остались следы): висящие "упал" и "не свежий" закрываем явным нулем,
        # пропуск ключа оставил бы их висеть вечно
        if state.get("backup_failed"):
            out["backup_failed"] = (0, {"why": ""})
        if state.get("backup_stale"):
            out["backup_stale"] = (0, {"days": 0})
    if online and backup_state.backup_alive(bk) and (bk.get("metric_present") or from_systemd):
        # пустой Result бывает пока сервис ни разу не отработал — это не «упал»
        reason = backup_state.fail_short(backup_state.fail_reason(rep))
        out["backup_failed"] = (1 if backup_state.backup_failed(bk) else 0,
                                {"why": f": {reason}" if reason else ""})
        last_ts = bk.get("last_backup_ts") or 0
        if last_ts:
            age = now.timestamp() - last_ts
            out["backup_stale"] = (1 if age > _BACKUP_STALE_SECONDS else 0,
                                   {"days": round(age / 86400, 1)})
        # Дампы СУБД проверяем ТОЛЬКО когда файловый бэкап успешен: если он сам упал,
        # дамп мог и не запуститься — это уже backup_failed, дублировать не нужно.
        failed_lvl, _ = out.get("backup_failed", (0, {}))
        if failed_lvl == 0:
            broken, reason, skipped, free = dump_issues(rep, now)
            # через sustain: сломанный дамп — состояние на дни, оно удержание переживёт,
            # а одиночный тик на стыке циклов (см. _BACKUP_DUMP_LAG_SECONDS) — нет
            sustain("backup_dump", bool(broken),
                    {"engines": ", ".join(broken), "n": len(broken), "reason": reason})
            out["backup_dump_space"] = (1 if skipped else 0,
                                        {"engines": ", ".join(skipped), "free": free})
    elif online and (bk.get("dumps") or state.get("backup_dump") or state.get("backup_dump_space")):
        # Файлового бэкапа нет, а дампы есть: helper снимает их своим таймером, и сверять
        # их не с чем, кроме часов (см. dump_local_stale). Висящий алерт при выключенных
        # дампах тоже сюда: условие должно прийти с нулём, иначе он не закроется.
        broken, reason, skipped, free = dump_issues(rep, now)
        sustain("backup_dump", bool(broken),
                {"engines": ", ".join(broken), "n": len(broken), "reason": reason})
        out["backup_dump_space"] = (1 if skipped else 0,
                                    {"engines": ", ".join(skipped), "free": free})
    # Дамп-CronJob'ы в кластере: мониторим прогоны НЕЗАВИСИМО от restic-бэкапа (kube-нода
    # часто без него). Панель раньше только детектила «дамп настроен» — теперь алертит,
    # если CronJob приостановлен или его последний прогон не завершился успехом.
    # Поля cronjobs нет и при 403/таймауте, и у кластера без CronJob (omitempty): их различает
    # cronjobs_complete (агент 2.78, kube_cron.complete). Неполный список - не "все отработали":
    # отбоя нет, открытый алерт ждет. Старый агент без признака - как раньше, без поля - пусто
    if online and (rep.get("kube") or {}).get("access") and not kube_cron.complete(rep):
        for k in ("backup_cron", "kube_cron"):
            out[k] = (0, {"jobs": "", "n": 0, "sig": [], "items": [], "parts": [], "_news_field": "jobs",
                          "_complete": False})
    elif online and (rep.get("kube") or {}).get("access"):
        dumps = cron_job_issues(rep, now, True, state)
        cron = sorted(f"{n} ({why})" for n, why in dumps.items())
        # sig - дамп-CronJob'ы (ns/имя): еще один упавший при открытом алерте - новость
        out["backup_cron"] = (1 if cron else 0, {"jobs": "; ".join(cron[:6]), "n": len(cron), "sig": sorted(dumps),
                                                 "items": [{"name": n, "key": n} for n in sorted(dumps)],
                                                 "parts": [(n, f"{n} ({why})") for n, why in sorted(dumps.items())],
                                                 "_news_field": "jobs"})
        # Остальные CronJob кластера: задание по расписанию упало или перестало отрабатывать.
        # Предупреждение, как у упавшего oneshot-юнита: сервис живой, не сделана работа.
        # items - разбор для короткого алерта (упал/не запускается, причина, строка лога),
        # у одного CronJob ссылка ведет прямо на его строку и открывает лог или причину
        cm = item_mutes(s, now, "kube_cron:")
        ki = {n: v for n, v in cron_job_items(rep, now, False, state).items() if n not in cm}
        kc = sorted(f"{n} ({v['why']})" for n, v in ki.items())
        # sig/parts: упавший новый CronJob при открытом алерте - новость, сначала он (_news_first)
        kctx = {"jobs": "; ".join(kc[:6]) + (f" и еще {len(kc) - 6}" if len(kc) > 6 else ""), "n": len(kc),
                "items": [{"name": n, "key": n, **v} for n, v in sorted(ki.items())], "sig": sorted(ki),
                "parts": [(n, f"{n} ({v['why']})") for n, v in sorted(ki.items())], "_news_field": "jobs"}
        if len(ki) == 1:
            kctx["url_tail"] = "&cj=" + quote(next(iter(ki)), safe="/") + "&log=1"
        out["kube_cron"] = (1 if kc else 0, kctx)
    # Свои бэкапы ноды (настроены без панели; находит helper): упал прогон, давно не было
    # успешного, выключен таймер. Состояния устойчивые, как и у restic, — без дебаунса.
    if online:
        own = custom_backups.problems(s, now)
        out["backup_custom"] = (1 if own else 0, {"jobs": "; ".join(own[:6]), "n": len(own), "items": own,
                                                  "who": custom_backups.problem_names(s, now)})
    # Опасный (2) или служебный (1) порт открыт в интернет (внешняя проверка портов): состояние,
    # пока не закроют файрволом или не отметят порт намеренным. Свежесть - в open_ports.exposed
    if online:
        ex = open_ports.exposed(s, now)
        out["exposed"] = (open_ports.exposed_level(ex), {"detail": open_ports.exposure_text(ex), "n": len(ex), "items": ex,
                                                         "own": open_ports.from_panel(s)})
    # Белые списки обходятся подменой CF-Connecting-IP (helper webserver-setup 0.27 + внешняя
    # проверка портов): красное, пока не закроют порт для всех, кроме Cloudflare, не ограничат
    # доверие или не отметят "так задумано". sig - какой веб-сервер, второй дает свой алерт
    if online and cf_realip.block(rep, now) is not None:
        cr = cf_realip.alerting(s, now)  # без allow/deny - желтое в "Что сломано", без сообщения
        out["cf_realip"] = (2 if cr else 0, {"detail": "; ".join(cf_realip.text(f) for f in cr[:3]),
                                             "sig": [f["key"] for f in cr], "items": cr})
    # Сервер задыхается (агент 2.26): уровень - худшая из причин, выдержка - как у CPU и RAM
    if online and any(rep.get(k) for k in ("psi", "dstate", "fds")):
        pr = pressure_problems(rep, state.get("pressure_res") == "thrash", disk_io=not backup_host)
        pr_hold = pressure_hold_s(rep, pr, s)
        pctx = {"detail": "; ".join(t for _l, _r, t in pr[:3]), "res": pr[0][1] if pr else "", "cause": "",
                "hint": pressure_hint(rep), "items": pr}
        if pr_hold and pr[0][1] != "thrash":
            pctx["_note"] = bsrv_io_note(pr_hold, rep)
        sustain_lvl("pressure", pr[0][0] if pr else 0, cool_s=_CALM_S, ctx=pctx, hold_s=pr_hold)
    # Сеть ноды: потери TCP, очередь accept, conntrack, ошибки и дропы интерфейсов
    if online and (rep.get("tcp") or rep.get("net_ifaces")):
        nets = net_problems(rep)
        hint = net_hint(rep, nets)
        sustain_lvl("net_health", nets[0][0] if nets else 0,
                    {"detail": "; ".join(t for _l, _r, t in nets[:4]) + (f"\n↳ {hint}" if hint else ""),
                     "items": nets},
                    cool_s=_CALM_S)
    # Связь с другими серверами (агент 2.31, app/netlinks.py). sig - какие связи в беде: новая
    # сломанная связь при уже объявленной - новое сообщение, та же снова - нет (держим до отбоя)
    links_state = getattr(s, "links_state", None)
    if online and (links_state or state.get("link")):
        lk = netlinks.problems(links_state)
        sig = {str(i) for _l, i, _t in lk}
        if int(state.get("link", 0) or 0):
            sig |= set(state.get("link_sig") or [])
        sustain_lvl("link", lk[0][0] if lk else 0, {"detail": "; ".join(t for _l, _i, t in lk[:4]),
                                                    "sig": sorted(sig), "items": lk,
                                                    "parts": [(str(i), t) for _l, i, t in lk]}, cool_s=_CALM_S)
    # GRE до панели (app/gre.py): сервер на связи, а агент ходит напрямую или хост панели не поднял
    # свою сторону - дольше DOWN_HOLD. Разовый откат агента (4 с без ответа, 2 минуты напрямую) не
    # в счет. Выключили GRE - явный ноль, чтобы висевший алерт закрылся. Молчит сервер целиком - сюда
    # не доходит: про него offline, а состояние замирает, как у остальных
    if online and (getattr(s, "gre_enabled", False) or state.get(gre_mod.DOWN_KIND)):
        gd = gre_mod.down(s, now)
        sustain_lvl(gre_mod.DOWN_KIND, gd["level"] if gd else 0,
                    {"detail": gd["text"] + "\n↳ сервер жив, лежит только GRE: на прямом пути DPI режет"
                                            f" соединения, отчеты могут теряться; {gre_mod.DOWN_CHECK}" if gd else "",
                     "items": gd}, hold_s=gre_mod.DOWN_HOLD)
    # Агент сутки не видит часть сервера (app/uncollected.py): данные в панели прежние, алерты по ним ждут
    if online and (ub := uncollected.condition(s, state, now.timestamp())) is not None:
        sustain_lvl(uncollected.KIND, *ub)
    # Трафик против лимита тарифа (app/traffic.py): прогноз ходит у границы, поэтому отбой только
    # после полусуток спокойствия
    tl, tt = traffic_mod.problem(getattr(s, "traffic_sum", None), now)
    if online and (tl or state.get("traffic")):
        sustain_lvl("traffic", tl, {"detail": tt, "items": getattr(s, "traffic_sum", None)},
                    cool_s=_TRAFFIC_CALM_S)
    # Часто перезапускается: приросты счетчиков за сутки ведет цикл алертов (alert_state restarts).
    # sig - что именно, чтобы новый контейнер в той же беде дал свой алерт
    if online and isinstance((s.alert_state or {}).get("restarts"), dict):
        rp = srv_restarts.problems(s, now)
        for kind, key in (("docker", "docker_restarts"), ("pod", "kube_restarts")):
            items = [x for x in rp if x["kind"] == kind]
            hold = restarts_hold(s, key, {x["key"] for x in items}, now)
            # у подов в строке причина, она длинная: каждый под своей строкой
            sep = "\n" if kind == "pod" else "; "
            out[key] = (1 if items or hold else 0, {"detail": sep.join(x["text"] for x in items[:4]),
                                                    "sig": sorted({x["key"] for x in items} | hold.keys()),
                                                    "sep": sep, "hold": hold, "items": items,
                                                    "parts": [(x["key"], x["text"]) for x in items],
                                                    "_complete": mem_trend.inventory_complete(rep, kind)})
    # Пропал порт, который слушался неделями (история - alert_state listen_hist, ведет цикл алертов)
    if online and isinstance((s.alert_state or {}).get("listen_hist"), dict):
        lg = listen_watch.problems(s, now)
        out["listen_gone"] = (1 if lg else 0, {"detail": "; ".join(x["text"] for x in lg[:3]),
                                               "sig": [x["key"] for x in lg], "items": lg,
                                               "parts": [(x["key"], x["text"]) for x in lg],
                                               "_complete": listen_watch.complete(s, now)})
    # Диск тормозит: задержка выше порога держится дольше выдержки
    if online and backup_host:
        sample, complete = backup_transfer.observe(s, now, state.get(backup_transfer.STATE), restart=report_epoch)
        level, detail, since = backup_transfer.problem(sample) if complete else (0, "", None)
        out["backup_transfer"] = (level, {"detail": detail, "since": since, "sample": sample, "_complete": complete})
    elif online and rep.get("disk_devs"):
        dl, dtext = disk_slow(rep)
        sustain_lvl("disk_slow", dl, {"detail": dtext}, cool_s=_CALM_S)
    # GPU (helper gpu-setup): драйвер, пропавшая карта, Xid - без выдержки, как у дисков: сами не
    # починятся; sig - что именно, новая беда при том же уровне дает свой алерт. Перегрев - с выдержкой
    if online and gpu_mod.block(rep) is not None:
        gp = gpu_mod.problems(rep, now)
        out["gpu"] = (max((p[0] for p in gp), default=0),
                      {"detail": "; ".join(p[1] for p in gp[:3]), "sig": [p[2] for p in gp], "items": gp,
                       "parts": [(p[2], p[1]) for p in gp], "since": None})
    elif online and set(state.get("gpu_sig") or ()) <= {gpu_mod.GONE}:
        # открытый алерт о самой карте так и ждет: без данных он не прошел и не изменился
        if gp := gpu_mod.gone(rep):
            sustain_lvl("gpu", gp[0][0], {"detail": gp[0][1], "sig": [gp[0][2]], "items": gp, "parts": [(gp[0][2], gp[0][1])]})
        elif (state.get("gpu") or state.get("gpu_since")) and (why := gpu_mod.gone_why(rep)):
            out["gpu"] = (0, {"detail": "", "sig": [], "items": [], "parts": [], "since": None, "_unknown": why})
    if online and (gpu_mod.read(rep, now) or state.get("gpu_heat")):
        hl, htext = gpu_mod.heat(rep, now)
        sustain_hot("gpu_heat", hl, {"detail": htext, "items": (hl, htext)}, gpu_mod.heat_levels(rep, now),
                    gpu_mod.HEAT_GONE, "горячую карту больше не видно: остыла ли она, неизвестно",
                    lambda c: sustain_lvl("gpu_heat", hl, c, cool_s=_CALM_S))
    # LLM-сервисы (агент 2.36): молчание /metrics, очередь при полном KV-кэше, задержки в разы выше
    # обычного - когда держится дольше выдержки
    if online and gpu_mod.llm_list(rep):
        lp = gpu_mod.llm_problems(rep, state.get("llm_base"), state.get("llm_lat"), now)
        # Отбой - после общей выдержки _SETTLE_S. Дополнительный час _CALM_S
        # задерживал его еще на час; неизвестная телеметрия норму не подтверждает.
        sustain_lvl("llm", max((p[0] for p in lp), default=0), {
            "detail": "; ".join(p[1] for p in lp[:3]), "items": lp,
            "who": sorted({p[2].split(":", 2)[2] for p in lp}), "cool": None,
            "_complete": gpu_mod.llm_recovery_confirmed(rep, state.get("llm_who")),
        })
    if online and getattr(s, "qdrant_monitor_enabled", False):
        qp, complete = qdrant_watch.observe(rep, state.get("qdrant_who"))
        sustain_lvl("qdrant", max((p[0] for p in qp), default=0), {
            "detail": "; ".join(p[1] for p in qp[:3]), "items": qp,
            "who": sorted({p[2] for p in qp}), "_complete": complete,
        })
    # Сертификат nginx истекает или истек (helper webserver-setup 0.24)
    if online and web_certs.block(rep, now) is not None:
        wce = web_certs.problems(rep, now)
        out["web_cert"] = (max((lv for lv, _t, _k in wce), default=0),
                           {"detail": "; ".join(t for _l, t, _k in wce[:3]), "sig": [k for _l, _t, k in wce], "items": wce,
                            "parts": [(k, t) for _l, t, k in wce]})
    # Конфиг веб-сервера не проходит проверку (helper webserver-setup 0.23): сайты упадут при
    # следующем reload. sig - какой именно, чтобы второй сломанный конфиг дал свой алерт
    if online and web_config.block(rep, now) is not None:
        wc = web_config.problems(rep, now)
        out["web_config"] = (max((lv for lv, _t, _k in wc), default=0),
                             {"detail": "; ".join(t for _l, t, _k in wc[:3]), "sig": [k for _l, _t, k in wc], "items": wc,
                              "parts": [(k, t) for _l, t, k in wc]})
    # Улики взлома в веб-корне без своего монитора (helper webfiles-setup): веб-шелл, php в
    # загрузках, запуск php в .htaccess, файл WordPress не как в выпуске. sig - какие файлы, чтобы
    # новая улика дала свой алерт
    if getattr(s, "webfiles", None):
        wf = webfiles_mod.problems(s.webfiles)
        bad = [p for p in wf if p[0] >= 2]
        out["webfiles"] = (3 if bad else 0,
                           {"detail": "; ".join(t for _l, t, _k in bad[:3]), "sig": [k for _l, _t, k in bad],
                            "items": bad, "parts": [(k, t) for _l, t, k in bad]})
    # Здоровье баз (helper dbstat-setup 0.5): реплика, долгие транзакции, блокировки, wraparound,
    # VACUUM. sig - что именно, чтобы новая беда при том же уровне дала свой алерт
    if online and db_health.block(rep, now) is not None:
        dh = db_health_problems(s, rep, now)
        out["db_health"] = (max((lv for lv, _t, _k in dh), default=0),
                            {"detail": "; ".join(t for _l, t, _k in dh[:3]), "sig": [k for _l, _t, k in dh], "items": dh,
                             "parts": [(k, t) for _l, t, k in dh]})
    # SSH (helper changes-setup 0.3): root по паролю на открытом порту, перебор без защиты
    if online and ssh_audit.block(rep) is not None:
        sp = ssh_audit.problems(s, now)
        out["ssh_risk"] = (max((lv for lv, _t in sp), default=0), {"detail": "; ".join(t for _l, t in sp), "items": sp})
    # Второй root (uid 0) или учетка с пустым паролем: так выглядит закладка или забытая дыра
    if online and srv_changes.snapshot(rep) is not None:
        ar = access_audit.problems(s)
        out["access_risk"] = (max((lv for lv, _t in ar), default=0),
                              {"detail": "; ".join(t for _l, t in ar), "sig": sorted(t for _l, t in ar), "items": ar,
                               "parts": [(t, t) for _l, t in ar]})
    # Очередь не разбирается: выдержка своя у каждой очереди (queue_watch.HOLD_S, "bad" в ходе),
    # общая не нужна. sig - какие очереди, вторая застрявшая дает свой алерт
    if online and isinstance((s.alert_state or {}).get("qwatch"), dict):
        qs = queue_watch.problems(s, now)
        out["queue_stuck"] = (max((x["level"] for x in qs), default=0),
                              {"detail": "; ".join(x["text"] for x in qs[:3])
                                         + (f"; и еще {len(qs) - 3}" if len(qs) > 3 else ""),
                               "sig": [x["key"] for x in qs], "items": qs, "parts": [(x["key"], x["text"]) for x in qs]})
        # очередь удалили: не "снова разбирается". Час ждем (список мог прийти неполным) и закрываем молча
        told = {str(k) for k in state.get("queue_stuck_sig") or []}
        gone = queue_watch.missing(rep, told, now)[1]
        if gone and not out["queue_stuck"][0]:
            seen = [int((state["qwatch"].get(k) or {}).get("seen") or 0) for k in gone]
            if now.timestamp() - max(seen) < _INST_GONE_S:
                del out["queue_stuck"]
            elif gone == told:
                out["queue_stuck"][1]["_unknown"] = "очереди больше нет"
    # Всплеск упавших задач: окно в час уже в правиле, выдержка не нужна. sig - какие брокеры
    if online and queue_watch.helper_brokers(rep):
        fp = queue_watch.failed_problems(s, now)
        out["queue_failed"] = (max((x["level"] for x in fp), default=0),
                               {"detail": "\n".join(x["text"] for x in fp[:3])
                                          + (f"\nи еще {len(fp) - 3}" if len(fp) > 3 else ""),
                                "sig": [x["key"] for x in fp], "items": fp, "parts": [(x["key"], x["text"]) for x in fp], "sep": "\n"})
    # Воркеры под supervisor и pm2: выдержка уже в правилах (BACKOFF три минуты, падает и поднимается
    # полчаса - workers.loop_update), FATAL - сразу. sig - какие воркеры, второй упавший дает свой алерт
    worker_block = workers_mod.block(rep) if online else None
    if worker_block is not None:
        wp = workers_mod.problems(s, now)
        out["workers"] = (max((x["level"] for x in wp), default=0),
                          {"detail": "\n".join(x["text"] for x in wp[:3])
                                     + (f"\nи еще {len(wp) - 3}" if len(wp) > 3 else ""),
                           "sig": [x["key"] for x in wp], "items": wp, "parts": [(x["key"], x["text"]) for x in wp], "sep": "\n",
                           "_complete": worker_block["_complete"]})
    # Кроны: выдержка уже в правилах (вторая копия идет 15 минут, висит - не раньше часа). sig -
    # какие задачи: вторая наслоившаяся дает свой алерт
    if online and cron_watch.block(rep) is not None:
        cp = cron_watch.problems(s, now)
        out["cron_stuck"] = (max((x["level"] for x in cp), default=0),
                             {"detail": "\n".join(x["text"] for x in cp[:3])
                                        + (f"\nи еще {len(cp) - 3}" if len(cp) > 3 else ""),
                              "parts": [(x["key"], x["text"]) for x in cp], "sep": "\n",
                              "sig": [x["key"] for x in cp], "items": cp})
    # Авария в логах (в разы выше обычного час подряд, log_errors.problems): выдержка уже в правиле,
    # всплески короче видны только в разделе. sig - какие логи
    if online and log_errors.block(rep) is not None:
        lp = log_errors.problems(s, now)
        out["log_errors"] = (max((x["level"] for x in lp), default=0),
                             {"detail": "\n".join(x["text"] for x in lp[:3])
                                        + (f"\nи еще {len(lp) - 3}" if len(lp) > 3 else ""),
                              "sig": [x["key"] for x in lp], "items": lp, "parts": [(x["key"], x["text"]) for x in lp], "sep": "\n"})
    # PHP-FPM: окно в час уже в правиле (минуты очереди, счет за час), выдержка не нужна. sig - какие пулы
    if online and fpm_pools.block(rep) is not None:
        fp = fpm_pools.problems(s, now)
        out["fpm"] = (max((x["level"] for x in fp), default=0),
                      {"detail": "\n".join(x["text"] for x in fp[:3])
                                 + (f"\nи еще {len(fp) - 3}" if len(fp) > 3 else ""),
                       "sig": [x["key"] for x in fp], "items": fp, "parts": [(x["key"], x["text"]) for x in fp], "sep": "\n"})
    # Клиенты VPN: выдержка уже в правиле (торрент - 10 минут из 15, трафик - за 3 часа), объявленный
    # держится до половины порога. sig - какие клиенты: второй клиент с торрентом - новый алерт
    if online and (vpn_flow.block(rep) is not None or state.get(vpn_flow.STATE_KEY)):
        for kind, vp in (("vpn_torrent", vpn_flow.torrent_problems(s, now)),
                         ("vpn_heavy", vpn_flow.heavy_problems(s, now))):
            out[kind] = (max((x["level"] for x in vp), default=0),
                         {"detail": "\n".join(x["text"] for x in vp[:3])
                                    + (f"\nи еще {len(vp) - 3}" if len(vp) > 3 else ""),
                          "sig": [x["key"] for x in vp], "items": vp, "parts": [(x["key"], x["text"]) for x in vp],
                          "sep": "\n"})
    # Автобан сканеров: выдержка "не может банить" (10 минут) - в helper'е (err_since), остальное и так
    # устойчиво (бан своего адреса, доля вернувшихся за сутки, банов за час). sig - какие беды
    if online and autoban_mod.block(rep, now) is not None:
        ap = autoban_mod.problems(s, now)
        out["autoban"] = (max((x["level"] for x in ap), default=0),
                          {"detail": "\n".join(x["text"] for x in ap[:3])
                                     + (f"\nи еще {len(ap) - 3}" if len(ap) > 3 else ""),
                           "sig": [x["key"] for x in ap], "items": ap, "parts": [(x["key"], x["text"]) for x in ap], "sep": "\n"})
    # GitLab: поводы - даты выпусков и состояние автообновления, не всплески; выдержка не нужна. sig - инстансы
    # Выпусков нет (база пустая или не прочиталась): "устарел" не проверить. Объявленный алерт
    # замирает как был, без отбоя; сломанное автообновление и миграции видны и без выпусков
    # Контейнер у лимита памяти или на паузе helper не спрашивал (dx, gitlab-setup 0.3): его версия и
    # фоновые миграции в этот раз неизвестны - его часть открытого алерта замирает до следующего опроса,
    # остальные GitLab на ноде судятся как обычно (gitlab_mod.hold_unasked)
    gp = gitlab_mod.problems(s, now) if online and gitlab_mod.block(rep) is not None else None
    gl_prev = int(state.get("gitlab", 0))
    if gp is not None and not gp and gitlab_mod.feed() is None and gl_prev:
        gp = None
    if gp is not None and gl_prev:
        gp = gitlab_mod.hold_unasked(s, rep, gp, state.get("gitlab_sig"), now)
    if gp is not None:
        out["gitlab"] =(max((x["level"] for x in gp), default=0),
                         {"detail": "\n".join(x["text"] for x in gp[:3])
                                    + (f"\nи еще {len(gp) - 3}" if len(gp) > 3 else ""),
                          "sig": [x["key"] for x in gp], "items": gp, "parts": [(x["key"], x["text"]) for x in gp], "sep": "\n"})
    # Утечка памяти: дно растет суток подряд (история - в alert_state mem_trend, ведет цикл алертов)
    if online and isinstance((s.alert_state or {}).get("mem_trend"), dict):
        ml = [x for x in mem_trend.problems(s, now) if x["level"]]
        if not ml and not mem_trend.recovery_confirmed(s, now):
            ml = None  # absence of evidence must not turn a stored active alert into recovery
        if ml is not None:
            out["mem_leak"] = (max((x["level"] for x in ml), default=0),
                               {"detail": "; ".join(x["text"] for x in ml[:3]), "sig": [x["key"] for x in ml], "items": ml,
                                "parts": [(x["key"], x["text"]) for x in ml]})
    # Уперся в лимит памяти: выдержка - своя на каждый контейнер и под (alert_state memlim, его
    # ведет цикл алертов), общая не нужна. sig - кто именно
    if online and mem_limit.block(rep) is not None:
        mp = mem_limit.problems(s, now)
        out["mem_limit"] = (max((x["level"] for x in mp), default=0),
                            {"detail": "\n".join(x["text"] for x in mp[:3])
                                       + (f"\nи еще {len(mp) - 3}" if len(mp) > 3 else ""),
                             "sig": [x["key"] for x in mp], "items": mp, "parts": [(x["key"], x["text"]) for x in mp],
                             "sep": "\n"})
    # Проверка восстановления: итог недельной проверки держится до следующей, выдержка не нужна
    if online and backup_verify.block(rep) is not None:
        bv = backup_verify.problems(rep, now)
        why = "" if bv or not state.get("backup_restore") else backup_verify.verdict(
            rep, state.get("backup_restore_who") or [], _parse_iso(str(state.get("backup_restore_wait") or "")), now)
        # бед не видно, но и не проверено ничего (дампы новее бэкапа, пусто) - открытый алерт ждет
        if why is not None:
            out["backup_restore"] = (bv[0][0] if bv else 0, {"detail": "; ".join(t for _l, t in bv[:3]), "items": bv,
                                                             "_unknown": why})
    # Ноды кластера: NotReady или под давлением дольше выдержки (перезагрузка ноды - минуты)
    if online and (rep.get("kube") or {}).get("access") and "nodes" not in rep["kube"]:
        # список нод не пришел (у кластера нода есть всегда): не "все ноды готовы"
        out["kube_node"] = (0, {"detail": "", "items": [], "sig": [], "_complete": False})
    elif online and (rep.get("kube") or {}).get("access"):
        kn = kube_node_problems(rep)
        # sig - сами беды ("нода w1 не готова"): еще одна нода или новое давление - новость
        sustain_lvl("kube_node", 2 if kn else 0,
                    {"detail": "; ".join(kn[:4]) + (f" и еще {len(kn) - 4}" if len(kn) > 4 else ""), "items": kn,
                     "sig": sorted(set(kn)), "parts": [(x, x) for x in kn]})
    # Вид без условия замирает: открытый алерт ждет, выдержка отбоя рвется (так же, как у источника,
    # от которого нет блока). Беда, видная и по остатку данных, остается, но без права на отбой; то же
    # до конца ее выдержки (_pending), иначе выдержка начиналась бы каждый тик заново.
    # У Flux и прогноза дисков неизвестность ведет их собственное состояние
    silent = unobserved.silent(rep)
    for k in (blind - unobserved.OWN) & out.keys():
        lvl, cx = out[k]
        if k not in silent and (_pending(cx) if not lvl else lvl >= int(state.get(k, 0) or 0)):
            out[k] = (lvl, {**cx, "_complete": False})
        else:
            del out[k]
    return out


# где у вида с алертом на каждую вещь лежит состояние и какая в нем отметка "сказали"
_INST_STATE = {"docker_down": ("docker", "alerted_down"), "docker_loop": ("docker", "alerted_loop"),
               "unit_loop": ("unit_loops", "alerted"), "queue": ("queues", "")}
# с какого момента вещи с открытым алертом нет в отчете: {"docker_down:web": iso} ("?" + iso - молчит сам
# источник), и сколько ждать
_INST_GONE = "inst_gone"
_LOST_WHY = "источник молчит"
_INST_GONE_S = 3600
# открытые алерты бэкап-сервера о репозиториях: вид -> где состояние
_BSRV_STATE = {"backup_repo": "backup_repos", "backup_lock": "backup_locks", "backup_check": "backup_checks",
               "backup_prune": "backup_prunes", "backup_rotation": "rotation_stale"}
# что учтено у событий с именами: где состояние -> вид
_EVENT_STATE = {"kube_jobs_seen": "kube_job", "kube_jobs_pending": "kube_job", "kube_jobs_tick": "kube_job",
                "port_new_at": "port_new", open_ports.ACME_STATE: "port_new"}
_INST_LOST_S = unobserved.LOST
# В алерте этих видов только новые имена: репозиторий, который починили и который сломался снова, пока
# открыт алерт по другому, - новость, хотя лента его помнит
_NAMES_ARE_NEWS = frozenset({"backup_lock", "backup_check", "backup_mirror", "backup_prune", "backup_repo",
                             "backup_unmonitored"})


# столько молчим о том же имени, если отбоя по нему не было: репозиторий мигал, пока сломан другой, и
# слал тревогу на каждый заход. Первый раз сломавшееся имя - новость сразу
_NAME_AGAIN_S = 6 * 3600


def names_step(prev, names, now: datetime, field: str = "repos",
               wait: dict[str, float] | None = None) -> tuple[list[str], dict]:
    """(о ком сказать, запись без них). prev - {field: о ком сказано и кто сломан, "ts", "told": {имя:
    когда сказали}, "blind": {имя: с какого времени о нем молчит отчет}}. Придержанное имя (_NAME_AGAIN_S) в field не попадает: держится дольше - придет."""
    prev = prev if isinstance(prev, dict) else {field: prev} if isinstance(prev, list) and prev else {}
    ts, said = float(prev.get("ts") or 0), [str(n) for n in prev.get(field) or []]
    told = {**dict.fromkeys(said, ts), **(prev.get("told") or {})}
    at, cur = now.timestamp(), set(names)
    fresh = [n for n in names if n not in said and at - float(told.get(n) or 0) >= _NAME_AGAIN_S]
    keep = {field: [n for n in names if n in said], "ts": ts,
            "told": {n: t for n, t in told.items() if n in cur or at - float(t or 0) < _NAME_AGAIN_S}}
    if wait and prev:
        keep["blind"] = wait
    return fresh, keep if prev else {}


def names_held(prev, names, now: datetime, field: str = "repos", kind: str = "",
               fine: set[str] = frozenset()) -> tuple[list[str], dict[str, float]]:
    """(имена вместе с объявленными, о которых отчет в этот раз не говорит, с какого времени он о них
    молчит). Молчание - не отбой, но и не навсегда: через unobserved.LOST имя уходит из записи без слов
    (кроме unobserved.KEEP). fine - о ком и по остатку отчета видно, что все в порядке."""
    prev = prev if isinstance(prev, dict) else {field: prev or []}
    was, at = prev.get("blind") or {}, now.timestamp()
    wait = {str(n): float(was.get(str(n)) or at) for n in prev.get(field) or []
            if n not in names and n not in fine}
    wait = {n: t for n, t in wait.items() if kind in unobserved.KEEP or at - t < unobserved.LOST}
    return sorted({*names, *wait}), wait


def names_mended(prev, seen: dict[str, float], field: str = "repos") -> set[str]:
    """Объявленные имена, у которых хорошее (seen: имя -> когда) случилось уже после сообщения о беде."""
    prev = prev if isinstance(prev, dict) else {field: prev or []}
    told, ts = prev.get("told") or {}, float(prev.get("ts") or 0)
    return {n for n in map(str, prev.get(field) or []) if seen.get(n, 0) > float(told.get(n) or ts)}


def names_said(keep: dict, fresh: list[str], now: datetime, field: str = "repos") -> dict:
    """Запись после того, как о fresh сказали."""
    at = now.timestamp()
    return {field: sorted({*(keep.get(field) or []), *fresh}), "ts": at,
            "told": {**(keep.get("told") or {}), **dict.fromkeys(fresh, at)},
            **({"blind": keep["blind"]} if keep.get("blind") else {})}


def _tell_again(st: dict, sid: int, kind: str, name: str, apply) -> None:
    """Об открытой беде промолчали, а молчать больше нельзя: состояние - как до алерта, он придет."""
    where, flag = _INST_STATE[kind]
    box = dict(st.get(where) or {})
    box[name] = {**(box.get(name) or {}), flag: False} if flag else False
    apply(sid, where, box)
    apply(sid, f"{alert_mode.MARK}{kind}:{name}", None)


def _rule_scope_ok(rule: dict, s: Server) -> bool:
    st = rule.get("scope_type", "all")
    if st == "all":
        return True
    scope = rule.get("scope") or []
    if st == "groups":
        return (s.group_name or "") in scope
    if st == "servers":
        return s.id in scope
    return True


def _fmt_rule(template: str, s: Server, ctx: dict) -> str:
    try:
        return template.format(server=s.name, group=s.group_name or "", **ctx)
    except (KeyError, IndexError, ValueError):
        return template  # некорректный шаблон — шлём как есть


def mute_present(s: Server, now: datetime, cur: dict[str, str | None]) -> dict[str, dict[str, str]]:
    """Вещи, по которым глушат поштучно и которых нет в "Что сломано" под своим ключом (поды, Job,
    CronJob, контейнеры): {"kube_pod:": {ns/ворклоад: что с ним}}. Только нужные заглушкам и только где
    панель это видит: нет доступа к кластеру - нет и ответа (mute_watch.judge: None)."""
    need = {p for k in cur for p in mute_watch.PRESENT_PREFIXES if k.startswith(p) or k == p[:-1]}
    rep, st = s.last_report or {}, s.alert_state or {}
    out: dict[str, dict[str, str]] = {}
    kube = rep.get("kube") or {}
    if kube.get("access"):
        if "kube_pod:" in need and not kube_pods_unknown(rep) and ("pods" not in kube or podnames.inventory_known(kube)):
            pods: dict[str, list[dict]] = {}
            for p in kube_bad_pods(rep):
                pods.setdefault(pod_item(p), []).append(p)
            out["kube_pod:"] = {k: bad_pods_text(v, 2) for k, v in pods.items()}
        if "kube_job:" in need and kube_jobs_complete(rep):
            jobs: dict[str, list[dict]] = {}
            for j in kube_failed_jobs(rep, now, 24):
                jobs.setdefault(job_item(j), []).append(j)
            out["kube_job:"] = {k: "упал Job: " + failed_jobs_text(v, 2) for k, v in jobs.items()}
        if "kube_cron:" in need and kube_cron.complete(rep):
            out["kube_cron:"] = {n: f"CronJob {n}: {why}" for n, why in cron_job_issues(rep, now, False, st).items()}
    if drive_mute.PREFIX in need:
        hb = disk_health_block(rep)
        if hb is not None:
            drv = drive_mute.split(s.alert_mutes, st.get(drive_mute.STATE), hb, disk_health_problems(hb, short=True), now)
            out[drive_mute.PREFIX] = {ser: drive_mute.hidden_text(ps) for ser, ps in drv.hidden.items() if ps}
    if fs_readonly.MUTE_PREFIX in need and (ro := fs_readonly.present(rep)) is not None:
        out[fs_readonly.MUTE_PREFIX] = ro
    if (rep.get("docker") or {}).get("access") and need & {"docker_down:", "docker_loop:"}:
        ds = {n: cs for n, cs in (st.get("docker") or {}).items() if isinstance(cs, dict)}
        out["docker_down:"] = {n: f"контейнер {n} лежит" for n, cs in ds.items() if cs.get("down")}
        out["docker_loop:"] = {n: f"контейнер {n} перезапускается в цикле" for n, cs in ds.items() if cs.get("loop")}
    return out


def container_gaps(dk: dict, c: dict) -> set[str]:
    return unobserved.lost(c) | ({"restarts"} if uninspected(dk, c) else set())


def container_unjudged(dk: dict, c: dict) -> tuple[bool, bool]:
    """О чем у контейнера в этом отчете не судим: (лежит ли, в цикле ли)."""
    gaps = container_gaps(dk, c)
    unsure = uninspected(dk, c) and str(c.get("state") or "").lower() != "running"  # остановлен руками или упал, не узнать
    down = bool(gaps & {"state", "policy", "err", "exit"}
                or "restarts" in gaps and str(c.get("policy") or "").lower() == "on-failure")
    return down or unsure, "restarts" in gaps or unsure


def snooze_things(s: Server, now: datetime, track: dict | None, known: set[str] | frozenset[str] = frozenset(),
                  ) -> tuple[dict[str, set[str]], set[str], dict, dict[str, float | None]]:
    """Сломанное под снузом всего сервера, у которого алерт на каждую вещь: этих видов нет в условиях, а их
    состояние под снузом стоит. ({источник: ключи "<вид>:<имя>"}, из них держится дольше выдержки, что
    помнить до следующего тика, сколько должны отсутствовать вещи из known, чтобы считать их алерт закрытым, -
    None: о вещи сейчас не судим или ее алерт жив и вне снуза). Непрочитанного источника в ответе нет."""
    rep, st, track = s.last_report or {}, s.alert_state or {}, track or {}
    _ss = getattr(s, "alert_sustain_seconds", None)
    sustain_s = _SUSTAIN_DEFAULT if _ss is None else max(int(_ss), 0)
    out: dict[str, set[str]] = {}
    sure: set[str] = set()
    since, steps = {}, {}
    heal: dict[str, float | None] = {}

    def calm(kind: str, judge) -> None:
        for key in known:
            if key.startswith(kind + ":"):
                heal[key] = judge(key[len(kind) + 1:])

    def held(key: str, hold: float) -> None:
        since[key] = (track.get("since") or {}).get(key) or now.isoformat()
        if (now - (_parse_iso(since[key]) or now)).total_seconds() >= hold:
            sure.add(key)

    def loop(kind: str, name: str, n: int, before: int | None, need: int) -> None:
        key = f"{kind}:{name}"
        # счет с того, что было до снуза: крутившийся и тогда - не новость
        old = (track.get("steps") or {}).get(key) or ({"n": before} if before is not None else None)
        steps[key] = {k: v for k, v in unit_loop_step(old, n, now).items() if k != "alerted" and v != []}
        if not track and before is not None and n - before >= need:
            out[kind].add(key)
        elif len(steps[key].get("hits") or []) >= need:
            out[kind].add(key)
            sure.add(key)

    dk = rep.get("docker") or {}
    if dk.get("access") and (dk.get("containers") or dk.get("containers_complete")):
        out["docker_down"], out["docker_loop"] = set(), set()
        seen: dict[str, tuple[bool, bool]] = {}
        for c in dk.get("containers") or []:
            name = (c.get("name") or "").strip()
            if not name:
                continue
            seen[name] = container_unjudged(dk, c)
            if docker_down_why(c) is not None:
                out["docker_down"].add(f"docker_down:{name}")
                held(f"docker_down:{name}", sustain_s)
            loop("docker_loop", name, _int(c.get("restarts")), ((st.get("docker") or {}).get(name) or {}).get("rc"),
                 _DOCKER_LOOP_MIN)
        whole = dk.get("containers_complete") is not False and not unobserved.nameless(rep, "docker.containers", "name")
        missing = _INST_GONE_S if whole else None  # контейнер удалили
        calm("docker_down", lambda n: missing if n not in seen else None if seen[n][0] else mute_watch.MEND)
        calm("docker_loop", lambda n: missing if n not in seen else None if (
            seen[n][1] or steps[f"docker_loop:{n}"].get("hits")) else max(mute_watch.MEND, _DOCKER_LOOP_WINDOW))
    rs = units_restarting(rep)
    if rs is not None:
        out["unit_loop"], quiet = set(), units_muted(s, now)
        for u in rs:
            if u["unit"] not in quiet:
                loop("unit_loop", str(u["unit"]), _int(u.get("n")),
                     ((st.get("unit_loops") or {}).get(str(u["unit"])) or {}).get("n"), _UNIT_LOOP_MIN)
        listed = {str(u["unit"]): "n" in unobserved.lost(u) for u in rs}
        nameless = unobserved.nameless(rep, "extras.units.restarting", "unit")
        cut = max(listed) if len(listed) >= _UNITS_RESTART_MAX else None

        def unit_calm(n: str) -> float | None:
            # из списка пропал - счетчик обнулили, больше не перезапускается; дальше обрезанного не знаем
            off = n in quiet or (listed[n] if n in listed else nameless or cut is not None and n >= cut)
            return None if off or (steps.get(f"unit_loop:{n}") or {}).get("hits") else max(mute_watch.MEND, _UNIT_LOOP_WINDOW)

        calm("unit_loop", unit_calm)
    brokers = queue_watch.brokers(rep)
    if any(b["queues"] for b in brokers):
        out["queue"], quiet = set(), queue_watch.muted_keys(s, now)
        stale = "queue" in unobserved.uncollected_kinds(rep)
        deep: dict[str, bool] = {}  # не ниже линии отбоя или глубина неизвестна
        for b in brokers:
            for q in b["queues"]:
                key = queue_key(b["source"], q) if isinstance(q, dict) else ""
                if key:
                    deep[key] = bool(stale or b.get("lost") or unobserved.lost(q) & queue_watch.NEED
                                     or 0 < queue_threshold(s, key) * _QUEUE_CLEAR <= queue_depth(q))
                if key and key not in quiet and 0 < queue_threshold(s, key) <= queue_depth(q):
                    out["queue"].add(f"queue:{key}")
                    held(f"queue:{key}", _QUEUE_HOLD_S)
        calm("queue", lambda k: (None if deep[k] else mute_watch.MEND) if k in deep else _INST_GONE_S if not stale and
             queue_watch.absent(rep, k, queue_threshold(s, k) * _QUEUE_CLEAR, now) else None)
    calm("oom", lambda _id: None)  # следующий OOM придет под своим номером
    ref = float(rep.get("clock_unix") or 0) or now.timestamp()
    ob = oom_mod.block(rep, ref)
    if ob is not None:
        # эпизоды, а не "OOM был": второй такой же через день - новая беда
        out["oom"] = {f"oom:{e['id']}" for e in oom_mod.episodes(oom_mod.records(ob))}
        sure |= {f"oom:{e['id']}" for e in oom_mod.episodes(oom_mod.records(ob)) if ref - e["end"] >= oom_mod.SETTLE}
    return out, sure, {"since": since, "steps": steps}, heal


def _snooze_wave(s: Server, st: dict, key: str, level: int, ctx: dict, held: dict, now: datetime) -> bool:
    """Под удержанным снузом сервера вернулось то, о чем был отбой, и без снуза это молчащий повтор (_again_of):
    удержание он не снимает, пока не продержался столько, что о нем сказали бы."""
    if key in _NO_SETTLE or key in (s.known_issues or {}):
        return False
    if not _int(st.get(key)):
        return _repeat_of(st, key, level, ctx, alert_mode.of(s), now) is not None
    hush, at = _parse_iso(str(st.get(f"{key}_hush") or "")), _parse_iso(str(held.get("at") or ""))
    if hush is None or at is None or (at - hush).total_seconds() > mute_watch.LEAD:
        return False  # не повтор или начался до удержания
    if level > _int(st.get(f"{key}_told_lvl")) or "sig" in ctx and not set(ctx.get("sig") or []) <= set(st.get(f"{key}_told") or []):
        return False
    return _held_only(ctx) or (now - hush).total_seconds() < again_tell(s, st, key)


def again_tell(s: Server, st: dict, key: str) -> int:
    """Сколько повтор молчит."""
    return _AGAIN_TELL_CRIT if alert_mode.of(s) == alert_mode.CRITICAL and (st.get(f"{key}_was") or {}).get("below") \
        else _AGAIN_TELL


def mute_life(s: Server, now: datetime, conds: dict[str, tuple[int, dict]], talking: bool,
              pod_names: dict[str, str] | None = None,
              web_err: tuple[float, float, int, dict, float] | None = None) -> tuple[dict, dict, list]:
    """Заглушки сервера за тик (app/mute_watch.py): (alert_state mute_live, mute_over, что сделать со
    сроками). Нода молчит - про ее беды панель не знает: судить не о чем, тихие не снимаются, а
    удержание дальше живет по своим правилам (стало хуже по "недоступен" - снимается)."""
    cur = mute_watch.keys(s, now)
    st = s.alert_state or {}
    judged: dict[str, tuple[bool, str] | None] = {}
    unknown = mute_unknown(s.last_report or {}) if talking else set()
    if talking and fs_readonly.states(s.last_report or {}) is None:
        unknown = unknown | {fs_readonly.KIND}  # агент о записи на разделы не говорит
    if talking and cur:
        items = {k for k in cur if mute_watch.item(k)}
        probs = server_problems(s, now, pod_names, web_err)
        shadow = (server_problems(mute_watch.shadow(s), now, pod_names, web_err)  # type: ignore[arg-type]
                  if any(k.startswith(mute_watch.SHADOW_PREFIXES) for k in items) else None)
        present = mute_present(s, now, cur)
        # открытый алерт вида, о котором сейчас не знаем: снуз всего сервера не "тихий"
        open_blind = {k for k in mute_watch.blind_kinds(conds, unknown) if _int(st.get(k)) > 0}
        # заглушка крона под ключом в другом виде маски судится по беде задачи, которую она держит
        alias = cron_watch.mute_alias(s) if any(k.startswith(cron_watch.MUTE_PREFIX) for k in cur) else {}
        judged = {k: mute_watch.judge(alias.get(k, k), conds, probs, shadow, present, items, unknown, open_blind)
                  for k in cur}
    # нода говорит, а источник не прочитан: время вслепую тишиной не считается
    blind = {k for k in cur if judged.get(k) is None} if talking else set()
    live = mute_watch.live_step(st.get(mute_watch.LIVE), cur, judged, now, blind)
    stored: dict[str, str | None] = {str(k): str(v) for k, v in (s.alert_snoozes or {}).items()}
    stored[mute_watch.SERVER] = _aware(s.snooze_until).isoformat() if s.snooze_until else None
    was = st.get(mute_watch.OVER)
    held = (was or {}).get(mute_watch.SERVER) if isinstance(was, dict) else None
    known = {str(t) for v in ((held or {}).get("things") or {}).values() for t in v or []}
    things, sure, track, heal = (snooze_things(s, now, (held or {}).get("track"), known)
                                 if talking and mute_watch.SERVER in cur else ({}, set(), None, {}))
    # пока алерт вида открыт, вернувшаяся беда - та же
    heal = {**heal, **{k: None for k in conds if _int(st.get(k)) > 0}}
    wave = {k for k, (lvl, ctx) in conds.items() if lvl and held and _snooze_wave(s, st, k, lvl, ctx, held, now)}
    over, acts = mute_watch.plan(cur, live, was, conds, stored, now, lift=talking, unknown=unknown,
                                 things=things, sure=sure, heal=heal, wave=wave)
    if track is not None and mute_watch.SERVER in over:
        over[mute_watch.SERVER] = {**over[mute_watch.SERVER], "track": track}
    return live, over, acts


def mute_watch_label(k: str) -> str:
    """Что за заглушка, для журнала: вид словами, у вещи - ее ключ."""
    if k == mute_watch.SERVER:
        return "весь сервер"
    if mute_watch.item(k):
        return k
    base = k.split("@", 1)[0]
    return settings_store.SERVER_ALERT_KINDS.get(base, (base,))[0] + (" (нижние уровни)" if "@" in k else "")


async def evaluate_servers(session_factory, settings: Settings, now: datetime) -> None:
    """Serialize observation and durable admission across scheduler processes.

    Отправка (проход очереди с POST) - после снятия блокировки: иначе соединение с advisory lock
    стояло idle in transaction все время сетевой отправки, а второй экземпляр ждал ее целиком. Проходов
    столько же и в том же порядке, что и без отсрочки: алерты тика, потом его отбои (deferred_drain).
    Принятое в очередь уже записано вместе с состоянием алерта, двойную отправку исключает аренда
    строки доставки (alert_delivery._post_owned), как и для параллельного прохода бота."""
    from app import alert_delivery
    lock = _server_alert_locks.get(session_factory)
    if lock is None:
        lock = _server_alert_locks[session_factory] = asyncio.Lock()
    deferred: list = []
    try:
        async with lock:
            defer = alert_delivery.DEFER.set(deferred)
            try:
                async with session_factory() as lock_session:
                    if lock_session.get_bind().dialect.name == "postgresql":
                        await lock_session.execute(select(func.pg_advisory_xact_lock(
                            func.hashtextextended("kervax/server_alerts", 0))))
                    await _evaluate_servers_serial(session_factory, settings, now)
            finally:
                alert_delivery.DEFER.reset(defer)
    except Exception:
        # стадия упала после приема: принятое уходит сейчас, как ушло бы внутри dispatch
        await alert_delivery.deferred_drain(session_factory, deferred)
        raise
    await alert_delivery.deferred_drain(session_factory, deferred)


_STATE_MAX = 8 * 1024 * 1024


def state_fit(s: Server, state: dict) -> dict:
    """Состояние алертов сервера не тяжелее _STATE_MAX: его читает каждый тик и каждый показ списка. У настоящих
    серверов это десятки КБ, у узла, который видит кластер на тысячи подов, - единицы МБ. Больше - самые тяжелые
    счетчики начинаются заново, открытые алерты помнит лента. И для миграции 0164."""
    sizes = {k: len(json.dumps(v)) for k, v in state.items() if isinstance(v, (dict, list)) and v}
    total = sum(sizes.values())
    for k in sorted(sizes, key=sizes.get, reverse=True):
        if total <= _STATE_MAX:
            break
        log.warning("сервер %s: состояние алертов больше %s МБ, раздел %s начат заново", getattr(s, "name", "?"), _STATE_MAX >> 20, k)
        state = {x: v for x, v in state.items() if x != k}
        total -= sizes[k]
    return state


async def _evaluate_servers_serial(
    session_factory: async_sessionmaker[AsyncSession], settings: Settings, now: datetime
) -> None:
    """Оффлайн-детект и пороговые алерты серверов (по одному алерту на условие,
    recovery при возврате в норму). Каналы/тихие часы — как у остальных алертов."""
    from app import notification_store
    from app.models import NotificationEvent, NotificationStream

    async with session_factory() as session:
        servers = list(
            await session.scalars(select(Server).where(Server.enabled.is_(True)))
        )
        # These observers keep counters separately from admission. Their durable
        # stream owns the announced phase even if the process died before the
        # trailing alert_state commit (including after a recovery).
        instance_phases, gap_phase, gap_at = {}, None, None
        payload = NotificationEvent.payload["message"]
        owned = await session.execute(select(NotificationStream.phase, NotificationEvent.payload,
                                             NotificationEvent.occurred_at).join(
            NotificationEvent, NotificationEvent.id == NotificationStream.last_event_id).where(
                ((payload["notice"]["source_id"].as_integer().in_([s.id for s in servers])) &
                 (payload["kind"].as_string().in_(("docker_down", "docker_loop", "unit_loop", "queue")))) |
                (payload["notice"]["stream"].as_string() == "panel:ingest_gap")))
        for phase, stored, at in owned:
            message = stored.get("message") or {}
            notice = message.get("notice") or {}
            if notice.get("stream") == "panel:ingest_gap":
                gap_phase, gap_at = phase == "fire", at
            instance = notice.get("instance")
            sid, kind = notice.get("source_id"), message.get("kind")
            if isinstance(instance, str) and notice.get("stream") == f"server:{sid}:{kind}:{instance}":
                instance_phases[sid, kind, instance] = phase == "fire"
        unheard = await notification_store.unheard(session)
        cfg = await settings_store.get_alert_config(session, settings)
        muted = await settings_store.get_muted(session)
        rules = await settings_store.get_server_alert_rules(session)
        site_down = (await settings_store.get_site_alert_rules(session)).get("down")
        web_err = await web_error_window(session, now, fixed_mod.web_after(servers))
        fill_hist = await fill_history(session, servers, now)
        metric_hist = await metric_history(session, servers, now)
        windows = list(await session.scalars(select(MaintenanceWindow)))
        # выпуски GitLab из app_settings: в памяти планировщика после старта их нет до стадии
        # "выпуски GitLab", и первый тик давал отбой "GitLab устарел", а следующий - ту же тревогу
        await gitlab_mod.load_feed(session)
        # мониторы - чтобы назвать лежащие в сообщении про сервер, от которого они зависят, и в
        # его отбое сказать, какие поднялись вместе с ним
        mon_by = {i: SimpleNamespace(id=i, name=n, target=t, type=ty, probe_local=pl, probe_server_id=ps,
                                     parent_mode=pm, parent_server_id=pp, last_status=ls, last_checked_at=lc)
                  for i, n, t, ty, pl, ps, pm, pp, ls, lc in (await session.execute(select(
                      Check.id, Check.name, Check.target, Check.type, Check.probe_local,
                      Check.probe_server_id, Check.parent_mode, Check.parent_server_id,
                      Check.last_status, Check.last_checked_at,
                  ).where(Check.enabled.is_(True)))).all()}
        down_checks = [c for c in mon_by.values() if c.last_status == "down"]
        # ноды кластера без агента сверяются со всеми серверами панели, как в списке серверов: только
        # если есть заглушка этой группы, иначе незачем (app/home_mute.py)
        kube_index = (report_data.fleet(kube_coverage.build_index, await session.scalars(select(Server)))
                      if any(str(m).startswith(home_mute.PREFIX + "k-noagent") for x in servers for m in x.alert_mutes or [])
                      else None)
    can_send = alerts.alerts_enabled(cfg) and not muted
    gap_was_announced = gap_phase if gap_phase is not None else bool(_gap_said.get("at"))
    # окна обслуживания: сервер в идущем окне молчит, как под снузом (app/maint.py)
    maint_srv, maint_chk = maint.active(windows, now, cfg.get("tz") or "Europe/Moscow")
    # Зависимости (app/parents.py): кто сейчас молчит, что из-за этого лежит и кто стоит за ним.
    # Сервер за молчащим (или обслуживаемым) родителем про "недоступен" не пишет, он строкой
    # в сообщении про родителя; так же названы лежащие мониторы родителя.
    pidx = await parents_mod.resolve_for(parents_mod.Index(servers), down_checks)
    silent = parents_mod.silent_ids(servers, now, seen_online, panel_just_started(now))
    gap_n, gap_total = (0, 0) if panel_just_started(now) else ingest_gap(
        servers, now, {s.id for s in servers if s.id in maint_srv or s.parent_id in maint_srv
                       or (s.snooze_until is not None and _aware(s.snooze_until) > now)
                       or "offline" in oom_mod.mutes_now(s, now)},
        {s.id for s in servers if s.parent_id in silent},
        (gap_at or _gap_said.get("at") or now) if gap_was_announced else None)
    if gap_was_announced and not gap_n:
        _gap_said["back"] = now
    gap_after = _gap_after(now)
    kids_down: dict[int, list[int]] = {}
    for _c in sorted(down_checks, key=lambda c: c.name):
        for _pid, _why in parents_mod.parents_of(_c, pidx):
            kids_down.setdefault(_pid, []).append(_c.id)
    kids_quiet: dict[int, list[str]] = {}
    for _s in sorted(servers, key=lambda x: x.name):
        if _s.parent_id and _s.id in silent:
            kids_quiet.setdefault(_s.parent_id, []).append(_s.name)

    refused: dict | None = None

    async def refused_why(s: Server) -> str:
        """Последние минуты панель отказывалась принять отчет (app/report_refused.py): почему."""
        nonlocal refused
        if refused is None:
            try:
                async with session_factory() as ses:
                    refused = await report_refused.load(ses)
            except Exception:
                log.warning("не прочитал отказы в приеме отчетов", exc_info=True)
                refused = {}
        return report_refused.reason(s, refused, within=600)

    def deps_tail(sid: int) -> str:
        parts = []
        if kids_quiet.get(sid):
            parts.append(f"↳ за ним молчат: {html.escape(parents_mod.list_text(kids_quiet[sid]))}")
        if kids_down.get(sid):
            names = [mon_by[i].name for i in kids_down[sid]]
            parts.append(f"↳ лежат мониторы: {html.escape(parents_mod.list_text(names))}")
        return "".join("\n" + x for x in parts)

    def kid_links(cs) -> str:
        """Имена мониторов ссылками на монитор: "a, b, c и еще 3"."""
        shown = [tg_fmt.link(c.name, f"{base}/?check={c.id}" if base else "") for c in cs[:tg_fmt.NAMES_MAX]]
        rest = len(cs) - len(shown)
        return ", ".join(shown) + (f" и еще {rest}" if rest > 0 else "")

    def kids_lines(ids, label: str = "") -> list[str]:
        """Мониторы строками по видам: "Сайты: a, b", в отбое с подписью "Поднялись сайты: a"."""
        by: dict[str, list] = {}
        for i in ids:
            if (c := mon_by.get(i)) is not None:
                by.setdefault(_KID_LABEL.get(c.type, "мониторы"), []).append(c)
        return [tg_fmt.cap(f"{label} {what}" if label else what) + ": " + kid_links(cs) for what, cs in by.items()]

    def deps_short(sid: int) -> str:
        """То же для чата: "За ним молчат: a, b", "Сайты: x, y" ссылками на мониторы."""
        parts = []
        if kids_quiet.get(sid):
            parts.append(html.escape(tg_fmt.fact("За ним молчат", tg_fmt.names(kids_quiet[sid]))))
        parts += kids_lines(kids_down.get(sid) or [])
        return "".join("\n" + x for x in parts)

    base = settings.panel_url.rstrip("/")
    threshold = int(cfg.get("flood_threshold", 6))

    def srv_url(s: Server, key: str = "") -> str:
        """Ссылка на деталь сервера. Для типовых алертов добавляем &sec=<раздел>,
        чтобы клик открывал СРАЗУ нужный дашборд (OOM/RAM → «Память», CPU → «CPU» и т.д.).
        Docker-алерты ведут на раздел «Докер» с открытой карточкой хоста и сразу в ее раздел
        (?docker=id&sec=host)."""
        if not (base and s.id is not None):
            return ""
        if key.startswith("docker"):
            return f"{base}/?docker={s.id}" + (f"&sec={_DOCKER_SEC[key]}" if key in _DOCKER_SEC else "")
        if key in _SVC_SEC:
            # ведём СРАЗУ в раздел карточки сервисов ноды: из алерта по очереди человек идёт
            # смотреть, что там накопилось, по сертификату - в сертификаты
            return f"{base}/?services={s.id}&sec={_SVC_SEC[key]}"
        if key in _KUBE_TAB:
            # Раздел "Кубер" с открытым кластером и сразу на нужной вкладке: сроки, Flux,
            # поды. В карточке сервера кластера нет, и ссылка вела мимо.
            return f"{base}/?kube={s.id}&ktab={_KUBE_TAB[key]}"
        if key in _BSRV_SEC:
            return f"{base}/?backupsrv={s.id}&sec={_BSRV_SEC[key]}"
        if key.startswith("backup"):
            return f"{base}/?backup={s.id}" + (f"&sec={_BACKUP_SEC[key]}" if key in _BACKUP_SEC else "")
        sec = _SRV_SECTION.get(key)
        return f"{base}/?server={s.id}" + (f"&sec={sec}" if sec else "")

    base_cache: dict[int, dict[str, float]] = {}
    # имена подов по uid - один раз за тик: воркер без доступа к kube-api пишет поды по uid
    pod_names = report_data.fleet(pod_uid_names, servers)
    # имена нод панели - для сверки с клиентами бэкап-серверов (один раз за тик)
    panel_names = report_data.fleet(panel_server_names, servers)
    # на какие резолверы падает подозрение у каждой ноды с поломкой DNS прямо сейчас: в алерте
    # сказать, что то же у других нод с теми же резолверами (сбой у провайдера, а не на ноде)
    dns_slow_by: dict[int, set[str]] = {}
    for _s in servers:
        with report_data.apart(_s, _SERVER_STAGE):
            _rep = _s.last_report or {}
            if seen_online(_s, now) and dns_problem(_rep):
                dns_slow_by[_s.id] = dns_suspects(_rep)

    async def cause_for(s: Server, key: str) -> str:
        """«Почему» для порогового алерта: кто ест ресурс и не наплыв ли трафика.
        Норму считаем один раз на сервер за тик. Не прочиталась - алерт уходит без
        хвоста: причина это украшение, терять из-за неё сам алерт нельзя."""
        if s.id not in base_cache:
            try:
                async with session_factory() as ses:
                    base_cache[s.id] = await hour_baseline(ses, s.id, now)
            except Exception:
                log.warning("норма трафика для %s не посчиталась", s.name, exc_info=True)
                base_cache[s.id] = {}
        return cause_text(s.last_report or {}, key, base_cache[s.id], now, pod_names)

    def srv_fire(s: Server, key: str, rule: dict, ctx: dict) -> alerts.Msg:
        """Текст срабатывания: дефолт → богатый формат (иконка + имя-ссылкой + суть),
        кастомный шаблон пользователя → рендерим как есть + строка со ссылкой."""
        # url_tail - сразу к событию в разделе (OOM: &oom=<эпизод>)
        tail = ctx.pop("url_tail", "")
        url = srv_url(s, key)
        url += tail if url else ""
        default = settings_store.SERVER_ALERT_KINDS[key][1]
        if rule["text"] == default or rule["text"] in settings_store.LEGACY_SERVER_DEFAULTS:
            # Уровень - первым эмодзи (у диска три уровня, у юнитов и OOM - свои). Истекший срок
            # в кластере - уже поломка, а не напоминание: красным
            level = int(ctx.get("_notice_level") or ctx.get("level") or ctx.get("_lvl") or 1)
            if key == "kube_expiry" and ctx.get("expired"):
                level = max(level, 2)
            detail = _fmt_rule(default, s, ctx)
            if key == "offline" and ctx.get("refused"):
                detail = f"панель не принимает отчет агента: {ctx['refused']}"
            out = _server_alert_text(
                key, s.name, detail, url, icon=srv_short.icon(key, level),
                group=s.group_name or "", ref=f"srv:{s.id}",
                short=srv_short.short(key, ctx, s, detail, level),
            )
        else:
            out = _server_alert_text(key, s.name, _fmt_rule(rule['text'], s, ctx), url,
                                    group=s.group_name or '', ref=f'srv:{s.id}',
                                    level=int(ctx.get('level') or ctx.get('_lvl') or 1))
            if key == "offline" and ctx.get("refused"):
                out = out.tail("\n↳ " + html.escape(f"панель не принимает отчет агента: {ctx['refused']}"))
        # кнопка "заглушить" глушит вещи этого алерта, а не вид целиком (tg_buttons.ITEM_MUTE)
        out.mutes = tg_mute_keys(key, ctx)
        level = int(ctx.get("_notice_level") or ctx.get("level") or ctx.get("_lvl") or 1)
        members = ctx.get("_notice_sig") or ctx.get("sig") or ctx.get("names") or out.mutes or []
        instance = ctx.get("_instance")
        out.notice = {"stream": f"server:{s.id}:{key}" + (f":{instance}" if instance is not None else ""), "phase": "fire",
                      "observed_at": now.isoformat(), "source_id": s.id,
                      "members": [f"{member}|level:{level}" for member in members], "level": level}
        if instance is not None:
            out.notice["instance"] = instance
        # уходит ли и в режиме "только аварии" (app/alert_mode.py)
        out.notice["critical"] = alert_mode.loud(key, level, ctx)
        if ctx.get("_new_mount"):
            # раздел мог быть в этом же эпизоде: освободили и заполнили снова, лента сочла бы повтором
            out.notice["occurrence"] = f"mount:{ctx['mount']}:{now.isoformat()}"
        if key in _NAMES_ARE_NEWS:
            out.notice["news"] = True
        if key == fs_readonly.KIND and ctx.get("_news"):
            # то же у раздела, который починили и который сломался снова, пока открыт алерт по другому
            out.notice["occurrence"] = f"rofs:{now.isoformat()}"
        if key == "pressure":
            out.notice["members"] = sorted({f"{cause}|level:{own_level}" for own_level, cause, _detail
                                             in ctx.get("items") or []})
        if key == "backup_growth" and (ctx.get("items") or {}).get("ts") is not None:
            out.notice.update(phase="event", occurrence=f"backup-run:{ctx['items']['ts']}")
        if key in ("oom", "reboot", "port_new", "access_change", "kube_job"):
            out.notice.update(phase="event", occurrence=ctx.get("_occurrence") or "oom:" + tail)
        if key == "listen_gone":
            fresh = ctx.get("fresh")
            out.listen_episodes = {item["key"]: item["miss"] for item in ctx.get("items") or []
                                   if not fresh or item["key"] in fresh}
        return out

    def instance_back(s: Server, key: str, instance: str, detail: str) -> alerts.Msg:
        message = _server_alert_text(key, s.name, detail, srv_url(s, key), recovery=True,
                                     group=s.group_name or "", ref=f"srv:{s.id}")
        message.notice = {"stream": f"server:{s.id}:{key}:{instance}", "instance": instance,
                          "phase": "recovery", "observed_at": now.isoformat(),
                          "source_id": s.id, "members": [], "level": 0}
        return message

    # Сначала СОБИРАЕМ все переходы за тик (не шлём внутри цикла), чтобы при
    # массовых событиях схлопнуть их в один дайджест. Молчаливые де-эскалации
    # фиксируем всегда; остальные передаем durable queue в одной транзакции
    # с наблюдаемым состоянием. Это не подтверждение получения человеком.
    before_by_id = {s.id: s.alert_state or {} for s in servers}
    cur_by_id = {sid: dict(state) for sid, state in before_by_id.items()}
    changed_ids: set[int] = set()
    fires: list[alerts.Msg] = []
    recoveries: list[alerts.Msg] = []
    fire_apply: list[tuple[int, str, object]] = []  # (sid, key, value)
    rec_apply: list[tuple[int, str, object]] = []
    # объявленное закрыто молча, потому что все заглушено: в историю алертов - строкой закрытия
    quiet_closed: list[tuple[Server, str, str]] = []
    # то же у контейнеров, юнитов в цикле и очередей: (сервер, вид, имя, почему). Их ленту закрываем
    # вместе с состоянием: по ней сборщик узнает, открыт ли алерт
    inst_closed: list[tuple[Server, str, str, str]] = []
    # известные проблемы, которые сборщик обновил или закрыл: (sid, вид, at записи, новая|None)
    known_upd: list[tuple[int, str, str | None, dict | None, str]] = []
    # отметки напоминаний известных проблем: пишутся вместе с fire_apply, после доставки
    known_remind: list[tuple[int, str, str | None, dict | None, str]] = []
    # новые известные проблемы: что было при подключении сервера (sid, вид, запись)
    known_add: list[tuple[int, str, dict]] = []
    # сервер закрыл подключение сам (вышел ONBOARD_MAX): sid -> что стало известным
    onboard_closed: dict[int, list[str]] = {}
    # мьют поломки диска снят сам, диск заменили и массив собрался: (sid, текст)
    mute_lift: list[tuple[int, str, str]] = []
    # заглушка "до нового" переходит на сузившийся набор: (sid, старый ключ, новый)
    mute_swap: list[tuple[int, str, str]] = []
    # сроки временных заглушек (app/mute_watch.py): (sid, ключ, срок, который должен стоять, новый | None,
    # запись в журнал)
    snooze_put: list[tuple[int, str, str | None, str | None, str]] = []
    # отметки "не следить" у сроков кластера: секрет обновили или удалили (sid, ключ, at, новая|None)
    kexp_upd: list[tuple[int, str, str, dict | None]] = []
    # отметки "починили" (app/fixed.py): закрыта, не подтвердилась или отслужила (sid, вид, at, новая|None)
    fixed_upd: list[tuple[int, str, str | None, dict | None]] = []
    # где в очередях начинается каждый сервер: у серверов на подключении после цикла
    # отправляется только офлайн и критичный диск (onboard_mod.split)
    marks: list[tuple[int | None, int, int, int, int]] = []
    onboarding: set[int] = set()
    # режим не "прод" (app/alert_mode.py) или остались отметки о промолчанном: после цикла тихое не
    # отправляется, как и отбой того, о чем не говорили
    modes: dict[int, str] = {}
    probes_left = _LIVENESS_PER_TICK
    live_common = report_data.fleet(liveness.shared, servers)  # адреса, общие для нескольких серверов: там только SSH

    offline_level: dict[int, int] = {}  # дошло ли молчание до алерта (для app/behind.py)

    report_gap = _report_gap(session_factory, now)
    before_cache: dict = {}  # что менялось перед сбоем (_with_before)

    def apply(sid: int, key: str, value: object) -> None:
        cur_by_id[sid][key] = value
        changed_ids.add(sid)

    def silent_repeat(s: Server, st: dict, key: str, level: int, ctx: dict, was: dict) -> None:
        """Вернулось после отбоя, продолжение прежней тревоги: открыта, но молчит ("<вид>_hush")."""
        if key == "pressure" and alert_mode.of(s) == alert_mode.CRITICAL:
            # о чем говорили в прошлый раз: иначе каждый тик был бы новой тревогой, и
            # отсчет до "держится уже 3 ч" начинался бы заново
            apply(s.id, "pressure_told", sorted(was.get("sig") or []))
        apply(s.id, key, level)
        if st.get(alert_mode.MARK + key):
            apply(s.id, alert_mode.MARK + key, None)  # дальше молчит как повтор сказанного
        apply(s.id, f"{key}_hush", now.isoformat())
        apply(s.id, f"{key}_told_lvl", int(was.get("lvl") or level))
        if "sig" not in ctx and _who(ctx):
            apply(s.id, f"{key}_who", _who(ctx))
        if key == "backup_custom":
            apply(s.id, f"{key}_ver", custom_backups.helper_version(s))
        if "sig" in ctx:
            # перечень сказанного - с прошлой волны: новое в нем придет новостью
            apply(s.id, f"{key}_sig", sorted(ctx.get("sig") or []))
            apply(s.id, f"{key}_told", sorted(set(was.get("sig") or []) | set(ctx.get("sig") or [])))

    def instances_mended(s: Server, st: dict, names: list[str], off: set[str]) -> None:
        """Вещи, починенные под удержанным снузом: алерт закрыт сейчас, иначе новая поломка сошла бы за прежнюю.
        Отбой - как у остальных видов под снузом. off - виды, об отбое которых молчат."""
        rep = s.last_report or {}
        for key in names:
            kind, _, name = key.partition(":")
            if kind not in _INST_STATE:
                continue
            where, flag = _INST_STATE[kind]
            told = alert_mode.is_open(st, key) or bool(instance_phases.get((s.id, kind, name)))
            box = dict(st.get(where) or {})
            if name in box:
                clean = {"docker_down": {"down": False, "down_since": None}, "docker_loop": {"loop": False, "loops": []},
                         "unit_loop": {"hits": []}}.get(kind)
                box[name] = {**(box[name] or {}), **clean, flag: False} if clean else False
                if box != st.get(where):
                    apply(s.id, where, box)
            if kind == "queue" and name in (st.get("queues_since") or {}):
                apply(s.id, "queues_since", {k: v for k, v in st["queues_since"].items() if k != name} or None)
            if not told:
                continue
            what = f"{name} больше не перезапускается"
            if kind in ("docker_down", "docker_loop"):
                c = next((c for c in (rep.get("docker") or {}).get("containers") or []
                          if (c.get("name") or "").strip() == name), None)
                if c is None:
                    inst_closed.append((s, kind, name, "контейнера больше нет"))
                    continue
                if kind == "docker_down":
                    what = f"контейнер {name} " + ("снова работает" if (c.get("state") or "").lower() == "running"
                                                   else "остановлен штатно, тревога снята")
            elif kind == "queue":
                q = next((q for b in queue_watch.brokers(rep) for q in b["queues"]
                          if isinstance(q, dict) and queue_key(b["source"], q) == name), None)
                if q is None:
                    inst_closed.append((s, kind, name, "очереди больше нет"))
                    continue
                what = f"очередь {q.get('name') or '?'} снова в норме, {queue_depth(q)}"
            rule = rules.get(kind)
            if rule and rule["enabled"] and kind not in off and _rule_scope_ok(rule, s) and name not in item_mutes(
                    s, now, {"queue": queue_watch.MUTE_PREFIX, "unit_loop": "unit:"}.get(kind, f"{kind}:")):
                recoveries.append(instance_back(s, kind, name, what))
            else:
                inst_closed.append((s, kind, name, "утих под заглушкой"))

    async def one_server(s: Server) -> None:
        """Все признаки одного сервера за тик. Своей функцией, чтобы исключение на одной ноде
        (неожиданное поле в отчете, новый агент) не роняло серверные алерты всего парка: раньше
        цикл шел без единого try, и стадия падала каждый тик, включая "недоступен"."""
        nonlocal probes_left
        st = cur_by_id[s.id]
        marks.append((s.id, len(fires), len(fire_apply), len(recoveries), len(rec_apply)))
        # снуз: сервер временно приглушён — новых алертов не шлём и не записываем (после снуза
        # оставшаяся проблема сработает). Но начало проблем (<вид>_since, _from) ведем и ушедшее
        # снимаем: иначе на главной до конца снуза висела ушедшая беда, а новая не появлялась
        quiet_srv = s.snooze_until is not None and _aware(s.snooze_until) > now
        if not quiet_srv and s.id in maint_srv:
            # идет окно обслуживания: то же, что снуз, после окна оставшееся сработает. Кроме
            # перезагрузки: в окне она плановая, после окна "перезагружен" было бы ложной тревогой
            if s.rebooted_at is not None and st.get("reboot_at") != _aware(s.rebooted_at).isoformat():
                apply(s.id, "reboot_at", _aware(s.rebooted_at).isoformat())
            quiet_srv = True
        # Только что добавленный сервер: первые минуты ставятся helper'ы, и первые отчеты
        # неполные (у сервера бэкапов "чистка не работает" ушла через минуту после добавления и
        # через минуту отбилась). Состояние не трогаем: что останется, придет после тишины.
        created = getattr(s, "created_at", None)
        if created is not None and 0 <= (now - _aware(created)).total_seconds() < _NEW_SERVER_QUIET:
            return
        # Идет подключение (app/onboard.py): пороги придерживаются, события молча двигают отметку
        onb = onboard_mod.active(s, now)
        if onb:
            onboarding.add(s.id)
            if not st.get("onboard"):
                apply(s.id, "onboard", 1)
        mode = alert_mode.of(s)
        if alert_mode.sweep(st):
            changed_ids.add(s.id)
        if mode != alert_mode.PROD or any(k.startswith(alert_mode.MARK) for k in st):
            modes[s.id] = mode
        # заглушённые типы: постоянные мьюты + точечный ВРЕМЕННЫЙ снуз отдельных
        # типов (напр. приглушить OOM на день, но продолжать слать offline/CPU)
        mutes = set(s.alert_mutes or [])
        for k, until in (s.alert_snoozes or {}).items():
            u = _parse_iso(until)
            if u is not None and u > now:
                mutes.add(k)
        # Отбой «мигания» проверяем каждый тик, а не на переключении: успокоившаяся
        # нода переключений и не делает — иначе флаг висел бы вечно. Окно - от последнего
        # переключения: серия, которая еще идет, не "утихла" через полчаса от своего начала.
        # Что с нодой сейчас - после условий (flap_calm ниже)
        flap_calm = False
        if st.get("flap_muted") and not quiet_srv:
            fs = _parse_iso(st.get("flap_last") or st.get("flap_since") or "")
            flap_calm = fs is None or (now - fs).total_seconds() > _FLAP_WINDOW
        # То же для пороговых метрик: за окно ни одного нового захода - снова
        # разрешаем алерты. Отбой шлём, только если метрика реально вернулась в
        # норму, иначе «снова в норме» было бы неправдой.
        flap_back: list[str] = []
        flap_stuck: list[str] = []  # серия кончилась, а уровень, записанный молча, так и висит
        for fk in _FLAP_METRIC_KINDS:
            if quiet_srv or not st.get(f"flap_{fk}_muted"):
                continue
            fs = _parse_iso(st.get(f"flap_{fk}_last") or st.get(f"flap_{fk}_since") or "")
            if fs is not None and (now - fs).total_seconds() <= _FLAP_METRIC_WINDOW:
                continue
            if int(st.get(fk, 0)):
                flap_stuck.append(fk)  # решается после условий: что с метрикой сейчас
                continue
            apply(s.id, f"flap_{fk}_muted", 0)
            apply(s.id, f"flap_{fk}_count", 0)
            apply(s.id, f"flap_{fk}_last", None)
            flap_back.append(fk)
        talking = seen_online(s, now)
        # Persist ordering evidence across scheduler/session restarts. Delivery of
        # an older report or one frozen point cannot prove continuous recovery.
        progress, report_fresh, report_epoch = report_progress.step(
            st.get(report_progress.KEY), s.last_report or {}, now, max_gap=report_gap,
            same_gap=report_progress.MAX_SAME_SECONDS)  # агент шлет отчет чаще 2 мин: тот же отчет дольше - замер
        if progress is not None and progress != st.get(report_progress.KEY):
            apply(s.id, report_progress.KEY, progress)
        rep = s.last_report or {}
        blind = unobserved.kinds(rep, st, now)  # что отчет не показал: состояние этих видов не трогаем
        backup_host = _bsrv_role(rep, s) or bsrv_mirror.is_mirror(s)
        reset = {}
        if talking and report_fresh and not report_epoch:
            # данные вида снова целые: время без них в выдержку отбоя не идет, накопленное до них остается
            for state_key, value in _calm_resumed(st, blind, now).items():
                apply(s.id, state_key, value)
                reset[state_key] = value
        if talking and report_fresh:
            retired = ["disk_slow"] if backup_host else ["backup_transfer"]
            if backup_host and st.get("pressure_res") == "io":
                retired.append("pressure")
            for key in retired:
                if st.get(key) and not st.get(f"{key}_quiet") and not st.get(f"{key}_hush"):
                    quiet_closed.append((s, key, "для этой роли сервера действует другая проверка диска"))
                tail = _closed_tail(key, st)
                tail += [(f"{key}_{suffix}", None) for suffix in ("since", "from", "cool", "was", "quiet", "res")]
                for state_key, value in tail:
                    if st.get(state_key):
                        apply(s.id, state_key, value)
                        reset[state_key] = value
            if not backup_host and st.get(backup_transfer.STATE):
                apply(s.id, backup_transfer.STATE, None)
        # Own per-object holds are evaluated inside _server_conditions. A new
        # observation epoch must start them afresh before deriving a zero level.
        original_state = s.alert_state
        if report_epoch:
            reset.update({f"{key}_hold": None for key in _OWN_SETTLE})
            for token in original_state or {}:
                if ((token.endswith("_cool") and token[:-5] in settings_store.SERVER_ALERT_KINDS)
                        or token == "web_5xx_since"):
                    reset[token] = None
                    if st.get(token) is not None:
                        apply(s.id, token, None)
        if reset:
            s.alert_state = {**(original_state or {}), **reset}
        try:
            conds = _server_conditions(s, now, web_err.get(s.id), pod_names, fill_hist.get(s.id),
                                       metric_hist.get(s.id, []), report_epoch=report_epoch, report_fresh=report_fresh,
                                       notice_observed=not quiet_srv)
        finally:
            if reset:
                s.alert_state = original_state
        # источник молчит трое суток: открытый по нему алерт закрывается, о самом молчании сказал agent_blind
        waits = blind | {k for k in unobserved.HELPER if k not in conds} if report_fresh else blind
        if talking and (waits or st.get(unobserved.SINCE)):
            # до чата тревога еще не дошла: закрыть молча - о беде не узнал бы никто
            shown = {k for k, (lvl, cx) in conds.items() if lvl and not _held_only(cx)} - unobserved.remembered(rep)
            since, late = unobserved.overdue(st, waits, shown, now,
                                          {k for k in waits if f"server:{s.id}:{k}" in unheard})
            if since != (st.get(unobserved.SINCE) or {}):
                apply(s.id, unobserved.SINCE, since or None)
            for key in late:
                conds.pop(key, None)  # посчитано вместе с объявленным: уровень вернулся бы в этом же тике
                if not st.get(f"{key}_quiet") and not st.get(f"{key}_hush"):
                    quiet_closed.append((s, key, _LOST_WHY))
                for state_key, value in _closed_tail(key, st) + [(f"{key}_{x}", None) for x in ("since", "from", "cool", "was", "quiet", "blind", "hold")]:
                    if st.get(state_key):
                        apply(s.id, state_key, value)
        elif not talking and st.get("offline"):
            # сервер лежит целиком: об этом свой алерт, а срок молчания источника пойдет заново
            if st.get(unobserved.SINCE):
                apply(s.id, unobserved.SINCE, None)
            if any(str(v).startswith("?") for v in (st.get(_INST_GONE) or {}).values()):
                apply(s.id, _INST_GONE, {k: v for k, v in st[_INST_GONE].items() if not str(v).startswith("?")} or None)
            if st.get("docker_lost"):
                apply(s.id, "docker_lost", None)
        offline_level[s.id] = conds.get("offline", (0, {}))[0]
        if flap_calm:
            apply(s.id, "flap_muted", 0)
            apply(s.id, "flap_count", 0)
            apply(s.id, "flap_last", None)
            if not conds.get("offline", (0, {}))[0]:
                recoveries.append(
                    _server_alert_text(
                        "offline", s.name, "связь снова стабильна",
                        srv_url(s, "offline"), recovery=True, group=s.group_name or "",
                    )
                )
            elif st.get("offline"):
                # Серия кончилась тем, что нода легла и лежит: "стабильна" было бы неправдой, а
                # молча записанное отключение так и не дало бы "недоступен". Обычный алерт ниже
                apply(s.id, "offline", 0)
                apply(s.id, "offline_said", 0)
        transfer = conds.get("backup_transfer", (0, {}))[1]
        # Эти pending-состояния должны обновляться даже при unknown/нулевом уровне:
        # иначе первый час не накопится, а пропуск источника одолжит старую выдержку.
        for fk in ("flux_down", "flux_stale"):
            cx = conds.get(fk, (0, {}))[1]
            eps = None if quiet_srv else cx.get("eps")
            if f"{fk}_eps" in st or "eps" in cx:
                if st.get(f"{fk}_eps") != (eps or None):
                    apply(s.id, f"{fk}_eps", eps or None)
        fc_notice = conds.get("disk_forecast", (0, {}))[1].get("notice")
        if fc_notice != st.get(forecast_notice.STATE):
            apply(s.id, forecast_notice.STATE, fc_notice)
        # До пообъектного учета открытые алерты не сохраняли sig/told. Первый
        # наблюдаемый набор уже объявлен: обновление панели не новая проблема.
        # Запоминаем его до выдержки, чтобы новый объект затем не потерялся.
        # У kube_cron перечня CronJob раньше не было тоже: объявленным считаем то, что видно сейчас
        # Так же у видов, которые стали вести перечень позже (_SIG_LATE)
        for nk in ("flux_down", "flux_stale", "disk_forecast", *_SIG_LATE):
            cx = conds.get(nk, (0, {}))[1]
            if st.get(nk) and f"{nk}_sig" not in st and f"{nk}_told" not in st:
                members = (set(cx.get("sig") or []) if nk in _SIG_LATE
                           else set(cx.get("eps") or {}) if nk != "disk_forecast" else {
                    key for key, entry in (cx.get("notice") or {}).get("members", {}).items()
                    if entry.get("active")})
                if members or cx.get("_complete", False):
                    apply(s.id, f"{nk}_sig", sorted(members))
                    apply(s.id, f"{nk}_told", sorted(members))
        if talking and report_fresh and transfer.get("_complete") and transfer["sample"] != st.get(backup_transfer.STATE):
            apply(s.id, backup_transfer.STATE, transfer["sample"])
        for fk in flap_stuck:
            # Заход серии мигания записан молча и с тех пор держится: серия кончилась, а метрика
            # выше порога. Уровень с нуля - ниже уйдет обычный алерт; ушло в этом же тике - отбой.
            # Нода молчит, отчет несвежий или источник неполный: о метрике ничего не известно,
            # серия ждет (как и все остальное у молчащей ноды)
            if not talking or not report_fresh or fk not in conds or not conds[fk][1].get("_complete", True):
                continue
            apply(s.id, f"flap_{fk}_muted", 0)
            apply(s.id, f"flap_{fk}_count", 0)
            apply(s.id, f"flap_{fk}_last", None)
            if conds[fk][0]:
                apply(s.id, fk, 0)
            # ушло - отбой дает основной цикл со своей выдержкой (_SETTLE_S), а не серия
        for fk in flap_back:
            # тот же текст, что у обычного отбоя: "CPU снова в норме, 79%", а не без цифры
            recoveries.append(_server_alert_text(
                fk, s.name, _recovery_short(fk, st, conds.get(fk, (0, {}))[1], s),
                srv_url(s, fk), recovery=True, group=s.group_name or "",
            ))
        # Нода молчит: про ее CPU, память и диски ничего не известно. Все, кроме самого
        # "недоступен", замирает как было: ни срабатываний, ни отбоев, ни сброса выдержек.
        # Иначе пороговые условия на молчащей ноде падали в ноль, и объявленный CPU получал
        # "снова в норме" ровно тогда, когда нода пропала (и после каждого деплоя панели).
        # Unknown time cannot fill the recovery hold. Missing/stale helper data,
        # an incomplete source and an offline node break continuous confirmation.
        # Поле вида выброшено приемом, а беды по остальным данным не видно - выдержка на паузе
        # (<вид>_blind - с какого момента): иначе запись, кривая через раз, не дала бы отбоя никогда
        paused = {k for k in blind if st.get(k) and talking and report_fresh and not report_epoch
                  and (k in _OWN_SETTLE or k not in conds or conds[k][1].get("cool")
                       or not conds[k][0] and not _pending(conds[k][1]))}
        for k in blind | {x[:-6] for x in st if x.endswith("_blind")}:
            at = (st.get(f"{k}_blind") or now.isoformat()) if k in paused else None
            if k in settings_store.SERVER_ALERT_KINDS and st.get(f"{k}_blind") != at:
                apply(s.id, f"{k}_blind", at)
        for state_key in list(st):
            if not st.get(state_key) or state_key[:-5] in paused:
                continue
            kind = (state_key[:-5] if state_key.endswith(("_calm", "_cool"))
                    else "web_5xx" if state_key == "web_5xx_since" else "")
            if kind in settings_store.SERVER_ALERT_KINDS and (
                not talking or not report_fresh or report_epoch or kind not in conds
                or not conds[kind][1].get("_complete", True)
            ):
                apply(s.id, state_key, None)
        warm = talking and boot_warmup.server_warming(s, now)
        # Починили (app/fixed.py): отметка, которую сборщик еще не закрыл. Беды по виду нет (или ее
        # держит только выдержка отбоя) - уровень в ноль в этом же тике и отбой сразу, с тем, кто
        # отметил. Беда есть: у состояния отметка снимается (не подтвердилась), у счетчика остается
        # началом счета - это уже повтор после отметки, алерт идет как обычно. Отслужившие уходят
        fix_now: dict[str, dict] = {}
        for fk, ent in (s.alert_fixed or {}).items():
            if not isinstance(ent, dict):
                continue
            if fixed_mod.expired(ent, now):
                fixed_upd.append((s.id, fk, ent.get("at"), None))
                continue
            if ent.get("done") or not talking or not report_fresh or fk in blind:
                continue
            if fk in fixed_mod.STATE and (fk not in conds or not conds[fk][1].get("_complete", True)
                                          or fk == fs_readonly.KIND and fs_readonly.unsure(s) and not fs_readonly.broken(conds[fk][1])):
                continue  # a state acknowledgment still needs an observed state
            if fk in conds:
                f_lvl, f_ctx = conds[fk]
                if fixed_mod.broken(fk, f_lvl, f_ctx):
                    fixed_upd.append((s.id, fk, ent.get("at"),
                                      {**ent, "done": now.isoformat()} if fk in fixed_mod.WINDOW else None))
                    continue
                conds[fk] = (0, {**f_ctx, "items": [], "hold": {}, "cool": None, "since": None, "sig": []})
            fix_now[fk] = ent
            fixed_upd.append((s.id, fk, ent.get("at"), {**ent, "done": now.isoformat()}))
        # Жизнь заглушек (app/mute_watch.py): есть ли сейчас то, что глушит каждая, тихие временные
        # снимаются, кончившиеся при живой проблеме держатся. Стало хуже - заглушка снимается в этом
        # же тике, и алерт идет как обычно
        mended: list[str] = []
        if s.alert_mutes or s.alert_snoozes or s.snooze_until or st.get(mute_watch.OVER) \
                or st.get(mute_watch.LIVE) != {}:
            m_live, m_over, m_acts = mute_life(s, now, conds, talking, pod_names, web_err.get(s.id))
            mended = mute_watch.forgotten(st.get(mute_watch.OVER), m_over)
            # Что было до удержания снуза вида, знаем по учтенному до этого тика: замеченное в нем же - новость
            for mk, had in (("kube_job", lambda: st.get("kube_jobs_pending") or ()),
                            ("port_new", lambda: open_ports.known_names(s, st))):
                if mk in m_over and "names" not in m_over[mk]:
                    m_over[mk] = {**m_over[mk], "names": {mk: sorted(had())}}
            if m_live != st.get(mute_watch.LIVE):
                apply(s.id, mute_watch.LIVE, m_live)
            if (m_over or None) != (st.get(mute_watch.OVER) or None):
                apply(s.id, mute_watch.OVER, m_over or None)
            for mk, expect, new_u, why in m_acts:
                snooze_put.append((s.id, mk, expect, new_u, f"{mute_watch_label(mk)}: {why}" if why else ""))
                if new_u is None and why:
                    mutes.discard(mk)
                    if mk == mute_watch.SERVER:
                        quiet_srv = s.id in maint_srv
        # Сервисные алерты сервера молчат (app/alert_category.py): их виды - как под снузом вида. После
        # жизни заглушек: снятый там снуз вида не возвращает его, пока молчат сервисные
        # own_mutes - без нее: отбой объявленного до заглушки идет по ним (как у снуза вида), а то он
        # пришел бы пачкой после снятия, при бессрочной - никогда
        # Юниты инфраструктуры (docker, kubelet, sshd: alert_category.INFRA_UNITS) - devops. Лежит такой
        # сейчас или он в объявленном - вид units не в svc_mute и алертит как обычно, вместе с ним в
        # сообщении и юниты приложений (новый упавший юнит приложения - тоже новостью; доставка
        # пропускает его по docker.service в участниках, alert_category.infra_keys). Иначе упавший демон
        # Docker под заглушкой не дал бы ни одного алерта
        svc_mute = alert_category.muted_kinds(s, now, conds.get("units", (0, {}))[1].get("sig") or [])
        own_mutes = set(mutes)
        mutes |= svc_mute
        named_held = {k for k in mute_watch.NAMED_HELD if k in (st.get(mute_watch.OVER) or {})
                      and k not in svc_mute and k not in (s.alert_mutes or [])}
        # состояние дебаунса ведём КАЖДЫЙ тик, даже без смены уровня алерта — иначе
        # оно не накопится (при level==prev цикл ниже делает continue без записи).
        # «<тип>_since» — момент начала «жарки» (по времени); throttle — «_streak».
        for k, (_lvl, cx) in conds.items():
            if not talking and k != "offline":
                continue
            if k != "offline" and (not report_fresh or (
                    not _lvl and not cx.get("_complete", True) and not (k in blind and _pending(cx)))):
                continue
            # У уже открытых алертов запоминаем прежний уровень до первой деэскалации,
            # в том числе во время обслуживания или мьюта.
            prev_lvl = int(st.get(k, 0))
            if (0 < _lvl < prev_lvl and not st.get(f"{k}_told_lvl")
                    and not st.get(f"{k}_hush") and not st.get(f"{k}_quiet")):
                apply(s.id, f"{k}_told_lvl", prev_lvl)
                if k == "pressure" and prev_lvl >= 2 and st.get("pressure_res") in ("thrash", "dstate"):
                    apply(s.id, "pressure_told", [st["pressure_res"]])
            if quiet_srv:
                # снуз и окно обслуживания: выдержка пойдет с их конца (в окне чистят тот самый
                # диск, алерт сразу после окна был бы про то, что еще доделывают)
                if st.get(f"{k}_since"):
                    apply(s.id, f"{k}_since", None)
            elif "since" in cx and st.get(f"{k}_since") != cx["since"]:
                apply(s.id, f"{k}_since", cx["since"])
            if "streak" in cx and int(st.get(f"{k}_streak", 0)) != cx["streak"]:
                apply(s.id, f"{k}_streak", cx["streak"])
            # пик частоты CPU ноды (cpu_cap): {"mhz", "at"}
            if "peak" in cx and st.get(f"{k}_peak") != cx["peak"]:
                apply(s.id, f"{k}_peak", cx["peak"])
            # с какого момента подряд тормозит каждый резолвер DNS (для "Что сломано")
            if "res" in cx and (st.get(f"{k}_res") or {}) != cx["res"]:
                apply(s.id, f"{k}_res", cx["res"] or None)
            # гистерезис CPU и RAM: с какого момента значение ниже линии снятия
            if "cool" in cx and st.get(f"{k}_cool") != cx["cool"]:
                apply(s.id, f"{k}_cool", cx["cool"])
            # какие карты и диски греются (unobserved.watch_hot): {} у открытого алерта - все остыли
            if "hot" in cx and st.get(f"{k}_hot") != cx["hot"]:
                apply(s.id, f"{k}_hot", cx["hot"])
            if "hot_tick" in cx and st.get(f"{k}_hot_tick") != cx["hot_tick"]:
                apply(s.id, f"{k}_hot_tick", cx["hot_tick"])
            # разделы из "<вид>_who" ниже критичного порога и с какого момента; ушедшие забываем
            if "_who_low" in cx and (st.get(f"{k}_who_low") or {}) != cx["_who_low"]:
                apply(s.id, f"{k}_who_low", cx["_who_low"] or None)
            if "_who_left" in cx:
                apply(s.id, f"{k}_who", cx["_who_left"])
            # среднее за полчаса, которое держит алерт CPU, RAM, температур и conntrack
            if "avg" in cx and st.get(f"{k}_avg") != cx["avg"]:
                apply(s.id, f"{k}_avg", cx["avg"])
            # выдержка отбоя упавших юнитов: с какого момента юнита нет среди упавших
            if "hold" in cx:
                hold = dict(cx["hold"])
                if k in paused:  # выдержка пропавших - на паузе, а не вышла
                    hold |= {n: v for n, v in (st.get(f"{k}_hold") or {}).items() if n not in hold and n not in cx.get("sig", ())}
                if (st.get(f"{k}_hold") or {}) != hold:
                    apply(s.id, f"{k}_hold", hold or None)
            # виды сроков кластера, о которых открыт алерт (kube_expiry.near_kinds)
            if "kinds" in cx and (st.get(f"{k}_kinds") or []) != cx["kinds"]:
                apply(s.id, f"{k}_kinds", cx["kinds"] or None)
            # эпизоды упавших юнитов до алерта: с какого момента лежит и сколько раз упал подряд
            if "eps" in cx and (st.get(f"{k}_eps") or {}) != cx["eps"]:
                apply(s.id, f"{k}_eps", None if quiet_srv and k in ("flux_down", "flux_stale") else cx["eps"] or None)
            # с какого момента проблема видна - для "Что сломано" ("sda изношен - 2 дня");
            # ведем для любого вида и до проверки мьютов: заглушенное тоже остается проблемой
            frm = st.get(f"{k}_from")
            if _lvl > 0 and not frm:
                apply(s.id, f"{k}_from", now.isoformat())
            elif _lvl <= 0 and frm:
                apply(s.id, f"{k}_from", None)
        # Вид выпал из условий (источник выключен, правило вида больше не считается): его выдержка
        # срабатывания ничья. Иначе сверка после обслуживания называла бы его сломанным вечно, а
        # вернувшийся вид сработал бы сразу по давнему началу. Короткий сбой источника (kube API
        # ответил 403 на один отчет из десяти) выдержку не сбрасывает: стираем, только когда вида
        # нет дольше _since_gone_hold (с какого момента нет - since_gone)
        if talking and report_fresh:
            gone_old = st.get(_SINCE_GONE) or {}
            gone = {}
            for k in settings_store.SERVER_ALERT_KINDS:
                if k in conds or not st.get(f"{k}_since"):
                    continue
                at = _parse_iso(str(gone_old.get(k) or ""))
                if at is None:
                    gone[k] = now.isoformat()
                elif (now - at).total_seconds() > _since_gone_hold(s):
                    apply(s.id, f"{k}_since", None)
                else:
                    gone[k] = gone_old[k]
            if gone != gone_old:
                apply(s.id, _SINCE_GONE, gone or None)
        # These kinds own their per-object recovery hold and bypass _SETTLE_S.
        # A missing source must invalidate that hold as well as the common calm.
        for key in _OWN_SETTLE:
            if st.get(f"{key}_hold") and key not in paused and (
                not talking or not report_fresh or key not in conds
                or not conds[key][1].get("_complete", True)
            ):
                apply(s.id, f"{key}_hold", None)
        # Алерт своего бэкапа, открытый панелью до правила автодеплоя: версия helper'а при открытии
        # неизвестна. Пока helper старше правила, запоминаем ее - тихое закрытие будет только после
        # перехода через 0.56 (custom_backups.gone)
        if talking and int(st.get("backup_custom", 0)) and st.get("backup_custom_ver") is None:
            hv = custom_backups.helper_version(s)
            if hv and custom_backups.before_rule(hv):
                apply(s.id, "backup_custom_ver", hv)
        # О чьих дампах открыт алерт проверки восстановления и с какого времени о них ничего не известно
        # (backup_verify.verdict)
        if talking and report_fresh and int(st.get("backup_restore", 0)) and backup_verify.block(s.last_report or {}):
            who = sorted({*(st.get("backup_restore_who") or []), *backup_verify.broken(s.last_report or {})})
            if who != (st.get("backup_restore_who") or []):
                apply(s.id, "backup_restore_who", who)
            # закрытие по сроку тоже ждет _SETTLE_S: отсчет не сбрасываем, пока оно не случилось
            waits = "backup_restore" not in conds or bool(conds["backup_restore"][1].get("_unknown"))
            if waits != bool(st.get("backup_restore_wait")):
                apply(s.id, "backup_restore_wait", now.isoformat() if waits else None)
        if quiet_srv:
            # Сервер в снузе или в окне обслуживания. Стало легче - уровень молча вниз; объявленное
            # ушло совсем - отбой (снуз ставят, чтобы не слышать повторов, а не чтобы не узнать, что
            # починилось). Новое не пишем: после снуза оно придет алертом
            instances_mended(s, st, mended, own_mutes)
            held_srv = (st.get(mute_watch.OVER) or {}).get(mute_watch.SERVER)
            ro_lvl, ro = conds.get(fs_readonly.KIND, (0, {}))
            if ro_lvl and (healed := set(ro.get("healed") or [])):
                for suf in ("_sig", "_told"):  # как вне снуза: новый сбой раздела - новость
                    if healed & set(st.get(fs_readonly.KIND + suf) or []):
                        apply(s.id, fs_readonly.KIND + suf, sorted(set(st[fs_readonly.KIND + suf]) - healed))
            for key, (level, ctx) in conds.items():
                if level and st.get(f"{key}_calm") and key not in _NO_SETTLE:
                    apply(s.id, f"{key}_calm", None)  # вернулось, пока ждали отбоя: та же тревога
                if held_srv and talking and level and not int(st.get(key, 0)) and _snooze_wave(s, st, key, level, ctx, held_srv, now) \
                        and not _muted(key, level, mutes) and report_fresh and not onb and ctx.get("_complete", True) \
                        and not (warm and key in _BOOT_HOLD) \
                        and (rule := rules.get(key) or _fallback_rule(key))["enabled"] and _rule_scope_ok(rule, s):
                    # повтор после отбоя: молчит, как без снуза, а отсчет до "вернулось и держится" идет
                    silent_repeat(s, st, key, level, ctx, _repeat_of(st, key, level, ctx, mode, now) or {})
                    continue
                if (not talking and key != "offline") or level >= int(st.get(key, 0)):
                    continue
                if key != "offline" and (not report_fresh or report_epoch or not ctx.get("_complete", True)):
                    continue
                if not level and (gone_why := _gone_why(s, key, st, ctx, now)):
                    # та же выдержка, что вне снуза: одного скана мало
                    calm = _parse_iso(str(st.get(f"{key}_calm") or ""))
                    if calm is None:
                        apply(s.id, f"{key}_calm", now.isoformat())
                        continue
                    if (now - calm).total_seconds() < _SETTLE_S:
                        continue
                    quiet_closed.append((s, key, gone_why))
                    rec_apply.extend((s.id, k2, v2) for k2, v2 in _closed_tail(key, st))
                    continue
                if level or key in _SILENT_RECOVERY or (key in _FLAP_METRIC_KINDS and st.get(f"flap_{key}_muted")):
                    apply(s.id, key, level)
                    continue
                # Отбой - как вне снуза: после устойчивой нормы (_SETTLE_S), заглушенное объявленное -
                # закрытие без отбоя, и прошлый отбой запоминается для тихого повтора (_again_of)
                if key not in _NO_SETTLE and key not in _OWN_SETTLE and _SETTLE_S > 0 and key not in fix_now:
                    calm = _parse_iso(str(st.get(f"{key}_calm") or ""))
                    if calm is None:
                        apply(s.id, f"{key}_calm", now.isoformat())
                        continue
                    if (now - calm).total_seconds() < _SETTLE_S:
                        continue
                old_sig = set(st.get(f"{key}_sig") or [])
                if old_sig and _sig_all_quiet(s, key, old_sig, now):
                    why = _sig_rule_why(s, key, old_sig, now)
                    quiet_closed.append((s, key, f"больше не считаем проблемой: {why}" if why
                                         else "все, о чем был алерт, заглушено"))
                    rec_apply.extend((s.id, k, v) for k, v in _closed_tail(key, st))
                    continue
                below = bool(ctx.get("_below_crit") or st.get(f"{key}_hush") and (st.get(f"{key}_was") or {}).get("below"))
                was = _was_after(st, key, int(st.get(key, 0)), now, below) if key not in _NO_SETTLE else None
                if st.get(f"{key}_hush") and key not in fix_now:
                    # о повторе не говорили - и отбой ему не нужен (как вне снуза)
                    for k2, v2 in _closed_tail(key, st):
                        apply(s.id, k2, v2)
                    apply(s.id, f"{key}_was", was)
                    continue
                if was is not None:
                    rec_apply.append((s.id, f"{key}_was", was))
                rec = fixed_mod.recovery_text(key, fix_now[key]) if key in fix_now else _recovery_short(key, st, ctx, s)
                recoveries.append(_server_alert_text(key, s.name, rec, srv_url(s, key),
                                                     recovery=True, group=s.group_name or ""))
                rec_apply.extend((s.id, k, v) for k, v in _closed_tail(key, st))
            if talking and report_fresh and mute_watch.SERVER in (st.get(mute_watch.OVER) or {}):
                watch_held(s, st, mute_watch.SERVER, mutes, blind, warm)
            elif talking and report_fresh:
                # заглушенное и само по себе учитываем молча, как без снуза сервера: иначе после него оно сошло бы
                # за новое и сняло удержание снуза вида
                if "kube_job" in mutes - named_held:
                    kube_job_alerts(s, st, mutes, blind, warm, True, True, {})
                if "port_new" in mutes - named_held:
                    port_new_alerts(s, st, mutes, True, True, None)
            return
        # Бессрочный мьют поломки диска держится, пока диск не заменят (app/disk_mute.py). Снят -
        # в этом же тике алерт идет как без мьюта: состояние с нуля, все, что осталось сломанным
        # кроме замененного диска, придет новым алертом, а отбоя про давнее не будет
        dm_on = disk_mute.KEY in (s.alert_mutes or [])
        if dm_on or st.get(disk_mute.STATE):
            dm_ctx = conds.get(disk_mute.KEY, (0, {}))[1]
            dm_anc, dm_gone = disk_mute.step(
                st.get(disk_mute.STATE), dm_on, disk_health_block(s.last_report or {}) if talking and "disk_health" not in blind else None,
                st.get(f"{disk_mute.KEY}_sig"), dm_ctx.get("sig"), now, io_held=bool(dm_ctx.get("since")))
            if dm_gone:
                dm_anc = None
                dm_txt = disk_mute.lift_text(dm_gone)
                dm_snz = _parse_iso((s.alert_snoozes or {}).get(disk_mute.KEY) or "")
                if dm_snz is None or dm_snz <= now:  # временный снуз того же вида дослуживает свой срок
                    mutes.discard(disk_mute.KEY)
                mute_lift.append((s.id, disk_mute.KEY, dm_txt))
                recoveries.append(_server_alert_text(disk_mute.KEY, s.name, dm_txt, srv_url(s, disk_mute.KEY),
                                                     recovery=True, group=s.group_name or ""))
                for dk, dv in (("", 0), ("_sig", []), ("_told", []), ("_told_lvl", None)):
                    apply(s.id, disk_mute.KEY + dk, dv)
            if dm_anc != st.get(disk_mute.STATE):
                apply(s.id, disk_mute.STATE, dm_anc)
        # Заглушки отдельных дисков (app/drive_mute.py): базовая линия пишется на первом тике, стало хуже -
        # заглушка снимается (алерт уже идет в этом тике), диск заменили - уходит молча
        drv = conds.get("disk_health", (0, {}))[1].get("drive") if talking else None
        if isinstance(drv, drive_mute.Split):
            bases = st.get(drive_mute.STATE) or {}
            if (drv.state or None) != (bases or None):
                apply(s.id, drive_mute.STATE, drv.state or None)
            for ser, why in drv.worse.items():
                dev = str((bases.get(ser) or {}).get("dev") or ser)
                mute_lift.append((s.id, drive_mute.PREFIX + ser, f"заглушка диска {dev} ({ser}) снята: стало хуже - {why}"))
            for ser in drv.gone:
                dev = str((bases.get(ser) or {}).get("dev") or "")
                mute_lift.append((s.id, drive_mute.PREFIX + ser,
                                  f"заглушка диска {dev + ' ' if dev else ''}({ser}) снята: диск заменен"))
        elif st.get(drive_mute.STATE) and not drive_mute.serials(s.alert_mutes):
            apply(s.id, drive_mute.STATE, None)
        # Сроки кластера "не следить" (app/kube_expiry.py): секрет обновили - снова следим,
        # удалили - отметка тихо уходит. Только по живому отчету: у молчащего сервера он старый
        if s.kube_expiry_ignored and talking:
            for kk, new_e in kube_expiry_mod.step(s.kube_expiry_ignored, s.last_report or {}, now).items():
                kexp_upd.append((s.id, kk, str((s.kube_expiry_ignored.get(kk) or {}).get("at") or ""), new_e))
        # Пункты "Требует действий", заглушенные до нового (app/os_support.py, app/home_mute.py): на ноде
        # уже другой набор пакетов, другая ОС, другие базы или пункт ушел - заглушка больше ни о чем;
        # убираем с записью в журнал
        if talking:
            for mk, why in os_support.stale_mutes(s.last_report or {}, s.alert_mutes, now):
                mute_lift.append((s.id, mk, why if mk.split("@")[0] != "osupd:reboot" else f"заглушка перезагрузки снята: {why}"))
            hm_lift, hm_swap, hm_items = home_mute.review(s, now, kube_index, st.get(home_mute.STATE))
            for mk, why in hm_lift:
                mute_lift.append((s.id, mk, why))
            # набор сузился (часть поправили): заглушка молча переходит на остаток
            mute_swap.extend((s.id, old, new) for old, new in hm_swap)
            if hm_items != (st.get(home_mute.STATE) or {}):
                apply(s.id, home_mute.STATE, hm_items or None)
        # Известные проблемы (app/known.py): снимок того, что отметили, закрытие, когда ушла
        # сама или вышел срок, и напоминание раз в неделю, что она все еще висит
        known_now: dict[str, dict] = {}
        reminds: list[tuple[str, dict]] = []
        # Лежавшее при подключении (app/onboard.py INST): отметка держится, пока вещь не поднималась. Кто
        # сломался потом, в ней не значится - о нем обычный алерт
        inst = dict(st.get(onboard_mod.INST) or {}) if talking else {}
        for kk, names in list(inst.items()):
            ent = (s.known_issues or {}).get(kk)
            left = [n for n in onboard_mod.silenced(st, kk)[0] if n in names]
            new_k, what = known_mod.step_items(ent, left, now) if isinstance(ent, dict) else (None, "dropped")
            if kk == "docker_loop" and isinstance(st.get("restarts"), dict):
                # известный цикл утих: его перезапуски не повод для "часто перезапускается"
                old = {f"docker:{x}" for x in names if x not in left}
                apply(s.id, "restarts", {k: {**v, "ev": []} if k in old else v for k, v in st["restarts"].items()})
            if new_k is None:
                inst.pop(kk)
                for name in left:  # отметку сняли или вышел срок, а беда осталась: алерт как обычно
                    _tell_again(st, s.id, kk, name, apply)
            else:
                inst[kk], known_now[kk] = left, new_k
            k_dev = what == "remind" and (alert_mode.quiet(mode, kk, 2) or kk in svc_mute)
            if isinstance(ent, dict) and new_k != ent:
                (known_remind if what == "remind" and not k_dev else known_upd).append(
                    (s.id, kk, ent.get("at"), new_k, what))
            if what == "remind" and not k_dev:
                reminds.append((kk, new_k))
        inst_kinds = set(st.get(onboard_mod.INST) or {}) if talking else set()
        if talking and inst != (st.get(onboard_mod.INST) or {}):
            apply(s.id, onboard_mod.INST, inst or None)
        for kk, ent in (s.known_issues or {}).items():
            if not isinstance(ent, dict) or kk in inst_kinds:
                continue
            if not talking:
                # нода молчит: что с ее диском, неизвестно, и "проблема ушла" было бы неправдой
                kept = dict(ent)
                kept.pop("gone_at", None)
                if kept != ent:
                    known_upd.append((s.id, kk, ent.get("at"), kept, ""))
                known_now[kk] = kept
                continue
            k_lvl, k_ctx = conds.get(kk, (0, {}))
            confirmed = (report_fresh and kk in conds and k_ctx.get("_complete", True)
                         and (kk != "mem_leak" or mem_trend.recovery_confirmed(s, now, ent.get("sig"))))
            observed_entry = {k: v for k, v in ent.items() if k != "gone_at"} if report_epoch else ent
            new_k, what = known_mod.step(observed_entry, int(k_ctx["raw"]) if "raw" in k_ctx else k_lvl, k_ctx.get("sig"), now,
                                        confirmed=confirmed)
            # тихий режим сервера и молчащие сервисные алерты: не напоминаем, отметка пишется сразу
            k_dev = what == "remind" and (alert_mode.quiet(mode, kk, k_lvl, k_ctx) or kk in svc_mute)
            if new_k != ent:
                # отметку напоминания - только когда напоминание дошло (как fire_apply): иначе сбой
                # отправки откладывал следующее на неделю
                (known_remind if what == "remind" and not k_dev else known_upd).append(
                    (s.id, kk, ent.get("at"), new_k, what))
            if new_k is None:
                continue
            known_now[kk] = new_k
            if what == "remind" and not k_dev:
                reminds.append((kk, new_k))
        if reminds:
            # Отмеченные разом (что было при подключении) напоминают о себе в один тик: одним
            # сообщением на сервер, а не по сообщению на каждую
            def known_what(kk: str) -> str:
                names = [n.rpartition("/")[2] if kk == "queue" else n for n in inst.get(kk) or []]
                return settings_store.SERVER_ALERT_KINDS.get(kk, (kk,))[0] + (": " + tg_fmt.names(names) if names else "")

            lines = [known_mod.remind_text(known_what(kk), e, now) for kk, e in reminds]
            k_what, k_facts = known_mod.remind_short(lines[0])
            if len(lines) > 1:
                k_facts = k_facts[:1] + [f"и еще {len(lines) - 1}"]
            fires.append(_server_alert_text(
                "known", s.name, lines[0] if len(lines) == 1 else "; ".join(lines),
                srv_url(s, reminds[0][0]), icon="📌", group=s.group_name or "", short=(k_what, k_facts)))
            scheduled = []
            for kk, entry in reminds:
                previous = (s.known_issues or {}).get(kk) or {}
                last = _parse_iso(previous.get("reminded_at") or previous.get("at") or "")
                scheduled.append((kk, entry.get("at"),
                                  (last + timedelta(seconds=known_mod.REMIND_S)).isoformat() if last else entry.get("at")))
            fires[-1].notice = {"stream": f"server:{s.id}:known", "phase": "event", "source_id": s.id,
                                "observed_at": now.isoformat(), "level": 1,
                                "members": sorted(f"{kk}:{entry.get('at')}" for kk, entry in reminds),
                                "occurrence": "known-due:" + json.dumps(sorted(scheduled))}
        # Подключение закрыто (человеком или само): что все еще сломано и не объявлялось,
        # становится известной проблемой. Алерт придет, если станет хуже или сломается новое
        if not onb and st.get("onboard") and talking:
            made = []
            for key, (level, k_ctx) in conds.items():
                level = int(k_ctx["raw"]) if "raw" in k_ctx else level
                if key == "offline" or level <= 0 or int(st.get(key, 0)) or key in known_now:
                    continue
                rule = rules.get(key) or _fallback_rule(key)
                if not rule["enabled"] or not _rule_scope_ok(rule, s) or _muted(key, level, mutes) \
                        or onboard_mod.critical(key, level, k_ctx):
                    continue
                ent = onboard_mod.known_entry(s.onboard_by, now, level, k_ctx.get("sig"), st.get(f"{key}_from"))
                known_now[key] = ent
                known_add.append((s.id, key, ent))
                made.append(key)
            inst = {}
            for key in _INST_STATE:
                names, since = onboard_mod.silenced(st, key)
                if not names or key in known_now:
                    continue
                ent = onboard_mod.known_entry(s.onboard_by, now, 2, names, since)
                inst[key], known_now[key] = names, ent
                known_add.append((s.id, key, ent))
                made.append(key)
            if inst:
                apply(s.id, onboard_mod.INST, inst)
            apply(s.id, "onboard", 0)
            if s.onboard_done_at is None:
                onboard_closed[s.id] = made
        for key, (level, ctx) in conds.items():
            if key == "listen_gone" and not ctx.get("_complete", True):
                continue
            if not talking and key != "offline":
                continue  # нода молчит: остальное замерло (см. выше)
            # Removing a deliberately muted or statically excluded member is a
            # policy decision, not a claim of observed recovery. It must still
            # close the old incident silently on the first observation epoch.
            policy_sig = set(st.get(f"{key}_sig") or [])
            policy_close = not level and bool(policy_sig) and _sig_all_quiet(s, key, policy_sig, now)
            if key != "offline" and key not in fix_now and not policy_close and (not report_fresh or (not level and (
                (report_epoch and key in _OWN_SETTLE) or not ctx.get("_complete", True)
            ))):
                continue  # a failed source or replay does not confirm a transition
            rule = rules.get(key) or _fallback_rule(key)
            if not rule["enabled"] or not _rule_scope_ok(rule, s):
                continue  # правило выключено или сервер вне области применения
            if key == "offline" and level > int(st.get(key, 0)) and (gap_n or gap_after):
                # замолчало большинство разом: сбой приема у панели, сообщение одно (ниже). И сразу после
                # него: остальные еще возвращаются
                continue
            if key == "offline" and level > int(st.get(key, 0)) and s.parent_id \
                    and (s.parent_id in silent or s.parent_id in maint_srv):
                # стоит за молчащим (или обслуживаемым) сервером: молчит из-за него, это строка в
                # его сообщении. Состояние не трогаем: родитель вернулся, а этот все еще молчит -
                # придет свой "недоступен"
                continue
            if warm and key in _BOOT_HOLD and level > 0:
                # сервер только что включился или вернулся на связь: юниты, контейнеры, поды и
                # прочее, что поднимается вместе с ним, еще встают. Ждем конца прогрева без записи
                # состояния, не поднялось - алерт придет после (app/boot_warmup.py)
                continue
            if _muted(key, level, mutes):
                # Тип (или его нижние уровни) заглушен для этого сервера. Новое не пишем: снимут мьют -
                # оставшееся придет алертом. Стало легче - уровень молча вниз: иначе "Диск 40%" навсегда
                # висел проблемой уровня 2. Объявленное ушло совсем - отбой дальше обычной дорогой
                prev_m = int(st.get(key, 0))
                if level or not prev_m:
                    if level < prev_m:
                        apply(s.id, key, level)
                    continue
            if known_mod.covers(known_now.get(key), level, ctx.get("sig")):
                continue  # известная проблема: про нее знают, молчим, пока не стало хуже
            if onb and not onboard_mod.cond_ok(key, level) and level > int(st.get(key, 0)):
                # идет подключение: придерживаем без записи состояния. Видно в карточке и в "Что
                # сломано"; что останется к закрытию, станет известной проблемой
                continue
            prev = int(st.get(key, 0))
            growth_run = (ctx.get("items") or {}).get("ts") if key == "backup_growth" and level else None
            if growth_run is not None and prev and growth_run != st.get("backup_growth_at"):
                prev = 0  # A different real backup run owns a separate jump event.
            if growth_run is not None and prev and s.backup_growth_ack_ts is not None:
                # The next report can arrive before a tick closes the acknowledged alert.
                if growth_run > s.backup_growth_ack_ts >= (st.get("backup_growth_at") or 0):
                    prev = 0
            if key in fix_now:
                # отметили "починили" (app/fixed.py): закрываем сейчас, без выдержки отбоя. Отбой в чат -
                # если о беде говорили (придержанное распорядком и тихий повтор прошли без сообщения).
                # Прошлый отбой не помним: повтор после отметки - новая тревога, а не "продолжение"
                tail = _closed_tail(key, st) + [(f"{key}{suf}", None) for suf in ("_was", "_quiet", "_said")
                                                if st.get(f"{key}{suf}") is not None]
                if prev and not st.get(f"{key}_quiet") and not st.get(f"{key}_hush"):
                    recoveries.append(_server_alert_text(key, s.name, fixed_mod.recovery_text(key, fix_now[key]),
                                                         srv_url(s, key), recovery=True, group=s.group_name or ""))
                    rec_apply.extend((s.id, k2, v2) for k2, v2 in tail)
                elif prev or len(tail) > 1:
                    for k2, v2 in tail:
                        apply(s.id, k2, v2)
                continue
            # о чем молчали из-за режима сервера, стало аварией, или в режиме "только аварии" при
            # зависших процессах кончилась память всего сервера, при заполненном разделе заполнился
            # еще один: это новая тревога, а не продолжение
            unsaid = bool(st.get(alert_mode.MARK + key))
            only_crit = mode == alert_mode.CRITICAL
            if prev and alert_mode.loud(key, level, ctx) and (unsaid or ctx.get("_new_mount") or (
                    only_crit and key == "pressure" and "thrash" not in (st.get("pressure_told") or []))):
                prev = 0
            if key not in _NO_SETTLE:
                # дребезг тревога-отбой (см. _SETTLE_S): отбой после устойчивой нормы, повтор после
                # отбоя - продолжение прежней тревоги
                calm = _parse_iso(str(st.get(f"{key}_calm") or ""))
                hush = _parse_iso(str(st.get(f"{key}_hush") or ""))
                if level and calm is not None:
                    apply(s.id, f"{key}_calm", None)  # вернулось до отбоя: все та же тревога
                if prev and not level:
                    if key == "docker_risk" and not docker_risk.recovered(rep, _SETTLE_S) and not policy_close:
                        continue
                    if _SETTLE_S > 0 and key not in _OWN_SETTLE and key != "docker_risk":
                        if calm is None:
                            apply(s.id, f"{key}_calm", now.isoformat())
                            continue
                        if (now - calm).total_seconds() < _SETTLE_S:
                            continue
                    if hush is not None:
                        # о повторе не говорили - и отбой ему не нужен; цепочка тянется от него
                        below = bool(ctx.get("_below_crit") or (st.get(f"{key}_was") or {}).get("below"))
                        for k2, v2 in _closed_tail(key, st):
                            apply(s.id, k2, v2)
                        apply(s.id, f"{key}_was", _was_after(st, key, prev, now, below))
                        continue
                elif level and not prev:
                    was = _repeat_of(st, key, level, ctx, mode, now)
                    if was is not None:
                        silent_repeat(s, st, key, level, ctx, was)
                        continue
                elif level and hush is not None and not _held_only(ctx) and (now - hush).total_seconds() >= again_tell(s, st, key):
                    # повтор держится часами: это уже не волна, говорим как о новой тревоге
                    prev = 0
                    ctx["_note"] = f"после отбоя вернулось и держится уже {tg_fmt.dur((now - hush).total_seconds())}"
            if prev and not level and (gone_why := _gone_why(s, key, st, ctx, now)):
                if f"server:{s.id}:{key}" in unheard and key not in own_mutes:
                    # тревога до чата не дошла: закрыть молча - о беде не узнал бы никто
                    recoveries.append(_server_alert_text(key, s.name, gone_why, srv_url(s, key), recovery=True,
                                                         group=s.group_name or "", ref=f"srv:{s.id}"))
                else:
                    quiet_closed.append((s, key, gone_why))
                rec_apply.extend((s.id, k2, v2) for k2, v2 in _closed_tail(key, st))
                continue
            notice_level = level
            if key == "disk_forecast" and level:
                members = (ctx.get("notice") or {}).get("members", {})
                changes = {member: int(entry.get("ready") or 0) for member, entry in members.items()
                           if int(entry.get("ready") or 0) > int(entry.get("active") or 0)}
                if changes:
                    notice_level = max(changes.values())
                    ctx["_notice_sig"] = list(changes)
                    ctx["_notice_level"] = notice_level
            if key in _DAYTIME_KINDS and level > 0 and (key != "disk_forecast" or notice_level < 2) \
                    and not _daytime(now, cfg.get("tz") or "Europe/Moscow"):
                # Медленный признак (память растет день за днем, диск заполнится через дни): ждать
                # он может до утра, в 3 ночи его не шлем. Состояние не трогаем - утром придет как есть
                continue
            tracks_members = key in ("windows_service", "disk_health", "fs_readonly", "units", "docker_restarts", "kube_restarts", "mem_leak", "mem_limit", "db_health",
                       "flux_down", "flux_stale", "disk_forecast",
                       "web_config", "web_cert", "webfiles", "listen_gone", "docker_risk", "access_risk", "link", "gpu",
                       "cf_realip", "kube_cron", "kube_pod", "kube_node", "backup_cron", "cpu_spin", "docker_sock",
                       "queue_stuck", "queue_failed", "workers", "cron_stuck", "log_errors", "fpm", "gitlab", "autoban",
                       "vpn_torrent", "vpn_heavy", uncollected.KIND)
            lvk = f"{key}_told_lvl"
            told_lvl = max(prev, int(st.get(lvk) or 0)) if prev else 0
            if tracks_members:
                # Тот же уровень, но сломалось НОВОЕ (второй диск при уже развалившемся
                # RAID, второй упавший юнит): молчать нельзя, хотя уровень не вырос. Что
                # сломано - ключи в sig.
                sk = f"{key}_sig"
                tk = f"{key}_told"
                old_sig = set(st.get(sk) or [])
                new_sig = set(ctx.get("sig") or [])
                if not ctx.get("_complete", True):
                    new_sig |= old_sig  # unknown members remain unresolved
                if key == "kube_restarts":
                    # sig был по подам, стал по ворклоадам: та же беда под новым ключом не новость
                    old_sig = {podnames.pod_key(x) for x in old_sig}
                if key == "log_errors":
                    # то же с логами подов (1.4.278): копии ворклоада - один лог
                    old_sig = {log_errors.norm_key(x) for x in old_sig}
                # О чем уже сказали, пока алерт открыт: sig не только сейчас, но и все, что в нем
                # было. Пятнадцать копий воркера уходили из беды и возвращались по очереди, и каждое
                # возвращение было "новым": десять сообщений за полтора часа об одном и том же
                told = set(st.get(tk) or []) | old_sig if prev else set()
                if key == "workers":
                    # до 1.4.273 копии программы были отдельными ключами: о программе уже сказано
                    told |= {workers_mod.program_key(x) for x in told}
                if key == "log_errors":
                    told |= {log_errors.norm_key(x) for x in told}
                if key == fs_readonly.KIND and told & set(ctx.get("healed") or []):
                    # раздел снова пишется, пока открыт алерт по другому: его новый сбой - новость
                    told -= set(ctx["healed"])
                    apply(s.id, tk, sorted(told))
                fresh = new_sig - told
                if key in _MEMBER_HOLD:
                    # Новый под (нода) при открытом алерте - новость, только когда держится выдержку
                    # вида, как держал бы ее первым: иначе любой под на минуту в рестарте уходил бы
                    # сообщением. Пока молодой - не в sig: через выдержку придет как новое
                    seen_old = st.get(f"{key}_seen") or {}
                    seen = {k: v for k, v in seen_old.items() if k in fresh} if prev and level else {}
                    for m in sorted(fresh):
                        if prev and level and m not in seen:
                            seen[m] = now.isoformat()
                    if len(seen) > _MEMBER_SEEN_MAX:  # сверх предела вытесняем самых старых
                        seen = dict(sorted(seen.items(), key=lambda kv: kv[1])[-_MEMBER_SEEN_MAX:])
                    if seen != seen_old:
                        apply(s.id, f"{key}_seen", seen or None)
                    if prev and level:
                        hold = (_SUSTAIN_DEFAULT if s.alert_sustain_seconds is None
                                else max(int(s.alert_sustain_seconds), 0))
                        young = {m for m in fresh if (now - (_parse_iso(str(seen.get(m) or "")) or now))
                                 .total_seconds() < hold}
                        fresh -= young
                        new_sig -= young
                # самый высокий уровень, о котором сказали, пока алерт открыт (у открытых раньше -
                # нынешний)
                if prev and not level and old_sig and _sig_all_quiet(s, key, old_sig, now):
                    # объявленное теперь заглушено (или это свой helper, по которому алерта
                    # больше нет): ничего не стихло, отбой "снова в норме" был бы неправдой. Сняли
                    # правилом панели (служебный юнит, рост памяти без угрозы) или заглушил человек -
                    # в чат не пишем (служебные таймеры гасятся молча с 1.4.280), но закрытие с
                    # причиной ложится в историю алерта: раньше алерт пропадал без следа
                    why = _sig_rule_why(s, key, old_sig, now)
                    quiet_closed.append((s, key, f"больше не считаем проблемой: {why}" if why
                                         else "все, о чем был алерт, заглушено"))
                    rec_apply.append((s.id, f"{key}_calm", None))
                    rec_apply.append((s.id, f"{key}_hush", None))
                    rec_apply.append((s.id, sk, []))
                    rec_apply.append((s.id, tk, []))
                    rec_apply.append((s.id, lvk, None))
                    rec_apply.append((s.id, key, 0))
                    continue
                if level == prev:
                    if level and fresh:
                        said = _parse_iso(str(st.get(f"{key}_said") or ""))
                        if key in _SIG_STORY and said is not None and (now - said).total_seconds() < _SIG_STORY_S:
                            # Перезапуски считаются за сутки: еще один деплоймент перешел порог
                            # через минуту после сообщения - та же история (на одной ноде
                            # два сообщения подряд), он виден в "Что сломано"
                            if key in _MEMBER_HOLD:
                                # Под и нода - не счетчик за сутки: еще один, который держится, после
                                # окна придет новостью, а не пропадет в объявленном
                                apply(s.id, sk, sorted(new_sig - fresh))
                            else:
                                apply(s.id, sk, sorted(new_sig))
                                apply(s.id, tk, sorted(told | new_sig))
                        else:
                            ctx["_lvl"] = ctx.get("_notice_level", level)
                            # о прежнем молчали (режим сервера) - "о них уже сообщали" было бы неправдой
                            fires.append(srv_fire(s, key, rule, ctx if unsaid else {**_news_first(ctx, fresh), "_news": True}))
                            if key == "disk_forecast":
                                fire_apply.append((s.id, forecast_notice.STATE,
                                                   forecast_notice.mark_announced(ctx["notice"])))
                            if st.get(f"{key}_hush"):
                                fire_apply.append((s.id, f"{key}_hush", None))  # сказали - уже не тихий повтор
                            fire_apply.append((s.id, sk, sorted(new_sig)))
                            fire_apply.append((s.id, tk, sorted(told | new_sig)))
                            fire_apply.append((s.id, f"{key}_said", now.isoformat()))
                            fire_apply.append((s.id, lvk, max(told_lvl, level)))
                    elif new_sig != old_sig and not (key in _MEMBER_HOLD and not new_sig):
                        # Под и нода при открытом алерте с пустым sig (kube_pod в выдержке отбоя
                        # _POD_CALM_S, плохие - только молодые) держат прежний: по нему при закрытии
                        # решается, все ли объявленное заглушено (тихое закрытие)
                        apply(s.id, sk, sorted(new_sig))
                        if level and not st.get(tk):
                            apply(s.id, tk, sorted(told))
                    continue
                if level > prev and prev and level <= told_lvl and not fresh:
                    # то же самое снова поднялось до уровня, о котором уже сказали (2 -> 1 молча, снова
                    # 2): одна беда - одно сообщение, повтор без отбоя был бы тем же текстом
                    apply(s.id, key, level)
                    apply(s.id, sk, sorted(new_sig))
                    apply(s.id, tk, sorted(told | new_sig))
                    continue
                if level > prev:
                    if prev and not unsaid:
                        ctx = _news_first(ctx, fresh)
                    fire_apply.append((s.id, sk, sorted(new_sig)))
                    fire_apply.append((s.id, tk, sorted(told | new_sig)))
                    fire_apply.append((s.id, f"{key}_said", now.isoformat()))
                    fire_apply.append((s.id, lvk, max(told_lvl, level)))
                elif level:
                    apply(s.id, sk, sorted(new_sig))
                    apply(s.id, tk, sorted(told | new_sig))
                else:
                    rec_apply.append((s.id, sk, []))
                    rec_apply.append((s.id, tk, []))
                    rec_apply.append((s.id, lvk, None))
            thrash = key == "pressure" and ctx.get("res") == "thrash"
            if thrash and st.get("pressure_quiet"):
                # придержанный распорядком эпизод перешел в нехватку памяти: это уже не распорядок,
                # сервер вот-вот встанет
                apply(s.id, "pressure_quiet", None)
                prev = 0
            if key in _ROUTINE_KINDS and not thrash:
                # Распорядок (см. _ROUTINE_KINDS): тот же эпизод в то же время каждый день не алертит.
                # Кончившуюся память (thrash) не придерживаем: сервер встает и каждый день
                # До проверки "уровень тот же": придержанный эпизод, который затянулся, - новость
                now_ts = now.timestamp()
                quiet = st.get(f"{key}_quiet")
                hist = st.get(f"{key}_hist") or []
                if level and prev and _held_only(ctx):
                    # беда ушла, уровень держит выдержка отбоя: эпизод кончился, когда ушла беда.
                    # Конец по отбою добавлял к эпизоду час выдержки, а выдержка, затянувшаяся за
                    # обычный конец, уходила алертом "держится дольше" без самой беды в тексте
                    gone = _parse_iso(str(ctx.get("cool") or ""))
                    closed = routine_end(hist, gone.timestamp() if gone else now_ts)
                    if closed != hist:
                        apply(s.id, f"{key}_hist", closed)
                    if quiet:
                        continue
                elif level and not prev:
                    hist = routine_start(hist, now_ts)
                    apply(s.id, f"{key}_hist", hist)
                    r = routine_of(hist[:-1], now_ts)
                    if r:
                        ptz = cfg.get("tz") or "Europe/Moscow"
                        usual = "-".join(tg_buttons.hhmm(datetime.fromtimestamp(x, timezone.utc), ptz, now) for x in r)
                        apply(s.id, key, level)
                        apply(s.id, f"{key}_quiet", r[1] + _ROUTINE_OVER)
                        apply(s.id, f"{key}_usual", usual)
                        continue
                elif level and (back := routine_open(hist, _parse_iso(str(st.get(f"{key}_from") or "")))) != hist:
                    # вернулось, пока держала выдержка: тот же эпизод, а не уже кончившийся
                    apply(s.id, f"{key}_hist", back)
                if level and prev and quiet and not _held_only(ctx):
                    if now_ts < float(quiet):
                        if level != prev:
                            apply(s.id, key, level)
                        continue
                    # держится дольше обычного: теперь это новость
                    apply(s.id, f"{key}_quiet", None)
                    usual = str(st.get(f"{key}_usual") or "")
                    ctx["_note"] = (f"обычно так бывает в {usual} и проходит само, сегодня держится дольше" if usual
                                    else "держится дольше обычного")
                    prev = 0
                elif not level and prev:
                    apply(s.id, f"{key}_hist", routine_end(hist, now_ts))
                    if quiet:
                        apply(s.id, key, 0)
                        apply(s.id, f"{key}_quiet", None)
                        continue
            if level == prev:
                continue
            pressure_causes = {res for _, res, _ in ctx.get("items", []) if res in ("thrash", "dstate")} \
                if key == "pressure" and level >= 2 and not _held_only(ctx) else set()
            pressure_told = set(st.get("pressure_told") or []) if key == "pressure" and prev else set()
            if (not tracks_members and level > prev > 0 and (level <= told_lvl or key == "disk_slow")
                    and not pressure_causes - pressure_told):
                # Пока проблема открыта, возврат к уже объявленному уровню не новость.
                # У задержки диска даже смена лидирующего устройства или порога в одной волне
                # описывает тот же эпизод. Ошибки накопителей идут отдельным алертом.
                apply(s.id, key, level)
                apply(s.id, lvk, max(told_lvl, level))
                continue
            # Гаситель «мигания» — только для НОВЫХ обрывов. Восстановление после уже
            # ОБЪЯВЛЕННОГО обрыва шлём всегда: иначе счётчик переключений добирает порог
            # именно на возврате, ✅ съедается, и в ленте навсегда остаётся 🔥 — сервер
            # выглядит лежащим, хотя вернулся минуту спустя.
            said = key == "offline" and bool(st.get("offline_said"))
            if key == "offline" and not (level == 0 and said) \
                    and _flapping(s, st, now, apply, fires, srv_url(s, "offline")):
                # нода «прыгает» — про каждый скачок больше не пишем. Одно сообщение
                # про нестабильность уже отправлено, дальше ждём, пока успокоится.
                fire_apply.append((s.id, key, level))
                continue
            if level > prev:  # срабатывание/эскалация (напр. warn→crit)
                # Метрика ходит вокруг порога - одно сообщение на серию. Считаем
                # только заходы с нуля: эскалация (диск warn→crit) это растущая
                # проблема, про неё молчать нельзя.
                # Критичное и быстрое заполнение диска - авария, ее не глушит и серия мигания
                urgent = key in ("disk", "inode") and (level >= fill_alert.CRIT or bool(ctx.get("fast")))
                if prev == 0 and key in _FLAP_METRIC_KINDS and not urgent and _flap_metric(
                    s, st, now, apply, fires, srv_url(s, key), key,
                    settings_store.SERVER_ALERT_KINDS[key][0],
                    await _fill_swing(session_factory, s, st, key, now) if key in ("disk", "inode") else None,
                    ctx=ctx,
                ):
                    fire_apply.append((s.id, key, level))
                    continue
                if key in ("cpu", "mem"):
                    ctx["cause"] = await cause_for(s, key)
                if key in _METRIC_AVG_KINDS and isinstance(ctx.get("avg"), dict):
                    # в алерте - среднее за выдержку, а не последний отчет: из него и "было N" в отбое
                    ctx["value_now"], ctx["value"] = ctx.get("value"), ctx["avg"]["v"]
                if key == "pressure":
                    # кто ест память или какой диск занят: главное, что спросит инженер
                    if ctx.get("res") == "thrash":
                        top = mem_starve.eaters_text(mem_starve.eaters(s.last_report))
                        ctx["cause"] = f" - больше всех едят {top}" if top else ""
                    elif ctx.get("res") == "mem":
                        ctx["cause"] = await cause_for(s, "mem")
                    elif ctx.get("res") == "io":
                        ctx["cause"] = io_cause(s.last_report or {})
                    if ctx.get("hint"):
                        # зависший процесс: что это значит и куда смотреть - второй строкой
                        ctx["cause"] = (ctx.get("cause") or "") + "\n↳ " + ctx["hint"]
                if key == "dns":
                    ctx["details"] = (ctx.get("details") or "") + dns_others_hint(s.id, dns_slow_by)
                if key == "disk":
                    # на что ушло место - из разбора helper'а diskusage-setup, без запросов
                    ctx["cause"] = _with_fast(ctx.get("fast"), disk_cause(
                        s.last_report or {}, s.disk_forecast, ctx.get("mount"), now))
                    ctx["top"] = disk_top_short(s.last_report or {}, ctx.get("mount"), "disk")
                if key == "inode":
                    ctx["cause"] = _with_fast(ctx.get("fast"), inode_cause(
                        s.last_report or {}, s.disk_forecast, ctx.get("mount"), now))
                    ctx["top"] = disk_top_short(s.last_report or {}, ctx.get("mount"), "inode")
                if key == "web_5xx":
                    try:
                        async with session_factory() as ses:
                            w_raw = await web_error_where(ses, s.id, now, web_muted_keys(s, now))
                            ctx["where"] = web_where_text(w_raw, srv_short.report_routes(s.last_report))
                            ctx["where_raw"] = w_raw
                    except Exception:
                        log.warning("не собрал, где ошибки 5xx на %s", s.name, exc_info=True)
                ctx["_lvl"] = ctx.get("_notice_level", level)
                if key == "offline":
                    # агент шлет, а панель отказывает по размеру: это не "сервер молчит"
                    ctx["refused"] = await refused_why(s)
                fmsg = srv_fire(s, key, rule, ctx)
                if ctx.get("_note"):
                    fmsg = fmsg.tail("\n↳ " + html.escape(str(ctx["_note"])))
                if key == "offline" and (gd_note := going_down.note(ctx.get("down"), now)):
                    fmsg = fmsg.tail("\n↳ " + html.escape(gd_note))
                if key == "offline" and (tail := deps_tail(s.id)):
                    # что молчит и лежит из-за него: их собственные алерты придержаны. В чате -
                    # строкой "За ним молчат: ...", без них непонятно, почему лежит соседнее
                    fmsg = fmsg.tail(tail, deps_short(s.id))
                if key == "offline" and probes_left > 0 and not ctx["refused"]:
                    # молчит агент или сам сервер: панель стучится к нему сама (app/liveness.py)
                    probes_left -= 1
                    try:
                        live = await liveness.check(s, common=live_common.get(s.id, frozenset()))
                    except Exception:
                        log.warning("не проверил, жив ли %s", s.name, exc_info=True)
                        live = None
                    if live:
                        ls = liveness.short(live)
                        fmsg = fmsg.tail("\n↳ " + html.escape(liveness.text(live)),
                                         "\n" + html.escape(tg_fmt.cap(ls)) if ls else "")
                        fire_apply.append((s.id, "offline_probe", live | {"ts": now.isoformat()}))
                if key == "offline":
                    # что было в последнем отчете перед пропажей: замолчал без памяти - так и сказать.
                    # Снимок держится до отбоя, по нему отбой назовет причину (last_report к тому
                    # времени перепишет новый отчет)
                    seen_at = _aware(s.last_seen) if s.last_seen else None
                    sn = mem_starve.snapshot(s.last_report, seen_at, st.get("pressure_res") == "thrash")
                    if sn:
                        at = tg_buttons.hhmm(seen_at, cfg.get("tz") or "Europe/Moscow", now) if seen_at else ""
                        fmsg = fmsg.tail("\n↳ " + html.escape(mem_starve.before_full(sn, at)),
                                         "\n" + html.escape(mem_starve.before_short(sn)))
                        fire_apply.append((s.id, "offline_before", sn))
                if key in ("offline", "web_5xx"):
                    # что менялось на сервере за час до сбоя: деплой, перезагрузка, пакеты
                    fmsg = await _with_before(session_factory, fmsg, s,
                                              _aware(s.last_seen) if key == "offline" and s.last_seen else now)
                fires.append(fmsg)
                fire_apply.append((s.id, key, level))
                if key == "disk_forecast":
                    fire_apply.append((s.id, forecast_notice.STATE, forecast_notice.mark_announced(ctx["notice"])))
                if growth_run is not None:
                    fire_apply.append((s.id, "backup_growth_at", growth_run))
                if not tracks_members:
                    fire_apply.append((s.id, lvk, max(told_lvl, level) if prev else level))
                if pressure_causes:
                    fire_apply.append((s.id, "pressure_told", sorted(pressure_told | pressure_causes)))
                if st.get(f"{key}_hush"):
                    fire_apply.append((s.id, f"{key}_hush", None))
                if "sig" not in ctx and key not in _NO_SETTLE and _who(ctx):
                    # о ком сказали - для повтора после отбоя (_again_of)
                    fire_apply.append((s.id, f"{key}_who", sorted(set(st.get(f"{key}_who") or [] if prev or ctx.get("_new_mount") else [])
                                                                  | set(_who(ctx)))))
                if key == "backup_custom" and not prev:
                    # с какой версией helper'а открыт алерт: сменилась - пропажа задания может быть
                    # новым правилом helper'а, а не починкой (custom_backups.gone)
                    fire_apply.append((s.id, f"{key}_ver", custom_backups.helper_version(s)))
                if key in _SRV_UNIT and ctx.get("value") is not None:
                    # запоминаем ОБЪЯВЛЕННОЕ значение — из него отбой построит «было N».
                    # При эскалации перезаписываем: сравнивать надо с последним, что
                    # человек видел в ленте, а не с первым срабатыванием
                    fire_apply.append((s.id, f"{key}_val", ctx["value"]))
                if key == "offline":
                    # «обрыв объявлен» ставим вместе с самим алертом (тот же fire_apply),
                    # чтобы флаг не появился, когда отправка пачки не удалась
                    fire_apply.append((s.id, "offline_said", 1))
                    if kids_down.get(s.id):
                        # названные мониторы - для отбоя: какие поднялись вместе с ним
                        fire_apply.append((s.id, "offline_kids", kids_down[s.id]))
            elif level == 0:  # полное восстановление
                if key in _FLAP_METRIC_KINDS and st.get(f"flap_{key}_muted"):
                    apply(s.id, key, 0)  # серия заглушена: про мигание уже сказано
                    apply(s.id, lvk, None)
                    continue
                if key in _SILENT_RECOVERY:
                    apply(s.id, key, 0)
                    apply(s.id, lvk, None)
                    if key == "backup_growth":
                        apply(s.id, "backup_growth_at", None)
                    continue
                kids_tail = ""
                if key == "offline":
                    # Мониторы, которые лежали из-за него: названные в алерте и упавшие, пока он
                    # молчал. Отбой ждет, пока каждый проверят после возврата (не дольше
                    # _KIDS_WAIT), и называет поднявшиеся. Не поднявшийся ждет конца прогрева
                    # (app/boot_warmup.py) и не поднялся - придет своим алертом
                    kids = list(dict.fromkeys([i for i in st.get("offline_kids") or [] if i in mon_by]
                                              + kids_down.get(s.id, [])))
                    back = _parse_iso(str(st.get("offline_back") or "")) or now
                    if kids and (now - back).total_seconds() < _KIDS_WAIT and any(
                            mon_by[i].last_checked_at is None or _aware(mon_by[i].last_checked_at) < back
                            for i in kids):
                        if not st.get("offline_back"):
                            apply(s.id, "offline_back", now.isoformat())
                        continue
                    up = [i for i in kids if mon_by[i].last_status in ("up", "degraded")]
                    down = [mon_by[i] for i in kids if i not in up]
                    lines = kids_lines(up, "поднялись")
                    if down:
                        lines.append("Еще поднимаются: " + kid_links(down))
                    kids_tail = "".join("\n" + x for x in lines)
                    # почему молчал: кончилась память, был ли OOM, кто ее ел (снимок при алерте)
                    kids_tail = "".join("\n" + html.escape(x) for x in mem_starve.back_lines(
                        st.get("offline_before"), s.last_report)) + kids_tail
                # отбой одной строкой (app/srv_short.py RECOVERY); подробный _recovery_detail -
                # для раздела и тестов
                detail = _recovery_short(key, st, ctx, s)
                rmsg = _server_alert_text(key, s.name, detail, srv_url(s, key), recovery=True,
                                          group=s.group_name or "")
                recoveries.append(rmsg.tail(kids_tail) if kids_tail else rmsg)
                rec_apply.append((s.id, key, 0))
                if not tracks_members and st.get(lvk):
                    rec_apply.append((s.id, lvk, None))
                if pressure_told:
                    rec_apply.append((s.id, "pressure_told", []))
                if key not in _NO_SETTLE:
                    rec_apply.append((s.id, f"{key}_calm", None))
                    rec_apply.append((s.id, f"{key}_was",
                                      _was_after(st, key, prev, now, bool(ctx.get("_below_crit")))))
                    if st.get(f"{key}_who"):
                        rec_apply.append((s.id, f"{key}_who", None))
                if st.get(f"{key}_ver") is not None:
                    rec_apply.append((s.id, f"{key}_ver", None))
                if key == "offline":
                    rec_apply.append((s.id, "offline_said", 0))
                    rec_apply.append((s.id, "offline_probe", None))
                    rec_apply.append((s.id, "offline_kids", None))
                    rec_apply.append((s.id, "offline_back", None))
                    rec_apply.append((s.id, "offline_before", None))
            else:  # де-эскалация (crit→problem): без алерта, просто снижаем уровень
                if ctx.get("_complete", True):
                    apply(s.id, key, level)
        # перезагрузка (аптайм сброшен) — одноразовый алерт на новый rebooted_at. Плановая (после
        # обновлений ее ждали, os_support.planned_reboot) - только в хронологии
        rb = rules.get("reboot")
        if s.rebooted_at is not None and "reboot" not in mutes and rb and rb["enabled"] and _rule_scope_ok(rb, s):
            stamp = _aware(s.rebooted_at).isoformat()
            if st.get("reboot_at") != stamp:
                if os_support.planned_reboot(s.last_report or {}, s.rebooted_at):
                    apply(s.id, "reboot_at", stamp)
                else:
                    fires.append(srv_fire(s, "reboot", rb, {"_occurrence": "reboot:" + stamp}))
                    fire_apply.append((s.id, "reboot_at", stamp))
        # под удержанным снузом вида новое не учитывается молча: на него смотрит watch_held
        if "port_new" not in named_held:
            port_new_alerts(s, st, mutes, talking, report_fresh, None)
        # Изменился доступ (helper changes-setup) - событие на каждый снимок с изменениями доступа.
        # Без прежней отметки говорим только о свежем: иначе после сброса состояния пришла бы
        # вся лента за три месяца
        astamp = (s.changes or {}).get("alert_ts") if isinstance(s.changes, dict) else None
        if astamp and st.get("access_change_at") != astamp:
            after = st.get("access_change_at") or (now - timedelta(hours=1)).isoformat()
            fresh_ev = srv_changes.alert_events(s, after)
            ac = rules.get("access_change")
            if fresh_ev and "access_change" not in mutes and ac and ac["enabled"] and _rule_scope_ok(ac, s):
                fires.append(srv_fire(s, "access_change", ac, {
                    "detail": "изменился доступ: " + srv_changes.events_text(fresh_ev, 6), "items": fresh_ev,
                    "_occurrence": "access-change:" + astamp}))
                fire_apply.append((s.id, "access_change_at", astamp))
            else:
                apply(s.id, "access_change_at", astamp)
        # под удержанным снузом вида новое не уходит молча в kube_jobs_seen: на него смотрит watch_held
        if "kube_job" not in named_held:
            kube_job_alerts(s, st, mutes, blind, warm, talking, report_fresh, {})
        # OOM: эпизод из журнала ядра (helper units-setup 0.5) - кого убили, кто съел память,
        # какие юниты упали; без helper'а - по росту счетчика ядра (oom_total копится в
        # ingest'е). Событие, отбоя нет; повторы за час - одним сообщением (app/oom.py)
        om = rules.get("oom")
        if "oom" in fix_now:
            # отметили "починили" (app/fixed.py): что было до отметки, не придет и повтором через час,
            # следующий OOM - сразу новым алертом
            o_at = fixed_mod.after_ts(s, "oom")
            for k, v in (("oom_sent", None), ("oom_held", []), ("oom_end", max(float(st.get("oom_end") or 0), o_at))):
                if st.get(k) != v:
                    apply(s.id, k, v)
        # заглушенное (весь OOM или виновник, app/oom.py) учитывается молча: после мьюта старое не придет.
        # Так же OOM в лимите контейнера в режиме "только аварии": отсев здесь, а не после цикла, иначе
        # промолчанный занял бы час повторов и задержал OOM всего хоста
        o_fire, o_done, o_now = oom_mod.alert_step(s, st, s.last_report or {}, now,
                                                   tg_buttons.zone(cfg.get("tz") or "Europe/Moscow"), mutes,
                                                   pod_names=pod_names, host_only=mode == alert_mode.CRITICAL)
        for k, v in o_now.items():
            apply(s.id, k, v)
        o_ep = o_done.pop("oom_ep", None)
        o_short = o_done.pop("oom_short", None)  # короткий текст (app/oom.py), не в alert_state
        o_host = o_done.pop("oom_host", False)
        if o_fire is not None and "oom" not in mutes and om and om["enabled"] and _rule_scope_ok(om, s):
            fires.append(srv_fire(s, "oom", om, {"detail": o_fire[1], "level": o_fire[0], "value": 1, "victim": "", "host": o_host,
                                                 "url_tail": f"&oom={o_ep}" if o_ep else "", "items": o_short,
                                                 "_occurrence": f"oom:{o_ep}" if o_ep else
                                                     f"oom-total:{s.oom_total}:{o_done.get('oom_seen', '')}"}))
            for k, v in o_done.items():
                fire_apply.append((s.id, k, v))

        # Docker-контейнеры: crash-loop (RestartCount растёт) и «упал» (не running при
        # наличии restart-policy, держится ≥ sustain). Многоинстансно — своё состояние
        # на контейнер в alert_state["docker"][name]. Только онлайн-серверы с доступом к
        # сокету (у оффлайна данные протухли — это покрывает offline-алерт).
        dk = (s.last_report or {}).get("docker") or {}
        online_now = seen_online(s, now)

        def gone_instances(kinds: tuple[str, ...], seen: set[str], why: str, absent=lambda name: True) -> None:
            """Открытые алерты о том, чего в отчете больше нет (контейнер удалили). Сразу не закрываем:
            пересозданный через минуту контейнер - то же место, и ему нужен отбой "снова работает".
            absent(name) - вещи правда нет. Источник молчит - алерт живет, но не вечно (_INST_LOST_S): иначе
            вернувшаяся через месяц беда сошла бы за ту же и о ней не сказали бы."""
            was = st.get(_INST_GONE) or {}
            left = {k: v for k, v in was.items() if k.partition(":")[0] not in kinds}
            for (sid, kind, name), phase in instance_phases.items():
                if sid != s.id or kind not in kinds or not phase or name in seen:
                    continue
                lost = "" if absent(name) else "?"  # "?" - источник молчит: отсчет свой
                prev = str(was.get(f"{kind}:{name}") or "")
                since = (_parse_iso(prev.lstrip("?")) if prev.startswith("?") == bool(lost) else None) or now
                # тревога до чата не дошла: закрыть молча - о беде не узнал бы никто
                waits = f"server:{s.id}:{kind}:{name}" in unheard and kind not in own_mutes and name not in item_mutes(
                    s, now, {"queue": queue_watch.MUTE_PREFIX, "unit_loop": "unit:"}.get(kind, f"{kind}:"))
                if (now - since).total_seconds() >= (_INST_LOST_S if lost else _INST_GONE_S) and not (lost and waits):
                    if waits:
                        recoveries.append(instance_back(s, kind, name, f"{name}: {why}"))
                    else:
                        inst_closed.append((s, kind, name, _LOST_WHY if lost else why))
                else:
                    left[f"{kind}:{name}"] = lost + since.isoformat()
            if left != was:
                apply(s.id, _INST_GONE, left or None)

        # пустому списку верим, только когда агент говорит, что прочел его целиком
        if dk.get("access") and online_now and (dk.get("containers") or dk.get("containers_complete")):
            r_down, r_loop = rules.get("docker_down"), rules.get("docker_loop")
            _ss = getattr(s, "alert_sustain_seconds", None)
            sustain_s = _SUSTAIN_DEFAULT if _ss is None else max(int(_ss), 0)
            dstate = dict(st.get("docker") or {})
            seen_names: set[str] = set()
            judged_c: dict[str, set[str]] = {"docker_down": set(), "docker_loop": set()}  # о ком есть что сказать
            # заглушенные поштучно (кнопкой под алертом): docker_down:<имя>, docker_loop:<имя>
            dm_down, dm_loop = item_mutes(s, now, "docker_down:"), item_mutes(s, now, "docker_loop:")
            for c in dk.get("containers") or []:
                name = (c.get("name") or "").strip()
                if not name:
                    continue
                seen_names.add(name)
                # выброшенное приемом или не прочитанное агентом: о том, что на нем держится, не судим
                gaps = container_gaps(dk, c)
                unsure = uninspected(dk, c) and str(c.get("state") or "").lower() != "running"
                mute_down, mute_loop = container_unjudged(dk, c)
                for kind, no in (("docker_down", mute_down), ("docker_loop", mute_loop)):
                    if not no:
                        judged_c[kind].add(name)
                cs = dict(dstate.get(name) or {})
                for kind, flag in (("docker_down", "alerted_down"), ("docker_loop", "alerted_loop")):
                    canonical = instance_phases.get((s.id, kind, name))
                    # промолчанного из-за режима лента не знает или держит отмененным: верим состоянию
                    if canonical is not None and not st.get(f"{alert_mode.MARK}{kind}:{name}"):
                        if kind == "docker_down" and not canonical and cs.get(flag):
                            cs["down_since"] = None
                        cs[flag] = canonical
                rc = int(c.get("restarts") or 0) if "restarts" not in gaps else cs.get("rc")
                state = (c.get("state") or "").lower()
                if unsure:
                    continue  # руками остановлен или упал, не узнать: что было известно, остается
                policy = (c.get("policy") or "").lower()
                # crash-loop: копим моменты прироста RestartCount, чистим старше окна
                loops = [
                    ts for ts in (cs.get("loops") or [])
                    if (p := _parse_iso(ts)) and (now - p).total_seconds() <= _DOCKER_LOOP_WINDOW
                ]
                prev_rc = cs.get("rc")
                if prev_rc is not None and rc is not None and rc > int(prev_rc) and not warm:
                    # был ≥1 рестарт с прошлого тика. На прогреве после включения не считаем:
                    # контейнер падал, пока не встала база, - это загрузка, не цикл
                    loops.append(now.isoformat())
                cs["rc"], cs["loops"] = rc, loops
                # отметили "починили" (app/fixed.py): перезапуски до отметки не в счет
                dl_at = fixed_mod.after(s, "docker_loop")
                if dl_at is not None:
                    loops = [x for x in loops if (p := _parse_iso(x)) is not None and p > dl_at]
                looping = len(loops) >= _DOCKER_LOOP_MIN
                # состояние "в цикле" - без оглядки на правило и мьют: главная (docker_alerts) показывает
                # беду и тогда, когда сообщение о ней не ушло
                cs["loop"] = looping
                was_loop = bool(cs.get("alerted_loop"))
                loop_rec = (r_loop and r_loop["enabled"] and "docker_loop" not in own_mutes and _rule_scope_ok(r_loop, s)
                            and name not in dm_loop)
                loop_ok = loop_rec and "docker_loop" not in mutes
                if looping and not was_loop and loop_ok and can_send:
                    ctx = {"container": name, "restarts": len(loops),
                           "window": round(_DOCKER_LOOP_WINDOW / 60), "policy": policy or "no", "state": state,
                           "_instance": name}
                    fires.append(srv_fire(s, "docker_loop", r_loop, ctx))
                    cs["alerted_loop"] = True
                elif was_loop and not loops and "restarts" not in gaps:  # рестарты прекратились
                    # Отметку снимаем всегда, отбой шлем только по живому правилу: иначе контейнер,
                    # заглушенный посреди алерта, навсегда оставался "в цикле" на главной.
                    if loop_rec:
                        recoveries.append(instance_back(s, "docker_loop", name,
                            fixed_mod.recovery_text("docker_loop", fix_now["docker_loop"])
                            if "docker_loop" in fix_now else f"{name} больше не перезапускается"))
                    else:
                        inst_closed.append((s, "docker_loop", name, "утих под заглушкой"))
                    cs["alerted_loop"] = False
                # «упал»: не работает и это авария (docker_down_why: не остановлен руками),
                # держится ≥ sustain
                why = docker_down_why(c)
                is_down = why is not None
                was_down = bool(cs.get("alerted_down"))
                down_rec = (r_down and r_down["enabled"] and "docker_down" not in own_mutes and _rule_scope_ok(r_down, s)
                            and name not in dm_down)
                down_ok = down_rec and "docker_down" not in mutes
                if mute_down:
                    pass  # лежит ли он, не узнать: состояние прежнее
                elif is_down:
                    since = cs.get("down_since") or now.isoformat()
                    cs["down_since"] = since
                    started = _parse_iso(since)
                    held = (now - started).total_seconds() if started else 0.0
                    cs["down"] = held >= sustain_s  # лежит дольше выдержки, ушло сообщение или нет
                    if held >= sustain_s and not was_down and down_ok and can_send:
                        # перед этим - без событий самого контейнера: что он упал, и так понятно
                        fires.append(await _with_before(session_factory, srv_fire(
                            s, "docker_down", r_down,
                            {"container": name, "state": state, "policy": policy or "no", "why": why, "_instance": name},
                        ), s, started or now, frozenset({name}), before_cache))
                        cs["alerted_down"] = True
                else:
                    cs["down_since"] = None
                    cs["down"] = False
                    if was_down:  # снова поднялся; отметку снимаем и у заглушенного
                        if down_rec:
                            # не поднялся, но это уже не авария: остановили руками, сняли policy
                            back = (f"контейнер {name} снова работает" if state == "running"
                                    else f"контейнер {name} остановлен штатно, тревога снята")
                            recoveries.append(instance_back(s, "docker_down", name, back))
                        else:
                            # отбой после снятия заглушки пришел бы через дни, а новое падение под ней
                            # сошло бы за прежнее
                            inst_closed.append((s, "docker_down", name, "поднялся под заглушкой"))
                        cs["alerted_down"] = False
                dstate[name] = cs
            dstate = docker_state_slim(dstate)
            # контейнеры, пропавшие из списка (удалены/пересозданы) — чистим состояние
            nameless = unobserved.nameless(s.last_report or {}, "docker.containers", "name")
            missing = [n for n in dstate if n not in seen_names]
            # список неполный: остальных держим, но не без конца - имена в нем могут быть каждый раз новые
            for gone in missing[max(unobserved.HELD_MAX - len(seen_names), 0):] if nameless else missing:
                dstate.pop(gone, None)
            for kind, judged_n in judged_c.items():
                gone_instances((kind,), judged_n, "контейнера больше нет",
                               lambda n: n not in seen_names and dk.get("containers_complete") is not False and not nameless)
            if dstate != (st.get("docker") or {}):
                apply(s.id, "docker", dstate)
            if st.get("docker_lost"):
                apply(s.id, "docker_lost", None)
        elif online_now:  # доступа к Docker нет или список не прочитан
            gone_instances(("docker_down", "docker_loop"), set(), "", lambda _n: False)
            # Вместе с алертами кончается и "лежит" у контейнеров в карточке (api/servers._docker_alerts):
            # Docker удалили, и снять это было бы некому. Ждет отправки алерт - ждет и состояние
            lost_at = _parse_iso(str(st.get("docker_lost") or ""))
            waits = any(k.startswith(("docker_down:", "docker_loop:")) for k in st.get(_INST_GONE) or {})
            if lost_at is None and st.get("docker"):
                apply(s.id, "docker_lost", now.isoformat())
            elif lost_at is not None and (now - lost_at).total_seconds() >= _INST_LOST_S and not waits:
                apply(s.id, "docker", {})
                apply(s.id, "docker_lost", None)

        # Юниты systemd в цикле перезапусков (helper units-setup 0.2). Состояние - на каждый юнит
        # в alert_state["unit_loops"]: приросты счетчика за окно и отметка, что алерт ушел. Блок
        # протух или helper старый - состояние не трогаем: молчание не значит, что цикл кончился.
        rs = units_restarting(s.last_report or {}) if online_now else None
        if rs is not None:
            ul_rule = rules.get("unit_loop")
            ul_rec = bool(ul_rule and ul_rule["enabled"] and "unit_loop" not in own_mutes and _rule_scope_ok(ul_rule, s))
            ul_ok = ul_rec and "unit_loop" not in mutes  # для юнитов инфраструктуры - ul_rec (ниже)
            muted_u = units_muted(s, now)
            ustate = dict(st.get("unit_loops") or {})
            for (sid, kind, name), phase in instance_phases.items():
                if sid == s.id and kind == "unit_loop" and (phase or name in ustate) \
                        and not st.get(f"{alert_mode.MARK}unit_loop:{name}"):
                    ustate[name] = {**(ustate.get(name) or {}), "alerted": phase}
            seen_u: set[str] = set()
            judged_u: set[str] = set()
            for u in rs:
                name = str(u["unit"])
                seen_u.add(name)
                if "n" in unobserved.lost(u):
                    continue
                judged_u.add(name)
                cs = unit_loop_step(ustate.get(name), _int(u.get("n")), now)
                if warm and not cs["alerted"]:
                    cs["hits"] = []  # перезапуски на прогреве - загрузка, не цикл (как у контейнеров)
                # отметили "починили" (app/fixed.py): перезапуски до отметки не в счет
                hits = unit_loop_hits(cs, now, fixed_mod.after(s, "unit_loop"))
                quiet = name in muted_u or not (ul_rec if alert_category.infra_unit(name) else ul_ok)
                if len(hits) >= _UNIT_LOOP_MIN and not cs["alerted"] and not quiet and can_send:
                    count, why = unit_loop_text(u, hits)
                    fires.append(srv_fire(s, "unit_loop", ul_rule, {
                        "unit": name, "count": count, "window": _UNIT_LOOP_WINDOW // 60, "why": why, "_lvl": 2,
                        "_instance": name}))
                    cs["alerted"] = True
                elif cs["alerted"] and not hits:
                    # отметку снимаем всегда, отбой шлем только по живому правилу (и под заглушкой сервисных)
                    if ul_rec and name not in muted_u:
                        recoveries.append(instance_back(s, "unit_loop", name,
                            fixed_mod.recovery_text("unit_loop", fix_now["unit_loop"])
                            if "unit_loop" in fix_now else f"{name} больше не перезапускается"))
                    else:
                        inst_closed.append((s, "unit_loop", name, "утих под заглушкой"))
                    cs["alerted"] = False
                ustate[name] = cs
            # юнит пропал из списка: счетчик обнулили ручным restart, юнит убрали, перезагрузка. Список
            # helper'а обрезан (_UNITS_RESTART_MAX, по алфавиту) - о тех, что дальше последнего, не знаем
            nameless = unobserved.nameless(s.last_report or {}, "extras.units.restarting", "unit")
            cut = max(seen_u) if len(seen_u) >= _UNITS_RESTART_MAX else None
            for gone in [n for n in ustate if n not in seen_u and not nameless and (cut is None or n < cut)]:
                cs = ustate.pop(gone)
                judged_u.add(gone)
                if cs.get("alerted") and ul_rec and gone not in muted_u:
                    recoveries.append(instance_back(s, "unit_loop", gone, f"{gone} больше не перезапускается"))
                elif cs.get("alerted"):
                    inst_closed.append((s, "unit_loop", gone, "утих под заглушкой"))
            gone_instances(("unit_loop",), judged_u, "", lambda _n: False)
            if ustate != (st.get("unit_loops") or {}):
                apply(s.id, "unit_loops", ustate)
        elif online_now:
            gone_instances(("unit_loop",), set(), "", lambda _n: False)

        # Счетчики перезапусков контейнеров и подов за сутки (restarts): по ним условия
        # docker_restarts и kube_restarts на следующем тике
        if online_now:
            rstate = srv_restarts.update(st.get("restarts"), s.last_report or {}, now)
            if rstate != (st.get("restarts") or {}):
                apply(s.id, "restarts", rstate)
            # расписания CronJob: сменившееся расписание - не "не отработал" (kube_cron.track).
            # Неполный список (403, таймаут, нет доступа) - не "все CronJob удалены": cron_sched не трогаем
            if kube_cron.complete(s.last_report) and (kube_cron.cronjobs(s.last_report) or st.get(kube_cron.STATE_KEY)):
                cstate = kube_cron.track(st.get(kube_cron.STATE_KEY), s.last_report, now)
                if cstate != (st.get(kube_cron.STATE_KEY) or {}):
                    apply(s.id, kube_cron.STATE_KEY, cstate)
            # история слушающих портов: какой порт держится неделями и пропал (listen_watch)
            lstate = listen_watch.update(st.get("listen_hist"), s.last_report or {}, now)
            if lstate is not None and lstate != (st.get("listen_hist") or {}):
                apply(s.id, "listen_hist", lstate)
            # суточные минимумы памяти контейнеров, подов и процессов (mem_trend)
            mstate = mem_trend.update(st.get("mem_trend"), s.last_report or {}, now, cfg.get("tz") or "Europe/Moscow")
            if mstate != (st.get("mem_trend") or {}):
                apply(s.id, "mem_trend", mstate)
            # эпизоды у лимита памяти по каждому контейнеру и поду (mem_limit)
            mlstate = mem_limit.update(st.get("memlim"), s.last_report or {}, now, pod_names)
            if mlstate is not None and mlstate != (st.get("memlim") or {}):
                apply(s.id, "memlim", mlstate)
            # счетчики трафика клиентов VPN раз в 5 минут: сколько клиент прокачал за 3 часа (vpn_flow)
            if vpn_flow.has_clients(s.last_report or {}) or st.get(vpn_flow.STATE_KEY):
                vstate = vpn_flow.update(st.get(vpn_flow.STATE_KEY), s.last_report or {}, now)
                if vstate != (st.get(vpn_flow.STATE_KEY) or {}):
                    apply(s.id, vpn_flow.STATE_KEY, vstate)
            # ход очередей: растет и не разбирается (queue_watch)
            if queue_watch.queues(s.last_report or {}) or st.get("qwatch"):
                qw = queue_watch.update(st.get("qwatch"), s.last_report or {}, now,
                                        {str(k) for k in st.get("queue_stuck_sig") or []})
                if qw != (st.get("qwatch") or {}):
                    apply(s.id, "qwatch", qw)
            # обычные задержки LLM-сервисов: от них алерт "задержки выросли в разы" (gpu.base_update)
            if "llm" not in blind and (gpu_mod.llm_list(s.last_report or {}) or st.get("llm_base")):
                bstate = gpu_mod.base_update(st.get("llm_base"), s.last_report or {}, now)
                if bstate != (st.get("llm_base") or {}):
                    apply(s.id, "llm_base", bstate)
                # всплески задержек: в разделе LLM, алерт - только устойчиво под нагрузкой (llm_lat)
                lat = llm_lat.update(st.get("llm_lat"), s.last_report or {}, bstate, now)
                if lat != (st.get("llm_lat") or {}):
                    apply(s.id, "llm_lat", lat)
            # с какого момента воркеры падают и поднимаются: алерт только после выдержки (workers.loop_update)
            if workers_mod.block(s.last_report or {}) is not None or st.get(workers_mod.LOOP_STATE):
                wl = workers_mod.loop_update(st.get(workers_mod.LOOP_STATE), s, now)
                if "workers" in blind:
                    wl = unobserved.carry(st.get(workers_mod.LOOP_STATE), wl)
                if wl != (st.get(workers_mod.LOOP_STATE) or {}):
                    apply(s.id, workers_mod.LOOP_STATE, wl)
            # прогоны дампов баз: сколько и когда дамп обычно идет (db_health.dump_update)
            if "db_health" not in blind and (db_health.block(s.last_report or {}, now) is not None or st.get(db_health.DUMP_STATE)):
                dstate = db_health.dump_update(st.get(db_health.DUMP_STATE), s.last_report or {}, now,
                                               cfg.get("tz") or "Europe/Moscow")
                if dstate != (st.get(db_health.DUMP_STATE) or {}):
                    apply(s.id, db_health.DUMP_STATE, dstate)
            # всплески ошибок в логах за сутки и сколько держится авария (log_errors.update)
            if log_errors.block(s.last_report or {}) is not None or st.get("logerr_ev"):
                lev = log_errors.update(st.get("logerr_ev"), s.last_report or {}, now)
                if lev != (st.get("logerr_ev") or {}):
                    apply(s.id, "logerr_ev", lev)

        # Очереди RabbitMQ: алертим те, что переросли свой порог. Состояние — на
        # КАЖДУЮ очередь: очередей десятки, и одна разбухшая не должна глушить
        # остальные, а вернувшаяся в норму обязана дать отбой сама по себе.
        qr = rules.get("queue")
        # под заглушкой сервисных (svc_mute) блок идет ради отбоя объявленного, новое не шлется; под
        # заглушкой самого вида и при выключенном правиле - ради состояния: разобралась - закрыта молча,
        # иначе "снова в норме" приходило в день снятия заглушки, а новая беда сходила за прежнюю
        if online_now and qr:
            q_rec = qr["enabled"] and "queue" not in own_mutes and _rule_scope_ok(qr, s)
            qstate = dict(st.get("queues") or {})
            # с какого момента очередь подряд выше порога: глубина у порога давала тревогу и отбой на
            # соседних тиках (у queue_stuck это лечили выдержкой в 1.8.9)
            qsince = dict(st.get("queues_since") or {})
            seen_q: set[str] = set()
            judged_q: set[str] = set()
            stale_q = "queue" in unobserved.uncollected_kinds(s.last_report)  # в отчете прежнее, не судим
            qmuted = queue_watch.muted_keys(s, now)
            for b in queue_watch.brokers(s.last_report or {}):
                src = b["source"]
                for q in b["queues"]:
                    if not isinstance(q, dict) or not q.get("name"):
                        continue
                    key = queue_key(src, q)
                    seen_q.add(key)
                    if stale_q or b.get("lost") or unobserved.lost(q) & queue_watch.NEED:
                        continue  # глубина, имя или брокер неизвестны
                    judged_q.add(key)
                    thr = queue_threshold(s, key)
                    depth = queue_depth(q)
                    was = bool(qstate.get(key))
                    # порога нет — очередь не сторожим; заглушенная (насовсем или на время) молчит,
                    # состояние держим, пока не разобралась: после мьюта переполненная не придет второй
                    # раз, а разобранная под ним и выросшая снова - новая беда
                    if thr <= 0 or key in qmuted:
                        if was and (thr <= 0 or depth < thr * _QUEUE_CLEAR):
                            qstate[key] = False
                            qsince.pop(key, None)
                            inst_closed.append((s, "queue", key, "порог выключен" if thr <= 0 else "разобралась под заглушкой"))
                        continue
                    canonical = instance_phases.get((s.id, "queue", key))
                    if canonical is not None and not st.get(f"{alert_mode.MARK}queue:{key}"):
                        if not canonical and was:
                            qsince.pop(key, None)
                        was = canonical
                        qstate[key] = was
                    if depth >= thr:
                        qsince.setdefault(key, now.isoformat())
                    elif not was or depth < thr * _QUEUE_CLEAR:
                        qsince.pop(key, None)
                    over = _parse_iso(str(qsince.get(key) or ""))
                    held = over is not None and (now - over).total_seconds() >= _QUEUE_HOLD_S
                    if depth >= thr and held and not was and not warm and q_rec and "queue" not in mutes and can_send:
                        # на прогреве потребители еще встают: переросла и не разобралась - после
                        ctx = {"queue": q.get("name") or "?", "source": src or "rabbitmq",
                               "value": depth, "threshold": thr, "_instance": key}
                        fires.append(srv_fire(s, "queue", qr, ctx))
                        qstate[key] = True
                    elif depth < thr * _QUEUE_CLEAR and was:
                        # отбой - ниже линии снятия, а не просто ниже порога
                        if q_rec:
                            recoveries.append(instance_back(s, "queue", key,
                                f"очередь {q.get('name') or '?'} снова в норме, {depth}"))
                        else:
                            inst_closed.append((s, "queue", key, "разобралась под заглушкой"))
                        qstate[key] = False
            # очередь удалили/переименовали — состояние по ней больше не нужно. Молчит ее брокер - не
            # удалили: держим, иначе живая тревога закрывалась и приходила второй раз; прием выбросил имя или
            # источник - не узнать, чья это очередь
            def q_absent(key: str) -> bool:
                return "queue" not in blind and key not in seen_q and queue_watch.absent(
                    s.last_report or {}, key, queue_threshold(s, key) * _QUEUE_CLEAR, now)

            gone_instances(("queue",), judged_q, "очереди больше нет", q_absent)
            q_open = {k.partition(":")[2] for k in st.get(_INST_GONE) or {} if k.startswith("queue:")}
            for gone in {*qstate, *qsince} - seen_q:
                old = _parse_iso(str(qsince.get(gone) or ""))
                if gone not in q_open or q_absent(gone):  # закрыта, удалена или о ней не говорили
                    qstate.pop(gone, None)
                if gone not in qstate and (q_absent(gone) or old is None or (now - old).total_seconds() > _INST_LOST_S):
                    qsince.pop(gone, None)
            if qstate != (st.get("queues") or {}):
                apply(s.id, "queues", qstate)
            if qsince != (st.get("queues_since") or {}):
                apply(s.id, "queues_since", qsince or None)

        backup_server_alerts(s, st, mutes, blind, online_now, report_fresh, {})
        for mk in mute_watch.NAMED_HELD:
            if talking and report_fresh and mk in named_held:
                watch_held(s, st, mk, set(mute_watch.NAMED) - {mk}, blind, warm)

    def watch_held(s: Server, st: dict, held_key: str, mutes: set[str], blind: set[str], warm: bool) -> None:
        """Удержанный снуз сервера (или вида, mute_watch.NAMED_HELD) и то, что алертит по именам вне условий:
        репозитории бэкап-сервера, копии, Job кластера, новые порты. Те же проверки, что без снуза, со всеми выдержками и
        отбоями, но новая тревога не уходит, а снимает снуз (следующим тиком, mute_watch.worse). Под снузом
        вида и отбой ждет его конца, как до удержания. mutes - какие виды не смотреть."""
        look: dict[str, tuple[set[str] | None, list[str], dict | None]] = {}
        at, to, back, back_to = len(fires), len(fire_apply), len(recoveries), len(rec_apply)
        # Job под своим удержанным снузом судит он: под снузом сервера упавший не считаем учтенным
        if held_key == "kube_job" or not held_key and "kube_job" not in st[mute_watch.OVER]:
            kube_job_alerts(s, st, mutes, blind, warm, True, True, look)
        if held_key == "port_new" or not held_key and "port_new" not in st[mute_watch.OVER]:
            port_new_alerts(s, st, mutes, True, True, look)
        if held_key not in ("kube_job", "port_new"):
            backup_server_alerts(s, st, mutes, blind, True, True, look)
        came, said = {m.kind for m in fires[at:]}, fire_apply[to:]
        del fires[at:], fire_apply[to:]
        if held_key:
            del recoveries[back:], rec_apply[back_to:]
        for kind in came:  # починенное забываем и рядом с тем, о чем не сказали: сломается снова - скажут
            if (keep := look[kind][2]) and keep != st.get(key := _BSRV_STATE.get(kind, kind)):
                apply(s.id, key, keep)
        # на подключении и в режиме, где вид молчит, снузы не снимаем, а событие учитываем, как и без снуза:
        # иначе оно пришло бы старым после подключения или смены режима
        hush = {k for k in came if s.id in onboarding and not onboard_mod.msg_ok(k) or alert_mode.quiet(alert_mode.of(s), k, 3, {})}
        for sid, key, value in said:
            if key in _EVENT_STATE and _EVENT_STATE[key] in hush:
                apply(sid, key, value)
        came -= hush
        over = st[mute_watch.OVER]
        held = mute_watch.named(over[held_key], look, came, (held_key,) if held_key else mute_watch.NAMED)
        if held != over[held_key]:
            apply(s.id, mute_watch.OVER, {**over, held_key: held})

    def port_new_alerts(s: Server, st: dict, mutes: set[str], talking: bool, report_fresh: bool, look: dict | None) -> None:
        """look - как у kube_job_alerts, None - снуз не удержан."""
        # Новый порт открылся в интернет - событие на каждую проверку, нашедшую новые (new_ts).
        # Заглушенный или выключенный алерт отметку тоже двигает: иначе после снятия мьюта
        # пришла бы старая новость
        pn, told = rules.get("port_new"), []
        on = "port_new" not in mutes and pn and pn["enabled"] and _rule_scope_ok(pn, s)
        pstamp = open_ports.new_since(s)
        unsaid = pstamp and st.get("port_new_at") != pstamp
        fresh = open_ports.new_ports(s, now) if unsaid or look is not None else []
        if unsaid:
            if fresh and on:
                fires.append(srv_fire(s, "port_new", pn, {
                    "detail": "в интернет открылся новый порт: " + open_ports.new_text(fresh), "items": fresh,
                    "_occurrence": "port-new:" + pstamp}))
                fire_apply.append((s.id, "port_new_at", pstamp))
                told += open_ports.names_of(fresh, pstamp)
            else:
                apply(s.id, "port_new_at", pstamp)
        # Временный порт cert-manager (проверка домена HTTP-01) - только если держится дольше часа
        if talking and report_fresh:
            acme, due = open_ports.acme_step(s, st.get(open_ports.ACME_STATE), now)
            if due and on:
                rows = [x for v in due.values() for x in v]
                fires.append(srv_fire(s, "port_new", pn, {
                    "detail": open_ports.acme_text(rows), "items": rows,
                    "_occurrence": "port-acme:" + json.dumps({p: acme[p]["t"] for p in due})}))
                fire_apply.append((s.id, open_ports.ACME_STATE, open_ports.acme_said(acme, due)))
                told += open_ports.acme_names(due)
            else:
                acme = open_ports.acme_said(acme, due)
            if (acme or None) != (st.get(open_ports.ACME_STATE) or None):
                apply(s.id, open_ports.ACME_STATE, acme or None)
            if look is not None:
                look["port_new"] = ({*open_ports.names_of(fresh, pstamp), *open_ports.acme_names(acme)}, told, None)

    def kube_job_alerts(s: Server, st: dict, mutes: set[str], blind: set[str], warm: bool, talking: bool,
                        report_fresh: bool, look: dict) -> None:
        """look, и ниже тоже, - для удержанного снуза (mute_watch.named): {вид: (что сломано, None - источник
        прочитан не весь; о чем сейчас сказали бы; запись вида без этого)}."""
        # Упавшие разовые Job кластера - событие на каждый новый провал, после выдержки
        # _KUBE_JOB_HOLD_S. Первое знакомство задает точку отсчета: упавшее за прошлую неделю
        # не шлем пачкой после обновления
        # (агент без failed_jobs в отчете: пустой список он не шлет, старше 2.26 не шлет вовсе).
        # Список Job не прочитан (403, таймаут, jobs_complete=false) - не "упавших нет": иначе
        # kube_jobs_seen опустел бы, и после сбоя упавшее за неделю пришло бы заново
        k_rep = s.last_report or {}
        if kube_jobs_complete(k_rep) and _ver_tuple(k_rep.get("agent_version")) >= (2, 26):
            jobs = [j for j in kube_failed_jobs(k_rep) if not unobserved.lost(j) & {"ns", "name", "ts"}]
            keys = sorted(job_logs.job_key(j) for j in jobs)
            seen = st.get("kube_jobs_seen")
            pend: dict[str, str] = {}  # ждут выдержку: {ключ: начало}, в kube_jobs_seen их еще нет
            if seen is None:
                apply(s.id, "kube_jobs_seen", keys)
            else:
                look["kube_job"] = (None if "kube_job" in blind else set(), [], None)
                # заглушенные поштучно (kube_job:<ns>/<имя>) и упавшие до отметки "починили"
                # (app/fixed.py, их нет и на главной) учитываются молча
                jm = item_mutes(s, now, "kube_job:")
                j_after = fixed_mod.after_ts(s, "kube_job")
                kj = rules.get("kube_job")
                j_on = "kube_job" not in mutes and kj and kj["enabled"] and _rule_scope_ok(kj, s)
                was = st.get("kube_jobs_pending") or {}
                # Job, упавший на прогреве после включения (база еще не встала), - загрузка: кроны
                # запустятся снова, а падающий и дальше даст свой алерт. Ждавший выдержку до
                # прогрева, снуза вида или выключения правила ждет дальше: это время не засчитывается
                hold = [j for j in jobs if job_logs.job_key(j) not in set(seen) and job_item(j) not in jm
                        and (not j_after or _int(j.get("ts")) > j_after)
                        and (job_logs.job_key(j) in was or (j_on and not warm))]
                if hold:
                    pend, ripe = kube_job_hold(was, [job_logs.job_key(j) for j in hold], st.get("kube_jobs_tick"),
                                               now, bool(j_on) and talking and report_fresh)
                    look["kube_job"] = (None if "kube_job" in blind else set(pend), ripe, None)
                    ripe_jobs = [j for j in hold if job_logs.job_key(j) in ripe]
                    # хвост лога пода просит стадия "логи упавших Job" (с первой встречи: к концу
                    # выдержки пода может уже не быть); пока агент не ответил (до job_logs._WAIT),
                    # алерт ждет следующего тика, kube_jobs_seen не трогаем
                    logs = job_logs.collect(s.id, k_rep, ripe_jobs, now.timestamp()) if ripe_jobs else None
                    if logs is not None:
                        fires.append(job_logs.attach(srv_fire(s, "kube_job", kj, {
                            "detail": ("упал Job: " if len(ripe_jobs) == 1 else "упали Job: ")
                            + failed_jobs_text(ripe_jobs, 5), "items": ripe_jobs,
                            "_occurrence": "kube-jobs:" + json.dumps(sorted(ripe))}), logs))
                        # еще ждущие в сообщение не вошли и в seen не идут: их алерт впереди
                        rest = {k: v for k, v in pend.items() if k not in ripe}
                        fire_apply.append((s.id, "kube_jobs_seen", [k for k in keys if k not in rest]))
                        fire_apply.append((s.id, "kube_jobs_pending", rest or None))
                        fire_apply.append((s.id, "kube_jobs_tick", now.isoformat() if rest else None))
                # остальные новые (алерт не положен) - молча в seen, старые, ушедшие из списка, - из него
                quiet = [k for k in keys if k not in pend]
                if "kube_job" in blind:
                    # чья-то запись не читается: не видеть ее - не значит, что Job удалили
                    pend = {**{k: v for k, v in was.items() if k not in keys}, **pend}
                    quiet = sorted({*quiet, *seen} - pend.keys())
                if quiet != sorted(seen):
                    apply(s.id, "kube_jobs_seen", quiet)
            # пропавшие до конца выдержки (удален, пересоздан, снесли namespace) уходят молча
            if (pend or None) != (st.get("kube_jobs_pending") or None):
                apply(s.id, "kube_jobs_pending", pend or None)
            j_tick = now.isoformat() if pend else None
            if j_tick != st.get("kube_jobs_tick"):
                apply(s.id, "kube_jobs_tick", j_tick)

    def backup_server_alerts(s: Server, st: dict, mutes: set[str], blind: set[str], online_now: bool,
                             report_fresh: bool, look: dict) -> None:
        # Ротация: старейший снапшот пережил политику хранения. Отдельно от backup_repo —
        # там про свежесть и целостность, тут про то, что старое НЕ убирается.
        rot_r = rules.get("backup_rotation")
        bsrv_rot = (s.last_report or {}).get("backup_server") or {}
        # Хранилище отмонтировано: агент шлет блок без repos (пустой список он опускает) и с
        # storage_unavailable (агент 2.78, старый его не передавал). Репозитории были, а теперь их нет -
        # о них ничего не известно, это не "все починилось": ложные отбои ротации, проверки, чистки
        # и репозиториев, а у чистки терялась выдержка сбоя (prune_fail). Сколько репозиториев
        # видели последний раз - bsrv_repos_n; до него (первый тик после обновления) о них говорят
        # открытые алерты по репозиториям. Блок helper'а устарел (helper умер): репозитории в отчете есть, и
        # "устарел" по ним должен прийти, а отбой того, что видел только helper, ждет (bsrv_mute)
        bsrv_repos = bsrv_rot.get("repos") or []
        bsrv_seen = bool(st.get("bsrv_repos_n")) or any(
            (v.get("repos") if isinstance(v, dict) and k != "prune_fail" else v)
            for k in ("backup_repos", "backup_checks", "backup_prunes", "prune_fail", "rotation_stale")
            for v in (st.get(k),))
        # Удалили все репозитории: блок extras helper пишет только после того, как прочел хранилище
        # (при отмонтированном выходит раньше). Пришел блок новее первого пустого отчета
        # (bsrv_empty_at, часы ноды) - хранилище на месте, и репозиториев правда нет
        bsrv_ext_ts = ((s.last_report or {}).get("extras") or {}).get(BSRV_EXTRA_KEY) or {}
        bsrv_ext_ts = bsrv_ext_ts.get("ts") if isinstance(bsrv_ext_ts, dict) else None
        bsrv_clock = (s.last_report or {}).get("clock_unix")
        bsrv_obs = (online_now and report_fresh and bool(bsrv_rot.get("present"))
                    and "backup_repo" not in unobserved.silent(s.last_report))
        # у каких-то репозиториев прием выбросил поля: их не судим, а отбой вида ждет (names дополняем
        # объявленными)
        bsrv_blind = "backup_repo" in blind
        # helper стоит, а блока нет или он застыл. Проверку целостности знает только он, поэтому ей хватает и
        # одного отсутствия блока
        bsrv_mute = not bsrv_extra(s.last_report or {})
        bsrv_wait = bsrv_blind or bsrv_mute and (
            BSRV_EXTRA_KEY in ((s.last_report or {}).get("extras") or {})
            or bool(((s.last_report or {}).get("setup_versions") or {}).get("backupserver-setup")))
        bsrv_rot = unobserved.whole_repos(s.last_report or {})
        bsrv_seen_now = {r.get("name") for r in bsrv_rot.get("repos") or []}

        def bsrv_kept(old) -> dict:
            """Счетчики репозиториев, о которых сейчас не судим"""
            return {k: v for k, v in (old or {}).items() if bsrv_blind and k not in bsrv_seen_now}

        def lost_names(kind: str, key: str) -> None:
            """Обо всем объявленном отчет молчит трое суток (names_held): алерт закрыт без сообщения"""
            quiet_closed.append((s, kind, _LOST_WHY))
            apply(s.id, key, {})

        def rotation_lost() -> None:
            """То же для ротации: имен в ее записи нет, срок - общий"""
            if not st.get("rotation_stale"):
                return
            at = _parse_iso(str(st.get("rotation_unseen") or ""))
            if at is None:
                apply(s.id, "rotation_unseen", now.isoformat())
            elif (now - at).total_seconds() >= unobserved.LOST:
                apply(s.id, "rotation_unseen", None)
                quiet_closed.append((s, "backup_rotation", _LOST_WHY))
                apply(s.id, "rotation_stale", 0)
        # Роль бэкап-сервера сняли: судить об объявленных репозиториях больше не по чему, они висели бы открытыми,
        # а вернувшийся через месяц сервер дал бы отбой о чужой починке или промолчал о той же беде. Закрываем
        # молча, вернут роль - судим заново. Молчит Docker - rest-server мог и остаться: срок как у молчащего источника
        role_gone = online_now and report_fresh and not bsrv_rot.get("present") and not bsrv_blind
        told = [(kind, key) for kind, key in _BSRV_STATE.items() for v in (st.get(key),)
                if (v.get("repos") if isinstance(v, dict) else v)] if role_gone else []
        gone_at = _parse_iso(str(st.get("bsrv_gone_at") or ""))
        if told and gone_at is None:
            apply(s.id, "bsrv_gone_at", now.isoformat())
        elif told and (now - gone_at).total_seconds() >= (
                _INST_LOST_S if unobserved.docker_silent(s.last_report or {}) else _INST_GONE_S):
            quiet_closed.extend((s, kind, "сервер больше не бэкап-сервер") for kind, _key in told)
            for key in (*_BSRV_STATE.values(), "rotation_unseen", "rotation_over", "prune_fail", "prune_skip",
                        "bsrv_gone_at"):
                if st.get(key):
                    apply(s.id, key, 0 if key == "rotation_stale" else None)
        elif not told and gone_at is not None and (role_gone or bsrv_obs):
            apply(s.id, "bsrv_gone_at", None)
        if bsrv_obs and bsrv_repos:
            if len(bsrv_repos) != st.get("bsrv_repos_n"):
                apply(s.id, "bsrv_repos_n", len(bsrv_repos))
            if st.get("bsrv_empty_at") is not None:
                apply(s.id, "bsrv_empty_at", None)
        elif bsrv_obs and bsrv_seen and st.get("bsrv_empty_at") is None \
                and isinstance(bsrv_clock, (int, float)) and bsrv_clock:
            apply(s.id, "bsrv_empty_at", bsrv_clock)
        elif online_now and report_fresh and not bsrv_rot.get("present") and not bsrv_blind and (
                st.get("bsrv_repos_n") or st.get("bsrv_empty_at") is not None):
            apply(s.id, "bsrv_repos_n", None)  # бэкап-сервер сняли: с нового начнем с нуля
            apply(s.id, "bsrv_empty_at", None)
        empty_at = st.get("bsrv_empty_at")
        bsrv_none = (not bsrv_repos and isinstance(empty_at, (int, float))
                     and isinstance(bsrv_ext_ts, (int, float)) and bsrv_ext_ts > empty_at)
        if bsrv_obs and bsrv_none and st.get("bsrv_repos_n"):
            apply(s.id, "bsrv_repos_n", None)
        bsrv_known = (bsrv_obs and not bsrv_rot.get("storage_unavailable")
                      and (bool(bsrv_repos) or not bsrv_seen or bsrv_none))
        if (bsrv_known and rot_r and rot_r["enabled"]
                and "backup_rotation" not in mutes and _rule_scope_ok(rot_r, s)):
            rot_ext = bsrv_extra(s.last_report or {})
            rot_arch = s.backup_repo_archive or {}
            over, seen_over = rotation_overflow(
                bsrv_rot, dict(st.get("rotation_over") or {}), now, rot_ext, rot_arch)
            seen_over = {**bsrv_kept(st.get("rotation_over")), **seen_over}
            if seen_over != (st.get("rotation_over") or {}):
                apply(s.id, "rotation_over", seen_over)
            # одна строка на репозиторий: старье и "удалений нет" у него обычно одна беда
            stale = merge_rotation([x for x in rotation_stale_repos(bsrv_rot, now, rot_ext, rot_arch) + over
                                    if x.split(" (")[0] not in set(s.backup_repo_mutes or [])])
            was_stale = bool(st.get("rotation_stale"))
            look["backup_rotation"] = (None if bsrv_wait else {x.split(" (")[0] for x in stale} | set(seen_over),
                                       [x.split(" (")[0] for x in stale], None)
            if st.get("rotation_unseen") and (stale or not bsrv_wait):
                apply(s.id, "rotation_unseen", None)
            if stale and not was_stale:
                shown = ", ".join(stale[:6]) + (f" и ещё {len(stale) - 6}" if len(stale) > 6 else "")
                fires.append(srv_fire(s, "backup_rotation", rot_r, {"repos": shown, "names": [x.split(" (")[0] for x in stale]}))
                fire_apply.append((s.id, "rotation_stale", 1))
            elif not stale and was_stale and bsrv_wait:
                rotation_lost()
            elif not stale and was_stale:
                # Набор опустел, потому что человек убрал репозитории из учета (архив, мьют), а не
                # потому что ротация заработала: отбой "снова вычищает" был бы неправдой
                raw_over, _seen = rotation_overflow(bsrv_rot, dict(st.get("rotation_over") or {}), now, rot_ext, {})
                if rotation_stale_repos(bsrv_rot, now, rot_ext, {}) + raw_over:
                    quiet_closed.append((s, "backup_rotation", "оставшиеся репозитории в архиве или заглушены"))
                else:
                    recoveries.append(_server_alert_text(
                        "backup_rotation", s.name, "ротация снова вычищает старые снапшоты",
                        srv_url(s, "backup_rotation"), recovery=True, group=s.group_name or ""))
                rec_apply.append((s.id, "rotation_stale", 0))

        # Висячий лок дольше суток: чистка и проверка репозитория не идут. Раньше он был
        # одной из причин backup_repo и терялся в общем списке, без возраста и без того,
        # что из него следует. Шлем при появлении нового залоченного репозитория.
        bsrv = bsrv_rot
        lr = rules.get("backup_lock")
        lock_seen = bsrv_mirror.bsrv_report(s, now) is not None
        if (bsrv_obs and not bsrv.get("storage_unavailable")
                and (lock_seen or st.get("backup_locks")) and "backup_lock" not in mutes):
            locks = long_locked_repos(bsrv, set(s.backup_repo_mutes or []), now) if lock_seen else []
            names = [n for n, _d in locks]
            lock_wait = bsrv_blind or not lock_seen
            names, wait = names_held(st.get("backup_locks"), names, now) if lock_wait else (names, None)
            fresh, keep = names_step(st.get("backup_locks"), names, now, wait=wait)
            look["backup_lock"] = (None if lock_wait else set(names), fresh, keep)
            lock_ok = lr and lr["enabled"] and _rule_scope_ok(lr, s)
            if fresh and lock_ok:
                items = [f"{n} ({d} дн)" for n, d in locks if n in fresh]
                shown = ", ".join(items[:6]) + (f" и еще {len(items) - 6}" if len(items) > 6 else "")
                fires.append(srv_fire(s, "backup_lock", lr, {"repos": shown, "names": sorted(fresh)}))
                fire_apply.append((s.id, "backup_locks", names_said(keep, fresh, now)))
            elif names and keep and keep != st.get("backup_locks"):
                # набор сузился: запоминаем молча, иначе вернувшийся лок не считался бы новым
                apply(s.id, "backup_locks", keep)
            elif not names and keep and not lock_wait:
                recoveries.append(_server_alert_text(
                    "backup_lock", s.name, "висячих локов в репозиториях больше нет",
                    srv_url(s, "backup_lock"), recovery=True, group=s.group_name or ""))
                rec_apply.append((s.id, "backup_locks", {}))
            elif not names and keep:
                lost_names("backup_lock", "backup_locks")

        # Не прошла недельная проверка целостности. Сообщаем о новых сбоях, отбой — когда все прошли.
        cr = rules.get("backup_check")
        if bsrv_known and "backup_check" not in mutes:
            bad = failed_checks(bsrv, bsrv_extra(s.last_report or {}), set(s.backup_repo_mutes or []), now,
                                s.backup_repo_archive)
            check_wait = bsrv_blind or bsrv_mute
            bad, wait = names_held(st.get("backup_checks"), bad, now, kind="backup_check") if check_wait else (sorted(bad), None)
            fresh, keep = names_step(st.get("backup_checks"), bad, now, wait=wait)
            look["backup_check"] = (None if check_wait else set(bad), fresh, keep)
            if fresh and cr and cr["enabled"] and _rule_scope_ok(cr, s):
                shown = ", ".join(fresh[:6]) + (f" и еще {len(fresh) - 6}" if len(fresh) > 6 else "")
                fires.append(srv_fire(s, "backup_check", cr, {"repos": shown, "names": fresh}))
                fire_apply.append((s.id, "backup_checks", names_said(keep, fresh, now)))
            elif bad and keep and keep != st.get("backup_checks"):
                apply(s.id, "backup_checks", keep)
            elif not bad and keep and not check_wait:
                recoveries.append(_server_alert_text(
                    "backup_check", s.name, "проверка целостности репозиториев снова проходит",
                    srv_url(s, "backup_check"), recovery=True, group=s.group_name or ""))
                rec_apply.append((s.id, "backup_checks", {}))
            elif not bad and keep:
                lost_names("backup_check", "backup_checks")

        # Резервный сервер бэкапов: копия отстала (две суток без удачной перекачки), заморожена
        # (на основном разом пропало многое) или в ней испортились файлы. Сообщаем о новых проблемах,
        # отбой - когда все копии снова в порядке.
        mr = rules.get("backup_mirror")
        mirror_report = bsrv_mirror.mirror_report(s, now)
        if online_now and report_fresh and mirror_report is not None and "backup_mirror" not in mutes:
            mp = bsrv_mirror.copy_problems(mirror_report, now)
            keys, wait = names_held(st.get("backup_mirror"), mp, now, "keys") if "backup_mirror" in blind else (sorted(mp), None)
            fresh, keep = names_step(st.get("backup_mirror"), keys, now, "keys", wait)
            look["backup_mirror"] = (None if "backup_mirror" in blind else set(keys), fresh, keep)
            if fresh and mr and mr["enabled"] and _rule_scope_ok(mr, s):
                txt = [t for _l, t in sorted((mp[k] for k in fresh), key=lambda x: -x[0])]
                fires.append(srv_fire(s, "backup_mirror", mr, {
                    "copies": "; ".join(txt[:4]) + (f" и еще {len(txt) - 4}" if len(txt) > 4 else ""), "names": fresh}))
                fire_apply.append((s.id, "backup_mirror", names_said(keep, fresh, now, "keys")))
            elif keys and keep and keep != st.get("backup_mirror"):
                apply(s.id, "backup_mirror", keep)
            elif not keys and keep and "backup_mirror" not in blind:
                recoveries.append(_server_alert_text(
                    "backup_mirror", s.name, "копии на резервном снова в порядке",
                    srv_url(s, "backup_mirror"), recovery=True, group=s.group_name or ""))
                rec_apply.append((s.id, "backup_mirror", {}))
            elif not keys and keep:
                lost_names("backup_mirror", "backup_mirror")

        # Чистка репозитория не работает: не открывает репозиторий, падает, пропущена или не
        # запускается. Как с локом: сообщаем о новых сбоях. Упавшую - только если
        # упал и следующий прогон (_PRUNE_FAIL_HOLD): разовый сбой проходит сам.
        pr = rules.get("backup_prune")
        if bsrv_known and "backup_prune" not in mutes:
            cur = prune_problems(bsrv, bsrv_extra(s.last_report or {}), now,
                                 set(s.backup_repo_mutes or []), s.backup_repo_archive or {})
            held = st.get("prune_fail") if isinstance(st.get("prune_fail"), dict) else {}
            fails = {n: float(held.get(n) or now.timestamp()) for n, (k, _r) in cur.items() if k == "failed"}
            fails = {**bsrv_kept(held), **fails}
            if fails != held:
                apply(s.id, "prune_fail", fails)
            shown_now = {n: r for n, (k, r) in cur.items()
                         if k != "failed" or now.timestamp() - fails[n] >= _PRUNE_FAIL_HOLD}
            names = sorted(shown_now)
            was = st.get("backup_prunes")
            # Пропущенная чистка (пустая политика) для самого прогона успешна (rotation_ok 1), о пропуске говорит
            # только блок helper'а. Блока нет - помним, кто ее пропускал: такой прогон не "снова чистится"
            skipped = {n for n, (k, _r) in cur.items() if k == "skipped"}
            if bsrv_wait:
                skipped |= set(st.get("prune_skip") or []) - set(bsrv_extra(s.last_report or {}).get("repos") or {})
            if sorted(skipped) != (st.get("prune_skip") or []):
                apply(s.id, "prune_skip", sorted(skipped) or None)
            fine = names_mended(was, {r.get("name"): r.get("rotation_ts") or 0 for r in bsrv.get("repos") or []
                                      if r.get("rotation_ok") == 1 and r.get("name") not in skipped})
            names, wait = names_held(was, names, now, fine=fine) if bsrv_wait else (names, None)
            fresh, keep = names_step(st.get("backup_prunes"), names, now, wait=wait)
            look["backup_prune"] = (None if bsrv_wait else set(cur), fresh, keep)
            if fresh and pr and pr["enabled"] and _rule_scope_ok(pr, s):
                items = [f"{n} ({shown_now[n]})" for n in fresh]
                shown = ", ".join(items[:6]) + (f" и еще {len(items) - 6}" if len(items) > 6 else "")
                fires.append(srv_fire(s, "backup_prune", pr, {"repos": shown, "names": fresh}))
                fire_apply.append((s.id, "backup_prunes", names_said(keep, fresh, now)))
            elif names and keep and keep != st.get("backup_prunes"):
                apply(s.id, "backup_prunes", keep)
            elif not names and keep and (not bsrv_wait or fine):
                recoveries.append(_server_alert_text(
                    "backup_prune", s.name, "чистка репозиториев снова работает",
                    srv_url(s, "backup_prune"), recovery=True, group=s.group_name or ""))
                rec_apply.append((s.id, "backup_prunes", {}))
            elif not names and keep:
                lost_names("backup_prune", "backup_prunes")

        # Новый клиент бэкап-сервера без агента в панели. Алерт только про новых: тех, кто
        # уже писал сюда, когда проверка появилась, запоминаем молча (их видно в окне
        # бэкап-сервера пометкой "нет в панели"), иначе первое сообщение было бы на 60 строк.
        ur = rules.get("backup_unmonitored")
        if bsrv_known and "backup_unmonitored" not in mutes:
            cur_un = backup_unmonitored(bsrv, set(s.backup_repo_mutes or []), panel_names, now,
                                        s.backup_repo_archive or {})
            known = st.get("bsrv_clients")
            if bsrv_blind and isinstance(known, list):
                cur_un = sorted({*cur_un, *known})
            if not isinstance(known, list):
                if not bsrv_blind:  # точка отсчета - только по целому списку
                    apply(s.id, "bsrv_clients", cur_un)
            else:
                new = [n for n in cur_un if n not in set(known)]
                look["backup_unmonitored"] = (None if bsrv_blind else set(new), new, None)
                # выпавшего из списка помним _NAME_AGAIN_S: мигающий клиент новым не считается
                left = {n: float((st.get("bsrv_clients_gone") or {}).get(n) or now.timestamp())
                        for n in known if n not in set(cur_un)}
                left = {n: t for n, t in left.items() if now.timestamp() - t < _NAME_AGAIN_S}
                if left != (st.get("bsrv_clients_gone") or {}):
                    apply(s.id, "bsrv_clients_gone", left or None)
                cur_un = sorted({*cur_un, *left})
                if new and ur and ur["enabled"] and _rule_scope_ok(ur, s):
                    shown = ", ".join(new[:6]) + (f" и еще {len(new) - 6}" if len(new) > 6 else "")
                    fires.append(srv_fire(s, "backup_unmonitored", ur, {"repos": shown, "names": new}))
                    fire_apply.append((s.id, "bsrv_clients", cur_un))
                elif cur_un != sorted(known):
                    apply(s.id, "bsrv_clients", cur_un)

        # Бэкап-сервер: репозитории, требующие внимания (устарели/битые), кроме
        # заглушенных. Алертим при появлении НОВЫХ проблемных, recovery - когда все чисты.
        rr = rules.get("backup_repo")
        if bsrv_known and "backup_repo" not in mutes:
            repo_ext = bsrv_extra(s.last_report or {})
            probs = _backup_problem_repos(bsrv, set(s.backup_repo_mutes or []), now, repo_ext,
                                          panel_names, s.backup_repo_archive or {})
            fine = names_mended(st.get("backup_repos"), {r.get("name"): r.get("last_activity") or 0
                                                         for r in bsrv.get("repos") or [] if r.get("valid")})
            probs, wait = names_held(st.get("backup_repos"), probs, now, kind="backup_repo",
                                     fine=fine) if bsrv_wait else (sorted(probs), None)
            new_names, keep = names_step(st.get("backup_repos"), probs, now, wait=wait)
            look["backup_repo"] = (None if bsrv_wait else set(probs), new_names, keep)
            repo_ok = rr and rr["enabled"] and _rule_scope_ok(rr, s)
            if new_names and repo_ok:
                n = len(new_names)
                # с причиной у каждого: по голому списку имен было не понять, что делать
                byname = {r.get("name"): r for r in bsrv.get("repos") or []}
                whys = [repo_reason(byname.get(p) or {}, now, repo_ext, panel_names) for p in new_names]
                items = [f"{p} ({why})" for p, why in zip(new_names, whys)]
                lst = ", ".join(items[:8]) + (f" и еще {n - 8}" if n > 8 else "")
                shown = f"{n} шт.: {lst}"
                fires.append(srv_fire(s, "backup_repo", rr, {
                    "repos": shown, "names": new_names, "whys": whys}))
                fire_apply.append((s.id, "backup_repos", names_said(keep, new_names, now)))
            elif probs and keep and keep != st.get("backup_repos"):
                apply(s.id, "backup_repos", keep)
            elif not probs and keep and (not bsrv_wait or fine):
                # объявленные репозитории не починились, а ушли в архив или заглушены: молча
                was = st.get("backup_repos")
                was = set((was.get("repos") or was.get("told") or []) if isinstance(was, dict) else was)
                hidden = was & set(_backup_problem_repos(bsrv, set(), now, repo_ext, panel_names, {}))
                if hidden:
                    quiet_closed.append((s, "backup_repo", "оставшиеся репозитории в архиве или заглушены"))
                else:
                    recoveries.append(_server_alert_text(
                        "backup_repo", s.name, "все репозитории снова в норме",
                        srv_url(s, "backup_repo"), recovery=True, group=s.group_name or ""))
                rec_apply.append((s.id, "backup_repos", []))
            elif not probs and keep:
                lost_names("backup_repo", "backup_repos")

        # Списка нет целиком (или его не узнать): блоки выше не судили, а срок молчания идет и тут
        if online_now and report_fresh:
            gone = unobserved.silent(s.last_report)
            for kind, key, field in (("backup_lock", "backup_locks", "repos"), ("backup_check", "backup_checks", "repos"),
                                     ("backup_prune", "backup_prunes", "repos"), ("backup_repo", "backup_repos", "repos"),
                                     ("backup_mirror", "backup_mirror", "keys")):
                if kind not in gone or not (prev := st.get(key)) or kind in mutes:
                    continue
                held, wait = names_held(prev, [], now, field, kind)
                keep = names_step(prev, held, now, field, wait)[1]
                if not held:
                    lost_names(kind, key)
                elif keep != prev:
                    apply(s.id, key, keep)
            if "backup_rotation" in gone:
                rotation_lost()

    # Сервер, на котором оценка упала, пропускаем целиком: его переходы этого тика откатываются,
    # остальные серверы оцениваются как обычно. Ошибка - в журнал ошибок панели (log.exception
    # туда пишет обработчик планировщика) и в пульс: стадия падает на сервере N тиков подряд -
    # сторож скажет об этом снаружи
    failed: list[str] = []
    for s in servers:
        lens = (len(fires), len(fire_apply), len(recoveries), len(rec_apply), len(known_upd), len(known_add),
                len(mute_lift), len(kexp_upd), len(marks), len(quiet_closed), len(mute_swap), len(known_remind),
                len(fixed_upd), len(snooze_put), len(inst_closed))
        st0, was_changed = dict(cur_by_id[s.id]), s.id in changed_ids
        try:
            await one_server(s)
        except Exception:  # noqa: BLE001 - остальные серверы должны оцениться
            log.exception("серверные алерты: оценка сервера %s упала, сервер пропущен", s.name)
            failed.append(s.name)
            for lst, n in zip((fires, fire_apply, recoveries, rec_apply, known_upd, known_add, mute_lift,
                               kexp_upd, marks, quiet_closed, mute_swap, known_remind, fixed_upd, snooze_put,
                               inst_closed), lens):
                del lst[n:]
            marks.append((s.id, *lens[:4]))
            cur_by_id[s.id] = st0
            onboard_closed.pop(s.id, None)
            if not was_changed:
                changed_ids.discard(s.id)
    if failed:
        heartbeat.stage_partial(_SERVER_STAGE, ", ".join(failed[:5]) + (f" и еще {len(failed) - 5}"
                                                                            if len(failed) > 5 else ""))

    if gap_n and not gap_was_announced:
        full = (f"🔴📡 Панель не получает отчеты\nЗамолчали разом {gap_n} из {gap_total} серверов. "
                "Похоже на сбой приема на стороне панели (backend, прокси, сеть панели), а не на серверах: "
                "недоступен по каждому не шлем")
        fires.append(alerts.Msg(
            f"🔴📡 <b>Панель не получает отчеты</b>\nЗамолчали разом {gap_n} из {gap_total} серверов. "
            "Проверьте прием отчетов в панели", "servers", "", kind="ingest_gap", target="панель", full=full))
        _gap_said["at"] = now
    elif not gap_n and gap_was_announced:
        recoveries.append(alerts.Msg("✅📡 Панель снова получает отчеты серверов", "servers", "",
                                     kind="ingest_gap", target="панель", recovery=True))
        _gap_said.pop("at", None)

    # Отбои не всегда несут ref, а имена серверов могут совпадать.
    end = (None, len(fires), len(fire_apply), len(recoveries), len(rec_apply))
    message_owners = {
        id(m): sid
        for (sid, f0, _a0, r0, _ra0), (_, f1, _a1, r1, _ra1) in zip(marks, [*marks[1:], end])
        for m in (*fires[f0:f1], *recoveries[r0:r1])
        if m.kind != "ingest_gap"
    }
    if onboarding or modes:
        # У серверов на подключении уходит только офлайн и критичный диск, у остальных - по режиму
        # (app/alert_mode.py). Отметки придержанных событий пишутся сразу, как будто сообщение
        # дошло: после закрытия подключения или смены режима старое не придет
        quiet_closed[:] = [x for x in quiet_closed if not cur_by_id[x[0].id].get(alert_mode.MARK + x[1])]
        marks.append(end)
        now_apply: list[tuple[int, str, object]] = []
        nf, nfa, nr, nra = [], [], [], []
        for (sid, f0, a0, r0, ra0), (_n, f1, a1, r1, ra1) in zip(marks, marks[1:]):
            if sid in onboarding:
                kf, kfa = onboard_mod.split(sid, fires[f0:f1], fire_apply[a0:a1], now_apply)
                kr, kra = onboard_mod.split(sid, recoveries[r0:r1], rec_apply[ra0:ra1], now_apply)
            else:
                kf, kfa, kr, kra = fires[f0:f1], fire_apply[a0:a1], recoveries[r0:r1], rec_apply[ra0:ra1]
            if sid in modes:
                kf, kfa = alert_mode.split_fires(sid, modes[sid], before_by_id[sid], cur_by_id[sid], kf, kfa, now_apply)
                kr, kra = alert_mode.split_recoveries(sid, cur_by_id[sid], kr, kra, now_apply)
            nf += kf
            nfa += kfa
            nr += kr
            nra += kra
        fires[:], fire_apply[:], recoveries[:], rec_apply[:] = nf, nfa, nr, nra
        for sid, key, value in now_apply:
            apply(sid, key, value)

    # parse_mode=HTML: имя сервера идёт ссылкой <a href> (как у сайтов). Контент экранирован.
    # Исторические имена полей состояния, отличающиеся от вида сообщения.
    state_kinds = {
        **_EVENT_STATE, "rotation_stale": "backup_rotation",
        "backup_locks": "backup_lock", "backup_checks": "backup_check", "backup_prunes": "backup_prune",
        "bsrv_clients": "backup_unmonitored", "backup_repos": "backup_repo",
    }
    state_suffixes = ("_told_lvl", "_sig", "_told", "_calm", "_hush", "_said", "_was", "_who", "_val", "_at", "_ver")

    fired = {(message_owners.get(id(m)), m.kind) for m in fires}
    for collection in (fires, recoveries):
        for message in collection:
            sid = message_owners.get(id(message))
            if message.recovery and sid is not None and (sid, message.kind) in fired and not getattr(message, "notice", None):
                # диск заменили, а другой сломан: об остальном в этом же тике ушел новый алерт, и
                # "диск заменен" закрыть его ленту не должен
                message.notice = {"stream": f"server:{sid}:{message.kind}", "phase": "event", "source_id": sid,
                                  "observed_at": now.isoformat(), "members": [], "level": 0,
                                  "occurrence": f"lift:{now.isoformat()}"}
            if not getattr(message, "notice", None):
                message.notice = {"stream": f"server:{sid}:{message.kind}" if sid is not None else
                                             f"panel:{message.kind}",
                                  "phase": "recovery" if message.recovery else "fire",
                                  "observed_at": now.isoformat(), "source_id": sid,
                                  "members": list(message.mutes or []),
                                  "level": 0 if message.recovery else 1}
            if getattr(message, "unsaid", False):
                message.notice["unsaid"] = True  # закрыть ленту, человеку не слать (app/alert_mode.py)
            if sid is not None and message.notice["phase"] == "fire" and "instance" not in message.notice and not (
                    alert_mode.told(before_by_id[sid], message.kind) and alert_mode.told(cur_by_id[sid], message.kind)):
                # Состояние говорит, что алерта нет: прежний закрыли молча (заглушили, отмонтировали,
                # убрали в архив), а лента открыта. Без этого новая беда сошла бы за повтор
                message.notice["closed"] = True

    def acknowledged(messages: list[alerts.Msg], finished: set[int]):
        sent: dict[int, set[str]] = {}
        pending: dict[int, set[str]] = {}
        for i, message in enumerate(messages):
            sid = message_owners.get(id(message))
            if sid is not None:
                (sent if i in finished else pending).setdefault(sid, set()).add(message.kind)

        def confirmed(sid: int, key: str) -> bool:
            if not can_send:
                return False
            unfinished = pending.get(sid)
            if not unfinished:
                return True
            complete = sent.get(sid, set())
            kind = state_kinds.get(key, key)
            if key.startswith(alert_mode.MARK):
                kind = key.split(":")[1]
            elif key.startswith(("offline_", "oom_")):
                kind = key.partition("_")[0]
            elif kind == key and key not in settings_store.SERVER_ALERT_KINDS and key not in complete | unfinished:
                kind = next((key.removesuffix(suffix) for suffix in state_suffixes if key.endswith(suffix)), key)
            # Если один сервер породил несколько сообщений одного вида, их общее
            # состояние можно менять, только когда ни одно из них не требует повтора.
            return kind in complete and kind not in unfinished

        return confirmed

    oom_finished: set[int] = set()
    fire_finished: set[int] = set()
    fire_accepted: set[int] = set()
    rec_accepted: set[int] = set()

    def admission_patch(messages, patches):
        async def commit(session, admitted):
            owned = acknowledged(messages, admitted)
            grouped = {}
            for sid, key, value in patches:
                if owned(sid, key):
                    grouped.setdefault(sid, {})[key] = value
            for sid in sorted(grouped):
                row = await session.get(Server, sid, with_for_update=True)
                if row is not None:
                    row.alert_state = {**(row.alert_state or {}), **grouped[sid]}
        return commit

    # Source policy must be durable before the outbox inspects it. In particular,
    # a hold released for worsening conditions must not defer its new incident
    # using the old snooze. The CAS preserves a concurrent operator's new policy.
    if snooze_put:
        async with session_factory() as session:
            for sid, mk, expect, new_u, txt in sorted(snooze_put, key=lambda change: (change[0], change[1])):
                # Serialize the CAS with operator changes on SQLite and PostgreSQL.
                await session.execute(update(Server).where(Server.id == sid)
                                      .values(alert_snoozes=Server.alert_snoozes))
                row = await session.get(Server, sid, with_for_update=True)
                if row is None:
                    continue
                if mk == mute_watch.SERVER:
                    if mute_watch._ts(row.snooze_until) != mute_watch._ts(expect):
                        continue  # срок успели поменять руками - их решение главнее
                    row.snooze_until = mute_watch._ts(new_u)
                else:
                    snz = dict(row.alert_snoozes or {})
                    if mute_watch._ts(snz.get(mk)) != mute_watch._ts(expect):
                        continue
                    if new_u is None:
                        snz.pop(mk, None)
                    else:
                        snz[mk] = new_u
                    row.alert_snoozes = snz
                if txt:
                    session.add(AuditLog(username="авто", action="mute_lifted", target=row.name[:255], detail=txt))
            await session.commit()

    delivery = {"oom_finished": oom_finished} if any(getattr(m, "kind", "") == "oom" for m in fires) else {}
    fire_ok = await alerts.dispatch(cfg, can_send, fires, threshold, parse_mode="HTML",
                                    session_factory=session_factory, finished=fire_finished,
                                    accepted=fire_accepted, on_accept=admission_patch(fires, fire_apply),
                                    now=now, **delivery)
    fire_ack = acknowledged(fires, fire_finished | fire_accepted)
    for sid, key, value in fire_apply:
        if fire_ok or fire_ack(sid, key) or (sid in oom_finished and key.startswith("oom_")):
            apply(sid, key, value)
    known_upd.extend(entry for entry in known_remind if fire_ok or fire_ack(entry[0], "known"))
    for i, m in enumerate(fires):
        name = (getattr(m, "notice", None) or {}).get("instance")
        if name is None or fire_ok or i in fire_finished or i in fire_accepted:
            continue
        # контейнер, юнит в цикле, очередь: отметку ставит тот же проход, что и сообщение, а его не
        # приняли (слать некуда) - придет, когда будет куда
        sid = message_owners[id(m)]
        where, flag = _INST_STATE[m.kind]
        box = dict(cur_by_id[sid].get(where) or {})
        box[name] = {**(box.get(name) or {}), flag: False} if flag else False
        apply(sid, where, box)

    rec_finished: set[int] = set()
    rec_ok = await alerts.dispatch(cfg, can_send, recoveries, threshold, parse_mode="HTML",
                                   session_factory=session_factory, finished=rec_finished,
                                   accepted=rec_accepted, on_accept=admission_patch(recoveries, rec_apply), now=now)
    rec_ack = acknowledged(recoveries, rec_finished | rec_accepted)
    for sid, key, value in rec_apply:
        if rec_ok or rec_ack(sid, key):
            apply(sid, key, value)

    if can_send and not gap_n and not gap_after and not panel_just_started(now):
        # молчащий сервер заглушен, а за ним лежит незаглушенное: одна сводка (app/behind.py)
        try:
            await behind.tick(session_factory, cfg, now, servers=servers, silent=silent, maint=(maint_srv, maint_chk),
                              idx=pidx, levels=offline_level, states=cur_by_id, apply=apply,
                              srv_rule=rules.get("offline") or _fallback_rule("offline"),
                              site_rule=site_down, base=base, threshold=threshold)
        except Exception:  # noqa: BLE001 - остальное за тик уже отправлено, его состояние надо записать
            log.exception("серверные алерты: сводка о стоящих за заглушенными серверами не собрана")
            heartbeat.stage_partial("серверные алерты", "сводка за заглушенными")

    if changed_ids or known_upd or known_add or onboard_closed or mute_lift or kexp_upd or quiet_closed or mute_swap \
            or fixed_upd or inst_closed:
        async with session_factory() as session:
            for qs, qk, name, why in inst_closed:
                if await notification_store.close(session, f"server:{qs.id}:{qk}:{name}"):
                    session.add(AlertEvent(
                        kind=qk[:40], target=qs.name[:255], section=_ALERT_SECTION.get(qk, "servers")[:20],
                        grp=(qs.group_name or "")[:255], recovery=True,
                        text=f"{qs.name}: {settings_store.SERVER_ALERT_KINDS.get(qk, (qk,))[0]} - {name}, "
                             f"закрыто без отбоя, {why}"[:4000]))
            for qs, qk, why in quiet_closed:
                if any(sid == qs.id and k == qk for sid, k, _v in rec_apply if k == qk) and int(
                        cur_by_id[qs.id].get(qk) or 0):
                    continue  # отбой не записался (пачка не ушла): закроется на следующем тике
                await notification_store.close(session, f"server:{qs.id}:{qk}")
                session.add(AlertEvent(kind=qk[:40], target=qs.name[:255], section=_ALERT_SECTION.get(qk, "servers")[:20],
                                       grp=(qs.group_name or "")[:255], recovery=True,
                                       text=f"{qs.name}: {settings_store.SERVER_ALERT_KINDS.get(qk, (qk,))[0]} - "
                                            f"закрыто без отбоя, {why}"[:4000]))
            # Все, кого тик правит, - под замком сразу и по возрастанию id, как везде: отметку, которую человек
            # ставит в эту же секунду, запись всей колонки затерла бы
            touched = {x[0] for part in (known_upd, known_add, mute_lift, mute_swap, fixed_upd, kexp_upd) for x in part}
            held = {sid: await session.get(Server, sid, with_for_update=True)
                    for sid in sorted(touched | changed_ids | onboard_closed.keys())}
            for sid in sorted(changed_ids):
                row = held[sid]
                if row is not None:
                    row.alert_state = state_fit(row, listen_watch.merge_tick(
                        before_by_id[sid], row.alert_state or {}, cur_by_id[sid]))
            for sid, kk, at, new_k, what in known_upd:
                row = held[sid]
                cur = dict((row.known_issues if row is not None else None) or {})
                if not isinstance(cur.get(kk), dict) or cur[kk].get("at") != at:
                    continue  # отметку успели поменять руками - их версия главнее
                if new_k is None:
                    cur.pop(kk)
                    session.add(AuditLog(username="авто", action="known_" + what, target=row.name[:255], detail=kk))
                else:
                    cur[kk] = new_k
                row.known_issues = cur or None
            for sid, kk, ent in known_add:
                row = held[sid]
                if row is None:
                    continue
                cur = dict(row.known_issues or {})
                if kk not in cur:  # отметку успели поставить руками - их версия главнее
                    cur[kk] = ent
                    row.known_issues = cur
            for sid, made in onboard_closed.items():
                row = held[sid]
                if row is not None and row.onboard_done_at is None:
                    row.onboard_done_at, row.onboard_by = now, "авто"
                    session.add(AuditLog(username="авто", action="onboard_done", target=row.name[:255],
                                         detail=", ".join(made)))
            for sid, mk, txt in mute_lift:
                row = held[sid]
                if row is not None and mk in (row.alert_mutes or []):
                    # сняли руками раньше нас - в журнал писать нечего
                    row.alert_mutes = [m for m in row.alert_mutes if m != mk]
                    session.add(AuditLog(username="авто", action="mute_lifted", target=row.name[:255], detail=txt))
            for sid, old, new in mute_swap:
                row = held[sid]
                if row is not None and old in (row.alert_mutes or []):
                    row.alert_mutes = list(dict.fromkeys(new if m == old else m for m in row.alert_mutes))
            for sid, fk, at, new_f in fixed_upd:
                row = held[sid]
                cur = dict((row.alert_fixed if row is not None else None) or {})
                if not isinstance(cur.get(fk), dict) or cur[fk].get("at") != at:
                    continue  # отметку успели поставить заново - их версия главнее
                if new_f is None:
                    cur.pop(fk)
                else:
                    cur[fk] = new_f
                row.alert_fixed = cur or None
            for sid, kk, at, new_e in kexp_upd:
                row = held[sid]
                cur = dict((row.kube_expiry_ignored if row is not None else None) or {})
                if not isinstance(cur.get(kk), dict) or str(cur[kk].get("at") or "") != at:
                    continue  # отметку успели поменять руками - их версия главнее
                if new_e is None:
                    cur.pop(kk)
                else:
                    cur[kk] = new_e
                row.kube_expiry_ignored = cur or None
            await session.commit()


# с какого момента вида с начатой выдержкой (<вид>_since) нет в условиях: {вид: iso}
_SINCE_GONE = "since_gone"


def _since_gone_hold(s: Server) -> float:
    """Сколько вид может отсутствовать в условиях, не теряя начатую выдержку: выдержка сервера, но не
    меньше часа (своя выдержка у видов бывает длиннее общей и нигде не хранится)"""
    ss = s.alert_sustain_seconds
    return max(float(_SUSTAIN_DEFAULT if ss is None else max(int(ss), 0)), 3600.0)


def _would_alert(s: Server, key: str, rules: dict, now: datetime) -> bool:
    """Дойдет ли до алерта вид, который еще ждет выдержки: давно не виден в условиях (источник
    выключен), правило включено и про этот сервер, вид не заглушен (мьют, снуз кнопкой), не отмечен
    известной проблемой, не придержан подключением и не молчит в режиме сервера - как решает
    основной цикл. Уровень будущего алерта неизвестен: берем 2"""
    st = s.alert_state or {}
    since = _parse_iso(str(st.get(f"{key}_since") or ""))
    if key in (st.get(_SINCE_GONE) or {}) and since is not None \
            and (now - since).total_seconds() > _since_gone_hold(s):
        return False
    rule = rules.get(key)
    if rule is not None and (not rule.get("enabled", True) or not _rule_scope_ok(rule, s)):
        return False
    mutes = set(s.alert_mutes or []) | alert_category.muted_kinds(s, now)
    for k, until in (s.alert_snoozes or {}).items():
        u = _parse_iso(until)
        if u is not None and u > now:
            mutes.add(k)
    level = int(st.get(key) or 0) or 2
    if alert_mode.of(s) == alert_mode.CRITICAL and key in ("disk", "inode"):
        # здесь от уровня зависит, придет ли алерт вообще: берем нынешний
        level = _fill_raw(s, max((x[0] for x in (_disk_fill_samples(s, now) if key == "disk"
                                                 else _inode_samples(s.last_report or {}))), default=0.0))
    if _muted(key, level, mutes):
        return False
    if onboard_mod.active(s, now) and not onboard_mod.cond_ok(key, level):
        return False
    if alert_mode.quiet_now(s, key, level):
        return False
    return not known_mod.covers((s.known_issues or {}).get(key), level, st.get(f"{key}_sig"))


async def maintenance_tick(
    session_factory: async_sessionmaker[AsyncSession], settings: Settings, now: datetime
) -> None:
    """Сверка после окон обслуживания и уборка давно прошедших разовых окон (app/maint.py).
    Сверка через maint.VERIFY_AFTER после конца: к этому времени сборщик уже прошел по
    серверам без снуза, и alert_state говорит, что сломано на самом деле."""
    msgs: list[alerts.Msg] = []
    pending: list[tuple[MaintenanceWindow, datetime]] = []
    async with session_factory() as session:
        windows = list(await session.scalars(select(MaintenanceWindow).order_by(MaintenanceWindow.id)))
        if not windows:
            return
        cfg = await settings_store.get_alert_config(session, settings)
        muted = await settings_store.get_muted(session)
        rules = await settings_store.get_server_alert_rules(session)
        can_send = not muted and alerts.alerts_enabled(cfg)
        tz = cfg.get("tz") or "Europe/Moscow"
        # id серверов и мониторов, удаленных до того, как их стали убирать из окон, или
        # пропавших при восстановлении старого бэкапа без окон
        in_srv = {int(i) for w in windows for i in (w.server_ids or [])}
        in_chk = {int(i) for w in windows for i in (w.check_ids or [])}
        gone = await maint.forget(session, servers=in_srv - set(await session.scalars(select(Server.id))),
                                  checks=in_chk - set(await session.scalars(select(Check.id))))
        for w in windows:
            if w.id in gone:
                continue
            if maint.finished(w, now) and (now - _aware(w.ends_at)).total_seconds() > maint.KEEP_DONE:
                await session.delete(w)
                continue
            occ = maint.due_verify(w, now, tz)
            if occ is None:
                continue
            if not can_send:
                w.verified_end = occ[1]
                continue
            srvs = list(await session.scalars(select(Server).where(
                Server.id.in_(w.server_ids or []), Server.enabled.is_(True)))) if w.server_ids else []
            chks = list(await session.scalars(select(Check).where(
                Check.id.in_(w.check_ids or []), Check.enabled.is_(True)))) if w.check_ids else []
            bad: list[str] = []
            for s in sorted(srvs, key=lambda x: x.name):
                if not seen_online(s, now):
                    bad.append(f"{s.name} - не на связи")
                    continue
                st = s.alert_state or {}
                # и то, что уже видно, но еще не дождалось выдержки срабатывания (<вид>_since): к сверке
                # выдержки CPU, памяти, подов не прошли, и "все в норме" было бы неправдой
                kinds = sorted(k for k in settings_store.SERVER_ALERT_KINDS if (
                    isinstance(st.get(k), int) and not isinstance(st.get(k), bool) and st[k] > 0
                    and not alert_mode.quiet_now(s, k, st[k])) or (
                    st.get(f"{k}_since") and _would_alert(s, k, rules, now)))
                parts = [settings_store.SERVER_ALERT_KINDS[k][0] for k in kinds]
                for k, (names, off) in alert_mode.broken_items(s, now, waiting=True).items():
                    if k not in kinds and not off and not alert_mode.quiet_now(s, k, 2) and _would_alert(s, k, rules, now):
                        parts.append(settings_store.SERVER_ALERT_KINDS[k][0]
                                     + (f" ({tg_fmt.names(names, 3)})" if names else ""))
                if parts:
                    bad.append(f"{s.name} - " + ", ".join(parts))
            for c in sorted(chks, key=lambda x: x.name):
                if c.last_status in ("down", "degraded"):
                    bad.append(f"{c.name} - " + ("недоступен" if c.last_status == "down" else "тормозит"))
            text = maint.verify_text(w.title, bad, len(srvs), len(chks))
            m_what, m_facts = maint.verify_short(bad)
            msgs.append(alerts.Msg(
                tg_fmt.render("⚠️🚧" if bad else "🚧", f"<b>{html.escape(w.title)}</b>", m_what, m_facts),
                "servers", "", kind="maint", full=("⚠️ " if bad else "🚧 ") + html.escape(text)))
            msgs[-1].notice = {"stream": f"maintenance:{w.id}:verify", "phase": "event", "members": [],
                               "level": 1 if bad else 0,
                               "observed_at": _aware(now).astimezone(timezone.utc).isoformat(),
                               "occurrence": _aware(occ[1]).astimezone(timezone.utc).isoformat()}
            pending.append((w, occ[1]))
        await session.commit()
    if not msgs:
        return
    finished: set[int] = set()
    accepted: set[int] = set()

    async def admitted(session):
        for snapshot, end in pending:
            window = await session.get(MaintenanceWindow, snapshot.id, with_for_update=True)
            if window is not None and all(getattr(window, key) == getattr(snapshot, key) for key in (
                "created_at", "title", "server_ids", "check_ids", "starts_at", "ends_at",
                "repeat", "weekdays", "verify", "verified_end",
            )):
                window.verified_end = end

    if await alerts.dispatch(cfg, True, msgs, int(cfg.get("flood_threshold", 6)), parse_mode="HTML",
                             session_factory=session_factory, finished=finished, accepted=accepted,
                             on_accept=admitted, now=now):
        finished.update(range(len(msgs)))
    if finished:
        async with session_factory() as session:
            for i in sorted(finished):
                snapshot, end = pending[i]
                w = await session.get(MaintenanceWindow, snapshot.id, with_for_update=True)
                # Правка окна во время отправки может потребовать новой сверки.
                if w is not None and all(getattr(w, key) == getattr(snapshot, key) for key in (
                    "created_at", "title", "server_ids", "check_ids", "starts_at", "ends_at",
                    "repeat", "weekdays", "verify", "verified_end",
                )):
                    w.verified_end = end
            await session.commit()


# Команда живёт секунды: агент забирает её за 1-15с, helper отвечает в пределах 90с
# (столько же ждёт спул на ноде). Всё, что висит дольше, до ноды не доехало.
CONTAINER_COMMAND_TIMEOUT = 90
BACKUP_DEPLOY_TIMEOUT = 12 * 60
_CMD_STUCK_SECONDS = 10 * 60
# disk_fix run ждет helper до 15 минут (docker builder prune по большому кэшу)
_FIX_STUCK_SECONDS = 20 * 60


# итог команды, на которую нода не ответила вовремя. Настоящий ответ, пришедший позже, его заменяет
# (api/servers.py _transition_running_command)
COMMAND_NO_ANSWER = "агент не ответил (таймаут)"


def command_expired(model, now: datetime):
    # забранная нодой ждет ответа с момента выдачи (done_at у running), остальные - с постановки
    since = func.coalesce(model.done_at, model.created_at)
    if model is not BackupCommand:
        return since <= now - timedelta(seconds=CONTAINER_COMMAND_TIMEOUT)
    return or_(
        and_(model.action == "disk_fix", since <= now - timedelta(seconds=_FIX_STUCK_SECONDS)),
        and_(model.action == "deploy_server",
             since <= now - timedelta(seconds=BACKUP_DEPLOY_TIMEOUT + 60)),
        and_(model.action.not_in(("disk_fix", "deploy_server")),
             since <= now - timedelta(seconds=_CMD_STUCK_SECONDS)),
    )


async def _expire_commands(session_factory: async_sessionmaker[AsyncSession]) -> None:
    """Закрывает команды, застрявшие в pending/running.

    Иначе они висят вечно: живьём три «обновить restic» простояли в running трое
    суток, и в панели это выглядело как «кнопка ничего не делает» — без единого
    следа причины. Теперь пользователь видит явный отказ и может повторить.
    """
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(seconds=_CMD_STUCK_SECONDS)
    stuck = (BackupCommand.status.in_(("pending", "running")), command_expired(BackupCommand, now))
    async with session_factory() as session:
        # поставленные человеком - в журнал ошибок панели: кнопка "ничего не сделала"
        mine = list(await session.scalars(select(BackupCommand).where(*stuck, BackupCommand.created_by != "")))
        expired = set(await session.scalars(
            update(BackupCommand)
            .where(*stuck)
            .values(status="error", ok=False, result=COMMAND_NO_ANSWER, done_at=now,
                    payload=case((BackupCommand.action == "disk_fix", BackupCommand.payload)))
            .returning(BackupCommand.id)
            .execution_options(synchronize_session=False)
        ))
        # Старые результаты записывались открытым текстом. Новый шифротекст нужен только
        # ожидающему воркеру, а после его остановки удаляется по тому же таймауту.
        await session.execute(
            update(BackupCommand)
            .where(BackupCommand.action.in_(backup_command_result.PRIVATE_ACTIONS),
                   BackupCommand.status.in_(("done", "error")), BackupCommand.result != "",
                   or_(~BackupCommand.result.startswith(backup_command_result.SEALED_PREFIX),
                       BackupCommand.created_at < cutoff))
            .values(result="")
        )
        if expired:
            log.info("закрыто зависших backup-команд: %d", len(expired))
        await session.commit()
    # Do not hold backup locks while waiting on container commands, which are claimed first.
    expired_containers = []
    async with session_factory() as session:
        for kind, model in (("docker", DockerCommand), ("kube", KubeCommand)):
            commands = await session.scalars(
                update(model)
                .where(model.status.in_(("pending", "running")), command_expired(model, now))
                .values(status="error", ok=False, result=COMMAND_NO_ANSWER, done_at=now)
                .returning(model)
            )
            expired_containers.extend((kind, c) for c in commands if c.created_by)
        await session.commit()
    for kind, c in expired_containers:
        await panel_errors.command_failed(session_factory, kind, c, soon=False)
    for c in mine:
        if c.id not in expired:
            continue  # агент успел ответить после SELECT
        c.result = COMMAND_NO_ANSWER
        await panel_errors.command_failed(session_factory, "backup", c, soon=False)


# --- авто-очистка диска (галочка сервера, по умолчанию выключена) ---
# Только безопасная часть каталога "Освободить": то, что пересоздается само или является
# мусором. Лог контейнера (содержимое пропадает) в авторежим не входит. Разрешено ли
# действие на ноде, по-прежнему решает /etc/kervax/fix.conf (fix.allow в разборе места).
_AUTOFIX_ACTIONS = ("journal", "rotated-logs", "apt-cache", "dnf-cache", "coredumps",
                    "crash-reports", "docker-dangling", "docker-build-cache")
_AUTOFIX_LABEL = {
    "journal": "журнал systemd", "rotated-logs": "старые ротированные логи",
    "apt-cache": "кэш пакетов apt", "dnf-cache": "кэш пакетов dnf/yum",
    "coredumps": "дампы памяти упавших программ", "crash-reports": "отчеты о падениях",
    "docker-dangling": "образы docker без тега", "docker-build-cache": "кэш сборки docker",
}
_AUTOFIX_MIN = 64 * 1024 ** 2   # меньше - не стоит запуска
_AUTOFIX_COOLDOWN = 6 * 3600    # одно и то же действие на ноде - не чаще
_AUTOFIX_AGENT = (2, 13)        # агент, который передает disk_fix в спул helper'а


def _ver_tuple(v) -> tuple[int, ...]:
    try:
        return tuple(int(x) for x in str(v or "0").split("."))
    except ValueError:
        return (0,)


async def autofix_disks(session_factory: async_sessionmaker[AsyncSession], now: datetime) -> int:
    """Авто-очистка: у серверов с галочкой, когда раздел дошел до порога предупреждения,
    ставит в очередь одно безопасное действие "Освободить" - самое крупное. Следующее -
    когда это отработает (одна команда на сервер за раз) и только если раздел все еще выше
    порога. Одно и то же действие повторяется не чаще раза в 6 часов, чтобы не долбить
    ноду, где место съедает что-то другое. Возвращает, сколько команд поставлено."""
    queued = 0
    async with session_factory() as session:
        servers = list(await session.scalars(
            select(Server).where(Server.enabled.is_(True), Server.disk_autofix.is_(True))))
        for s in servers:
            with report_data.apart(s, "авто-очистка дисков"):
                rep = s.last_report or {}
                if _ver_tuple(rep.get("agent_version")) < _AUTOFIX_AGENT:
                    continue
                block = disk_usage_block(rep)
                allow = set(((block or {}).get("fix") or {}).get("allow") or [])
                if not block or not allow:
                    continue
                thr = s.disk_warn_percent or s.disk_alert_percent or s.disk_crit_percent or 85
                hot = {f.get("mount") for f in block["fs"]
                       if isinstance(f, dict) and float(f.get("pct") or 0) >= thr}
                if not hot:
                    continue
                busy = await session.scalar(
                    select(BackupCommand.id).where(
                        BackupCommand.server_id == s.id, BackupCommand.action == "disk_fix",
                        BackupCommand.status.in_(("pending", "running"))).limit(1))
                if busy:
                    continue
                st = dict(s.disk_autofix_state or {})
                cands = [
                    i for i in block.get("items") or []
                    if isinstance(i, dict) and i.get("level") == "safe"
                    and i.get("id") in _AUTOFIX_ACTIONS and i.get("id") in allow
                    and i.get("mount") in hot and float(i.get("free") or 0) >= _AUTOFIX_MIN
                    and now.timestamp() - float(st.get(i["id"]) or 0) >= _AUTOFIX_COOLDOWN
                ]
                if not cands:
                    continue
                it = max(cands, key=lambda i: float(i.get("free") or 0))
                session.add(BackupCommand(server_id=s.id, action="disk_fix", mode="run",
                                          payload={"name": it["id"], "container": ""}, origin="auto"))
                st[it["id"]] = now.timestamp()
                s.disk_autofix_state = st
                # audit.record коммитит сессию - команда и отметка уходят вместе с записью журнала
                await audit.record(session, "авто", "backup_disk_fix", f"{it['id']}:run:auto",
                                   f"srv={s.id}")
                queued += 1
        await session.commit()
    return queued


# --- разбор раздела по прогнозу ---
# Helper разбирает место сам только от 75%. Прогноз же обещает заполнение через считанные дни
# и у раздела пониже: из "Что сломано" человек попадал на диск, где нечего освободить и не
# видно, что растет. Такой раздел панель просит helper разобрать (helper держит разбор сутки),
# и к клику по пункту разбор уже приехал с отчетом.
_ANALYZE_AGENT = (2, 24)     # агент передает disk_fix analyze с разделом
_ANALYZE_HELPER = (0, 6)     # diskusage-setup с разбором по запросу
_ANALYZE_EVERY = 12 * 3600   # просим заново раньше, чем helper отпустит раздел


def disk_analyze_ok(rep: dict) -> bool:
    """Умеет ли нода разобрать раздел по запросу панели (кнопка "Разобрать" и прогноз)."""
    hv = ((rep or {}).get("setup_versions") or {}).get("diskusage-setup")
    return (_ver_tuple((rep or {}).get("agent_version")) >= _ANALYZE_AGENT
            and _ver_tuple(hv) >= _ANALYZE_HELPER)


async def request_job_logs(session_factory: async_sessionmaker[AsyncSession], now: datetime) -> int:
    """Логи упавших Job для алерта (app/job_logs.py): на новый упавший Job - команда logs его
    поду, на готовые команды - забрать ответ. Возвращает, сколько команд поставлено."""
    now_ts = now.timestamp()
    queued = 0
    async with session_factory() as session:
        for s in list(await session.scalars(select(Server).where(Server.enabled.is_(True)))):
            with report_data.apart(s, "логи упавших Job"):
                rep = s.last_report or {}
                if not (rep.get("kube") or {}).get("access") or _ver_tuple(rep.get("agent_version")) < (2, 26):
                    continue
                seen = (s.alert_state or {}).get("kube_jobs_seen")
                if seen is None or "kube_job" in (s.alert_mutes or []):
                    continue
                snoozed = _parse_iso((s.alert_snoozes or {}).get("kube_job") or "")
                # удержанный снуз новый упавший Job снимет: лог просим сразу, к концу выдержки пода может не быть
                if snoozed is not None and snoozed > now and "kube_job" not in ((s.alert_state or {}).get(mute_watch.OVER) or {}):
                    continue
                # уже спрошенные пропускаем: Job на выдержке висит непросмотренным 15 минут, и первые
                # места заняли бы одни и те же, а лог следующих пришел бы, когда пода уже нет
                fresh = [j for j in kube_failed_jobs(rep) if job_logs.job_key(j) not in set(seen)
                         and not job_logs.requested(s.id, j)]
                for j in fresh[:job_logs._JOBS]:
                    pod = job_logs.ask(s.id, rep, j, now_ts)
                    if pod is None:
                        continue
                    c = KubeCommand(server_id=s.id, ns=pod[0], kind="pod", name=pod[1], action="logs",
                                    tail=job_logs._TAIL)
                    session.add(c)
                    await session.flush()
                    job_logs.asked(s.id, j, c.id)
                    queued += 1
        want = job_logs.waiting_cmds()
        if want:
            rows = await session.execute(select(KubeCommand.id, KubeCommand.status, KubeCommand.result).where(
                KubeCommand.id.in_(want), KubeCommand.status.in_(("done", "error"))))
            for cid, status, result in rows.all():
                job_logs.answered(cid, status == "done", result or "")
        await session.commit()
    job_logs.prune(now_ts)
    return queued


async def request_disk_analysis(session_factory: async_sessionmaker[AsyncSession], now: datetime) -> int:
    """Ставит в очередь разбор раздела, который по прогнозу заполнится в пределах предупреждения,
    а разбора у него нет. По одной команде disk_fix на сервер за раз, раздел - не чаще раза в
    _ANALYZE_EVERY. Возвращает, сколько команд поставлено."""
    queued = 0
    async with session_factory() as session:
        for s in list(await session.scalars(select(Server).where(Server.enabled.is_(True)))):
            with report_data.apart(s, "разбор дисков по прогнозу"):
                rep = s.last_report or {}
                if not disk_analyze_ok(rep) or not seen_online(s, now):
                    continue
                done = {f.get("mount") for f in ((disk_usage_block(rep) or {}).get("fs") or [])
                        if isinstance(f, dict)}
                st = dict(s.disk_autofix_state or {})
                want = [i["mount"] for i in dfc.fresh_items(s.disk_forecast, now) or []
                        if i.get("mount") and i["mount"] not in done
                        and float(i["eta_h"]) <= _FORECAST_WARN_H
                        and now.timestamp() - float(st.get(f"analyze:{i['mount']}") or 0) >= _ANALYZE_EVERY]
                if not want:
                    continue
                busy = await session.scalar(
                    select(BackupCommand.id).where(
                        BackupCommand.server_id == s.id, BackupCommand.action == "disk_fix",
                        BackupCommand.status.in_(("pending", "running"))).limit(1))
                if busy:
                    continue
                m = want[0]
                session.add(BackupCommand(server_id=s.id, action="disk_fix", mode="run",
                                          payload={"name": "analyze", "container": "", "mount": m},
                                          origin="auto"))
                st[f"analyze:{m}"] = now.timestamp()
                s.disk_autofix_state = st
                await audit.record(session, "авто", "backup_disk_fix", f"analyze:run:{m}"[:120],
                                   f"srv={s.id}")
                queued += 1
        await session.commit()
    return queued


async def send_autofix_note(session_factory: async_sessionmaker[AsyncSession],
                            server_id: int, cmd_id: int) -> None:
    """Результат авто-очистки - в каналы алертов: что панель удалила сама и сколько
    освободилось (или почему не вышло). Без этого удаление от root прошло бы тихо."""
    settings = get_settings()
    async with session_factory() as session:
        s = await session.get(Server, server_id)
        c = await session.get(BackupCommand, cmd_id)
        if s is None or c is None or alert_mode.of(s) == alert_mode.CRITICAL:
            return  # "только аварии": запуск есть в журнале, а диск, который не спасли, придет сам
        cfg = await settings_store.get_alert_config(session, settings)
        if await settings_store.get_muted(session) or not alerts.alerts_enabled(cfg):
            return
        name, group, rep = s.name, s.group_name or "", s.last_report or {}
        action = str((c.payload or {}).get("name") or "")
        ok, result = bool(c.ok), c.result or ""
        done_at = _aware(c.done_at or c.created_at).astimezone(timezone.utc).isoformat()
    if action == "analyze":
        return  # разбор раздела по прогнозу ничего не удаляет
    label = _AUTOFIX_LABEL.get(action, action or "?")
    if ok:
        try:
            freed = float(json.loads(result).get("bytes") or 0)
        except (ValueError, AttributeError):
            freed = 0.0
        block = disk_usage_block(rep) or {}
        worst = max((f for f in block.get("fs") or [] if isinstance(f, dict)),
                    key=lambda f: float(f.get("pct") or 0), default=None)
        where = f" (диск {worst.get('mount')} был {worst.get('pct')}%)" if worst else ""
        detail, icon = f"автоочистка диска: {label}, освобождено {_fmt_size(freed)}{where}", "🧹"
        short = (f"Почистил диск, освобождено {tg_fmt.size(freed)}", [label])
    else:
        detail, icon = f"автоочистка диска не удалась ({label}): {result[:200]}", "⚠️"
        short = ("Не получилось почистить диск", [label])
    base = settings.panel_url.rstrip("/")
    url = f"{base}/?server={server_id}&sec=diskfill" if base else ""
    msg = _server_alert_text("disk", name, detail, url, icon=icon, group=group, short=short)
    msg.notice = {"stream": f"server:{server_id}:autofix", "phase": "event", "members": [],
                  "level": 0 if ok else 1, "observed_at": done_at, "occurrence": f"command:{cmd_id}"}
    await alerts.dispatch(cfg, True, [msg], int(cfg.get("flood_threshold", 6)),
                          parse_mode="HTML", session_factory=session_factory)


# История алертов: сотня строк в день на весь парк, а вопрос "как часто это было" задают и про
# квартал назад. Полгода, отдельно от хранения метрик.
_ALERT_HISTORY_KEEP = retention_mod.ALERTS_KEEP


async def _prune(
    session_factory: async_sessionmaker[AsyncSession], settings: Settings
) -> dict[str, int]:
    from sqlalchemy import Text, cast, null

    async with session_factory() as session:
        ret = await settings_store.get_retention(session, settings)
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(days=ret["sample_days"])
    srv_cutoff = now - timedelta(days=ret["server_days"])
    lines_keep = retention_mod.WEB_LINES_KEEP
    # docker/kube-команды (с логами) держим коротко — неделя, не тайм-серия
    cmd_floor = now - retention_mod.COMMANDS_KEEP
    W = WebErrorSample
    lines_cut = now - lines_keep
    lines_cond = [W.ts < lines_cut, W.lines.is_not(None), cast(W.lines, Text) != "null"]
    if (floor := retention_mod.lines_floor(session_factory)) is not None:
        lines_cond.append(W.ts > floor)
    # Таблицы с историей - пачками, каждая пачка своей транзакцией, с общим бюджетом времени
    # (retention_mod.prune_batches): после снижения срока или простоя одна транзакция на все
    # не укладывалась в command_timeout и откатывала всю чистку
    jobs = [
        ("check_samples", CheckSample, CheckSample.ts < cutoff, None),
        ("location_samples", LocationSample, LocationSample.ts < cutoff, None),
        ("check_ip_samples", CheckIpSample, CheckIpSample.ts < cutoff, None),
        ("server_metrics", ServerMetric, ServerMetric.ts < srv_cutoff, None),
        ("web_error_samples", W, W.ts < srv_cutoff, None),
        # Сами строки с 5xx - неделю: в них адреса клиентов и запросы целиком. Обнуляем
        # полосой с прошлой доделанной чистки (retention_mod.lines_floor), чтобы не читать каждый
        # раз весь месяц истории, и только там, где они еще есть: None из ORM лежит как JSON null,
        # и без этого условия вся полоса переписывалась каждый час заново
        ("web_error_lines", W, and_(*lines_cond), {"lines": null()}),
        ("oom_events", OomEvent, OomEvent.ts < srv_cutoff, None),
        ("link_samples", LinkSample, LinkSample.ts < srv_cutoff, None),
        # история алертов маленькая, а нужна надолго: "как часто это было за квартал"
        ("alert_events", AlertEvent, AlertEvent.ts < now - _ALERT_HISTORY_KEEP, None),
        ("audit_log", AuditLog, AuditLog.ts < now - retention_mod.AUDIT_KEEP, None),
        ("docker_commands", DockerCommand, DockerCommand.created_at < cmd_floor, None),
        ("kube_commands", KubeCommand, KubeCommand.created_at < cmd_floor, None),
        ("backup_commands", BackupCommand, BackupCommand.created_at < cmd_floor, None),
        # ручные проверки нужны ровно на время ожидания ответа — итог уже в журнале
        ("probe_requests", ProbeRequest, ProbeRequest.created_at < now - retention_mod.PROBES_KEEP, None),
        # левые запросы к панели: алерту нужны последние 10 минут, окну - сутки
        ("request_stats", RequestStat, RequestStat.minute < now - retention_mod.REQUESTS_KEEP, None),
        # баны сканеров: история в карточке сервера
        ("autoban_bans", AutobanBan, AutobanBan.since < now - retention_mod.AUTOBAN_KEEP, None),
        # закрытые инциденты старше ретеншена тоже чистим
        ("check_incidents", CheckIncident,
         and_(CheckIncident.ended_at.is_not(None), CheckIncident.ended_at < cutoff), None),
    ]
    done, left = await retention_mod.prune_batches(session_factory, jobs)
    if "web_error_lines" not in left:
        retention_mod.lines_cleared(session_factory, lines_cut)
    if left:
        log.info("чистка не уложилась в бюджет, остаток в следующий запуск: %s", ", ".join(left))
    # мелкие таблицы (свои правила, составной ключ) - одной короткой транзакцией
    async with session_factory() as session:
        await oom_mod.prune(session, now)
        await session.execute(delete(ServerTraffic).where(ServerTraffic.day < (now - traffic_mod.KEEP).date()))
        await session.execute(delete(ServerUsage).where(
            ServerUsage.hour < int((now - usage_mod.KEEP).timestamp() // 3600)))
        # журнал ошибок панели: месяц и не больше panel_errors.MAX_ROWS строк
        await panel_errors.prune(session, now)
        # разовые проверки доменов из мастера живут часы; неделя — с большим запасом
        await session.execute(
            delete(DomainProbe).where(DomainProbe.started_at < now - retention_mod.DOMAIN_PROBES_KEEP)
        )
        await session.commit()
    # очередь уведомлений - своими короткими пачками, после общего commit: удаление не держит
    # блокировки лент и доставок дольше одной пачки (drain и admit работают параллельно)
    from app import notification_store
    await notification_store.prune(session_factory, now - retention_mod.NOTIFY_KEEP,
                                   now - retention_mod.NOTIFY_STALE_KEEP)
    if notification_store.backlog(session_factory):
        # остаток очереди - тоже через PRUNE_CATCHUP_S, а не через час, как остаток таблиц выше
        retention_mod.note_backlog(session_factory)
    return done


async def _deliver_pending(session_factory, settings: Settings) -> None:
    from app import alert_delivery
    async with session_factory() as session:
        cfg = await settings_store.get_alert_config(session, settings)
        if await settings_store.get_muted(session) or not alerts.alerts_enabled(cfg):
            return
    await alert_delivery.drain(session_factory, cfg)


async def _maybe_auto_backup(
    session_factory: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    async with session_factory() as session:
        cfg = await settings_store.get_backup_config(session, settings)
        if cfg["interval_hours"] <= 0:
            return  # автобэкап выключен
        now = datetime.now(timezone.utc)
        last_raw = await settings_store.get_raw(session, settings_store.BACKUP_LAST_KEY)
        if last_raw:
            last = datetime.fromisoformat(last_raw)
            if (now - last).total_seconds() < cfg["interval_hours"] * 3600:
                return
        name = await backup.write_auto_backup(session, settings, cfg["keep"])
        await settings_store.set_raw(
            session, settings_store.BACKUP_LAST_KEY, now.isoformat()
        )
        log.info("автобэкап записан: %s", name)


# Сводка о непокрытом — раз в сутки. Не чаще: это не поломка, а работа, которую
# делают за один прогон плейбука; и не реже — иначе новая СУБД неделями стоит без
# инвентаря, а появление кластера замечают, когда с него уже что-то падает.
_UNCOVERED_PERIOD = 24 * 3600
# Сколько дыра должна продержаться, чтобы попасть в сводку. Мгновенный срез врёт:
# на перезапуске docker (обновление пакета, ребут демона) агент честно видит «докер
# есть, доступа нет», и сводка звала чинить read-only proxy, который на самом деле
# стоял и работал. Через минуту всё было на месте, а сообщение уже ушло — в панели
# при этом ничего, потому что она показывает СЕЙЧАС.
_UNCOVERED_SUSTAIN = 3600


_UNCOV_HELPERS = "ansible-playbook playbooks/kervax_helpers.yml -l '{}'"
# On-demand verification does not collect automatic monitoring data. Its installation
# advice stays in the panel, but adding this helper must not notify the entire fleet.
_UNCOV_OPTIONAL = frozenset({"helper:recheck-setup"})
_UNCOV_TYPES = 3
_UNCOV_NAME_LEN = 48
_UNCOV_WHAT_LEN = 140


def _uncov_what(keys: list[str]) -> str:
    """Чего не хватает на сервере, коротко: "Kubernetes без доступа, нет kubeexpiry-setup"."""
    out = []
    for k in keys:
        if k == "kube":
            out.append("Kubernetes без доступа")
        elif k == "docker":
            out.append("Docker без доступа")
        elif k.startswith("helper:"):
            out.append(f"нет {k.removeprefix('helper:')}")
    return ", ".join(out)


def _uncov_url(base: str, srv: Server, keys: list[str]) -> str:
    """Куда ведет имя сервера: туда, где дыра видна и расписано, как ее закрыть. Кубер и Докер
    без доступа - их раздел с блоком "Нет доступа" и командой; helper - карточка сервера, сверху
    "Нужно действие на сервере" с командой установки."""
    if not base or srv.id is None:
        return ""
    if "kube" in keys:
        return f"{base}/?kube={srv.id}"
    if "docker" in keys:
        return f"{base}/?docker={srv.id}"
    return f"{base}/?server={srv.id}"


def _uncov_fix(rows: list[tuple[Server, list[str]]]) -> list[tuple[str, str]]:
    """Что сделать: (подпись, команда). Команда пустая - шаги в панели по ссылке.

    Kubernetes - kube-setup помечен "только вручную", плейбук ставит его лишь по
    kervax_install, и тем же прогоном доставит остальные helper'ы ноды. Остальные helper'ы -
    обычный прогон плейбука по этим нодам. Доступ к Docker плейбук не дает (включить прокси -
    решение человека), поэтому эти ноды в команду не идут."""
    kube = [s.name or "" for s, ks in rows if "kube" in ks]
    helpers = [s.name or "" for s, ks in rows
               if "kube" not in ks and any(k.startswith("helper:") for k in ks)]
    out: list[tuple[str, str]] = []
    if kube:
        out.append(("Доступ в Kubernetes",
                    _UNCOV_HELPERS.format(",".join(kube)) + " -e kervax_install=kube-setup"))
    if helpers:
        out.append(("Helper'ы", _UNCOV_HELPERS.format(",".join(helpers))))
    if any("docker" in ks for _, ks in rows):
        out.append(("Docker", "включите read-only proxy, команда в разделе Докер по ссылке"))
    return out


def _uncov_short(rows: list[tuple[Server, list[str]]], base: str) -> str:
    """Three bounded lines: count, missing coverage, up to three linked names.

    Complete host lists and installation commands belong in the panel/history.
    The heading opens all servers, including those omitted from the short list.
    """
    base = base.rstrip("/")
    heading = tg_fmt.link("Покрытие", f"{base}/?section=servers" if base else "")
    keys = list(dict.fromkeys(k for _, ks in rows for k in ks))
    what = tg_fmt.field(tg_fmt.clean(tg_fmt.cap(_uncov_what(keys[:_UNCOV_TYPES]))), _UNCOV_WHAT_LEN)
    if len(keys) > _UNCOV_TYPES:
        what += f" и еще {len(keys) - _UNCOV_TYPES}"
    links = [tg_fmt.link(tg_fmt.field(srv.name or "", _UNCOV_NAME_LEN), _uncov_url(base, srv, ks))
             for srv, ks in rows[:tg_fmt.NAMES_MAX]]
    names = ", ".join(links)
    if len(rows) > len(links):
        names += f" и еще {len(rows) - len(links)}"
    return "\n".join([f"🧩 <b>{heading}</b>: {len(rows)} {alerts._servers_word(len(rows))}",
                       html.escape(what, quote=False), names])


def _uncov_since(state: dict, keys: set[str], now: datetime) -> dict:
    """Отметки «когда эту дыру увидели впервые»: старые сохраняем, ушедшие забываем."""
    old = state.get("uncov") or {}
    return {k: (old.get(k) or now.isoformat()) for k in keys}


async def _track_uncovered(session_factory, now: datetime) -> None:
    """Каждый тик: помнить, с какого момента у ноды не хватает покрытия.

    Пишем в alert_state только когда набор дыр изменился — появилась новая или
    закрылась старая. На спокойном парке это ноль записей в БД.
    """
    cur = current_setup_versions()

    def coverage(row: Server) -> dict:
        keys = set(helper_watch.stale(row, cur))  # отставшее не догоняет, пока сервер не на связи
        if seen_online(row, now):
            keys |= {key for key, _ in gaps(row.last_report or {}, cur, row.alert_mutes, row.relay_enabled,
                                           row.gre_enabled, row.backup_mirror_role)}
        return _uncov_since(row.alert_state or {}, keys, now)

    async with session_factory() as session:
        changed = False
        for srv in await session.scalars(select(Server).where(Server.enabled.is_(True)).order_by(Server.id)):
            with report_data.apart(srv, "учёт непокрытого"):
                if coverage(srv) == ((srv.alert_state or {}).get("uncov") or {}):
                    continue
                row = await session.get(Server, srv.id, populate_existing=True, with_for_update=True)
                if row is None or not row.enabled:
                    continue
                state = dict(row.alert_state or {})
                fresh = coverage(row)
                if fresh == (state.get("uncov") or {}):
                    continue
                if fresh:
                    state["uncov"] = fresh
                else:
                    state.pop("uncov", None)
                row.alert_state = state
                changed = True
        if changed:
            await session.commit()


async def _daily_uncovered(session_factory, settings: Settings) -> None:
    """Одно сообщение в сутки: где появилось новое, а покрытия под это нет.

    Панель узнаёт об этом сама (агент пересобирает состав ноды каждый отчёт), но
    до сих пор говорила об этом только пунктом в «Требует действий». Пока туда не
    заглядывают, свежий Postgres стоит без инвентаря баз, а докер без доступа —
    без контейнеров: мониторинг вроде есть, а половины его нет.

    Команды и полный список оставляем в истории и панели. Устаревшие версии
    helper'ов и отсутствие on-demand перепроверки не означают потерю мониторинга.
    """
    now = datetime.now(timezone.utc)
    async with session_factory() as session:
        cfg = await settings_store.get_alert_config(session, settings)
        muted = await settings_store.get_muted(session)
        rule = (await settings_store.get_server_alert_rules(session)).get("uncovered") or {}
        if muted or not rule.get("enabled") or not alerts.alerts_enabled(cfg):
            return
        last = await settings_store.get_uncovered_sent(session)
        if last and now.timestamp() - last < _UNCOVERED_PERIOD:
            return
        servers = list(await session.scalars(select(Server).where(Server.enabled.is_(True))))
        threshold = int(cfg.get("flood_threshold", 6))

    cur = current_setup_versions()
    lines: list[str] = []
    hosts: list[str] = []
    rows: list[tuple[Server, list[str]]] = []  # сервер и чего на нем не хватает (для чата)
    for srv in sorted(servers, key=lambda x: x.name or ""):
        with report_data.apart(srv, "сводка непокрытого"):
            # Оффлайновую ноду не зовём чинить: её отчёт устарел, и первым делом её
            # надо поднять — об этом уже есть свой алерт.
            if not seen_online(srv, now) or not _rule_scope_ok(rule, srv):
                continue
            if srv.snooze_until is not None and _aware(srv.snooze_until) > now:
                continue
            if "uncovered" in set(srv.alert_mutes or []) or alert_mode.quiet_now(srv, "uncovered", 1):
                continue
            # Только то, что держится: см. _UNCOVERED_SUSTAIN. Свежую дыру пропускаем —
            # она попадёт в следующую сводку, если и правда никуда не денется.
            since = (srv.alert_state or {}).get("uncov") or {}
            g = [
                (k, txt)
                for k, txt in gaps(srv.last_report or {}, cur, srv.alert_mutes, srv.relay_enabled, srv.gre_enabled,
                                   srv.backup_mirror_role)
                if k not in _UNCOV_OPTIONAL and k in since
                and (now - (_parse_iso(since[k]) or now)).total_seconds() >= _UNCOVERED_SUSTAIN
            ]
            if not g:
                continue
            lines.append("• {}: {}".format(
                html.escape(srv.name or "", quote=False),
                "; ".join(html.escape(txt, quote=False) for _, txt in g),
            ))
            hosts.append(srv.name or "")
            rows.append((srv, [k for k, _ in g]))

    if not lines:
        return
    cmd = _UNCOV_HELPERS.format(",".join(hosts))
    default = settings_store.SERVER_ALERT_KINDS["uncovered"][1]
    tpl = rule.get("text") or default
    if tpl == default:
        # The detailed version is retained in history; never append its commands to chat.
        full = "🧩 новое без покрытия мониторингом:\n{}\n{}".format(
            "\n".join(lines), "\n".join(f"↳ {what}: {html.escape(how, quote=False)}" for what, how in _uncov_fix(rows)))
    else:
        # свой шаблон: {cmd} как раньше - плейбук по всем серверам сводки
        try:
            body = tpl.format(list="\n".join(lines), cmd=html.escape(cmd, quote=False), n=len(hosts))
        except (KeyError, IndexError, ValueError):
            body = default.format(list="\n".join(lines), cmd=html.escape(cmd, quote=False), n=len(hosts))
        full = f"🧩 {body}"
    short = _uncov_short(rows, settings.panel_url)
    # A custom template must not reintroduce full commands/host lists into notifications.
    text = alerts.Msg(short, "servers", "", kind="uncovered", full=full,
                      line=" - ".join(short.split("\n")[:2]))
    day = now.astimezone(tg_buttons.zone(cfg.get("tz") or "Europe/Moscow")).date().isoformat()
    text.notice = {"stream": "panel:uncovered", "phase": "event", "level": 1,
                   "members": sorted(f"server:{srv.id}:{key}" for srv, keys in rows for key in keys),
                   "observed_at": now.isoformat(), "occurrence": day}
    accepted: set[int] = set()

    async def admitted(session):
        await session.merge(AppSetting(key=settings_store.UNCOVERED_KEY, value=str(int(now.timestamp()))))

    if await alerts.dispatch(cfg, True, [text], threshold, parse_mode="HTML",
                             session_factory=session_factory, accepted=accepted, on_accept=admitted, now=now):
        async with session_factory() as session:
            await settings_store.set_uncovered_sent(session, now.timestamp())
            await session.commit()


async def _next_tick_in(session_factory: async_sessionmaker[AsyncSession], settings: Settings) -> float:
    """Сколько спать до следующего тика: до ближайшего монитора, которому пора, но не меньше
    полутика и не больше тика. С фиксированным sleep(tick) после работы монитор становился "пора"
    чуть после тика и ждал следующего: при интервале 60 с проверка шла раз в 66-70 с."""
    tick = float(settings.scheduler_tick)
    try:
        now = datetime.now(timezone.utc)
        async with session_factory() as session:
            rows = (await session.execute(select(Check.interval_seconds, Check.last_checked_at)
                                          .where(Check.enabled.is_(True)))).all()
    except Exception:  # noqa: BLE001 - не прочиталось: спим как раньше
        log.warning("не посчитал, когда следующий монитор", exc_info=True)
        return tick
    left = [max(iv or 0, 5) - (now - _aware(lc)).total_seconds() for iv, lc in rows if lc is not None]
    nearest = min(left, default=tick)
    return min(max(nearest, tick / 2), tick)


# Бюджет остановки от сигнала до отмены планировщика (main._STOP_GRACE, в compose.yml
# stop_grace_period 60 с) и запас из него на выход и закрытие базы: ожидание POST в него не лезет
STOP_BUDGET = 45.0
_CLOSE_RESERVE = 3.0
# Остановка: сколько самое большее ждать идущую отправку уведомления - весь бюджет остановки без
# запаса, 42 с. Обычно это секунды, но один POST по TG_TIMEOUT - до ~24 с (соединение 4, запись 10,
# ответ 10), а пачка может сделать несколько: правка сообщения группы, повтор обычным текстом после
# 400 на разметку, вебхук - около 42 с и больше. Не уложилась в бюджет: исход не дождемся, его
# уточнит просрочка аренды (LeaseExpired, uncertain). Сверх бюджета ждать нельзя: main отменяет
# планировщик через _STOP_GRACE после сигнала и ждет отмену только _CANCEL_WAIT
_SETTLE_DELIVERY = STOP_BUDGET - _CLOSE_RESERVE
# Остановка: сколько ждать отмену фоновых задач стадий (bg_tasks) - как отмену бота и пульса
_BG_CANCEL_WAIT = 2.0


def _settle_timeout(elapsed: float | None, budget: float = STOP_BUDGET) -> float:
    """Сколько ждать идущий POST при выходе: остаток бюджета остановки минус запас на закрытие базы,
    не больше _SETTLE_DELIVERY. elapsed - секунд с сигнала, None - сигнала не было."""
    left = budget - max(0.0, elapsed or 0.0) - _CLOSE_RESERVE
    return max(0.0, min(_SETTLE_DELIVERY, left))


async def collector_loop(
    session_factory: async_sessionmaker[AsyncSession], settings: Settings,
    stop: asyncio.Event | None = None,
) -> None:
    if settings.scheduler_tick <= 0:
        log.info("планировщик мониторов выключен (scheduler_tick=0)")
        return
    # Один планировщик на базу (app/instance_lock.py): второй экземпляр ждет здесь, ничего не запуская -
    # ни стадий, ни бота, ни пульса, - а не шлет те же алерты и сводки вторым. Потерял блокировку (рестарт
    # базы, сессию закрыли) - ее мог взять другой: работа останавливается целиком, с ботом, пульсом и
    # фоновыми задачами, и экземпляр снова ждет ее здесь
    guard = instance_lock.InstanceLock(session_factory)
    try:
        while await guard.acquire(stop):
            if not await _collector_loop(session_factory, settings, stop, guard):
                return
    finally:
        await guard.release()


async def _collector_loop(
    session_factory: async_sessionmaker[AsyncSession], settings: Settings,
    stop: asyncio.Event | None, guard: "instance_lock.InstanceLock",
) -> bool:
    """Работа под блокировкой экземпляра. True - блокировку потеряли (ждать ее снова), иначе остановка."""
    # «Пульс» для хостового watchdog — ОТДЕЛЬНОЙ задачей на фиксированной каденции
    # (60с), а НЕ в конце тика. Иначе длинный тик (много мониторов, медленные/
    # падающие проверки) или рестарт контейнера ложно «морили» пульс, и сторож
    # кричал «панель зависла», хотя она просто занята. Реальные отказы (процесс
    # мёртв, цикл событий завис, БД недоступна) по-прежнему валят запись пульса.
    # остановка видна доставке уведомлений и здесь, и в боте (задачи ниже копируют контекст):
    # новых POST после сигнала нет, идущий доводится (alert_delivery.STOP)
    from app import alert_delivery
    delivery_stop = alert_delivery.STOP.set(stop)
    # когда пришел сигнал: от него считается остаток бюджета на ожидание POST (_settle_timeout)
    loop = asyncio.get_running_loop()
    signaled: list[float] = []
    stop_seen = asyncio.ensure_future(stop.wait()) if stop is not None else None
    if stop_seen is not None:
        stop_seen.add_done_callback(lambda done: done.cancelled() or signaled.append(loop.time()))
    hb_task = asyncio.create_task(heartbeat.heartbeat_loop(session_factory, settings))
    # кнопки под алертами и команды боту: своя задача, long polling держит запрос до 25 с
    tg_task = asyncio.create_task(tg_bot.poll_loop(session_factory, settings))
    pause_task = asyncio.create_task(pause_watch())
    last_prune: datetime | None = None
    last_helpers: datetime | None = None
    # Стадии изолированы друг от друга. Была одна try на весь тик, и NameError в
    # серверных алертах уносил с собой прунинг и автобэкап панели — при этом наружу
    # шла одна строка в лог, а мониторинг молча стоял (нашли только вручную).
    # Падения стадий (log.exception) пишутся еще и в журнал ошибок панели: docker-лог scheduler
    # пропадает с каждой выкладкой, и упавшую стадию раньше видно было только в нем. И в пульс:
    # стадия падает тиков подряд - сторож скажет об этом снаружи.
    err_handler = heartbeat.SchedulerErrors(session_factory)
    logging.getLogger("kervax").addHandler(err_handler)
    in_scheduler = heartbeat.IN_SCHEDULER.set(True)
    lost = False

    async def halted() -> bool:
        """Дальше не идем: остановка или потеря блокировки экземпляра. Блокировка проверяется перед каждой
        стадией: потерявший ее доделывает только идущую стадию, а не весь тик рядом с новым владельцем"""
        nonlocal lost
        if stop is not None and stop.is_set():
            return True
        if not lost and not await guard.held():
            lost = True
        return lost

    async def stage(name: str, coro) -> None:
        if await halted():
            # SIGTERM (выкладка): выходим после текущей стадии, а не всего тика - docker ждет
            # stop_grace_period, тик идет минуты. Стадии независимы, каждая пишет свое состояние
            # сама: пропущенная просто отработает после старта, как будто тик кончился здесь
            coro.close()
            return
        try:
            await coro
        except Exception:  # noqa: BLE001 — соседние стадии должны отработать
            log.exception("стадия планировщика «%s» упала", name)
            heartbeat.stage_done(name, False)
            return
        heartbeat.stage_done(name, True)

    try:
        while True:
            if await halted():
                return lost
            heartbeat.tick_started()
            # Привязка локальных мониторов к нодам — ДО проверок, а не после: иначе
            # свежая галочка «проверять локально» встречает первый же цикл без ноды,
            # и монитор минуту горит «проверять некому» с открытым инцидентом.
            await stage("привязка локальных проверок", rebind_local_probes(session_factory))
            try:
                if not await halted():  # остановка или потеря блокировки: как stage(), дальше не идем
                    n = await run_due_checks(session_factory, settings)
                    if n:
                        log.info("исполнено мониторов: %d", n)
                    m = await run_location_probes(session_factory, settings)
                    if m:
                        log.info("проверок через локации: %d", m)
                    heartbeat.stage_done("мониторы", True)
            except Exception:  # noqa: BLE001 — цикл не должен падать
                log.exception("ошибка планировщика мониторов")
                heartbeat.stage_done("мониторы", False)
            await stage("алерты локаций", evaluate_location_alerts(
                session_factory, settings, datetime.now(timezone.utc)))
            # прогноз - до алертов: они читают его из servers.disk_forecast
            await stage("прогноз дисков", dfc.update_disk_forecasts(
                session_factory, datetime.now(timezone.utc)))
            # лента изменений - до алертов: они берут из нее новые изменения доступа
            await stage("изменения на сервере", srv_changes.track(
                session_factory, datetime.now(timezone.utc)))
            # хронология - тоже до алертов: строка "перед этим" берет из нее последние события
            await stage("хронология серверов", timeline_mod.track(
                session_factory, datetime.now(timezone.utc)))
            # логи упавших Job - до алертов: алерт о Job ждет хвост лога его пода
            await stage("логи упавших Job", request_job_logs(
                session_factory, datetime.now(timezone.utc)))
            # файлы сайтов (helper webfiles-setup) - до алертов: признаки нужны и серверу, и сайтам
            await stage("файлы сайтов", webfiles_mod.track(session_factory, datetime.now(timezone.utc)))
            await stage(_SERVER_STAGE, evaluate_servers(
                session_factory, settings, datetime.now(timezone.utc)))
            await stage("окна обслуживания", maintenance_tick(
                session_factory, settings, datetime.now(timezone.utc)))
            await stage("авто-очистка дисков", autofix_disks(
                session_factory, datetime.now(timezone.utc)))
            await stage("разбор дисков по прогнозу", request_disk_analysis(
                session_factory, datetime.now(timezone.utc)))
            await stage("зависшие команды", _expire_commands(session_factory))
            # вход под чужой учеткой, чья вкладка закрыта или истек час: конец - в журнал действий
            await stage("входы под чужой учеткой", impersonate_mod.close_lapsed(session_factory))
            await stage("вторые копии бэкапов", bsrv_mirror.queue_pulls(
                session_factory, datetime.now(timezone.utc), seen_online))
            await stage("левые запросы к панели", request_watch.check(
                session_factory, settings, datetime.now(timezone.utc)))
            # автобан: белый список панели на ноды и сводка банов раз в сутки (или в час)
            await stage("белый список автобана", autoban_mod.sync_allow(session_factory, datetime.now(timezone.utc)))
            await stage("сводка автобана", autoban_mod.send_digest(session_factory, settings, datetime.now(timezone.utc)))
            # внешняя проверка портов идет фоном: закрытый файрволом порт отвечает только таймаутом
            await stage("что открыто в интернет", open_ports.start_scan(
                session_factory, datetime.now(timezone.utc)))
            # достукивается ли панель до серверов на связи: эталон для строки в "недоступен"
            await stage("эталон связи с серверами", liveness.start_baseline(
                session_factory, datetime.now(timezone.utc)))
            # история износа SSD для прогноза до 90% (раз в час)
            await stage("износ дисков", disk_wear.refresh(
                session_factory, datetime.now(timezone.utc), disk_health_block))
            # признаки взлома сайтов: разбор главной фоном раз в час, алерты - по готовому
            await stage("признаки взлома", tamper_mod.start_scan(
                session_factory, datetime.now(timezone.utc)))
            await stage("алерты признаков взлома", tamper_alerts(
                session_factory, settings, datetime.now(timezone.utc)))
            # версии без поддержки: пакеты сторонних репозиториев из списков пакетов (раз в час)
            await stage("версии ПО", software_mod.refresh(session_factory, datetime.now(timezone.utc)))
            # выпуски GitLab (теги Docker Hub и обязательные остановки) раз в 6 часов, одной выборкой на парк
            await stage("выпуски GitLab", gitlab_mod.refresh(session_factory, datetime.now(timezone.utc)))
            # базы уязвимостей раз в сутки, загрузка и разбор фоном
            await stage("базы уязвимостей", vulns_mod.start_refresh(
                session_factory, datetime.now(timezone.utc)))
            # Прунинг двигает границу ретеншена медленно — незачем каждый тик гонять
            # DELETE по 3 большим таблицам. Раз в prune_interval_seconds (по умолч. час).
            # Не уложилась в бюджет - остаток через retention_mod.PRUNE_CATCHUP_S, а не через час.
            now = datetime.now(timezone.utc)
            if retention_mod.prune_due(session_factory, last_prune, now, settings.prune_interval_seconds):
                await stage("прунинг", _prune(session_factory, settings))
                last_prune = now
            await stage("учёт непокрытого", _track_uncovered(
                session_factory, datetime.now(timezone.utc)))
            await stage("сводка непокрытого", _daily_uncovered(session_factory, settings))
            now = datetime.now(timezone.utc)
            if last_helpers is None or now - last_helpers >= helper_watch.EVERY:
                last_helpers = now
                await stage("сводка отставших скриптов", helper_watch.digest(session_factory, settings, now))
            await stage("автобэкап", _maybe_auto_backup(session_factory, settings))
            # имя - alert_delivery.DELIVERY_STAGE: туда же пишется деградация доставки
            await stage("доставка уведомлений", _deliver_pending(session_factory, settings))
            if stop is not None and stop.is_set():
                # SIGTERM (выкладка): идущая стадия доделана и записала состояние, выходим. Убитый между
                # отправкой алерта и записью состояния процесс слал после старта тот же алерт
                log.info("планировщик остановлен по сигналу после тика")
                return False
            if lost:
                return True  # бот, пульс и фоновые задачи останавливаются в finally, ждем блокировку снова
            pause = await _next_tick_in(session_factory, settings)
            if stop is None:
                await asyncio.sleep(pause)
            else:
                try:
                    await asyncio.wait_for(stop.wait(), pause)
                except asyncio.TimeoutError:
                    pass
                if stop.is_set():
                    log.info("планировщик остановлен по сигналу")
                    return False
    finally:
        hb_task.cancel()
        tg_task.cancel()
        pause_task.cancel()
        logging.getLogger("kervax").removeHandler(err_handler)
        heartbeat.IN_SCHEDULER.reset(in_scheduler)
        # STOP снимаем и при повторной отмене посреди ожиданий ниже
        try:
            # дождаться отмены: иначе бот и пульс доживают до закрытия базы и цикла событий. Фоновые
            # задачи стадий (порты, эталон связи, признаки взлома, выпуски GitLab, базы уязвимостей)
            # тоже: после выхода вызывающий закрывает пул (engine.dispose)
            await asyncio.gather(asyncio.wait({hb_task, tg_task, pause_task}, timeout=2),
                                 bg_tasks.shutdown(_BG_CANCEL_WAIT))
            # отмена бота не обрывает его POST в Telegram: исход дописывается, ждем его до закрытия базы,
            # но не дольше остатка бюджета остановки
            if stop_seen is not None:
                stop_seen.cancel()
            wait = _settle_timeout(loop.time() - signaled[0] if signaled else None)
            if not await alert_delivery.settle(wait):
                log.warning("доставка уведомлений: отправка не завершилась за %.0f с, исход уточнит просрочка аренды",
                            wait)
        finally:
            alert_delivery.STOP.reset(delivery_stop)
