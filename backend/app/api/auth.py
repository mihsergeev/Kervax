import asyncio
import hashlib
import hmac
import inspect
import logging
import math
import re
import secrets
import string
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, HTTPException, Request, Response, status
from sqlalchemy import and_, func, or_, select, update

from app import alerts, audit, client_ip, impersonate, ratelimit, settings_store, tg_bot, tg_fmt, totp
from app.config import get_settings
from app import api_token
from app.api_token import api_token_ok
from app.deps import CurrentUser, SessionDep
from app.models import AuditLog, LoginBan, User
from app.schemas import (
    LoginRequest,
    MeApiTokenOut,
    MeOut,
    PasswordChangeRequest,
    TelegramLinkOut,
    TelegramOut,
    TelegramUpdate,
    TokenResponse,
    TwoFAEnableRequest,
    TwoFASetupOut,
    TwoFAStatusOut,
    TwoFAVerifyRequest,
)
from app.security import create_access_token, hash_password, verify_password

router = APIRouter(prefix="/auth", tags=["auth"])
log = logging.getLogger(__name__)

# фиктивный хэш для сравнения при несуществующем юзере — выравнивает время
# ответа, чтобы по задержке нельзя было перечислять логины
_DUMMY_HASH = hash_password("no-such-user-timing-guard")


def _client_key(request: Request) -> str:
    """Адрес того, кто входит, за своими прокси (см. app/client_ip.py)."""
    return client_ip.request_key(request)


class _Source:
    """Кто входит, для счетчика неудач: адрес за своими прокси (app/client_ip.py), обычный захват
    попытки и блокировка после неудач. Если адрес не определен (чужой прокси или шлюз docker),
    ключ - адрес этого прокси: все клиенты за ним делят счет и блокировку, админ видит подсказку
    задать KERVAX_TRUSTED_PROXIES. Белый список - только для адреса за точно известными прокси.
    key - ключ счетчика (IPv6 - сеть /64, ratelimit.source_key), ip - сам адрес для журнала."""

    def __init__(self, request: Request, guard: ratelimit.Guard) -> None:
        who = client_ip.request_client(request)
        self.ip, self.known = who.ip, who.known
        self.factory = getattr(getattr(request.app, "state", None), "session_factory", None)
        self.key = ratelimit.source_key(who.ip)
        exact = who.known and who.exact
        self.trusted = exact and guard.allowed(who.ip) is not None
        if guard.allow and not exact and not who.quiet:
            # белый список задан, но молча не действовал бы: подсказка админу
            state = getattr(request.app, "state", None)
            client_ip.note_allowlist_inactive(getattr(state, "session_factory", None), who)


def ban_words(minutes: int) -> str:
    return {15: "на 15 минут", 60: "на час", 360: "на 6 часов", 1440: "на сутки"}.get(
        minutes, f"на {minutes} мин")


async def _lockout_alert(session, settings, ban: LoginBan) -> None:
    """Алерт о подборе пароля. Один на адрес: повторная блокировка того же адреса за сутки идет
    без алерта (она и так на сутки). И не чаще раза в час: при подборе с сотни адресов иначе
    пришла бы сотня сообщений - кого заблокировали молча, перечисляет следующий алерт, а все
    видно в окне Пользователи."""
    others = select(LoginBan.id).where(LoginBan.id != ban.id)
    if await session.scalar(others.where(
            LoginBan.alerted.is_(True), LoginBan.created_at >= ban.created_at - timedelta(hours=1)).limit(1)):
        return
    quiet = list(await session.scalars(select(LoginBan).where(
        LoginBan.id != ban.id, LoginBan.alerted.is_(False), LoginBan.repeat.is_(False),
        LoginBan.created_at >= ban.created_at - timedelta(days=1)).order_by(LoginBan.id)))
    for b in [ban, *quiet]:
        b.alerted = True
    await session.commit()
    minutes = round((ban.until - ban.created_at).total_seconds() / 60)
    # Коротко (формат A, app/tg_fmt.py): кто подбирает и что с ним сделали. Сколько попыток,
    # кого еще заблокировали за сутки, белый список - в окне Пользователи, раздел Защита входа
    lines = [f"🚨🔐 {tg_fmt.panel_name()}", "Подбирают пароль к панели", f"{ban.key} заблокирован {ban_words(minutes)}"]
    keys = list(dict.fromkeys(b.key for b in quiet if b.key != ban.key))
    if keys:
        lines.append(f"За сутки еще: {tg_fmt.names(keys)}")
    elif getattr(ban, "tried", None):
        lines.append(f"Логины: {await _known_logins(session, ban.tried)}")
    await alerts.security_alert(session, settings, "\n".join(lines))


