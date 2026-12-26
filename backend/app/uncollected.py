"""Чего агент не узнал в этом отчете: источник молчит (systemd, диск, LLM), кластер не ответил.

Агент 2.83 говорит об этом сам: uncollected - источники, у которых нет ответа дольше 15 минут или с
самого старта агента, а в снимке кластера - признаки nodeports_complete, volumes_complete и
routes_complete. Пустой раздел тогда значит "не знаем", а не "больше нет": на приеме на его место
встает прежний, алерты бэкапа ждут, прогноз дисков не пересчитывается, а в карточке видно, что именно
панель сейчас не видит. Старый агент полей не шлет - все как раньше.

Прежнее держится, пока источник не ответит, а сами по нему алерты молчат (app/unobserved.py). Поэтому
молчание дольше суток - свой алерт (KIND): бэкап мог перестать сниматься, и узнать об этом больше
неоткуда. Туда же, но через час - поля отчета, которые панель не смогла прочитать (FIELDS): какие алерты
из-за них приостановлены (held).
Открытые алерты молчащего источника живут трое суток (unobserved.LOST) и закрываются без сообщения."""

from __future__ import annotations

import re
from datetime import datetime, timezone

from app import alert_mode, alerts, dev_mode, report_data, unobserved

KEY = "uncollected"
# в отчете: источник -> с какого времени (часы панели) он молчит без перерыва
SINCE = "uncollected_since"
KIND = "agent_blind"
AGENT = (2, 83)  # раньше агент об источниках не говорил
ALERT_AFTER = 24 * 3600
FIELDS_AFTER = 3600  # поле не того вида само не вернется, а алерты по нему молчат: сутки ждать нечего
FIELDS_CLEAR = 1800  # столько подряд отчеты целые - поле вернулось
_GAP = 600  # перерыв между отчетами длиннее этого - сервер молчал: о полях он ничего не говорит
# в отчете: сколько всего панель не читала поля, на которых держатся алерты, и какие (note)
UNREAD = "fields_unread"
# в отчете: раздел кластера -> с какого времени он прежний, а не прочитанный
KEPT = "kube_kept_since"
# прежний раздел кластера живет не вечно: доступ к нему могли и отобрать (403 каждый раз)
KEEP = 24 * 3600
NAMES = {"backup": "бэкап", "clock": "часы", "disks": "диски", "llm": "LLM-сервисы", "services": "очереди и базы"}
FIELDS = "fields"  # в алерте: прием выбросил поля, на которых держатся алерты
# заглушили все алерты источника на этом сервере (или в режиме "разработка" они молчат сами) - и молчание
# его не интересно. У FIELDS это виды самих полей
_ALERTS = {"backup": ("backup_failed", "backup_stale"), "clock": ("clock",), "disks": ("disk",), "llm": ("llm",),
           "services": ("queue", "queue_stuck")}
# итог и время запуска юнита: без метрики restic их знает только systemd
_RUN = ("service_result", "last_backup_ts", "duration_sec", "full_duration_sec", "started_ts", "ts_source")
_KUBE = {"nodeports": "nodeports_complete", "volumes": "volumes_complete", "route_hosts": "routes_complete"}


def sources(rep: object) -> set[str]:
    v = rep.get(KEY) if isinstance(rep, dict) else None
    return {x for x in v if isinstance(x, str) and x in NAMES} if isinstance(v, list) else set()


