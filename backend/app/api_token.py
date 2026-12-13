"""API-токены учеток: доступ к REST API панели для автоматизации (скрипты, ИИ-агент) без входа по
паролю и 2FA.

Как устроено:
  * токен выдает админ в окне "Пользователи" (api/api_tokens.py) конкретной учетке. Сырое значение
    (kvx_...) показывается один раз, в БД - только SHA-256 (security.hash_agent_token): токен
    высокоэнтропийный, перебор по хешу бессмысленен, а утечка базы не дает рабочих токенов;
  * запрос с Authorization: Bearer kvx_... проверяет deps.get_current_user: токен найден по
    хешу, не отозван, не истек, учетка есть. Дальше действуют все обычные проверки учетки-
    владельца (роль, разделы, группы, can_read_logs). Любой отказ на этом шаге - тот же 401, что и
    у JWT: по ответу не понять, был ли такой токен, отозван он или истек;
  * scope read: любой изменяющий метод - 403, без исключений (даже self-service и чтение логов
    POST-командой). scope write - права роли учетки как есть (у viewer - все равно только чтение);
  * часть маршрутов закрыта для токена всегда (deps.TOKEN_FORBIDDEN): вход и своя учетка,
    учетки, сами токены, сейф, секреты настроек панели;
  * отметка использования (last_used_at, last_used_ip) пишется не чаще раза в TOUCH_EVERY на
    токен, условным UPDATE: несколько воркеров не пишут ее наперегонки на каждый запрос;
  * кто действует, хранит contextvar (как impersonate.acting): по нему audit.record помечает
    записи журнала via_api, а журнал ошибок панели (panel_errors) - "кто" у ошибки.

Неудачные попытки с чужим токеном - обычные 401: их считает app/request_watch.py по адресу клиента
(алерт "левые запросы к панели"), как и любые 401 к API."""

from contextvars import ContextVar
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import ApiToken, User
from app.security import API_TOKEN_PREFIX, API_TOKEN_SHOWN, hash_agent_token

TOUCH_EVERY = timedelta(seconds=60)
SCOPES = ("read", "write")
DEFAULT_DAYS = 90
MAX_DAYS = 365
# отказ токену пишется в журнал не чаще раза на токен и шаблон маршрута за это время
DENIED_EVERY = 600

log = logging.getLogger(__name__)

# отказы токену (deps.get_current_user); начала текстов - ожидаемые отказы журнала ошибок панели
FORBIDDEN = "Недоступно по API-токену: войдите в панель под своей учеткой"
READ_ONLY = "API-токен только для чтения: изменения запрещены"
# ответ с секретом (логин и пароль прокси и т.п.) по токену не отдается
NO_SECRETS = "Недоступно по API-токену"


@dataclass(frozen=True)
class Using:
    token_id: int
    name: str
    username: str
    scope: str
    expires_at: datetime | None = None

    @property
    def label(self) -> str:
        """Токен в журнале: имя и номер (имена у разных токенов бывают одинаковые)."""
        suffix = f"#{self.token_id}"
        return self.name[: 64 - len(suffix)] + suffix


_using: ContextVar[Using | None] = ContextVar("kervax_api_token", default=None)


def set_using(u: Using | None) -> None:
    _using.set(u)


def using() -> Using | None:
    return _using.get()


# Закрытые для токена роутеры целиком (модуль обработчика): вход и своя учетка, учетки, сами
# API-токены, сейф бэкапов, защита входа. Исключения - пометка api_token_ok.
DENY_MODULES = frozenset({
    "app.api.auth", "app.api.users", "app.api.api_tokens", "app.api.vault", "app.api.login_guard",
})
_MARK = "__kervax_api_token__"


def no_api_token(fn):
    """Пометка обработчика: по API-токену - 403 при любом scope (deps.get_current_user)."""
    setattr(fn, _MARK, "deny")
    return fn


def api_token_ok(fn):
    """Пометка обработчика из закрытого роутера, открытого токену (GET /api/auth/me)."""
    setattr(fn, _MARK, "allow")
    return fn


def endpoint_denied(endpoint) -> bool:
    """Закрыт ли обработчик для API-токена. Обработчик неизвестен - закрыт."""
    if endpoint is None:
        return True
    mark = getattr(endpoint, _MARK, None)
    if mark is not None:
        return mark == "deny"
    return getattr(endpoint, "__module__", "") in DENY_MODULES


def looks_like(raw: str) -> bool:
    return raw.startswith(API_TOKEN_PREFIX)


def shown_prefix(raw: str) -> str:
    return raw[: len(API_TOKEN_PREFIX) + API_TOKEN_SHOWN]


def _aware(dt: datetime | None) -> datetime | None:
    return dt if dt is None or dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def is_active(tok: ApiToken, now: datetime) -> bool:
    exp = _aware(tok.expires_at)
    return tok.revoked_at is None and (exp is None or exp > now)


