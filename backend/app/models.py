"""SQLAlchemy-модели Kervax.

  - User      — учётка админа (пароль + 2FA + версия токена)
  - AuditLog  — журнал действий и событий входа
  - AppSetting — редактируемые из UI настройки (kv поверх env)
  - Check      — монитор сайта/сервиса (http / tcp_port / cert)
  - CheckSample — тайм-серия результатов проверок

Дальше (Этап 3): CheckIncident (инциденты/uptime); Этап 5: Server/NodeMetric (SSH).

Модуль импортируется alembic/env.py, чтобы наполнить Base.metadata.
"""

from datetime import date, datetime

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    false,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(64), unique=True)
    password_hash: Mapped[str] = mapped_column(String(128))
    # Роль: admin — всё, включая учётки и настройки панели; editor — правки в
    # разрешённых разделах, но НЕ учётки/настройки; viewer — только просмотр.
    role: Mapped[str] = mapped_column(String(16), default="admin")
    # Разделы, доступные учётке (["sites","servers",…]). Пусто/NULL = все.
    # Ими же рисуется верхнее меню: чего нет в списке — того не видно и не открыть.
    sections: Mapped[list | None] = mapped_column(JSON, nullable=True)
    # Видимые группы. У серверов и у сайтов свои наборы имён и смешивать их нельзя:
    # группа «Shop» у мониторов и «Infra» у нод — разные сущности, и общий список
    # означал бы «выдай доступ к чему-то одноимённому». Пусто/NULL = все группы.
    # Ограничение сквозное: и списки, и открытие конкретного объекта по id.
    server_groups: Mapped[list | None] = mapped_column(JSON, nullable=True)
    site_groups: Mapped[list | None] = mapped_column(JSON, nullable=True)
    # Учетке только для просмотра можно разрешить чтение логов контейнеров, подов и журнала
    # systemd (в логах бывают пароли и токены, поэтому по умолчанию нет). Только чтение: любое
    # другое изменение ей закрыто как и раньше (app/deps.py). Другим ролям логи открыты всегда
    can_read_logs: Mapped[bool] = mapped_column(Boolean, default=False)
    totp_secret: Mapped[str] = mapped_column(String(64), default="")
    totp_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    # последний использованный TOTP-счётчик (защита от повторного использования кода)
    totp_last_counter: Mapped[int] = mapped_column(BigInteger, default=0)
    # версия токена: смена пароля инкрементит её и инвалидирует старые JWT
    token_version: Mapped[int] = mapped_column(Integer, default=0)
    # Персональные алерты в Telegram. Чат — личный; токен пустой = шлём общим ботом
    # панели (сотруднику не нужен BotFather, достаточно нажать Start и привязаться).
    tg_chat_id: Mapped[str] = mapped_column(String(64), default="")
    tg_token: Mapped[str] = mapped_column(String(256), default="")
    tg_alerts: Mapped[bool] = mapped_column(Boolean, default=True)
    tg_link_code: Mapped[str] = mapped_column(String(32), default="")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class LoginFailure(Base):
    """Неудачные попытки входа — счётчик защиты от подбора пароля.

    Живёт в базе, а не в памяти процесса: в scale-режиме uvicorn поднимает
    несколько воркеров, и у каждого был бы свой счётчик. Порог тогда умножается
    на число процессов (10 попыток превращались в 30 при трёх воркерах), причём
    молча — снаружи это выглядит как работающая защита.
    """

    __tablename__ = "login_failures"

    id: Mapped[int] = mapped_column(primary_key=True)
    key: Mapped[str] = mapped_column(String(64), index=True)  # обычно IP клиента
    ts: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )
    username: Mapped[str] = mapped_column(String(64), default="")  # какой логин пробовали


class LoginBan(Base):
    """Адрес, заблокированный после неудачных входов (см. app/ratelimit.py): до until вход с
    него не проверяет пароль, а сразу отвечает 429. repeat - повторная блокировка за сутки (она
    длиннее и без алерта), blocked - сколько попыток пришло во время блокировки."""

    __tablename__ = "login_bans"

    id: Mapped[int] = mapped_column(primary_key=True)
    key: Mapped[str] = mapped_column(String(64), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    until: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    failures: Mapped[int] = mapped_column(Integer, default=0)
    logins: Mapped[str] = mapped_column(String(255), default="")
    repeat: Mapped[bool] = mapped_column(Boolean, default=False)
    blocked: Mapped[int] = mapped_column(Integer, default=0)
    alerted: Mapped[bool] = mapped_column(Boolean, default=False)


class RequestStat(Base):
    """Запросы к API панели с одного адреса за минуту - только минуты с отказами (401, 403, 404,
    405, 422, 429) или с всплеском. Пишет счетчик в каждом процессе панели (app/request_watch.py),
    поэтому за одну минуту и адрес строк может быть несколько. codes - {код: сколько}, paths -
    самые частые адреса ("401 /api/agent/commands": сколько; у всплеска без отказов - без кода)."""

    __tablename__ = "request_stats"

    id: Mapped[int] = mapped_column(primary_key=True)
    minute: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    key: Mapped[str] = mapped_column(String(64), index=True)
    total: Mapped[int] = mapped_column(Integer, default=0)
    bad: Mapped[int] = mapped_column(Integer, default=0)
    codes: Mapped[dict] = mapped_column(JSON, default=dict)
    paths: Mapped[dict] = mapped_column(JSON, default=dict)


class AuditLog(Base):
    """Журнал действий: кто/когда/что сделал (вход, смена пароля, мониторы…)."""

    __tablename__ = "audit_log"

    id: Mapped[int] = mapped_column(primary_key=True)
    ts: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )
    username: Mapped[str] = mapped_column(String(64), default="")
    action: Mapped[str] = mapped_column(String(48))
    target: Mapped[str] = mapped_column(String(255), default="")
    detail: Mapped[str] = mapped_column(Text, default="")
    # от чьего имени: админ вошел под учеткой as_user (app/impersonate.py) - username тогда сам
    # админ, а здесь учетка, глазами которой он смотрел. Пусто = действовал от себя
    as_user: Mapped[str] = mapped_column(String(64), default="")
    # действие сделано по API-токену учетки username (app/api_token.py): имя токена. Пусто - вход
    # в панель по паролю
    via_api: Mapped[str] = mapped_column(String(64), default="")


class ApiToken(Base):
    """Долгоживущий API-токен учетки для автоматизации (app/api_token.py). Права - те же, что у
    учетки (роль, разделы, группы), scope read сужает их до чтения. Сырое значение показывается
    один раз при создании, здесь только хеш. Отзыв ставит revoked_at, строка остается для журнала."""

    __tablename__ = "api_tokens"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(64))
    # начало токена (kvx_ и несколько знаков), чтобы узнать его в списке
    prefix: Mapped[str] = mapped_column(String(16))
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    scope: Mapped[str] = mapped_column(String(8))  # read | write
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    created_by: Mapped[str] = mapped_column(String(64), default="")
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_used_ip: Mapped[str] = mapped_column(String(64), default="")
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class Impersonation(Base):
    """Вход админа под чужой учеткой (как в GitLab): посмотреть панель глазами пользователя без
    его пароля. Токен такого входа ссылается на строку здесь, поэтому его можно отозвать до срока
    ("Вернуться к себе"), а срок проверяет и подпись токена, и сама строка."""

    __tablename__ = "impersonations"

    id: Mapped[int] = mapped_column(primary_key=True)
    admin: Mapped[str] = mapped_column(String(64))
    target: Mapped[str] = mapped_column(String(64))
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    ip: Mapped[str] = mapped_column(String(64), default="")


class PanelError(Base):
    """Журнал ошибок самой панели (app/panel_errors.py): необработанные исключения бэкенда,
    неуспешные изменяющие запросы, провалившиеся команды агенту, которые запустил человек,
    ошибки интерфейса и сообщения "сообщить о проблеме". Одинаковая ошибка - одна строка со
    счетчиком (fp - отпечаток без чисел и id), разобранная и повторившаяся снова - заново
    неразобранная. Тела запросов и вывод команд хранятся обрезанными, секреты замаскированы."""

    __tablename__ = "panel_errors"

    id: Mapped[int] = mapped_column(primary_key=True)
    fp: Mapped[str] = mapped_column(String(40), index=True)
    # server - исключение бэкенда, api - отказ на изменяющий запрос, command - команда агенту,
    # front - ошибка интерфейса, report - сообщение человека
    kind: Mapped[str] = mapped_column(String(16), index=True)
    first_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    last_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), index=True)
    count: Mapped[int] = mapped_column(Integer, default=1)
    username: Mapped[str] = mapped_column(String(64), default="", index=True)
    page: Mapped[str] = mapped_column(String(300), default="")
    section: Mapped[str] = mapped_column(String(32), default="")
    server_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    server_name: Mapped[str] = mapped_column(String(200), default="")
    action: Mapped[str] = mapped_column(String(200), default="")
    status: Mapped[int | None] = mapped_column(Integer, nullable=True)
    message: Mapped[str] = mapped_column(Text, default="")
    detail: Mapped[str] = mapped_column(Text, default="")
    version: Mapped[str] = mapped_column(String(32), default="")
    extra: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    resolved: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    resolved_by: Mapped[str] = mapped_column(String(64), default="")
    # разобрали, а оно повторилось
    reopened: Mapped[bool] = mapped_column(Boolean, default=False)


class AppSetting(Base):
    """Настройки панели (key-value), редактируемые из UI. Значение — строка/JSON."""

    __tablename__ = "app_settings"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text, default="")


