"""Что именно было в алерте: короткое "что" и "почему" из текста, как его получил человек.

В истории алертов (AlertEvent) есть вид и объект (сервер или монитор), а конкретика - какой юнит
упал, какой под перезапускается, какой репозиторий опоздал, кто ест CPU - только в тексте. Отчет
"что шумело" без нее бесполезен: строка "Systemd: упал юнит, 4" не говорит, что чинить.

Тексты собираются по одному образцу: "<значки> <объект> — <что>: <подробности>", несколько бед
через "; ", строки "↳ ..." ниже - причина или строка лога. Частые виды разобраны отдельно,
остальное - общим правилом. Одно сообщение может дать несколько строк (три пода, пять
репозиториев). Ключ для группировки - "что" без чисел: "диск 85%" и "диск 91%" - одна беда.
"""

import html
import re

WHAT_MAX = 90
NOTE_MAX = 110
# больше строк из одного сообщения не берем: 23 опоздавших репозитория - это одна беда сервера
_ITEMS_MAX = 8

_HEAD = re.compile(r"^[^\w(/]+")
_AGO = re.compile(r",?\s*(?:последний\s+)?\d+\s*(?:мин|ч|дн)\.?\s+назад")
# числа отдельными словами ("85%", "1 ч 4 мин"), но не внутри имен: agent-2-1, pod-0, sdb1
_NUM = re.compile(r"(?<![\w.-])\d+(?:[.,]\d+)?(?![\w-])")
# хвосты имен подов: <deployment>-<хеш replicaset>-<5 знаков>, у Job из CronJob - -<время>
_POD = re.compile(r"-[bcdfghjklmnpqrstvwxz2456789]{8,10}-[bcdfghjklmnpqrstvwxz2456789]{5}$")
_JOB = re.compile(r"-\d{8,}$")
_PCT = re.compile(r"^(.+?) (\d+(?:\.\d+)?)% ≥ (\d+(?:\.\d+)?)%(?:\s*-\s*(.*))?$")
_NGINX_TS = re.compile(r"^\d{4}/\d\d/\d\d \d\d:\d\d:\d\d \[\w+\] \d+#\d+: ")
_KEYPRINT = re.compile(r":? *(?:ssh-)?[A-Z0-9-]+ SHA256:\S+")

# Виды, у которых строка "↳ ..." - текст с ноды: строка лога (log_errors, workers, журнал юнита у
# units, slowlog и таймаут у fpm, суть ошибки и лог пода у kube_job), ошибка упавшей задачи
# (queue_failed). Учетка только для просмотра без галки "может читать логи" их не видит - ни в
# "Что сломано", ни в истории алертов, ни в отчете, ни в личном чате Telegram. У кронов "↳" -
# команда, она видна
LOG_LINE_KINDS = frozenset({"log_errors", "queue_failed", "workers", "fpm", "units", "kube_job"})
# поштучные заглушки этих видов: mute_live "w" - тексты их бед
LOG_LINE_MUTES = ("logerr:", "qfail:", "worker:", "fpm:", "unit:")


def without_log_lines(text):
    """Текст без строк "↳ ...", а от строки "↳ под ..." - и без всего до конца: это лог пода
    упавшего Job, job_logs.attach дописывает его в хвост блоками <pre> (так и в старой истории).
    Не строка - как есть."""
    if not isinstance(text, str) or "↳" not in text:
        return text
    out = []
    for ln in text.split("\n"):
        st = ln.lstrip()
        if st.startswith("↳ под "):
            break
        if not st.startswith("↳"):
            out.append(ln)
    return "\n".join(out)


# Виды, в тексте которых ошибка запуска контейнера (докер, а у подов kubelet): в ней цитируют команду и пути.
# Причину учетка без права на логи видит, цитату - нет, как и в карточке сервера
QUOTE_KINDS = frozenset({"docker_down", "docker_restarts", "kube_pod", "kube_restarts"})
_QUOTED = re.compile(r'''"(?:\\.|[^"\\])*+(?:"|\\?\Z)|`[^`]*+(?:`|\Z)|(?<!\w)'[^']*+(?:'|\Z)''', re.S)
_TAG = re.compile(r"(<[^<>]{1,1000}>)")


