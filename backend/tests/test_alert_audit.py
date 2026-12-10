"""Аудит логики серверных алертов: "связь стабильна" при лежащей ноде, выдержки на медленных тиках,
новая беда того же вида после отбоя и при открытом алерте, ложные отбои при неполных данных,
снуз и окно обслуживания, застрявшая серия мигания, откат сервера при исключении.
Данные синтетические, время фиксированное."""
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app import collector, disk_mute, settings_store
from app.alerts import full_text
from app.config import Settings
from app.db import Base, create_engine_and_factory
from app.models import AlertEvent, MaintenanceWindow, Server

T0 = datetime(2026, 12, 10, 9, 0, tzinfo=timezone.utc)
SOCK = ["/var/run/docker.sock"]


async def _env(tmp_path, monkeypatch, **srv):
    # панель поднялась задолго до T0: общая фикстура conftest сдвигает старт на час от реального
    # времени, и в день T0 его льгота (не судить оффлайн 180 с) попадала внутрь тиков теста
    monkeypatch.setattr(collector, "_PANEL_STARTED", T0 - timedelta(hours=1))
    engine, factory = create_engine_and_factory(f"sqlite+aiosqlite:///{(tmp_path / 'd.db').as_posix()}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    base = dict(name="node-a", token_hash="x", enabled=True, backup_not_required=True, last_seen=T0,
                cpu_alert_percent=0, mem_alert_percent=0, alert_sustain_seconds=0, last_report={},
                offline_after_seconds=60)
    base.update(srv)
    async with factory() as s:
        s.add(Server(**base))
        await s.commit()
    sent = []

    async def fake_send(cfg, text, parse_mode=None):
        sent.append(text)
        return []

    monkeypatch.setattr("app.alerts.send_alert", fake_send)
    return engine, factory, sent, Settings(alert_webhook="http://hook")


async def _tick(factory, cfg, at, report=None, seen=None, **fields):
    async with factory() as s:
        srv = (await s.execute(select(Server))).scalars().one()
        srv.last_seen = seen if seen is not None else at
        if report is not None:
            srv.last_report = report
        for k, v in fields.items():
            setattr(srv, k, v)
        await s.commit()
    await collector.evaluate_servers(factory, cfg, at)


async def _srv(factory) -> Server:
    async with factory() as s:
        return (await s.execute(select(Server))).scalars().one()


def _of(sent, kind, recovery=None):
    return [m for m in sent if getattr(m, "kind", "") == kind
            and (recovery is None or bool(getattr(m, "recovery", False)) == recovery)]


def _kube(t, up, **kube):
    return {"clock_unix": int(t.timestamp()), "uptime_seconds": up, "kube": {"access": True, **kube}}


# 1. "связь снова стабильна" при лежащей ноде

async def test_flapping_node_that_stays_down_is_down_not_stable(tmp_path, monkeypatch):
    engine, factory, sent, cfg = await _env(tmp_path, monkeypatch)
    t = T0
    await _tick(factory, cfg, t)
    for i in range(7):  # лег, встал, лег, встал, лег, встал, лег: серия мигания
        t += timedelta(minutes=1)
        await _tick(factory, cfg, t, seen=(t - timedelta(hours=1)) if i % 2 == 0 else t)
    assert any("связь нестабильна" in full_text(m) for m in _of(sent, "offline", False))
    for _ in range(60):  # и лежит час
        t += timedelta(minutes=1)
        await _tick(factory, cfg, t, seen=t - timedelta(hours=2))
    assert not any("связь снова стабильна" in full_text(m) for m in sent)
    last = _of(sent, "offline")[-1]
    assert not last.recovery and "нестабильна" not in full_text(last), [full_text(m) for m in sent]
    assert (await _srv(factory)).alert_state.get("offline_said")
    await engine.dispose()


async def test_flap_calm_counts_from_the_last_switch(tmp_path, monkeypatch):
    """Серия идет дольше 30 минут от начала: "стабильна" - через 30 минут после последнего обрыва"""
    engine, factory, sent, cfg = await _env(tmp_path, monkeypatch)
    t = T0
    await _tick(factory, cfg, t)
    downs = {1, 3, 5, 7, 20, 40}
    for minute in range(1, 61):
        t = T0 + timedelta(minutes=minute)
        await _tick(factory, cfg, t, seen=(t - timedelta(hours=1)) if minute in downs else t)
    stable = [m for m in sent if "связь снова стабильна" in full_text(m)]
    assert stable == [], "серия еще шла"
    for minute in range(61, 76):
        t = T0 + timedelta(minutes=minute)
        await _tick(factory, cfg, t)
    assert len([m for m in sent if "связь снова стабильна" in full_text(m)]) == 1
    await engine.dispose()


