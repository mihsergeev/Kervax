"""Сводка об отставших скриптах Kervax: одна на все серверы, через несколько дней после выпуска, о новом."""
import json
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select, update

from app import alerts, collector, helper_watch, settings_store
from app.config import Settings
from app.db import Base, create_engine_and_factory
from app.models import Server

CUR = {"units-setup": "0.13", "backup-setup": "0.63"}
CFG = Settings(alert_webhook="http://hook", panel_url="https://panel.example.test")


def _rep(units="0.13", dumps=()):
    return {"agent_version": "2.83", "setup_versions": {"units-setup": units},
            "backup": {"present": True, "manageable": True, "dumps": [
                {"engine": "pg", "container": "db-a", "files": 1, **d} for d in dumps]}}


@pytest.fixture
async def fleet(tmp_path, monkeypatch):
    engine, factory = create_engine_and_factory(f"sqlite+aiosqlite:///{(tmp_path / 'p.db').as_posix()}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sent = []

    async def send(cfg, text, parse_mode=None):
        sent.append(text)
        return []

    monkeypatch.setattr(alerts, "send_alert", send)
    monkeypatch.setattr(collector, "current_setup_versions", lambda: CUR)
    monkeypatch.setattr(helper_watch, "current_setup_versions", lambda: CUR)
    async with factory() as s:
        s.add_all(Server(name=f"node-{i}", token_hash=str(i), enabled=True, offline_after_seconds=120) for i in range(1, 9))
        await s.commit()

    async def step(now, reps):
        async with factory() as s:
            for srv in await s.scalars(select(Server)):
                srv.last_seen, srv.last_report = now, reps(srv)
            await s.commit()
        await collector._track_uncovered(factory, now)
        await helper_watch.digest(factory, CFG, now)

    yield factory, sent, step
    await engine.dispose()


async def test_release_day_is_quiet_then_one_summary(fleet):
    factory, sent, step = fleet
    t = datetime(2026, 12, 24, 12, tzinfo=timezone.utc)
    for h in range(0, 72, 6):  # выпуск вышел, плейбук еще не прогнали: молчим
        await step(t + timedelta(hours=h), lambda s: _rep("0.12"))
    assert not sent
    t += timedelta(hours=73)
    await step(t, lambda s: _rep("0.12"))
    assert len(sent) == 1 and "8 серверов" in str(sent[0]) and "ansible" not in str(sent[0])
    assert "node-8" in sent[0].full and "units-setup 0.12, есть 0.13" in sent[0].full
    for h in range(1, 200, 12):  # о том же второй раз - нет
        await step(t + timedelta(hours=h), lambda s: _rep("0.12"))
    assert len(sent) == 1
    t += timedelta(hours=200)
    await step(t, lambda s: _rep())  # обновили: отбоя нет, сказанное забыто
    async with factory() as s:
        assert json.loads(await settings_store.get_raw(s, helper_watch.KEY))["said"] == [] and len(sent) == 1


async def test_edited_dump_scripts_go_in_one_summary_a_day(fleet):
    factory, sent, step = fleet
    t = datetime(2026, 12, 24, 12, tzinfo=timezone.utc)

    def reps(ids, word="edited"):
        return lambda s: _rep(dumps=[{"legacy": word}] if s.id in ids else [{}])

    await step(t, reps({1, 2, 3}))
    assert not sent  # только появилось: helper как раз может его обновлять
    await step(t + timedelta(hours=2), reps({1, 2, 3}))
    assert len(sent) == 1 and "Не обновлены скрипты дампов: 3" in str(sent[0]) and "3 сервера" in str(sent[0])
    assert sent[0].full.count("pg@db-a: скрипт дампа изменен руками") == 3
    for h in (3, 5, 9):  # еще один сервер - не раньше чем через сутки после прошлой
        await step(t + timedelta(hours=h), reps({1, 2, 3, 4}))
    assert len(sent) == 1
    await step(t + timedelta(hours=27), reps({1, 2, 3, 4}))
    assert len(sent) == 2 and "node-4" in sent[1].full


async def test_muted_and_skipped_servers_are_left_out(fleet):
    factory, sent, step = fleet
    t = datetime(2026, 12, 24, 12, tzinfo=timezone.utc)
    async with factory() as s:
        await s.execute(update(Server).where(Server.id == 1).values(alert_mutes=[helper_watch.KIND]))
        await s.execute(update(Server).where(Server.id == 2).values(skip_kervax_updates=True))
        await s.commit()
    await step(t, lambda s: _rep("0.12" if s.id < 3 else "0.13"))
    await step(t + timedelta(days=4), lambda s: _rep("0.12" if s.id < 3 else "0.13"))
    assert not sent