def carry(prev: object, rep: dict, now_ts: float) -> None:
    """Неузнанное в новом отчете (на месте) - из прежнего отчета prev."""
    prev, miss = prev if isinstance(prev, dict) else {}, sources(rep)
    for k in (KEY, SINCE, KEPT, UNREAD):  # rep бывает копией prev (разовая проверка): прежние метки не его
        rep.pop(k, None)
    if miss:
        rep[KEY], old = sorted(miss), _times(prev, SINCE)
        rep[SINCE] = {k: old.get(k, now_ts) for k in rep[KEY]}
    # вместе с прежним блоком едут и отметки о полях, которых в нем не хватило: иначе он выглядит целым
    held: set[str] = set()
    for k in miss & {"backup", "llm", "services"}:
        if not rep.get(k) and prev.get(k):
            rep[k] = prev[k]
            held.add(k)
    bk, bw = rep.get("backup"), prev.get("backup")
    if "backup" in miss and isinstance(bk, dict) and isinstance(bw, dict) and bw.get("ts_source") == "systemd" \
            and not bk.get("metric_present") and not bk.get("ts_source"):
        rep["backup"] = {**bk, **{k: bw[k] for k in _RUN if k in bw}}
        held |= {f"backup.{k}" for k in _RUN}
    _keep_marks(prev, rep, held)
    if isinstance(prev.get(UNREAD), dict):
        rep[UNREAD] = prev[UNREAD]
    kube, was = rep.get("kube"), prev.get("kube")
    if not isinstance(kube, dict) or not kube.get("present") or not isinstance(was, dict):
        return
    since, kept = _times(prev, KEPT), {}
    if kube == was:  # разовая проверка кластер не читала: разделы и их сроки прежние
        if since:
            rep[KEPT] = since
        return
    for k, flag in _KUBE.items():
        at = since.get(k, now_ts)
        if kube.get(flag) is not False or now_ts - at > KEEP:
            continue
        # домены маршрутов держит и web_services: по ним мониторы находят сервер сайта
        webs = _routed(prev) if k == "route_hosts" and not _routed(rep) else []
        if kube.get(k) or not (was.get(k) or webs):
            continue
        kept[k] = at
        if was.get(k):
            kube[k] = was[k]
        if webs and isinstance(rep.get("web_services"), list):
            _keep_sites(rep["web_services"], webs)
    if kept:
        rep[KEPT] = kept


def note(rep: dict, now_ts: float) -> dict:
    """Отчет с учетом времени, которое панель не может прочитать поля. Кривым бывает и каждый второй отчет:
    алерты тогда ждут так же, поэтому время копится, целый отчет его только останавливает, а обнуляют
    FIELDS_CLEAR целых подряд. Зовется, когда разобраны все части отчета: отметки ставят и они."""
    was = rep.get(UNREAD) or {}
    odd = [p for p in map(str, rep.get(report_data.INGEST_KEY) or ()) if unobserved.of(p)]
    if not odd and not was:
        return rep
    step = min(max(now_ts - was.get("at", now_ts), 0), _GAP)
    new = {"since": now_ts, "sum": 0, **was, "at": now_ts, "ok": 0 if odd else was.get("ok", 0) + step}
    if odd:
        new["sum"] += step
        new["who"] = [[p, _who(rep, p)] for p in odd[:_WHO_MAX]]
        if new["sum"] >= FIELDS_AFTER:
            new.setdefault("due", now_ts)
    elif new["ok"] >= FIELDS_CLEAR:
        return {k: v for k, v in rep.items() if k != UNREAD}
    return {**rep, UNREAD: new}


def _unread(rep: object) -> dict:
    v = rep.get(UNREAD) if isinstance(rep, dict) else None
    return v if isinstance(v, dict) else {}


def _keep_marks(prev: dict, rep: dict, held: set[str]) -> None:
    was = prev.get(report_data.INGEST_KEY)
    marks = {p for p in was if isinstance(p, str) and any(p == k or p.startswith(k + ".") for k in held)} \
        if isinstance(was, list) else set()
    if marks:
        rep[report_data.INGEST_KEY] = sorted(marks | set(rep.get(report_data.INGEST_KEY) or ()))[:report_data.INGEST_MAX]


def _times(rep: object, key: str) -> dict[str, float]:
    v = rep.get(key) if isinstance(rep, dict) else None
    return {k: t for k, t in v.items() if isinstance(t, (int, float)) and not isinstance(t, bool)} if isinstance(v, dict) else {}


