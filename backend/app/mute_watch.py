"""Жизнь заглушек алертов сервера: есть ли сейчас то, что заглушка глушит, и с каких пор тихо.

Человек глушит то, что спамит, и забывает: проблема давно ушла, а заглушка висит, и следующая такая же
беда придет молча. Сборщик каждый тик смотрит на каждую заглушку алертов сервера (мьют насовсем, снуз
до даты, снуз всего сервера), есть ли сейчас то, что она глушит, и пишет это в alert_state["mute_live"]:
{ключ: {"on": 1|0, "t": с какого момента так, "w": что именно сейчас есть, "seen" и "u": когда панель
впервые увидела заглушку с этим сроком и сам срок}}. Интерфейс пишет рядом с заглушкой "тихо 2 дн" или
"сейчас есть: ...". Чего панель не видит (событие без состояния, нода молчит), про то молчит и она.

Временная заглушка, под которой тихо сутки (QUIET_LIFT), снимается сама. В Telegram ничего: ушедшее под
заглушкой и так отбивается обычной дорогой (сборщик, ветка _muted), а тут проблемы нет вовсе. В журнал -
mute_lifted.

Временная заглушка от суток (HOLD_MIN) кончается, а проблема есть: алерты не летят пачкой в минуту
окончания. За LEAD до конца сборщик продлевает снуз шагами HOLD_STEP и помечает его в
alert_state["mute_over"]: {ключ: {"at": исходный срок, "ext": до чего продлено, "lvl", "sig"}}
(у снуза всего сервера - "kinds", "sigs" и "things": уровни и состав видов и то, у чего алерт на каждую
вещь - контейнеры, юниты в цикле, очереди, OOM, и "names" - репозитории, копии, Job, новые порты). На главной
строка "заглушка кончилась, а проблема есть" с кнопками продлить, насовсем, вернуть. Держится, пока не
стало хуже (уровень выше или новое в sig - снимается, и алерт идет как обычно; новое - и то, о чем алерт уже
закрыт и что сломалось снова), и снимается молча, когда проблемы нет GONE. Человек поменял срок или снял снуз - это его решение, пометка уходит. Короткие снузы
("1 ч" и "до утра" из Telegram) - это "напомни позже", по ним как раньше.

Насовсем - осознанное решение: сама не снимается и не напоминает, только "тихо 40 дн" рядом.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from app.models import Server

LIVE = "mute_live"
OVER = "mute_over"
# снуз всего сервера (snooze_until), ключ как у фронта (mutes.tsx, key '')
SERVER = ""

QUIET_LIFT = 86400
HOLD_MIN = 86400 - 600
LEAD = 600
HOLD_STEP = 86400
HOLD_RENEW = 3600
GONE = 600
MEND = 900  # не меньше выдержки отбоя (collector._SETTLE_S)

# Решения "так и должно быть" и заглушки до нового (mutes.tsx DECISIONS, home:, у поломки диска своя
# жизнь в disk_mute): это не заглушенный алерт, про них "тихо" ни о чем не говорит
DECISIONS = ("access:", "exposed:", "cfip:", "memlim:", "dockrisk:", "noboot:", "osupd:", "swver:", "ssh:",
             "proxyold:", "bkhttp:", "home:")

# Что выдает collector.server_problems ("Что сломано"): про эти виды "тихо" значит "нет в сводке".
# Тест сверяет с исходником
PROBLEM_KINDS = frozenset({
    "access_change", "access_risk", "agent_blind", "autoban", "backup_check", "backup_cron", "backup_dump", "backup_dump_space",
    "backup_mirror", "backup_restore", "cf_realip", "clock", "conntrack", "cpu", "cpu_cap", "cpu_spin", "cron_stuck", "db_conn", "db_health",
    "backup_transfer", "disk", "disk_forecast", "disk_health", "disk_slow", "disktemp", "dns", "docker_restarts", "exposed", "fs_readonly",
    "flux_down", "flux_stale", "fpm", "gitlab", "gpu", "gpu_heat", "inode", "kube_cron", "kube_expiry",
    "windows_service", "gre_down", "kube_job", "kube_node", "kube_pod", "kube_restarts", "link", "listen_gone", "llm", "log_errors", "mem",
    "mem_leak", "mem_limit", "net_health", "oom", "port_new", "pressure", "qdrant", "queue", "queue_failed", "queue_stuck",
    "ssh_risk", "temp", "throttle", "traffic", "unit_loop", "units", "web_5xx", "web_cert", "web_config",
    "vpn_heavy", "vpn_torrent", "webfiles", "workers",
})
# Поштучные ключи, которые "Что сломано" отдает своим mute: без поштучных заглушек (shadow) вещь видна там
# под своим ключом, нет ее там - тихо
SHADOW_PREFIXES = ("winsvc:", "unit:", "qstuck:", "qfail:", "worker:", "cron:", "logerr:", "fpm:", "autoban:", "gitlab:",
                   "listen:", "leak:", "restarts:", "oom:")
# Поштучные ключи, которые сборщик проверяет сам (collector.mute_present): поды, Job, CronJob, контейнеры,
# заглушенные диски (app/drive_mute.py), разделы только для чтения (app/fs_readonly.py)
PRESENT_PREFIXES = ("kube_pod:", "kube_job:", "kube_cron:", "docker_down:", "docker_loop:", "drive:", "rofs:")


def _ts(v) -> datetime | None:
    if isinstance(v, datetime):
        return v if v.tzinfo else v.replace(tzinfo=timezone.utc)
    if not isinstance(v, str) or not v:
        return None
    try:
        t = datetime.fromisoformat(v)
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def watched(k: str) -> bool:
    return bool(k) and not k.startswith(DECISIONS)


def item(k: str) -> bool:
    """Ключ про одну вещь (unit:nginx.service), а не про вид целиком (units, disk@1)."""
    return ":" in k


def keys(s: Server, now: datetime) -> dict[str, str | None]:
    """Действующие заглушки алертов сервера: {ключ: срок ISO | None - насовсем}. Насовсем главнее снуза."""
    out: dict[str, str | None] = {}
    su = _ts(s.snooze_until)
    if su is not None and su > now:
        out[SERVER] = su.isoformat()
    for k, u in (s.alert_snoozes or {}).items():
        t = _ts(u)
        if watched(str(k)) and t is not None and t > now:
            out[str(k)] = t.isoformat()
    for k in s.alert_mutes or []:
        if watched(str(k)):
            out[str(k)] = None
    return out


def shadow(s: Server) -> object:
    """Сервер без поштучных заглушек: что было бы в "Что сломано", если их снять. Подменяет только
    alert_mutes и alert_snoozes, остальное берет у самого сервера."""
    return _Bare(s, [m for m in s.alert_mutes or [] if not item(str(m)) or str(m).startswith(DECISIONS)],
                 {k: v for k, v in (s.alert_snoozes or {}).items() if not item(str(k))})


class _Bare:
    def __init__(self, s: Server, mutes: list, snoozes: dict) -> None:
        self._s = s
        self.alert_mutes = mutes
        self.alert_snoozes = snoozes

    def __getattr__(self, name: str):
        return getattr(self._s, name)


def _lvl(c: tuple[int, dict]) -> int:
    lvl, ctx = c
    return max(int(lvl or 0), int(ctx.get("raw") or 0) if isinstance(ctx, dict) else 0)


def blind_kinds(conds: dict[str, tuple[int, dict]], unknown: set[str] | frozenset[str] = frozenset()) -> set[str]:
    """Виды, о которых панель в этом тике не знает: источник не прочитан (unknown от сборщика, например нет
    доступа к кластеру) или условие пришло неполным с нулем (_complete=False). Ноль у них - не "тихо"."""
    return set(unknown) | {k for k, c in conds.items() if not _lvl(c) and isinstance(c[1], dict)
                           and c[1].get("_complete", True) is False}


def _texts(rows: list[str]) -> str:
    rows = [r for r in rows if r]
    out = "; ".join(rows[:2]) + (f" и еще {len(rows) - 2}" if len(rows) > 2 else "")
    return out[:300]


def judge(key: str, conds: dict[str, tuple[int, dict]], probs: list[dict], shadow_probs: list[dict] | None,
          present: dict[str, dict[str, str]], muted_items: set[str],
          unknown: set[str] | frozenset[str] = frozenset(),
          open_blind: set[str] | frozenset[str] = frozenset()) -> tuple[bool, str] | None:
    """Есть ли сейчас то, что глушит ключ: (есть, что именно) или None - панель этого не видит.
    probs - "Что сломано" сервера, shadow_probs - то же без поштучных заглушек (None - их нет),
    present - вещи, которые сборщик проверяет сам ({"kube_pod:": {ns/ворклоад: текст}}), muted_items -
    поштучные ключи, заглушенные сейчас (вид целиком судим без них: про них молчит не он), unknown -
    виды, источник которых в этом тике не прочитан (collector.mute_unknown), open_blind - те из них
    (и неполные условия), у которых открыт алерт: пока они есть, весь сервер не "тихий"."""
    if key == "windows_service" or key.startswith("winsvc:"):
        # Unknown service telemetry must not make a held mute look healthy.
        ctx = conds.get("windows_service", (0, {}))[1]
        if not ctx.get("_complete", False):
            rows = [str(p.get("text") or "") for p in (shadow_probs or probs)
                    if p.get("kind") == "windows_service" and (key == "windows_service" or p.get("mute") == key)]
            return (True, _texts(rows)) if rows else None
    if key == SERVER:
        # untold - строка, о которой алерта не бывает (uncollected.stopped) или уже не будет, а висит она неделями
        # (open_ports.acme_stuck): снуз держать не за что
        kinds = {k for k, c in conds.items() if _lvl(c) > 0} | {str(p.get("kind")) for p in probs if not p.get("untold")}
        if not kinds and open_blind:
            return None  # открытый алерт вида, о котором панель сейчас не знает: не "тихо"
        return bool(kinds), _texts([str(p.get("text") or "") for p in probs])
    if item(key):
        pre = key.split(":", 1)[0] + ":"
        if pre in PRESENT_PREFIXES:
            got = present.get(pre)
            if got is None:
                return None
            name = key[len(pre):]
            return (name in got), got.get(name, "")
        if pre in SHADOW_PREFIXES and shadow_probs is not None:
            hit = [str(p.get("text") or "") for p in shadow_probs if p.get("mute") == key]
            return bool(hit), _texts(hit)
        return None
    kind = key.split("@", 1)[0]
    if kind in ("docker_down", "docker_loop"):
        got = present.get(kind + ":")
        if got is None:
            return None
        names = [n for n in got if f"{kind}:{n}" not in muted_items]
        return bool(names), _texts([got[n] for n in names])
    rows = [str(p.get("text") or "") for p in probs if p.get("kind") == kind]
    c = conds.get(kind)
    if c is None and kind not in PROBLEM_KINDS:
        return None
    if not rows and (kind in unknown or (c is not None and kind in blind_kinds({kind: c}))):
        return None  # источник неполный (403, таймаут, нет доступа): ноль тут не "тихо", заглушка держит прежнее
    on = bool(rows) or (c is not None and _lvl(c) > 0)
    detail = "" if rows or c is None else str((c[1] or {}).get("detail") or "")
    return on, _texts(rows) or detail[:300]


def live_step(prev: dict | None, cur: dict[str, str | None], judged: dict[str, tuple[bool, str] | None],
              now: datetime, blind: set[str] | None = None) -> dict:
    """Новое alert_state["mute_live"]: on/t меняются со сменой "есть - нет", seen/u - со сменой срока.
    Заглушка, о которой судить нечего, держит прежнее (нода молчит - не значит, что тихо).
    blind - заглушки, о которых нода говорит, а источник не прочитан: их "тихо" начинается заново,
    время вслепую тишиной не считается (иначе снуз снялся бы через сутки 403).
    prev None - панель здесь еще не судила (первый тик после выкатки): у заглушек, которые она застала
    уже стоящими, начала не знаем, seen нет."""
    first = not isinstance(prev, dict)
    prev = {} if first else prev
    out: dict[str, dict] = {}
    for k, until in cur.items():
        old = prev.get(k) if isinstance(prev.get(k), dict) else None
        e = dict(old or {})
        if old is None or e.get("u") != until:
            e["seen"] = None if first else now.isoformat()
            e["u"] = until
        j = judged.get(k)
        if j is not None:
            on = 1 if j[0] else 0
            if e.get("on") != on or not e.get("t"):
                e["on"], e["t"] = on, now.isoformat()
            if on and j[1]:
                e["w"] = j[1]
            else:
                e.pop("w", None)
        elif blind and k in blind and e.get("on") == 0:
            e["t"] = now.isoformat()
        out[k] = e
    return out


def view(s: Server) -> tuple[dict[str, dict], dict[str, dict]]:
    """Для ServerOut: (mute_live без служебного seen/u, mute_over - только исходный срок). Удержание, у
    которого срок уже поменяли руками ("на день" с главной), не отдается сразу, не дожидаясь тика."""
    st = s.alert_state or {}
    stored = {str(k): v for k, v in (s.alert_snoozes or {}).items()}
    stored[SERVER] = s.snooze_until
    live = st.get(LIVE) if isinstance(st.get(LIVE), dict) else {}
    over = st.get(OVER) if isinstance(st.get(OVER), dict) else {}
    return ({k: {f: e[f] for f in ("on", "t", "w") if f in e} for k, e in live.items()
             if isinstance(e, dict) and "on" in e},
            {k: {"at": o.get("at")} for k, o in over.items()
             if isinstance(o, dict) and _ts(o.get("ext")) is not None and _ts(stored.get(k)) == _ts(o.get("ext"))})


def _sigs(conds: dict[str, tuple[int, dict]], kinds, blind: set[str]) -> dict[str, list[str]]:
    return {k: _sig(conds[k]) or [] for k in kinds
            if k in conds and k not in blind and _lvl(conds[k]) > 0 and _sig(conds[k]) is not None}


def _fill(snap: dict, conds: dict[str, tuple[int, dict]], blind: set[str], things: dict[str, set[str]] | None) -> dict:
    """Состав, которого в снимке нет: удержание начала прежняя версия, источник прочитан впервые."""
    sigs = {**_sigs(conds, snap.get("kinds") or {}, blind), **(snap.get("sigs") or {})}
    had = {**{k: sorted(v) for k, v in (things or {}).items()}, **(snap.get("things") or {})}
    return {**snap, **({"sigs": sigs} if sigs else {}), **({"things": had} if had else {})}


def _sig(c: tuple[int, dict] | None) -> list[str] | None:
    if c is None or not isinstance(c[1], dict) or "sig" not in c[1]:
        return None
    return sorted(map(str, c[1].get("sig") or []))


def snapshot(key: str, conds: dict[str, tuple[int, dict]], blind: set[str] | None = None,
             things: dict[str, set[str]] | None = None) -> dict:
    """Что было, когда удержание началось: по нему "стало хуже". Вид, о котором панель сейчас не знает
    (blind), в снимок не попадает: его ноль - не уровень. pending/unk - снять снимок, когда узнает."""
    blind = blind or set()
    if key == SERVER:
        out: dict = {"kinds": {k: _lvl(c) for k, c in conds.items() if _lvl(c) > 0 and k not in blind}}
        if blind:
            out["unk"] = sorted(blind)
        return _fill(out, conds, blind, things)
    if item(key):
        return {}
    kind = key.split("@", 1)[0]
    if kind in blind:
        return {"pending": True}
    c = conds.get(kind)
    return {"lvl": _lvl(c) if c else 0, "sig": _sig(c)}


def _resnap(key: str, snap: dict, conds: dict[str, tuple[int, dict]], blind: set[str],
            things: dict[str, set[str]] | None = None) -> dict:
    """Снимок удержания, взятый вслепую, дополняется, когда источник прочитан: беда, которая и была,
    не "стало хуже"."""
    if key == SERVER:
        snap = _fill(snap, conds, blind | set(snap.get("unk") or []), things)
        if not snap.get("unk"):
            return snap
        known = [k for k in snap["unk"] if k not in blind]
        if not known:
            return snap
        kinds = dict(snap.get("kinds") or {})
        kinds.update({k: _lvl(conds[k]) for k in known if k in conds and _lvl(conds[k]) > 0})
        out = {**snap, "kinds": kinds, "unk": [k for k in snap["unk"] if k in blind]}
        if not out["unk"]:
            out.pop("unk")
        return _fill(out, conds, blind, things)
    if snap.get("pending") and key.split("@", 1)[0] not in blind:
        return {**{f: v for f, v in snap.items() if f != "pending"}, **snapshot(key, conds, blind)}
    return snap


def _mended(key: str, snap: dict, conds: dict[str, tuple[int, dict]], blind: set[str],
            things: dict[str, set[str]] | None, now: datetime, heal: dict[str, float | None]) -> dict:
    """Снимок удержания снуза сервера без того, о чем алерт закрыт: сломается снова - это новое. Снуз держит
    другая беда, и починенное, о котором уже был отбой, молчало бы, сколько она держится. Пока алерт открыт,
    вернувшееся - та же беда, сообщения о ней не будет и без снуза, поэтому и снуз не снимаем. По этой же причине
    участник вида (один юнит из двух) забывается только вместе с видом, кроме "healed" (app/fs_readonly.py).
    heal - сколько вещь или вид должны отсутствовать подряд (нет в нем - MEND), None - забывать рано. off - чего
    нет и с какого момента (unix): {"kinds"|"things": {вид: {имя: когда}}}."""
    if key != SERVER:
        return snap
    at, out, off = int(now.timestamp()), dict(snap), {}
    was = out.pop("off", None)
    was = was if isinstance(was, dict) else {}

    def gone(part: str, kind: str, name: str, here: bool) -> bool:
        need = heal.get(name, MEND)
        since = ((was.get(part) or {}).get(kind) or {}).get(name)
        if here:
            # вернулось тем же тиком, в который его забыли бы: алерт о нем к этому времени закрыт
            return part == "kinds" and since is not None and need is not None and at - since >= need
        since = at if since is None else since
        if need is not None and at - since >= need:
            return True
        off.setdefault(part, {}).setdefault(kind, {})[name] = since
        return False

    for k in list(snap.get("kinds") or {}):
        # режим "только аварии": об отбое сказано, а беда осталась ниже критичного порога (raw). Вырастет - новое
        if k in conds and k not in blind and not int(conds[k][0] or 0) and heal.get(k, MEND) is not None \
                and 0 < _lvl(conds[k]) < int(out["kinds"][k] or 0):
            out["kinds"] = {**out["kinds"], k: _lvl(conds[k])}
        if k in conds and k not in blind and k not in (snap.get("unk") or []) and gone("kinds", k, k, bool(_lvl(conds[k]))):
            out["kinds"] = {x: v for x, v in out["kinds"].items() if x != k}
            out["sigs"] = {x: v for x, v in (out.get("sigs") or {}).items() if x != k}
    for k, v in (out.get("sigs") or {}).items():
        if k in conds and k not in blind and (back := set((conds[k][1] or {}).get("healed") or []) & set(v or [])):
            out["sigs"] = {**out["sigs"], k: [x for x in v if x not in back]}
    for k, v in (snap.get("things") or {}).items():
        if things is not None and k in things:
            here = {str(t) for t in things[k]}
            out["things"] = {**out["things"], k: [x for x in v or [] if not gone("things", k, x, x in here)]}
    return {**out, "off": off} if off else out


# Алертят по именам вне условий: репозитории бэкап-сервера, копии, Job, новые порты
NAMED = ("backup_repo", "backup_lock", "backup_check", "backup_prune", "backup_mirror", "backup_rotation",
         "backup_unmonitored", "kube_job", "port_new")
# Из них снуз вида держится после срока (judge видит их в "Что сломано"), а уровня и состава в условиях нет
NAMED_HELD = ("backup_check", "backup_mirror", "kube_job", "port_new")


def named(snap: dict, look: dict[str, tuple], came: set[str], kinds: tuple[str, ...] = NAMED) -> dict:
    """Удержание снуза и то, что алертит по именам вне условий (NAMED): "names" - что из этого сломано с
    начала удержания и не чинилось, "new" - о чем сказали бы без снуза, хотя в names его нет.
    look - collector.watch_held, came - виды, тревога которых ушла бы, kinds - виды под этим снузом. Вид,
    которого в names нет (удержание началось или начала его прежняя версия), сначала запоминаем: он не новость."""
    names, new = dict(snap.get("names") or {}), []
    for k, (broken, fresh, *_) in look.items():
        if k in names and k in came:
            # у Job в имени еще и время провала, у порта - время проверки, в журнале и у заглушки их нет
            new += [f"{k}:{x.partition('@')[0] if k in ('kube_job', 'port_new') else x}" for x in fresh if x not in names[k]]
        if broken is not None:
            names[k] = sorted(broken & set(names[k]) if k in names else broken)
    for k in kinds:  # источник в начале удержания не прочитан: помним видимое, сломанное потом - новость
        names.setdefault(k, sorted(look[k][1]) if k in look else [])
    out = {f: v for f, v in snap.items() if f != "new"}
    return {**out, "names": names, **({"new": sorted(new)} if new else {})}


def forgotten(was: dict | None, now: dict | None) -> list[str]:
    """Вещи ("<вид>:<имя>"), которые удержание снуза сервера за этот тик забыло."""
    a, b = (((x or {}).get(SERVER) or {}) if isinstance(x, dict) else {} for x in (was, now))
    if not a or not b:
        return []
    return [t for k, v in (a.get("things") or {}).items() for t in v or [] if t not in ((b.get("things") or {}).get(k) or [])]


def worse(key: str, snap: dict, conds: dict[str, tuple[int, dict]], sure: set[str] | frozenset[str] = frozenset(),
          muted: set[str] | frozenset[str] = frozenset(), wave: set[str] | frozenset[str] = frozenset()) -> str:
    """Стало хуже, чем при начале удержания: что именно ("" - не стало)."""
    if key == SERVER:
        was, unk = snap.get("kinds") or {}, set(snap.get("unk") or [])
        up = [k for k, c in conds.items() if k not in unk and k not in wave and _lvl(c) > int(was.get(k) or 0)]
        if up:
            return f"новое: {', '.join(sorted(up))}"
        # вид тот же, а сломалось еще что-то; у заглушенного отдельно новое молчит и без снуза
        for k, sigs in (snap.get("sigs") or {}).items():
            if k not in unk and k not in muted and k in conds and _lvl(conds[k]) and (
                    fresh := set(_sig(conds[k]) or []) - set(sigs or [])):
                return f"новое: {k} " + ", ".join(sorted(fresh)[:3])
        had = {t for v in (snap.get("things") or {}).values() for t in v or []}
        fresh = {t for t in {*sure, *(snap.get("new") or [])}
                 if t not in had and t not in muted and t.partition(":")[0] not in muted}
        return "новое: " + ", ".join(sorted(fresh)[:3]) if fresh else ""
    if fresh := snap.get("new"):
        return "новое: " + ", ".join(fresh[:3])
    if item(key) or snap.get("pending"):
        return ""
    c = conds.get(key.split("@", 1)[0])
    if c is None:
        return ""
    if _lvl(c) > int(snap.get("lvl") or 0):
        return "уровень выше"
    sig, was = _sig(c), snap.get("sig")
    if sig and was is not None and not set(sig) <= set(was):
        return "новое: " + ", ".join(sorted(set(sig) - set(was))[:3])
    return ""


def plan(cur: dict[str, str | None], live: dict, over: dict | None, conds: dict[str, tuple[int, dict]],
         stored: dict[str, str | None], now: datetime, lift: bool = True,
         unknown: set[str] | frozenset[str] = frozenset(), things: dict[str, set[str]] | None = None,
         sure: set[str] | frozenset[str] = frozenset(),
         heal: dict[str, float | None] | None = None, wave: set[str] | frozenset[str] = frozenset(),
         ) -> tuple[dict, list[tuple[str, str, str | None, str]]]:
    """Решения по временным заглушкам за тик: (новое alert_state["mute_over"], [(ключ, срок, который
    должен стоять сейчас, новый срок | None - снять, запись в журнал | "")]).
    cur - keys() (действующие), stored - сроки как лежат в базе (alert_snoozes и snooze_until, в том числе
    истекшие): сверка с ними - чтобы не затереть то, что человек поставил между тиками. lift False - тихие
    не снимать (нода молчит, и "тихо" - это то, что было до нее). unknown - виды, источник которых в
    этом тике не прочитан: снимок удержания по ним берется, когда прочитан (blind_kinds).
    things - {источник: что сломано из видов с алертом на каждую вещь}, sure - из них то, что держится
    дольше выдержки: только такое новое снимает удержание снуза сервера. heal - _mended.
    wave - виды, которые вернулись после отбоя и молчат как повтор (collector._again_of): не новое."""
    over = dict(over) if isinstance(over, dict) else {}
    blind = blind_kinds(conds, unknown)
    acts: list[tuple[str, str, str | None, str]] = []
    # удержание: человек поменял срок или снял - его решение; проблема ушла - снять молча; хуже - снять
    for k, o in list(over.items()):
        ext = o.get("ext") if isinstance(o, dict) else None
        if not ext or _ts(stored.get(k)) != _ts(ext):
            over.pop(k)
            continue
        e = live.get(k) or {}
        t = _ts(e.get("t"))
        if e.get("on") == 0 and t is not None and (now - t).total_seconds() >= GONE:
            over.pop(k)
            acts.append((k, ext, None, "заглушка снята: проблема ушла"))
            continue
        fresh = _mended(k, _resnap(k, o, conds, blind, things), conds, blind, things, now, heal or {})
        if fresh != o:
            o = over[k] = fresh
        why = worse(k, o, conds, sure, set(cur), wave)
        if why:
            over.pop(k)
            acts.append((k, ext, None, f"заглушка снята: стало хуже ({why})"))
            continue
        e_t = _ts(ext)
        if e_t is not None and (e_t - now).total_seconds() < HOLD_RENEW:
            new = (now + timedelta(seconds=HOLD_STEP)).isoformat()
            o = {**o, "ext": new}
            over[k] = o
            acts.append((k, ext, new, ""))
    for k, until in cur.items():
        if until is None or k in over:
            continue
        e = live.get(k) or {}
        u = _ts(until)
        if u is None:
            continue
        if e.get("on") == 1:
            seen = _ts(e.get("seen"))
            long_ = seen is None or (u - seen).total_seconds() >= HOLD_MIN
            if long_ and (u - now).total_seconds() <= LEAD:
                ext = (u + timedelta(seconds=HOLD_STEP)).isoformat()
                over[k] = {"at": until, "ext": ext, **snapshot(k, conds, blind, things)}
                acts.append((k, until, ext, ""))
            continue
        t = _ts(e.get("t"))
        if lift and e.get("on") == 0 and t is not None and (now - t).total_seconds() >= QUIET_LIFT:
            acts.append((k, until, None, "заглушка снята: проблемы нет уже сутки"))
    return over, acts
