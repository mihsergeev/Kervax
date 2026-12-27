from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

import asyncio
import ipaddress
import secrets
from types import SimpleNamespace

from fastapi import APIRouter, BackgroundTasks, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse
from sqlalchemy import case, delete as sa_delete, func, select, true, update as sa_update

from app import allowlist_hint, audit, domain_probe, expiry_snooze, known, maint, manual_probe, net_guard, notes, probe_scope, site_group, try_probe
from app import api_token, mute_limits
from app import parents as parents_mod
from app.checks import status_matches
from app import checks as checks_exec
from app.collector import (
    _aware,
    effective_locations,
    panel_just_started,
    record_outcome,
    seen_online,
    send_alerts_soon,
)
from app.config import get_settings
from app.deps import CurrentUser, SessionDep, group_allowed, scope_query, sees_secrets
from app.secret_masks import mask_target
from app.models import (
    AgentPathProbe,
    AgentProbe,
    Check,
    CheckIncident,
    CheckIpSample,
    CheckSample,
    Location,
    IgnoredDomain,
    LocationResult,
    LocationSample,
    ProbeRequest,
    Server,
    User,
)
from app.schemas import (
    KnownIn,
    NoteIn,
    LocalProbeSuggestionsOut,
    LocalProbeSuggestion,
    LocalProbeApplyIn,
    AdoptDomainsIn,
    AdoptItemOut,
    AdoptResult,
    BulkResult,
    CheckBulkUpdate,
    CheckCreate,
    CheckIdList,
    SnoozeIn,
    ExpirySnoozeIn,
    CheckImport,
    CheckHistoryOut,
    CheckIncidentOut,
    CheckOut,
    CheckReorder,
    CheckRunOut,
    CheckSampleOut,
    CheckTryIn,
    CheckTryOut,
    CheckUpdate,
    ChecksOverviewOut,
    DiscoveredDomain,
    DiscoveredOut,
    DomainProbeIn,
    DomainProbesOut,
    IgnoreDomainsIn,
    KnownHostsOut,
    LocationHealth,
    LocationResultOut,
    UptimeOut,
)

router = APIRouter(prefix="/checks", tags=["checks"])


def _check_out(check: Check, user) -> CheckOut:
    """Прячет секреты монитора от учётки, которая его всё равно не правит.

    auth_pass — пароль от закрытого раздела сайта, http_headers часто содержит
    «Authorization: Bearer …». Роль «только просмотр» заводят как раз для тех,
    кому доступ к таким вещам не выдавали. push_token - сам адрес push-монитора: кто его
    знает, тот может стучаться за упавший крон и гасить алерт. По API-токену секреты не отдаются
    никому, даже админу (deps.sees_secrets)."""
    out = CheckOut.model_validate(check)
    if not sees_secrets(user):
        _hide(out)
    return out


# Значение секрета, которое токену отдается вместо настоящего. В PATCH оно же значит "не менять":
# скрипт читает монитор, правит нужное и шлет обратно, не затирая пароль звездочками
KEPT = "***"
_KEPT_FIELDS = ("auth_user", "auth_pass", "http_headers")


def _hide(out) -> None:
    """Маска секретов в ответе. По API-токену заданные поля - KEPT (их можно вернуть в PATCH),
    учетке только для просмотра - пусто, как раньше."""
    by_token = api_token.using() is not None
    for f in _KEPT_FIELDS:
        setattr(out, f, KEPT if by_token and getattr(out, f) else "")
    out.push_token = ""
    out.target = mask_target(out.target)


def _keep_masked(check: Check, fields: dict) -> None:
    """KEPT в auth_user, auth_pass, http_headers и адрес в том виде, как его отдает маска
    (mask_target), значат "оставить сохраненное". Пустое значение по-прежнему очищает поле."""
    for f in _KEPT_FIELDS:
        if fields.get(f) == KEPT:
            del fields[f]
    t = fields.get("target")
    if t is not None and t != check.target and t == mask_target(check.target):
        del fields["target"]


# куда и откуда монитор ходит: сменилось что-то из этого - пароль и заголовки уйдут другому адресату
# (без проверки сертификата - любому, кто встанет на пути)
_PLACE_FIELDS = ("target", "probe_local", "parent_mode", "parent_server_id", "check_locations", "location_ids",
                 "ignore_tls")


def _probe_place(check: Check) -> tuple:
    return tuple(getattr(check, f) for f in _PLACE_FIELDS)


def _drop_secrets_if_moved(check: Check, before: tuple, fields: dict) -> None:
    """Правка по API-токену, после которой монитор пойдет на другой адрес или с другой точки
    (адрес, проверка изнутри, родительский сервер, локации): пароль и заголовки сбрасываются,
    если их не передали в том же запросе. Токен их не видит (sees_secrets), но иначе мог бы
    перенаправить монитор на свой адрес и получить их там."""
    if api_token.using() is None or _probe_place(check) == before:
        return
    if "auth_pass" not in fields:
        check.auth_pass = ""
    if "http_headers" not in fields:
        check.http_headers = ""


async def _get_or_404(
    check_id: int, session: SessionDep, user: User | None = None, *, lock: bool = False
) -> Check:
    # объект уже мог быть загружен в эту сессию: замок без populate_existing вернул бы его со старыми полями
    check = await session.get(Check, check_id, with_for_update=lock, populate_existing=lock)
    if check is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Монитор не найден")
    # Монитор вне групп учётки — отвечаем «не найден», а не «запрещено»: иначе
    # перебором id можно узнать, какие ещё мониторы есть в панели. Список уже
    # фильтровался (scope_query), а точечный доступ по id — нет: учётка с одной
    # группой читала и правила чужие мониторы, зная только номер.
    if user is not None and not group_allowed(user, check.group_name, "sites"):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Монитор не найден")
    return check


async def _execute_and_store(session: SessionDep, check: Check):
    """Исполняет монитор из панели сейчас и записывает результат той же дорожкой,
    что и планировщик: снимок, статус, инцидент. Возвращает (исход, момент, алерты)."""
    outcome = await checks_exec.run_check(check)
    probe_scope.explain_panel_fallback(check, outcome)
    now = datetime.now(timezone.utc)
    pending: list = []
    await record_outcome(session, check, outcome, now, pending, manual=True)
    await session.commit()
    await session.refresh(check)
    return outcome, now, pending


def _run_out(check: Check, user, **extra) -> CheckRunOut:
    """Ответ на ручную проверку. Секреты прячем на модели ответа, а не на объекте
    сессии: иначе «очистка» уехала бы в базу на ближайшем flush."""
    out = CheckRunOut.model_validate(check)
    if not sees_secrets(user):
        _hide(out)
    for key, value in extra.items():
        setattr(out, key, value)
    return out


@router.get("", response_model=list[CheckOut])
async def list_checks(user: CurrentUser, session: SessionDep) -> list[CheckOut]:
    # учётке с нарезанными группами показываем только её мониторы
    rows = list(
        await session.scalars(
            scope_query(user, select(Check), Check, "sites").order_by(Check.sort_order, Check.id)
        )
    )
    session.expunge_all()
    await _with_parents(session, user, rows)
    return [_check_out(c, user) for c in rows]


async def _parents_index(
    session, checks, *, wait: bool = False,
) -> tuple[parents_mod.Index, dict[int, str], set[int]]:
    """Серверы для подписи родителей: индекс (с адресами доменов мониторов, как у алертов),
    группы (чужую не называем) и кто молчит. Подписи на страницах резолвер не ждут
    (parents.resolve_for); wait=True - где от адресов зависит решение, как у вывода из работы."""
    servers = await parents_mod.load_servers(session)
    now = datetime.now(timezone.utc)
    silent = parents_mod.silent_ids(servers, now, seen_online, panel_just_started(now))
    idx = await parents_mod.resolve_for(parents_mod.Index(servers), checks, wait=wait)
    return idx, {x.id: x.group_name for x in servers}, silent


def _parents_out(c, idx, groups, silent, user) -> list[dict]:
    """[{id, name, why, silent}]: silent - родитель молчит, и алерты монитора ждут его."""
    return [
        {"id": pid, "name": idx.names.get(pid, ""), "why": why, "silent": pid in silent}
        for pid, why in parents_mod.parents_of(c, idx)
        if group_allowed(user, groups.get(pid, ""), "servers")
    ]


def _inside_out(li, groups: dict[int, str], user):
    """Ответ изнутри сервера (app/inside_probe.py) без имени сервера чужой группы."""
    if not isinstance(li, dict) or not li.get("server_id"):
        return li
    if group_allowed(user, groups.get(li.get("server_id"), ""), "servers"):
        return li
    return {k: v for k, v in li.items() if k not in ("server", "server_id")}


async def _with_parents(session, user, checks) -> None:
    """Фактические родители мониторов (app/parents.py) - подпись "зависит от" в карточке и
    списке. Вешается обычным атрибутом: объекты к этому моменту отвязаны от сессии или
    сохранены, в базу это не пишется. Сервер чужой группы не называем."""
    if not checks:
        return
    idx, groups, silent = await _parents_index(session, checks)
    for c in checks:
        c.parents = _parents_out(c, idx, groups, silent, user)
        if c not in session:  # отвязанный объект: правка в базу не уйдет
            c.last_inside = _inside_out(c.last_inside, groups, user)


async def _parent_check(check: Check, session, user) -> None:
    """Ручной родитель монитора: сервер должен существовать и быть виден учетке."""
    if (check.parent_mode or "auto") != "server":
        check.parent_server_id = None
        return
    if not check.parent_server_id:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Выберите сервер, от которого зависит монитор")
    sensitive = check.type == "http" and check.probe_local and probe_scope.requires_trusted_server(check)
    # Serialize changes to trusted assignments with token replacement. Take the server
    # lock before flushing a check, in the same order as the agent report.
    with session.no_autoflush:
        srv = await session.get(Server, check.parent_server_id, with_for_update=sensitive, populate_existing=sensitive)
    if srv is None or not group_allowed(user, srv.group_name, "servers"):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Такого сервера нет")
    if sensitive:
        _agent_scope_check(check, srv)


def _agent_scope_check(check: Check, srv: Server) -> None:
    if not probe_scope.site_group_allowed(srv.token_site_groups, check):
        raise HTTPException(status.HTTP_400_BAD_REQUEST,
                            "Токен агента не дает доступ к этой группе сайтов. Перевыпустите его с нужными правами")


async def _check_existing_agent_scope(check: Check, session) -> None:
    parent = probe_scope.trusted_server(check)
    if check.type == "http" and check.probe_local and parent and probe_scope.requires_trusted_server(check):
        with session.no_autoflush:
            srv = await session.get(Server, parent, with_for_update=True, populate_existing=True)
        if srv is not None:
            _agent_scope_check(check, srv)


async def _uptime_24h(session) -> dict[int, float]:
    """uptime % за последние 24ч по каждому монитору (доля снимков со статусом up)."""
    cutoff = datetime.now(timezone.utc) - timedelta(hours=24)
    rows = await session.execute(
        select(
            CheckSample.check_id,
            func.count().label("total"),
            func.sum(case((CheckSample.status == "up", 1), else_=0)).label("up"),
        )
        .where(CheckSample.ts >= cutoff)
        .group_by(CheckSample.check_id)
    )
    out: dict[int, float] = {}
    for cid, total, up in rows.all():
        if total:
            out[cid] = round((up or 0) / total * 100, 1)
    return out


