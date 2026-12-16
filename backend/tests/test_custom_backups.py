"""Свои бэкапы ноды: заданные без панели cron, systemd-таймеры и скрипты с метриками.

Данные — как их прислал helper с тестовой ноды demo-web-b (сентябрь 2026): ансибл-роль
pg-backup по крону с метриками, таймер дампа Neo4j и таймер бэкапа SQLite n8n, который
в ту ночь упал по таймауту. Панель их не видела и звала «нужен отдельный дамп».
"""

from datetime import datetime, timedelta, timezone

import httpx

from app import collector, custom_backups
from app.models import Server

NOW = datetime(2026, 9, 14, 12, 0, tzinfo=timezone.utc)
T = int(NOW.timestamp())


def _jobs():
    return [
        {"id": "systemd:n8n-sqlite-backup.timer", "kind": "systemd", "name": "n8n-sqlite-backup",
         "desc": "Consistent n8n SQLite backup", "schedule": "*-*-* 00:45:00", "engines": ["SQLite"],
         "files": False, "containers": [], "unit": "n8n-sqlite-backup.service",
         "ok": 0, "ok_ts": 0, "run_ts": T - 11 * 3600, "result": "timeout", "running": False,
         "next_ts": T + 12 * 3600, "prev_ts": 0, "enabled": True},
        {"id": "systemd:neo4j-backup.timer", "kind": "systemd", "name": "neo4j-backup",
         "schedule": "*-*-* 01:30:00", "engines": ["Neo4j"], "files": False, "containers": ["neo4j"],
         "ok": 1, "ok_ts": T - 10 * 3600, "run_ts": T - 10 * 3600, "result": "success",
         "running": False, "next_ts": T + 13 * 3600, "prev_ts": T - 11 * 3600, "enabled": True},
        {"id": "cron:0a1b2c3d4e5f", "kind": "cron", "name": "pg_backup_run.sh", "schedule": "0 4 * * *",
         "engines": ["PostgreSQL"], "files": False, "containers": ["postgresql"],
         "user": "root", "ok": 1, "ok_ts": T - 8 * 3600, "size_bytes": 1682026335,
         "dir": "/app/backups/postgres", "log": "/var/log/pg_backup/cron_postgresql.log",
         "metrics": "/var/lib/node_exporter/textfile_collector/pg_backup_postgresql.prom",
         "dbs": [{"name": "webdb", "ok": 1, "ts": T - 8 * 3600, "size_bytes": 1682022719},
                 {"name": "postgres", "ok": 1, "ts": T - 8 * 3600, "size_bytes": 3616}]},
    ]


def _server(jobs=None, **kw):
    rep = {
        "db_engines": ["Neo4j", "PostgreSQL"],
        "docker": {"present": True, "access": True, "containers": [
            {"name": "postgresql", "image": "postgresql-postgresql", "state": "running"},
            {"name": "litellm-db", "image": "postgres:16-alpine", "state": "running"},
            {"name": "neo4j", "image": "neo4j:5.26-community", "state": "running"},
        ]},
        "extras": {"custom-backups": {"v": 1, "ts": T, "jobs": _jobs() if jobs is None else jobs}},
    }
    rep.update(kw.pop("report", {}))
    kw.setdefault("backup_not_required", True)
    return Server(name="demo-web-b", token_hash="x", enabled=True, last_seen=NOW,
                  offline_after_seconds=120, last_report=rep, **kw)


def test_statuses():
    views = {v.name: v for v in custom_backups.views(_server(), NOW)}
    n8n = views["n8n-sqlite-backup"]
    assert n8n.status == "failed" and "таймаут" in n8n.problem
    assert views["neo4j-backup"].status == "ok"
    pg = views["pg_backup_run.sh"]
    assert pg.status == "ok" and [d.name for d in pg.dbs] == ["webdb", "postgres"]

    # суточный бэкап имеет право пропустить одну ночь, а второй пропуск — уже поломка
    old = _jobs()[2] | {"ok_ts": T - 30 * 3600}
    assert custom_backups.evaluate(old, NOW, set()).status == "ok"
    old["ok_ts"] = T - 50 * 3600
    stale = custom_backups.evaluate(old, NOW, set())
    assert stale.status == "stale" and "нет свежего" in stale.problem

    # выключенный таймер, а прошлый прогон свежий: человек сам его снял, алерта еще нет
    off = _jobs()[1] | {"enabled": False}
    v = custom_backups.evaluate(off, NOW, set())
    assert v.status == "off" and not v.problem
    # бэкапа нет дольше двух интервалов - вот это уже беда
    long_off = off | {"ok_ts": T - 3 * 86400, "run_ts": T - 3 * 86400, "prev_ts": T - 3 * 86400, "next_ts": 0}
    v = custom_backups.evaluate(long_off, NOW, set())
    assert v.status == "disabled" and v.problem == "таймер выключен, последний прогон 3 дн назад"
    # идёт прямо сейчас — не проблема, даже если прошлый упал
    run = _jobs()[0] | {"running": True}
    assert custom_backups.evaluate(run, NOW, set()).status == "running"
    # по крону без метрик и без файлов не видно, когда он отработал
    blind = {"id": "cron:x", "kind": "cron", "name": "x.sh", "schedule": "0 1 * * *", "ok": -1}
    assert custom_backups.evaluate(blind, NOW, set()).status == "unknown"
    # отмеченное «не отслеживать» не алертит
    assert custom_backups.evaluate(_jobs()[0], NOW, {"systemd:n8n-sqlite-backup.timer"}).status == "ignored"


