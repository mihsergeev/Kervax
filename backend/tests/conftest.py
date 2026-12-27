import os
import shutil
from collections.abc import AsyncIterator
from datetime import datetime, timezone

import bcrypt
import httpx
import pytest

from app import config

# bcrypt с рабочей стоимостью - четверть секунды процессора на создание админа и столько же на вход
# почти в каждом тесте; что панель хеширует с обычной стоимостью, проверяет test_password_cost.py
_real_gensalt = bcrypt.gensalt
bcrypt.gensalt = lambda rounds=4, prefix=b"2b": _real_gensalt(4, prefix)

# pytest -n: у каждого процесса своя база <имя>_gw<N>, иначе они пересоздавали бы схему друг другу
if os.environ.get("KERVAX_TEST_PG") and os.environ.get("PYTEST_XDIST_WORKER"):
    os.environ["KERVAX_TEST_PG"] += "_" + os.environ["PYTEST_XDIST_WORKER"]


@pytest.fixture
def usual_password_cost(monkeypatch):
    monkeypatch.setattr(bcrypt, "gensalt", _real_gensalt)


@pytest.fixture(scope="session")
def _empty_sqlite(tmp_path_factory):
    """Пустая база со всей схемой: тест берет ее копию, а не создает 48 таблиц заново."""
    from sqlalchemy import create_engine

    from app import models  # noqa: F401 - таблицы в Base.metadata
    from app.db import Base

    path = tmp_path_factory.mktemp("schema") / "empty.db"
    engine = create_engine(f"sqlite:///{path.as_posix()}")
    Base.metadata.create_all(engine)
    engine.dispose()
    return path


@pytest.fixture
async def client(tmp_path, monkeypatch, _empty_sqlite) -> AsyncIterator[httpx.AsyncClient]:
    # KERVAX_TEST_PG=postgresql+asyncpg://... - те же тесты на PostgreSQL (CI, job migrations):
    # SQLite не ловит aware datetime, JSON-операции и сдвиг sequence после вставки с явным id.
    # База одна на процесс, и перед каждым тестом схема создается заново
    pg = os.environ.get("KERVAX_TEST_PG", "")
    db_path = (tmp_path / "test.db").as_posix()
    monkeypatch.setenv("KERVAX_DB_URL", pg or f"sqlite+aiosqlite:///{db_path}")
    monkeypatch.setenv("KERVAX_DATA_DIR", (tmp_path / "data").as_posix())
    monkeypatch.setenv("KERVAX_ADMIN_USER", "admin")
    monkeypatch.setenv("KERVAX_ADMIN_PASSWORD", "testpass-2026")
    monkeypatch.setenv("KERVAX_JWT_SECRET", "test-secret-0123456789abcdef0123456789abcdef")
    # как в установке quickstart (compose.caddy.yml): справа один хоп caddy в docker-сети
    monkeypatch.setenv("KERVAX_TRUSTED_PROXIES", "private")
    config.get_settings.cache_clear()

    from app.bootstrap import ensure_admin
    from app.db import Base
    from app import panel_errors
    from app.main import create_app

    # база новая, а повтор той же ошибки журнал 5 секунд не пишет - по памяти процесса, то есть и чужого теста
    panel_errors.reset()
    app = create_app()
    if pg:
        async with app.state.engine.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)
            await conn.run_sync(Base.metadata.create_all)
    else:
        shutil.copyfile(_empty_sqlite, db_path)
    await ensure_admin(app.state.session_factory, config.get_settings())

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c

    await app.state.engine.dispose()
    config.get_settings.cache_clear()


@pytest.fixture(autouse=True)
def _panel_started_long_ago(monkeypatch):
    """Сдвигает «панель только что поднялась» в прошлое.

    collector фиксирует _PANEL_STARTED в момент ИМПОРТА, а первые минуты после
    старта оффлайн-алерты сознательно не шлются (тогда молчат все ноды, и это
    пауза панели, а не их). В тестах импорт всегда «только что», поэтому любой
    тест про оффлайн молча проверял пустоту — пять таких висели красными.
    """
    from datetime import timedelta

    from app import collector

    # тем же monkeypatch, что и в тестах: иначе он вернул бы уже сдвинутое время, и сдвиг копился бы от теста к тесту
    monkeypatch.setattr(collector, "_PANEL_STARTED", collector._PANEL_STARTED - timedelta(hours=1))