def _routed(rep: dict) -> list[dict]:
    return [w for w in rep.get("web_services") or [] if isinstance(w, dict) and w.get("source") == "kubernetes"]


def _keep_sites(now: list, was: list[dict]) -> None:
    for w in was:
        same = next((x for x in now if isinstance(x, dict) and x.get("kind") == w.get("kind")), None)
        if same is None:
            now.append(w)
        else:
            same["source"] = "kubernetes"
            same["sites"] = sorted({*(same.get("sites") or []), *(w.get("sites") or [])})


_FIELDS_NAME = "часть полей отчета"
# Источник молчит, а агент об этом не говорит: видно только по открытому алерту, который его ждет
# (alert_state: unobserved.SINCE и inst_gone). Брокеров бывает несколько: QUEUES + источник
DOCKER, UNITS, QUEUES = "docker", "units", "queues:"
RAID, CUSTOM, REPOS = "raid", "custom", "repos"
_WAITING = {**dict.fromkeys(("docker_down", "docker_loop", "docker_restarts", "docker_sock", "docker_risk"), DOCKER),
            "unit_loop": UNITS, "units": UNITS, "queue": QUEUES, "queue_stuck": QUEUES, "disk_health": RAID,
            "backup_custom": CUSTOM, **dict.fromkeys(("backup_check", "backup_repo", "backup_prune", "backup_lock",
                                                      "backup_rotation"), REPOS)}
_WAIT_NAMES = {DOCKER: "контейнеры Docker", UNITS: "юниты systemd", RAID: "диски и RAID", CUSTOM: "свои бэкапы",
               REPOS: "проверка и чистка репозиториев"}
# helper источника: блок отчета и сколько секунд ему верим
_BLOCKS = {UNITS: ("units", 600), RAID: ("disk-health", 1800), CUSTOM: ("custom-backups", 3 * 3600), REPOS: ("backup-server", 900)}
# эти виды помнят молчание сами: у каждого имени свое (collector.names_held)
_NAMED = {"backup_checks": "backup_check", "backup_repos": "backup_repo", "backup_prunes": "backup_prune",
          "backup_locks": "backup_lock"}


def _names(miss) -> str:
    return ", ".join([NAMES[k] for k in NAMES if k in miss] + ([_FIELDS_NAME] if FIELDS in miss else [])
                     + [_WAIT_NAMES[k] for k in _WAIT_NAMES if k in miss]
                     + [f"очереди {k.removeprefix(QUEUES)}".strip() for k in sorted(miss) if k.startswith(QUEUES)])


def _waiting(rep: object, state: dict, mutes: set[str] = frozenset()) -> dict[str, float]:
    """{источник: с какого времени его ждет открытый алерт} - без названных агентом и приемом и без заглушенных."""
    known = unobserved.dropped(rep) | unobserved.uncollected_kinds(rep)
    at: dict[str, str] = {}
    for kind, since in (state.get(unobserved.SINCE) or {}).items():
        if kind == "queue_stuck":
            at.update((f"queue:{k}", since) for k in state.get("queue_stuck_sig") or [])
        else:
            at[kind] = since
    at.update((k, v[1:]) for k, v in (state.get("inst_gone") or {}).items() if str(v).startswith("?"))
    for key, kind in _NAMED.items():
        wait = state[key].get("blind") if isinstance(state.get(key), dict) else None
        if wait:
            at[kind] = datetime.fromtimestamp(min(wait.values()), timezone.utc).isoformat()
    if state.get("rotation_unseen"):
        at["backup_rotation"] = state["rotation_unseen"]
    out: dict[str, float] = {}
    for key, since in at.items():
        kind, _, name = key.partition(":")
        src = _WAITING.get(kind)
        if src and kind not in known and kind not in mutes:
            src += name.partition("|")[0] if src == QUEUES else ""
            ts = datetime.fromisoformat(since).timestamp()
            out[src] = min(out.get(src, ts), ts)
    return {k: v for k, v in out.items() if _mute(rep, k)}


