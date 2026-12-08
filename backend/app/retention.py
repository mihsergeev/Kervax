"""Что хранит панель и сколько это занимает: окно "Хранение данных".

Две группы со сроком из настроек (метрики серверов и история проверок) и данные со своими
постоянными сроками. Размер таблиц в Postgres точный (pg_total_relation_size, с индексами и
TOAST). SQLite без dbstat знает только размер всей базы: таблицам он раскладывается по числу
строк с весом примерного размера строки, это оценка (estimated).

Постоянные сроки живут здесь, чистка (collector._prune) берет их отсюда: окно показывает ровно
то, что удаляется."""
from __future__ import annotations

import time
import weakref
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app import settings_store
from app import timeline as timeline_mod
from app import traffic as traffic_mod
from app import panel_errors as panel_errors_mod
from app import usage as usage_mod
from app.config import Settings
from app.models import CheckSample, ServerMetric

ALERTS_KEEP = timedelta(days=180)        # история алертов маленькая, а нужна надолго
COMMANDS_KEEP = timedelta(days=7)        # команды Docker, Kubernetes, бэкапа (с логами)
WEB_LINES_KEEP = timedelta(days=7)       # строки 5xx: в них адреса клиентов и запросы целиком
DOMAIN_PROBES_KEEP = timedelta(days=7)   # проверки домена из мастера живут часы
PROBES_KEEP = timedelta(days=1)          # ручные проверки нужны на время ожидания ответа
REQUESTS_KEEP = timedelta(days=2)        # левые запросы к панели: алерту нужны 10 минут, окну - сутки
AUTOBAN_KEEP = timedelta(days=90)        # баны сканеров: повтор helper считает за 30 дней, история - квартал
AUDIT_KEEP = timedelta(days=365)         # журнал действий: "кто это включил" спрашивают и через полгода
# очередь уведомлений: закрытые доставки и их события. Дольше кнопок (tg_bot, 30 дней): к удалению
# события его кнопки уже нет, и _resolve_buttons не примет ее за старую, без связи с эпизодом.
# История алертов отдельно (ALERTS_KEEP). Недоставленное и открытые эпизоды не удаляются,
# требующее решения (attention без просмотра, rejected без копии в основной чат) - через год
# (notification_store.prune)
NOTIFY_KEEP = timedelta(days=90)
NOTIFY_STALE_KEEP = timedelta(days=365)

# группы со сроком из настроек: ключ срока и таблицы, первая - главная (самая старая запись)
GROUPS = {
    "srv": ("server_days", ServerMetric, ["server_metrics", "link_samples", "web_error_samples", "oom_events"]),
    "chk": ("sample_days", CheckSample, ["check_samples", "location_samples", "check_ip_samples", "check_incidents"]),
}
# постоянные сроки: ключ, срок, таблицы (строки 5xx - колонка в web_error_samples, своего размера нет)
FIXED = [
    ("alerts", ALERTS_KEEP, ["alert_events"]),
    ("timeline", timeline_mod.KEEP, ["server_events"]),
    ("traffic", traffic_mod.KEEP, ["server_traffic"]),
    ("usage", usage_mod.KEEP, ["server_usage"]),
    ("commands", COMMANDS_KEEP, ["docker_commands", "kube_commands", "backup_commands"]),
    ("web_lines", WEB_LINES_KEEP, []),
    ("domain_probes", DOMAIN_PROBES_KEEP, ["domain_probes"]),
    ("probes", PROBES_KEEP, ["probe_requests"]),
    ("panel_requests", REQUESTS_KEEP, ["request_stats"]),
    ("autoban", AUTOBAN_KEEP, ["autoban_bans"]),
    ("panel_errors", panel_errors_mod.KEEP, ["panel_errors"]),
    ("notifications", NOTIFY_KEEP, ["notification_deliveries", "notification_events", "notification_streams"]),
]
# Чистка (collector._prune): строк в одной транзакции и секунд на запуск, остаток - в следующий
PRUNE_BATCH = 20_000
PRUNE_BUDGET_S = 60.0
# Не уложилась в бюджет - следующий запуск через столько секунд, а не через prune_interval_seconds:
# остаток в час по минуте разбирал бы снижение срока хранения (десятки миллионов строк) сутками
PRUNE_CATCHUP_S = 300.0
_clock = time.monotonic
# остался ли остаток после последней чистки, по фабрике сессий (prune_batches -> prune_due)
_backlog: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()


