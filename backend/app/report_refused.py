"""Отчет агента, который панель не стала разбирать: слишком большой.

Без следа в панели такой сервер выглядел бы просто недоступным: агент получает 413, данные стоят.
Последний отказ по каждому серверу лежит в app_settings, карточка показывает причину, пока не придет
принятый отчет (last_seen новее отказа)."""

from __future__ import annotations

import json
import logging
import time
from datetime import timezone

from app import report_data, settings_store
from app.models import Server

log = logging.getLogger(__name__)

KEY = "report_refused"
_EVERY = 60.0  # отчет идет раз в минуту, повторы с того же сервера чаще не пишем
_KEEP = 7 * 86400
_noted: dict[int, float] = {}


async def note(session_factory, server_id: int, why: str) -> None:
    now = time.time()
    if now - _noted.get(server_id, 0) < _EVERY:
        return
    _noted[server_id] = now
    log.warning("сервер #%s: отчет агента не принят: %s", server_id, why)
    try:
        async with session_factory() as s:
            notes = {k: v for k, v in (await load(s)).items() if now - v["ts"] < _KEEP}
            await settings_store.set_raw(s, KEY, json.dumps(notes | {str(server_id): {"ts": now, "why": why}},
                                                            ensure_ascii=False))
            await s.commit()
    except Exception:  # noqa: BLE001 - причина для карточки не должна менять ответ агенту
        log.warning("причина отказа в приеме отчета не записана", exc_info=True)


async def load(session) -> dict[str, dict]:
    try:
        data = json.loads(await settings_store.get_raw(session, KEY) or "{}")
    except ValueError:
        return {}
    return {k: v for k, v in data.items() if isinstance(v, dict) and isinstance(v.get("ts"), (int, float))
            } if isinstance(data, dict) else {}


def issue(server: Server, notes: dict[str, dict]) -> dict | None:
    """Пункт "Что сломано", если после отказа принятых отчетов не было."""
    n = notes.get(str(server.id))
    if n is None:
        return None
    seen = server.last_seen
    if seen is not None and (seen if seen.tzinfo else seen.replace(tzinfo=timezone.utc)).timestamp() >= n["ts"]:
        return None
    return {"kind": report_data.KIND, "level": 2, "sec": "", "mute": f"{report_data.KIND}:refused", "since": None,
            "text": f"панель не принимает отчет агента: {n.get('why')}. Данные сервера не обновляются"}
