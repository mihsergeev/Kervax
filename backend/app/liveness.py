"""Недоступен: молчит агент или сам сервер.

Алерт "недоступен" срабатывает, когда замолчал агент, и по нему не понять, что чинить: агент
(упал, не может достучаться до панели) или сам сервер (лежит, нет сети). В момент алерта
панель стучится к серверу сама:
- порт открыт - машина жива, молчит агент или его связь с панелью;
- отказ (RST) на порту, который был открыт, - адрес отвечает, машина в сети, но сервис на порту
  не работает: похоже на перезагрузку;
- ни ответа, ни отказа - лежит сервер или сеть до него. Если порты закрыты для панели
  файрволом, такая проверка ничего не доказывает, это сказано в тексте.

Эталон: раз в сутки, пока сервер на связи, панель проверяет то же самое и запоминает
(servers.liveness_base). На проде из 43 серверов до 9 панель не достукивается и на связи: порты
закрыты для нее. У таких "не отвечает" ничего не значит, и алерт говорит, что проверить нельзя. А
если на связи отвечал, а теперь молчит, - лежит сервер или сеть, без оговорок.

Куда стучаться: порты, открытые снаружи по последней проверке (app/open_ports.py), на адресах,
где отвечает именно эта нода (адрес шлюза NAT с чужим SSH отброшен, open_ports.foreign), плюс SSH
на собственных публичных адресах ноды и на адресе, заданном вручную (agent_ip). По частному
адресу у панели может отвечать другая машина, поэтому у SSH сверяется версия OpenSSH в баннере
с той, что у sshd ноды.

Адрес, который есть у нескольких серверов панели (общий фронт или балансировщик, шлюз NAT,
плавающий адрес), отвечает и тогда, когда одна из машин за ним лежит. Обычные порты на таком
адресе не в счет, остается SSH со сверкой баннера (shared)."""

from __future__ import annotations

import asyncio
import ipaddress
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app import bg_tasks, open_ports, report_data
from app.models import Server

log = logging.getLogger("kervax.liveness")

_MAX = 6
# портов SSH из отчета ноды: sshd слушает один-два, остальное - кривой или подложный отчет
_MAX_SSH_PORTS = 3
BASE_EVERY = timedelta(hours=24)
_LOOK_EVERY = timedelta(minutes=10)
_BASE_BATCH = 12
# эталоны без этой версии считаются не снятыми: 1.4.244 судил и по общим адресам
BASE_V = 2
_running: asyncio.Task | None = None
_last_start: datetime | None = None


def _addrs(srv) -> set[str]:
    """Публичные адреса, по которым панель знает сервер."""
    ex = open_ports._ex(srv)
    out = {str(ip) for ip in ex.get("ips") or []}
    out |= {str(x["ip"]) for x in ex.get("ports") or [] if isinstance(x, dict) and x.get("ip")}
    out |= {str(ip) for ip in (srv.last_report or {}).get("ips") or []}
    out |= {str(getattr(srv, "agent_ip", "") or ""), str(getattr(srv, "external_ip", "") or "")}
    return {ip for ip in out if ip and open_ports.is_public(ip)}


def shared(servers) -> dict[int, frozenset[str]]:
    """Для каждого сервера - его адреса, которые есть и у других серверов панели."""
    by_ip: dict[str, set[int]] = {}
    addrs = {srv.id: _addrs(srv) for srv in servers}
    for sid, ips in addrs.items():
        for ip in ips:
            by_ip.setdefault(ip, set()).add(sid)
    return {sid: frozenset(ip for ip in ips if len(by_ip[ip]) > 1) for sid, ips in addrs.items()}


def _port(v) -> int | None:
    """Номер TCP-порта из отчета или эталона: 1-65535, иначе None ("²".isdigit() - тоже цифра, а
    int("²") падает, и одна нода роняла эталон связи всего парка)."""
    if isinstance(v, str) and v.isascii() and v.isdigit() and len(v) <= 5:
        v = int(v)
    if isinstance(v, bool) or not isinstance(v, int):
        return None
    return v if 0 < v < 65536 else None


def _pub(v) -> str | None:
    """Публичный адрес (open_ports.is_public) в каноническом виде; IPv6 с зоной (%eth0) - нет."""
    if not isinstance(v, str) or "%" in v:
        return None
    try:
        ip = str(ipaddress.ip_address(v.strip()))
    except ValueError:
        return None
    return ip if open_ports.is_public(ip) else None


