"""Проверка токена агента до чтения тела и приём сжатых тел (Content-Encoding: gzip).

Зачем. У части провайдеров (наблюдалось на РФ-нодах за DPI) TCP-соединение
убивается по счётчику ОТДАННЫХ вверх байт — примерно после 16–24 КБ. Отчёт
агента в 13 КБ уходит с первого раза, а второй по тому же соединению уже
попадает в чёрную дыру: запрос уходит, ответ не возвращается никогда. Сжатый
отчёт весит в 5–6 раз меньше и до порога не добирается даже на самых жирных
нодах парка. Агент шлёт gzip начиная с 1.90; несжатое тело принимаем как
раньше, поэтому старые агенты продолжают работать без изменений.

Только для /api/agent/* — снаружи распаковывать чужие тела незачем.

Токен проверяется здесь для любого тела, сжатого и нет: FastAPI разбирает JSON и строит ошибки
полей до обработчика, и чужой запрос на мегабайт занимал единственный процесс панели надолго.

Предел есть и на число значений: разбор стоит по числу, а не по мегабайтам. Тело на 8 МБ из длинных
строк - доли секунды, из миллионов коротких чисел - несколько секунд простоя всей панели.
"""

import re
import zlib

from sqlalchemy import select
from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app import report_refused
from app.body_limit import TOO_LARGE, capped

# Потолок распакованного тела. Отчет обычной ноды - до 200 КБ, с 300 контейнерами - 350 КБ, агента с
# доступом к кластеру на 5000 подов (больше он из kube-api не читает) - 2,7 МБ
_MAX_DECOMPRESSED = 8 * 1024 * 1024
# Сжатое тело больше этого не ждем вовсе: агент жмет в 5-6 раз, нормальный отчет - десятки КБ
_MAX_COMPRESSED = 2 * 1024 * 1024
# Значений в отчете (считаем запятые и открытые скобки): у того же кластера на 5000 подов их около 106 тысяч
_MAX_VALUES = 400_000
_PREFIX = "/api/agent/"
_REPORT = _PREFIX + "report"
# Перепроверка присылает кусок отчета: предел тот же
_LIKE_REPORT = {_REPORT, _PREFIX + "alert-recheck-result"}
# У остальных ручек значений единицы, у куска списка пакетов - до 1200 (600 пакетов по два поля), у ответов на
# проверки сайтов - до 50 по десятку. Запятые здесь считаем вне строк: вывод docker и kubectl - одна строка
# на мегабайты, и запятых в ней сколько угодно
_MAX_FEW = 20_000
_STRING = re.compile(rb'"[^"]*+"?')
# Несжатое тело с верным токеном - столько же, сколько распакованное. Результат docker/kube (логи
# контейнера, до 22 млн знаков) агент шлет несжатым: предел как у nginx фронта
_MAX_RAW = {_PREFIX + "docker-result": 25 * 1024 * 1024, _PREFIX + "kube-result": 25 * 1024 * 1024}
# Условия установки helper'ов: токен в самом теле (обработчик берет первые 512 байт), больше не читаем
_TOKEN_IN_BODY = {_PREFIX + p for p in ("relay-wanted", "gre-wanted", "mirror-wanted")}
_MAX_TOKEN_BODY = 4096
# Адрес push-монитора и есть секрет, тело (curl -d из скрипта) обработчик не читает
_PUSH = _PREFIX + "push/"


async def _server_id(scope: Scope, headers: Headers) -> int | None:
    """Чей это токен. Тело читаем только для известного токена сервера. Раньше распаковка шла до проверки
    токена, и любой из интернета клал бэкенд gzip-бомбой. Сами эндпоинты токен проверяют еще
    раз, под замком и вместе с адресом источника: здесь только отсечь чужих до траты памяти."""
    token = headers.get("authorization", "").removeprefix("Bearer ").strip()
    if not token:
        return None
    app = scope.get("app")
    factory = getattr(getattr(app, "state", None), "session_factory", None)
    if factory is None:
        return None
    from app.models import Server
    from app.security import hash_agent_token

    async with factory() as session:
        return await session.scalar(
            select(Server.id).where(Server.token_hash == hash_agent_token(token), Server.enabled.is_(True)))


def _gunzip(raw: bytes) -> bytes | None:
    """Распаковка с потолком: None - распакованное больше _MAX_DECOMPRESSED. Битое тело
    отдаем как есть - пусть валидатор ответит 422, а не 500."""
    d = zlib.decompressobj(wbits=31)
    try:
        out = d.decompress(raw, _MAX_DECOMPRESSED + 1)
        if len(out) > _MAX_DECOMPRESSED or d.unconsumed_tail:
            return None
        out += d.flush()
    except zlib.error:
        return raw
    if len(out) > _MAX_DECOMPRESSED:
        return None
    if not d.eof:
        return raw
    return out


