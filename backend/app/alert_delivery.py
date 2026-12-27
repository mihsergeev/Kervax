"""Durable ownership of alert transitions, separate from confirmed delivery.

Telegram has no sendMessage idempotency key. A persisted attempt with a lost
response remains uncertain; a retry may produce a copy. Attempts are delayed,
bounded and visible, rather than re-created on every observation of an incident.
Credentials are resolved at send time and never copied into the journal.
"""
from __future__ import annotations

import asyncio
import contextvars
import hashlib
import html
import json
import inspect
import logging
import re
import time
import uuid
from collections import defaultdict
from datetime import datetime, timedelta, timezone

from sqlalchemy import exists, or_, select, update
from sqlalchemy.orm import aliased

from app import alert_category, alert_mode
from app import notification_store as store
from app.models import AlertEvent, AppSetting, Check, CheckIncident, NotificationDelivery, NotificationEvent, NotificationStream, NotificationTransport, Server, TgAlert, User

log = logging.getLogger("kervax.alert_delivery")
_monotonic = time.monotonic
_FIELDS = ("section", "group", "kind", "target", "recovery", "ref", "full", "line", "mutes")
# стадия сборщика, в пульсе которой видна деградация доставки (collector_loop, то же имя)
DELIVERY_STAGE = "доставка уведомлений"
# пометка в настройке доставки личного чата учетки без галки "может читать логи" (_configuration)
_LOGS_CLOSED = "_logs_closed"
# сбой пачки до POST, не привязанный к строке: отсрочка всей пачки
_BUNDLE_DELAY = 120
# снуз, под который попало ждущее сообщение, могут снять раньше срока: перепроверяем не реже
_DEFER_CHECK = timedelta(minutes=5)
# тревогу заглушили, а другому получателю она уходит прямо сейчас: узнаем, дошла ли, и решим (_forget_unsaid)
_IN_FLIGHT = timedelta(seconds=30)
# страховка копии отказа группы в основной чат: только отказы не старше этого (_reconcile_rejected).
# Она нужна лишь на падение процесса между записью отказа и копией: поздно настроенный основной чат
# не получает устаревшую копию
_FALLBACK_WINDOW = timedelta(minutes=10)
# Остановка планировщика (SIGTERM, выкладка), ставит collector_loop: и его стадии, и бот (tg_bot)
# новых POST не начинают и не повторяют, строки остаются в очереди до старта. Отменить уже
# начатый POST нельзя без риска дубля: Telegram мог принять сообщение. Его доводим и записываем
STOP: contextvars.ContextVar[asyncio.Event | None] = contextvars.ContextVar("kervax_delivery_stop", default=None)
# POST с записью исхода, которые идут сейчас: остановка ждет их (settle), отмена их не обрывает
_in_flight: set[asyncio.Future] = set()
# Отправка после выхода из-под блокировки: вызывающий, который держит блокировку наблюдения и приема
# (advisory lock серверных алертов, collector.evaluate_servers), ставит сюда список. dispatch тогда только
# принимает в очередь и записывает свою пачку; проходы с POST идут после снятия блокировки (deferred_drain),
# по одному на пачку в порядке dispatch, как шли бы сразу. Двойную отправку исключает аренда строки
# доставки, а не эта блокировка
DEFER: contextvars.ContextVar[list | None] = contextvars.ContextVar("kervax_delivery_defer", default=None)


def _hash(*parts) -> str:
    return hashlib.sha256(json.dumps(parts, sort_keys=True, ensure_ascii=False,
                                     separators=(",", ":")).encode()).hexdigest()


def _utc(value) -> datetime:
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def pack(message) -> dict:
    payload = {"text": str(message)}
    payload.update({key: getattr(message, key) for key in _FIELDS if hasattr(message, key)})
    for key in ("notice", "listen_episodes", "resolves"):
        if hasattr(message, key):
            payload[key] = getattr(message, key)
    return payload


def unpack(payload):
    from app import alerts
    message = alerts.Msg(payload["text"], **{key: payload[key] for key in _FIELDS if key in payload})
    for key in ("notice", "listen_episodes", "resolves"):
        if key in payload:
            setattr(message, key, payload[key])
    return message


def atoms(message):
    parts = getattr(message, "parts", None)
    if not parts:
        return [message]
    return [atom for part in parts for atom in atoms(part)]


def metadata(message, now: datetime) -> dict:
    """Producer identities precede notes, digests, storm merging and HTML edits."""
    notice = dict(getattr(message, "notice", None) or {})
    if not notice.get("stream"):
        identity = [getattr(message, key, "") for key in ("section", "kind", "ref", "target")]
        # Unstructured one-shot callers do not acquire an accidental permanent
        # incident merely because two people requested the same test message.
        if not any(identity):
            notice["occurrence"] = uuid.uuid4().hex
        notice["stream"] = "legacy:" + _hash(identity)
    notice.setdefault("phase", "recovery" if getattr(message, "recovery", False) else "fire")
    notice.setdefault("members", sorted(set(getattr(message, "mutes", None) or [])))
    notice.setdefault("level", 2 if str(message).startswith(("🔴", "🔥")) else 1)
    notice["observed_at"] = _utc(notice.get("observed_at") or now)
    return notice


def _telegram_identity(api, token, chat):
    transport = _hash("telegram", (api or "https://api.telegram.org").rstrip("/"), token)
    return _hash(transport, str(chat)), transport


async def recipients(factory, cfg: dict, message) -> list[dict]:
    from app import alerts
    token, api = cfg.get("telegram_token") or "", cfg.get("telegram_api") or ""
    found = {}

    def add(chat, current_token, target):
        if not chat or not current_token:
            return
        key, transport = _telegram_identity(api, current_token, chat)
        target = {**target, "type": "telegram", "chat": str(chat)}
        # A personal subscription and a common route can name the same actual
        # chat. One HTTP request satisfies both without weakening route scope.
        if key not in found or target.get("required"):
            found[key] = {"key": key, "transport": transport, "target": target}

    main = str(cfg.get("telegram_chat") or "")
    for chat in alerts.chats_for(cfg, message) if token else []:
        add(chat, token, {"bot": "common", "required": True,
                          "route": "main" if str(chat) == main else "group"})
    if cfg.get("webhook"):
        key = _hash("webhook", cfg["webhook"])
        found[key] = {"key": key, "transport": key,
                      "target": {"type": "webhook", "required": True}}
    async with factory() as session:
        users = list(await session.scalars(select(User).where(User.tg_alerts.is_(True), User.tg_chat_id != "")))
    for user in users:
        if alerts.wants(user, message):
            own = bool(user.tg_token) and user.tg_token != token
            add(user.tg_chat_id, user.tg_token or token,
                {"bot": "personal" if own else "common", "user_id": user.id,
                 "route": "personal", "required": False})
    return list(found.values())


async def admit(factory, cfg, messages, threshold, parse_mode, now, on_accept=None):
    from app import alerts, settings_store
    specs, origins = [], []
    for index, message in enumerate(messages):
        parts = atoms(message)
        envelope = pack(message) if getattr(message, "parts", None) else None
        streams = sorted(metadata(atom, now)["stream"] for atom in parts)
        for part_index, atom in enumerate(parts):
            notice = metadata(atom, now)
            destinations = await recipients(factory, cfg, atom)
            if not destinations:
                continue
            packed = pack(atom)
            packed["notice"] = {**notice, "observed_at": notice["observed_at"].isoformat()}
            payload = {"message": packed, "parse_mode": parse_mode, "threshold": threshold,
                       "batch_order": index * 10000 + part_index}
            if envelope:
                payload.update(envelope=envelope, envelope_streams=streams,
                               envelope_key=_hash(envelope, streams))
            specs.append({**notice, "payload": payload, "recipients": destinations})
            origins.append(index)
    called = False
    callbacks = set()
    expected = {index: origins.count(index) for index in set(origins)}

    async def callback(session, index, event_id):
        nonlocal called
        callbacks.add(index)
        spec = specs[index]
        message = unpack(spec["payload"]["message"])
        if (spec["phase"] != "recovery" and alerts.dup_paused(cfg) and alerts.critical(message)
                and alerts.route_hits(cfg, message) and any(r["target"].get("route") == "main"
                                                          for r in spec["recipients"])):
            pairs = [list(pair) for pair in alerts._pairs(message)]
            await settings_store.update_main_passed(
                session, lambda current: current + [pair for pair in pairs if pair not in current])
        complete = {original for original in expected if sum(
            origins[item] == original for item in callbacks) == expected[original]}
        if on_accept is not None and len(inspect.signature(on_accept).parameters) > 1:
            await on_accept(session, complete)
        elif on_accept is not None and not called and len(callbacks) == len(specs):
            # Admission is one transaction for the complete batch. The observer
            # patch and every recipient job either commit together or roll back.
            await on_accept(session)
            called = True

    ids = await store.admit(factory, specs, now, callback=callback)
    accepted, event_map = set(), defaultdict(list)
    for index, event_id in zip(origins, ids, strict=True):
        event_map[index].append(event_id)
    for index, events in event_map.items():
        if events and all(event is not None for event in events):
            accepted.add(index)
    return accepted, dict(event_map)


