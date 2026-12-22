"""Режим алертов сервера (app/alert_mode.py): servers.alert_mode вместо servers.is_dev.

Серверы разработки остаются в режиме "dev", остальные - "prod". У серверов разработки то, что сейчас
открыто по видам приложений, получает отметку "mq:<вид>" в alert_state: об этом не говорили, и отбой
не нужен (раньше отбои там молчали все, теперь - только о промолчанном).

Откат: "critical" становится сервером разработки - ближайшим тихим режимом: с "prod" на человека
пошло бы все, от чего он отписался. Отметки "mq:" прежняя версия не знает - убираем."""

import sqlalchemy as sa
from alembic import op

revision = "0160"
down_revision = "0159"
branch_labels = None
depends_on = None

# dev_mode.APP на момент миграции
_APP = ("docker_restarts", "kube_pod", "kube_cron", "kube_restarts", "windows_service", "units", "workers",
        "queue_stuck", "queue_failed", "cron_stuck", "log_errors", "fpm", "llm", "qdrant", "listen_gone",
        "db_conn", "db_health", "web_5xx", "web_config", "cpu_spin", "mem_leak", "mem_limit")

_srv = sa.table("servers", sa.column("id", sa.Integer), sa.column("is_dev", sa.Boolean),
                sa.column("alert_mode", sa.String), sa.column("alert_state", sa.JSON))


def _open(st: dict) -> list[str]:
    """Открытое по видам приложений: "units", "docker_down:web"."""
    def items(key: str) -> list:
        return list(st[key].items()) if isinstance(st.get(key), dict) else []

    out = [k for k in _APP if st.get(k) or st.get(f"flap_{k}_muted")]
    for name, cs in items("docker"):
        out += [f"docker_{k}:{name}" for k in ("down", "loop") if isinstance(cs, dict) and cs.get(f"alerted_{k}")]
    out += [f"unit_loop:{n}" for n, cs in items("unit_loops") if isinstance(cs, dict) and cs.get("alerted")]
    return out + [f"queue:{n}" for n, on in items("queues") if on]


def upgrade() -> None:
    op.add_column("servers", sa.Column("alert_mode", sa.String(16), nullable=False, server_default="prod"))
    conn = op.get_bind()
    conn.execute(sa.update(_srv).where(_srv.c.is_dev.is_(True)).values(alert_mode="dev"))
    for sid, st in conn.execute(sa.select(_srv.c.id, _srv.c.alert_state).where(_srv.c.is_dev.is_(True))).all():
        if isinstance(st, dict) and (keys := _open(st)):
            conn.execute(sa.update(_srv).where(_srv.c.id == sid).values(
                alert_state={**st, **{f"mq:{k}": 1 for k in keys}}))
    op.drop_column("servers", "is_dev")


def downgrade() -> None:
    op.add_column("servers", sa.Column("is_dev", sa.Boolean(), nullable=False, server_default="0"))
    conn = op.get_bind()
    conn.execute(sa.update(_srv).where(_srv.c.alert_mode != "prod").values(is_dev=True))
    for sid, st in conn.execute(sa.select(_srv.c.id, _srv.c.alert_state)).all():
        if isinstance(st, dict) and any(k.startswith("mq:") for k in st):
            conn.execute(sa.update(_srv).where(_srv.c.id == sid).values(
                alert_state={k: v for k, v in st.items() if not k.startswith("mq:")}))
    op.drop_column("servers", "alert_mode")
