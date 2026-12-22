"""Экспорт/импорт конфигурации панели в JSON — БЕЗ тяжёлых тайм-серий (метрик).

В бэкап попадают мониторы, инциденты, локации, серверы (агенты), связи между серверами,
окна обслуживания, скрытые домены, сейф бэкапов (зашифрован паролем сейфа, без него это шум)
и настройки. НЕ попадают: check_samples / location_samples / server_metrics (метрики),
история алертов, логи аудита и пользователи (админ восстанавливается из env при старте).

Восстановление трогает только таблицы, которые есть в файле: старый файл без связей или сейфа
их не сотрет.

Файл (выгрузка и автобэкап на диске) зашифрован: в мониторах лежат пароли и заголовки с
токенами, в настройках токены ботов, а файл уезжает на ноутбук админа и в копии диска.
Ключ выводится из KERVAX_BACKUP_KEY, если он задан, иначе из KERVAX_JWT_SECRET. Чтобы
поднять файл на другой панели, ей нужен тот же ключ: KERVAX_BACKUP_KEY = значение
KERVAX_BACKUP_KEY (или KERVAX_JWT_SECRET) старой панели. Старые открытые файлы
восстанавливаются как раньше.
"""

import base64
import hashlib
import json
import os
import re
import zlib
from datetime import datetime, timezone

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from sqlalchemy import DateTime, delete, false, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app import auth_generations, settings_store
from app.models import (
    AppSetting,
    BackupVaultItem,
    Check,
    CheckIncident,
    IgnoredDomain,
    Location,
    MaintenanceWindow,
    Server,
    ServerLink,
)

FORMAT_VERSION = 1

# Порядок = порядок вставки при восстановлении.
_MODELS = [
    ("locations", Location),
    ("checks", Check),
    ("check_incidents", CheckIncident),
    ("servers", Server),
    ("server_links", ServerLink),
    ("maintenance_windows", MaintenanceWindow),
    ("ignored_domains", IgnoredDomain),
    ("backup_vault", BackupVaultItem),
    ("app_settings", AppSetting),
]

# поля-снимок метрик у серверов — обнуляем (это метрики, не конфиг)
_SERVER_METRIC_FIELDS = ("last_report", "last_seen")
# у связи между серверами - последние попытки и замер, агент пришлет новые
_LINK_STATE_FIELDS = {"win": None, "last_ts": None, "last_loss": None, "last_rtt": None, "last_err": ""}

# Доступы, которые панель выдает и отзывает сама: токен агента и видимые ему группы сайтов,
# логин и пароль ретранслятора, адрес push-монитора. У записи, которая есть в БД, восстановление
# оставляет текущие значения: старый файл не должен оживлять перевыпущенный токен. Запись той же
# считаем по id и created_at: id переиспользуется (SQLite без AUTOINCREMENT, sequence на PG после
# restore), а время создания у другой записи с тем же id будет другим и переносится restore как
# есть. По имени нельзя: сервер и монитор переименовывают. Записей, которых в БД нет, правило не
# касается - доступ берется из файла, иначе восстановление на чистую панель отключило бы все агенты
_KEEP_ACCESS = {
    Server: ("token_hash", "token_site_groups", "relay_user", "relay_password"),
    Check: ("push_token",),
}

_NAME_RE = re.compile(r"^kervax-backup-\d{8}-\d{6}\.json$")


_ENC_ALG = "hkdf-sha256+zlib+aes-256-gcm"
_ENC_AAD = b"kervax-panel-backup"


def _derive(material: str) -> bytes:
    return HKDF(
        algorithm=hashes.SHA256(), length=32, salt=b"kervax-backup", info=b"panel-backup-v1"
    ).derive(material.encode("utf-8"))


def _key_id(key: bytes) -> str:
    # по отпечатку видно, каким ключом закрыт файл, без раскрытия самого ключа
    return hashlib.sha256(key).hexdigest()[:12]


def _keys(settings: Settings) -> list[bytes]:
    """Ключи по порядку: первым шифруем, расшифровать пробуем каждым. JWT-секрет вторым,
    чтобы файлы, сделанные до того, как задали KERVAX_BACKUP_KEY, тоже открывались."""
    out: list[bytes] = []
    for m in (settings.backup_key, settings.jwt_secret):
        if m and (k := _derive(m)) not in out:
            out.append(k)
    return out


def seal(data: dict, settings: Settings) -> dict:
    """Шифрует выгрузку целиком. Снаружи только то, по чему файл узнают: app, format, дата."""
    key = _keys(settings)[0]
    nonce = os.urandom(12)
    raw = zlib.compress(json.dumps(data, ensure_ascii=False).encode("utf-8"), 6)
    ct = AESGCM(key).encrypt(nonce, raw, _ENC_AAD)
    return {
        "app": "kervax",
        "format": FORMAT_VERSION,
        "created_at": data.get("created_at"),
        "encrypted": {
            "alg": _ENC_ALG,
            "key_id": _key_id(key),
            "nonce": base64.b64encode(nonce).decode(),
            "data": base64.b64encode(ct).decode(),
        },
    }