async def _known_logins(session, names: list[str]) -> str:
    """Логины для алерта: только те, что есть в панели, сравнение строк как есть. Остальные пишет
    атакующий (текст в чат алертов), вместо них "?" и сколько их: "admin, ? x3"."""
    names = list(dict.fromkeys(n for n in names if n))
    have = set(await session.scalars(select(User.username).where(User.username.in_(names)))) if names else set()
    known = [x for x in names if x in have]
    other = len(names) - len(known)
    return ", ".join([*known, *([f"? x{other}"] if other else [])])


async def _record_failure(
    session, settings, src: _Source, username: str, action: str, guard: ratelimit.Guard, device: str = "",
) -> None:
    """Пишет неудачный вход в журнал и считает его; на переходе в блокировку - запись о ней и
    алерт (подбор пароля). Адрес из белого списка не считается: только запись в журнале."""
    key = src.key
    if src.trusted:
        await audit.record(session, username, action, key, "адрес в белом списке")
        return
    await ratelimit.record_user_failure(session, username)
    if device:
        await ratelimit.record_device_failure(session, device)
    ban = await ratelimit.record_failure(session, key, guard, username)
    await _slowdown_alert(session, settings, src, username)
    note = "" if src.known else "адрес клиента не определен, это адрес прокси (KERVAX_TRUSTED_PROXIES)"
    if key != src.ip:
        note = f"адрес {src.ip}" + (f"; {note}" if note else "")
    await audit.record(session, username, action, key, note)
    if ban is None:
        return
    minutes = round((ban.until - ban.created_at).total_seconds() / 60)
    await audit.record(
        session, username, "login_lockout", key,
        f"{ban.failures} неудачных входов за 15 минут, блокировка {ban_words(minutes)}"
        + (" (повторно за сутки)" if ban.repeat else ""),
    )
    if not ban.repeat:
        await _lockout_alert(session, settings, ban)


async def _slowdown_alert(session, settings, src: _Source, username: str) -> None:
    """Задержка по логину включена (USER_FREE и больше неудач за час со всех адресов): запись в
    журнал и алерт, один раз на логин за окно (по журналу). Алерт - только про существующую
    учетку: имя несуществующего логина пишет атакующий, а перебор логинов дал бы шквал сообщений.
    Отправка - фоном: время ответа не выдает, есть ли такая учетка."""
    if await ratelimit.user_failures(session, username) < ratelimit.USER_FREE:
        return
    since = datetime.now(timezone.utc) - timedelta(seconds=ratelimit.USER_WINDOW)
    target = ratelimit.stored_login(username)
    if await session.scalar(select(AuditLog.id).where(
            AuditLog.action == "login_slowdown", AuditLog.target == target, AuditLog.ts >= since).limit(1)):
        return
    await audit.record(session, "", "login_slowdown", target,
                       f"{ratelimit.USER_FREE} неудачных входов за час с разных адресов, вход замедлен")
    if src.factory is not None:
        _soon(_slowdown_send(src.factory, settings, username))


_background: set[asyncio.Task] = set()


def _soon(coro) -> None:
    t = asyncio.get_running_loop().create_task(coro)
    _background.add(t)
    t.add_done_callback(_background.discard)


