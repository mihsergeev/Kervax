"""Раздел перешел в режим только для чтения (агент 2.82, app/fs_readonly.py)."""
from datetime import datetime, timedelta, timezone

import pytest

from app import alert_mode, alert_recheck, collector, dev_mode, fixed, fs_readonly, onboard, srv_short, tg_buttons
from app.models import Server
from tests.test_alert_mode import Node, node  # noqa: F401 - фикстура

pytestmark = pytest.mark.calm

NOW = datetime(2026, 12, 18, 9, tzinfo=timezone.utc)
GB = 1024**3
ERR = {"ro": "err", "dev": "/dev/sdb1", "fs": "ext4"}


def _disk(mount="/data", **kw) -> dict:
    return {"mount": mount, "used": 40 * GB, "total": 100 * GB, "avail": 60 * GB, **kw}


def _look(disks, state=None, muted=(), now=NOW):
    return fs_readonly.condition({"disks": disks}, state or {}, set(muted), now)


TOLD = {"fs_readonly": 3, "fs_readonly_sig": ["/data"], "fs_readonly_told": ["/data"]}


# --- что считается бедой ---

@pytest.mark.parametrize("ro, level", [("", 0), ("set", 0), ("err", 3), ("boot", 3), ("новое", 0), (None, 0), (1, 0),
                                       ([], 0), ({"a": 1}, 0), (True, 0)])
def test_new_alert_only_for_known_bad_states(ro, level):
    lvl, ctx = _look([_disk("/", ro=""), _disk(ro=ro)])
    assert (lvl, ctx["sig"]) == (level, ["/data"] if level else [])


@pytest.mark.parametrize("disks", [None, [], "x", {}, [None, 5, {"mount": 1}], [_disk(), _disk("/")], [_disk(total=0, ro="err")]])
def test_old_agent_or_unread_partitions_say_nothing(disks):
    """Нет поля ro ни у одного раздела - вида в условиях нет: ни алерта, ни отбоя."""
    assert _look(disks) is None
    assert _look(disks, TOLD) is None


@pytest.mark.parametrize("ro", ["set", "новое", None, 1, []])
def test_announced_holds_until_a_real_return(ro):
    lvl, ctx = _look([_disk("/", ro=""), _disk(ro=ro)], TOLD)
    assert (lvl, ctx["sig"], ctx["hold"]) == (3, ["/data"], {})
    lvl, ctx = _look([_disk("/", ro=""), _disk(ro="")], TOLD)
    assert (lvl, ctx["back"]) == (0, ["/data"]) and "_unknown" not in ctx
    assert fs_readonly.recovery_text(ctx["back"]) == "раздел /data снова пишется"


def test_unmounted_partition_is_held_then_closed_without_recovery():
    disks = [_disk("/", ro="")]
    lvl, ctx = _look(disks, TOLD)
    assert lvl == 3 and "сейчас не смонтирован" in ctx["detail"]
    st = {**TOLD, "fs_readonly_hold": ctx["hold"]}
    assert _look(disks, st, now=NOW + timedelta(hours=5))[0] == 3
    lvl, ctx = _look(disks, st, now=NOW + timedelta(hours=6))
    assert lvl == 0 and ctx["_unknown"] == fs_readonly.GONE_WHY
    # испорченное состояние не роняет цикл и не закрывает алерт
    for hold in ("x", {"/data": 5}, {"/data": None}, []):
        assert _look(disks, {**TOLD, "fs_readonly_hold": hold})[0] == 3


def test_text_names_partition_and_steps_without_node_values_in_commands():
    evil = {"ro": "err", "dev": "/dev/sdb1; rm -rf /\n\u202e", "fs": "ext4 && reboot"}
    _lvl, ctx = _look([_disk("/data\nx", **evil)])
    head, *_, todo = ctx["detail"].split("\n")
    assert "\u202e" not in ctx["detail"] and "/data\ufffdx" in head
    assert todo.startswith("что делать: ") and not any(x in todo for x in ("/dev", "/data", "rm ", "reboot"))
    _lvl, ctx = _look([_disk(**ERR)])
    assert ctx["detail"].startswith("раздел /data (/dev/sdb1, ext4) только для чтения: ядро закрыло запись")
    assert "dmesg" in ctx["detail"] and "fsck -f" in ctx["detail"]
    assert "xfs_repair" in _look([_disk(**{**ERR, "fs": "xfs"})])[1]["detail"]
    assert "остался только для чтения после загрузки" in _look([_disk("/", ro="boot")])[1]["detail"]


