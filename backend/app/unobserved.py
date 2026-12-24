"""О каких видах алертов последний отчет сервера ничего не говорит.

Прием выбрасывает поле не того вида (app/report_shape.py) и называет его в report_data.INGEST_KEY.
Поля нет - для правила это выглядело как "беды нет": по открытому алерту уходило "снова в норме",
а накопленное для выдержки терялось. Теперь вид, который держится на выброшенном поле, ненаблюдаем:
открытое остается открытым, состояние не меняется, а новое открывается, только если беда видна и по
остатку данных. Поле пришло целым - вид судится как обычно, со своей выдержкой отбоя.

Сюда же - источники, которых не узнал сам агент 2.83 (поле uncollected, app/uncollected.py): признак
"вид ненаблюдаем" у панели один. Кластер, который не прочитан целиком, называет collector.mute_unknown."""

from __future__ import annotations

from datetime import datetime

from app import report_data

# Столько вид ненаблюдаем подряд - открытый алерт по нему закрывается без сообщения: через сутки об
# источнике уже сказал agent_blind (app/uncollected.py), а беда, которая вернется вместе с данными, -
# новая. Тот же срок у контейнеров, юнитов и очередей (collector.gone_instances)
LOST = 3 * 24 * 3600
# alert_state: вид с открытым алертом -> с какого времени он ненаблюдаем
SINCE = "blind_since"
# неизвестность этих видов ведет их собственное состояние (flux_notice, forecast_notice)
OWN = frozenset({"flux_down", "flux_stale", "disk_forecast"})

BACKUP = ("backup_missing", "backup_failed", "backup_stale", "backup_dump", "backup_dump_space")
BSRV = ("backup_repo", "backup_rotation", "backup_check", "backup_prune", "backup_lock", "backup_unmonitored")
_DOCKER = "docker_down docker_loop docker_restarts docker_sock docker_risk mem_leak"
_POD = "kube_pod kube_restarts mem_leak"
_DISK = "disk inode disk_forecast fs_readonly"

# Поля одного вида: "путь под корнем" -> виды. Выброшен родитель поля - вид тоже ненаблюдаем. Полей,
# от которых алерты не зависят (версии, подписи), здесь нет: из-за них алерты молчать не должны
_KINDS: dict[str, str] = {
    "docker.containers.name": _DOCKER,
    "docker.containers.state": "docker_down docker_sock docker_risk",
    "docker.containers.policy": "docker_down",
    "docker.containers.err": "docker_down",
    "docker.containers.exit": "docker_down",
    "docker.containers.restarts": "docker_down docker_loop docker_restarts",
    "docker.containers.mem": "mem_leak",
    "docker.containers.image": "docker_sock docker_risk",
    "docker.containers.binds": "docker_sock docker_risk",
    "docker.containers.ro": "docker_sock docker_risk",
    "docker.containers.caps": "docker_risk",
    "kube.nodes.name": "kube_node",
    "kube.nodes.pressure": "kube_node",
    **{f"kube.pods.{f}": _POD for f in ("phase", "reason", "owner", "u", "restarts")},
    **{f"kube.pods.{f}": f"{_POD} mem_limit" for f in ("ns", "name", "ctrl")},  # по ним узнается ворклоад
    "kube.pods.image": "kube_pod",
    "kube.pods.mem": "mem_leak",
    **{f"kube.cronjobs.{f}": "kube_cron backup_cron" for f in (
        "ns", "name", "schedule", "image", "active_job", "policy", "last_schedule", "last_success", "active")},
    **{f"kube.failed_jobs.{f}": "kube_job" for f in ("ns", "name", "ts")},
    "backup.service_result": " ".join(BACKUP),
    "backup.last_backup_ts": " ".join(BACKUP),
    "backup.started_ts": " ".join(BACKUP),
    "backup.ts_source": " ".join(BACKUP),
    "backup.dumps": "backup_dump backup_dump_space",
    **{f"backup.dumps.{f}": "backup_dump backup_dump_space" for f in ("engine", "container", "files", "last_ts")},
    **{f"backup_server.repos.{f}": " ".join(BSRV) for f in (
        "name", "size_bytes", "snapshots", "last_activity", "lock_ts", "oldest_snapshot")},
    **{f"backup_server.{f}": "disk" for f in ("data_dir", "disk_total", "disk_used", "disk_free")},
    "extras.backup-server": " ".join(BSRV),
    "services.kind": "queue queue_stuck",
    "services.source": "queue queue_stuck qdrant",
    "services.queues": "queue queue_stuck",
    "services.qdrant": "qdrant",
    "db_stats.engine": "db_conn",
    "db_stats.container": "db_conn",
    "db_stats.conn_used": "db_conn",
    "kube_expiry": "kube_expiry",
    "flux": "flux_down flux_stale",
    "dns": "dns",
    **{f"disks.{f}": _DISK for f in ("mount", "used", "total", "avail", "inodes", "inodes_used")},
    "disk_devs": "disktemp disk_slow backup_transfer",
    "net_ifaces": "net_health",
    "tcp": "net_health",
    "top_mem": "mem_leak",
    "cpu_groups": "cpu_spin",
    "dstate": "pressure",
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
    "extras.queues": "queue_failed queue_stuck",
    "extras.units": "units unit_loop",
    "extras.vpn": "vpn_torrent vpn_heavy",
    "extras.vpnflow": "vpn_torrent vpn_heavy",
    "extras.web-certs": "web_cert",
    "extras.web-config": "web_config",
    "extras.web-realip": "cf_realip",
    "extras.workers": "workers",
}


