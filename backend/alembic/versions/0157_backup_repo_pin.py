"""Репозиторий бэкапа, закрепленный за сервером: servers.backup_repo = {"name", "bs"}.

Раньше имя репозитория при каждой настройке строилось из hostname, который присылает агент, и нода
с подмененным hostname получала чужой репозиторий. Теперь панель запоминает имя при настройке.

Серверам, у которых бэкап уже настроен, имя ставится здесь, чтобы повторная настройка не увела их в
новый пустой репозиторий:
- была удачная настройка или перевод на https из панели (backup_setup_jobs, status done) - сервер
  бэкапов из последней такой задачи, имя из адреса репозитория в отчете агента, если он смотрит на
  этот сервер бэкапов, иначе по прежнему правилу из hostname;
- задач нет, но агент сообщает, что бэкап идет на сервер бэкапов панели (настроен вне панели) -
  имя из этого адреса.
Одно и то же имя на одном сервере бэкапов у нескольких серверов: закрепляется только за теми, у
кого была настройка из панели; если ее не было ни у кого, ни за кем (админ подключит явно).
"""

import re
from urllib.parse import urlsplit

import sqlalchemy as sa
from alembic import op

revision = "0157"
down_revision = "0156"
branch_labels = None
depends_on = None

_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]{0,127}")


def _san(raw: str, sid: int) -> str:
    # то же правило, что _san_backup_name в app/api/servers.py на момент миграции
    s = "".join(c for c in (raw or "").lower() if c.isalnum() or c in "._-").strip("._-")
    return s or f"node{sid}"


def _dest(dest) -> tuple[str, str] | None:
    """(хост, имя репозитория) из rest:http(s)://host:port/name."""
    if not isinstance(dest, str) or not dest.startswith(("rest:http://", "rest:https://")):
        return None
    try:
        u = urlsplit(dest[5:].strip())
        host = (u.hostname or "").lower()
    except ValueError:
        return None
    name = u.path.strip("/")
    return (host, name) if host and _NAME.fullmatch(name) else None


def upgrade() -> None:
    op.add_column("servers", sa.Column("backup_repo", sa.JSON(), nullable=True))
    bind = op.get_bind()
    srv = sa.table("servers", sa.column("id", sa.Integer), sa.column("name", sa.String),
                   sa.column("hostname", sa.String), sa.column("external_ip", sa.String),
                   sa.column("agent_ip", sa.String), sa.column("local_ip", sa.String),
                   sa.column("last_report", sa.JSON), sa.column("backup_repo", sa.JSON))
    jobs = sa.table("backup_setup_jobs", sa.column("id", sa.Integer), sa.column("server_id", sa.Integer),
                    sa.column("backup_server_id", sa.Integer), sa.column("status", sa.String))
    rows = bind.execute(sa.select(
        srv.c.id, srv.c.name, srv.c.hostname, srv.c.external_ip, srv.c.agent_ip, srv.c.local_ip,
        srv.c.last_report["backup"], srv.c.last_report["backup_server"], srv.c.last_report["ips"],
    )).all()
    addrs: dict[int, set[str]] = {}
    present: set[int] = set()
    dests: dict[int, tuple[str, str]] = {}
    names: dict[int, str] = {}
    for sid, name, hostname, ext, agent, local, backup, bsrv, ips in rows:
        names[sid] = hostname or name or ""
        a = {ext, agent, local, hostname, name, *(ips if isinstance(ips, list) else [])}
        addrs[sid] = {str(x).lower() for x in a if x}
        if isinstance(bsrv, dict) and bsrv.get("present"):
            present.add(sid)
        d = _dest(backup.get("repo_dest") if isinstance(backup, dict) else None)
        if d:
            dests[sid] = d
    last_job: dict[int, int] = {}
    for sid, bs in bind.execute(sa.select(jobs.c.server_id, jobs.c.backup_server_id)
                                .where(jobs.c.status == "done", jobs.c.server_id != jobs.c.backup_server_id)
                                .order_by(jobs.c.id)).all():
        if sid in names and bs in names:
            last_job[sid] = bs
    # (имя, сервер бэкапов) -> [(сервер, была ли настройка из панели)]
    claims: dict[tuple[str, int], list[tuple[int, bool]]] = {}
    for sid in names:
        d = dests.get(sid)
        d_bs = next((b for b in sorted(present) if b != sid and d and d[0] in addrs[b]), None)
        if sid in last_job:
            bs = last_job[sid]
            repo = d[1] if d and d_bs == bs else _san(names[sid], sid)
            if _NAME.fullmatch(repo):
                claims.setdefault((repo, bs), []).append((sid, True))
        elif d_bs is not None:
            claims.setdefault((d[1], d_bs), []).append((sid, False))
    for (repo, bs), who in claims.items():
        panel = [sid for sid, by_panel in who if by_panel]
        pick = panel or ([who[0][0]] if len(who) == 1 else [])
        for sid in pick:
            bind.execute(sa.update(srv).where(srv.c.id == sid).values(backup_repo={"name": repo, "bs": bs}))


def downgrade() -> None:
    op.drop_column("servers", "backup_repo")