def test_short_text_and_mute_buttons():
    _lvl, ctx = _look([_disk(**ERR), _disk("/", ro="boot")])
    assert srv_short.short("fs_readonly", ctx, None) == (
        "Разделы только для чтения", ["/, /data", "Базы и сервисы на них писать не могут"])
    assert srv_short.short("fs_readonly", {**ctx, "fresh": {"/data"}}, None)[0] == "Раздел /data только для чтения"
    assert srv_short.icon("fs_readonly", 3) == "🚨💽"
    assert collector.tg_mute_keys("fs_readonly", ctx) == ["rofs:/", "rofs:/data"]
    assert tg_buttons.ITEM_MUTE["fs_readonly"][1] is True


def test_repeated_partition_in_report():
    rows = [_disk(ro=""), _disk(**ERR), _disk(ro="")]
    for disks in (rows, rows[::-1]):
        assert _look(disks)[1]["sig"] == ["/data"]


# --- алерт целиком ---

@pytest.fixture
def ro(node, monkeypatch):  # noqa: F811
    """node.ro - что агент говорит о записи: {точка: поля}; None - старый агент."""
    node.ro = {"/": {"ro": ""}, "/data": {"ro": ""}}
    node.unit = False
    plain = node.report

    def report():
        rep = plain()
        rep["disks"] = plain()["disks"] if node.ro is None else [_disk(m, **f) for m, f in node.ro.items()]
        return rep
    monkeypatch.setattr(node, "report", report)
    return node


@pytest.mark.parametrize("mode", ["prod", "dev", "critical"])
async def test_comes_in_every_mode_and_recovers(ro: Node, mode):
    assert await ro.run(6, alert_mode=mode) == []
    ro.ro["/data"] = ERR
    got = await ro.tick()
    assert len(got) == 1 and "Раздел /data только для чтения" in got[0] and "🚨" in got[0], got
    assert await ro.run(60) == []  # та же беда второй раз не приходит
    assert (await ro.state())["fs_readonly"] == 3
    ro.ro["/data"] = {"ro": ""}
    got = await ro.tick()
    assert len(got) == 1 and "✅" in got[0] and "раздел снова пишется" in got[0], got
    # закрылся снова через полчаса - новая авария, а не повтор прошлой
    assert await ro.run(30) == []
    ro.ro["/data"] = ERR
    assert len(await ro.run(6)) == 1


@pytest.mark.parametrize("mode", ["prod", "critical"])
async def test_second_partition_is_news(ro: Node, mode):
    ro.ro["/data"] = ERR
    assert len(await ro.run(6, alert_mode=mode)) == 1
    ro.ro["/"] = {"ro": "err", "dev": "/dev/sda1", "fs": "ext4"}
    got = await ro.run(6)
    assert len(got) == 1 and "Раздел / только для чтения" in got[0], got


async def test_unknown_is_neither_alert_nor_recovery(ro: Node):
    ro.ro["/data"] = ERR
    assert len(await ro.run(3)) == 1
    for state in ({}, {"ro": "новое"}, {"ro": 5}, {"ro": "set"}):
        ro.ro["/data"] = state
        assert await ro.run(9) == [] and (await ro.state())["fs_readonly"] == 3, state
    keep, ro.ro = ro.ro, None  # откатили агента
    assert await ro.run(60) == [] and (await ro.state())["fs_readonly"] == 3
    ro.ro = {**keep, "/data": {"ro": ""}}
    assert ["✅" in x for x in await ro.run(3)] == [True]


async def test_partition_gone_closes_quietly(ro: Node):
    ro.ro["/data"] = ERR
    assert len(await ro.run(3)) == 1
    ro.ro.pop("/data")
    assert await ro.run(5 * 60) == [] and (await ro.state())["fs_readonly"] == 3
    assert await ro.run(75) == []
    st = await ro.state()
    assert not st.get("fs_readonly") and not st.get("fs_readonly_sig") and not st.get("fs_readonly_hold")
    async with ro.factory() as s:
        rows = (await s.execute(collector.select(collector.AlertEvent).where(
            collector.AlertEvent.kind == "fs_readonly"))).scalars().all()
    assert any(fs_readonly.GONE_WHY in r.text for r in rows), [r.text for r in rows]


async def test_returned_after_unmount_recovers(ro: Node):
    ro.ro["/data"] = ERR
    await ro.run(3)
    ro.ro.pop("/data")
    assert await ro.run(120) == []
    ro.ro["/data"] = {"ro": ""}
    got = await ro.run(3)
    assert len(got) == 1 and "✅" in got[0]
    assert not (await ro.state()).get("fs_readonly_hold")


