"""Проверка восстановления бэкапа (helper backup-setup 0.34).

Раз в неделю после успешного бэкапа helper восстанавливает из последнего снапшота несколько
файлов, которые с тех пор не менялись, и сверяет их sha256 с диском, а у каждого движка с
дампами читает из снапшота свежий дамп: его первые мегабайты должны распаковаться в дамп этого
движка. Итог - report.d/backup-verify.json.

Бэкап, который каждую ночь "успешен", но не восстанавливается, - худший вариант: ни один
другой алерт его не покажет.
"""
from __future__ import annotations

import posixpath
import re
from datetime import datetime, timedelta, timezone

from app import tg_fmt

STALE = timedelta(days=10)  # неделя между проверками плюс запас на отложенный бэкап


def _plural(n: int, one: str, few: str, many: str) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return one
    return few if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14 else many


def block(rep: dict) -> dict | None:
    b = ((rep or {}).get("extras") or {}).get("backup-verify")
    if not isinstance(b, dict) or b.get("v") != 1 or b.get("skip") or not b.get("ts"):
        return None
    return b


def _ts(b: dict) -> datetime | None:
    try:
        return datetime.fromtimestamp(int(b.get("ts") or 0), timezone.utc)
    except (TypeError, ValueError, OSError):
        return None


_NOT_COVERED = re.compile(r"^the dump directory (.+) is not in the backup$")
NOT_CHECKED = "not_checked"  # не хватило времени, незнакомая раскладка или начало файла: цел ли дамп, неизвестно
_QUIET = frozenset({"newer", "not_yet", NOT_CHECKED})  # дампы новее бэкапа, еще не снимались: судить рано


def _uncovered(d: dict) -> str:
    """Каталог дампов, которого нет в бэкапе. file - последний дамп или, если его нет, сам каталог."""
    m = _NOT_COVERED.match(str(d.get("why") or "").strip())
    return m.group(1) if m else posixpath.dirname(str(d.get("file") or "").rstrip("/")) or "?"


def _outside(d: dict) -> bool:
    """Каталога дампа нет в бэкапе: читать нечего, сам дамп не поврежден. ok бывает и null, и false."""
    return d.get("ok") is not True and d.get("code") == "not_in_backup"


def proven(rep: dict) -> bool:
    """Восстановление подтверждено делом, можно слать отбой: есть проверенное, и ничего не провалилось.
    Когда есть дампы, судим по ним: совпавшие файлы не говорят, что дамп снова читается."""
    b = block(rep) or {}
    files = b.get("files") if isinstance(b.get("files"), dict) else {}
    oks = [d.get("ok") for d in b.get("dumps") or [] if isinstance(d, dict)]
    return not files.get("bad") and False not in oks and (True in oks if oks else bool(files.get("ok")))


def _unread(d: dict) -> bool:
    """Прочитать дамп проверка не сможет и через неделю: файлы лежат отдельными каталогами или на дамп не похожи"""
    why = str(d.get("why") or "")
    return d.get("ok") is None and d.get("code") == NOT_CHECKED and (
        "directories of their own" in why or "not start like a dump" in why)


def broken(rep: dict) -> list[str]:
    """Движки, чей дамп не прочитался"""
    return sorted({str(d.get("engine") or "?") for d in (block(rep) or {}).get("dumps") or []
                   if isinstance(d, dict) and d.get("ok") is False and not _outside(d)})


WAIT = timedelta(days=15)  # две недельные проверки подряд ничего не сказали о дампе из алерта