def _too_many(path: str, body: bytes) -> str:
    """Почему тело не разбирать: значений больше, чем бывает на этой ручке. Пусто - можно."""
    limit = _MAX_VALUES if path in _LIKE_REPORT else _MAX_FEW
    n = _values(body)
    if n > limit and path not in _LIKE_REPORT:
        # Строки убираем в два приема, оба за один проход: сначала пары \\ и потом \" (так граница строки остается
        # одной кавычкой, сколько бы черт перед ней ни стояло), затем то, что между кавычками
        body = body.replace(b"\\\\", b"").replace(b'\\"', b"")
        strings = body.count(b'"') // 2
        # строк больше, чем значений и ключей к ним: разбирать по одной незачем
        n = strings if strings > 4 * limit else _values(_STRING.sub(b"", body))
    return f"в нем {n} значений при пределе {limit}" if n > limit else ""


def _values(body: bytes) -> int:
    """Сколько значений в JSON: запятые и вложения. Без скобок вложенные друг в друга пустышки не считались бы."""
    return body.count(b",") + body.count(b"[") + body.count(b"{")


class GzipRequestMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        path = scope.get("path", "") if scope["type"] == "http" else ""
        # GET (скачивание агента, опрос команд, замер) тело не читает
        if not path.startswith(_PREFIX) or path.startswith(_PUSH) or scope["method"] in ("GET", "HEAD"):
            return await self.app(scope, receive, send)
        if path in _TOKEN_IN_BODY:
            return await self.app(scope, capped(receive, _MAX_TOKEN_BODY, scope), send)
        headers = Headers(scope=scope)

        sid = await _server_id(scope, headers)
        if sid is None:
            # тело не читаем вовсе: тот же ответ, что дал бы эндпоинт на чужой токен
            return await JSONResponse({"detail": "Неверный токен агента"}, status_code=401)(scope, receive, send)

        async def refuse(why: str) -> None:
            if path == _REPORT:
                await report_refused.note(scope["app"].state.session_factory, sid, why)
            await JSONResponse({"detail": f"{TOO_LARGE}: {why}"}, status_code=413)(scope, receive, send)

        packed = headers.get("content-encoding", "").lower() == "gzip"
        limit = _MAX_COMPRESSED if packed else _MAX_RAW.get(path, _MAX_DECOMPRESSED)
        data = bytearray()
        while True:
            message = await receive()
            if message["type"] != "http.request":
                break
            data += message.get("body", b"")
            if len(data) > limit:
                return await refuse(f"больше {limit >> 20} МБ" + (" в сжатом виде" if packed else ""))
            if not message.get("more_body", False):
                break

        raw = bytes(data)
        body = _gunzip(raw) if packed else raw
        if body is None:
            return await refuse(f"больше {_MAX_DECOMPRESSED >> 20} МБ")
        if b"\0" in body:
            # UTF-16 и UTF-32: json их разобрал бы, а подсчет значений ниже видит одни байты. Агент шлет UTF-8, и
            # нулевого байта в правильном JSON в UTF-8 не бывает
            return await JSONResponse({"detail": "Тело запроса должно быть в UTF-8"}, status_code=400)(scope, receive, send)
        if why := _too_many(path, body):
            return await refuse(why)
        if body is not raw:
            # Агент кладет файлы helper'ов в отчет как есть, и один битый байт UTF-8 (helper обрезал
            # пример строки лога посреди русской буквы) ронял разбор всего тела: FastAPI отвечал 400,
            # отчет терялся целиком, и живая нода выглядела недоступной. Битые байты - в U+FFFD,
            # остальной отчет доходит
            try:
                body.decode("utf-8")
            except UnicodeDecodeError:
                body = body.decode("utf-8", "replace").encode("utf-8")

        # Content-Length должен описывать РАСПАКОВАННОЕ тело, иначе фреймворк
        # обрежет его на исходной длине; заголовок кодировки снимаем — тело уже сырое.
        scope = dict(scope)
        mutable = MutableHeaders(raw=list(scope["headers"]))
        del mutable["content-encoding"]
        mutable["content-length"] = str(len(body))
        scope["headers"] = mutable.raw

        sent = False

        async def replay() -> Message:
            nonlocal sent
            if sent:
                return {"type": "http.disconnect"}
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}

        await self.app(scope, replay, send)
