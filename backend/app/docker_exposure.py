"""Внешний прокси, который держит docker-сокет целиком: caddy-docker-proxy, traefik, nginx-proxy.

Такой прокси смотрит в интернет, а docker-сокет - это root на хосте: через него создается
привилегированный контейнер с корнем хоста внутри. Значит, одна дыра в прокси - и чужой
получает весь сервер. Сокет, смонтированный только на чтение, этого не меняет: API тот же.
Лечится прокси сокета только на чтение (wollomatic/socket-proxy во внутренней сети), через
который caddy или traefik читают метки контейнеров и события.

Данные - из отчета агента: у контейнера есть bind-монтирования (binds), образ и состояние.
Наши собственные прокси сокета (kervax-docker-proxy, docker-api у caddy) держат сокет по
делу и в интернет не смотрят - их не трогаем, как и сборщиков метрик и логов (cadvisor,
promtail): они не принимают запросы снаружи.

Что именно поправить, говорит helper sockfix-setup: на самой ноде он правит копию compose-файла,
из которого запущен caddy-docker-proxy, и проверяет ее docker compose config (extras "sockfix").
Панель показывает разницу и команды: применить, проверить, вернуть. Сама ничего не применяет: у
агента к Docker только чтение и перезапуск, и правка прокси панелью сделала бы взлом панели root
на всех серверах - ровно ту дыру, которую закрываем.
"""
from __future__ import annotations

import ipaddress
import os
import posixpath
import re
import shlex
import time

from app import tg_fmt
from app.disk_fix import bad_chars, bad_line, safe_path
from app.compose_cmd import guard, verdict

_SOCK = frozenset({"/var/run/docker.sock", "/run/docker.sock", "/var/run", "/run"})

# имя образа без реестра, пространства и тега -> что за прокси
_EDGE = {
    "caddy-docker-proxy": "caddy",
    "traefik": "traefik",
    "nginx-proxy": "nginx-proxy",
    "docker-gen": "nginx-proxy",
}


def image_kind(image: str) -> str | None:
    """Внешний ли это прокси с метками docker: lucaslorentz/caddy-docker-proxy:2.12.0 -> caddy,
    traefik:v3 -> traefik, nginxproxy/nginx-proxy -> nginx-proxy. Остальное - None."""
    name = (image or "").lower().split("@", 1)[0]
    base = name.rsplit("/", 1)[-1]
    base = base.split(":", 1)[0]
    return _EDGE.get(base)


FIX_MAX_AGE = 3600  # helper пишет раз в 10 минут; старше часа - встал, его файл мог устареть
_FIX_KEYS = ("ok", "why", "why_detail", "file", "dir", "project", "service", "fixed", "diff", "gid", "nets", "sock",
             "compose")
# имя сервиса compose и сети docker: фронт вставляет их в compose-снипет для ручной правки
# (DockerPage, SockWarning), перевод строки в них дописал бы в снипет свои ключи (privileged, volumes)
_COMPOSE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
# Готовый файл helper пишет только сюда (каталог 0700 root) и только под этим именем:
# OUT_DIR/<project с заменой [^A-Za-z0-9_.-] на _>.yml (agent/sockfix-setup.sh, one()). Чужой путь в
# "fixed" (взломанный агент: /tmp/evil.yml) - и админ поднял бы своим cp + up чужой compose
SOCKFIX_DIR = "/var/lib/kervax/sockfix"
_COMPOSE_FILE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]*\.ya?ml")
# каталоги, куда пишет кто угодно: compose-проект оттуда - не проект, а подложенный файл
_SCRATCH = ("/tmp", "/var/tmp", "/dev/shm")
# системные каталоги: файл compose вне каталога проекта там - не compose, а чужой файл под затирание
_SYSTEM = ("/etc", "/usr", "/boot", "/root")
# имя контейнера docker
_CONTAINER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,254}")


def _under(x: str, tops: tuple[str, ...]) -> bool:
    return any(x == t or x.startswith(t + "/") for t in tops)


def compose_file_ok(f: object, d: object) -> bool:
    """Файл compose и каталог проекта из отчета годятся для показа и сверки: абсолютные,
    нормализованные, без кавычек, управляющих и bidi-символов, не во временных каталогах; файл -
    обычное имя *.yml/*.yaml, а вне каталога проекта - не в системных каталогах."""
    if safe_path(f) is None or safe_path(d) is None:
        return False
    if _under(f, _SCRATCH) or _under(d, _SCRATCH):
        return False
    if os.path.dirname(f) != d and _under(f, _SYSTEM):
        return False
    return bool(_COMPOSE_FILE.fullmatch(os.path.basename(f)))


