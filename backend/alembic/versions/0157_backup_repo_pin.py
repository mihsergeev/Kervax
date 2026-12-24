"""Репозиторий бэкапа, закрепленный за сервером: servers.backup_repo = {"name", "bs"}.

Раньше имя репозитория при каждой настройке строилось из hostname, который присылает агент, и нода
с подмененным hostname получала чужой репозиторий. Теперь панель запоминает имя при настройке.

Серверам, у которых бэкап уже настроен, имя ставится здесь, чтобы повторная настройка не увела их в
новый пустой репозиторий. Адрес репозитория в отчете агента (repo_dest) и hostname присылает сама
нода, поэтому они только подтверждают то, что панель знает сама:
- была удачная настройка из панели (backup_setup_jobs, status done): сервер бэкапов из последней
  такой задачи, имя - то, что панель тогда записала в журнал (audit backup_setup "имя→сервер"), без
  записи - по прежнему правилу из hostname. Если отчет показывает тот же сервер бэкапов, но другое
  имя, не закрепляем;
- задач нет или отчет показывает другой сервер бэкапов панели (бэкап перенесли вне панели): имя из
  адреса в отчете.
Адрес сопоставляется только с адресами, которыми панель сама адресует сервер бэкапов (внешний IP,
адрес агента) и его именем; совпало с несколькими серверами - не закрепляем.
Одну пару (имя, сервер бэкапов) заявляют несколько серверов: выигрывает заявка, подтвержденная
журналом панели, затем настройка из панели без записи в журнале, затем только адрес из отчета. Если
на лучшем из этих уровней заявок больше одной (клоны, подмененный адрес), не закрепляем ни за кем:
админ подключит репозиторий явно. Заявку только по адресу из отчета не принимаем и тогда, когда
репозиторий в архиве сервера бэкапов (его сервера уже нет) или его имя - имя другого сервера панели.

Сначала чистка сохраненных отчетов: NUL или половина суррогатной пары в отчете одного сервера роняли
запрос ниже, и панель до 1.8.208 не обновлялась.
"""

import re
from datetime import timezone
from urllib.parse import urlsplit

import sqlalchemy as sa
from alembic import op

from app.report_data import clean_saved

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


def _naive(ts):
    if ts is None:
        return None
    return ts.astimezone(timezone.utc).replace(tzinfo=None) if ts.tzinfo else ts


def upgrade() -> None:
    op.add_column("servers", sa.Column("backup_repo", sa.JSON(), nullable=True))
    bind = op.get_bind()
    clean_saved(bind, "servers", "last_report")
    srv = sa.table("servers", sa.column("id", sa.Integer), sa.column("name", sa.String),
                   sa.column("hostname", sa.String), sa.column("external_ip", sa.String),
                   sa.column("agent_ip", sa.String), sa.column("last_report", sa.JSON),
                   sa.column("backup_repo", sa.JSON), sa.column("backup_repo_archive", sa.JSON))
    jobs = sa.table("backup_setup_jobs", sa.column("id", sa.Integer), sa.column("server_id", sa.Integer),
                    sa.column("backup_server_id", sa.Integer), sa.column("status", sa.String),
                    sa.column("created_at", sa.DateTime(timezone=True)))
    audit = sa.table("audit_log", sa.column("ts", sa.DateTime(timezone=True)), sa.column("action", sa.String),
                     sa.column("target", sa.String), sa.column("detail", sa.Text))
    rows = bind.execute(sa.select(
        srv.c.id, srv.c.name, srv.c.hostname, srv.c.external_ip, srv.c.agent_ip,
        srv.c.last_report["backup"], srv.c.last_report["backup_server"], srv.c.backup_repo_archive,
    )).all()
    addrs: dict[int, set[str]] = {}
    present: set[int] = set()
    dests: dict[int, tuple[str, str]] = {}
    names: dict[int, str] = {}
    own: dict[int, set[str]] = {}  # имена, которыми мог бы называться репозиторий самого сервера
    archived: dict[int, set] = {}
    for sid, name, hostname, ext, agent, backup, bsrv, arch in rows:
        names[sid] = hostname or name or ""
        own[sid] = {_san(hostname or name or "", sid), _san(name or "", sid)}
        archived[sid] = set(arch) if isinstance(arch, dict) else set()
        addrs[sid] = {str(x).strip().lower() for x in (ext, agent, hostname, name) if x and str(x).strip()}
        if isinstance(bsrv, dict) and bsrv.get("present"):
            present.add(sid)
        d = _dest(backup.get("repo_dest") if isinstance(backup, dict) else None)
        if d:
            dests[sid] = d
    # что панель записала в журнал при настройке: srv=N -> [(время, имя репозитория)]
    logged: dict[int, list[tuple]] = {}
    for ts, target, detail in bind.execute(sa.select(audit.c.ts, audit.c.target, audit.c.detail)
                                           .where(audit.c.action == "backup_setup")).all():
        m = re.fullmatch(r"srv=(\d+)", detail or "")
        repo = (target or "").split("→", 1)[0].strip()
        if m and ts is not None and "→" in (target or "") and _NAME.fullmatch(repo):
            logged.setdefault(int(m.group(1)), []).append((_naive(ts), repo))
    last_job: dict[int, int] = {}
    panel_name: dict[tuple[int, int], str] = {}
    for sid, bs, created in bind.execute(
            sa.select(jobs.c.server_id, jobs.c.backup_server_id, jobs.c.created_at)
            .where(jobs.c.status == "done", jobs.c.server_id != jobs.c.backup_server_id)
            .order_by(jobs.c.id)).all():
        if sid not in names or bs not in names:
            continue
        last_job[sid] = bs
        # запись журнала делается сразу после создания задачи; перевод на https своей не оставляет
        c = _naive(created)
        near = [(abs((ts - c).total_seconds()), repo) for ts, repo in logged.get(sid, [])
                if c is not None and -60 <= (ts - c).total_seconds() <= 600]
        if near:
            panel_name[(sid, bs)] = min(near)[1]
    # (имя, сервер бэкапов) -> [(уровень, сервер)]: 0 - имя из журнала панели, 1 - настройка из
    # панели без записи в журнале (имя из hostname), 2 - только адрес в отчете агента
    claims: dict[tuple[str, int], list[tuple[int, int]]] = {}
    for sid in names:
        d = dests.get(sid)
        hits = [b for b in sorted(present) if b != sid and d and d[0] in addrs[b]]
        d_bs = hits[0] if len(hits) == 1 else None
        bs = last_job.get(sid)
        if bs is not None and (d_bs is None or d_bs == bs):
            logged_name = panel_name.get((sid, bs))
            repo = logged_name or _san(names[sid], sid)
            if d and d_bs == bs and d[1] != repo:
                continue  # отчет говорит о другом репозитории, чем ставила панель
            if _NAME.fullmatch(repo):
                claims.setdefault((repo, bs), []).append((0 if logged_name else 1, sid))
        elif d_bs is not None:
            if d[1] in archived[d_bs] or any(d[1] in own[o] for o in names if o != sid):
                continue  # репозиторий удаленного сервера или с именем другого сервера панели
            claims.setdefault((d[1], d_bs), []).append((2, sid))
    for (repo, bs), who in claims.items():
        best = min(level for level, _ in who)
        top = [sid for level, sid in who if level == best]
        if len(top) == 1:
            bind.execute(sa.update(srv).where(srv.c.id == top[0]).values(backup_repo={"name": repo, "bs": bs}))


def downgrade() -> None:
    op.drop_column("servers", "backup_repo")
