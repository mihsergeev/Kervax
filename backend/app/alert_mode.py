"""Режим алертов сервера (Server.alert_mode): "прод", "разработка" или "только аварии".

Повод третьего режима: тестовый сервер и песочница слали в Telegram OOM контейнеров с маленьким лимитом
и контейнеры с root. Про такие машины важно одно - жива ли она. "Разработка" (app/dev_mode.py) глушит
поведение приложений, а память, безопасность и бэкапы оставляет; "только аварии" глушит все, кроме
списка ниже.

Только аварии (loud): список белый - вид, которого в нем нет, молчит, новые виды тоже.
- offline - сервер не на связи, в том числе "связь то есть, то нет";
- disk, inode - только критичный порог (выключен - 95%): дальше писать некуда, и сервер встает. По
  нему эпизод и закрывается, а еще один заполненный раздел - новая авария;
- disk_health - только отказ: развалился массив, диск пропал, не отвечает или сам считает себя
  неисправным. Растущие ошибки и износ молчат;
- fs_readonly - раздел стал только для чтения: базы и сервисы на нем стоят. Еще один раздел - новая
  авария;
- pressure - только когда память кончилась на всем сервере (thrash). Нагрузка на диск и зависшие
  процессы молчат;
- oom - только когда память кончилась у всего хоста или в лимите почти на всю его память (поды ноды
  кластера вместе). Контейнер, уперевшийся в свой лимит, молчит.
До остального (температура, сеть, службы, бэкапы) дело доходит само: стало совсем плохо - сервер
перестает отвечать, и об этом придет offline.

Мониторы сайтов живут отдельно от сервера: режим их не касается, даже когда монитор привязан к серверу.

Промолчанное (оба тихих режима). Состояние алерта пишется, как будто сообщение ушло, поэтому после
возврата на "прод" старое не приходит залпом. Рядом ставится отметка "mq:<вид>" (у контейнеров, юнитов
и очередей - "mq:<вид>:<имя>"): об этом не говорили. По ней:
- отбой не уходит, в каком бы режиме сервер ни был к этому времени. Без отметки (о беде сказали) отбой
  уходит и в тихом режиме;
- промолчанное, которое стало аварией (диск 85% -> 95%), - новый алерт, а не продолжение."""
from __future__ import annotations

from datetime import datetime, timezone

from app import dev_mode, oom, report_data, tg_fmt

PROD, DEV, CRITICAL = "prod", "dev", "critical"
MODES = (PROD, DEV, CRITICAL)

# виды, которые могут прийти в режиме "только аварии"; при каком условии - loud()
CRITICAL_KINDS = frozenset({"offline", "disk", "inode", "disk_health", "fs_readonly", "pressure", "oom"})
_FAIL = 3  # критичный порог диска и отказ диска (fill_alert.CRIT, collector.disk_health_problems)

MARK = "mq:"
_CANCELLED = 2  # значение отметки: сообщение было в очереди и отменено, лента событий вида открыта
# где лежит "алерт открыт" у видов, у которых это не alert_state["<вид>"]
_STATE = {"backup_rotation": "rotation_stale", "backup_lock": "backup_locks", "backup_check": "backup_checks",
          "backup_prune": "backup_prunes", "backup_repo": "backup_repos"}


def of(s) -> str:
    mode = getattr(s, "alert_mode", None)
    return mode if mode in MODES else PROD


def loud(kind: str, level: int, ctx: dict | None = None) -> bool:
    """Авария ли это: приходит ли в режиме "только аварии". ctx - условие вида (_server_conditions):
    res у pressure, host у oom, items и _news (новое при открытом алерте) у disk_health."""
    ctx = ctx or {}
    if kind == "offline":
        return True
    if kind in ("disk", "inode", "fs_readonly"):
        return level >= _FAIL
    if kind == "disk_health":
        if ctx.get("_news"):
            # массив уже развалился и о нем сказали: еще один диск - новость, только если отказал и он
            failed = {k for lvl, k, _t in ctx.get("items") or [] if k and lvl >= _FAIL}
            return bool(failed & set(ctx.get("fresh") or ()))
        return level >= _FAIL
    if kind == "pressure":
        return level > 0 and ctx.get("res") == "thrash"
    return kind == "oom" and bool(ctx.get("host"))


def quiet(mode: str, kind: str, level: int = 0, ctx: dict | None = None) -> bool:
    """Беда этого вида не будит в этом режиме."""
    if mode == DEV:
        return dev_mode.quiet(kind)
    return mode == CRITICAL and not loud(kind, level, ctx)


