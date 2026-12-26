"""Форма вложенных блоков отчета: поля, на которых держатся разделы панели.

Pydantic проверяет в отчете верхний уровень, блоки docker, kube, backup и extras идут как есть. Строка
вместо списка контейнеров или объект вместо версии роняли главную, Docker, Kubernetes, "Бэкапы" и
"Сервисы" у всех: страница читает блок без проверки, а граница ошибок одна на раздел.

Здесь не схема отчета, а только поля, которые кто-то читает без проверки: негодное значение
выбрасывается и названо в карточке (report_data.ingest_problem), все остальное и незнакомые поля
проходят как пришли. Поля нет или null - не ошибка: его не шлют старые агенты."""

from __future__ import annotations

import math

from app import report_data
from app.report_data import LOST_KEY

# путь -> поля. s - строка, n - число, o - список объектов, l - список строк, m - объект с объектами
# внутри, r - поле, без которого элемент списка не нужен. "x[]" - каждый объект списка x, "x{}" - каждый
# объект внутри объекта x
_FIELDS: dict[str, dict[str, str]] = {
    "docker": {"s": "version api_version compose", "o": "containers"},
    "docker.containers[]": {"s": "id name image state status policy health err img_ver unit",
                            "n": "restarts mem cpu exit img_created", "o": "ports", "l": "binds caps ro vols"},
    "kube": {"s": "flavor version", "o": "nodes workloads pods cronjobs volumes failed_jobs nodeports"},
    "kube.nodes[]": {"s": "name roles version ip", "l": "pressure"},
    "kube.workloads[]": {"s": "ns kind name", "n": "ready desired"},
    "kube.pods[]": {"s": "ns name phase node reason owner image ctrl msg u", "n": "restarts mem cpu"},
    "kube.cronjobs[]": {"s": "ns name schedule image active_job policy", "n": "last_schedule last_success active"},
    "kube.volumes[]": {"s": "name claim kind path node capacity class"},
    "kube.failed_jobs[]": {"s": "ns name reason", "n": "ts"},
    "kube.nodeports[]": {"s": "ns name type proto", "n": "port node_port"},
    "backup": {"s": "restic_version service_result ts_source mode schedule repo_dest", "o": "dumps",
               "n": "helper_version last_backup_ts duration_sec full_duration_sec started_ts", "l": "notes includes excludes missing"},
    "backup.dumps[]": {"s": "engine container dir error_why warn legacy", "n": "files size_bytes last_ts keep"},
    "backup_server": {"s": "version data_dir", "n": "helper_version port tls_port disk_total disk_used disk_free",
                      "o": "repos"},
    "backup_server.repos[]": {"s": "name", "r": "name", "n": "size_bytes snapshots last_activity lock_ts oldest_snapshot"},
    "services[]": {"s": "kind source", "n": "total", "o": "queues"},
    "services[].queues[]": {"s": "name vhost", "n": "ready unacked consumers"},
    "services[].qdrant": {"s": "state reason version", "o": "collections"},
    "services[].qdrant.collections[]": {"s": "name status optimizer_status", "n": "points_count"},
    "web_services[]": {"s": "kind source"},
    "db_stats[]": {"s": "engine container version", "n": "conn_used", "o": "dbs", "l": "users"},
    "db_stats[].dbs[]": {"s": "name", "n": "size"},
    "kube_expiry[]": {"s": "kind where note", "n": "expires"},
    "flux[]": {"s": "kind where reason message"},
    "dns": {"s": "mode miss_err", "n": "miss_ms miss_ts ts", "o": "servers"},
    "dns.servers[]": {"s": "addr err", "n": "ms"},
    "disks[]": {"s": "mount dev fs", "n": "used total avail inodes inodes_used"},
    "disk_devs[]": {"s": "dev", "r": "dev", "n": "util await temp"},
    "net_ifaces[]": {"s": "if", "n": "rx tx errs drops"},
    "disk_writers[]": {"s": "kind name", "n": "w r"},
    "net_users[]": {"s": "kind name", "n": "rx tx"},
    "top_cpu[]": {"s": "comm cmdline user state kind owner", "n": "pid cpu rss threads", "r": "cpu"},
    "top_mem[]": {"s": "comm cmdline user state kind owner", "n": "pid cpu rss threads"},
    "cpu_groups[]": {"s": "comm kind owner", "n": "n cpu"},
    "os_upd": {"s": "kernel kernel_new unatt", "n": "updates security reboot_ts upd_ts apt_ts ts", "l": "reboot_pkgs"},
    "tcp": {"o": "peers"},
    "tcp.peers[]": {"s": "ip proc", "n": "retrans port"},
    "dstate": {"o": "top stuck"},
    "extras.disk-health": {"o": "raid disks missing"},
    "extras.disk-health.raid[]": {"s": "dev state level map members failed spare sync"},
    "extras.disk-health.disks[]": {"s": "dev model serial type err health crit"},
    "extras.disk-health.missing[]": {"s": "dev"},
    "extras.disk-usage": {"o": "fs items"},
    "extras.units": {"o": "units restarting"},
    "extras.units.restarting[]": {"s": "unit", "n": "n"},
    "extras.web-rate": {"o": "logs"},
    "extras.queues": {"o": "brokers"},
    "extras.queues.brokers[]": {"o": "queues"},
    "extras.queues.brokers[].queues[]": {"n": "ready"},
    "extras.backup-runs": {"o": "runs"},
    "extras.backup-runs.runs[]": {"n": "add st proc dur"},
    "extras.backup-verify": {"o": "dumps"},
    "extras.backup-verify.dumps[]": {"s": "engine file code why"},
    "extras.backup-server": {"s": "restic", "m": "repos"},
    "extras.backup-server.repos{}": {"n": "check_ts"},
}


