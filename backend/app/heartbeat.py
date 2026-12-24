"""Хостовый «пульс» панели для внешнего сторожа (ops/panel-watchdog.sh).

Планировщик раз в ~минуту пишет файл heartbeat в DATA_DIR: метка времени, флаг
здоровья канала алертов и креды каналов. Хостовый watchdog (вне docker) читает
его и НЕЗАВИСИМО алертит, если пульс протух (панель/БД/шедулер мертвы) или канал
сломан — т.е. ловит ровно те случаи, когда сама панель сообщить о себе не может.
"""
import asyncio
import contextlib
import contextvars
import logging
import os
import re
import tempfile
import time
from urllib.parse import urlsplit

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app import alerts, net_guard, panel_errors, settings_store
from app.config import Settings

log = logging.getLogger("kervax.heartbeat")

# Код идет из цикла планировщика (и его фоновых задач: они наследуют контекст). В одиночном
# режиме планировщик крутится в веб-процессе, а ошибки HTTP-запросов журнал получает от
# middleware - их второй раз не пишем.
IN_SCHEDULER: contextvars.ContextVar[bool] = contextvars.ContextVar("kervax_in_scheduler", default=False)


class SchedulerErrors(logging.Handler):
    """Ошибки планировщика (log.exception и log.error логгеров kervax.*) - в журнал ошибок панели.
    Стадия, упавшая на NameError, раньше оставляла строку только в docker-логе scheduler, а он
    пропадает с каждой выкладкой. Одинаковые складываются по тексту и типу исключения."""

    def __init__(self, session_factory) -> None:
        super().__init__(level=logging.ERROR)
        self.session_factory = session_factory

    def emit(self, record: logging.LogRecord) -> None:
        if not IN_SCHEDULER.get() or record.name == panel_errors.log.name:
            return
        try:
            msg = record.getMessage()
            exc = record.exc_info[1] if record.exc_info else None
            detail = panel_errors.short_tb(exc) if exc is not None else ""
            what = f"{type(exc).__name__}: {exc}" if exc is not None else ""
            panel_errors.record_soon(
                self.session_factory, kind="server", action="планировщик",
                message=msg + (f" - {what}" if what else ""), detail=detail,
                fp_key=f"{record.name}|{msg}|{type(exc).__name__ if exc is not None else ''}")
        except Exception:  # noqa: BLE001 - журнал не должен ронять планировщик
            self.handleError(record)

# как часто писать пульс (независимо от длительности тика планировщика)
_HEARTBEAT_EVERY_S = 60.0
# сколько САМОпроверок канала подряд должны провалиться, прежде чем объявить его
# сломанным (alerts_ok=0). Единичный сбой — транзиент (блип сети/DNS сразу после
# рестарта при деплое, микро-недоступность api.telegram.org): гасим его, иначе
# хостовый watchdog ложно кричит «канал алертов сломан». Реальный отказ (протух
# токен, TG заблокирован) держится и валит все проверки → после N подряд алертим.
_CHANNEL_FAIL_STRIKES = 3
# Пульс пишет своя задача, и повисший цикл планировщика (await без таймаута, ждет блокировку в
# базе) он не замечал: процесс жив, пульс свежий, а мониторы не проверяются. Поэтому в пульсе
# еще время начала последнего тика (tick) и порог, после которого тик считается повисшим
# (tick_max, щедрый: длинный тик не должен шуметь), и стадия, которая падает тиков подряд
# (stage_fail). Сторож (ops/panel-watchdog.sh) тревожит по ним сам.
_TICK_MAX_MIN = 600
_TICK_MAX_TICKS = 10
_tick_at = 0.0
_stage_fails: dict[str, tuple[int, str]] = {}  # стадия -> (сколько тиков подряд, что упало)
_partial: dict[str, str] = {}
_skipped: dict[str, list[str]] = {}  # стадия -> кого пропустила за этот тик
_idle: set[str] = set()