def verdict(rep: dict, was: list[str], since: datetime | None, now: datetime) -> str | None:
    """Бед в проверке не видно, а алерт открыт: "" - починили, None - ждем, текст - закрыть без отбоя.
    was - движки, о дампах которых был алерт, пусто - неизвестно; since - с какого времени ждем.

    Дамп не проверен (ok null) - это не "снова читается". Не хватило времени или дампы новее бэкапа - скажет
    следующая проверка. А не умеет helper такие дампы читать или дамп убрали - ждать нечего."""
    dumps = {str(d.get("engine") or "?"): d for d in (block(rep) or {}).get("dumps") or [] if isinstance(d, dict)}
    left = [e for e in was if dumps.get(e, {}).get("ok") is not True]
    if proven(rep) and not left:
        return ""
    if not was:
        left = [e for e, d in dumps.items() if d.get("ok") is not True]
    # дамп выпал из проверки, но на сервере настроен: не снимался (это отдельный алерт) или на паузе. Конфиг
    # бэкапа не прочитан - что настроено, неизвестно. Прочитан, а дампов нет - агент списка не пришлет вовсе
    bk = (rep or {}).get("backup")
    taken = bk.get("dumps") if isinstance(bk, dict) else None
    known = isinstance(taken, list) or taken is None and isinstance(bk, dict) and bk.get("manageable") is True
    kept = {f"{d.get('engine')}@{d['container']}" if d.get("container") else str(d.get("engine"))
            for d in taken or [] if isinstance(d, dict)} if known and bk.get("manageable") is not False else set(left)
    if any(d.get("ok") is False for d in dumps.values()) or not left:
        return None
    if all(_unread(dumps[e]) if e in dumps else e not in kept for e in left):
        gone = [e for e in left if e not in dumps]
        return (f"дамп {', '.join(gone[:3])} больше не снимается" if gone
                else f"дамп {', '.join(left[:3])} проверка прочитать не умеет, цел ли он, неизвестно")
    if since is not None and now - since > WAIT:
        return f"проверка больше {WAIT.days} дней не может прочитать дамп {', '.join(left[:3])}, цел ли он, неизвестно"
    return None


def problems(rep: dict, now: datetime) -> list[tuple[int, str]]:
    """(уровень, текст): 2 - бэкап не восстанавливается, 1 - проверка не прошла или давно не шла."""
    b = block(rep)
    if b is None:
        return []
    out: list[tuple[int, str]] = []
    files = b.get("files") if isinstance(b.get("files"), dict) else {}
    bad = [str(x) for x in files.get("bad") or []]
    if bad:
        n = len(bad)
        out.append((2, f"проверка восстановления: {n} {_plural(n, 'файл', 'файла', 'файлов')} из снапшота "
                       f"{'не совпал' if _plural(n, 1, 2, 2) == 1 else 'не совпали'} с диском ({', '.join(bad[:3])})"))
    dumps = [d for d in b.get("dumps") or [] if isinstance(d, dict)]
    for d in dumps:
        if d.get("ok") is False and not _outside(d):
            out.append((2, f"дамп {d.get('engine') or '?'} из снапшота не читается ({d.get('file') or '?'})"))
    # Каталог дампов вне бэкапа - одна правка списка путей на весь сервер, а не беда каждого дампа
    if dirs := sorted({_uncovered(d) for d in dumps if _outside(d)}):
        out.append((1, "каталог дампов не входит в бэкап, копии дампов есть только на самой ноде: "
                       + ", ".join(dirs[:3]) + (f" и еще {len(dirs) - 3}" if len(dirs) > 3 else "")))
    # ok: null - проверить не вышло, причина в code (helper 0.62)
    unknown = [(d, str(d.get("code") or "")) for d in dumps if d.get("ok") is None]
    for d, code in unknown:
        if code and code != "not_in_backup" and code not in _QUIET:
            out.append((1, f"дамп {d.get('engine') or '?'} не проверен: {code}"))
    err = str(b.get("err") or "").strip()
    if err:
        out.append((1, f"проверка восстановления не выполнилась: {err[:160]}"))
    if not out and not files.get("ok") and not any(d.get("ok") is True for d in dumps) \
            and not any(code in _QUIET for _d, code in unknown):
        out.append((1, "проверка восстановления не нашла файлов и дампов для проверки"))
    ts = _ts(b)
    if ts is not None and now - ts > STALE:
        days = (now - ts).days
        out.append((1, f"восстановление не проверялось {days} {_plural(days, 'день', 'дня', 'дней')}"))
    out.sort(key=lambda x: -x[0])
    return out


# ---- короткий алерт в Telegram (формат A, app/tg_fmt.py) ----
# "Не прошла проверка восстановления / нет бинарника restic": ошибка restic словами, без строки лога

