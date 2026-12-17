"""Дамп базы из пода kubernetes — одной кнопкой, как у docker-контейнера.

Живой случай (15.09.2026, k8s-c, k0s): панель печатала CronJob с именами,
выведенными из имени пода, — его приходилось править руками, а после передеплоя он
переставал попадать в базу. Заодно под clickhouse-operator числился вторым ClickHouse.
Теперь дамп снимает helper на ноде через kubectl exec, а цель — контроллер пода: сам под
helper находит заново при каждом запуске.
"""

import time

from app.api.servers import _backup_coverage, _kube_workload
from app.models import Server
from app.schemas import BackupCommandIn

# время берём от текущего, иначе тест протухает: дамп старше двух суток панель
# считает сломанным (1.4.42)
NOW = time.time()

PODS = [
    {"ns": "default", "name": "chi-clickhouse-main-0-0-0", "phase": "Running",
     "owner": "StatefulSet", "image": "clickhouse/clickhouse-server:26.7.3.19"},
    # оператор управляет базой, но данных не держит
    {"ns": "default", "name": "clickhouse-operator-altinity-clickhouse-operator-6c7bb5ff42rwzf",
     "phase": "Running", "owner": "ReplicaSet", "image": "altinity/clickhouse-operator:0.25.3"},
    {"ns": "default", "name": "rabbitmq-0", "phase": "Running", "owner": "StatefulSet",
     "image": "docker.io/rabbitmq:4.3.4-management"},
    {"ns": "shop", "name": "mariadb-7d9f8b6c5d-x2x7l", "phase": "Running", "owner": "ReplicaSet",
     "image": "mariadb:11"},
]


def _server(pods=None, **rep_kw):
    rep = {
        "agent_version": "2.8",
        "backup": {"present": True, "manageable": True, "configured": False},
        "kube": {"pods": PODS if pods is None else pods},
        "setup_versions": {"backup-setup": "0.28"},
        "extras": {"kube-dumps": {"v": 1, "ctl": "k0s", "exec": True}},
    }
    rep.update(rep_kw)
    return Server(name="k8s-c", token_hash="x", enabled=True, last_report=rep,
                  backup_not_required=False)


def _audit(server):
    return {(a.subject, a.instance): a for a in _backup_coverage(server) if a.kind.startswith("db")}


def test_workload_of_a_pod():
    def wl(name, owner, ns="default"):
        return _kube_workload({"ns": ns, "name": name, "owner": owner})

    assert wl("chi-clickhouse-main-0-0-0", "StatefulSet") == "k8s.default.sts.chi-clickhouse-main-0-0"
    assert wl("postgres-12", "StatefulSet") == "k8s.default.sts.postgres"
    # хеш ReplicaSet меняется с каждым выкатом — в цель он не попадает
    assert wl("wordpress-mariadb-b65684cf4-p2z7l", "ReplicaSet") == "k8s.default.deploy.wordpress-mariadb"
    assert wl("redis-node-8xk2p", "DaemonSet", "cache") == "k8s.cache.ds.redis-node"
    # без контроллера под после пересоздания не найти
    assert wl("debug-shell", "") == ""
    assert wl("job-x-1", "Job") == ""


def test_pod_databases_get_the_dump_button():
    audit = _audit(_server())
    ch = audit[("ClickHouse", "k8s.default.sts.chi-clickhouse-main-0-0")]
    assert ch.can_dump and ch.dump_engine == "ch" and ch.container == ch.instance
    assert ch.pods == ["default/chi-clickhouse-main-0-0-0"]
    assert "StatefulSet default/chi-clickhouse-main-0-0" in ch.detail
    assert "манифест" not in ch.detail and "CronJob" not in ch.detail
    # оператор ClickHouse — не вторая база
    assert [k for k in audit if k[0] == "ClickHouse"] == [("ClickHouse", "k8s.default.sts.chi-clickhouse-main-0-0")]

    assert audit[("RabbitMQ", "k8s.default.sts.rabbitmq")].can_dump
    maria = audit[("MySQL/MariaDB", "k8s.shop.deploy.mariadb")]
    assert maria.can_dump and maria.dump_engine == "mysql"


