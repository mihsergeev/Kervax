"""Удержанный снуз сервера не съедает новое: одна и та же жизнь у двух серверов, web-a без снуза и web-b под снузом,
который держит другая беда. О том, что случилось под удержанием, web-b говорит то же и тогда же, что web-a."""
from datetime import timedelta

import pytest
from sqlalchemy import select

from app import collector, mute_watch as mw
from app.models import AuditLog, NotificationEvent, Server
from test_alert_mode import T0, Node, node  # noqa: F401 - фикстура

pytestmark = [pytest.mark.pg, pytest.mark.calm]

REPOS = ("a", "b", "c")
A, B = 1, 2


class Twins(Node):
    """Один отчет на оба сервера. box - что сломано: {вид: имена}, у бэкап-сервера и кластера."""

    box: dict
    failed: dict  # когда упал Job, без записи - T0

    def report(self) -> dict:
        r, ts, box = super().report(), int(self.at.timestamp()), self.box
        names = [*REPOS, *(f"new-{x}" for x in sorted(box.get("backup_unmonitored", ())))]
        bad = {k: set(v) for k, v in box.items()}

        def hit(kind: str, name: str) -> bool:
            return name in bad.get(kind, ())
        r["backup_server"] = {"present": True, "repos": [{
            "name": x, "valid": not hit("backup_repo", x), "last_activity": ts - 3600, "snapshots": 5,
            "locked": hit("backup_lock", x), "lock_ts": ts - 3 * 86400 if hit("backup_lock", x) else 0,
            "keep_daily": 7, "oldest_snapshot": ts - (90 if hit("backup_rotation", x) else 3) * 86400,
            **({"snapshots": 20} if hit("backup_rotation", x) else {}),
            "rotation_ts": ts - 3600, "rotation_ok": 0 if hit("backup_prune", x) or hit("prune_failed", x) else 1,
            "rotation_removed": -1 if hit("backup_prune", x) else 1} for x in names]}
        r["extras"]["backup-server"] = {"v": 1, "ts": ts, "helper": "0.43", "repos": {
            x: {"check_ts": ts - 3600, "check_ok": 0 if hit("backup_check", x) else 1} for x in names}}
        r["extras"]["backup-mirror"] = {"v": 1, "ts": ts, "copies": [
            {"src": "store", "repo": x, "enabled": True, "last_ok": ts - 3600, "frozen": hit("backup_mirror", x)} for x in REPOS]}
        r["kube"] = {"access": True, "jobs_complete": True, "failed_jobs": [
            {"ns": "shop", "name": x, "ts": int(self.failed.get(x, T0).timestamp())} for x in sorted(bad.get("kube_job", ()))]}
        return r

    async def tick(self, minutes: int = 3, **fields) -> list[str]:
        """fields - только web-b."""
        self.at += timedelta(minutes=minutes)
        async with self.factory() as s:
            srv = await s.get(Server, B)
            srv.last_seen, srv.last_report = self.at, self.report()
            for k, v in fields.items():
                setattr(srv, k, v)
            await s.commit()
        self.at -= timedelta(minutes=minutes)
        return await super().tick(minutes)

    async def go(self, minutes: int) -> dict[int, list[tuple[int, str, str]]]:
        """Что сказано за это время о каждом: {сервер: [(минута, вид, начало или отбой)]}."""
        start, out = self.at, {A: [], B: []}
        async with self.factory() as s:
            last = max(await s.scalars(select(NotificationEvent.id)), default=0)
        for _ in range(minutes // 3):
            await self.tick()
            async with self.factory() as s:
                for e in await s.scalars(select(NotificationEvent).where(NotificationEvent.id > last).order_by(NotificationEvent.id)):
                    last, m = e.id, e.payload["message"]
                    out[m["notice"]["source_id"]].append((int((self.at - start).total_seconds() // 60), m["kind"],
                                                          "recovery" if e.phase == "recovery" else "fire"))
        return out

    async def held(self) -> bool:
        async with self.factory() as s:
            return mw.SERVER in ((await s.get(Server, B)).alert_state.get(mw.OVER) or {})

    async def why(self) -> list[str]:
        async with self.factory() as s:
            return [a.detail for a in await s.scalars(select(AuditLog))]

    async def hold(self, before=None) -> None:
        """Сутки снуза web-b кончились, и он держится сам. before - что случится под снузом до этого."""
        until = self.at + timedelta(hours=24)
        await self.tick(snooze_until=until)
        if before:
            before()
            await self.go(30)
        self.at = until - timedelta(minutes=16)
        out = await self.go(30)
        assert out[B] == [] and await self.held(), (out, await self.why())


@pytest.fixture
async def t(node):  # noqa: F811
    node.__class__, node.box, node.failed = Twins, {}, {}
    async with node.factory() as s:
        one = await s.get(Server, A)
        s.add(Server(id=B, token_hash="y", **{c.name: getattr(one, c.name) for c in Server.__table__.columns
                                              if c.name not in ("id", "token_hash", "name")}, name="web-b"))
        await s.commit()
    await node.go(6)
    return node


def _same(out: dict, late: int = 3) -> bool:
    """Одно и то же, не позже чем на тик."""
    a, b = (sorted(out[x], key=lambda m: (m[1], m[0])) for x in (A, B))
    return [x[1:] for x in a] == [x[1:] for x in b] and all(0 <= y[0] - x[0] <= late for x, y in zip(a, b))


KINDS = ["backup_repo", "backup_lock", "backup_check", "backup_prune", "backup_mirror", "backup_rotation",
         "backup_unmonitored", "kube_job"]
RECOVERS = [k for k in KINDS if k not in ("backup_unmonitored", "kube_job")]


@pytest.mark.parametrize("kind", KINDS)
async def test_first_trouble_of_a_backup_server_or_a_job_is_told(t, kind):
    t.raid = 1
    assert len((await t.go(15))[B]) == 1
    await t.hold()
    t.box[kind] = {"b"}
    out = await t.go(30)
    assert [x[1:] for x in out[A]] == [(kind, "fire")] and _same(out), (out, await t.why())
    assert not await t.held() and f"новое: {kind}:" in (await t.why())[-1]


@pytest.mark.parametrize("kind", ["backup_lock", "backup_mirror", "kube_job"])
async def test_one_more_of_the_same_is_told(t, kind):
    """Первый объявлен, под удержанием сломался второй."""
    t.box[kind], t.raid = {"b"}, 1
    assert kind in [x[1] for x in (await t.go(30))[B]]
    await t.hold()
    t.box[kind] = {"b", "c"}
    out = await t.go(30)
    assert [x[1:] for x in out[A]] == [(kind, "fire")] and _same(out), (out, await t.why())


async def test_repaired_repositories_break_again(t):
    """Починили под удержанием - отбой тогда же, снуз на месте. Сломалось снова - тревога."""
    t.raid = 1
    t.box.update({k: {"b"} for k in RECOVERS})
    assert {x[1] for x in (await t.go(15))[B]} == {"disk_health", *RECOVERS}
    await t.hold()
    t.box.clear()
    out = await t.go(30)
    assert sorted(x[1:] for x in out[A]) == sorted((k, "recovery") for k in RECOVERS) and _same(out, 0), (out, await t.why())
    async with t.factory() as s:
        over = (await s.get(Server, B)).alert_state[mw.OVER][mw.SERVER]
    assert {k: over["names"][k] for k in RECOVERS} == {k: [] for k in RECOVERS}
    t.box.update({k: {"b"} for k in RECOVERS})
    out = await t.go(15)
    assert sorted(x[1:] for x in out[A]) == sorted((k, "fire") for k in RECOVERS) and _same(out), (out, await t.why())


async def test_what_the_snooze_covered_from_the_start_does_not_end_it(t):
    """Сломалось под обычным снузом, до удержания: с этим снуз и продлили."""
    t.raid = 1
    await t.go(15)
    await t.hold(lambda: t.box.update({k: {"b"} for k in KINDS}))
    out = await t.go(60)
    assert out == {A: [], B: []} and await t.held(), (out, await t.why())


async def test_repaired_beside_an_untold_one_breaks_again(t):
    """Объявлен лок a, под снузом до удержания появился лок b. a сняли, через 7 часов он висит снова: о нем скажут,
    хотя b все это время ждал конца снуза."""
    t.box["backup_lock"], t.raid = {"a"}, 1
    await t.go(15)
    await t.hold(lambda: t.box.update(backup_lock={"a", "b"}))
    t.box["backup_lock"] = {"b"}
    assert (await t.go(7 * 60))[B] == [] and await t.held()
    t.box["backup_lock"] = {"a", "b"}
    out = await t.go(30)
    assert [x[1:] for x in out[B]] == [("backup_lock", "fire")], (out, await t.why())


async def test_failed_cleanup_waits_for_its_second_run(t, monkeypatch):
    """Упавшая чистка ждет следующего прогона и под удержанием, и отсчет у нее один: после снятия снуза он не
    начинается заново."""
    monkeypatch.setattr(collector, "_PRUNE_FAIL_HOLD", 2 * 3600)
    t.raid = 1
    await t.go(15)
    await t.hold()
    t.box["prune_failed"] = {"b"}
    out = await t.go(180)
    assert [x[1:] for x in out[A]] == [("backup_prune", "fire")] and _same(out), (out, await t.why())


async def test_update_from_a_version_that_did_not_remember_names(t):
    """Удержание начала версия, которая репозиториев и Job не помнила: они не новость, снуз держится."""
    t.raid = 1
    await t.go(15)

    def broken():
        t.box.update({k: {"b"} for k in KINDS})
    await t.hold(broken)
    async with t.factory() as s:
        srv = await s.get(Server, B)
        over = srv.alert_state[mw.OVER]
        srv.alert_state = {**srv.alert_state, mw.OVER: {mw.SERVER: {
            k: v for k, v in over[mw.SERVER].items() if k not in ("names", "new")}}}
        await s.commit()
    out = await t.go(120)
    assert out[B] == [] and await t.held(), (out, await t.why())
    t.box["backup_lock"] = {"b", "c"}
    out = await t.go(30)
    assert "backup_lock" in [x[1] for x in out[B]], (out, await t.why())


async def test_silent_helper_and_kinds_that_would_not_be_told_do_not_end_the_snooze(t):
    """Скрипт бэкап-сервера замолчал и вернулся, вид выключен или заглушен - без снуза не сказали бы ничего."""
    t.box["backup_check"], t.raid = {"b"}, 1
    await t.go(15)
    await t.hold()
    full = t.report

    def silent() -> dict:
        r = full()
        r["extras"].pop("backup-server")
        r["setup_versions"] = {"backupserver-setup": "0.43"}
        return r
    t.report = silent
    out = await t.go(60)
    t.report = full
    out = {k: v + out[k] for k, v in (await t.go(60)).items()}
    assert out[B] == [] and await t.held(), (out, await t.why())
    await t.tick(alert_mutes=["backup_lock"])
    t.box["backup_lock"] = {"c"}
    out = await t.go(60)
    assert out[B] == [] and await t.held(), (out, await t.why())


@pytest.mark.parametrize("broken,updated", [(True, False), (True, True), (False, True)],
                         ids=["new-hold", "after-update", "nothing-new"])
@pytest.mark.parametrize("kind", ["backup_repo", "backup_lock", "backup_check", "backup_prune", "kube_job"])
async def test_broken_after_a_hold_that_began_while_the_source_was_silent(t, kind, broken, updated):
    """Когда удержание начиналось (или панель обновили), бэкап-сервер и кластер молчали. Объявленное раньше
    снуз не снимает, а сломанное потом - снимает."""
    t.box[kind], t.raid = {"a"}, 1
    assert (kind, "fire") in [x[1:] for x in (await t.go(60))[B]]
    full, silent = t.report, {"on": not updated}

    def report() -> dict:
        r = full()
        if silent["on"]:
            r["extras"].pop("backup-server")
            r["setup_versions"] = {"backupserver-setup": "0.43"}
            r["kube"]["jobs_complete"] = False
        return r
    t.report = report
    await t.hold()
    if updated:
        silent["on"] = True
        async with t.factory() as s:
            st = (await s.get(Server, B)).alert_state
            over = {k: v for k, v in st[mw.OVER][mw.SERVER].items() if k not in ("names", "new")}
        await t.tick(alert_state={**st, mw.OVER: {mw.SERVER: over}})
    out = await t.go(30)
    if broken:
        t.box[kind] = {"a", "b"}
    more = await t.go(30)
    silent["on"] = False
    last = await t.go(60)
    # о замолчавшем скрипте у web-a сказали отдельно (agent_blind)
    out = {k: [x[1:] for x in out[k] + more[k] + last[k] if x[1] == kind] for k in out}
    why = [x for x in await t.why() if "стало хуже" in x]
    if broken:
        assert out == {A: [(kind, "fire")], B: [(kind, "fire")]}, (out, why)
        assert len(why) == 1 and why[0].endswith(("b)", "b))")) and "a," not in why[0], why
    else:
        assert out == {A: [], B: []} and await t.held(), (out, why)


@pytest.mark.parametrize("kind", ["backup_check", "backup_mirror"])
async def test_snooze_of_one_kind_ends_for_one_more_name(t, kind):
    """Снуз только на проверки или копии: b сломан до него, a - под ним. Под удержанием молчат оба, а c и
    починенный и сломанный снова a приходят, как без снуза."""
    async def held() -> bool:
        async with t.factory() as s:
            return kind in ((await s.get(Server, B)).alert_state.get(mw.OVER) or {})

    async def hold() -> None:
        until = t.at + timedelta(hours=24)
        await t.tick(alert_snoozes={kind: until.isoformat()})
        t.box[kind] = {"a", "b"}
        await t.go(30)
        t.at = until - timedelta(minutes=16)
        out = await t.go(60)
        assert out[B] == [] and await held(), (out, await t.why())
    t.box[kind] = {"b"}
    await t.go(15)
    await hold()
    t.box["kube_job"] = {"nightly"}  # другой вид под этим снузом идет как шел
    out = await t.go(60)
    assert [x[1:] for x in out[A]] == [("kube_job", "fire")] and _same(out, 0) and await held(), (out, await t.why())
    t.box[kind] = {"a", "b", "c"}
    out = await t.go(30)
    assert [x[1:] for x in out[A]] == [(kind, "fire")] and _same(out) and not await held(), (out, await t.why())
    t.box[kind] = set()
    out = await t.go(60)
    assert [x[1:] for x in out[A]] == [(kind, "recovery")] and _same(out), out


async def _hold_jobs(t) -> None:
    """Снуз web-b только на упавшие Job: a упал до него, b - под ним. Сутки кончились, снуз держится сам."""
    t.box["kube_job"] = {"a"}
    assert ("kube_job", "fire") in [x[1:] for x in (await t.go(60))[B]]
    until = t.at + timedelta(hours=24)
    await t.tick(alert_snoozes={"kube_job": until.isoformat()})
    t.at = until - timedelta(minutes=90)
    t.box["kube_job"], t.failed["b"] = {"a", "b"}, t.at
    out = await t.go(120)
    assert out[B] == [] and await _jobs_held(t), (out, await t.why())


async def _jobs_held(t) -> bool:
    async with t.factory() as s:
        return "kube_job" in ((await s.get(Server, B)).alert_state.get(mw.OVER) or {})


async def test_snooze_of_failed_jobs_ends_for_a_new_job(t):
    """Под удержанием молчат и a, и b, а впервые упавший c приходит один, как без снуза."""
    await _hold_jobs(t)
    t.box["kube_job"], t.failed["c"] = {"a", "b", "c"}, t.at
    out = await t.go(60)
    assert [x[1:] for x in out[A]] == [("kube_job", "fire")] and _same(out) and not await _jobs_held(t), (out, await t.why())
    assert (await t.why())[-1].endswith("стало хуже (новое: kube_job:shop/c)"), await t.why()
    async with t.factory() as s:
        said = [e.payload["message"] for e in await s.scalars(select(NotificationEvent).order_by(NotificationEvent.id))]
    text = [str(m) for m in said if m["notice"]["source_id"] == B][-1]
    assert "shop/c" in text and "shop/a" not in text and "shop/b" not in text, text
    assert (await t.go(120))[B] == []


async def test_nothing_new_keeps_the_snooze_of_failed_jobs(t):
    """Новых упавших нет - снуз держится, пока b видно в "Что сломано", и уходит молча."""
    await _hold_jobs(t)
    out = await t.go(120)
    assert out == {A: [], B: []} and await _jobs_held(t), (out, await t.why())
    t.at += timedelta(hours=22)
    assert (await t.go(60))[B] == [] and not await _jobs_held(t), await t.why()


@pytest.mark.parametrize("how", ["snooze", "forever", "service"])
async def test_muted_failed_jobs_stay_silent(t, how):
    """Обычный снуз, а поверх удержания - насовсем и заглушка сервисных: упавшее под ними не приходит и потом."""
    if how == "snooze":
        await t.tick(alert_snoozes={"kube_job": (t.at + timedelta(hours=24)).isoformat()})
    else:
        await _hold_jobs(t)
        await t.tick(**({"alert_mutes": ["kube_job"]} if how == "forever" else {"services_mute": {"until": None, "by": "admin", "at": ""}}))
    t.box["kube_job"], t.failed["c"] = {"a", "b", "c"}, t.at
    assert (await t.go(60))[B] == []
    await t.tick(alert_mutes=[], alert_snoozes={}, services_mute=None)
    assert (await t.go(60))[B] == []


async def _job_texts(t) -> list[str]:
    async with t.factory() as s:
        said = [e.payload["message"] for e in await s.scalars(select(NotificationEvent).order_by(NotificationEvent.id))]
    return [str(m.get("full") or m) for m in said if m["notice"]["source_id"] == B and m["kind"] == "kube_job"]


async def test_job_that_fails_in_the_first_tick_of_the_hold_is_told(t):
    """c впервые виден в тот самый тик, в который началось удержание."""
    t.box["kube_job"] = {"a"}
    await t.go(60)
    until = t.at + timedelta(hours=24)
    await t.tick(alert_snoozes={"kube_job": until.isoformat()})
    t.at = until - timedelta(minutes=22)
    assert (await t.go(9))[B] == [] and not await _jobs_held(t)
    t.box["kube_job"], t.failed["c"] = {"a", "c"}, t.at
    await t.tick()
    assert await _jobs_held(t)
    out = await t.go(120)
    assert [x[1:] for x in out[B]] == [("kube_job", "fire")] and "shop/a" not in (await _job_texts(t))[-1], out


async def test_new_job_under_two_held_snoozes_is_told(t):
    """Удержаны и снуз сервера (его держит RAID), и снуз Job: b упал до удержания, c - под ним."""
    t.raid, t.box["kube_job"] = 1, {"a"}
    await t.go(60)
    until = t.at + timedelta(hours=24)
    await t.tick(alert_snoozes={"kube_job": until.isoformat()}, snooze_until=until)
    t.at = until - timedelta(minutes=30)
    t.box["kube_job"], t.failed["b"] = {"a", "b"}, t.at
    assert (await t.go(60))[B] == [] and await _jobs_held(t) and await t.held()
    t.box["kube_job"], t.failed["c"] = {"a", "b", "c"}, t.at
    await t.go(90)
    await t.tick(snooze_until=None)
    out = await t.go(90)
    assert [x[1:] for x in out[B] if x[1] == "kube_job"] == [("kube_job", "fire")], (out, await t.why())
    text = (await _job_texts(t))[-1]
    assert "shop/c" in text and "shop/a" not in text and "shop/b" not in text, text


@pytest.mark.parametrize("how", ["critical", "dev", "onboard"])
async def test_job_that_nobody_is_told_about_keeps_the_snooze(t, how):
    """Режим, где Job молчит, и подключение сервера: снуз на месте, а упавшее тогда не приходит и потом."""
    await _hold_jobs(t)
    if how == "onboard":
        async with t.factory() as s:
            srv = await s.get(Server, B)
            srv.alert_state, srv.first_report_at, srv.onboard_done_at = {**srv.alert_state, "onboard": 1}, t.at, None
            await s.commit()
    else:
        await t.tick(alert_mode=how)
    t.box["kube_job"], t.failed["c"] = {"a", "b", "c"}, t.at
    assert (await t.go(90))[B] == [] and await _jobs_held(t), await t.why()
    await t.tick(**({"onboard_done_at": t.at} if how == "onboard" else {"alert_mode": "prod"}))
    assert (await t.go(60))[B] == [] and await _jobs_held(t), await t.why()
    t.box["kube_job"], t.failed["d"] = {"a", "b", "c", "d"}, t.at
    out = await t.go(60)
    assert [x[1:] for x in out[B]] == [("kube_job", "fire")] and "shop/c" not in (await _job_texts(t))[-1], out


@pytest.mark.parametrize("what,steps", [
    ("disk", [(60, "low"), (60, "high")]),
    ("disk", [(420, "low"), (30, "high")]),
    ("disk", [(60, "low"), (60, "ok"), (60, "high")]),
    ("disk", [(60, "low"), (12, "high"), (60, "low"), (60, "high")]),
    ("disk", [(60, "ok"), (210, "high")]),
    ("inodes", [(60, "low"), (60, "high")]),
    ("raid", [(60, "low"), (60, "ok"), (210, "high")]),
], ids=["soon", "later", "through-the-norm", "twice", "from-the-norm", "inodes", "raid"])
async def test_outage_back_from_below_the_critical_line(t, what, steps):
    """Режим "только аварии": диск 97% -> 90% (отбой "ниже критичного порога") -> снова 97%."""
    async with t.factory() as s:
        for i in (A, B):
            (await s.get(Server, i)).alert_mode = "critical"
        await s.commit()
    value = {"disk": {"high": 97, "low": 90, "ok": 40}, "inodes": {"high": 96, "low": 90, "ok": 10},
             "raid": {"high": 0, "low": 1, "ok": 2}}[what]
    if what == "raid":
        t.disk = 97
    else:
        t.raid = 0
    setattr(t, what, value["high"])
    assert len((await t.go(60))[B]) == 2
    await t.hold()
    total = {A: [], B: []}
    for minutes, step in steps:
        setattr(t, what, value[step])
        out = await t.go(minutes)
        assert _same(out, 0), (step, out, await t.why())
        total = {k: v + out[k] for k, v in total.items()}
    assert total[A][-1][2] == "fire", total