# (что ищем в ошибке, как сказать) - по порядку: первое совпадение
_ERRS = (
    (re.compile(r"failed to execute \S*restic\S*: No such file|restic\S*: (command )?not found|"
                r"restic\S*: No such file", re.I), "нет бинарника restic"),
    (re.compile(r"failed to execute \S*restic\S*: permission denied", re.I), "нет прав на запуск restic"),
    (re.compile(r"permission denied", re.I), "нет прав доступа"),
    (re.compile(r"wrong password|no key found", re.I), "не подходит пароль репозитория"),
    (re.compile(r"already locked|unable to create lock", re.I), "репозиторий заблокирован"),
    (re.compile(r"does not exist|unable to open config|is there a repository", re.I), "репозиторий не найден"),
    (re.compile(r"no space left", re.I), "кончилось место"),
    (re.compile(r"connection refused|timed? ?out|no route to host|dial tcp|network is unreachable", re.I),
     "нет связи с репозиторием"),
    (re.compile(r"no (matching )?snapshots?", re.I), "нет снапшотов"),
)


def _err_short(err: str) -> str:
    for rx, say in _ERRS:
        if rx.search(err):
            return say
    # незнакомая ошибка - ее начало, до 60 символов по словам
    err = re.sub(r"\s+", " ", err).strip()
    if len(err) <= 60:
        return err
    return err[:60].rsplit(" ", 1)[0] + " ..."


def _short_one(text: str) -> tuple[str, list[str], str]:
    """Строка problems() -> (что случилось, конкретика, короткое название для "Еще")"""
    t = str(text)
    if t.startswith("проверка восстановления: "):
        m = re.search(r"\(([^()]*)\)$", t)
        files = [posixpath.basename(f) or f for f in (m.group(1).split(", ") if m else [])]
        n = re.match(r"проверка восстановления: (\d+)", t)
        more = int(n.group(1)) - len(files) if n else 0
        fact = (f"файлы не совпали с диском: {tg_fmt.names(files)}" + (f" и еще {more}" if more > 0 else "")
                if files else "файлы из снапшота не совпали с диском")
        return "Бэкап не восстанавливается", [fact], "файлы не совпали"
    m = re.match(r"дамп (\S+) из снапшота не читается", t)
    if m:
        return "Бэкап не восстанавливается", [f"дамп {m.group(1)} из снапшота не читается"], f"дамп {m.group(1)} не читается"
    if t.startswith("каталог дампов не входит в бэкап"):
        dirs = t.partition(": ")[2]
        return "Дампы есть только на самой ноде", [f"каталог дампов не входит в бэкап: {dirs}"], "дампы не входят в бэкап"
    if t.startswith("проверка восстановления не выполнилась"):
        err = t.partition(": ")[2]
        return "Не прошла проверка восстановления", [_err_short(err)] if err else [], "проверка не прошла"
    if t.startswith("восстановление не проверялось"):
        return tg_fmt.cap(t), [], "давно не проверялось"
    what, facts = tg_fmt.split_detail(t)
    return what, facts, tg_fmt.low(what)


def tg_short(bv: list[tuple[int, str]]) -> tuple[str, list[str]] | None:
    """Короткий алерт по problems() (уровень, текст): что - про первую беду (худшую), остальные
    короткими названиями"""
    if not bv:
        return None
    what, facts, _tag = _short_one(bv[0][1])
    rest = [_short_one(t)[2] for _l, t in bv[1:]]
    if rest:
        facts = facts[:1] + [tg_fmt.fact("Еще", tg_fmt.names(rest))]
    return what, facts


def view(rep: dict, now: datetime) -> dict | None:
    """Для карточки бэкапа: когда проверено, что совпало, что не так."""
    b = block(rep)
    if b is None:
        return None
    files = b.get("files") if isinstance(b.get("files"), dict) else {}
    dumps = [d for d in b.get("dumps") or [] if isinstance(d, dict)]
    probs = problems(rep, now)
    ts = _ts(b)
    return {"ts": ts.isoformat() if ts else None, "files_ok": int(files.get("ok") or 0),
            "dumps_ok": [str(d.get("engine")) for d in dumps if d.get("ok") is True],
            "dumps_unchecked": [str(d.get("engine") or "?") for d in dumps
                                if d.get("ok") is None and d.get("code") == NOT_CHECKED],
            "level": probs[0][0] if probs else 0, "problems": [t for _l, t in probs]}
