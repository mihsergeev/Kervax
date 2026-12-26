"""Условная запись заметки: две вкладки или два админа правят одну заметку, и последний молча
затирал чужую правку. Клиент шлет expected_note_at (что видел при открытии), сервер пишет одним
UPDATE ... WHERE note_at IS NOT DISTINCT FROM :expected или отвечает 409 с нынешней заметкой.
Файл *_pg.py: идет и в обычном прогоне на SQLite, и в прогоне pytest -m pg на PostgreSQL."""
import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app.models import AuditLog, PanelError, Server
from tests.test_api_access import _user


def _factory(client):
    return client._transport.app.state.session_factory  # noqa: SLF001


async def _server(client, group: str = "") -> int:
    async with _factory(client)() as s:
        srv = Server(name=f"node-{group or 'a'}.example.test", token_hash="n" * 64, group_name=group)
        s.add(srv)
        await s.commit()
        return srv.id


async def _check(client, auth_headers) -> int:
    r = await client.post("/api/checks", json={"name": "site", "type": "http", "target": "site.example.test"},
                          headers=auth_headers)
    assert r.status_code == 201, r.text
    return r.json()["id"]


async def _target(client, auth_headers, kind: str) -> str:
    if kind == "servers":
        return f"/api/servers/{await _server(client)}/note"
    return f"/api/checks/{await _check(client, auth_headers)}/note"


async def _get(client, auth_headers, url: str) -> dict:
    r = await client.get(url.removesuffix("/note"), headers=auth_headers)
    assert r.status_code == 200, r.text
    return r.json()


async def _audit(client, action: str) -> list[str]:
    async with _factory(client)() as s:
        return list(await s.scalars(select(AuditLog.detail).where(AuditLog.action == action).order_by(AuditLog.id)))


@pytest.mark.parametrize("kind", ["servers", "checks"])
async def test_stale_expected_gets_409_with_current_note(client, auth_headers, kind):
    url = await _target(client, auth_headers, kind)
    # заметки не было: ожидание null проходит
    r = await client.put(url, json={"text": "first", "expected_note_at": None}, headers=auth_headers)
    assert r.status_code == 200, r.text
    t1 = r.json()["note_at"]
    assert t1
    # вторая вкладка видела ту же заметку и сохранила свою
    r = await client.put(url, json={"text": "second", "expected_note_at": t1}, headers=auth_headers)
    assert r.status_code == 200, r.text
    t2 = r.json()["note_at"]
    assert t2 != t1
    # первая вкладка все еще думает, что заметка от t1: не затирает, видит нынешнюю
    r = await client.put(url, json={"text": "third", "expected_note_at": t1}, headers=auth_headers)
    assert r.status_code == 409, r.text
    j = r.json()
    assert j["detail"] == "Заметку за это время изменили в другом месте"
    assert j["note"] == "second" and j["note_by"] == "admin"
    assert datetime.fromisoformat(j["note_at"].replace("Z", "+00:00")) == datetime.fromisoformat(t2.replace("Z", "+00:00"))
    assert (await _get(client, auth_headers, url))["note"] == "second"
    # отказ не пишется в журнал как правка
    action = "server_note" if kind == "servers" else "check_note"
    assert await _audit(client, action) == ["first", "second"]
    # перезаписать своей: повтор с тем note_at, что пришел в 409
    r = await client.put(url, json={"text": "third", "expected_note_at": j["note_at"]}, headers=auth_headers)
    assert r.status_code == 200, r.text
    assert r.json()["note"] == "third"


