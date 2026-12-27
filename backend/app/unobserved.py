"""О каких видах алертов последний отчет сервера ничего не говорит.

Прием выбрасывает поле не того вида (app/report_shape.py) и называет его в report_data.INGEST_KEY.
Поля нет - для правила это выглядело как "беды нет": по открытому алерту уходило "снова в норме",
а накопленное для выдержки терялось. Теперь вид, который держится на выброшенном поле, ненаблюдаем:
открытое остается открытым, а новое открывается, если беда видна и по остатку данных. Поле пришло
целым - вид судится как обычно, со своей выдержкой отбоя.

Ждет только та запись, у которой поля нет: они названы в ней самой (lost). Где у каждой записи свой
алерт (контейнер, очередь, цикл юнита, упавший Job), остальные и открываются, и закрываются как
обычно. Где алерт один на вид (поды, сроки, репозитории), он ждет с отбоем, а новую беду у целой
записи открывает. Выброшено само имя - неизвестно, чья это запись (nameless): закрытия вида ждут.

Сюда же - источники, которых не узнал сам агент 2.83 (поле uncollected, app/uncollected.py): признак
"вид ненаблюдаем" у панели один. Кластер, который не прочитан целиком, называет collector.mute_unknown."""

from __future__ import annotations

from datetime import datetime, timedelta

from app import report_data, report_progress

# Столько вид ненаблюдаем подряд - открытый алерт по нему закрывается без сообщения: через сутки об
# источнике уже сказал agent_blind (app/uncollected.py), а беда, которая вернется вместе с данными, -
# новая. Тот же срок у контейнеров, юнитов и очередей (collector.gone_instances)
LOST = 3 * 24 * 3600
# alert_state: вид с открытым алертом -> с какого времени он ненаблюдаем
SINCE = "blind_since"
# неизвестность этих видов ведет их собственное состояние (flux_notice, forecast_notice)
OWN = frozenset({"flux_down", "flux_stale", "disk_forecast"})
# эти по сроку не закрываются: массив, диск только на чтение, место на исходе, упавший бэкап и битый
# репозиторий ждут настоящих данных сколько угодно
KEEP = frozenset({"disk_health", "fs_readonly", "disk", "inode", "backup_failed", "backup_custom", "backup_check", "backup_repo"})
# вид без условия, пока молчит его helper: открытый алерт просто стоит, срок молчания ведем и ему
HELPER = frozenset({"units", "disk_health", "gpu"})
# Docker есть, а контейнеров агент не прочитал. Счетчик памяти (mem_leak) полноту списка смотрит сам
_DOCKER_SILENT = frozenset({"docker_down", "docker_loop", "docker_restarts", "docker_sock", "docker_risk"})

BACKUP = ("backup_missing", "backup_failed", "backup_stale", "backup_dump", "backup_dump_space")
BSRV = ("backup_repo", "backup_rotation", "backup_check", "backup_prune", "backup_lock", "backup_unmonitored")
_DOCKER = "docker_down docker_loop docker_restarts docker_sock docker_risk mem_leak"
_POD = "kube_pod kube_restarts mem_leak"
_DISK = "disk inode disk_forecast fs_readonly"