def test_prometheus_flag_file_is_not_a_job():
    """restic_backup_monitoring_disabled.prom глушит алерты restic в Prometheus. Бэкапом он не
    является, и задание "не понять" в разделе висеть не должно"""
    flag = {"id": "metrics:restic_backup_monitoring_disabled", "kind": "metrics",
            "name": "restic_backup_monitoring_disabled", "schedule": "", "ok": -1, "ok_ts": 0,
            "metrics": "/var/lib/node_exporter/textfile_collector/restic_backup_monitoring_disabled.prom"}
    s = _server(jobs=_jobs() + [flag])
    assert "restic_backup_monitoring_disabled" not in {v.name for v in custom_backups.views(s, NOW)}
    assert len(custom_backups.jobs_of(s)) == 3
    # задание cron с похожим словом в имени остается
    cron = dict(flag, id="cron:1", kind="cron", name="restic_backup_monitoring_disabled")
    assert len(custom_backups.jobs_of(_server(jobs=[cron]))) == 1


def _timer(name, **kw):
    job = {"id": f"systemd:{name}.timer", "kind": "systemd", "name": name, "desc": "",
           "schedule": "*-*-* 22:15:00", "engines": [], "files": True, "containers": [],
           "unit": f"{name}.service", "script": "", "ok": -1, "ok_ts": 0, "run_ts": 0,
           "running": False, "next_ts": 0, "prev_ts": 0, "enabled": False}
    return job | kw


def test_never_run_disabled_timer_is_no_alert():
    """Таймер поставили выключенным и включили через несколько часов: раньше в TG приходило
    "свой бэкап не запускается", а потом "свои бэкапы снова отрабатывают", хотя задание ни разу
    не запускалось. Недоделанная установка - не беда"""
    s = _server(jobs=_jobs()[1:] + [_timer("files-sync")])
    v = {x.name: x for x in custom_backups.views(s, NOW)}["files-sync"]
    assert v.status == "off" and not v.problem
    assert custom_backups.problems(s, NOW) == []
    assert collector._server_conditions(s, NOW)["backup_custom"][0] == 0


def test_updater_is_not_an_own_backup():
    """gitlab-autoupgrade делает gitlab-backup и rsync-снимок только перед обновлением, helper
    видел rsync в теле и отдавал его своим бэкапом с вечным "не видно" и "таймер выключен"."""
    au = _timer("gitlab-autoupgrade", desc="GitLab autoupgrade (/opt/scripts/gitlab-autoupgrade.sh)",
                script="/opt/scripts/gitlab-autoupgrade.sh")
    apt = _timer("app-update", unit="app-update.service")
    s = _server(jobs=_jobs() + [au, apt])
    names = {v.name for v in custom_backups.views(s, NOW)}
    assert "gitlab-autoupgrade" not in names and "app-update" not in names
    assert "gitlab-autoupgrade" not in " ".join(custom_backups.problems(s, NOW))
    # настоящий бэкап GitLab по крону и таймер бэкапа перед обновлением - свои бэкапы
    gl = {"id": "cron:bb22", "kind": "cron", "name": "gitlab-backup", "schedule": "0 2 * * *", "ok": -1}
    pre = _timer("backup-before-upgrade")
    # у крона панель видит только имя скрипта, а про бэкап сказано в аргументе
    # ("v-update-sys-queue backup"): решает helper по всей командной строке
    queue = {"id": "cron:cc33", "kind": "cron", "name": "v-update-sys-queue", "schedule": "*/5 * * * *",
             "script": "/usr/local/panel/bin/v-update-sys-queue", "ok": -1}
    names = {v.name for v in custom_backups.views(_server(jobs=[gl, pre, queue]), NOW)}
    assert names == {"gitlab-backup", "backup-before-upgrade", "v-update-sys-queue"}


