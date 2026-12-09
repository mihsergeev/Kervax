from datetime import datetime, timezone
import json

from fastapi import APIRouter

from app import audit, retention, settings_store
from app.config import get_settings
from app.deps import AdminUser, SessionDep
from app.schemas import (
    AnsibleAccessOut,
    AnsibleNodesOut,
    AnsibleTokenIn,
    AnsibleTokenOut,
    RetentionConfig,
    RetentionOverview,
)
from app.security import generate_agent_token, hash_agent_token

router = APIRouter(prefix="/settings", tags=["settings"])


@router.get("/retention", response_model=RetentionConfig)
async def get_retention(_: AdminUser, session: SessionDep) -> RetentionConfig:
    ret = await settings_store.get_retention(session, get_settings())
    return RetentionConfig(**ret)


@router.get("/retention/overview", response_model=RetentionOverview)
async def retention_overview(_: AdminUser, session: SessionDep) -> RetentionOverview:
    """Сколько занимает база и из чего состоит: для окна "Хранение данных"."""
    return RetentionOverview(**await retention.overview(session, get_settings(), datetime.now(timezone.utc)))


@router.put("/retention", response_model=RetentionConfig)
async def put_retention(
    body: RetentionConfig, user: AdminUser, session: SessionDep
) -> RetentionConfig:
    await settings_store.set_retention(session, body.server_days, body.sample_days)
    await audit.record(session, user.username, "retention_config", "")
    ret = await settings_store.get_retention(session, get_settings())
    return RetentionConfig(**ret)


# Доступ ansible: он спрашивает у панели список нод (GET /api/ansible/servers) и сам
# собирает группы kervax / kervax_outdated. Так одна команда обновляет helper'ы на
# нодах всех панелей сразу, без копирования списка хостов из каждой.
@router.get("/ansible", response_model=AnsibleAccessOut)
async def get_ansible_access(_: AdminUser, session: SessionDep) -> AnsibleAccessOut:
    acc, _ = await settings_store.get_ansible_access(session)
    enabled = bool(acc.get("hash"))
    enroll = enabled and acc.get("enroll") is True
    return AnsibleAccessOut(enabled=enabled, enroll=enroll,
                            enroll_groups=(settings_store.ansible_enroll_groups(acc) or []) if enroll else [],
                            created_at=acc.get("created_at"), used_at=acc.get("used_at"))


@router.get("/ansible/nodes", response_model=AnsibleNodesOut)
async def ansible_nodes(_: AdminUser, session: SessionDep) -> AnsibleNodesOut:
    """Что ansible получит от панели (группы инвентаря) с подробностями - для окна Ansible.
    Работает и без токена: админ смотрит, что будет в инвентаре, еще до того, как его включит."""
    from app.api.ansible import nodes
    return AnsibleNodesOut(nodes=await nodes(session, datetime.now(timezone.utc)))


@router.post("/ansible", response_model=AnsibleTokenOut)
async def issue_ansible_token(
    user: AdminUser, session: SessionDep, body: AnsibleTokenIn | None = None
) -> AnsibleTokenOut:
    """Новый токен. Старый при этом перестает работать.

    enroll - право заводить серверы (POST /api/ansible/servers): плейбук создания ВМ сразу
    ставит на нее агент. Без явной галки токен только читает список нод, как раньше.
    enroll_groups - в какие группы такой токен заводит серверы, пусто - в любую. Без enroll
    группы не нужны и не хранятся."""
    enroll = bool(body and body.enroll)
    groups = list(body.enroll_groups) if body and enroll else []
    token = generate_agent_token()
    now = datetime.now(timezone.utc).isoformat()
    data = {"hash": hash_agent_token(token), "created_at": now, "enroll": enroll}
    if groups:
        data["enroll_groups"] = groups
    await settings_store.set_ansible_access(session, data)
    # в журнале видно, куда токен может заводить серверы
    detail = ("enroll groups=" + json.dumps(groups, ensure_ascii=False) if groups else "enroll") if enroll else ""
    await audit.record(session, user.username, "ansible_token_issue", "", detail)
    return AnsibleTokenOut(token=token, created_at=now, enroll=enroll, enroll_groups=groups)


@router.delete("/ansible", status_code=204)
async def revoke_ansible_token(user: AdminUser, session: SessionDep) -> None:
    await settings_store.set_ansible_access(session, None)
    await audit.record(session, user.username, "ansible_token_revoke", "")