def _tree() -> dict:
    """{часть пути: (виды полей, вложенное)}, чтобы идти по отчету один раз"""
    root: dict = {"kinds": {}, "sub": {}, "need": ()}
    for path, kinds in _FIELDS.items():
        node = root
        for part in path.replace("[]", ".[]").replace("{}", ".{}").split("."):
            node = node["sub"].setdefault(part, {"kinds": {}, "sub": {}, "need": ()})
        node["kinds"] = {f: k for k, names in kinds.items() if k != "r" for f in names.split()}
        node["need"] = tuple(kinds.get("r", "").split())
    return root


_ROOT = _tree()
# Блоки helper'ов (report.d/*.json): каждый - объект. Незнакомый блок остается каким пришел
_HELPERS = frozenset((
    "autoban backup-mirror backup-runs backup-server backup-unit backup-verify changes cron custom-backups"
    " db-health db-sizes disk-health disk-usage docker-origin fpm gitlab gpu kube-dates kube-dumps kube-flux"
    " logerr oom queues sockfix units vpn vpnflow web-certs web-config web-rate web-realip webfiles workers").split())
_GONE = object()


def _fit(v, kind: str):
    """Значение нужного вида или _GONE."""
    if v is None:
        return v
    if kind == "s":
        if type(v) is str:
            return v
        return str(v) if type(v) in (int, float) else _GONE
    if kind == "n":
        if type(v) in (int, float, bool):
            return v
        try:
            f = float(v) if type(v) is str else math.nan
        except ValueError:
            return _GONE
        return f if math.isfinite(f) else _GONE
    if kind == "m":
        if type(v) is not dict:
            return _GONE
        return v if all(type(x) is dict for x in v.values()) else {
            k: x if type(x) is dict else {LOST_KEY: ["*"]} for k, x in v.items()}
    if type(v) is not list:
        return _GONE
    want = dict if kind == "o" else str
    return v if all(type(x) is want for x in v) else [x for x in v if type(x) is want]


def _ts(v):
    """Время в секундах; вне календаря (миллисекунды, мусор) дата из него не строится."""
    v = _fit(v, "n")
    return v if v is _GONE or v is None or 0 <= v < 2**37 else _GONE


