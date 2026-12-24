"""Свои бэкапы ноды: заданные без панели cron-задания, systemd-таймеры и скрипты с метриками.

Сервер обычно приходит в панель уже со своими бэкапами: pg_dump по крону, таймер с дампом
Neo4j, ансибл-роль, пишущая метрики для node_exporter. Переделывать их под панель незачем,
поэтому панель за ними только СЛЕДИТ. Находит их root-helper (backup-setup, custom-scan) и
кладёт в отчёт агента блок extras["custom-backups"] — без командных строк и тел скриптов,
только имена, расписания, времена, размеры, пути и имена контейнеров. Здесь из этого
получается статус: работает, упал, давно не отрабатывал, не понять.
"""

import re
from datetime import datetime, timedelta, timezone
from functools import lru_cache

from app import tg_fmt, unobserved
from app.schemas import CustomBackupDb, CustomBackupOut

EXTRA_KEY = "custom-backups"

# Самый редкий разумный бэкап — ежемесячный; реже этого расписанию не верим.
_MAX_INTERVAL = 31 * 86400
_DAY = 86400


# Сведения helper'а устарели: он обновляет их раз в 5 минут, и три часа тишины значат, что
# он больше не запускается. Судить по застывшему снимку нельзя — через двое суток он дал бы
# «нет свежего бэкапа» по заданиям, которые на самом деле исправно работают.
_SCAN_STALE = 3 * 3600


def _block(server) -> dict:
    rep = getattr(server, "last_report", None) or {}
    block = ((rep.get("extras") or {}).get(EXTRA_KEY)) or {}
    return block if isinstance(block, dict) else {}


def silent(rep: dict, now: datetime) -> bool:
    """Блока нет или он застыл: о прежних заданиях ничего не известно."""
    b = (rep.get("extras") or {}).get(EXTRA_KEY)
    return not isinstance(b, dict) or now.timestamp() - int(b.get("ts") or 0) > _SCAN_STALE


# Файл-флаг для правил Prometheus, а не бэкап: restic_backup_monitoring_disabled.prom кладут, чтобы
# заглушить алерты restic на хосте. helper видит в имени "backup" и отдает его заданием без статуса,
# и в разделе висит вечное "не понять"
_FLAG_RE = re.compile(r"monitoring_disabled|alerts?_(silence|disabled)|silence")


def _is_flag(job: dict) -> bool:
    return job.get("kind") == "metrics" and bool(_FLAG_RE.search(str(job.get("name") or "").lower()))


# Обновлялка, а не бэкап: gitlab-autoupgrade перед каждым шагом делает gitlab-backup и rsync-снимок
# для своего отката, helper видел в теле rsync и отдавал ее своим бэкапом. Запускается она, когда
# есть что обновлять, и следить за ней как за бэкапом незачем. Решает имя: update/upgrade и ни слова
# про бэкап. helper с 0.41 таких не отдает, здесь - для нод со старым helper'ом и только по таймерам:
# у крона сюда доходит одно имя скрипта, а слово про бэкап бывает в аргументах
# ("v-update-sys-queue backup" у HestiaCP - очередь бэкапов), командную строку видит только helper
_UPDATER_RE = re.compile(r"upgrade|update|unattended")
_BACKUP_WORD_RE = re.compile(r"backup|dump|bkp|snapshot")
# Автодеплой - то же самое: тянет новые образы, перед миграциями снимает pg_dump для своего отката
# и перезапускает сервисы. Образ еще не собрали, docker pull упал - приходило "Упал свой бэкап
# app-deploy". helper с 0.56 таких не отдает. deploy/rollout ищем только в имени таймера, юнита и
# файла скрипта: не в каталогах (/home/deploy - обычный дом настоящего скрипта бэкапа) и не в
# описании (systemd-run кладет туда команду, а свободный текст пишет "before the deploy window")
_DEPLOY_RE = re.compile(r"deploy|rollout")
# Инструмент бэкапа в любом имени оставляет похожее на деплой задание бэкапом (pgbackrest-deploy).
# Не для обновлялок: restic-update обновляет сам restic. Не rsync: rsync-deploy выкладывает код
_KEEP_TOOL_RE = re.compile(r"restic|borg|rclone|duplicity|kopia|pgbackrest|barman|wal-g|walg|xtrabackup|mariabackup")


