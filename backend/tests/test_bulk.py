import httpx
import pytest


async def test_bulk_update_applies_to_all(client: httpx.AsyncClient, auth_headers):
    for i in range(2):
        r = await client.post(
            "/api/checks",
            json={"name": f"m{i}", "type": "http", "target": "https://x"},
            headers=auth_headers,
        )
        assert r.status_code == 201

    r = await client.patch(
        "/api/checks/bulk",
        json={"retries": 3, "alert_after_failures": 3, "ssl_warn_days": [1, 7, 14]},
        headers=auth_headers,
    )
    assert r.status_code == 200 and r.json()["updated"] == 2

    ov = (await client.get("/api/checks/overview", headers=auth_headers)).json()
    for c in ov["checks"]:
        assert c["retries"] == 3 and c["alert_after_failures"] == 3
        assert c["ssl_warn_days"] == [14, 7, 1]  # нормализовано (по убыванию)


@pytest.mark.parametrize("field", [
    "interval_seconds", "timeout_ms", "degraded_ms", "retries", "alert_after_failures",
    "degraded_after_failures", "method", "expected_status", "check_ssl", "check_domain",
    "check_locations", "check_all_ips", "probe_local", "ssl_warn_days", "domain_warn_days",
])
async def test_bulk_update_rejects_null(client: httpx.AsyncClient, auth_headers, field):
    # интерфейс слал NaN из поля "60s" как null: колонка NOT NULL, был 500 вместо отказа
    r = await client.post(
        "/api/checks", json={"name": "n", "type": "http", "target": "https://x"}, headers=auth_headers,
    )
    assert r.status_code == 201
    before = r.json()[field]
    r = await client.patch("/api/checks/bulk", json={field: None}, headers=auth_headers)
    assert r.status_code == 422, r.text
    assert r.json()["detail"][0]["loc"] == ["body", field]
    ov = (await client.get("/api/checks/overview", headers=auth_headers)).json()
    assert ov["checks"][0][field] == before


async def test_bulk_update_null_scope_and_locations_allowed(client: httpx.AsyncClient, auth_headers):
    r = await client.post(
        "/api/checks", json={"name": "n", "type": "http", "target": "https://x"}, headers=auth_headers,
    )
    assert r.status_code == 201
    r = await client.patch("/api/checks/bulk", json={"ids": None, "location_ids": None, "retries": 2},
                           headers=auth_headers)
    assert r.status_code == 200 and r.json()["updated"] == 1


async def test_bulk_update_empty_noop(client: httpx.AsyncClient, auth_headers):
    r = await client.patch("/api/checks/bulk", json={}, headers=auth_headers)
    assert r.status_code == 200 and r.json()["updated"] == 0


async def test_import_checks(client: httpx.AsyncClient, auth_headers):
    r = await client.post(
        "/api/checks/import",
        json={"items": [
            {"name": "a", "type": "http", "target": "https://a.com", "group_name": "G"},
            {"name": "b", "type": "http", "target": "https://b.com", "group_name": "G"},
        ]},
        headers=auth_headers,
    )
    assert r.status_code == 201 and r.json()["updated"] == 2
    ov = (await client.get("/api/checks/overview", headers=auth_headers)).json()
    assert ov["total"] == 2 and all(c["group_name"] == "G" for c in ov["checks"])
