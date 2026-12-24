"""Один монитор с неудобным ответом не должен останавливать запись проверок остальных."""
from types import SimpleNamespace

import dns.asyncresolver
import dns.rdata
import pytest
from sqlalchemy import select

from app import checks, collector
from app.config import get_settings
from app.models import Check, CheckIncident


def _f(client):
    return client._transport.app.state.session_factory  # noqa: SLF001


async def _down(check):
    return checks.CheckOutcome("down", message="HTTP 503")


async def _two(f, **bad):
    async with f() as s:
        s.add_all([Check(name="bad", enabled=True, alert_after_failures=1, allow_internal_target=False, **bad),
                   Check(name="shop", type="http", target="https://shop.example.com", enabled=True,
                         alert_after_failures=1, allow_internal_target=False)])
        await s.commit()


async def _shop_is_down(f):
    async with f() as s:
        shop = await s.scalar(select(Check).where(Check.name == "shop"))
        return shop.last_status, len(list(await s.scalars(select(CheckIncident).where(CheckIncident.check_id == shop.id))))


@pytest.mark.pg
async def test_txt_record_with_a_zero_byte(client, monkeypatch):
    """TXT с нулевым байтом (его пишет владелец чужого домена): PostgreSQL такой текст не принимает."""
    f = _f(client)
    rec = dns.rdata.from_text("IN", "TXT", '"token=\\000abc"')

    async def resolve(self, *_a, **_kw):
        return SimpleNamespace(rrset=[rec])

    monkeypatch.setattr(dns.asyncresolver.Resolver, "resolve", resolve)
    monkeypatch.setitem(checks._RUNNERS, "http", _down)
    await _two(f, type="dns", target="example.net", dns_type="TXT", dns_server="1.1.1.1")
    err = None
    try:
        await collector.run_due_checks(f, get_settings())
    except Exception as exc:  # noqa: BLE001
        err = f"{type(exc).__name__}: {str(exc)[:200]}"
    assert await _shop_is_down(f) == ("down", 1), err


@pytest.mark.pg
async def test_one_monitor_failing_to_save(client, monkeypatch):
    f = _f(client)
    monkeypatch.setitem(checks._RUNNERS, "http", _down)
    monkeypatch.setitem(checks._RUNNERS, "tcp_port", _down)
    await _two(f, type="tcp_port", target="db.example.com", port=5432)
    real = collector.record_outcome

    async def record(session, row, *a, **kw):
        if row.name == "bad":
            raise ValueError("не записалось")
        return await real(session, row, *a, **kw)

    monkeypatch.setattr(collector, "record_outcome", record)
    said = []
    monkeypatch.setattr(collector.heartbeat, "stage_partial", lambda stage, what: said.append((stage, what)))
    err = None
    try:
        await collector.run_due_checks(f, get_settings())
    except Exception as exc:  # noqa: BLE001
        err = f"{type(exc).__name__}: {exc}"
    assert await _shop_is_down(f) == ("down", 1), err
    assert said == [("мониторы", "bad")]
