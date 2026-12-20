"""Команда "как освободить вручную" у пунктов разбора диска (helper diskusage-setup).

Helper кладет в каждый пункт блока extras["disk-usage"] готовую строку fix, панель показывает
ее админу как "sudo <fix>" для копирования. Строку пишет нода: взломанная нода подложила бы туда
любую команду, и админ выполнил бы ее от root. Поэтому панель строку ноды не берет вообще: на
приеме отчета (clean_report) и при выдаче в API (view, для отчетов, сохраненных раньше) fix
собирается заново из id и path пункта по тем же шаблонам, что в agent/diskusage-setup.sh.
Неизвестный id, путь вне своего места или с опасными символами - fix пустой, подсказки нет.
"""
from __future__ import annotations

import posixpath
import re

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
}
# dnf-cache: команду выбирает путь кэша
_DNF = {"/var/cache/dnf": "dnf clean all", "/var/cache/yum": "yum clean all"}
_MAX_PATH = 4096
# управляющие символы (C0, DEL, C1) и разделители строк Unicode: в терминале они меняют то,
# что видит и копирует человек
_BAD_CHARS = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029']")
_HEX = r"[0-9a-f]{64}"
_CONTAINER_LOG = re.compile(rf"(?:/[^/]+)*/containers/({_HEX})/\1-json\.log")
_HOME_RESTIC = re.compile(r"/home/[^/]+/\.cache/restic")
_RESTIC = ("/root/.cache/restic", "/var/cache/restic")


def safe_path(p: object) -> str | None:
    """Путь, годный для подстановки в '...': абсолютный, нормализованный, без кавычки и
    управляющих символов. None - не годен."""
    if not isinstance(p, str) or not p.startswith("/") or p.startswith("//") or len(p) > _MAX_PATH:
        return None
    if _BAD_CHARS.search(p) or posixpath.normpath(p) != p or p == "/":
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
        if p.startswith("/var/log/") and p != "/var/log/journal" and not p.startswith("/var/log/journal/"):
            return f"truncate -s 0 '{p}'"
    elif iid in ("tmp-dir", "vartmp-dir"):
        # как в helper'е: удаление целиком предлагается, только когда свежих файлов внутри нет
        if item.get("fresh") is False and _child_of(p, "/tmp" if iid == "tmp-dir" else "/var/tmp"):
            return f"rm -rf '{p}'"
    elif iid == "restic-cache":
        if p in _RESTIC or _HOME_RESTIC.fullmatch(p):
            return f"rm -rf '{p}'"
    elif iid == "container-log":
        # корень docker берется из docker info и бывает не /var/lib/docker
        if _CONTAINER_LOG.fullmatch(p):
            return f"truncate -s 0 '{p}'"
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