async def _configuration(factory, cfg, row, message):
    from app import alerts
    # An admitted snapshot does not grant its old recipients access after the
    # object moves to another group. Keep the journal text and identity intact.
    group_changed = False
    async with factory() as session:
        known, source = await _source(session, message)
        if known:
            if source is None or not source.enabled:
                return False
            group_changed = (source.group_name or "") != message.group
            current = alerts.Msg(str(message))
            current.__dict__.update(message.__dict__)
            current.group = source.group_name or ""
            message = current
    target = row["target"]
    if target["type"] == "webhook":
        if not cfg.get("webhook") or _hash("webhook", cfg["webhook"]) != row["recipient_key"]:
            return None
        return {**cfg, "telegram_token": "", "telegram_chat": ""}
    token = cfg.get("telegram_token") or ""
    if target.get("route") == "fallback" and target["chat"] != str(cfg.get("telegram_chat") or ""):
        return None
    if target.get("user_id") is not None:
        async with factory() as session:
            user = await session.get(User, target["user_id"])
        if user is None or not user.tg_alerts:
            return None
        if not alerts.wants(user, message):
            return False if group_changed else None
        if str(user.tg_chat_id) != target["chat"]:
            return None
        token = user.tg_token or token
        if alerts.logs_closed(user):
            # строки логов с ноды уберутся из текста перед отправкой (_post_owned), история - как есть
            key, transport = _telegram_identity(cfg.get("telegram_api"), token, target["chat"])
            if not token or key != row["recipient_key"] or transport != row["transport_key"]:
                return None
            return {**cfg, "telegram_token": token, "telegram_chat": target["chat"], "webhook": "", _LOGS_CLOSED: True}
    elif target.get("route") in ("main", "group"):
        owned_main = target.get("recovery_owned") and target["route"] == "main" and (
            str(cfg.get("telegram_chat") or "") == target["chat"])
        if not owned_main and target["chat"] not in {str(chat) for chat in alerts.chats_for(cfg, message)}:
            return False if group_changed else None
    key, transport = _telegram_identity(cfg.get("telegram_api"), token, target["chat"])
    if not token or key != row["recipient_key"] or transport != row["transport_key"]:
        return None
    return {**cfg, "telegram_token": token, "telegram_chat": target["chat"], "webhook": ""}


async def _source(session, message):
    """Resolve only explicit producer IDs or an unambiguous legacy object ref."""
    notice = getattr(message, "notice", None) or {}
    for field, model in (("check_id", Check), ("source_id", Server)):
        if notice.get(field) is not None:
            value = notice[field]
            try:
                identity = int(value) if not isinstance(value, bool) else 0
            except (TypeError, ValueError):
                identity = 0
            return True, await session.get(model, identity) if identity > 0 else None
    match = re.fullmatch(r"(srv|chk):([0-9]+)", str(getattr(message, "ref", "") or ""))
    if match:
        return True, await session.get(Server if match[1] == "srv" else Check, int(match[2]))
    return False, None


def _active_until(value, now):
    try:
        value = datetime.fromisoformat(value) if isinstance(value, str) else value
        value = _utc(value) if value is not None else None
    except (TypeError, ValueError, AttributeError):
        return None
    return value if value is not None and value > now else None


async def _episode_fires(session, row) -> tuple[list, bool]:
    """События беды в эпизоде этой строки и могло ли хоть одно дойти до человека ("attention" без
    неясных попыток - канал отказал, не дошло)."""
    fires = list(await session.scalars(select(NotificationEvent).where(
        NotificationEvent.stream_key == row["stream_key"], NotificationEvent.episode == row["episode"],
        NotificationEvent.phase != "recovery").order_by(NotificationEvent.seq)))
    said = bool(fires) and bool(await session.scalar(select(NotificationDelivery.id).where(
        NotificationDelivery.event_id.in_([event.id for event in fires]),
        or_(NotificationDelivery.status.in_(("confirmed", "uncertain")),
            NotificationDelivery.uncertain_count > 0)).limit(1)))
    return fires, said


def _same_place(job, key: str, target: dict) -> bool:
    """Тот же получатель: ключ, чат через другого бота или вебхук, которому сменили адрес (он один)."""
    was = job.target or {}
    return job.recipient_key == key or bool(target.get("chat")) and was.get("chat") == target["chat"] \
        or target.get("type") == "webhook" and was.get("type") == "webhook"


def _heard(jobs, key: str, target: dict) -> bool | None:
    """Дошла ли тревога (jobs) до получателя, None - ему ее не посылали."""
    own = [job for job in jobs if job.recipient_key == key] or [job for job in jobs if _same_place(job, key, target)]
    return any(job.status != "superseded" or job.uncertain_count or (job.target or {}).get("superseded_by")
               for job in own) if own else None


async def _fire_jobs(session, row) -> list:
    """Кому посылали тревогу, об отбое которой эта строка."""
    if not row.get("stream_key"):
        return []
    fires, _said = await _episode_fires(session, row)
    return list(await session.scalars(select(NotificationDelivery).where(
        NotificationDelivery.event_id.in_([event.id for event in fires]))))


async def _cancelled_here(session, row) -> bool:
    """Отбой получателю, которому тревогу отменили (заглушили, пока его канал лежал), хотя до других она
    дошла: "восстановилось" о том, чего он не слышал. Тревогу ему и не посылали - row["newcomer"] (_told_beside).
    Сведений о доставке нет - отбой уходит."""
    jobs = await _fire_jobs(session, row)
    if not jobs:
        return False
    heard = _heard(jobs, row["recipient_key"], row.get("target") or {})
    row["newcomer"] = heard is None
    return heard is False


async def _told_beside(factory, cfg, row, message) -> bool:
    """Получателя завели уже после тревоги. Отбой ему не нужен, если этот же отбой уходит кому-то из слышавших.
    Не уходит никому (сервер перенесли в другую группу, чат стал супергруппой с новым номером) - пусть узнают тут."""
    async with factory() as session:
        jobs = await _fire_jobs(session, row)
        beside = [job for job in await session.scalars(select(NotificationDelivery).where(
            NotificationDelivery.event_id == row["event_id"], NotificationDelivery.id != row["id"],
            NotificationDelivery.status.in_(("pending", "sending", "confirmed", "uncertain"))))
            if _heard(jobs, job.recipient_key, job.target or {})]
    for job in beside:
        # строка есть и у прежнего получателя, которого в настройках уже нет
        if job.status in ("confirmed", "uncertain") or await _configuration(factory, cfg, {
                "target": job.target, "recipient_key": job.recipient_key, "transport_key": job.transport_key}, message):
            return True
    return False


async def _unsaid_recovery(session, row, message, source) -> bool:
    """Отбой, а сама беда до чата не дошла: пока ждала очереди, сервер перевели в тихий режим и ее
    отменили. Режим с тех пор могли вернуть. Отбой об аварии уходит. Так же - если тревогу отменили
    по другой причине (заглушили, пока канал лежал): не дошла ни до кого."""
    if not row.get("stream_key"):
        return False
    fires, said = await _episode_fires(session, row)
    if said:
        return False
    if (getattr(message, "notice", None) or {}).get("unsaid"):
        return True  # отменена вся (alert_mode.split_recoveries); событий беды в ленте может уже не быть
    for event in fires:
        fire = unpack(event.payload["message"])
        if alert_mode.quiet_message(alert_mode.of(source), fire.kind, getattr(fire, "notice", None), str(fire)):
            continue
        jobs = list(await session.scalars(select(NotificationDelivery).where(
            NotificationDelivery.event_id == event.id)))
        if not jobs or not all((job.target or {}).get("mode_changed") or (
                job.status == "superseded" and not (job.target or {}).get("superseded_by")) for job in jobs):
            return False
    return bool(fires)


async def _mark_unsaid(factory, cancelled) -> None:
    """Отметить промолчанным то, что отменил режим сервера (app/alert_mode.py). Без отметки ушел бы
    отбой без алерта. О прежнем в этом эпизоде сказали или после строки есть новое событие - не
    трогаем: отбой нужен, а решает последнее событие."""
    for row, message in cancelled:
        async with factory() as session, session.begin():
            fires, said = await _episode_fires(session, row)
            _known, server = await _source(session, message)
            if said or not fires or fires[-1].id != row["event_id"] or not isinstance(server, Server):
                continue
            await session.refresh(server, with_for_update=True)  # состояние тем временем пишет и сборщик
            server.alert_state = alert_mode.cancelled(server.alert_state or {}, message)


def _names(event) -> set[str]:
    return {str(member).rpartition("|level:")[0] or str(member) for member in event.members or []}


async def _forget_unsaid(factory, cancelled, owner: str) -> list[int]:
    """Тревогу заглушили насовсем, пока она ждала отправки, и о беде не узнал никто. Сборщик считает ее
    объявленной и после снятия заглушки молчал бы, пока беда не пройдет. Возвращаем состояние до алерта: под
    заглушкой новое не пишется, а переживет беда заглушку - придет обычной тревогой. Дошла хотя бы до одного
    получателя - не трогаем: он ждет отбоя, а не второй тревоги. О беде сказано раньше, а не дошло только, что
    стало хуже или сломалось еще одно, - возвращаем к сказанному.

    В ответе - строки, о которых решать рано: другому получателю та же беда уходит прямо сейчас."""
    from app import collector

    mine, later = {row["id"] for row, _ in cancelled}, []
    for row, message in cancelled:
        if row["phase"] != "fire" or not row.get("stream_key"):
            continue
        async with factory() as session, session.begin():
            # замки в том же порядке, что у приема алертов (store.admit): лента, потом источник
            stream = await session.get(NotificationStream, row["stream_key"], with_for_update=True)
            if stream is None or stream.phase != "fire" or stream.episode != row["episode"]:
                continue  # эпизод уже закрыт
            fires, _said = await _episode_fires(session, row)
            event = next((event for event in fires if event.id == row["event_id"]), None)
            jobs = list(await session.scalars(select(NotificationDelivery).where(
                NotificationDelivery.event_id.in_([event.id for event in fires]))))
            if event is None:
                continue
            if any(job.status == "sending" and job.lease_owner != owner for job in jobs):
                later.append(row["id"])
                continue
            heard = {job.event_id for job in jobs if job.status in ("confirmed", "uncertain") or job.uncertain_count
                     or (job.target or {}).get("superseded_by")}
            if event.id in heard:
                continue
            # другие тревоги эпизода: дошли, еще уйдут (заглушат и их - решит их строка) или о доставке не известно
            waits = {job.event_id for job in jobs if job.id not in mine and job.status in ("pending", "sending")}
            known = {job.event_id for job in jobs}
            kept = [other for other in fires if other.id != event.id and (
                other.id in heard or other.id in waits or other.id not in known)]
            notice = getattr(message, "notice", None) or {}
            _known, source = await _source(session, message)
            if source is None:
                continue
            fresh = _names(event)
            if message.kind not in collector._NAMES_ARE_NEWS:  # noqa: SLF001 - у них в событии только новые имена
                fresh -= {name for other in fires if other.seq < event.seq for name in _names(other)}
            said = max((int(other.level or 0) for other in kept), default=0)
            await session.refresh(source, with_for_update=True)  # состояние тем временем пишет и сборщик
            if not isinstance(source, Server):
                if not await collector.site_unannounced(session, source, notice, fresh, bool(kept)):
                    continue
            elif kept or message.kind == "backup_unmonitored":
                source.alert_state = collector.partly_unannounced(
                    source.alert_state or {}, message.kind, fresh, int(event.level or 0), said)
            else:
                source.alert_state = collector.unannounced(source.alert_state or {}, message.kind, notice.get("instance"))
            if kept:
                stream.members = [m for m in stream.members or [] if (str(m).rpartition("|level:")[0] or str(m)) not in fresh]
                stream.level = min(int(stream.level or 0), said)
                continue
            store.close_row(stream)
            for other in fires:
                if other.phase == "fire":
                    other.occurrence = None  # та же беда (инцидент монитора) придет новой тревогой
    return later


