"""Чего агент не узнал в этом отчете: источник молчит (systemd, диск, LLM), кластер не ответил.

Агент 2.83 говорит об этом сам: uncollected - источники, у которых нет ответа дольше 15 минут или с
самого старта агента, а в снимке кластера - признаки nodeports_complete, volumes_complete и
routes_complete. Пустой раздел тогда значит "не знаем", а не "больше нет": на приеме на его место
встает прежний, алерты бэкапа ждут, прогноз дисков не пересчитывается, а в карточке видно, что именно
панель сейчас не видит. Старый агент полей не шлет - все как раньше."""

from __future__ import annotations

KEY = "uncollected"
# в отчете: раздел кластера -> с какого времени он прежний, а не прочитанный
KEPT = "kube_kept_since"
# прежний раздел кластера живет не вечно: доступ к нему могли и отобрать (403 каждый раз)
KEEP = 24 * 3600
NAMES = {"backup": "бэкап", "clock": "часы", "disks": "диски", "llm": "LLM-сервисы", "services": "очереди и базы"}
BACKUP_KINDS = ("backup_missing", "backup_failed", "backup_stale", "backup_dump", "backup_dump_space")
# итог и время запуска юнита: без метрики restic их знает только systemd
_RUN = ("service_result", "last_backup_ts", "duration_sec", "full_duration_sec", "started_ts", "ts_source")
_KUBE = {"nodeports": "nodeports_complete", "volumes": "volumes_complete", "route_hosts": "routes_complete"}


def sources(rep: object) -> set[str]:
    v = rep.get(KEY) if isinstance(rep, dict) else None
    return {x for x in v if isinstance(x, str) and x in NAMES} if isinstance(v, list) else set()


def carry(prev: object, rep: dict, now_ts: float) -> None:
    """Неузнанное в новом отчете (на месте) - из прежнего отчета prev."""
    prev, miss = prev if isinstance(prev, dict) else {}, sources(rep)
    for k in (KEY, KEPT):  # rep бывает копией prev (разовая проверка): прежние метки не его
        rep.pop(k, None)
    if miss:
        rep[KEY] = sorted(miss)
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


def problem(rep: object) -> dict | None:
    """Пункт "что не так" в карточке: чего панель сейчас не видит. Не алерт."""
    miss = [NAMES[k] for k in NAMES if k in sources(rep)]
    if not miss:
        return None
    return {"kind": "report_data", "level": 1, "sec": "", "mute": f"report_data:{KEY}", "since": None,
            "text": f"агент давно не может собрать: {', '.join(miss)} - показано прежнее"}
