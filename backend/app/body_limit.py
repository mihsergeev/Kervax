"""Предел тела запроса до его разбора и короткий ответ 422.

FastAPI читает и разбирает JSON раньше, чем выполняет зависимости, то есть до проверки входа.
Поэтому сколько байт принять, решаем здесь, по мере чтения: Content-Length может не быть вовсе
(chunked), а nginx стоит перед панелью не всегда.

Запросы /api/agent/* проверяет gzip_request (токен агента), остальные - AnonymousBodyMiddleware."""

from fastapi import Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.datastructures import Headers
from starlette.exceptions import HTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app import api_token
from app.config import get_settings
from app.security import decode_access_token

# Без входа принимаются только вход в панель и заведение сервера от ansible: это сотни байт
ANON_MAX = 64 * 1024
TOO_LARGE = "Слишком большое тело"
# метка в scope: отказ 413 тому, кто не вошел. Журнал ошибок панели такой не пишет (panel_errors), а
# счетчик левых запросов считает (request_watch); 413 вошедшего и агента с верным токеном - наоборот
ANONYMOUS = "kervax.anonymous_413"

_ERRORS_MAX = 20
_TEXT_MAX = 500


def capped(receive: Receive, limit: int, unknown: Scope | None = None) -> Receive:
    """receive, который отдает не больше limit байт тела, дальше - 413. HTTPException отсюда
    FastAPI пропускает как есть, остаток тела после ответа отбрасывает uvicorn. unknown - scope
    запроса, чей отправитель еще не известен (токен в самом теле)."""
    size = 0

    async def inner() -> Message:
        nonlocal size
        message = await receive()
        size += len(message.get("body") or b"")
        if size > limit:
            if unknown is not None:
                unknown[ANONYMOUS] = True
            raise HTTPException(413, TOO_LARGE)
        return message

    return inner


async def _signed_in(scope: Scope, token: str) -> bool:
    """Наш ли это вход: подпись JWT (и входа под чужой учеткой) или действующий API-токен. Права
    и отзыв по-прежнему проверяет deps.get_current_user."""
    if not api_token.looks_like(token):
        return decode_access_token(token, get_settings().jwt_secret) is not None
    async with scope["app"].state.session_factory() as session:
        return await api_token.authenticate(session, token) is not None


class AnonymousBodyMiddleware:
    """Тело больше ANON_MAX - только запросу со входом в панель (импорт бэкапа, логотип)."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope.get("path", "").startswith("/api/agent/"):
            return await self.app(scope, receive, send)
        size, signed = 0, False

        async def limited() -> Message:
            nonlocal size, signed
            message = await receive()
            if signed:
                return message
            size += len(message.get("body") or b"")
            if size > ANON_MAX:
                scheme, _, token = Headers(scope=scope).get("authorization", "").partition(" ")
                token = token.strip() if scheme.lower() == "bearer" else ""
                if not token:
                    scope[ANONYMOUS] = True
                    raise HTTPException(413, TOO_LARGE)
                if not await _signed_in(scope, token):
                    # вход истек: тот же ответ, что у deps, фронт по нему просит войти заново
                    raise HTTPException(401, "Недействительный или отсутствующий токен")
                signed = True
            return message

        await self.app(scope, limited, send)


def _cut(value):
    return value[:_TEXT_MAX] if isinstance(value, str) else value


async def invalid_request(request: Request, exc: RequestValidationError) -> JSONResponse:
    """422 как у FastAPI (detail: [{type, loc, msg, ctx}]), но первые _ERRORS_MAX ошибок, без
    присланных значений (input) и с обрезанными строками: ответ повторял тело запроса по разу на
    каждую ошибку, вместе с паролями, и собирался дольше, чем разбиралось само тело."""
    detail = []
    for e in exc.errors()[:_ERRORS_MAX]:
        item = {"type": e.get("type"), "loc": [_cut(x) for x in e.get("loc", ())], "msg": _cut(e.get("msg"))}
        if e.get("ctx"):
            item["ctx"] = {k: _cut(v) for k, v in jsonable_encoder(e["ctx"]).items()}
        detail.append(item)
    return JSONResponse({"detail": detail}, status_code=422)