async def _source_policy(session, row, message, now):
    """True sends, False cancels, a timestamp defers without a POST attempt.

    These are explicit operator policies, not a fresh condition evaluation:
    queued historical incidents remain meaningful after their condition clears.
    """
    from app import collector

    known, source = await _source(session, message)
    if known and (source is None or not source.enabled):
        return False
    recovery = row["phase"] == "recovery"
    if row["phase"] == "fire" and row.get("stream_key") and await store.closed_silently(
            session, row["stream_key"], row["episode"]):
        return False
    if not recovery and row.get("uncertain_count") and row.get("tg_alert_id"):
        button = await session.get(TgAlert, row["tg_alert_id"])
        if button is not None and button.messages:
            receipts = list(await session.scalars(select(NotificationDelivery).where(
                NotificationDelivery.event_id == row["event_id"], NotificationDelivery.status == "confirmed",
                NotificationDelivery.message_id.is_not(None))))
            verified = any(any(str(receipt.get("chat")) == str(job.target.get("chat"))
                               and str(receipt.get("id")) == str(job.message_id)
                               for receipt in button.messages) for job in receipts
                           if job.target.get("bot") == "common")
            occurred = _utc(row["occurred_at"])
            if verified and ((button.acked_by and button.acked_at and _utc(button.acked_at) >= occurred) or (
                    button.resolved_at and _utc(button.resolved_at) >= occurred)):
                return False
            # A reused site-group button may predate a new fact. Its old mute
            # cannot cancel that fact; current source/item policy handles it.
            if verified and (button.undo or {}).get("mute") and _utc(button.ts) >= occurred:
                return False
    if source is None:
        return True
    if recovery:
        return not await _cancelled_here(session, row) and not (
            isinstance(source, Server) and await _unsaid_recovery(session, row, message, source))
    kind, level = message.kind, int(row.get("level") or 0)
    permanent = set(source.alert_mutes or [])
    if collector._muted(kind, level, permanent):
        row["mute_cancelled"] = True  # _forget_unsaid
        return False
    keys = set(getattr(message, "mutes", None) or [])
    notice = getattr(message, "notice", None) or {}
    # сервер перевели в тихий режим, пока сообщение ждало очереди (повторы сверяет бот, _srv_wanted)
    if isinstance(source, Server) and not (row.get("payload") or {}).get("action") and alert_mode.quiet_message(
            alert_mode.of(source), kind, notice, str(message)):
        row["mode_cancelled"] = True  # об этом не сказали: _mark_unsaid
        return False
    if isinstance(source, Server) and notice.get("instance"):
        prefix = {"unit_loop": "unit:", "queue": "qstuck:"}.get(kind)
        if prefix:
            keys.add(prefix + str(notice["instance"]))
    if keys and keys.issubset(permanent):
        row["mute_cancelled"] = True
        return False
    # Сервисные алерты сервера молчат (app/alert_category.py): бессрочно - как мьют, на срок - как снуз.
    # В алерте есть инфраструктурный юнит (docker, kubelet, sshd) - он devops и идет. Его ищем и в
    # участниках: новый упавший юнит приложения при объявленном docker.service коллектор шлет, ключ у
    # сообщения - только новый (alert_category.infra_keys, collector.muted_kinds - одно правило)
    svc_on, svc_until = alert_category.mute(source, now) if isinstance(source, Server) else (False, None)
    svc_on = svc_on and alert_category.service(kind) and not alert_category.infra_keys(kind, keys, notice)
    if svc_on and svc_until is None:
        row["mute_cancelled"] = True
        return False
    deadlines = [svc_until] if svc_on else []
    if until := _active_until(source.snooze_until, now):
        deadlines.append(until)
    snoozes = (source.alert_snoozes or {}) if isinstance(source, Server) else {}
    active = {key: until for key, value in snoozes.items() if (until := _active_until(value, now))}
    deadlines.extend(until for key, until in active.items() if collector._muted(kind, level, {key}))
    remaining = keys - permanent
    if remaining and remaining.issubset(active):
        # One unblocked fact is sufficient to keep an aggregate deliverable.
        deadlines.append(min(active[key] for key in remaining))
    if deadlines:
        return max(deadlines)
    allowed_keys = remaining - active.keys()
    if keys and allowed_keys != keys:
        message.delivery_replacement = _filtered_message(source, row, message, sorted(allowed_keys), now)
    return True


def _filtered_message(source, row, original, facts, now):
    """A partial snapshot cannot safely reuse prose describing hidden siblings."""
    from app import alerts, settings_store, tg_fmt
    name = source.name if source is not None else "Объект уведомления"
    kinds = settings_store.SITE_ALERT_KINDS if isinstance(source, Check) else settings_store.SERVER_ALERT_KINDS
    label = kinds.get(original.kind, (original.kind, ""))[0]
    icon = "✅" if row["phase"] == "recovery" else tg_fmt.LEVEL.get(int(row.get("level") or 0), "⚠️")
    facts = list(dict.fromkeys(str(value) for value in facts))
    detail = ", ".join(html.escape(value) for value in facts) or "Разрешенная часть события"
    text = f"{icon} <b>{html.escape(name)}</b>\n<b>{html.escape(label)}</b>\n{detail}"
    message = alerts.Msg(text, original.section, original.group, original.kind, name,
                         row["phase"] == "recovery", original.ref, full=text,
                         line=f"{icon} {html.escape(name)}: {html.escape(label)} - {detail}", mutes=facts)
    message.notice = {**(getattr(original, "notice", None) or {}), "members": facts,
                      "delivery_filtered": True}
    if episodes := getattr(original, "listen_episodes", None):
        message.listen_episodes = {key: value for key, value in episodes.items()
                                   if "listen:" + key.removeprefix("tcp:") in facts}
    return _delivery_note(message, row, now)


async def _filter_envelopes(factory, allowed, now):
    """Folded atoms can share their parent's prose, even after it is rejected."""
    groups = defaultdict(list)
    for item in allowed:
        if key := item[0]["payload"].get("envelope_key"):
            groups[key].append(item)
    replace = set()
    for peers in groups.values():
        if any((getattr(message, "notice", None) or {}).get("behind") for _, message, _ in peers):
            continue  # текст собирается на получателя (_behind_views)
        streams = sorted((getattr(message, "notice", None) or {}).get("stream", "")
                         for _, message, _ in peers)
        if streams != peers[0][0]["payload"].get("envelope_streams") or any(
                (getattr(message, "notice", None) or {}).get("delivery_filtered") for _, message, _ in peers):
            replace.update(row["id"] for row, _, _ in peers)
    result = []
    async with factory() as session:
        for row, message, configuration in allowed:
            if row["id"] in replace:
                _, source = await _source(session, message)
                facts = message.mutes or row.get("members") or []
                message = _filtered_message(source, row, message, facts, now)
            result.append((row, message, configuration))
    return result


async def _sees(factory, cfg, row, scopes) -> set[tuple[str, str]]:
    """Какие (раздел, группа) получатель видит. Основной чат и вебхук видят все: это канал админа."""
    from app import alerts
    target = row["target"]
    if target.get("type") == "webhook" or target.get("route") in ("main", "fallback"):
        return set(scopes)
    if target.get("user_id") is not None:
        async with factory() as session:
            user = await session.get(User, target["user_id"])
        return {x for x in scopes if user is not None and alerts.wants(user, alerts.Msg("", *x))}
    return {x for x in scopes if target.get("chat") in map(str, alerts.chats_for(cfg, alerts.Msg("", *x)))}


async def _behind_views(factory, cfg, allowed, now) -> None:
    """Сводка о стоящем за заглушенным сервером (app/behind.py): каждому получателю - одно сообщение и
    только с теми именами, которые он видит в панели."""
    from app import behind
    groups = defaultdict(list)
    for item in allowed:
        if (getattr(item[1], "notice", None) or {}).get("behind") and item[0]["payload"].get("envelope"):
            groups[item[0]["payload"]["envelope_key"]].append(item)
    for peers in groups.values():
        row = peers[0][0]
        notice = row["payload"]["envelope"]["notice"]
        spec = notice["view"]
        scopes = {(m["section"], m["group"]) for m in spec["members"]} | {("servers", spec["root"]["group"])}
        skip = set(row["payload"]["envelope_streams"]) - {item[1].notice["stream"] for item in peers}
        # о чем сама строка доставки, получателю положено: это проверено выше
        seen = await _sees(factory, cfg, row, scopes) | {(item[1].section, item[1].group) for item in peers}
        message = behind.view(spec, seen, skip)
        if any(item[0]["target"].get("covered_events") for item in peers):
            message = message.tail("\nСообщено вместе с отбоем: уведомления не доходили.",
                                   "\nРаньше не сообщали: уведомления не доходили")
        message.parts = [item[1] for item in peers]
        message.notice = {key: value for key, value in notice.items() if key != "view"}
        delivery = {**row, "uncertain_count": max(item[0].get("uncertain_count", 0) for item in peers),
                    "occurred_at": min(item[0]["occurred_at"] for item in peers)}
        message = _delivery_note(message, delivery, now)
        for item in peers:
            item[1].behind_view = message