# Здесь нет поля - сама беда ("бэкапа не было", "репозиторий пуст"): по остатку не открываем тоже
GUESS = frozenset(BACKUP + BSRV)


# источник, которого не узнал сам агент -> виды. На месте llm и services в отчете прежнее (uncollected.carry):
# отбоя по нему нет, а стоящая на месте глубина очереди - не "не разбирается"
_SOURCES = {"backup": frozenset(BACKUP), "clock": frozenset({"clock"}), "disks": frozenset(_DISK.split()),
            "llm": frozenset({"llm"}), "services": frozenset({"queue", "queue_stuck", "qdrant"})}


def _index() -> dict[str, frozenset[str]]:
    """Путь -> виды, вместе с родителями: выброшенный "docker.containers" - это все поля контейнеров."""
    out: dict[str, set[str]] = {}
    for path, kinds in _KINDS.items():
        parts = path.split(".")
        for n in range(len(parts), 0, -1):
            out.setdefault(".".join(parts[:n]), set()).update(kinds.split())
    return {k: frozenset(v) for k, v in out.items()}


_BY_PATH = _index()


def _of(path: str) -> frozenset[str]:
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
        out |= _of(str(path))
    return out


def lost(state: dict, blind: frozenset[str], seen: set[str], now: datetime,
         unheard: set[str] = frozenset()) -> tuple[dict[str, str], list[str]]:
    """(новое значение SINCE, виды, чей открытый алерт пора закрыть). seen - виды, беда которых видна и по
    остатку данных, unheard - тревога по ним до чата не дошла, она ждет. Виды со списком имен вместо уровня
    ведут его сами."""
    was = state.get(SINCE) or {}
    since = {k: was.get(k) or now.isoformat() for k in sorted(blind - OWN - seen)
             if isinstance(state.get(k), int) and state[k] > 0}
    late = [k for k, at in since.items() if k not in unheard and (now - datetime.fromisoformat(at)).total_seconds() >= LOST]
    return {k: at for k, at in since.items() if k not in late}, late


def kinds(rep: object) -> frozenset[str]:
    """Виды алертов, которые по этому отчету не закрывать."""
    return dropped(rep) | uncollected_kinds(rep)


def uncollected_kinds(rep: object) -> frozenset[str]:
    """Виды источников, которых не узнал агент: данные по ним в отчете прежние, это не свидетельство."""
    out: frozenset[str] = frozenset()
    miss = rep.get("uncollected") if isinstance(rep, dict) else None
    for x in miss if isinstance(miss, list) else ():
        out |= _SOURCES.get(x, frozenset()) if isinstance(x, str) else frozenset()
    return out


def silent(rep: object) -> frozenset[str]:
    """Из них - те, по которым и открывать нечего: данные прежние, блок helper'а пропал целиком или без
    времени (для правила это "helper молчит"), либо нехватка поля сама выглядит бедой (GUESS)."""
    out = (kinds(rep) & GUESS) | uncollected_kinds(rep)
    for path in (rep.get(report_data.INGEST_KEY) or ()) if isinstance(rep, dict) else ():
        parts = str(path).split(".")
        if parts[0] == "extras" and (len(parts) == 2 or parts[2:] == ["ts"]):
            out |= _of(str(path))
    return out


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
