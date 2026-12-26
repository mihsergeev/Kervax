"""Что именно было в алерте (app/alert_what.py): конкретный объект и коротко почему."""
from app.alert_what import items, key, merge_notes


def test_unit_with_log_line():
    t = "⚠️⚙️ web-a — упал app-sync.service: код 1, 11 мин назад\n↳ app-sync.service: ModuleNotFoundError: No module named 'requests'"
    assert items("units", t) == [("упал app-sync.service", "код 1: ModuleNotFoundError: No module named 'requests'")]


def test_several_units():
    t = "⚠️⚙️ web-a — упали юниты: a.service (код 1), b.service (не уложился во время) и еще 2"
    assert items("units", t) == [("упал a.service", "код 1"), ("упал b.service", "не уложился во время")]


def test_pod_restarts_drop_replicaset_hash():
    t = ("🔄☸️ k8s-a — под shop/worker-7fb484cbcb-wvkcj перезапускался 5 раз за сутки, последний 0 мин назад; "
         "под shop/worker-7fb484cbcb-xmszd перезапускался 6 раз за сутки; под shop/cron-sync-795d8cc8c-fttx8 "
         "перезапускался 5 раз за сутки")
    assert [w for w, _ in items("kube_restarts", t)] == ["перезапускается под shop/worker", "перезапускается под shop/cron-sync"]


def test_pod_restart_bursts_and_causes():
    t = ("🔄☸️ k8s-a — поды перезапускаются пачками: 3 раза за сутки по 3 разом, последний 0 мин назад (app-a, app-b) - "
         "подвисает нода k8s-a: пробы и запросы к kube-api не дождались ответа, смотрите, что грузит ноду\n"
         "под default/app-c-649ccd4dfd-zz4k8 перезапускался 3 раза за сутки, последний 2 мин назад: OOMKilled при лимите 128Mi\n"
         "поды default/app-d (2 шт.) перезапускались 10 раз за сутки, последний 5 мин назад: exit 1: fatal")
    assert items("kube_restarts", t) == [("поды перезапускаются пачками", "3 раз за сутки"),
                                         ("перезапускается под default/app-c", "3 раз за сутки: OOMKilled при лимите 128Mi"),
                                         ("перезапускаются поды default/app-d", "10 раз за сутки: exit 1: fatal")]


def test_objects_with_reasons_become_rows():
    t = ("💾 backup-a — репозитории требуют внимания: 2 шт.: web-a (нет новых бэкапов 6 дн), "
         "web-b (бэкап опоздал: обычно раз в сутки, последний 30 ч назад)")
    assert items("backup_repo", t) == [
        ("репозитории требуют внимания: web-a", "нет новых бэкапов 6 дн"),
        ("репозитории требуют внимания: web-b", "бэкап опоздал: обычно раз в сутки"),
    ]
    t = ("💾 k8s-a — дамп-CronJob не отрабатывает (приостановлен / прогон упал / давно нет успешного дампа): "
         "db/pg-backup (последний прогон не удался)")
    assert items("backup_cron", t) == [("дамп-CronJob не отрабатывает: db/pg-backup", "последний прогон не удался")]


def test_explanation_tail_dropped():
    t = ("🔑🐳 web-a — у контейнеров ключи от хоста: agent-1-1 (privileged), agent-2-1 (privileged) - "
         "взлом приложения в них даст root на сервере")
    assert items("docker_risk", t) == [
        ("у контейнеров ключи от хоста: agent-1-1", "privileged"),
        ("у контейнеров ключи от хоста: agent-2-1", "privileged"),
    ]


def test_threshold_and_peak():
    t = "⚠️ web-a — CPU 96% ≥ 90% - больше всего CPU у ffmpeg 1235%, prometheus 121%, nginx 96%"
    assert items("cpu", t) == [("CPU выше порога", "96%: ffmpeg, prometheus, nginx")]
    # "ходит вокруг порога" - та же строка, что и сам порог
    flap = items("cpu", "⚠️ web-a — CPU ходит вокруг порога: 3 срабатывания за 6 ч - дальше молчу")
    assert key(flap[0][0]) == key(items("cpu", t)[0][0])
    assert merge_notes(["96%: ffmpeg, nginx", "100%: php, ffmpeg", "", "94%: ffmpeg"]) == "до 100%: ffmpeg, nginx, php"
    assert merge_notes(["код 1", "не уложился во время"]) == "не уложился во время"