def test_deployer_is_not_an_own_backup():
    """Автодеплой снимает pg_dump перед миграциями только для своего отката. Образ еще не
    собрали, docker pull упал - пришло "Упал свой бэкап app-deploy". helper с 0.56 таких не
    отдает, здесь - для нод со старым helper'ом: таймер с deploy/rollout в имени, юните,
    описании или имени скрипта и без слова про бэкап"""
    dep = _timer("app-deploy", desc="App autodeploy", script="/opt/app/app-deploy.sh",
                 engines=["PostgreSQL"], enabled=True, ok=0, run_ts=T - 600, result="exit-code")
    roll = _timer("web-images", desc="Roll out new images", script="/opt/web/rollout.sh")
    s = _server(jobs=_jobs() + [dep, roll])
    names = {v.name for v in custom_backups.views(s, NOW)}
    assert not {"app-deploy", "web-images"} & names
    assert "app-deploy" not in " ".join(custom_backups.problems(s, NOW))
    assert "app-deploy.service" not in collector.backup_units(s, s.last_report)
    # слово про бэкап решает в пользу бэкапа, каталог deploy - не имя задания
    keep = [_timer("deploy-backup", script="/opt/app/deploy-backup.sh"),
            _timer("pg-save", script="/home/deploy/bin/pg-save.sh"),
            _timer("db-dump", desc="Dump before the nightly deploy window")]
    names = {v.name for v in custom_backups.views(_server(jobs=keep), NOW)}
    assert names == {"deploy-backup", "pg-save", "db-dump"}


def test_deploy_in_description_or_backup_tool_keeps_a_backup():
    """deploy решает только в имени таймера, юнита и файла скрипта: у systemd-run в Description
    лежит команда (/srv/deploy/pgsave.sh), свободный текст пишет "before the deploy window".
    Инструмент бэкапа в имени оставляет задание бэкапом, обновлялку - нет (restic-update)"""
    keep = [_timer("run-r5c1d2", desc="/srv/deploy/pgsave.sh", script="/srv/deploy/pgsave.sh"),
            _timer("pg-copy", desc="PostgreSQL copy before the deploy window", script="/opt/app/pg-copy.sh"),
            _timer("pgbackrest-deploy", script="/opt/pg/pgbackrest-deploy.sh"),
            _timer("walg-rollout")]
    drop = [_timer("restic-update", desc="Update restic"), _timer("app-deploy", script="/opt/app/run.sh")]
    names = {v.name for v in custom_backups.views(_server(jobs=keep + drop), NOW)}
    assert names == {"run-r5c1d2", "pg-copy", "pgbackrest-deploy", "walg-rollout"}


def _gone_server(jobs, ts=T, ver="0.56"):
    s = _server(jobs=jobs, report={"setup_versions": {"backup-setup": ver}} if ver else {})
    s.last_report["extras"]["custom-backups"]["ts"] = ts
    return s


def test_gone_only_when_the_rule_dropped_the_job():
    """Тихое закрытие алерта "Упал свой бэкап" (без отбоя "снова отрабатывают") - только когда
    задание перестало считаться бэкапом: (а) старый helper еще отдает автодеплой, (б) задание
    пропало, а helper с открытия алерта сменил версию. Остальное - обычный отбой"""
    dep = _timer("app-deploy", script="/opt/app/app-deploy.sh", engines=["PostgreSQL"], enabled=True)
    real = _jobs()[1]  # neo4j-backup
    gone = custom_backups.gone
    # (а) старый helper отдает автодеплой - при любой версии
    assert gone(_gone_server([dep, real], ver="0.55"), NOW, ["app-deploy"], "0.55")
    # (б) задание пропало, версия сменилась; алерт открыт панелью до правила - версия неизвестна,
    # тогда сменой считается helper 0.56 и новее
    assert gone(_gone_server([real]), NOW, ["app-deploy"], "0.55")
    assert gone(_gone_server([real]), NOW, ["app-deploy"], None)
    # пропало при той же версии (скан не увидел юниты, скрипт удалили) или после 0.56 - обычный отбой:
    # только переход через версию с правилом объясняет пропажу
    assert not gone(_gone_server([real]), NOW, ["app-deploy"], "0.56")
    assert not gone(_gone_server([real], ver="0.57"), NOW, ["app-deploy"], "0.56")
    assert gone(_gone_server([real], ver="0.57"), NOW, ["app-deploy"], "0.55")
    assert not gone(_gone_server([real], ver="0.55"), NOW, ["app-deploy"], None)
    assert not gone(_gone_server([real], ver=""), NOW, ["app-deploy"], "0.55")
    assert not gone(_gone_server([real]), NOW, ["app-deploy"], "")
    # застывший, пропавший блок и пустой список - судить не по чему
    assert not gone(_gone_server([dep], ts=T - 5 * 3600), NOW, ["app-deploy"], "0.55")
    s = _gone_server([real])
    del s.last_report["extras"]["custom-backups"]
    assert not gone(s, NOW, ["app-deploy"], "0.55")
    assert not gone(_gone_server([]), NOW, ["app-deploy"], "0.55")
    # список упирается в предел helper'а: пропавшее могло не уместиться
    many = [_timer(f"db-{i}-backup") for i in range(40)]
    assert not gone(_gone_server(many), NOW, ["app-deploy"], "0.55")
    # частичное: настоящий бэкап из того же алерта на месте и починился - это отбой
    assert not gone(_gone_server([dep, real], ver="0.55"), NOW, ["app-deploy", "neo4j-backup"], "0.55")
    assert not gone(_gone_server([real]), NOW, ["app-deploy", "neo4j-backup"], "0.55")
    assert not gone(_gone_server([dep]), NOW, [], "0.55")