def _own_copy_only(job: dict) -> bool:
    """Обновлялка или деплойщик: копию делает только для своего отката, это не свой бэкап. То же
    правило, что cb_own_copy_only в helper'е backup-setup"""
    if job.get("kind") != "systemd":
        return False
    text = " ".join(str(job.get(k) or "") for k in ("name", "desc", "unit", "script")).lower()
    if _BACKUP_WORD_RE.search(text):
        return False
    if _UPDATER_RE.search(text):
        return True
    if _KEEP_TOOL_RE.search(text):
        return False
    script = str(job.get("script") or "").rsplit("/", 1)[-1]
    return bool(_DEPLOY_RE.search(" ".join((str(job.get("name") or ""), str(job.get("unit") or ""), script)).lower()))


def _jobs(server) -> list[dict]:
    jobs = _block(server).get("jobs")
    return [j for j in (jobs or []) if isinstance(j, dict) and j.get("id")]


def jobs_of(server) -> list[dict]:
    return [j for j in _jobs(server) if not _is_flag(j) and not _own_copy_only(j)]


def helper_version(server) -> str:
    """Версия helper'а backup-setup из отчета агента ("" - агент ее не прислал)"""
    rep = getattr(server, "last_report", None) or {}
    return str((rep.get("setup_versions") or {}).get("backup-setup") or "")


def _vt(v: str) -> tuple[int, ...]:
    return tuple(int(x) for x in re.findall(r"\d+", v)[:3])


# helper бросает задания сверх CUSTOM_MAX_JOBS: в полном списке пропавшее могло просто не уместиться
_HELPER_MAX_JOBS = 40
DEPLOY_HELPER = (0, 56)  # backup-setup, с которой автодеплой не отдается своим бэкапом


def gone(server, now: datetime, who: list[str] | None, ver_then: str | None) -> bool:
    """Задания, о которых был алерт, перестали считаться своими бэкапами - ничего не починилось, и
    отбой "снова отрабатывают" был бы неправдой. Каждое из них:
    (а) есть в отчете, но правило выше его отсекает (старый helper еще отдает автодеплой), или
    (б) пропало из свежего полного отчета, а helper с открытия алерта перешел через версию с правилом
    (был старше 0.56, стал 0.56 и новее).
    ver_then - версия при открытии алерта; None - алерт открыт панелью до этого правила и версия при
    открытии неизвестна (панель записывает ее, пока helper старше правила, см. before_rule). Застывший
    или пустой блок, полный список, пропажа при той же версии или после 0.56 (скан не увидел юниты,
    скрипт удалили) - обычный отбой"""
    block = _block(server)
    raw = _jobs(server)
    if not who or not raw or now.timestamp() - int(block.get("ts") or 0) > _SCAN_STALE:
        return False
    by_name = {str(j.get("name") or "")[:200]: j for j in raw}
    ver_now = helper_version(server)
    crossed = bool(ver_now) and len(raw) < _HELPER_MAX_JOBS and _vt(ver_now) >= DEPLOY_HELPER and (
        ver_then is None or (bool(ver_then) and before_rule(ver_then)))
    for name in who:
        job = by_name.get(name)
        if job is None and not crossed:
            return False
        if job is not None and not _own_copy_only(job):
            return False
    return True


def before_rule(ver: str) -> bool:
    """helper этой версии еще отдает автодеплой своим бэкапом"""
    return _vt(ver) < DEPLOY_HELPER


def problem_names(server, now: datetime) -> list[str]:
    """Имена заданий, требующих внимания (о ком алерт), - из самих заданий, а не из текста проблемы"""
    return sorted({v.name for v in views(server, now) if v.status in _PROBLEM})


_DOW_NAMES = {"sun": 0, "mon": 1, "tue": 2, "wed": 3, "thu": 4, "fri": 5, "sat": 6}
_MON_NAMES = {"jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6, "jul": 7, "aug": 8,
              "sep": 9, "oct": 10, "nov": 11, "dec": 12}
# поля cron по порядку: минута, час, число, месяц, день недели (7 - тоже воскресенье)
_CRON_FIELDS = ((0, 59, {}), (0, 23, {}), (1, 31, {}), (1, 12, _MON_NAMES), (0, 7, _DOW_NAMES))
_CRON_MACROS = {"@hourly": "0 * * * *", "@daily": "0 0 * * *", "@midnight": "0 0 * * *",
                "@weekly": "0 0 * * 0", "@monthly": "0 0 1 * *", "@yearly": "0 0 1 1 *",
                "@annually": "0 0 1 1 *"}