@pytest.mark.parametrize("kind", ["servers", "checks"])
async def test_expected_null_and_clear(client, auth_headers, kind):
    url = await _target(client, auth_headers, kind)
    r = await client.put(url, json={"text": "colleague", "expected_note_at": None}, headers=auth_headers)
    assert r.status_code == 200
    # вкладка открыла правку, когда заметки не было, - а она уже есть
    r = await client.put(url, json={"text": "mine", "expected_note_at": None}, headers=auth_headers)
    assert r.status_code == 409 and r.json()["note"] == "colleague"
    # убрать заметку тоже по условию; после этого заметки нет, и ожидание null снова верное
    at = r.json()["note_at"]
    r = await client.put(url, json={"text": "", "expected_note_at": at}, headers=auth_headers)
    assert r.status_code == 200 and r.json()["note"] == "" and r.json()["note_at"] is None
    # вторая вкладка тоже убирает ее: заметки уже нет, терять нечего - 200 без записи
    r = await client.put(url, json={"text": "", "expected_note_at": at}, headers=auth_headers)
    assert r.status_code == 200
    assert r.json()["note"] == "" and r.json()["note_by"] == "" and r.json()["note_at"] is None
    r = await client.put(url, json={"text": "mine", "expected_note_at": None}, headers=auth_headers)
    assert r.status_code == 200 and r.json()["note"] == "mine"


@pytest.mark.parametrize("kind", ["servers", "checks"])
async def test_without_expected_writes_as_before(client, auth_headers, kind):
    """Старый фронт и скрипты через API поле не шлют: запись без условия, как до 1.8.201."""
    url = await _target(client, auth_headers, kind)
    for text in ("one", "two", ""):
        r = await client.put(url, json={"text": text}, headers=auth_headers)
        assert r.status_code == 200, r.text
        assert r.json()["note"] == text


async def test_same_instant_in_other_offset_matches(client, auth_headers):
    url = await _target(client, auth_headers, "servers")
    r = await client.put(url, json={"text": "first"}, headers=auth_headers)
    at = datetime.fromisoformat(r.json()["note_at"].replace("Z", "+00:00"))
    if at.tzinfo is None:  # SQLite отдает время без пояса, это UTC
        at = at.replace(tzinfo=timezone.utc)
    shifted = at.astimezone(timezone(timedelta(hours=5))).isoformat()
    r = await client.put(url, json={"text": "second", "expected_note_at": shifted}, headers=auth_headers)
    assert r.status_code == 200, r.text
    # а на микросекунду раньше - уже другая заметка
    r = await client.put(url, json={"text": "third", "expected_note_at": (at - timedelta(microseconds=1)).isoformat()},
                         headers=auth_headers)
    assert r.status_code == 409


async def test_foreign_group_gets_404_not_the_note(client, auth_headers):
    sid = await _server(client, group="other")
    await client.put(f"/api/servers/{sid}/note", json={"text": "secret plan"}, headers=auth_headers)
    eh = await _user(client, auth_headers, "editor1", server_groups=["web"])
    r = await client.put(f"/api/servers/{sid}/note", json={"text": "x", "expected_note_at": None}, headers=eh)
    assert r.status_code == 404 and "secret plan" not in r.text


async def test_missing_target_is_404(client, auth_headers):
    for url in ("/api/servers/999999/note", "/api/checks/999999/note"):
        r = await client.put(url, json={"text": "x", "expected_note_at": None}, headers=auth_headers)
        assert r.status_code == 404


@pytest.mark.parametrize("kind", ["servers", "checks"])
async def test_parallel_saves_from_one_base_keep_one(client, auth_headers, monkeypatch, kind):
    """Несколько вкладок сохраняют одновременно с одного исходного: пишет одна, остальные - 409
    с ее заметкой. На PostgreSQL второй UPDATE ждет строку и перечитывает условие.

    Детерминированно: все запросы доходят до UPDATE заметки и только потом идут дальше (барьер на
    AsyncSession.execute). Все, что запрос прочитал раньше, прочитано до чужих записей: проверка
    "прочитать note_at, сравнить в Python, потом UPDATE без условия" здесь пускает все четыре."""
    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.sql.dml import Update

    url = await _target(client, auth_headers, kind)
    table = "servers" if kind == "servers" else "checks"
    r = await client.put(url, json={"text": "base"}, headers=auth_headers)
    base_at = r.json()["note_at"]
    texts = [f"tab {n}" for n in range(4)]
    arrived: list[int] = []
    all_in = asyncio.Event()
    original = AsyncSession.execute

    async def gated(self, statement, *args, **kwargs):
        if isinstance(statement, Update) and getattr(statement.table, "name", None) == table:
            arrived.append(1)
            if len(arrived) >= len(texts):
                all_in.set()
            await asyncio.wait_for(all_in.wait(), timeout=10)
        return await original(self, statement, *args, **kwargs)

    monkeypatch.setattr(AsyncSession, "execute", gated)
    responses = await asyncio.gather(*[
        client.put(url, json={"text": t, "expected_note_at": base_at}, headers=auth_headers) for t in texts])
    monkeypatch.setattr(AsyncSession, "execute", original)
    assert len(arrived) == len(texts)
    codes = sorted(r.status_code for r in responses)
    assert codes == [200, 409, 409, 409], [r.text for r in responses]
    winner = next(r.json()["note"] for r in responses if r.status_code == 200)
    assert all(r.json()["note"] == winner for r in responses if r.status_code == 409)
    assert (await _get(client, auth_headers, url))["note"] == winner


