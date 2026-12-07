"""Воркеры под supervisor и pm2: упал, не запускается, крутится в перезапусках.

Воркер очереди, слушатель или демон под supervisord или pm2 не виден ни systemd, ни Docker:
supervisor перезапускает его сам, после нескольких неудачных запусков сдается (FATAL), и никто
не замечает, пока работа не встанет. Helper workers-setup раз в минуту спрашивает каждый
supervisord и pm2 ноды (Docker, поды, хост) об их программах: extras "workers" -
{"v": 1, "ts", "daemons": [{"kind": "supervisor" | "pm2", "where", "progs": [{"name", "state",
"since", "up", "pid", "exit", "r15", "r60", "p60", "desc", "log"}]}], "skipped": [{"where", "kind", "why"}]}.
r15 и r60 - сколько раз программа поднималась после падения за 15 минут и за час (helper считает по
смене времени старта), p60 - плановых перезапусков за час (с 0.3: вышла с кодом 0, проработав
минуту и больше, - слушатель очереди, который обработал пачку и вышел), log - последняя строка
лога у упавшей или недавно запущенной.

Копии одной программы (numprocs у supervisor: "listen:listen_00".."listen_14", кластер pm2:
"api:0".."api:3") - одна беда с ключом "<демон>|<программа>": пятнадцать копий, которые падают
по очереди, - одно сообщение, а не пятнадцать.

Беда (problems):
- supervisor сдался (FATAL) или pm2 перестал поднимать (errored) - проблема: воркер не работает;
- BACKOFF дольше BACKOFF_S - проблема: supervisor все еще пробует, но запуститься не выходит;
- завершился с ненулевым кодом и не перезапускается (EXITED, autorestart=false) - предупреждение;
- работает, но перезапустился LOOP_MIN раз за 15 минут - предупреждение: падает и поднимается.
  Алерт и строка в "Что сломано" - только если так держится LOOP_HOLD (loop_update): слушатель
  очереди ночью трижды за пару минут перезапустился и через 10 минут работал как ни в чем не бывало,
  а пришли и тревога, и "снова работают". Короткий эпизод виден в разделе "Воркеры".
Остановленную руками (STOPPED, pm2 stopped) не судим: это решение человека.

Заглушить воркер можно насовсем (alert_mutes "worker:<ключ>") или на время (alert_snoozes с тем
же ключом); ключ - "Supervisor, контейнер app|queue-listen".
"""
from __future__ import annotations

import re
from collections import Counter
from datetime import datetime, timedelta, timezone

from app import tg_fmt
from app.models import Server
from app.queue_watch import where_in, where_text

MUTE_PREFIX = "worker:"
BACKOFF_S = 180  # BACKOFF дольше трех минут - не переходное состояние, а не запускается
LOOP_MIN = 3  # перезапусков за 15 минут - падает и поднимается
LOOP_HOLD = 1800  # падает и поднимается полчаса - уже не эпизод, который пройдет сам
LOOP_GAP = 900  # перерыв в перезапусках короче 15 минут - тот же эпизод
LOOP_STATE = "workers_loop"  # ключ alert_state: {ключ беды: [с какого, последний раз]}
MAX_AGE = 600  # блок старше 10 минут - helper встал, судить не по чему
_UNIX_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_MAX_TIMESTAMP = 253402300799
KIND_LABEL = {"supervisor": "Supervisor", "pm2": "PM2"}
_SKIP_WHY = {"auth": "не пустил по паролю из его конфига", "norpc": "у supervisord не включен сокет управления",
             "noconf": "не нашелся конфиг supervisord", "nolib": "не нашелся клиент pm2",
             "down": "не ответил", "nopython": "supervisord пода работает от root, а на хосте нет python3 - его сокет недоступен",
             "cgroup": "не удалось войти в cgroup контейнера - опрос не запускался",
             "memory": "у контейнера меньше 64 МиБ до лимита памяти - опрос не запускался, чтобы его не убил OOM",
             "frozen": "контейнер приостановлен (freeze) - опрос не запускался"}


def _valid_program(p: object) -> bool:
    if not isinstance(p, dict) or not all(isinstance(p.get(k), str) and p[k] for k in ("name", "state")):
        return False
    try:
        return (0 <= int(p.get("since") or 0) <= _MAX_TIMESTAMP
                and all(0 <= int(p.get(k) or 0) <= 2**63 - 1 for k in ("up", "r15", "r60", "p60"))
                and (p.get("exit") is None or type(p["exit"]) is int and abs(p["exit"]) <= 2**31))
    except (TypeError, ValueError, OverflowError):
        return False


