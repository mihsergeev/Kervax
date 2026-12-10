"""CronJob кластера при открытом алерте: еще один упавший - новость (сначала он, о прежних одной
строкой), но в течение часа после сообщения - та же история, молча в состав (общий сбой роняет
CronJob каждый в свою минуту). Его же падение дальше - не повтор, заглушенные все - закрытие без
отбоя, а открытый до обновления панели алерт (без перечня) не шлет "новое" обо всем объявленном."""
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app import collector
from app.alerts import full_text
from app.models import AlertEvent, Server

from tests.test_alert_repeat import _env, _short

A, B, C = "shop-stage/nightly-report", "shop-stage/cache-warmup", "shop-stage/orders-export"
T0 = datetime(2026, 12, 10, 9, 0, tzinfo=timezone.utc)
pytestmark = pytest.mark.calm  # настоящие выдержка отбоя и тихий повтор (collector._SETTLE_S, _AGAIN_S)



@pytest.fixture(autouse=True)
def _panel_up_before_t0(monkeypatch):
    # панель поднялась задолго до T0: иначе в день T0 льгота после старта (conftest сдвигает его на час
    # от реального времени) могла попасть внутрь тиков теста
    monkeypatch.setattr(collector, "_PANEL_STARTED", T0 - timedelta(hours=1))

def _cj(key: str, ts: float) -> dict:
    ns, name = key.split("/")
    last = {"job": f"{name}-29879100", "st": "failed", "reason": "BackoffLimitExceeded", "pr": "Error", "x": 1}
    return {"ns": ns, "name": name, "image": "registry.example/app:1", "schedule": "0 3 * * *",
            "last_schedule": ts - 3600, "last_success": ts - 30 * 3600, "last": last}


async def _tick(factory, cfg, minute, failing, mutes=None, state=None):
    t = T0 + timedelta(minutes=minute)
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


async def _srv(factory) -> Server:
    async with factory() as s:
        return (await s.execute(select(Server))).scalars().one()


async def _state(factory) -> dict:
    return dict((await _srv(factory)).alert_state or {})


def _cron(sent: list[str]) -> list[str]:
    """Срабатывания kube_cron (без отбоев)"""
    return [m for m in sent if "CronJob" in full_text(m) and not m.startswith("✅")]


def _one(key: str) -> list[str]:
    return ["<b>Упал CronJob</b>", f"{key} - BackoffLimitExceeded, код 1"]


async def test_new_failed_cronjob_after_the_window_leads(tmp_path, monkeypatch):
    """Алерт открыт давно, упал еще один CronJob: одно сообщение, первым новый, о старом - строкой"""
    engine, factory, cfg, sent = await _env(tmp_path, monkeypatch)
    await _tick(factory, cfg, 0, [A])
    assert len(_cron(sent)) == 1 and A in full_text(_cron(sent)[0])
    await _tick(factory, cfg, 120, [A, B])
    msgs = _cron(sent)
    assert len(msgs) == 2 and _short(msgs[1]) == _one(B)
    full = full_text(msgs[1])
    assert B in full and A not in full and "и еще 1, о них уже сообщали" in full
    # падает дальше - не повтор
    for minute in (121, 122, 300):
        await _tick(factory, cfg, minute, [A, B])
    assert len(_cron(sent)) == 2
    st = await _state(factory)
    assert st["kube_cron_sig"] == st["kube_cron_told"] == sorted([A, B])
    # кнопка под сообщением о новом глушит новый CronJob, а не весь перечень
    _lvl, ctx = collector._server_conditions(await _srv(factory), T0 + timedelta(minutes=300))["kube_cron"]
    assert collector.tg_mute_keys("kube_cron", collector._news_first(ctx, {B})) == [f"kube_cron:{B}"]
    assert collector.tg_mute_keys("kube_cron", ctx) == [f"kube_cron:{B}", f"kube_cron:{A}"]
    await engine.dispose()


