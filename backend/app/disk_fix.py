"""Команда "как освободить вручную" у пунктов разбора диска (helper diskusage-setup).

Helper кладет в каждый пункт блока extras["disk-usage"] готовую строку fix, панель показывает
ее админу как "sudo <fix>" для копирования. Строку пишет нода: взломанная нода подложила бы туда
любую команду, и админ выполнил бы ее от root. Поэтому панель строку ноды не берет вообще: на
приеме отчета (clean_report) и при выдаче в API (view, для отчетов, сохраненных раньше) fix
собирается заново из id и path пункта по тем же шаблонам, что в agent/diskusage-setup.sh.
Неизвестный id, путь вне своего места или с опасными символами - fix пустой, подсказки нет.

Путь ноды в команду, которая что-то обнуляет, по возможности не идет как есть: лог контейнера
обнуляется по id контейнера (путь к логу называет сам docker), большой лог - через find, который
не идет по симлинкам ни в последнем компоненте, ни в каталогах по дороге.
"""
from __future__ import annotations

import posixpath
import re
import unicodedata

# Константа FIX_ROT из agent/diskusage-setup.sh, дословно
FIX_ROT = ('find /var/log -xdev -type f \\( -name "*.gz" -o -name "*.xz" -o -name "*.bz2" -o -name "*.zst"'
           ' -o -name "*.old" -o -regex ".*\\.[0-9][0-9]*" \\) -mtime +7 -delete')

# Команда не зависит от пути пункта
_FIXED = {
    "journal": "journalctl --vacuum-size=200M",
    "rotated-logs": FIX_ROT,
    "apt-cache": "apt-get clean",
    "coredumps": "rm -f /var/lib/systemd/coredump/*",
    "crash-reports": "rm -f /var/crash/*",
    "docker-images": "docker image prune -af",
    "docker-build-cache": "docker builder prune -af",
    "docker-containers": "docker container prune -f",
    "docker-volumes": "docker volume ls -f dangling=true",
    "docker-dangling": "docker image prune -f",
    "old-kernels": "apt-get autoremove --purge",
    # diskusage-setup 0.1-0.3 (до 1.4.79): старые файлы в /tmp и /var/tmp одним пунктом
    "tmp-old": "find /tmp -xdev -type f -mtime +10 -ctime +10 -delete",
    "vartmp-old": "find /var/tmp -xdev -type f -mtime +30 -ctime +30 -delete",
}
# dnf-cache: команду выбирает путь кэша
_DNF = {"/var/cache/dnf": "dnf clean all", "/var/cache/yum": "yum clean all"}
_MAX_PATH = 4096
# управляющие (C0, DEL, C1), форматные (bidi, zero-width), суррогаты, частные и неназначенные
# символы, разделители строк Unicode:
# в терминале и в браузере они меняют то, что человек видит и копирует
_BAD_CATS = frozenset({"Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"})
# в -path у find это шаблон, а не буквальный путь
_GLOB = re.compile(r"[*?\[\]\\]")
_HEX = r"[0-9a-f]{64}"
_CONTAINER_LOG = re.compile(rf"(?:/[^/]+)*/containers/({_HEX})/\1-json\.log")
_HOME_RESTIC = re.compile(r"/home/[^/]+/\.cache/restic")
_RESTIC = ("/root/.cache/restic", "/var/cache/restic")


def bad_chars(s: str) -> bool:
    """Кавычка или символ, который в терминале выглядит не тем, что вставится (см. _BAD_CATS)."""
    return "'" in s or any(unicodedata.category(ch) in _BAD_CATS for ch in s)


def bad_line(s: str) -> bool:
    """Символ, который разорвал бы строку скрипта (перевод строки, CR) или выглядит не тем, что
    вставится; кавычки здесь можно - это строка команды, а не значение."""
    return any(unicodedata.category(ch) in _BAD_CATS for ch in s)


def clean(s: object) -> str:
    """Строка ноды для показа: на месте невидимых и управляющих символов - \ufffd."""
    return "".join("\ufffd" if unicodedata.category(ch) in _BAD_CATS else ch for ch in str(s))