def test_alert_names_come_from_jobs():
    """О ком алерт - имена заданий, а не разбор текста проблемы: " (" в нем (база "shop (eu)")
    давал имя "pg-dump (последний прогон ... shop" """
    odd = _jobs()[0] | {"id": "systemd:pg-dump.timer", "name": "pg-dump",
                        "dbs": [{"name": "shop (eu)", "ok": 0, "ts": 0, "size_bytes": 0}]}
    s = _server(jobs=[odd])
    assert collector._server_conditions(s, NOW)["backup_custom"][1]["who"] == ["pg-dump"]


def test_frozen_scan_raises_nothing():
    """helper перестал запускаться: застывший снимок не должен через двое суток превратиться
    в «нет свежего бэкапа» по заданиям, которые исправно работают."""
    s = _server()
    s.last_report["extras"]["custom-backups"]["ts"] = T - 5 * 3600
    views = custom_backups.views(s, NOW)
    assert {v.status for v in views} == {"unknown"} and all(v.scan_stale for v in views)
    assert collector._server_conditions(s, NOW)["backup_custom"][0] == 0
    # покрытие при этом держится: задания никуда не делись
    from app.api.servers import _backup_coverage
    audit = {(a.subject, a.instance): a for a in _backup_coverage(s)}
    assert audit[("PostgreSQL", "postgresql")].kind == "db_ok"


def test_intervals():
    assert custom_backups.cron_interval("0 4 * * *") == 86400
    assert custom_backups.cron_interval("*/15 * * * *") == 900
    assert custom_backups.cron_interval("0 */6 * * *") == 6 * 3600
    assert custom_backups.cron_interval("0 3 * * 0") == 7 * 86400
    # дни недели: самый длинный перерыв между ними, а не "раз в неделю"
    assert custom_backups.cron_interval("30 9 * * 3,6") == 4 * 86400
    assert custom_backups.cron_interval("0 3 * * 1-5") == 3 * 86400
    assert custom_backups.cron_interval("0 3 * * mon,thu") == 4 * 86400
    assert custom_backups.cron_interval("0 * * * 1-5") == 3 * 86400
    assert custom_backups.cron_interval("15 2 * * 7") == 7 * 86400
    assert custom_backups.cron_interval("0 3 * * 1-7") == 86400
    assert custom_backups.cron_interval("0 */6 * * 0-6") == 6 * 3600
    assert custom_backups.cron_interval("0 3 * * fri-mon") == 7 * 86400
    assert custom_backups.cron_interval("@hourly") == 3600
    assert custom_backups.calendar_interval("*-*-* 01:30:00") == 86400
    assert custom_backups.calendar_interval("weekly") == 7 * 86400
    assert custom_backups.calendar_interval("Sun *-*-* 03:00:00") == 7 * 86400
    # ежечасный бэкап протухает быстрее ежедневного, но не раньше двух часов
    hourly = {"kind": "cron", "schedule": "0 * * * *"}
    assert custom_backups.stale_after(hourly) == 2 * 3600


def test_coverage_is_per_database():
    """Свой бэкап закрывает находку только по той базе, которую он действительно бэкапит:
    pg_backup снимает контейнер postgresql, а litellm-db на той же ноде остаётся без дампа."""
    from app.api.servers import _backup_coverage

    audit = {(a.subject, a.instance): a for a in _backup_coverage(_server())}
    assert audit[("PostgreSQL", "postgresql")].kind == "db_ok"
    assert "pg_backup_run.sh" in audit[("PostgreSQL", "postgresql")].detail
    assert audit[("PostgreSQL", "litellm-db")].kind == "db"
    assert audit[("Neo4j", "neo4j")].kind == "db_ok"

    # задание без ссылок на контейнеры закрывает базу, только если она на ноде одна
    jobs = _jobs()
    jobs[2]["containers"] = []
    audit = {(a.subject, a.instance): a for a in _backup_coverage(_server(jobs))}
    assert audit[("PostgreSQL", "postgresql")].kind == "db"
    assert audit[("PostgreSQL", "litellm-db")].kind == "db"

    # нативная postgres (без контейнера) и дамп без контейнера — покрыта
    native = _server(jobs, report={"docker": {"present": False}, "db_engines": ["PostgreSQL"]})
    audit = {(a.subject, a.instance): a for a in _backup_coverage(native)}
    assert audit[("PostgreSQL", "")].kind == "db_ok"

    # «не отслеживать» — и покрытие не закрывает
    ign = _server()
    ign.custom_backup_ignored = ["cron:0a1b2c3d4e5f"]
    audit = {(a.subject, a.instance): a for a in _backup_coverage(ign)}
    assert audit[("PostgreSQL", "postgresql")].kind == "db"