# относительный файл в метке config_files (compose v1): имя или путь внутри каталога проекта
_REL_FILE = re.compile(r"[A-Za-z0-9_./-]+")


def _label_files(files: object, d: object) -> tuple[list[str], list[str]] | None:
    """Файлы из метки config_files: (элементы, как в метке, - для сверки с меткой; пути, как их
    открывает compose: относительные - от каталога проекта, как делает helper, join(dir, f)). Каждый
    элемент проверен: абсолютный - safe_path, относительный - простой путь без .. и без мусора.
    None - метка не список или хоть один элемент плохой: тогда пункт без команд. В скрипт идут только
    эти значения, а не сырая строка: перевод строки в элементе закрыл бы heredoc root_script."""
    if not isinstance(files, list) or not files or safe_path(d) is None:
        return None
    raw, full = [], []
    for f in files:
        if not isinstance(f, str) or not f or bad_chars(f) or "," in f:
            return None
        if f.startswith("/"):
            if safe_path(f) is None:
                return None
            full.append(f)
        else:
            if not _REL_FILE.fullmatch(f) or posixpath.normpath(f) != f or f.startswith(".."):
                return None
            full.append(posixpath.join(str(d), f))
        raw.append(f)
    return raw, full


# Команды, которые меняют файлы проекта и поднимают его, выполняет root, а пути в отчет пишет агент
# (без root): подставь он свой каталог или файл - cp пошел бы по симлинку в /etc, а up поднял бы его
# compose. Поэтому скрипт сначала сверяет каталог, проект и файлы с метками самого контейнера (их
# ставит compose от root, агент их не подделает) и проверяет, что каталог и файлы принадлежат root и
# не открыты на запись другим. Не совпало - стоп, ничего не меняя. Пути из отчета - только для показа
# и этой сверки
STOP_LABELS = "СТОП: метки контейнера не совпали с тем, что показывает панель, ничего не изменено"
STOP_OWNER = ("СТОП: путь проекта доступен на запись не только владельцу проекта и root, ничего не изменено,"
              " поправьте руками")
_LABEL_FN = 'l() { docker inspect --type container -f "{{index .Config.Labels \\"com.docker.compose.$1\\"}}" "$c"; }'
# own ПУТЬ d|f: путь (после readlink -f) и все его предки до / принадлежат root или владельцу каталога
# проекта ($po), никогда пользователю kervax; o+w нельзя нигде (и /tmp-подобным sticky-каталогам);
# g+w - только у личной группы владельца (имя группы = имя владельца) и не kervax. Не так - в $bad
# путь, на котором споткнулись (его покажет ls -ld)
_OWN_FN = """own() {
  bad=$1
  p=$(readlink -f -- "$1") || return 1
  bad=$p
  case $2 in d) [ -d "$p" ] ;; *) [ -f "$p" ] ;; esac || return 1
  while :; do
    bad=$p
    s=$(stat -c '%U %G %A' -- "$p") || return 1
    set -- $s
    [ "$1" != kervax ] && { [ "$1" = root ] || [ "$1" = "$po" ]; } || return 1
    case $3 in
      ????????w*) return 1 ;;
      ?????w*) [ "$2" = "$1" ] && [ "$2" != kervax ] || return 1 ;;
    esac
    [ "$p" = / ] && return 0
    p=$(dirname -- "$p")
  done
}"""
_HEREDOC = "KERVAX"


def root_script(container: str, project: str, d: str, files_label: str, files: list[str], extra: list[str],
                body: list[str]) -> str:
    """sudo sh -eu со сверкой меток и владельца, потом cd в каталог проекта (настоящий путь, после
    readlink -f) и body. files - абсолютные пути файлов compose (проверенные), files_label - метка
    config_files, как ее ставит compose, extra - еще файлы, которые читает или пишет body (готовый
    файл, копия для отката). ValueError - значение с переводом строки, кавычкой или невидимым
    символом: команды не будет (перевод строки закрыл бы heredoc, и остальное выполнил бы shell админа)."""
    q = shlex.quote
    args = [container, project, d, files_label, *files, *extra]
    if not all(isinstance(x, str) and x and not bad_chars(x) for x in args):
        raise ValueError("unsafe value for a root script")
    dirs = list(dict.fromkeys([d] + [os.path.dirname(f) for f in files]))
    own = [f"own {q(x)} d" for x in dirs] + [f"own {q(x)} f" for x in dict.fromkeys(files + extra)]
    lines = [
        f"c={q(container)}",
        _LABEL_FN,
        guard(f'[ "$(l project)" = {q(project)} ] && [ "$(l project.working_dir)" = {q(d)} ]'
              f' && [ "$(l project.config_files)" = {q(files_label)} ]', STOP_LABELS),
        f"rd=$(readlink -f -- {q(d)} || true)",
        'po=$(stat -c %U -- "$rd" 2>/dev/null || true)',
        *_OWN_FN.split("\n"),
        guard(" && ".join(own), STOP_OWNER, 'ls -ld -- "$bad"'),
        'cd -- "$rd"',
    ] + body
    if any(bad_line(x) or x.strip() == _HEREDOC for x in lines):
        raise ValueError("unsafe line for a root script")
    return f"sudo sh -eu <<'{_HEREDOC}'\n{{\n" + "\n".join(lines) + f"\n}}\n{_HEREDOC}"


