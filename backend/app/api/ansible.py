"""Список нод для инвентаря ansible.

Helper'ы на нодах выкатывает человек плейбуком kervax_helpers.yml: панель сама root-
скрипты не запускает (её взлом означал бы root на всем парке). Раньше хосты для
плейбука брались копированием из "Требует действий" каждой панели. Теперь плагин
инвентаря в репо ansible спрашивает их здесь, у всех панелей сразу.

Доступ - отдельным токеном (выпускает админ в настройках). Токен открывает этот список:
имена и адреса нод, без секретов и без управления. Если при выпуске админ включил право
"заводить серверы" (enroll), тем же токеном плейбук создания ВМ заводит в панели сервер и
получает команду установки агента (POST /servers): в любую группу или только в отмеченные
при выпуске (enroll_groups).
"""

from datetime import datetime, timezone
import hmac
import json
import time
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app import audit, docker_exposure, gre as gre_mod, probe_scope, settings_store
from app.api.servers import (
    _client_ip,
    _helper_advice,
    _install_cmd,
    _install_cmd_env,
    _is_online,
    _name_free,
    _name_taken,
    _out,
    _same_name,
    _windows_monitor_sha256,
    _write_agent_allowlist,
    enroll_server,
    helper_rollout,
    playbook_advice,
)
from app.collector import bsrv_extra, bsrv_restic_old
from app.config import get_settings
from app.deps import SessionDep
from app.models import Check, Server
from app.schemas import (
    AnsibleEnrollIn,
    AnsibleEnrollOut,
    AnsibleNodeOut,
    AnsibleServerOut,
    AnsibleServersOut,
    GreInstallOut,
    safe_hostname,
)
from app.security import generate_agent_token, hash_agent_token
from app.setup_scripts import current_setup_versions

router = APIRouter(prefix="/ansible", tags=["ansible"])


def _issues(rep: dict, now: datetime, mutes: list[str] | None = None) -> list[str]:
    """Что на ноде чинится плейбуком или командой, кроме helper'ов: группы kervax_docker_sock,
    kervax_proxy_old, kervax_restic_old. Старый прокси, который решили оставить как есть
    (mutes), в группу не идет: плейбук его не тронет."""
    out = []
    if docker_exposure.exposed(rep):
        out.append("docker_sock")
    if docker_exposure.old_live(rep, now.timestamp(), mutes):
        out.append("proxy_old")
    if bsrv_restic_old(rep):
        out.append("restic_old")
    return out


def node_of(s: Server, cur: dict[str, str], now: datetime) -> AnsibleNodeOut | None:
    """Нода, как ее видит инвентарь ansible, с подробностями для окна панели: что именно
    обновит плейбук и что за проблема в группах kervax_<проблема>. None - агент ни разу не
    прислал отчет, ставить helper'ы некуда."""
    rep = s.last_report or {}
    if not rep:
        return None
    advice = _helper_advice(s, cur)
    online = _is_online(s, now)
    issues = _issues(rep, now, s.alert_mutes) if online else []
    restic = bsrv_restic_old(rep) if "restic_old" in issues else ""
    return AnsibleNodeOut(
        id=s.id, name=s.name, hostname=safe_hostname(str(rep.get("hostname") or "")),
        ips=[ip for ip in dict.fromkeys([s.external_ip, s.agent_ip, s.local_ip]) if ip],
        online=online, enabled=bool(s.enabled),
        rollout=online and helper_rollout(s, advice),
        outdated=playbook_advice(advice), skip_kervax_updates=bool(s.skip_kervax_updates),
        watchdog_off=((rep.get("caps") or {}).get("watchdog") is False),
        issues=issues,
        sock=docker_exposure.exposed(rep) if "docker_sock" in issues else [],
        proxy_old=docker_exposure.old_live(rep, now.timestamp(), s.alert_mutes) if "proxy_old" in issues else [],
        restic=restic,
        restic_target=str(bsrv_extra(rep).get("restic_target") or "") if restic else "",
    )


async def nodes(session, now: datetime) -> list[AnsibleNodeOut]:
    cur = current_setup_versions()
    out = []
    for s in await session.scalars(select(Server).order_by(Server.name)):
        n = node_of(s, cur, now)
        if n is not None:
            out.append(n)
    return out


# Актор в журнале действий для серверов, заведенных токеном ansible: учетки за ним нет
ENROLL_ACTOR = "ansible-token"