def _own_ips(srv) -> list[str]:
    """Адреса интерфейсов из отчета ноды, по которым стучаться в SSH: как у проверки портов
    (open_ports.targets) - только публичные, без повторов, сначала подтвержденные панелью, не больше
    open_ports._MAX_IPS. Список ips шлет сама нода: иначе кривой или подложный отчет направлял
    панель на чужие адреса."""
    rep = srv.last_report or {}
    own: list[str] = []
    for v in rep.get("ips") if isinstance(rep.get("ips"), list) else []:
        ip = _pub(v)
        if ip and ip not in own:
            own.append(ip)
    sure = {_pub(getattr(srv, a, "") or "") for a in ("confirmed_ip4", "confirmed_ip6")}
    if getattr(srv, "external_ip_ok", False):
        sure.add(_pub(getattr(srv, "external_ip", "") or ""))
    own.sort(key=lambda ip: ip not in sure)
    return own[:open_ports._MAX_IPS]


def candidates(srv, common: frozenset[str] = frozenset()) -> list[tuple[str, int, bool]]:
    """(адрес, порт, сверять баннер SSH) - не больше _MAX, сначала проверенные снаружи. common -
    адреса, общие с другими серверами (shared): на них только SSH. Из отчета ноды - только
    публичные адреса (_own_ips) и не больше _MAX_SSH_PORTS портов SSH."""
    bad = set(open_ports.foreign(srv))
    ports = open_ports._ssh_block(srv).get("ports") or []
    ssh = sorted({p for p in map(_port, ports) if p})[:_MAX_SSH_PORTS] or [22]
    out: list[tuple[str, int, bool]] = []
    seen: set[tuple[str, int]] = set()

    def add(ip: str, port: int, check: bool) -> None:
        if ip in common and not check:
            return  # на общем адресе порт ответит и без этой машины
        if ip and (ip, port) not in seen and len(out) < _MAX:
            seen.add((ip, port))
            out.append((ip, port, check))

    # что отвечало, пока сервер был на связи, - первым
    manual = str(getattr(srv, "agent_ip", "") or "")
    base = getattr(srv, "liveness_base", None)
    if isinstance(base, dict) and base.get("where") and ":" in str(base["where"]):
        ip, _, port = str(base["where"]).rpartition(":")
        p = _port(port)
        if p and ip not in bad and (ip == manual or _pub(ip)):
            add(ip, p, p in ssh)
    for x in open_ports._ex(srv).get("ports") or []:
        if isinstance(x, dict) and x.get("state") == "open" and x.get("ip") not in bad:
            p = _port(x.get("port"))
            if p and _pub(x.get("ip")):
                add(str(x["ip"]), p, p in ssh)
    for ip in _own_ips(srv):
        if ip not in bad:
            for p in ssh:
                add(ip, p, True)
    if manual and manual not in bad:
        for p in ssh:
            add(manual, p, True)
    return out


def reachable(base) -> bool | None:
    """Достукивалась ли панель до сервера, пока он был на связи; None - эталона еще нет."""
    if not isinstance(base, dict) or "state" not in base or base.get("v") != BASE_V:
        return None
    return base["state"] in ("alive", "refused")


async def check(srv, offline: bool = True, common: frozenset[str] = frozenset()) -> dict | None:
    """{state: alive|refused|silent|blind, where: "адрес:порт", tried: [...]} или None, если
    стучаться некуда (агент не прислал ни адресов, ни портов). blind - сервер молчит, но панель и на
    связи до него не достукивалась, так что молчание ничего не значит. Стучимся все равно: эталон
    мог попасть на сбой сети, а ответ сервера полезен и тогда."""
    pairs = candidates(srv, common)
    if not pairs:
        return None
    base = getattr(srv, "liveness_base", None)
    node = open_ports._ssh_ver(str(open_ports._ssh_block(srv).get("banner") or ""))
    states = await asyncio.gather(*(open_ports.probe(ip, port, None) for ip, port, _c in pairs))
    alive, refused = [], []
    for (ip, port, chk), st in zip(pairs, states):
        where = f"{ip}:{port}"
        if st == "open":
            if chk and node:
                outside = open_ports._ssh_ver(await open_ports.ssh_banner(ip, port, None))
                if outside and outside != node:
                    continue  # отвечает другая машина
            alive.append(where)
        elif st == "closed":
            refused.append(where)
    tried = [f"{ip}:{port}" for ip, port, _c in pairs]
    if alive:
        return {"state": "alive", "where": alive[0], "tried": tried}
    if refused:
        return {"state": "refused", "where": refused[0], "tried": tried}
    out = {"state": "silent", "where": "", "tried": tried}
    if offline and reachable(base) is False:
        out["state"] = "blind"
    elif offline and reachable(base):
        out["was"] = str(base.get("where") or "")  # на связи отвечал: молчание - не файрвол
    return out


