"""Скрипты Kervax на серверах отстали: helper старше того, что раздает панель, или helper не смог обновить
скрипт дампа (его правили руками, он чужой или доступен на запись не только root).

Панель показывала это только в карточке: старый helper не чинит того, что починено в новом, а дамп по
старому скрипту может сниматься неполным. Сразу после обновления панели отстает весь парк, поэтому:
- helper называем, когда он отстает OLD_AFTER: к этому времени плейбук обычно уже прошел. Скрипт дампа -
  через DUMP_AFTER;
- одно сообщение на все серверы и не чаще раза в сутки. Повод - новое, о прежнем второй раз не говорим:
  сказанное помнится, пока не обновят.
Отбоя нет: пункт закрывает прогон плейбука."""
from __future__ import annotations

import html
import json
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from app import alert_mode, alerts, dump_reason, report_data, settings_store, tg_buttons, tg_fmt
from app.models import AppSetting, Server
from app.setup_scripts import current_setup_versions, setup_needed

KIND = "helper_old"
KEY = "helper_old_digest"  # app_settings: {"at": когда ушла, "said": ["<сервер>:<ключ>"]}
OLD_AFTER = timedelta(days=3)
DUMP_AFTER = timedelta(hours=1)
PERIOD = timedelta(days=1)
EVERY = timedelta(minutes=10)  # чаще отчеты всего парка ради сводки не читаем
_DUMP = "dump:"


def _ver(v: object) -> tuple[int, ...]:
    try:
        return tuple(int(x) for x in str(v).split("."))
    except ValueError:
        return (0,)


def stale(srv: Server, cur: dict[str, str]) -> dict[str, str]:
    """{ключ: что отстало}. Сколько это длится, помнит alert_state["uncov"] (collector._track_uncovered)."""
    rep, out = srv.last_report or {}, {}
    have = rep.get("setup_versions")
    for name, now_ver in sorted(cur.items()) if isinstance(have, dict) and not srv.skip_kervax_updates else ():
        inst = have.get(name)
        if inst is not None and _ver(inst) < _ver(now_ver) and setup_needed(
                name, rep, srv.alert_mutes, relay=srv.relay_enabled, gre=srv.gre_enabled, mirror=srv.backup_mirror_role):
            out[f"old:{name}"] = f"{name} {inst}, есть {now_ver}"
    for d in (rep.get("backup") or {}).get("dumps") or []:
        if isinstance(d, dict) and (why := dump_reason.legacy_line(d)):
            slot = "@".join(str(x) for x in (d.get("engine") or "?", d.get("container")) if x)
            out[f"{_DUMP}{slot}:{d['legacy']}"] = f"{slot}: {why}"
    return out


def _due(srv: Server, cur: dict[str, str], now: datetime) -> dict[str, str]:
    since = (srv.alert_state or {}).get("uncov") or {}
    return {k: v for k, v in stale(srv, cur).items() if k in since
            and now - datetime.fromisoformat(since[k]) >= (DUMP_AFTER if k.startswith(_DUMP) else OLD_AFTER)}


def _short(rows: list[tuple[Server, dict[str, str]]], base: str) -> str:
    old = sum(any(not k.startswith(_DUMP) for k in ks) for _s, ks in rows)
    dumps = sum(k.startswith(_DUMP) for _s, ks in rows for k in ks)
    what = [f"helper'ы отстали от панели: {old} {alerts._servers_word(old)}"] if old else []  # noqa: SLF001
    what += [f"не обновлены скрипты дампов: {dumps}"] if dumps else []
    names = ", ".join(tg_fmt.link(tg_fmt.field(s.name or "", 48), f"{base}/?server={s.id}" if base else "")
                      for s, _ks in rows[:tg_fmt.NAMES_MAX])
    more = len(rows) - tg_fmt.NAMES_MAX
    head = tg_fmt.link("Скрипты Kervax", f"{base}/?section=servers" if base else "")
    return "\n".join([f"🧰 <b>{head}</b>: {len(rows)} {alerts._servers_word(len(rows))}",  # noqa: SLF001
                      html.escape(tg_fmt.cap(", ".join(what)), quote=False),
                      names + (f" и еще {more}" if more > 0 else "")])