async def _save_policy_messages(factory, allowed, owner, now):
    """Persist the safe copy under ownership, so confirmed restart repair uses it."""
    filtered = [(row, message) for row, message, _ in allowed
                if (getattr(message, "notice", None) or {}).get("delivery_filtered")
                or row["target"].get("policy_message")]
    if not filtered:
        return True
    async with factory() as session, session.begin():
        locked = await session.execute(update(NotificationTransport).where(
            NotificationTransport.key == filtered[0][0]["transport_key"], NotificationTransport.lease_owner == owner,
            NotificationTransport.lease_until > now,
        ).values(failures=NotificationTransport.failures))
        if not locked.rowcount:
            return False
        for row, message in sorted(filtered, key=lambda pair: pair[0]["id"]):
            target = {**row["target"]}
            if (getattr(message, "notice", None) or {}).get("delivery_filtered"):
                target["policy_message"] = pack(message)
            else:
                target.pop("policy_message", None)
            target = store._target(target)
            updated = await session.execute(update(NotificationDelivery).where(
                NotificationDelivery.id == row["id"], NotificationDelivery.status == "sending",
                NotificationDelivery.lease_owner == owner, NotificationDelivery.lease_until > now,
            ).values(target=target))
            if not updated.rowcount:
                return False
            row["target"] = target
    return True


async def _wanted(factory, row, message, now):
    from app import listen_watch
    async with factory() as session:
        policy = await _source_policy(session, row, message, now)
        if policy is not True:
            return policy
        if action := row["payload"].get("action"):
            from app import alert_delivery_actions
            if not await alert_delivery_actions.wanted(session, action, now):
                return False
        episodes = getattr(message, "listen_episodes", None)
        if episodes and not message.recovery:
            sid = (getattr(message, "notice", {}) or {}).get("source_id")
            if sid is None:
                from app import alerts
                sid = alerts._listen_server(message)
            if not listen_watch.can_notify(await session.get(Server, sid), episodes, now):
                return False
    return True


async def _button(factory, cfg, event_id, message) -> int | None:
    from app import alerts, tg_buttons
    if not alerts.buttons_on(cfg) or not tg_buttons.wants_buttons(message):
        return None
    event = (await store.load_events(factory, [event_id]))[event_id]
    if event.get("tg_alert_id"):
        return event["tg_alert_id"]
    notice = getattr(message, "notice", {}) or {}
    if notice.get("edit_group"):
        from app import site_group
        async with factory() as session:
            state = await site_group.load(session)
            receipts = (state.get(notice["edit_group"]) or {}).get("msgs") or notice.get("group_messages") or []
            where = {(str(r["chat"]), r["id"]) for r in receipts}
            candidates = await session.scalars(select(TgAlert).where(TgAlert.kind == message.kind)
                                               .order_by(TgAlert.id.desc()).limit(200))
            for row in candidates:
                if any((str(r["chat"]), r["id"]) in where for r in row.messages or []):
                    return await store.set_tg_alert(factory, event_id, row.id)
    created = await tg_buttons.prepare(factory, [message])
    return await store.set_tg_alert(factory, event_id, created[0]) if 0 in created else None


async def _coalesce_closed(factory, now):
    """Replace obsolete unconfirmed fire copies with a completed-incident notice.

    The original transitions and ambiguity counters remain in the journal. Only
    an owned recovery for the same episode AND recipient can cover their jobs.
    An active HTTP lease is never cancelled underneath another sender.
    """
    await store.due(factory, now, limit=0)  # expire abandoned POSTs before consolidation
    async with factory() as session:
        keys = sorted(set(await session.scalars(select(NotificationDelivery.transport_key).join(
            NotificationEvent, NotificationDelivery.event_id == NotificationEvent.id).where(
            NotificationDelivery.status.in_(("pending", "uncertain", "attention")),
            NotificationEvent.phase == "recovery"))))
        for key in keys:
            await session.execute(update(NotificationTransport).where(NotificationTransport.key == key)
                                  .values(failures=NotificationTransport.failures))
        pairs = list((await session.execute(select(NotificationDelivery, NotificationEvent).join(
            NotificationEvent, NotificationDelivery.event_id == NotificationEvent.id).where(
            NotificationDelivery.status.in_(("pending", "uncertain", "attention")),
            NotificationEvent.phase == "recovery").order_by(NotificationDelivery.id)
            .with_for_update(of=NotificationDelivery))).all())
        for recovery, event in pairs:
            older = list((await session.execute(select(NotificationDelivery, NotificationEvent).join(
                NotificationEvent, NotificationDelivery.event_id == NotificationEvent.id).where(
                NotificationEvent.stream_key == event.stream_key,
                NotificationEvent.episode == event.episode,
                NotificationEvent.seq < event.seq,
                NotificationDelivery.recipient_key == recovery.recipient_key,
                NotificationDelivery.status.in_(("pending", "uncertain", "attention", "sending")))
                .order_by(NotificationDelivery.id).with_for_update(of=NotificationDelivery))).all())
            if any(job.status == "sending" and job.lease_until and _utc(job.lease_until) > now for job, _ in older):
                continue
            covered = list((recovery.target or {}).get("covered_events") or [])
            for job, prior in older:
                if prior.id not in covered:
                    covered.append(prior.id)
                job.status = "superseded"
                job.target = {**(job.target or {}), "superseded_by": event.id}
                job.lease_owner, job.lease_until = "", None
            if covered:
                recovery.target = {**(recovery.target or {}), "covered_events": covered}
        await session.commit()


async def _render(factory, row, now):
    from app import alerts
    # Policy is evaluated afresh against the canonical admitted facts on every
    # attempt. The saved copy describes only a confirmed wire/history snapshot.
    saved = row["target"].get("policy_message") if row.get("status") == "confirmed" else None
    message = unpack(saved or row["payload"]["message"])
    message.recovery = row["phase"] == "recovery"
    covered = row["target"].get("covered_events") or []
    if covered:
        events = await store.load_events(factory, covered)
        first = next((value for value in sorted(events.values(), key=lambda e: e["seq"])
                      if value["phase"] == "fire"), None)
        if first:
            original = unpack(first["payload"]["message"])
            short = alerts._digest_line(original)
            prior_message = message
            message = alerts.Msg(f"✅ {html.escape(message.target)}: восстановилось\n"
                                 f"Пока уведомления не доходили: {short}",
                                 message.section, message.group, message.kind, message.target,
                                 True, message.ref,
                                 full=alerts.full_text(original) + "\n" + alerts.full_text(message),
                                 mutes=message.mutes)
            for key in ("notice", "resolves", "listen_episodes"):
                if hasattr(prior_message, key):
                    setattr(message, key, getattr(prior_message, key))
    return _delivery_note(message, row, now)


def _delivery_note(message, row, now):
    from app import alerts
    if row["target"].get("covered_events"):
        pass  # The completed-incident summary already explains the delay.
    elif row.get("uncertain_count"):
        # This is explicitly a delayed verification copy, never a new incident.
        prior = message
        label = "Повтор: предыдущая доставка не подтверждена"
        severity = next((icon for icon in ("🚨", "🔴", "🔥", "⚠️", "✅")
                         if str(prior).startswith(icon)), "")
        message = alerts.Msg((severity + " " if severity else "") + label + "\n" + str(prior))
        message.__dict__.update(prior.__dict__)
        message.full = alerts.full_text(prior) + "\nПредыдущая попытка доставки не подтверждена."
        # Put the warning first, including in digests and four-line copies.
        # A tail can disappear when the notification budget is already full.
        message.line = (severity + " " if severity else "") + label + " · " + alerts._digest_line(prior)
    elif now - _utc(row["occurred_at"]) > timedelta(minutes=10):
        at = _utc(row["occurred_at"])
        at = at.strftime("%H:%M UTC" if now - at < timedelta(days=1) else "%d.%m %H:%M UTC")
        message = message.tail("\nОтправлено после восстановления доставки.",
                               f"\nСобытие в {at}, доставка задержалась")
    if row["target"].get("reason") == "group_rejected":
        message = message.tail("\nЧат группы отклонил уведомление; копия доставлена в основной чат.",
                               "\nКопия: чат группы отклонил уведомление")
    return alerts.short_message(message, row["payload"].get("parse_mode"))


async def _history(factory, event_ids, covered=None, rendered=None):
    from app import alerts, listen_watch
    events = await store.load_events(factory, event_ids)

    async def write(session, ids):
        for event_id in ids:
            event = events[event_id]
            if event["payload"].get("skip_history"):
                continue
            message = (rendered or {}).get(event_id) or unpack(event["payload"]["message"])
            text = alerts.full_text(message)
            if event_id in (covered or set()):
                text += "\nСобытие сообщено вместе с восстановлением после задержки доставки."
            session.add(AlertEvent(kind=message.kind[:40], target=message.target[:255],
                                   section=message.section[:20], grp=message.group[:255],
                                   recovery=event["phase"] == "recovery",
                                   text=html.unescape(alerts._TAG.sub("", text))[:4000]))
            notice = getattr(message, "notice", None) or {}
            if notice.get("incident_id") and event["phase"] != "recovery":
                incident = await session.get(CheckIncident, notice["incident_id"])
                if incident is not None:
                    incident.notified = True
            if sid := alerts._listen_server(message):
                srv = await session.get(Server, sid, with_for_update=True)
                if srv is not None:
                    active = listen_watch.matching(srv.alert_state or {}, message.listen_episodes)
                    if active:
                        srv.alert_state = listen_watch.mark_delivered(srv.alert_state or {}, active,
                                                                    datetime.now(timezone.utc))
                    elif not (srv.alert_state or {}).get("listen_gone"):
                        ports = ", ".join(key.removeprefix("tcp:") for key in message.listen_episodes)
                        session.add(AlertEvent(kind=message.kind[:40], target=message.target[:255],
                            section=message.section[:20], grp=message.group[:255], recovery=True,
                            text=listen_watch.closure(message.target, ports)))
    await store.mark_history(factory, event_ids, callback=write)


