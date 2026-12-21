"""Ключи заглушек кронов без секретов: "cron:<где>|<команда>" в servers.alert_mutes и alert_snoozes,
ключи задач "<где>|<команда>" в alert_state (cron_stuck_sig, _told, _who, _was) и заглушки в
alert_state["mute_live"] и ["mute_over"].

cron-setup 0.9 и панель на приеме отчета (app/secret_masks.py) прячут секреты в команде крона, а
команда входит в ключ задачи. Заглушка, поставленная на старый ключ, держала пароль в базе и в
ответах API (alert_mutes и alert_snoozes видит каждый, кому виден сервер) и с новым ключом уже не
совпала бы. Здесь команда в ключе проходит ту же маску. Два ключа совпали после маски - остается
одна заглушка: мьют один раз, снуз до более позднего срока, в списках задач - один раз. Тексты
истории алертов не трогаются. Обратно секрет не вернуть: downgrade ничего не делает."""

from datetime import datetime, timezone

import sqlalchemy as sa
from alembic import op

from app.secret_masks import mask_secrets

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
    return where + "|" + mask_secrets(cmd)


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


def _snoozes(d: dict) -> dict:
    out: dict = {}
    for k, v in d.items():
        nk = _key(k)
        if nk in out:
            a, b = _ts(out[nk]), _ts(v)
            if a is not None and (b is None or b <= a):
                continue
        out[nk] = v
    return out


def _sig(v):
    return _uniq([_bare(x) for x in v]) if isinstance(v, list) else v


def _state(st: dict) -> dict:
    out = dict(st)
    for k, v in st.items():
        if not isinstance(k, str) or not k.startswith(KIND + "_"):
            continue
        if isinstance(v, list):
            out[k] = _sig(v)
        elif isinstance(v, dict) and isinstance(v.get("sig"), list):
            out[k] = {**v, "sig": _sig(v["sig"])}
    live = st.get("mute_live")
    if isinstance(live, dict):
        new: dict = {}
        for k, e in live.items():
            if isinstance(k, str) and k.startswith(PREFIX) and isinstance(e, dict) and isinstance(e.get("w"), str):
                e = {**e, "w": "\n".join(mask_secrets(x) for x in e["w"].split("\n"))}
            new.setdefault(_key(k), e)
        out["mute_live"] = new
    over = st.get("mute_over")
    if isinstance(over, dict):
        new = {}
        for k, e in over.items():
            if (k == KIND or (isinstance(k, str) and k.startswith(PREFIX))) and isinstance(e, dict) \
                    and isinstance(e.get("sig"), list):
                e = {**e, "sig": _sig(e["sig"])}
            new.setdefault(_key(k), e)
        out["mute_over"] = new
    return out


def upgrade() -> None:
    bind = op.get_bind()
    srv = sa.table("servers", sa.column("id", sa.Integer), sa.column("alert_mutes", sa.JSON),
                   sa.column("alert_snoozes", sa.JSON), sa.column("alert_state", sa.JSON))
    rows = bind.execute(sa.select(srv.c.id, srv.c.alert_mutes, srv.c.alert_snoozes, srv.c.alert_state)).all()
    for sid, mutes, snoozes, state in rows:
        vals = {}
        if isinstance(mutes, list):
            m = _uniq([_key(x) for x in mutes])
            if m != mutes:
                vals["alert_mutes"] = m
        if isinstance(snoozes, dict):
            s = _snoozes(snoozes)
            if s != snoozes:
                vals["alert_snoozes"] = s
        if isinstance(state, dict):
            st = _state(state)
            if st != state:
                vals["alert_state"] = st
        if vals:
            bind.execute(sa.update(srv).where(srv.c.id == sid).values(**vals))


def downgrade() -> None:
    pass