def _mute(rep: object, k: str) -> bool:
    """Источник из _waiting молчит и сейчас."""
    rep = rep if isinstance(rep, dict) else {}
    if k == DOCKER:
        return unobserved.docker_silent(rep) or not rep.get("docker")
    if k in _BLOCKS:
        name, limit = _BLOCKS[k]
        b, clock = (rep.get("extras") or {}).get(name), rep.get("clock_unix")
        return not isinstance(b, dict) or bool(clock) and float(clock) - float(b.get("ts") or 0) > limit
    from app import queue_watch
    return not any(QUEUES + b["source"] == k and b["queues"] for b in queue_watch.brokers(rep))


def silent(s, now_ts: float, state: dict | None = None) -> dict[str, float]:
    """{источник: сколько секунд молчит} - о ком пора говорить: дольше ALERT_AFTER, и его алерты на этом
    сервере не заглушены."""
    rep, mutes = s.last_report or {}, set(s.alert_mutes or [])
    since = _times(rep, SINCE)
    out = {k: now_ts - since[k] for k in sources(rep) if k in since and now_ts - since[k] >= ALERT_AFTER}
    # поле перестали понимать после обновления панели - так у всех серверов сразу: срок считаем до
    # начала часа, и они придут одним сообщением (alerts.merge_storm), а не по одному
    bad = _unread(rep)
    if "due" in bad and bad["due"] <= now_ts // 3600 * 3600:
        out[FIELDS] = now_ts - bad["since"]
    out |= {k: now_ts - at for k, at in _waiting(rep, state or {}, mutes).items() if now_ts - at >= ALERT_AFTER}
    return {k: v for k, v in out.items()
            if not mutes.issuperset(_alerts(rep, k)) and not (k == "backup" and getattr(s, "backup_not_required", False))
            and not _dev_quiet(s, k)}


def _records(rep: object, path: str) -> list[str]:
    """Чьи поля прием выбросил по этому пути (report_data.LOST_KEY в самих записях): имена записей."""
    parts, out = path.split("."), []

    def walk(x, i: int) -> None:
        if isinstance(x, list):
            for r in x:
                look(r, "", i)
        elif isinstance(x, dict) and i < len(parts):
            v = x.get(parts[i])
            walk(v, i + 1)
            if isinstance(v, dict) and i + 2 == len(parts) and parts[i] == "repos":  # репозитории helper'а - по имени
                for name, r in v.items():
                    look(r, str(name), i + 1)

    def look(r, name: str, i: int) -> None:
        if not isinstance(r, dict):
            return
        if i < len(parts) and parts[i] in unobserved.lost(r):
            own = next((str(r[f]) for f in _NAMES_IN if r.get(f)), "")
            ns = f"{r['ns']}/" if isinstance(r.get("ns"), str) and r["ns"] else ""
            if name or own:
                out.append((name or ns + own)[:60])
        walk(r, i)

    walk(rep, 0)
    return list(dict.fromkeys(out))


def _who(rep: object, path: str) -> str:
    who = _records(rep, path)
    return ", ".join(who[:2]) + (f" и еще {len(who) - 2}" if len(who) > 2 else "")


_WHO_MAX = 40
_NAMES_IN = ("name", "unit", "where", "mount", "if", "addr", "container", "dev", "source", "comm", "kind")


def held(s) -> tuple[list[str], list[str]]:
    """(названия приостановленных алертов, поля отчета, из-за которых они ждут, с записями: "docker.containers.state
    (web)"). Заглушенные на сервере виды не называем: их и так нет."""
    from app import settings_store

    rep, mutes = s.last_report or {}, set(getattr(s, "alert_mutes", None) or [])
    dev = alert_mode.of(s) == alert_mode.DEV
    kinds, fields = [], []
    for path, who in _unread(rep).get("who") or ():
        got = [k for k in sorted(unobserved.of(path)) if k not in mutes and not (dev and dev_mode.quiet(k))]
        if not got:
            continue
        kinds += got
        fields.append(path + (f" ({who})" if who else ""))
    return [settings_store.SERVER_ALERT_KINDS.get(k, (k,))[0] for k in dict.fromkeys(kinds)], fields