# 2. выдержки на тиках дольше 120 с

@pytest.mark.parametrize("step_s", [60, 150])
async def test_cpu_recovers_on_slow_ticks(tmp_path, monkeypatch, step_s):
    engine, factory, sent, cfg = await _env(tmp_path, monkeypatch, cpu_alert_percent=80, alert_sustain_seconds=60)
    t, up = T0, 100000

    def rep(cpu):
        return {"clock_unix": int(t.timestamp()), "uptime_seconds": up, "cpu_percent": cpu}

    for _ in range(5):
        t += timedelta(seconds=step_s)
        up += step_s
        await _tick(factory, cfg, t, rep(97))
    for _ in range(40):
        t += timedelta(seconds=step_s)
        up += step_s
        await _tick(factory, cfg, t, rep(5))
    assert len(_of(sent, "cpu", False)) == 1
    assert len(_of(sent, "cpu", True)) == 1, f"нет отбоя CPU при тике {step_s} с"
    await engine.dispose()


def test_report_gap_follows_the_usual_tick():
    class Factory:
        pass

    key = Factory()
    assert collector._report_gap(key, T0) == 120  # первый тик процесса: обычная мерка
    assert collector._report_gap(key, T0 + timedelta(seconds=150)) == 120  # период еще не известен
    assert collector._report_gap(key, T0 + timedelta(seconds=300)) == 210
    # планировщик встал на час: разрыв - не наблюдение
    assert collector._report_gap(key, T0 + timedelta(hours=1, seconds=300)) == 210
    # час попал в последние разрывы: мерка не дальше потолка
    t = T0 + timedelta(hours=1, seconds=450)
    assert collector._report_gap(key, t) == collector._TICK_GAP_CAP
    for _ in range(collector._TICK_GAP_N):  # час ушел из последних разрывов
        t += timedelta(seconds=150)
        collector._report_gap(key, t)
    assert collector._report_gap(key, t + timedelta(seconds=150)) == 210


async def test_cpu_recovers_on_uneven_ticks(tmp_path, monkeypatch):
    """Тик то 150, то 270 с: мерка по прошлому разрыву делала каждый длинный тик разрывом, и
    выдержка отбоя CPU начиналась заново"""
    engine, factory, sent, cfg = await _env(tmp_path, monkeypatch, cpu_alert_percent=80, alert_sustain_seconds=300)
    t, up = T0, 100000
    for i in range(40):
        step = 150 if i % 2 else 270
        t += timedelta(seconds=step)
        up += step
        cpu = 97 if i < 10 else 5
        await _tick(factory, cfg, t, {"clock_unix": int(t.timestamp()), "uptime_seconds": up, "cpu_percent": cpu})
    assert len(_of(sent, "cpu", False)) == 1
    assert len(_of(sent, "cpu", True)) == 1, "нет отбоя CPU при неровном тике"
    await engine.dispose()


# 3. новая беда того же вида после отбоя

@pytest.mark.calm
def test_unnamed_repeat_after_recovery_is_news():
    was = {"ts": T0.isoformat(), "first": T0.isoformat(), "lvl": 1, "sig": []}
    later = T0 + timedelta(hours=1)
    # у видов о многом (дампы, сеть, SSH) пустой перечень - не "то же самое"
    for kind in ("backup_dump", "net_health", "ssh_risk"):
        assert collector._again_of({f"{kind}_was": was}, kind, 1, [], later) is None, kind
    # CPU и память - об одном на сервер: повтор той же волны
    assert collector._again_of({"cpu_was": was}, "cpu", 1, [], later) == was
    # коннекты СУБД, GRE до панели, место под дампы - тоже об одном на сервер
    for kind in ("db_conn", "gre_down", "backup_dump_space"):
        assert collector._again_of({f"{kind}_was": was}, kind, 1, [], later) == was, kind


def _pods(*names):
    return [{"ns": "shop-stage", "name": n, "owner": "Deployment", "ctrl": n.rsplit("-", 2)[0],
             "phase": "Running", "ready": False, "reason": "CrashLoopBackOff"} for n in names]


async def _kube_ticks(factory, cfg, t, up, minutes, step=1, **kube):
    for _ in range(0, minutes, step):
        t += timedelta(minutes=step)
        up += 60 * step
        await _tick(factory, cfg, t, _kube(t, up, **kube))
    return t, up