def block(rep: dict) -> dict | None:
    extras = (rep or {}).get("extras")
    b = extras.get("workers") if isinstance(extras, dict) else None
    if not isinstance(b, dict) or b.get("v") != 1:
        return None
    try:
        ts = float(b.get("ts") or 0)
        ref = float(rep.get("clock_unix") or 0) or datetime.now(timezone.utc).timestamp()
    except (TypeError, ValueError, OverflowError):
        return None
    if not (0 < ts <= _MAX_TIMESTAMP and 0 < ref <= _MAX_TIMESTAMP) or abs(ref - ts) > MAX_AGE:
        return None
    raw_daemons = b.get("daemons")
    skipped = b.get("skipped")
    complete = isinstance(raw_daemons, list) and not skipped
    daemons = []
    for daemon in raw_daemons if isinstance(raw_daemons, list) else []:
        if (not isinstance(daemon, dict) or not isinstance(daemon.get("progs"), list)
                or not all(isinstance(daemon.get(k), str) and daemon[k] for k in ("kind", "where"))):
            complete = False
            continue
        progs = [p for p in daemon["progs"] if _valid_program(p)]
        complete = complete and len(progs) == len(daemon["progs"])
        daemons.append({**daemon, "progs": progs})
    return {"ts": int(ts), "daemons": daemons, "skipped": skipped if isinstance(skipped, list) else [],
            "_complete": complete}


def daemons(rep: dict) -> list[dict]:
    """Демоны с программами: {"kind", "label", "where" (словами), "source" (часть ключа), "progs"}"""
    b = block(rep)
    out = []
    for d in (b or {}).get("daemons") or []:
        kind = str(d.get("kind") or "")
        label = KIND_LABEL.get(kind, kind)
        wt = where_text(str(d.get("where") or ""))
        out.append({"kind": kind, "label": label, "where": wt, "source": f"{label}, {wt}", "progs": d["progs"],
                    "ts": int(b.get("ts") or 0)})
    return out


def skipped(rep: dict) -> list[dict]:
    """Демоны, которых helper не смог спросить: {"where", "why"} словами"""
    b = block(rep)
    out = []
    for x in (b or {}).get("skipped") or []:
        if isinstance(x, dict):
            label = KIND_LABEL.get(str(x.get("kind") or ""), str(x.get("kind") or ""))
            out.append({"where": f"{label}, {where_text(str(x.get('where') or ''))}",
                        "why": _SKIP_WHY.get(str(x.get("why") or ""), str(x.get("why") or ""))})
    return out


def key(d: dict, p: dict) -> str:
    return f"{d['source']}|{p.get('name') or ''}"


# копия программы: "listen:listen_00" (process_name по умолчанию у numprocs), "listen:listen-3",
# "api:2" (кластер pm2); "grp:mailer" - отдельная программа группы, не копия
_COPY = re.compile(r"^(.+):(?:\1[_-]?)?(\d+)$")


def program_of(name: str) -> str | None:
    m = _COPY.match(name or "")
    return m.group(1) if m else None


def program_key(k: str) -> str:
    """Ключ копии - ключ программы ("src|listen:listen_00" - "src|listen"), остальные как есть"""
    src, _, name = k.rpartition("|")
    g = program_of(name)
    return f"{src}|{g}" if src and g else k


def _groups(d: dict) -> Counter:
    """Сколько копий у каждой программы демона; программа с одной копией - не группа"""
    return Counter(g for g in (program_of(str(p.get("name") or "")) for p in d["progs"]) if g)


def mute_key(d: dict, p: dict, groups: Counter | None = None) -> str:
    """Ключ беды и мьюта: у копии - программа, у остальных - имя"""
    g = program_of(str(p.get("name") or ""))
    cnt = groups if groups is not None else _groups(d)
    return f"{d['source']}|{g}" if g and cnt[g] >= 2 else key(d, p)


def _plural(n: int, one: str, few: str, many: str) -> str:
    n = abs(n)
    if n % 10 == 1 and n % 100 != 11:
        return one
    return few if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14 else many


def _sustained_backoff(d: dict, p: dict) -> bool:
    since = int(p.get("since") or 0)
    return p.get("state") == "BACKOFF" and since > 0 and int(d.get("ts") or 0) - since >= BACKOFF_S