def some(items: list[str], limit: int) -> str:
    return "; ".join(items[:limit]) + (f" и еще {len(items) - limit}" if len(items) > limit else "")


def _alerts(rep: object, k: str) -> tuple[str, ...]:
    if k == FIELDS:
        return tuple({k for path, _who in _unread(rep).get("who") or () for k in unobserved.of(path)})
    return _ALERTS.get(k) or {
        DOCKER: ("docker_down", "docker_loop"), UNITS: ("unit_loop", "units"), RAID: ("disk_health",), CUSTOM: ("backup_custom",),
        REPOS: ("backup_check", "backup_repo", "backup_prune", "backup_lock", "backup_rotation")}.get(k, _ALERTS["services"])


def _dev_quiet(s, k: str) -> bool:
    kinds = _alerts(s.last_report, k)
    return bool(kinds) and alert_mode.of(s) == alert_mode.DEV and all(map(dev_mode.quiet, kinds))


def _old_agent(rep: object) -> bool:
    v = tuple(map(int, re.findall(r"\d{1,6}", str((rep if isinstance(rep, dict) else {}).get("agent_version") or ""))[:2]))
    return bool(v) and v < AGENT


def not_back(s, sig: set[str]) -> bool:
    """Алерт закрывается, а источники из него не ожили: о них просили не говорить, или агента откатили на
    версию, которая о них молчит. Отбой "снова собирает" был бы неправдой. Выброшенные поля отмечает сама
    панель, версия агента тут ни при чем."""
    old, still = _old_agent(s.last_report), sources(s.last_report)
    if _unread(s.last_report):
        still.add(FIELDS)
    return all(k in still or (old if k in NAMES else k != FIELDS and _mute(s.last_report, k)) for k in sig)


def why_closed(s, sig: set[str]) -> str:
    """Причина тихого закрытия для истории, если это не мьют человека."""
    if _old_agent(s.last_report) and sig & NAMES.keys():
        return "агент старой версии не говорит, каких данных не собрал"
    if any(_dev_quiet(s, k) for k in sig):
        return "на сервере разработки эти данные не будят"
    if any(k not in NAMES and k != FIELDS for k in sig):
        return "источник так и молчит, открытых алертов по нему больше нет"
    return "бэкап больше не требуется" if "backup" in sig and getattr(s, "backup_not_required", False) else ""