async def _recent_beats(session, n: int = 30) -> dict[int, list[str]]:
    """Последние n снимков по каждому монитору (хронологически) — для мини-ленты
    статуса в списке.

    Оконная функция без ограничения по времени читала ВСЮ таблицу снимков: на
    5.6 млн строк и 378 мониторах страница «Сайты» открывалась 8 секунд, при
    этом нужны последние 30 снимков на монитор. Режем окно по времени — дальше
    работает индекс (check_id, ts). Ширину окна берём от самого редкого
    интервала проверок, с запасом, но не больше недели: у монитора с часовым
    интервалом 30 снимков это чуть больше суток."""
    slowest = await session.scalar(select(func.max(Check.interval_seconds))) or 60
    window = min(int(slowest) * (n + 5), 7 * 24 * 3600)
    since = datetime.now(timezone.utc) - timedelta(seconds=window)
    if session.bind.dialect.name == "postgresql":
        # Одна редкая проверка расширяет общее окно и для минутных мониторов.
        # Берем top-n по (check_id, ts), не сортируя все их снимки за это окно.
        latest = select(CheckSample.status, CheckSample.ts).where(
            CheckSample.check_id == Check.id, CheckSample.ts >= since,
        ).order_by(CheckSample.ts.desc()).limit(n).lateral()
        rows = await session.execute(
            select(Check.id, latest.c.status).select_from(Check).join(latest, true())
            .order_by(Check.id, latest.c.ts)
        )
        beats: dict[int, list[str]] = {}
        for cid, st in rows.all():
            beats.setdefault(cid, []).append(st)
        return beats
    rn = func.row_number().over(
        partition_by=CheckSample.check_id, order_by=CheckSample.ts.desc()
    ).label("rn")
    sub = select(
        CheckSample.check_id, CheckSample.status, CheckSample.ts, rn
    ).where(CheckSample.ts >= since).subquery()
    rows = await session.execute(
        select(sub.c.check_id, sub.c.status)
        .where(sub.c.rn <= n)
        .order_by(sub.c.check_id, sub.c.ts)  # ts ↑ → старое→новое (лента слева направо)
    )
    beats: dict[int, list[str]] = {}
    for cid, st in rows.all():
        beats.setdefault(cid, []).append(st)
    return beats


@router.get("/overview", response_model=ChecksOverviewOut)
async def overview(user: CurrentUser, session: SessionDep) -> ChecksOverviewOut:
    # как и список: учетке с нарезанными группами - только ее мониторы
    checks = list(
        await session.scalars(
            scope_query(user, select(Check), Check, "sites").order_by(Check.sort_order, Check.id)
        )
    )
    # статусные счётчики — только по ВКЛЮЧЁННЫМ (выключенный «down» — не проблема);
    # выключенные считаем отдельно, чтобы их можно было найти плиткой-фильтром
    counts = {"up": 0, "degraded": 0, "down": 0, "unknown": 0}
    disabled = 0
    partial = 0
    flaky = 0
    for c in checks:
        if not c.enabled:
            disabled += 1
            continue
        counts[c.last_status if c.last_status in counts else "unknown"] += 1
        if c.flaky_since is not None and c.last_status != "down":
            flaky += 1
        # loc_alerted непустой = набор локаций, из которых сайт не отвечает
        # (заполняет collector после дебаунса). Считаем отдельно: основная
        # проверка при этом обычно зелёная.
        # check_locations обязателен: у монитора с ВЫКЛЮЧЕННОЙ проверкой из локаций
        # loc_alerted мог остаться с тех пор, когда её включали, — и он висел бы
        # «частично» вечно, хотя из локаций его никто больше не проверяет.
        if c.check_locations and c.last_status != "down" and c.loc_alerted:
            partial += 1
    # имена локаций: чип в списке должен называть точку, а не считать её («из 1
    # локаций» не отвечает на вопрос, что сломалось)
    locs = {
        loc.id: loc.name
        for loc in await session.scalars(
            select(Location).where(Location.enabled.is_(True), Location.monitors.is_(True)))
    }
    loc_stat: dict[int, list[int]] = {lid: [0, 0] for lid in locs}  # id → [down, total]
    for c in checks:
        if not (c.enabled and c.check_locations):
            continue
        for lid in locs:
            loc_stat[lid][1] += 1
        for lid in c.loc_alerted or []:
            if lid in loc_stat:
                loc_stat[lid][0] += 1
    uptime = await _uptime_24h(session)
    beats = await _recent_beats(session)
    enabled_ids = [c.id for c in checks if c.enabled]
    open_inc = await session.scalar(
        select(func.count()).select_from(CheckIncident).where(
            CheckIncident.ended_at.is_(None),
            CheckIncident.check_id.in_(enabled_ids),
        )
    ) if enabled_ids else 0
    # имена серверов-проверяльщиков: в списке сайт помечается «локально · <сервер>»,
    # иначе зелёный статус выглядит как обычная внешняя доступность, а это не она
    pids = {c.probe_server_id for c in checks if c.probe_server_id}
    # сервер чужой группы не называем
    pnames = (
        {r[0]: r[1] for r in (await session.execute(
            select(Server.id, Server.name, Server.group_name).where(Server.id.in_(pids))
        )).all() if group_allowed(user, r[2], "servers")}
        if pids else {}
    )
    outs = []
    pidx, pgroups, psilent = await _parents_index(session, checks)
    for c in checks:
        co = _check_out(c, user)
        co.probe_server_name = pnames.get(c.probe_server_id or 0)
        co.last_inside = _inside_out(co.last_inside, pgroups, user)
        co.parents = _parents_out(c, pidx, pgroups, psilent, user)
        co.uptime_24h = uptime.get(c.id)
        co.beats = beats.get(c.id)
        co.loc_down = (
            [locs[lid] for lid in (c.loc_alerted or []) if lid in locs]
            if c.check_locations
            else []
        )
        outs.append(co)
    return ChecksOverviewOut(
        total=len(checks),
        up=counts["up"],
        degraded=counts["degraded"],
        down=counts["down"],
        unknown=counts["unknown"],
        disabled=disabled,
        partial=partial,
        flaky=flaky,
        loc_summary=[
            LocationHealth(id=lid, name=locs[lid], down=d, total=t)
            for lid, (d, t) in loc_stat.items()
            if d > 0
        ],
        open_incidents=open_inc or 0,
        checks=outs,
    )


@router.get("/incidents", response_model=list[CheckIncidentOut])
async def list_incidents(
    user: CurrentUser,
    session: SessionDep,
    check_id: int | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=500),
) -> list[CheckIncidentOut]:
    query = select(CheckIncident).order_by(CheckIncident.started_at.desc()).limit(limit)
    if check_id is not None:
        await _get_or_404(check_id, session, user)
        query = query.where(CheckIncident.check_id == check_id)
    # только мониторы групп учетки: имя и last_message чужих мониторов сюда не попадают
    query = query.where(CheckIncident.check_id.in_(
        scope_query(user, select(Check.id), Check, "sites")))
    incidents = list(await session.scalars(query))
    # порог и интервал нужны, чтобы объяснить, ПОЧЕМУ по инциденту не было алерта
    meta = {
        r[0]: r
        for r in (await session.execute(select(
            Check.id, Check.name, Check.alert_after_failures,
            Check.degraded_after_failures, Check.interval_seconds,
        ))).all()
    }
    out = []
    for inc in incidents:
        o = CheckIncidentOut.model_validate(inc)
        m = meta.get(inc.check_id)
        if m:
            o.check_name = m[1]
            o.alert_after = m[3] if inc.status == "degraded" else m[2]
            o.interval_seconds = m[4]
        out.append(o)
    return out


@router.patch("/bulk", response_model=BulkResult)
async def bulk_update(
    body: CheckBulkUpdate, user: CurrentUser, session: SessionDep
) -> BulkResult:
    """Применяет переданные поля к мониторам. ids=None → ко всем; ids=[…] → только
    к выбранным (массовая настройка выделенной пачки)."""
    fields = body.model_dump(exclude_unset=True)
    ids = fields.pop("ids", None)  # ids — не поле монитора, а область применения
    if not fields:
        return BulkResult(updated=0)
    # scope_query: «ко всем» для учётки с нарезкой = ко всем ЕЁ мониторам, а не
    # ко всем в панели. Без него массовая правка дотягивалась до чужих групп.
    q = scope_query(user, select(Check), Check, "sites")
    if ids is not None:
        q = q.where(Check.id.in_(ids))
    checks = list(await session.scalars(q))
    request_edits = {}
    clear_probe_ids = []
    for check in checks:
        old_local = _local_state(check)
        old_request = _request_config(check)
        before = _request_edit_state(check, old_request)
        moved_from = _probe_place(check)
        for name, value in fields.items():
            setattr(check, name, value)
        _drop_secrets_if_moved(check, moved_from, fields)
        _local_probe_ok(check, user, old_local)
        if _request_config(check) != old_request:
            await _validate_request_edit(check, user)
            request_edits[check.id] = before
        if check.probe_local and not old_local[0]:
            await _check_existing_agent_scope(check, session)
        if "probe_local" in fields or "check_locations" in fields:
            _one_probe_source(check)
        if old_local[0] and not check.probe_local:
            clear_probe_ids.append(check.id)
    await _guard_request_edits(session, request_edits)
    for check_id in clear_probe_ids:
        await _clear_agent_probe_cache(session, check_id)
    if "enabled" in fields:
        await _close_if_disabled(session, checks)
    await session.commit()
    scope = f"ids={len(ids)}" if ids is not None else "all"
    await audit.record(
        session, user.username, "checks_bulk", str(len(checks)), f"{scope}: {','.join(fields)}"
    )
    return BulkResult(updated=len(checks))


async def _retirement_candidates(session, user, anchor: Check) -> list[Check]:
    """Общее место лишь предлагает кандидатов; приложение определяет человек."""
    checks = list(await session.scalars(
        scope_query(user, select(Check), Check, "sites").where(
            Check.group_name == anchor.group_name, Check.enabled.is_(True))
        .order_by(Check.name, Check.id)
    ))
    if anchor not in checks:
        checks.append(anchor)
    # превью и POST /retire должны сойтись: группировка зависит от DNS, ждем резолвер
    idx, _groups, _silent = await _parents_index(session, checks, wait=True)
    source = site_group.place(anchor, idx)
    if source is None:
        return [anchor]
    return [c for c in checks if c.id == anchor.id or
            ((place := site_group.place(c, idx)) is not None and place[0] == source[0])]


@router.get("/{check_id}/retirement-candidates")
async def retirement_candidates(check_id: int, user: CurrentUser, session: SessionDep) -> dict:
    anchor = await _get_or_404(check_id, session, user)
    checks = await _retirement_candidates(session, user, anchor)
    return {"checks": [{"id": c.id, "name": c.name, "enabled": c.enabled}
                       for c in checks]}


@router.post("/{check_id}/retire", response_model=BulkResult)
async def retire_application(
    check_id: int, body: CheckIdList, user: CurrentUser, session: SessionDep,
) -> BulkResult:
    """Отключить ровно выбранные мониторы, закрыв их открытые инциденты без удаления истории."""
    ids = set(body.ids)
    if check_id not in ids or len(ids) != len(body.ids):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Выберите монитор и укажите каждый ID один раз")
    # Блокировка не дает двум одновременным действиям разойтись по итоговому набору.
    checks = list(await session.scalars(
        scope_query(user, select(Check), Check, "sites")
        .where(Check.id.in_(ids)).order_by(Check.id).with_for_update()
    ))
    if {c.id for c in checks} != ids:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Монитор не найден")
    anchor = next(c for c in checks if c.id == check_id)
    permitted = {c.id for c in await _retirement_candidates(session, user, anchor)}
    # У уже выключенных разрешаем повтор того же запроса, но не чужие группы.
    if any(c.id not in permitted and c.enabled for c in checks) or any(
        c.group_name != anchor.group_name for c in checks
    ):
        raise HTTPException(status.HTTP_409_CONFLICT, "Связи мониторов изменились. Обновите список и повторите выбор")
    changed = [c for c in checks if c.enabled]
    for check in changed:
        check.enabled = False
    await _close_if_disabled(session, checks)
    await session.commit()
    await audit.record(session, user.username, "checks_retire", str(len(changed)),
                       "ids=" + ",".join(str(c.id) for c in checks))
    return BulkResult(updated=len(changed))