# Строки 5xx обнуляются полосой (collector._prune): докуда дошла последняя доделанная чистка, по
# фабрике сессий. Полоса - от этой границы с запасом в сутки; до первой доделанной (старт процесса)
# - от начала. Фиксированная полоса в два дня оставляла строки с адресами клиентов на весь срок
# хранения метрик, стоило чистке не пройти два дня (панель стояла, стадия падала)
_lines_done: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()


def lines_floor(factory) -> datetime | None:
    done = _lines_done.get(factory)
    return None if done is None else done - timedelta(days=1)


def lines_cleared(factory, until: datetime) -> None:
    _lines_done[factory] = until


def note_backlog(factory) -> None:
    """Остаток оставила чистка помимо prune_batches (очередь уведомлений, свой бюджет): следующая чистка
    тоже через PRUNE_CATCHUP_S."""
    _backlog[factory] = True


def prune_due(factory, last: datetime | None, now: datetime, interval: float) -> bool:
    """Пора ли чистка: раз в interval, а с остатком от прошлого запуска - через PRUNE_CATCHUP_S."""
    if last is None:
        return True
    every = min(float(interval), PRUNE_CATCHUP_S) if _backlog.get(factory) else float(interval)
    return (now - last).total_seconds() >= every


async def prune_batches(factory, jobs, *, batch: int | None = None,
                        budget: float | None = None) -> tuple[dict[str, int], list[str]]:
    """Удалить (или обновить) строки пачками. jobs - [(имя, модель с id, условие, values)]:
    values=None - DELETE, иначе UPDATE ... SET values; условие должно перестать выполняться для
    обработанной строки. Пачка - id в подзапросе с LIMIT и своя транзакция: одна транзакция на
    десятки миллионов строк (снизили срок хранения, панель стояла) не укладывалась в
    command_timeout, и откатывалась вся чистка, каждый час заново. По кругу по пачке на таблицу:
    одна большая таблица не забирает весь бюджет. После budget секунд новая пачка не начинается,
    остаток доделает следующий запуск. Возвращает строк по именам и имена недоделанных."""
    batch = max(1, int(PRUNE_BATCH if batch is None else batch))
    deadline = _clock() + max(0.0, float(PRUNE_BUDGET_S if budget is None else budget))
    done = {name: 0 for name, *_rest in jobs}
    # следующая пачка - после последнего id предыдущей: строки, что не подошли под условие (у
    # UPDATE это и вся уже обработанная часть), иначе перечитывались бы каждой пачкой заново,
    # время пачки росло с размером таблицы. Условие по сроку постоянно, новые строки - с большим id
    after: dict[str, int] = {}
    todo = list(jobs)
    while todo:
        for job in list(todo):
            if _clock() >= deadline:
                _backlog[factory] = True
                return done, [name for name, *_rest in todo]
            name, model, cond, values = job
            ids = select(model.id).where(cond)
            if name in after:
                ids = ids.where(model.id > after[name])
            ids = ids.order_by(model.id).limit(batch)
            stmt = delete(model) if values is None else update(model).values(**values)
            async with factory() as session:
                got = (await session.execute(stmt.where(model.id.in_(ids)).returning(model.id)
                                             .execution_options(synchronize_session=False))).scalars().all()
                await session.commit()
            n = len(got)
            if got:
                after[name] = max(got)
            done[name] += n
            if n < batch:
                todo.remove(job)
    _backlog.pop(factory, None)
    return done, []


