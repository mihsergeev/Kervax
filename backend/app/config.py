import logging
import os
from functools import lru_cache
from typing import Any

from pydantic import model_validator
from pydantic_settings import BaseSettings, PydanticBaseSettingsSource, SettingsConfigDict
from sqlalchemy.engine import make_url

log = logging.getLogger("kervax.config")


class _SecretFiles(PydanticBaseSettingsSource):
    """KERVAX_<ИМЯ>_FILE: значение настройки из файла (compose secrets, секреты kubernetes).

    Секрет в переменной окружения контейнера виден каждому, кто может сделать docker inspect,
    в том числе агенту на хосте панели через socket-proxy. Файл в /run/secrets в inspect не
    попадает. Файл важнее переменной: compose.yml передает секреты только так, и переменная с тем
    же именем из чужого оверлея не должна молча подменить их. Файла нет - настройки как бы нет:
    compose не создает файл секрета с пустым значением (KERVAX_BACKUP_KEY по умолчанию пуст)."""

    def get_field_value(self, field, field_name):  # обязателен в базовом классе, значения дает __call__
        return None, field_name, False

    def __call__(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for name in self.settings_cls.model_fields:
            env = f"KERVAX_{name.upper()}"
            path = os.environ.get(env + "_FILE")
            if not path:
                continue
            try:
                with open(path, encoding="utf-8") as f:
                    value = f.read()
            except FileNotFoundError:
                continue
            except OSError as e:
                raise RuntimeError(f"{env}_FILE: не прочитать {path}: {e.strerror}") from None
            if os.environ.get(env) is not None:
                log.warning("заданы и %s, и %s_FILE: берется файл", env, env)
            # перевод строки в конце дописывают echo и редакторы, частью секрета он не бывает
            out[name] = value.rstrip("\r\n")
        return out


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="KERVAX_", env_file=".env")

    @classmethod
    def settings_customise_sources(cls, settings_cls, init_settings, env_settings, dotenv_settings,
                                   file_secret_settings):
        return init_settings, _SecretFiles(settings_cls), env_settings, dotenv_settings, file_secret_settings

    app_name: str = "Kervax"
    version: str = "1.8.215"
    debug: bool = False
    # Внешний URL панели — если задан, в алерты добавляется ссылка на монитор
    # (напр. https://kervax.example.com). Пусто = ссылку не добавляем.
    panel_url: str = ""

    db_url: str = "sqlite+aiosqlite:///./data/kervax.db"
    # Пароль к db_url отдельно (KERVAX_DB_PASSWORD_FILE в compose.yml): URL лежит в окружении
    # контейнера, и пароль в нем виден в docker inspect. Подставляется, только если в URL пароля нет
    db_password: str = ""
    data_dir: str = "./data"
    # Проверка IP источника agent API: включать после настройки доверенных прокси.
    agent_source_guard: bool = False
    # Свои прокси перед nginx фронтенда, чьим X-Forwarded-For верить (app/client_ip.py):
    # gateway - прокси на хосте панели, private - caddy в общей docker-сети, адреса/сети, пусто - никому
    trusted_proxies: str = "gateway"
    # где опубликован фронтенд (KERVAX_BIND из compose): gateway действует только на loopback
    bind: str = ""
    # шлюз сети caddy (compose.caddy.yml, пишет quickstart): с него приходят IPv6-клиенты через
    # docker-proxy, это не клиент (app/client_ip.py)
    proxy_gateway: str = ""
    # GRE до панели (app/gre.py): из какого пула выделять /30 туннелей и с какого публичного адреса
    # хост панели принимает GRE. Пусто - адрес берется из ответа ops/gre-sync.sh
    gre_pool: str = "10.254.0.0/16"
    gre_host_ip: str = ""
    # Токен ansible включает GRE (POST /api/ansible/servers с gre), только пока GRE включен меньше
    # чем у стольких серверов: каждый туннель - интерфейс и правила на хосте панели. Дальше - окном
    # сервера
    ansible_gre_max: int = 100

    # --- Мониторы сайтов/сервисов (основной сценарий) ---
    # Тик планировщика: как часто фоновый цикл проверяет, каким мониторам пора
    # исполниться. Должен быть <= минимального interval среди мониторов.
    scheduler_tick: int = 30
    # Запускать ли фоновый планировщик (сбор/алерты/прунинг) внутри ЭТОГО процесса.
    # Одиночный контейнер: True (веб + планировщик вместе). Масштаб: веб-воркеры
    # ставят 0, а планировщик крутит отдельный одиночный процесс (app.scheduler_run).
    run_scheduler: bool = True
    default_check_interval: int = 60   # период проверки нового монитора, сек
    default_timeout_ms: int = 10000    # таймаут запроса, мс
    default_degraded_ms: int = 2000    # порог «медленно» → degraded, мс
    # Повторы при неуспехе: сколько раз перепроверить упавший монитор, прежде
    # чем считать его «плохим» (гасит одиночные блипы). И пауза между попытками.
    default_check_retries: int = 3
    check_retry_delay_ms: int = 1500
    # Разброс исходящих запросов, чтобы не бить по всем сайтам разом (меньше пик
    # трафика/нагрузки на панель). max_concurrency — потолок одновременных проверок
    # за тик (0 = без лимита); jitter — случайная задержка старта 0..N мс у каждой.
    # 50: заметно меньше пик, чем сотни разом, но тик успевает за интервалом даже
    # при массе медленных/падающих проверок (иначе тик растягивается на минуты).
    check_max_concurrency: int = 50
    check_jitter_ms: int = 400
    # Проверка через прокси-локацию медленнее на величину оверхеда прокси —
    # добавляем к порогу «медленно», чтобы прокси не помечались degraded зря.
    location_degraded_extra_ms: int = 2000
    # Смягчение проверки через прокси (даль + оверхед прокси): запас к таймауту и
    # внутренние повторы перед «недоступен» — далёкий, но живой сайт не мигает down.
    location_timeout_extra_ms: int = 10000
    location_retries: int = 2
    # Дефолтные пороги напоминаний (дней до истечения): эскалация SSL и домена.
    default_ssl_warn_days: list[int] = [7, 1]
    default_domain_warn_days: list[int] = [7, 1]
    # Как часто обновлять «медленные» сроки (TLS/домен) — они меняются редко,
    # а RDAP-запросы лучше не частить. Часов.
    expiry_refresh_hours: int = 6
    # Сколько неудач подряд до алерта (гасит одиночные флапы)
    alert_after_failures: int = 3
    # Отдельный (больший) порог для деградации — «медленно» шумнее, чем полное падение
    degraded_after_failures: int = 5
    # Хранение тайм-серий результатов проверок, дней
    # 60 дней поминутной истории по каждому монитору почти никогда не нужны:
    # инциденты лежат отдельной таблицей и чисткой снимков не затрагиваются
    sample_retention_days: int = 30
    # Как часто прунить старые тайм-серии (сек). Граница ретеншена ползёт медленно,
    # незачем гонять DELETE каждый тик — раз в час достаточно.
    prune_interval_seconds: int = 3600
    # Как часто перепроверять сайты через прокси-локации (сек). Отдельная,
    # более редкая каденция — прокси медленнее и статус «из региона» меняется реже.
    location_probe_interval: int = 300

    # --- Серверы (агент-push) ---
    server_report_interval: int = 15   # как часто агент шлёт метрики, сек
    server_metric_retention_days: int = 30
    # Как часто класть метрики сервера в историю. Агент шлёт отчёты гораздо чаще
    # (это нужно для «онлайн» и порогов), но графику хватает точки в минуту —
    # а таблица метрик была самой большой в базе.
    server_metric_interval_seconds: int = 60
    # каталог с собранным агентом (бинари + install.sh), которые раздаёт панель
    agent_dist_dir: str = "/srv/agent"

    # Алерт «мало места на диске ноды»: порог в % (0 = выключить)
    disk_alert_percent: int = 90

    # --- Алерты (каналы могут переопределяться из UI) ---
    alert_telegram_token: str = ""
    alert_telegram_chat: str = ""
    # Базовый URL Telegram Bot API. Можно указать свой прокси/зеркало, если
    # api.telegram.org заблокирован в регионе (напр. https://api-tg.mydomain.com).
    alert_telegram_api: str = "https://api.telegram.org"
    alert_webhook: str = ""
    # антифлуд: при ≥ N новых алертов за один цикл шлём один дайджест вместо потока
    # (0 = выключить группировку)
    alert_flood_threshold: int = 6
    # Часовой пояс панели: "до утра" у кнопки под алертом - до 9:00 по нему
    alert_tz: str = "Europe/Moscow"

    # --- Авто-бэкап БД ---
    backup_interval_hours: int = 24
    backup_keep: int = 14
    # Ключ шифрования файлов бэкапа панели. Пусто = выводится из jwt_secret. Задайте явно,
    # если jwt_secret может смениться: старые файлы откроются, только пока виден их ключ
    backup_key: str = ""

    # --- Аутентификация ---
    jwt_secret: str = "dev-insecure-change-me"
    jwt_ttl_minutes: int = 12 * 60

    # Начальная учётка админа (сидируется при первом старте; далее пароль
    # меняется в UI и из .env НЕ пересинхронизируется)
    admin_user: str = "admin"
    admin_password: str = "admin"

    # Аварийный сброс (break-glass): при KERVAX_ADMIN_PASSWORD_RESET=1 старт
    # сбрасывает пароль админа на admin_password и отключает 2FA. Убрать флаг
    # из .env после входа. Нужно, если потерян пароль И 2FA.
    admin_password_reset: bool = False

    @model_validator(mode="after")
    def _db_password_into_url(self) -> "Settings":
        if self.db_password:
            url = make_url(self.db_url)
            # пароль в самом URL важнее: compose всегда передает KERVAX_DB_PASSWORD_FILE, а свой
            # оверлей с URL внешнего PostgreSQL несет в URL свой пароль
            if url.get_backend_name() != "sqlite" and not url.password:
                self.db_url = url.set(password=self.db_password).render_as_string(hide_password=False)
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
