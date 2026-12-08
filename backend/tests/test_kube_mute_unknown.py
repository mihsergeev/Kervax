"""Заглушки kube-видов, пока источник не прочитан: нет доступа к кластеру, список CronJob или Job не
прочитан (агент 2.78: cronjobs_complete, jobs_complete). Ноль тогда не "тихо": снуз не снимается как
"проблемы нет уже сутки", время вслепую тишиной не считается, а удержание истекающего снуза снимает
снимок только с прочитанного условия. Данные синтетические, время фиксированное."""
from datetime import timedelta

import pytest

from app import collector, mute_watch
from tests.test_alert_audit import T0, _env, _kube, _of, _srv, _tick
from tests.test_kube_health import _HOLD, _cluster, _jobs, _rep, _state
from tests.test_kube_health import _tick as _job_tick
from tests.test_kube_list_completeness import _failing, _open_cron_alerts


@pytest.mark.parametrize("kube", [{"cronjobs_complete": False}, {"access": False, "cronjobs_complete": False}],
                         ids=["list_failed", "no_access"])
async def test_kind_snooze_is_kept_while_the_cronjob_list_is_unknown(tmp_path, monkeypatch, kube):
    engine, factory, sent, cfg = await _env(tmp_path, monkeypatch)
    await _open_cron_alerts(factory, cfg, sent)
    until = (T0 + timedelta(days=3)).isoformat()
    t = T0 + timedelta(minutes=3)
    await _tick(factory, cfg, t, _kube(t, 100000 + 180, pods=[], cronjobs=_failing(t), cronjobs_complete=True),
                alert_snoozes={"kube_cron": until})
    for i in range(1, 54):  # больше суток: 403, таймаут или нет доступа к кластеру
        t = T0 + timedelta(minutes=3) + timedelta(minutes=30 * i)
        await _tick(factory, cfg, t, _kube(t, 100000 + int((t - T0).total_seconds()), pods=[], **kube))
    srv = await _srv(factory)
    assert "kube_cron" in (srv.alert_snoozes or {})
    assert [m for m in sent if getattr(m, "recovery", False)] == []
    await engine.dispose()


@pytest.mark.parametrize("key", ["kube_job", "kube_job:shop-stage/migrate"])
async def test_job_snooze_is_kept_while_the_job_list_is_unknown(tmp_path, monkeypatch, key):
    now = T0
    engine, factory, sent, cfg = await _cluster(tmp_path, monkeypatch, now)
    job = {"ns": "shop-stage", "name": "migrate-41", "ts": int(now.timestamp()) - 600, "reason": "BackoffLimitExceeded"}

    def rep(at, jobs, complete=True):
        r = _rep(at, now, jobs)
        r["agent_version"] = "2.78"
        r["kube"]["jobs_complete"] = complete
        return r

    until = (now + timedelta(days=3)).isoformat()
    await _job_tick(factory, cfg, now, rep(now, [job]), alert_snoozes={key: until})
    at = now
    for _ in range(54):
        at += timedelta(minutes=30)
        await _job_tick(factory, cfg, at, rep(at, [], complete=False))
    srv = await _srv(factory)
    assert key in (srv.alert_snoozes or {})
    assert (await _state(factory)).get("kube_jobs_seen")
    await engine.dispose()


def test_blind_time_is_not_quiet_time():
    """Было тихо двое суток, потом источник не прочитан: "тихо" начинается заново, снуз не снимается ни
    вслепую, ни сразу после того, как источник вернулся."""
    key, until = "kube_job", (T0 + timedelta(days=3)).isoformat()
    prev = {key: {"on": 0, "t": (T0 - timedelta(days=2)).isoformat(), "seen": None, "u": until}}
    live = mute_watch.live_step(prev, {key: until}, {key: None}, T0, {key})
    assert live[key]["on"] == 0 and live[key]["t"] == T0.isoformat()
    assert mute_watch.plan({key: until}, live, None, {}, {key: until}, T0, unknown={key})[1] == []
    back = T0 + timedelta(hours=1)
    live = mute_watch.live_step(live, {key: until}, {key: (False, "")}, back)
    assert mute_watch.plan({key: until}, live, None, {}, {key: until}, back)[1] == []
    # без blind (нода молчит) - как раньше: прежнее держится
    live = mute_watch.live_step(prev, {key: until}, {key: None}, T0)
    assert live[key]["t"] == prev[key]["t"]


async def test_flapping_completeness_does_not_retell(tmp_path, monkeypatch):
    engine, factory, sent, cfg = await _env(tmp_path, monkeypatch)
    await _open_cron_alerts(factory, cfg, sent)
    for minute in range(3, 40):
        t = T0 + timedelta(minutes=minute)
        if minute % 2:
            r = _kube(t, 100000 + minute * 60, pods=[], cronjobs_complete=False)
        else:
            r = _kube(t, 100000 + minute * 60, pods=[], cronjobs=_failing(t), cronjobs_complete=True)
        await _tick(factory, cfg, t, r)
    assert len(_of(sent, "kube_cron", False)) == 1 and len(_of(sent, "backup_cron", False)) == 1
    assert [m for m in sent if getattr(m, "recovery", False)] == []
    await engine.dispose()