async def _resolve_buttons(factory, cfg, allowed, now):
    """An old delayed recovery must never resolve buttons of a newer episode."""
    from app import alerts, tg_buttons
    async with factory() as session:
        aids = set()
        for delivery, message, _ in allowed:
            if delivery["phase"] != "recovery":
                continue
            aids.update(value for value in await session.scalars(select(NotificationEvent.tg_alert_id).where(
                NotificationEvent.stream_key == delivery["stream_key"],
                NotificationEvent.episode == delivery["episode"],
                NotificationEvent.seq < delivery["seq"], NotificationEvent.tg_alert_id.is_not(None))) if value)
            # Buttons created before the outbox migration have no episode link.
            # The observation timestamp fences them from later incidents.
            legacy = await session.scalars(select(TgAlert).where(
                TgAlert.kind == message.kind, TgAlert.resolved_at.is_(None),
                TgAlert.ts <= delivery["occurred_at"],
                ~select(NotificationEvent.id).where(NotificationEvent.tg_alert_id == TgAlert.id).exists()))
            for row in legacy:
                if row.target == message.target or await alerts._storm_back(
                        session, row, {(message.kind, message.target)}):
                    aids.add(row.id)
        resolved = []
        for aid in sorted(aids):
            associated = list(await session.scalars(select(NotificationEvent).where(
                NotificationEvent.tg_alert_id == aid, NotificationEvent.phase != "recovery")))
            # Group buttons remain active while any original member episode is open.
            open_member = False
            for event in associated:
                stream = await session.get(NotificationStream, event.stream_key)
                if stream and stream.episode == event.episode and stream.phase != "recovery":
                    open_member = True
                    break
            if open_member:
                continue
            row = await session.get(TgAlert, aid, with_for_update=True)
            if row is not None and row.resolved_at is None:
                row.resolved_at = now
                resolved.append(row)
        await session.commit()
        for row in resolved:
            text = tg_buttons.row_text(row, cfg.get("tz") or "UTC", now)
            for receipt in row.messages or []:
                await alerts.tg_edit(cfg, receipt["chat"], receipt["id"], text, tg_buttons.row_keyboard(row))


def _messages(rows, now=None):
    """Retain a grouped display only when every constituent is authorized here."""
    displayed, used = [], set()
    for row, message, _ in rows:
        if row["id"] in used:
            continue
        if (view := getattr(message, "behind_view", None)) is not None:
            displayed.append(view)
            used.update(item[0]["id"] for item in rows if getattr(item[1], "behind_view", None) is view)
            continue
        envelope = row["payload"].get("envelope")
        key = row["payload"].get("envelope_key")
        peers = [item for item in rows if key and item[0]["payload"].get("envelope_key") == key]
        streams = sorted((item[1].notice or {}).get("stream", "") for item in peers)
        if envelope and streams == row["payload"].get("envelope_streams") and not any(
                item[0]["target"].get("covered_events") or
                (getattr(item[1], "notice", None) or {}).get("delivery_filtered") for item in peers):
            parent = unpack(envelope)
            parent.parts = [item[1] for item in peers]
            if now is not None:
                # Display envelopes must retain delivery warnings too. Rendering
                # only their atoms would hide an ambiguous retry's copy marker.
                delivery = dict(row)
                delivery["uncertain_count"] = max(item[0].get("uncertain_count", 0) for item in peers)
                delivery["occurred_at"] = min(item[0]["occurred_at"] for item in peers)
                parent = _delivery_note(parent, delivery, now)
            displayed.append(parent)
            used.update(item[0]["id"] for item in peers)
        else:
            displayed.append(message)
            used.add(row["id"])
    return displayed


async def _behind_receipt(factory, allowed, receipts):
    """Куда ушла сводка (app/behind.py): правим потом каждую копию, личную тоже. to - чья: личный бот и
    общий могут писать в один чат, а править может только отправивший."""
    from app import site_group
    gids = {gid for _, message, _ in allowed if (gid := (getattr(message, "notice", None) or {}).get("behind"))}
    if not gids or not receipts:
        return
    async with factory() as session, session.begin():
        await session.execute(update(AppSetting).where(AppSetting.key == site_group.BEHIND_KEY)
                              .values(value=AppSetting.value))
        await session.get(AppSetting, site_group.BEHIND_KEY, with_for_update=True)
        state = await site_group.load(session, site_group.BEHIND_KEY)
        for gid in gids & set(state):
            msgs = list(state[gid].get("msgs") or [])
            mine = [{**r, "to": allowed[0][0]["recipient_key"]} for r in receipts]
            state[gid]["msgs"] = msgs + [r for r in mine if r not in msgs]
        if gids & set(state):
            await site_group.save(session, state, site_group.BEHIND_KEY)


async def _site_receipt(factory, allowed, receipts):
    from app import site_group
    await _behind_receipt(factory, allowed, receipts)
    common = [item for item in allowed if item[0]["target"].get("route") != "personal"
              and item[1].section == "sites"]
    if not common or not receipts:
        return
    async with factory() as session:
        await session.execute(update(AppSetting).where(AppSetting.key == site_group.STATE_KEY)
                              .values(value=AppSetting.value))
        await session.get(AppSetting, site_group.STATE_KEY, with_for_update=True)
        state = await site_group.load(session)
        changed = False
        for _, message, _ in common:
            notice = getattr(message, "notice", {}) or {}
            cid = str(notice.get("check_id") or "")
            for gid, group in state.items():
                if notice.get("site_group") and notice["site_group"] != gid:
                    continue
                if cid in (group.get("members") or {}) and group.get("kind") == message.kind:
                    msgs = list(group.get("msgs") or [])
                    for receipt in receipts:
                        if receipt not in msgs:
                            msgs.append(receipt)
                    group["msgs"] = msgs
                    changed = True
        if changed:
            await site_group.save(session, state)


async def _edit_group(factory, configuration, allowed, message, aid=None):
    """Editing a known message is idempotent, but its result still needs checking."""
    from app import alerts, site_group
    gids = {(getattr(current, "notice", {}) or {}).get("edit_group") for _, current, _ in allowed}
    if len(gids) != 1 or not next(iter(gids)):
        return None
    gid, to = next(iter(gids)), allowed[0][0]["recipient_key"]
    async with factory() as session:
        state = await site_group.load(session, site_group.state_key(gid))
    group = state.get(gid) or {}
    snapshot = (getattr(message, "notice", {}) or {}).get("group_messages") or []
    receipts = [receipt for receipt in group.get("msgs") or snapshot
                if str(receipt.get("chat")) == str(configuration.get("telegram_chat"))
                and receipt.get("to", to) == to]
    if not receipts:
        return None  # No previously confirmed copy exists in this destination.
    errors, lost = alerts.SendErrors(), []
    text, markup = str(message), None
    if aid:
        from app import tg_buttons
        async with factory() as session:
            row = await session.get(TgAlert, aid)
            if row is not None:
                row.text, row.ref = str(message), message.ref[:255]
                text = tg_buttons.row_text(row, configuration.get("tz") or "UTC")
                markup = tg_buttons.row_keyboard(row)
    base = alerts.tg_base(configuration.get("telegram_api"))
    async with alerts._link() as link:
        for receipt in receipts:
            payload = {
                    "chat_id": receipt["chat"], "message_id": receipt["id"],
                    "text": alerts._clip(text, True), "parse_mode": "HTML",
                    "disable_web_page_preview": True}
            if markup is not None:
                payload["reply_markup"] = markup
            response = await alerts.tg_request(
                f"{base}/bot{configuration['telegram_token']}/editMessageText", json=payload, link=link)
            code = alerts._status(response)
            unchanged = code == 400 and "message is not modified" in alerts._tg_why(response).lower()
            if code == 400 and any(x in alerts._tg_why(response).lower() for x in _GONE):
                lost.append(receipt)
            elif code >= 400 and not unchanged:
                if 400 <= code < 500 and code != 429:
                    errors.rejected += 1
                errors.append(f"HTTP {code}")
            else:
                errors.receipts.append(receipt)
    if lost:
        # Правка такого сообщения не удастся никогда, а о новом упавшем в группе никто бы не узнал
        await _forget_receipts(factory, next(iter(gids)), aid, lost)
        if not errors and not errors.receipts:
            return None
    return errors


# сообщение группы удалили из чата или оно старше, чем Telegram дает править: шлем новое
_GONE = ("message to edit not found", "message can't be edited", "message_id_invalid")


async def _forget_receipts(factory, gid: str, aid, lost: list[dict]) -> None:
    from app import site_group
    key = site_group.state_key(gid)
    async with factory() as session, session.begin():
        await session.execute(update(AppSetting).where(AppSetting.key == key)
                              .values(value=AppSetting.value))
        await session.get(AppSetting, key, with_for_update=True)
        state = await site_group.load(session, key)
        if gid in state:
            state[gid]["msgs"] = [r for r in state[gid].get("msgs") or [] if r not in lost]
            await site_group.save(session, state, key)
        row = await session.get(TgAlert, aid, with_for_update=True) if aid else None
        if row is not None:
            row.messages = [r for r in row.messages or [] if r not in lost]


async def _save_buttons(factory, aids, receipts):
    if not receipts:
        return
    async with factory() as session, session.begin():
        for aid in sorted(set(aids) - {None}):
            row = await session.get(TgAlert, aid, with_for_update=True)
            if row is not None:
                row.messages = list(row.messages or []) + [r for r in receipts if r not in (row.messages or [])]


