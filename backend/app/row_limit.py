"""Сколько строк истории хранит один сервер.

События, баны и убийства по OOM приходят в отчете списком, и нода, которая в каждом отчете присылает новые,
растила бы таблицу без конца. Считаем все строки сервера, а не за сутки: время в них называет сама нода.
Пределы на порядок выше того, что бывает у настоящих серверов; место освобождает обычная чистка истории."""

from __future__ import annotations

import logging

from sqlalchemy import func, select

log = logging.getLogger("kervax.row_limit")

EVENTS = 300_000  # хронология, 90 дней: порты, которые открывались и закрывались без конца, давали 5 тысяч в сутки
BANS = 50_000     # автобан сам выключается на сотне банов в час
KILLS = 10_000    # 30 дней; helper держит в отчете 60 последних


async def room(session, model, server_id: int, limit: int) -> int:
    """Сколько еще строк можно записать этому серверу."""
    used = await session.scalar(select(func.count()).select_from(model).where(model.server_id == server_id)) or 0
    if used >= limit:
        log.warning("сервер #%s: в %s уже %s строк, новые не пишутся", server_id, model.__tablename__, used)
    return max(limit - used, 0)
