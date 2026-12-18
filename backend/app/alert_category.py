"""Категории алертов сервера: сервисные и devops. И заглушка "сервисные алерты молчат" на сервер.

Повод: на сервере долго идут работы с базой или приложением (миграция, транзакция висит, 500-е), и
алерты про поды, базу и 5xx сыплются пачками. Глушить сервер целиком (снуз) нельзя: тогда молчат и
недоступность, CPU, память, диски. Заглушка сервисных алертов глушит только СЕРВИСНЫЕ виды, DEVOPS -
как обычно.

Сервисные (SERVICE) - то, что про приложения на сервере: поды и Job, Flux, контейнеры, юниты и
службы, воркеры, очереди, кроны, ошибки в логах и 5xx, базы, php-fpm, LLM, пропавший порт сервиса,
утечки и лимиты памяти процессов. Кроме юнитов инфраструктуры (INFRA_UNITS: docker, containerd, kubelet,
k3s, rke2, crio, sshd): упал такой - алерт по юнитам идет как обычно. Все остальное - devops: недоступность, ресурсы самой машины, OOM
ядра, диски и железо, сеть и время, ноды и сроки кластера, бэкапы (и дампы баз), безопасность,
обновления, сертификаты. Новый вид, которого нет в SERVICE, - devops: молча он не замолчит.

Заглушка ведет себя как снуз этих видов (alert_snoozes): новое не пишется и не шлется, стало легче -
уровень молча вниз, объявленное до заглушки и ушедшее - отбой как обычно (как у снуза: чтобы не
висел открытым). Заглушку сняли или вышел срок - то, что все еще сломано, придет алертом.

Хранение - Server.services_mute: {"until": ISO или None (бессрочно), "by": кто, "at": когда}.
None - заглушки нет. Истекшая запись не действует, ее никто не чистит: view ее не показывает."""

from datetime import datetime, timedelta, timezone

# Сервисные виды серверных алертов (settings_store.SERVER_ALERT_KINDS). Тест сверяет, что все они
# есть в справочнике, и что виды приложений сервера разработки (dev_mode.APP) - сервисные
SERVICE = frozenset({
    # Kubernetes: рабочие нагрузки и доставка (ноды и сроки кластера - devops)
    "kube_pod", "kube_restarts", "kube_job", "kube_cron", "flux_down", "flux_stale",
    # Docker: контейнеры приложений (docker_risk, docker_sock - безопасность, devops)
    "docker_down", "docker_loop", "docker_restarts",
    # память и CPU процессов приложений: утечка, уперся в свой лимит, крутится в пустом цикле
    # (CPU, RAM, OOM самой машины - devops)
    "mem_leak", "mem_limit", "cpu_spin",
    # веб и логи: доля 5xx, конфиг веб-сервера, всплеск ошибок в логах, LLM и Qdrant
    "web_5xx", "web_config", "log_errors", "llm", "qdrant",
    # базы: долгие транзакции, блокировки, реплики, VACUUM, коннекты (дампы - бэкапы, devops)
    "db_health", "db_conn",
    # службы приложений: юниты и службы Windows, воркеры, очереди, кроны, php-fpm, пропавший порт
    "units", "unit_loop", "windows_service", "workers", "queue", "queue_stuck", "queue_failed",
    "cron_stuck", "fpm", "listen_gone",
})

# Юниты systemd, без которых на сервере нет контейнеров, кластера или входа по SSH: их падение - devops,
# под заглушкой они алертят (вид units и unit_loop - по остальным юнитам сервисный). Docker и microk8s
# из snap - свои имена (kubelite с 1.21, kubelet - в старых)
INFRA_UNITS = frozenset({
    "docker.service", "docker.socket", "containerd.service", "kubelet.service", "k3s.service",
    "k3s-agent.service", "rke2-server.service", "rke2-agent.service", "crio.service", "ssh.service",
    "sshd.service", "snap.docker.dockerd.service", "snap.microk8s.daemon-kubelite.service",
    "snap.microk8s.daemon-kubelet.service",
})
_UNIT_KINDS = ("units", "unit_loop")
_UNIT_KEY = "unit:"  # поштучный ключ юнита (tg_buttons.ITEM_MUTE)

AUDIT_ON = "server_services_mute"
AUDIT_OFF = "server_services_unmute"


