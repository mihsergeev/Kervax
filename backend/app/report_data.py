"""Кривой отчет одного сервера не роняет страницы всего парка.

Блоки отчета агент и root-хелперы шлют как есть (dict/list без схемы), а разборы карточки
(app/*.view, problems) ждут свой формат. Строка вместо списка в одном блоке (repos: "x",
nodes: [1]) роняла разбор, и /api/servers отвечал 500 всем: список серверов, главная и
бэкапы пустели из-за одной ноды. Теперь такой сервер отдается без разборов, с пунктом
"данные отчета не разобрались" (KIND), а сама ошибка - в журнал, не чаще раза в _LOG_EVERY
на сервер и место."""

from __future__ import annotations

import json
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
    # заглушка - по месту: заглушенная поломка одного разбора не прячет новую в другом
    return {"kind": KIND, "level": 1, "sec": "", "mute": f"{KIND}:{at}", "since": None,
            "text": f"часть данных отчета агента не разобралась ({at}) и не показана"}


# куда прием отчета (servers._part) пишет, разбор каких блоков не удался: список "модуль.функция"
INGEST_KEY = "ingest_failed"


def ingest_problem(where_list) -> dict:
    """Пункт "что не так" для отчета, часть которого прием не разобрал."""
    names = [str(x)[:60] for x in where_list[:3]] if isinstance(where_list, list) else []
    at = ", ".join(names)
    return {"kind": KIND, "level": 1, "sec": "", "mute": f"{KIND}:ingest:{','.join(names)}", "since": None,
            "text": f"часть отчета агента не принята ({at})" if at else "часть отчета агента не принята"}


def block_problem(name: str) -> dict:
    """Пункт "что не так" для блока отчета, который пришел не объектом: его разборы молчат."""
    return {"kind": KIND, "level": 1, "sec": "", "mute": f"{KIND}:{name}", "since": None,
            "text": f"часть данных отчета агента не разобралась ({name}) и не показана"}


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
        try:
            return fn(ok)
        except Exception as exc:  # noqa: BLE001 - падает и без них (сочетание серверов): сводка пустая
            problem(None, exc)
            return fn([])


I32 = 2**31 - 1
I64 = 2**63 - 1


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


def fresh(rep: dict | None, ts, now, limit: float) -> bool:
    """Блок helper'а не старше limit по часам САМОЙ ноды: у отставшей на часы он выглядел устаревшим, и
    беды из него пропадали. Сдвиг часов меряет прием отчетов (clock_skew_sec), до него - clock_unix.
    Блок из будущего - тоже не свежий: часы переводили назад, и он от прежнего времени."""
    rep = rep or {}
    try:
        skew, clock = rep.get("clock_skew_sec"), rep.get("clock_unix")
        ref = now.timestamp() - float(skew) if skew is not None else float(clock or 0) or now.timestamp()
        return abs(ref - float(ts or 0)) <= limit
    except (TypeError, ValueError):
        return False


def _bad(v) -> bool:
    return isinstance(v, float) and not math.isfinite(v)


NUL_SUB = "\ufffd"


def nul_free(data):
    """NUL (U+0000) в строках разобранного JSON -> U+FFFD (на месте, и в ключах). JSON его
    допускает ("\\u0000"), а PostgreSQL в text и json-колонке - нет: строка ОС, имя контейнера или
    вывод docker logs с одним NUL роняли запись целиком 500, а через алерты - и стадию сборщика.
    Обычный отчет без NUL - одна проверка на скорости C, без обхода."""
    try:
        if "\\u0000" not in json.dumps(data):
            return data
    except (ValueError, TypeError, RecursionError):
        pass
    if isinstance(data, str):
        return data.replace("\x00", NUL_SUB)
    stack = [data]
    while stack:
        cur = stack.pop()
        if isinstance(cur, dict):
            for k in [k for k in cur if isinstance(k, str) and "\x00" in k]:
                cur[k.replace("\x00", NUL_SUB)] = cur.pop(k)
            items = cur.items()
        elif isinstance(cur, list):
            items = enumerate(cur)
        else:
            continue
        for k, v in list(items):
            if isinstance(v, str):
                if "\x00" in v:
                    cur[k] = v.replace("\x00", NUL_SUB)
            elif isinstance(v, (dict, list)):
                stack.append(v)
    return data


def finite(data, drop=frozenset(), zero=frozenset()):
    """Убирает из разобранного JSON отчета NaN и Infinity (на месте). Разбор JSON их принимает, а
    колонка json в PostgreSQL - нет: отчет с одним NaN в любом блоке не сохранялся целиком.
    Значение заменяется, а не удаляется, чтобы не съезжали позиции в списках ([1м, 5м, 15м] у
    load): в списках чисел верхнего уровня (zero) - на 0.0, в остальных местах - на None. Число
    верхнего уровня из drop удаляется: поле - как не присланное, с умолчанием модели. Обход без
    рекурсии: вложенность отчета ограничивает только разбор JSON."""
    try:
        json.dumps(data, allow_nan=False)
        return data  # обычный отчет: проверка на скорости C, без обхода
    except (ValueError, TypeError, RecursionError):
        pass
    if isinstance(data, dict):
        for k in [k for k in drop if _bad(data.get(k))]:
            del data[k]
        for k in zero:
            if isinstance(data.get(k), list):
                data[k] = [0.0 if _bad(v) else v for v in data[k]]
    stack = [data]
    while stack:
        cur = stack.pop()
        if isinstance(cur, dict):
            for k, v in cur.items():
                if _bad(v):
                    cur[k] = None
                elif isinstance(v, (dict, list)):
                    stack.append(v)
        elif isinstance(cur, list):
            for i, v in enumerate(cur):
                if _bad(v):
                    cur[i] = None
                elif isinstance(v, (dict, list)):
                    stack.append(v)
    return data