# Поля одного вида: "путь под корнем" -> виды. Выброшен родитель поля - вид тоже ненаблюдаем. Полей,
# от которых алерты не зависят (версии, подписи), здесь нет: из-за них алерты молчать не должны
_KINDS: dict[str, str] = {
    "docker.access": _DOCKER,
    "docker.containers.name": _DOCKER,
    "docker.containers.state": "docker_down docker_sock docker_risk mem_leak",
    "docker.containers.policy": "docker_down",
    "docker.containers.err": "docker_down",
    "docker.containers.exit": "docker_down",
    "docker.containers.max_retry": "docker_down",
    "docker.containers.restarts": "docker_down docker_loop docker_restarts",
    "docker.containers.mem": "mem_leak",
    "docker.containers.image": "docker_sock docker_risk mem_leak",
    "docker.containers.binds": "docker_sock docker_risk",
    "docker.containers.ro": "docker_sock docker_risk",
    "docker.containers.caps": "docker_risk",
    "docker.containers.priv": "docker_risk",
    "kube.access": f"kube_node kube_job kube_cron backup_cron {_POD}",
    "kube.nodes.name": "kube_node",
    "kube.nodes.pressure": "kube_node",
    "kube.nodes.ready": "kube_node",
    "kube.pods.owner": _POD,
    "kube.pods.phase": "kube_pod kube_restarts mem_leak",
    "kube.pods.ready": "kube_pod kube_restarts",
    "kube.pods.restarts": "kube_restarts",
    "kube.pods.last": "kube_restarts",
    "kube.pods.u": "mem_leak",
    **{f"kube.pods.{f}": f"{_POD} mem_limit" for f in ("ns", "name", "ctrl")},  # по ним узнается ворклоад
    "kube.pods.image": "mem_leak",
    "kube.pods.mem": "mem_leak",
    "kube.pods.use": "mem_leak",
    **{f"kube.cronjobs.{f}": "kube_cron backup_cron" for f in (
        "ns", "name", "schedule", "image", "last_schedule", "last_success", "active", "suspend", "last")},
    **{f"kube.failed_jobs.{f}": "kube_job" for f in ("ns", "name", "ts")},
    **{f"backup.{f}": " ".join(BACKUP) for f in ("present", "configured", "restic_found", "metric_present")},
    "backup.success": "backup_failed backup_dump backup_dump_space",
    "backup.service_result": "backup_failed backup_dump backup_dump_space",
    "backup.last_backup_ts": "backup_stale backup_dump",
    "backup.started_ts": "backup_dump",
    "backup.duration_sec": "backup_dump",
    "backup.ts_source": "backup_failed backup_stale backup_dump backup_dump_space",
    "backup.dumps": "backup_dump backup_dump_space",
    **{f"backup.dumps.{f}": "" for f in ("dir", "size_bytes", "keep")},
    "backup_server.present": " ".join((*BSRV, "backup_missing")),
    "backup_server.repos": " ".join(BSRV),
    "backup_server.repos.size_bytes": "",
    **{f"backup_server.{f}": "disk" for f in ("data_dir", "disk_total", "disk_used", "disk_free")},
    "extras.backup-server": " ".join(BSRV),
    **{f"services.{f}": "queue queue_stuck qdrant" for f in ("kind", "source")},
    **{f"services.queues.{f}": "queue queue_stuck" for f in ("name", "vhost", "ready", "unacked")},
    "services.queues.consumers": "queue_stuck",
    "services.qdrant": "qdrant",
    "services.qdrant.version": "",
    "services.qdrant.collections.points_count": "",
    **{f"db_stats.{f}": "db_conn" for f in ("conn_used", "conn_max")},
    **{f"kube_expiry.{f}": "kube_expiry" for f in ("kind", "where", "expires", "ingress")},
    **{f"flux.{f}": "flux_down flux_stale" for f in ("kind", "where", "reason", "ready")},
    **{f"dns.{f}": "dns" for f in ("miss_err", "miss_ms", "miss_ts", "ts", "servers.addr", "servers.ms")},
    **{f"disks.{f}": _DISK for f in ("mount", "used", "total", "avail", "inodes", "inodes_used", "ro")},
    "disk_devs.dev": "disktemp disk_slow backup_transfer",
    "disk_devs.util": "disk_slow backup_transfer",
    "disk_devs.await": "disk_slow backup_transfer",
    "disk_devs.temp": "disktemp",
    **{f"net_ifaces.{f}": "net_health" for f in ("if", "errs", "drops")},
    "tcp": "net_health",
    "llm": "llm",
    **{f"top_mem.{f}": "mem_leak" for f in ("comm", "user", "rss", "shared")},
    **{f"cpu_groups.{f}": "cpu_spin" for f in ("comm", "kind", "owner", "spin")},
    "mem_limits": "mem_limit",
    **{f: "pressure" for f in ("dstate", "psi", "fds", "majflt")},
    **{f: "cpu" for f in ("cpu_percent", "cpu_iowait")},
    **{f: "mem" for f in ("mem_used", "mem_total")},
    **{f: "conntrack" for f in ("conntrack_count", "conntrack_max")},
    "cpu_temp": "temp",
    "cpu_throttle": "throttle",
    "extras.autoban": "autoban",
    "extras.backup-mirror": "backup_mirror",
    "extras.backup-runs": "backup_growth",
    "extras.backup-verify": "backup_restore",
    "extras.changes": "ssh_risk access_risk",
    "extras.cron": "cron_stuck",
    "extras.custom-backups": "backup_custom backup_missing",
    "extras.db-health": "db_health",
    "extras.disk-health": "disk_health",
    "extras.fpm": "fpm",
    "extras.gitlab": "gitlab",
    "extras.gpu": "gpu gpu_heat",
    "extras.kube-dates": "kube_expiry",
    "extras.kube-flux": "flux_down flux_stale",
    "extras.logerr": "log_errors",
    "extras.oom": "units",
    "extras.queues": "queue queue_failed queue_stuck",
    "extras.units.units": "units",
    "extras.units.restarting": "unit_loop",
    "extras.vpn": "vpn_torrent vpn_heavy",
    "extras.vpnflow": "vpn_torrent vpn_heavy",
    "extras.web-certs": "web_cert",
    "extras.web-config": "web_config",
    "extras.web-realip": "cf_realip",
    "extras.workers": "workers",
}