def _unauthorized() -> HTTPException:
    return HTTPException(401, "Токен ansible не подошел или доступ выключен")


async def _access(request: Request, session: SessionDep) -> tuple[dict, str]:
    """Доступ по Bearer-токену ansible: сохраненная запись и ее сырое значение для отметки
    использования (сравнение-и-замена). Хеш сравнивается за постоянное время. Зависимостью, а
    не в теле обработчика: чужой токен получает 401 раньше, чем проверка полей тела (422).
    Тело, которое не разбирается как JSON, FastAPI отбивает еще до зависимостей - 422 и без токена."""
    auth = request.headers.get("authorization", "")
    token = auth[7:].strip() if auth[:7].lower() == "bearer " else ""
    acc, raw = await settings_store.get_ansible_access(session)
    want = acc.get("hash") or ""
    if not token or not raw or not want or not hmac.compare_digest(hash_agent_token(token), want):
        raise _unauthorized()
    return acc, raw


AnsibleAccess = Annotated[tuple[dict, str], Depends(_access)]


# Отказ токену ansible по группе - событие безопасности: токен пробует завести сервер туда, куда
# ему не разрешено. В журнал - не чаще раза в _REFUSED_EVERY с на адрес клиента и группу: плейбук
# в цикле или подобранный токен не засыпают журнал одинаковыми строками
_REFUSED_EVERY = 60.0
_REFUSED_MAX = 1000
_refused_at: dict[tuple[str, str], float] = {}


def _refusal_is_new(ip: str, group: str, now: float) -> bool:
    key = (ip, group)
    if now - _refused_at.get(key, -_REFUSED_EVERY) < _REFUSED_EVERY:
        return False
    if len(_refused_at) >= _REFUSED_MAX:
        for k in [k for k, t in _refused_at.items() if now - t >= _REFUSED_EVERY] or list(_refused_at):
            del _refused_at[k]
    _refused_at[key] = now
    return True


_ENROLL_OFF = ("Этот токен ansible только читает список нод. Чтобы заводить серверы, "
               "выпустите в окне Ansible новый токен с правом заводить серверы")

GRE_NEEDS_IP = ("Для GRE нужен публичный IPv4 сервера в agent_ip: туннель до панели ведется на этот адрес, "
                "а за частным адресом или CGNAT стоит NAT, и GRE его не проходит")

RESUME_REPORTED = ("Сервер {name} уже есть в панели, и его агент уже выходил на связь: resume продолжает "
                   "только установку, агент которой ни разу не отчитывался. Если агент на ноде уже стоит, "
                   "ставить его заново не нужно; перевыпустить токен подключенного агента может только "
                   "администратор в окне сервера")

RESUME_SITE_SECRETS = ("К серверу {name} привязаны проверки сайтов с секретами через агент: токен этому "
                       "серверу перевыпускает только администратор в окне сервера")

# попыток завести или продолжить сервер с GRE, если ту же /30 только что взял другой сервер
_GRE_TRIES = 5


def _group_refused(allowed: list[str], group: str, own: bool = True) -> str:
    """own=False - группа чужого сервера (GET /servers/{id}/gre): ее не называем."""
    if not allowed:
        return "Запись токена ansible испорчена: выпустите в окне Ansible новый токен"
    if not own:
        return (f"Этот токен ansible заводит серверы только в группы: {', '.join(allowed)}. "
                "Этот сервер не в них")
    which = "Сервер без группы он не заводит" if not group else f"Группы «{group}» среди них нет"
    return (f"Этот токен ansible заводит серверы только в группы: {', '.join(allowed)}. {which}. "
            "Укажите в group_name одну из них или выпустите в окне Ansible токен с нужными группами")


@router.get("/servers", response_model=AnsibleServersOut)
async def ansible_servers(access: AnsibleAccess, session: SessionDep) -> AnsibleServersOut:
    acc, raw = access
    unauthorized = _unauthorized()

    now = datetime.now(timezone.utc)
    out = [AnsibleServerOut(name=n.name, hostname=n.hostname, ips=n.ips, online=n.online, enabled=n.enabled,
                            rollout=n.rollout, outdated=[a.name for a in n.outdated], issues=n.issues)
           for n in await nodes(session, now)]
    if not await settings_store.mark_ansible_used(session, acc, raw, datetime.now(timezone.utc).isoformat()):
        raise unauthorized
    return AnsibleServersOut(version=get_settings().version, servers=out)


