"""Тексты аудита покрытия бэкапа (api/servers.py _backup_coverage: detail и note находок) и причины
сломанного дампа (collector.DUMP_ERROR_WHY и соседи, хвост алерта backup_dump) бэкенд пишет по-русски.
Английская панель переводит такие поля ответа целиком по фразам (frontend/src/backendText.ts, trBody):
строка, в которой после перевода осталась кириллица, показывается по-русски. Раньше фраз для
этих текстов не было вовсе, и английская панель показывала "Покрытие" и причины дампа по-русски.

Тексты берутся из настоящего кода бэкенда на синтетических отчетах: новая фраза в _backup_coverage
без перевода роняет тест. Тест собирает frontend/tests/backupText.check.ts (rolldown из node_modules
фронта)."""

import json
import re
import shutil
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app import backup_verify, collector, custom_backups, dump_reason, report_data, settings_store, uncollected
from app.api import servers as servers_api
from app.api.servers import _backup_coverage
from app.models import Server
from tests.test_custom_backups import _server as custom_server
from tests.test_kube_dumps import _server as kube_server

FRONT = Path(__file__).resolve().parents[2] / "frontend"
CLI = FRONT / "node_modules" / "rolldown" / "bin" / "cli.mjs"
CYR = re.compile("[а-яё]", re.I)
NOW = time.time()
GB = 1 << 30


def _docker(containers, bk=None, agent="2.0", **rep):
    report = {
        "clock_unix": int(NOW),
        "docker": {"present": True, "access": True, "containers": containers},
        "setup_versions": {"backup-setup": "0.20"},
        "backup": bk if bk is not None else {"present": True, "manageable": True, "configured": True},
        **rep,
    }
    return Server(name="node-a", token_hash="x", enabled=True, last_report=report, backup_not_required=False,
                  agent_version=agent)


def _running(name, image, **kw):
    return {"name": name, "image": image, "state": "running", **kw}