def without_quotes(text, markup: bool = False):
    """Текст, где вместо процитированного - "...". markup - разметка Telegram: кавычки в тегах не трогаем, в тексте
    они бывают и как &quot;. Не строка - как есть."""
    if not isinstance(text, str):
        return text
    if not markup:
        return _QUOTED.sub('"..."', text)
    parts = _TAG.split(text)
    for i in range(0, len(parts), 2):
        plain = html.unescape(parts[i])
        if (cut := _QUOTED.sub('"..."', plain)) != plain:
            parts[i] = html.escape(cut, quote=False)
    return "".join(parts)


# Перезапуски подов ("restarts:<под>" - поштучная заглушка): строка лога или ответ пробы стоит в самой причине
# (restarts.cause), "exit 1 (Error): <строка>" и "убит по liveness-пробе (<ответ>)"
EXIT_KINDS = frozenset({"kube_restarts", "restarts"})
_EXIT = r"(?:(\bexit -?\d+(?: \([^()\n]*\))?)(?=: )|(\bубит по \S+-пробе)(?= \())"
_EXIT_LINE, _EXIT_LINE_TG = re.compile(_EXIT + r"[^\n]*"), re.compile(_EXIT + r"[^\n<]*")


def without_exit_lines(text, markup: bool = False):
    """Текст, где от причины перезапуска осталось, чем кончился под. Строка лога - любая, поэтому режем до конца
    строки (markup - разметка Telegram: до тега). Не строка - как есть."""
    if not isinstance(text, str):
        return text
    return (_EXIT_LINE_TG if markup else _EXIT_LINE).sub(lambda m: m[1] or m[2], text)


def exits_of(kind: str) -> bool:
    """В тексте вида kind (или поштучной заглушки) бывает строка лога упавшего пода внутри причины."""
    return re.split("[@:]", str(kind or ""), maxsplit=1)[0] in EXIT_KINDS


def quotes_of(kind: str) -> bool:
    """В тексте вида kind (или заглушки с ключом kind, "docker_down:<имя>") бывает цитата докера."""
    return re.split("[@:]", str(kind or ""), maxsplit=1)[0] in QUOTE_KINDS


def for_viewer(text, kind: str, markup: bool = False):
    """Текст алерта вида kind для учетки без права на логи: без строк лога и без команды, которую цитирует докер."""
    if log_lines_of(kind):
        text = without_log_lines(text)
    if exits_of(kind):
        text = without_exit_lines(text, markup)
    return without_quotes(text, markup) if quotes_of(kind) else text


def log_lines_of(kind: str) -> bool:
    """Строки "↳" вида kind или заглушки с ключом kind ("log_errors", "logerr:<источник>") - текст с ноды."""
    kind = str(kind or "")
    return kind.split("@", 1)[0] in LOG_LINE_KINDS or kind.startswith(LOG_LINE_MUTES)


def _cut(s: str, n: int) -> str:
    s = " ".join(s.split()).rstrip(" ,;:-")
    return s if len(s) <= n else s[: n - 3].rstrip(" ,;:-") + "..."


def key(what: str) -> str:
    return _NUM.sub("#", what.lower())


def _obj(name: str) -> str:
    return _JOB.sub("", _POD.sub("", name))


def _split(s: str, sep: str = ", ") -> list[str]:
    """Разбить список по sep, не разрезая скобки: "a (x, y), b" -> ["a (x, y)", "b"]."""
    out, depth, cur, i = [], 0, "", 0
    while i < len(s):
        if s.startswith(sep, i) and depth == 0:
            out.append(cur)
            cur, i = "", i + len(sep)
            continue
        ch = s[i]
        depth += ch == "("
        depth -= ch == ")" and depth > 0
        cur += ch
        i += 1
    out.append(cur)
    return [x.strip() for x in out if x.strip()]


def _paren(s: str) -> tuple[str, str]:
    """"name (почему)" -> ("name", "почему"); без скобок в конце - (s, "")."""
    m = re.match(r"^(.*?)\s*\(([^()]*(?:\([^()]*\)[^()]*)*)\)$", s)
    return (m.group(1), m.group(2)) if m and m.group(1) else (s, "")