def tick_started(now: float | None = None) -> None:
    """Начался тик планировщика."""
    global _tick_at
    _tick_at = time.time() if now is None else now


def stage_partial(name: str, what: str) -> None:
    """Стадия отработала, но не целиком (серверные алерты пропустили сервер с ошибкой)."""
    _partial[name] = what


def stage_skipped(name: str, server: str) -> None:
    """Стадия пропустила сервер с ошибкой (report_data.apart): в пульсе - первые пять имен и "и еще N"."""
    was = _skipped.setdefault(name, [])
    if server not in was:
        was.append(server)
        _partial[name] = ", ".join(was[:5]) + (f" и еще {len(was) - 5}" if len(was) > 5 else "")


def stage_idle(name: str) -> None:
    """Стадии в этот тик работать рано (раз в минуту, раз в час): ее прошлый итог в пульсе остается."""
    _idle.add(name)


def stage_done(name: str, ok: bool, what: str = "") -> None:
    """Итог стадии за тик: упала или отработала не целиком - счетчик подряд растет."""
    part = _partial.pop(name, "")
    _skipped.pop(name, None)
    if name in _idle:
        _idle.discard(name)
        if ok and not part:
            return
    if ok and not part:
        _stage_fails.pop(name, None)
        return
    n = _stage_fails.get(name, (0, ""))[0] + 1
    _stage_fails[name] = (n, what or part)


def stage_fail_line() -> str:
    """Худшая стадия для пульса: "5 серверные алерты (node-a)"; пусто - все стадии в порядке."""
    if not _stage_fails:
        return ""
    name, (n, what) = max(_stage_fails.items(), key=lambda x: x[1][0])
    return f"{n} {name}" + (f" ({what})" if what else "")


def reset() -> None:
    """Для тестов."""
    global _tick_at
    _tick_at = 0.0
    _stage_fails.clear()
    _partial.clear()
    _skipped.clear()
    _idle.clear()


async def probe_alert_channel(cfg: dict) -> bool:
    """Активная само-проверка канала: Telegram getMe (валидность токена + связь).
    Ловит протухший токен и блокировку api.telegram.org. Вебхук активно не тестируем
    (не спамим) → если настроен только он, считаем канал рабочим. Один ретрай —
    чтобы разовый сетевой блип не выглядел как отказ."""
    if not alerts.alerts_enabled(cfg):
        return True  # каналов нет — проверять нечего
    token, chat = cfg.get("telegram_token"), cfg.get("telegram_chat")
    if not (token and chat):
        return True  # только вебхук — активно не проверяем
    base = alerts.tg_base(cfg.get("telegram_api"))
    for attempt in range(2):  # 1 ретрайт, чтобы сгладить одиночный сетевой блип
        try:
            # путь алертов: адрес API проверяется и закрепляется на каждом запросе
            r = await alerts.tg_request(f"{base}/bot{token}/getMe", method="GET", timeout=10)
            if r.status_code == 200 and r.json().get("ok") is True:
                return True
            # 200-но-не-ok / 401 = невалидный токен → ретрай не поможет
            if r.status_code in (401, 404):
                return False
        except Exception:  # noqa: BLE001 — таймаут/сеть: попробуем ещё раз
            pass
        if attempt == 0:
            await asyncio.sleep(2)
    return False


# Креды каналов пульс пишет как есть, а читает его root-скрипт сторожа: перевод строки дописал бы
# в файл свои строки, а адрес не http(s) ("-K файл") curl принял бы за ключ. API такое не пропускает,
# но старые значения в базе и восстановление из бэкапа идут мимо него - небезопасное пишем пустым.
# Та же регулярка в отказе PUT /api/alerts
CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")


def _hb_value(value: object, url: bool = False) -> str:
    value = str(value or "")
    if CONTROL_CHARS.search(value) or (url and value and not value.startswith(("http://", "https://"))):
        return ""
    return value


