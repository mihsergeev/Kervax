"""Часы ноды уехали: свежесть блоков helper'а - по ее часам, OOM после перевода часов назад не теряется."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app import autoban, cf_realip, db_health, oom, web_certs, web_config, webfiles

NOW = datetime(2026, 12, 18, 9, tzinfo=timezone.utc)
CASES = [(db_health, "db-health", {"items": []}), (web_certs, "web-certs", {"certs": []}), (web_config, "web-config", {"items": []}),
         (webfiles, "webfiles", {"roots": []}), (cf_realip, "web-realip", {"items": []}), (autoban, "autoban", {})]


@pytest.mark.parametrize("skew", [0, -4 * 3600])
@pytest.mark.parametrize("mod,key,body", CASES, ids=[c[1] for c in CASES])
def test_fresh_block_of_a_node_with_slow_clock(mod, key, body, skew):
    clock = int(NOW.timestamp()) + skew
    rep = {"clock_unix": clock, "extras": {key: {"v": 1, "ts": clock - 60, **body}}}
    assert mod.block(rep, NOW) is not None


@pytest.mark.parametrize("skew", [0, -4 * 3600, 4 * 3600])
@pytest.mark.parametrize("age", [30 * 86400, -30 * 86400], ids=["past", "future"])
@pytest.mark.parametrize("mod,key,body", CASES, ids=[c[1] for c in CASES])
def test_block_from_another_time_is_stale(mod, key, body, age, skew):
    clock = int(NOW.timestamp()) + skew
    rep = {"clock_unix": clock, "clock_skew_sec": -skew, "extras": {key: {"v": 1, "ts": clock - age, **body}}}
    assert mod.block(rep, NOW) is None


@pytest.mark.parametrize("mod,key,body", CASES, ids=[c[1] for c in CASES])
def test_block_of_a_silent_node_gets_stale(mod, key, body):
    """Нода молчит: ее последний отчет не остается свежим навсегда, clock_unix в нем стоит."""
    clock = int(NOW.timestamp()) - 5 * 3600
    rep = {"clock_unix": clock, "clock_skew_sec": 0, "extras": {key: {"v": 1, "ts": clock - 60, **body}}}
    assert mod.block(rep, NOW) is None


def _rep(clock, ends):
    return {"clock_unix": clock, "mem_total": 8 * 1024 ** 3, "extras": {"oom": {
        "v": 1, "ts": clock, "kills": [{"kind": "global", "ts": t, "pid": int(t) % 30000, "name": "mysqld", "uid": 27,
                                        "user": "mysql", "anon": 4_000_000, "memcg": "/system.slice/mysqld.service",
                                        "top": [], "mem": {}} for t in ends], "units": []}}}


def test_oom_after_the_node_clock_was_put_back():
    """Часы ноды спешили на 3 часа (RTC в местном времени), OOM объявлен; NTP вернул время, через час новый OOM."""
    now = datetime(2026, 12, 18, 9, tzinfo=timezone.utc)
    srv = SimpleNamespace(oom_total=0, oom_victim="", last_report={}, alert_mutes=[], alert_snoozes={})
    st = {}

    def step(at, rep):
        ev, done, soon = oom.alert_step(srv, st, rep, at, timezone.utc)
        st.update(soon)
        if ev:
            st.update({k: v for k, v in done.items() if k not in ("oom_ep", "oom_short", "oom_host")})
        return ev

    ahead = 3 * 3600
    step(now, _rep(now.timestamp() + ahead, []))
    first = now.timestamp() + ahead + 60
    srv.oom_total = 1
    at = now + timedelta(minutes=5)
    assert step(at, _rep(at.timestamp() + ahead, [first]))
    second = (now + timedelta(minutes=90)).timestamp()
    srv.oom_total = 2
    got = []
    for m in range(92, 115):
        at = now + timedelta(minutes=m)
        got.append(step(at, _rep(at.timestamp(), [second, first])))
    assert any(got), "второй OOM проглочен"
    assert len([x for x in got if x]) == 1
    # старый эпизод "из будущего" не объявляется заново, когда часы до него дойдут
    for m in range(115, 300, 5):
        at = now + timedelta(minutes=m)
        assert not step(at, _rep(at.timestamp(), [second, first])), m


async def test_kills_are_stored_after_the_clock_was_put_back(client):
    from sqlalchemy import select
    from app.models import OomKill, Server
    f = client._transport.app.state.session_factory  # noqa: SLF001
    late, early = NOW.timestamp() + 3 * 3600, NOW.timestamp()
    async with f() as s:
        srv = Server(name="node-a", token_hash="x", enabled=True)
        s.add(srv)
        await s.commit()
        assert await oom.store(s, srv, _rep(late, [late])["extras"], NOW) == 1
        assert await oom.store(s, srv, _rep(early, [early, late])["extras"], NOW) == 1
        assert await oom.store(s, srv, _rep(early, [early, late])["extras"], NOW) == 0
        await s.commit()
        assert len(list(await s.scalars(select(OomKill)))) == 2
