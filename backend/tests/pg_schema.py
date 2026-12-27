"""PostgreSQL для тестов (KERVAX_TEST_PG): пустая база перед тестом и своя база у каждого процесса pytest -n."""
import asyncio
import os

from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection

_made: set[str] = set()


async def fresh(conn: AsyncConnection) -> None:
    """Таблицы пустые, счетчики с единицы. Схему создаем один раз на процесс, дальше чистим: создание дороже."""
    from app.db import Base

    url = conn.engine.url.render_as_string(hide_password=False)
    if url in _made:
        names = ", ".join(f'"{t.name}"' for t in Base.metadata.sorted_tables)
        try:
            async with conn.begin_nested():
                await conn.exec_driver_sql(f"TRUNCATE {names} RESTART IDENTITY CASCADE")
            return
        except DBAPIError:
            pass  # таблицы убрал другой тест
    await conn.run_sync(Base.metadata.drop_all)
    await conn.run_sync(Base.metadata.create_all)
    _made.add(url)


def own_database() -> None:
    """Процессы pytest -n не делят базу: у каждого <имя>_gw0, <имя>_gw1..."""
    worker, url = os.environ.get("PYTEST_XDIST_WORKER"), os.environ.get("KERVAX_TEST_PG")
    if not worker or not url:
        return
    import asyncpg

    at = make_url(url)
    name = f"{at.database}_{worker}"

    async def create() -> None:
        conn = await asyncpg.connect(at.set(drivername="postgresql").render_as_string(hide_password=False))
        try:
            await conn.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
            await conn.execute(f'CREATE DATABASE "{name}"')
        finally:
            await conn.close()
    asyncio.run(create())
    os.environ["KERVAX_TEST_PG"] = at.set(database=name).render_as_string(hide_password=False)
