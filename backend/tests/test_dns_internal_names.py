"""DNS-монитор без своего резолвера спрашивает резолвер контейнера панели, а тот знает имена
docker-сети: редактор пробой {"type": "dns", "target": "db"} получал адрес базы. К имени - та же
политика net_guard, что к хосту http/tcp: внутреннее (без точки, .local, .internal, localhost) -
только админ, и в пробе, и при сохранении."""
from sqlalchemy import select

from app.models import Check
from tests.test_api_access import _user


async def test_dns_internal_names_admin_only(client, auth_headers):
    eh = await _user(client, auth_headers, "ed")
    for name in ("db", "localhost", "printer.local", "metadata.internal"):
        body = {"type": "dns", "target": name}
        r = await client.post("/api/checks/try", json={"part": "panel", **body}, headers=eh)
        assert r.status_code == 403, (name, r.text)
        r = await client.post("/api/checks", json={"name": "d", **body}, headers=eh)
        assert r.status_code == 403, (name, r.text)
    # обычное имя - можно, и правкой на внутреннее его не подменить
    r = await client.post("/api/checks", json={"name": "d", "type": "dns", "target": "example.com",
                                               "dns_server": "1.1.1.1"}, headers=eh)
    assert r.status_code == 201, r.text
    cid = r.json()["id"]
    r = await client.patch(f"/api/checks/{cid}", json={"target": "db", "dns_server": ""}, headers=eh)
    assert r.status_code == 403, r.text
    # админ может, монитор помечен как внутренний
    r = await client.post("/api/checks", json={"name": "a", "type": "dns", "target": "db"}, headers=auth_headers)
    assert r.status_code == 201, r.text
    async with client._transport.app.state.session_factory() as s:  # noqa: SLF001
        chk = await s.scalar(select(Check).where(Check.id == r.json()["id"]))
        assert chk.allow_internal_target is True