def test_pressure_and_ports():
    t = "🫁 web-a — диск не успевает: все процессы разом ждут диск 57% времени - sda занят на 89%, задержка 19 мс"
    assert items("pressure", t) == [("диск sda не успевает", "ждут диск 57% времени")]
    t = "🫁 web-a — зависли в ожидании диска или сети 9 процессов (D-state): postgres (7), gzip (1), systemd (1)"
    assert items("pressure", t) == [("процессы зависли в D-state", "postgres, gzip, systemd")]
    # агент 2.40: зависшие поименно
    t = ("🫁 db-a — завис postgres (PID 4242) в ожидании диска или сети 18 мин, wchan folio_wait_bit_common\n"
         "↳ процесс дольше 2 мин в D и ни разу не проснулся")
    assert items("pressure", t) == [("завис postgres", "18 мин, wchan folio_wait_bit_common")]
    t = ("🫁 db-a — диск не успевает: все процессы разом ждут диск 61% времени; зависли в ожидании диска или "
         "сети 4 процесса: postgres (PID 1) 1 ч 1 мин, jbd2/sda1-8 (PID 2, wchan jbd2_journal_commit_transaction) "
         "6 мин, nfsd (PID 3) 3 мин и еще 1 - sda занят на 99%, задержка 180 мс")
    assert items("pressure", t) == [("диск не успевает", "ждут диск 61% времени"), ("завис postgres", "1 ч 1 мин"),
                                    ("завис jbd2/sda1-8", "6 мин, wchan jbd2_journal_commit_transaction"),
                                    ("завис nfsd", "3 мин")]
    t = "🫁 db-a — ядро видит зависшие задачи: hung_task сработал 2 раза за 10 мин"
    assert items("pressure", t) == [("ядро видит зависшие задачи", "hung_task сработал 2 раза за 10 мин")]
    t = "🔓 web-a — открыто в интернет: etcd 2380 (процесс пользователя etcd) на 203.0.113.5; kubelet 10250 на 203.0.113.5"
    assert items("exposed", t) == [("открыт в интернет etcd 2380", "процесс пользователя etcd"),
                                   ("открыт в интернет kubelet 10250", "")]


def test_colon_inside_parens_and_monitor_tail():
    t = "🔏 web-a — сертификат example.com, www.example.com истек 231 дн назад (на хосте: /etc/ssl/x.pem), сайты на нем уже отдают ошибку"
    assert items("web_cert", t) == [("сертификат example.com, www.example.com", "истек")]
    t = "🔴 shop.example.com — сервер не ответил на попытку соединения (ConnectTimeout) · монитор\n↳ и api.example.com"
    assert items("down", t) == [("сервер не ответил на попытку соединения", "ConnectTimeout")]


def test_key_ignores_numbers_but_not_names():
    assert key("диск выше 85%") == key("диск выше 90%")
    assert key("у контейнеров ключи от хоста: agent-1-1") != key("у контейнеров ключи от хоста: agent-2-1")


def test_long_line_is_not_cut_inside_brackets():
    t = "🔴👷 app-a — воркер mail (Supervisor, контейнер app-a-worker-1) не запускается, supervisor перестал его поднимать"
    assert items("workers", t) == [("воркер mail (Supervisor, контейнер app-a-worker-1) не запускается",
                                    "supervisor перестал его поднимать")]
    # запятая только в скобках: резать нечего
    t = "🔴👷 app-a — воркер mail (Supervisor, контейнер app-1) завершился с кодом 1 и не перезапускается"
    assert items("workers", t) == [("воркер mail (Supervisor, контейнер app-1) завершился с кодом 1 и не перезапускается", "")]
