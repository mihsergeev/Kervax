"""Потолок заглушек (alert_mutes) сервера и монитора.

Список был без потолка: два запроса по 10 МБ от редактора одной группы раздули GET /api/servers у
любого зрителя до 20 МБ. Но и жесткая длина ключа в схеме ломала живое: ключ крона
"cron:<где>|<команда>" длиной в команду, а форма сервера шлет список целиком - сервер с уже
заглушенным длинным кроном нельзя было сохранить и даже снять заглушку. Поэтому проверяется только
то, что ДОБАВЛЯЕТСЯ: новые ключи - не длиннее MUTE_KEY_MAX, и список не растет сверх MUTES_MAX
ключей и MUTES_CHARS символов. Что уже лежит в базе, сохраняется и снимается как есть.
"""
from __future__ import annotations

from fastapi import HTTPException, status

# строка crontab у Vixie cron - до 1000 байт, у cronie больше, но длиннее 4 КБ команд не видели
MUTE_KEY_MAX = 4096
# ключи ставят по одному пункту или списком пунктов одного сервера (обновления ОС, порты)
MUTES_MAX = 1000
MUTES_CHARS = 256_000
# Полный список (форма сервера, монитора) и remove: сколько элементов вообще разбирать. Тело до 4 МБ
# (nginx) вместило бы миллион коротких ключей до check_added. 10 000 - с запасом над потолком
# MUTES_MAX: и уже раздутый до него список сохраняется. Длину ключа здесь не ограничиваем: лежащие
# ключи любой длины должны сниматься, объем держит размер тела
MUTES_LIST_MAX = 10 * MUTES_MAX


def check_added(before, after) -> list[str]:
    """after без повторов; 422, если он добавляет к before слишком длинный ключ или раздувает
    список. Писать в базу - то, что вернула: иначе миллион повторов уже лежащего ключа прошел бы."""
    old = {k for k in before or [] if isinstance(k, str)}
    keys = list(dict.fromkeys(after or []))
    if any(len(k) > MUTE_KEY_MAX for k in keys if k not in old):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT,
                            f"Ключ заглушки длиннее {MUTE_KEY_MAX} символов")
    n_old = len(old)
    if len(keys) > MUTES_MAX and len(keys) > n_old:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"Слишком много заглушек (больше {MUTES_MAX})")
    size = sum(len(k) for k in keys)
    if size > MUTES_CHARS and size > sum(len(k) for k in old):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Слишком большой список заглушек")
    return keys