@router.post("/bulk-delete", response_model=BulkResult)
async def bulk_delete_checks(
    body: CheckIdList, user: CurrentUser, session: SessionDep
) -> BulkResult:
    """Массовое удаление мониторов (с историей/инцидентами/локационными данными)."""
    rows = list(await session.scalars(
        scope_query(user, select(Check), Check, "sites").where(Check.id.in_(body.ids))
    ))
    if not rows:
        return BulkResult(updated=0)
    ids = [c.id for c in rows]
    names = ", ".join(c.name for c in rows[:20])
    for model in (CheckSample, CheckIncident, LocationResult, LocationSample, CheckIpSample,
                  AgentProbe, ProbeRequest):
        await session.execute(sa_delete(model).where(model.check_id.in_(ids)))
    await session.execute(sa_delete(Check).where(Check.id.in_(ids)))
    windows_gone = await maint.forget(session, checks=ids)
    await session.commit()
    await audit.record(session, user.username, "checks_bulk_delete", str(len(ids)),
                       "; ".join(filter(None, [names, maint.forgotten(windows_gone)])))
    return BulkResult(updated=len(ids))


@router.post("/reorder", response_model=BulkResult)
async def reorder_checks(
    body: CheckReorder, user: CurrentUser, session: SessionDep
) -> BulkResult:
    """Ручной порядок мониторов (sort_order = позиция в списке) + опциональный
    перенос в другую группу (group_name)."""
    pos = {it.id: i for i, it in enumerate(body.order)}
    grp = {it.id: it.group_name for it in body.order if it.group_name is not None}
    # только свои мониторы: операция меняет и group_name, то есть чужой монитор
    # можно было бы перетащить в свою группу (и получить к нему полный доступ)
    checks = list(await session.scalars(scope_query(user, select(Check), Check, "sites")))
    for target in grp.values():
        if not group_allowed(user, target, "sites"):
            raise HTTPException(
                status.HTTP_403_FORBIDDEN, "Группа недоступна для этой учётной записи"
            )
    updated = 0
    for check in checks:
        changed = False
        want = pos.get(check.id)
        if want is not None and check.sort_order != want:
            check.sort_order = want
            changed = True
        new_group = grp.get(check.id)
        if new_group is not None and check.group_name != new_group:
            check.group_name = new_group
            await _check_existing_agent_scope(check, session)
            changed = True
        if changed:
            updated += 1
    await session.commit()
    await audit.record(session, user.username, "checks_reorder", str(len(pos)))
    return BulkResult(updated=updated)


@router.post("/import", response_model=BulkResult, status_code=status.HTTP_201_CREATED)
async def import_checks(
    body: CheckImport, user: CurrentUser, session: SessionDep
) -> BulkResult:
    """Массово создаёт мониторы из списка. Первую проверку не гоняем (это сделает
    планировщик на ближайшем тике) — чтобы импорт большого списка был быстрым."""
    for item in body.items:
        if not group_allowed(user, item.group_name, "sites"):
            raise HTTPException(
                status.HTTP_403_FORBIDDEN, "Группа недоступна для этой учётной записи"
            )
    checks = [Check(**item.model_dump()) for item in body.items]
    for check in checks:
        # те же нормализации и запреты, что у одиночного создания: раньше импорт пропускал
        # резолвер DNS-монитора в виде DoH-адреса на любой хост
        _push_defaults(check)
        _dns_defaults(check)
        # ручной родитель - сервер, видимый учетке: без этого импорт привязывал монитор к серверу
        # чужой группы
        await _parent_check(check, session, user)
        _local_probe_ok(check, user)
        check.allow_internal_target = await _target_ok(check.type, check.target, check.dns_server, user)
        _one_probe_source(check)
    session.add_all(checks)
    await session.commit()
    await audit.record(session, user.username, "checks_import", str(len(checks)))
    return BulkResult(updated=len(checks))


async def _first_check(session_factory, check_id: int) -> None:
    """Первая проверка в фоне (может быть медленной/висеть на недоступном сайте).

    Локальный сайт не трогаем: из панели его не видно, и первая же «проверка»
    записала бы ложный статус. Первый результат пришлёт агент — пока он в пути,
    планировщик не судит (прогрев привязки)."""
    try:
        async with session_factory() as session:
            check = await session.get(Check, check_id)
            if check is not None and not probe_scope.uses_agent(check):
                await _execute_and_store(session, check)
    except Exception:  # noqa: BLE001 — не критично
        pass


def _host_of(check: Check) -> str:
    """Хост, который монитор реально проверяет — чтобы сопоставить с доменом сервиса."""
    target = (check.target or "").strip().lower()
    if not target or check.type in ("push", "dns"):
        return ""
    if check.type == "http":
        if "://" not in target:
            target = "http://" + target
        return (urlparse(target).hostname or "").strip(".")
    # tcp_port / cert: «host» либо «host:port»
    return target.split("://")[-1].split("/")[0].split(":")[0].strip(".")


def _host_of_raw(target: str) -> str:
    t = (target or "").strip().lower()
    try:
        return (urlparse(t if "://" in t else "http://" + t).hostname or "").strip(".")
    except ValueError:
        return ""


def _norm_domain(raw: str) -> str:
    """Домен из отчёта агента → канонический хост (без схемы, пути, порта и точки)."""
    if not isinstance(raw, str):
        return ""
    d = raw.strip().lower()
    if "://" in d:
        d = d.split("://", 1)[1]
    d = d.split("/")[0]
    # точку снимаем после пути и порта: "127.0.0.1.:443" иначе оставался с точкой на конце
    return d.split(":", 1)[0].rstrip(".")


def _adopt_problem(domain: str) -> str:
    """Почему домен нельзя завести монитором («» = можно).

    В server_name/Ingress живут не только реальные хосты: маски (*.example.com),
    regexp (~^...), заглушки (_, default_server). Проверять их нечем — HTTP-монитору
    нужен конкретный адрес, иначе он честно упадёт и будет шуметь алертами."""
    if not domain:
        return "пустое имя"
    if "*" in domain:
        return "маска — нет конкретного хоста"
    if domain.startswith("~"):
        return "regexp в server_name"
    if "." not in domain:
        return "не доменное имя"
    if any(c in domain for c in " \t,;\\"):
        return "недопустимые символы"
    return ""


async def _hosts_map(user, session) -> tuple[dict[str, int], list[str]]:
    """Карта «домен → id монитора» (0 = вне видимости учётки) + группы сайтов."""
    hosts: dict[str, int] = {}
    groups: set[str] = set()
    # учетке с группами чужие мониторы не называем вовсе: ни домены, ни имена групп
    for check in await session.scalars(scope_query(user, select(Check), Check, "sites")):
        if check.group_name:
            groups.add(check.group_name)
        host = _host_of(check)
        if not host:
            continue
        visible = group_allowed(user, check.group_name, "sites")
        # если домен покрыт несколькими мониторами, оставляем видимый — с него есть ссылка
        if host not in hosts or (visible and hosts[host] == 0):
            hosts[host] = check.id if visible else 0
    return hosts, sorted(groups)


async def _own_domains(user, session, hosts: dict[str, int] | None = None) -> set[str] | None:
    """Домены учетки с группами: на ее серверах и в ее мониторах. None - учетка без групп, ей
    видно все. Список "не мониторить" общий на панель: чужие домены из него учетке с группами
    не называем, и править их она не может."""
    if not (user.server_groups or user.site_groups):
        return None
    if hosts is None:
        hosts, _ = await _hosts_map(user, session)
    servers = list(await session.scalars(scope_query(user, select(Server), Server)))
    return set(hosts) | set(_serving_servers(servers))


async def _ignored(user, session, hosts: dict[str, int] | None = None) -> list[str]:
    own = await _own_domains(user, session, hosts)
    return [d for d in sorted(await session.scalars(select(IgnoredDomain.domain))) if own is None or d in own]


@router.get("/known-hosts", response_model=KnownHostsOut)
async def known_hosts(user: CurrentUser, session: SessionDep) -> KnownHostsOut:
    """Домены, уже стоящие на мониторинге — «Сервисы» рисуют по ним галочки."""
    hosts, groups = await _hosts_map(user, session)
    ignored = await _ignored(user, session, hosts)
    return KnownHostsOut(hosts=hosts, groups=groups, ignored=ignored)


@router.get("/discovered", response_model=DiscoveredOut)
async def discovered(user: CurrentUser, session: SessionDep) -> DiscoveredOut:
    """Домены со ВСЕХ веб-серверов парка — источник для мастера «поставить на
    мониторинг». Ходить по нодам руками, чтобы найти непокрытый сайт, бессмысленно:
    агент их и так собирает (nginx/Apache/Caddy, Ingress, Gateway API).

    Ноды фильтруются группами учётки — чужую инфраструктуру не показываем."""
    hosts, groups = await _hosts_map(user, session)
    ignored = await _ignored(user, session, hosts)
    found: dict[str, set[str]] = {}
    for srv in await session.scalars(scope_query(user, select(Server), Server)):
        for _web, raw in probe_scope.report_sites(srv.last_report):
            domain = _norm_domain(raw)
            if domain:
                found.setdefault(domain, set()).add(srv.name)
    return DiscoveredOut(
        domains=[
            DiscoveredDomain(domain=d, servers=sorted(names))
            for d, names in sorted(found.items())
        ],
        hosts=hosts,
        groups=groups,
        ignored=ignored,
    )


@router.post("/discovered/probe", response_model=DomainProbesOut)
async def probe_discovered(
    body: DomainProbeIn,
    user: CurrentUser,
    session: SessionDep,
    request: Request,
    background: BackgroundTasks,
) -> DomainProbesOut:
    """Разово проверить найденные домены снаружи и изнутри их сервера (см. domain_probe).

    Проверяем только то, что мастер и так предлагает: домен найден на сервере этой
    учётки, годится в монитор и ещё не мониторится. Иначе кнопка превратилась бы в
    способ гонять панель и агентов по произвольным адресам."""
    servers = list(await session.scalars(scope_query(user, select(Server), Server)))
    serving = _serving_servers(servers)
    hosts, _ = await _hosts_map(user, session)
    names: list[str] = []
    for raw in body.domains:
        domain = _norm_domain(raw)
        if domain in names or domain not in serving or domain in hosts:
            continue
        if not _adopt_problem(domain):
            names.append(domain)
    now = datetime.now(timezone.utc)
    is_admin = user.role == "admin"
    requester = domain_probe.requester_key(user)
    started = await domain_probe.start(
        session, names, serving, {s.id: s for s in servers}, requester, body.force, now,
        allow_internal=is_admin,
    )
    await session.commit()
    if started:
        background.add_task(domain_probe.run_external, request.app.state.session_factory, started, now)
    return DomainProbesOut(items=await domain_probe.rows_out(
        session, names, serving, now, None if is_admin else requester,
    ))


@router.get("/discovered/probes", response_model=DomainProbesOut)
async def discovered_probes(user: CurrentUser, session: SessionDep) -> DomainProbesOut:
    """Свежие итоги разовых проверок найденных доменов — мастер опрашивает, пока идут."""
    servers = list(await session.scalars(scope_query(user, select(Server), Server)))
    serving = _serving_servers(servers)
    now = datetime.now(timezone.utc)
    return DomainProbesOut(
        items=await domain_probe.rows_out(
            session, list(serving), serving, now,
            None if user.role == "admin" else domain_probe.requester_key(user),
        ),
    )