@router.post("/servers", response_model=AnsibleEnrollOut, status_code=status.HTTP_201_CREATED)
async def ansible_enroll(
    body: AnsibleEnrollIn, access: AnsibleAccess, request: Request, response: Response, session: SessionDep
) -> AnsibleEnrollOut:
    """Плейбук создания ВМ заводит сервер и сразу ставит на нее агент: то же, что окно "Добавить
    сервер", но токеном ansible с правом enroll.

    install_cmd_env берет токен агента из переменной KERVAX_TOKEN оболочки. Роль ansible
    выставляет ее из stdin модуля (read -r KERVAX_TOKEN) или из файла 0600, а не через
    environment: - его ansible вписывает префиксом в /bin/sh -c, и токен виден в ps, в логе sudo
    и в -vvv. Ответ содержит token и install_cmd с токеном: задаче uri, которая его получает, и
    задаче установки нужен no_log.

    gre - сразу включить серверу GRE до панели на agent_ip, как кнопка "Включить GRE" в окне
    установки (нода за DPI, который замораживает соединение с панелью). В ответе gre: пока хост
    панели не поднял свою сторону туннеля (state не ready), роль спрашивает GET /servers/{id}/gre
    и потом ставит агента командой gre.cmd && KERVAX_CONNECT=gre.connect install_cmd_env.

    resume - установку оборвали (сервер заведен, агент ни разу не отчитался): серверу с этим именем
    в той же группе новый токен агента (200, resumed), а не 409. Прежний токен перестает действовать."""
    acc, raw = access
    if acc.get("enroll") is not True:
        raise HTTPException(status.HTTP_403_FORBIDDEN, _ENROLL_OFF)
    body.group_name = body.group_name or ""
    # Токен с группами заводит серверы только в них (и новую группу - только из списка). Имя
    # сравнивается точно, как группа учетки в окне "Добавить сервер" (deps.group_allowed).
    # До отметки использования: отказ не запирает и не трогает запись токена
    allowed = settings_store.ansible_enroll_groups(acc)
    if allowed is None or (allowed and body.group_name not in allowed):
        ip = _client_ip(request) or "-"
        if _refusal_is_new(ip, body.group_name, time.monotonic()):
            await audit.record(session, ENROLL_ACTOR, "ansible_enroll_refused", body.name.strip(),
                               f"ip={ip} group={json.dumps(body.group_name, ensure_ascii=False)}"
                               + (" broken_token_record" if allowed is None else ""))
        raise HTTPException(status.HTTP_403_FORBIDDEN, _group_refused(allowed or [], body.group_name))
    # GRE ведется на agent_ip: без публичного IPv4 - отказ до отметки токена, ничего не заведено
    if body.gre and not gre_mod.is_public(body.agent_ip):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, GRE_NEEDS_IP)
    # В журнале - откуда пришел запрос и какой адрес открыт в фаерволе панели, без секретов
    detail = f"ip={_client_ip(request) or '-'} agent_ip={body.agent_ip or '-'}"

    async def gre_on(server: Server) -> None:
        try:
            await gre_mod.switch_on(session, server, body.agent_ip)
        except ValueError as e:  # в пуле не осталось свободных /30
            raise HTTPException(status.HTTP_400_BAD_REQUEST, str(e)) from e

    for attempt in range(_GRE_TRIES):
        # Отметка использования запирает запись токена (SELECT FOR UPDATE) в той же транзакции, что
        # и новый сервер (или новый токен агента при resume): токен отозвали или перевыпустили, пока
        # шел запрос, - сервер не заводится. На PostgreSQL строка заперта до коммита: отзыв ждет
        # его, а параллельные задачи ansible проверяют имя по очереди и не заводят один сервер дважды
        used = datetime.now(timezone.utc).isoformat()
        if not await settings_store.mark_ansible_used(session, acc, raw, used, commit=False):
            await session.rollback()
            raise _unauthorized()
        try:
            # resume: строка сервера тоже заперта до коммита - параллельные запросы выдают токены по
            # очереди, и каждый видит отчет агента, если тот успел прийти
            dup = await _same_name(session, body.name, lock=True) if body.resume else None
            if dup is not None:
                gre_was, peer_was = dup.gre_enabled, gre_mod.peer_of(dup)
                server, token = dup, await _resume(session, dup, body, gre_on)
            else:
                await _name_free(session, body.name)
                gre_was, peer_was = False, ""
                # Токен агента без учетки за ним (token_site_groups=[]): проверки сайтов с секретами
                # (заголовки, basic auth, query) и локальную привязку WordPress (webfiles._local_wp)
                # этот агент не получит, пока админ не перевыпустит ему токен (как токен учетки без
                # сайтов). GRE включается в той же транзакции, что заводит сервер
                server, token = await enroll_server(session, body, ENROLL_ACTOR, [], detail,
                                                    before_commit=gre_on if body.gre else None)
        except HTTPException:
            await session.rollback()
            raise
        except IntegrityError as e:
            # ту же /30 только что взял другой сервер: все заново, с отметки токена - выделится следующая
            await session.rollback()
            if not body.gre:
                raise
            if attempt + 1 < _GRE_TRIES:
                continue
            raise HTTPException(status.HTTP_409_CONFLICT,
                                "Сеть туннеля GRE раз за разом занимали другие серверы, повторите запрос") from e
        break
    if dup is not None:
        await _write_agent_allowlist(session)
        await audit.record(session, ENROLL_ACTOR, "server_rotate", server.name, detail + " resume")
        response.status_code = status.HTTP_200_OK
    await gre_mod.announce(session, server, ENROLL_ACTOR, gre_was, peer_was)
    return AnsibleEnrollOut(
        server=_out(server, datetime.now(timezone.utc)),
        token=token,
        install_cmd=_install_cmd(token),
        install_cmd_env=_install_cmd_env(),
        windows_sha256=_windows_monitor_sha256(),
        resumed=dup is not None,
        gre=GreInstallOut(**gre_mod.install_view(server)) if body.gre else None,
    )