@pytest.mark.parametrize("field", ["alert_mutes", "alert_snoozes"])
async def test_mute_of_one_partition(ro: Node, field):
    ro.ro["/data"] = ERR
    assert len(await ro.run(3)) == 1
    mute = ["rofs:/data"] if field == "alert_mutes" else {"rofs:/data": (ro.at + timedelta(days=1)).isoformat()}
    assert await ro.run(6, **{field: mute}) == []  # закрылся без "снова пишется"
    ro.ro["/"] = {"ro": "err"}
    got = await ro.run(3)
    assert len(got) == 1 and "Раздел / только" in got[0] and "/data" not in got[0], got


async def test_outage_goes_out_while_the_server_is_being_connected(ro: Node):
    ro.ro["/data"] = ERR
    got = await ro.run(3, alert_state={"onboard": 1}, first_report_at=ro.at, created_at=ro.at - timedelta(minutes=30))
    assert len(got) == 1 and (await ro.state())["fs_readonly_sig"] == ["/data"], got
    assert await ro.run(9) == []
    assert onboard.cond_ok("fs_readonly", 3)


# --- "Что сломано", перепроверка, "починили" ---

def _srv(disks, state=None, **kw) -> Server:
    s = Server(name="node-1", enabled=True, last_seen=NOW, offline_after_seconds=120, last_report={"disks": disks, "clock_unix": NOW.timestamp()},
               alert_state=state or {}, **kw)
    s.id = 1
    return s


def test_broken_list():
    s = _srv([_disk(**ERR), _disk("/", ro="set")])
    rows = [p for p in collector.server_problems(s, NOW) if p["kind"] == "fs_readonly"]
    assert [(p["level"], p["sec"], p["mute"]) for p in rows] == [(3, "diskfill", "rofs:/data")]
    s.alert_mutes = ["rofs:/data"]
    assert not [p for p in collector.server_problems(s, NOW) if p["kind"] == "fs_readonly"]
    # заглушка снимется сама, только когда раздел точно пишется
    assert "/data" in collector.mute_present(s, NOW, {"rofs:/data": None})["rofs:"]
    s.last_report = {"disks": [_disk(ro=None), _disk("/", ro="")]}
    assert "/data" in collector.mute_present(s, NOW, {"rofs:/data": None})["rofs:"]
    s.last_report = {"disks": [_disk(ro="")]}
    assert collector.mute_present(s, NOW, {"rofs:/data": None})["rofs:"] == {}
    s.last_report = {"disks": [_disk()]}
    assert "rofs:" not in collector.mute_present(s, NOW, {"rofs:/data": None})


@pytest.mark.parametrize("disk, verdict", [(_disk(**ERR), "только для чтения"), (_disk(ro=""), ""), (_disk(ro="set"), "смонтирован только для чтения"),
                                           (_disk(ro="новое"), None), (None, None), (_disk(), None)])
def test_recheck(disk, verdict):
    disks = [_disk("/", ro="") if disk is None or "ro" in disk else _disk("/")] + ([disk] if disk else [])
    left = alert_recheck.server_left(_srv(disks, TOLD), "fs_readonly", NOW)
    assert left == verdict if not verdict else verdict in left
    assert alert_recheck.SOURCES["fs_readonly"] == "disk"


def test_fixed_mark_needs_fresh_data():
    assert "fs_readonly" in fixed.KINDS
    assert fixed.left(_srv([_disk("/", ro=""), _disk(ro="новое")], TOLD), "fs_readonly", NOW).startswith("не получилось")
    assert fixed.left(_srv([_disk("/", ro="")], TOLD), "fs_readonly", NOW) == ""  # диск сняли, человек это знает


def test_mode_lists():
    assert alert_mode.loud("fs_readonly", 3) and not alert_mode.loud("fs_readonly", 0)
    assert "fs_readonly" in dev_mode.INFRA and not dev_mode.quiet("fs_readonly")


# --- английская панель ---

def test_texts_are_translated(tmp_path):
    from tests.test_alert_text_front import _left, _translate

    texts = []
    for d in (_disk("/my data", **ERR), _disk("/", ro="boot"), _disk(ro="set", dev="/dev/sdb1", fs="xfs"), _disk(ro="?"), _disk("/x", ro="")):
        _lvl, ctx = _look([d], TOLD)
        texts += [ctx["detail"], *(r["text"] for r in ctx["items"])]
    texts += [fs_readonly.recovery_text(["/data"]), fs_readonly.recovery_text(["/a", "/b"]), fs_readonly.GONE_WHY]
    got = _translate(list(dict.fromkeys(texts)), tmp_path)
    assert not _left(got), _left(got)