def _servers() -> list[Server]:
    # каждый движок в контейнере без дампа: "файловый снапшот ..., бэкапьте отдельно: <чем>" и
    # причины, по которым кнопки дампа нет (старые агент и helper)
    images = {**servers_api._DB_IMAGES, "qdrant": "Qdrant", "milvusdb/milvus": "Milvus",
              "semitechnologies/weaviate": "Weaviate", "chromadb/chroma": "Chroma"}
    every = [_running(f"db-{i}", f"{img}:1") for i, img in enumerate(images)]
    plain = _docker(every, bk={"present": True, "manageable": True, "configured": True, "mode": "include",
                               "includes": ["/etc"]},
                    disks=[{"mount": "/data", "used": 120 * GB}, {"mount": "/srv", "used": 3 * GB}],
                    kube={"volumes": [{"path": "/var/lib/vol-a", "claim": "data-a", "capacity": "10Gi"},
                                      {"path": "/var/lib/vol-b", "name": "vol-b"},
                                      {"kind": "nfs"}, {"kind": "csi"}, {"kind": "csi"}]})
    plain.last_report["docker"]["containers"].append(_running("app", "example/app:1", binds=["/srv/app-data"]))
    fresh = _docker([_running("pg-new", "postgres:16"), _running("vectors", "qdrant/qdrant:1")], agent="2.90",
                    setup_versions={"backup-setup": "0.60"})
    old_helper_docker = _docker([_running("mongo", "mongo:8"), _running("vectors", "qdrant/qdrant:1")],
                                agent="2.90")

    # дампы, которые снимает панель: ошибка (с причиной helper-а и без), снят, ждет первого, после
    # бэкапа файлов нет, контейнер остановлен штатно и не подтвержден
    names = ["pg-mem", "pg-frozen", "pg-err", "pg-ok", "pg-wait", "pg-late"]
    dumps = [
        {"engine": "pg", "container": "pg-mem", "error_ts": NOW - 60, "error_why": "memory"},
        {"engine": "pg", "container": "pg-frozen", "error_ts": NOW - 60, "error_why": "frozen"},
        {"engine": "pg", "container": "pg-err", "error_ts": NOW - 60},
        {"engine": "pg", "container": "pg-ok", "files": 3, "last_ts": NOW - 3600, "warn": "routines space", "legacy": "edited"},
        {"engine": "pg", "container": "pg-wait", "files": 0, "enabled_ts": NOW - 60},
        {"engine": "pg", "container": "pg-late", "files": 0, "enabled_ts": NOW - 7200},
        {"engine": "pg", "container": "pg-stopped"},
        {"engine": "pg", "container": "pg-gone"},
    ]
    containers = [_running(n, "postgres:16") for n in names] + [
        {"name": "pg-stopped", "image": "postgres:16", "state": "exited", "exit": 0, "policy": "unless-stopped"},
        {"name": "pg-gone", "image": "postgres:16", "state": "exited", "exit": 137}]
    with_backup = _docker(containers, bk={"present": True, "manageable": True, "configured": True, "dumps": dumps,
                                          "last_backup_ts": NOW - 600, "started_ts": NOW - 1200})
    # нода без файлового бэкапа: дамп по своему таймеру, копия только на ноде
    local = _docker([_running(n, "postgres:16") for n in ("pg-ok", "pg-wait", "pg-old")],
                    bk={"present": True, "manageable": True, "configured": False, "dumps": [
                        {"engine": "pg", "container": "pg-ok", "files": 3, "last_ts": NOW - 3600},
                        {"engine": "pg", "container": "pg-wait", "files": 0, "enabled_ts": NOW - 60},
                        {"engine": "pg", "container": "pg-old", "files": 2, "last_ts": NOW - 5 * 86400}]})
    local.last_seen = None
    # дампы без данных: схема ClickHouse и определения RabbitMQ
    partial = [_docker([_running("ch-dumped", "clickhouse/clickhouse-server:26"), _running("mq-dumped", "rabbitmq:4")],
                       bk={"present": True, "manageable": True, "configured": conf, "last_backup_ts": NOW - 600, "dumps": [
                           {"engine": "ch", "container": "ch-dumped", "files": 1, "last_ts": NOW - 3600},
                           {"engine": "rabbitmq", "container": "mq-dumped", "files": 0, "enabled_ts": NOW - 60}]})
               for conf in (True, False)]

    # нативная база: место запуска PostgreSQL не подтверждено, процесс на хосте
    native = _docker([], db_engines=["PostgreSQL", "Redis", "Qdrant"],
                     docker={"present": True, "access": True, "containers": [], "containers_complete": False})

    # kubernetes: поды контроллеров, поды без контроллера, лежащие поды, настроенный CronJob,
    # причины, по которым дамп из пода не включить
    pods = [
        {"ns": "db", "name": "pg-0", "phase": "Running", "owner": "StatefulSet", "image": "postgres:16"},
        {"ns": "db", "name": "pg-1", "phase": "Running", "owner": "StatefulSet", "image": "postgres:16"},
        {"ns": "db", "name": "ch-0", "phase": "Pending", "owner": "StatefulSet", "image": "clickhouse/clickhouse-server:26"},
        {"ns": "db", "name": "mongo-0", "phase": "Running", "ready": False, "owner": "StatefulSet", "image": "mongo:8"},
        {"ns": "db", "name": "es-0", "phase": "Running", "owner": "StatefulSet", "image": "elasticsearch:8"},
        {"ns": "db", "name": "qdrant-0", "phase": "Running", "owner": "StatefulSet", "image": "qdrant/qdrant:1"},
        {"ns": "db", "name": "qdrant-x-1", "phase": "Running", "owner": "", "image": "qdrant/qdrant:1"},
        {"ns": "db", "name": "qdrant-ds-ab12c", "phase": "Running", "owner": "DaemonSet", "image": "qdrant/qdrant:1"},
        {"ns": "db", "name": "docs-0", "phase": "Running", "owner": "StatefulSet", "image": "mongo:8"},
        {"ns": "db", "name": "debug-redis", "phase": "Running", "owner": "", "image": "redis:8"},
        {"ns": "db", "name": "mq-0", "phase": "Running", "owner": "StatefulSet", "image": "rabbitmq:4"},
        {"ns": "db", "name": "maria-0", "phase": "Running", "owner": "StatefulSet", "image": "mariadb:11"},
    ]
    kube = kube_server(pods)
    kube.last_report["kube"]["cronjobs"] = [
        {"ns": "db", "name": "mariadb-backup", "image": "mariadb:11", "schedule": "0 3 * * *"}]
    old_helper = kube_server(pods, setup_versions={"backup-setup": "0.20"})
    no_access = kube_server(pods, extras={"kube-dumps": {"v": 1, "ctl": "k0s"}})
    no_forward = kube_server(pods, setup_versions={"backup-setup": "0.60"})
    not_ready = kube_server(pods, setup_versions={"backup-setup": "0.60"},
                            extras={"kube-dumps": {"v": 1, "ctl": "k0s", "exec": True, "portforward": True}})
    no_forward.agent_version = not_ready.agent_version = "2.90"
    down = kube_server([{"ns": "db", "name": "maria-0", "phase": "Pending", "reason": "CrashLoopBackOff",
                         "owner": "StatefulSet", "image": "mariadb:11"},
                        {"ns": "db", "name": "pg-0", "phase": "Pending", "owner": "StatefulSet",
                         "image": "postgres:16"}])
    down.last_report["kube"]["cronjobs"] = [
        {"ns": "db", "name": "mariadb-backup", "image": "mariadb:11", "schedule": "0 3 * * *"}]
    return [plain, fresh, old_helper_docker, with_backup, local, native, kube, old_helper, no_access, no_forward,
            not_ready, down, custom_server(), *partial]


