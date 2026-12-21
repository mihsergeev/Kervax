"""Ключи заглушек кронов без секретов: "cron:<где>|<команда>" в servers.alert_mutes и alert_snoozes,
ключи задач "<где>|<команда>" в alert_state (cron_stuck_sig, _told, _who, _was), заглушки в
alert_state["mute_live"] и ["mute_over"], снимок известной проблемы known_issues["cron_stuck"]["sig"]
и что вернуть по кнопке Telegram (tg_alerts.undo: "keys" и "mute").

cron-setup 0.9 и панель на приеме отчета (app/secret_masks.py) прячут секреты в команде крона, а
команда входит в ключ задачи. Заглушка, поставленная на старый ключ, держала пароль в базе и в
ответах API (alert_mutes, alert_snoozes и known_issues видит каждый, кому виден сервер) и с новым
ключом уже не совпала бы. Здесь команда в ключе проходит ту же маску и приводится к одному виду
(same_mask: так же ключ строит app/cron_watch.py). Два ключа совпали после маски - остается одна
заглушка: мьют один раз, снуз до более позднего срока (и его mute_live/mute_over), в списках задач -
один раз. Тексты истории алертов не трогаются. Обратно секрет не вернуть: downgrade ничего не
делает."""

from datetime import datetime, timezone

import sqlalchemy as sa
from alembic import op

from app.secret_masks import mask_secrets, same_mask

revision = "0158"
down_revision = "0157"
branch_labels = None
depends_on = None

PREFIX = "cron:"
KIND = "cron_stuck"


def _bare(k):
    """"<где>|<команда>" с маской команды; другое - как есть."""
    if not isinstance(k, str) or "|" not in k:
        return k
    where, cmd = k.split("|", 1)
    return where + "|" + same_mask(mask_secrets(cmd))


def _key(k):
    return PREFIX + _bare(k[len(PREFIX):]) if isinstance(k, str) and k.startswith(PREFIX) else k


def _uniq(xs: list) -> list:
    out = []
    for x in xs:
        if x not in out:
            out.append(x)
    return out


def _ts(v):
    try:
        t = datetime.fromisoformat(str(v))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def _snoozes(d: dict) -> tuple[dict, dict]:
    """(снузы с новыми ключами, {новый ключ: старый ключ оставленного снуза})."""
    out: dict = {}
    src: dict = {}
    for k, v in d.items():
        nk = _key(k)
        if nk in out:
            a, b = _ts(out[nk]), _ts(v)
            if a is not None and (b is None or b <= a):
                continue
        out[nk], src[nk] = v, k
    return out, src


def _merge(d: dict, src: dict, fix) -> dict:
    """Ключи словаря через _key; совпали - запись оставленного снуза, иначе первая."""
    new: dict = {}
    for k, e in d.items():
        nk = _key(k)
        if nk not in new or src.get(nk) == k:
            new[nk] = fix(k, e)
    return new


def _sig(v):
    return _uniq([_bare(x) for x in v]) if isinstance(v, list) else v


def _state(st: dict, src: dict) -> dict:
    out = dict(st)
    for k, v in st.items():
        if not isinstance(k, str) or not k.startswith(KIND + "_"):
            continue
        if isinstance(v, list):
            out[k] = _sig(v)
        elif isinstance(v, dict) and isinstance(v.get("sig"), list):
            out[k] = {**v, "sig": _sig(v["sig"])}
    def live(k, e):
        if isinstance(k, str) and k.startswith(PREFIX) and isinstance(e, dict) and isinstance(e.get("w"), str):
            return {**e, "w": "\n".join(mask_secrets(x) for x in e["w"].split("\n"))}
        return e

    def over(k, e):
        if (k == KIND or (isinstance(k, str) and k.startswith(PREFIX))) and isinstance(e, dict) \
                and isinstance(e.get("sig"), list):
            return {**e, "sig": _sig(e["sig"])}
        return e

    if isinstance(st.get("mute_live"), dict):
        out["mute_live"] = _merge(st["mute_live"], src, live)
    if isinstance(st.get("mute_over"), dict):
        out["mute_over"] = _merge(st["mute_over"], src, over)
    return out


def _known(ki: dict) -> dict:
    """Известная проблема кронов: sig - снимок ключей задач. У других видов в sig ключей кронов нет."""
    e = ki.get(KIND)
    if isinstance(e, dict) and isinstance(e.get("sig"), list):
        return {**ki, KIND: {**e, "sig": _sig(e["sig"])}}
    return ki


def _undo(u: dict) -> dict:
    """tg_alerts.undo: "keys" - что глушит кнопка, "mute" - как вернуть: {"t": "snooze_keys", "keys",
    "prev": {сервер: {ключ: прежний срок}}} или {"t": "mute_keys", "added": {сервер: [ключи]}}."""
    out = dict(u)
    if isinstance(u.get("keys"), list):
        out["keys"] = _uniq([_key(k) for k in u["keys"]])
    m = u.get("mute")
    if isinstance(m, dict):
        m = dict(m)
        if isinstance(m.get("keys"), list):
            m["keys"] = _uniq([_key(k) for k in m["keys"]])
        if isinstance(m.get("prev"), dict):
            m["prev"] = {sid: _merge(p, {}, lambda _k, v: v) if isinstance(p, dict) else p
                         for sid, p in m["prev"].items()}
        if isinstance(m.get("added"), dict):
            m["added"] = {sid: _uniq([_key(k) for k in a]) if isinstance(a, list) else a
                          for sid, a in m["added"].items()}
        out["mute"] = m
    return out


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        # сборщик держит строки серверов в своих транзакциях: ждать его дольше - не выкатка, а зависание
        bind.execute(sa.text("SET LOCAL lock_timeout = '10s'"))
    srv = sa.table("servers", sa.column("id", sa.Integer), sa.column("alert_mutes", sa.JSON),
                   sa.column("alert_snoozes", sa.JSON), sa.column("alert_state", sa.JSON),
                   sa.column("known_issues", sa.JSON))
    rows = bind.execute(sa.select(srv.c.id, srv.c.alert_mutes, srv.c.alert_snoozes, srv.c.alert_state,
                                  srv.c.known_issues)).all()
    for sid, mutes, snoozes, state, known in rows:
        vals = {}
        if isinstance(mutes, list):
            m = _uniq([_key(x) for x in mutes])
            if m != mutes:
                vals["alert_mutes"] = m
        src: dict = {}
        if isinstance(snoozes, dict):
            s, src = _snoozes(snoozes)
            if s != snoozes:
                vals["alert_snoozes"] = s
        if isinstance(state, dict):
            st = _state(state, src)
            if st != state:
                vals["alert_state"] = st
        if isinstance(known, dict):
            ki = _known(known)
            if ki != known:
                vals["known_issues"] = ki
        if vals:
            bind.execute(sa.update(srv).where(srv.c.id == sid).values(**vals))
    tg = sa.table("tg_alerts", sa.column("id", sa.Integer), sa.column("undo", sa.JSON))
    for tid, undo in bind.execute(sa.select(tg.c.id, tg.c.undo)).all():
        if isinstance(undo, dict):
            u = _undo(undo)
            if u != undo:
                bind.execute(sa.update(tg).where(tg.c.id == tid).values(undo=u))


def downgrade() -> None:
    pass