def _lacks(x: dict, need: tuple[str, ...]) -> bool:
    # __proto__ - не имя: словарь страницы с таким ключом теряет свойства
    return any(x.get(f) is None or x[f] == "__proto__" for f in need)


def _mark(rec: dict | None, field: str) -> None:
    """Записи списка - какое ее поле выброшено: по ней не судят, соседние - как обычно (app/unobserved.py)."""
    if rec is not None:
        was = rec.get(LOST_KEY)
        rec[LOST_KEY] = [*(was if type(was) is list else []), field][-60:]


def _walk(obj: dict, node: dict, path: str, bad: list[str], rec: dict | None = None, top: str = "") -> None:
    """rec - запись списка, внутри которой мы сейчас, top - ее поле, в которое спустились."""
    for f, kind in node["kinds"].items():
        if f not in obj:
            continue
        v = obj[f]
        new = _GONE if type(v) is str and f in _NAME and len(v) > _NAME[f] else _fit(v, kind)
        if new is v:
            continue
        if new is _GONE:
            del obj[f]
        else:
            obj[f] = new
            if kind in "sn":
                continue  # число строкой и наоборот: данные на месте
        bad.append(path + f)
        _mark(rec, top or f)
    for part, sub in node["sub"].items():
        v = obj.get(part)
        if type(v) is dict:
            _walk(v, sub, f"{path}{part}.", bad, rec, top or part)
            for x in v.values() if "{}" in sub["sub"] else ():
                if type(x) is dict:
                    _walk(x, sub["sub"]["{}"], f"{path}{part}.", bad, x)
        elif type(v) is list and "[]" in sub["sub"]:
            item = sub["sub"]["[]"]
            for x in v:
                if type(x) is dict:
                    _walk(x, item, f"{path}{part}.", bad, x)
            if item["need"] and any(type(x) is dict and _lacks(x, item["need"]) for x in v):
                obj[part] = [x for x in v if type(x) is not dict or not _lacks(x, item["need"])]
                bad.append(path + part)


def mark(rep: dict, paths: list[tuple]) -> list[str]:
    """Обнуленные значения (report_data.nulled) - теми же именами, что у clean, и с той же отметкой в самих
    записях: число вне диапазона или слишком глубокий блок - такая же потеря, как поле не того вида."""
    names: dict[str, None] = {}
    for path in paths:
        node, cur, rec, top, parts = _ROOT, rep, None, "", []
        for p in path:
            sub = (node or {}).get("sub") or {}
            if type(p) is int:
                node = sub.get("[]")
                cur = cur[p] if type(cur) is list and p < len(cur) else None
                rec, top = (cur, "") if type(cur) is dict else (rec, top)
            else:
                key = "{}" if "{}" in sub and p not in sub else p
                cur = cur.get(p) if type(cur) is dict else None
                if key == "{}":  # имя записи, а не поля
                    rec, top = (cur, "") if type(cur) is dict else (rec, top)
                else:
                    parts.append(str(p)[:40])
                    top = top or str(p)[:40]
                node = sub.get(key)
        _mark(rec, top)
        names[".".join(parts[:6])] = None
    return list(names)


# Пределы длины. Размер тела их не заменяет: в 8 МБ помещается список на сотни тысяч записей, а каждая
# запись - это состояние в базе и разбор на каждом тике, и одна нода занимала панель целиком. Числа с
# запасом к настоящим серверам: контейнеров на одном docker-хосте - сотни (сеть bridge вмещает 1023),
# подов агент читает до 5000, слушающих сокетов шлет до 150; разделов бывает много при ZFS (датасет -
# раздел), интерфейсов - на узле Kubernetes или гипервизоре (по одному на под или ВМ)
MAX_CONTAINERS = 3000
_MAX_ITEMS = 10_000
_MAX_EXTRAS = 4000  # блоки helper'ов: агент берет до 256 КБ на файл, списки самих helper'ов - до 2000
_MAX_LIST = {("docker", "containers"): MAX_CONTAINERS, ("kube", "pods"): 5000, ("listen",): 1000,
             ("disks",): 2000, ("net_ifaces",): 2000, ("disk_devs",): 1000}