def _project_ok(proj: object) -> bool:
    return isinstance(proj, str) and bool(_COMPOSE_NAME.fullmatch(proj)) and not bad_chars(proj)


def fixes(rep: dict) -> dict[str, dict]:
    """Готовые исправления helper'а sockfix-setup по имени контейнера; у готового (ok) - команды
    "apply", "check", "rollback"."""
    b = ((rep or {}).get("extras") or {}).get("sockfix")
    if not isinstance(b, dict) or b.get("v") != 1:
        return {}
    ref = float((rep or {}).get("clock_unix") or 0) or time.time()
    if ref - float(b.get("ts") or 0) > FIX_MAX_AGE:
        return {}
    out: dict[str, dict] = {}
    for it in b.get("items") or []:
        if not isinstance(it, dict) or not it.get("container"):
            continue
        fx = {k: it[k] for k in _FIX_KEYS if it.get(k) not in (None, "", [])}
        if not (isinstance(fx.get("gid"), int) and not isinstance(fx["gid"], bool) and 0 <= fx["gid"] < 2**32):
            fx.pop("gid", None)
        if not (isinstance(fx.get("service"), str) and _COMPOSE_NAME.fullmatch(fx["service"])):
            fx.pop("service", None)
        if "nets" in fx:
            nets = fx["nets"] if isinstance(fx["nets"], list) else []
            fx["nets"] = [n for n in nets if isinstance(n, str) and _COMPOSE_NAME.fullmatch(n)]
            if not fx["nets"]:
                fx.pop("nets")
        for k in ("fixed", "file", "dir"):  # их показывает и текст ручной правки
            if k in fx and safe_path(fx[k]) is None:
                fx.pop(k)
        lf = _label_files(it.get("files"), fx.get("dir"))
        fx["ok"] = bool(it.get("ok") and fx.get("fixed") and fx.get("file") and fx.get("dir") and fx.get("project")
                        and _project_ok(fx["project"]) and compose_file_ok(fx["file"], fx["dir"])
                        and lf and lf[1] == [fx["file"]] and _CONTAINER.fullmatch(str(it["container"]))
                        and fx["fixed"] == f"{SOCKFIX_DIR}/{fx['project']}.yml")
        if fx["ok"]:
            try:
                fx.update(commands(fx, str(it["container"]), ",".join(lf[0])))
            except ValueError:
                fx["ok"] = False
        if it.get("ok") and not fx["ok"]:
            # готово, но не то, что пишет helper: без команд apply/rollback и без путей, только ручной снипет
            for k in ("fixed", "file", "dir", "project", "diff"):
                fx.pop(k, None)
            fx.update(why="unexpected", why_detail="paths in the report failed the panel check")
            for k in ("apply", "check", "rollback"):
                fx.pop(k, None)
        out[str(it["container"])] = fx
    return out


def commands(fx: dict, container: str, files_label: str) -> dict[str, str]:
    """Применить готовый файл, проверить, вернуть как было (root_script: сверка с метками контейнера
    и владельцем). Файл проекта - по имени, если лежит в его каталоге, иначе полным путем; проект -
    явно (-p), как его запустили. Копия для отката - cp --remove-destination: симлинк на ее месте
    заменяется, а не ведет запись в свою мишень."""
    d, f, proj, fixed = str(fx["dir"]), str(fx["file"]), str(fx["project"]), str(fx["fixed"])
    name = os.path.basename(f) if os.path.dirname(f) == d.rstrip("/") else f
    q = shlex.quote
    up = f"docker compose -p {q(proj)} -f {q(name)} up -d"
    bak = f + ".bak-kervax"
    return {
        "apply": root_script(container, proj, d, files_label, [f], [fixed], [
            f"cp -p --remove-destination {q(name)} {q(name + '.bak-kervax')}", f"cp {q(fixed)} {q(name)}", up]),
        "check": "\n".join([f"docker compose -p {q(proj)} ps", f"docker compose -p {q(proj)} logs --since 10m docker-api | grep -c blocked"]),
        "rollback": root_script(container, proj, d, files_label, [f], [bak], [
            f"cp {q(name + '.bak-kervax')} {q(name)}", up + " --remove-orphans"]),
    }


