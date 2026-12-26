"""Почему не включился дамп базы: причина отказа не должна приходить пустой.

Кнопка "включить дамп" идет через helper backup-setup на ноде: он снимает пробный дамп и при
отказе отвечает "the dump probe failed, dumps were NOT enabled: <причина>". До 0.38 почти все
проверки отправляли ошибку в /dev/null вместе с выводом, и причина приходила пустой: в панели
под кнопкой после "дампы НЕ включены:" стоял прочерк. Так было на ноде с MySQL 8 на хосте: root
без пароля не пускали, а что упало, не видел никто.

Helper'ы на нодах обновляются не сразу, поэтому пустую причину от старого helper'а панель
дописывает сама, когда агент присылает результат: какая версия на ноде, что она теряет ошибку и
что ее надо обновить. Фраза в стиле helper'а (по-английски), на язык интерфейса ее переводит
фронт (frontend/src/helperText.ts) и добавляет готовые команды под эту панель.
"""

from __future__ import annotations

PROBE_PREFIX = "the dump probe failed, dumps were NOT enabled:"
# с этой версии helper всегда пишет причину отказа (agent/backup-setup.sh)
REASON_SINCE = "0.38"
_DUMP_ACTIONS = ("dump_setup", "dump_remove")

# Слова helper'а backup-setup 0.62 о включенном дампе (agent/backup-setup.sh, cmd_get_config).
# warn - чего в последнем дампе нет, слова через пробел
WARN = {
    "routines": "дамп снят без процедур и функций, не хватило прав",
    "events": "дамп снят без событий, не хватило прав",
    "dbprops": "дамп снят без прав и настроек самих баз (GRANT, ALTER DATABASE SET)",
    "space": "дамп снят, но свободного места после него меньше порога",
}
# legacy - почему скрипт дампа остался прежним, когда helper обновили
LEGACY = {
    "edited": "скрипт дампа изменен руками и не обновлен, включите дамп заново",
    "unsafe": "скрипт дампа доступен на запись не только root и не обновлен",
    "foreign": "скрипт дампа создан не helper'ом и не обновлен",
    "target": "на ноде несколько баз Grafana, непонятно, чью базу снимать",
    "failed": "пересобрать скрипт дампа не удалось",
    "broken": "скрипт дампа пустой или обрезан, дамп не снимается: включите его заново",
}
# Дампы, которые базу целиком не восстановят. Это не поломка: дамп снят, как задуман, но "дамп есть"
# без этих слов читается как "данные в безопасности"
PARTIAL = {
    "ch": "только схема, данные таблиц бэкапьте отдельно",
    "rabbitmq": "только определения (очереди, пользователи, политики), без сообщений",
}
_OWN_SCRIPT = ("edited", "foreign", "unsafe")


def warn_lines(d: dict) -> list[str]:
    """Что не так с последним снятым дампом. Незнакомое слово (helper новее панели) - как есть."""
    return [WARN.get(w) or f"замечание к дампу: {w}" for w in str(d.get("warn") or "").split()]


def legacy_line(d: dict) -> str:
    w = str(d.get("legacy") or "").strip()
    return (LEGACY.get(w) or f"скрипт дампа не обновлен: {w}") if w else ""


def partial_line(code: str, d: dict) -> str:
    """Чего в дампе этого движка не бывает, хвостом к строке про дамп. Про свой скрипт владельца
    панель не знает, что он снимает, и молчит."""
    return f": {PARTIAL[code]}" if code in PARTIAL and str(d.get("legacy") or "") not in _OWN_SCRIPT else ""


def remarks(d: dict) -> list[str]:
    return [*warn_lines(d), *([x] if (x := legacy_line(d)) else [])]


def _ver(v: object) -> tuple[int, ...]:
    """'0.37' -> (0, 37); покомпонентно, как в api/servers._ver_key. Нечисловое - древнее всего."""
    try:
        return tuple(int(p) for p in str(v or "").strip().split("."))
    except ValueError:
        return (0,)


def _no_reason(helper_ver: str, engine: str, container: str) -> str:
    ver = helper_ver or "unknown"
    # слот как у helper'а: движок или движок@контейнер (по нему фронт дает команду проверки руками)
    slot = f"{engine or 'unknown'}@{container}" if container else (engine or "unknown")
    head = f"no reason came from backup-setup {ver} for {slot}"
    if helper_ver and _ver(helper_ver) >= _ver(REASON_SINCE):
        return head
    out = f"{head}: helpers before {REASON_SINCE} lose the error of the check, update it"
    # Найденный случай: MySQL 8 на хосте пускает root только с паролем, а старый helper входил
    # только как root. С 0.38 он входит через debian.cnf или /root/.my.cnf
    if engine == "mysql" and not container:
        out += f" (MySQL on the host: {REASON_SINCE} also logs in through /etc/mysql/debian.cnf or /root/.my.cnf)"
    return out


def fill_dump_reason(action: str, ok: bool, output: str, payload: dict | None,
                     setup_versions: dict | None) -> str:
    """Результат команды дампа с непустой причиной отказа. Успех, другие команды и отказ с
    причиной возвращаются как пришли."""
    if ok or action not in _DUMP_ACTIONS:
        return output
    out = (output or "").strip()
    probe_empty = out.rstrip(" :") == PROBE_PREFIX.rstrip(" :")
    if out and not probe_empty:
        return output
    p = payload or {}
    helper_ver = str((setup_versions or {}).get("backup-setup") or "")
    reason = _no_reason(helper_ver, str(p.get("engine") or ""), str(p.get("container") or ""))
    return f"{PROBE_PREFIX} {reason}" if probe_empty else reason
