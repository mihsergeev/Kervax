"""Списки CronJob и Job кластера: пустой список агент не шлет (omitempty), и при 403 или таймауте поля
тоже нет. Агент 2.78 различает их признаками cronjobs_complete и jobs_complete. Неполный список - не
"все починилось": ни отбоя, ни стертого cron_sched, ни снятой заглушки, ни повтора старого упавшего
Job после сбоя. Полный пустой - честный отбой. Данные синтетические, время фиксированное."""
from datetime import timedelta

import pytest

from app import collector, mute_watch
from app.models import Server
from tests.test_alert_audit import T0, _cron_cj, _dump_cj, _env, _kube, _of, _srv, _tick
from tests.test_kube_health import _HOLD, _cluster, _jobs, _rep, _state
from tests.test_kube_health import _tick as _job_tick

_CRONS = ("nightly-report", "pg-dump-orders")


def _failing(t):
    return [_cron_cj("nightly-report", t.timestamp()), _dump_cj("pg-dump-orders", t.timestamp())]


async def _open_cron_alerts(factory, cfg, sent):
    for minute in (1, 2):
        t = T0 + timedelta(minutes=minute)
        await _tick(factory, cfg, t, _kube(t, 100000 + minute * 60, pods=[], cronjobs=_failing(t),
                                           cronjobs_complete=True))
    assert len(_of(sent, "kube_cron", False)) == 1 and len(_of(sent, "backup_cron", False)) == 1
    st = (await _srv(factory)).alert_state
    assert sorted(st["cron_sched"]) == [f"shop-stage/{n}" for n in _CRONS]


@pytest.mark.parametrize("kube", [{"cronjobs_complete": False}, {"access": False, "cronjobs_complete": False}],
                         ids=["list_failed", "no_access"])
async def test_incomplete_cronjob_list_is_not_a_recovery(tmp_path, monkeypatch, kube):
    engine, factory, sent, cfg = await _env(tmp_path, monkeypatch)
    await _open_cron_alerts(factory, cfg, sent)
    for minute in range(3, 12):  # 403 или таймаут по CronJob: поля cronjobs нет
        t = T0 + timedelta(minutes=minute)
        await _tick(factory, cfg, t, _kube(t, 100000 + minute * 60, pods=[], **kube))
    assert [m for m in sent if getattr(m, "recovery", False)] == []
    st = (await _srv(factory)).alert_state
    assert st.get("kube_cron") and st.get("backup_cron")
    assert sorted(st["cron_sched"]) == [f"shop-stage/{n}" for n in _CRONS]  # расписания помнит
    await engine.dispose()


async def test_complete_empty_cronjob_list_closes_alerts(tmp_path, monkeypatch):
    """Удалили последний CronJob: агент 2.78 шлет cronjobs_complete без поля cronjobs - честный отбой"""
    engine, factory, sent, cfg = await _env(tmp_path, monkeypatch)
    await _open_cron_alerts(factory, cfg, sent)
    for minute in range(3, 12):
        t = T0 + timedelta(minutes=minute)
        await _tick(factory, cfg, t, _kube(t, 100000 + minute * 60, pods=[], cronjobs_complete=True))
    assert len(_of(sent, "kube_cron", True)) == 1 and len(_of(sent, "backup_cron", True)) == 1
    st = (await _srv(factory)).alert_state
    assert not st.get("kube_cron") and not st.get("backup_cron") and not st.get("cron_sched")
    await engine.dispose()


def test_complete_marker():
    from app import kube_cron

    assert kube_cron.complete({"kube": {"access": True}})  # старый агент: как раньше
    assert kube_cron.complete({"kube": {"access": True, "cronjobs_complete": True}})
    assert not kube_cron.complete({"kube": {"access": True, "cronjobs_complete": False}})
    assert not kube_cron.complete({"kube": {"access": False}}) and not kube_cron.complete({})
    assert collector.kube_jobs_complete({"kube": {"access": True}})
    assert not collector.kube_jobs_complete({"kube": {"access": True, "jobs_complete": False}})


def test_mute_is_not_quiet_while_the_list_is_unknown():
    """Заглушка CronJob (поштучная и на вид целиком) не "тихая", пока список не прочитан: иначе
    временная снялась бы через сутки 403 и следующий сбой пришел бы молча."""
    s = Server(id=1, name="node-a", token_hash="x", enabled=True, alert_mutes=[], alert_state={},
               last_report={"kube": {"access": True, "cronjobs_complete": False, "jobs_complete": False}})
    present = collector.mute_present(s, T0, {"kube_cron:shop-stage/nightly-report": None,
                                             "kube_job:shop-stage/migrate": None})
    assert "kube_cron:" not in present and "kube_job:" not in present
    assert mute_watch.judge("kube_cron:shop-stage/nightly-report", {}, [], None, present, set()) is None
    conds = {"kube_cron": (0, {"jobs": "", "_complete": False})}
    assert mute_watch.judge("kube_cron", conds, [], None, present, set()) is None
    # список полный и пустой - тихо
    s.last_report = {"kube": {"access": True, "cronjobs_complete": True}}
    present = collector.mute_present(s, T0, {"kube_cron:shop-stage/nightly-report": None})
    assert mute_watch.judge("kube_cron:shop-stage/nightly-report", {}, [], None, present, set()) == (False, "")
    assert mute_watch.judge("kube_cron", {"kube_cron": (0, {"jobs": ""})}, [], None, present, set()) == (False, "")


async def test_job_list_outage_does_not_retell_old_failures(tmp_path, monkeypatch):
    """Упавший Job уже известен. Список Job недоступен несколько минут (jobs_complete=false, поля
    failed_jobs нет), потом вернулся: тот же Job - не новость."""
    now = T0
    engine, factory, sent, cfg = await _cluster(tmp_path, monkeypatch, now)
    old = {"ns": "shop-stage", "name": "migrate-41", "ts": int(now.timestamp()) - 3600, "reason": "BackoffLimitExceeded"}

    def rep(at, jobs, complete=True):
        r = _rep(at, now, jobs)
        r["agent_version"] = "2.78"
        r["kube"]["jobs_complete"] = complete
        return r

    await _job_tick(factory, cfg, now, rep(now, [old]))
    assert not _jobs(sent)
    at = now
    for _ in range(5):
        at += timedelta(minutes=1)
        await _job_tick(factory, cfg, at, rep(at, [], complete=False))
    assert (await _state(factory))["kube_jobs_seen"]  # сбой списка - не "упавших нет"
    end = at + timedelta(seconds=2 * _HOLD)
    while at < end:
        at += timedelta(minutes=1)
        await _job_tick(factory, cfg, at, rep(at, [old]))
    assert not _jobs(sent), sent
    await engine.dispose()