@pytest.mark.calm
async def test_other_pod_after_recovery_is_news(tmp_path, monkeypatch):
    engine, factory, sent, cfg = await _env(tmp_path, monkeypatch)
    t, up = T0, 100000
    t, up = await _kube_ticks(factory, cfg, t, up, 3, pods=_pods("orders-api-5d9f7-x1"), pods_complete=True)
    t, up = await _kube_ticks(factory, cfg, t, up, 60, pods=[], pods_complete=True)
    assert len(_of(sent, "kube_pod")) == 2  # алерт и отбой
    t, up = await _kube_ticks(factory, cfg, t, up, 60, pods=_pods("billing-worker-7c4b2-y2"), pods_complete=True)
    fires = _of(sent, "kube_pod", False)
    assert len(fires) == 2 and "billing-worker" in str(fires[1])
    await engine.dispose()


# 4. новый объект в открытом алерте

async def test_second_pod_in_open_alert_is_news(tmp_path, monkeypatch):
    engine, factory, sent, cfg = await _env(tmp_path, monkeypatch)
    t, up = T0, 100000
    t, up = await _kube_ticks(factory, cfg, t, up, 3, pods=_pods("orders-api-5d9f7-x1"), pods_complete=True)
    # через 10 минут после сообщения - та же история (общий сбой роняет поды по очереди): пока молча
    t, up = await _kube_ticks(factory, cfg, t, up, 10, pods=_pods("orders-api-5d9f7-x1"), pods_complete=True)
    both = _pods("orders-api-5d9f7-x1", "payments-api-6c8d1-z3")
    t, up = await _kube_ticks(factory, cfg, t, up, 3, pods=both, pods_complete=True)
    assert len(_of(sent, "kube_pod", False)) == 1
    # окно истории прошло, а второй под так и лежит: о нем все-таки говорим
    t, up = await _kube_ticks(factory, cfg, t, up, 60, step=10, pods=both, pods_complete=True)
    fires = _of(sent, "kube_pod", False)
    assert len(fires) == 2, [str(m) for m in fires]
    assert "payments-api" in str(fires[1]) and "и еще 1, о них уже сообщали" in full_text(fires[1])
    # через 2 ч - третий тоже новость
    t, up = await _kube_ticks(factory, cfg, t, up, 120, step=10, pods=both, pods_complete=True)
    t, up = await _kube_ticks(factory, cfg, t, up, 3,
                              pods=both + _pods("billing-worker-7c4b2-y2"), pods_complete=True)
    fires = _of(sent, "kube_pod", False)
    assert len(fires) == 3, [str(m) for m in fires]
    assert "billing-worker" in str(fires[2]) and "orders-api" not in str(fires[2])
    assert "и еще 2, о них уже сообщали" in full_text(fires[2])
    await engine.dispose()


async def test_new_pod_in_open_alert_waits_its_hold(tmp_path, monkeypatch):
    """Новый под при открытом алерте - новость, только когда продержался выдержку вида"""
    engine, factory, sent, cfg = await _env(tmp_path, monkeypatch, alert_sustain_seconds=300)
    t, up = T0, 100000
    t, up = await _kube_ticks(factory, cfg, t, up, 8, pods=_pods("orders-api-5d9f7-x1"), pods_complete=True)
    assert len(_of(sent, "kube_pod", False)) == 1
    t, up = await _kube_ticks(factory, cfg, t, up, 70, step=10, pods=_pods("orders-api-5d9f7-x1"), pods_complete=True)
    both = _pods("orders-api-5d9f7-x1", "payments-api-6c8d1-z3")
    t, up = await _kube_ticks(factory, cfg, t, up, 3, pods=both, pods_complete=True)
    assert len(_of(sent, "kube_pod", False)) == 1, "под в рестарте на пару минут - не новость"
    # мигнул и встал: про него ничего
    t, up = await _kube_ticks(factory, cfg, t, up, 10, pods=_pods("orders-api-5d9f7-x1"), pods_complete=True)
    assert len(_of(sent, "kube_pod", False)) == 1
    # лег снова и держится дольше выдержки
    t, up = await _kube_ticks(factory, cfg, t, up, 7, pods=both, pods_complete=True)
    fires = _of(sent, "kube_pod", False)
    assert len(fires) == 2 and "payments-api" in str(fires[1])
    await engine.dispose()