async def _try_context(body: CheckTryIn, chk, user, session) -> dict:
    """Группа мониторов того же домена (подставить в форму) и монитор, который уже смотрит
    этот адрес: второй такой же монитор - дубль алертов."""
    def addr(target: str) -> tuple[str, str]:
        """Сайт - хост и путь (другой путь того же домена - другой монитор), порт - хост."""
        t = (target or "").strip().lower()
        parsed = urlparse(t if "://" in t else "http://" + t)
        return (parsed.hostname or "").strip("."), parsed.path.rstrip("/")

    want = addr(chk.target)
    zone = checks_exec._registrable_domain(chk.target)
    groups: dict[str, int] = {}
    existing = None
    for check in await session.scalars(select(Check).order_by(Check.id)):
        if not group_allowed(user, check.group_name, "sites") or check.type == "push":
            continue
        if check.id == body.check_id:
            continue
        if check.group_name and checks_exec._registrable_domain(check.target or "") == zone:
            groups[check.group_name] = groups.get(check.group_name, 0) + 1
        got = addr(check.target)
        same = want[0] and (
            body.type == "http" and check.type == "http" and got == want
            or body.type == "tcp_port" and check.type == "tcp_port"
            and got[0] == want[0] and check.port == body.port
            or body.type == "dns" and check.type == "dns" and got[0] == want[0]
            and (check.dns_type or "A") == (chk.dns_type or "A")
        )
        if existing is None and same:
            existing = check
    return {
        "group": max(groups, key=lambda g: groups[g]) if groups else "",
        "existing_id": existing.id if existing else None,
        "existing_name": existing.name if existing else "",
    }


@router.post("/try", response_model=CheckTryOut)
async def try_check(body: CheckTryIn, user: CurrentUser, session: SessionDep) -> CheckTryOut:
    """Пробная проверка нового монитора до сохранения (см. try_probe). Ничего не заводит.

    Только для тех, кто может завести монитор (просмотр отсекает CurrentUser): проверка
    ходит туда же, куда ходил бы монитор, и не больше. Сервер для проверки изнутри
    выбирается из серверов учетки, а агент и так ходит только на свой localhost."""
    chk = try_probe.check_of(body)
    if body.type == "dns":
        _dns_defaults(chk)  # имя без схемы и пути, резолвер - только IP, как у сохраненного
    if body.part in ("panel", "expiry"):
        chk.allow_internal_target = await _target_ok(body.type, chk.target, getattr(chk, "dns_server", ""), user)
    if body.type == "dns":
        chk.retries = 0
        own = await session.get(Check, body.check_id) if body.check_id else None
        # правка: без ожидаемого монитор сравнивает с запомненным ответом - проба тоже
        if (own is not None and own.type == "dns" and group_allowed(user, own.group_name, "sites")
                and own.target == chk.target and (own.dns_type or "A") == chk.dns_type):
            chk.dns_baseline = list(own.dns_baseline or [])
    if body.part == "panel":
        return CheckTryOut(panel=await try_probe.panel(chk), **await _try_context(body, chk, user, session))
    if body.type != "http":
        # срок сертификата, локации и проверка изнутри бывают только у сайтов
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Это проверяется только у сайтов")
    if body.part == "expiry":
        return CheckTryOut(**await try_probe.expiry(chk))
    if body.part == "locations":
        chk.allow_internal_target = await _target_ok(chk.type, chk.target, "", user)
        return CheckTryOut(locations=await try_probe.locations(session, chk))
    if body.method not in LOCAL_METHODS:
        raise HTTPException(status.HTTP_400_BAD_REQUEST,
                            "Проверка изнутри сервера - только методом GET или HEAD")
    if local_port(body.target) not in LOCAL_PORTS and user.role != "admin":
        raise HTTPException(status.HTTP_403_FORBIDDEN,
                            "Проверку изнутри сервера на порт, кроме 80 и 443, задает только администратор")
    # ключевое слово изнутри задает админ (LOCAL_KEYWORD_TEXT): форма правки сама зовет пробу,
    # поэтому не-админу - проба без слова и пометка, а не отказ
    skip_keyword = user.role != "admin" and bool(body.keyword_up or body.keyword_down)
    if skip_keyword:
        body = body.model_copy(update={"keyword_up": "", "keyword_down": ""})
    servers = list(await session.scalars(scope_query(user, select(Server), Server)))
    own = await session.get(Check, body.check_id) if body.check_id else None
    if own is not None and (own.type != "http" or not group_allowed(user, own.group_name, "sites")):
        own = None
    out = await try_probe.inside(session, body, servers, datetime.now(timezone.utc), user=user, trusted_check=own,
                                 keyword_skipped=skip_keyword)
    await session.commit()
    return CheckTryOut(inside=out)


@router.get("/try/{request_id}", response_model=CheckTryOut)
async def try_check_inside(request_id: int, user: CurrentUser, session: SessionDep) -> CheckTryOut:
    """Ответ агента на пробную проверку изнутри - форма спрашивает, пока ждет."""
    missing = HTTPException(status.HTTP_404_NOT_FOUND, "Проверка не найдена")
    req = await session.get(ProbeRequest, request_id)
    if req is None or not try_probe.owns_request(req, user):
        raise missing
    cid = (req.spec or {}).get("trusted_check_id")
    if cid is not None:
        check = await session.get(Check, cid)
        if check is None or not group_allowed(user, check.group_name, "sites"):
            raise missing
    srv = await session.get(Server, req.server_id)
    allowed = srv is not None and await session.scalar(
        scope_query(user, select(Server.id), Server).where(Server.id == srv.id))
    if not allowed:
        raise missing
    out = try_probe.inside_answer(req, srv, datetime.now(timezone.utc))
    await session.commit()
    return CheckTryOut(inside=out)


# Коды, которыми прокси говорит «ты не в списке»: сайт при этом ЖИВ. 401 не берём —
# это «представься», нормальная работа сайта с авторизацией, и решать за владельца,
# что 401 не проблема, панель не должна.
_CLOSED_CODES = (403,)


def _closed_code(check, message: str) -> int:
    """Код «не пущу», если внешняя проверка упёрлась именно в него (0 = не тот случай)."""
    for code in _CLOSED_CODES:
        if f"HTTP {code}" in message and not status_matches(code, check.expected_status):
            return code
    return 0


def _serving_servers(servers) -> dict[str, tuple[int, str]]:
    """Карта «домен → сервер, который его обслуживает» из отчётов агентов.

    Если домен нашёлся на нескольких нодах, берём первую по имени: предложение
    всё равно подтверждает человек, а гадать за него незачем."""
    found: dict[str, tuple[int, str]] = {}
    for srv in sorted(servers, key=lambda x: x.name):
        for _web, raw in probe_scope.report_sites(srv.last_report):
            domain = _norm_domain(raw)
            if domain and domain not in found:
                found[domain] = (srv.id, srv.name)
    return found


def _serving_for_check(check, serving, servers_by_id) -> tuple[int, str] | None:
    host = _host_of(check)
    if not probe_scope.requires_trusted_server(check):
        return serving.get(host)
    server = servers_by_id.get(probe_scope.trusted_server(check))
    return _serving_servers([server]).get(host) if server is not None and server.enabled else None


async def _outside_uptime(session, check_id: int, now: datetime, days: int) -> float | None:
    """Доля проверок снаружи без "down" за days дней, %; None - проверок не было."""
    total, ok = (await session.execute(
        select(func.count(), func.sum(case((CheckSample.status != "down", 1), else_=0)))
        .where(CheckSample.check_id == check_id, CheckSample.ts >= now - timedelta(days=days))
    )).one()
    return round((ok or 0) / total * 100, 1) if total else None


@router.get("/local-probe-suggestions", response_model=LocalProbeSuggestionsOut)
async def local_probe_suggestions(
    user: CurrentUser, session: SessionDep
) -> LocalProbeSuggestionsOut:
    """Сайты, которые снаружи закрыты белым списком (app/allowlist_hint.py).

    Если домен держит известная панели нода, предлагаем проверять сайт изнутри нее; если
    снаружи сайт стабильно отвечает 403 - считать этот код нормой. Само не назначаем:
    проверка изнутри отвечает на другой вопрос, чем внешняя, и подменять одну другой без
    ведома владельца нельзя."""
    now = datetime.now(timezone.utc)
    servers = list(await session.scalars(scope_query(user, select(Server), Server)))
    serving = _serving_servers(servers)
    servers_by_id = {s.id: s for s in servers}
    enabled_locs = list(await session.scalars(
        select(Location).where(Location.enabled.is_(True), Location.monitors.is_(True))))
    out: list[LocalProbeSuggestion] = []
    for check in await session.scalars(
        select(Check).where(
            Check.enabled.is_(True),
            Check.type == "http",
            Check.probe_local.is_(False),
            Check.last_status == "down",
        )
    ):
        if not group_allowed(user, check.group_name, "sites"):
            continue
        msg = (check.last_message or "")[:200]
        host = _host_of(check)
        code = _closed_code(check, msg)
        hit = _serving_for_check(check, serving, servers_by_id)
        outside = allowlist_hint.outside_kind(msg, check.last_phases, code)
        # подключиться не дают, а сайт не на нашей ноде - проверить изнутри негде
        if not outside or (outside != "code" and not hit):
            continue
        since = await session.scalar(
            select(func.min(CheckIncident.started_at))
            .where(CheckIncident.check_id == check.id, CheckIncident.ended_at.is_(None))
        )
        since = _aware(since) if since else None
        if since is None or now - since < allowlist_hint.STEADY:
            continue
        locs = effective_locations(check, enabled_locs) if check.check_locations else []
        loc_st = list(await session.scalars(
            select(LocationResult.status).where(
                LocationResult.check_id == check.id,
                LocationResult.location_id.in_([x.id for x in locs]),
            )
        )) if locs else []
        ever_up = await session.scalar(
            select(CheckSample.id).where(
                CheckSample.check_id == check.id, CheckSample.status != "down",
                CheckSample.ts >= now - timedelta(days=30),
            ).limit(1)
        ) is not None
        hint = allowlist_hint.judge(
            outside=outside, since=since, now=now, locations=loc_st,
            inside=allowlist_hint.inside_status(check.last_inside, since),
            ever_up=ever_up, code=code,
            up7=await _outside_uptime(session, check.id, now, 7) if ever_up else 0.0,
            up30=await _outside_uptime(session, check.id, now, 30) if ever_up else 0.0,
        )
        if hint is None:
            continue
        # изнутри открывается, но ноду, что держит домен, панель не знает (нашлась по
        # адресу): включить проверку изнутри некуда, остается только принять 403
        if hint.reason != "code" and not hit:
            if outside != "code":
                continue
            hint.reason = "code"
        base = dict(check_id=check.id, name=check.name, host=host, message=msg,
                    reason=hint.reason, outside=outside, since=since, code=code)
        if hint.reason == "code":
            out.append(LocalProbeSuggestion(**base, kind="code"))
        else:
            out.append(LocalProbeSuggestion(**base, kind="local", server_id=hit[0], server_name=hit[1]))
    out.sort(key=lambda x: (x.kind, x.name))
    return LocalProbeSuggestionsOut(items=out)