@pytest.fixture(autouse=True)
def _proxy_state(monkeypatch):
    """Шлюз docker-сети бэкенда (client_ip._gateways) синтетический, а не /proc/net/route машины с
    тестами; подсказки админу - с чистого листа; выдержки автобана после старта процесса нет
    (ее проверяет свой тест)."""
    import ipaddress

    from app import autoban, client_ip

    monkeypatch.setattr(client_ip, "_gateways", lambda: frozenset({ipaddress.ip_address("172.20.0.1")}))
    monkeypatch.setattr(client_ip, "_hint_at", [0.0], raising=False)
    monkeypatch.setattr(client_ip, "_allow_note_at", [0.0], raising=False)
    monkeypatch.setattr(client_ip, "_peer_first", {}, raising=False)
    monkeypatch.setattr(autoban, "_STARTED", datetime(2000, 1, 1, tzinfo=timezone.utc), raising=False)


@pytest.fixture(autouse=True)
def _alert_addresses_fresh(monkeypatch):
    """Адрес Bot API или вебхука, с которым последний раз вышло (alerts._GOOD_ADDRESS), идет
    первым: тесты не наследуют этот порядок друг у друга."""
    from app import alerts

    monkeypatch.setattr(alerts, "_GOOD_ADDRESS", {})


@pytest.fixture(autouse=True)
def _servers_added_long_ago(monkeypatch):
    """Без тишины для только что добавленного сервера: в тестах сервер всегда создан "сейчас",
    и любой тест на алерт проверял бы пустоту. Саму тишину проверяет свой тест."""
    from app import collector

    monkeypatch.setattr(collector, "_NEW_SERVER_QUIET", 0)


@pytest.fixture(autouse=True)
def _delivery_own_clock(request, monkeypatch):
    """Тесты доставки ведут свои часы (now в прошлом, повтор через now + 16 минут). Нижняя граница
    реальным временем в drain (alert_delivery._wall) перенесла бы их в сегодня: выключаем ее.
    Тест с меткой wall_clock идет с настоящей границей (долгая стадия сборщика)."""
    if request.node.get_closest_marker("wall_clock"):
        return
    from app import alert_delivery

    monkeypatch.setattr(alert_delivery, "_wall", lambda: datetime(2000, 1, 1, tzinfo=timezone.utc))


def pytest_configure(config):
    config.addinivalue_line("markers", "calm: тест с выдержкой отбоя и повторами после отбоя (collector._SETTLE_S)")
    config.addinivalue_line("markers", "wall_clock: drain с нижней границей реальным временем (alert_delivery._wall)")


def pytest_collection_modifyitems(config, items):
    """Файлы *_pg.py целиком в прогоне на PostgreSQL (pytest -m pg), без ручной метки."""
    for item in items:
        if item.path.name.endswith("_pg.py"):
            item.add_marker(pytest.mark.pg)


# Утилиты, без которых тесты helper'ов и скриптов уходят в skip (skipif по shutil.which). В CI
# (job backend) KERVAX_REQUIRE_TOOLS=1: нет хотя бы одной - прогон не начинается. Иначе образ раннера
# без gawk, restic или busybox тихо снимал бы их тесты (test_webserver_log_map_awk_has_no_unknown_regexp_escape).
# Полноту списка проверяет test_build_config.py: каждое имя из which(...) в тестах здесь или в NOT_REQUIRED_TOOLS.
REQUIRED_TOOLS = ("sh", "bash", "dash", "busybox", "awk", "mawk", "gawk", "sed", "grep", "cut", "tr", "head", "tail",
                  "cat", "cp", "dd", "seq", "date", "timeout", "mktemp", "base64", "md5sum", "sha256sum", "gzip",
                  "tar", "git", "curl", "openssl", "python3", "restic", "flock", "readlink",
                  "find", "cmp", "setpriv", "sleep", "sort")
# Нужны не везде, их пропуск законен: node - тесты фронта (за ними следит KERVAX_REQUIRE_FRONT),
# systemd-run и setfacl - сценарии от root на хосте с systemd (в CI их нет)
NOT_REQUIRED_TOOLS = ("node", "systemd-run", "setfacl")


def _awk_is_mawk() -> bool:
    """Тесты совместимости с mawk зовут просто awk: в CI это должен быть mawk, а не gawk."""
    import subprocess

    r = subprocess.run(["awk", "-W", "version"], capture_output=True, text=True, stdin=subprocess.DEVNULL)
    return (r.stdout + r.stderr).lstrip().startswith("mawk")


def pytest_ignore_collect(collection_path, config):
    """KERVAX_TEST_PART=2/3: только файлы этой части полного набора (tests/parts.py)."""
    part = os.environ.get("KERVAX_TEST_PART")
    if part and collection_path.name.startswith("test_") and collection_path.suffix == ".py":
        from tests.parts import files_of

        return True if collection_path.name not in files_of(part) else None
    return None