def test_alert_conditions():
    cond = collector._server_conditions(_server(), NOW)
    lvl, ctx = cond["backup_custom"]
    assert lvl == 1 and "n8n-sqlite-backup" in ctx["jobs"] and ctx["n"] == 1

    ok_jobs = _jobs()[1:]
    cond = collector._server_conditions(_server(ok_jobs), NOW)
    assert cond["backup_custom"][0] == 0

    # старый helper без блока: условие есть и равно нулю — прошлый алерт закроется
    s = _server([])
    s.last_report.pop("extras")
    assert collector._server_conditions(s, NOW)["backup_custom"][0] == 0


def test_cron_job_seen_without_touching_it():
    """Своё cron-задание без метрик и без файлов в известном каталоге раньше было «не видно».
    Теперь запуски берутся из журнала cron, итог — из отметки, которую пишет сам скрипт, или
    из снимка, сохранённого restic в свой кэш. Живой случай: admin-a, сентябрь 2026 —
    sekvyr/backup.sh пишет data/backup.json, noderoost/backup-offsite.sh делает restic backup."""
    base = {"kind": "cron", "schedule": "17 3 * * *", "engines": [], "containers": [], "ok": -1}

    def ev(**kw):
        return custom_backups.evaluate(base | {"id": "cron:x", "name": "backup.sh"} | kw, NOW, set())

    # видны только запуски: «запускается», а не «не видно», и это не проблема
    ran = ev(run_ts=T - 9 * 3600, run_src="journal")
    assert ran.status == "ran" and not ran.problem
    # cron двое суток не запускал ежедневное задание — поломка, а не «не понять»
    silent = ev(run_ts=T - 50 * 3600, run_src="journal")
    assert silent.status == "stale" and "не запускал" in silent.problem
    # время записи лога так не читаем: скрипт может писать в лог только при ошибке
    assert ev(run_ts=T - 50 * 3600, run_src="log").status == "unknown"

    # отметка скрипта
    good = ev(ok=1, ok_ts=T - 9 * 3600, run_ts=T - 9 * 3600, run_src="journal",
              evidence="state", state="/app/sekvyr/data/backup.json", size_bytes=19318159)
    assert good.status == "ok" and good.state.endswith("backup.json") and good.evidence == "state"
    assert "неудачн" in ev(ok=0, fail="state").problem
    died = ev(ok=0, fail="state_old", run_ts=T - 9 * 3600, run_src="journal")
    assert died.status == "failed" and "прервался" in died.problem
    # старая отметка об успехе: успех давний — как и раньше, «нет свежего бэкапа»
    assert ev(ok=1, ok_ts=T - 60 * 3600, evidence="state").status == "stale"

    # restic: снимок в кэше после запуска — успех, после запуска снимка нет — провал
    offsite = ev(name="backup-offsite.sh", files=True, ok=1, ok_ts=T - 8 * 3600,
                 run_ts=T - 8 * 3600 - 4, run_src="journal", evidence="restic", duration_sec=4)
    assert offsite.status == "ok" and offsite.duration_sec == 4
    lost = ev(ok=0, fail="restic", evidence="restic", run_ts=T - 8 * 3600, run_src="journal")
    assert lost.status == "failed" and "restic" in lost.problem

    # алерт: провал и тишина cron — да, «запускается» — нет
    def jobs(**kw):
        return [base | {"id": "cron:y", "name": "backup.sh"} | kw]

    def lvl(js):
        return collector._server_conditions(_server(js), NOW)["backup_custom"][0]

    assert lvl(jobs(run_ts=T - 9 * 3600, run_src="journal")) == 0
    assert lvl(jobs(run_ts=T - 50 * 3600, run_src="journal")) == 1
    assert lvl(jobs(ok=0, fail="restic")) == 1


def test_own_file_backup_counts_as_configured():
    """restic/borg, настроенный без панели, — это бэкап: «не настроен» было бы враньём.
    Дамп одной базы бэкапом всей ноды не считается."""
    borg = {"id": "cron:b", "kind": "cron", "name": "borg-backup.sh", "schedule": "0 2 * * *",
            "engines": [], "files": True, "containers": [], "ok": -1, "ok_ts": T - 3600}
    s = _server([borg], backup_not_required=False)
    s.created_at = NOW - timedelta(days=30)
    s.alert_state = {"backup_missing_since": (NOW - timedelta(days=3)).isoformat()}
    assert collector._server_conditions(s, NOW)["backup_missing"][0] == 0

    s = _server(_jobs()[2:], backup_not_required=False)
    s.created_at = NOW - timedelta(days=30)
    s.alert_state = {"backup_missing_since": (NOW - timedelta(days=3)).isoformat()}
    assert collector._server_conditions(s, NOW)["backup_missing"][0] == 1