async def _hb_url(value: object) -> str:
    """Адрес канала для сторожа. Вебхук и API Telegram из env панели в API не проверялись, а сторож
    шлет туда curl'ом от root: адрес, который ведет на метаданные облака или link-local (как в
    net_guard для отправки из панели), пишем пустым. Закрепить адрес за сторожа нельзя - он резолвит
    имя сам, когда панель уже не отвечает."""
    value = _hb_value(value, url=True)
    try:
        host = urlsplit(value).hostname or ""
    except ValueError:
        return ""
    if host and await net_guard.host_class(host, 2.0) == net_guard.FORBIDDEN:
        return ""
    return value


async def write_heartbeat(
    session_factory: async_sessionmaker[AsyncSession], settings: Settings,
    cfg: dict, alerts_ok: bool,
) -> None:
    """Пишет свежий пульс в DATA_DIR/heartbeat (атомарно, права 600 — там креды).
    alerts_ok уже с дебаунсом (см. heartbeat_loop)."""
    try:
        lines = [
            f"ts={int(time.time())}",
            f"alerts_ok={1 if alerts_ok else 0}",
            f"tg_token={_hb_value(cfg.get('telegram_token'))}",
            f"tg_chat={_hb_value(cfg.get('telegram_chat'))}",
            f"tg_api={await _hb_url(cfg.get('telegram_api'))}",
            f"webhook={await _hb_url(cfg.get('webhook'))}",
            f"version={settings.version}",
            f"panel={settings.panel_url}",  # чтобы watchdog назвал КОНКРЕТНУЮ панель
            # начало последнего тика (0 - планировщик выключен или еще не начал) и когда он повис
            f"tick={int(_tick_at)}",
            f"tick_max={max(_TICK_MAX_MIN, _TICK_MAX_TICKS * int(settings.scheduler_tick or 0))}",
            # одной строкой: перевод строки в имени сломал бы разбор файла сторожем
            f"stage_fail={' '.join(stage_fail_line().split())}",
        ]
        os.makedirs(settings.data_dir, exist_ok=True)
        path = os.path.join(settings.data_dir, "heartbeat")
        # свой временный файл (mkstemp, сразу 600 - креды каналов не мир-читаемы ни на миг):
        # общее heartbeat.tmp у двух писателей давало бы ту же гонку, что у agent_allow_ips
        fd, tmp = tempfile.mkstemp(dir=settings.data_dir, prefix="heartbeat.")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write("\n".join(lines) + "\n")
            os.chmod(tmp, 0o600)
            os.replace(tmp, path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise
    except Exception:  # noqa: BLE001 — пульс не должен ронять цикл планировщика
        log.warning("не удалось записать heartbeat", exc_info=True)


async def heartbeat_loop(
    session_factory: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    """Пишет пульс на ФИКСИРОВАННОЙ каденции (60с), НЕЗАВИСИМО от длительности тика
    планировщика. Раньше пульс писался в конце тика — при большом числе мониторов
    тик может идти дольше, и пульс ложно «протухал» (watchdog кричал «зависла»,
    хотя панель просто занята). Независимая задача пишет пульс сразу на старте и
    далее раз в минуту; реальные отказы (процесс/цикл событий мёртв, БД недоступна)
    по-прежнему останавливают/валят запись → watchdog корректно сработает."""
    fail_streak = 0
    while True:
        try:
            async with session_factory() as session:
                cfg = await settings_store.get_alert_config(session, settings)
            fail_streak = 0 if await probe_alert_channel(cfg) else fail_streak + 1
            # канал считаем сломанным лишь после N ПОДРЯД неудач — гасим транзиенты
            # (деплой/сетевой блип), реальный отказ держится и после N подряд алертим
            alerts_ok = fail_streak < _CHANNEL_FAIL_STRIKES
            await write_heartbeat(session_factory, settings, cfg, alerts_ok)
        except Exception:  # noqa: BLE001 — пульс не должен ронять цикл планировщика
            log.warning("сбой цикла heartbeat", exc_info=True)
        await asyncio.sleep(_HEARTBEAT_EVERY_S)