# Без этих полей сама нехватка выглядит бедой ("бэкапа нет", "дамп не обновляется"): по остатку данных
# такой вид не открываем тоже. Репозитории и дампы, которым не хватает поля, просто не судим (lost)
_GUESS: dict[str, str] = {
    **{f"backup.{f}": "backup_dump backup_dump_space" for f in (
        "service_result", "ts_source", "started_ts", "duration_sec", "success")},
    **{p: " ".join(BACKUP) for p in ("backup", "backup.present", "backup.configured", "backup.restic_found",
                                     "backup.metric_present")},
    "extras.gpu.ok": "gpu gpu_heat",
    **{p: "backup_missing" for p in ("extras.custom-backups", "backup_server", "backup_server.present")},
}


# источник, которого не узнал сам агент -> виды. На месте llm и services в отчете прежнее (uncollected.carry):
# отбоя по нему нет, а стоящая на месте глубина очереди - не "не разбирается"
_SOURCES = {"backup": frozenset(BACKUP), "clock": frozenset({"clock"}), "disks": frozenset(_DISK.split()),
            "llm": frozenset({"llm"}), "services": frozenset({"queue", "queue_stuck", "qdrant"})}


def _index() -> dict[str, frozenset[str]]:
    """Путь -> виды, вместе с родителями: выброшенный "docker.containers" - это все поля контейнеров."""
    out: dict[str, set[str]] = {}
    # блок helper'а без времени - как без блока: "extras.units.ts"
    ages = {f"extras.{p.split('.')[1]}.ts": k for p, k in _KINDS.items() if p.startswith("extras.")}
    ages["extras.units.ts"] = "units unit_loop"
    for path, kinds in (_KINDS | ages).items():
        parts = path.split(".")
        for n in range(len(parts), 0, -1):
            out.setdefault(".".join(parts[:n]), set()).update(kinds.split())
    return {k: frozenset(v) for k, v in out.items()}


_BY_PATH = _index()


def of(path: str) -> frozenset[str]:
    """Виды алертов, которые держатся на этом поле отчета."""
    if path in _BY_PATH:
        return _BY_PATH[path]
    # поле внутри блока, который держит вид целиком: "extras.backup-server.repos.check_ts"
    while "." in path:
        path = path.rsplit(".", 1)[0]
        if path in _KINDS:
            return frozenset(_KINDS[path].split())
    return frozenset()


def dropped(rep: object) -> frozenset[str]:
    """Виды, поля которых выбросил прием."""
    out: frozenset[str] = frozenset()
    for path in (rep.get(report_data.INGEST_KEY) or ()) if isinstance(rep, dict) else ():
        out |= of(str(path))
    return out


# уровень держится на счетчиках за сутки, а списка, по которому их ведут, в отчете нет
_COUNTED = {"docker_restarts": ("docker", "containers"), "kube_restarts": ("kube", "pods")}


def remembered(rep: dict) -> set[str]:
    """Виды, беда которых видна только по памяти панели: срок молчания идет и у них."""
    return {k for k, (part, items) in _COUNTED.items() if not (rep.get(part) or {}).get(items)}