def backend_texts() -> list[str]:
    out: list[str] = []
    for srv in _servers():
        for a in _backup_coverage(srv):
            out += [a.detail, a.note, *a.remarks]
    # слова helper'а о дампе, в том числе незнакомые, итог проверки восстановления и "агент не видит"
    out += dump_reason.remarks({"warn": " ".join([*dump_reason.WARN, "colors"]), "legacy": "later"})
    out += dump_reason.LEGACY.values()
    dumps = [{"engine": e, "file": "/data/dumps/x.gz", "ok": None, "code": c} for e, c in (("pg", "not_in_backup"), ("mysql", "odd"))]
    now = datetime.now(timezone.utc)
    out += [t for _lvl, t in backup_verify.problems({"extras": {"backup-verify": {
        "v": 1, "ts": int(NOW), "files": {"ok": 1}, "dumps": dumps}}}, now)]
    blind = Server(name="b", token_hash="x", last_report={
        "uncollected": ["disks"], "ingest_failed": ["docker.containers"], "uncollected_since": {"disks": 0},
        "fields_unread": {"since": 0, "due": 0, "who": [["docker.containers", "web"]]}})
    out += uncollected.condition(blind, {}, now.timestamp())[1]["detail"].splitlines()[::2]
    # источники, которых ждут открытые алерты: брокер, Docker и юниты
    old = (now - timedelta(hours=30)).isoformat()
    waiting = Server(name="w", token_hash="x", last_report={"docker": {"present": True}, "services": []})
    waits = uncollected.condition(waiting, {"blind_since": {"docker_down": old}, "inst_gone": {
        "queue:rabbitmq|/|jobs": "?" + old, "unit_loop:app.service": "?" + old}}, now.timestamp())[1]["detail"]
    out += [x for x in waits.splitlines() if not x.startswith("↳")]
    # какие алерты ждут из-за непрочитанного поля: название каждого вида - из словаря панели
    titles = [v[0] for v in settings_store.SERVER_ALERT_KINDS.values()]
    for i in range(0, len(titles), 6):
        held = uncollected.some(titles[i:i + 6], 4)
        out.append(report_data.ingest_problem(["docker.containers.state"], held)["text"])
        out.append(f"панель уже 2 ч не может прочитать часть отчета, приостановлены алерты: {held}. "
                   "Поля: docker.containers.state (web) и еще 3")
    reasons = [*collector.DUMP_ERROR_WHY.values(), collector.dump_error_text("odd"),
               collector.dump_error_reason([{"error_ts": 1, "error_why": w} for w in ("stopped", "busy")]),
               collector._DUMP_REASON_ERROR, collector._DUMP_REASON_BACKUP,
               collector._DUMP_REASON_LOCAL]
    template = settings_store.SERVER_ALERT_KINDS["backup_dump"][1]
    out += reasons + [template.format(engines="pg@db-main, mysql", reason=r) for r in reasons]
    # скрипт чистки на сервере бэкапов испорчен полным диском
    broken = {"repos": {f"repo-{n}": {"cleaner": "script", "prune_broken": n} for n in (1, 2, 3)}}
    out += [why for _kind, why in collector.prune_problems({"repos": [{"name": n} for n in broken["repos"]]}, broken, now).values()]
    # настройка клиента не прошла: что стало с его прежним паролем (servers._orchestrate_setup)
    out += ["не удалось настроить бэкап на клиенте" + tail for tail in (
        ". Прежний пароль клиента возвращен, но его бэкап идет на 192.0.2.99, такого адреса у сервера бэкапов сейчас "
        "нет: если адрес сменился, повторите настройку",
        ". Клиент не ответил вовремя, а сервер бэкапов уже ждет новый пароль: если бэкап клиента теперь не проходит, "
        "повторите настройку")]
    # свой бэкап ноды: cron, таймер systemd и задания из метрик
    for kind in ("cron", "systemd", "metrics"):
        v = custom_backups.CustomBackupOut.model_construct(kind=kind, name="pg-dump", schedule="")
        out.append("свой бэкап: " + custom_backups.label(v))
    return [t for t in dict.fromkeys(out) if t]