def view(rep: dict, fresh: bool = False) -> list[dict]:
    """Для карточки: прокси с сокетом и готовое исправление ("fix"), если helper его прислал.
    Исправления нет - "helper" говорит почему: "missing" - helper'а sockfix-setup на ноде нет,
    "installing" - нет, но нода только что поставлена (fresh) и установщик еще идет по списку.
    На одной ноде установщик пять минут ставил smartmontools для diskhealth-setup, до sockfix-setup
    не дошел, а карточка обещала, что файл соберет helper, которого там не было."""
    fx = fixes(rep)
    state = helper_state(rep, fresh)
    return [{**x, "fix": fx[x["name"]]} if x["name"] in fx else ({**x, "helper": state} if state else x)
            for x in exposed(rep)]


def helper_state(rep: dict, fresh: bool = False) -> str:
    """Стоит ли на ноде helper sockfix-setup: "" - стоит или неизвестно (агент до 1.46 версий
    helper'ов не шлет), "missing" - не стоит, "installing" - не стоит, но установщик еще работает."""
    sv = (rep or {}).get("setup_versions")
    if not isinstance(sv, dict) or "sockfix-setup" in sv or "sockfix" in ((rep or {}).get("extras") or {}):
        return ""
    return "installing" if fresh else "missing"


def exposed(rep: dict) -> list[dict]:
    """Работающие внешние прокси ноды с docker-сокетом: [{"name", "image", "kind"}]."""
    out: list[dict] = []
    cs = ((rep or {}).get("docker") or {}).get("containers")
    for c in cs if isinstance(cs, list) else []:
        if not isinstance(c, dict) or c.get("state") != "running":
            continue
        if not _SOCK.intersection(c.get("binds") or []):
            continue
        kind = image_kind(str(c.get("image") or ""))
        if kind:
            out.append({"name": str(c.get("name") or ""), "image": str(c.get("image") or ""), "kind": kind})
    return out


# Сборка образа внешнего прокси старше этого - пора обновлять: он смотрит в интернет, а за год в
# caddy и traefik закрывают не одну дыру. traefik:latest на одной ноде оказался сборкой 2021 года
# (v2.5.5), еще до исправления HTTP/2 rapid reset, а caddy-docker-proxy:ci-alpine - caddy 2.4.5.
OUTDATED_DAYS = 365
_DAY = 86400


def proxy_kind(image: str) -> str | None:
    """Внешний прокси для проверки возраста образа: те же, что image_kind, плюс обычный caddy."""
    kind = image_kind(image)
    if kind:
        return kind
    base = (image or "").lower().split("@", 1)[0].rsplit("/", 1)[-1].split(":", 1)[0]
    return "caddy" if base == "caddy" else None