def overdue(state: dict, blind: frozenset[str], seen: set[str], now: datetime,
            unheard: set[str] = frozenset()) -> tuple[dict[str, str], list[str]]:
    """(новое значение SINCE, виды, чей открытый алерт пора закрыть). seen - виды, беда которых видна и по
    остатку данных, unheard - тревога по ним до чата не дошла, она ждет. KEEP не закрываются никогда, но
    срок ведем и им: по нему agent_blind знает, что источник молчит. Виды со списком имен вместо уровня
    ведут его сами."""
    was = state.get(SINCE) or {}
    since = {k: was.get(k) or now.isoformat() for k in sorted(blind - OWN - seen)
             if isinstance(state.get(k), int) and state[k] > 0}
    late = [k for k, at in since.items() if k not in unheard and k not in KEEP and (now - datetime.fromisoformat(at)).total_seconds() >= LOST]
    return {k: at for k, at in since.items() if k not in late}, late


def docker_silent(rep: object) -> bool:
    dk = rep.get("docker") if isinstance(rep, dict) else None
    return isinstance(dk, dict) and bool(dk) and dk.get("present") is not False and not (
        dk.get("access") and (dk.get("containers") or dk.get("containers_complete")))


def kinds(rep: object, state: dict | None = None, now: datetime | None = None) -> frozenset[str]:
    """Виды алертов, которые по этому отчету не закрывать: поле выбросил прием, источника не узнал агент,
    молчит Docker или брокер. Брокера, о котором отчет промолчал, знает только открытый алерт (state)."""
    out = dropped(rep) | uncollected_kinds(rep)
    if docker_silent(rep):
        # пустой список от агента без containers_complete - это и удаленный последний контейнер: виды одной строкой
        # на сервер по нему закрываются как раньше, со своей выдержкой (docker_risk)
        dk = rep["docker"]
        out |= _DOCKER_SILENT if not dk.get("access") or "containers_complete" in dk else {"docker_down", "docker_loop"}
    if state and now is not None and state.get("queue_stuck_sig"):
        from app import queue_watch
        if queue_watch.missing(rep, state["queue_stuck_sig"], now)[0]:
            out |= {"queue_stuck"}
    if state and now is not None and state.get("backup_custom"):
        from app import custom_backups
        if custom_backups.silent(rep, now):
            out |= {"backup_custom"}
    return out


def uncollected_kinds(rep: object) -> frozenset[str]:
    """Виды источников, которых не узнал агент: данные по ним в отчете прежние, это не свидетельство."""
    out: frozenset[str] = frozenset()
    miss = rep.get("uncollected") if isinstance(rep, dict) else None
    for x in miss if isinstance(miss, list) else ():
        out |= _SOURCES.get(x, frozenset()) if isinstance(x, str) else frozenset()
    return out


def _ext(rep: dict, name: str) -> dict:
    ext = rep.get("extras")
    b = ext.get(name) if isinstance(ext, dict) else None
    return b if isinstance(b, dict) else {}


UNKNOWN_MAX = 20


def keep(paths) -> list[str]:
    """Что помнить из выброшенного (report_data.INGEST_MAX): сперва то, от чего зависят алерты, иначе сотня
    чужих блоков вытеснила бы его из списка. Незнакомых блоков extras - не больше UNKNOWN_MAX."""
    first, second, rest, strange = [], [], [], []
    roots = set()
    for p in sorted(set(paths)):
        root = next((r for n in range(p.count(".") + 1) if (r := p.rsplit(".", n)[0]) in _KINDS), "")
        if p in _BY_PATH or root and root not in roots:
            first.append(p)
            roots.add(root)
        elif root:
            second.append(p)
        else:
            (strange if p.startswith("extras.") else rest).append(p)
    return (first + rest[:100] + second + strange[:UNKNOWN_MAX])[:report_data.INGEST_MAX]


# блок уточняет чужой вид (кого убил OOM, сроки по датам из кластера): без него судим по остальному
_AUX = frozenset({"extras.oom", "extras.kube-dates"})


def silent(rep: object) -> frozenset[str]:
    """Из них - те, по которым и открывать нечего: данные прежние, блок helper'а пропал целиком или без времени (для
    правила это "helper молчит"), список репозиториев не пришел вовсе либо нехватка поля сама выглядит
    бедой (_GUESS)."""
    out = uncollected_kinds(rep)
    if not isinstance(rep, dict):
        return out
    for path in map(str, rep.get(report_data.INGEST_KEY) or ()):
        parts = path.split(".")
        if parts[0] == "extras" and (len(parts) == 2 or parts[2:] == ["ts"]) and ".".join(parts[:2]) not in _AUX:
            out |= of(path)
        for root in (path, ".".join(parts[:2])):
            out |= frozenset(_GUESS.get(root, "").split())
        if path == "backup_server.repos" and not (rep.get("backup_server") or {}).get("repos") or (
                path == "extras.backup-server.repos" and not (_ext(rep, "backup-server").get("repos"))):
            out |= frozenset(BSRV)
    return out


