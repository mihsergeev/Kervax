"""Молчащий сервер заглушен, а за ним лежит то, о чем не просили молчать: одна сводка.

Пока сервер молчит, алерты стоящего за ним придержаны (app/parents.py): они строкой в его "не на связи".
Если это "не на связи" заглушено, о серверах и сайтах за ним не говорил никто. Теперь приходит одно
сообщение: какой сервер молчит и что за ним недоступно.

Когда:
- у сервера заглушен или отложен именно "недоступен", он отмечен известной проблемой или снузом
  приглушен весь. Снуз - про сам сервер, на стоящих за ним он не действует;
- сервер на обслуживании - нет: окно действует и на стоящих за ним. Снят с наблюдения - тоже нет: он не
  считается молчащим, и стоящие за ним алертят сами;
- о сервере успели сказать до заглушки - названо уже все, что за ним лежало (SAID); сводка только о новом,
  а поднявшееся и упавшее снова - новое;
- правило "недоступен" выключено или не про этот сервер - то же, что заглушка: о нем не скажут;
- в сводку попадает то, о чем пришел бы свой алерт: выдержка, снуз, заглушки, известные проблемы, окна и
  правила серверов и мониторов действуют как обычно.

Цепочка молчащих - одна сводка, у ближайшего к корню. Группа устроена как у мониторов одного места
(app/site_group.py): новые упавшие правят сообщение, отбой один. Сервер вернулся, а стоящее за ним лежит -
дальше обычные алерты, из сводки оно уходит молча.

Доступы: у каждого упавшего своя часть сообщения со своей группой, текст собирается на получателя
(alert_delivery._behind_views). Имен, которых человек не видит в панели, в нем нет, самого сервера тоже."""
from __future__ import annotations

import html
import json
import logging
from datetime import datetime

from sqlalchemy import or_, select, update

from app import alerts, notification_store, site_flap, site_group, srv_short, tg_fmt
from app import expiry_snooze, known as known_mod, oom as oom_mod, parents as parents_mod
from app.models import AppSetting, Check, CheckIncident

log = logging.getLogger("kervax.behind")

SAID = "offline_behind"  # alert_state: что лежало за сервером, когда о нем самом сказали
NAME_LEN = 40
_HIDDEN = "Сервер не из ваших групп"


def chain(sid: int | None, parent: dict[int, int], silent: set[int], maint: set[int]) -> list[int]:
    """Молчащие подряд от sid к корню, ближайший к корню последним. На обслуживании хоть один - пусто."""
    out: list[int] = []
    while sid in silent and sid not in out:
        out.append(sid)
        sid = parent.get(sid)
    return [] if sid in maint or maint & set(out) else out


def quiet_server(s, now: datetime) -> bool:
    """О том, что сервер недоступен, сейчас не скажут: заглушили люди."""
    from app import collector
    return bool((s.snooze_until is not None and collector._aware(s.snooze_until) > now)
                or collector._muted("offline", 1, oom_mod.mutes_now(s, now))
                or known_mod.covers((s.known_issues or {}).get("offline"), 1, None))


def quiet_check(c, now: datetime, maint: set[int], rule: dict | None) -> bool:
    from app import collector
    kn = c.known_issue
    return bool((c.snooze_until is not None and collector._aware(c.snooze_until) > now) or c.id in maint
                or "down" in (c.alert_mutes or [])
                or isinstance(kn, dict) and not known_mod.expired(kn, now)
                or expiry_snooze.expired_domain_muted(c.domain_days, c.expiry_snooze)
                or rule and (not rule["enabled"] or not collector._site_scope_ok(rule, c.id, c.group_name or "")))


def due_check(c, started: datetime | None, now: datetime) -> bool:
    """Монитор лежит столько, что пришел бы его алерт (как collector.record_outcome)."""
    from app import collector
    ep = site_flap.level(c.flap_state)
    if c.last_status != "down" or ep == "down" or (c.consecutive_fails or 0) < max(c.alert_after_failures or 1, 1):
        return False
    return ep != "flaky" or started is not None and now - collector._aware(started) >= site_flap.WORSE


# --- тексты ---

def _member(kind: str, row, base: str) -> dict:
    """kind: s - сервер, c - монитор."""
    return {"id": row.id, "name": row.name, "group": row.group_name or "", "typ": "server" if kind == "s" else row.type,
            "section": "servers" if kind == "s" else "sites",
            "url": f"{base}/?{'server' if kind == 's' else 'check'}={row.id}" if base else ""}