@router.post("/local-probe-apply", response_model=BulkResult)
async def local_probe_apply(
    body: LocalProbeApplyIn, user: CurrentUser, session: SessionDep
) -> BulkResult:
    """Назначает мониторам проверку с той ноды, что обслуживает их домен.

    Сервер вычисляем ЗДЕСЬ, а не берём из запроса: иначе редактор мог бы назначить
    проверку с чужой ноды и увидеть ответ сайта, к которому доступа не имеет."""
    servers = list(await session.scalars(scope_query(user, select(Server), Server)))
    serving = _serving_servers(servers)
    servers_by_id = {s.id: s for s in servers}
    updated = 0
    request_edits = {}
    for check in await session.scalars(
        select(Check).where(Check.id.in_(body.check_ids), Check.type == "http")
    ):
        if not group_allowed(user, check.group_name, "sites"):
            continue
        msg = (check.last_message or "")[:200]
        code = _closed_code(check, msg)
        if code:
            # Дописываем код к ожидаемым, а не заменяем: «200-399» остаётся в силе,
            # и сайт, который однажды откроется, зелёным быть не перестанет.
            spec = (check.expected_status or "200-399").strip()
            check.expected_status = f"{spec},{code}" if spec else f"200-399,{code}"
            updated += 1
            continue
        hit = _serving_for_check(check, serving, servers_by_id)
        if not hit:
            continue
        if (check.method or "GET") not in LOCAL_METHODS or (
                local_port(check.target) not in LOCAL_PORTS and user.role != "admin") or (
                user.role != "admin" and not check.probe_local and (check.keyword_up or check.keyword_down)):
            continue  # такой монитор изнутри не проверяем (_local_probe_ok)
        if not check.probe_local or check.probe_server_id != hit[0]:
            request_edits[check.id] = _request_edit_state(check, _request_config(check))
            await _validate_request_edit(check, user)
        check.probe_local = True
        check.probe_server_id = hit[0]
        updated += 1
    await _guard_request_edits(session, request_edits)
    await session.commit()
    if updated:
        await audit.record(session, user.username, "local_probe_apply", str(body.check_ids))
    return BulkResult(updated=updated)


@router.post("/discovered/ignore", response_model=BulkResult)
async def ignore_domains(
    body: IgnoreDomainsIn, user: CurrentUser, session: SessionDep
) -> BulkResult:
    """«Этот домен мониторить не нужно» — убрать из предложений (или вернуть).

    Список общий на панель, а не личный: решение «дев-стенд мониторить не надо»
    относится к инфраструктуре, и каждому сотруднику отмахиваться от одного и того
    же было бы издевательством."""
    names = {_norm_domain(d) for d in body.domains}
    names.discard("")
    own = await _own_domains(user, session)
    if own is not None:
        names &= own
    if not names:
        return BulkResult(updated=0)
    if body.ignore:
        have = set(await session.scalars(
            select(IgnoredDomain.domain).where(IgnoredDomain.domain.in_(names))
        ))
        fresh = names - have
        session.add_all([
            IgnoredDomain(domain=d, by_user=user.username) for d in sorted(fresh)
        ])
        changed = len(fresh)
    else:
        res = await session.execute(
            sa_delete(IgnoredDomain).where(IgnoredDomain.domain.in_(names))
        )
        changed = res.rowcount or 0
    await session.commit()
    await audit.record(
        session,
        user.username,
        "domains_ignore" if body.ignore else "domains_unignore",
        ", ".join(sorted(names)[:20]),
    )
    return BulkResult(updated=changed)


@router.post("/adopt", response_model=AdoptResult, status_code=status.HTTP_201_CREATED)
async def adopt_domains(
    body: AdoptDomainsIn, user: CurrentUser, session: SessionDep
) -> AdoptResult:
    """Заводит http-мониторы по доменам веб-сервиса (кнопка «+» в «Сервисах»).

    Первую проверку не гоняем (как в импорте) — планировщик заберёт на ближайшем тике,
    иначе добавление сотни доменов висело бы на самом медленном из них."""
    group = body.group_name.strip()
    if not group_allowed(user, group, "sites"):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, "Группа недоступна для этой учётной записи"
        )
    # учётке, ограниченной группами, пустая группа означала бы «создал и не вижу» —
    # кладём в первую разрешённую
    if not group and (user.site_groups or []):
        group = (user.site_groups or [])[0]

    hosts, _ = await _hosts_map(user, session)
    max_order = await session.scalar(select(func.max(Check.sort_order))) or 0
    skipped: list[str] = []
    candidates: list[tuple[Check, AdoptItemOut]] = []
    seen: set[str] = set()
    # «Проверять изнутри» — ноду вычисляем здесь, а не берём из запроса (как и в
    # local_probe_apply): иначе редактор назначил бы проверку с чужой ноды.
    local = {_norm_domain(d) for d in body.local}
    serving = (
        _serving_servers(list(await session.scalars(scope_query(user, select(Server), Server))))
        if local else {}
    )
    now = datetime.now(timezone.utc)
    hints = await _adopt_hints(
        session, {_norm_domain(d) for d in body.paths}, serving, now,
        None if user.role == "admin" else domain_probe.requester_key(user),
    )
    # итог по каждому домену: без него мастер после добавления не может показать,
    # что заведено, как оно будет проверяться и что нет — только общие числа
    items: list[AdoptItemOut] = []
    for raw in body.domains:
        domain = _norm_domain(raw)
        problem = _adopt_problem(domain)
        if problem:
            skipped.append(f"{raw} — {problem}")
            items.append(AdoptItemOut(domain=raw, reason="invalid", problem=problem))
            continue
        if domain in hosts or domain in seen:
            skipped.append(f"{domain} — уже в мониторинге")
            # повтор в самом запросе — строка по домену уже есть
            if domain not in seen:
                items.append(
                    AdoptItemOut(domain=domain, check_id=hosts[domain], reason="monitored")
                )
            continue
        seen.add(domain)
        max_order += 1
        check = Check(
            name=domain,
            type="http",
            target=domain_probe.target(domain),
            group_name=group,
            sort_order=max_order,
        )
        hit = serving.get(domain) if domain in local else None
        # главная не открылась, а типовой путь отвечает - монитор на нем (путь подобран
        # проверкой в мастере тем способом, каким монитор и будет проверять)
        ext_hint, local_hint = hints.get(domain, (None, None))
        hint = local_hint if hit else ext_hint
        if hint:
            check.target += hint["path"]
            if hint["expect"]:
                check.expected_status = hint["expect"]
        if hit:
            # домен, который панель не видит снаружи (так показала проверка в мастере),
            # проверяет агент его ноды; сразу помечаем привязку — первый ответ агента
            # ещё в пути, и это не падение сайта
            check.probe_local = True
            check.probe_server_id = hit[0]
            check.probe_bound_at = now
            _one_probe_source(check)
        item = AdoptItemOut(
            domain=domain, local=bool(hit), server=hit[1] if hit else "",
            path=hint["path"] if hint else "", expected_status=hint["expect"] if hint else "",
        )
        candidates.append((check, item))
        items.append(item)

    async def target_problem(check: Check) -> str:
        try:
            check.allow_internal_target = await _target_ok(check.type, check.target, check.dns_server, user)
        except HTTPException as exc:
            return str(exc.detail)
        return ""

    fresh: list[Check] = []
    for start in range(0, len(candidates), 32):
        batch = candidates[start:start + 32]
        problems = await asyncio.gather(*(target_problem(check) for check, _ in batch))
        for (check, item), problem in zip(batch, problems):
            if problem:
                item.reason, item.problem = "invalid", problem
                item.local, item.server = False, ""
                skipped.append(f"{item.domain} — {problem}")
            else:
                fresh.append(check)
    if fresh:
        session.add_all(fresh)
        await session.commit()
        await audit.record(
            session, user.username, "checks_adopt", ", ".join(c.name for c in fresh[:20])
        )
    made = {c.name: c.id for c in fresh}
    for it in items:
        if not it.reason:
            it.check_id = made[it.domain]
    hosts, _ = await _hosts_map(user, session)
    return AdoptResult(
        created=len(fresh), skipped=skipped, hosts=hosts,
        local=sum(1 for c in fresh if c.probe_local),
        group_name=group, items=items,
    )


async def _adopt_hints(
    session, domains: set[str], serving: dict[str, tuple[int, str]],
    now: datetime, requester: str | None,
) -> dict[str, tuple[dict | None, dict | None]]:
    """Подобранные мастером типовые пути: {домен: (снаружи, изнутри)}."""
    rows = await domain_probe.fresh_rows(session, domains, now, requester)
    local_rows = [r for r in rows if r.domain in serving and r.local_server_id == serving[r.domain][0]]
    inside = await domain_probe.local_hints(session, local_rows, now)
    return {r.domain: (r.ext_hint or None, inside.get(r.domain, (None, False))[0] or None)
            for r in rows}


@router.post("", response_model=CheckOut, status_code=status.HTTP_201_CREATED)
async def create_check(
    body: CheckCreate,
    user: CurrentUser,
    session: SessionDep,
    request: Request,
    background: BackgroundTasks,
) -> CheckOut:
    # создавать в чужую группу нельзя: иначе учётка с нарезкой заводит мониторы,
    # которых сама не увидит, зато увидят соседи
    if not group_allowed(user, body.group_name, "sites"):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, "Группа недоступна для этой учётной записи"
        )
    check = Check(**body.model_dump())
    _push_defaults(check)
    _dns_defaults(check)
    await _parent_check(check, session, user)
    _local_probe_ok(check, user)
    check.allow_internal_target = await _target_ok(check.type, check.target, check.dns_server, user)
    _one_probe_source(check)
    # новый монитор — в конец списка (иначе прыгнул бы наверх при ручном порядке)
    max_order = await session.scalar(select(func.max(Check.sort_order)))
    check.sort_order = (max_order or 0) + 1
    session.add(check)
    await session.commit()
    await session.refresh(check)
    await audit.record(session, user.username, "check_create", check.name, check.type)
    # первую проверку — в фон, чтобы создание не висело на медленном/недоступном сайте
    background.add_task(_first_check, request.app.state.session_factory, check.id)
    await _with_parents(session, user, [check])
    out = _check_out(check, user)
    # адрес push-монитора нужен тому, кто его только что завел, иначе сигналы слать некуда
    out.push_token = check.push_token
    return out


def _push_defaults(check: Check) -> None:
    """Push-монитор никуда не ходит: проверка раз в минуту только сверяет время последнего
    сигнала, повторы и локации ему ни к чему, а адрес - его собственный токен."""
    if check.type != "push":
        return
    if not check.push_token:
        check.push_token = secrets.token_urlsafe(24)
    check.target = "push"
    check.port = 0
    check.interval_seconds = 60
    check.retries = 0
    check.alert_after_failures = 1
    check.check_locations = False
    check.probe_local = False
    check.check_all_ips = False
    check.check_ssl = False
    check.check_domain = False
    check.extra_paths = []
    check.push_period = max(int(check.push_period or 3600), 60)


@router.put("/{check_id}/note", response_model=CheckOut)
async def set_check_note(
    check_id: int, body: NoteIn, user: CurrentUser, session: SessionDep
) -> CheckOut | JSONResponse:
    """Заметка о мониторе: видна в карточке и едет строкой в его алертах.
    Заметку изменили с открытия правки (expected_note_at) - 409 с нынешней (app/notes.py)."""
    check = await _get_or_404(check_id, session, user)
    if conflict := await notes.write_note(session, check, body, user.username, "check_note"):
        return conflict
    return _check_out(check, user)


@router.put("/{check_id}/known", response_model=CheckOut)
async def set_check_known(check_id: int, body: KnownIn, user: CurrentUser, session: SessionDep) -> CheckOut:
    """Отметить, что монитор лежит известно почему: алерт молчит, отметка закроется, когда он
    поднимется, или по сроку (app/known.py)."""
    check = await _get_or_404(check_id, session, user)
    if check.last_status == "up" and check.flaky_since is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Монитор сейчас работает")
    check.known_issue = known.new_entry(body.text, user.username, body.days, datetime.now(timezone.utc))
    await session.commit()
    await session.refresh(check)
    await audit.record(session, user.username, "known_set", check.name, body.text[:200])
    return _check_out(check, user)


@router.delete("/{check_id}/known", response_model=CheckOut)
async def drop_check_known(check_id: int, user: CurrentUser, session: SessionDep) -> CheckOut:
    """Снять отметку: если монитор все еще лежит, алерт уйдет на ближайшей проверке."""
    check = await _get_or_404(check_id, session, user)
    if check.known_issue is not None:
        check.known_issue = None
        await session.commit()
        await session.refresh(check)
        await audit.record(session, user.username, "known_drop", check.name)
    return _check_out(check, user)