def outdated(rep: dict, now: float) -> list[dict]:
    """Работающие внешние прокси со старым образом:
    [{"name", "image", "kind", "version", "built", "age_days"}], built - сборка образа, unix-секунды.

    Дату сборки присылает агент 2.23 (img_created). Нет ее - не флагаем: по тегу возраст не понять
    (latest бывает и вчерашним, и пятилетним), а на ноде может стоять агент постарше или прокси
    агента, который не пускает к списку образов."""
    out: list[dict] = []
    cs = ((rep or {}).get("docker") or {}).get("containers")
    for c in cs if isinstance(cs, list) else []:
        if not isinstance(c, dict) or c.get("state") != "running":
            continue
        kind = proxy_kind(str(c.get("image") or ""))
        try:
            built = int(c.get("img_created") or 0)
        except (TypeError, ValueError):
            built = 0
        if not kind or built <= 0:
            continue
        age = int((now - built) // _DAY)
        if age < OUTDATED_DAYS:
            continue
        out.append({
            "name": str(c.get("name") or ""), "image": str(c.get("image") or ""), "kind": kind,
            "version": str(c.get("img_ver") or "")[:64], "built": built, "age_days": age,
        })
    return out


# Старый образ можно и не обновлять: прокси под софт, который на новой версии не заработает, или
# стенд, которому скоро конец. Тогда это решение человека "оставить как есть" (alert_mutes
# "proxyold:<контейнер>"): пункт уходит из "Требует действий" и группы ansible kervax_proxy_old,
# в карточке виден приглушенным с кнопкой "вернуть". Не заглушенный алерт - в "Заглушено" его нет.
OLD_MUTE = "proxyold:"


def old_live(rep: dict, now: float, mutes: list[str] | None) -> list[dict]:
    """Старые образы, по которым нет решения "оставить как есть": для ansible и нужен ли helper."""
    got = set(mutes or [])
    return [p for p in outdated(rep, now) if OLD_MUTE + p["name"] not in got]


def old_view(rep: dict, now: float, mutes: list[str] | None) -> list[dict]:
    """Для карточки: старые образы с решением (key, muted) и шагами обновления под ноду (fix)."""
    got = set(mutes or [])
    eds = edges(rep)
    out = []
    for p in outdated(rep, now):
        key = OLD_MUTE + p["name"]
        out.append({**p, "key": key, "muted": key in got, "fix": upgrade(p, rep, eds)})
    return out


# На что обновлять (сверено с Docker Hub 19.10.2026). caddy-docker-proxy - закрепленная версия, как
# в роли caddy-proxy: 2.13.1 - последний релиз (сборка 02.07.2026, внутри caddy 2.11.4). У остальных
# последняя ветка, патчи в ней приезжают с pull. traefik v2 остается на v2: в v3 другие метки и
# настройки, это переезд, а не обновление. Вариант образа (alpine) сохраняется.
_LATEST = {"cdp": "2.13.1", "caddy": "2.11", "nginx-proxy": "1.11", "docker-gen": "0.17"}
_TRAEFIK = {2: "v2.11", 3: "v3"}
_TRAEFIK3 = 1714348800  # 29.04.2024: вышел traefik v3.0, latest с тех пор - v3
_OFFICIAL = ([], ["library"])


def _split(image: str) -> tuple[str, list[str], str]:
    """'mirror.example.com/library/caddy:2.6-alpine@sha256:..' -> ('mirror.example.com/', ['library', 'caddy'],
    '2.6-alpine'): реестр (зеркало) сохраняем, меняем только тег."""
    name = (image or "").strip().split("@", 1)[0]
    tag = ""
    last = name.rsplit("/", 1)[-1]
    if ":" in last:
        tag = last.split(":", 1)[1]
        name = name[: len(name) - len(tag) - 1]
    parts = [x for x in name.split("/") if x]
    reg = ""
    if len(parts) > 1 and ("." in parts[0] or ":" in parts[0] or parts[0] == "localhost"):
        reg = parts.pop(0) + "/"
    return reg, parts, tag


def _vt(s: str) -> tuple[int, ...]:
    """'v2.5.5' -> (2, 5, 5), '2.10-alpine' -> (2, 10), 'latest' -> ()"""
    m = re.match(r"v?(\d+(?:\.\d+)*)", s or "")
    return tuple(int(x) for x in m.group(1).split(".")) if m else ()


def target(image: str, version: str = "", built: int = 0) -> str:
    """Свежий образ того же прокси: тот же реестр и вариант, новый тег. "" - образ не из репозитория
    апстрима (своя сборка, например caddy с плагинами: тег не поменять, только пересобрать), traefik v1
    (на v2 - переезд) или тег новее того, что знает таблица выше (назад не советуем)."""
    reg, path, tag = _split(image)
    if not path:
        return ""
    ns, name = [x.lower() for x in path[:-1]], path[-1].lower()
    alp = "-alpine" if "alpine" in tag.lower() else ""
    if name == "caddy-docker-proxy" and ns == ["lucaslorentz"]:
        new = _LATEST["cdp"] + alp
    elif name == "caddy" and ns in _OFFICIAL:
        new = _LATEST["caddy"] + alp
    elif name == "traefik" and ns in _OFFICIAL:
        # ветку говорит метка версии, потом тег; у latest без метки - дата сборки
        major = (_vt(version) or _vt(tag) or ((3,) if built >= _TRAEFIK3 else (2,)))[0]
        new = _TRAEFIK.get(major, "")
    elif name in ("nginx-proxy", "docker-gen") and ns in (["nginxproxy"], ["jwilder"]):
        path = ["nginxproxy", name]  # jwilder/nginx-proxy переехал в nginxproxy
        new = _LATEST[name] + (alp if name == "nginx-proxy" else "")
    else:
        return ""
    cur, want = _vt(tag), _vt(new)
    if not new or (cur and cur[: len(want)] != want and cur > want):
        return ""
    return f"{reg}{'/'.join(path)}:{new}"


_EDGE_KEYS = ("ok", "why", "why_detail", "kind", "image", "project", "service", "dir", "files", "file", "line", "ref",
              "build")


# строка image в compose, как ее записали: имя образа без подстановок ${...}
_IMAGE_REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/:@-]{0,254}")