def _body(text: str) -> tuple[str, list[str]]:
    lines = [ln.strip() for ln in (text or "").split("\n") if ln.strip()]
    if not lines:
        return "", []
    first = lines[0]
    body = first.split(" — ", 1)[1] if " — " in first else _HEAD.sub("", first)
    body = re.sub(r"\s*·\s*монитор\s*$", "", body)
    body = _AGO.sub("", body).strip()
    extra = [ln.lstrip("↳").strip() for ln in lines[1:]]
    # "↳ и еще сайты на том же сервере" - не подробность этой беды
    return body, [ln for ln in extra if ln and not ln.startswith("и ")]


def _part(s: str, sep: str = ": ") -> tuple[str, str]:
    """Разрезать по первому sep вне скобок: двоеточие внутри "(на хосте: ...)" не граница."""
    depth = 0
    for i, ch in enumerate(s):
        depth += ch == "("
        depth -= ch == ")" and depth > 0
        if depth == 0 and s.startswith(sep, i):
            return s[:i], s[i + len(sep):]
    return s, ""


def _generic(item: str, extra: list[str]) -> list[tuple[str, str]]:
    head, tail = _part(item)
    if not tail:
        what, why = _paren(head)
        if not why and len(what) > 40 and ", " in what:
            # "репозиторий чартов недоступен, развернутое работает, ..." - суть до запятой
            what, why = _part(what, ", ")
            why = extra[0] if extra else why
        return [(what, why or (extra[0] if extra else ""))]
    # "дамп-CronJob не отрабатывает (приостановлен / прогон упал): ns/name (почему)"
    head = re.sub(r"\s*\([^()]*\)$", "", head)
    tail = _NGINX_TS.sub("", tail)
    tail = re.sub(r"^\d+ шт\.: ", "", tail)
    # пояснение в конце ("- взлом даст root на сервере") и второе двоеточие - уже не суть
    tail = _part(re.sub(r" - [^()]*$", "", tail))[0]
    parts = _split(tail)
    if any(_paren(p)[1] for p in parts):
        # список объектов с причинами: каждый - своя строка
        out = []
        for p in parts[:_ITEMS_MAX]:
            p = re.sub(r" и еще \d+$", "", p)
            name, why = _paren(p)
            out.append((f"{head}: {_obj(name)}", why))
        return out
    tail = tail.split(". ")[0].split(" - ")[0]
    return [(head, tail or (extra[0] if extra else ""))]


def _units(body: str, extra: list[str]) -> list[tuple[str, str]] | None:
    m = re.match(r"^упал (\S+): (.+)$", body)
    if m:
        unit, why = m.groups()
        if extra and (why.startswith("код") or why.startswith("ошибка")):
            why += ": " + extra[0].removeprefix(unit + ": ")
        return [(f"упал {unit}", why)]
    m = re.match(r"^упали юниты: (.+?)(?: и еще \d+)?$", body)
    if m:
        return [(f"упал {u}", w) for u, w in (_paren(p) for p in _split(m.group(1))[:_ITEMS_MAX])]
    return None


def _restarts(body: str, extra: list[str]) -> list[tuple[str, str]] | None:
    # с агента 2.43 поды идут каждый своей строкой и с причиной прошлого завершения после двоеточия;
    # пачки (restarts.bursts) - беда в ноде или kube-api, а не в подах
    out = []
    for line in [body, *extra]:
        for item in _split(line, "; "):
            b = re.match(r"поды перезапускаются пачками: (\d+) раз", item)
            if b:
                out.append(("поды перезапускаются пачками", f"{b.group(1)} раз за сутки"))
                continue
            m = _RESTART.match(item)
            if m:
                what = "перезапускается под" if m.group(1) == "под" else "перезапускаются поды"
                out.append((f"{what} {_obj(m.group(2))}", f"{m.group(3)} раз за сутки" + (f": {m.group(4)}" if m.group(4) else "")))
    return out or None


_RESTART = re.compile(r"(под|поды) (\S+)(?: \(\d+ шт\.\))? перезапускал(?:ся|ись) (\d+) раз\S* за сутки(?:, последний [^:]+)?(?:: (.+))?$")