async def test_muted_pod_closes_quietly_after_its_calm(tmp_path, monkeypatch):
    """Под заглушили кнопкой: уровень держит выдержка отбоя, а sig - прежний, и закрытие тихое"""
    engine, factory, sent, cfg = await _env(tmp_path, monkeypatch)
    t, up = T0, 100000
    pods = _pods("orders-api-5d9f7-x1")
    t, up = await _kube_ticks(factory, cfg, t, up, 3, pods=pods, pods_complete=True)
    assert len(_of(sent, "kube_pod", False)) == 1
    async with factory() as s:
        srv = (await s.execute(select(Server))).scalars().one()
        srv.alert_mutes = [f"kube_pod:{collector.pod_item(pods[0])}"]
        await s.commit()
    t, up = await _kube_ticks(factory, cfg, t, up, 30, pods=pods, pods_complete=True)
    assert _of(sent, "kube_pod", True) == []
    assert not (await _srv(factory)).alert_state.get("kube_pod")
    await engine.dispose()


async def test_second_node_in_open_alert_is_news(tmp_path, monkeypatch):
    engine, factory, sent, cfg = await _env(tmp_path, monkeypatch)
    t, up = T0, 100000
    w1 = {"name": "worker-1", "ready": False}
    w2 = {"name": "worker-2", "ready": True, "pressure": ["DiskPressure"]}
    t, up = await _kube_ticks(factory, cfg, t, up, 3, nodes=[w1])
    t, up = await _kube_ticks(factory, cfg, t, up, 70, step=10, nodes=[w1])
    t, up = await _kube_ticks(factory, cfg, t, up, 5, nodes=[w1, w2])
    fires = _of(sent, "kube_node", False)
    assert len(fires) == 2 and "worker-2" in full_text(fires[1]).split("о них")[0]
    assert "worker-1" not in full_text(fires[1])
    await engine.dispose()


def _dump_cj(name, ts):
    last = {"job": f"{name}-29879100", "st": "failed", "reason": "BackoffLimitExceeded", "pr": "Error", "x": 1}
    return {"ns": "shop-stage", "name": name, "image": "registry.example/postgres:16", "schedule": "0 3 * * *",
            "last_schedule": ts - 3600, "last_success": ts - 30 * 3600, "last": last}


async def test_second_dump_cronjob_in_open_alert_is_news(tmp_path, monkeypatch):
    engine, factory, sent, cfg = await _env(tmp_path, monkeypatch)
    t, up = T0, 100000
    for minute, names in ((1, ["pg-dump-orders"]), (2, ["pg-dump-orders"]),
                          (120, ["pg-dump-orders", "pg-dump-billing"]), (121, ["pg-dump-orders", "pg-dump-billing"])):
        t = T0 + timedelta(minutes=minute)
        await _tick(factory, cfg, t, _kube(t, up + minute * 60, pods=[], cronjobs=[_dump_cj(n, t.timestamp()) for n in names]))
    fires = _of(sent, "backup_cron", False)
    assert len(fires) == 2
    assert "pg-dump-billing" in str(fires[1]) and "pg-dump-orders" not in str(fires[1])
    await engine.dispose()


async def test_new_spinning_group_in_open_alert_is_news(tmp_path, monkeypatch):
    engine, factory, sent, cfg = await _env(tmp_path, monkeypatch)
    a = {"comm": "render-worker", "spin": 4, "cpu": 400, "spin_age": 7200, "kind": "unit", "owner": "render.service"}
    b = {"comm": "thumb-worker", "spin": 3, "cpu": 300, "spin_age": 3600, "kind": "unit", "owner": "thumbs.service"}
    for minute, groups in ((1, [a]), (2, [a]), (3, [a, b]), (4, [a, b])):
        t = T0 + timedelta(minutes=minute)
        await _tick(factory, cfg, t, {"clock_unix": int(t.timestamp()), "uptime_seconds": 100000 + minute * 60,
                                      "cpu_groups": groups})
    fires = _of(sent, "cpu_spin", False)
    assert len(fires) == 2 and "thumb-worker" in str(fires[1]) and "render-worker" not in str(fires[1])
    assert "render.service" not in str(fires[1]), "владелец в новости - от новой группы"
    await engine.dispose()


async def test_open_alert_before_update_does_not_retell_pods(tmp_path, monkeypatch):
    """Алерт о подах открыт до обновления (перечня нет): первый тик молчит"""
    engine, factory, sent, cfg = await _env(tmp_path, monkeypatch, alert_state={"kube_pod": 1})
    t, up = T0, 100000
    await _kube_ticks(factory, cfg, t, up, 3, pods=_pods("orders-api-5d9f7-x1", "billing-worker-7c4b2-y2"),
                      pods_complete=True)
    assert _of(sent, "kube_pod") == []
    pods = _pods("orders-api-5d9f7-x1", "billing-worker-7c4b2-y2")
    assert (await _srv(factory)).alert_state["kube_pod_told"] == sorted(collector.pod_item(p) for p in pods)
    await engine.dispose()