async def test_note_conflict_is_not_a_panel_error(client, auth_headers):
    """409 заметки - ожидаемый отказ (panel_errors.EXPECTED): не попадает в "Ошибки панели", а
    несохраненный черновик из тела запроса - в журнал. Проба ревью r201."""
    from app import panel_errors as pe

    # тот же отказ из соседнего теста меньше 5 с назад - и строка не пишется, растет только счетчик
    pe.reset()
    url = await _target(client, auth_headers, "servers")
    r = await client.put(url, json={"text": "colleague"}, headers=auth_headers)
    assert r.status_code == 200
    r = await client.put(url, json={"text": "my-unsaved-draft", "expected_note_at": None}, headers=auth_headers)
    assert r.status_code == 409
    # контроль: настоящий отказ того же запроса журнал пишет
    r = await client.put("/api/servers/999999/note", json={"text": "x", "expected_note_at": None}, headers=auth_headers)
    assert r.status_code == 404
    await pe.drain()
    async with _factory(client)() as s:
        rows = list(await s.scalars(select(PanelError)))
    assert [x.status for x in rows] == [404]
    assert all("my-unsaved-draft" not in (x.detail or "") for x in rows)


@pytest.mark.parametrize("kind", ["servers", "checks"])
async def test_same_text_is_not_a_conflict(client, auth_headers, kind):
    """Коллега успел сохранить тот же текст: время другое, но терять нечего - 200 без записи."""
    url = await _target(client, auth_headers, kind)
    r = await client.put(url, json={"text": "base"}, headers=auth_headers)
    base_at = r.json()["note_at"]
    r = await client.put(url, json={"text": "same text", "expected_note_at": base_at}, headers=auth_headers)
    assert r.status_code == 200
    theirs = r.json()["note_at"]
    r = await client.put(url, json={"text": "  same text ", "expected_note_at": base_at}, headers=auth_headers)
    assert r.status_code == 200, r.text
    assert r.json()["note"] == "same text" and r.json()["note_at"] == theirs
    # записи не было: в журнале действий две правки, а не три
    action = "server_note" if kind == "servers" else "check_note"
    assert await _audit(client, action) == ["base", "same text"]


@pytest.mark.parametrize("kind", ["servers", "checks"])
async def test_row_deleted_before_update_is_404(client, auth_headers, monkeypatch, kind):
    """Сервер или монитор удалили между проверкой доступа и записью: 404, а не 409 и не 500."""
    from sqlalchemy import delete

    from app.api import checks as checks_api, servers as servers_api
    from app.models import Check

    mod, model = (servers_api, Server) if kind == "servers" else (checks_api, Check)
    url = await _target(client, auth_headers, kind)
    oid = int(url.split("/")[3])
    original = mod._get_or_404

    async def then_deleted(*args, **kwargs):
        obj = await original(*args, **kwargs)
        async with _factory(client)() as s:
            await s.execute(delete(model).where(model.id == oid))
            await s.commit()
        return obj

    monkeypatch.setattr(mod, "_get_or_404", then_deleted)
    r = await client.put(url, json={"text": "late", "expected_note_at": None}, headers=auth_headers)
    assert r.status_code == 404, r.text
    assert r.json()["detail"] == ("Сервер не найден" if kind == "servers" else "Монитор не найден")
    assert await _audit(client, "server_note" if kind == "servers" else "check_note") == []