def quiet_now(s, kind: str, level: int) -> bool:
    """То же по состоянию сервера: для списков, где условия вида под рукой нет."""
    return quiet(of(s), kind, level, {"res": (s.alert_state or {}).get("pressure_res")})


def said_outage(kind: str, text: str) -> bool:
    """Авария ли это, по тексту сообщения: для отправленных до появления notice["critical"]. Критичный
    уровень - первым эмодзи, кончившаяся память - своими словами (mem_starve.what). У oom - только
    про весь сервер (oom.WHAT_HOST): лимит контейнера и счетчик ядра без журнала - не авария."""
    if kind in ("disk", "inode", "disk_health", "fs_readonly"):
        return text.startswith(tg_fmt.LEVEL[_FAIL])
    return (kind == "pressure" and "Кончилась память" in text) or (kind == "oom" and oom.WHAT_HOST in text)


def quiet_message(mode: str, kind: str, notice: dict | None, text: str = "") -> bool:
    """Сообщение о беде не уходит. Авария ли это, записал srv_fire (notice["critical"]): к отправке
    условия вида уже нет. Не записано (алерт старой версии) - решает текст, если он дан. "known" -
    напоминание, сборщик отобрал его по видам сам."""
    if mode == CRITICAL:
        hot = (notice or {}).get("critical")
        return kind not in ("offline", "known") and not (said_outage(kind, text) if hot is None else hot)
    return mode == DEV and dev_mode.quiet(kind)


def is_open(st: dict, key: str) -> bool:
    """Открыт ли алерт с ключом отметки: "disk", "docker_down:web"."""
    kind, _, name = key.partition(":")
    if name:
        if kind in ("docker_down", "docker_loop"):
            return bool(((st.get("docker") or {}).get(name) or {}).get("alerted_" + kind[len("docker_"):]))
        if kind == "unit_loop":
            return bool(((st.get("unit_loops") or {}).get(name) or {}).get("alerted"))
        return kind == "queue" and bool((st.get("queues") or {}).get(name))
    value = st.get(_STATE.get(kind, kind))
    if isinstance(value, dict):
        # told - о ком сказали: сломанный сейчас мог быть придержан (collector.names_step)
        value = value.get("repos") or value.get("keys") or value.get("told")
    return bool(value)


def open_items(st: dict, kind: str) -> list[str]:
    """Вещи вида с открытым алертом: контейнеры, юниты в цикле, очереди."""
    where = {"docker_down": "docker", "docker_loop": "docker", "unit_loop": "unit_loops", "queue": "queues"}[kind]
    return sorted(n for n in st.get(where) or {} if is_open(st, f"{kind}:{n}"))


def told(st: dict, key: str) -> bool:
    """Об открытом алерте говорили: не промолчали ни из-за режима, ни как повтор или распорядок."""
    return is_open(st, key) and not any(st.get(k) for k in (MARK + key, f"{key}_hush", f"{key}_quiet"))


# виды с алертом на каждую вещь: где состояние, сломана ли вещь сейчас, ждет ли выдержки
_ITEMS = {"docker_down": ("docker", ("down", "alerted_down"), "down_since"),
          "docker_loop": ("docker", ("loop", "alerted_loop"), ""),
          "unit_loop": ("unit_loops", ("alerted",), "")}


def broken_items(s, now: datetime, waiting: bool = False) -> dict[str, tuple[list[str], bool]]:
    """Сломанное, чего нет в alert_state уровнем под именем вида: {вид: ([имена], все ли заглушено)} -
    контейнеры, юниты в цикле, очереди и репозитории сервера бэкапов. waiting - и то, что еще ждет
    выдержки. Для сводок: без него команда /status отвечала "все в порядке" при лежащем контейнере."""
    st = s.alert_state or {}
    off = set(s.alert_mutes or [])
    for k, until in (s.alert_snoozes or {}).items():
        try:
            t = datetime.fromisoformat(str(until))
        except ValueError:
            continue
        if (t if t.tzinfo else t.replace(tzinfo=timezone.utc)) > now:
            off.add(k)
    found: dict[str, list[str]] = {}
    for kind, (where, flags, since) in _ITEMS.items():
        found[kind] = [n for n, cs in (st.get(where) or {}).items() if isinstance(cs, dict) and (
            any(cs.get(f) for f in flags) or (waiting and since and cs.get(since)))]
    found["queue"] = [n for n, on in (st.get("queues") or {}).items() if on] + (
        [n for n in st.get("queues_since") or {} if not (st.get("queues") or {}).get(n)] if waiting else [])
    out = {}
    for kind, names in found.items():
        prefix = {"unit_loop": "unit", "queue": "qstuck"}.get(kind, kind)  # чем глушат вещь (tg_buttons.ITEM_MUTE)
        loud_ = sorted(n for n in names if f"{prefix}:{n}" not in off)
        if names:
            out[kind] = (loud_ or sorted(names), not loud_)
    for kind in (*_STATE, "backup_mirror"):
        if is_open(st, kind):
            out[kind] = ([], False)
    return out