# 5. второй прокси с docker-сокетом

async def test_second_docker_sock_proxy_is_news(tmp_path, monkeypatch):
    engine, factory, sent, cfg = await _env(tmp_path, monkeypatch)
    a = {"name": "edge-proxy-1", "image": "registry.example/caddy-docker-proxy:2.10", "state": "running", "binds": SOCK}
    b = {"name": "edge-traefik", "image": "traefik:v3", "state": "running", "binds": SOCK}
    for minute, cs in enumerate(([a], [a], [a, b], [a, b], [a, b]), start=1):
        t = T0 + timedelta(minutes=minute)
        await _tick(factory, cfg, t, {"clock_unix": int(t.timestamp()), "uptime_seconds": 100000 + minute * 60,
                                      "docker": {"present": True, "access": True, "containers": cs}})
    fires = _of(sent, "docker_sock", False)
    assert len(fires) == 2 and "edge-traefik" in str(fires[1])
    await engine.dispose()


# 6. хранилище бэкап-сервера отмонтировано

# блок backup_server так, как его шлет агент: без repos, когда их не видно (omitempty). Агент до 2.78
# storage_unavailable helper'а не передавал, 2.78 передает
_BSRV = {"present": True, "running": False, "helper_version": 41, "port": 64100, "data_dir": "/srv/restic"}


@pytest.mark.parametrize("flag", [{}, {"storage_unavailable": True}], ids=["agent_2_77", "agent_2_78"])
@pytest.mark.parametrize("seen", [{}, {"bsrv_repos_n": 2}])
async def test_unmounted_backup_storage_is_not_a_recovery(tmp_path, monkeypatch, seen, flag):
    state = {"backup_checks": {"repos": ["web-a"], "ts": 1}, "backup_prunes": {"repos": ["web-a"], "ts": 1},
             "prune_fail": {"web-b": 1.0}, "backup_repos": {"repos": ["web-a"], "ts": 1}, "rotation_stale": 1,
             **seen}
    engine, factory, sent, cfg = await _env(tmp_path, monkeypatch, alert_state=state)
    for minute in (1, 2, 3):
        t = T0 + timedelta(minutes=minute)
        await _tick(factory, cfg, t, {"clock_unix": int(t.timestamp()), "uptime_seconds": 100000 + minute * 60,
                                      "backup_server": {**_BSRV, **flag}})
    assert [m for m in sent if getattr(m, "recovery", False)] == []
    st = (await _srv(factory)).alert_state
    assert st["prune_fail"] == {"web-b": 1.0} and st["backup_checks"]["repos"] == ["web-a"]
    assert st["backup_repos"]["repos"] == ["web-a"] and st["rotation_stale"] == 1
    await engine.dispose()


async def test_all_repositories_deleted_closes_the_repo_alerts(tmp_path, monkeypatch):
    """Репозитории удалили все: helper после пустого отчета снова пишет свой блок (хранилище он
    прочел) - это не отмонтированное хранилище, алерты по репозиториям закрываются"""
    state = {"backup_checks": {"repos": ["web-a"], "ts": 1}, "backup_repos": {"repos": ["web-a"], "ts": 1},
             "bsrv_repos_n": 2}
    engine, factory, sent, cfg = await _env(tmp_path, monkeypatch, alert_state=state)
    old_block = int((T0 - timedelta(days=2)).timestamp())
    for minute, ts in ((1, old_block), (2, old_block), (3, None), (4, None)):
        t = T0 + timedelta(minutes=minute)
        block = {"v": 1, "ts": ts or int(t.timestamp()), "repos": {}}
        await _tick(factory, cfg, t, {"clock_unix": int(t.timestamp()), "uptime_seconds": 100000 + minute * 60,
                                      "backup_server": dict(_BSRV), "extras": {"backup-server": block}})
        if minute == 2:
            assert [m for m in sent if getattr(m, "recovery", False)] == [], "блок старый: хранилище не прочитано"
    assert len(_of(sent, "backup_repo", True)) == 1 and len(_of(sent, "backup_check", True)) == 1
    st = (await _srv(factory)).alert_state
    assert not (st.get("backup_repos") or {}).get("repos") and not st.get("bsrv_repos_n")
    await engine.dispose()


