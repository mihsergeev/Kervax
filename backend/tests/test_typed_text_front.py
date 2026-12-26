"""Введенное человеком в английской панели остается как есть. api.ts переводит ответы бэкенда целиком, а
форма пишет прочитанное обратно: заметка окна "удален nginx; добавлен caddy" ушла в базу переводом, когда
окно продлили на час. Здесь во все поля с вводом человека кладется такой текст, читаются все ручки GET, и
после перевода он должен стоять на своих местах."""

import json
import shutil
import subprocess
from datetime import datetime, timedelta, timezone

import pytest

from app import known
from app.models import AuditLog, Server
from tests.test_backup_text_front import CLI, FRONT

# каждое слово здесь переводят правила для событий сервера
TYPED = "удален nginx; добавлен caddy"


def _factory(client):
    return client._transport.app.state.session_factory  # noqa: SLF001


async def _fill(client, h) -> dict[str, int]:
    """Ввести текст всюду, где его вводит человек; id заведенного для ручек с id в пути"""
    now = datetime.now(timezone.utc)

    async def send(method: str, url: str, body: dict) -> dict:
        r = await client.request(method, url, json=body, headers=h)
        assert r.status_code in (200, 201), f"{method} {url}: {r.status_code} {r.text}"
        return r.json()

    async with _factory(client)() as s:
        srv = Server(name=TYPED, token_hash="n" * 64, group_name=TYPED, last_seen=now,
                     alert_state={"disk_from": now.isoformat()},
                     links_state=[{"id": 1, "name": TYPED, "note": TYPED, "loss": 100, "host": TYPED, "port": 22}],
                     backup_repo_archive={"web-1": {"note": TYPED, "ts": now.isoformat(), "by": "admin"}})
        s.add(srv)
        await s.commit()
        sid = srv.id
    chk = await send("POST", "/api/checks", {"name": TYPED, "type": "http", "target": "site.example.test",
                                             "group_name": TYPED})
    cid = chk["id"]
    await send("PUT", f"/api/servers/{sid}/note", {"text": TYPED})
    await send("PUT", f"/api/checks/{cid}/note", {"text": TYPED})
    await send("PUT", f"/api/servers/{sid}/known/disk", {"text": TYPED, "days": 3})
    async with _factory(client)() as s:
        from app.models import Check
        (await s.get(Check, cid)).known_issue = known.new_entry(TYPED, "admin", 3, now)
        s.add(AuditLog(username="admin", action="alert_fixed", target=TYPED, detail=TYPED))
        await s.commit()
    await send("POST", f"/api/servers/{sid}/links", {"host": "203.0.113.9", "port": 443, "note": TYPED})
    await send("POST", "/api/maintenance", {
        "title": TYPED, "server_ids": [sid], "check_ids": [cid], "starts_at": now.isoformat(),
        "ends_at": (now + timedelta(hours=1)).isoformat(), "note": TYPED})
    await send("PUT", "/api/login-guard", {"max_failures": 10, "ban_minutes": 15,
                                           "allow": [{"net": "203.0.113.0/24", "note": TYPED}]})
    for part, kind in (("server-rules", "disk"), ("site-rules", "down")):
        url = f"/api/alerts/{part}"
        rules = (await client.get(url, headers=h)).json()["rules"]
        kind = kind if kind in rules else next(iter(rules))
        await send("PUT", url, {"rules": {kind: {**rules[kind], "text": TYPED}}})
    await send("PUT", "/api/alerts", {"routes": {"main": "all", "main_by": {}, "chats": [
        {"name": TYPED, "chat": "-1", "server_groups": [TYPED], "site_groups": []}]}})
    await send("POST", "/api/panel-errors/report", {"text": TYPED})
    return {"server_id": sid, "check_id": cid}


def _places(x, path="") -> dict[str, str]:
    """{место в ответе: строка с введенным текстом}"""
    if isinstance(x, str):
        return {path: x} if TYPED in x else {}
    items = x.items() if isinstance(x, dict) else enumerate(x) if isinstance(x, list) else ()
    return {k: v for key, val in items for k, v in _places(val, f"{path}/{key}").items()}


def _tr(tmp_path, bodies: dict) -> dict:
    node = shutil.which("node")
    if not node or not CLI.exists():
        pytest.skip("нет node или node_modules фронта (npm ci в frontend)")
    src, out = tmp_path / "bodies.json", tmp_path / "check.mjs"
    src.write_text(json.dumps(bodies, ensure_ascii=False), encoding="utf-8")
    subprocess.run([node, str(CLI), "tests/typedText.check.ts", "--format", "esm", "--platform", "node",
                    "-o", str(out)], cwd=FRONT, check=True, capture_output=True)
    run = subprocess.run([node, str(out), str(src)], cwd=FRONT, check=True, capture_output=True, text=True,
                         encoding="utf-8")
    return json.loads(run.stdout)


async def test_typed_text_is_not_translated(client, auth_headers, tmp_path):
    ids = await _fill(client, auth_headers)
    bodies = {}
    for path, ops in client._transport.app.openapi()["paths"].items():  # noqa: SLF001
        url = path.format_map({**ids, "id": ids["server_id"]}) if all(
            p in ids for p in [x.split("}")[0] for x in path.split("{")[1:]]) else ""
        if "get" not in ops or not url:
            continue
        r = await client.get(url, headers=auth_headers)
        if r.status_code == 200 and "json" in r.headers.get("content-type", ""):
            bodies[url] = r.json()
    was = _places(bodies)
    sid, cid = ids["server_id"], ids["check_id"]
    seen = "\n".join(was)
    # всё введенное дошло до ответов: иначе тест ничего не проверяет
    for part in ("/api/maintenance/0/note", "/api/maintenance/0/title", f"/api/servers/{sid}/note",
                 f"/api/servers/{sid}/known_issues/disk/text", f"/api/servers/{sid}/backup_repo_archive/web-1/note",
                 f"/api/servers/{sid}/links/links/0/note", f"/api/checks/{cid}/note", f"/api/checks/{cid}/known_issue/text",
                 "/api/login-guard/allow/0/note", "/api/alerts/server-rules/rules/", "/api/alerts/site-rules/rules/",
                 "/api/alerts/routes/chats/0/name", "/api/audit", "/api/panel-errors", f"/api/servers/{sid}/timeline"):
        assert part in seen, f"{part}\n{seen}"
    got = _places(_tr(tmp_path, bodies))
    assert got == was, "\n".join(f"{k}: {was[k]}" for k in was if got.get(k) != was[k])


def test_backend_text_in_the_same_fields_is_translated(tmp_path):
    """Те же поля, когда их пишет сам бэкенд, переводятся"""
    row = {"what": "упал a.service", "note": "код 1", "n": 2}
    audit = {"kind": "db", "subject": "pg", "note": "дамп не обновляется", "detail": "дамп не обновляется", "gap": False}
    problem = {"level": 2, "text": "упал a.service", "kind": "units"}
    got = _tr(tmp_path, {"row": row, "audit": audit, "problem": problem})
    assert not any("а" <= c <= "я" for c in json.dumps(got, ensure_ascii=False)), got