def _sites_word(n: int, typs: set[str]) -> str:
    if typs != {"http"}:
        return site_group._plural(n)  # noqa: SLF001
    if n % 10 == 1 and n % 100 != 11:
        return "сайт"
    return "сайта" if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14 else "сайтов"


def _split(members: list[dict]) -> tuple[str, list[str]]:
    """("2 сервера и 3 сайта", строки с именами)."""
    srv = [m for m in members if m["typ"] == "server"]
    chk = [m for m in members if m["typ"] != "server"]
    typs = {m["typ"] for m in chk}
    counts = [f"{len(srv)} {alerts._servers_word(len(srv))}"] if srv else []  # noqa: SLF001
    counts += [f"{len(chk)} {_sites_word(len(chk), typs)}"] if chk else []
    rows = []
    for label, items in (("Серверы", srv), ("Сайты" if typs == {"http"} else "Мониторы", chk)):
        if items:
            shown = ", ".join(tg_fmt.link(tg_fmt.field(m["name"], NAME_LEN), m["url"]) for m in items[:tg_fmt.NAMES_MAX])
            more = len(items) - tg_fmt.NAMES_MAX
            rows.append(f"{label}: {shown}" + (f" и еще {more}" if more > 0 else ""))
    return " и ".join(counts), rows


def view(spec: dict, seen: set[tuple[str, str]], skip: set[str] = frozenset()) -> alerts.Msg | None:
    """Сообщение для получателя: seen - разделы и группы, которые он видит, skip - ленты, которые к
    отправке отпали (заглушили, сняли с наблюдения)."""
    members = [m for m in spec["members"] if (m["section"], m["group"]) in seen and m["stream"] not in skip]
    if not members:
        return None
    root = spec["root"]
    head = (tg_fmt.link(tg_fmt.field(root["name"], NAME_LEN), root["url"])
            if ("servers", root["group"]) in seen else html.escape(_HIDDEN))
    counts, rows = _split(members)
    one = len(members) == 1
    if spec["back"]:
        text = tg_fmt.recovery(head, f"за ним снова {'доступен' if one else 'доступны'} {counts}")
        line = text
    else:
        icon = srv_short.icon("offline", 2)
        what = f"за ним {'недоступен' if one else 'недоступны'} {counts}"
        text = f"{icon} {head}\n<b>Не на связи (алерт заглушен), {html.escape(what)}</b>"
        line = f"{icon} {head}: молчит (заглушен), {html.escape(what)}"
    text = "\n".join([text, *rows])
    return alerts.Msg(text, "", "", kind="offline", recovery=spec["back"], full=text, line=line)


def _part(g: dict, mid: str, m: dict, now: datetime, back: bool, edit: bool) -> alerts.Msg:
    """Часть сводки об одном упавшем: решает, кому она идет, и ложится строкой в историю. Молчащий
    сервер не назван: историю видят и те, кому он не виден."""
    head = tg_fmt.link(m["name"], m["url"])
    server = m["typ"] == "server"
    if back:
        text = tg_fmt.recovery(head, "снова на связи" if server else "снова отвечает")
    else:
        text = tg_fmt.render("🔴📡" if server else "🔴🌐", head, "Не на связи" if server else "Не отвечает",
                             ["Лежит за сервером, который молчит и заглушен"])
    out = alerts.Msg(text, m["section"], m["group"], kind="offline" if server else "down", target=m["name"],
                     recovery=back, full=text)
    out.notice = {"stream": m["stream"], "phase": "recovery" if back else "fire", "observed_at": now.isoformat(),
                  "source_id" if server else "check_id": m["id"], "members": [], "level": 0 if back else 2,
                  "occurrence": f"{g['id']}:{mid}:{'back' if back else 'fire'}", "behind": g["id"], "critical": True}
    if edit:
        out.notice["edit_group"] = g["id"]
    return out


def _message(g: dict, mids: list[str], now: datetime, *, back: bool = False, edit: bool = False) -> alerts.Msg:
    names = mids if back else list(g["members"])
    spec = {"back": back, "members": [g["members"][k] for k in names],
            "root": {"name": g["label"], "url": g["url"], "group": g["grp"]}}
    everyone = {(m["section"], m["group"]) for m in spec["members"]} | {("servers", g["grp"])}
    out = view(spec, everyone)
    out.parts = [_part(g, k, g["members"][k], now, back, edit) for k in mids]
    out.notice = {"behind": g["id"], "view": spec, "group_messages": list(g.get("msgs") or [])}
    if edit:
        out.notice["edit_group"] = g["id"]
    return out