async def test_backup_repo_goes_stale_when_the_helper_block_is_stale(tmp_path, monkeypatch):
    """Helper бэкап-сервера умер (его блок extras устарел), а репозиторий давно без бэкапов: "устарел"
    приходит, как и раньше"""
    engine, factory, sent, cfg = await _env(tmp_path, monkeypatch)
    for minute in (1, 2):
        t = T0 + timedelta(minutes=minute)
        repo = {"name": "web-a", "valid": True, "size_bytes": 10 << 30, "snapshots": 40,
                "last_activity": int((t - timedelta(days=5)).timestamp())}
        await _tick(factory, cfg, t, {
            "clock_unix": int(t.timestamp()), "uptime_seconds": 100000 + minute * 60,
            "backup_server": {**_BSRV, "running": True, "repos": [repo]},
            "extras": {"backup-server": {"v": 1, "ts": int((t - timedelta(days=2)).timestamp()), "repos": {}}}})
    fires = _of(sent, "backup_repo", False)
    assert len(fires) == 1 and "web-a" in str(fires[0])
    assert (await _srv(factory)).alert_state.get("bsrv_repos_n") == 1
    await engine.dispose()


# 7. сверка после окна обслуживания

async def test_maintenance_verify_counts_problems_still_in_their_hold(tmp_path, monkeypatch):
    engine, factory, sent, cfg = await _env(tmp_path, monkeypatch,
                                            alert_state={"cpu_since": (T0 - timedelta(minutes=4)).isoformat()})
    async with factory() as s:
        s.add(MaintenanceWindow(title="kernel update", server_ids=[1], starts_at=T0 - timedelta(hours=1),
                                ends_at=T0 - timedelta(minutes=6), repeat=""))
        await s.commit()
    out = []

    async def fake_dispatch(cfg, can_send, texts, threshold, **kw):
        out.extend(texts)
        return True

    monkeypatch.setattr("app.alerts.dispatch", fake_dispatch)
    await collector.maintenance_tick(factory, cfg, T0)
    assert len(out) == 1 and "не все вернулось" in str(out[0]) and "CPU" in str(out[0])
    await engine.dispose()


async def test_maintenance_verify_skips_muted_and_disabled_kinds(tmp_path, monkeypatch):
    """Ждут выдержки заглушенный (мьют, снуз кнопкой), известная проблема и вид с выключенным
    правилом: алерта по ним не будет, и в сверке их нет"""
    since = (T0 - timedelta(minutes=4)).isoformat()
    state = {f"{k}_since": since for k in ("cpu", "mem", "disk", "temp", "conntrack")}
    engine, factory, sent, cfg = await _env(
        tmp_path, monkeypatch, alert_state=state, alert_mutes=["cpu"],
        alert_snoozes={"disk": (T0 + timedelta(hours=3)).isoformat()},
        known_issues={"mem": {"at": (T0 - timedelta(days=1)).isoformat(), "level": 2}})
    async with factory() as s:
        rules = await settings_store.get_server_alert_rules(s)
        rules["temp"] = {**rules["temp"], "enabled": False}
        await settings_store.set_server_alert_rules(s, rules)
        s.add(MaintenanceWindow(title="kernel update", server_ids=[1], starts_at=T0 - timedelta(hours=1),
                                ends_at=T0 - timedelta(minutes=6), repeat=""))
        await s.commit()
    out = []

    async def fake_dispatch(cfg, can_send, texts, threshold, **kw):
        out.extend(texts)
        return True

    monkeypatch.setattr("app.alerts.dispatch", fake_dispatch)
    await collector.maintenance_tick(factory, cfg, T0)
    text = str(out[0])
    assert len(out) == 1 and "Conntrack" in text
    for kind in ("cpu", "mem", "disk", "temp"):
        assert settings_store.SERVER_ALERT_KINDS[kind][0] not in text, kind
    await engine.dispose()


