"""Kubernetes шире: ноды NotReady и под давлением, упавшие разовые Job, почему под не встает в
расписание. Данные - агент 2.26."""
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from app import collector
from app.alerts import full_text
from app.models import Server

NOW = datetime(2026, 10, 11, 12, 0, tzinfo=timezone.utc)


def _jobs(sent: list) -> list:
    """Алерты об упавших Job среди отправленного (по виду, а не по иконке)"""
    return [m for m in sent if getattr(m, "kind", "") == "kube_job"]


def _kube(**kw):
    base = {"present": True, "access": True,
            "nodes": [{"name": "cp1", "ready": True}, {"name": "w1", "ready": True}]}
    base.update(kw)
    return {"agent_version": "2.26", "kube": base}


def _srv(rep, state=None):
    return Server(id=1, name="k8s-a", token_hash="x", enabled=True, backup_not_required=True, last_seen=NOW,
                  offline_after_seconds=120, alert_sustain_seconds=900, last_report=rep,
                  alert_state=state or {}, alert_mutes=[], cpu_alert_percent=0, mem_alert_percent=0,
                  disk_warn_percent=0, disk_alert_percent=0, disk_crit_percent=0, temp_alert_c=0,
                  conntrack_alert_percent=0, disk_temp_alert_c=0, db_conn_alert_percent=0,
                  web_5xx_alert_percent=0, kube_expiry_warn_days=[])


def test_node_problems():
    assert collector.kube_node_problems(_kube()) == []
    rep = _kube(nodes=[{"name": "cp1", "ready": True}, {"name": "w1", "ready": False},
                       {"name": "w2", "ready": True, "pressure": ["DiskPressure", "PIDPressure"]}])
    assert collector.kube_node_problems(rep) == [
        "нода w1 не готова (NotReady)",
        "нода w2: мало места на диске (DiskPressure), кончаются PID (PIDPressure)",
    ]
    rep["kube"]["access"] = False
    assert collector.kube_node_problems(rep) == []


def test_node_alert_holds_and_routes_to_nodes_tab():
    rep = _kube(nodes=[{"name": "w1", "ready": False}])
    s = _srv(rep)
    lvl, ctx = collector._server_conditions(s, NOW)["kube_node"]
    assert lvl == 0 and ctx["since"] == NOW.isoformat()  # перезагрузка ноды - минуты, ждем
    assert not [p for p in collector.server_problems(s, NOW) if p["kind"] == "kube_node"]
    s.alert_state = {"kube_node_since": (NOW - timedelta(minutes=16)).isoformat()}
    lvl, ctx = collector._server_conditions(s, NOW)["kube_node"]
    assert lvl == 2 and ctx["detail"] == "нода w1 не готова (NotReady)"
    rows = [p for p in collector.server_problems(s, NOW) if p["kind"] == "kube_node"]
    assert [(p["level"], p["section"], p["sec"]) for p in rows] == [(2, "kuber", "nodes")]
    s.last_report = _kube()
    assert collector._server_conditions(s, NOW)["kube_node"][0] == 0


def test_failed_jobs_on_home_for_a_day():
    ts = int(NOW.timestamp())
    rep = _kube(failed_jobs=[{"ns": "shop", "name": "migrate-42", "ts": ts - 3600, "reason": "BackoffLimitExceeded"},
                             {"ns": "ops", "name": "old", "ts": ts - 3 * 86400, "reason": "DeadlineExceeded"}])
    rows = [p for p in collector.server_problems(_srv(rep), NOW) if p["kind"] == "kube_job"]
    assert [(p["level"], p["section"], p["sec"], p["text"]) for p in rows] == [
        (1, "kuber", "cron", "упал Job: shop/migrate-42 (BackoffLimitExceeded)")]


def test_pending_pod_says_why():
    pods = [{"ns": "web", "name": "api-1", "phase": "Pending", "owner": "ReplicaSet",
             "msg": "0/3 nodes are available: 3 Insufficient memory."}]
    assert collector.bad_pods_text(pods) == "web/api-1 (Pending: 0/3 nodes are available: 3 Insufficient memory.)"