# --- состояние ---

async def _store(session, changes: dict[str, dict | None]) -> None:
    """Записать группы (None - закрыта). Куда ушло сообщение, тем временем пишет доставка: не затираем."""
    key = site_group.BEHIND_KEY
    await session.execute(update(AppSetting).where(AppSetting.key == key).values(value=AppSetting.value))
    row = await session.get(AppSetting, key, with_for_update=True, populate_existing=True)
    current = await site_group.load(session, key)
    for gid, g in changes.items():
        old = current.pop(gid, None) or {}
        if g is not None:
            msgs = list(old.get("msgs") or []) if old else list(g.get("msgs") or [])
            current[gid] = {**g, "msgs": msgs}
    value = json.dumps(current, ensure_ascii=False) if current else ""
    # не site_group.save: он фиксирует транзакцию, а событие и состояние должны лечь вместе
    if row is None:
        session.add(AppSetting(key=key, value=value))
        await session.flush()
    else:
        row.value = value


async def tick(factory, cfg: dict, now: datetime, *, servers, silent: set[int], maint: tuple[set[int], set[int]],
               idx, levels: dict[int, int], states: dict[int, dict], apply, srv_rule: dict, site_rule: dict | None,
               base: str, threshold: int) -> None:
    """Сводки за проход серверных алертов, под его блокировкой и после его отправок: states уже знает,
    о чем сказано. levels - дошло ли молчание сервера до алерта."""
    from app import collector
    maint_srv, maint_chk = maint
    srv = {s.id: s for s in servers}
    told = {i for i, st in states.items() if int(st.get("offline") or 0) > 0}
    for i, st in states.items():
        if i not in told and st.get(SAID) is not None:
            apply(i, SAID, None)
    async with factory() as session:
        before = await site_group.load(session, site_group.BEHIND_KEY)
        if not before and not silent:
            return
        want = [int(k[2:]) for g in before.values() for k in g.get("members") or {} if k.startswith("c:")]
        checks = {c.id: c for c in await session.scalars(select(Check).where(
            Check.enabled.is_(True), or_(Check.last_status == "down", Check.id.in_(want))))}
        incidents = {i: (at, bool(said or queued)) for i, at, said, queued in (await session.execute(select(
            CheckIncident.check_id, CheckIncident.started_at, CheckIncident.notified, CheckIncident.notice_queued)
            .where(CheckIncident.ended_at.is_(None), CheckIncident.check_id.in_(list(checks))))).all()}
    groups = json.loads(json.dumps(before))

    def unsaid(s) -> bool:
        """О том, что сервер недоступен, не скажут: заглушили или правило не про него."""
        return quiet_server(s, now) or not srv_rule["enabled"] or not collector._rule_scope_ok(srv_rule, s)

    own = {f"s:{i}" for i in told} | {f"c:{i}" for i, (_at, said) in incidents.items() if said}

    def hushed(mid: str) -> bool:
        kind, _, num = mid.partition(":")
        if kind == "c":
            return quiet_check(checks[int(num)], now, maint_chk, site_rule)
        s = srv[int(num)]
        return unsaid(s) or s.id in maint_srv

    messages: list[alerts.Msg] = []
    after: list[tuple[str, dict | None]] = []  # что записать, когда сообщение с этим номером принято
    closed: list[str] = []  # ленты, закрытые без сообщения

    # открытые сводки: кто вернулся, кто ушел в обычные алерты
    for gid, g in list(groups.items()):
        root, mem = srv.get(g["srv"]), g["members"]
        back = g["srv"] not in silent
        if back:
            g.setdefault("back", now.isoformat())
        else:
            g.pop("back", None)
        late = back and now - (site_group.ts(g["back"]) or now) > site_group.PARTIAL
        announced = root is not None and root.id in told and not unsaid(root) and not g.get("told")
        ok: dict[str, datetime | None] = {}
        for mid in list(mem):
            row = (srv if mid.startswith("s:") else checks).get(int(mid[2:]))
            up = row is not None and (collector.seen_online(row, now) if mid.startswith("s:")
                                      else row.last_status in ("up", "degraded"))
            ok[mid] = site_group.ok_since(g, mid, up, now)
            # сняли с наблюдения, заглушили, о сервере сказали самом, дальше свой алерт или ждать нечего
            if row is None or announced or not up and (mid in own or late or hushed(mid)):
                closed.append(mem.pop(mid)["stream"])
                g["ok"].pop(mid, None)
                ok.pop(mid)
        if not mem:
            groups.pop(gid)
        elif all(t is not None and (back or (now - t).total_seconds() >= collector._SETTLE_S) for t in ok.values()):
            messages.append(_message(g, list(mem), now, back=True))
            after.append((gid, None))
            groups.pop(gid)

    # Что названо в "не на связи" самих серверов. Пишем, как только о сервере сказали, даже пустым: иначе
    # первое, что упадет за заглушенным позже, сошло бы за названное. Поднявшееся вычеркиваем
    down = {f"s:{i}" for i in silent} | {f"c:{i}" for i, c in checks.items() if c.last_status == "down"}
    named: dict[int, set[str]] = {i: set(states[i][SAID]) & down for i in told & silent if states[i].get(SAID) is not None}
    if fresh := told & silent - named.keys():
        named.update((i, set()) for i in fresh)
        for mid in down:
            row = (srv if mid.startswith("s:") else checks).get(int(mid[2:]))
            for pid in [] if row is None else [row.parent_id] if mid.startswith("s:") else [
                    p for p, _why in parents_mod.parents_of(row, idx)]:
                for i in fresh.intersection(chain(pid, idx.parent, silent, set())):
                    named[i].add(mid)
    for i, mids in named.items():
        if states[i].get(SAID) != sorted(mids):
            apply(i, SAID, sorted(mids))

    # новое: лежит за молчащим и заглушенным
    busy = {mid for g in groups.values() for mid in g["members"]} | {
        mid for gid, _ in after for mid in before[gid].get("members") or {}}
    found: dict[int, dict[str, tuple]] = {}
    for s in sorted(servers, key=lambda s: s.name):
        if s.id in silent and levels.get(s.id) and s.id not in told and f"s:{s.id}" not in busy:
            if way := chain(s.parent_id, idx.parent, silent, maint_srv):
                if not hushed(f"s:{s.id}"):
                    found.setdefault(way[-1], {})[f"s:{s.id}"] = (s, way)
    for c in sorted(checks.values(), key=lambda c: c.name):
        mid = f"c:{c.id}"
        if mid in own or mid in busy or not due_check(c, incidents.get(c.id, (None,))[0], now):
            continue
        for pid, _why in parents_mod.parents_of(c, idx):
            if (way := chain(pid, idx.parent, silent, maint_srv)) and not hushed(mid):
                found.setdefault(way[-1], {})[mid] = (c, way)
    for top, items in found.items():
        root = srv.get(top)
        if root is None or not levels.get(top):
            continue
        # названо у любого из молчащих по пути, а не только у ближайшего к корню
        items = {k: v for k, v in items.items() if not any(k in named.get(i, ()) for i in v[1])}
        if not items or not unsaid(root):
            continue
        g = next((g for g in groups.values() for _row, way in items.values() if g["srv"] in way), None)
        edit = g is not None
        if g is None:
            g = site_group.new_group(f"behind:{top}", "down", root.name, top, now)
            g.update(id=site_group.BEHIND_ID + g["id"], grp=root.group_name or "", solo=False, told=top in told,
                     url=f"{base}/?server={top}" if base else "")
            groups[g["id"]] = g
        for mid, (row, _way) in items.items():
            g["members"][mid] = {**_member(mid[0], row, base), "stream": f"behind:{mid}"}
        g["last"] = now.isoformat()
        messages.append(_message(g, list(items), now, edit=edit))
        after.append((g["id"], g))

    waiting = {gid for gid, _ in after}
    quiet = {gid: groups.get(gid) for gid in before if gid not in waiting and groups.get(gid) != before[gid]}
    if quiet or closed:
        async with factory() as session, session.begin():
            for stream in closed:
                await notification_store.close(session, stream)
            if quiet:
                await _store(session, quiet)
    if not messages:
        return
    done: set[int] = set()

    async def accept(session, complete) -> None:
        fresh = set(complete) - done
        if fresh:
            done.update(fresh)
            await _store(session, {after[i][0]: after[i][1] for i in sorted(fresh)})

    await alerts.dispatch(cfg, True, messages, threshold, parse_mode="HTML", session_factory=factory,
                          on_accept=accept, now=now)