async def _resume(session, dup: Server, body: AnsibleEnrollIn, gre_on) -> str:
    """resume: серверу, установку на который оборвали, новый токен агента (как rotate_token), адреса
    и GRE из запроса. Коммитит и возвращает сырой токен. Отказ - HTTPException до изменений."""
    # Группа - та, что в запросе (ее токену уже разрешили): сервер другой группы этот токен не
    # продолжает и узнает о нем не больше, чем из обычного 409 на занятое имя
    if (dup.group_name or "") != body.group_name:
        raise _name_taken(dup)
    # Как для не-админа в rotate_token: новый токен заменяет агента целиком и забирает его команды,
    # поэтому подключенному агенту его выдает только админ в окне сервера
    if dup.first_report_at is not None or dup.last_seen is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, RESUME_REPORTED.format(name=dup.name))
    # Токен без учетки (token_site_groups=[]) не получает проверок сайтов с секретами: привязанные к
    # серверу такие проверки rotate_token не дает отнять тому, у кого нет прав на их группы
    checks = await session.scalars(select(Check).where(
        Check.type == "http", Check.probe_local.is_(True), Check.parent_mode == "server",
        Check.parent_server_id == dup.id))
    if any(probe_scope.requires_trusted_server(c) for c in checks):
        raise HTTPException(status.HTTP_409_CONFLICT, RESUME_SITE_SECRETS.format(name=dup.name))
    token = generate_agent_token()
    dup.token_hash = hash_agent_token(token)
    dup.token_site_groups = []
    dup.agent_ip = body.agent_ip
    dup.agent_source_ips = body.agent_source_ips
    if body.gre:
        await gre_on(dup)
    elif dup.gre_enabled:
        dup.gre_enabled = False
    await session.commit()
    return token


@router.get("/servers/{server_id}/gre", response_model=GreInstallOut)
async def ansible_gre(server_id: int, access: AnsibleAccess, session: SessionDep) -> GreInstallOut:
    """Роль ansible после POST /servers с gre: поднял ли хост панели свою сторону туннеля к ноде
    (state ready - в ответе cmd и connect для команды установки). Спрашивает раз в несколько
    секунд. Доступ как у POST: право enroll и группа сервера среди разрешенных токену."""
    acc, raw = access
    if acc.get("enroll") is not True:
        raise HTTPException(status.HTTP_403_FORBIDDEN, _ENROLL_OFF)
    server = await session.get(Server, server_id)
    if server is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Сервер не найден")
    allowed = settings_store.ansible_enroll_groups(acc)
    group = server.group_name or ""
    if allowed is None or (allowed and group not in allowed):
        raise HTTPException(status.HTTP_403_FORBIDDEN, _group_refused(allowed or [], group, own=False))
    out = GreInstallOut(**gre_mod.install_view(server))
    if not await settings_store.mark_ansible_used(session, acc, raw, datetime.now(timezone.utc).isoformat()):
        raise _unauthorized()
    return out
