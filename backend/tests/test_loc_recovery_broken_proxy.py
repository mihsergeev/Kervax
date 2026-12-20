"""Сайт объявлен "недоступен из RU", RU вернулся, а прокси другой локации (KZ) в это время лег целиком.
Отбой по RU приходит: сломанная локация, о которой сайту нечего сказать, отбой не держит. Раньше она
пропускалась, а отбой ждал n_up == всех локаций, и "недоступен из RU" висел до починки KZ."""
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from app import collector
from app.alerts import full_text
from app.config import Settings
from app.db import Base, create_engine_and_factory
from app.models import Check, Location, LocationResult


async def test_loc_recovery_not_held_by_other_broken_proxy(tmp_path, monkeypatch):
    collector._proxy_confirm.clear()
    engine, factory = create_engine_and_factory(f"sqlite+aiosqlite:///{(tmp_path / 'l.db').as_posix()}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with factory() as s:
        for n in ("a", "b", "c"):
            s.add(Check(name=n, type="http", target=f"https://{n}.example", enabled=True, check_locations=True,
                        last_status="up"))
        s.add(Location(name="Прямая", url="", enabled=True))
        s.add(Location(name="KZ", url="http://203.0.113.10:3128", enabled=True))
        s.add(Location(name="RU", url="http://203.0.113.20:3128", enabled=True))
        await s.commit()
    async with factory() as s:
        kz = (await s.scalars(select(Location).where(Location.name == "KZ"))).one()
        ru = (await s.scalars(select(Location).where(Location.name == "RU"))).one()
        ids = {c.name: c.id for c in await s.scalars(select(Check))}
        for n, cid in ids.items():
            s.add(LocationResult(check_id=cid, location_id=kz.id, status="up", consecutive_fails=0))
            s.add(LocationResult(check_id=cid, location_id=ru.id, status="down" if n == "a" else "up",
                                 consecutive_fails=5 if n == "a" else 0, message="blocked"))
        await s.commit()
    sent: list[str] = []

    async def fake_send(cfg, text, parse_mode=None):
        sent.append(full_text(text))
        return []

    async def proxy_dead(url, timeout_s=10.0):
        return False, "x", None

    monkeypatch.setattr("app.alerts.send_alert", fake_send)
    monkeypatch.setattr("app.checks.test_proxy", proxy_dead)
    settings = Settings(alert_webhook="http://hook")
    now = datetime.now(timezone.utc)
    await collector.evaluate_location_alerts(factory, settings, now)
    now += timedelta(seconds=collector._LOC_PARTIAL_SUSTAIN + 30)
    await collector.evaluate_location_alerts(factory, settings, now)
    assert any("RU" in m for m in sent), sent
    sent.clear()
    # RU для сайта a вернулся, а прокси KZ лег целиком (все три сайта через него недоступны)
    async with factory() as s:
        for r in await s.scalars(select(LocationResult)):
            if r.location_id == ru.id:
                r.status, r.consecutive_fails = "up", 0
            else:
                r.status, r.consecutive_fails, r.message = "down", 5, "proxy: connect timeout"
        await s.commit()
    for _ in range(3):
        now += timedelta(seconds=collector._LOC_PARTIAL_SUSTAIN + 30)
        await collector.evaluate_location_alerts(factory, settings, now)
    async with factory() as s:
        a = await s.get(Check, ids["a"])
        assert a.loc_alerted is None and a.loc_notified is None
    assert any("снова доступен из всех локаций" in m for m in sent), sent
    # про сами сайты через KZ - ни одной "частичной доступности": это сломанный прокси, у него свой алерт
    assert not any(m.startswith("🌍") for m in sent), sent
    await engine.dispose()
