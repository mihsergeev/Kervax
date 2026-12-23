import asyncio
import logging
from contextlib import asynccontextmanager
from typing import AsyncIterator

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import DBAPIError

from app.api import (
    alert_rechecks,
    api_tokens as api_tokens_api,
    alert_history,
    alerts,
    ansible as ansible_api,
    audit,
    autoban as autoban_api,
    auth,
    backup as backup_api,
    branding,
    checks,
    depmap,
    gre as gre_api,
    bsrv_mirror as bsrv_mirror_api,
    health,
    locations,
    login_guard,
    maintenance,
    netlinks as netlinks_api,
    panel_errors as panel_errors_api,
    panel_requests,
    relay as relay_api,
    report,
    search,
    servers,
    settings as settings_api,
    users as users_api,
    vault as vault_api,
    vulns as vulns_api,
)
from app.bootstrap import ensure_admin, ensure_default_location
from app.collector import STOP_BUDGET, collector_loop, pause_watch
from app.config import get_settings
from app.deps import CurrentUser
from app.db import create_engine_and_factory
from app import api_token, client_ip, impersonate, net_guard, panel_errors
from app.body_limit import AnonymousBodyMiddleware, invalid_request
from app.gzip_request import GzipRequestMiddleware
from app.panel_errors import PanelErrorMiddleware
from app.request_watch import RequestWatchMiddleware

_WEAK_SECRETS = {"", "changeme", "dev-insecure-change-me"}
_WEAK_PASSWORDS = {"", "changeme", "admin"}
# остановка: сколько ждать конец идущей стадии планировщика и потом его отмену. Вместе с
# --timeout-graceful-shutdown uvicorn (HTTP-запросы, до lifespan) меньше stop_grace_period 60 с
_STOP_GRACE = STOP_BUDGET  # 45 с, от него же планировщик считает ожидание идущего POST уведомления
_CANCEL_WAIT = 2.0


def _enforce_secrets(settings) -> None:
    """Отказываемся стартовать в проде с дефолтными/слабыми секретами."""
    if settings.debug:
        return
    if settings.jwt_secret in _WEAK_SECRETS or len(settings.jwt_secret) < 32:
        raise RuntimeError(
            "KERVAX_JWT_SECRET не задан или слишком слабый — задайте случайный "
            "секрет (openssl rand -hex 32). Панель не запущена в целях безопасности."
        )
    if settings.admin_password in _WEAK_PASSWORDS:
        raise RuntimeError(
            "KERVAX_ADMIN_PASSWORD не задан или дефолтный — задайте надёжный "
            "пароль. Панель не запущена в целях безопасности."
        )


# SQLSTATE значений, которые PostgreSQL не принимает из запроса: 22000 - asyncpg не закодировал
# параметр (id больше int4), 22001 - строка длиннее колонки, 22003 - переполнение числа, 22021 и
# 22P05 - NUL в строке. Деление на ноль и кривые приведения (тоже класс 22) - ошибки самой панели
_BAD_VALUE_CODES = frozenset({"22000", "22001", "22003", "22021", "22P05"})


async def _bad_db_value(request: Request, exc: DBAPIError) -> JSONResponse:
    """Значение, которое PostgreSQL не принимает, - ошибка запроса, а не панели: NUL в имени
    сервера, заголовке окна, логине или ?q= истории, id больше int4 в пути или теле. Раньше это
    500 на любой странный ввод; теперь 422 без текста SQL. Прочие ошибки базы - как были (500).
    Машинные пути (агент, ansible) - тоже 500: их ввод панель сама чистит и обрезает (NUL в отчете -
    report_data.nul_free), и отказ базы там - ошибка панели (поле длиннее колонки). Ей место в
    журнале ошибок панели, а 422 от машины журнал не пишет: отчет терялся бы молча."""
    code = str(getattr(exc.orig, "sqlstate", None) or getattr(exc.orig, "pgcode", None) or "")
    path = request.url.path if request is not None else ""
    if code not in _BAD_VALUE_CODES or path.startswith(panel_errors.MACHINE):
        raise exc
    # что отклонено - в лог без значений: GET с 422 журнал ошибок панели не пишет
    logging.getLogger("kervax.main").warning("база отклонила значение запроса: %s %s, sqlstate %s",
                                             request.method if request is not None else "", path, code)
    return JSONResponse({"detail": "Недопустимое значение в запросе"}, status_code=422)