# ------------------------------------------------- упавший разовый Job: выдержка и алерт

_HOLD = collector._KUBE_JOB_HOLD_S
_UP = 10 * 86400  # аптайм ноды в начале теста: прогрев после загрузки давно прошел
_NS = "demo-app-staging"


def _job(name: str, ts: float, ns: str = _NS) -> dict:
    return {"ns": ns, "name": name, "ts": int(ts), "reason": "BackoffLimitExceeded"}


def _key(j: dict) -> str:
    return f"{j['ns']}/{j['name']}@{j['ts']}"


def _rep(at: datetime, start: datetime, jobs=(), pods=None, up: int = _UP) -> dict:
    """Отчет кластера на момент at: часы и аптайм идут, как у живого агента (report_progress)."""
    rep = _kube(failed_jobs=list(jobs), **({"pods": pods} if pods else {}))
    rep.update(clock_unix=int(at.timestamp()), uptime_seconds=up + int((at - start).total_seconds()))
    return rep


async def _cluster(tmp_path, monkeypatch, now: datetime, **srv):
    """Панель с одним кластером и фейковой отправкой: (engine, factory, sent, cfg)."""
    from app.config import Settings
    from app.db import Base, create_engine_and_factory

    engine, factory = create_engine_and_factory(f"sqlite+aiosqlite:///{(tmp_path / 'k.db').as_posix()}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with factory() as s:
        s.add(Server(name="k8s-a", token_hash="x", enabled=True, backup_not_required=True, last_seen=now,
                     cpu_alert_percent=0, mem_alert_percent=0, last_report=_rep(now, now), **srv))
        await s.commit()
    sent: list[str] = []

    async def fake_send(cfg, text, parse_mode=None, **kw):
        sent.append(text)
        return []

    monkeypatch.setattr("app.alerts.send_alert", fake_send)
    return engine, factory, sent, Settings(alert_webhook="http://hook")


async def _tick(factory, cfg, at: datetime, rep: dict | None, **srv):
    """Тик планировщика: пришел отчет (rep=None - нода молчит), стадия логов Job, серверные алерты."""
    async with factory() as s:
        row = (await s.execute(select(Server))).scalars().one()
        if rep is not None:
            row.last_seen, row.last_report = at, rep
        for k, v in srv.items():
            setattr(row, k, v)
        await s.commit()
    await collector.request_job_logs(factory, at)
    await collector.evaluate_servers(factory, cfg, at)


async def _state(factory) -> dict:
    async with factory() as s:
        return dict((await s.execute(select(Server))).scalars().one().alert_state or {})


def test_job_hold_counts_only_observed_time():
    """Выдержка копит только наблюдаемое время: перерыв в отчетах ее не засчитывает и не сбрасывает."""
    t = NOW
    pend, ripe = collector.kube_job_hold(None, ["a"], None, t, True)
    assert pend == {"a": NOW.isoformat()} and ripe == []
    for _ in range(5):  # 5 минут свежих отчетов
        pend, ripe = collector.kube_job_hold(pend, ["a"], t.isoformat(), t + timedelta(minutes=1), True)
        t += timedelta(minutes=1)
    assert (t - datetime.fromisoformat(pend["a"])).total_seconds() == 300
    for _ in range(10):  # 10 минут нода молчит или отчет несвежий
        pend, ripe = collector.kube_job_hold(pend, ["a"], t.isoformat(), t + timedelta(minutes=1), False)
        t += timedelta(minutes=1)
        assert ripe == []
    # тиков не было 5 минут (сборщик стоял): в счет только report_progress.MAX_SAME_SECONDS
    pend, ripe = collector.kube_job_hold(pend, ["a"], t.isoformat(), t + timedelta(minutes=5), True)
    t += timedelta(minutes=5)
    assert (t - datetime.fromisoformat(pend["a"])).total_seconds() == 420 and ripe == []
    for _ in range(7):
        pend, ripe = collector.kube_job_hold(pend, ["a"], t.isoformat(), t + timedelta(minutes=1), True)
        t += timedelta(minutes=1)
    assert ripe == []
    pend, ripe = collector.kube_job_hold(pend, ["a", "b"], t.isoformat(), t + timedelta(minutes=1), True)
    assert ripe == ["a"] and pend["b"] == (t + timedelta(minutes=1)).isoformat()
    # пропавший из отчета уходит
    assert collector.kube_job_hold(pend, ["b"], t.isoformat(), t, True)[0] == {"b": pend["b"]}


def test_job_hold_ripens_on_slow_panel():
    """Тики реже report_progress.MAX_SAME_SECONDS (тяжелая панель): каждый засчитывается частично,
    но Job дозревает, а не ждет вечно."""
    step = timedelta(seconds=150)
    t = NOW
    pend, ripe = collector.kube_job_hold(None, ["a"], None, t, True)
    for n in range(1, 20):
        pend, ripe = collector.kube_job_hold(pend, ["a"], t.isoformat(), t + step, True)
        t += step
        if ripe:
            break
    assert ripe == ["a"] and n * 120 >= _HOLD > (n - 1) * 120


async def test_failed_job_event(tmp_path, monkeypatch):
    now = datetime.now(timezone.utc)
    ts = int(now.timestamp())
    old = {"ns": "ops", "name": "old", "ts": ts - 86400, "reason": "DeadlineExceeded"}
    engine, factory, sent, cfg = await _cluster(tmp_path, monkeypatch, now)
    await _tick(factory, cfg, now, _rep(now, now, [old]))
    assert not _jobs(sent)  # упавшее до знакомства - точка отсчета
    new = {"ns": "shop", "name": "migrate-42", "ts": ts, "reason": "BackoffLimitExceeded"}
    first = now + timedelta(seconds=30)
    # выдержка: пока Job висит упавшим меньше _KUBE_JOB_HOLD_S, в Telegram ничего
    for sec in range(0, _HOLD, 60):
        at = first + timedelta(seconds=sec)
        await _tick(factory, cfg, at, _rep(at, now, [old, new]))
    assert not _jobs(sent)
    st = await _state(factory)
    assert st["kube_jobs_pending"] == {_key(new): first.isoformat()} and _key(new) not in st["kube_jobs_seen"]
    # на главной упавший виден сразу: это факт, выдержка только у Telegram
    async with factory() as s:
        srv = (await s.execute(select(Server))).scalars().one()
        rows = [p["text"] for p in collector.server_problems(srv, first) if p["kind"] == "kube_job"]
    assert rows == ["упал Job: shop/migrate-42 (BackoffLimitExceeded)"]
    at = first + timedelta(seconds=_HOLD)
    await _tick(factory, cfg, at, _rep(at, now, [old, new]))
    jobs = _jobs(sent)
    assert len(jobs) == 1 and "упал Job: shop/migrate-42 (BackoffLimitExceeded)" in full_text(jobs[0]), sent
    # в чате: что случилось и какой Job, без "старого" ops/old
    assert jobs[0] == "🔴☸️ k8s-a\n<b>Упал Job</b>\nshop/migrate-42 (BackoffLimitExceeded)"
    st = await _state(factory)
    assert not st.get("kube_jobs_pending") and not st.get("kube_jobs_tick")
    assert sorted(st["kube_jobs_seen"]) == sorted([_key(old), _key(new)])
    await _tick(factory, cfg, at + timedelta(seconds=60), _rep(at + timedelta(seconds=60), now, [old, new]))
    assert len(_jobs(sent)) == 1
    await engine.dispose()


async def test_job_deleted_within_hold_is_quiet(tmp_path, monkeypatch):
    """Упал и удален через 5 минут (поправили и запустят заново): алерта нет, состояние чистое."""
    now = datetime.now(timezone.utc)
    engine, factory, sent, cfg = await _cluster(tmp_path, monkeypatch, now)
    await _tick(factory, cfg, now, _rep(now, now))
    job = _job("db-migrate", now.timestamp())
    for sec in range(30, 330, 60):
        at = now + timedelta(seconds=sec)
        await _tick(factory, cfg, at, _rep(at, now, [job]))
    assert (await _state(factory))["kube_jobs_pending"] == {_key(job): (now + timedelta(seconds=30)).isoformat()}
    for sec in range(330, 330 + 2 * _HOLD, 60):  # удален
        at = now + timedelta(seconds=sec)
        await _tick(factory, cfg, at, _rep(at, now))
    assert not _jobs(sent)
    st = await _state(factory)
    assert not st.get("kube_jobs_pending") and not st.get("kube_jobs_tick") and st["kube_jobs_seen"] == []
    await engine.dispose()


async def test_retry_series_is_quiet(tmp_path, monkeypatch):
    """Прогон переезда: db-migrate падает, его удаляют, правят и запускают -v2, -v3, -v4, каждый
    живет упавшим 3-5 минут. Ни одного алерта."""
    now = datetime.now(timezone.utc)
    engine, factory, sent, cfg = await _cluster(tmp_path, monkeypatch, now)
    await _tick(factory, cfg, now, _rep(now, now))
    at = now
    for name, minutes in (("db-migrate", 3), ("db-migrate-v2", 5), ("db-migrate-v3", 4),
                          ("db-migrate-v4", 5)):
        job = _job(name, at.timestamp())
        for _ in range(minutes):
            at += timedelta(minutes=1)
            await _tick(factory, cfg, at, _rep(at, now, [job]))
        assert list((await _state(factory))["kube_jobs_pending"]) == [_key(job)]
        at += timedelta(minutes=1)
        await _tick(factory, cfg, at, _rep(at, now))  # удалили, правят
    for _ in range(20):
        at += timedelta(minutes=1)
        await _tick(factory, cfg, at, _rep(at, now))
    assert not _jobs(sent)
    st = await _state(factory)
    assert not st.get("kube_jobs_pending") and not st.get("kube_jobs_tick") and st["kube_jobs_seen"] == []
    await engine.dispose()


async def test_jobs_ripe_together_go_in_one_message(tmp_path, monkeypatch):
    """Два Job дозрели в одном тике - одно сообщение; третий, который еще ждет, в него не входит."""
    now = datetime.now(timezone.utc)
    engine, factory, sent, cfg = await _cluster(tmp_path, monkeypatch, now)
    await _tick(factory, cfg, now, _rep(now, now))
    a, b = _job("backup-check", now.timestamp()), _job("db-migrate", now.timestamp())
    c = _job("qa-seed", now.timestamp() + 300)
    at = now
    while at < now + timedelta(seconds=300 + _HOLD):
        at += timedelta(minutes=1)
        await _tick(factory, cfg, at, _rep(at, now, [a, b] + ([c] if at >= now + timedelta(seconds=300) else [])))
        if at == now + timedelta(seconds=60 + _HOLD):
            jobs = _jobs(sent)
            assert len(jobs) == 1, sent
            full = full_text(jobs[0])
            assert f"упали Job: {_NS}/backup-check (BackoffLimitExceeded), {_NS}/db-migrate" in full
            assert "qa-seed" not in full
            st = await _state(factory)
            assert list(st["kube_jobs_pending"]) == [_key(c)]
            assert _key(a) in st["kube_jobs_seen"] and _key(b) in st["kube_jobs_seen"]
            assert _key(c) not in st["kube_jobs_seen"]
    jobs = _jobs(sent)
    assert len(jobs) == 2 and "упал Job: " + _NS + "/qa-seed" in full_text(jobs[1])
    assert "backup-check" not in full_text(jobs[1])
    await engine.dispose()


async def test_report_gap_does_not_count_toward_hold(tmp_path, monkeypatch):
    """Нода замолчала посреди выдержки: время без отчетов не засчитано, но и выдержка не сброшена."""
    now = datetime.now(timezone.utc)
    engine, factory, sent, cfg = await _cluster(tmp_path, monkeypatch, now)
    await _tick(factory, cfg, now, _rep(now, now))
    job = _job("db-migrate", now.timestamp())
    first = now + timedelta(minutes=1)
    at = first
    for _ in range(6):  # 5 минут видим упавшим
        await _tick(factory, cfg, at, _rep(at, now, [job]))
        at += timedelta(minutes=1)
    for _ in range(10):  # 10 минут отчетов нет
        await _tick(factory, cfg, at, None)
        at += timedelta(minutes=1)
    assert at > first + timedelta(seconds=_HOLD)
    assert not _jobs(sent)
    assert list((await _state(factory))["kube_jobs_pending"]) == [_key(job)]
    # снова на связи, дальше копится оставшееся. Последний отчет перед перерывом считался текущим
    # еще 2 минуты (offline_after_seconds и report_progress.MAX_SAME_SECONDS), и тик с первым отчетом
    # после перерыва засчитывает минуту до себя: в счет 5 + 2 + 1 минуты, а не все 15. Разрыв
    # report_progress здесь не помогает: на панели с тиками реже 2 минут он стоит на каждом тике
    back = at
    while at < back + timedelta(seconds=_HOLD - 300 - 120 - 60):
        await _tick(factory, cfg, at, _rep(at, now, [job]))
        at += timedelta(minutes=1)
    assert not _jobs(sent)
    await _tick(factory, cfg, at, _rep(at, now, [job]))
    assert len(_jobs(sent)) == 1
    await engine.dispose()


async def test_kind_snooze_freezes_hold(tmp_path, monkeypatch):
    """Вид заглушили посреди выдержки: ждущий Job не теряется, время снуза не засчитано, после
    снятия Job добирает остаток и алертит."""
    now = datetime.now(timezone.utc)
    engine, factory, sent, cfg = await _cluster(tmp_path, monkeypatch, now)
    await _tick(factory, cfg, now, _rep(now, now))
    job = _job("db-migrate", now.timestamp())
    first = now + timedelta(minutes=1)
    at = first
    for _ in range(6):  # 5 минут выдержки
        await _tick(factory, cfg, at, _rep(at, now, [job]))
        at += timedelta(minutes=1)
    for _ in range(20):  # вид заглушен
        await _tick(factory, cfg, at, _rep(at, now, [job]), alert_mutes=["kube_job"])
        at += timedelta(minutes=1)
    assert not _jobs(sent)
    assert list((await _state(factory))["kube_jobs_pending"]) == [_key(job)]
    back = at
    while at < back + timedelta(seconds=_HOLD - 360):
        await _tick(factory, cfg, at, _rep(at, now, [job]), alert_mutes=[])
        at += timedelta(minutes=1)
    assert not _jobs(sent)
    for _ in range(2):
        await _tick(factory, cfg, at, _rep(at, now, [job]), alert_mutes=[])
        at += timedelta(minutes=1)
    assert len(_jobs(sent)) == 1
    await engine.dispose()


async def test_job_logs_asked_for_every_waiting_job(tmp_path, monkeypatch):
    """Три Job упали разом: лог спрашивается у каждого, а не только у первых двух, пока они ждут
    выдержку (к ее концу пода может уже не быть)."""
    from app.models import KubeCommand

    now = datetime.now(timezone.utc)
    engine, factory, sent, cfg = await _cluster(tmp_path, monkeypatch, now)
    await _tick(factory, cfg, now, _rep(now, now))
    names = ("db-migrate", "backup-check", "seed-data")
    jobs = [_job(n, now.timestamp()) for n in names]
    pods = [{"ns": _NS, "name": f"{n}-x7k2p", "owner": "Job", "phase": "Failed", "reason": "Error"} for n in names]
    at = now
    for _ in range(3):
        at += timedelta(minutes=1)
        await _tick(factory, cfg, at, _rep(at, now, jobs, pods))
    async with factory() as s:
        asked = sorted(c.name for c in (await s.execute(select(KubeCommand))).scalars())
    assert asked == sorted(f"{n}-x7k2p" for n in names)
    await engine.dispose()


async def test_hold_survives_restart(tmp_path, monkeypatch):
    """Перезапуск бэкенда: ожидание из alert_state продолжает выдержку, лог пода запросится снова."""
    from app import job_logs
    from app.models import KubeCommand

    now = datetime.now(timezone.utc)
    engine, factory, sent, cfg = await _cluster(tmp_path, monkeypatch, now)
    await _tick(factory, cfg, now, _rep(now, now))
    job = _job("db-migrate", now.timestamp())
    pods = [{"ns": _NS, "name": "db-migrate-x7k2p", "owner": "Job", "phase": "Failed", "reason": "Error"}]
    first = now + timedelta(minutes=1)
    at = first
    for _ in range(10):
        await _tick(factory, cfg, at, _rep(at, now, [job], pods))
        at += timedelta(minutes=1)
    before = (await _state(factory))["kube_jobs_pending"]
    assert before == {_key(job): first.isoformat()}
    job_logs.reset()  # память планировщика пропала вместе с процессом
    at += timedelta(seconds=30)  # процесс поднимался
    while at < first + timedelta(seconds=_HOLD):
        await _tick(factory, cfg, at, _rep(at, now, [job], pods))
        async with factory() as s:
            for cmd in (await s.execute(select(KubeCommand).where(KubeCommand.status != "done"))).scalars():
                cmd.status, cmd.ok, cmd.result = "done", True, '2026-12-01T10:00:00Z relation "users" does not exist\n'
            await s.commit()
        at += timedelta(minutes=1)
    assert (await _state(factory))["kube_jobs_pending"] == before  # выдержка не сброшена
    assert not _jobs(sent)
    await _tick(factory, cfg, at, _rep(at, now, [job], pods))
    jobs = _jobs(sent)
    assert len(jobs) == 1
    assert ("↳ под db-migrate-x7k2p (Error), конец лога:\n<pre>relation &quot;users&quot; does not exist</pre>"
            in full_text(jobs[0]))
    async with factory() as s:
        assert len((await s.execute(select(KubeCommand))).scalars().all()) == 2  # до и после перезапуска
    await engine.dispose()


async def test_muted_warm_and_fixed_jobs_go_to_seen_quietly(tmp_path, monkeypatch):
    """Заглушенный поштучно, упавший на прогреве и упавший до отметки "починили" - молча в seen,
    без выдержки. Ждавший выдержку с до прогрева ждет дальше и алертит."""
    now = datetime.now(timezone.utc)
    engine, factory, sent, cfg = await _cluster(tmp_path, monkeypatch, now,
                                                alert_mutes=[f"kube_job:{_NS}/muted"])
    await _tick(factory, cfg, now, _rep(now, now))
    muted, waiting = _job("muted", now.timestamp()), _job("db-migrate", now.timestamp())
    at = now + timedelta(minutes=1)
    await _tick(factory, cfg, at, _rep(at, now, [muted, waiting]))
    st = await _state(factory)
    assert list(st["kube_jobs_pending"]) == [_key(waiting)] and st["kube_jobs_seen"] == [_key(muted)]
    boot = at + timedelta(minutes=5)
    while at < boot - timedelta(minutes=1):
        at += timedelta(minutes=1)
        await _tick(factory, cfg, at, _rep(at, now, [muted, waiting]))
    # нода перезагрузилась: прогрев; упавший на нем - загрузка
    warm = _job("warm-seed", boot.timestamp())
    at = boot
    while at < now + timedelta(minutes=1, seconds=_HOLD + 300):
        await _tick(factory, cfg, at, _rep(at, boot, [muted, waiting, warm], up=30))
        at += timedelta(minutes=1)
    st = await _state(factory)
    jobs = _jobs(sent)
    assert len(jobs) == 1 and "db-migrate" in full_text(jobs[0]), sent
    assert "warm-seed" not in full_text(jobs[0]) and "muted" not in full_text(jobs[0])
    assert sorted(st["kube_jobs_seen"]) == sorted(map(_key, (muted, waiting, warm))) and not st.get("kube_jobs_pending")
    # отметили "починили": упавший до отметки молча в seen, хотя ждал выдержку
    fixed = _job("backup-check", at.timestamp() - 60)
    await _tick(factory, cfg, at, _rep(at, boot, [fixed], up=30))
    assert list((await _state(factory))["kube_jobs_pending"]) == [_key(fixed)]
    at += timedelta(minutes=1)
    await _tick(factory, cfg, at, _rep(at, boot, [fixed], up=30),
                alert_fixed={"kube_job": {"at": at.isoformat(), "by": "admin", "text": ""}})
    st = await _state(factory)
    assert not st.get("kube_jobs_pending") and st["kube_jobs_seen"] == [_key(fixed)]
    for _ in range(16):
        at += timedelta(minutes=1)
        await _tick(factory, cfg, at, _rep(at, boot, [fixed], up=30))
    assert len(_jobs(sent)) == 1
    await engine.dispose()


def test_job_pod_and_log_tail():
    from app import job_logs

    rep = _kube(pods=[
        {"ns": "shop", "name": "migrate-42-x7k2p", "owner": "Job", "phase": "Failed", "reason": "Error"},
        {"ns": "shop", "name": "migrate-42-extra-ab3cd", "owner": "Job", "phase": "Failed"},  # другой Job
        {"ns": "ops", "name": "migrate-42-q1w2e", "owner": "Job", "phase": "Failed"},  # другой namespace
        {"ns": "shop", "name": "batch-0-k9m8n", "owner": "Job", "phase": "Succeeded"},  # индексный Job
    ])
    assert job_logs.find_pod(rep, {"ns": "shop", "name": "migrate-42"})["name"] == "migrate-42-x7k2p"
    assert job_logs.find_pod(rep, {"ns": "shop", "name": "batch"})["name"] == "batch-0-k9m8n"
    assert job_logs.find_pod(rep, {"ns": "shop", "name": "gone"}) is None
    raw = ("2026-10-16T11:15:58.123456789Z start\n\n"
           "2026-10-16T11:15:59.000000001Z \x1b[31mValueError: bad address\x1b[0m\n")
    assert job_logs.tail_text(raw) == "start\nValueError: bad address"
    long = "\n".join(f"line {i}" for i in range(100))
    assert job_logs.tail_text(long).splitlines() == [f"line {i}" for i in range(85, 100)]
    assert len(job_logs.tail_text(long, chars=30)) <= 30


async def test_failed_job_alert_carries_log(tmp_path, monkeypatch):
    """Алерт о Job приходит после выдержки уже с хвостом лога его пода: почему упал, видно в
    истории алертов и в панели. Лог просим с первой встречи: к концу выдержки пода может не быть.
    В чате лог не читается - там Job и причина одной строкой."""
    from app.models import KubeCommand

    now = datetime.now(timezone.utc)
    ts = int(now.timestamp())
    engine, factory, sent, cfg = await _cluster(tmp_path, monkeypatch, now)
    await _tick(factory, cfg, now, _rep(now, now))
    pods = [{"ns": "shop", "name": "migrate-42-x7k2p", "owner": "Job", "phase": "Failed", "reason": "Error"}]
    job = {"ns": "shop", "name": "migrate-42", "ts": ts, "reason": "BackoffLimitExceeded"}
    t1 = now + timedelta(seconds=30)
    async with factory() as s:
        srv = (await s.execute(select(Server))).scalars().one()
        srv.last_seen, srv.last_report = t1, _rep(t1, now, [job], pods)
        await s.commit()
    assert await collector.request_job_logs(factory, t1) == 1
    await collector.evaluate_servers(factory, cfg, t1)
    async with factory() as s:
        cmd = (await s.execute(select(KubeCommand))).scalars().one()
        assert (cmd.ns, cmd.name, cmd.action) == ("shop", "migrate-42-x7k2p", "logs")
        cmd.status, cmd.ok = "done", True
        cmd.result = "2026-10-16T11:15:58Z connecting\n2026-10-16T11:15:59Z ValueError: bad <address>\n"
        await s.commit()
    for sec in range(60, _HOLD, 60):
        at = t1 + timedelta(seconds=sec)
        await _tick(factory, cfg, at, _rep(at, now, [job], pods))
    assert not _jobs(sent)  # выдержка
    at = t1 + timedelta(seconds=_HOLD)
    assert await collector.request_job_logs(factory, at) == 0  # повторно не спрашиваем
    await _tick(factory, cfg, at, _rep(at, now, [job], pods))
    jobs = _jobs(sent)
    assert len(jobs) == 1, sent
    full = full_text(jobs[0])
    assert "упал Job: shop/migrate-42 (BackoffLimitExceeded)" in full
    assert "↳ под migrate-42-x7k2p (Error), конец лога:\n<pre>connecting\nValueError: bad &lt;address&gt;</pre>" in full
    # лог в чат не идет
    assert jobs[0] == "🔴☸️ k8s-a\n<b>Упал Job</b>\nshop/migrate-42 (BackoffLimitExceeded)"
    await _tick(factory, cfg, at + timedelta(seconds=60), _rep(at + timedelta(seconds=60), now, [job], pods))
    assert len(_jobs(sent)) == 1
    async with factory() as s:
        assert len((await s.execute(select(KubeCommand))).scalars().all()) == 1
    await engine.dispose()


async def test_failed_job_alert_does_not_wait_forever(tmp_path, monkeypatch):
    """Выдержка прошла, а лога нет (перезапуск планировщика забыл ответ): алерт ждет его до _WAIT,
    агент не ответил - уходит без лога, а не висит."""
    from app import job_logs

    now = datetime.now(timezone.utc)
    ts = int(now.timestamp())
    engine, factory, sent, cfg = await _cluster(tmp_path, monkeypatch, now)
    await _tick(factory, cfg, now, _rep(now, now))
    pods = [{"ns": "shop", "name": "migrate-42-x7k2p", "owner": "Job", "phase": "Failed"}]
    job = {"ns": "shop", "name": "migrate-42", "ts": ts, "reason": "BackoffLimitExceeded"}
    first = now + timedelta(seconds=30)
    for sec in range(0, _HOLD, 60):
        at = first + timedelta(seconds=sec)
        await _tick(factory, cfg, at, _rep(at, now, [job], pods))
    job_logs.reset()
    ripe = first + timedelta(seconds=_HOLD)
    for sec in (0, 30, 60):
        at = ripe + timedelta(seconds=sec)
        await _tick(factory, cfg, at, _rep(at, now, [job], pods))
    assert not _jobs(sent)  # ждем ответ агента
    late = ripe + timedelta(seconds=job_logs._WAIT + 1)
    await _tick(factory, cfg, late, _rep(late, now, [job], pods))
    jobs = _jobs(sent)
    assert len(jobs) == 1 and "<pre>" not in full_text(jobs[0])
    assert "упал Job: shop/migrate-42" in full_text(jobs[0])
    await engine.dispose()


def test_digest_drops_job_logs():
    from app import alerts

    m = "💥☸️ k8s-a - упал Job: shop/migrate-42\n↳ под migrate-42-x7k2p, конец лога:\n<pre>boom</pre>"
    d = alerts._digest([m] * 6)
    assert "<pre>" not in d and "boom" not in d and d.count("упал Job: shop/migrate-42") == 3
    assert len(d.splitlines()) == 4 and d.endswith('и еще 3')


def test_restarts_are_declined():
    """На проде в истории алертов было "CrashLoopBackOff, 7 рестарта"."""
    pods = [{"ns": "default", "name": f"api-{n}", "reason": "CrashLoopBackOff", "restarts": n} for n in (7, 21, 83)]
    assert collector.bad_pods_text(pods) == (
        "default/api-7 (CrashLoopBackOff, 7 рестартов), default/api-21 (CrashLoopBackOff, 21 рестарт), "
        "default/api-83 (CrashLoopBackOff, 83 рестарта)")