class Check(Base):
    """Монитор сайта/сервиса. Тип определяет исполнителя (см. checks.py)."""

    __tablename__ = "checks"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(128))
    type: Mapped[str] = mapped_column(String(16))  # http | tcp_port | cert
    target: Mapped[str] = mapped_column(String(512))  # URL (http) или host (tcp/cert)
    # None preserves existing internal monitors. New and retargeted checks record the approval,
    # the scheduler records it for older ones once their address resolves (collector).
    allow_internal_target: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    port: Mapped[int] = mapped_column(Integer, default=0)  # tcp/cert; 0 = дефолт (443)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    group_name: Mapped[str] = mapped_column(String(64), default="")
    # ручной порядок в списке (перетаскивание); меньше = выше. Тайбрейк — id
    sort_order: Mapped[int] = mapped_column(Integer, default=0)

    # расписание/пороги
    interval_seconds: Mapped[int] = mapped_column(Integer, default=60)
    timeout_ms: Mapped[int] = mapped_column(Integer, default=10000)
    degraded_ms: Mapped[int] = mapped_column(Integer, default=2000)  # медленнее → degraded
    # повторные попытки при неуспехе: статус «плохой», только если провалились ВСЕ
    # (гасит одиночные сетевые блипы до открытия инцидента/алерта)
    retries: Mapped[int] = mapped_column(Integer, default=3)
    # алерт слать только после N «плохих» проверок подряд (гасит редкие флапы)
    alert_after_failures: Mapped[int] = mapped_column(Integer, default=3)
    # отдельный, обычно больший порог для деградации (медленно) — она шумнее
    degraded_after_failures: Mapped[int] = mapped_column(Integer, default=5)

    # http
    method: Mapped[str] = mapped_column(String(8), default="GET")
    expected_status: Mapped[str] = mapped_column(String(32), default="200-399")
    keyword_up: Mapped[str] = mapped_column(String(256), default="")   # тело ДОЛЖНО содержать
    keyword_down: Mapped[str] = mapped_column(String(256), default="")  # тело НЕ должно содержать
    # быстрый снуз: не слать алерты по этому монитору до этого момента (None = не
    # заглушён). Авто-истекает по времени, чистить не нужно.
    snooze_until: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # HTTP-аутентификация (для сайтов за Basic-auth: 401 без логина/пароля).
    # auth_method: "" = нет, "basic" = HTTP Basic. Пароль хранится как есть —
    # панель под доступом; отдаётся в API для редактирования (как telegram_token).
    auth_method: Mapped[str] = mapped_column(String(16), default="")
    auth_user: Mapped[str] = mapped_column(String(128), default="")
    auth_pass: Mapped[str] = mapped_column(String(256), default="")
    # проверять КАЖДЫЙ IP домена (A-записи), а не только тот, что выбрал резолвер —
    # ловит мёртвый бэкенд за балансировщиком. По умолчанию выкл. (только http).
    check_all_ips: Mapped[bool] = mapped_column(Boolean, default=False)
    # Additional paths of the same site, checked together with the main address and the same
    # way (checks.extra_paths_of): the main page is the site, /health is its API. A second
    # monitor on the same domain doubled the certificate and domain checks with their alerts.
    extra_paths: Mapped[list] = mapped_column(JSON, default=list)
    # When the paths were last changed: a new path has no agent result yet, and for a local
    # monitor that is waiting, not a failure (see collector._paths_warming_up)
    paths_changed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # кастомные HTTP-заголовки (JSON-текст, напр. {"x-application-token":"…"}) —
    # для сайтов, требующих токен/заголовок (иначе 401). Пусто = без доп. заголовков.
    http_headers: Mapped[str] = mapped_column(String(4096), default="")
    # не проверять TLS-сертификат основной проверкой (самоподписанный / hostname
    # mismatch / истёкший, но сайт нужно мониторить). По умолчанию выкл.
    ignore_tls: Mapped[bool] = mapped_column(Boolean, default=False)
    # Сайт закрыт снаружи (белый список IP), и панель до него не дотянется: проверять
    # будет агент НА САМОМ СЕРВЕРЕ. Панель к такому монитору не ходит вовсе, иначе он
    # вечно «недоступен».
    #
    # Воля пользователя — это ГАЛОЧКА probe_local. Какой именно сервер проверяет, он
    # не выбирает: панель и так знает, чьи веб-серверы обслуживают этот домен (агенты
    # присылают их в web_services), а держать этот выбор в голове человека — лишняя
    # работа и лишний повод ошибиться. probe_server_id — вычисленная привязка, её
    # планировщик пересчитывает: сайт переезжает с ноды на ноду, галочка остаётся.
    probe_local: Mapped[bool] = mapped_column(Boolean, default=False)
    probe_server_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Когда привязка была вычислена в последний раз. Нужна ровно для одного: не
    # объявлять сайт упавшим в те две минуты, пока агент физически не мог прислать
    # первый результат — задание он забирает своим следующим отчётом.
    probe_bound_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    # доп. проверки для http-мониторов (по умолчанию включены) —
    # срок/валидность TLS-сертификата и срок регистрации домена (RDAP)
    check_ssl: Mapped[bool] = mapped_column(Boolean, default=True)
    check_domain: Mapped[bool] = mapped_column(Boolean, default=True)
    # пороги напоминаний (дней до истечения) — эскалация: SSL [14,7,1], домен [30,7,1]: на
    # продление домена бывает нужна оплата и согласование, неделя - поздно
    ssl_warn_days: Mapped[list[int]] = mapped_column(JSON, default=lambda: [7, 1])
    domain_warn_days: Mapped[list[int]] = mapped_column(JSON, default=lambda: [7, 1])
    # проверять этот сайт ещё и через прокси-локации (см. Location) — по умолчанию вкл.
    check_locations: Mapped[bool] = mapped_column(Boolean, default=True)
    # какие именно локации использовать: None = все включённые (дефолт),
    # [] = ни одной, [id,…] = выбранное подмножество
    location_ids: Mapped[list[int] | None] = mapped_column(JSON, nullable=True, default=None)
    # типы алертов, заглушённые ДЛЯ ЭТОГО монитора (переопределяют глобальные правила)
    alert_mutes: Mapped[list | None] = mapped_column(JSON, nullable=True)
    # дедуп алертов частичной доступности: набор id «недоступных» локаций на момент
    # последнего алерта (None = не в состоянии частичной недоступности)
    loc_alerted: Mapped[list[int] | None] = mapped_column(JSON, nullable=True, default=None)
    # С какого момента держится нынешняя частичная недоступность. Нужно, чтобы
    # отличить её от ФАЗЫ ВОССТАНОВЛЕНИЯ: после полного падения точки поднимаются
    # не одновременно, и «из СПб видно, из Алматы нет» — это сайт встаёт, а не
    # проблема с доступностью из региона. Сбрасывается при полном падении.
    loc_partial_since: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, default=None
    )
    # О каком наборе недоступных точек УВЕДОМИЛИ. Отдельно от loc_alerted: тот
    # ведёт интерфейс и обновляется сразу, а этот — только после реально
    # отправленного алерта, и по нему решается, нужен ли отбой.
    loc_notified: Mapped[list[int] | None] = mapped_column(JSON, nullable=True, default=None)
    # Сайт отвечает через раз (flaky.py): с какого момента. Так же, как loc_alerted и
    # loc_notified: flaky_since ведет интерфейс и меняется сразу, а flaky_notified - только
    # после реально отправленного алерта, и по нему решается, нужен ли отбой.
    flaky_since: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, default=None
    )
    flaky_notified: Mapped[bool] = mapped_column(Boolean, default=False)
    # мигающий сайт (app/site_flap.py): о нем уже сказали и отбоя не было - {"lvl", "at"},
    # или когда закрыли прошлый эпизод - {"closed"}
    flap_state: Mapped[dict | None] = mapped_column(JSON, nullable=True, default=None)
    # последние вычисленные сроки (обновляются реже основной проверки)
    ssl_days: Mapped[int | None] = mapped_column(Integer, nullable=True)
    domain_days: Mapped[int | None] = mapped_column(Integer, nullable=True)
    ssl_message: Mapped[str] = mapped_column(String(256), default="")
    domain_message: Mapped[str] = mapped_column(String(256), default="")
    expiry_checked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # какой порог напоминания уже отправлен (дней): None = ни одного / сброшено
    # после продления. Позволяет слать по одному алерту на каждый порог (эскалация).
    ssl_alerted_days: Mapped[int | None] = mapped_column(Integer, nullable=True)
    domain_alerted_days: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # отложенные сроки: "напомнить за 7/1 дней" и "не следить" (app/expiry_snooze.py):
    # {"domain"|"ssl": {mode, by, at, days}}; продление снимает отложку, "не следить" остается
    expiry_snooze: Mapped[dict | None] = mapped_column(JSON, nullable=True)

    # последний результат (для карточек/списка без обращения к тайм-серии)
    last_status: Mapped[str] = mapped_column(String(16), default="unknown")  # up|degraded|down|unknown
    last_message: Mapped[str] = mapped_column(String(512), default="")
    # разбивка последней проверки по IP (режим check_all_ips): [{ip,status,latency_ms,message}]
    last_ip_results: Mapped[list | None] = mapped_column(JSON, nullable=True, default=None)
    # the last check split by additional paths: [{path,status,latency_ms,message}]
    last_path_results: Mapped[list | None] = mapped_column(JSON, nullable=True, default=None)
    # фазы последней проверки из панели (http): мс на DNS, подключение, TLS, ожидание ответа,
    # загрузку; "fail" - фаза, на которой запрос оборвался (checks._Phases)
    last_phases: Mapped[dict | None] = mapped_column(JSON, nullable=True, default=None)
    # проверка изнутри сервера сайта при сбое (app/inside_probe.py): кого спросили, что ответил
    last_inside: Mapped[dict | None] = mapped_column(JSON, nullable=True, default=None)
    # push-монитор: скрипт или крон сам стучится в /api/agent/push/<токен>, панель только ждет
    push_token: Mapped[str] = mapped_column(String(48), default="", index=True)
    push_period: Mapped[int] = mapped_column(Integer, default=0)  # сигнал каждые N секунд
    push_grace: Mapped[int] = mapped_column(Integer, default=0)   # допуск сверху, 0 = авто
    push_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    push_fail: Mapped[str] = mapped_column(String(255), default="")  # скрипт сообщил об ошибке
    # заметка о мониторе, как у сервера: в карточке, в списке и строкой в алертах
    note: Mapped[str] = mapped_column(Text, default="")
    note_by: Mapped[str] = mapped_column(String(128), default="")
    note_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # известная проблема монитора: {text, by, at, until, gone_at, reminded_at} (app/known.py)
    known_issue: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # DNS-монитор: какую запись спрашивать, что ждать (по строке; пусто - запомнить первый
    # ответ и следить за изменениями), equal или contains, свой резолвер (пусто - системный)
    dns_type: Mapped[str] = mapped_column(String(8), default="")
    dns_expect: Mapped[str] = mapped_column(Text, default="")
    dns_match: Mapped[str] = mapped_column(String(8), default="equal")
    dns_server: Mapped[str] = mapped_column(String(64), default="")
    dns_baseline: Mapped[list | None] = mapped_column(JSON, nullable=True)  # запомненный ответ
    dns_last: Mapped[list | None] = mapped_column(JSON, nullable=True)      # последний ответ
    # признаки взлома (app/tamper.py): база главной, последний разбор, признаки и отложенное
    tamper_state: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # о чем уже предупредили в Telegram: "hack" и сильные признаки (новый сильный - новый алерт)
    tamper_sent: Mapped[list | None] = mapped_column(JSON, nullable=True)
    # от какого сервера зависит (app/parents.py): auto - панель находит сама, server - задан
    # руками в parent_server_id, off - ни от чего. Пока родитель молчит, алерт придерживается
    parent_mode: Mapped[str] = mapped_column(String(8), default="auto")
    parent_server_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_value: Mapped[float | None] = mapped_column(Float, nullable=True)  # дни сертификата и т.п.
    last_checked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # подряд неудачных проверок (для порога алерта и гистерезиса)
    consecutive_fails: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    @property
    def tamper(self) -> dict | None:
        """Признаки взлома для ответов API: уровень, строки с конкретикой (app/tamper.py)."""
        from app import tamper as tamper_mod
        return tamper_mod.check_view(self)