@router.post("/{check_id}/push-token", response_model=CheckOut)
async def rotate_push_token(check_id: int, user: CurrentUser, session: SessionDep) -> CheckOut:
    """Новый адрес для push-монитора (старый утек или скрипт переносят): старый перестает
    приниматься сразу."""
    check = await _get_or_404(check_id, session, user)
    if check.type != "push":
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Это не push-монитор")
    check.push_token = secrets.token_urlsafe(24)
    await session.commit()
    await session.refresh(check)
    await audit.record(session, user.username, "push_token", check.name)
    out = _check_out(check, user)
    out.push_token = check.push_token  # новый адрес - то, за чем сюда пришли; прочее маскируется
    return out


def _dns_defaults(check: Check) -> None:
    """DNS-монитор спрашивает резолвер, а не сайт: имя без схемы и пути, тип по умолчанию A,
    резолвер - только IP. Повторы и локации ему ни к чему, сроки TLS и домена тоже."""
    if check.type != "dns":
        return
    t = (check.target or "").strip().lower()
    t = t.split("://", 1)[-1].split("/", 1)[0].split("?", 1)[0]
    if t.count(":") == 1:
        t = t.split(":", 1)[0]
    check.target = t.rstrip(".")
    if not check.target or len(check.target) > 253 or any(ch.isspace() or ch in "/@" for ch in check.target):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Для DNS-монитора нужно имя домена, например example.com")
    check.dns_type = check.dns_type or "A"
    srv = (check.dns_server or "").strip()
    if srv:
        try:
            ipaddress.ip_address(srv)
        except ValueError:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "DNS-сервер - это IP-адрес, например 1.1.1.1") from None
    check.dns_server = srv
    check.port = 0
    check.retries = min(check.retries or 0, 1)
    check.check_locations = False
    check.probe_local = False
    check.check_all_ips = False
    check.check_ssl = False
    check.check_domain = False
    check.extra_paths = []


@router.post("/{check_id}/dns-accept", response_model=CheckRunOut)
async def dns_accept(
    check_id: int, user: CurrentUser, session: SessionDep, request: Request, background: BackgroundTasks
) -> CheckRunOut:
    """Принять текущий ответ DNS как правильный (переезд был плановый) и сразу перепроверить:
    монитор зеленеет, отбой уходит как обычно."""
    check = await _get_or_404(check_id, session, user)
    if check.type != "dns" or not check.dns_last:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Принимать нечего: ответа DNS еще не было")
    check.dns_baseline = list(check.dns_last)
    await session.commit()
    await audit.record(session, user.username, "dns_accept", check.name, ", ".join(check.dns_baseline)[:500])
    outcome, now, pending = await _execute_and_store(session, check)
    background.add_task(send_alerts_soon, request.app.state.session_factory, pending, now)
    return _run_out(check, user, run_status=outcome.status, run_message=outcome.message[:512],
                    run_latency_ms=outcome.latency_ms, run_at=now, run_source="panel")


_TAMPER_KEYS = frozenset({"empty", "title", "bot", "dom", "old", "php", "edit", "all"})


def _tamper_servers(check: Check) -> set[int]:
    """Серверы, на которых лежат файлы из признаков взлома этого сайта."""
    return {int(f.get("sid") or 0) for s in ((check.tamper_state or {}).get("signs") or {}).values()
            for f in (s.get("files") if isinstance(s, dict) else None) or []}


@router.post("/{check_id}/tamper-accept")
async def tamper_accept(check_id: int, body: dict, user: CurrentUser, session: SessionDep) -> dict:
    """Кнопки признаков взлома (app/tamper.py): "это наше" - домен в базу, "новая норма" -
    страница в базу, "отложить" - версия с дырой на 7 дней, all - Разобрались, все текущее
    как норма. Отбой придет следующим тиком, если признаков не осталось."""
    # серверы запираем раньше монитора, как прием отчета и проверка изнутри: иначе запросы ждут друг друга
    check = await _get_or_404(check_id, session, user)
    held = {sid: await session.get(Server, sid, with_for_update=True, populate_existing=True)
            for sid in sorted(_tamper_servers(check))}
    check = await _get_or_404(check_id, session, user, lock=True)
    if not _tamper_servers(check) <= held.keys():
        # пока ждали замок, проверка нашла файлы еще на одном сервере: его запирать уже поздно
        raise HTTPException(status.HTTP_409_CONFLICT, "Признаки только что изменились. Обновите монитор и повторите")
    key, arg = str(body.get("key") or ""), str(body.get("arg") or "")
    mode = str(body.get("mode") or "")
    if key not in _TAMPER_KEYS or not check.tamper_state or mode not in ("", "later") or (mode and key == "all"):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Принимать нечего")
    from app import tamper as tamper_mod
    from app import webfiles as webfiles_mod
    try:
        accepted = tamper_mod.accept_check(check, key, arg, datetime.now(timezone.utc), mode)
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    # новые php и правки - файлы на сервере: снимаем их там, иначе стадия "файлы сайтов" вернет
    # признак. Отложенные остаются на сервере, их прячет сама стадия
    signs = check.tamper_state.get("signs") or {}
    for k in (() if mode else ("php", "edit") if key == "all" else (key,) if key in ("php", "edit") else ()):
        by: dict[tuple[int, str], list[str]] = {}
        for f in (signs.get(k) or {}).get("files") or []:
            by.setdefault((int(f.get("sid") or 0), str(f.get("root") or "")), []).append(str(f.get("p") or ""))
        for (sid, root), paths in by.items():
            srv = held.get(sid)
            # baseline файлов чужого сервера не трогаем: так можно было спрятать веб-шелл от его группы
            if srv is not None and group_allowed(user, srv.group_name):
                srv.webfiles = webfiles_mod.accept(srv.webfiles, root, k, paths)
    check.tamper_state = accepted
    await session.commit()
    await audit.record(session, user.username, "tamper_accept", check.name, " ".join(x for x in (key, arg, mode) if x)[:500])
    return {"tamper": check.tamper}


# Проверка изнутри идет на localhost ноды. Любой порт и метод превращали ее в доступ к
# localhost-сервисам ноды (прокси docker-сокета, админки), а keyword - в чтение их ответов
# по биту. Метод - только чтение; порт не 80/443 - только админ (сайт на 8443 бывает, но
# решать это не editor'у)
LOCAL_METHODS = ("GET", "HEAD")
LOCAL_PORTS = (None, 80, 443)


def local_port(target: str) -> int | None:
    t = (target or "").strip()
    try:
        return urlparse(t if "://" in t else "http://" + t).port
    except ValueError:
        return -1


# Ключевое слово у проверки изнутри - тот же оракул и на 80/443: агент ищет его в странице,
# которую видно только с ноды, и отдает "есть/нет". Меняя слово (или адрес и пути при том же
# слове) и глядя на статус монитора, редактор подбирал содержимое закрытого сайта по символу.
# Задает и меняет его только админ; заведенный раньше монитор работает, пока его запрос не трогают
LOCAL_KEYWORD_TEXT = "Ключевое слово в проверке изнутри сервера задает только администратор"


def _local_state(check) -> tuple:
    """То, что решает, какой ответ и где агент проверяет изнутри (для before у _local_probe_ok):
    заголовки (Host, Range), учетные данные, TLS и сервер-родитель тоже уводят слово на другой
    vhost или участок страницы."""
    return (check.probe_local, check.target, check.method, check.keyword_up or "",
            check.keyword_down or "", tuple(check.extra_paths or ()), check.http_headers or "",
            check.auth_method or "", check.auth_user or "", check.auth_pass or "", bool(check.ignore_tls),
            check.parent_mode or "", check.parent_server_id)


def _local_probe_ok(check: Check, user, before: tuple | None = None) -> None:
    """Можно ли этой учетке такой монитор с проверкой изнутри. before - _local_state до
    правки: монитор, который не трогали в этих полях, не перепроверяем."""
    if not check.probe_local or check.type != "http":
        return
    if user.role != "admin" and (check.keyword_up or check.keyword_down) and (
            before is None or before != _local_state(check)):
        raise HTTPException(status.HTTP_403_FORBIDDEN, LOCAL_KEYWORD_TEXT)
    if before is not None and before[:3] == (check.probe_local, check.target, check.method):
        return
    if (check.method or "GET") not in LOCAL_METHODS:
        raise HTTPException(status.HTTP_400_BAD_REQUEST,
                            "Проверка изнутри сервера - только методом GET или HEAD")
    if local_port(check.target) not in LOCAL_PORTS and user.role != "admin":
        raise HTTPException(status.HTTP_403_FORBIDDEN,
                            "Проверку изнутри сервера на порт, кроме 80 и 443, задает только администратор")


def _target_host(typ: str, target: str) -> str:
    # dns: имя спрашивают у резолвера, сами туда не ходим (резолвер проверяется отдельно)
    return parents_mod.target_host(SimpleNamespace(type=typ, target=target))


async def _target_ok(typ: str, target: str, dns_server: str, user) -> bool:
    """Куда монитор пойдет с хоста панели (app/net_guard.py): метаданные облака - никому,
    внутренняя сеть - только админу."""
    host = _target_host(typ, target)
    if typ in ("http", "cert") and not host:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Неверный адрес для проверки")
    resolver = (dns_server or "").strip() if typ == "dns" else ""
    if typ == "dns" and not resolver:
        # Без своего резолвера имя спрашивают у резолвера контейнера панели, а он знает имена
        # docker-сети: редактор пробой "db" узнавал адрес базы. К имени - та же политика, что к
        # хосту http/tcp (без точки, .local, .internal, внутренний адрес - только админ)
        host = (target or "").strip()
    internal = False
    for host in (host, resolver):
        if not host:
            continue
        cls = await net_guard.host_class(host)
        if cls == net_guard.FORBIDDEN:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Этот адрес проверять из панели нельзя: "
                                + net_guard.FORBIDDEN_TEXT)
        if cls == net_guard.INTERNAL and user.role != "admin":
            raise HTTPException(status.HTTP_403_FORBIDDEN, net_guard.ADMIN_ONLY_TEXT)
        internal |= cls == net_guard.INTERNAL
    return internal


# Changing any of these can change the request sent to an approved internal service.
_REQUEST_FIELDS = (
    "type", "target", "port", "dns_server", "dns_type", "method", "extra_paths",
    "auth_method", "auth_user", "auth_pass", "http_headers", "ignore_tls", "keyword_up", "keyword_down",
    "probe_local", "check_locations", "location_ids", "check_all_ips", "check_ssl", "check_domain",
    "parent_mode", "parent_server_id",
)
_REQUEST_COLUMNS = tuple(getattr(Check, field) for field in _REQUEST_FIELDS)


def _request_config(check: Check) -> tuple:
    return tuple(getattr(check, field) for field in _REQUEST_FIELDS)


def _request_edit_state(check: Check, config: tuple) -> tuple:
    return (*config, check.allow_internal_target, check.group_name, check.probe_server_id)


async def _validate_request_edit(check: Check, user, *, destination_changed: bool = False) -> None:
    # NULL is the legacy state and still permits internal requests at runtime.
    if destination_changed or (user.role != "admin" and check.allow_internal_target is not False):
        check.allow_internal_target = await _target_ok(check.type, check.target, check.dns_server, user)


async def _guard_request_edits(session: SessionDep, before: dict[int, tuple]) -> None:
    if not before:
        return
    matches = Check.id.in_(before)
    with session.no_autoflush:
        if session.get_bind().dialect.name == "sqlite":
            # Acquire the SQLite write lock before rereading the request configuration.
            await session.execute(sa_update(Check).where(matches).values(
                allow_internal_target=Check.allow_internal_target,
            ).execution_options(synchronize_session=False))
        rows = await session.execute(
            select(Check.id, *_REQUEST_COLUMNS, Check.allow_internal_target, Check.group_name, Check.probe_server_id)
            .where(matches).order_by(Check.id).with_for_update()
        )
    if {row[0]: tuple(row[1:]) for row in rows} != before:
        raise HTTPException(status.HTTP_409_CONFLICT, "Настройки проверки уже изменились. Обновите монитор и повторите правку")