_GO_DUR = re.compile(r"(\d+(?:\.\d+)?)(ns|us|µs|ms|s|m|h)", re.ASCII)
_GO_UNIT = {"ns": 1e-9, "us": 1e-6, "µs": 1e-6, "ms": 1e-3, "s": 1, "m": 60, "h": 3600}
# Календарь, по которому ищем самый длинный перерыв между днями запуска: 9 лет с тремя
# високосными, чтобы и "раз в квартал", и 29 февраля нашли следующий запуск
_CAL_FROM, _CAL_DAYS = datetime(2024, 1, 1).date(), 9 * 366


def _cron_field(v: str, lo: int, hi: int, names: dict) -> set[int] | None:
    """Значения поля cron: списки, диапазоны и шаги (*/15,45; 9-17/2; 5/10; mon,thu). None -
    поле не разобрать. Диапазон с переходом через конец (fri-mon) cron не понимает."""
    def num(x: str) -> int | None:
        x = x.strip().lower()
        n = int(x) if x.isascii() and x.isdigit() else names.get(x[:3]) if len(x) >= 3 else None
        return n if n is not None and lo <= n <= hi else None

    out: set[int] = set()
    for part in v.split(","):
        rng, slash, st = part.partition("/")
        if slash and not (st.isascii() and st.isdigit() and int(st) > 0):
            return None
        step = int(st) if slash else 1
        if rng in ("*", "?"):
            a, b = lo, hi
        elif "-" in rng:
            x, y = rng.split("-", 1)
            a, b = num(x), num(y)
        else:
            a = num(rng)
            b = hi if slash else a  # "5/10" - с 5-й до конца с шагом 10
        if a is None or b is None or b < a:
            return None
        out.update(range(a, b + 1, step))
    return out or None


def _day_gap(dom: frozenset, mon: frozenset, dow: frozenset, any_day: bool) -> int | None:
    """Самый длинный перерыв между днями запуска, в днях (None - не запускается никогда). Число и
    день недели вместе (оба не "*") - как в cron: подходит любой из двух (any_day)."""
    days, d = [], _CAL_FROM
    for i in range(_CAL_DAYS):
        if d.month in mon:
            a, b = d.day in dom, d.isoweekday() % 7 in dow
            if (a or b) if any_day else (a and b):
                days.append(i)
        d += timedelta(days=1)
    if len(days) < 2:
        return None
    return max(y - x for x, y in zip(days, days[1:]))


def cron_interval(sched) -> int:
    """Оценка интервала cron-расписания в секундах: самый длинный перерыв между запусками.
    5 полей (списки, диапазоны, шаги, имена месяцев и дней, поле месяца), макросы @daily..@yearly
    и @every из CronJob Kubernetes. Общая для своих бэкапов и CronJob кластера (kube_cron.interval).
    Расписание приходит из отчета агента: что не разобрать - сутки, а не исключение. Раньше
    "*/15,45 * * * *" ронял int() в kube_cron, и collector пропускал все алерты сервера.
    Перерыв в несколько дней считается в целых днях: задание по будням хоть каждый час молчит
    с пятницы до понедельника, это 3 дня."""
    s = " ".join(str(sched or "").split())
    return _DAY if len(s) > 200 else _cron_interval(s)


def _star(v: str) -> bool:
    # Как в системном cron (Vixie, cronie - там идут свои бэкапы): поле, начатое со звездочки
    # (*, */2, ?), не включает правило ИЛИ для числа и дня недели - тогда нужны оба. robfig/cron v3
    # (CronJob Kubernetes) звездочкой считает только шаг 1: у "*/2" числа с днем недели там ИЛИ.
    # Для CronJob это лишь реже ожидаемые запуски - тревога позже, но не ложная
    return v.startswith(("*", "?"))


@lru_cache(maxsize=512)
def _cron_parse(s: str) -> tuple | None:
    """Разобранное расписание: (минуты суток по порядку, числа, месяцы, дни недели 0-6, ИЛИ для
    числа и дня недели, сами поля). None - не 5 полей или поле не разобрать; @every - ("every", сек)."""
    # CronJob до Kubernetes 1.27 держал часовой пояс прямо в расписании
    if s.startswith(("CRON_TZ=", "TZ=")):
        s = s.partition(" ")[2]
    s = _CRON_MACROS.get(s.lower(), s)
    if s.lower().startswith("@every "):
        dur = s[7:].strip()
        parts = _GO_DUR.findall(dur)
        if not parts or "".join(n + u for n, u in parts) != dur:
            return None
        return ("every", max(int(sum(float(n) * _GO_UNIT[u] for n, u in parts)), 1))
    p = s.split()
    if len(p) != 5:
        return None
    minute, hour, dom, mon, dow = (_cron_field(v, *f) for v, f in zip(p, _CRON_FIELDS))
    if minute is None or hour is None or dom is None or mon is None or dow is None:
        return None
    times = tuple(sorted(h * 60 + m for h in hour for m in minute))
    any_day = not _star(p[2]) and not _star(p[4])
    return (times, frozenset(dom), frozenset(mon), frozenset(d % 7 for d in dow), any_day, tuple(p))


