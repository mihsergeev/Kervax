"""Один тяжелый ответ на всех, кто его ждет.

Список серверов большого парка считается секунды, а открытых вкладок бывает много: каждая считала
его заново. Здесь одновременно идет один расчет. Кто пришел, пока он идет, получает следующий, один
на всех, а не идущий: тот уже прочитал базу и не знал бы о только что сохраненном изменении."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Hashable


class SharedWork:
    def __init__(self) -> None:
        self._turn = asyncio.Lock()
        self._next: dict[Hashable, asyncio.Task] = {}

    async def get(self, key: Hashable, make: Callable[[], Awaitable[bytes]]) -> bytes:
        """Ответ, который начали готовить не раньше этого вызова. key - все, от чего он зависит."""
        task = self._next.get(key)
        if task is None:
            task = self._next[key] = asyncio.create_task(self._run(key, make))
        # ушел тот, кто пришел первым, - остальные все равно дождутся
        return await asyncio.shield(task)

    async def _run(self, key: Hashable, make: Callable[[], Awaitable[bytes]]) -> bytes:
        try:
            async with self._turn:
                self._next.pop(key, None)
                return await make()
        finally:
            if self._next.get(key) is asyncio.current_task():
                del self._next[key]