def short(res: dict) -> str:
    """То же одной строкой для чата (формат A): что видно с панели, без адресов и команд."""
    st = res.get("state")
    if st == "alive":
        return "машина отвечает, молчит агент"
    if st == "refused":
        return "адрес отвечает отказом, похоже на перезагрузку"
    if st == "blind":
        return ""
    return "машина не отвечает"


def text(res: dict) -> str:
    st = res.get("state")
    if st == "alive":
        return (f"с панели сервер отвечает ({res['where']}): машина жива, молчит агент или его связь с "
                "панелью - systemctl status kervax-agent")
    if st == "refused":
        return (f"адрес отвечает отказом ({res['where']}): машина в сети, но порт не слушается - похоже "
                "на перезагрузку или упавший сервис")
    if st == "blind":
        return "проверить с панели нельзя: и пока сервер на связи, панель до него не достукивается"
    tried = ", ".join(res.get("tried") or [])
    if res.get("was"):
        return (f"с панели сервер не отвечает ({tried}), хотя на связи отвечал ({res['was']}): лежит сам "
                "сервер или сеть до него")
    return (f"с панели сервер не отвечает ({tried}): лежит сам сервер или сеть до него. Если эти порты "
            "закрыты для панели файрволом, проверка ничего не говорит")


STAGE = "эталон связи с серверами"


async def _base_due(session_factory: async_sessionmaker[AsyncSession], now: datetime) -> int:
    """Эталон для серверов на связи, у кого его нет или он старше BASE_EVERY."""
    async with session_factory() as s:
        servers = list(await s.scalars(select(Server).where(Server.enabled.is_(True))))
    common = report_data.fleet(shared, servers)
    due = []
    for srv in servers:
        with report_data.apart(srv, STAGE):
            if srv.last_seen is None:
                continue
            seen = srv.last_seen if srv.last_seen.tzinfo else srv.last_seen.replace(tzinfo=timezone.utc)
            if now - seen > timedelta(minutes=3) or not candidates(srv, common.get(srv.id, frozenset())):
                continue
            base = srv.liveness_base if isinstance(srv.liveness_base, dict) else {}
            try:
                at = datetime.fromisoformat(str(base.get("ts") or "")) if base.get("v") == BASE_V else None
            except ValueError:
                at = None
            if at is None or now - at >= BASE_EVERY:
                due.append((at or datetime.min.replace(tzinfo=timezone.utc), srv))
    due.sort(key=lambda x: x[0])
    batch = [srv for _at, srv in due[:_BASE_BATCH]]
    if not batch:
        return 0
    res = await asyncio.gather(*(check(srv, offline=False, common=common.get(srv.id, frozenset())) for srv in batch),
                         return_exceptions=True)
    async with session_factory() as s:
        for srv, r in zip(batch, res):
            if isinstance(r, Exception) or r is None:
                continue
            row = await s.get(Server, srv.id)
            if row is not None:
                row.liveness_base = {"state": r["state"], "where": r["where"], "ts": now.isoformat(),
                                     "v": BASE_V}
        await s.commit()
    return len(batch)


async def start_baseline(session_factory: async_sessionmaker[AsyncSession], now: datetime) -> None:
    """Эталон фоном, как внешняя проверка портов: тик планировщика его не ждет (закрытый для
    панели порт отвечает только таймаутом)."""
    global _running, _last_start
    if _running is not None and not _running.done():
        return
    if _last_start is not None and now - _last_start < _LOOK_EVERY:
        return
    _last_start = now

    async def run() -> None:
        try:
            await _base_due(session_factory, now)
        except Exception:  # noqa: BLE001 - фоновая задача не должна ронять планировщик
            log.exception("эталон проверки связи упал")

    _running = bg_tasks.spawn(run(), "эталон связи")