def condition(s, state: dict, now_ts: float) -> tuple[int, dict] | None:
    """(уровень, контекст) алерта KIND; None - говорить не о чем и алерт не открыт."""
    late = silent(s, now_ts, state)
    if not late and not state.get(KIND):
        return None
    h = int(max(late.values(), default=0) // 3600)
    own = {k: v for k, v in late.items() if k in NAMES}
    wait = {k: v for k, v in late.items() if k not in NAMES and k != FIELDS}
    detail = [f"агент уже {int(max(own.values()) // 3600)} ч не может собрать: {_names(own)} - показано прежнее, "
              "алерты по этим данным ждут\n↳ на сервере, скорее всего, завис systemd или диск: проверьте "
              "systemctl status и df"] if own else []
    kinds, fields = held(s) if FIELDS in late else ([], [])
    if FIELDS in late:
        detail.append(f"панель уже {int(late[FIELDS] // 3600)} ч не может прочитать часть отчета, приостановлены алерты: "
                      f"{some(kinds, 8)}. Поля: {some(fields, 6)}\n↳ обновите агент и helper'ы, об этих данных "
                      "панель сейчас ничего не скажет")
    if wait:
        detail.append(f"уже {int(max(wait.values()) // 3600)} ч нет данных: {_names(wait)} - открытые алерты по ним ждут"
                      "\n↳ проверьте, что Docker, брокер очередей и helper'ы на сервере отвечают")
    detail = "\n".join(detail)
    return (1 if late else 0), {"detail": detail, "sig": sorted(late),
                                "items": {"names": _names(late), "h": h, "kept": bool(own), "held": kinds, "fields": fields,
                                          "only": set(late) == {FIELDS}} if late else None,
                                "was": sorted(state.get(f"{KIND}_sig") or []),
                                "parts": [(k, _names((k,))) for k in sorted(late)],
                                # источник молчит дальше, просто о нем просили не говорить
                                "left": bool(sources(s.last_report or {}) or _unread(s.last_report))}


def recovery_text(ctx: dict) -> str:
    if ctx.get("was") == [FIELDS] and not ctx.get("left"):
        return "отчет снова читается целиком, приостановленные алерты работают"
    return "остальные данные снова приходят, об источниках без ответа алерты заглушены" if ctx.get("left") \
        else "агент снова собирает все данные сервера"


def tg_short(items) -> tuple[str, list[str]] | None:
    if not isinstance(items, dict):
        return None
    if items.get("only"):  # первая строка - ключ сводки, когда серверов много (alerts._storm_key)
        return alerts.UNREAD, [f"Приостановлены: {some(items['held'], 3)}", f"Поля: {some(items['fields'], 2)}"]
    return "Агент не видит часть сервера", [f"Нет данных {items.get('h')} ч: {items.get('names')}",
                                            "Показано прежнее, алерты по ним ждут" if items.get("kept") else "Алерты по ним ждут"]


def problem(rep: object) -> str:
    """Строка "что не так": чего панель сейчас не видит. Видна сразу, алерт - через ALERT_AFTER."""
    miss = sources(rep)
    return f"агент давно не может собрать: {_names(miss)} - показано прежнее" if miss else ""


# Helper'ы, которые по таймеру переписывают свой файл каждые 1-2 минуты: блок отчета, имя в setup_versions, вид,
# который без него слеп, чего не видно и таймер
_TIMED = (("units", "units-setup", "units", "упавшие юниты systemd", "kervax-units.timer"),
          ("disk-health", "diskhealth-setup", "disk_health", "поломки дисков и RAID", "kervax-disk-health.timer"))
STOPPED_AFTER = 24 * 3600
_BOOTED = 900  # сервер пролежал выключенным: файл старый, пока таймер не сработает после загрузки


def stopped(s, now_ts: float) -> list[tuple[str, str]]:
    """Helper стоит, а файл его старше суток: (строка для "Что сломано", с какого времени). Агент шлет файл как
    есть, устаревший панель не читает, и новая беда не видна нигде: алерт KIND ждет только тот источник, по
    которому уже есть открытая. Сообщения нет: после обновления панели такие нашлись бы на многих сразу."""
    rep = s.last_report or {}
    have, ref = rep.get("setup_versions"), float(rep.get("clock_unix") or now_ts)
    up = rep.get("uptime_seconds")
    if not isinstance(have, dict) or isinstance(up, (int, float)) and up < _BOOTED:
        return []
    out = []
    for name, helper, kind, what, timer in _TIMED:
        b = (rep.get("extras") or {}).get(name)
        ts = b.get("ts") if isinstance(b, dict) else None
        if helper not in have or kind in (s.alert_mutes or []) or not isinstance(ts, (int, float)) \
                or not 0 < ts < ref - STOPPED_AFTER:
            continue
        ago = int(ref - ts)
        age = f"{ago // 86400} дн" if ago >= 2 * 86400 else f"{ago // 3600} ч"
        out.append((f"не видны {what}: скрипт {helper} не обновляет данные {age}, проверьте на сервере systemctl status {timer}",
                    datetime.fromtimestamp(ts, timezone.utc).isoformat()))
    return out