async def authenticate(session: AsyncSession, raw: str) -> tuple[User, ApiToken] | None:
    """Учетка и строка токена по сырому значению или None (неизвестен, отозван, истек, учетки нет)."""
    tok = await session.scalar(select(ApiToken).where(ApiToken.token_hash == hash_agent_token(raw)))
    if tok is None or not is_active(tok, datetime.now(timezone.utc)):
        return None
    user = await session.get(User, tok.user_id)
    if user is None:
        return None
    return user, tok


async def touch(factory, tok: ApiToken, ip: str) -> None:
    """Отметка использования не чаще раза в TOUCH_EVERY. Условие в самом UPDATE: параллельные
    запросы и воркеры пишут ее один раз, остальные не находят строку. Пишется своей сессией
    (factory - app.state.session_factory): сбой отметки не откатывает сессию запроса и не
    роняет сам запрос. Объект tok не трогаем: иначе на flush сессии запроса ушел бы второй UPDATE."""
    now = datetime.now(timezone.utc)
    last = _aware(tok.last_used_at)
    if factory is None or (last is not None and now - last < TOUCH_EVERY):
        return
    try:
        async with factory() as session:
            await session.execute(
                update(ApiToken)
                .where(ApiToken.id == tok.id,
                       or_(ApiToken.last_used_at.is_(None), ApiToken.last_used_at <= now - TOUCH_EVERY))
                .values(last_used_at=now, last_used_ip=(ip or "")[:64])
                .execution_options(synchronize_session=False)
            )
            await session.commit()
    except Exception:  # noqa: BLE001 - отметка не важнее самого запроса
        log.warning("api token %s: last_used not saved", tok.id, exc_info=True)


# (токен, шаблон маршрута) -> когда отказ последний раз записан в журнал (time.monotonic)
_denied_at: dict[tuple[int, str], float] = {}


async def note_denied(session: AsyncSession, username: str, method: str, template: str) -> None:
    """Запись api_token_denied об отказе токену (закрытый маршрут или запись по токену чтения).
    Не чаще раза на токен и шаблон за DENIED_EVERY в этом процессе: скрипт в цикле не забьет
    журнал. Сбой записи отказ не меняет."""
    u = _using.get()
    if u is None:
        return
    now = time.monotonic()
    key = (u.token_id, template)
    if now - _denied_at.get(key, -DENIED_EVERY - 1) < DENIED_EVERY:
        return
    if len(_denied_at) > 10000:  # память процесса не растет без конца
        for k in [k for k, t in _denied_at.items() if now - t >= DENIED_EVERY]:
            del _denied_at[k]
    _denied_at[key] = now
    from app import audit  # audit импортирует этот модуль

    try:
        await audit.record(session, username, "api_token_denied", template[:255], f"{method} {template}; токен {u.label}")
    except Exception:  # noqa: BLE001
        log.warning("api token %s: denial not logged", u.token_id, exc_info=True)


async def revoke_for(session: AsyncSession, user: User) -> int:
    """Отзывает действующие токены учетки и токены, которые она выпустила. Зовется, когда админ
    сбрасывает учетке пароль и при аварийном сбросе пароля и 2FA: доступ мог уйти чужому, и
    его токены (и выпущенные им) должны перестать действовать вместе со старым паролем. Обычная
    смена своего пароля токены не трогает. Коммит - за вызывающим. Возвращает число отозванных."""
    res = await session.execute(
        update(ApiToken)
        .where(ApiToken.revoked_at.is_(None),
               or_(ApiToken.user_id == user.id, ApiToken.created_by == user.username))
        .values(revoked_at=datetime.now(timezone.utc))
        .execution_options(synchronize_session=False)
    )
    return res.rowcount or 0


async def revoke_issued_by_others(session: AsyncSession, user: User) -> int:
    """Учетку повысили до админа: ее токены, выпущенные кем-то другим, отзываются. Иначе токен,
    выданный на редактора, стал бы админским в обход правила "на админа выпускает только он сам".
    Коммит - за вызывающим."""
    res = await session.execute(
        update(ApiToken)
        .where(ApiToken.revoked_at.is_(None), ApiToken.user_id == user.id, ApiToken.created_by != user.username)
        .values(revoked_at=datetime.now(timezone.utc))
        .execution_options(synchronize_session=False)
    )
    return res.rowcount or 0


def who(username: str) -> str:
    """Подпись для журнала ошибок панели: учетка и имя токена."""
    u = _using.get()
    if u is not None and u.username == username:
        return f"{username} (API: {u.name})"[:64]
    return username


class ResetMiddleware:
    """Сбрасывает пометку в начале каждого запроса: в тестах запросы идут в одной задаче asyncio,
    и пометка перетекала бы в следующий запрос (как impersonate.ResetMiddleware)."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] == "http":
            _using.set(None)
        await self.app(scope, receive, send)