def _one_probe_source(check: Check) -> None:
    """Проверять можно ИЛИ изнутри сервера, ИЛИ из локаций, но не одновременно.

    Это один вопрос — откуда смотреть на сайт, — и раньше он задавался двумя
    независимыми галочками в разных концах формы. Включённые вместе они бессмысленны:
    сайт, закрытый снаружи белым списком (ради чего и нужна проверка изнутри), из
    локаций не увидит никто, и монитор получал вечную «частичную доступность».
    """
    if check.probe_local:
        check.check_locations = False
    else:
        # Галочку сняли — привязка к ноде больше ничего не значит. Раньше она
        # оставалась, и агент продолжал проверять сайт, который уже проверяет панель.
        check.probe_server_id = None
        check.probe_bound_at = None


async def _clear_agent_probe_cache(session, check_id: int) -> None:
    """Старый ответ агента нельзя использовать для новой цели или источника проверки."""
    await session.execute(sa_delete(AgentProbe).where(AgentProbe.check_id == check_id))
    await session.execute(sa_delete(AgentPathProbe).where(AgentPathProbe.check_id == check_id))


async def _close_if_disabled(session, checks: list[Check]) -> None:
    """Выключенный монитор не проверяется, и открытый инцидент закрыть было бы
    некому: он висел вечно — «идёт сейчас» в карточке и «N откр. инцидентов» на
    главной у монитора, который никто не проверяет."""
    ids = [c.id for c in checks if not c.enabled]
    if not ids:
        return
    now = datetime.now(timezone.utc)
    for inc in await session.scalars(
        select(CheckIncident).where(
            CheckIncident.check_id.in_(ids), CheckIncident.ended_at.is_(None)
        )
    ):
        inc.ended_at = now


@router.get("/{check_id}", response_model=CheckOut)
async def get_check(check_id: int, user: CurrentUser, session: SessionDep) -> CheckOut:
    check = await _get_or_404(check_id, session, user)
    session.expunge_all()
    await _with_parents(session, user, [check])
    return _check_out(check, user)


@router.patch("/{check_id}", response_model=CheckOut)
async def update_check(
    check_id: int, body: CheckUpdate, user: CurrentUser, session: SessionDep
) -> CheckOut:
    check = await _get_or_404(check_id, session, user)
    old_type = check.type
    old_paths = list(check.extra_paths or [])
    old_dns = (check.target, check.dns_type, check.dns_server)
    old_local = _local_state(check)
    old_where = (check.type, check.target, check.dns_server)
    old_request = _request_config(check)
    before = _request_edit_state(check, old_request)
    old_port = check.port
    fields = body.model_dump(exclude_unset=True)
    if fields.get("alert_mutes") is not None:
        # список целиком: потолок - только у добавленных ключей (app/mute_limits.py)
        fields["alert_mutes"] = mute_limits.check_added(check.alert_mutes, fields["alert_mutes"])
    _keep_masked(check, fields)
    # перенос монитора в чужую группу: алерты уходили бы ее получателям, а создавать там нельзя
    if "group_name" in fields and fields["group_name"] != check.group_name and (
            not group_allowed(user, fields["group_name"], "sites")):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Группа недоступна для этой учётной записи")
    moved_from = _probe_place(check)
    for field, value in fields.items():
        setattr(check, field, value)
    _drop_secrets_if_moved(check, moved_from, fields)
    _local_probe_ok(check, user, old_local)
    _push_defaults(check)
    _dns_defaults(check)
    port_changed = check.type in ("tcp_port", "cert") and check.port != old_port
    request_changed = _request_config(check) != old_request
    if request_changed:
        await _validate_request_edit(check, user, destination_changed=(
            (check.type, check.target, check.dns_server) != old_where or port_changed
        ))
    await _parent_check(check, session, user)
    if request_changed:
        await _guard_request_edits(session, {check.id: before})
    if check.target != old_dns[0] and check.tamper_state:
        # другой адрес - другая страница: база признаков взлома от старой не годится
        check.tamper_state = None
        check.tamper_sent = None
    if check.type == "dns" and (check.target, check.dns_type, check.dns_server) != old_dns:
        # спрашиваем другое - старый запомненный ответ к нему не относится
        check.dns_baseline = None
        check.dns_last = None
    new_paths = list(check.extra_paths or [])
    if new_paths != old_paths:
        # a new path of a local monitor has no agent result yet: waiting, not down
        check.paths_changed_at = datetime.now(timezone.utc)
        gone = [x for x in old_paths if x not in new_paths]
        if gone:
            await session.execute(sa_delete(AgentPathProbe).where(
                AgentPathProbe.check_id == check.id, AgentPathProbe.path.in_(gone)
            ))
        if not new_paths:
            check.last_path_results = None
    if old_type != check.type or _host_of(check) != _host_of_raw(old_local[1]) or (
        old_local[0] and not check.probe_local
    ):
        await _clear_agent_probe_cache(session, check.id)
        check.last_inside = None
        check.last_path_results = None
    if check.probe_local and old_local[0] and (
        old_type != check.type or _host_of(check) != _host_of_raw(old_local[1])
    ):
        # другой хост - привязку к ноде ищем заново, старая нода этот домен могла и не держать
        check.probe_server_id = None
        check.probe_bound_at = None
    _one_probe_source(check)
    await _close_if_disabled(session, [check])
    await session.commit()
    await session.refresh(check)
    await audit.record(session, user.username, "check_update", check.name)
    await _with_parents(session, user, [check])
    return _check_out(check, user)


@router.post("/{check_id}/snooze", response_model=CheckOut)
async def snooze_check(
    check_id: int, body: SnoozeIn, user: CurrentUser, session: SessionDep
) -> CheckOut:
    """Быстро приглушить алерты монитора на N часов (0 = снять)."""
    check = await _get_or_404(check_id, session, user)
    check.snooze_until = (
        datetime.now(timezone.utc) + timedelta(hours=body.hours) if body.hours > 0 else None
    )
    await session.commit()
    await session.refresh(check)
    await audit.record(
        session, user.username, "check_snooze", check.name, f"{body.hours}ч"
    )
    return _check_out(check, user)


@router.post("/{check_id}/expiry-snooze", response_model=CheckOut)
async def expiry_snooze_check(
    check_id: int, body: ExpirySnoozeIn, user: CurrentUser, session: SessionDep
) -> CheckOut:
    """Срок сайта: "напомнить за 7/1 дней", "не следить" или вернуть (app/expiry_snooze.py).

    Срок домена один на весь домен, поэтому отметка ставится всем мониторам на нем: иначе
    пункт с главной не ушел бы, а напоминание пришло бы по соседнему монитору."""
    check = await _get_or_404(check_id, session, user)
    now = datetime.now(timezone.utc)
    days = check.domain_days if body.kind == "domain" else check.ssl_days
    if body.mode is not None and body.mode > 0 and (days is None or days <= body.mode):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"До конца срока уже не больше {body.mode} дн.")
    rows = [check]
    what = check.name
    if body.kind == "domain":
        what = zone = checks_exec._registrable_domain(check.target or check.name or "")
        for c in await session.scalars(select(Check).where(Check.check_domain.is_(True), Check.id != check.id)):
            if group_allowed(user, c.group_name, "sites") and                     checks_exec._registrable_domain(c.target or c.name or "") == zone:
                rows.append(c)
    for c in rows:
        cur = dict(c.expiry_snooze or {})
        if body.mode is None:
            cur.pop(body.kind, None)
        else:
            cur[body.kind] = expiry_snooze.entry(
                body.mode, c.domain_days if body.kind == "domain" else c.ssl_days, user.username, now)
        c.expiry_snooze = cur or None
    await session.commit()
    await session.refresh(check)
    kind = "домен" if body.kind == "domain" else "сертификат"
    await audit.record(
        session, user.username,
        "expiry_watch" if body.mode is None else "expiry_snooze",
        what, f"{kind}: {expiry_snooze.label(body.mode)}" if body.mode is not None else kind,
    )
    return _check_out(check, user)


@router.delete("/{check_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_check(
    check_id: int, user: CurrentUser, session: SessionDep
) -> None:
    check = await _get_or_404(check_id, session, user)
    name = check.name
    await session.execute(
        sa_delete(CheckSample).where(CheckSample.check_id == check_id)
    )
    await session.execute(
        sa_delete(CheckIncident).where(CheckIncident.check_id == check_id)
    )
    await session.execute(
        sa_delete(LocationResult).where(LocationResult.check_id == check_id)
    )
    await session.execute(
        sa_delete(LocationSample).where(LocationSample.check_id == check_id)
    )
    await session.execute(
        sa_delete(CheckIpSample).where(CheckIpSample.check_id == check_id)
    )
    await session.execute(sa_delete(AgentProbe).where(AgentProbe.check_id == check_id))
    await session.execute(sa_delete(AgentPathProbe).where(AgentPathProbe.check_id == check_id))
    await session.execute(sa_delete(ProbeRequest).where(ProbeRequest.check_id == check_id))
    windows_gone = await maint.forget(session, checks=(check_id,))
    await session.delete(check)
    await session.commit()
    await audit.record(session, user.username, "check_delete", name, maint.forgotten(windows_gone))


@router.post("/{check_id}/run", response_model=CheckRunOut)
async def run_check_now(
    check_id: int,
    user: CurrentUser,
    session: SessionDep,
    request: Request,
    background: BackgroundTasks,
) -> CheckRunOut:
    """«Проверить сейчас» — проверка тем же путём, каким монитор проверяется всегда.

    Сайт, который проверяет агент на ноде, проверяем через агента: из панели его либо
    не видно, либо видно не то (панель в белом списке, а изнутри сайт сломан)."""
    check = await _get_or_404(check_id, session, user)
    if probe_scope.uses_agent(check):
        return await _run_via_agent(check, user, session, request, background)
    # «Проверить сейчас» должно проверять СЕЙЧАС — в том числе срок домена и
    # сертификата, которые обычно берутся из кэша (регистратуры не любят частых
    # запросов). Иначе после оплаты домена панель ещё часами пишет «истёк».
    checks_exec.forget_domain(check.target)
    outcome, now, pending = await _execute_and_store(session, check)
    info = await checks_exec.probe_expiry(check)
    if info.domain_days is not None:
        check.domain_days = info.domain_days
        check.domain_message = info.domain_message[:256]
    if info.ssl_days is not None:
        check.ssl_days = info.ssl_days
        check.ssl_message = info.ssl_message[:256]
    if info.domain_days is not None or info.ssl_days is not None:
        check.expiry_checked_at = datetime.now(timezone.utc)
        expiry_snooze.sync(check)  # оплатили и жмут "проверить": отложка продленного снимается
        await session.commit()
        await session.refresh(check)
    background.add_task(send_alerts_soon, request.app.state.session_factory, pending, now)
    return _run_out(
        check, user,
        run_status=outcome.status, run_message=outcome.message[:512],
        run_latency_ms=outcome.latency_ms, run_at=now, run_source="panel",
    )


