"""Подключение нового сервера.

Повод: через 15 минут тишины после добавления (collector._NEW_SERVER_QUIET) от сервера разом
приходило все, что было на нем задолго до панели: юнит, упавший 241 день назад, сертификат,
истекший год назад, 23 репозитория бэкапов, docker-сокет у прокси. С одной ноды 9 алертов за
полчаса, и ни один не про то, что сломалось сейчас.

Пока подключение не закрыто (человеком в карточке или само через ONBOARD_MAX от первого отчета
агента):
- алертом уходят только офлайн, критичный диск и раздел, который стал только для чтения: про них надо
  знать сразу;
- пороговые проблемы придерживаются без записи состояния: они видны в карточке и в "Что
  сломано", но в Telegram не идут; что починилось само за это время (шум установки), так и не
  придет;
- события (перезагрузка, новый порт, доступ, бэкап-сервер) не отправляются, но их отметка
  двигается, как будто сообщение ушло: после закрытия старое не придет;
- при закрытии то, что все еще сломано, становится известной проблемой ("было при
  подключении", app/known.py): алерт придет, если станет хуже или сломается новое. Так же лежащие
  контейнеры, контейнеры и юниты в цикле и переполненные очереди, о которых промолчали: по именам
  (INST). Поднялся - имя уходит из отметки без отбоя, упал снова - обычный алерт;
- критичное (critical) известным не становится: после закрытия о нем приходит обычный алерт."""

from datetime import datetime, timedelta, timezone

from app import alert_mode, fs_readonly

ONBOARD_MAX = timedelta(days=1)
KNOWN_TEXT = "было при подключении"
# виды с алертом на каждую вещь, о которых промолчали при подключении: alert_state {вид: [имена]}
INST = "known_inst"
# виды, которые уходят алертом и во время подключения
_SEND = frozenset({"offline", "disk", "inode", "fs_readonly"})
# их отметки в состоянии остаются в очереди вместе с сообщением (запишутся, когда дошло)
_SEND_STATE = frozenset({"offline", "offline_said", "offline_probe", "offline_before",
                         "disk", "disk_val", "inode", "inode_val", "fs_readonly", "fs_readonly_sig",
                         "fs_readonly_told", "fs_readonly_said"}) | frozenset(f"{kind}_told_lvl" for kind in _SEND)


def _aware(t: datetime | None) -> datetime | None:
    if t is None:
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def start(s) -> datetime | None:
    """С чего считается подключение: с первого отчета агента. Агента поставили через неделю
    после заведения сервера - отсчет с его первого отчета, а не с заведения."""
    return _aware(getattr(s, "first_report_at", None) or getattr(s, "created_at", None))


def until(s) -> datetime | None:
    st = start(s)
    return st + ONBOARD_MAX if st else None


def active(s, now: datetime) -> bool:
    """Идет подключение: сервер заведен в панели (метка "onboard" в состоянии алертов, ее ставит
    create_server), его еще не закрыли, и с первого отчета не прошло ONBOARD_MAX."""
    if getattr(s, "onboard_done_at", None) is not None or not (getattr(s, "alert_state", None) or {}).get("onboard"):
        return False
    st = start(s)
    return st is not None and now - st < ONBOARD_MAX


def cond_ok(key: str, level: int) -> bool:
    """Пороговое условие уходит алертом и во время подключения: недоступен, критичный диск,
    раздел только для чтения."""
    return key == "offline" or (key in ("disk", "inode", "fs_readonly") and level >= 3)


def msg_ok(kind: str) -> bool:
    return kind in _SEND


def state_kept(key: str) -> bool:
    return key in _SEND_STATE


def critical(key: str, level: int, ctx: dict) -> bool:
    """Это прятать в известные нельзя: место на диске, массивы и умершие диски, память сервера, раздел
    только для чтения (недоступность известной не бывает вовсе)."""
    return (key in ("mem", fs_readonly.KIND) or (key in ("disk", "inode") and level >= 2)
            or (key == "disk_health" and any(str(x).startswith("raid") for x in ctx.get("sig") or []))
            or alert_mode.loud(key, level, ctx))


def silenced(st: dict, kind: str) -> tuple[list[str], str | None]:
    """Вещи вида с открытым алертом, о которых промолчали, и с какого времени они сломаны."""
    names = [n for n in alert_mode.open_items(st, kind) if st.get(f"{alert_mode.MARK}{kind}:{n}")]
    since = []
    for n in names:
        if kind == "queue":
            since.append((st.get("queues_since") or {}).get(n))
            continue
        cs = (st.get("unit_loops" if kind == "unit_loop" else "docker") or {}).get(n) or {}
        first = (cs.get("hits") or [[None]])[0]
        since.append(cs.get("down_since") if kind == "docker_down" else
                     (cs.get("loops") or [None])[0] if kind == "docker_loop" else first[0] if first else None)
    return names, min((str(x) for x in since if x), default=None)


def known_entry(by: str, now: datetime, level: int, sig=None, since: str | None = None) -> dict:
    """Известная проблема из того, что было при подключении. Уровень и что именно сломано пишем
    сразу: снимок на следующем тике принял бы за "как было" и то, что успело стать хуже."""
    return {"text": KNOWN_TEXT, "by": by or "авто", "at": now.isoformat(), "until": None, "onboard": True,
            "level": int(level), "sig": sorted(map(str, sig)) if sig else None, "since": since or now.isoformat()}


def split(sid: int, msgs: list, states: list, now_apply: list) -> tuple[list, list]:
    """Сообщения и отметки одного сервера на подключении: что отправить и что записать сразу.
    Отметки придержанных событий пишутся сразу, как будто сообщение дошло: после закрытия
    подключения старое не придет."""
    keep = [m for m in msgs if msg_ok(getattr(m, "kind", ""))]
    for m in msgs:
        notice = getattr(m, "notice", None) or {}
        if not msg_ok(getattr(m, "kind", "")) and notice.get("instance") is not None:
            # контейнер, юнит в цикле, очередь: отметка "промолчали" (app/alert_mode.py)
            now_apply.append((sid, f"{alert_mode.MARK}{m.kind}:{notice['instance']}",
                              None if notice.get("phase") == "recovery" else 1))
    kept_states = []
    for e in states:
        if keep and state_kept(e[1]):
            kept_states.append(e)
        else:
            now_apply.append(e)
    return keep, kept_states


def destinations(cfg: dict, group: str) -> dict:
    """Куда пойдут алерты сервера этой группы: основной чат и чаты по группам (имена, без id)."""
    if not cfg.get("telegram_token"):
        return {"tg": False, "main": False, "chats": []}
    routes = cfg.get("routes") or {}
    hits = [r for r in routes.get("chats") or [] if group and group in r.get("server_groups", [])]
    main = bool(cfg.get("telegram_chat")) and (routes.get("main") != "rest" or not hits)
    return {"tg": True, "main": main, "chats": [r.get("name") or "" for r in hits]}
