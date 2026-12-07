"""Кривой отчет одного сервера не роняет страницы всего парка.

Блоки отчета агент и root-хелперы шлют как есть (dict/list без схемы), а разборы карточки
(app/*.view, problems) ждут свой формат. Строка вместо списка в одном блоке (repos: "x",
nodes: [1]) роняла разбор, и /api/servers отвечал 500 всем: список серверов, главная и
бэкапы пустели из-за одной ноды. Теперь такой сервер отдается без разборов, с пунктом
"данные отчета не разобрались" (KIND), а сама ошибка - в журнал, не чаще раза в _LOG_EVERY
на сервер и место."""

from __future__ import annotations

import logging
import math
import os
import time
import traceback

log = logging.getLogger("kervax.report_data")

KIND = "report_data"
_LOG_EVERY = 600.0
_LOGGED_MAX = 2000
_logged: dict[tuple[int, str], float] = {}
_APP_DIR = os.path.dirname(os.path.abspath(__file__))


def where(exc: BaseException) -> str:
    """Где упал разбор: "модуль.функция" самого глубокого кадра в коде панели."""
    for fr in reversed(traceback.extract_tb(exc.__traceback__)):
        if os.path.abspath(fr.filename).startswith(_APP_DIR + os.sep):
            return f"{os.path.splitext(os.path.basename(fr.filename))[0]}.{fr.name}"
    return type(exc).__name__


def problem(server, exc: BaseException) -> dict:
    """Пункт "что не так" для сервера, чей отчет не разобрался; ошибку пишет в журнал."""
    at = where(exc)
    key = (getattr(server, "id", 0) or 0, at)
    now = time.monotonic()
    last = _logged.get(key)
    if last is None or now - last >= _LOG_EVERY:
        if len(_logged) >= _LOGGED_MAX:
            _logged.clear()
        _logged[key] = now
        log.error("сервер %s: отчет агента не разобрался (%s)", getattr(server, "name", "?"), at, exc_info=exc)
    return {"kind": KIND, "level": 1, "sec": "", "mute": KIND, "since": None,
            "text": f"часть данных отчета агента не разобралась ({at}) и не показана"}


# куда прием отчета (servers._part) пишет, разбор каких блоков не удался: список "модуль.функция"
INGEST_KEY = "ingest_failed"


def ingest_problem(where_list) -> dict:
    """Пункт "что не так" для отчета, часть которого прием не разобрал."""
    at = ", ".join(str(x)[:60] for x in where_list[:3]) if isinstance(where_list, list) else ""
    return {"kind": KIND, "level": 1, "sec": "", "mute": KIND, "since": None,
            "text": f"часть отчета агента не принята ({at})" if at else "часть отчета агента не принята"}


def fleet(fn, servers):
    """fn(servers) по всему парку; упал - без серверов, на которых он падает по отдельности."""
    servers = list(servers)
    try:
        return fn(servers)
    except Exception:  # noqa: BLE001 - один кривой отчет не должен ронять сводку по всем
        ok = []
        for s in servers:
            try:
                fn([s])
            except Exception as exc:  # noqa: BLE001
                problem(s, exc)
            else:
                ok.append(s)
        return fn(ok)


I32 = 2**31 - 1


def count(v, hi: int = I32) -> int:
    """Число из отчета для целой колонки БД: 0..hi, кривое или нечисловое - 0. int(1e300) и
    int("x") роняли прием отчета целиком (на PostgreSQL - числом вне диапазона колонки)."""
    if isinstance(v, bool):
        return 0
    try:
        f = float(v)
    except (TypeError, ValueError, OverflowError):
        return 0
    return int(min(max(f, 0.0), float(hi))) if math.isfinite(f) else 0
