"""Агент не дочитал docker или кластер (демон завис, срок сбора вышел, inspect не ответил): панель не
знает, а не "все кончилось". Открытое не закрывается, и ничего нового не приходит."""
from datetime import datetime, timedelta, timezone

import pytest

from app import docker_exposure, reboot_survive
from tests.test_alert_observation_gaps import _server
from tests.test_alert_repeat import _env, _tick

pytestmark = pytest.mark.calm

ERR = "Bind for 0.0.0.0:80 failed: port is already allocated"


def _rep(rc=0):
    return {"agent_version": "2.83",
            "docker": {"present": True, "access": True, "containers_complete": True, "containers": [
                {"name": "web", "image": "app:1", "state": "exited", "status": "Exited (128) 1 hour ago", "policy": "always",
                 "exit": 128, "err": ERR, "restarts": 0, "compose": {}},
                {"name": "worker", "image": "app:1", "state": "running", "status": "Up 1 minute", "policy": "always",
                 "restarts": rc, "compose": {}},
                {"name": "edge", "image": "lucaslorentz/caddy-docker-proxy:ci", "state": "running", "status": "Up 2 days",
                 "policy": "always", "binds": ["/var/run/docker.sock"], "restarts": 0, "compose": {}}]},
            "kube": {"present": True, "access": True, "flavor": "k3s", "pods_complete": True, "jobs_complete": True,
                     "cronjobs_complete": True, "nodes": [{"name": "n1", "ready": False}],
                     "pods": [{"ns": "prod", "name": "api-0", "owner": "StatefulSet", "phase": "Running", "ready": False,
                               "reason": "CrashLoopBackOff", "restarts": 9}]}}


def _hung():
    """Агент 2.83: оба источника не ответили к сроку сбора."""
    return {**_rep(), "docker": {"present": True, "access": False, "containers_complete": False},
            "kube": {"present": True, "access": False, "flavor": "k3s"}}


def _half():
    """Первый запрос прошел, списки - нет."""
    return {**_rep(), "docker": {"present": True, "access": True, "containers_complete": False},
            "kube": {"present": True, "access": True, "flavor": "k3s", "pods_complete": False, "jobs_complete": False,
                     "cronjobs_complete": False}}


def _blind():
    """Списки есть, inspect не ответил ни по одному контейнеру (и агент до 2.83)."""
    rep = _rep()
    rep["docker"]["containers"] = [{k: c[k] for k in ("name", "image", "state", "status")} | {"restarts": 0}
                                   for c in rep["docker"]["containers"]]
    return rep


@pytest.mark.parametrize("unread", [_hung, _half, _blind])
async def test_unread_sources_keep_alerts_and_counters(tmp_path, monkeypatch, unread):
    engine, factory, cfg, sent = await _env(tmp_path, monkeypatch)
    now = datetime.now(timezone.utc) + timedelta(days=1)
    try:
        for i in range(45):  # выдержки пройдены, беды объявлены
            now += timedelta(minutes=1)
            await _tick(factory, cfg, now, _rep(37))
        st = (await _server(factory)).alert_state
        kinds = [k for k in ("docker_sock", "kube_node", "kube_pod") if st.get(k)]
        assert kinds == ["docker_sock", "kube_node", "kube_pod"] and st["docker"]["web"]["alerted_down"], (kinds, st)
        n, down = len(sent), st["docker"]["web"]["down_since"]
        for i in range(40):  # источники то молчат, то отвечают: три сбоя за окно crash-loop
            now += timedelta(minutes=1)
            await _tick(factory, cfg, now, _rep(37) if i % 5 == 4 else unread())
        s = await _server(factory)
        assert sent[n:] == []
        assert all(s.alert_state.get(k) for k in kinds)
        assert s.alert_state["docker"]["web"]["alerted_down"] and s.alert_state["docker"]["web"]["down_since"] == down
        assert s.alert_state["docker"]["worker"]["rc"] == 37 and not s.alert_state["docker"]["worker"].get("loops")
        assert s.alert_state["restarts"]["docker:worker"] == {"rc": 37, "ev": []}
        assert s.alert_state["restarts"]["pod:prod/api-0"]["rc"] == 9
    finally:
        await engine.dispose()


def test_unread_inspect_says_nothing_about_socket_and_policy():
    assert docker_exposure.exposed(_rep()) and not docker_exposure.exposed(_blind())
    assert not docker_exposure.known(_blind()) and docker_exposure.known(_rep())
    rep = _blind()
    assert reboot_survive.containers(rep) == []  # policy неизвестна, а не "не поднимется после ребута"
    rep["docker"]["containers"][2] |= {"policy": "no", "compose": {}}
    assert [c["name"] for c in reboot_survive.containers(rep)] == ["edge"]