async def drain() -> None:
    """Дождаться фоновых алертов (тесты)."""
    while _background:
        await asyncio.gather(*list(_background), return_exceptions=True)


async def _slowdown_send(factory, settings, username: str) -> None:
    try:
        async with factory() as session:
            if await session.scalar(select(User.id).where(User.username == username)) is None:
                return
            await alerts.security_alert(session, settings, "\n".join([
                f"🚨🔐 {tg_fmt.panel_name()}", f"Подбирают пароль к учетке {username}",
                f"Вход под ней замедлен, до {ratelimit.USER_DELAY_MAX // 60} мин между попытками",
                "Войдите с устройства, где уже входили, или с адреса из белого списка входа"]))
    except Exception:  # noqa: BLE001
        log.warning("алерт о замедлении входа не отправлен", exc_info=True)


# Известное устройство: после входа браузер получает подписанную httpOnly cookie на этот логин
# (DEVICE_DAYS). С ней задержка по логину не действует: атакующий, который со многих адресов держит
# ее включенной, не запирает владельца учетки. Блокировка адреса действует как раньше. Подпись
# включает token_version: смена пароля, сброс админом и выход (он отзывает все токены учетки)
# отзывают и cookie. После ratelimit.DEVICE_FAILS неудач с одной cookie за час обхода нет.
DEVICE_DAYS = 90
_DEVICE_PATH = "/api/auth"


def _device_mac(msg: str) -> str:
    key = hmac.new(get_settings().jwt_secret.encode(), b"kervax/known-device/v1", hashlib.sha256).digest()
    return hmac.new(key, msg.encode(), hashlib.sha256).hexdigest()


def _device_name(username: str) -> str:
    # имя cookie - от логина, но не сам логин: в браузере не видно, под кем тут входили
    return "kx_dev_" + _device_mac(f"name|{username}")[:16]


def _device_value(user: User, exp: int) -> str:
    return f"{exp}.{_device_mac(f'dev|{user.id}|{user.username}|{user.token_version}|{exp}')}"


async def _known_device(session, request: Request, username: str) -> str:
    """Ключ счетчика неудач этой cookie, если она действует для логина; иначе ""."""
    raw = request.cookies.get(_device_name(username)) or ""
    exp, _, mac = raw.partition(".")
    if not exp.isdigit() or int(exp) < datetime.now(timezone.utc).timestamp() or not mac:
        return ""
    user = await session.scalar(select(User).where(User.username == username))
    if user is None or not hmac.compare_digest(mac, _device_value(user, int(exp)).partition(".")[2]):
        return ""
    key = ratelimit.device_key(raw)
    return key if await ratelimit.device_failures(session, key) < ratelimit.DEVICE_FAILS else ""


def _remember_device(request: Request, response: Response, user: User) -> None:
    exp = int(datetime.now(timezone.utc).timestamp()) + DEVICE_DAYS * 86400
    https = request.url.scheme == "https" or (get_settings().panel_url or "").startswith("https://")
    response.set_cookie(_device_name(user.username), _device_value(user, exp), max_age=DEVICE_DAYS * 86400,
                        path=_DEVICE_PATH, httponly=True, secure=https, samesite="strict")


def _busy() -> HTTPException:
    return HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "Подождите секунду и попробуйте снова",
                         headers={"Retry-After": "1"})