def _access(body: str, extra: list[str]) -> list[tuple[str, str]] | None:
    body = re.sub(r"^изменился доступ: ", "", body)
    out = []
    for item in _split(body, "; ")[:_ITEMS_MAX]:
        item = _KEYPRINT.sub("", item).split(", раньше")[0]
        out.append(_paren(item))
    return out


def _pct(body: str) -> list[tuple[str, str]] | None:
    # "CPU ходит вокруг порога: 3 срабатывания за 6 ч" - та же беда, что "CPU 96% >= 90%"
    flap = re.match(r"^(.+?) ходит вокруг порога", body)
    if flap:
        return [(f"{flap.group(1)} выше порога", "")]
    m = _PCT.match(body)
    if not m:
        return None
    name, cur, thr, det = m.groups()
    names = []
    if det:
        det = det.split(";")[0]
        det = det.split(": ", 1)[-1]
        det = re.sub(r"^.*? у ", "", det)
        names = [re.sub(r"\s+~?[\d.,]+\s*\S*$", "", x.strip()) for x in det.split(", ")]
    note = f"{cur}%" + (f": {', '.join(n for n in names[:3] if n)}" if names else "")
    return [(f"{name} выше порога", note)]


_STUCK_ONE = re.compile(r"^завис (.+?) \(PID \d+\) в ожидании диска или сети (.+?)(?:, wchan (\S+))?(?: - .*)?$")
_STUCK_ITEM = re.compile(r"^(.+?) \(PID \d+(?:, wchan (\S+))?\) (.+)$")


def _pressure(body: str, extra: list[str]) -> list[tuple[str, str]] | None:
    out = []
    for item in _split(body, "; "):
        head, _, tail = item.partition(": ")
        # зависшие (агент 2.40): "завис postgres (PID 4242) в ожидании диска или сети 7 мин, wchan x"
        # или перечень "зависли в ожидании диска или сети 3 процесса: postgres (PID 1) 9 мин, ..."
        one = _STUCK_ONE.match(item)
        if one:
            out.append((f"завис {one.group(1)}", one.group(2) + (f", wchan {one.group(3)}" if one.group(3) else "")))
            continue
        if head.startswith("зависли в ожидании диска или сети ") and "D-state" not in head:
            # хвост " - sda занят ..." (причина давления на диск) и " и еще N" - не процессы
            for p in _split(re.sub(r" и еще \d+$", "", tail.split(" - ")[0]))[:3]:
                m = _STUCK_ITEM.match(p)
                if m:
                    out.append((f"завис {m.group(1)}", m.group(3) + (f", wchan {m.group(2)}" if m.group(2) else "")))
            continue
        if "D-state" in head:
            procs = [re.sub(r"\s*\(\d+\)$", "", x) for x in _split(tail)]
            out.append(("процессы зависли в D-state", ", ".join(procs[:3])))
        else:
            dev = re.search(r"- (\w+) занят", tail)
            why = re.sub(r"^все процессы разом ", "", tail.split(" - ")[0])
            if dev and head.startswith("диск "):
                head = f"диск {dev.group(1)} {head[5:]}"
            out.append((head, why))
    return out or None


