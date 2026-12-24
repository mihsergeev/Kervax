"""Ни одна беда не остается неуслышанной: накопленное под снузом, замолчавший источник, лежащий Telegram,
общий сбой приема, мигающий сосед по списку. Молчаливое закрытие и "уже сказано" - только о том, что
человек действительно получил."""

from datetime import timedelta

import pytest
from sqlalchemy import select

from app.models import NotificationEvent
from test_alert_mode import Node, node  # noqa: F401 - фикстура

pytestmark = pytest.mark.pg


class Rich(Node):
    """Node, отчет которого можно дополнить."""

    extra = None

    def report(self) -> dict:
        r = super().report()
        if self.extra:
            self.extra(r, int(self.at.timestamp()))
        return r

    async def events(self) -> list[tuple[str, str]]:
        async with self.factory() as s:
            return [(e.payload["message"]["notice"]["stream"], e.phase)
                    for e in await s.scalars(select(NotificationEvent).order_by(NotificationEvent.id))]


@pytest.fixture
def n(node):  # noqa: F811
    node.__class__ = Rich
    return node


# --- накопленное под снузом сервера -----------------------------------------------------------------

@pytest.mark.parametrize("what,word", [("raid", "md0"), ("container", "app"), ("disk", "97%")])
async def test_trouble_gathered_under_a_held_snooze_is_told_once(n, what, word):
    """Диск 90% объявлен, сервер в снузе на сутки, под снузом ломается еще одно. Снуз удержался сам, потом
    упал юнит: приходит и юнит, и накопленное, по разу. О диске 90% второй раз не говорим."""
    n.disk = 90
    assert len(await n.run(60)) == 1
    until = n.at + timedelta(hours=24)
    quiet = await n.tick(snooze_until=until)
    quiet += await n.run(60)
    if what == "raid":
        n.raid = 1
    elif what == "container":
        n.docker = "exited"
    else:
        n.disk = 97
    for _ in range(40):
        quiet += await n.tick(30)
    n.at = until - timedelta(minutes=40)
    quiet += await n.run(90)
    assert quiet == [] and "" in (await n.state())["mute_over"]  # снуз кончился и держится сам
    n.unit = True
    out = await n.run(60)
    for _ in range(48):
        out += await n.tick(30)
    assert sum("app-worker.service" in x for x in out) == 1, out
    assert sum(word in x for x in out) >= 1, out
    assert len(await n.events()) == 3, await n.events()  # диск, юнит и накопленное
    assert what == "disk" or not any("90%" in x for x in out)
    n.raid, n.docker, n.disk, n.unit = 2, "running", 40, False
    out = await n.run(180)
    assert len([x for x in await n.events() if x[1] == "recovery"]) == (2 if what == "disk" else 3), out


async def test_new_member_of_an_announced_trouble_under_a_held_snooze(n):
    """Массив объявлен, под снузом сломался еще и диск - беда того же вида. После снятия снуза о нем скажут."""
    n.raid = 1
    assert len(await n.run(30)) == 1
    until = n.at + timedelta(hours=24)
    quiet = await n.tick(snooze_until=until)
    n.disks = [{"dev": "sdz", "serial": "Z1", "ok": False, "err": "Reallocated_Sector_Ct"}]
    n.at = until - timedelta(minutes=60)
    quiet += await n.run(120)
    assert quiet == []
    n.unit = True
    out = await n.run(120)
    assert sum("sdz" in x for x in out) == 1 and sum("app-worker" in x for x in out) == 1, out