async def test_cronjob_failing_soon_after_the_message_joins_quietly(tmp_path, monkeypatch):
    """Общий сбой: CronJob падают каждый в свою минуту. В течение часа после сообщения новый -
    молча в состав, после часа - снова новость (и о вошедшем молча в ней уже "сообщали")"""
    engine, factory, cfg, sent = await _env(tmp_path, monkeypatch)
    await _tick(factory, cfg, 0, [A])
    await _tick(factory, cfg, 10, [A, B])
    assert len(_cron(sent)) == 1
    st = await _state(factory)
    assert st["kube_cron_sig"] == st["kube_cron_told"] == sorted([A, B])
    await _tick(factory, cfg, 130, [A, B, C])
    msgs = _cron(sent)
    assert len(msgs) == 2 and _short(msgs[1]) == _one(C)
    assert "и еще 2, о них уже сообщали" in full_text(msgs[1])
    await engine.dispose()


async def test_flapping_cronjobs_do_not_retell(tmp_path, monkeypatch):
    """A падает, потом отрабатывает, а падает B, потом снова A: та же беда, одно сообщение"""
    engine, factory, cfg, sent = await _env(tmp_path, monkeypatch)
    for minute, failing in ((0, [A]), (5, [B]), (10, [A]), (15, [A, B]), (20, [B]), (25, [A])):
        await _tick(factory, cfg, minute, failing)
    assert len(_cron(sent)) == 1
    assert (await _state(factory))["kube_cron_told"] == sorted([A, B])
    await engine.dispose()


@pytest.mark.parametrize("again", [A, B])
async def test_repeat_after_recovery(tmp_path, monkeypatch, again):
    """После отбоя: тот же CronJob в течение 6 ч - тихая волна, другой - новость"""
    engine, factory, cfg, sent = await _env(tmp_path, monkeypatch)
    await _tick(factory, cfg, 0, [A])
    for minute in range(5, 26):  # выдержка отбоя 15 мин, тиками без пропусков
        await _tick(factory, cfg, minute, [])
    assert [m for m in sent if m.startswith("✅")] and not (await _state(factory)).get("kube_cron")
    for minute in (90, 95, 150):
        await _tick(factory, cfg, minute, [again])
    msgs = _cron(sent)
    if again == A:
        assert len(msgs) == 1
        assert (await _state(factory)).get("kube_cron_hush")
    else:
        assert len(msgs) == 2 and _short(msgs[1]) == _one(B)
    await engine.dispose()


async def test_all_announced_cronjobs_muted_close_quietly(tmp_path, monkeypatch):
    engine, factory, cfg, sent = await _env(tmp_path, monkeypatch)
    await _tick(factory, cfg, 0, [A, B])
    assert len(_cron(sent)) == 1
    # оба заглушили поштучно: беда не ушла, отбой "снова отрабатывают" был бы неправдой
    mutes = [f"kube_cron:{A}", f"kube_cron:{B}"]
    for minute in range(1, 21):
        await _tick(factory, cfg, minute, [A, B], mutes=mutes)
    assert len(sent) == 1
    st = await _state(factory)
    assert not st.get("kube_cron") and not st.get("kube_cron_sig") and not st.get("kube_cron_told")
    async with factory() as s:
        events = [e.text for e in (await s.execute(select(AlertEvent))).scalars() if e.kind == "kube_cron"]
    assert [e for e in events if "закрыто без отбоя" in e] == [
        "web-a: Kubernetes: CronJob не отрабатывает - закрыто без отбоя, все, о чем был алерт, заглушено"]
    await engine.dispose()


async def test_alert_opened_before_update_does_not_retell(tmp_path, monkeypatch):
    """Алерт открыт до обновления: перечня (sig/told) в состоянии нет. Первый тик после выкатки
    молчит, а следующий упавший CronJob - уже новость (сообщения о нем после обновления не было)."""
    engine, factory, cfg, sent = await _env(tmp_path, monkeypatch)
    await _tick(factory, cfg, 0, [A, B], state={"kube_cron": 1})
    await _tick(factory, cfg, 1, [A, B])
    assert _cron(sent) == []
    await _tick(factory, cfg, 2, [A, B, C])
    msgs = _cron(sent)
    assert len(msgs) == 1 and _short(msgs[0]) == _one(C)
    assert "и еще 2, о них уже сообщали" in full_text(msgs[0])
    st = await _state(factory)
    assert st["kube_cron_sig"] == st["kube_cron_told"] == sorted([A, B, C])
    await engine.dispose()
