"""Кривой отчет одного сервера не роняет страницы всего парка.

Блоки отчета агент и root-хелперы шлют как есть (dict/list без схемы), а разборы карточки
(app/*.view, problems) ждут свой формат. Строка вместо списка в одном блоке (repos: "x",
nodes: [1]) роняла разбор, и /api/servers отвечал 500 всем: список серверов, главная и
бэкапы пустели из-за одной ноды. Теперь такой сервер отдается без разборов, с пунктом
"данные отчета не разобрались" (KIND), а сама ошибка - в журнал, не чаще раза в _LOG_EVERY
на сервер и место."""

from __future__ import annotations

import contextlib
import json
import logging
import math
import os
import time
import traceback

from sqlalchemy.exc import SQLAlchemyError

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


def _log_due(server, at: str) -> bool:
    key = (getattr(server, "id", 0) or 0, at)
    now = time.monotonic()
    last = _logged.get(key)
    if last is not None and now - last < _LOG_EVERY:
        return False
    if len(_logged) >= _LOGGED_MAX:
        _logged.clear()
    _logged[key] = now
    return True


def dropped(server, paths: list[str]) -> None:
    """Значения отчета, которые прием выбросил из-за формы (app/report_shape.py), - в журнал."""
    if paths and _log_due(server, "shape:" + ",".join(paths[:5])):
        log.warning("сервер %s: из отчета агента выброшены негодные или слишком длинные поля: %s", getattr(server, "name", "?"),
                    ", ".join(paths[:10]))


def problem(server, exc: BaseException) -> dict:
    """Пункт "что не так" для сервера, чей отчет не разобрался; ошибку пишет в журнал."""
    at = where(exc)
    if _log_due(server, at):
        log.error("сервер %s: отчет агента не разобрался (%s)", getattr(server, "name", "?"), at, exc_info=exc)
    # заглушка - по месту: заглушенная поломка одного разбора не прячет новую в другом
    return {"kind": KIND, "level": 1, "sec": "", "mute": f"{KIND}:{at}", "since": None,
            "text": f"часть данных отчета агента не разобралась ({at}) и не показана"}


@contextlib.contextmanager
def apart(server, stage: str):
    """Тело цикла планировщика по серверам: упало на одном - запись в журнал и имя в пульсе
    (heartbeat), остальные обрабатываются. Ошибка базы летит дальше: транзакция уже сломана."""
    try:
        yield
    except SQLAlchemyError:
        raise
    except Exception as exc:  # noqa: BLE001
        from app import heartbeat
        problem(server, exc)
        heartbeat.stage_skipped(stage, getattr(server, "name", None) or "?")


# куда прием отчета (servers._part) пишет, разбор каких блоков не удался: список "модуль.функция"
INGEST_KEY = "ingest_failed"
# в самой записи списка (контейнер, под, очередь): какие ее поля прием выбросил
LOST_KEY = "ingest_lost"
# помним все: по названным полям сборщик знает, о каких алертах отчет молчит (app/unobserved.py)
INGEST_MAX = 300


def ingest_problem(where_list, held: str = "") -> dict:
    """Пункт "что не так" для отчета, часть которого прием не разобрал; held - какие алерты из-за этого ждут."""
    names = [str(x)[:60] for x in where_list[:3]] if isinstance(where_list, list) else []
    at = ", ".join(names)
    return {"kind": KIND, "level": 1, "sec": "", "mute": f"{KIND}:ingest:{','.join(names)}", "since": None,
            "text": "часть отчета агента не принята" + (f" ({at})" if at else "")
                    + (f", приостановлены алерты: {held}" if held else "")}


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
# Глубже настоящие отчеты не бывают (манифесты и блоки helper'ов - до десятка уровней). Дальше ~250
# уровней не собирался ответ /api/servers, и один такой отчет закрывал список серверов всем
MAX_DEPTH = 64


def clean_text(v: str) -> str:
    """Строка, которую примет PostgreSQL и соберет ответ API: NUL и половины суррогатных пар - U+FFFD."""
    if v.isascii():
        return v.replace("\x00", NUL_SUB) if "\x00" in v else v
    try:
        v.encode("utf-8")
    except UnicodeEncodeError:
        # целую пару, пришедшую двумя половинами, собираем обратно в знак
        v = v.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")
    return v.replace("\x00", NUL_SUB) if "\x00" in v else v


