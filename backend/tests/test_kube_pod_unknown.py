"""Список подов не прочитан (403, таймаут): агент не шлет pods и говорит pods_complete=false. Это не
"все поды работают": алерт kube_pod не закрывается, заглушки kube_pod не "тихие". Урезанный список
большого кластера (pods есть, pods_complete=false) - прочитан: беды в нем видны, отбой честный.
Снуз всего сервера не снимается как "тихо сутки", пока открыт алерт вида, о котором панель не знает.
Данные синтетические, время фиксированное."""
from datetime import datetime, timedelta

import pytest

from app import collector
from app.models import Server
from tests.test_alert_audit import T0, _env, _kube, _of, _pods, _srv, _tick
from tests.test_kube_list_completeness import _failing, _open_cron_alerts

_OK = {"ns": "shop-stage", "name": "orders-api-5d9f7-x2", "owner": "Deployment", "ctrl": "orders-api",
       "phase": "Running", "ready": True}


async def _open_pod_alert(factory, cfg, sent):
    t = T0
    for minute in range(1, 4):
        t = T0 + timedelta(minutes=minute)
        await _tick(factory, cfg, t, _kube(t, 100000 + minute * 60, pods=_pods("orders-api-5d9f7-x1"),
                                           pods_complete=True))
    assert len(_of(sent, "kube_pod", False)) == 1
    return t


async def test_unread_pod_list_is_not_a_recovery(tmp_path, monkeypatch):
    engine, factory, sent, cfg = await _env(tmp_path, monkeypatch)
    await _open_pod_alert(factory, cfg, sent)
    for minute in range(4, 50):  # 403 или таймаут: поля pods нет
        t = T0 + timedelta(minutes=minute)
        await _tick(factory, cfg, t, _kube(t, 100000 + minute * 60, pods_complete=False))
    assert _of(sent, "kube_pod", True) == []
    assert (await _srv(factory)).alert_state.get("kube_pod")
    await engine.dispose()


async def test_capped_pod_list_still_closes(tmp_path, monkeypatch):
    """Большой кластер: агент шлет все проблемные поды и добор здоровыми, pods_complete=false"""
    engine, factory, sent, cfg = await _env(tmp_path, monkeypatch)
    await _open_pod_alert(factory, cfg, sent)
    for minute in range(4, 50):
        t = T0 + timedelta(minutes=minute)
        await _tick(factory, cfg, t, _kube(t, 100000 + minute * 60, pods=[_OK], pods_complete=False))
    assert len(_of(sent, "kube_pod", True)) == 1
    await engine.dispose()


def test_pod_list_unknown_marker():
    assert collector.mute_unknown({"kube": {"access": True, "pods_complete": False}}) == {"kube_pod"}
    assert collector.mute_unknown({"kube": {"access": True, "pods_complete": False, "pods": [_OK]}}) == set()
    assert collector.mute_unknown({"kube": {"access": True}}) == set()  # агент без признака: как раньше
    s = Server(id=1, name="node-a", token_hash="x", enabled=True, alert_mutes=[], alert_state={},
               last_report={"kube": {"access": True, "pods_complete": False}})
    assert "kube_pod:" not in collector.mute_present(s, T0, {"kube_pod:shop-stage/orders-api": None})
    s.last_report = {"kube": {"access": True, "pods_complete": True}}
    assert collector.mute_present(s, T0, {"kube_pod:shop-stage/orders-api": None})["kube_pod:"] == {}


@pytest.mark.parametrize("complete,lifted", [(False, False), (True, True)], ids=["list_unknown", "list_empty"])
async def test_server_snooze_with_an_open_blind_alert_is_not_quiet(tmp_path, monkeypatch, complete, lifted):
    """kube_cron открыт, сервер в снузе на 3 дня. Список CronJob больше суток не читается - снуз стоит.
    Список прочитан и пуст - CronJob удалили, сутки тихо, снуз снимается сам."""
    engine, factory, sent, cfg = await _env(tmp_path, monkeypatch)
    await _open_cron_alerts(factory, cfg, sent)
    until = T0 + timedelta(days=3)
    t = T0 + timedelta(minutes=3)
    await _tick(factory, cfg, t, _kube(t, 100000 + 180, pods=[], cronjobs=_failing(t), cronjobs_complete=True),
                snooze_until=until)
    for i in range(1, 54):
        t = T0 + timedelta(minutes=3) + timedelta(minutes=30 * i)
        await _tick(factory, cfg, t, _kube(t, 100000 + int((t - T0).total_seconds()), pods=[],
                                           cronjobs_complete=complete))
    su = (await _srv(factory)).snooze_until
    assert (su is None) == lifted, su
    if not lifted:
        assert isinstance(su, datetime)
    await engine.dispose()
