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

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import select

from app import audit, docker_exposure, settings_store
from app.api.servers import (
    _client_ip,
    _helper_advice,
    _install_cmd,
    _install_cmd_env,
    _is_online,
    _name_free,
    _out,
    _windows_monitor_sha256,
    enroll_server,
    helper_rollout,
    playbook_advice,
)
from app.collector import bsrv_extra, bsrv_restic_old
from app.config import get_settings
from app.deps import SessionDep
from app.models import Server
from app.schemas import (
    AnsibleEnrollIn,
    AnsibleEnrollOut,
    AnsibleNodeOut,
    AnsibleServerOut,
    AnsibleServersOut,
    safe_hostname,
)
from app.security import hash_agent_token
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


def _group_refused(allowed: list[str], group: str) -> str:
    if not allowed:
        return "Запись токена ansible испорчена: выпустите в окне Ansible новый токен"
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
    body: AnsibleEnrollIn, access: AnsibleAccess, request: Request, session: SessionDep
) -> AnsibleEnrollOut:
    """Плейбук создания ВМ заводит сервер и сразу ставит на нее агент: то же, что окно "Добавить
    сервер", но токеном ansible с правом enroll.

    install_cmd_env берет токен агента из переменной KERVAX_TOKEN оболочки. Роль ansible
    выставляет ее из stdin модуля (read -r KERVAX_TOKEN) или из файла 0600, а не через
    environment: - его ansible вписывает префиксом в /bin/sh -c, и токен виден в ps, в логе sudo
    и в -vvv. Ответ содержит token и install_cmd с токеном: задаче uri, которая его получает, и
    задаче установки нужен no_log."""
    acc, raw = access
    if acc.get("enroll") is not True:
        raise HTTPException(status.HTTP_403_FORBIDDEN,
                            "Этот токен ansible только читает список нод. Чтобы заводить серверы, "
                            "выпустите в окне Ansible новый токен с правом заводить серверы")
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
    # Отметка использования запирает запись токена (SELECT FOR UPDATE) в той же транзакции, что и
    # новый сервер: токен отозвали или перевыпустили, пока шел запрос, - сервер не заводится. На
    # PostgreSQL строка заперта до коммита: отзыв ждет его, а параллельные задачи ansible
    # проверяют имя по очереди и не заводят один сервер дважды
    used = datetime.now(timezone.utc).isoformat()
    if not await settings_store.mark_ansible_used(session, acc, raw, used, commit=False):
        await session.rollback()
        raise _unauthorized()
    try:
        await _name_free(session, body.name)
    except HTTPException:
        await session.rollback()
        raise
    # Токен агента без учетки за ним (token_site_groups=[]): проверки сайтов с секретами
    # (заголовки, basic auth, query) и локальную привязку WordPress (webfiles._local_wp) этот
    # агент не получит, пока админ не перевыпустит ему токен (как токен учетки без сайтов).
    # В журнале - откуда пришел запрос и какой адрес открыт в фаерволе панели, без секретов
    detail = f"ip={_client_ip(request) or '-'} agent_ip={body.agent_ip or '-'}"
    server, token = await enroll_server(session, body, ENROLL_ACTOR, [], detail)
    return AnsibleEnrollOut(
        server=_out(server, datetime.now(timezone.utc)),
        token=token,
        install_cmd=_install_cmd(token),
        install_cmd_env=_install_cmd_env(),
        windows_sha256=_windows_monitor_sha256(),
    )