@asynccontextmanager
async def _verify_attempt(session, src: _Source, username: str, by_login: bool = True):
    """Захват попытки и блокировка адреса; by_login - еще и задержка по логину (вход с чужого
    устройства). Без нее: адрес из белого списка, известное устройство, уже вошедший пользователь."""
    async with ratelimit.claim_attempt(session, src.key, src.trusted) as claimed:
        if not claimed:
            raise _busy()
        ban = None if src.trusted else await ratelimit.active_ban(session, src.key)
        if ban is not None:
            await ratelimit.note_blocked(session, ban)
            left = (_aware(ban.until) - datetime.now(timezone.utc)).total_seconds()
            raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, f"locked:{max(1, math.ceil(left / 60))}")
        # одна проверка пароля на логин за раз, и ожидание смотрим уже под этим захватом: иначе
        # параллельные попытки с разных адресов проходили бы задержку все вместе
        limited = by_login and not src.trusted
        async with ratelimit.claim_attempt(session, ratelimit.user_claim(username), not limited) as mine:
            if not mine:
                raise _busy()
            wait = await ratelimit.user_wait(session, username) if limited else 0
            if wait:
                # грубо, с запасом вверх: точный момент, когда пароль снова проверяется, не отдаем
                wait = math.ceil(wait / 30) * 30
                raise HTTPException(
                    status.HTTP_429_TOO_MANY_REQUESTS,
                    f"Слишком много неудачных входов под этим логином, попробуйте через {wait} сек.",
                    headers={"Retry-After": str(wait)},
                )
            yield


async def _guarded(
    session, request: Request, username: str, action: str, ok: Callable[[], bool | Awaitable[bool]], err: str,
) -> None:
    """Проверка секрета под тем же счетчиком, что и вход."""
    settings = get_settings()
    guard = await ratelimit.load(session)
    src = _Source(request, guard)
    # пользователь уже вошел: задержка по логину его не касается, адрес и неудачи считаются
    async with _verify_attempt(session, src, username, by_login=False):
        passed = ok()
        if inspect.isawaitable(passed):
            passed = await passed
        if not passed:
            await _record_failure(session, settings, src, username, action, guard)
            raise HTTPException(status.HTTP_400_BAD_REQUEST, err)


async def _take_totp(session, user: User, otp: str | None, **values) -> int | None:
    """Принимает код 2FA только один раз: тот же код больше не подойдет ни для входа, ни для
    включения и отключения 2FA, даже с разных адресов. Условие на счетчик в UPDATE атомарно: из
    параллельных запросов с одним кодом проходит один. values меняются тем же UPDATE.
    Возвращает token_version после UPDATE, None - код не принят."""
    counter = totp.matched_counter(user.totp_secret, otp or "")
    if counter is None or counter <= user.totp_last_counter:
        return None
    return await session.scalar(update(User).where(
        User.id == user.id, User.username == user.username,
        User.token_version == user.token_version, User.totp_enabled.is_(user.totp_enabled),
        User.totp_secret == user.totp_secret, User.totp_last_counter < counter,
    ).values(totp_last_counter=counter, **values).returning(User.token_version)
        .execution_options(synchronize_session=False))


@router.post("/login", response_model=TokenResponse)
async def login(
    body: LoginRequest, request: Request, response: Response, session: SessionDep
) -> TokenResponse:
    settings = get_settings()
    guard = await ratelimit.load(session)
    src = _Source(request, guard)
    key = src.key
    device = await _known_device(session, request, body.username)
    async with _verify_attempt(session, src, body.username, by_login=not device):
        user = await session.scalar(select(User).where(User.username == body.username))
        # Проверяем и фиктивный хэш, чтобы время ответа не выдавало существование логина.
        password_ok = verify_password(body.password, user.password_hash if user else _DUMMY_HASH)
        if user is None or not password_ok:
            await _record_failure(session, settings, src, body.username, "login_fail", guard, device)
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Неверный логин или пароль")
        if user.totp_enabled:
            if not body.otp:
                raise HTTPException(status.HTTP_401_UNAUTHORIZED, "2fa_required")
            if await _take_totp(session, user, body.otp) is None:
                await _record_failure(session, settings, src, body.username, "login_2fa_fail", guard, device)
                raise HTTPException(status.HTTP_401_UNAUTHORIZED, "2fa_invalid")
        await ratelimit.clear(session, key)
    token = create_access_token(
        user.username, settings.jwt_secret, settings.jwt_ttl_minutes,
        user.token_version, user.id,
    )
    await audit.record(session, user.username, "login_ok", src.ip)
    _remember_device(request, response, user)
    return TokenResponse(access_token=token)


