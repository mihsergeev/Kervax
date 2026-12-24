"""Чего агент не узнал в этом отчете: источник молчит (systemd, диск, LLM), кластер не ответил.

Агент 2.83 говорит об этом сам: uncollected - источники, у которых нет ответа дольше 15 минут или с
самого старта агента, а в снимке кластера - признаки nodeports_complete, volumes_complete и
routes_complete. Пустой раздел тогда значит "не знаем", а не "больше нет": на приеме на его место
встает прежний, алерты бэкапа ждут, прогноз дисков не пересчитывается, а в карточке видно, что именно
панель сейчас не видит. Старый агент полей не шлет - все как раньше.

Прежнее держится, пока источник не ответит, а сами по нему алерты молчат. Поэтому молчание дольше суток -
свой алерт (KIND): бэкап мог перестать сниматься, и узнать об этом больше неоткуда."""

from __future__ import annotations

import re

from app import alert_mode, dev_mode

KEY = "uncollected"
# в отчете: источник -> с какого времени (часы панели) он молчит без перерыва
SINCE = "uncollected_since"
KIND = "agent_blind"
AGENT = (2, 83)  # раньше агент об источниках не говорил
ALERT_AFTER = 24 * 3600
# в отчете: раздел кластера -> с какого времени он прежний, а не прочитанный
KEPT = "kube_kept_since"
# прежний раздел кластера живет не вечно: доступ к нему могли и отобрать (403 каждый раз)
KEEP = 24 * 3600
NAMES = {"backup": "бэкап", "clock": "часы", "disks": "диски", "llm": "LLM-сервисы", "services": "очереди и базы"}
BACKUP_KINDS = ("backup_missing", "backup_failed", "backup_stale", "backup_dump", "backup_dump_space")
# заглушили все алерты источника на этом сервере (или в режиме "разработка" они молчат сами) - и молчание
# его не интересно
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
    for k in (KEY, SINCE, KEPT):  # rep бывает копией prev (разовая проверка): прежние метки не его
        rep.pop(k, None)
    if miss:
        rep[KEY], old = sorted(miss), _times(prev, SINCE)
        rep[SINCE] = {k: old.get(k, now_ts) for k in rep[KEY]}
    for k in miss & {"backup", "llm", "services"}:
        if not rep.get(k) and prev.get(k):
            rep[k] = prev[k]
    bk, bw = rep.get("backup"), prev.get("backup")
    if "backup" in miss and isinstance(bk, dict) and isinstance(bw, dict) and bw.get("ts_source") == "systemd" \
            and not bk.get("metric_present") and not bk.get("ts_source"):
        rep["backup"] = {**bk, **{k: bw[k] for k in _RUN if k in bw}}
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


def _names(miss) -> str:
    return ", ".join(NAMES[k] for k in NAMES if k in miss)


def silent(s, now_ts: float) -> dict[str, float]:
    """{источник: сколько секунд молчит} - о ком пора говорить: дольше ALERT_AFTER, и его алерты на этом
    сервере не заглушены."""
    rep, mutes = s.last_report or {}, set(s.alert_mutes or [])
    since = _times(rep, SINCE)
    out = {k: now_ts - since[k] for k in sources(rep) if k in since and now_ts - since[k] >= ALERT_AFTER}
    return {k: v for k, v in out.items()
            if not mutes.issuperset(_ALERTS[k]) and not (k == "backup" and getattr(s, "backup_not_required", False))
            and not _dev_quiet(s, k)}


def _dev_quiet(s, k: str) -> bool:
    return alert_mode.of(s) == alert_mode.DEV and all(map(dev_mode.quiet, _ALERTS[k]))


def _old_agent(rep: object) -> bool:
    v = tuple(map(int, re.findall(r"\d{1,6}", str((rep if isinstance(rep, dict) else {}).get("agent_version") or ""))[:2]))
    return bool(v) and v < AGENT


def not_back(s, sig: set[str]) -> bool:
    """Алерт закрывается, а источники из него не ожили: о них просили не говорить, или агента откатили на
    версию, которая о них молчит. Отбой "снова собирает" был бы неправдой."""
    return _old_agent(s.last_report) or sig <= sources(s.last_report)


def why_closed(s, sig: set[str]) -> str:
    """Причина тихого закрытия для истории, если это не мьют человека."""
    if _old_agent(s.last_report):
        return "агент старой версии не говорит, каких данных не собрал"
    if any(_dev_quiet(s, k) for k in sig):
        return "на сервере разработки эти данные не будят"
    return "бэкап больше не требуется" if "backup" in sig and getattr(s, "backup_not_required", False) else ""


def condition(s, state: dict, now_ts: float) -> tuple[int, dict] | None:
    """(уровень, контекст) алерта KIND; None - говорить не о чем и алерт не открыт."""
    late = silent(s, now_ts)
    if not late and not state.get(KIND):
        return None
    h = int(max(late.values(), default=0) // 3600)
    detail = (f"агент уже {h} ч не может собрать: {_names(late)} - показано прежнее, алерты по этим данным ждут"
              "\n↳ на сервере, скорее всего, завис systemd или диск: проверьте systemctl status и df") if late else ""
    return (1 if late else 0), {"detail": detail, "sig": sorted(late), "items": {"names": _names(late), "h": h} if late else None,
                                "parts": [(k, NAMES[k]) for k in sorted(late)],
                                # источник молчит дальше, просто о нем просили не говорить
                                "left": bool(sources(s.last_report or {}))}


def recovery_text(ctx: dict) -> str:
    return "остальные данные снова приходят, об источниках без ответа алерты заглушены" if ctx.get("left") \
        else "агент снова собирает все данные сервера"


def tg_short(items) -> tuple[str, list[str]] | None:
    if not isinstance(items, dict):
        return None
    return "Агент не видит часть сервера", [f"Нет данных {items.get('h')} ч: {items.get('names')}",
                                            "Показано прежнее, алерты по ним ждут"]


def problem(rep: object) -> str:
    """Строка "что не так": чего панель сейчас не видит. Видна сразу, алерт - через ALERT_AFTER."""
    miss = sources(rep)
    return f"агент давно не может собрать: {_names(miss)} - показано прежнее" if miss else ""
