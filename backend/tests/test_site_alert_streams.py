"""Мониторы: лента уведомлений остается открытой после молчаливого закрытия, следующая беда проглочена."""
import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from app import collector, flaky, settings_store
from app.checks import ExpiryInfo
from app.config import Settings
from app.db import Base, create_engine_and_factory
from app.models import Check, Location, LocationResult
from test_site_flap import D, U, _play

T0 = datetime(2026, 12, 1, 9, tzinfo=timezone.utc)
CFG = Settings(alert_webhook="http://hook")


@pytest.fixture
async def base(tmp_path, monkeypatch):
    engine, factory = create_engine_and_factory(f"sqlite+aiosqlite:///{(tmp_path / 's.db').as_posix()}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sent = []

    async def fake_send(cfg, text, parse_mode=None):
        sent.append(text)
        return []

    monkeypatch.setattr("app.alerts.send_alert", fake_send)
    yield factory, sent
    await engine.dispose()


async def test_flaky_again_after_an_episode_that_became_an_outage(tmp_path, monkeypatch):
    """Через раз -> лежит -> стабилен; через два часа снова через раз - новая беда."""
    once = [U] * 20 + [D, U] * 4 + [D] * 15 + [U, D, U] + [U] * 40
    out = await _play(tmp_path, monkeypatch, once + [D, U] * 36 + [U] * (flaky.WINDOW + 2))
    assert [w for _, w in out] == ["flaky", "down", "stable", "flaky", "stable"], out


async def _expiry(factory, cid, at, *, ssl=None, domain=None, doms=True):
    from sqlalchemy import select
    pending = []
    async with factory() as s:
        d = collector.DomainAlerts((await s.execute(select(
            Check.id, Check.target, Check.name, Check.domain_alerted_days, Check.domain_days)
            .where(Check.check_domain.is_(True)))).all())
        row = await s.get(Check, cid)
        collector._apply_expiry(row, ExpiryInfo(ssl_days=ssl, domain_days=domain), at, pending, d)
        await s.commit()
    await collector._send_alerts(factory, CFG, pending, at)


@pytest.mark.parametrize("quiet", ["none", "snooze", "pause", "mute"])
async def test_next_expiry_of_a_certificate_renewed_in_silence(base, quiet):
    """Сертификат перевыпустили, пока монитор был под снузом (общей паузой, мьютом). Следующий срок обязан прийти."""
    factory, sent = base
    async with factory() as s:
        c = Check(name="shop", type="http", target="https://shop.example.com", enabled=True, check_ssl=True,
                  ssl_warn_days=[14, 7, 1], domain_warn_days=[])
        s.add(c)
        await s.commit()
        cid = c.id
    for i, days in enumerate((14, 7)):
        await _expiry(factory, cid, T0 + timedelta(days=7 * i), ssl=days)
    assert len(sent) == 2, sent
    at = T0 + timedelta(days=8)

    async def put(on):
        async with factory() as s:
            c = await s.get(Check, cid)
            if quiet == "snooze":
                c.snooze_until = at + timedelta(hours=1) if on else None
            elif quiet == "mute":
                c.alert_mutes = ["ssl"] if on else []
            elif quiet == "pause":
                await settings_store.set_muted(s, on)
            await s.commit()

    await put(True)
    await _expiry(factory, cid, at, ssl=90)
    await put(False)
    sent.clear()
    for i, days in enumerate((14, 7, 1)):
        await _expiry(factory, cid, at + timedelta(days=76 + 7 * i), ssl=days)
    assert len(sent) == 3, sent


@pytest.mark.parametrize("first", [0, 1])
async def test_next_expiry_of_a_domain_with_two_monitors(base, first):
    """Срок домена объявил монитор A, продление первым увидел B. Через год срок снова подходит."""
    factory, sent = base
    async with factory() as s:
        rows = [Check(name=n, type="http", target=f"https://{n}.example.com", enabled=True, check_domain=True,
                      ssl_warn_days=[], domain_warn_days=[30, 7]) for n in ("a", "b")]
        s.add_all(rows)
        await s.commit()
        ids = [c.id for c in rows]
    for i, days in enumerate((30, 7)):
        for cid in ids:
            await _expiry(factory, cid, T0 + timedelta(days=23 * i), domain=days)
    assert len(sent) == 2, sent
    at = T0 + timedelta(days=25)
    for cid in (ids if first == 0 else ids[::-1]):
        await _expiry(factory, cid, at, domain=370)
    assert len(sent) == 3, sent
    sent.clear()
    for i, days in enumerate((30, 7)):
        for cid in ids:
            await _expiry(factory, cid, at + timedelta(days=340 + 23 * i), domain=days)
    assert len(sent) == 2, sent


async def test_partial_outage_after_locations_were_switched_off_and_on(base):
    factory, sent = base
    async with factory() as s:
        s.add_all([Check(name="site", type="http", target="https://site.example.com", enabled=True,
                         check_locations=True, last_status="up"),
                   Location(name="Прямая", url="", enabled=True),
                   Location(name="Алматы", url="http://kz.example.com:3128", enabled=True)])
        await s.commit()

    async def result():
        async with factory() as s:
            s.add(LocationResult(check_id=1, location_id=2, status="down", latency_ms=None, message="fail",
                                 consecutive_fails=3))
            await s.commit()

    async def proxy_ok(_url):
        return True, "", 1

    collector.checks_exec.test_proxy, keep = proxy_ok, collector.checks_exec.test_proxy
    try:
        await result()
        for m in (0, 20):
            await collector.evaluate_location_alerts(factory, CFG, T0 + timedelta(minutes=m))
        assert len(sent) == 1, sent
        async with factory() as s:
            (await s.get(Check, 1)).check_locations = False
            await s.commit()
        await collector.evaluate_location_alerts(factory, CFG, T0 + timedelta(minutes=30))
        async with factory() as s:
            (await s.get(Check, 1)).check_locations = True
            await s.commit()
        await result()
        sent.clear()
        for m in (24 * 60, 24 * 60 + 20):
            await collector.evaluate_location_alerts(factory, CFG, T0 + timedelta(minutes=m))
        assert len(sent) == 1, sent
    finally:
        collector.checks_exec.test_proxy = keep


async def test_hacked_again_after_one_weak_sign_was_left(base):
    factory, sent = base
    since = T0.isoformat()
    hack = {"signs": {"empty": {"size": 173, "was": 13000, "title": "Shop", "since": since},
                      "dom": {"list": {"evil.example.net": {"src": "iframe", "since": since}}}}}
    async with factory() as s:
        s.add(Check(name="web-a", type="http", target="https://www.example.com", tamper_state=hack))
        await s.commit()

    async def at(minutes, state):
        async with factory() as s:
            (await s.get(Check, 1)).tamper_state = state
            await s.commit()
        await collector.tamper_alerts(factory, CFG, T0 + timedelta(minutes=minutes))

    await at(0, hack)
    assert len(sent) == 1, sent
    await at(60, {"signs": {"dom": hack["signs"]["dom"]}})
    assert len(sent) == 1, sent
    async with factory() as s:
        assert (await s.get(Check, 1)).tamper_sent is None
    await at(3 * 1440, hack)
    assert len(sent) == 2, "повторный взлом молчит"


async def test_expiry_is_announced_once(base):
    """Срок тот же, проверки идут: напоминание одно, и после рестарта тоже."""
    factory, sent = base
    async with factory() as s:
        s.add(Check(name="shop", type="http", target="https://shop.example.com", enabled=True, check_ssl=True,
                    check_domain=True, ssl_warn_days=[14, 7], domain_warn_days=[30]))
        await s.commit()
    for h in range(6):
        await _expiry(factory, 1, T0 + timedelta(hours=h), ssl=14, domain=30)
    assert len(sent) == 2, sent


async def test_two_passes_with_the_same_news(base):
    """Два прохода увидели один и тот же порог: второй ждал блокировку, когда первый уже записал."""
    from sqlalchemy import select
    factory, sent = base
    async with factory() as s:
        s.add(Check(name="shop", type="http", target="https://shop.example.com", enabled=True, check_ssl=True,
                    ssl_warn_days=[14], domain_warn_days=[]))
        await s.commit()
    pending = []
    async with factory() as s:
        row = await s.scalar(select(Check))
        collector._apply_expiry(row, ExpiryInfo(ssl_days=14), T0, pending, None)
        await s.commit()
    assert len(pending) == 1
    await asyncio.gather(*(collector._send_alerts(factory, CFG, list(pending), T0) for _ in range(2)))
    assert len(sent) == 1, sent


async def test_same_hack_is_announced_once(base):
    factory, sent = base
    hack = {"signs": {"dom": {"list": {"evil.example.net": {"src": "iframe", "since": T0.isoformat()}}},
                      "empty": {"size": 173, "was": 13000, "title": "Shop", "since": T0.isoformat()}}}
    async with factory() as s:
        s.add(Check(name="web-a", type="http", target="https://www.example.com", tamper_state=hack))
        await s.commit()
    for m in range(0, 600, 30):
        await collector.tamper_alerts(factory, CFG, T0 + timedelta(minutes=m))
    assert len(sent) == 1, sent


async def test_location_proxy_after_it_was_switched_off(base, monkeypatch):
    """Прокси локации сломан, локацию выключили и через день включили, прокси все еще сломан."""
    factory, sent = base

    async def broken(_url):
        return False, "нет соединения", 0

    collector._proxy_confirm.clear()
    monkeypatch.setattr(collector.checks_exec, "test_proxy", broken)
    async with factory() as s:
        s.add_all([Check(name=f"site-{i}", type="http", target=f"https://site-{i}.example.com", enabled=True,
                         check_locations=True, last_status="up") for i in range(3)])
        s.add_all([Location(name="Прямая", url="", enabled=True),
                   Location(name="Алматы", url="http://kz.example.com:3128", enabled=True)])
        await s.commit()

    async def on(value):
        async with factory() as s:
            (await s.get(Location, 2)).enabled = value
            if value:
                s.add_all([LocationResult(check_id=i, location_id=2, status="down", latency_ms=None,
                                          message="proxy: connect timeout", consecutive_fails=5) for i in (1, 2, 3)])
            await s.commit()

    async def run(start, count=12):
        for m in range(count):
            await collector.evaluate_location_alerts(factory, CFG, T0 + timedelta(minutes=start + 10 * m))

    await on(True)
    await run(0)
    assert len(sent) == 1, sent
    await run(200)
    assert len(sent) == 1, sent
    await on(False)
    await run(400, 3)
    await on(True)
    await run(24 * 60)
    assert len(sent) == 2, sent