@router.post("/password", response_model=TokenResponse)
async def change_password(
    body: PasswordChangeRequest, request: Request, user: CurrentUser, session: SessionDep
) -> TokenResponse:
    """Смена пароля из UI: проверяет текущий, инвалидирует все старые токены."""
    user_id, username, previous_version = user.id, user.username, user.token_version
    # С украденным токеном текущий пароль подбирали без ограничений: тот же счетчик неудач
    # и блокировка адреса, что у входа
    await _guarded(session, request, username, "password_fail",
                   lambda: verify_password(body.current_password, user.password_hash), "Неверный текущий пароль")
    # После проверки старая учетка могла исчезнуть, а ее id получить новая. Не меняем
    # пароль новой личности и не выпускаем для нее токен по старому паролю.
    version = await session.scalar(update(User).where(
        User.id == user_id, User.username == username, User.token_version == previous_version,
    ).values(
        password_hash=hash_password(body.new_password), token_version=User.token_version + 1,
    ).returning(User.token_version).execution_options(synchronize_session=False))
    if version is None:
        await session.rollback()
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Недействительный или отсутствующий токен")
    await session.commit()
    await audit.record(session, username, "password_change", username)
    settings = get_settings()
    await alerts.security_alert(
        session, settings,
        f"⚠️🔑 {tg_fmt.panel_name()}\nСменили пароль {username}\nС адреса {_client_key(request)}",
    )
    token = create_access_token(
        username, settings.jwt_secret, settings.jwt_ttl_minutes,
        version, user_id,
    )
    return TokenResponse(access_token=token)


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
async def logout(user: CurrentUser, session: SessionDep) -> None:
    """Выход: токен перестает действовать сразу, а не через 12 часов. Отзываются все токены
    учетки (версия общая), то есть и вход с других устройств: украденный токен иначе жил бы
    до срока. Вход под чужой учеткой так не закрыть - для него "Вернуться к себе"."""
    if impersonate.acting() is not None:
        return
    user.token_version += 1
    await session.commit()
    await audit.record(session, user.username, "logout", user.username)


@router.get("/me", response_model=MeOut)
@api_token_ok
async def me(user: CurrentUser) -> MeOut:
    out = MeOut.model_validate(user)
    a = impersonate.acting()
    if a is not None:
        out = out.model_copy(update={"impersonator": a.admin, "imp_id": a.imp_id, "imp_expires": a.expires_at})
    tok = api_token.using()
    if tok is not None:
        exp = tok.expires_at
        out = out.model_copy(update={"api_token": MeApiTokenOut(
            name=tok.name, scope=tok.scope, expires_at=exp if exp is None or exp.tzinfo else exp.replace(tzinfo=timezone.utc),
        )})
    return out


# входы под учеткой: удачные, неудачные (пароль, код 2FA) и блокировки после перебора
_MY_LOGINS = ("login_ok", "login_fail", "login_2fa_fail", "login_blocked", "login_lockout")
_MY_FAILS = ("login_fail", "login_2fa_fail")
_MY_SHOWN = 10


def _aware(ts: datetime | None) -> datetime | None:
    return ts if ts is None or ts.tzinfo else ts.replace(tzinfo=timezone.utc)