def unseal(data: dict, settings: Settings) -> dict:
    """Открытый файл возвращает как есть, зашифрованный расшифровывает ключом этой панели."""
    enc = data.get("encrypted") if isinstance(data, dict) else None
    if enc is None:
        return data
    if not isinstance(enc, dict) or enc.get("alg") != _ENC_ALG:
        raise ValueError("Неизвестный формат шифрования бэкапа")
    try:
        nonce = base64.b64decode(enc["nonce"])
        ct = base64.b64decode(enc["data"])
    except (KeyError, TypeError, ValueError):
        raise ValueError("Файл бэкапа поврежден")
    for key in _keys(settings):
        try:
            raw = AESGCM(key).decrypt(nonce, ct, _ENC_AAD)
        except InvalidTag:
            continue
        return json.loads(zlib.decompress(raw))
    raise ValueError(
        f"Файл зашифрован ключом другой панели (отпечаток {enc.get('key_id', '?')}). "
        "Впишите в .env этой панели KERVAX_BACKUP_KEY со значением KERVAX_BACKUP_KEY "
        "или KERVAX_JWT_SECRET той панели, где файл сделан, и перезапустите ее"
    )


def _cols(model) -> list:
    return list(model.__table__.columns)


def _serialize(obj, model) -> dict:
    row: dict = {}
    for c in _cols(model):
        val = getattr(obj, c.name)
        if isinstance(val, datetime):
            val = val.isoformat()
        row[c.name] = val
    return row


def _deserialize(row: dict, model) -> dict:
    cols = {c.name: c for c in _cols(model)}
    out: dict = {}
    for k, v in row.items():
        col = cols.get(k)
        if col is None:
            continue  # неизвестное поле — игнорируем (совместимость версий)
        if v is not None and isinstance(col.type, DateTime):
            v = datetime.fromisoformat(v)
        out[k] = v
    if model is Server and row.get("is_dev") and "alert_mode" not in row:
        out["alert_mode"] = "dev"  # файл до режимов алертов (app/alert_mode.py)
    return out


def _same(row_id, created_at) -> tuple | None:
    """Ключ "та же запись" для _KEEP_ACCESS. SQLite отдает время без пояса (оно в UTC)."""
    if row_id is None or created_at is None:
        return None
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=timezone.utc)
    return row_id, created_at


async def _current_access(session: AsyncSession, model) -> dict:
    fields = _KEEP_ACCESS[model]
    rows = await session.execute(select(model.id, model.created_at, *(getattr(model, f) for f in fields)))
    return {key: dict(zip(fields, r[2:])) for r in rows if (key := _same(r[0], r[1])) is not None}


async def export_data(session: AsyncSession) -> dict:
    if session.get_bind().dialect.name != "postgresql":
        return await _export(session)
    # Таблицы читаются несколькими SELECT, в READ COMMITTED у каждого свой момент: монитор мог
    # попасть в бэкап без своего сервера. Один снимок - REPEATABLE READ READ ONLY на отдельном
    # соединении: у сессии вызывающего транзакция уже идет (проверка админа, настройки бэкапа)
    async with session.bind.connect() as connection:
        connection = await connection.execution_options(
            isolation_level="REPEATABLE READ", postgresql_readonly=True)
        async with AsyncSession(bind=connection) as snapshot, snapshot.begin():
            return await _export(snapshot)


async def _export(session: AsyncSession) -> dict:
    tables: dict = {}
    for name, model in _MODELS:
        rows = list(await session.scalars(select(model)))
        serialized = []
        for r in rows:
            d = _serialize(r, model)
            if model is Server:
                for f in _SERVER_METRIC_FIELDS:
                    d[f] = None
            if model is ServerLink:
                d.update(_LINK_STATE_FIELDS)
            serialized.append(d)
        tables[name] = serialized
    return {
        "app": "kervax",
        "format": FORMAT_VERSION,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "tables": tables,
    }


async def export_sealed(session: AsyncSession, settings: Settings) -> dict:
    return seal(await export_data(session), settings)