def _edge_safe(ed: dict) -> bool:
    """Поля, которые upgrade() подставляет в cd, -f, sed: как их пишет helper (edge()), без мусора.
    Нет полей вовсе (helper не разобрал) - проверять нечего."""
    d, files = ed.get("dir"), ed.get("files")
    if "project" in ed and not _project_ok(ed["project"]):
        return False
    if "service" in ed and not (isinstance(ed["service"], str) and _COMPOSE_NAME.fullmatch(ed["service"])):
        return False
    lf = _label_files(files, d) if files is not None else None
    full = lf[1] if lf else None
    if files is not None and not (full and all(compose_file_ok(f, d) for f in full)):
        return False
    # helper пишет file уже от каталога проекта (join(dir, f)), а files - как в метке (у compose v1
    # относительные)
    if "file" in ed and not (full and ed["file"] in full):
        return False
    line = ed.get("line")
    if line is not None and not (isinstance(line, int) and not isinstance(line, bool) and 0 < line < 10**6):
        return False
    return "ref" not in ed or (isinstance(ed["ref"], str) and bool(_IMAGE_REF.fullmatch(ed["ref"])))


def edges(rep: dict) -> dict[str, dict]:
    """Где compose-файл задает образ внешнего прокси (helper sockfix-setup 0.2), по имени контейнера:
    файл, строка и значение image как написано; cli - чем звать compose на этой ноде."""
    b = ((rep or {}).get("extras") or {}).get("sockfix")
    if not isinstance(b, dict) or b.get("v") != 1 or not isinstance(b.get("edges"), list):
        return {}
    ref = float((rep or {}).get("clock_unix") or 0) or time.time()
    if ref - float(b.get("ts") or 0) > FIX_MAX_AGE:
        return {}
    cli = "docker-compose" if b.get("compose1") and not b.get("compose") else "docker compose"
    out: dict[str, dict] = {}
    for it in b["edges"]:
        if isinstance(it, dict) and it.get("container"):
            ed = {k: it[k] for k in _EDGE_KEYS if it.get(k) not in (None, "", [])}
            if not _edge_safe(ed):
                # команды pull/up/sed идут в каталог и по файлам из отчета: не прошли проверку - только
                # "посмотреть метки контейнера" (docker inspect) и руками
                for k in ("project", "service", "dir", "files", "file", "line", "ref"):
                    ed.pop(k, None)
                ed.update(ok=False, why="unexpected", why_detail="paths in the report failed the panel check")
            ed["ok"] = bool(ed.get("ok") and ed.get("project") and ed.get("service") and ed.get("dir")
                            and ed.get("files") and (ed.get("line") or ed.get("build")))
            out[str(it["container"])] = {**ed, "cli": cli}
    return out


# Коды ответов доменов прокси через него самого, до и после: curl --resolve на адрес, где он слушает
# 443 (или 80), мимо DNS и CDN. Домены - из web_services агента (у caddy-docker-proxy - из меток).
_WEB_KIND = {"caddy": "Caddy", "traefik": "Traefik", "nginx-proxy": "nginx"}
_HOST = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+\Z")
CODES_MAX = 40


def _ipv4(s: str) -> bool:
    try:
        ipaddress.IPv4Address(s)
    except ValueError:
        return False
    return True


def _codes(p: dict, rep: dict) -> str:
    """Цикл "домен код" по доменам прокси, "" - доменов не знаем."""
    web = _WEB_KIND.get(p["kind"])
    sites = sorted({str(s).lower() for w in rep.get("web_services") or []
                    if isinstance(w, dict) and w.get("kind") == web
                    for s in (w.get("sites") if isinstance(w.get("sites"), list) else [])
                    if _HOST.match(str(s).lower())})
    if not sites:
        return ""
    c = next((c for c in (rep.get("docker") or {}).get("containers") or []
              if isinstance(c, dict) and c.get("name") == p["name"]), {})
    ports = [x for x in c.get("ports") or [] if isinstance(x, dict) and (x.get("proto") or "tcp") == "tcp"]
    tls = next((x for x in ports if x.get("priv") == 443), None)
    pp = tls or next((x for x in ports if x.get("priv") == 80), None)
    ip, port, scheme = "127.0.0.1", 443, "https"  # сеть хоста или порты не опубликованы
    if pp:
        scheme = "https" if pp is tls else "http"
        port = int(pp.get("pub") or 0) or (443 if pp is tls else 80)
        ip = str(pp.get("ip") or "")
        # адрес идет в команду как есть: только IPv4 из отчета, прочее (IPv6, мусор) - 127.0.0.1
        if ip == "0.0.0.0" or not _ipv4(ip):
            ip = "127.0.0.1"
    url = f"{scheme}://$d/" if port in (80, 443) else f"{scheme}://$d:{port}/"
    return (f"for d in {' '.join(sites[:CODES_MAX])}; do echo \"$d $(curl -s -o /dev/null -m 10 -w '%{{http_code}}' "
            f"--resolve $d:{port}:{ip} {url})\"; done")