@router.get("/me/activity")
async def my_activity(user: CurrentUser, session: SessionDep) -> dict:
    """Окно "Моя учетка": последние входы под этой учеткой с адресами, неудачные попытки за
    сутки (не подбирают ли пароль) и когда менялся пароль - сам или сброс админом. Весь журнал
    видит только админ, здесь - только свое."""
    # учетка, заново заведенная под именем удаленной, не видит ее входы и адреса
    since = AuditLog.ts >= select(User.created_at).where(User.id == user.id).scalar_subquery()
    rows = (await session.execute(
        select(AuditLog.ts, AuditLog.action, AuditLog.target)
        .where(AuditLog.username == user.username, AuditLog.action.in_(_MY_LOGINS), since)
        .order_by(AuditLog.id.desc()).limit(_MY_SHOWN))).all()
    fails = await session.scalar(select(func.count()).select_from(AuditLog).where(
        AuditLog.username == user.username, AuditLog.action.in_(_MY_FAILS), since,
        AuditLog.ts >= datetime.now(timezone.utc) - timedelta(days=1))) or 0
    pw = await session.scalar(select(func.max(AuditLog.ts)).where(since, or_(
        and_(AuditLog.username == user.username, AuditLog.action == "password_change"),
        and_(AuditLog.action == "user_reset_pw", AuditLog.target == user.username))))
    return {
        "logins": [{"ts": _aware(ts).isoformat(), "action": a, "ip": ip or ""} for ts, a, ip in rows],
        "fails_24h": fails,
        "password_changed": _aware(pw).isoformat() if pw else None,
    }


@router.get("/2fa", response_model=TwoFAStatusOut)
async def twofa_status(user: CurrentUser) -> TwoFAStatusOut:
    return TwoFAStatusOut(enabled=user.totp_enabled)


@router.post("/2fa/setup", response_model=TwoFASetupOut)
async def twofa_setup(user: CurrentUser, session: SessionDep) -> TwoFASetupOut:
    if user.totp_enabled:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "2FA уже включена — сначала отключите её",
        )
    secret = totp.random_secret()
    # Ожидающий подтверждения секрет. Условие в UPDATE: параллельное включение со старым
    # секретом не должно получить замену уже активного. Счетчик относится к прежнему секрету:
    # коды нового им не повторить, а без сброса повторное включение ждало бы до минуты
    done = await session.scalar(update(User).where(
        User.id == user.id, User.username == user.username, User.totp_enabled.is_(False),
    ).values(totp_secret=secret, totp_last_counter=0).returning(User.id)
        .execution_options(synchronize_session=False))
    if done is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "2FA уже включена — сначала отключите её")
    await session.commit()
    return TwoFASetupOut(
        secret=secret,
        otpauth_uri=totp.provisioning_uri(secret, user.username),
    )


@router.post("/2fa/enable", response_model=TwoFAStatusOut)
async def twofa_enable(
    body: TwoFAEnableRequest, request: Request, user: CurrentUser, session: SessionDep
) -> TwoFAStatusOut:
    if user.totp_enabled:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "2FA уже включена")
    if not user.totp_secret:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, "Сначала запросите настройку (setup)"
        )
    user_id, username = user.id, user.username
    if not body.current_password:
        # Вкладка со старой сборкой шлет включение без пароля. Это не подбор: в счетчик неудач
        # не идет, иначе пять нажатий блокировали бы адрес и слали алерт о подборе
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Обновите страницу: нужен текущий пароль")
    # текущий пароль, как при смене пароля: тот же счетчик неудач и блокировка адреса
    await _guarded(session, request, username, "2fa_enable_fail",
                   lambda: verify_password(body.current_password, user.password_hash), "Неверный текущий пароль")
    # Код подтверждения тоже расходуется: им же нельзя сразу войти. Сеансы, открытые одним
    # паролем (и украденный токен), закрываются, как при смене пароля; этому клиенту - новый токен
    version = await _take_totp(session, user, body.otp, totp_enabled=True, token_version=User.token_version + 1)
    if version is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Неверный код")
    await session.commit()
    await audit.record(session, username, "2fa_enable", username)
    settings = get_settings()
    token = create_access_token(username, settings.jwt_secret, settings.jwt_ttl_minutes, version, user_id)
    return TwoFAStatusOut(enabled=True, access_token=token)