async def test_since_of_a_kind_gone_from_conditions_is_cleared(tmp_path, monkeypatch):
    """GRE выключили, пока ждала выдержка gre_down: ее начало больше ничье, когда вида нет дольше
    часа. Сверка после окна такое начало уже не считает"""
    engine, factory, sent, cfg = await _env(
        tmp_path, monkeypatch, alert_state={"gre_down_since": (T0 - timedelta(days=3)).isoformat()})
    t = T0 + timedelta(minutes=1)
    await _tick(factory, cfg, t, {"clock_unix": int(t.timestamp()), "uptime_seconds": 100000})
    srv = await _srv(factory)
    assert srv.alert_state.get("gre_down_since"), "один тик без вида - еще не повод"
    assert not collector._would_alert(srv, "gre_down", {}, T0 + timedelta(hours=2))
    t = T0 + timedelta(minutes=70)
    await _tick(factory, cfg, t, {"clock_unix": int(t.timestamp()), "uptime_seconds": 104140})
    st = (await _srv(factory)).alert_state
    assert not st.get("gre_down_since") and not st.get("since_gone")
    await engine.dispose()


async def test_short_source_outage_keeps_the_hold(tmp_path, monkeypatch):
    """kube API ответил 403 на один отчет из десяти: выдержка kube_pod (900 с) не начинается заново"""
    engine, factory, sent, cfg = await _env(tmp_path, monkeypatch, alert_sustain_seconds=900)
    t, up = T0, 100000
    for i in range(60):
        t += timedelta(minutes=1)
        up += 60
        if i % 10 == 9:
            rep = {"clock_unix": int(t.timestamp()), "uptime_seconds": up, "kube": {"present": True, "access": False}}
        else:
            rep = _kube(t, up, pods=_pods("orders-api-5d9f7-x1"), pods_complete=True)
        await _tick(factory, cfg, t, rep)
    assert len(_of(sent, "kube_pod", False)) == 1
    await engine.dispose()


# 8. пропавшее поле cronjobs или nodes

def _cron_cj(name, ts):
    last = {"job": f"{name}-29879100", "st": "failed", "reason": "BackoffLimitExceeded", "pr": "Error", "x": 1}
    return {"ns": "shop-stage", "name": name, "image": "registry.example/app:1", "schedule": "0 3 * * *",
            "last_schedule": ts - 3600, "last_success": ts - 30 * 3600, "last": last}


async def test_missing_nodes_field_is_not_a_recovery(tmp_path, monkeypatch):
    engine, factory, sent, cfg = await _env(tmp_path, monkeypatch)
    w1 = {"name": "worker-1", "ready": False}
    for minute in (1, 2):
        t = T0 + timedelta(minutes=minute)
        await _tick(factory, cfg, t, _kube(t, 100000 + minute * 60, pods=[], nodes=[w1]))
    assert len(_of(sent, "kube_node", False)) == 1
    for minute in range(3, 10):  # 403 или таймаут: агент не прислал ноды (у кластера нода есть всегда)
        t = T0 + timedelta(minutes=minute)
        await _tick(factory, cfg, t, _kube(t, 100000 + minute * 60, pods=[]))
    assert [m for m in sent if getattr(m, "recovery", False)] == []
    assert (await _srv(factory)).alert_state["kube_node"]
    await engine.dispose()


async def test_deleted_last_cronjob_closes_its_alerts(tmp_path, monkeypatch):
    """Удалили последний CronJob: агент не шлет поле cronjobs (omitempty). Агент до 2.78 без признака
    cronjobs_complete: как раньше, без поля - пусто (2.78 - test_kube_list_completeness)"""
    engine, factory, sent, cfg = await _env(tmp_path, monkeypatch)
    for minute in (1, 2):
        t = T0 + timedelta(minutes=minute)
        await _tick(factory, cfg, t, _kube(t, 100000 + minute * 60, pods=[], cronjobs=[
            _cron_cj("nightly-report", t.timestamp()), _dump_cj("pg-dump-orders", t.timestamp())]))
    assert len(_of(sent, "kube_cron", False)) == 1 and len(_of(sent, "backup_cron", False)) == 1
    for minute in range(3, 8):
        t = T0 + timedelta(minutes=minute)
        await _tick(factory, cfg, t, _kube(t, 100000 + minute * 60, pods=[]))
    assert len(_of(sent, "kube_cron", True)) == 1 and len(_of(sent, "backup_cron", True)) == 1
    st = (await _srv(factory)).alert_state
    assert not st.get("kube_cron") and not st.get("backup_cron")
    await engine.dispose()


# 9. снуз и окно обслуживания: отбой как в основном цикле