async def digest(factory, settings, now: datetime) -> None:
    from app import collector
    async with factory() as session:
        cfg = await settings_store.get_alert_config(session, settings)
        rule = (await settings_store.get_server_alert_rules(session)).get(KIND) or {}
        if await settings_store.get_muted(session) or not rule.get("enabled") or not alerts.alerts_enabled(cfg):
            return
        try:
            was = json.loads(await settings_store.get_raw(session, KEY) or "{}")
        except ValueError:
            was = {}
        servers = list(await session.scalars(select(Server).where(Server.enabled.is_(True)).order_by(Server.name)))
    cur = current_setup_versions()
    rows: list[tuple[Server, dict[str, str]]] = []
    held: set[str] = set()  # отстает сейчас, пора об этом говорить или нет
    for srv in servers:
        with report_data.apart(srv, "сводка отставших скриптов"):
            held |= {f"{srv.id}:{k}" for k in stale(srv, cur)}
            quiet = (srv.snooze_until is not None and collector._aware(srv.snooze_until) > now  # noqa: SLF001
                     or KIND in (srv.alert_mutes or []) or alert_mode.quiet_now(srv, KIND, 1))
            if quiet or not collector.seen_online(srv, now) or not collector._rule_scope_ok(rule, srv):  # noqa: SLF001
                continue
            if ks := _due(srv, cur, now):
                rows.append((srv, ks))
    said = set(was.get("said") or []) & held  # обновили - забыли: отстанет снова - скажем
    due = {f"{s.id}:{k}" for s, ks in rows for k in ks}
    at = datetime.fromtimestamp(float(was.get("at") or 0), timezone.utc)

    def value(names: set[str], when: datetime) -> str:
        return json.dumps({"at": int(when.timestamp()), "said": sorted(names)})

    if not due - said or now - at < PERIOD:
        if said != set(was.get("said") or []):
            async with factory() as session:
                await settings_store.set_raw(session, KEY, value(said, at))
                await session.commit()
        return
    lines = "\n".join(f"• {html.escape(s.name or '', quote=False)}: {html.escape('; '.join(ks.values()), quote=False)}"
                      for s, ks in rows)
    hosts = [s.name or "" for s, ks in rows if any(not k.startswith(_DUMP) for k in ks)]
    cmd = html.escape(collector._UNCOV_HELPERS.format(",".join(hosts)), quote=False) if hosts else "в разделе Бэкапы"  # noqa: SLF001
    default = settings_store.SERVER_ALERT_KINDS[KIND][1]
    try:
        body = (rule.get("text") or default).format(list=lines, cmd=cmd, n=len(rows))
    except (KeyError, IndexError, ValueError):
        body = default.format(list=lines, cmd=cmd, n=len(rows))
    short = _short(rows, settings.panel_url.rstrip("/"))
    msg = alerts.Msg(short, "servers", "", kind=KIND, full=f"🧰 {body}", line=" - ".join(short.split("\n")[:2]))
    msg.notice = {"stream": f"panel:{KIND}", "phase": "event", "level": 1, "members": sorted(due),
                  "observed_at": now.isoformat(),
                  "occurrence": now.astimezone(tg_buttons.zone(cfg.get("tz") or "Europe/Moscow")).date().isoformat()}

    async def admitted(session) -> None:
        await session.merge(AppSetting(key=KEY, value=value(said | due, now)))

    await alerts.dispatch(cfg, True, [msg], int(cfg.get("flood_threshold", 6)), parse_mode="HTML",
                          session_factory=factory, on_accept=admitted, now=now)