def _clean(v, depth: int, hit: list):
    t = type(v)
    if t is str:
        return clean_text(v)
    if t is dict or t is list:
        if depth >= MAX_DEPTH:
            hit.append(1)
            return None
        if t is list:
            return [_clean(x, depth + 1, hit) for x in v]
        if LOST_KEY in v:  # отметку ставит только панель: присланной нода молча спрятала бы беду
            hit.append(1)
            v = {k: x for k, x in v.items() if k != LOST_KEY}
        return {clean_text(k) if type(k) is str else k: _clean(x, depth + 1, hit) for k, x in v.items()}
    if t is int and not -I64 <= v <= I64:
        try:
            float(v)
        except OverflowError:
            hit.append(1)
            return None  # как Infinity (finite): float() такого числа роняет разборы
    return v


def nul_free(data, hit: list | None = None):
    """Разобранный JSON с ноды или чужого сайта, который не сломает ни запись, ни чтение. JSON
    допускает в строках NUL и половину суррогатной пары (helper обрезал строку посреди эмодзи), а
    PostgreSQL - нет. NUL ронял запись целиком, а половина пары в колонку json записывалась, и дальше
    падал любой запрос, который достает из этой колонки поле, - сразу по всем серверам. Здесь же
    вложенность (MAX_DEPTH) и целые, которые не помещаются во float: значение - как null.
    Возвращает новые словари и списки, исходные не меняет. hit пополняется, если что-то обнулено: что
    именно, скажет nulled."""
    return _clean(data, 0, [] if hit is None else hit)


def nulled(old, new) -> list[tuple]:
    """Пути значений, которые чистка (nul_free, finite) обнулила: ("kube_expiry", 0, "expires")."""
    out: list[tuple] = []
    todo = [((), old, new)]
    while todo:
        path, a, b = todo.pop()
        if isinstance(a, dict) and isinstance(b, dict):
            pairs = [(k, v, b.get(k)) for k, v in ((clean_text(k) if type(k) is str else k, v) for k, v in a.items())]
        elif isinstance(a, list) and isinstance(b, list):
            pairs = [(i, v, w) for i, (v, w) in enumerate(zip(a, b))]
        else:
            continue
        for k, v, w in pairs:
            if k != LOST_KEY and (v is not None and w is None or _bad(v)):
                out.append((*path, k))
            elif isinstance(v, (dict, list)):
                todo.append(((*path, k), v, w))
    return out


def to_json(value) -> str:
    """Сериализатор JSON-колонок (app/db.py): что бы ни дошло до записи, строка таблицы останется
    читаемой. Чистый JSON - одна проверка на скорости C."""
    try:
        out = json.dumps(value, allow_nan=False)
    except ValueError:
        return json.dumps(finite(nul_free(value)))
    return json.dumps(nul_free(value)) if "\\u0000" in out or "\\ud" in out else out


def clean_saved(bind, table: str, column: str, where: str = "", fix=None) -> int:
    """Чистит уже сохраненные значения JSON-колонки так же, как новые на приеме. Для миграций 0157 и
    0162, имя не менять. Колонку читаем текстом: разбор такого значения самим PostgreSQL и падает
    (last_report[...] у одного сервера ронял запрос по всем и обновление панели). fix - правка
    словаря на месте после чистки, второй аргумент - пути обнуленного (nulled)."""
    import sqlalchemy as sa

    t = sa.table(table, sa.column("id"), sa.column(column))
    raw = sa.cast(t.c[column], sa.Text)
    q = sa.select(t.c.id).where(t.c[column].is_not(None)).order_by(t.c.id)
    if where and bind.dialect.name == "postgresql":
        q = q.where(raw.op("~")(where))
    ids, n = list(bind.scalars(q)), 0
    for i in range(0, len(ids), 100):
        for rid, text in bind.execute(sa.select(t.c.id, raw).where(t.c.id.in_(ids[i:i + 100]))).all():
            if not text:
                continue
            try:
                old, hit = json.loads(text), []
                new = finite(nul_free(old, hit), hit=hit)
            except RecursionError:  # вложенность, которую панель и так не читала
                old, new, hit = None, {}, []
            if fix is not None and isinstance(new, dict):
                fix(new, nulled(old, new) if hit else [])
            if new != old:
                # приведение, а не sa.JSON: у соединения миграции сериализатор обычный
                bind.execute(sa.text(f"UPDATE {table} SET {column} = CAST(:v AS {'JSON' if bind.dialect.name == 'postgresql' else 'TEXT'}) WHERE id = :i"),  # noqa: S608
                             {"v": json.dumps(new, allow_nan=False), "i": rid})
                n += 1
    return n


def finite(data, drop=frozenset(), zero=frozenset(), hit: list | None = None):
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
        if hit is not None:
            hit.append(1)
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