def sweep(st: dict) -> bool:
    """Снять отметки с того, что закрылось без отбоя (заглушили, контейнер удалили). Серия мигания
    (flap_<вид>_muted) закрывается своим отбоем, отметка ждет его."""
    gone = [k for k in st if k.startswith(MARK) and (not st[k] or not (
        is_open(st, k[len(MARK):]) or st.get(f"flap_{k[len(MARK):]}_muted")))]
    for k in gone:
        del st[k]
    return bool(gone)


def cancelled(st: dict, message) -> dict:
    """Состояние после отмены сообщения в очереди: сервер перевели в тихий режим, пока оно ждало. Алерт
    записан открытым, как будто сообщение ушло, поэтому нужна та же отметка, что у промолчанного сразу."""
    key, notice = _key(message), getattr(message, "notice", None) or {}
    if notice.get("phase") == "event" and not str(notice.get("occurrence")).startswith("flap:"):
        return st
    return {**st, MARK + key: _CANCELLED} if is_open(st, key) or st.get(f"flap_{key}_muted") else st


def _key(message) -> str:
    name = (getattr(message, "notice", None) or {}).get("instance")
    return message.kind if name is None else f"{message.kind}:{name}"


def split_fires(sid: int, mode: str, before: dict, st: dict, msgs: list, states: list,
                now_apply: list) -> tuple[list, list]:
    """Тревоги одного сервера за тик: что отправить и что записать после доставки. Отметки
    промолчанного пишутся сразу (now_apply), если ничего не уходит; иначе ждут доставки вместе с тем,
    что уходит: не дошло - на следующем тике все повторится, промолчанное снова промолчит.
    before - состояние до тика, st - сейчас."""
    keep, states = [], list(states)
    for m in msgs:
        key, notice = _key(m), getattr(m, "notice", None) or {}
        if not quiet_message(mode, m.kind, notice):
            keep.append(m)
            if st.get(MARK + key):
                states.append((sid, MARK + key, None))
        # у разового события (перезагрузка, OOM) отбоя нет, у серии мигания есть
        elif ((notice.get("phase") != "event" or str(notice.get("occurrence")).startswith("flap:"))
                and not told(before, key)):
            now_apply.append((sid, MARK + key, st.get(MARK + key) or 1))
    if keep or not msgs:
        return keep, states
    now_apply.extend(states)
    return [], []


def split_recoveries(sid: int, st: dict, msgs: list, states: list, now_apply: list) -> tuple[list, list]:
    """Отбои одного сервера: уходят только те, о чьей беде говорили, в любом режиме. Отбой беды,
    отмененной в очереди, в очередь идет с пометкой: он закроет ленту вида, а отправка его отбросит.
    С открытой лентой следующая такая же беда сошла бы за повтор и не пришла."""
    keep, drop = [], []
    for m in msgs:
        mark = st.get(MARK + _key(m))
        (drop if mark else keep).append(m)
        if mark == _CANCELLED:
            m.unsaid = True
            keep.append(m)
    if not drop:
        return keep, states
    # "<вид>_was" - о чем говорили в прошлый раз: по нему скорое возвращение считается повтором и молчит
    was = {f"{m.kind}_was" for m in drop}
    states = [x for x in states if x[1] not in was] + [(sid, MARK + _key(m), None) for m in drop]
    if keep:
        return keep, states
    now_apply.extend(states)
    return [], []


def mark(s, problems: list[dict]) -> list[dict]:
    """Строки "Что сломано" сервера: не будящие в его режиме - с пометкой dev (серым, не на главной).
    Неразобранный отчет (report_data) остается как есть: без отчета панель не видит и аварий."""
    mode = of(s)
    for p in problems:
        kind = str(p.get("kind") or "")
        if quiet(mode, kind, int(p.get("level") or 0), p) and kind != report_data.KIND:
            p["dev"] = True
    return problems


def asked(s, mode: str | None, is_dev: bool | None) -> str:
    """Режим по правке из API. is_dev - прежнее поле: клиент, который знает только его, на сервере
    "только аварии" видит false и, присылая его обратно, режим не меняет."""
    if mode is not None:
        return mode
    if is_dev is None or (not is_dev and of(s) != DEV):
        return of(s)
    return DEV if is_dev else PROD