async def _run_via_agent(check, user, session, request, background) -> CheckRunOut:
    now = datetime.now(timezone.utc)
    if check.type != "http":
        # агент изнутри умеет только HTTP-запрос к своему веб-серверу
        return _run_out(
            check, user, run_source="agent",
            run_error="проверка изнутри сервера бывает только у HTTP-мониторов — "
                      "переключите этот монитор на проверку из панели",
        )
    srv = await session.get(Server, check.probe_server_id) if check.probe_server_id else None
    if srv is not None and not group_allowed(user, srv.group_name):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Сервер проверки не найден")
    if srv is not None and not probe_scope.server_allowed(check, srv):
        return _run_out(check, user, run_source="agent", run_error="Доверенный сервер еще не назначен для проверки")
    if srv is None:
        # Ни одна нода не держит этот домен — это и есть честный ответ проверки.
        outcome = checks_exec.outcome_from_agent(check, None, now, check.degraded_ms)
        pending: list = []
        await record_outcome(session, check, outcome, now, pending, manual=True)
        await session.commit()
        await session.refresh(check)
        return _run_out(
            check, user, run_status=outcome.status, run_message=outcome.message[:512],
            run_at=now, run_source="agent",
        )
    base = {"probe_server_name": srv.name, "run_source": "agent", "run_server": srv.name}
    if not seen_online(srv, now):
        return _run_out(
            check, user, **base,
            run_error=f"сервер {srv.name} не на связи — проверить сайт изнутри сейчас "
                      "некому. Статус монитора не менялся.",
        )
    req = await session.scalar(
        select(ProbeRequest)
        .where(
            ProbeRequest.check_id == check.id,
            ProbeRequest.server_id == srv.id,
            ProbeRequest.url == "",
            ProbeRequest.kind == "",
            ProbeRequest.ts.is_(None),
            ProbeRequest.created_at
            >= now - timedelta(seconds=manual_probe.deadline_seconds(check)),
        )
        .order_by(ProbeRequest.id.desc())
        .limit(1)
    )
    if req is None:  # повторное нажатие, пока ждём ответ, нового задания не плодит
        req = ProbeRequest(check_id=check.id, server_id=srv.id, created_at=now)
        session.add(req)
        # the paths go in the same press: the verdict waits for all of them (manual_probe._finish_batch)
        for path in checks_exec.extra_paths_of(check):
            session.add(ProbeRequest(check_id=check.id, server_id=srv.id, url=path, created_at=now))
    srv.probe_pending_at = now
    await session.commit()
    await session.refresh(check)
    return _run_out(
        check, user, **base, run_pending=req.id, run_fast=manual_probe.fast_agent(srv),
    )


@router.get("/{check_id}/run/{request_id}", response_model=CheckRunOut)
async def run_check_result(
    check_id: int, request_id: int, user: CurrentUser, session: SessionDep
) -> CheckRunOut:
    """Итог ручной проверки через агента: ждём, готово или «проверить не удалось»."""
    check = await _get_or_404(check_id, session, user)
    req = await session.get(ProbeRequest, request_id)
    if req is None or req.check_id != check.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Проверка не найдена")
    srv = await session.get(Server, req.server_id)
    if srv is not None and not group_allowed(user, srv.group_name):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Проверка не найдена")
    name = srv.name if srv else ""
    base = {"probe_server_name": name or None, "run_source": "agent", "run_server": name}
    if req.ts is not None and not req.status and await manual_probe.batch_waiting(session, req):
        # the main address answered, the paths of the monitor are still being checked
        waited = (datetime.now(timezone.utc) - _aware(req.created_at)).total_seconds()
        if waited > manual_probe.deadline_seconds(check):
            return _run_out(
                check, user, **base,
                run_error=f"агент на сервере {name} не прислал ответ по дополнительным путям "
                          f"за {int(waited)} с — проверка не выполнена. Статус монитора не менялся.",
            )
        return _run_out(
            check, user, **base, run_pending=req.id, run_fast=manual_probe.fast_agent(srv),
        )
    if req.ts is not None:
        if not req.status:
            return _run_out(
                check, user, **base,
                run_error="пока шла проверка, монитор перестали проверять с этого "
                          "сервера — ответ не засчитан",
            )
        return _run_out(
            check, user, **base,
            run_status=req.status, run_message=req.message,
            run_latency_ms=None if req.error else req.latency_ms, run_at=req.ts,
        )
    now = datetime.now(timezone.utc)
    waited = (now - _aware(req.created_at)).total_seconds()
    if waited > manual_probe.deadline_seconds(check):
        return _run_out(
            check, user, **base,
            run_error=f"агент на сервере {name} не прислал ответ за {int(waited)} с — "
                      "проверка не выполнена. Статус монитора не менялся.",
        )
    return _run_out(
        check, user, **base, run_pending=req.id, run_fast=manual_probe.fast_agent(srv),
    )


def _bin_step(hours: float, interval: int) -> int:
    """Ширина бина: не уже интервала проверок и не больше ~300 точек на окно."""
    return max(interval, int(hours * 3600 // 300), 1)


def _bin_samples(samples, hours: float, interval: int) -> list[CheckSampleOut]:
    """Бинирует снимки по времени, чтобы payload графика оставался небольшим.
    В бакете: средняя latency/value и худший статус (для полосы статусов)."""
    step = _bin_step(hours, interval)
    buckets: dict[int, list] = {}
    for s in samples:
        b = int(s.ts.timestamp() // step) * step
        buckets.setdefault(b, []).append(s)
    points: list[CheckSampleOut] = []
    for b in sorted(buckets):
        grp = buckets[b]
        lats = [x.latency_ms for x in grp if x.latency_ms is not None]
        vals = [v for x in grp if (v := getattr(x, "value", None)) is not None]

        def avg(attr: str, grp=grp) -> int | None:
            got = [v for x in grp if (v := getattr(x, attr, None)) is not None]
            return round(sum(got) / len(got)) if got else None
        worst = "up"
        for x in grp:
            if x.status == "down":
                worst = "down"
                break
            if x.status == "degraded":
                worst = "degraded"
        points.append(
            CheckSampleOut(
                ts=datetime.fromtimestamp(b, timezone.utc),
                status=worst,
                latency_ms=round(sum(lats) / len(lats)) if lats else None,
                value=round(sum(vals) / len(vals), 1) if vals else None,
                message="",
                ph_dns=avg("ph_dns"),
                ph_connect=avg("ph_connect"),
                ph_tls=avg("ph_tls"),
                ph_wait=avg("ph_wait"),
            )
        )
    return points


@router.get("/{check_id}/history", response_model=CheckHistoryOut)
async def check_history(
    check_id: int,
    user: CurrentUser,
    session: SessionDep,
    hours: int = Query(default=24, ge=1, le=720),
    location_id: int | None = Query(default=None),
    ip: str | None = Query(default=None, max_length=64),  # график по конкретному IP
    # unix-секунды, произвольный диапазон (зум). Границы - не только смысл: 1e300 или inf
    # роняли datetime.fromtimestamp (OverflowError/OSError) в 500
    from_ts: float | None = Query(default=None, ge=0, le=4102444800),
    to_ts: float | None = Query(default=None, ge=0, le=4102444800),
) -> CheckHistoryOut:
    check = await _get_or_404(check_id, session, user)
    now = datetime.now(timezone.utc)
    if from_ts is not None and to_ts is not None and to_ts > from_ts:
        lo = datetime.fromtimestamp(from_ts, timezone.utc)
        hi = datetime.fromtimestamp(to_ts, timezone.utc)
        span_hours = max((to_ts - from_ts) / 3600, 0.02)
    else:
        lo, hi, span_hours = now - timedelta(hours=hours), now, float(hours)

    # конкретный IP (режим «все адреса») → его тайм-серия
    if ip:
        ip_samples = list(
            await session.scalars(
                select(CheckIpSample)
                .where(
                    CheckIpSample.check_id == check_id,
                    CheckIpSample.ip == ip,
                    CheckIpSample.ts >= lo,
                    CheckIpSample.ts <= hi,
                )
                .order_by(CheckIpSample.ts)
            )
        )
        return CheckHistoryOut(
            check_id=check_id,
            interval_seconds=check.interval_seconds,
            points=_bin_samples(ip_samples, span_hours, check.interval_seconds),
            step_seconds=_bin_step(span_hours, check.interval_seconds),
        )

    # прокси-локация → её тайм-серия; прямая/без параметра → основная проверка
    loc = await session.get(Location, location_id) if location_id else None
    if loc is not None and loc.url:
        samples = list(
            await session.scalars(
                select(LocationSample)
                .where(
                    LocationSample.check_id == check_id,
                    LocationSample.location_id == location_id,
                    LocationSample.ts >= lo,
                    LocationSample.ts <= hi,
                )
                .order_by(LocationSample.ts)
            )
        )
        interval = max(get_settings().location_probe_interval, 1)
        return CheckHistoryOut(
            check_id=check_id,
            interval_seconds=interval,
            points=_bin_samples(samples, span_hours, interval),
            step_seconds=_bin_step(span_hours, interval),
        )

    samples = list(
        await session.scalars(
            select(CheckSample)
            .where(
                CheckSample.check_id == check_id,
                CheckSample.ts >= lo,
                CheckSample.ts <= hi,
            )
            .order_by(CheckSample.ts)
        )
    )
    return CheckHistoryOut(
        check_id=check_id,
        interval_seconds=check.interval_seconds,
        points=_bin_samples(samples, span_hours, check.interval_seconds),
        step_seconds=_bin_step(span_hours, check.interval_seconds),
    )


@router.get("/{check_id}/locations", response_model=list[LocationResultOut])
async def check_locations(
    check_id: int, user: CurrentUser, session: SessionDep
) -> list[LocationResultOut]:
    check = await _get_or_404(check_id, session, user)
    enabled = list(
        await session.scalars(
            select(Location).where(Location.enabled.is_(True), Location.monitors.is_(True)).order_by(Location.id)
        )
    )
    locations = effective_locations(check, enabled)
    results = {
        r.location_id: r
        for r in await session.scalars(
            select(LocationResult).where(LocationResult.check_id == check_id)
        )
    }
    out: list[LocationResultOut] = []
    for loc in locations:
        if not loc.url:  # прямая локация = основная проверка панели
            out.append(
                LocationResultOut(
                    location_id=loc.id, name=loc.name, direct=True,
                    status=check.last_status, latency_ms=check.last_latency_ms,
                    message=check.last_message,
                    checked_at=check.last_checked_at or check.created_at,
                )
            )
            continue
        r = results.get(loc.id)
        if r is None:  # прокси ещё не проверялся
            out.append(
                LocationResultOut(
                    location_id=loc.id, name=loc.name, status="unknown",
                    latency_ms=None, message="", checked_at=check.created_at,
                )
            )
        else:
            out.append(
                LocationResultOut(
                    location_id=loc.id, name=loc.name, status=r.status,
                    latency_ms=r.latency_ms, message=r.message,
                    checked_at=r.checked_at,
                )
            )
    return out


@router.get("/{check_id}/log", response_model=list[CheckSampleOut])
async def check_log(
    check_id: int,
    user: CurrentUser,
    session: SessionDep,
    limit: int = Query(default=100, ge=1, le=500),
    failed: bool = Query(default=False),
) -> list[CheckSampleOut]:
    """Журнал проверок: сырые снимки с сообщениями (напр. «HTTP 403», «ReadTimeout»),
    новые сверху. failed=1 — только не-up (моменты недоступности/деградации)."""
    await _get_or_404(check_id, session, user)
    query = select(CheckSample).where(CheckSample.check_id == check_id)
    if failed:
        query = query.where(CheckSample.status != "up")
    query = query.order_by(CheckSample.ts.desc()).limit(limit)
    return [CheckSampleOut.model_validate(s) for s in await session.scalars(query)]


@router.get("/{check_id}/uptime", response_model=UptimeOut)
async def check_uptime(
    check_id: int, user: CurrentUser, session: SessionDep
) -> UptimeOut:
    await _get_or_404(check_id, session, user)
    now = datetime.now(timezone.utc)

    async def frac(hours: int) -> float | None:
        cutoff = now - timedelta(hours=hours)
        total, up = (
            await session.execute(
                select(
                    func.count(),
                    func.sum(case((CheckSample.status == "up", 1), else_=0)),
                ).where(
                    CheckSample.check_id == check_id, CheckSample.ts >= cutoff
                )
            )
        ).one()
        return round((up or 0) / total * 100, 2) if total else None

    return UptimeOut(day=await frac(24), week=await frac(168), month=await frac(720))