# Длиннее в отчете не бывает и строка: журналы и вывод команд агент присылает не в нем
_MAX_STR = 64 * 1024
# Имена, по которым панель ведет состояние (контейнер, под, юнит, интерфейс): у Docker, Kubernetes и systemd
# они не длиннее 255. Длиннее - не имя, поле выбрасывается, как число на его месте
_NAME = dict.fromkeys(("name", "id", "ns", "unit", "if", "dev", "vhost", "node", "claim"), 255) | {"mount": 4096}


def shorten(rep) -> list[tuple]:
    """Обрезает на месте списки, объекты и строки длиннее предела; возвращает пути обрезанного для mark:
    конец списка пропал так же, как выброшенная запись, и вывода "удалено" по нему никто не делает."""
    cut: list[tuple] = []
    todo: list[tuple] = [((), rep)]
    while todo:
        path, node = todo.pop()
        if type(node) is list:
            top = _MAX_LIST.get(path) or (_MAX_EXTRAS if path[:1] == ("extras",) else _MAX_ITEMS)
            if len(node) > top:
                del node[top:]
                cut.append(path)
            pairs = enumerate(node)
        else:
            top = _MAX_EXTRAS if path[:1] == ("extras",) else _MAX_ITEMS
            if len(node) > top:
                for k in list(node)[top:]:
                    del node[k]
                if path:
                    cut.append(path)
            pairs = node.items()
        long = None
        for k, v in pairs:
            t = type(v)
            if t is dict or t is list:
                if v:
                    todo.append(((*path, k), v))
            elif t is str and len(v) > _MAX_STR:
                long = [*(long or ()), k]
        for k in long or ():
            node[k] = node[k][:_MAX_STR]
            cut.append((*path, k))
    return cut


def storable(data, drop=frozenset(), zero=frozenset()) -> tuple[object, list[str]]:
    """Отчет, который примет PostgreSQL (report_data.nul_free, finite), и имена того, что обнулено."""
    hit: list = []
    lost = []
    if isinstance(data, dict):
        # число числового поля верхнего уровня вне BIGINT (2**70, 1e300): 422 или переполнение
        # колонки теряли весь отчет. Такое поле - как не присланное. Поля других типов (версия,
        # имя, платформа) не трогаем: число там - кривой отчет, и 422 лучше, чем отчет с
        # умолчаниями, который затер бы версию агента и снял цель обновления
        lost = [(k,) for k, v in data.items() if k in drop and isinstance(v, (int, float))
                and not isinstance(v, bool) and abs(v) > report_data.I64]
        data = {k: v for k, v in data.items() if (k,) not in lost} if lost else data
        # до остальных проверок: обрезанное им обходить незачем
        lost += shorten(data)
    out = report_data.finite(report_data.nul_free(data, hit), drop, zero, hit)
    if hit:
        lost += report_data.nulled(data, out)
    return out, mark(out, lost) if lost and isinstance(out, dict) else []


def clean(rep: dict) -> list[str]:
    """Чистит отчет на месте; возвращает пути выброшенного ("docker.containers", "services.queues").
    Ей же чистит сохраненные отчеты миграция 0162, имя не менять."""
    bad: list[str] = []
    _walk(rep, _ROOT, "", bad)
    extras = rep.get("extras")
    for name, b in list(extras.items()) if isinstance(extras, dict) else ():
        if b is not None and type(b) is not dict and name in _HELPERS:
            del extras[name]
            bad.append(f"extras.{name}")
            continue
        # возраст любого блока helper'а считается по ts: по кривому падали разборы во всех разделах
        if isinstance(b, dict) and "ts" in b and (ts := _ts(b["ts"])) is not b["ts"]:
            b.pop("ts") if ts is _GONE else b.update(ts=ts)
            if ts is _GONE:
                bad.append(f"extras.{str(name)[:40]}.ts")
    return list(dict.fromkeys(bad))
