"""Перегрев карты или диска, которых не стало видно: "остыло" говорим только о том, кто грелся, и алерт
не держится вечно из-за соседа, пропавшей карты или удаленного helper'а."""

import pytest
from sqlalchemy import select

from app.models import AlertEvent, Server
from test_alert_mode import node  # noqa: F401 - фикстура
from test_alert_unheard import n  # noqa: F401 - фикстура
from test_gpu import U0, U1, _block, _g


def _gpu(n, a, b, **card):  # noqa: F811
    """Карты с температурами a и b; None - карта отвалилась"""
    def put(r, ts):
        r["setup_versions"] = {"gpu-setup": "0.5"}
        r["gpu_pci"] = _block()["pci"]
        gpus = [_g(i, bus, u, temp=t, **(card if i == 0 else {})) for i, (bus, u, t) in
                enumerate((("00000000:41:00.0", U0, a), ("00000000:81:00.0", U1, b))) if t is not None]
        r["extras"]["gpu"] = _block(ts=ts - 30, gpus=gpus, procs=[])
    n.extra = put


def _disks(n, late=True, **temps):  # noqa: F811
    def put(r, ts):
        r["disk_devs"] = [{"dev": d, "util": 5, "await": 1, "temp": t, **({"temp_late": True} if t is None and late else {})}
                          for d, t in temps.items()]
    n.extra = put


async def _closed(n):  # noqa: F811
    async with n.factory() as s:
        return [e.text for e in await s.scalars(select(AlertEvent)) if "закрыто без отбоя" in e.text]


async def _forget(n, key):  # noqa: F811
    """Алерт открыт до обновления панели: кто грелся, не записано"""
    async with n.factory() as s:
        srv = await s.get(Server, 1)
        srv.alert_state = {k: v for k, v in srv.alert_state.items() if k != key}
        await s.commit()


async def _hot_gpu(n, a=95, b=40):  # noqa: F811
    _gpu(n, a, b)
    got = await n.run(30)
    assert (await n.state())["gpu_heat"] == 2 and any("греется" in x for x in got), got


@pytest.mark.parametrize("old", [False, True])
async def test_other_card_lost_does_not_hold_the_heat_alert(n, old):  # noqa: F811
    await _hot_gpu(n)
    if old:
        await _forget(n, "gpu_heat_hot")
    _gpu(n, 40, None)
    await n.run(180 if old else 120)
    st = await n.state()
    assert not st.get("gpu_heat") and st.get("gpu") == 2, st  # остыла; пропажа соседней - свой алерт
    _gpu(n, 95, None)
    assert any("греется" in x for x in await n.run(60))


@pytest.mark.parametrize("how", ["lost", "frozen", "silent", "removed"])
async def test_heat_alert_of_an_unseen_card_ends_without_a_recovery(n, how):  # noqa: F811
    await _hot_gpu(n)
    if how == "lost":
        _gpu(n, None, 40)
    elif how == "frozen":
        _gpu(n, 95, 40, frz=7200)
    elif how == "silent":
        n.extra = lambda r, ts: r.update(setup_versions={"gpu-setup": "0.5"}, gpu_pci=_block()["pci"])
    else:
        n.extra = None
    got = await n.run(50)
    assert (await n.state())["gpu_heat"] == 2
    got += await n.run(60)
    st = await n.state()
    assert not st.get("gpu_heat") and not st.get("gpu_heat_hot"), st
    assert not any(x.startswith("✅") for x in got), got
    assert any("горячую карту больше не видно" in x for x in await _closed(n)), await _closed(n)


async def test_card_back_in_time_keeps_its_alert(n):  # noqa: F811
    await _hot_gpu(n)
    _gpu(n, None, 40)
    await n.run(40)
    _gpu(n, 95, 40)
    await n.run(120)
    assert (await n.state())["gpu_heat"] == 2 and not await _closed(n)


async def test_no_data_alert_ends_with_the_helper(n):  # noqa: F811
    n.extra = lambda r, ts: r.update(setup_versions={"gpu-setup": "0.5"}, gpu_pci=_block()["pci"])
    assert len(await n.run(60)) == 1 and (await n.state())["gpu"] == 1
    n.extra = None
    assert await n.run(60) == [] and not (await n.state()).get("gpu")
    assert any("helper gpu-setup больше не установлен" in x for x in await _closed(n))


@pytest.mark.parametrize("old", [False, True])
async def test_hung_sensor_of_the_hot_disk_is_not_a_recovery(n, old):  # noqa: F811
    _disks(n, sda=71, sdb=35)
    assert any("71" in x for x in await n.run(30, disk_temp_alert_c=60))
    if old:
        await _forget(n, "disktemp_hot")
    _disks(n, sda=None, sdb=35)
    got = await n.run(24 * 60)
    assert got == [] and (await n.state())["disktemp"], got
    if old:  # датчик ожил, и диск холодный
        _disks(n, sda=35, sdb=35)
        assert any(x.startswith("✅") for x in await n.run(60))
        return
    for _ in range(3 * 24):
        got += await n.tick(60)
    assert got == [] and not (await n.state()).get("disktemp"), got
    assert any("датчик горячего диска так и не ответил" in x for x in await _closed(n))


@pytest.mark.parametrize("how", ["other", "gone", "old_agent"])
async def test_disk_temperature_recovers_as_before(n, how):  # noqa: F811
    """Молчит датчик другого диска, горячего диска в отчете больше нет, агент без пометки"""
    _disks(n, sda=71, sdb=35)
    await n.run(30, disk_temp_alert_c=60)
    if how == "other":
        _disks(n, sda=35, sdb=None)
    elif how == "gone":
        _disks(n, sdb=35)
    else:
        _disks(n, late=False, sda=None, sdb=35)
    assert any(x.startswith("✅") for x in await n.run(60)) and not (await n.state()).get("disktemp")
