"""Запись заметки к серверу или монитору (PUT .../note).

Два админа или две вкладки правят одну заметку: последний молча затирал чужую правку. Клиент
шлет expected_note_at - время заметки, которую он видел при открытии правки (null - заметки не
было). Запись идет одним UPDATE ... WHERE note_at IS NOT DISTINCT FROM :expected: на PostgreSQL
второй параллельный UPDATE ждет блокировку строки и перечитывает условие по новой версии, на
SQLite записи идут по одной. Не совпало - 409 с нынешней заметкой, ничего не записано. Клиент без
поля (старый фронт, скрипт через API) пишет как раньше, без условия."""
from datetime import datetime, timezone

from fastapi import HTTPException, status
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from sqlalchemy import select, update

from app.models import Check, Server
from app.schemas import NoteIn

NOTE_CHANGED = "Заметку за это время изменили в другом месте"


def _utc(at: datetime | None) -> datetime | None:
    """Время из запроса к виду, в котором оно лежит в базе: UTC (SQLite сравнивает строки)."""
    if at is None:
        return None
    return at.replace(tzinfo=timezone.utc) if at.tzinfo is None else at.astimezone(timezone.utc)


async def write_note(session, obj: Server | Check, body: NoteIn, username: str) -> JSONResponse | None:
    """Записать заметку. None - записана (obj перечитан), JSONResponse 409 - ее изменили."""
    model, oid = type(obj), obj.id  # после rollback obj устарел, id читаем заранее
    text = body.text.strip()
    stmt = update(model).where(model.id == oid).values(
        note=text, note_by=username if text else "",
        note_at=datetime.now(timezone.utc) if text else None,
    )
    if "expected_note_at" in body.model_fields_set:
        stmt = stmt.where(model.note_at.is_not_distinct_from(_utc(body.expected_note_at)))
    res = await session.execute(stmt.execution_options(synchronize_session=False))
    if res.rowcount == 1:
        await session.commit()
        await session.refresh(obj)
        return None
    await session.rollback()
    row = (await session.execute(
        select(model.note, model.note_by, model.note_at).where(model.id == oid))).one_or_none()
    if row is None:
        what = "Сервер не найден" if model is Server else "Монитор не найден"
        raise HTTPException(status.HTTP_404_NOT_FOUND, what)
    return JSONResponse(status_code=status.HTTP_409_CONFLICT, content={
        "detail": NOTE_CHANGED, "note": row.note or "", "note_by": row.note_by or "",
        "note_at": jsonable_encoder(row.note_at),
    })
