"""Сколько строк истории хранит один сервер.

События, баны и убийства по OOM приходят в отчете списком, и нода, которая в каждом отчете присылает новые,
растила бы таблицу без конца. Сверх предела уходят самые старые строки этого сервера, новые пишутся всегда.
Самые старые - по порядку записи: время в строках называет сама нода. Пределы на порядок выше того, что бывает у
настоящих серверов; строки старше срока, как и раньше, убирает обычная чистка истории."""

from __future__ import annotations

import logging

from sqlalchemy import delete, func, select

log = logging.getLogger("kervax.row_limit")

EVENTS = 300_000  # хронология, 90 дней: порты, которые открывались и закрывались без конца, давали 5 тысяч в сутки
BANS = 50_000     # автобан сам выключается на сотне банов в час
KILLS = 10_000    # 30 дней; helper держит в отчете 60 последних
# За один раз удаляем не больше стольких сверх того, что записали: таблица, раздутая раньше, сходится к пределу за
# несколько отчетов, и ни один из них не ждет долгого удаления
_BATCH = 5_000


async def trim(session, model, server_id: int, limit: int, added: int, keep=None) -> int:
    """Убрать самые старые строки сервера сверх limit; звать после записи added новых. keep - условие, при котором
    строку не удаляем. Возвращает, сколько удалено."""
    if added <= 0:
        return 0
    await session.flush()
    used = await session.scalar(select(func.count()).select_from(model).where(model.server_id == server_id)) or 0
    if used <= limit:
        return 0
    old = select(model.id).where(model.server_id == server_id).order_by(model.id).limit(min(used - limit, added + _BATCH))
    if keep is not None:
        old = old.where(~keep)
    gone = (await session.execute(delete(model).where(model.id.in_(old)).execution_options(synchronize_session=False))).rowcount
    log.info("сервер #%s: в %s больше %s строк, старых удалено %s", server_id, model.__tablename__, limit, gone)
    return gone