# примерный размер строки с индексами, байт (по продам) - только для оценки в SQLite
_ROW = {"server_metrics": 1400, "check_samples": 150, "location_samples": 150, "check_ip_samples": 220,
        "web_error_samples": 700, "link_samples": 190, "server_events": 160, "check_incidents": 400}
_ROW_DEFAULT = 300


def _known() -> list[str]:
    out = [t for _k, _m, ts in GROUPS.values() for t in ts]
    return out + [t for _k, _d, ts in FIXED for t in ts]


async def _sizes(session: AsyncSession) -> tuple[int | None, dict[str, int], dict[str, int], bool]:
    """Размер базы, байты и строки по таблицам, оценка ли это."""
    if session.bind.dialect.name == "postgresql":
        total = (await session.execute(text("select pg_database_size(current_database())"))).scalar()
        rows = (await session.execute(text(
            "select relname, pg_total_relation_size(relid), n_live_tup from pg_stat_user_tables"))).all()
        return (int(total) if total is not None else None, {r[0]: int(r[1]) for r in rows},
                {r[0]: int(r[2] or 0) for r in rows}, False)
    # SQLite: строки считаем сами, размер - dbstat, если собран, иначе оценка
    pages = (await session.execute(text("pragma page_count"))).scalar() or 0
    psize = (await session.execute(text("pragma page_size"))).scalar() or 0
    total = int(pages) * int(psize)
    counts: dict[str, int] = {}
    for t in _known():
        try:
            counts[t] = int((await session.execute(text(f'select count(*) from "{t}"'))).scalar() or 0)
        except Exception:  # noqa: BLE001 - таблицы нет (старая база)
            counts[t] = 0
    try:
        rows = (await session.execute(text(
            "select m.tbl_name, sum(d.pgsize) from dbstat d join sqlite_master m on m.name = d.name "
            "group by m.tbl_name"))).all()
        return total, {r[0]: int(r[1] or 0) for r in rows}, counts, False
    except Exception:  # noqa: BLE001 - SQLite собран без dbstat
        pass
    est = {t: n * _ROW.get(t, _ROW_DEFAULT) for t, n in counts.items()}
    s = sum(est.values())
    cap = total * 0.95
    if s > cap > 0:
        est = {t: int(v * cap / s) for t, v in est.items()}
    return total, est, counts, True


def _aware(t: datetime | None) -> datetime | None:
    if t is None:
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


async def overview(session: AsyncSession, settings: Settings, now: datetime) -> dict:
    ret = await settings_store.get_retention(session, settings)
    total, size, rows, estimated = await _sizes(session)
    listed = 0
    groups = []
    for gid, (key, model, tables) in GROUPS.items():
        days = int(ret[key])
        parts = [{"key": t, "bytes": size.get(t, 0), "rows": rows.get(t)} for t in tables]
        b = sum(p["bytes"] for p in parts)
        listed += b
        oldest = _aware((await session.execute(select(func.min(model.ts)))).scalar())
        # прирост в сутки: за сколько дней накоплено то, что лежит (не больше срока). Пустая группа
        # не растет: ее байты - пустые страницы таблиц и индексов (dbstat, Postgres), а не данные
        span = (now - oldest).total_seconds() / 86400 if oldest else 0
        covered = max(1.0, min(float(days), span))
        groups.append({"id": gid, "days": days, "oldest": oldest, "bytes": b, "span_days": round(min(days, span), 1),
                       "per_day": int(b / covered) if b and oldest else 0, "parts": parts})
    fixed = []
    for key, keep, tables in FIXED:
        b = sum(size.get(t, 0) for t in tables) if tables else None
        listed += b or 0
        fixed.append({"key": key, "days": keep.days, "bytes": b,
                      "rows": sum(rows.get(t, 0) for t in tables) if tables else None})
    return {
        "db_bytes": total,
        "estimated": estimated,
        "groups": groups,
        "fixed": fixed,
        "other_bytes": max(0, total - listed) if total is not None else None,
        "prune_every": int(settings.prune_interval_seconds),
    }