async def import_data(session: AsyncSession, data: dict, settings: Settings) -> dict:
    if isinstance(data, dict) and data.get("app") == "kervax" and "encrypted" in data:
        data = unseal(data, settings)
    if not isinstance(data, dict) or data.get("app") != "kervax" or "tables" not in data:
        raise ValueError("Это не файл бэкапа Kervax")
    if data.get("format") != FORMAT_VERSION:
        raise ValueError(f"Несовместимая версия бэкапа: {data.get('format')}")
    tables = data["tables"]
    if not isinstance(tables, dict):
        raise ValueError("Это не файл бэкапа Kervax")
    # только таблицы из файла: в бэкапе старой версии нет связей, окон и сейфа - их не трогаем
    present = [(n, m) for n, m in _MODELS if isinstance(tables.get(n), list)]
    postgres = session.get_bind().dialect.name == "postgresql"
    if postgres and present:
        # Записи в эти таблицы ждут завершения восстановления и обновления sequence.
        names = ", ".join(model.__tablename__ for _, model in reversed(present))
        await session.execute(text(f"LOCK TABLE {names} IN SHARE ROW EXCLUSIVE MODE"))
    elif present:
        # SQLite открывает транзакцию только перед первой записью, и снимок доступов ниже читался
        # бы вне нее: перевыпуск токена между снимком и DELETE вернулся бы к прежнему. Пустой
        # UPDATE берет блокировку записи до снимка, чужие записи ждут конца восстановления
        await session.execute(update(AppSetting).where(false()).values(value=AppSetting.value)
                              .execution_options(synchronize_session=False))

    # текущие доступы записей до удаления (_KEEP_ACCESS)
    access = {model: await _current_access(session, model) for _n, model in present if model in _KEEP_ACCESS}
    # Токен ansible, выпущенный или отозванный ("") на этой панели, тоже остается текущим.
    # Строки нет - доступ ни разу не настраивали (чистая панель), он берется из файла
    keep_ansible = await session.scalar(
        select(AppSetting.key).where(AppSetting.key == settings_store.ANSIBLE_KEY)) is not None

    # чистим существующие (в обратном порядке) и вставляем заново
    for _name, model in reversed(present):
        statement = delete(model)
        if model is AppSetting:
            # Эти строки относятся к личности учетки, а не конфигурации панели:
            # старый бэкап не должен возвращать работоспособность отозванным JWT.
            statement = statement.where(~AppSetting.key.startswith(auth_generations.PREFIX),
                                        AppSetting.key != settings_store.ANSIBLE_KEY)
        await session.execute(statement)
    counts: dict = {}
    for name, model in present:
        rows = tables[name]
        for row in rows:
            if model is AppSetting and str(row.get("key", "")).startswith(auth_generations.PREFIX):
                await auth_generations.merge_revocation(session, row["key"], row["value"])
            elif model is AppSetting and row.get("key") == settings_store.ANSIBLE_KEY:
                if not keep_ansible:
                    session.add(model(**_deserialize(row, model)))
            else:
                values = _deserialize(row, model)
                if model in access:
                    values.update(access[model].get(_same(values.get("id"), values.get("created_at"))) or {})
                session.add(model(**values))
        counts[name] = len(rows)

    if postgres:
        # Сначала вставляем явные id. RESTART откатывается вместе с импортом.
        await session.flush()
        for _name, model in present:
            if "id" not in model.__table__.columns:
                continue
            sequence, last_id = (await session.execute(select(
                func.pg_get_serial_sequence(model.__tablename__, "id"), func.max(model.id),
            ))).one()
            if sequence:
                next_id = max(1, (last_id or 0) + 1)
                await session.execute(text(f"ALTER SEQUENCE {sequence} RESTART WITH {next_id}"))
    await session.commit()
    return counts


async def contents(session: AsyncSession) -> list[dict]:
    """Что попадет в бэкап: сколько записей в каждой таблице."""
    out = []
    for name, model in _MODELS:
        n = await session.scalar(select(func.count()).select_from(model))
        out.append({"key": name, "rows": int(n or 0)})
    return out


# --- файлы автобэкапа на диске ---


def backups_dir(settings: Settings) -> str:
    return os.path.join(settings.data_dir, "backups")


def list_files(settings: Settings) -> list[dict]:
    d = backups_dir(settings)
    if not os.path.isdir(d):
        return []
    out = []
    for name in os.listdir(d):
        if not _NAME_RE.match(name):
            continue
        st = os.stat(os.path.join(d, name))
        out.append(
            {
                "name": name,
                "size": st.st_size,
                "created_at": datetime.fromtimestamp(
                    st.st_mtime, timezone.utc
                ).isoformat(),
            }
        )
    out.sort(key=lambda x: x["name"], reverse=True)
    return out


def read_file(settings: Settings, name: str) -> dict:
    if not _NAME_RE.match(name):
        raise ValueError("Недопустимое имя файла")
    path = os.path.join(backups_dir(settings), name)
    if not os.path.isfile(path):
        raise FileNotFoundError(name)
    with open(path, encoding="utf-8") as f:
        return json.load(f)


async def write_auto_backup(session: AsyncSession, settings: Settings, keep: int) -> str:
    """Создаёт файл бэкапа на диске и удаляет лишние (оставляет keep новейших)."""
    data = await export_sealed(session, settings)
    d = backups_dir(settings)
    os.makedirs(d, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    name = f"kervax-backup-{stamp}.json"
    # Через временный файл и rename: процесс, упавший посреди записи, оставлял обрезанный файл
    # под нормальным именем, он считался в keep и вытеснял целый. Временный под маску не
    # попадает, в списке его не видно
    final = os.path.join(d, name)
    tmp = f"{final}.{os.getpid()}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, final)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    # прунинг старых
    files = [n for n in os.listdir(d) if _NAME_RE.match(n)]
    files.sort(reverse=True)
    for old in files[max(1, keep):]:
        try:
            os.remove(os.path.join(d, old))
        except OSError:
            pass
    return name