def trouble(d: dict, p: dict) -> tuple[int, str] | None:
    """(уровень, что с ним) или None, если все в порядке"""
    st = str(p.get("state") or "")
    exit_code = p.get("exit")
    if st == "FATAL":
        return 2, "не запускается, supervisor перестал его поднимать"
    if st == "errored":
        return 2, "не запускается, pm2 перестал его поднимать"
    if _sustained_backoff(d, p):
        return 2, "не может запуститься, supervisor пробует снова и снова"
    if st == "EXITED" and isinstance(exit_code, int) and exit_code != 0:
        return 1, f"завершился с кодом {exit_code} и не перезапускается"
    r15 = int(p.get("r15") or 0)
    if r15 >= LOOP_MIN and st in ("RUNNING", "STARTING", "BACKOFF", "online", "launching"):
        return 1, f"падает и поднимается: {r15} {_plural(r15, 'перезапуск', 'перезапуска', 'перезапусков')} за 15 минут"
    return None


def _state(d: dict, p: dict) -> str:
    """Что с воркером одним словом (как в trouble): dead - не поднимают, backoff - не может
    запуститься, exit - вышел с ошибкой, loop - падает и поднимается"""
    st = str(p.get("state") or "")
    if st in ("FATAL", "errored"):
        return "dead"
    if _sustained_backoff(d, p):
        return "backoff"
    if st == "EXITED":
        return "exit"
    return "loop"


def muted_keys(s: Server, now: datetime) -> set[str]:
    keys = {m[len(MUTE_PREFIX):] for m in (s.alert_mutes or []) if m.startswith(MUTE_PREFIX)}
    for k, until in (getattr(s, "alert_snoozes", None) or {}).items():
        if not str(k).startswith(MUTE_PREFIX):
            continue
        try:
            u = datetime.fromisoformat(str(until))
        except ValueError:
            continue
        if (u if u.tzinfo else u.replace(tzinfo=timezone.utc)) > now:
            keys.add(k[len(MUTE_PREFIX):])
    return keys


def _all(s: Server) -> list[dict]:
    out = []
    for d in daemons(s.last_report or {}):
        groups = _groups(d)
        bad: dict[str, list] = {}
        for p in d["progs"]:
            t = trouble(d, p)
            if t is not None:
                bad.setdefault(mute_key(d, p, groups), []).append((p, t))
        for k, items in bad.items():
            # худшая копия говорит за всех: выше уровень, больше перезапусков
            p, (lvl, why) = max(items, key=lambda x: (x[1][0], int(x[0].get("r15") or 0)))
            g = program_of(str(p["name"])) if len(items) > 1 else None
            text = f"воркер {g or p['name']} ({d['source']}) {why}"
            if g:
                n, total = len(items), groups[g]
                text += f" - так {n} {_plural(n, 'копия', 'копии', 'копий')} из {total}"
            log = str(p.get("log") or p.get("desc") or "").strip()
            if log:
                text += f"\n↳ {log[:200]}"
            since = min(int(x.get("since") or d["ts"] or 0) for x, _t in items)
            out.append({"key": k, "name": g or str(p["name"]), "source": d["source"], "level": lvl, "why": why,
                        "text": text, "since": (_UNIX_EPOCH + timedelta(seconds=since)).isoformat(),
                        "copies": [key(d, x) for x, _t in items],
                        # для короткого алерта: где (словами), сколько копий в беде, что с ним, код выхода
                        "where": d["where"], "n": len(items), "state": _state(d, p),
                        "exit": p.get("exit") if isinstance(p.get("exit"), int) else None})
    out.sort(key=lambda x: (-x["level"], x["key"]))
    return out


def loop_update(state: dict | None, s: Server, now: datetime) -> dict:
    """С какого момента воркер падает и поднимается (LOOP_STATE). Перерыв короче LOOP_GAP эпизод не
    прерывает: r15 то дотягивает до порога, то нет"""
    old = state if isinstance(state, dict) else {}
    if block(s.last_report or {}) is None:
        return old
    ts = int(now.timestamp())
    out = {k: [int(v[0]), int(v[1])] for k, v in old.items()
           if isinstance(v, list) and len(v) == 2 and ts - int(v[1]) <= LOOP_GAP}
    for x in _all(s):
        if x["state"] == "loop":
            out[x["key"]] = [out[x["key"]][0], ts] if x["key"] in out else [ts, ts]
    return out