def _web5xx(body: str, extra: list[str]) -> list[tuple[str, str]] | None:
    pct = re.match(r"^([\d.]+)% запросов", body)
    # лог целиком, с доменами в скобках: "nginx (shop.example, api.shop.example +2)". По одному
    # имени контейнера непонятно, какой сайт падает
    site = re.search(r"Больше всего: (.+?) - \d+(?=, |\.|$| и ещё)", body)
    path = re.search(r"Чаще всего падает: (\S+)", body)
    # Historical messages also used "Почему" for a single minority observation.
    # Recheck its count before treating it as the explanation of the whole window.
    journal = re.search(r"(?:Почему|В журнале nginx): (.+?)(?:\. (?=[А-ЯA-Z])|\.?$)", body)
    # причина со счетчиком - до " - N": в старой истории в причине бывает запятая ("закрыл
    # соединение, не ответив - 41"), и _split по ", " отрезал бы хвост вместе со счетчиком
    head = re.match(r"(.+? - \d+)(?:, |$)", journal.group(1)) if journal else None
    first = head.group(1) if head else _split(journal.group(1))[0] if journal else ""
    counted = re.fullmatch(r"(.+) - (\d+)", first)
    reason, count = (counted.group(1), int(counted.group(2))) if counted else (first, 0)
    total = re.search(r"ошибкой 5xx \((\d+) из \d+\)", body)
    codes = re.search(r"Коды: (.+?)(?:\. |$)", body)
    errors = max(int(total.group(1)) if total else 0,
                 sum(int(n) for n in re.findall(r"\b5\d\d - (\d+)", codes.group(1))) if codes else 0)
    from app import web_upstream
    dominant = web_upstream.dominates(count, errors)
    if not pct:
        return None
    # helper 0.28: ingress-nginx отвечал 503 сам - у сервиса нет живых подов
    noep = re.search(r"Почему: нет живых подов у сервиса ([^\s,(]+)", body)
    if noep and dominant:
        return [(f"нет живых подов у сервиса {noep.group(1)}", f"{pct.group(1)}% запросов, nginx отвечает 503")]
    what = f"ошибки 5xx на {site.group(1)}" if site else "ошибки 5xx"
    return [(what, f"{pct.group(1)}% запросов" + (f", чаще {path.group(1)}" if path else "")
             + (f", {reason}" if dominant else f", в журнале nginx: {count} - {reason}" if counted
                else f", в журнале nginx: {reason}" if reason else ""))]


def _exposed(body: str, extra: list[str]) -> list[tuple[str, str]] | None:
    out = []
    for item in _split(re.sub(r"^открыто в интернет: ", "", body), "; ")[:_ITEMS_MAX]:
        m = re.match(r"^(.+? \d+)\s*(?:\(([^)]*)\))?", item)
        if m:
            out.append((f"открыт в интернет {m.group(1)}", m.group(2) or ""))
    return out or None


def _cert(body: str, extra: list[str]) -> list[tuple[str, str]] | None:
    m = re.match(r"^сертификат (.+?) (истек\S*|истекает[^(]*?)\s*(?:\(|,|$)", body)
    return [(f"сертификат {m.group(1)}", m.group(2))] if m else None


def _domain(body: str, extra: list[str]) -> list[tuple[str, str]] | None:
    m = re.match(r"^регистрация домена (\S+) (истекает через .+?|истекла.*?)\.?(?: \(|$)", body)
    return [(f"домен {m.group(1)}", m.group(2))] if m else None


_KINDS = {
    "units": _units,
    "kube_restarts": _restarts,
    "access_change": _access,
    "pressure": _pressure,
    "web_5xx": _web5xx,
    "domain": _domain,
    "exposed": _exposed,
    "web_cert": _cert,
}


def merge_notes(notes: list[str]) -> str:
    """"почему" для строки отчета из всех срабатываний (по времени). "96%: ffmpeg, prometheus"
    из разных срабатываний - пик и кто чаще всех ел; остальное - последнее."""
    if not notes:
        return ""
    pcts = [m for m in (re.match(r"^(\d+(?:\.\d+)?)%(?:: (.*))?$", n) for n in notes) if m]
    if pcts:
        top = max(float(m.group(1)) for m in pcts)
        names: dict[str, int] = {}
        for m in pcts:
            for x in (m.group(2) or "").split(", "):
                if x:
                    names[x] = names.get(x, 0) + 1
        best = sorted(names, key=lambda x: -names[x])[:3]
        return f"до {top:g}%" + (f": {', '.join(best)}" if best else "")
    return notes[-1]


def items(kind: str, text: str) -> list[tuple[str, str]]:
    """[(что, почему)] из текста алерта. "что" - конкретный объект беды, "почему" - коротко."""
    body, extra = _body(text)
    if not body:
        return []
    out = None
    if kind in _KINDS:
        out = _KINDS[kind](body, extra)
    if not out:
        out = _pct(body)
    if not out:
        out = [x for item in _split(body, "; ") for x in _generic(item, extra)]
    seen, res = set(), []
    for what, why in out[:_ITEMS_MAX]:
        what = what.strip()
        if what and key(what) not in seen:
            seen.add(key(what))
            res.append((_cut(what, WHAT_MAX), _cut(why, NOTE_MAX)))
    return res
