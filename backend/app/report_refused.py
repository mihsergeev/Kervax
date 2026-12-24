"""Отчет агента, который панель не стала разбирать: слишком большой.

Без следа в панели такой сервер выглядел бы просто недоступным: агент получает 413, данные стоят.
Последний отказ по каждому серверу лежит в app_settings, карточка показывает причину, пока не придет
принятый отчет (last_seen новее отказа)."""

from __future__ import annotations

import json
import logging
import time
from datetime import timezone

from sqlalchemy import delete, select

from app import report_data, settings_store
from app.models import AppSetting, Server

log = logging.getLogger(__name__)

PREFIX = "report_refused:"  # своя строка на сервер: общая теряла записи одновременных отказов
_EVERY = 60.0  # отчет идет раз в минуту, повторы с того же сервера чаще не пишем
_KEEP = 7 * 86400
_noted: dict[int, float] = {}
_busy: set[int] = set()


async def note(session_factory, server_id: int, why: str) -> None:
    now = time.time()
    if server_id in _busy or now - _noted.get(server_id, 0) < _EVERY:
        return
    _busy.add(server_id)
    log.warning("сервер #%s: отчет агента не принят: %s", server_id, why)
    try:
        async with session_factory() as s:
            old = [k for k, v in (await load(s)).items() if now - v["ts"] >= _KEEP and k != str(server_id)]
            if old:
                await s.execute(delete(AppSetting).where(AppSetting.key.in_([PREFIX + k for k in old])))
            await settings_store.set_raw(s, f"{PREFIX}{server_id}", json.dumps({"ts": now, "why": why},
                                                                               ensure_ascii=False))
        _noted[server_id] = now  # не записалось - следующий отказ попробует снова
    except Exception:  # noqa: BLE001 - причина для карточки не должна менять ответ агенту
        log.warning("причина отказа в приеме отчета не записана", exc_info=True)
    finally:
        _busy.discard(server_id)


async def load(session) -> dict[str, dict]:
    """Последний отказ по серверам: {"номер": {"ts", "why"}}."""
    out = {}
    for key, raw in (await session.execute(select(AppSetting.key, AppSetting.value)
                                           .where(AppSetting.key.startswith(PREFIX, autoescape=True)))).all():
        try:
            v = json.loads(raw or "")
        except ValueError:
            continue
        if isinstance(v, dict) and isinstance(v.get("ts"), (int, float)):
            out[key.removeprefix(PREFIX)] = v
    return out


async def forget(session, server_id: int) -> None:
    """Сервер удаляют: его отказа больше некому показать."""
    _noted.pop(server_id, None)
    await session.execute(delete(AppSetting).where(AppSetting.key == f"{PREFIX}{server_id}"))


def reason(server: Server, notes: dict[str, dict], within: float = 0) -> str:
    """Почему не принят отчет, если после отказа принятых не было. within - отказ не старше, секунд."""
    n = notes.get(str(server.id))
    if n is None or (within and time.time() - n["ts"] > within):
        return ""
    seen = server.last_seen
    if seen is not None and (seen if seen.tzinfo else seen.replace(tzinfo=timezone.utc)).timestamp() >= n["ts"]:
        return ""
    return str(n.get("why") or "отчет слишком большой")


def issue(server: Server, notes: dict[str, dict]) -> dict | None:
    """Пункт "Что сломано", если после отказа принятых отчетов не было."""
    why = reason(server, notes)
    if not why:
        return None
    return {"kind": report_data.KIND, "level": 2, "sec": "", "mute": f"{report_data.KIND}:refused", "since": None,
            "text": f"панель не принимает отчет агента: {why}. Данные сервера не обновляются"}