async def _hold_confirmed(factory, cfg, allowed, aids):
    from app import alerts
    if not alerts.dup_paused(cfg) or not any(row["target"].get("route") == "group" and alerts.critical(message)
                                           for row, message, _ in allowed):
        return
    async with factory() as session, session.begin():
        for aid in sorted(set(aids) - {None}):
            row = await session.get(TgAlert, aid, with_for_update=True)
            if (row is None or not row.messages or row.acked_by or row.resolved_at
                    or "mute" in (row.undo or {})):
                continue
            if await session.get(NotificationStream, store.key(f"tg-action:{aid}:held")) is None:
                row.undo = {**(row.undo or {}), "held": str(cfg.get("telegram_chat") or "")}


def _degraded(what: str) -> None:
    """Доставка отработала не целиком: видно в пульсе (stage_fail), drain сам не падает."""
    from app import heartbeat
    heartbeat.stage_partial(DELIVERY_STAGE, what)


def _infra(exc: BaseException) -> bool:
    """Сбой не строки, а среды (база, пул, сеть, таймаут): в карантин за него не отправляем."""
    from sqlalchemy.exc import SQLAlchemyError
    return isinstance(exc, (SQLAlchemyError, OSError, asyncio.TimeoutError, ConnectionError))


def _solo(row, now) -> bool:
    """Пачка с этой строкой недавно упала до POST (store.fail_prepare solo): шлем ее одну."""
    try:
        until = row["target"].get("solo_until")
        return bool(until) and _utc(until) > now
    except (TypeError, ValueError, AttributeError):
        return False


def stopping() -> bool:
    stop = STOP.get()
    return stop is not None and stop.is_set()


async def _halted(factory) -> bool:
    """Остановка, глобальная пауза "не слать" или выключение алертов (нет ни бота, ни вебхука)
    посреди прохода: новых POST нет.

    Строки остаются в очереди, как при паузе в начале прохода, и уходят после снятия паузы.
    cfg прохода - снимок с его начала, поэтому каналы перечитываем из базы. Пока настройки
    алертов в базе не сохранялись, каналы берутся из env и посреди прохода не меняются.
    """
    if stopping():
        return True
    from app import alerts, settings_store
    from app.config import get_settings
    async with factory() as session:
        if await settings_store.get_muted(session):
            return True
        if await settings_store.get_raw(session, settings_store.ALERTS_KEY) is None:
            return False
        return not alerts.alerts_enabled(await settings_store.get_alert_config(session, get_settings()))


async def settle(timeout: float) -> bool:
    """Остановка: дождаться идущих POST и записи их исхода. False - не успели за timeout."""
    loop = asyncio.get_running_loop()
    pending = {section for section in _in_flight if section.get_loop() is loop}
    if not pending:
        return True
    _, pending = await asyncio.wait(pending, timeout=timeout)
    return not pending


def _late(section) -> None:
    """Секция дописала исход уже без вызывающего (его отменили): ее сбой - только в лог."""
    if not section.cancelled() and section.exception() is not None:
        log.error("доставка уведомлений: исход отправки после отмены не записан, вернется по просрочке",
                  exc_info=section.exception())


def _track(coro) -> asyncio.Future:
    """Запись в очередь, которую отмена вызывающего не обрывает и которую ждет остановка (settle)."""
    section = asyncio.ensure_future(coro)
    _in_flight.add(section)
    section.add_done_callback(_in_flight.discard)
    return section


async def _post(factory, cfg, rows, now):
    """Одна пачка получателя. Ее сбой не трогает остальные и не уходит в сборщик."""
    owner, stage, started = uuid.uuid4().hex, [], _monotonic()
    ids = [row["id"] for row in rows]

    def at():
        return now + timedelta(seconds=max(0, _monotonic() - started))
    try:
        await _post_owned(factory, cfg, rows, now, owner, stage)
    except asyncio.CancelledError:
        if not stage:
            # остановка до POST: попытки не было. Иначе строки дождались бы просрочки аренды,
            # ложного uncertain и дубля "Повтор"
            # бота при выкладке отменяют с ожиданием 2 с: возврат строк должен дождаться settle,
            # иначе на медленной базе строка останется sending -> LeaseExpired -> ложный uncertain
            release = _track(store.defer(factory, ids, owner, at(), at()))
            try:
                await asyncio.shield(release)
            except asyncio.CancelledError:
                release.add_done_callback(_late)
            except Exception:  # noqa: BLE001
                log.exception("доставка уведомлений: аренду при остановке не сняли")
        raise
    except Exception as exc:  # noqa: BLE001 - соседние пачки и стадия сборщика должны отработать
        _degraded("сбой пачки")
        if "confirmed" in stage:
            log.exception("доставка уведомлений: сбой после подтвержденной отправки, "
                          "последствия допишет следующий проход")
        elif stage:
            # POST мог уйти: строки остаются sending, и просрочка аренды честно даст uncertain
            log.exception("доставка уведомлений: сбой после отправки, исход неизвестен")
        else:
            log.exception("доставка уведомлений: сбой пачки до отправки, отложили")
            try:
                # попытки не было: без uncertain, с отсрочкой. Счетчик до attention - только строке,
                # которая падает одна; из пачки виновную не узнать: следующий проход шлет по одной
                if _infra(exc) or len(ids) > 1:
                    await store.fail_prepare(factory, ids, owner, at(), _BUNDLE_DELAY, count=False,
                                             solo=not _infra(exc))
                else:
                    await store.fail_prepare(factory, ids, owner, at())
            except Exception:  # noqa: BLE001
                log.exception("доставка уведомлений: аренду не сняли, вернется по просрочке")