def test_why_the_button_is_not_offered():
    old = _audit(_server(setup_versions={"backup-setup": "0.26"}))
    ch = old[("ClickHouse", "k8s.default.sts.chi-clickhouse-main-0-0")]
    assert not ch.can_dump and "0.28" in ch.detail
    assert "0.27" in old[("RabbitMQ", "k8s.default.sts.rabbitmq")].detail

    # ClickHouse helper 0.27 дампил, входя в базу, и спотыкался о пароль (k8s-c);
    # 0.28 читает схему из файлов metadata — кнопка только с ним. Остальным хватает 0.27.
    mid = _audit(_server(setup_versions={"backup-setup": "0.27"}))
    ch = mid[("ClickHouse", "k8s.default.sts.chi-clickhouse-main-0-0")]
    assert not ch.can_dump and "0.28" in ch.detail
    assert mid[("RabbitMQ", "k8s.default.sts.rabbitmq")].can_dump

    worker = _audit(_server(extras={"kube-dumps": {"v": 1, "ctl": "", "exec": False}}))
    ch = worker[("ClickHouse", "k8s.default.sts.chi-clickhouse-main-0-0")]
    assert not ch.can_dump and "управляющей ноде" in ch.detail

    # под без контроллера: найти его заново не по чему
    bare = _audit(_server(pods=[{"ns": "default", "name": "pg-debug", "phase": "Running",
                                 "owner": "", "image": "postgres:17"}]))
    pg = bare[("PostgreSQL", "")]
    assert not pg.can_dump and pg.pods == ["default/pg-debug"]


def test_enabled_pod_dump_closes_the_finding():
    dump = {"engine": "rabbitmq", "container": "k8s.default.sts.rabbitmq", "files": 2,
            "last_ts": NOW - 3600, "keep": 2, "dir": "/backup/rabbitmq/k8s.default.sts.rabbitmq"}
    s = _server(backup={"present": True, "manageable": True, "configured": False, "dumps": [dump]})
    rabbit = _audit(s)[("RabbitMQ", "k8s.default.sts.rabbitmq")]
    assert rabbit.kind == "db_ok" and rabbit.can_dump
    # на k8s-c файлового бэкапа нет: дамп идёт своим таймером, а не «перед бэкапом»
    assert "по своему таймеру" in rabbit.detail and "перед каждым бэкапом" not in rabbit.detail

    s = _server(backup={"present": True, "manageable": True, "configured": True, "dumps": [dump]})
    rabbit = _audit(s)[("RabbitMQ", "k8s.default.sts.rabbitmq")]
    assert "перед каждым бэкапом" in rabbit.detail

    fresh = dict(dump, files=0, last_ts=0, enabled_ts=NOW - 600)
    s = _server(backup={"present": True, "manageable": True, "configured": False, "dumps": [fresh]})
    assert "ночью по своему таймеру" in _audit(s)[("RabbitMQ", "k8s.default.sts.rabbitmq")].detail


def test_the_command_accepts_a_workload():
    cmd = BackupCommandIn(action="dump_setup", engine="ch",
                          container="k8s.default.sts.chi-clickhouse-main-0-0")
    assert cmd.container == "k8s.default.sts.chi-clickhouse-main-0-0"


def test_pod_that_cannot_start_is_not_a_host_process():
    """Живой случай 23.09.2026 (k8s-b): ClickHouse шесть часов не поднимался
    (нет секрета), панель выкидывала такой под из аудита и писала «процесс на хосте» -
    по процессу оператора, который на ноде остаётся. Предлагала включить дамп, а
    пробный дамп падал на «нет /var/lib/clickhouse/metadata»."""
    broken = [dict(p) for p in PODS]
    for p in broken:
        if p["name"].startswith("chi-clickhouse"):
            p.update(phase="Pending", ready=False, reason="CreateContainerConfigError")
    ch = _audit(_server(pods=broken))[("ClickHouse", "k8s.default.sts.chi-clickhouse-main-0-0")]
    assert ch.kind == "db" and not ch.can_dump
    assert "под не запущен (CreateContainerConfigError)" in ch.detail
    assert "процесс на хосте" not in ch.detail
    assert ch.pods == ["default/chi-clickhouse-main-0-0-0"]

    # отработавший под Job'а живой базой не считаем: поднимать там нечего, и находки нет
    done = [{"ns": "default", "name": "pg-dump-29833860-x", "phase": "Succeeded",
             "owner": "Job", "image": "postgres:18"}]
    assert [k for k in _audit(_server(pods=done)) if k[0] == "PostgreSQL"] == []


