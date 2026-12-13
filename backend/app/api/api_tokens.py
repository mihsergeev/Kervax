"""API-токены учеток (окно "Пользователи" - "API-токены", только админ): список, выпуск и отзыв.

Сам доступ по токену - app/api_token.py и deps.get_current_user. Здесь только управление, и только
по входу в панель: по API-токену этот роутер закрыт (api_token.DENY_MODULES), чтобы токен не
выпускал новые токены и не продлевал себя."""

from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, HTTPException, Request, status
from sqlalchemy import select, update

from app import api_token, audit
from app.api.auth import _guarded, _take_totp
from app.deps import AdminUser, SessionDep
from app.models import ApiToken, User
from app.schemas import ApiTokenCreate, ApiTokenCreatedOut, ApiTokenOut
from app.security import generate_api_token, hash_agent_token, verify_password

router = APIRouter(prefix="/api-tokens", tags=["api-tokens"])

SCOPE_WORDS = {"read": "чтение", "write": "чтение и запись"}
OTHER_ADMIN = "Токен на учетку другого администратора выпускает только он сам"
NEED_OTP = "Введите код 2FA"
BAD_CONFIRM = "Неверный пароль или код 2FA"


def _aware(dt: datetime | None) -> datetime | None:
    return dt if dt is None or dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _status(tok: ApiToken, now: datetime) -> str:
    if tok.revoked_at is not None:
        return "revoked"
    return "active" if api_token.is_active(tok, now) else "expired"


def _out(tok: ApiToken, username: str, now: datetime) -> ApiTokenOut:
    return ApiTokenOut(
        id=tok.id, name=tok.name, user_id=tok.user_id, username=username, prefix=tok.prefix,
        scope=tok.scope, created_at=_aware(tok.created_at), created_by=tok.created_by,
        expires_at=_aware(tok.expires_at), last_used_at=_aware(tok.last_used_at),
        last_used_ip=tok.last_used_ip or "", revoked_at=_aware(tok.revoked_at), status=_status(tok, now),
    )


@router.get("", response_model=list[ApiTokenOut])
async def list_tokens(_: AdminUser, session: SessionDep) -> list[ApiTokenOut]:
    now = datetime.now(timezone.utc)
    rows = (await session.execute(
        select(ApiToken, User.username).join(User, User.id == ApiToken.user_id).order_by(ApiToken.id.desc())
    )).all()
    return [_out(tok, name, now) for tok, name in rows]


async def _confirm(session, request: Request, admin: User, body: ApiTokenCreate) -> None:
    """Текущий пароль выпускающего и код 2FA, если она включена: токен живет долго, и открытая
    чужая вкладка или украденный JWT входа не должны его выпускать. Тот же счетчик неудач и
    блокировка адреса, что у входа; неудача - запись api_token_create_fail в журнале."""
    if admin.totp_enabled and not body.otp.strip():
        raise HTTPException(status.HTTP_403_FORBIDDEN, NEED_OTP)

    async def ok() -> bool:
        if not body.password or not verify_password(body.password, admin.password_hash):
            return False
        return not admin.totp_enabled or await _take_totp(session, admin, body.otp.strip()) is not None

    try:
        await _guarded(session, request, admin.username, "api_token_create_fail", ok, BAD_CONFIRM)
    except HTTPException as e:
        if e.status_code != status.HTTP_400_BAD_REQUEST:
            raise  # 429: блокировка адреса или параллельная попытка
        raise HTTPException(status.HTTP_403_FORBIDDEN, BAD_CONFIRM) from None


@router.post("", response_model=ApiTokenCreatedOut, status_code=status.HTTP_201_CREATED)
async def create_token(
    body: ApiTokenCreate, request: Request, admin: AdminUser, session: SessionDep,
) -> ApiTokenCreatedOut:
    if body.user_id is not None:
        user = await session.get(User, body.user_id)
    else:
        user = await session.scalar(select(User).where(User.username == body.username))
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Учётка не найдена")
    if user.role == "admin" and user.id != admin.id:
        # токен с правами чужого админа - его полномочия в обход его пароля и 2FA
        raise HTTPException(status.HTTP_403_FORBIDDEN, OTHER_ADMIN)
    admin_name, user_name, user_id = admin.username, user.username, user.id
    await _confirm(session, request, admin, body)
    now = datetime.now(timezone.utc)
    raw = generate_api_token()
    tok = ApiToken(
        user_id=user_id, name=body.name, prefix=api_token.shown_prefix(raw), token_hash=hash_agent_token(raw),
        scope=body.scope, created_at=now, created_by=admin_name,
        expires_at=now + timedelta(days=body.expires_days),
    )
    session.add(tok)
    await session.commit()
    await session.refresh(tok)
    await audit.record(session, admin_name, "api_token_create", user_name,
                       f"{tok.name}#{tok.id} ({tok.prefix}...) для {user_name}: {SCOPE_WORDS[tok.scope]}, "
                       f"до {_aware(tok.expires_at).date().isoformat()}")
    return ApiTokenCreatedOut(**_out(tok, user_name, now).model_dump(), token=raw)


@router.delete("/{token_id}", status_code=status.HTTP_204_NO_CONTENT)
async def revoke_token(token_id: int, admin: AdminUser, session: SessionDep) -> None:
    """Отзыв: токен перестает действовать сразу, строка остается в списке и в журнале. Повторный
    отзыв ничего не меняет."""
    tok = await session.get(ApiToken, token_id)
    if tok is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Токен не найден")
    # условием в UPDATE: два отзыва наперегонки дают одну запись в журнале
    res = await session.execute(
        update(ApiToken).where(ApiToken.id == token_id, ApiToken.revoked_at.is_(None))
        .values(revoked_at=datetime.now(timezone.utc)).execution_options(synchronize_session=False))
    owner = await session.get(User, tok.user_id)
    await session.commit()
    if not res.rowcount:
        return
    await audit.record(session, admin.username, "api_token_revoke", owner.username if owner else "",
                       f"{tok.name} ({tok.prefix}...)")