async def test_failure_after_an_unknown_list_still_alerts(tmp_path, monkeypatch):
    engine, factory, sent, cfg = await _env(tmp_path, monkeypatch)
    for minute in range(1, 6):
        t = T0 + timedelta(minutes=minute)
        await _tick(factory, cfg, t, _kube(t, 100000 + minute * 60, pods=[], cronjobs_complete=False))
    for minute in (6, 7):
        t = T0 + timedelta(minutes=minute)
        await _tick(factory, cfg, t, _kube(t, 100000 + minute * 60, pods=[], cronjobs=_failing(t),
                                           cronjobs_complete=True))
    assert len(_of(sent, "kube_cron", False)) == 1 and len(_of(sent, "backup_cron", False)) == 1
    await engine.dispose()


async def test_new_job_failure_after_a_list_outage_alerts_alone(tmp_path, monkeypatch):
    now = T0
    engine, factory, sent, cfg = await _cluster(tmp_path, monkeypatch, now)
    old = {"ns": "shop-stage", "name": "migrate-41", "ts": int(now.timestamp()) - 3600, "reason": "BackoffLimitExceeded"}

    def rep(at, jobs, complete=True):
        r = _rep(at, now, jobs)
        r["agent_version"] = "2.78"
        r["kube"]["jobs_complete"] = complete
        return r

    await _job_tick(factory, cfg, now, rep(now, [old]))
    at = now
    for _ in range(5):
        at += timedelta(minutes=1)
        await _job_tick(factory, cfg, at, rep(at, [], complete=False))
    new = {"ns": "shop-stage", "name": "migrate-42", "ts": int(at.timestamp()), "reason": "BackoffLimitExceeded"}
    end = at + timedelta(seconds=2 * _HOLD + 300)
    while at < end:
        at += timedelta(minutes=1)
        await _job_tick(factory, cfg, at, rep(at, [old, new]))
    got = _jobs(sent)
    assert len(got) == 1 and "migrate-42" in str(got[0]) and "migrate-41" not in str(got[0])
    await engine.dispose()


def test_mute_unknown():
    assert collector.mute_unknown({}) == set()  # кластера нет - его беды кончились
    assert collector.mute_unknown({"kube": {"present": True, "access": False}}) >= {
        "kube_cron", "backup_cron", "kube_job", "kube_node", "kube_pod"}
    assert collector.mute_unknown({"kube": {"access": True}}) == set()  # агент до 2.78
    assert collector.mute_unknown({"kube": {"access": True, "cronjobs_complete": False, "jobs_complete": True}}) \
        == {"kube_cron", "backup_cron"}
    assert collector.mute_unknown({"kube": {"access": True, "cronjobs_complete": True, "jobs_complete": False}}) \
        == {"kube_job"}


# удержание истекающего снуза: снимок "что было" - только с прочитанного условия

_CJ = "shop-stage/nightly-report"


def _hold_start(conds, unknown=frozenset(), key="kube_cron"):
    until = (T0 + timedelta(seconds=300)).isoformat()  # до конца меньше LEAD
    long_ago = (T0 - timedelta(days=2)).isoformat()
    live = {key: {"on": 1, "t": long_ago, "seen": long_ago, "u": until}}
    over, acts = mute_watch.plan({key: until}, live, None, conds, {key: until}, T0, unknown=unknown)
    assert len(acts) == 1 and acts[0][2], acts  # продлен, не снят
    return live, over, acts[0][2]


def _hold_step(key, live, over, ext, conds, minutes):
    return mute_watch.plan({key: ext}, live, over, conds, {key: ext}, T0 + timedelta(minutes=minutes))


@pytest.mark.parametrize("blind", [({"kube_cron": (0, {"jobs": "", "sig": [], "_complete": False})}, frozenset()),
                                   ({}, frozenset({"kube_cron"}))], ids=["list_failed", "no_access"])
def test_hold_taken_blind_is_not_worse_when_the_same_trouble_returns(blind):
    conds, unknown = blind
    live, over, ext = _hold_start(conds, unknown)
    known = {"kube_cron": (1, {"jobs": "x", "sig": [_CJ]})}
    over, acts = _hold_step("kube_cron", live, over, ext, known, 1)
    assert acts == [] and over["kube_cron"].get("lvl") == 1 and over["kube_cron"].get("sig") == [_CJ]
    worse = {"kube_cron": (1, {"jobs": "x", "sig": [_CJ, "shop-stage/cleanup"]})}
    over, acts = _hold_step("kube_cron", live, over, ext, worse, 2)
    assert len(acts) == 1 and acts[0][2] is None and "shop-stage/cleanup" in acts[0][3]


def test_server_hold_taken_blind_adopts_the_kind_when_known():
    blind = {"kube_cron": (0, {"jobs": "", "sig": [], "_complete": False})}
    live, over, ext = _hold_start(blind, key=mute_watch.SERVER)
    over, acts = _hold_step(mute_watch.SERVER, live, over, ext, {"kube_cron": (1, {"sig": [_CJ]})}, 1)
    assert acts == []
    over, acts = _hold_step(mute_watch.SERVER, live, over, ext,
                            {"kube_cron": (1, {"sig": [_CJ]}), "cpu": (1, {})}, 2)
    assert len(acts) == 1 and acts[0][2] is None and "cpu" in acts[0][3]