@pytest.fixture(scope="module")
def translated(tmp_path_factory):
    node = shutil.which("node")
    if not node or not CLI.exists():
        pytest.skip("нет node или node_modules фронта (npm ci в frontend)")
    tmp = tmp_path_factory.mktemp("backup-text")
    texts = backend_texts()
    src = tmp / "texts.json"
    src.write_text(json.dumps(texts, ensure_ascii=False), encoding="utf-8")
    out = tmp / "check.mjs"
    subprocess.run(
        [node, str(CLI), "tests/backupText.check.ts", "--format", "esm", "--platform", "node", "-o", str(out)],
        cwd=FRONT, check=True, capture_output=True,
    )
    run = subprocess.run([node, str(out), str(src)], cwd=FRONT, check=True, capture_output=True, text=True,
                         encoding="utf-8")
    return dict(zip(texts, json.loads(run.stdout)))


def test_texts_cover_every_branch():
    """Генератор доходит до всех веток: без этого тест перевода молча проверял бы меньше."""
    texts = "\n".join(backend_texts())
    for part in ("дамп не снимался: у контейнера", "дамп не снимался: контейнер приостановлен",
                 "последний запуск дампа завершился ошибкой", "дамп снимает панель перед каждым бэкапом",
                 "по своему таймеру, копия только на этой ноде", "первый снимется в ближайший бэкап",
                 "первый снимется ночью", "после бэкапа файлов в /backup", "свежего файла нет больше двух суток",
                 "контейнер штатно остановлен", "работа контейнера не подтверждена", "дамп уже настроен: CronJob",
                 "база не работает, дамп настроен", "дамп снять не с чего", "свой бэкап: ",
                 "в kubernetes (под ", "под kubernetes: ", "процесс на хосте", "место запуска не подтверждено",
                 "не удалось определить StatefulSet", "обновите агент до 2.62", "обновите backup-helper до 0.50",
                 "обновите агент до 2.66", "дамп из пода снимает helper backup-setup",
                 "нет доступа к кластеру", "pods/portforward", "дамп этого движка из пода панель не снимает",
                 "для снапшотов Qdrant нужен StatefulSet", "для снапшотов Qdrant нужен один готовый под",
                 "обновите backup-helper до 0.51", "снапшоты Qdrant поддерживаются для одиночных",
                 "полный снапшот Qdrant",
                 "смонтированная ФС с данными", "данные контейнера «app»", "том kubernetes «data-a» (10Gi)",
                 "тома вне ноды (csi × 2, nfs × 1)", "реплики/MirrorMaker", "grafana.db / API дашбордов",
                 "дамп снят без процедур", "изменен руками", "перед каждым бэкапом: только схема",
                 "ближайший бэкап: только определения", "пустой или обрезан", "каталог дампов не входит",
                 "каталог данных (persistent volume)", "дамп не обновляется: pg@db-main"):
        assert part in texts, part


def test_backup_texts_are_translated_whole(translated):
    left = {ru: en for ru, en in translated.items() if CYR.search(en)}
    assert not left, "\n".join(left)


def test_backup_texts_spot_check(translated):
    why = collector.DUMP_ERROR_WHY
    assert translated[why["frozen"]] == "the dump was not taken: the container is paused"
    assert translated[why["memory"]] == ("the dump was not taken: the container is too close to its memory "
                                         "limit, a dump inside it could cause an OOM of the database")
    assert translated[why["space"]] == ("the dump was not taken: the disk is almost out of space, "
                                        "the earlier dumps are intact")
    assert translated["свой бэкап: pg-dump (таймер)"] == "own backup: pg-dump (timer)"
    assert translated["скрипт чистки испорчен, когда на диске кончалось место: снапшоты не удаляются"] == (
        "the cleanup script was damaged when the disk ran out of space: snapshots are not removed")
    assert all(not re.search("[а-яё]", translated[why], re.I) for _kind, why in collector._PRUNE_BROKEN.values())


def test_dump_downtime_has_english():
    """Цену включения дампа (Neo4j) карточка показывает через t(): без ключа в словаре - по-русски."""
    i18n = (FRONT / "src" / "i18n.tsx").read_text(encoding="utf-8")
    for text in servers_api._DUMP_DOWNTIME.values():
        assert f"'{text}':" in i18n, text
