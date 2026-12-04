"""CronJob кластера при открытом алерте: еще один упавший - новость (сначала он, о прежних одной
строкой), его же падение дальше - не повтор, заглушенные все - закрытие без отбоя, а открытый до
обновления панели алерт (без перечня) не шлет "новое" обо всем, что уже объявлено."""
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from app import collector
from app.alerts import full_text
from app.models import AlertEvent, Server

from tests.test_alert_repeat import _env, _short

A, B, C = "shop-stage/nightly-report", "shop-stage/cache-warmup", "shop-stage/orders-export"


def _cj(key: str, ts: float) -> dict:
    ns, name = key.split("/")
    last = {"job": f"{name}-29879100", "st": "failed", "reason": "BackoffLimitExceeded", "pr": "Error", "x": 1}
    return {"ns": ns, "name": name, "image": "registry.example/app:1", "schedule": "0 3 * * *",
            "last_schedule": ts - 3600, "last_success": ts - 30 * 3600, "last": last}


async def _tick(factory, cfg, t, failing, mutes=None, state=None):
    async with factory() as s:
        srv = (await s.execute(select(Server))).scalars().one()
        srv.last_seen = t
        srv.last_report = {"uptime_seconds": 100000, "clock_unix": t.timestamp(),
                           "kube": {"access": True, "pods": [],
                                    "cronjobs": [_cj(k, t.timestamp()) for k in failing]}}
        if mutes is not None:
            srv.alert_mutes = mutes
        if state:
            srv.alert_state = {**(srv.alert_state or {}), **state}
        await s.commit()
    await collector.evaluate_servers(factory, cfg, t)


async def _state(factory) -> dict:
    async with factory() as s:
        return dict((await s.execute(select(Server))).scalars().one().alert_state or {})


def _cron(sent: list[str]) -> list[str]:
    return [m for m in sent if "CronJob" in full_text(m)]


async def test_new_failed_cronjob_leads_and_does_not_repeat(tmp_path, monkeypatch):
    engine, factory, cfg, sent = await _env(tmp_path, monkeypatch)
    t0 = datetime.now(timezone.utc) + timedelta(days=1)
    await _tick(factory, cfg, t0, [A])
    assert len(_cron(sent)) == 1 and A in full_text(_cron(sent)[0])
    # пока алерт открыт, упал еще один: одно сообщение, первым новый, о старом - строкой
    await _tick(factory, cfg, t0 + timedelta(minutes=1), [A, B])
    msgs = _cron(sent)
    assert len(msgs) == 2
    assert _short(msgs[1]) == ["<b>Упал CronJob</b>", f"{B} - BackoffLimitExceeded, код 1"]
    full = full_text(msgs[1])
    assert B in full and A not in full and "и еще 1, о них уже сообщали" in full
    # падает дальше - не повтор
    for i in (2, 3):
        await _tick(factory, cfg, t0 + timedelta(minutes=i), [A, B])
    assert len(_cron(sent)) == 2
    st = await _state(factory)
    assert st["kube_cron_sig"] == st["kube_cron_told"] == sorted([A, B])
    # кнопка под сообщением о новом глушит новый CronJob, а не весь перечень
    lvl, ctx = collector._server_conditions((await _srv(factory)), t0 + timedelta(minutes=3))["kube_cron"]
    assert collector.tg_mute_keys("kube_cron", collector._news_first(ctx, {B})) == [f"kube_cron:{B}"]
    assert collector.tg_mute_keys("kube_cron", ctx) == [f"kube_cron:{B}", f"kube_cron:{A}"]
    await engine.dispose()


async def _srv(factory) -> Server:
    async with factory() as s:
        return (await s.execute(select(Server))).scalars().one()


async def test_all_announced_cronjobs_muted_close_quietly(tmp_path, monkeypatch):
    engine, factory, cfg, sent = await _env(tmp_path, monkeypatch)
    t0 = datetime.now(timezone.utc) + timedelta(days=1)
    await _tick(factory, cfg, t0, [A, B])
    assert len(_cron(sent)) == 1
    # оба заглушили поштучно: беда не ушла, отбой "снова отрабатывают" был бы неправдой
    mutes = [f"kube_cron:{A}", f"kube_cron:{B}"]
    for minute in (1, 10, 20):
        await _tick(factory, cfg, t0 + timedelta(minutes=minute), [A, B], mutes=mutes)
    assert len(_cron(sent)) == 1
    st = await _state(factory)
    assert not st.get("kube_cron") and not st.get("kube_cron_sig") and not st.get("kube_cron_told")
    async with factory() as s:
        events = [e.text for e in (await s.execute(select(AlertEvent))).scalars() if e.kind == "kube_cron"]
    assert [e for e in events if "закрыто без отбоя" in e] == [
        "web-a: Kubernetes: CronJob не отрабатывает - закрыто без отбоя, все, о чем был алерт, заглушено"]
    await engine.dispose()


async def test_alert_opened_before_update_does_not_retell(tmp_path, monkeypatch):
    """Алерт открыт до обновления: перечня (sig/told) в состоянии нет. Первый тик после выкатки
    молчит, а следующий упавший CronJob - уже новость."""
    engine, factory, cfg, sent = await _env(tmp_path, monkeypatch)
    t0 = datetime.now(timezone.utc) + timedelta(days=1)
    await _tick(factory, cfg, t0, [A, B], state={"kube_cron": 1})
    await _tick(factory, cfg, t0 + timedelta(minutes=1), [A, B])
    assert _cron(sent) == []
    await _tick(factory, cfg, t0 + timedelta(minutes=2), [A, B, C])
    msgs = _cron(sent)
    assert len(msgs) == 1 and _short(msgs[0]) == ["<b>Упал CronJob</b>", f"{C} - BackoffLimitExceeded, код 1"]
    assert "и еще 2, о них уже сообщали" in full_text(msgs[0])
    st = await _state(factory)
    assert st["kube_cron_sig"] == st["kube_cron_told"] == sorted([A, B, C])
    await engine.dispose()