@pytest.mark.calm
async def test_snoozed_server_waits_the_settle_and_closes_muted_quietly(tmp_path, monkeypatch):
    engine, factory, sent, cfg = await _env(tmp_path, monkeypatch)
    for minute in (1, 2):
        t = T0 + timedelta(minutes=minute)
        await _tick(factory, cfg, t, _kube(t, 100000 + minute * 60, pods=[],
                                           cronjobs=[_cron_cj("nightly-report", t.timestamp())]))
    assert len(_of(sent, "kube_cron", False)) == 1
    snooze = (T0 + timedelta(days=1)).isoformat()
    for minute in range(3, 25):  # сервер в снузе, CronJob заглушили поштучно
        t = T0 + timedelta(minutes=minute)
        await _tick(factory, cfg, t, _kube(t, 100000 + minute * 60, pods=[],
                                           cronjobs=[_cron_cj("nightly-report", t.timestamp())]),
                    snooze_until=datetime.fromisoformat(snooze),
                    alert_mutes=["kube_cron:shop-stage/nightly-report"])
    assert _of(sent, "kube_cron", True) == []
    assert not (await _srv(factory)).alert_state.get("kube_cron")
    async with factory() as s:
        ev = [e.text for e in (await s.execute(select(AlertEvent))).scalars() if e.kind == "kube_cron"]
    assert any("закрыто без отбоя" in e for e in ev), ev
    await engine.dispose()


# 10. застрявшая серия мигания метрики

async def test_metric_flap_series_that_got_stuck_high_alerts(tmp_path, monkeypatch):
    engine, factory, sent, cfg = await _env(tmp_path, monkeypatch, cpu_alert_percent=80)
    up = 100000
    for minute, cpu in enumerate((97, 5, 97, 5, 97), start=1):  # третий заход - серия, дальше молчим
        t = T0 + timedelta(minutes=minute)
        await _tick(factory, cfg, t, {"clock_unix": int(t.timestamp()), "uptime_seconds": up + minute * 60,
                                      "cpu_percent": cpu})
    assert any("ходит вокруг порога" in full_text(m) for m in _of(sent, "cpu", False))
    n = len(_of(sent, "cpu", False))
    for step in range(1, 16):  # и держится 7.5 ч: серия кончилась, а CPU высокий
        t = T0 + timedelta(minutes=5 + step * 30)
        await _tick(factory, cfg, t, {"clock_unix": int(t.timestamp()), "uptime_seconds": up + 300 + step * 1800,
                                      "cpu_percent": 97})
    fires = _of(sent, "cpu", False)
    assert len(fires) == n + 1 and "ходит вокруг порога" not in full_text(fires[-1])
    await engine.dispose()


async def test_stuck_flap_series_of_a_silent_node_is_not_a_recovery(tmp_path, monkeypatch):
    """Серия мигания CPU застряла высокой, и нода замолчала: "CPU снова в норме" было бы неправдой"""
    engine, factory, sent, cfg = await _env(tmp_path, monkeypatch, cpu_alert_percent=80)
    up = 100000
    for minute, cpu in enumerate((97, 5, 97, 5, 97), start=1):
        t = T0 + timedelta(minutes=minute)
        await _tick(factory, cfg, t, {"clock_unix": int(t.timestamp()), "uptime_seconds": up + minute * 60,
                                      "cpu_percent": cpu})
    assert any("ходит вокруг порога" in full_text(m) for m in _of(sent, "cpu", False))
    n = len(_of(sent, "cpu", True))  # отбои первых заходов, до серии
    last_seen = T0 + timedelta(minutes=5)
    for step in range(1, 45):  # нода молчит дольше окна серии (6 ч): отчет все тот же
        t = last_seen + timedelta(minutes=10 * step)
        await _tick(factory, cfg, t, seen=last_seen)
    assert len(_of(sent, "cpu", True)) == n, [full_text(m) for m in _of(sent, "cpu", True)]
    assert (await _srv(factory)).alert_state.get("cpu")
    await engine.dispose()


# 11. откат сервера при исключении

async def test_failed_server_does_not_apply_its_snooze_changes(tmp_path, monkeypatch):
    until = (T0 + timedelta(hours=2)).isoformat()
    engine, factory, sent, cfg = await _env(tmp_path, monkeypatch, alert_snoozes={"cpu": until},
                                            alert_mutes=[disk_mute.KEY])
    monkeypatch.setattr(collector, "mute_life", lambda *a, **k: ({}, {}, [("cpu", until, None, "")]))

    def boom(*_a, **_k):
        raise RuntimeError("synthetic failure after the snooze change")

    monkeypatch.setattr(collector.disk_mute, "step", boom)
    t = T0 + timedelta(minutes=1)
    await _tick(factory, cfg, t, {"clock_unix": int(t.timestamp()), "uptime_seconds": 100000})
    assert (await _srv(factory)).alert_snoozes == {"cpu": until}
    await engine.dispose()
