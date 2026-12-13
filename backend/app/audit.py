"""Журнал действий: запись событий в audit_log."""

import re
from datetime import timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app import api_token, impersonate
from app.models import AuditLog, Server
from app.schemas import AuditEntryOut

# Действия с контейнером, подом или бэкапом сервера пишут в подробности srv=N: имя сервера
# могут сменить, номер - нет. Показывать надо имя, а не номер.
SRV_REF = re.compile(r"srv=(\d+)")


def actor(username: str) -> tuple[str, str]:
    a = impersonate.acting()
    if a is not None and username == a.target:
        return a.admin, a.target
    return username, ""


async def record(
    session: AsyncSession,
    username: str,
    action: str,
    target: str = "",
    detail: str = "",
    *,
    required: bool = False,
) -> None:
    """Пишет запись в журнал и завершает текущую транзакцию.

    Во время входа админа под чужой учеткой (app/impersonate.py) запись от имени пользователя
    уходит на самого админа с пометкой as_user. Запись от имени учетки, пришедшей по API-токену
    (app/api_token.py), помечается именем и номером токена (via_api, "имя#номер"). С required ошибка записи видна
    вызывающему коду."""
    tok = api_token.using()
    via_api = tok.label if tok is not None and tok.username == username else ""
    username, as_user = actor(username)
    try:
        session.add(
            AuditLog(
                username=username or "",
                action=action,
                target=str(target)[:255],
                detail=str(detail)[:2000],
                as_user=as_user,
                via_api=via_api[:64],
            )
        )
        await session.commit()
    except Exception:  # noqa: BLE001 — большинство операций используют best-effort журнал
        await session.rollback()
        if required:
            raise


async def readable(session: AsyncSession, rows: list[AuditLog]) -> list[AuditEntryOut]:
    """Записи журнала для показа: srv=N - текущее имя сервера (удаленного - #N), время с поясом
    (SQLite отдает его без пояса, пишется оно в UTC)."""
    ids = {int(m.group(1)) for r in rows if (m := SRV_REF.fullmatch(r.detail or ""))}
    names: dict[int, str] = {}
    if ids:
        names = dict((await session.execute(select(Server.id, Server.name).where(Server.id.in_(ids)))).all())
    out = []
    for r in rows:
        e = AuditEntryOut.model_validate(r)
        upd: dict = {}
        if e.ts.tzinfo is None:
            upd["ts"] = e.ts.replace(tzinfo=timezone.utc)
        if m := SRV_REF.fullmatch(e.detail):
            upd["detail"] = names.get(int(m.group(1)), f"#{m.group(1)}")
        out.append(e.model_copy(update=upd) if upd else e)
    return out
