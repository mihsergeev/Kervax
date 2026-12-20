"""Интервал cron-расписания один на свои бэкапы и CronJob кластера (custom_backups.cron_interval,
kube_cron.interval). Раньше у kube_cron была своя копия: "*/15,45 * * * *" (допустимо в Kubernetes)
роняла int(), и collector пропускал все алерты сервера, а квартальный CronJob через два месяца
считался "не запускается"."""
from datetime import datetime, timedelta, timezone

from app import collector, custom_backups, kube_cron
from app.config import Settings
from tests.test_services_mute import _db, _srv

D = 86400
NOW = datetime(2026, 12, 20, 12, tzinfo=timezone.utc)


def test_interval_lists_ranges_macros_and_months():
    cases = {
        "*/15,45 * * * *": 900,
        "0,30 * * * *": 1800,
        "0 9-17/2 * * *": 16 * 3600,  # 17:00 -> 9:00 следующего дня
        "0 2,5 * * *": 21 * 3600,
        "@hourly": 3600,
        "@daily": D,
        "@weekly": 7 * D,
        "@monthly": 31 * D,
        "0 0 1,15 * *": 17 * D,
        "0 0 1 */3 *": 92 * D,
        "0 0 1 jan,jul *": 184 * D,
        "0 0 1 1 *": 366 * D,
        "@yearly": 366 * D,
        "@annually": 366 * D,
        "0 0 1 * 1": 7 * D,  # 1-е число ИЛИ понедельник, как в cron
        "@every 90m": 5400,
        "CRON_TZ=Europe/Moscow 0 3 * * *": D,
    }
    for sched, want in cases.items():
        assert custom_backups.cron_interval(sched) == want, sched
        assert kube_cron.interval(sched) == want, sched


def test_interval_never_raises_on_garbage():
    for sched in ("", "x", "* * * *", "0 ² * * *", "0 0 L * *", "*/0 * * * *", "61 * * * *", "@every x",
                  "a" * 1000, None, ["0", "3"], 15):
        assert custom_backups.cron_interval(sched) == D, sched
    assert custom_backups.cron_interval("0 0 31 2 *") == 366 * D  # 31 февраля не бывает


def _cj(schedule, ran_ago):
    ts = int((NOW - ran_ago).timestamp())
    return {"ns": "default", "name": "report", "schedule": schedule, "last_schedule": ts, "last_success": ts,
            "active": 0, "suspend": False, "last": {"st": "succeeded"}}


def test_rare_cronjobs_are_not_stale_early():
    for sched, ago in (("0 0 1 */3 *", timedelta(days=60)), ("0 0 1 1 *", timedelta(days=100)),
                       ("@monthly", timedelta(days=40)), ("*/15,45 * * * *", timedelta(minutes=10))):
        cj = _cj(sched, ago)
        assert kube_cron.issue({"kube": {"access": True, "cronjobs": [cj]}}, cj, NOW, {}, False) is None, sched
    # а ежедневный, молчащий три дня, - по-прежнему "не запускается"
    cj = _cj("0 3 * * *", timedelta(days=3))
    assert kube_cron.issue({"kube": {"access": True, "cronjobs": [cj]}}, cj, NOW, {}, False)["kind"] == "nostart"


async def _disk_alerts(tmp_path, monkeypatch):
    engine, factory = await _db(tmp_path)
    now = datetime.now(timezone.utc)
    ts = int(now.timestamp())
    kube = {"access": True, "present": True, "cronjobs_complete": True, "cronjobs": [{
        "ns": "default", "name": "sync", "schedule": "*/15,45 * * * *", "last_schedule": ts - 600,
        "last_success": ts - 600, "active": 0, "suspend": False, "last": {"st": "succeeded"}}]}
    rep = {"disks": [{"mount": "/", "used": 97, "total": 100}], "clock_unix": ts, "uptime_seconds": 100000,
           "kube": kube}
    async with factory() as s:
        s.add(_srv("srv-a", now, last_report=rep))
        await s.commit()
    sent = []

    async def fake_send(cfg, text, parse_mode=None):
        sent.append(str(text))
        return []

    monkeypatch.setattr("app.alerts.send_alert", fake_send)
    await collector.evaluate_servers(factory, Settings(alert_webhook="http://hook"), now)
    await engine.dispose()
    return [m for m in sent if "Диск /" in m]


async def test_server_with_list_schedule_still_alerts(tmp_path, monkeypatch):
    assert await _disk_alerts(tmp_path, monkeypatch)


async def test_one_broken_cronjob_does_not_silence_the_server(tmp_path, monkeypatch):
    """Сбой разбора одного CronJob стоит только его признака, а не всех алертов сервера."""
    def boom(*a, **k):
        raise RuntimeError("новое поле агента")

    monkeypatch.setattr(kube_cron, "issue", boom)
    assert await _disk_alerts(tmp_path, monkeypatch)