def safe_path(p: object) -> str | None:
    """Путь, годный для подстановки в '...': абсолютный, нормализованный, без кавычки и
    управляющих символов. None - не годен."""
    if not isinstance(p, str) or not p.startswith("/") or p.startswith("//") or len(p) > _MAX_PATH:
        return None
    if bad_chars(p) or posixpath.normpath(p) != p or p == "/":
        return None
    return p


def _child_of(p: str, parent: str) -> bool:
    """Прямой потомок parent: ровно один компонент ниже (normpath уже отсек . и ..)."""
    return posixpath.dirname(p) == parent


def build(item: dict) -> str:
    """fix пункта из его id и path по шаблонам helper'а; "" - подсказки нет."""
    iid = item.get("id")
    if not isinstance(iid, str):
        return ""
    if iid in _FIXED:
        return _FIXED[iid]
    if iid == "dnf-cache":
        return _DNF.get(item.get("path"), "") if isinstance(item.get("path"), str) else ""
    p = safe_path(item.get("path"))
    if p is None:
        return ""
    if iid == "big-log":
        if p.startswith("/var/log/") and p != "/var/log/journal" and not p.startswith("/var/log/journal/") \
                and not _GLOB.search(p):
            # find -P (по умолчанию) не идет в каталог-симлинк и -type f ложно на симлинке: файл найдется,
            # только если он обычный и лежит в /var/log без симлинков по дороге. truncate по пути
            # прошел бы по симлинку /var/log/x -> /etc/... и обнулил бы мишень. -H - только сам /var/log
            depth = p.count("/") - 2
            # -print: админ видит, что файл нашелся и обнулен; пустой вывод - не тронут
            return (f"find -H /var/log -mindepth {depth} -maxdepth {depth} -path '{p}' -type f"
                    " -exec truncate -s 0 {} + -print")
    elif iid in ("tmp-dir", "vartmp-dir"):
        # как в helper'е: удаление целиком предлагается, только когда свежих файлов внутри нет
        if item.get("fresh") is False and _child_of(p, "/tmp" if iid == "tmp-dir" else "/var/tmp"):
            return f"rm -rf '{p}'"
    elif iid == "restic-cache":
        if p in _RESTIC or _HOME_RESTIC.fullmatch(p):
            return f"rm -rf '{p}'"
    elif iid == "container-log":
        # корень docker берется из docker info и бывает не /var/lib/docker. Из пути - только id
        # контейнера, сам путь к логу называет docker: путь ноды мог вести через симлинк куда угодно
        m = _CONTAINER_LOG.fullmatch(p)
        if m:
            return f"sh -c 'truncate -s 0 -- \"$(docker inspect --type container -f \"{{{{.LogPath}}}}\" {m.group(1)})\"'"
    return ""


def _items(rep: object) -> list | None:
    extras = rep.get("extras") if isinstance(rep, dict) else None
    block = extras.get("disk-usage") if isinstance(extras, dict) else None
    items = block.get("items") if isinstance(block, dict) else None
    return items if isinstance(items, list) else None


def clean_report(rep: dict) -> None:
    """На приеме отчета агента: fix каждого пункта - только из шаблона (на месте)."""
    for it in _items(rep) or []:
        if isinstance(it, dict):
            it["fix"] = build(it)


def view(rep: dict | None) -> dict | None:
    """Для выдачи в API: то же без изменения исходного отчета. Отчет, сохраненный до проверки
    на приеме, тоже не отдает команду ноды. Копия - только когда есть что поправить."""
    items = _items(rep)
    if not items or all(not isinstance(it, dict) or it.get("fix") == build(it) for it in items):
        return rep
    block = rep["extras"]["disk-usage"]
    items = [{**it, "fix": build(it)} if isinstance(it, dict) else it for it in items]
    return {**rep, "extras": {**rep["extras"], "disk-usage": {**block, "items": items}}}