def create_app() -> FastAPI:
    # httpx на INFO печатает URL каждого запроса, а токен Telegram-бота живёт ПРЯМО
    # В URL (/bot<token>/sendMessage) — иначе валидный секрет оседает в логах, куда
    # смотрит любой, у кого есть `docker logs`. Оставляем только warning+.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    # IPv6 в скобках в NO_PROXY ронял бы каждый httpx-клиент с trust_env (алерты, бот, фиды)
    net_guard.fix_no_proxy_env()
    settings = get_settings()
    engine, session_factory = create_engine_and_factory(settings.db_url)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        _enforce_secrets(settings)
        await ensure_admin(session_factory, settings)
        await ensure_default_location(session_factory, settings)
        # опечатка в KERVAX_TRUSTED_PROXIES - в лог и в "Ошибки панели", а не молча "никому"
        await client_ip.check_config(session_factory)
        # Планировщик крутим здесь только в одиночном режиме. При масштабировании
        # (несколько веб-воркеров) его выносят в отдельный процесс app.scheduler_run,
        # а веб-воркеры ставят KERVAX_RUN_SCHEDULER=0 — иначе он запустится N раз.
        # Иначе воркер сам следит за паузами: после заморозки машины "на связи" в списке
        # серверов судим с той же льготой, что и планировщик (collector.awaiting_after_pause).
        stop = asyncio.Event()
        task = asyncio.create_task(
            collector_loop(session_factory, settings, stop) if settings.run_scheduler else pause_watch()
        )
        yield
        # Выкладка: планировщик выходит сам после идущей стадии (из паузы между тиками - сразу).
        # cancel() обрывал POST в Telegram посреди отправки: доставка становилась неизвестной,
        # транспорт вставал на 15 минут, потом уходил дубль "Повтор". Не успел за _STOP_GRACE -
        # отменяем и ждем отмену до закрытия базы, до SIGKILL docker (stop_grace_period в compose.yml)
        stop.set()
        await asyncio.wait({task}, timeout=_STOP_GRACE if settings.run_scheduler else 0)
        task.cancel()
        try:
            await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), _CANCEL_WAIT)
        except asyncio.TimeoutError:
            logging.getLogger("kervax.main").warning("фоновая задача не завершилась за %s с", _CANCEL_WAIT)
        await engine.dispose()

    # Swagger UI тянет ассеты с CDN - только в debug. Схема API (openapi.json) в debug открыта, как
    # раньше, а в проде ее отдает маршрут ниже и только после входа: JWT или API-токен любой роли.
    # Без входа поверхность API не раскрываем
    docs_url = "/api/docs" if settings.debug else None
    openapi_url = "/api/openapi.json" if settings.debug else None
    app = FastAPI(
        title=settings.app_name,
        version=settings.version,
        docs_url=docs_url,
        openapi_url=openapi_url,
        lifespan=lifespan,
    )
    app.state.engine = engine
    app.state.session_factory = session_factory
    app.add_exception_handler(DBAPIError, _bad_db_value)
    app.add_exception_handler(RequestValidationError, invalid_request)

    # пометка "админ вошел под чужой учеткой" живет на запрос, сбрасываем ее в начале каждого
    app.add_middleware(impersonate.ResetMiddleware)
    # и пометка "запрос по API-токену" (app/api_token.py)
    app.add_middleware(api_token.ResetMiddleware)
    # большое тело - только со входом в панель (app/body_limit.py)
    app.add_middleware(AnonymousBodyMiddleware)
    # токен агента до чтения тела; агент 1.90+ шлёт отчёт сжатым — см. gzip_request (обход DPI
    # по счётчику байт)
    app.add_middleware(GzipRequestMiddleware)
    # счетчик левых запросов к API: отказы и всплески по адресам (app/request_watch.py)
    app.add_middleware(RequestWatchMiddleware)
    # журнал ошибок самой панели: исключения бэкенда и неудачные действия людей (app/panel_errors.py).
    # Снаружи остальных: видит и то, что упало в них
    app.add_middleware(PanelErrorMiddleware)

    app.include_router(health.router, prefix="/api")
    app.include_router(alert_rechecks.router, prefix="/api")
    app.include_router(alert_rechecks.agent_router, prefix="/api")
    app.include_router(auth.router, prefix="/api")
    app.include_router(users_api.router, prefix="/api")
    # API-токены учеток для автоматизации: только админ и только по входу в панель
    app.include_router(api_tokens_api.router, prefix="/api")
    app.include_router(login_guard.router, prefix="/api")
    app.include_router(panel_requests.router, prefix="/api")
    app.include_router(autoban_api.router, prefix="/api")
    # ошибки интерфейса и "сообщить о проблеме" - любая учетка, просмотр - админ
    app.include_router(panel_errors_api.router, prefix="/api")
    app.include_router(audit.router, prefix="/api")
    app.include_router(checks.router, prefix="/api")
    app.include_router(alerts.router, prefix="/api")
    # история алертов - для всех учеток, но под их права (как персональная рассылка)
    app.include_router(alert_history.router, prefix="/api")
    app.include_router(report.router, prefix="/api")
    app.include_router(search.router, prefix="/api")
    app.include_router(depmap.router, prefix="/api")
    app.include_router(vulns_api.router, prefix="/api")
    app.include_router(locations.router, prefix="/api")
    app.include_router(maintenance.router, prefix="/api")
    app.include_router(relay_api.router, prefix="/api")
    app.include_router(gre_api.router, prefix="/api")
    app.include_router(bsrv_mirror_api.router, prefix="/api")
    app.include_router(servers.router, prefix="/api")
    # связь между серверами и трафик за месяц (карточки сервера)
    app.include_router(netlinks_api.router, prefix="/api")
    app.include_router(servers.agent_router, prefix="/api")
    app.include_router(relay_api.agent_router, prefix="/api")
    app.include_router(gre_api.agent_router, prefix="/api")
    app.include_router(bsrv_mirror_api.agent_router, prefix="/api")
    app.include_router(settings_api.router, prefix="/api")
    app.include_router(ansible_api.router, prefix="/api")
    app.include_router(backup_api.router, prefix="/api")
    app.include_router(vault_api.router, prefix="/api")
    # брендирование: GET публичный (экран входа рисуется до авторизации),
    # загрузка и удаление — админские (проверка внутри роутера)
    app.include_router(branding.router, prefix="/api")

    if openapi_url is None:
        @app.get("/api/openapi.json", include_in_schema=False)
        async def openapi_schema(_: CurrentUser) -> JSONResponse:
            """Схема API для клиентов с API-токеном (docs/api.md): только после входа."""
            return JSONResponse(app.openapi())

    return app


app = create_app()
