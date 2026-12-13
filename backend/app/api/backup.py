from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Body, HTTPException, status

from app import audit, backup, settings_store
from app.config import get_settings
from app.api_token import no_api_token
from app.deps import AdminUser, SessionDep
from app.schemas import BackupConfig, BackupFileInfo, BackupOverview, BackupPart, RestoreResult

router = APIRouter(prefix="/backup", tags=["backup"])


@router.get("/config", response_model=BackupConfig)
async def get_config(_: AdminUser, session: SessionDep) -> BackupConfig:
    cfg = await settings_store.get_backup_config(session, get_settings())
    return BackupConfig(**cfg)


@router.put("/config", response_model=BackupConfig)
async def put_config(
    body: BackupConfig, user: AdminUser, session: SessionDep
) -> BackupConfig:
    await settings_store.set_backup_config(session, body.interval_hours, body.keep)
    await audit.record(session, user.username, "backup_config", "")
    cfg = await settings_store.get_backup_config(session, get_settings())
    return BackupConfig(**cfg)


@router.get("/overview", response_model=BackupOverview)
async def overview(_: AdminUser, session: SessionDep) -> BackupOverview:
    settings = get_settings()
    cfg = await settings_store.get_backup_config(session, settings)
    raw = await settings_store.get_raw(session, settings_store.BACKUP_LAST_KEY)
    last = datetime.fromisoformat(raw) if raw else None
    files = backup.list_files(settings)
    nxt = None
    if cfg["interval_hours"] > 0:
        # без прошлого автобэкапа - на ближайшем проходе сборщика
        nxt = last + timedelta(hours=cfg["interval_hours"]) if last else datetime.now(timezone.utc)
    return BackupOverview(
        interval_hours=cfg["interval_hours"],
        keep=cfg["keep"],
        last_auto=last,
        next_auto=nxt,
        files=[BackupFileInfo(**f) for f in files],
        total_bytes=sum(f["size"] for f in files),
        parts=[BackupPart(**p) for p in await backup.contents(session)],
    )


_AUDIT_DOWN = "Не удалось записать выгрузку в журнал действий - файл не отдан, попробуйте позже"


async def _logged(session, username: str, action: str, target: str) -> None:
    """Выгрузка без записи в журнале не отдается: сбой журнала - 503 с понятным текстом."""
    try:
        await audit.record(session, username, action, target, required=True)
    except Exception:  # noqa: BLE001 - любой сбой записи журнала
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, _AUDIT_DOWN) from None


@router.get("/export")
@no_api_token
async def export_now(user: AdminUser, session: SessionDep) -> dict:
    """Свежий бэкап конфигурации (без метрик), зашифрованный, — фронт сохранит как файл.
    Выгрузка всей конфигурации с учетками и доступами - в журнал действий, как и восстановление;
    не записалось - файла нет."""
    data = await backup.export_sealed(session, get_settings())
    await _logged(session, user.username, "backup_export", "")
    return data


@router.get("/list", response_model=list[BackupFileInfo])
async def list_backups(_: AdminUser) -> list[BackupFileInfo]:
    return [BackupFileInfo(**f) for f in backup.list_files(get_settings())]


@router.get("/file/{name}")
@no_api_token
async def get_file(name: str, user: AdminUser, session: SessionDep) -> dict:
    try:
        data = backup.read_file(get_settings(), name)
    except FileNotFoundError:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Файл не найден")
    except ValueError as e:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(e))
    await _logged(session, user.username, "backup_download", name)
    return data


@router.post("/run", response_model=BackupFileInfo)
async def run_now(user: AdminUser, session: SessionDep) -> BackupFileInfo:
    """Создать файл автобэкапа на сервере прямо сейчас."""
    settings = get_settings()
    cfg = await settings_store.get_backup_config(session, settings)
    name = await backup.write_auto_backup(session, settings, cfg["keep"])
    await audit.record(session, user.username, "backup_run", name)
    info = next((f for f in backup.list_files(settings) if f["name"] == name), None)
    return BackupFileInfo(**info)


@router.post("/restore", response_model=RestoreResult)
@no_api_token
async def restore(
    user: AdminUser, session: SessionDep, data: dict = Body(...)
) -> RestoreResult:
    try:
        counts = await backup.import_data(session, data, get_settings())
    except ValueError as e:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(e))
    await audit.record(session, user.username, "backup_restore", "")
    return RestoreResult(restored=counts)
