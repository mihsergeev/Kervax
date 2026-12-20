"""Поиск по тексту ищет то, что ввели: % и _ - буквы, а не шаблон LIKE. Раньше "%" в истории
алертов находил все подряд, а "100%" - и "100 МБ"."""
from datetime import datetime, timezone

from app.models import AlertEvent, PanelError


def _factory(client):
    return client._transport.app.state.session_factory  # noqa: SLF001


async def test_alert_history_search_is_literal(client, auth_headers):
    now = datetime.now(timezone.utc)
    async with _factory(client)() as s:
        for text in ("disk 100% full", "disk 1000 MB", "mem 85%", "cpu_high", "cpu high"):
            s.add(AlertEvent(kind="disk", target="node-a", section="servers", grp="", recovery=False, text=text, ts=now))
        await s.commit()

    async def found(q):
        r = await client.get("/api/alert-history", params={"q": q}, headers=auth_headers)
        assert r.status_code == 200, r.text
        return sorted(e["text"] for e in r.json()["events"])

    assert await found("100%") == ["disk 100% full"]
    assert await found("%") == ["disk 100% full", "mem 85%"]
    assert await found("cpu_") == ["cpu_high"]
    assert await found("\\") == []
    assert await found("DISK") == ["disk 100% full", "disk 1000 MB"]  # регистр по-прежнему не важен


async def test_panel_errors_search_is_literal(client, auth_headers):
    async with _factory(client)() as s:
        for i, msg in enumerate(("a_b failed", "axb failed", "50% done")):
            s.add(PanelError(fp=f"fp{i}", kind="server", message=msg))
        await s.commit()

    async def found(q):
        r = await client.get("/api/panel-errors", params={"q": q}, headers=auth_headers)
        assert r.status_code == 200, r.text
        return sorted(x["message"] for x in r.json()["items"])

    assert await found("a_b") == ["a_b failed"]
    assert await found("%") == ["50% done"]
    assert await found("FAILED") == ["a_b failed", "axb failed"]