async def _post_owned(factory, cfg, rows, now, owner, stage):
    from app import alerts, tg_buttons
    started = _monotonic()
    claimed = await store.claim(factory, [row["id"] for row in rows], owner, now)
    claimed.sort(key=lambda row: (row["occurred_at"], row["payload"].get("batch_order", 0), row["id"]))
    if not claimed:
        return
    allowed, rejected, obsolete, broken, unavailable, unsaid, muted = [], [], [], [], [], [], []
    deferred = defaultdict(list)
    for row in claimed:
        try:
            message = await _render(factory, row, now)
            wanted = await _wanted(factory, row, message, now)
            if isinstance(wanted, datetime):
                deferred[wanted].append(row["id"])
                continue
            if not wanted:
                if row.get("mode_cancelled"):
                    unsaid.append((row, message))
                else:
                    if row.get("mute_cancelled"):
                        muted.append((row, message))
                    obsolete.append(row["id"])
                continue
            message = getattr(message, "delivery_replacement", message)
            configuration = await _configuration(factory, cfg, row, message)
            if configuration and row.get("newcomer") and await _told_beside(factory, cfg, row, message):
                configuration = False
        except Exception as exc:  # noqa: BLE001 - одна строка не держит пачку: ее откладываем, остальные идут
            log.exception("доставка уведомлений: строка %s не подготовлена, отложена", row["id"])
            _degraded(f"строка {row['id']}")
            (unavailable if _infra(exc) else broken).append(row["id"])
            continue
        if configuration is False:
            obsolete.append(row["id"])
            continue
        (allowed if configuration is not None else rejected).append((row, message, configuration))
    checked_at = now + timedelta(seconds=max(0, _monotonic() - started))
    if broken:
        await store.fail_prepare(factory, broken, owner, checked_at)
    if unavailable:  # база или сеть, не сама строка: без счетчика
        await store.fail_prepare(factory, unavailable, owner, checked_at, _BUNDLE_DELAY, count=False)
    for until, ids in deferred.items():
        await store.defer(factory, ids, owner, checked_at, min(until, checked_at + _DEFER_CHECK))
    if rejected:
        await store.finish(factory, [row["id"] for row, _, _ in rejected], owner, "rejected", checked_at,
                           error="DestinationChanged")
    if unsaid:
        await _mark_unsaid(factory, unsaid)  # до закрытия строк: оборвется - отмена повторится
        await store.finish(factory, [row["id"] for row, _ in unsaid], owner, "superseded", checked_at,
                           target_patch={"mode_changed": True})  # для отбоя: _unsaid_recovery
    if muted:  # тоже до закрытия строк
        if later := await _forget_unsaid(factory, muted, owner):
            obsolete = [i for i in obsolete if i not in later]
            # врозь: два получателя, увидевшие отправку друг у друга, не должны встретиться снова
            for i in later:
                await store.defer(factory, [i], owner, checked_at, checked_at + _IN_FLIGHT + timedelta(seconds=i % 7 * 5))
    if obsolete:
        await store.finish(factory, obsolete, owner, "superseded", checked_at)
    if not allowed:
        return
    allowed = await _filter_envelopes(factory, allowed, checked_at)
    await _behind_views(factory, cfg, allowed, checked_at)
    if not await _save_policy_messages(factory, allowed, owner,
            now + timedelta(seconds=max(0, _monotonic() - started))):
        return
    ids = [row["id"] for row, _, _ in allowed]
    event_ids = [row["event_id"] for row, _, _ in allowed]
    texts = alerts.merge_storm(_messages(allowed, now))
    configuration = allowed[0][2]
    if configuration.get(_LOGS_CLOSED):
        # личный чат учетки без галки "может читать логи": без строк логов с ноды
        texts = [alerts.without_log_text(t) for t in texts]
        configuration = {k: v for k, v in configuration.items() if k != _LOGS_CLOSED}
    # напоминание после долгого простоя канала: тревоги открыты до сих пор
    old = all(store.revived(row["target"]) and _utc(row["occurred_at"]) < now - store.REVIVE_FOR for row, _, _ in allowed)
    message = alerts._digest(texts, "раньше не доходило, еще не закрыто" if old else "") if len(texts) > 1 else texts[0]
    aid = await _button(factory, configuration, event_ids[0], message) if (
        len(texts) == 1 and allowed[0][0]["target"].get("bot") != "personal") else None
    if aid:
        for event_id in event_ids[1:]:
            await store.set_tg_alert(factory, event_id, aid)
    try:
        halted = await _halted(factory)
    except Exception:  # noqa: BLE001 - сбой чтения паузы, а не строки: не PrepareError, просто вернем
        log.exception("доставка уведомлений: паузу не прочитали, пачка вернется в очередь без попытки")
        _degraded("чтение паузы")
        halted = True
    if halted:
        # остановка или пауза пришла, пока готовили пачку: POST не начинаем, попытки не было (как отмена до POST)
        at = now + timedelta(seconds=max(0, _monotonic() - started))
        await store.defer(factory, ids, owner, at, at)
        return
    stage.append("posted")

    async def send():
        sent = []
        try:
            # Preserve the established transport seam used by integrations. A real
            # Telegram response without a message id is marked uncertain there.
            errors = await _edit_group(factory, configuration, allowed, message, aid)
            if errors is not None:
                pass
            elif aid:
                markup = tg_buttons.keyboard(aid, getattr(message, "kind", ""))
                errors = await alerts.send_alert(configuration, message,
                    allowed[0][0]["payload"].get("parse_mode"), markup, sent)
            else:
                errors = await alerts.send_alert(configuration, message,
                    allowed[0][0]["payload"].get("parse_mode"))
            sent.extend(receipt for receipt in getattr(errors, "receipts", []) if receipt not in sent)
            if (not errors and isinstance(errors, alerts.SendErrors)
                    and allowed[0][0]["target"]["type"] == "telegram" and not sent):
                errors.uncertain = True
                errors.code = "NoMessageId"  # канал ответил, но без номера: не "не ответил" (ReadTimeout)
                errors.append("Telegram response did not confirm a message id")
        except Exception as exc:
            errors = alerts.SendErrors([type(exc).__name__])
            errors.uncertain = alerts._tg_uncertain(exc)
        status = "confirmed" if not errors else "uncertain" if getattr(errors, "uncertain", False) else \
                 "rejected" if getattr(errors, "rejected", 0) == len(errors) else "retry"
        completed_at = now + timedelta(seconds=max(0, _monotonic() - started))
        if status == "rejected" and len(ids) > 1 and allowed[0][0]["target"]["type"] == "webhook":
            # получатель отказал из-за одной строки пачки, а какой, неизвестно: дальше по одной
            await store.fail_prepare(factory, ids, owner, completed_at, 0, count=False, solo=True)
            return sent, status, completed_at, []
        finished = await store.finish(factory, ids, owner, status, completed_at,
                           message_id=sent[0]["id"] if sent else None,
                           error=getattr(errors, "code", "") or (
                               "ReadTimeout" if status == "uncertain" else "TransportError" if errors else ""),
                           retry_after=getattr(errors, "retry_after", None),
                           target_patch={"editable": len(texts) == 1})
        if status == "rejected" and finished:
            # копия в основной чат - под той же защитой от отмены, что и запись отказа: иначе бот,
            # отмененный при выкладке посреди POST, оставлял отказ группы без копии. Сбой - в лог,
            # строку допишет _reconcile_rejected следующего прохода
            from app import alert_delivery_fallback
            try:
                await alert_delivery_fallback.enqueue(
                    factory, cfg, [row for row, _, _ in allowed if row["id"] in set(finished)], completed_at)
            except Exception:  # noqa: BLE001
                log.exception("доставка уведомлений: копию отказа в основной чат не поставили, допишет проход")
                _degraded("копия отказа в основной чат")
        return sent, status, completed_at, finished

    # Отмена (остановка, выкладка) не обрывает идущий POST: Telegram мог принять сообщение, а без
    # записи исхода строка ушла бы по просрочке аренды в uncertain и дубль "Повтор". Исход пишет
    # сама секция, остановка ее дожидается (settle)
    section = _track(send())
    try:
        sent, status, completed_at, finished = await asyncio.shield(section)
    except asyncio.CancelledError:
        section.add_done_callback(_late)
        raise
    actual = {item[0]["id"] for item in allowed} & set(finished)
    if status == "confirmed" and actual:
        stage.append("confirmed")
    allowed = [item for item in allowed if item[0]["id"] in actual]
    event_ids = [row["event_id"] for row, _, _ in allowed]
    if status == "confirmed" and actual:
        covered = {event for row, _, _ in allowed for event in row["target"].get("covered_events") or []}
        await _history(factory, sorted(set(event_ids) | covered), covered,
                       {row["event_id"]: current for row, current, _ in allowed})
        existing = await store.load_events(factory, event_ids)
        aids = [event.get("tg_alert_id") for event in existing.values()
                if len(texts) == 1 and allowed[0][0]["target"].get("bot") != "personal"]
        await _save_buttons(factory, aids, sent)
        if aid and (getattr(message, "notice", {}) or {}).get("edit_group"):
            async with factory() as session, session.begin():
                original = await session.get(TgAlert, aid, with_for_update=True)
                if original is not None:
                    original.text, original.ref = str(message), message.ref[:255]
        if len(texts) == 1:
            await _site_receipt(factory, allowed, sent)
        await alerts._note_passed(factory, cfg, [item[1] for item in allowed],
            [item[0]["target"].get("route") == "main" for item in allowed], set(range(len(allowed))))
        await _hold_confirmed(factory, cfg, allowed, aids)
        await _resolve_buttons(factory, cfg, allowed, completed_at)
        await _effects_done(factory, actual)


async def _effects_done(factory, ids):
    async with factory() as session, session.begin():
        for row in await session.scalars(select(NotificationDelivery).where(
                NotificationDelivery.id.in_(ids), NotificationDelivery.status == "confirmed")
                .order_by(NotificationDelivery.id).with_for_update()):
            row.target = {**row.target, "effects_recorded": True}
            row.effects_pending = False


async def _reconcile_confirmed(factory, cfg, now):
    """A restart after a confirmed POST repairs metadata without repeating POST."""
    from app import alerts
    async with factory() as session:
        # effects_pending вместо разбора target: частичный индекс, без полного прохода по таблице.
        # Именно == True (а не is_): так условие совпадает с условием индекса и в Postgres, и в SQLite
        flagged = (await session.execute(select(NotificationDelivery.id, NotificationDelivery.event_id).where(
            NotificationDelivery.status == "confirmed", NotificationDelivery.effects_pending == True)  # noqa: E712
            .order_by(NotificationDelivery.id).limit(100))).all()
    event_ids = [event_id for _, event_id in flagged]
    jobs = [row for row in await store.deliveries(factory, event_ids)
            if row["status"] == "confirmed" and not row["target"].get("effects_recorded")]
    # флаг без работы (последствия уже записаны в target) снимаем, иначе такие строки
    # навсегда займут LIMIT и вытеснят настоящие
    stuck = sorted({delivery_id for delivery_id, _ in flagged} - {row["id"] for row in jobs})
    if stuck:
        async with factory() as session, session.begin():
            await session.execute(update(NotificationDelivery).where(
                NotificationDelivery.id.in_(stuck), NotificationDelivery.status == "confirmed",
                NotificationDelivery.target["effects_recorded"].as_boolean().is_(True)).values(effects_pending=False))
    for row in jobs:
        message = await _render(factory, row, now)
        current = await _configuration(factory, cfg, row, message)
        allowed = [(row, message, current)]
        await _history(factory, [row["event_id"]], rendered={row["event_id"]: message})
        if current and row["target"].get("type") == "telegram" and row["message_id"]:
            receipts = [{"chat": row["target"]["chat"], "id": row["message_id"]}]
            if row["target"].get("editable") and row["target"].get("bot") != "personal":
                await _save_buttons(factory, [row.get("tg_alert_id")], receipts)
                await _site_receipt(factory, allowed, receipts)
                await _hold_confirmed(factory, cfg, allowed, [row.get("tg_alert_id")])
                envelope = row["payload"].get("envelope") or {}
                if row.get("tg_alert_id") and (envelope.get("notice") or {}).get("edit_group"):
                    async with factory() as session, session.begin():
                        original = await session.get(TgAlert, row["tg_alert_id"], with_for_update=True)
                        if original is not None:
                            filtered = (getattr(message, "notice", None) or {}).get("delivery_filtered")
                            original.text = str(message) if filtered else envelope["text"]
                            original.ref = (message.ref if filtered else envelope.get("ref", ""))[:255]
            await alerts._note_passed(factory, cfg, [message],
                                      [row["target"].get("route") == "main"], {0})
            await _resolve_buttons(factory, cfg, allowed, now)
        await _effects_done(factory, [row["id"]])


async def _reconcile_rejected(factory, cfg, now):
    """Страховка: отказ группы записан (finish), а копия в основной чат нет (процесс упал между ними).

    Только свежие отказы POST (TransportError, не смена получателя; next_attempt_at у rejected - время
    отказа) с теми же условиями, что в enqueue, и только события, у которых в основной чат еще ничего
    нет: ни копии (fallback), ни своей строки (main), ни строки с адресом основного чата. Иначе
    enqueue ничего не вставит, а событие занимало бы выборку каждый проход.
    """
    from app import alert_delivery_fallback
    token, chat = cfg.get("telegram_token") or "", str(cfg.get("telegram_chat") or "")
    if not token or not chat:
        return
    main = store._identity(_telegram_identity(cfg.get("telegram_api"), token, chat)[0])
    copy = aliased(NotificationDelivery)
    job = NotificationDelivery
    async with factory() as session:
        ids = list(await session.scalars(select(job.id).where(
            job.status == "rejected", job.next_attempt_at >= now - _FALLBACK_WINDOW,
            job.last_error == "TransportError", job.target["type"].as_string() == "telegram",
            job.target["route"].as_string() == "group", job.target["bot"].as_string() == "common",
            job.target["required"].as_boolean().is_(True),
            ~exists().where(copy.event_id == job.event_id, or_(
                copy.target["route"].as_string().in_(("main", "fallback")), copy.recipient_key == main)),
        ).order_by(job.id).limit(100)))
    if ids:
        await alert_delivery_fallback.enqueue(factory, cfg, [{"id": value} for value in ids], now)