def pytest_sessionstart(session):
    if os.environ.get("KERVAX_REQUIRE_TOOLS") != "1":
        return
    missing = [t for t in REQUIRED_TOOLS if shutil.which(t) is None]
    if missing:
        raise pytest.UsageError(f"KERVAX_REQUIRE_TOOLS=1, а утилит нет: {' '.join(missing)} - их тесты ушли бы в skip")
    if not _awk_is_mawk():
        raise pytest.UsageError(f"KERVAX_REQUIRE_TOOLS=1, а awk - не mawk ({os.path.realpath(shutil.which('awk'))}): "
                                "тесты совместимости с mawk шли бы под другим awk (update-alternatives --set awk /usr/bin/mawk)")


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item, call):
    """KERVAX_REQUIRE_FRONT=1 (CI, job backend): пропуск теста *_front.py - падение. Без node и
    node_modules фронта такие тесты молча уходили в skip, и проверки фронта не было вовсе."""
    rep = yield
    if rep.skipped and os.environ.get("KERVAX_REQUIRE_FRONT") == "1" and item.path.name.endswith("_front.py"):
        why = rep.longrepr[2] if isinstance(rep.longrepr, tuple) else rep.longrepr
        rep.outcome = "failed"
        rep.longrepr = f"KERVAX_REQUIRE_FRONT=1, а тест фронта пропущен: {why}"
    return rep


@pytest.fixture(autouse=True)
def _calm_off(request, monkeypatch):
    """Без общей выдержки отбоя и тихих повторов (collector._SETTLE_S, _AGAIN_S): тесты каждого вида
    проверяют его собственный отбой тиком позже. Само правило проверяют тесты с меткой calm."""
    if request.node.get_closest_marker("calm"):
        return
    from app import collector

    monkeypatch.setattr(collector, "_SETTLE_S", 0)
    monkeypatch.setattr(collector, "_AGAIN_S", 0)


@pytest.fixture(autouse=True)
def _no_dns_lookups(monkeypatch):
    """Мониторы из панели меряют DNS отдельным запросом (checks._dns_time). В тестах сеть не
    трогаем: домены там выдуманные, а резолвер на машине разработчика бывает медленным."""
    from app import checks

    async def no_lookup(url, timeout):
        return None, True

    monkeypatch.setattr(checks, "_dns_time", no_lookup)

    # адреса доменов для поиска сервера монитора (app/parents.py): по умолчанию домены не
    # резолвятся, тест про это подставляет свои
    from app import parents

    async def no_addrs(host):
        return frozenset()

    monkeypatch.setattr(parents, "_lookup", no_addrs)
    monkeypatch.setattr(parents, "_dns", {})
    monkeypatch.setattr(parents, "_dns_busy", set())
    monkeypatch.setattr(parents, "_dns_bg", set())

    # обратное имя адреса для подписи группы мониторов (app/site_group.py)
    from app import site_group

    async def no_ptr(ip):
        raise OSError("в тестах без DNS")

    monkeypatch.setattr(site_group, "_ptr", no_ptr)
    monkeypatch.setattr(site_group, "_ptr_cache", {})

    # куда панели можно ходить (app/net_guard.py): имена не резолвим, судим по самому адресу
    from app import net_guard

    async def no_resolve(host, timeout):
        return []

    monkeypatch.setattr(net_guard, "_resolve", no_resolve)


@pytest.fixture(autouse=True)
def _scheduler_memory_clean():
    """Отметка массового молчания парка одного теста не дает отбой в следующем."""
    from app import collector

    collector._gap_said.clear()
    yield
    collector._gap_said.clear()


@pytest.fixture(autouse=True)
def _ansible_refusals_clean():
    """Отказы токену ansible по группе пишутся в журнал не чаще раза в минуту: тесту - с чистого листа."""
    from app.api import ansible

    ansible._refused_at.clear()
    yield
    ansible._refused_at.clear()


@pytest.fixture(autouse=True)
def _job_logs_clean():
    """Запросы логов упавших Job живут в памяти планировщика: тесту - с чистого листа."""
    from app import job_logs

    job_logs.reset()
    yield
    job_logs.reset()


# Фикстуры сброса лимитера больше нет: счётчик неудачных входов лежит в базе,
# а база у каждого теста своя временная — сбрасывать глобальное состояние нечего.


@pytest.fixture
async def auth_headers(client: httpx.AsyncClient) -> dict[str, str]:
    response = await client.post(
        "/api/auth/login", json={"username": "admin", "password": "testpass-2026"}
    )
    assert response.status_code == 200
    return {"Authorization": f"Bearer {response.json()['access_token']}"}