def _held(s: Server, x: dict, now: datetime) -> bool:
    """Падает и поднимается дольше LOOP_HOLD или о нем уже сказали, пока алерт открыт"""
    st = s.alert_state or {}
    v = (st.get(LOOP_STATE) or {}).get(x["key"])
    if isinstance(v, list) and len(v) == 2 and now.timestamp() - int(v[0]) >= LOOP_HOLD:
        return True
    if not st.get("workers"):
        return False
    # до 1.4.273 перечень был по копиям: о программе уже сказано
    said = [str(k) for k in [*(st.get("workers_told") or []), *(st.get("workers_sig") or [])]]
    told = {*said, *(program_key(k) for k in said)}
    return x["key"] in told


def problems(s: Server, now: datetime) -> list[dict]:
    """Воркеры в беде, без заглушенных: {"key", "name", "source", "level", "why", "text", "since"}. Копии
    программы заглушены и мьютом программы, и когда заглушена каждая (мьюты до 1.4.273 были по копиям).
    Падает и поднимается - только после выдержки (_held)"""
    muted = muted_keys(s, now)
    return [x for x in _all(s) if x["key"] not in muted and not all(c in muted for c in x["copies"])
            and (x["state"] != "loop" or _held(s, x, now))]


_WHAT = {"dead": ("Воркер не запускается", "Воркеры не запускаются"),
         "backoff": ("Воркер не может запуститься", "Воркеры не могут запуститься"),
         "exit": ("Воркер завершился с ошибкой", "Воркеры завершились с ошибкой"),
         "loop": ("Воркер падает и поднимается", "Воркеры падают и поднимаются")}


def tg_short(wp: list[dict]) -> tuple[str, list[str]] | None:
    """Короткий алерт по problems(): "Воркеры падают и поднимаются / queue-listen x11 в
    worker-a". Что - про худший (первый), остальные воркеры именами"""
    if not wp:
        return None
    x = wp[0]
    st = x.get("state") or "loop"
    n = int(x.get("n") or 1)
    many = n > 1 or any((y.get("state") or "loop") == st for y in wp[1:])
    what = _WHAT.get(st, _WHAT["loop"])[1 if many else 0]
    fact = str(x["name"]) + (f" x{n}" if n > 1 else "") + " " + where_in(x.get("where") or "")
    if st == "exit" and x.get("exit") is not None:
        fact += f", код {x['exit']}"
    facts = [fact]
    rest = [y["name"] for y in wp[1:] if y["name"] != x["name"]]
    if rest:
        facts.append(tg_fmt.fact("Еще", tg_fmt.names(rest)))
    return what, facts


def view(s: Server, now: datetime) -> list[dict] | None:
    """Для раздела "Воркеры": демоны с программами, у каждой "key", беда ("level", "why") и мьют
    ({"perm": True} | {"until": iso})"""
    ds = daemons(s.last_report or {})
    if not ds:
        return None
    muted = muted_keys(s, now)
    perm = {m[len(MUTE_PREFIX):] for m in (s.alert_mutes or []) if m.startswith(MUTE_PREFIX)}
    snz = {str(k)[len(MUTE_PREFIX):]: str(v) for k, v in (getattr(s, "alert_snoozes", None) or {}).items()
           if str(k).startswith(MUTE_PREFIX)}
    out = []
    for d in ds:
        progs = []
        groups = _groups(d)
        for p in d["progs"]:
            k, mk = key(d, p), mute_key(d, p, groups)
            t = trouble(d, p)
            row = {"name": str(p["name"]), "state": str(p.get("state") or ""), "up": int(p.get("up") or 0),
                   "since": int(p.get("since") or 0), "r15": int(p.get("r15") or 0), "r60": int(p.get("r60") or 0),
                   "p60": int(p.get("p60") or 0), "exit": p.get("exit") if isinstance(p.get("exit"), int) else None,
                   "key": k, "mkey": mk}
            if p.get("log") or p.get("desc"):
                row["log"] = str(p.get("log") or p.get("desc"))[:300]
            if t is not None:
                row["level"], row["why"] = t
            if mk in perm or k in perm:
                row["mute"] = {"perm": True}
            elif mk in muted and mk in snz:
                row["mute"] = {"until": snz[mk]}
            elif k in muted and k in snz:
                row["mute"] = {"until": snz[k]}
            progs.append(row)
        out.append({"kind": d["kind"], "label": d["label"], "where": d["where"], "source": d["source"],
                    "ts": d["ts"], "progs": progs})
    return out