@lru_cache(maxsize=512)  # разбор календаря - тысячи дней, а расписаний на панели немного
def _cron_interval(s: str) -> int:
    c = _cron_parse(s)
    if c is not None and c[0] == "every":
        return c[1]
    if c is None:
        p = s.split()
        # дни недели не разобрать (fri-mon) - как раньше, раз в неделю; остальное - сутки
        if len(p) == 5 and all(_cron_field(v, *f) is not None for v, f in zip(p[:4], _CRON_FIELDS)):
            return 7 * _DAY
        return _DAY
    times, dom, mon, dow, any_day, p = c
    # Дни решают раньше всего: задание по средам и субботам молчит до 4 дней, сколько бы раз
    # в день оно ни шло. Каждый день (перерыв 1) - решает время внутри суток
    if p[2] in ("*", "?") and p[3] in ("*", "?"):
        ds = sorted(dow)
        gap = max([y - x for x, y in zip(ds, ds[1:])] + [ds[0] + 7 - ds[-1]])
    else:
        gap = _day_gap(dom, mon, dow, any_day)
        if gap is None:
            return 366 * _DAY  # 31 февраля: запусков нет вовсе
    if gap >= 2:
        return gap * _DAY
    t = times
    return max([y - x for x, y in zip(t, t[1:])] + [t[0] + 1440 - t[-1]]) * 60


def _fires_day(c: tuple, d) -> bool:
    _times, dom, mon, dow, any_day, _p = c
    if d.month not in mon:
        return False
    a, b = d.day in dom, d.isoweekday() % 7 in dow
    return (a or b) if any_day else (a and b)


# Сколько дней назад искать запуски: годовое расписание находится, 29 февраля - уже нет (тогда
# судят по интервалу)
_FIRES_BACK_DAYS = 400


def _last_fires(c: tuple, t: float, n: int, offset: int) -> list[float]:
    """n последних запусков не позже t (unix, по убыванию), если расписание идет по часам пояса
    со сдвигом offset секунд от UTC. Пусто - за _FIRES_BACK_DAYS запусков не нашлось."""
    local = datetime.fromtimestamp(t + offset, timezone.utc)
    day, now_min = local.date(), local.hour * 60 + local.minute
    out: list[float] = []
    for i in range(_FIRES_BACK_DAYS):
        d = day - timedelta(days=i)
        if _fires_day(c, d):
            base = datetime(d.year, d.month, d.day, tzinfo=timezone.utc).timestamp() - offset
            for m in reversed(c[0]):
                if i == 0 and m > now_min:
                    continue
                out.append(base + m * 60)
                if len(out) == n:
                    return out
    return []


def _fires_at(c: tuple, ts: float, offset: int) -> bool:
    local = datetime.fromtimestamp(ts + offset, timezone.utc)
    return _fires_day(c, local.date()) and (local.hour * 60 + local.minute) in c[0]


# Часовой пояс CronJob панели неизвестен (spec.timeZone агент не шлет, контроллер обычно в UTC):
# сдвиги от -12 до +14 часов через полчаса. Какие из них возможны, видно по последнему запуску
_OFFSETS = tuple(range(-12 * 3600, 14 * 3600 + 1, 1800))