def _wall() -> datetime:
    """Реальное время: нижняя граница часов drain (тесты с явными часами в прошлом ее подменяют)."""
    return datetime.now(timezone.utc)


async def drain(factory, cfg, now=None, *, limit=100, exclude=None):
    """Claim recipient jobs before POST; never send without durable ownership.

    Сбой не выходит наружу: вызывающий - стадия сборщика, и ее запись состояния важнее.
    exclude - события, которые этот проход не берет (deferred_drain).
    """
    try:
        await _drain(factory, cfg, now, limit, exclude)
    except Exception:  # noqa: BLE001
        log.exception("доставка уведомлений: проход очереди прерван")
        _degraded("проход очереди прерван")


async def deferred_drain(factory, deferred: list) -> None:
    """Проходы очереди, отложенные под блокировкой (DEFER): по одному на пачку dispatch в ее порядке. Проход
    пачки не берет события пачек, принятых после нее: без этого алерты и отбои одного тика шли одним
    проходом - порог шторма считался по их сумме, и они склеивались в одну сводку вперемешку."""
    for index, (cfg, now, _events) in enumerate(deferred):
        later = set().union(*(events for _cfg, _now, events in deferred[index + 1:]))
        await drain(factory, cfg, now, exclude=later)


async def _drain(factory, cfg, now, limit, exclude=None):
    # now вызывающего - начало стадии сборщика, к доставке он отстает на минуты. Аренда от него
    # истекла бы еще до POST: параллельный drain (tg_bot) объявил бы доставку неизвестной,
    # транспорт встал бы на 15 минут, потом ушел бы дубль "Повтор". Аренда и решения о просрочке -
    # не раньше реального времени, дальше монотонно (current_time)
    if stopping():  # остановка: очередь ждет старта, даже правки сообщений не начинаем
        return
    now = max(_utc(now or datetime.now(timezone.utc)), _wall())
    started = _monotonic()

    def current_time():
        return now + timedelta(seconds=max(0, _monotonic() - started))
    from app import alerts, settings_store
    async with factory() as session:
        if await settings_store.get_muted(session) or not alerts.alerts_enabled(cfg):
            return
    # починка после подтвержденных POST и сводка закрытых эпизодов не держат саму отправку
    try:
        await _reconcile_confirmed(factory, cfg, current_time())
    except Exception:  # noqa: BLE001
        log.exception("доставка уведомлений: последствия подтвержденных не дописаны, отправляем дальше")
        _degraded("последствия подтвержденных")
    try:
        await _reconcile_rejected(factory, cfg, current_time())
    except Exception:  # noqa: BLE001
        log.exception("доставка уведомлений: копии отказов в основной чат не проверены, отправляем дальше")
        _degraded("копии отказов в основной чат")
    try:
        await _coalesce_closed(factory, current_time())
    except Exception:  # noqa: BLE001
        log.exception("доставка уведомлений: закрытые эпизоды не свернуты, отправляем дальше")
        _degraded("сводка закрытых эпизодов")
    due = await store.due(factory, current_time(), limit=limit, exclude=exclude)
    due.sort(key=lambda row: (row["occurred_at"], row["payload"].get("batch_order", 0), row["id"]))
    groups = defaultdict(list)
    for row in due:
        groups[(row["recipient_key"], row["transport_key"], row["payload"].get("parse_mode"))].append(row)
    checked = True  # пауза и остановка проверены в начале прохода

    async def post(bundles) -> bool:
        nonlocal checked
        for bundle in bundles:
            if not checked and await _paused_between(factory):
                return False  # остановка или пауза: идущая пачка доведена, следующие ждут нетронутыми
            checked = False
            await _post(factory, cfg, bundle, current_time())
        return True

    def split(rows, together=False):
        alone = {row["id"] for row in rows if _solo(row, now)}
        rest = [row for row in rows if row["id"] not in alone]
        return [[row] for row in rows if row["id"] in alone] + (
            [rest] if together and len(rest) > 1 else _group(alerts, rest))

    was_down = {key for key in {row["transport_key"] for row in due} if not await store.alive(factory, key)}
    for rows in groups.values():
        channel = rows[0]["transport_key"]
        if not await post(split([row for row in rows if not store.revived(row["target"])])):
            return
        old = [row for row in rows if store.revived(row["target"])]
        if channel in was_down and await store.alive(factory, channel):
            await store.wake(factory, channel, current_time())
            continue  # не дошедшее раньше уйдет следующим проходом, одной пачкой
        if not old:
            continue
        # не дошедшее раньше (store._revive) - после свежего. Канал лежит - пробует одна строка за проход,
        # иначе долгий простой кончался бы сотнями попыток
        if channel in was_down:
            if not await post([old[:1]]):
                return
            if await store.alive(factory, channel):
                await store.wake(factory, channel, current_time())
            elif old[1:]:
                await store.postpone(factory, [row["id"] for row in old[1:]], current_time() + _DEFER_CHECK)
            continue
        late = now - store.REVIVE_FOR
        if not await post(split([row for row in old if row["occurred_at"] >= late])
                          + split([row for row in old if row["occurred_at"] < late], together=True)):
            return


async def _paused_between(factory) -> bool:
    """Пауза между пачками. Сбой ее чтения (база) не обрывает проход: считаем паузу не
    установленной, а пачку перед POST проверит _post_owned и при сбое вернет в очередь без попытки."""
    try:
        return await _halted(factory)
    except Exception:  # noqa: BLE001
        log.warning("доставка уведомлений: паузу между пачками не прочитали, проход продолжен",
                    exc_info=True)
        return False


def _group(alerts, rows):
    """Пачки получателя. Строки, на которых падает разбор, - отдельно: испорченная отложится в
    _post_owned и уйдет в attention, а не встанет навсегда в голове due. Остальные - как обычно,
    по одной только если и без испорченных разбор падает (иначе шторм - десятки POST до 429)."""
    if not rows:
        return []
    try:
        return _bundles(alerts, rows)
    except Exception:  # noqa: BLE001
        log.exception("доставка уведомлений: не разобрали пачку получателя")
        _degraded("разбор пачки")
    bad = []
    for row in rows:
        try:
            message = unpack(row["payload"]["message"])
            alerts.merge_storm(_messages([(row, message, None)]))
        except Exception:  # noqa: BLE001
            bad.append(row)
    rest = [row for row in rows if all(row["id"] != item["id"] for item in bad)]
    try:
        grouped = _bundles(alerts, rest) if rest else []
    except Exception:  # noqa: BLE001
        log.exception("доставка уведомлений: разбор падает и без испорченных строк, шлем по одной")
        grouped = [[row] for row in rest]
    return grouped + [[row] for row in bad]


def _bundles(alerts, rows):
    threshold = int(rows[0]["payload"].get("threshold") or 0)
    displayed = _messages([(row, unpack(row["payload"]["message"]), None) for row in rows])
    if threshold and len(alerts.merge_storm(displayed)) >= threshold:
        return [rows]
    parent = list(range(len(rows)))

    def find(index):
        while parent[index] != index:
            index = parent[index]
        return index

    def join(indices):
        for index in indices[1:]:
            parent[find(index)] = find(indices[0])

    envelopes = defaultdict(list)
    for index, row in enumerate(rows):
        if key := row["payload"].get("envelope_key"):
            envelopes[key].append(index)
    for indices in envelopes.values():
        join(indices)
    origins = []
    alerts.merge_storm([unpack(row["payload"]["message"]) for row in rows], origins)
    for indices in origins:
        join(indices)
    bundles = defaultdict(list)
    for index, row in enumerate(rows):
        bundles[find(index)].append(row)
    return list(bundles.values())


async def dispatch(cfg, can_send, messages, threshold, parse_mode, factory, *,
                   accepted=None, finished=None, on_accept=None, now=None):
    now = _utc(now or datetime.now(timezone.utc))
    if not can_send:
        return False
    queued, event_map = await admit(factory, cfg, messages, threshold, parse_mode, now, on_accept)
    if accepted is not None:
        accepted.update(queued)
    all_ids = [event for events in event_map.values() for event in events if event is not None]
    deferred = DEFER.get()
    if deferred is not None:
        deferred.append((cfg, now, set(all_ids)))  # проход - после снятия блокировки (deferred_drain)
    else:
        await drain(factory, cfg, now)
    deliveries = await store.deliveries(factory, all_ids)
    complete = {event_id for event_id in all_ids if any(
        row["event_id"] == event_id and row["target"].get("required") and row["status"] == "confirmed"
        for row in deliveries)}
    terminal = complete | {event_id for event_id in all_ids if any(
        row["event_id"] == event_id and row["target"].get("required") for row in deliveries) and all(
        row["status"] in ("confirmed", "rejected")
        for row in deliveries if row["event_id"] == event_id and row["target"].get("required"))}
    confirmed = {index for index, events in event_map.items() if events and all(event in terminal for event in events)}
    for index, events in event_map.items():
        receipts = [{"chat": row["target"]["chat"], "id": row["message_id"]} for row in deliveries
                    if row["event_id"] in events and row["status"] == "confirmed" and row["message_id"]
                    and row["target"].get("editable")
                    and row["target"].get("route") != "personal" and row["target"].get("type") == "telegram"]
        for receipt in receipts:
            sent_to = getattr(messages[index], "sent_to", None)
            if isinstance(sent_to, list) and receipt not in sent_to:
                sent_to.append(receipt)
    if finished is not None:
        finished.update(confirmed)
    # Nothing queued while a caller requested delivery remains distinguishable
    # from an empty maintenance flush. Collector ownership uses accepted only.
    return len(confirmed) == len(messages)