def test_dump_cronjob_does_not_hide_a_dead_database():
    """postgres-0 семь часов в CrashLoopBackOff (не нашёлся TLS-сертификат), а карточка
    была зелёной: ветка «дамп уже настроен: CronJob» срабатывала раньше проверки подов."""
    pods = [{"ns": "default", "name": "postgres-0", "phase": "Running", "ready": False,
             "owner": "StatefulSet", "image": "postgres:18", "reason": "CrashLoopBackOff",
             "restarts": 83}]
    cj = [{"ns": "default", "name": "kervax-dump-pg-postgres", "image": "postgres:18",
           "schedule": "0 2 * * *"}]
    s = _server(pods=pods)
    s.last_report["kube"]["cronjobs"] = cj
    pg = _audit(s)[("PostgreSQL", "")]
    assert pg.kind == "db" and "под не запущен (CrashLoopBackOff)" in pg.detail
    assert "дамп настроен: CronJob default/kervax-dump-pg-postgres" in pg.detail

    # поднялся - снова обычное «дамп уже настроен», без находки
    pods[0].update(ready=True, reason="")
    s = _server(pods=pods)
    s.last_report["kube"]["cronjobs"] = cj
    assert _audit(s)[("PostgreSQL", "")].kind == "db_ok"


def test_two_grafana_deployments_are_two_instances():
    """Две Grafana на ноде k3s - Deployment'ы в разных namespace, у каждой своя grafana.db.
    Агент до 2.81 не слал образ Grafana-пода, и панель видела одну находку «процесс на хосте»."""
    pods = [
        {"ns": "default", "name": "grafana-7c9d8f6b5d-x2k7m", "phase": "Running", "ready": True,
         "owner": "ReplicaSet", "image": "grafana/grafana:11.3.0"},
        {"ns": "team-dev", "name": "grafana-5f4c7b9d8c-q8w4z", "phase": "Running", "ready": True,
         "owner": "ReplicaSet", "image": "docker.io/grafana/grafana-oss:10.4.1"},
    ]
    s = _server(pods=pods, db_engines=["Grafana"], setup_versions={"backup-setup": "0.61"})
    got = {k: a for k, a in _audit(s).items() if k[0] == "Grafana"}
    assert set(got) == {("Grafana", "k8s.default.deploy.grafana"), ("Grafana", "k8s.team-dev.deploy.grafana")}
    for (_, inst), a in got.items():
        assert a.can_dump and a.dump_engine == "grafana" and a.container == inst, a.detail
        assert "процесс на хосте" not in a.detail
    assert got[("Grafana", "k8s.team-dev.deploy.grafana")].pods == ["team-dev/grafana-5f4c7b9d8c-q8w4z"]


def test_loki_and_promtail_are_not_grafana():
    """grafana/loki, promtail, alloy - образы org grafana/, но своей grafana.db у них нет:
    ни находки Grafana, ни «дамп уже настроен» по их CronJob."""
    from app.api.servers import _db_engine_of
    from app.collector import _looks_dump_cron

    for img in ("grafana/loki:3.4", "grafana/promtail:3.4", "grafana/alloy:v1.8", "grafana/tempo:2.7",
                "grafana/mimir:2.15", "grafana/k6:latest", "grafana/agent:v0.44", "grafana/grafana-image-renderer:3"):
        assert _db_engine_of(img) is None, img
    for img in ("grafana/grafana:11", "grafana/grafana-enterprise:11", "bitnami/grafana:11@sha256:0123"):
        assert _db_engine_of(img) == "Grafana", img

    pods = [
        {"ns": "logs", "name": "loki-0", "phase": "Running", "owner": "StatefulSet", "image": "grafana/loki:3.4"},
        {"ns": "logs", "name": "promtail-x7k2p", "phase": "Running", "owner": "DaemonSet",
         "image": "grafana/promtail:3.4"},
    ]
    s = _server(pods=pods, docker={"present": True, "access": True, "containers": [
        {"name": "logs-alloy", "image": "grafana/alloy:v1.8", "state": "running"}]})
    assert [k for k in _audit(s) if k[0] == "Grafana"] == []

    cj = {"ns": "logs", "name": "grafana-logs-backup", "image": "grafana/loki:3.4", "schedule": "0 3 * * *"}
    assert not _looks_dump_cron(cj)
    assert _looks_dump_cron(dict(cj, image="grafana/grafana:11"))
    s = _server(pods=[{"ns": "default", "name": "grafana-7c9d8f6b5d-x2k7m", "phase": "Running",
                       "owner": "ReplicaSet", "image": "grafana/grafana:11"}],
                setup_versions={"backup-setup": "0.61"})
    s.last_report["kube"]["cronjobs"] = [cj]
    graf = _audit(s)[("Grafana", "k8s.default.deploy.grafana")]
    assert graf.kind == "db" and graf.can_dump and "CronJob" not in graf.detail