@router.post("/2fa/disable", response_model=TwoFAStatusOut)
async def twofa_disable(
    body: TwoFAVerifyRequest, request: Request, user: CurrentUser, session: SessionDep
) -> TwoFAStatusOut:
    if not user.totp_enabled:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "2FA не включена")
    # шесть цифр с украденным токеном перебирались бы без счета: тот же лимит, что у входа.
    # Код одноразовый, как при входе: подсмотренный или уже введенный код 2FA не отключит.
    # Сеансы не отзываются: все они открыты с кодом (открытые без него закрыло включение)
    async def take() -> bool:
        return await _take_totp(session, user, body.otp, totp_enabled=False, totp_secret="") is not None

    await _guarded(session, request, user.username, "2fa_disable_fail", take, "Неверный код")
    await session.commit()
    await audit.record(session, user.username, "2fa_disable", user.username)
    return TwoFAStatusOut(enabled=False)


# --- персональные Telegram-алерты ---------------------------------------------
# Привязка сделана «кодом в чат», а не вводом chat id руками: узнать свой id без
# сторонних ботов человек не может, а перепутать чужой — запросто (алерты про твою
# инфраструктуру уходили бы незнакомцу). Панель забирает апдейты бота и ищет код.

_LINK_ALPHABET = string.ascii_uppercase + string.digits
_TG_TOKEN = re.compile(r"\d+:[A-Za-z0-9_-]{30,}")


async def _tg_api(session, user: User) -> tuple[str, str]:
    """(база api, токен) для этой учётки: свой бот либо общий бот панели."""
    cfg = await settings_store.get_alert_config(session, get_settings())
    return alerts.tg_base(cfg.get("telegram_api")), (user.tg_token or cfg.get("telegram_token") or "")


async def _bot_name(api: str, token: str) -> str:
    if not token:
        return ""
    try:
        # тот же путь, что у алертов: адрес API проверяется и закрепляется на каждом запросе
        r = await alerts.tg_request(f"{api}/bot{token}/getMe", method="GET", timeout=10)
        if r.status_code != 200:  # не raise_for_status: в его тексте адрес с токеном
            return ""
        return "@" + (r.json().get("result", {}).get("username") or "")
    except Exception:  # noqa: BLE001 — имя бота не критично, покажем пустым
        return ""


async def _tg_state(session, user: User) -> TelegramOut:
    api, token = await _tg_api(session, user)
    return TelegramOut(
        chat_id=user.tg_chat_id,
        own_token=bool(user.tg_token),
        alerts=user.tg_alerts,
        bot=await _bot_name(api, token),
        ready=bool(user.tg_chat_id and token),
    )


@router.get("/telegram", response_model=TelegramOut)
async def telegram_status(user: CurrentUser, session: SessionDep) -> TelegramOut:
    return await _tg_state(session, user)


@router.post("/telegram/link", response_model=TelegramLinkOut)
async def telegram_link(user: CurrentUser, session: SessionDep) -> TelegramLinkOut:
    """Выдаёт одноразовый код: его надо отправить боту, затем нажать «Проверить»."""
    api, token = await _tg_api(session, user)
    if not token:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "Бот не настроен: укажите свой токен или попросите админа заполнить общий",
        )
    # живет 10 минут и только в личном чате с ботом (tg_bot.link_code_*)
    code = "".join(secrets.choice(_LINK_ALPHABET) for _ in range(tg_bot.LINK_LEN))
    user.tg_link_code = tg_bot.link_code_store(code, datetime.now(timezone.utc))
    await session.commit()
    return TelegramLinkOut(code=f"/link {code}", bot=await _bot_name(api, token))