def missed_runs(sched, last_run: float, ran: float, nowts: float) -> bool | None:
    """По расписанию после ran прошло уже два запуска (один пропуск cron простителен). last_run -
    время последнего запуска по расписанию (lastScheduleTime): по нему видно, в каком поясе идет
    CronJob. None - расписание не разобрать или запусков не найти: судить по интервалу.
    В отличие от cron_interval ("самый длинный перерыв") здесь видно, когда задание ДОЛЖНО идти:
    по будням каждые 10 минут - тревога в среду через полчаса, а в субботу ее нет вовсе.
    Пояс неизвестен, и из возможных берется самый поздний срок: после выходных или ночного окна
    тревога может прийти на полсуток позже (последний запуск в пятницу 23:50 UTC укладывается и в
    пояс -12 ч, где понедельник начнется только в 12:00 UTC). Поздняя тревога лучше ложной."""
    s = " ".join(str(sched or "").split())
    if len(s) > 200:
        return None
    try:
        fire = _second_last_fire(s, int(last_run or 0), int(nowts // 60))
    except (OverflowError, OSError, ValueError):  # время из отчета вне календаря
        return None
    if fire is None:
        return None
    # и не меньше двух обычных перерывов (между двумя последними запусками): у ежедневного - 2 суток,
    # как раньше, хоть успех и был не в час запуска
    second, gap = fire
    return ran < second - 59 and nowts - ran > 2 * gap


@lru_cache(maxsize=2048)  # разбор идет каждый тик и из карточки: раз в минуту на CronJob
def _second_last_fire(s: str, last_run: int, minute: int) -> tuple[float, float] | None:
    c = _cron_parse(s)
    if c is None or c[0] == "every":
        return None
    nowts = minute * 60 + 59
    offs = [o for o in _OFFSETS if last_run and _fires_at(c, last_run, o)] or _OFFSETS
    worst = None
    for o in offs:
        fires = _last_fires(c, nowts, 2, o)
        if len(fires) < 2:
            return None
        # из всех возможных поясов - самый поздний срок тревоги: ложная тревога хуже поздней
        if worst is None or fires[1] < worst[0]:
            worst = (fires[1], fires[0] - fires[1])
    return worst


def calendar_interval(cal: str) -> int:
    """Грубая оценка интервала systemd OnCalendar."""
    c = (cal or "").strip().lower()
    named = {"minutely": 60, "hourly": 3600, "daily": _DAY, "weekly": 7 * _DAY,
             "monthly": 28 * _DAY, "quarterly": 90 * _DAY, "yearly": 365 * _DAY,
             "annually": 365 * _DAY}
    if c in named:
        return named[c]
    if not c:
        return _DAY
    parts = c.split()
    # "Mon *-*-* 03:00:00" / "Mon..Fri ..." — день недели в начале
    if parts and parts[0][:3] in ("mon", "tue", "wed", "thu", "fri", "sat", "sun"):
        return 7 * _DAY if "," not in parts[0] and ".." not in parts[0] else _DAY
    tm = parts[-1] if ":" in parts[-1] else ""
    date = parts[0] if len(parts) > 1 or "-" in parts[0] else "*-*-*"
    hh = tm.split(":")[0] if tm else ""
    if hh in ("*",) or hh.startswith("*/"):
        return 3600
    if "," in hh:
        return max(_DAY // (hh.count(",") + 1), 3600)
    d = date.split("-")
    if len(d) == 3 and d[2] not in ("*",) and not d[2].startswith("*/"):
        return 28 * _DAY
    return _DAY


def _interval(job: dict) -> int:
    kind = job.get("kind")
    if kind == "systemd":
        nxt, prev = int(job.get("next_ts") or 0), int(job.get("prev_ts") or 0)
        if nxt > prev > 0:
            return min(max(nxt - prev, 3600), _MAX_INTERVAL)
        return min(calendar_interval(job.get("schedule") or ""), _MAX_INTERVAL)
    if kind == "cron":
        return min(cron_interval(job.get("schedule") or ""), _MAX_INTERVAL)
    return _DAY  # одни метрики без расписания: считаем ежедневным


def stale_after(job: dict) -> int:
    """Когда молчание — уже проблема: два интервала расписания, но не меньше двух часов.
    Ежедневный бэкап имеет право не отработать одну ночь (перезагрузка, окно обслуживания),
    а вот второй пропуск подряд — это уже поломка, а не случайность."""
    return max(_interval(job) * 2, 2 * 3600)


def _ago(seconds: float) -> str:
    if seconds < 2 * 3600:
        return f"{max(int(seconds // 60), 1)} мин"
    if seconds < 2 * _DAY:
        return f"{int(seconds // 3600)} ч"
    return f"{seconds / _DAY:.1f} дн".replace(".0 ", " ")


def evaluate(job: dict, now: datetime, ignored: set[str], fresh: bool = True) -> CustomBackupOut:
    nowts = now.timestamp()
    ok = int(job.get("ok") if job.get("ok") is not None else -1)
    ok_ts = int(job.get("ok_ts") or 0)
    run_ts = int(job.get("run_ts") or 0)
    after = stale_after(job)
    status, problem = "unknown", ""
    if job.get("id") in ignored:
        status = "ignored"
    elif not fresh or unobserved.lost(job) - {"desc", "script", "next_ts"}:
        pass  # снимок застыл или поле выброшено: ни «работает», ни «упал» по нему утверждать нельзя
    elif job.get("running"):
        status = "running"
    elif job.get("kind") == "systemd" and job.get("enabled") is False:
        # Таймер выключают руками: задание только ставят или его прогоны на время сняли, человек
        # об этом знает. Беда - только когда бэкап уже работал и свежего нет дольше обычного.
        # Выключенный и ни разу не запускавшийся таймер - недоделанная установка, не алерт
        last = max(ok_ts, run_ts, int(job.get("prev_ts") or 0))
        if last > 0 and nowts - last > after:
            status, problem = "disabled", f"таймер выключен, последний прогон {_ago(nowts - last)} назад"
        else:
            status = "off"
    elif ok == 0:
        fail = job.get("fail") or ""
        if fail == "state":
            status, problem = "failed", "скрипт отметил последний запуск как неудачный"
        elif fail == "state_old":
            # скрипт пишет итог после каждого прогона, а после последнего не записал ничего
            status, problem = "failed", "последний запуск не записал итог — скрипт, похоже, прервался"
        elif fail == "restic":
            status, problem = "failed", "последний запуск не сохранил снимок restic"
        else:
            res = (job.get("result") or "").strip()
            why = {"timeout": "не уложился в таймаут", "exit-code": "завершился с ошибкой",
                   "signal": "убит сигналом", "core-dump": "упал"}.get(res, "завершился с ошибкой")
            status, problem = "failed", f"последний прогон {why}"
        bad = [d.get("name") for d in (job.get("dbs") or []) if d.get("ok") == 0]
        if bad:
            problem += ": " + ", ".join(str(b) for b in bad[:5])
    elif ok_ts > 0:
        age = nowts - ok_ts
        if age > after:
            status, problem = "stale", f"нет свежего бэкапа {_ago(age)}"
        else:
            status = "ok"
    elif ok == 1:
        status = "ok"
    elif job.get("kind") == "cron" and job.get("run_src") == "journal" and run_ts > 0:
        # Итога не видно, но запуски видны по журналу cron. Тишина в журнале — это уже
        # не «не понять», а поломка: cron не запускает задание (снят, сломан, нода лежала).
        # Время записи лога так не читаем: скрипт может писать в лог только при ошибке.
        age = nowts - run_ts
        if age > after:
            status, problem = "stale", f"cron не запускал задание {_ago(age)}"
        else:
            status = "ran"
    dbs = [
        CustomBackupDb(
            name=str(d.get("name") or "")[:120], ok=int(d.get("ok") if d.get("ok") is not None else -1),
            ts=int(d.get("ts") or 0), size_bytes=int(d.get("size_bytes") or 0),
        )
        for d in (job.get("dbs") or [])[:30] if isinstance(d, dict)
    ]
    return CustomBackupOut(
        id=str(job.get("id"))[:120],
        kind=str(job.get("kind") or "")[:16],
        name=str(job.get("name") or "")[:200],
        desc=str(job.get("desc") or "")[:200],
        schedule=str(job.get("schedule") or "")[:120],
        engines=[str(e)[:40] for e in (job.get("engines") or [])][:8],
        files=bool(job.get("files")),
        containers=[str(c)[:120] for c in (job.get("containers") or [])][:8],
        status=status,
        problem=problem,
        ok_ts=ok_ts,
        run_ts=run_ts,
        next_ts=int(job.get("next_ts") or 0),
        size_bytes=int(job.get("size_bytes") or 0),
        duration_sec=int(job.get("duration_sec") or 0),
        dir=str(job.get("dir") or "")[:300],
        log=str(job.get("log") or "")[:300],
        script=str(job.get("script") or "")[:300],
        unit=str(job.get("unit") or "")[:200],
        result=str(job.get("result") or "")[:40],
        metrics=str(job.get("metrics") or "")[:300],
        run_src=str(job.get("run_src") or "")[:16],
        state=str(job.get("state") or "")[:300],
        evidence=str(job.get("evidence") or "")[:16],
        fail=str(job.get("fail") or "")[:16],
        dbs=dbs,
        stale_after=after,
        ignored=status == "ignored",
        scan_stale=not fresh,
    )


_last_views: tuple | None = None  # (отчет, скрытые задания, момент, итог)


def views(server, now: datetime) -> list[CustomBackupOut]:
    """Свои бэкапы ноды с оценкой. Последний итог помним: карточка спрашивает его на каждую СУБД
    ноды с тем же now, и на ноде с десятком баз и заданий это была половина времени списка."""
    global _last_views
    hidden = getattr(server, "custom_backup_ignored", None) or []
    block, last = _block(server), _last_views
    if last is not None and last[0] is block and last[1] == hidden and last[2] == now:
        return list(last[3])
    ignored = set(hidden)
    fresh = now.timestamp() - int(block.get("ts") or 0) <= _SCAN_STALE
    out = [evaluate(j, now, ignored, fresh) for j in jobs_of(server)]
    if block:
        _last_views = (block, list(hidden), now, out)
    return list(out)


_PROBLEM = ("failed", "stale", "disabled")


def problems(server, now: datetime) -> list[str]:
    """«имя (что не так)» по заданиям, требующим внимания. Для алерта и главной."""
    return sorted(
        f"{v.name} ({v.problem})" for v in views(server, now) if v.status in _PROBLEM
    )


# ---- короткий алерт в Telegram (формат A, app/tg_fmt.py) ----
# "Упал свой бэкап files-sync": что и какое задание, конкретика только если она есть (таймаут, базы)

_AGO = re.compile(r"(\d+(?:\.\d+)?) (мин|ч|дн)")
_AGO_S = {"мин": 60, "ч": 3600, "дн": _DAY}


def _ago_back(text: str) -> str:
    """"нет свежего бэкапа 2.5 дн" -> "2 дня" (как пишет tg_fmt.dur)"""
    m = _AGO.search(text)
    return tg_fmt.dur(float(m.group(1)) * _AGO_S[m.group(2)]) if m else ""


def _parse(item: str) -> tuple[str, str]:
    """Строка problems() "имя (что не так)" -> (имя, что не так)"""
    m = re.match(r"^(.*) \((.*)\)$", str(item), re.S)
    return (m.group(1), m.group(2)) if m else (str(item), "")


def _short_one(item: str) -> tuple[str, list[str]]:
    """Строка problems() -> (что случилось, конкретика)"""
    name, problem = _parse(item)
    problem, _, bad = problem.partition(": ")
    facts = [tg_fmt.fact("Базы", tg_fmt.names(bad.split(", ")))] if bad else []
    if problem.startswith("таймер выключен"):
        ago = _ago_back(problem)
        return f"Свой бэкап {name} не запускается", [f"таймер выключен, последний прогон {ago} назад" if ago else "таймер выключен"]
    if problem.startswith("нет свежего бэкапа"):
        ago = _ago_back(problem)
        return f"Свой бэкап {name} давно не отрабатывал", [f"последний успешный {ago} назад"] if ago else []
    if problem.startswith("cron не запускал"):
        ago = _ago_back(problem)
        return f"Cron не запускает свой бэкап {name}", [f"последний запуск {ago} назад"] if ago else []
    detail = {"не уложился в таймаут": "не уложился в таймаут", "убит сигналом": "убит сигналом",
              "не записал итог": "прервался, итог не записан", "не сохранил снимок restic": "снимок restic не сохранен"}
    why = next((v for k, v in detail.items() if k in problem), "")
    return f"Упал свой бэкап {name}", ([why] if why else []) + facts


def tg_short(own: list[str]) -> tuple[str, list[str]] | None:
    """Короткий алерт по problems() (строки "имя (что не так)"): что - про первое задание, остальные
    именами"""
    if not own:
        return None
    what, facts = _short_one(own[0])
    rest = [_parse(x)[0] for x in own[1:]]
    if rest:
        facts = facts[:1] + [tg_fmt.fact("Еще", tg_fmt.names(rest))]
    return what, facts


def has_file_backup(server, now: datetime) -> bool:
    """Есть ли свой файловый бэкап ноды (restic/borg/rsync…): тогда «бэкап не настроен»
    неправда. Дамп одной базы бэкапом всей ноды не считается."""
    return any(v.files and v.status != "ignored" for v in views(server, now))


def label(v: CustomBackupOut) -> str:
    where = {"cron": "cron", "systemd": "таймер", "metrics": "метрики"}.get(v.kind, v.kind)
    return f"{v.name} ({where}{f' {v.schedule}' if v.schedule else ''})"


# Каталоги, по которым задание к compose-проекту не привязываем: в них живет что угодно, и скрипт
# из /root/bin оказался бы "внутри" проекта, развернутого прямо в /root
_GENERIC_DIRS = {"/", "/root", "/home", "/opt", "/srv", "/app", "/apps", "/data", "/var", "/var/lib",
                 "/var/www", "/usr", "/usr/local", "/etc", "/tmp", "/mnt", "/media", "/docker"}
_HOME_RE = re.compile(r"^/home/[^/]+$")


def _norm_dir(path) -> str:
    p = str(path or "").strip()
    return p.rstrip("/") or ("/" if p.startswith("/") else "")


def _compose_dirs(server) -> dict[str, str]:
    """Контейнер -> каталог его compose-проекта (метка com.docker.compose.project.working_dir)."""
    out: dict[str, str] = {}
    for c in (((getattr(server, "last_report", None) or {}).get("docker") or {}).get("containers") or []):
        comp = c.get("compose") if isinstance(c, dict) else None
        d = _norm_dir((comp or {}).get("dir") if isinstance(comp, dict) else "")
        if d.startswith("/") and c.get("name"):
            out[str(c["name"])] = d
    return out


def _under(path: str, base: str) -> bool:
    return path == base or path.startswith(base + "/")


def _job_projects(job: dict, projects) -> set[str]:
    """Каталоги compose-проектов, на которые указывают пути задания: его скрипт, рабочий каталог,
    cd и compose -f (helper backup-setup 0.61, поле workdirs). Каждый путь относим к самому
    глубокому каталогу проекта: у вложенных /srv/app и /srv/app/crm скрипт из /srv/app/crm/ops -
    это crm, а не app. Пути вне проектов не считаются."""
    paths = [str(job.get("script") or "")]
    paths += [w for w in (job.get("workdirs") or []) if isinstance(w, str)]
    hit: set[str] = set()
    for raw in paths:
        p = _norm_dir(raw)
        if not p.startswith("/"):
            continue
        best = max((d for d in projects if _under(p, d)), key=len, default="")
        if best:
            hit.add(best)
    return hit


def db_cover(server, now: datetime, engine: str, instance: str, instances: int,
             peers: list[str] | tuple[str, ...] = ()):
    """Задание, которое бэкапит этот экземпляр СУБД, или None.

    Экземпляр — имя контейнера (пусто — нативная установка или под). Засчитываем, если
    задание явно ссылается на этот контейнер (по имени или меткой "# kervax-backup-of:");
    без ссылок — когда такой базы на ноде ровно одна. Иначе дамп одной postgres закрывал бы
    находку по второй — ровно та ошибка, из-за которой раньше молча пропадали из аудита
    непокрытые базы.

    Задание без ссылок, а баз несколько: имя контейнера скрипт часто собирает на ходу
    (docker exec "$DB", DB=${COMPOSE_PROJECT_NAME}-db-1). Тогда привязываем по compose-проекту,
    и только однозначно: все пути задания, что попадают в проекты этого движка (каждый - в самый
    глубокий), указывают ровно на один проект, в нем эта база одна среди peers — всех экземпляров
    движка на ноде, — и его каталог не общий вроде /root, /opt. Задание, которое указывает на
    compose-проект этого движка, нативную установку (экземпляр "") не закрывает. Ложное
    «закрыто» хуже лишней находки."""
    dirs = _compose_dirs(server)
    projects: dict[str, list[str]] = {}
    for p in dict.fromkeys([*peers, instance]):
        if p and dirs.get(p):
            projects.setdefault(dirs[p], []).append(p)

    def own_dir(d: str) -> bool:  # каталог проекта, а не общий вроде /root, /opt, /home/<user>
        return d not in _GENERIC_DIRS and not _HOME_RE.match(d)

    mine = dirs.get(instance, "") if instance else ""
    tied = bool(mine and instances > 1 and own_dir(mine) and projects.get(mine) == [instance])
    # для нативной базы проекты в общих каталогах не в счет: compose-проект прямо в /root не
    # мешает /root/pg-backup.sh закрывать нативную postgres, как было до привязки по каталогам
    own_projects = {d: v for d, v in projects.items() if own_dir(d)}
    raw = {str(j.get("id"))[:120]: j for j in jobs_of(server)}  # id вида как в views()
    for v in views(server, now):
        if v.status == "ignored" or engine not in v.engines:
            continue
        if instance and instance in v.containers:
            return v
        if v.containers:
            continue
        job = raw.get(v.id) or {}
        if not instance:
            if not _job_projects(job, own_projects):  # указывает на compose-проект - не нативная база
                return v
            continue
        hit = _job_projects(job, projects)
        if instances == 1:
            return v
        if tied and hit == {mine}:
            return v
    return None