def service(kind: str) -> bool:
    """Сервисный ли вид. Вид с уровнем (units@1) - по самому виду."""
    return str(kind or "").partition("@")[0] in SERVICE


def infra_unit(name: str) -> bool:
    """Инфраструктурный юнит: алертит и под заглушкой сервисных."""
    return str(name or "") in INFRA_UNITS


def infra_key(key: str) -> bool:
    """Поштучный ключ алерта (unit:<юнит>) про инфраструктурный юнит."""
    key = str(key or "")
    return key.startswith(_UNIT_KEY) and infra_unit(key[len(_UNIT_KEY):])


def infra_keys(kind: str, keys=(), notice: dict | None = None) -> list[str]:
    """Ключи инфраструктурных юнитов (unit:<юнит>) в алерте про юниты: из поштучных ключей, из
    участников notice ("<юнит>|level:N": в сообщении о новом упавшем юните ключ - только новый, а
    объявленный docker.service - в участниках) и из экземпляра unit_loop. Есть такой - алерт devops:
    его не глушит заглушка сервисных ни при отправке, ни при повторе и эскалации."""
    if str(kind or "").partition("@")[0] not in _UNIT_KINDS:
        return []
    notice = notice if isinstance(notice, dict) else {}
    names = [str(k) for k in keys or ()]
    names += [str(m).split("|", 1)[0] for m in notice.get("members") or ()]
    if notice.get("instance") is not None:
        names.append(str(notice["instance"]))
    return sorted({_UNIT_KEY + n.removeprefix(_UNIT_KEY) for n in names if infra_unit(n.removeprefix(_UNIT_KEY))})


def _aware(v) -> datetime | None:
    if isinstance(v, datetime):
        return v if v.tzinfo else v.replace(tzinfo=timezone.utc)
    if not isinstance(v, str) or not v:
        return None
    try:
        t = datetime.fromisoformat(v)
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def mute(s, now: datetime) -> tuple[bool, datetime | None]:
    """Молчат ли сервисные алерты сервера сейчас и до какого момента (None - бессрочно)."""
    m = getattr(s, "services_mute", None)
    if not isinstance(m, dict):
        return False, None
    if m.get("until") is None:
        return True, None
    until = _aware(m.get("until"))
    if until is None or until <= now:
        return False, None
    return True, until


def turn_on(s, now: datetime, by: str, hours: float | None) -> dict:
    """Включить заглушку сервера: на hours часов, None - бессрочно. Одна для API и кнопки в Telegram;
    без commit и журнала (их пишет вызывающий)."""
    m = {"until": None if hours is None else (now + timedelta(hours=hours)).isoformat(),
         "by": str(by or "")[:64], "at": now.isoformat()}
    s.services_mute = m
    return m


def turn_off(s) -> None:
    s.services_mute = None


def muted_kinds(s, now: datetime, units=()) -> set[str]:
    """Виды, которые сейчас молчат у сервера из-за этой заглушки: добавляются к его мьютам. Вид units
    не молчит, пока среди упавших юнитов (units - упавшие сейчас, у коллектора) или объявленных
    (alert_state units_sig) есть инфраструктурный: алерт по юнитам идет как обычно, с ним и юниты
    приложений. Одно правило для коллектора, напоминаний об известной проблеме, /status и повторов."""
    if not mute(s, now)[0]:
        return set()
    st = getattr(s, "alert_state", None)
    told = (st.get("units_sig") if isinstance(st, dict) else None) or []
    if any(infra_unit(u) for u in [*units, *told]):
        return set(SERVICE) - {"units"}
    return set(SERVICE)


def view(s, now: datetime) -> dict | None:
    """Для панели (ServerOut.services_muted): действующая заглушка, кто и когда, и какие виды молчат -
    фронт глушит строки по ним и не держит свою копию списка. keep - ключи строк, которые алертят и под
    заглушкой (инфраструктурные юниты)."""
    on, until = mute(s, now)
    if not on:
        return None
    m = s.services_mute
    return {"until": until.isoformat() if until else None, "by": str(m.get("by") or ""),
            "at": str(m.get("at") or "") or None, "kinds": sorted(SERVICE),
            "keep": sorted(_UNIT_KEY + u for u in INFRA_UNITS)}