async def test_report_extras_and_ignore_api(client: httpx.AsyncClient, auth_headers):
    r = await client.post("/api/servers", json={"name": "node"}, headers=auth_headers)
    token, sid = r.json()["token"], r.json()["server"]["id"]
    report = {
        "hostname": "node", "os": "Ubuntu 24.04", "agent_version": "2.8",
        "cpu_percent": 1.0, "mem_used": 1, "mem_total": 2,
        "load": [0.1, 0.1, 0.1], "disks": [{"mount": "/", "used": 1, "total": 2}],
        # снимок свежий по НАСТОЯЩИМ часам: API судит по текущему времени, а не по NOW
        "extras": {"custom-backups": {"v": 1, "ts": int(datetime.now(timezone.utc).timestamp()),
                                      "jobs": _jobs()}},
    }
    r = await client.post("/api/agent/report", json=report,
                          headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200, r.text

    srv = (await client.get(f"/api/servers/{sid}", headers=auth_headers)).json()
    names = {j["name"]: j for j in srv["custom_backups"]}
    assert set(names) == {"n8n-sqlite-backup", "neo4j-backup", "pg_backup_run.sh"}
    assert names["n8n-sqlite-backup"]["status"] == "failed"

    r = await client.post(f"/api/servers/{sid}/backup/custom-ignore", headers=auth_headers,
                          json={"id": "systemd:n8n-sqlite-backup.timer", "ignored": True})
    assert r.status_code == 200, r.text
    names = {j["name"]: j for j in r.json()["custom_backups"]}
    assert names["n8n-sqlite-backup"]["status"] == "ignored"
    r = await client.post(f"/api/servers/{sid}/backup/custom-ignore", headers=auth_headers,
                          json={"id": "systemd:n8n-sqlite-backup.timer", "ignored": False})
    names = {j["name"]: j for j in r.json()["custom_backups"]}
    assert names["n8n-sqlite-backup"]["status"] == "failed"


def test_job_without_container_name_is_tied_by_compose_project():
    """Скрипт собирает имя контейнера на ходу (docker exec "$DB", DB=${COMPOSE_PROJECT_NAME}-db-1),
    а postgres на ноде три. helper 0.61 сообщает, где задание живет (скрипт, WorkingDirectory, cd,
    compose -f), агент - каталог compose-проекта каждого контейнера. Привязка - только когда в
    проекте одна такая база и каталог не общий вроде /root."""
    from app.api.servers import _backup_coverage

    def pg(name, d=None):
        c = {"name": name, "image": "postgres:17", "state": "running"}
        if d:
            c["compose"] = {"project": name.split("-")[0], "service": "db", "dir": d}
        return c

    base = [pg("app-db-1", "/srv/app"), pg("crm-db-1", "/srv/crm/"), pg("lone-pg")]
    job = {"id": "systemd:app-backup.timer", "kind": "systemd", "name": "app-backup",
           "schedule": "*-*-* 03:17:00", "engines": ["PostgreSQL"], "files": False, "containers": [],
           "unit": "app-backup.service", "script": "/srv/app/ops/backup.sh", "workdirs": ["/srv/app"],
           "ok": 1, "ok_ts": T - 3600, "run_ts": T - 3600, "result": "success", "running": False,
           "next_ts": T + 20 * 3600, "prev_ts": T - 3600, "enabled": True}

    def kinds(jobs, containers=base):
        s = _server(jobs, report={"docker": {"present": True, "access": True, "containers": containers},
                                  "db_engines": ["PostgreSQL"]})
        return {a.instance: a.kind for a in _backup_coverage(s) if a.subject == "PostgreSQL"}

    assert kinds([job]) == {"app-db-1": "db_ok", "crm-db-1": "db", "lone-pg": "db"}
    # старый helper: ни workdirs, ни скрипта в проекте - как раньше, ничего не закрыто
    old = job | {"script": "/usr/local/bin/pg-backup.sh"}
    old.pop("workdirs")
    assert set(kinds([old]).values()) == {"db"}
    # cron "cd /srv/crm/ops && ./backup.sh": только рабочий каталог
    cron = {"id": "cron:1a2b3c4d5e6f", "kind": "cron", "name": "backup.sh", "schedule": "17 3 * * *",
            "engines": ["PostgreSQL"], "files": False, "containers": [], "script": "",
            "workdirs": ["/srv/crm/ops"], "ok": 1, "ok_ts": T - 3600}
    assert kinds([cron])["crm-db-1"] == "db_ok" and kinds([cron])["app-db-1"] == "db"
    # каталог-префикс по границе сегмента: /srv/app-old - не /srv/app
    assert set(kinds([job | {"script": "/srv/app-old/backup.sh", "workdirs": ["/srv/app-old"]}]).values()) == {"db"}
    # вторая postgres в том же проекте: какую из них бэкапит скрипт, не сказать
    two = base + [pg("app-replica-1", "/srv/app")]
    assert kinds([job], two)["app-db-1"] == "db" and kinds([job], two)["app-replica-1"] == "db"
    # проект прямо в /root: скрипт из /root/bin "внутри" него ничего не доказывает
    rooted = [pg("app-db-1", "/root"), pg("crm-db-1", "/srv/crm")]
    assert kinds([job | {"script": "/root/bin/backup.sh", "workdirs": ["/root"]}], rooted)["app-db-1"] == "db"
    # задание явно называет другой контейнер - по каталогу его не перепривязываем
    named = job | {"containers": ["lone-pg"]}
    assert kinds([named]) == {"app-db-1": "db", "crm-db-1": "db", "lone-pg": "db_ok"}
    # дамп другого движка из того же каталога базу postgres не закрывает
    assert set(kinds([job | {"engines": ["MySQL/MariaDB"]}]).values()) == {"db"}
    # «не отслеживать» - и привязка не закрывает
    s = _server([job], report={"docker": {"present": True, "access": True, "containers": base},
                               "db_engines": ["PostgreSQL"]})
    s.custom_backup_ignored = ["systemd:app-backup.timer"]
    assert {a.instance: a.kind for a in _backup_coverage(s) if a.subject == "PostgreSQL"}["app-db-1"] == "db"


def test_own_vault_snapshot_closes_vault():
    """свой таймер vault operator raft snapshot (helper 0.61 узнает в нем HashiCorp Vault)"""
    from app.api.servers import _backup_coverage

    vault = {"id": "systemd:vault-snapshot.timer", "kind": "systemd", "name": "vault-snapshot",
             "schedule": "*-*-* 02:00:00", "engines": ["HashiCorp Vault"], "files": False,
             "containers": ["vault"], "ok": 1, "ok_ts": T - 3600, "run_ts": T - 3600, "result": "success",
             "next_ts": T + 20 * 3600, "prev_ts": T - 3600, "enabled": True}
    s = _server([vault], report={"docker": {"present": True, "access": True, "containers": [
        {"name": "vault", "image": "hashicorp/vault:1.18", "state": "running"}]}, "db_engines": []})
    audit = {a.subject: a for a in _backup_coverage(s)}
    assert audit["HashiCorp Vault"].kind == "db_ok" and "vault-snapshot" in audit["HashiCorp Vault"].detail


def test_compose_binding_is_unambiguous():
    """Привязка по каталогу: каждый путь задания - к самому глубокому проекту среди баз движка,
    закрывает только когда все такие пути ведут в один проект. Задание, указывающее на
    compose-проект postgres, нативную postgres не закрывает. Ложное "закрыто" хуже находки."""
    from app.api.servers import _backup_coverage

    def pg(name, d):
        return {"name": name, "image": "postgres:17", "state": "running",
                "compose": {"project": name.split("-")[0], "service": "db", "dir": d}}

    def job(**kw):
        return {"id": "systemd:pg-backup.timer", "kind": "systemd", "name": "pg-backup",
                "schedule": "*-*-* 03:17:00", "engines": ["PostgreSQL"], "files": False, "containers": [],
                "unit": "pg-backup.service", "script": "", "workdirs": [], "ok": 1, "ok_ts": T - 3600,
                "run_ts": T - 3600, "result": "success", "running": False, "next_ts": T + 20 * 3600,
                "prev_ts": T - 3600, "enabled": True, **kw}

    def server(jobs, containers):
        return _server(jobs, report={"docker": {"present": True, "access": True, "containers": containers},
                                     "db_engines": ["PostgreSQL"]})

    def kinds(jobs, containers):
        return {a.instance: a.kind for a in _backup_coverage(server(jobs, containers)) if a.subject == "PostgreSQL"}

    # 1. вложенные проекты: /srv/app/crm внутри /srv/app - каждый путь к самому глубокому
    nested = [pg("app-db-1", "/srv/app"), pg("crm-db-1", "/srv/app/crm")]
    crm_job = job(script="/srv/app/crm/ops/backup.sh", workdirs=["/srv/app/crm"])
    assert kinds([crm_job], nested) == {"app-db-1": "db", "crm-db-1": "db_ok"}
    app_job = job(script="/srv/app/ops/backup.sh", workdirs=["/srv/app"])
    assert kinds([app_job], nested) == {"app-db-1": "db_ok", "crm-db-1": "db"}
    # 2. скрипт из app, а cd в crm: два проекта - не привязываем ни к одному
    both = job(script="/srv/app/ops/backup.sh", workdirs=["/srv/app/crm"])
    assert set(kinds([both], nested).values()) == {"db"}
    flat = [pg("app-db-1", "/srv/app"), pg("crm-db-1", "/srv/crm")]
    assert set(kinds([job(script="/srv/app/ops/backup.sh", workdirs=["/srv/app", "/srv/crm"])], flat).values()) == {"db"}
    # путь вне проектов привязку не ломает и не создает
    assert kinds([job(script="/usr/local/bin/pg-backup.sh", workdirs=["/srv/crm"])], flat) == {
        "app-db-1": "db", "crm-db-1": "db_ok"}
    assert set(kinds([job(script="/usr/local/bin/pg-backup.sh", workdirs=["/var/backups"])], flat).values()) == {"db"}
    # ссылка по имени контейнера (и метка kervax-backup-of) работает, как раньше
    named = job(script="/srv/app/ops/backup.sh", workdirs=["/srv/crm"], containers=["crm-db-1"])
    assert kinds([named], flat) == {"app-db-1": "db", "crm-db-1": "db_ok"}

    # 3. нативная postgres рядом с compose-проектами
    peers = ["app-db-1", "crm-db-1", ""]
    s = server([app_job], flat)
    assert custom_backups.db_cover(s, NOW, "PostgreSQL", "", 3, peers) is None
    assert custom_backups.db_cover(s, NOW, "PostgreSQL", "app-db-1", 3, peers) is not None
    assert custom_backups.db_cover(server([both], nested), NOW, "PostgreSQL", "", 3,
                                   ["app-db-1", "crm-db-1", ""]) is None
    # задание без путей в проекты закрывает нативную, как раньше
    host = server([job(script="/usr/local/bin/pg-backup.sh", workdirs=["/var/backups"])], flat)
    assert custom_backups.db_cover(host, NOW, "PostgreSQL", "", 3, peers) is not None
    assert custom_backups.db_cover(host, NOW, "PostgreSQL", "app-db-1", 3, peers) is None


def test_file_backup_of_a_vault_directory_does_not_close_vault():
    """restic backup /etc /opt/vault - файловый бэкап (helper 0.61 не делает из слова vault в
    аргументах дамп Vault): files остается, находка по Vault не закрывается"""
    from app.api.servers import _backup_coverage

    files_job = {"id": "cron:0a1b2c3d4e5f", "kind": "cron", "name": "backup.sh", "schedule": "17 3 * * *",
                 "engines": [], "files": True, "containers": [], "script": "", "workdirs": [],
                 "ok": 1, "ok_ts": T - 3600}
    s = _server([files_job], report={"docker": {"present": True, "access": True, "containers": [
        {"name": "vault", "image": "hashicorp/vault:1.18", "state": "running"}]}, "db_engines": []})
    audit = {a.subject: a for a in _backup_coverage(s)}
    assert audit["HashiCorp Vault"].kind != "db_ok", audit["HashiCorp Vault"]


def test_project_in_a_shared_directory_does_not_hide_the_native_database():
    """compose-проект postgres прямо в /root и нативная postgres: /root/pg-backup.sh закрывает
    нативную, как до привязки по каталогам; сам контейнер из /root по каталогу не закрывается"""
    job = {"id": "cron:5e6f7a8b9c0d", "kind": "cron", "name": "pg-backup.sh", "schedule": "17 3 * * *",
           "engines": ["PostgreSQL"], "files": False, "containers": [], "script": "/root/pg-backup.sh",
           "workdirs": ["/root"], "ok": 1, "ok_ts": T - 3600}
    s = _server([job], report={"docker": {"present": True, "access": True, "containers": [
        {"name": "root-db-1", "image": "postgres:17", "state": "running",
         "compose": {"project": "root", "service": "db", "dir": "/root"}}]}, "db_engines": ["PostgreSQL"]})
    peers = ["root-db-1", ""]
    assert custom_backups.db_cover(s, NOW, "PostgreSQL", "", 2, peers) is not None
    assert custom_backups.db_cover(s, NOW, "PostgreSQL", "root-db-1", 2, peers) is None
    # тот же скрипт, но проект в своем каталоге /srv/app, а скрипт в нем - нативную не закрывает
    s2 = _server([job | {"script": "/srv/app/pg-backup.sh", "workdirs": ["/srv/app"]}], report={
        "docker": {"present": True, "access": True, "containers": [
            {"name": "app-db-1", "image": "postgres:17", "state": "running",
             "compose": {"project": "app", "service": "db", "dir": "/srv/app"}}]}, "db_engines": ["PostgreSQL"]})
    assert custom_backups.db_cover(s2, NOW, "PostgreSQL", "", 2, ["app-db-1", ""]) is None