class IgnoredDomain(Base):
    """Домен, который решили НЕ ставить на мониторинг.

    Обнаружение показывает всё, что агенты видят на веб-серверах, включая заведомо
    ненужное: дев-стенды, внутренние панели, парковки. Без этого списка плашка
    «найдено N вне мониторинга» висит всегда и перестаёт что-либо значить."""

    __tablename__ = "ignored_domains"

    domain: Mapped[str] = mapped_column(String(255), primary_key=True)
    by_user: Mapped[str] = mapped_column(String(64), default="")
    at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=True
    )


class CheckSample(Base):
    """Снимок результата проверки (тайм-серия для графиков/uptime)."""

    __tablename__ = "check_samples"
    __table_args__ = (Index("ix_check_samples_lookup", "check_id", "ts"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    check_id: Mapped[int] = mapped_column(Integer)  # покрыт композитом (check_id, ts)
    ts: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )
    status: Mapped[str] = mapped_column(String(16))  # up|degraded|down
    latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    value: Mapped[float | None] = mapped_column(Float, nullable=True)
    message: Mapped[str] = mapped_column(String(512), default="")
    # фазы запроса, мс (http из панели): из чего сложилось время ответа на графике
    ph_dns: Mapped[int | None] = mapped_column(Integer, nullable=True)
    ph_connect: Mapped[int | None] = mapped_column(Integer, nullable=True)
    ph_tls: Mapped[int | None] = mapped_column(Integer, nullable=True)
    ph_wait: Mapped[int | None] = mapped_column(Integer, nullable=True)


class CheckIncident(Base):
    """Инцидент монитора: период «плохого» статуса (down/degraded) для uptime и алертов."""

    __tablename__ = "check_incidents"
    __table_args__ = (Index("ix_check_incidents_lookup", "check_id", "started_at"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    check_id: Mapped[int] = mapped_column(Integer, index=True)
    status: Mapped[str] = mapped_column(String(16))  # down | degraded
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    ended_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )  # None = инцидент открыт
    last_message: Mapped[str] = mapped_column(String(512), default="")
    notified: Mapped[bool] = mapped_column(Boolean, default=False)
    # Durable queue ownership is separate from actual notification confirmation.
    notice_queued: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())


class Location(Base):
    """Точка проверки — прокси (http/https/socks5), через который панель гоняет
    http-мониторы, чтобы видеть доступность сайта из разных сетей/регионов."""

    __tablename__ = "locations"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(64))
    # прокси: http://user:pass@host:port | socks5://host:port
    url: Mapped[str] = mapped_column(String(512))
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    # гонять через нее мониторы сайтов. Выключено - точка только для внешней проверки портов:
    # сайты, открытые лишь для своей сети, не дают ложных "недоступен из ..."
    monitors: Mapped[bool] = mapped_column(Boolean, default=True, server_default="1")
    # куда локация выходит в интернет по последней проверке прокси: адрес и страна ('' - не
    # определилось). exit_at - когда проверяли, None - еще ни разу: окно локаций узнает сам
    exit_ip: Mapped[str] = mapped_column(String(64), default="", server_default="")
    exit_country: Mapped[str] = mapped_column(String(2), default="", server_default="")
    exit_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class AgentProbe(Base):
    """Последний результат локальной проверки сайта агентом (не тайм-серия).

    Сырьё, а не вердикт: агент сообщает код ответа, задержку, ошибку и нашлись ли
    ключевые слова, а оценивает это панель — теми же порогами и тем же кодом, что и
    обычные мониторы. Иначе логика инцидентов разъехалась бы по двум местам.
    """

    __tablename__ = "agent_probes"

    check_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    server_id: Mapped[int] = mapped_column(Integer, index=True)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    code: Mapped[int] = mapped_column(Integer, default=0)  # 0 = запрос не состоялся
    latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    error: Mapped[str] = mapped_column(String(512), default="")
    # Тело наружу не отдаём: агент сам смотрит ключевые слова и шлёт только «да/нет».
    # Так панель не хранит и не логирует содержимое закрытых страниц.
    kw_up_found: Mapped[bool] = mapped_column(Boolean, default=True)
    kw_down_found: Mapped[bool] = mapped_column(Boolean, default=False)
    # Срок сертификата, снятый агентом с того же соединения. 0 = сайт по HTTP либо
    # сертификата не отдали. Панель до закрытого сайта не дотянется и свою проверку
    # сделать не может, а у агента он и так в руках.
    cert_expires: Mapped[int] = mapped_column(BigInteger, default=0)
    cert_issuer: Mapped[str] = mapped_column(String(128), default="")
    # Каким путём агент проверил сайт: "" — через localhost, "cluster:<ns>/<сервис>:<порт>" —
    # сервис кластера в обход шлюза (сайт в Kubernetes за белым списком, агент 2.9+).
    via: Mapped[str] = mapped_column(String(128), default="")
    # До этого момента результат ручной проверки главнее планового. Агент шлёт свой
    # последний плановый результат с каждым отчётом, пока не проверит сайт заново, —
    # а это до интервала монитора. Без паузы человек чинил белый список, жал «Проверить
    # сейчас», видел «работает», и через минуту планировщик брал старый ответ агента,
    # снова открывал инцидент — ровно та путаница, из-за которой кнопку и переделали.
    manual_until: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class AgentPathProbe(Base):
    """The last agent result for an additional path of a local monitor.

    Same raw facts as AgentProbe, one row per path. The agent gets a path as a separate task
    with its own number (manual_probe.path_task_ids) and does not know it belongs to a
    monitor, so no agent update was needed for paths."""

    __tablename__ = "agent_path_probes"

    check_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    path: Mapped[str] = mapped_column(String(256), primary_key=True)
    server_id: Mapped[int] = mapped_column(Integer, index=True)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    code: Mapped[int] = mapped_column(Integer, default=0)
    latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    error: Mapped[str] = mapped_column(String(512), default="")
    via: Mapped[str] = mapped_column(String(128), default="")
    # keywords belong to the main page, a path always passes them (read by outcome_from_agent)
    kw_up_found = True
    kw_down_found = False
    # as in AgentProbe: a fresh manual result wins over the one the agent repeats from memory
    manual_until: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class AlertRecheck(Base):
    """Fresh, read-only verification requested from the home page.

    active_key deduplicates across workers; the random id binds an answer to this
    collection, rather than to a periodically replayed report. Terminal results survive
    panel/agent restarts and are retained for seven days.
    """
    __tablename__ = "alert_rechecks"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    active_key: Mapped[str | None] = mapped_column(String(100), unique=True, nullable=True)
    object_type: Mapped[str] = mapped_column(String(8))
    object_id: Mapped[int] = mapped_column(Integer, index=True)
    kind: Mapped[str] = mapped_column(String(64))
    section: Mapped[str] = mapped_column(String(16))
    requested_by: Mapped[str] = mapped_column(String(64), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    deadline: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    taken_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    done_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    status: Mapped[str] = mapped_column(String(16), default="checking", index=True)
    message: Mapped[str] = mapped_column(String(512), default="")
    spec: Mapped[dict] = mapped_column(JSON, default=dict)


class ProbeRequest(Base):
    """Ручная проверка локального сайта: «проверь сейчас» для агента на ноде.

    Панель сама до такого сайта не дотягивается, а агент проверяет его своим тактом.
    Кнопка должна отвечать про СЕЙЧАС, поэтому задание уходит агенту отдельным номером
    (в протоколе — отрицательным: -id), и ответ на него гарантированно снят после
    нажатия, а не повторён из прошлого отчёта. Поля результата названы как у
    AgentProbe — оценка идёт тем же outcome_from_agent."""

    __tablename__ = "probe_requests"

    id: Mapped[int] = mapped_column(primary_key=True)
    # 0 — проверка домена, которого ещё нет в мониторинге (мастер «найденные домены»,
    # см. DomainProbe); адрес тогда в url, а не в мониторе
    check_id: Mapped[int] = mapped_column(Integer, index=True)
    server_id: Mapped[int] = mapped_column(Integer, index=True)
    url: Mapped[str] = mapped_column(String(512), default="")
    # "" - кнопка "Проверить сейчас"; "inside" - сайт из панели упал, спросили сервер сайта,
    # открывается ли он изнутри (app/inside_probe.py)
    kind: Mapped[str] = mapped_column(String(16), default="", server_default="")
    # "try" - пробная проверка из формы нового монитора (app/try_probe.py): монитора еще нет,
    # и настройки из формы (код, слова, заголовки, вход) едут здесь. Секреты стираются,
    # как только пришел ответ
    spec: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    # агент 2.7+ забрал задание быстрым опросом (раз в секунду)
    taken_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # когда пришёл результат; None — ещё в пути
    ts: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    code: Mapped[int] = mapped_column(Integer, default=0)
    latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    error: Mapped[str] = mapped_column(String(512), default="")
    kw_up_found: Mapped[bool] = mapped_column(Boolean, default=True)
    kw_down_found: Mapped[bool] = mapped_column(Boolean, default=False)
    cert_expires: Mapped[int] = mapped_column(BigInteger, default=0)
    cert_issuer: Mapped[str] = mapped_column(String(128), default="")
    via: Mapped[str] = mapped_column(String(128), default="")  # как в AgentProbe.via
    # вердикт панели — ровно то, что записано в журнал и показано человеку
    status: Mapped[str] = mapped_column(String(16), default="")
    message: Mapped[str] = mapped_column(String(512), default="")


class DomainProbe(Base):
    """Разовая проверка найденного на серверах домена — до того, как его заведут монитором.

    Мастер «Домены, найденные на серверах» предлагал поставить сайт на мониторинг
    вслепую: откроется ли он панели или его закрывает белый список, человек узнавал уже
    от красного монитора. Теперь домен проверяется дважды — снаружи (панелью, как будет
    проверять обычный монитор) и изнутри сервера, где он найден (агентом), — и мастер
    предлагает тот вариант, который работает.

    Это не мониторинг: проверка идёт при открытии мастера, и её итог живёт несколько
    часов, чтобы повторное открытие не гоняло по сайтам новые запросы."""

    __tablename__ = "domain_probes"

    domain: Mapped[str] = mapped_column(String(255), primary_key=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    by_user: Mapped[str] = mapped_column(String(64), default="")
    # снаружи: ext_ts пуст — проверка ещё идёт
    ext_ts: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    ext_status: Mapped[str] = mapped_column(String(16), default="")
    ext_latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    ext_message: Mapped[str] = mapped_column(String(512), default="")
    # изнутри: какой ноде поручили и под каким запросом (probe_requests.id) ждём ответ.
    # local_status: up|degraded|down — ответ агента, none — проверить было некому
    local_server_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    local_request_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    local_ts: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    local_status: Mapped[str] = mapped_column(String(16), default="")
    local_latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    local_message: Mapped[str] = mapped_column(String(512), default="")
    # главная не открылась, а сервер ответил (404 у API, MCP-сервера, бэкенда за прокси) -
    # подобранный типовой путь (domain_probe.PATHS): {"path", "code", "expect"}; {} - ни
    # один не подошел, None - не подбирали. Снаружи подбирает панель сразу, изнутри -
    # агент: local_paths - номера заданий ему, {путь: probe_requests.id}
    ext_hint: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    local_paths: Mapped[dict | None] = mapped_column(JSON, nullable=True)


class LocationResult(Base):
    """Последний результат проверки монитора через конкретную локацию (не тайм-серия)."""

    __tablename__ = "location_results"
    __table_args__ = (
        Index("ix_location_results_lookup", "check_id", "location_id", unique=True),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    check_id: Mapped[int] = mapped_column(Integer, index=True)
    location_id: Mapped[int] = mapped_column(Integer, index=True)
    status: Mapped[str] = mapped_column(String(16))  # up|degraded|down
    latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    message: Mapped[str] = mapped_column(String(512), default="")
    # подряд неудачных зондов из этой локации — для дебаунса локационных алертов
    # (флапающая прокси не должна слать алерт на каждый транзиентный таймаут)
    consecutive_fails: Mapped[int] = mapped_column(Integer, default=0)
    checked_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class Server(Base):
    """Нода, шлющая метрики агентом (push, исходящий HTTPS). Панель НЕ хранит доступа
    к серверу — только хеш токена агента (валидирует входящие репорты)."""

    __tablename__ = "servers"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(128))
    group_name: Mapped[str] = mapped_column(String(64), default="")
    token_hash: Mapped[str] = mapped_column(String(64), index=True)  # sha256 токена
    # Site groups visible to the issuer when this token was created. SQL NULL means all sites
    # (also the legacy default); an empty list means no access to credential-bearing checks.
    token_site_groups: Mapped[list[str] | None] = mapped_column(JSON(none_as_null=True))
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)

    # сообщается агентом
    hostname: Mapped[str] = mapped_column(String(255), default="")
    os: Mapped[str] = mapped_column(String(128), default="")
    agent_version: Mapped[str] = mapped_column(String(32), default="")
    # целевая версия агента: если задана и != текущей, панель просит агент обновиться
    # (агент ставит ТОЛЬКО подписанное и более новое). Пусто = не трогать.
    target_agent_version: Mapped[str] = mapped_column(String(32), default="")
    skip_kervax_updates: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    local_ip: Mapped[str] = mapped_column(String(64), default="")  # сообщает агент
    external_ip: Mapped[str] = mapped_column(String(64), default="")  # источник запроса
    # external_ip получен по доверенному пути: проверка источника агента, адрес клиента за
    # своими прокси (app/client_ip.py) или GRE. Только такой адрес идет в белый список автобана
    external_ip_ok: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    # последние подтвержденные адреса по семействам и когда был алерт о смене на пару
    # "старый>новый" ({пара: unix}, раз в сутки на пару): autoban.address_changed
    confirmed_ip4: Mapped[str] = mapped_column(String(64), default="", server_default="")
    confirmed_ip6: Mapped[str] = mapped_column(String(64), default="", server_default="")
    ip_alerts: Mapped[dict] = mapped_column(JSON, default=dict, server_default="{}")
    access_ip: Mapped[str | None] = mapped_column(String(64))  # адрес для входящего подключения
    # IP, с которого агент будет ходить В панель (опционально): панель ведёт
    # data/agent_allow_ips, а хостовый скрипт (ops/agent-firewall-sync.sh)
    # разрешает эти адреса в ufw/firewalld, если панель закрыта фаерволом
    agent_ip: Mapped[str] = mapped_column(String(64), default="")
    # Только явно заданные дополнительные источники для agent API (NAT/HTTP proxy).
    agent_source_ips: Mapped[list[str]] = mapped_column(JSON, default=list, server_default="[]")
    # отпечаток списка пакетов, который у панели есть (app/packages.py): не совпал с отчетом -
    # агента просят прислать список
    pkg_hash: Mapped[str] = mapped_column(String(32), default="", server_default="")
    # полный последний снимок (диски/swap/uptime/проверки) — JSON
    last_report: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # когда последний раз положили строку в server_metrics. Отчёты приходят
    # чаще, чем нужно графикам, и без этой отметки история пухла бы вчетверо
    metric_written_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_seen: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # Первый отчет агента. Установщик ставит helper'ы и прокси Docker уже после старта агента,
    # и первые минуты панель видела их отсутствие: "не установлен, поставьте", "Docker без
    # доступа", через пару минут плашки пропадали сами (см. FRESH_NODE в api/servers.py).
    first_report_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # Когда для этой ноды последний раз просили ручную проверку сайта. Дешёвый
    # признак для горячих путей: агенты опрашивают панель раз в секунду, и лезть на
    # каждом опросе в probe_requests ради редкой кнопки незачем — строка сервера и
    # так уже загружена.
    probe_pending_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    # пороги алертов (%, 0 = выкл) и таймаут оффлайна
    cpu_alert_percent: Mapped[int] = mapped_column(Integer, default=90)
    mem_alert_percent: Mapped[int] = mapped_column(Integer, default=90)
    disk_alert_percent: Mapped[int] = mapped_column(Integer, default=90)  # «проблема»
    disk_warn_percent: Mapped[int] = mapped_column(Integer, default=85)  # «предупреждение»
    disk_crit_percent: Mapped[int] = mapped_column(Integer, default=95)  # «критично»
    # Авто-очистка диска (галочка, по умолчанию выключена): планировщик сам запускает
    # безопасные действия "Освободить", когда диск дошел до порога предупреждения.
    # state - когда какое действие запускалось, чтобы не повторять его чаще раза в 6 часов.
    disk_autofix: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    disk_autofix_state: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # Прогноз заполнения дисков и inode (считает планировщик раз в полчаса по истории):
    # {"ts": epoch, "items": [{"mount", "kind": space|inode, "pct", "rate", "eta_h"}]}
    disk_forecast: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    temp_alert_c: Mapped[int] = mapped_column(Integer, default=0)  # порог темп. CPU, °C (0=выкл)
    conntrack_alert_percent: Mapped[int] = mapped_column(Integer, default=90)  # заполнение conntrack, % (0=выкл)
    # Занятость слотов подключений СУБД, % (0=выкл). Отдельный порог: коннекты
    # кончаются задолго до того, как что-то видно по CPU/памяти самой базы.
    db_conn_alert_percent: Mapped[int] = mapped_column(Integer, default=85)
    # Доля ответов 5xx за 15 минут, % (0=выкл). По умолчанию 0.05 - так откалибровали
    # алерт по балансерам в прометеусе: там сломанный DNS давал 0.1-0.28%, а до поломки
    # ошибок почти не было. Мелкие ноды страхует нижний порог по числу ошибок.
    web_5xx_alert_percent: Mapped[float] = mapped_column(Float, default=0.05)
    # За сколько дней до истечения предупреждать о сертификатах кластера и токенах
    # Flux: по сообщению на каждый порог (за 7 дней и за 1 день) и еще одно, если срок
    # вышел. Пустой список - проверка выключена. Раньше был один порог в 14 дней: одно
    # сообщение за две недели, и к сроку о нем уже забывали.
    kube_expiry_warn_days: Mapped[list | None] = mapped_column(JSON, nullable=True,
                                                               default=lambda: [7, 1])
    # Глубина очереди RabbitMQ, с которой алертим. 0 = выключено для всей ноды.
    queue_alert_depth: Mapped[int] = mapped_column(Integer, default=0)
    qdrant_monitor_enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    # Переопределения по КОНКРЕТНЫМ очередям: {"<источник>|<vhost>/<имя>": порог},
    # 0 = эту очередь не алертить. Источник в ключе обязателен: на ноде бывает
    # несколько инстансов RabbitMQ (dev/stage), и имена очередей в них совпадают.
    queue_alert_over: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    disk_temp_alert_c: Mapped[int] = mapped_column(Integer, default=0)  # порог темп. диска, °C (0=выкл)
    # Windows service names selected by the operator; an empty list disables monitoring.
    windows_service_names: Mapped[list | None] = mapped_column(JSON, nullable=True)
    # типы алертов, заглушённые ДЛЯ ЭТОГО сервера (переопределяют глобальные правила)
    alert_mutes: Mapped[list | None] = mapped_column(JSON, nullable=True)
    offline_after_seconds: Mapped[int] = mapped_column(Integer, default=120)
    # сколько секунд превышение (CPU/RAM/темп/conntrack/темп диска) должно ДЕРЖАТЬСЯ
    # подряд, прежде чем слать алерт — гасит кратковременные спайки. По умолч. 15 мин.
    alert_sustain_seconds: Mapped[int] = mapped_column(Integer, default=900)
    # момент последней перезагрузки (аптайм упал) — для алерта «перезагружен»
    rebooted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # дедуп активных алертов сервера: ключ → уровень (0 ok, disk 1/2/3), + reboot_at
    alert_state: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # быстрый снуз: не слать алерты по этому серверу до этого момента (None = не
    # заглушён). Авто-истекает.
    snooze_until: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # точечный временный снуз ОТДЕЛЬНЫХ типов алертов: {тип: ISO-время «до»}.
    # Позволяет заглушить, напр., OOM на день, не теряя offline/CPU/диск. Истёкшие
    # записи игнорируются (и вычищаются при следующей записи снуза).
    alert_snoozes: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    backup_growth_ack_ts: Mapped[float | None] = mapped_column(Float, nullable=True)
    # заглушённые репозитории бэкап-сервера (по имени): разовые/неактуальные — не
    # считаем проблемой, не алертим на устаревание, показываем приглушённо.
    backup_repo_mutes: Mapped[list | None] = mapped_column(JSON, nullable=True)
    # архив бэкап-сервера: {"<репо>" или "<репо>|<хост>": {"note", "ts", "by"}} - репозиторий
    # или старая группа снапшотов, которые хранятся как есть (сервера больше нет, разовый
    # бэкап, проект заморожен). Не устаревают и не проблема, но проверка целостности идет.
    backup_repo_archive: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # заметка о сервере для всех, кто его видит ("диск sda под замену, тикет у хостера"):
    # в карточке, в списке, в "Что сломано" и строкой в каждом алерте по серверу
    note: Mapped[str] = mapped_column(Text, default="")
    note_by: Mapped[str] = mapped_column(String(128), default="")
    note_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # известные проблемы: {вид алерта: {text, by, at, until, level, sig, worse, gone_at,
    # reminded_at}} - алерт молчит, пока не стало хуже, само закрывается (app/known.py)
    known_issues: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # починили: {вид алерта: {at, by, text, done}} - алерт закрывается сейчас, счет по окну начинается
    # с отметки (app/fixed.py)
    alert_fixed: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # сервер, за которым стоит этот (шлюз, VPN, гипервизор): пока тот молчит, "недоступен" про
    # этот не шлем, он строкой в сообщении про родителя (app/parents.py)
    parent_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # последняя внешняя проверка портов: что открыто в интернет (app/open_ports.py)
    exposure: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # изменения на сервере (app/changes.py): последний снимок helper'а и лента изменений
    changes: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # по умолчанию у каждого сервера ДОЛЖЕН быть бэкап; если не настроен — алерт.
    # Флаг «бэкап не требуется» (галочка в панели) снимает этот алерт для сервера.
    backup_not_required: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    # последняя настройка бэкапа из панели упала: {ts, msg, job}. Пока бэкапа нет, нода в
    # "Проблемах" раздела "Бэкапы", а не в "Без бэкапа" (app/backup_state.py). Снимается удачной
    # настройкой или "удалить настройку"
    backup_setup_err: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # репозиторий бэкапа, закрепленный за сервером: {"name", "bs"} (id сервера бэкапов). Пишется,
    # когда панель создала или подключила его при настройке; повторная настройка берет имя отсюда,
    # а не из hostname, который присылает агент (app/api/servers.py, _backup_repo_plan)
    backup_repo: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # файлы сайтов (app/webfiles.py, helper webfiles-setup): веб-корни, новые php и правки вне
    # выкладки, последний прогон helper'а и корни без своего монитора
    webfiles: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # «дампы СУБД настроены отдельно» — снимает пункт аудита с главной
    db_dumps_ok: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    # приглушённые находки аудита покрытия — ключи вида "db:RabbitMQ", "kube_vol:/mnt/x".
    # Точечная альтернатива db_dumps_ok: «эту базу бэкапить не нужно», не глуша остальные.
    backup_audit_mutes: Mapped[list | None] = mapped_column(JSON, nullable=True)
    # ноды кластера этого сервера (по имени), на которых агент не нужен: чужие, временные.
    # Остальные ноды без агента панель выносит в "Требует действий" (см. kube_coverage).
    kube_node_ignored: Mapped[list | None] = mapped_column(JSON, nullable=True)
    # сроки кластера, за которыми не следим ("не нужен, не следить"): {"<kind>|<where>": {by, at,
    # expires, fp}}. Снимается само, когда у пункта другой срок или отпечаток (app/kube_expiry.py)
    kube_expiry_ignored: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # свои бэкапы ноды, которые отслеживать не нужно (id найденных helper'ом заданий):
    # эвристика поиска ошибается, и «это не бэкап» должно сниматься одним кликом
    custom_backup_ignored: Mapped[list | None] = mapped_column(JSON, nullable=True)
    # «ночное окно» бэкапа: до какого часа он должен закончиться (8 = до 8:00). Если бэкап
    # ещё идёт или завершился позже — панель показывает МЯГКОЕ уведомление (не Telegram-алерт).
    # backup_anytime снимает проверку: некоторые сервисы бэкапят днём, и это норма.
    backup_deadline_hour: Mapped[int] = mapped_column(Integer, default=8, server_default="8")
    backup_anytime: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    # OOM-киллы копим кумулятивно на ingest'е (дельта в отчёте живёт лишь один тик —
    # collector-поллинг её пропускал). Алерт шлём по high-water mark (см. alert_state
    # oom_seen), поэтому ни один килл не теряется. oom_victim — последняя жертва (имя
    # процесса из kmsg, best-effort от агента; пусто, если агент не смог прочитать).
    oom_total: Mapped[int] = mapped_column(Integer, default=0)
    oom_victim: Mapped[str] = mapped_column(String(200), default="")
    # связь с другими серверами (app/netlinks.py): сводка последних проверок для алерта и
    # "Что сломано" - [{id, name, loss, rtt, err, held}]
    links_state: Mapped[list | None] = mapped_column(JSON, nullable=True)
    # трафик (app/traffic.py): прошлые счетчики настоящих карт {"since", "c": {карта: [rx, tx]}},
    # сводка за расчетный период и лимит тарифа. Лимит в ГБ (10^9 байт, как у хостеров), 0 - без
    # лимита; что считает хостер: out - только исходящий, both - весь; с какого числа период
    traffic_ctr: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    traffic_sum: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    traffic_limit_gb: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    traffic_count: Mapped[str] = mapped_column(String(8), default="out", server_default="out")
    traffic_cycle_day: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    # когда топы "кто качает трафик" и "кто пишет на диск" в последний раз легли в server_usage
    usage_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # пакеты сторонних репозиториев (app/software.py): [{p, v, pkg}], раз в час из server_packages
    sw_host: Mapped[list | None] = mapped_column(JSON, nullable=True)
    # подключение нового сервера (app/onboard.py): пока не закрыто, алертом уходят только
    # офлайн и критичный диск, остальное копится в карточке. Кто и когда закрыл; "авто" - само
    # через ONBOARD_MAX. Открывает подключение только заведение сервера в панели (create_server
    # ставит метку "onboard" в alert_state), а не любая запись в таблицу
    onboard_done_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    onboard_by: Mapped[str] = mapped_column(String(128), default="", server_default="")
    # эталон проверки "жив ли сервер" (app/liveness.py): достукивается ли панель до него, пока он
    # на связи - {state, where, ts}. Своя колонка: alert_state целиком переписывает цикл алертов
    liveness_base: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # история износа SSD и прогноз до 90% и 100% (app/disk_wear.py), по серийникам дисков
    disk_wear: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # Ретранслятор для агентов (app/relay.py): на этом сервере helper relay-setup держит прокси,
    # через который в панель ходят агенты, чей адрес режут на пути к ней. Логин и пароль прокси -
    # секрет, как у локаций: наружу только админу и в команду установки
    relay_enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    relay_port: Mapped[int] = mapped_column(Integer, default=0, server_default="0")  # 0 - по умолчанию
    relay_user: Mapped[str] = mapped_column(String(64), default="", server_default="")
    relay_password: Mapped[str] = mapped_column(String(128), default="", server_default="")
    # что helper сообщил последним (слушает ли, фаервол, ошибка) и когда
    relay_state: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    relay_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # через какой ретранслятор ходит агент ЭТОГО сервера: его адрес в списке пропускаемых
    relay_via_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # GRE до панели (app/gre.py): галочка, своя /30 из пула (остается и после выключения),
    # публичный адрес ноды, с которого она шлет GRE (его называет helper gre-setup), что helper
    # сообщил последним и когда, когда отчет агента пришел через туннель
    gre_enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    gre_net: Mapped[str | None] = mapped_column(String(18), nullable=True, unique=True, index=True)
    gre_peer: Mapped[str] = mapped_column(String(64), default="", server_default="")
    gre_state: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    gre_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    gre_agent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # сервер завел токен ansible (POST /api/ansible/servers): только такому он же продолжает
    # оборванную установку (resume) и показывает состояние GRE. Заведенный админом или
    # редактором неподключенный сервер ansible не перехватит
    ansible_enrolled: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    # Резервный сервер бэкапов (app/bsrv_mirror.py). На основном: {"<репо>": {"mirror": id резервного,
    # "src": имя основного у резервного, "ts", "by"}} - репозитории, копия которых должна быть на
    # резервном. На резервном - галочка роли: helper mirror-setup ставится только туда
    backup_mirror: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    backup_mirror_role: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    # на основном: чем кончилась последняя рассылка настроек копий, {"<id резервного>": {"allow":
    # {ok, out, ts}, "set": {...}}} - ответ helper'а основного (заметки про sshd) и резервного
    backup_mirror_sync: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # о чем будят алерты сервера (app/alert_mode.py): prod - обо всем, dev - кроме поведения приложений
    # (app/dev_mode.py), critical - только аварии. Остальное в панели серым
    alert_mode: Mapped[str] = mapped_column(String(16), default="prod", server_default="prod")
    # сервисные алерты молчат (app/alert_category.py): {"until": ISO или None - бессрочно, "by", "at"};
    # None - заглушки нет. Devops-алерты сервера идут как обычно
    services_mute: Mapped[dict | None] = mapped_column(JSON, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    @property
    def is_dev(self) -> bool:
        """Прежнее поле API: режим "разработка"."""
        return self.alert_mode == "dev"


class ServerLink(Base):
    """Связь между серверами (app/netlinks.py): агент сервера server_id проверяет, открывается
    ли TCP-соединение с host:port. target_server_id - если это сервер панели (для имени и чтобы
    не алертить, пока он сам молчит)."""

    __tablename__ = "server_links"

    id: Mapped[int] = mapped_column(primary_key=True)
    server_id: Mapped[int] = mapped_column(Integer, index=True)
    target_server_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    host: Mapped[str] = mapped_column(String(253))
    port: Mapped[int] = mapped_column(Integer)
    note: Mapped[str] = mapped_column(String(64), default="", server_default="")
    # попытки за последние 5 минут [[epoch, sent, ok]] - по ним доля неудач для алерта
    win: Mapped[list | None] = mapped_column(JSON, nullable=True)
    last_ts: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_loss: Mapped[float | None] = mapped_column(Float, nullable=True)
    last_rtt: Mapped[float | None] = mapped_column(Float, nullable=True)
    last_err: Mapped[str] = mapped_column(String(200), default="", server_default="")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class LinkSample(Base):
    """Порция проверок связи из одного отчета: доля неудач, медиана и худшее время подключения."""

    __tablename__ = "link_samples"
    __table_args__ = (Index("ix_link_samples_lookup", "link_id", "ts"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    link_id: Mapped[int] = mapped_column(Integer)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    loss: Mapped[float] = mapped_column(Float, default=0.0)
    rtt: Mapped[float | None] = mapped_column(Float, nullable=True)
    rtt_max: Mapped[float | None] = mapped_column(Float, nullable=True)


class ServerTraffic(Base):
    """Трафик сервера за сутки (UTC) по настоящим сетевым картам, байты."""

    __tablename__ = "server_traffic"

    server_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    day: Mapped[date] = mapped_column(Date, primary_key=True)
    rx: Mapped[int] = mapped_column(BigInteger, default=0)
    tx: Mapped[int] = mapped_column(BigInteger, default=0)


class ServerUsage(Base):
    """Кто качает трафик и кто пишет на диск, по часам (app/usage.py), байты: у net в a принято,
    в b отдано, у disk в a записано, в b прочитано."""

    __tablename__ = "server_usage"
    __table_args__ = (Index("ix_server_usage_hour", "hour"),)

    server_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    metric: Mapped[str] = mapped_column(String(8), primary_key=True)  # net / disk
    hour: Mapped[int] = mapped_column(Integer, primary_key=True)  # часов с 1970 года, UTC
    name: Mapped[str] = mapped_column(String(200), primary_key=True)
    kind: Mapped[str] = mapped_column(String(16), default="")  # container / pod / unit
    a: Mapped[int] = mapped_column(BigInteger, default=0)
    b: Mapped[int] = mapped_column(BigInteger, default=0)


class ServerMetric(Base):
    """Лёгкая тайм-серия для графиков: cpu% / mem% / load1 (детали — в last_report)."""

    __tablename__ = "server_metrics"
    __table_args__ = (Index("ix_server_metrics_lookup", "server_id", "ts"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    server_id: Mapped[int] = mapped_column(Integer)  # покрыт композитом (server_id, ts)
    ts: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )
    cpu_percent: Mapped[float | None] = mapped_column(Float, nullable=True)
    mem_percent: Mapped[float | None] = mapped_column(Float, nullable=True)
    disk_percent: Mapped[float | None] = mapped_column(Float, nullable=True)  # худший маунт
    load1: Mapped[float | None] = mapped_column(Float, nullable=True)
    net_rx: Mapped[float | None] = mapped_column(Float, nullable=True)  # байт/сек
    net_tx: Mapped[float | None] = mapped_column(Float, nullable=True)
    disk_read: Mapped[float | None] = mapped_column(Float, nullable=True)  # байт/сек
    disk_write: Mapped[float | None] = mapped_column(Float, nullable=True)
    disk_read_iops: Mapped[float | None] = mapped_column(Float, nullable=True)  # операций/сек
    disk_write_iops: Mapped[float | None] = mapped_column(Float, nullable=True)
    # разбивка CPU (%) и память (%): для стек-графиков
    cpu_user: Mapped[float | None] = mapped_column(Float, nullable=True)
    cpu_system: Mapped[float | None] = mapped_column(Float, nullable=True)
    cpu_iowait: Mapped[float | None] = mapped_column(Float, nullable=True)
    cpu_irq: Mapped[float | None] = mapped_column(Float, nullable=True)
    # per-core загрузка (JSON [%]) + частота/температура/троттлинг (null = нет датчика)
    cpu_cores_pct: Mapped[list | None] = mapped_column(JSON, nullable=True)
    cpu_freq: Mapped[float | None] = mapped_column(Float, nullable=True)  # МГц
    cpu_temp: Mapped[float | None] = mapped_column(Float, nullable=True)  # °C
    cpu_throttle: Mapped[float | None] = mapped_column(Float, nullable=True)  # событий/интервал
    oom_kill: Mapped[float | None] = mapped_column(Float, nullable=True)  # OOM-киллов/интервал
    mem_cache: Mapped[float | None] = mapped_column(Float, nullable=True)
    mem_free: Mapped[float | None] = mapped_column(Float, nullable=True)
    # swap-активность (байт/сек) + детальная разбивка памяти (байты)
    swap_in: Mapped[float | None] = mapped_column(Float, nullable=True)
    swap_out: Mapped[float | None] = mapped_column(Float, nullable=True)
    mem_slab: Mapped[float | None] = mapped_column(Float, nullable=True)
    mem_dirty: Mapped[float | None] = mapped_column(Float, nullable=True)
    mem_writeback: Mapped[float | None] = mapped_column(Float, nullable=True)
    # заполнение по каждому маунту: [{"mount": "/", "pct": 53.0}, …] — для графика дисков
    disks: Mapped[list | None] = mapped_column(JSON, nullable=True)
    # разбивка по интерфейсам/устройствам (для overlay-графиков)
    net_ifaces: Mapped[list | None] = mapped_column(JSON, nullable=True)  # [{if,rx,tx}]
    disk_devs: Mapped[list | None] = mapped_column(JSON, nullable=True)  # [{dev,util,await,temp}]
    # conntrack + сокеты
    conntrack_count: Mapped[float | None] = mapped_column(Float, nullable=True)
    conntrack_max: Mapped[float | None] = mapped_column(Float, nullable=True)
    sock_used: Mapped[float | None] = mapped_column(Float, nullable=True)
    sock_tcp: Mapped[float | None] = mapped_column(Float, nullable=True)
    sock_tcp_tw: Mapped[float | None] = mapped_column(Float, nullable=True)
    sock_udp: Mapped[float | None] = mapped_column(Float, nullable=True)
    # запросов в минуту по access-логам веб-сервера (их считает helper webserver-setup):
    # наплыв редиректов по 300 байт канал почти не шевелит, а запросы показывает сразу
    web_rpm: Mapped[float | None] = mapped_column(Float, nullable=True)
    # из тех же строк лога: ответов 5xx в минуту. Доля 5xx - главный признак того,
    # что «ошибок не было, а потом пошли», и синтетический монитор её не видит
    web_5xx: Mapped[float | None] = mapped_column(Float, nullable=True)
    # Разбивка для графиков стеком, как у CPU: пять самых нагруженных логов минуты
    # [{"k": подпись, "r": запросов, "e": 5xx}] и ошибки по кодам [{"c": "502", "n": 3}].
    # Без неё график запросов - одна линия, и по ней не видно, какой сайт вырос.
    web_top: Mapped[list | None] = mapped_column(JSON, nullable=True)
    web_codes: Mapped[list | None] = mapped_column(JSON, nullable=True)
    # GPU по картам [{"g", "u", "m", "t", "p"}] и LLM-сервисы [{"k", "run", "wait", "kv", "gen", "req",
    # "ttft", "tpot", "e2e"}] (app/gpu.py): графики раздела GPU и блока LLM
    gpu: Mapped[list | None] = mapped_column(JSON, nullable=True)
    llm: Mapped[list | None] = mapped_column(JSON, nullable=True)


class WebErrorSample(Base):
    """Минута, в которую у лога веб-сервера были ответы 5xx: сколько, какие коды, по каким
    путям. Пишем ТОЛЬКО минуты с ошибками: они редки, а все минуты всех логов парка -
    миллионы строк в месяц. По этой таблице алерт говорит, где именно ошибки, а карточка
    сервера показывает их историю."""

    __tablename__ = "web_error_samples"
    __table_args__ = (Index("ix_web_error_samples_lookup", "server_id", "ts"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    server_id: Mapped[int] = mapped_column(Integer)
    ts: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )
    # ts блока на ноде: агент шлёт один и тот же блок с каждым отчётом, раз в 15 секунд,
    # а хелпер обновляет его раз в минуту - по нему отсекаем повторы
    src_ts: Mapped[int] = mapped_column(Integer, default=0)
    log: Mapped[str] = mapped_column(String(512), default="")
    label: Mapped[str] = mapped_column(String(255), default="")  # домены, под или контейнер
    e5: Mapped[int] = mapped_column(Integer, default=0)   # ответов 5xx в минуту
    rpm: Mapped[int] = mapped_column(Integer, default=0)  # запросов в минуту в этом логе
    codes: Mapped[dict | None] = mapped_column(JSON, nullable=True)  # {"502": 30, "504": 11}
    paths: Mapped[list | None] = mapped_column(JSON, nullable=True)  # [{"p": "/api/x", "n": 38}]
    # Ошибки минуты по доменам (helper webserver-setup 0.21): только у лога, который пишут
    # несколько сайтов и в формате которого есть $host. [{"h": "site", "n": 41}]
    hosts: Mapped[list | None] = mapped_column(JSON, nullable=True)
    # Сами строки с 5xx, до пяти за минуту (helper 0.19): чтобы посмотреть ошибку, не
    # заходя на сервер. Значения секретов в query (token=, key=...) helper маскирует еще
    # на ноде. Храним неделю, дальше строка обнуляется - остаются числа.
    lines: Mapped[list | None] = mapped_column(JSON, nullable=True)
    # Почему 502/504 (helper 0.26): до какого upstream nginx не достучался и как, в минуту -
    # [{"u": "172.18.0.5:8000", "k": "refused", "n": 44, "c": "app-1"}], см. app/web_upstream.py
    ups: Mapped[list | None] = mapped_column(JSON, nullable=True)


class LocationSample(Base):
    """Тайм-серия проверок монитора через прокси-локацию (для графика по локации)."""

    __tablename__ = "location_samples"
    __table_args__ = (
        Index("ix_location_samples_lookup", "check_id", "location_id", "ts"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    check_id: Mapped[int] = mapped_column(Integer)  # покрыт композитом (check_id, location_id, ts)
    location_id: Mapped[int] = mapped_column(Integer, index=True)
    ts: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )
    status: Mapped[str] = mapped_column(String(16))
    latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)


class CheckIpSample(Base):
    """Тайм-серия проверки монитора по конкретному IP (режим «все адреса») — для
    графика времени ответа отдельно по каждому адресу."""

    __tablename__ = "check_ip_samples"
    __table_args__ = (Index("ix_check_ip_samples_lookup", "check_id", "ip", "ts"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    check_id: Mapped[int] = mapped_column(Integer)
    ip: Mapped[str] = mapped_column(String(64))
    ts: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )
    status: Mapped[str] = mapped_column(String(16))
    latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)


class DockerCommand(Base):
    """Очередь docker-действий (агент забирает в ответе на отчёт, исполняет через
    read-only proxy, постит результат). action: restart/stop/start/logs. Логи —
    разовый tail, храним недолго (прунится). Никакого фонового сбора логов."""

    __tablename__ = "docker_commands"
    __table_args__ = (Index("ix_docker_commands_lookup", "server_id", "status"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    server_id: Mapped[int] = mapped_column(Integer, index=True)
    container: Mapped[str] = mapped_column(String(200))
    action: Mapped[str] = mapped_column(String(16))  # restart/stop/start/logs
    tail: Mapped[int] = mapped_column(Integer, default=200)  # строк для logs (если since=0)
    since: Mapped[int] = mapped_column(Integer, default=0)  # logs за последние N сек (0=tail)
    status: Mapped[str] = mapped_column(String(16), default="pending")
    result: Mapped[str] = mapped_column(Text, default="")  # вывод логов / текст ошибки
    ok: Mapped[bool | None] = mapped_column(nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )
    done_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # кто поставил команду из панели (пусто - планировщик): провал такой команды идет в журнал
    # ошибок панели (app/panel_errors.py)
    created_by: Mapped[str] = mapped_column(String(64), default="", server_default="")


class KubeCommand(Base):
    """Очередь kube-действий (агент забирает, исполняет через kube-api по токену
    узкого SA, постит результат). action: rollout_restart/delete_pod/logs. Логи —
    разовый tail, храним недолго (прунится вместе с docker-командами)."""

    __tablename__ = "kube_commands"
    __table_args__ = (Index("ix_kube_commands_lookup", "server_id", "status"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    server_id: Mapped[int] = mapped_column(Integer, index=True)
    ns: Mapped[str] = mapped_column(String(253))
    kind: Mapped[str] = mapped_column(String(16), default="pod")  # deployment/statefulset/daemonset/pod
    name: Mapped[str] = mapped_column(String(253))
    action: Mapped[str] = mapped_column(String(20))  # rollout_restart/delete_pod/logs
    tail: Mapped[int] = mapped_column(Integer, default=400)
    since: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(16), default="pending")
    result: Mapped[str] = mapped_column(Text, default="")
    ok: Mapped[bool | None] = mapped_column(nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )
    done_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # кто поставил команду из панели (пусто - планировщик): провал такой команды идет в журнал
    # ошибок панели (app/panel_errors.py)
    created_by: Mapped[str] = mapped_column(String(64), default="", server_default="")


class BackupCommand(Base):
    """Очередь backup-действий (агент исполняет через узкий helper, постит результат).
    action: set_paths/set_schedule/run_now. Параметры — в JSON-полях."""

    __tablename__ = "backup_commands"
    __table_args__ = (Index("ix_backup_commands_lookup", "server_id", "status"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    server_id: Mapped[int] = mapped_column(Integer, index=True)
    action: Mapped[str] = mapped_column(String(24))  # set_paths/set_schedule/run_now/provision/provision_client/deploy_tls_front/get_cert
    mode: Mapped[str] = mapped_column(String(10), default="exclude")
    paths: Mapped[list | None] = mapped_column(JSON, nullable=True)
    schedule: Mapped[str] = mapped_column(String(8), default="")
    # доп. параметры провижининга (repo_url/repopass/hpass/cacert/retention…). Несёт
    # секреты только пока команда pending/running — очищается при завершении.
    payload: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    status: Mapped[str] = mapped_column(String(16), default="pending")
    result: Mapped[str] = mapped_column(Text, default="")
    ok: Mapped[bool | None] = mapped_column(nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )
    # пока команда running, здесь время, когда ее забрала нода: срок ответа идет от него
    done_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # кто поставил команду из панели (пусто - планировщик): провал такой команды идет в журнал
    # ошибок панели (app/panel_errors.py)
    created_by: Mapped[str] = mapped_column(String(64), default="", server_default="")
    # "auto" - команду поставил планировщик (авто-очистка диска): результат уходит
    # уведомлением в каналы алертов
    origin: Mapped[str] = mapped_column(String(16), default="", server_default="")


class BackupSetupJob(Base):
    """Задача «настроить бэкап» — оркестрация нескольких backup-команд в фоне (агент
    поллит ~1с; провижининг долгий: caddy/restic). Фронт поллит статус. Секретов НЕ
    хранит (они живут в BackupCommand.payload и чистятся при завершении команды)."""

    __tablename__ = "backup_setup_jobs"

    id: Mapped[int] = mapped_column(primary_key=True)
    server_id: Mapped[int] = mapped_column(Integer, index=True)
    backup_server_id: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(16), default="running")  # running/done/error
    steps: Mapped[list | None] = mapped_column(JSON, nullable=True)
    message: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )


class OomEvent(Base):
    """Журнал OOM-киллов: одна запись на отчёт агента с киллом — когда и кого убило.
    victim = «comm (pid N)» из kmsg (может быть пусто, если ядро не дало имя),
    count = сколько киллов за интервал этого отчёта."""

    __tablename__ = "oom_events"
    __table_args__ = (Index("ix_oom_events_lookup", "server_id", "ts"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    server_id: Mapped[int] = mapped_column(Integer)
    ts: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )
    victim: Mapped[str] = mapped_column(String(200), default="")
    count: Mapped[int] = mapped_column(Integer, default=1)


class AutobanBan(Base):
    """Бан сканера (helper autoban-setup, report.d/autoban.json): одна строка на бан адреса на
    сервере. Helper держит только активные, история и сводка в Telegram - отсюда. watch - бан
    режима наблюдения (в файрвол не ушел), seen - сколько раз адрес приходил после бана (бан не
    действует), ended_at/end - когда и почему кончился (expired, unban, gone), digested - ушел в сводку."""

    __tablename__ = "autoban_bans"
    __table_args__ = (
        UniqueConstraint("server_id", "ip", "since", name="uq_autoban_bans_key"),
        Index("ix_autoban_bans_lookup", "server_id", "since"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    server_id: Mapped[int] = mapped_column(Integer)
    ip: Mapped[str] = mapped_column(String(64))
    since: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    until: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    n: Mapped[int] = mapped_column(Integer, default=1)  # который это бан адреса за 30 дней
    hits: Mapped[int] = mapped_column(Integer, default=0)
    paths: Mapped[list] = mapped_column(JSON, default=list)  # до трех путей-ловушек
    more: Mapped[int] = mapped_column(Integer, default=0)  # еще столько разных ловушек
    where: Mapped[str] = mapped_column(String(120), default="")  # домен, сервис ingress или лог
    watch: Mapped[bool] = mapped_column(Boolean, default=False)
    seen: Mapped[int] = mapped_column(Integer, default=0)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    end: Mapped[str] = mapped_column(String(16), default="")
    digested: Mapped[bool] = mapped_column(Boolean, default=False)


class OomKill(Base):
    """Убийства OOM killer из журнала ядра (helper units-setup 0.5, report.d/oom.json): одна
    строка на убитый процесс, на убийство systemd-oomd или на отметку systemd "в юните убит
    процесс" (kind=unit). Эпизоды панель собирает из строк при чтении (app/oom.py). Helper
    держит неделю, тут - 30 дней. key - время из журнала и pid или юнит, повтор не пишется."""

    __tablename__ = "oom_kills"
    __table_args__ = (
        UniqueConstraint("server_id", "key", name="uq_oom_kills_key"),
        Index("ix_oom_kills_lookup", "server_id", "ts"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    server_id: Mapped[int] = mapped_column(Integer)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    key: Mapped[str] = mapped_column(String(120))
    kind: Mapped[str] = mapped_column(String(10))  # global / memcg / oomd / unit
    data: Mapped[dict] = mapped_column(JSON, default=dict)


class BackupVaultItem(Base):
    """Сейф доступов к бэкапам: ОДИН зашифрованный блоб на репозиторий.

    Панель хранит ТОЛЬКО шифротекст: ключ выводится из vault-пароля в браузере
    (PBKDF2 → AES-GCM), на сервер пароль не уходит и здесь не кэшируется. Свойство
    «БД бесполезна для атакующего» сохраняется: без vault-пароля это шум. Внутри
    блоба — URL репозитория, пароль, CA-серт и всё, что нужно для восстановления.
    """

    __tablename__ = "backup_vault"
    __table_args__ = (UniqueConstraint("repo", name="uq_backup_vault_repo"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    repo: Mapped[str] = mapped_column(String(200), index=True)  # имя репозитория = ключ
    server_id: Mapped[int | None] = mapped_column(Integer, nullable=True)  # чей это бэкап
    server_name: Mapped[str] = mapped_column(String(200), default="")  # для показа без джойна
    nonce: Mapped[str] = mapped_column(String(64))  # base64, свой на каждую запись
    ciphertext: Mapped[str] = mapped_column(Text)   # base64(AES-GCM)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class AlertEvent(Base):
    """Отправленный алерт: срабатывание или отбой, как его получил человек. Без истории не
    ответить ни на "приходил ли алерт про этот лок все те 23 дня", ни на "что шумит больше
    всего". Пишем только доставленное: что не ушло, повторится на следующем тике и запишется
    тогда. section и grp - те же, по которым режется персональная рассылка, по ним история
    режется под права учетки."""

    __tablename__ = "alert_events"
    __table_args__ = (Index("ix_alert_events_target", "target", "ts"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    ts: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )
    kind: Mapped[str] = mapped_column(String(40), default="")     # вид алерта: disk, down, backup_lock
    target: Mapped[str] = mapped_column(String(255), default="")  # сервер или монитор
    section: Mapped[str] = mapped_column(String(20), default="")  # раздел панели
    grp: Mapped[str] = mapped_column(String(255), default="")     # группа объекта
    recovery: Mapped[bool] = mapped_column(Boolean, default=False)
    text: Mapped[str] = mapped_column(Text, default="")           # текст без HTML-разметки


class TgAlert(Base):
    """Алерт, ушедший в Telegram с кнопками. Кнопка несет только id этой записи (в callback_data
    влезает 64 байта): что глушить (ref + kind), куда ушли копии (чтобы дописать "взял Петя" во
    все чаты сразу) и что вернуть по "вернуть". Пишется до отправки, потому что id нужен в
    кнопках; не ушедшее повторится на следующем тике новой записью, старые чистит опрос бота."""

    __tablename__ = "tg_alerts"

    id: Mapped[int] = mapped_column(primary_key=True)
    ts: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )
    ref: Mapped[str] = mapped_column(String(255), default="")     # srv:<id> или chk:<id>[,<id>...]
    kind: Mapped[str] = mapped_column(String(40), default="")     # вид алерта
    target: Mapped[str] = mapped_column(String(255), default="")  # сервер или монитор
    section: Mapped[str] = mapped_column(String(20), default="")
    grp: Mapped[str] = mapped_column(String(255), default="")
    text: Mapped[str] = mapped_column(Text, default="")           # HTML как отправлен, для правки
    messages: Mapped[list | None] = mapped_column(JSON, nullable=True)  # [{"chat", "id"}]
    acked_by: Mapped[str] = mapped_column(String(128), default="")
    acked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    muted: Mapped[str] = mapped_column(String(255), default="")   # строка статуса про мьют
    undo: Mapped[dict | None] = mapped_column(JSON, nullable=True)  # как вернуть мьют
    # эскалация: сколько раз уже повторили и когда в последний раз
    esc_level: Mapped[int] = mapped_column(Integer, default=0)
    esc_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # пришел отбой: эскалировать нечего, кнопки глушения больше не нужны
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class NotificationStream(Base):
    """Observed notification transitions, independent of delivery confirmation."""

    __tablename__ = "notification_streams"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    seq: Mapped[int] = mapped_column(Integer, default=0)
    episode: Mapped[int] = mapped_column(Integer, default=0)
    phase: Mapped[str] = mapped_column(String(32), default="")
    members: Mapped[list] = mapped_column(JSON, default=list)
    level: Mapped[int] = mapped_column(Integer, default=0)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_event_id: Mapped[int | None] = mapped_column(Integer, nullable=True)


class NotificationEvent(Base):
    """Durably admitted event. Admission never implies a successful POST."""

    __tablename__ = "notification_events"
    __table_args__ = (
        UniqueConstraint("stream_key", "seq", name="uq_notification_event_seq"),
        UniqueConstraint("stream_key", "occurrence", name="uq_notification_event_occurrence"),
        # эпизод ленты: чистка (notification_store.prune) проверяет, что в нем все доставки закрыты
        Index("ix_notification_event_episode", "stream_key", "episode"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    stream_key: Mapped[str] = mapped_column(ForeignKey("notification_streams.key"), index=True)
    seq: Mapped[int] = mapped_column(Integer)
    episode: Mapped[int] = mapped_column(Integer)
    phase: Mapped[str] = mapped_column(String(32))
    level: Mapped[int] = mapped_column(Integer, default=0)
    members: Mapped[list] = mapped_column(JSON, default=list)
    occurrence: Mapped[str | None] = mapped_column(String(64), nullable=True)
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    history_recorded: Mapped[bool] = mapped_column(Boolean, default=False)
    # индекс: кнопки без связи с событием (alert_delivery._resolve_buttons) ищутся через NOT EXISTS
    tg_alert_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)


class NotificationDelivery(Base):
    """One recipient's delivery attempt and lease; credentials stay in settings."""

    __tablename__ = "notification_deliveries"
    __table_args__ = (
        UniqueConstraint("event_id", "recipient_key", name="uq_notification_delivery_recipient"),
        Index("ix_notification_delivery_due", "status", "next_attempt_at"),
        # подтвержденные, чьи последствия (история, кнопки) еще не записаны: их на каждом
        # drain ищет alert_delivery._reconcile_confirmed. Частичный индекс - единицы строк
        Index("ix_notification_delivery_effects", "id", postgresql_where=text("effects_pending"),
              sqlite_where=text("effects_pending = 1")),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    event_id: Mapped[int] = mapped_column(ForeignKey("notification_events.id"), index=True)
    recipient_key: Mapped[str] = mapped_column(String(64))
    target: Mapped[dict] = mapped_column(JSON, default=dict)
    transport_key: Mapped[str] = mapped_column(String(64), index=True)
    status: Mapped[str] = mapped_column(String(20), default="pending")
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    uncertain_count: Mapped[int] = mapped_column(Integer, default=0)
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    lease_owner: Mapped[str] = mapped_column(String(128), default="")
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    message_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    last_error: Mapped[str] = mapped_column(String(100), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    reviewed_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # confirmed, а последствия еще не записаны (target["effects_recorded"] пока нет). Колонка, а не
    # условие по JSON: по ней частичный индекс, и drain не разбирает target каждой строки
    effects_pending: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())


class NotificationTransport(Base):
    """Persistent circuit and exclusive POST lease shared by a transport."""

    __tablename__ = "notification_transports"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    failures: Mapped[int] = mapped_column(Integer, default=0)
    blocked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    lease_owner: Mapped[str] = mapped_column(String(128), default="")
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class MaintenanceWindow(Base):
    """Окно обслуживания: плановые работы, пока алерты по выбранным серверам и мониторам
    молчат; после окна - сверка, все ли вернулось (app/maint.py)."""

    __tablename__ = "maintenance_windows"

    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str] = mapped_column(String(200))
    server_ids: Mapped[list | None] = mapped_column(JSON, nullable=True)
    check_ids: Mapped[list | None] = mapped_column(JSON, nullable=True)
    # разовое окно - с и по; повторяющееся - то же время и длительность каждый день или по дням
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    ends_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    repeat: Mapped[str] = mapped_column(String(10), default="")  # "" | daily | weekly
    weekdays: Mapped[list | None] = mapped_column(JSON, nullable=True)  # 0 = понедельник
    verify: Mapped[bool] = mapped_column(Boolean, default=True)  # сверка после окна
    note: Mapped[str] = mapped_column(Text, default="")
    created_by: Mapped[str] = mapped_column(String(128), default="")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    # конец вхождения, по которому сверка уже была
    verified_end: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ServerEvent(Base):
    """Хронология сервера (app/timeline.py): что на нем поменялось, чего больше нигде не видно -
    контейнеры, перезагрузки, пакеты и ядро, версии, порты. Отдельной таблицей, а не JSON в
    servers: строку сервера панель читает каждый тик, а лента у ноды с деплоями длинная."""

    __tablename__ = "server_events"
    __table_args__ = (Index("ix_server_events_server_ts", "server_id", "ts"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    server_id: Mapped[int] = mapped_column(Integer)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    cat: Mapped[str] = mapped_column(String(12), default="")    # deploy | crash | state | system | ports
    kind: Mapped[str] = mapped_column(String(16), default="")   # image, restart, reboot, packages...
    obj: Mapped[str] = mapped_column(String(255), default="")   # контейнер, порт; у системных пусто
    text: Mapped[str] = mapped_column(Text, default="")
    n: Mapped[int] = mapped_column(Integer, default=1)          # падения подряд сливаются в одно
    # подробности, если они есть: у прогона apt - список пакетов с версиями
    data: Mapped[list | dict | None] = mapped_column(JSON, nullable=True)


class TimelineState(Base):
    """Прошлый снимок сервера для хронологии и изменения, которые еще ждут подтверждения."""

    __tablename__ = "timeline_state"

    server_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    state: Mapped[dict | None] = mapped_column(JSON, nullable=True)


class ServerPackages(Base):
    """Установленные пакеты сервера (агент 2.28, app/packages.py): список целиком и куски,
    которые еще собираются. Отдельно от servers по той же причине, что и хронология."""

    __tablename__ = "server_packages"

    server_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    mgr: Mapped[str] = mapped_column(String(8), default="")       # dpkg | rpm | apk
    hash: Mapped[str] = mapped_column(String(32), default="")
    n: Mapped[int] = mapped_column(Integer, default=0)
    items: Mapped[list | None] = mapped_column(JSON, nullable=True)  # [[имя, версия], ...]
    ts: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    pending: Mapped[dict | None] = mapped_column(JSON, nullable=True)  # {h, parts, mgr, got: {номер: items}}
    # докуда журнал установок уже разобран: время последней строки и строки с этим временем
    ev_ts: Mapped[int] = mapped_column(BigInteger, default=0)
    ev_keys: Mapped[list | None] = mapped_column(JSON, nullable=True)


class VulnFeed(Base):
    """База важных уязвимостей релиза Ubuntu (app/vulns.py): уже отобранное из OVAL Canonical и
    каталога CISA KEV. Обновляется раз в сутки, при ошибке остаются вчерашние данные."""

    __tablename__ = "vuln_feeds"

    release: Mapped[str] = mapped_column(String(16), primary_key=True)  # noble, jammy, ...
    data: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    gen: Mapped[str] = mapped_column(String(40), default="")   # когда Canonical собрал базу
    ts: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)  # когда скачали
    tried: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    err: Mapped[str] = mapped_column(String(300), default="")
