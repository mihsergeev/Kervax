"""Фоновые задачи стадий планировщика: внешняя проверка портов, эталон связи, признаки взлома, выпуски
GitLab, базы уязвимостей, эталоны WordPress. Тик их не ждет, но и пережить планировщик они не должны:
после выхода цикла закрывается пул базы (engine.dispose), и задача, оставшаяся работать, писала бы в
закрытый пул или обрывалась вместе с циклом событий на полуслове. Остановка (collector_loop) отменяет
их и ждет отмену с пределом."""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Coroutine

log = logging.getLogger("kervax.collector")

_tasks: set[asyncio.Task] = set()


def spawn(coro: Coroutine, name: str) -> asyncio.Task:
    """Запустить фоновую задачу стадии так, чтобы остановка планировщика ее отменила (shutdown)."""
    task = asyncio.get_running_loop().create_task(coro, name=name)
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    return task


async def shutdown(timeout: float) -> bool:
    """Отменить фоновые задачи этого цикла событий и дождаться отмены, но не дольше timeout.
    False - какая-то не завершилась за timeout (имена - в лог)."""
    loop = asyncio.get_running_loop()
    pending = {task for task in _tasks if not task.done() and task.get_loop() is loop}
    for task in pending:
        task.cancel()
    if not pending:
        return True
    _done, left = await asyncio.wait(pending, timeout=timeout)
    if left:
        log.warning("фоновые задачи не завершились за %.0f с после отмены: %s", timeout,
                    ", ".join(sorted(task.get_name() for task in left)))
    return not left
