"""Таблицу держит работающий планировщик: обновление базы ждет и начинает снова, а не роняет backend. После его выхода
docker compose up перестает ждать готовности, и планировщик новой версии остается незапущенным."""
import asyncio
import os
import sys
from pathlib import Path
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

pytestmark = pytest.mark.skipif(not os.getenv("KERVAX_TEST_PG"), reason="PostgreSQL fixture only")

DB = f"kervax_busy_{uuid4().hex[:12]}"


async def test_update_starts_over_when_a_table_was_busy():
    url = make_url(os.environ["KERVAX_TEST_PG"])
    admin = create_async_engine(url, isolation_level="AUTOCOMMIT")
    eng = create_async_engine(url.set(database=DB))
    try:
        async with admin.connect() as c:
            await c.execute(sa.text(f"DROP DATABASE IF EXISTS {DB} WITH (FORCE)"))
            await c.execute(sa.text(f"CREATE DATABASE {DB}"))
        async with eng.begin() as c:
            await c.execute(sa.text("CREATE TABLE alembic_version (version_num varchar(32) PRIMARY KEY)"))
        env = {**os.environ, "KERVAX_DB_URL": url.set(database=DB).render_as_string(hide_password=False)}
        async with eng.begin() as c:
            await c.execute(sa.text("LOCK TABLE alembic_version IN ACCESS EXCLUSIVE MODE"))
            proc = await asyncio.create_subprocess_exec(
                sys.executable, "-m", "alembic", "upgrade", "0002", env=env, cwd=Path(__file__).resolve().parents[1],
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
            lines = []
            async with asyncio.timeout(60):
                # первая попытка дождалась своих 10 секунд
                while (line := await proc.stdout.readline()) and "повтор через" not in line.decode():
                    lines.append(line.decode())
        out = b"".join([line, (await asyncio.wait_for(proc.communicate(), 60))[0]]).decode()
        assert "lock timeout" in out and "таблица alembic_version" in out, out[:500]
        assert proc.returncode == 0 and "повтор через" in out, "".join(lines)[-2000:]
        async with eng.connect() as c:
            assert await c.scalar(sa.text("SELECT version_num FROM alembic_version")) == "0002"
    finally:
        await eng.dispose()
        async with admin.connect() as c:
            await c.execute(sa.text(f"DROP DATABASE IF EXISTS {DB} WITH (FORCE)"))
        await admin.dispose()
