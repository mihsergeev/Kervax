"""Notification lifecycle: brief incidents stay silent, sustained ones remain actionable."""
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app import collector, forecast_notice
from app.config import Settings
from app.db import Base, create_engine_and_factory
from app.models import AlertEvent, Server

START = datetime(2026, 11, 14, 6, tzinfo=timezone.utc)
pytestmark = pytest.mark.calm


async def _panel(tmp_path, monkeypatch):
    engine, factory = create_engine_and_factory(f"sqlite+aiosqlite:///{(tmp_path / 'panel.db').as_posix()}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with factory() as session:
        session.add(Server(name="node-a", token_hash="x", enabled=True, backup_not_required=True,
                           last_seen=START, cpu_alert_percent=0, mem_alert_percent=0,
                           offline_after_seconds=120, alert_sustain_seconds=0))
        await session.commit()
    sent = []

    async def send(cfg, message, parse_mode=None):
        sent.append(message)
        return []

    monkeypatch.setattr("app.alerts.send_alert", send)
    monkeypatch.setattr(collector, "_daytime", lambda *args: True)
    return engine, factory, sent


async def _tick(factory, minute, *, flux=None, forecast=False, eta=72, mount="/data", pct=None, taken=None):
    now = START + timedelta(minutes=minute)
    pct = 78 + minute / 300 if pct is None else pct
    report = {"clock_unix": now.timestamp(), "uptime_seconds": 100000 + minute * 60,
              "disks": [{"mount": mount, "used": round(pct * 100), "total": 10000}]}
    if flux is not None:
        report["flux"] = flux
    if taken is not None:  # helper kubeexpiry-setup 0.7: the minute it last read Flux
        report["extras"] = {"kube-flux": {"v": 1, "ts": int((START + timedelta(minutes=taken)).timestamp())}}
    async with factory() as session:
        srv = await session.scalar(select(Server))
        srv.last_seen, srv.last_report = now, report
        if forecast:
            # Production recomputes the forecast every half-hour; fresh reports
            # in between cannot lend the same snapshot more confirmation time.
            stamp = START + timedelta(minutes=minute // 30 * 30)
            sample_pct = 78 + (minute // 30 * 30) / 300 if pct is None else pct
            srv.disk_forecast = {"ts": stamp.timestamp(), "items": [] if eta is None else [
                {"mount": mount, "kind": "space", "pct": sample_pct, "rate": 4.8, "eta_h": eta}]}
        await session.commit()
    await collector.evaluate_servers(factory, Settings(alert_webhook="https://hook.example"), now)


def _flux(where="flux-system/source", ready=False):
    return [{"kind": "GitRepository", "where": where, "ready": ready,
             "reason": "Succeeded" if ready else "GitOperationFailed", "message": "i/o timeout"}]


async def test_eighteen_minute_flux_failure_has_no_alert_or_recovery(tmp_path, monkeypatch):
    engine, factory, sent = await _panel(tmp_path, monkeypatch)
    for minute in range(18):
        await _tick(factory, minute, flux=_flux())
    for minute in range(18, 40):
        await _tick(factory, minute, flux=_flux(ready=True))
    assert sent == []
    await engine.dispose()


async def test_flux_hour_new_object_and_recovery_are_not_duplicates(tmp_path, monkeypatch):
    engine, factory, sent = await _panel(tmp_path, monkeypatch)
    for minute in range(61):
        await _tick(factory, minute, flux=_flux())
    assert len(sent) == 1 and "Flux не выкатывает" in sent[0]
    assert "токен" not in sent[0]  # a generic Git error does not establish an authentication failure
    for minute in range(61, 80):
        await _tick(factory, minute, flux=_flux("flux-system/other"))
    assert len(sent) == 1
    for minute in range(80, 122):
        await _tick(factory, minute, flux=_flux("flux-system/other"))
    assert len(sent) == 2 and "flux-system/other" in sent[-1]
    for minute in range(122, 145):
        await _tick(factory, minute, flux=_flux("flux-system/other", ready=True))
    assert len(sent) == 3 and sent[-1].startswith("✅")
    await engine.dispose()


async def test_dependency_not_ready_in_two_hourly_snapshots_is_silent(tmp_path, monkeypatch):
    # the quick pass does not work: Ready comes from the hourly pass, and an instant of
    # DependencyNotReady at two of them used to read as an hour of downtime
    engine, factory, sent = await _panel(tmp_path, monkeypatch)
    waiting = [dict(_flux()[0], kind="Kustomization", reason="DependencyNotReady")]
    for minute in range(180):
        await _tick(factory, minute, flux=waiting if minute < 120 else _flux(ready=True), taken=minute // 60 * 60)
    assert sent == []
    await engine.dispose()


async def test_lasting_flux_failure_arrives_from_hourly_snapshots(tmp_path, monkeypatch):
    engine, factory, sent = await _panel(tmp_path, monkeypatch)
    for minute in range(120):
        await _tick(factory, minute, flux=_flux(), taken=minute // 60 * 60)
    assert sent == []
    for minute in range(120, 200):
        await _tick(factory, minute, flux=_flux(), taken=minute // 60 * 60)
    assert len(sent) == 1 and "Flux не выкатывает" in sent[0]
    await engine.dispose()


async def test_helper_update_does_not_repeat_or_close_an_open_flux_alert(tmp_path, monkeypatch):
    engine, factory, sent = await _panel(tmp_path, monkeypatch)
    for minute in range(61):
        await _tick(factory, minute, flux=_flux())
    assert len(sent) == 1
    for minute in range(61, 160):
        await _tick(factory, minute, flux=_flux(), taken=minute // 5 * 5)
    # the API server is away for five hours: the kept state is neither a recovery nor news
    for minute in range(160, 460):
        await _tick(factory, minute, flux=_flux(), taken=155)
    assert len(sent) == 1
    for minute in range(460, 480):
        await _tick(factory, minute, flux=_flux(ready=True), taken=minute // 5 * 5)
    assert len(sent) == 2 and sent[-1].startswith("✅")
    await engine.dispose()


async def test_short_forecast_has_no_alert_or_recovery(tmp_path, monkeypatch):
    engine, factory, sent = await _panel(tmp_path, monkeypatch)
    for minute in range(49):
        await _tick(factory, minute, forecast=True)
    for minute in range(49, 91):
        await _tick(factory, minute, forecast=True, eta=None)
    assert sent == []
    await engine.dispose()


async def test_sustained_growth_sends_one_forecast_then_one_observed_recovery(tmp_path, monkeypatch):
    engine, factory, sent = await _panel(tmp_path, monkeypatch)
    for minute in range(361):
        await _tick(factory, minute, forecast=True)
    assert len(sent) == 1 and "Диск /data заполнится" in sent[0]
    async with factory() as session:
        srv = await session.scalar(select(Server))
        assert srv.alert_state[forecast_notice.STATE]["members"]["space:/data"]["active"] == 1
    for minute in range(361, 380):
        await _tick(factory, minute, forecast=True)
    assert len(sent) == 1
    for minute in range(380, 421):
        await _tick(factory, minute, forecast=True, eta=None)
    assert len(sent) == 2 and sent[-1].startswith("✅")
    await engine.dispose()


async def test_imminent_forecast_and_critical_fullness_do_not_wait_six_hours(tmp_path, monkeypatch):
    engine, factory, sent = await _panel(tmp_path, monkeypatch)
    await _tick(factory, 0, forecast=True, eta=5)
    assert len(sent) == 1 and "Диск /data заполнится через 5 ч" in sent[0]
    await _tick(factory, 1, forecast=False, pct=97)
    assert len(sent) == 2 and "заполнен на 97%" in sent[-1]
    await engine.dispose()


async def test_legacy_incidents_do_not_repeat_after_upgrade_but_new_members_alert(tmp_path, monkeypatch):
    for key in ("flux_down", "disk_forecast"):
        folder = tmp_path / key
        folder.mkdir()
        engine, factory, sent = await _panel(folder, monkeypatch)
        async with factory() as session:
            srv = await session.scalar(select(Server))
            srv.alert_state = {key: 1 if key == "flux_down" else 2}
            await session.commit()
        if key == "flux_down":
            for minute in range(61):
                await _tick(factory, minute, flux=_flux())
            assert sent == []
            for minute in range(61, 122):
                await _tick(factory, minute, flux=_flux() + _flux("flux-system/new"))
            assert len(sent) == 1 and "flux-system/new" in sent[0]
        else:
            for minute in range(4):
                await _tick(factory, minute, forecast=True, eta=5)
            assert sent == []
            await _tick(factory, 4, forecast=True, eta=5, mount="/new")
            assert len(sent) == 1 and "Диск /new" in sent[0]
        await engine.dispose()


async def test_new_warning_keeps_its_severity_and_delivery_state(tmp_path, monkeypatch):
    engine, factory, sent = await _panel(tmp_path, monkeypatch)
    state = None
    for minute in range(0, 361, 30):
        at = START + timedelta(minutes=minute)
        items = [{"mount": "/old", "kind": "space", "pct": 70, "rate": 12, "eta_h": 5},
                 {"mount": "/new", "kind": "space", "pct": 78 + minute / 300, "rate": 4.8, "eta_h": 72}]
        result = forecast_notice.evaluate(state, items, at.timestamp(), at,
                                          announced_level=2 if minute else 0,
                                          observed={("/old", "space"), ("/new", "space")})
        state = forecast_notice.mark_announced(result.state) if minute == 0 else result.state
    assert state["members"]["space:/new"]["ready"] == 1
    before = START + timedelta(minutes=359)
    async with factory() as session:
        srv = await session.scalar(select(Server))
        srv.alert_state = {"disk_forecast": 2, "disk_forecast_sig": ["space:/old"],
                           "disk_forecast_told": ["space:/old"], forecast_notice.STATE: state,
                           "report_progress": {"clock": before.timestamp(), "up": 100000 + 359 * 60,
                                               "at": before.isoformat()}}
        await session.commit()
    monkeypatch.setattr(collector, "_daytime", lambda *args: False)
    await _tick(factory, 360, forecast=True, mount="/new")
    assert sent == []  # an old critical incident does not make a new warning urgent
    monkeypatch.setattr(collector, "_daytime", lambda *args: True)
    await _tick(factory, 361, forecast=True, mount="/new")
    assert len(sent) == 1 and sent[0].startswith("⚠️💽") and "Диск /new" in sent[0]
    async with factory() as session:
        srv = await session.scalar(select(Server))
        assert srv.alert_state[forecast_notice.STATE]["members"]["space:/new"]["active"] == 1
        srv.disk_forecast = {"ts": START.timestamp(), "items": []}
        await session.commit()
    await _tick(factory, 362, mount="/new")
    async with factory() as session:
        srv = await session.scalar(select(Server))
        assert srv.alert_state[forecast_notice.STATE]["members"]["space:/new"]["active"] == 1
    assert len(sent) == 1  # a source gap cannot drop an announced member or claim recovery
    await engine.dispose()


async def _dates_tick(factory, minute, items, dates=None, **srv_fields):
    """Отчет со сроками кластера; dates - блок kube-dates, его ts - минута записи."""
    now = START + timedelta(minutes=minute)
    extras = {}
    if dates is not None:
        ts = dates.get("ts", minute)
        ts = int((START + timedelta(minutes=ts)).timestamp()) if type(ts) is int else ts
        extras["kube-dates"] = {"v": 1, "since": int(START.timestamp()) - 4 * 86400, **dates, "ts": ts}
    async with factory() as session:
        srv = await session.scalar(select(Server))
        srv.kube_expiry_warn_days = [7, 1]
        for k, v in srv_fields.items():
            setattr(srv, k, v)
        srv.last_seen = now
        srv.last_report = {"clock_unix": now.timestamp(), "uptime_seconds": 1_000_000, "kube_expiry": items,
                           "flux": [], "extras": extras}
        await session.commit()
    await collector.evaluate_servers(factory, Settings(alert_webhook="https://hook.example"), now)


def _date(kind, where, days):
    return {"kind": kind, "where": where, "note": "", "expires": int((START + timedelta(days=days)).timestamp())}


async def _closed(factory):
    async with factory() as session:
        srv = await session.scalar(select(Server))
        texts = [e.text for e in await session.scalars(select(AlertEvent)) if e.recovery]
        return int(srv.alert_state.get("kube_expiry") or 0) == 0, texts


@pytest.mark.parametrize("lost", [True, False])
async def test_cluster_date_that_could_not_be_read_is_not_a_recovery(tmp_path, monkeypatch, lost):
    engine, factory, sent = await _panel(tmp_path, monkeypatch)
    cert = _date("secret-cert", "apps/web-tls", 5)
    for minute in range(3):
        await _dates_tick(factory, minute, [cert])
    assert len(sent) == 1 and "apps/web-tls" in sent[0]
    # helper убрал срок, который не может перечитать, или секрет и правда удалили
    for minute in range(3, 60):
        await _dates_tick(factory, minute, [], {"lost": ["secret-cert"]} if lost else None)
    assert len(sent) == (1 if lost else 2), sent
    if lost:  # секреты снова читаются: сертификат обновлен, теперь отбой настоящий
        for minute in range(60, 90):
            await _dates_tick(factory, minute, [_date("secret-cert", "apps/web-tls", 80)])
        assert len(sent) == 2
    await engine.dispose()


@pytest.mark.parametrize("snoozed", [False, True])
@pytest.mark.parametrize("ts", [-1500, 600, "x", None])
async def test_alert_about_dates_nobody_reads_any_more_closes_without_a_recovery(tmp_path, monkeypatch, ts, snoozed):
    """helper остановлен или удален, а блок остался: вечно алерт не держим, но и "в порядке" не пишем."""
    engine, factory, sent = await _panel(tmp_path, monkeypatch)
    for minute in range(3):
        await _dates_tick(factory, minute, [_date("secret-cert", "apps/web-tls", 5)])
    for minute in range(3, 30):
        await _dates_tick(factory, minute, [], {"lost": ["secret-cert"]})
    assert not (await _closed(factory))[0]
    until = {"snooze_until": START + timedelta(days=1)} if snoozed else {}
    for minute in range(30, 60):
        await _dates_tick(factory, minute, [], {"lost": ["secret-cert"], "ts": ts}, **until)
    closed, texts = await _closed(factory)
    assert closed and len(sent) == 1, sent
    assert len(texts) == 1 and "без отбоя" in texts[0] and "никто не проверяет" in texts[0]
    await engine.dispose()


async def test_lost_kind_does_not_hold_the_alert_of_another(tmp_path, monkeypatch):
    engine, factory, sent = await _panel(tmp_path, monkeypatch)
    lost = {"lost": ["flux-token"]}
    pki = "/etc/kubernetes/pki/apiserver.crt"
    for minute in range(3):
        await _dates_tick(factory, minute, [_date("cluster-cert", pki, 5)], lost)
    assert len(sent) == 1
    for minute in range(3, 30):
        await _dates_tick(factory, minute, [_date("cluster-cert", pki, 300)], lost)
    assert len(sent) == 2 and (await _closed(factory))[0]
    await engine.dispose()


async def test_lost_kind_holds_the_alert_it_was_part_of(tmp_path, monkeypatch):
    """Алерт о двух сроках: один обновили, второй перестали читать - "все в порядке" неизвестно."""
    engine, factory, sent = await _panel(tmp_path, monkeypatch)
    pki, token = "/etc/kubernetes/pki/apiserver.crt", _date("flux-token", "flux-system/git", 6)
    for minute in range(3):
        await _dates_tick(factory, minute, [_date("cluster-cert", pki, 5), token])
    for minute in range(3, 6):
        await _dates_tick(factory, minute, [_date("cluster-cert", pki, 5)], {"lost": ["flux-token"]})
    for minute in range(6, 40):
        await _dates_tick(factory, minute, [_date("cluster-cert", pki, 300)], {"lost": ["flux-token"]})
    assert len(sent) == 1 and not (await _closed(factory))[0]
    await engine.dispose()