@router.post("/telegram/confirm", response_model=TelegramOut)
async def telegram_confirm(user: CurrentUser, session: SessionDep) -> TelegramOut:
    """Ищет код в свежих сообщениях бота и запоминает чат отправителя.

    offset намеренно НЕ передаём: апдейты остаются в очереди Telegram, иначе
    привязка одного сотрудника «съедала» бы сообщения остальных."""
    if not user.tg_link_code:
        if user.tg_chat_id:
            return await _tg_state(session, user)  # код уже нашел бот панели
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Сначала получите код")
    code = tg_bot.link_code_parse(user.tg_link_code, datetime.now(timezone.utc))
    if not code:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Код устарел, получите новый")
    api, token = await _tg_api(session, user)
    if not token:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Бот не настроен")
    cfg = await settings_store.get_alert_config(session, get_settings())
    if alerts.buttons_on(cfg) and token == cfg.get("telegram_token"):
        # апдейты общего бота читает сама панель (кнопки под алертами): getUpdates отсюда
        # получил бы 409, а код найдет и привяжет опрос бота
        raise HTTPException(
            status.HTTP_404_NOT_FOUND,
            "Код еще не дошел до бота - отправьте его и нажмите еще раз через пару секунд",
        )
    try:
        r = await alerts.tg_request(f"{api}/bot{token}/getUpdates", params={"limit": 100}, method="GET",
                                    timeout=15)
        if r.status_code != 200:  # не raise_for_status: в его тексте адрес с токеном
            raise RuntimeError(f"HTTP {r.status_code}")
        updates = r.json().get("result", [])
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(
            status.HTTP_502_BAD_GATEWAY, "Не удалось опросить бота"
        ) from exc
    chat = ""
    for upd in updates:
        # только личный чат: в группе и канале код видят все
        msg = upd.get("message") or {}
        if code in (msg.get("text") or "") and (msg.get("chat") or {}).get("type", "private") == "private":
            chat = str((msg.get("chat") or {}).get("id") or "")
    if not chat:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND,
            "Сообщение с кодом не найдено — отправьте его боту и попробуйте снова",
        )
    user.tg_chat_id = chat
    user.tg_link_code = ""
    await session.commit()
    await audit.record(session, user.username, "tg_link", chat)
    return await _tg_state(session, user)


@router.patch("/telegram", response_model=TelegramOut)
async def telegram_update(
    body: TelegramUpdate, user: CurrentUser, session: SessionDep
) -> TelegramOut:
    if body.alerts is not None:
        user.tg_alerts = body.alerts
    if body.chat_id is not None and body.chat_id.strip() not in ("", user.tg_chat_id):
        # чужой chat_id руками: нажатия кнопок в том чате сопоставлялись бы с этой учеткой, а
        # алерты уходили бы в чужую личку. Чат задается только кодом /link
        raise HTTPException(status.HTTP_400_BAD_REQUEST,
                            "Чат привязывается кодом: получите код и отправьте его боту")
    if body.chat_id is not None and not body.chat_id.strip():
        user.tg_chat_id = ""
    if body.token is not None:
        tok = body.token.strip()
        # токен идет в URL запросов к Telegram: только формат токена бота, иначе им можно было
        # дернуть любой путь на хосте API
        if tok and not _TG_TOKEN.fullmatch(tok):
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Это не похоже на токен бота (123456:ABC...)")
        user.tg_token = tok
    await session.commit()
    await audit.record(session, user.username, "tg_update", user.username)
    return await _tg_state(session, user)


@router.post("/telegram/test", response_model=TelegramOut)
async def telegram_test(user: CurrentUser, session: SessionDep) -> TelegramOut:
    api, token = await _tg_api(session, user)
    if not (token and user.tg_chat_id):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Telegram не привязан")
    try:
        await alerts.tg_send(
            api, token, user.tg_chat_id,
            f"✅ {tg_fmt.panel_name()}: проверка связи для {user.username}. "
            "Алерты по вашим серверам и сайтам будут приходить сюда.",
        )
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "Не удалось отправить проверочное сообщение") from exc
    return await _tg_state(session, user)


@router.delete("/telegram", response_model=TelegramOut)
async def telegram_unlink(user: CurrentUser, session: SessionDep) -> TelegramOut:
    user.tg_chat_id = ""
    user.tg_token = ""
    user.tg_link_code = ""
    await session.commit()
    await audit.record(session, user.username, "tg_unlink", user.username)
    return await _tg_state(session, user)
