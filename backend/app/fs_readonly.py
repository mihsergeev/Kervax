"""Раздел перешел в режим только для чтения (агент 2.82, disks[].ro).

Ядро само закрывает запись, когда ломается файловая система или диск под ней: ext4 с
errors=remount-ro, btrfs, аварийная остановка XFS. Сервер отвечает, графики идут, а базы и
сервисы на этом разделе стоят. Проблема критичная в любом режиме алертов.

Отдельный вид, а не disk_health: та живет на блоке helper'а и без него молчит, а ее мьют "до замены
диска" (app/disk_mute.py) заглушил бы ровно то, чем умирающий диск кончается.

Что говорит агент (agent/rofs.go), ro у раздела:
- ""     - пишется;
- "err"  - запись закрыло ядро;
- "boot" - корень только для чтения, хотя в /etc/fstab он с записью (остался таким после загрузки или
  его перемонтировали);
- "set"  - смонтирован только для чтения намеренно, алерта нет;
- "unk", незнакомое значение или нет поля - неизвестно: ни алерта, ни отбоя. "unk" видно меткой в
  карточке.

Отбой - когда раздел снова пишется. Объявленный раздел, который стал "set" (перемонтировали
руками, чтобы снять копию) или неизвестен, держится. Пропавший из отчета (отмонтировали для
fsck) держится GONE_HOLD, потом алерт закрывается без "снова пишется": этого никто не видел.
"Починили" закрывает и "set", и снятый раздел сразу: человек знает, что сделал.

Чего алерт не видит:
- разделы меньше 2 ГиБ и все под /home и /root (агент их не показывает);
- отказ, о котором ядро еще не знает: диск умер, а на раздел никто не писал;
- "unk": /proc закрыт (hidepid), само устройство только для чтения, та же ФС смонтирована еще где-то
  только для чтения, у ext4 были ошибки, а строки о ней журнал ядра уже вытеснил (на ядрах 5.15 и 6.1,
  на новых - только если агенту не открыть корень раздела), или диск под ext4 пропал из системы, а ядро
  запись еще не закрыло;
- ext4 с признаком read-only (tune2fs) и btrfs seed похожи на сбой: алерт будет, хотя так задумано."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from app import disk_fix, disk_forecast, tg_fmt

KIND = "fs_readonly"
MUTE_PREFIX = "rofs:"
LEVEL = 3
# fsck большого раздела идет часами
GONE_HOLD = timedelta(hours=6)
GONE_WHY = "раздел больше не смонтирован, пишется ли он, неизвестно"

BAD = ("err", "boot")
_KNOWN = ("", "set", *BAD)
_NAME_MAX = 120

# Команды постоянные: имя раздела и устройства называет нода, в команду они не идут
_FSCK = {"ext2": "fsck -f", "ext3": "fsck -f", "ext4": "fsck -f", "xfs": "xfs_repair", "btrfs": "btrfs check"}
_TODO = ("что делать: причина - в журнале ядра (sudo dmesg -T), снять копию данных, пока раздел читается, "
         "проверить диск (SMART), затем {fsck} на отмонтированном разделе и перезагрузка")


def _name(v: object) -> str:
    return disk_fix.clean(v)[:_NAME_MAX] if isinstance(v, str) else ""


def states(rep: dict) -> dict[str, dict] | None:
    """{точка: {mount, ro, dev, fs}}, ro None - неизвестно. None - агент о записи не говорит (старше
    2.82 или разделы не прочитаны)."""
    disks = list(disk_forecast.disk_inventory((rep or {}).get("disks")))
    if not any("ro" in d for d in disks):
        return None
    out: dict[str, dict] = {}
    for d in disks:
        ro = d.get("ro")
        row = {"mount": d["mount"], "ro": ro if isinstance(ro, str) and ro in _KNOWN else None,
               "dev": _name(d.get("dev")), "fs": _name(d.get("fs"))}
        if (out.get(d["mount"]) or {}).get("ro") not in BAD:
            out[d["mount"]] = row
    return out


def _told(state: dict) -> set[str]:
    """О каких разделах алерт открыт."""
    if not state.get(KIND):
        return set()
    sig = state.get(f"{KIND}_sig")
    return {str(m) for m in sig} if isinstance(sig, list) else set()


def _since(v: object, now: datetime) -> datetime:
    try:
        t = datetime.fromisoformat(str(v))
    except ValueError:
        return now
    return min(t if t.tzinfo else t.replace(tzinfo=timezone.utc), now)


def _text(row: dict) -> str:
    mount = _name(row["mount"])
    where = ", ".join(x for x in (row.get("dev"), row.get("fs")) if x)
    name = f"раздел {mount}" + (f" ({where})" if where else "")
    if row["ro"] == "err":
        return f"{name} только для чтения: ядро закрыло запись после ошибки файловой системы или диска"
    if row["ro"] == "boot":
        return f"{name} только для чтения, хотя в /etc/fstab он с записью"
    if row["ro"] == "set":
        return f"{name} смонтирован только для чтения, до этого запись на него закрыло ядро"
    if row.get("gone"):
        return f"{name} был только для чтения, сейчас не смонтирован"
    return f"{name} был только для чтения, свежих данных о нем нет"


def look(rep: dict, state: dict, muted: set[str], now: datetime) -> dict | None:
    """Что сейчас с записью на разделы: {rows, hold, gone, back}. None - неизвестно. rows - беды (и
    объявленные, о возврате которых не известно), hold - с какого момента объявленного раздела нет в
    отчете, gone - объявленные, которых нет дольше GONE_HOLD, back - объявленные, которые снова пишутся,
    healed - о ком прежнее сообщение больше не в счет: новый сбой такого раздела - новость."""
    cur = states(rep)
    if cur is None:
        return None
    told = _told(state) - muted
    rows = [r for m, r in cur.items() if m not in muted and (r["ro"] in BAD or (m in told and r["ro"] != ""))]
    prev = state.get(f"{KIND}_hold")
    prev = prev if isinstance(prev, dict) else {}
    hold, gone = {}, []
    for m in sorted(told - cur.keys()):
        since = _since(prev[m], now) if m in prev else now
        if now - since >= GONE_HOLD:
            gone.append(m)
            continue
        hold[m] = since.isoformat()
        rows.append({"mount": m, "ro": None, "gone": True})
    return {"rows": [{**r, "key": r["mount"], "text": _text(r)} for r in sorted(rows, key=lambda r: r["mount"])],
            "hold": hold, "gone": gone,
            "back": sorted(m for m in told if m in cur and cur[m]["ro"] == ""),
            "healed": gone + [m for m in cur if cur[m]["ro"] == ""]}


def condition(rep: dict, state: dict, muted: set[str], now: datetime) -> tuple[int, dict] | None:
    """Условие для цикла алертов (collector._server_conditions)."""
    seen = look(rep, state, muted, now)
    if seen is None:
        return None
    rows = seen["rows"]
    fsck = {_FSCK[r["fs"]] for r in rows if r.get("fs") in _FSCK}
    todo = _TODO.format(fsck=fsck.pop() if len(fsck) == 1 else "проверка файловой системы")
    ctx = {"level": LEVEL if rows else 0, "items": rows, "sig": [r["key"] for r in rows],
           "detail": "\n".join([*(r["text"] for r in rows), "сервер отвечает, но базы и сервисы на разделе "
                                "писать не могут", todo]) if rows else "",
           "parts": [(r["key"], r["text"]) for r in rows], "sep": "\n", "hold": seen["hold"],
           "back": seen["back"], "healed": seen["healed"]}
    if not rows and seen["gone"] and not seen["back"]:
        ctx["_unknown"] = GONE_WHY
    return (LEVEL if rows else 0), ctx


def broken(ctx: dict) -> bool:
    """Отметку "починили" не принять: запись закрыта и сейчас. Раздел, который отмонтировали или
    смонтировали только для чтения, держит только ожидание отбоя."""
    return any(r.get("ro") in BAD for r in ctx.get("items") or [])


def recovery_text(back: list[str]) -> str:
    names = tg_fmt.names(back)
    if not names:
        return "запись на раздел снова работает"
    return f"{'раздел' if len(back) == 1 else 'разделы'} {names} снова {'пишется' if len(back) == 1 else 'пишутся'}"


def present(rep: dict) -> dict[str, str] | None:
    """Разделы, которые заглушка еще держит (collector.mute_present): только для чтения или неизвестно."""
    cur = states(rep)
    if cur is None:
        return None
    return {m: _text(r) if r["ro"] in BAD else "" for m, r in cur.items() if r["ro"] in BAD or r["ro"] is None}


def unsure(server) -> bool:
    """Агент о записи не говорит, или состояние объявленного раздела неизвестно."""
    cur = states(server.last_report or {})
    return cur is None or any(m in cur and cur[m]["ro"] is None for m in _told(server.alert_state or {}))


def not_back(server) -> str | None:
    """Перепроверка: какой объявленный раздел записи не вернул, хотя ядро ее уже не закрывает
    (смонтирован только для чтения). Пусто - таких нет, None - не узнать: раздела нет в отчете."""
    cur = states(server.last_report or {}) or {}
    told = sorted(_told(server.alert_state or {}))
    if unsure(server) or any(m not in cur for m in told):
        return None
    return "; ".join(_text(cur[m]) for m in told if cur[m]["ro"] == "set")


def tg_short(rows: list[dict]) -> tuple[str, list[str]] | None:
    if not rows:
        return None
    what = f"Раздел {tg_fmt.field(rows[0]['mount'])} только для чтения"
    if len(rows) > 1:
        what = "Разделы только для чтения"
        return what, [tg_fmt.names([r["mount"] for r in rows]), "Базы и сервисы на них писать не могут"]
    facts = ["В /etc/fstab он с записью" if rows[0]["ro"] == "boot" else "Ядро закрыло запись после ошибки ФС или диска",
             "Базы и сервисы на нем писать не могут"]
    return what, facts