def lost(rec: object) -> frozenset[str]:
    """Поля, которые прием выбросил из этой записи списка: по ним о ней не судить, соседние - как обычно."""
    v = rec.get(report_data.LOST_KEY) if isinstance(rec, dict) else None
    return frozenset(x for x in v if isinstance(x, str)) if isinstance(v, list) else frozenset()


def nameless(rep: dict, path: str, *names: str) -> bool:
    """В списке path есть запись, о которой не узнать, чья она: выброшена целиком или без имени. Пропавшее
    из такого списка могло быть ею - закрывать его нельзя."""
    bad = rep.get(report_data.INGEST_KEY) or ()
    parts = path.split(".")
    return any(".".join(parts[:n]) in bad for n in range(1, len(parts) + 1)) or any(f"{path}.{x}" in bad for x in names)


# Больше стольких записей (контейнеры, поды) прежнее состояние не держит: нода, у которой имена в каждом
# отчете новые, а список неполный, иначе растила бы его без конца
HELD_MAX = 10_000


def carry(old: object, new: dict, limit: int = 2000) -> dict:
    """Счетчики по записям (new) вместе с прежними (old) у тех, которых в этот раз не видно."""
    for k, v in old.items() if isinstance(old, dict) else ():
        if k not in new and len(new) < limit:
            new[k] = v
    return new


def whole_repos(rep: dict) -> dict:
    """Блок backup_server без репозиториев, у которых прием выбросил поле в нем самом или у helper'а."""
    bs = rep.get("backup_server") or {}
    ext = _ext(rep, "backup-server").get("repos")
    ext = ext if isinstance(ext, dict) else {}
    left = [r for r in bs.get("repos") or [] if not lost(r) - {"size_bytes"} and not lost(ext.get(r.get("name")))]
    return {**bs, "repos": left} if len(left) != len(bs.get("repos") or []) else bs


def reread(rep: dict, fields: tuple[str, ...], extras: tuple[str, ...] = ()) -> None:
    """Эти поля отчета (и блоки extras) заменены свежим целым снимком: их прежние потери не в счет."""
    was = rep.get(report_data.INGEST_KEY)
    if not was:
        return
    roots = tuple(f for f in fields if f != "extras") + tuple(f"extras.{x}" for x in extras if "extras" in fields)
    left = [p for p in was if not any(p == r or str(p).startswith(r + ".") for r in roots)]
    rep.pop(report_data.INGEST_KEY)
    if left:
        rep[report_data.INGEST_KEY] = left


def watch_hot(was: dict | None, opened: bool, levels: dict[str, int | None], now: datetime,
              tick: str | None = None) -> dict | None:
    """Карты или диски, из-за которых держится алерт о перегреве: {имя: "" или с какого времени его не видно}.
    levels - уровень сейчас, None - не видно. Остывший уходит. was None у открытого алерта - он открыт до
    этого списка: греться мог любой, кого сейчас не видно. Ответ None - следить не за кем.

    tick - когда смотрели в прошлый раз. Время без отчетов (сервер молчал, панель лежала) в срок не идет:
    от промежутка засчитывается не больше MAX_SAME_SECONDS, как в collector.kube_job_hold. Часы панели
    перевели назад - начало сдвигается вместе с ними."""
    if was is None:
        was = {k: "" for k, lv in levels.items() if lv is None} if opened else {}
    out = {k: "" for k, lv in levels.items() if lv}
    if opened:
        gap = (now - datetime.fromisoformat(tick)).total_seconds() if tick else 0.0
        shift = timedelta(seconds=gap if gap < 0 else max(gap - report_progress.MAX_SAME_SECONDS, 0.0))
        out |= {k: (datetime.fromisoformat(at) + shift if at else now).isoformat()
                for k, at in was.items() if levels.get(k) is None}
    return out if out or opened else None


def hot_unseen(hot: dict | None, now: datetime, term: float) -> tuple[bool, bool]:
    """(кого-то из них не видно меньше term секунд, кого-то - дольше)."""
    ages = [(now - datetime.fromisoformat(at)).total_seconds() for at in (hot or {}).values() if at]
    return any(a < term for a in ages), any(a >= term for a in ages)