def _rel(f: str, d: str) -> str:
    return os.path.basename(f) if os.path.dirname(f) == d.rstrip("/") else f


_SED_META = re.compile(r"[.*^$|\\\[\]]")


def _sed_repl(s: str) -> str:
    """Замена в s|...|...| буквально: \\, | и & экранированы; перевод строки начал бы новую команду
    sed (e - выполнить), его быть не может."""
    if "\n" in s or "\r" in s:
        raise ValueError("newline in sed replacement")
    return re.sub(r"([\\|&])", r"\\\1", s)


def upgrade(p: dict, rep: dict, eds: dict[str, dict] | None = None) -> dict:
    """Как обновить старый образ прокси p на этой ноде (_upgrade). Значение из отчета не годится для
    скрипта root (ValueError) - как будто helper не прислал, где образ: только найти и руками."""
    eds = edges(rep) if eds is None else eds
    try:
        return _upgrade(p, rep, eds)
    except ValueError:
        bad = {"ok": False, "why": "unexpected", "why_detail": "paths in the report failed the panel check"}
        return _upgrade(p, rep, {p["name"]: bad})


def _upgrade(p: dict, rep: dict, eds: dict[str, dict]) -> dict:
    """Как обновить старый образ прокси p на этой ноде: {"target", "why"?, "steps"}, шаги - [{"id",
    "cmd"?, "arg"?}], тексты во фронте по id. Команды - под ноду: каталог, compose-файлы, проект,
    сервис и строка image из отчета helper'а; после них пункт уходит сам. Панель ничего не применяет:
    у агента к Docker только чтение и перезапуск. Все, что меняет файлы проекта или поднимает его, -
    root_script: каталог и файлы сверяются с метками контейнера на ноде, а образ из отчета (ref и
    image контейнера) и новый тег - только по _IMAGE_REF."""
    q = shlex.quote
    ed = eds.get(p["name"]) or {}
    ref = str(ed.get("ref") or p["image"])
    tgt = target(ref, p.get("version") or "", int(p.get("built") or 0)) if _IMAGE_REF.fullmatch(ref) else ""
    if not _IMAGE_REF.fullmatch(tgt):
        tgt = ""
    out: dict = {"target": tgt, "steps": []}
    steps = out["steps"]
    name = str(p["name"])
    loop = _codes(p, rep)
    # в домашнем каталоге того, кто выполняет: файл в /tmp с известным именем агент подменил бы симлинком
    saved = f"\"$HOME/kervax-codes-{re.sub(r'[^A-Za-z0-9_.-]', '_', name)}.txt\""
    if loop:
        steps.append({"id": "codes", "cmd": f"{loop} | tee {saved}"})
    proj, svc, d = str(ed.get("project") or ""), str(ed.get("service") or ""), str(ed.get("dir") or "")
    lf = _label_files(ed.get("files"), d)
    label, full = (",".join(lf[0]), lf[1]) if lf else ("", [])
    names = [_rel(f, d) for f in full]
    dc = f"{ed.get('cli') or 'docker compose'} -p {q(proj)} " + " ".join(f"-f {q(n)}" for n in names)
    pull_up = [f"{dc} pull {q(svc)}", f"{dc} up -d --no-deps {q(svc)}"]
    # компоуз-проект известен и имя контейнера годится: команды под root со сверкой меток
    known = bool(proj and svc and d and full and _CONTAINER.fullmatch(name))

    def root(body: list[str], extra: list[str] | None = None) -> str:
        return root_script(name, proj, d, label, full, extra or [], body)

    lbl = "label=com.docker.compose."
    check = {"id": "check", "cmd": "\n".join(
        ([f"docker ps -a --filter {q(lbl + 'project=' + proj)} --filter {q(lbl + 'service=' + svc)}"] if known else [])
        + [f"docker logs --since 5m {q(name)} 2>&1 | tail -n 20"]
        + ([f"{loop} | diff {saved} - && echo OK"] if loop else []))}
    # где тег меняют в файле (sed или руками): проверка заодно скажет, на новом ли образе прокси, а не
    # только Up - sed, не нашедший строку, молчит, и up -d поднимал прежний образ
    on_new = {**check, "cmd": check["cmd"] + "\n" + verdict(
        f"docker inspect -f '{{{{.Config.Image}}}}' {q(name)} | grep -qxF -- {q(tgt)}",
        "контейнер на новом образе", "НЕ ОБНОВЛЕН: контейнер на прежнем образе, смотрите вывод выше")} if tgt else check
    if not ed.get("ok"):
        # helper не прислал, где образ (не стоит, старый, не разобрал файл): что знаем - руками
        out["why"] = str(ed.get("why") or "nohelper")
        if out["why"] == "nocompose":
            steps.append({"id": "run", "cmd": f"docker pull {q(tgt)}" if tgt else None, "arg": tgt})
        elif known:
            steps += [{"id": "manual", "arg": tgt, "cmd": root(pull_up)}, on_new]
        else:
            labels = " ".join("{{index .Config.Labels \"com.docker.compose.%s\"}}" % k
                              for k in ("project.working_dir", "project.config_files", "project", "service"))
            steps += [{"id": "find", "cmd": f"docker inspect -f {q(labels)} {q(name)}"},
                      {"id": "manual", "arg": tgt}]
        out["steps"] = [{k: v for k, v in s.items() if v not in (None, "")} for s in steps]
        return out
    f = str(ed.get("file") or "")
    fr = _rel(f, d)
    at = f"{fr}:{ed.get('line')}"
    if not known:
        steps += [{"id": "custom", "arg": at}]
    elif ed.get("build"):
        # образ собирается здесь же: тег не поменять, только FROM в Dockerfile и пересборка
        steps += [{"id": "build", "arg": tgt, "cmd": root([f"{dc} build --pull {q(svc)}", pull_up[1]])}, check]
    elif not tgt:
        steps += [{"id": "custom", "arg": at}]
    elif tgt.lower() == ref.lower():
        # тег тот же (traefik:v2.11 скачан год назад): прежний образ - под тегом kervax-old для отката
        old = tgt.rsplit(":", 1)[0] + ":kervax-old"
        steps += [{"id": "apply_same", "cmd": root([f"docker tag {q(tgt)} {q(old)}"] + pull_up)}, check,
                  {"id": "rollback_same", "cmd": root([f"docker tag {q(old)} {q(tgt)}", pull_up[1]])}]
    else:
        # sed меняет значение только в той строке, где helper нашел image: прочие сервисы с тем же
        # образом и закомментированные строки не трогает; точки и прочее в старом теге - буквально.
        # Копия для отката - cp --remove-destination: симлинк на ее месте не ведет запись в мишень
        bak = fr + ".bak-kervax-image"
        sed = "%ss|%s|%s|" % (int(ed["line"]), _SED_META.sub(r"\\\g<0>", ref), _sed_repl(tgt))
        line = f"sed -n {q(str(int(ed['line'])) + 'p')} {q(fr)}"
        # не заменилось - стоп до pull и up: иначе они поднимут прежний образ
        apply = [f"cp -p --remove-destination {q(fr)} {q(bak)}", f"sed -i {q(sed)} {q(fr)}", line,
                 guard(f"{line} | grep -qF -- {q(tgt)}", "НЕ ЗАМЕНЕНО: строка image другая, поправьте ее руками"),
                 'echo "образ заменен"'] + pull_up
        steps += [{"id": "apply", "arg": at, "cmd": root(apply)}, on_new,
                  {"id": "rollback", "cmd": root([f"cp {q(bak)} {q(fr)}", pull_up[1]], [f + ".bak-kervax-image"])}]
    return out


def text(items: list[dict]) -> str:
    """Строка алерта: "caddy-proxy-caddy-1 (caddy) держит docker-сокет: взлом прокси - root на хосте"."""
    if not items:
        return ""
    names = ", ".join(f"{i['name']} ({i['kind']})" for i in items[:3])
    more = f" и еще {len(items) - 3}" if len(items) > 3 else ""
    verb = "держит" if len(items) == 1 else "держат"
    return f"{names}{more} {verb} docker-сокет: взлом прокси, который смотрит в интернет, - root на хосте"


def tg_short(items: list[dict]) -> tuple[str, list[str]] | None:
    """Алерт docker_sock (вход - exposed()): "Внешний прокси держит docker-сокет", "caddy-proxy-caddy-1"."""
    if not items:
        return None
    what = "Внешний прокси держит docker-сокет" if len(items) == 1 else "Внешние прокси держат docker-сокет"
    return what, [tg_fmt.names(i["name"] for i in items)]
