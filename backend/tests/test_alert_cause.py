"""«Почему» в пороговом алерте и гаситель мигания.

Живой случай 18.09.2026, stand-a: рекламная сеть залила 2.3 млн переходов в сутки
вместо обычных шести тысяч. Пришёл алерт «CPU 92%», и разбор занял вечер, хотя всё
нужное панель уже знала: топ процессов лежит в том же отчёте, а трафик и соединения
в минутной истории. Плюс наплыв держится сутками, CPU ходит вокруг порога, и на
каждый заход прилетала пара «сработало - отбой».
"""

from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from app import collector
from app.config import Settings
from app.db import Base, create_engine_and_factory
from app.models import Server, ServerMetric

TOP_CPU = [
    {"comm": "php-fpm", "cpu": 42.0, "rss": 300 * 1024 ** 2},
    {"comm": "php-fpm", "cpu": 31.0, "rss": 280 * 1024 ** 2},
    {"comm": "queue-worker", "cpu": 28.0, "rss": 120 * 1024 ** 2},
    {"comm": "nginx", "cpu": 9.0, "rss": 40 * 1024 ** 2},
    {"comm": "sshd", "cpu": 0.7, "rss": 8 * 1024 ** 2},
]


def _report(cpu: float, net: float, conn: float) -> dict:
    return {
        "cpu_percent": cpu, "mem_total": 16 * 1024 ** 3, "mem_used": 4 * 1024 ** 3,
        "net_rx": net, "net_tx": net / 10, "sock_tcp": conn, "top_cpu": TOP_CPU,
        "top_mem": [{"comm": "postgres", "rss": 3 * 1024 ** 3, "shared": 2 * 1024 ** 3},
                    {"comm": "clickhouse", "rss": 900 * 1024 ** 2}],
    }


def test_top_eaters_sums_processes_of_one_name():
    # у php-fpm полсотни воркеров: по отдельности каждый мелкий, вместе - вся нагрузка
    assert collector.top_eaters(_report(90, 0, 0), "cpu") == "php-fpm 73%, queue-worker 28%, nginx 9%"
    # мелочь ниже порога не упоминаем, sshd с его 0.7% в список не попал
    assert "sshd" not in collector.top_eaters(_report(90, 0, 0), "cpu")
    # память считаем приватную: shared_buffers постгреса это не его личные гигабайты
    assert collector.top_eaters(_report(90, 0, 0), "mem") == "postgres 1.0 ГБ, clickhouse 900 МБ"
    assert collector.top_eaters({}, "cpu") == ""


def test_surge_needs_a_real_stream():
    base = {"net": 200_000.0, "conn": 300.0}
    # трафик в 40 раз выше нормы этого часа
    assert "трафик x44" in collector.cause_text(_report(92, 8_000_000, 300), "cpu", base)
    # рост есть, но поток сам по себе мелкий: ночная нода, проснувшаяся под бэкап
    assert "трафик" not in collector.cause_text(_report(92, 700_000, 300), "cpu", {"net": 1000.0})
    # нормы нет (истории мало) - хвост только про процессы
    assert collector.cause_text(_report(92, 8_000_000, 300), "cpu", {}) == (
        " - больше всего CPU у php-fpm 73%, queue-worker 28%, nginx 9%"
    )


async def _panel(tmp_path, name="srv.db"):
    engine, factory = create_engine_and_factory(f"sqlite+aiosqlite:///{(tmp_path / name).as_posix()}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    return engine, factory


async def test_cpu_alert_says_who_eats_and_that_it_is_a_surge(tmp_path, monkeypatch):
    engine, factory = await _panel(tmp_path)
    now = datetime.now(timezone.utc)
    async with factory() as s:
        s.add(Server(
            name="stand-a", token_hash="x", enabled=True, backup_not_required=True,
            last_seen=now, last_report=_report(92, 9_000_000, 4000),
            cpu_alert_percent=90, mem_alert_percent=0, disk_alert_percent=0,
            alert_sustain_seconds=0, offline_after_seconds=120,
        ))
        await s.commit()
        # обычный день этого же часа: трафик 200 КБ/с, соединений 300
        for d in range(1, 8):
            for m in (-20, 0, 20):
                s.add(ServerMetric(
                    server_id=1, ts=now - timedelta(days=d) + timedelta(minutes=m),
                    cpu_percent=30, net_rx=180_000, net_tx=20_000, sock_tcp=300,
                ))
        await s.commit()

    sent: list[str] = []

    async def fake_send(cfg, text, parse_mode=None):
        sent.append(text)
        return []

    monkeypatch.setattr("app.alerts.send_alert", fake_send)
    await collector.evaluate_servers(factory, Settings(alert_webhook="http://hook"), now)
    assert len(sent) == 1, sent
    from app.alerts import full_text

    # в чате - что случилось и главный пожиратель, разбор с наплывом - в полном тексте
    assert sent[0].startswith("⚠️⚡") and "<b>CPU загружен на 92%</b>" in sent[0]
    assert "Грузит: php-fpm" in sent[0] and "больше всего" not in sent[0]
    full = full_text(sent[0])
    assert "CPU 92% ≥ 90%" in full
    assert "больше всего CPU у php-fpm 73%, queue-worker 28%" in full
    assert "трафик x50 и соединений x13 к обычному для этого часа" in full
    await engine.dispose()


async def test_cpu_alert_without_history_looks_as_before(tmp_path, monkeypatch):
    engine, factory = await _panel(tmp_path, "srv2.db")
    now = datetime.now(timezone.utc)
    async with factory() as s:
        s.add(Server(
            name="node", token_hash="x", enabled=True, backup_not_required=True,
            last_seen=now, last_report={"cpu_percent": 95}, cpu_alert_percent=90,
            mem_alert_percent=0, disk_alert_percent=0, alert_sustain_seconds=0,
        ))
        await s.commit()

    sent: list[str] = []

    async def fake_send(cfg, text, parse_mode=None):
        sent.append(text)
        return []

    monkeypatch.setattr("app.alerts.send_alert", fake_send)
    await collector.evaluate_servers(factory, Settings(alert_webhook="http://hook"), now)
    # ни процессов, ни истории: хвоста нет, «{cause}» в текст не протекает
    from app.alerts import full_text

    assert len(sent) == 1 and sent[0].endswith("<b>CPU загружен на 95%</b>") and "cause" not in sent[0]
    assert full_text(sent[0]).endswith("CPU 95% ≥ 90%") and "cause" not in full_text(sent[0])
    await engine.dispose()


async def test_metric_walking_around_threshold_goes_quiet(tmp_path, monkeypatch):
    engine, factory = await _panel(tmp_path, "flap.db")
    start = datetime.now(timezone.utc) - timedelta(hours=5)
    async with factory() as s:
        s.add(Server(
            name="node", token_hash="x", enabled=True, backup_not_required=True,
            last_seen=start, last_report={"cpu_percent": 95}, cpu_alert_percent=90,
            mem_alert_percent=0, disk_alert_percent=0, alert_sustain_seconds=0,
        ))
        await s.commit()

    sent: list[str] = []

    async def fake_send(cfg, text, parse_mode=None):
        sent.append(text)
        return []

    monkeypatch.setattr("app.alerts.send_alert", fake_send)
    settings = Settings(alert_webhook="http://hook")

    async def tick(minutes: int, cpu: float) -> list[str]:
        sent.clear()
        now = start + timedelta(minutes=minutes)
        async with factory() as s:
            srv = await s.scalar(select(Server))
            srv.last_seen = now
            srv.last_report = {"cpu_percent": cpu}
            await s.commit()
        await collector.evaluate_servers(factory, settings, now)
        return list(sent)

    from app.alerts import full_text

    # два захода за порог и обратно: пишем как раньше, по паре сообщений
    assert any("CPU загружен на 95%" in x for x in await tick(0, 95))
    assert any("вернулся" in x or "снова" in x for x in await tick(30, 40))
    assert any("CPU загружен на 95%" in x for x in await tick(60, 95))
    assert await tick(90, 40) != []
    # третий заход за те же 6 часов - одно сообщение про мигание, дальше тишина
    third = await tick(120, 95)
    assert len(third) == 1 and "<b>CPU скачет около порога</b>" in third[0]
    assert "молчу, пока не утихнет" in third[0]
    assert "ходит вокруг порога" in full_text(third[0])
    assert await tick(150, 40) == []
    assert await tick(180, 95) == []
    # 6 часов от первого захода прошло, но последний был 4 часа назад: серия еще идет
    assert await tick(60 * 7, 40) == []
    # 6 часов без заходов, метрика в норме - короткий отбой, и снова можно алертить
    lift = await tick(60 * 9 + 10, 40)
    assert len(lift) == 1 and "CPU снова в норме" in lift[0]
    assert any("CPU загружен на 95%" in x for x in await tick(60 * 9 + 40, 95))
    await engine.dispose()


def test_web_rate_block_is_taken_only_while_fresh():
    now = datetime.now(timezone.utc)
    fresh = {"web-rate": {"ts": now.timestamp() - 30, "rpm": 6042, "logs": []}}
    assert collector.web_rate_total(fresh, now) == 6042
    # хелпер встал: вчерашний поток не должен выглядеть как сегодняшний
    old = {"web-rate": {"ts": now.timestamp() - 3600, "rpm": 6042}}
    assert collector.web_rate_total(old, now) is None
    assert collector.web_rate_total(None, now) is None
    assert collector.web_rate_total({"web-rate": {"rpm": 10}}, now) is None


async def test_requests_are_preferred_over_bytes(tmp_path, monkeypatch):
    engine, factory = await _panel(tmp_path, "rpm.db")
    now = datetime.now(timezone.utc)
    rep = _report(92, 300_000, 900)
    rep["extras"] = {"web-rate": {"ts": now.timestamp() - 20, "rpm": 6000, "logs": [
        {"log": "/var/log/nginx/betsite.access.log", "rpm": 5800, "sites": ["play-betsite.top"]}]}}
    async with factory() as s:
        s.add(Server(
            name="stand-a", token_hash="x", enabled=True, backup_not_required=True,
            last_seen=now, last_report=rep, cpu_alert_percent=90, mem_alert_percent=0,
            disk_alert_percent=0, alert_sustain_seconds=0,
        ))
        await s.commit()
        for d in range(1, 8):
            for m in (-20, 0, 20):
                s.add(ServerMetric(
                    server_id=1, ts=now - timedelta(days=d) + timedelta(minutes=m),
                    cpu_percent=30, net_rx=180_000, net_tx=20_000, sock_tcp=300, web_rpm=150,
                ))
        await s.commit()

    sent: list[str] = []

    async def fake_send(cfg, text, parse_mode=None):
        sent.append(text)
        return []

    monkeypatch.setattr("app.alerts.send_alert", fake_send)
    await collector.evaluate_servers(factory, Settings(alert_webhook="http://hook"), now)
    # редиректы по 300 байт канал почти не шевелят, поэтому о байтах молчим, а запросы
    # выросли в 40 раз - о них и говорим
    from app.alerts import full_text

    assert len(sent) == 1 and "запросов к веб-серверу x40 к обычному для этого часа" in full_text(sent[0])
    assert "трафик" not in full_text(sent[0]) and "трафик" not in sent[0]
    await engine.dispose()


async def test_report_stores_requests_per_minute(client, auth_headers):
    """Блок хелпера приезжает в extras как есть, панель кладёт сумму в тайм-серию:
    иначе не с чем сравнивать наплыв и нечего рисовать на графике."""
    import time

    r = await client.post("/api/servers", json={"name": "web1"}, headers=auth_headers)
    token = r.json()["token"]
    sid = r.json()["server"]["id"]
    report = {
        "hostname": "h1", "os": "Ubuntu 24.04", "agent_version": "2.9",
        "cpu_percent": 12.5, "mem_used": 50, "mem_total": 100,
        "extras": {"web-rate": {"ts": int(time.time()), "rpm": 6042, "e5": 12, "logs": [
            {"log": "/var/log/nginx/betsite.access.log", "rpm": 6000, "e5": 12,
             "sites": ["play-betsite.top"]},
            {"log": "/var/log/pods/ingress-nginx_ingress-nginx-controller-abc_uid/controller/0.log",
             "name": "ingress-nginx/ingress-nginx-controller-abc", "rpm": 42, "e5": 0}]}},
    }
    r = await client.post("/api/agent/report", json=report,
                          headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200
    r = await client.get(f"/api/servers/{sid}/metrics", headers=auth_headers)
    # ошибки едут той же строкой: 0.1-0.3% 5xx синтетический монитор не увидит, а
    # счётчик по логам - да (ради этого и считаем коды ответа)
    assert r.json()[0]["web_rpm"] == 6042 and r.json()[0]["web_5xx"] == 12


async def test_dead_pod_of_a_controller_alerts_and_jobs_do_not(tmp_path, monkeypatch):
    """k8s-b, 23.09.2026: ClickHouse и PostgreSQL лежали по семь часов (не нашлись
    секрет и сертификат), и панель не сказала об этом ни разу. Поды Job'ов при этом
    алертить нельзя: на одной ноде их набралось 19 штук с ImagePullBackOff."""
    engine, factory = await _panel(tmp_path, "pods.db")
    now = datetime.now(timezone.utc)
    pods = [
        {"ns": "default", "name": "postgres-0", "phase": "Running", "ready": False,
         "owner": "StatefulSet", "reason": "CrashLoopBackOff", "restarts": 83},
        {"ns": "tech1", "name": "cron-aggregate-29661745-758l6", "phase": "Pending",
         "ready": False, "owner": "Job", "reason": "ImagePullBackOff"},
        {"ns": "default", "name": "envoy-gateway-fc4", "phase": "Running", "ready": True,
         "owner": "ReplicaSet"},
    ]
    async with factory() as s:
        s.add(Server(
            name="k8s-b", token_hash="x", enabled=True, backup_not_required=True,
            last_seen=now, cpu_alert_percent=0, mem_alert_percent=0, disk_alert_percent=0,
            alert_sustain_seconds=0,
            last_report={"cpu_percent": 5, "kube": {"present": True, "access": True, "pods": pods}},
        ))
        await s.commit()

    sent: list[str] = []

    async def fake_send(cfg, text, parse_mode=None):
        sent.append(text)
        return []

    monkeypatch.setattr("app.alerts.send_alert", fake_send)
    settings = Settings(alert_webhook="http://hook")
    await collector.evaluate_servers(factory, settings, now)
    assert len(sent) == 1, sent
    from app.alerts import full_text

    # в чате - ворклоад без номера реплики и причина, счетчик рестартов - в полном тексте
    assert sent[0].startswith("🔴☸️") and "<b>Не поднимается под</b>" in sent[0]
    assert "default/postgres (CrashLoopBackOff)" in sent[0]
    assert "default/postgres-0 (CrashLoopBackOff, 83 рестарта)" in full_text(sent[0])
    assert "cron-aggregate" not in full_text(sent[0])  # Job - не наша забота

    # повторно молчим
    sent.clear()
    await collector.evaluate_servers(factory, settings, now + timedelta(minutes=5))
    assert sent == []

    # под поднялся - отбой
    async with factory() as s:
        srv = await s.scalar(select(Server))
        ok = [dict(p) for p in pods]
        ok[0].update(ready=True, reason="")
        srv.last_report = {"cpu_percent": 5, "kube": {"present": True, "access": True, "pods": ok}}
        srv.last_seen = now + timedelta(minutes=10)
        await s.commit()
    await collector.evaluate_servers(factory, settings, now + timedelta(minutes=10))
    # под в CrashLoopBackOff между падениями бывает Running: отбой только после 15 минут
    assert sent == []
    async with factory() as s:
        srv = await s.scalar(select(Server))
        srv.last_seen = now + timedelta(minutes=26)
        await s.commit()
    await collector.evaluate_servers(factory, settings, now + timedelta(minutes=26))
    assert len(sent) == 1 and sent[0].startswith("✅") and "поды поднялись" in sent[0]
    await engine.dispose()


def test_web_error_rule_needs_a_real_count_and_a_real_share():
    # балансер из разбора: 0.2% ошибок при большом потоке - повод
    assert collector.web_error_level(total=500_000, errs=1_000, points=15, threshold=0.05)
    # одна случайная 503 на маленькой ноде - 0.09%, но будить из-за неё нельзя
    assert not collector.web_error_level(total=1_115, errs=1, points=15, threshold=0.05)
    # ошибок много, но на таком потоке это шум: 0.001%
    assert not collector.web_error_level(total=3_000_000, errs=30, points=15, threshold=0.05)
    # окно не набралось (только что раскатили хелпер) - молчим
    assert not collector.web_error_level(total=50_000, errs=500, points=3, threshold=0.05)
    # правило выключено
    assert not collector.web_error_level(total=50_000, errs=500, points=15, threshold=0)
    # 120 ошибок за одну минуту - рестарт при деплое, он проходит сам
    assert not collector.web_error_level(total=12_000, errs=120, points=15, threshold=0.05, minutes=1)
    assert not collector.web_error_level(total=12_000, errs=120, points=15, threshold=0.05, minutes=2)
    assert collector.web_error_level(total=12_000, errs=120, points=15, threshold=0.05, minutes=3)


async def test_5xx_alert_says_where_codes_and_paths(tmp_path, monkeypatch):
    """Кейс 23.09: ingress-nginx отдавал 503 на 0.1-0.28% запросов. Первый вариант алерта
    писал «сверху ...», и по нему было непонятно, что это; а если ошибки кончились за
    минуту до отправки, «где» не было вовсе. Теперь «где» собирается из минут с ошибками
    за окно: лог, коды, частые пути."""
    from app.models import WebErrorSample

    engine, factory = await _panel(tmp_path, "e5.db")
    now = datetime.now(timezone.utc)
    async with factory() as s:
        s.add(Server(
            name="lb-a-wn9", token_hash="x", enabled=True, backup_not_required=True,
            last_seen=now, last_report={"cpu_percent": 20}, cpu_alert_percent=0,
            mem_alert_percent=0, disk_alert_percent=0, alert_sustain_seconds=900,
            web_5xx_alert_percent=0.05,
        ))
        await s.commit()
        for m in range(15):
            ts = now - timedelta(minutes=m)
            s.add(ServerMetric(server_id=1, ts=ts, cpu_percent=20, web_rpm=40000, web_5xx=80))
            s.add(WebErrorSample(
                server_id=1, ts=ts, src_ts=1000 + m, e5=80, rpm=39000,
                log="/var/log/pods/ingress-nginx_ingress-nginx-controller-569b_uid/controller/0.log",
                label="ingress-nginx/ingress-nginx-controller-569b",
                codes={"503": 80}, paths=[{"p": "/api/v{n}/stat", "n": 60}, {"p": "/", "n": 20}],
            ))
        await s.commit()

    sent: list[str] = []

    async def fake_send(cfg, text, parse_mode=None):
        sent.append(text)
        return []

    monkeypatch.setattr("app.alerts.send_alert", fake_send)
    await collector.evaluate_servers(
        factory, Settings(alert_webhook="http://hook", panel_url="https://kervax.test"), now)
    assert len(sent) == 1, sent
    from app.alerts import full_text

    msg = sent[0]
    # в чате: доля, где и с каким кодом, частый путь
    assert msg.startswith("🔴🌐") and "<b>0.2% запросов с ошибкой 5xx</b>" in msg
    assert "ingress-nginx-controller-569b: 503" in msg
    assert "Чаще всего: /api/v{n}/stat" in msg
    # в полном тексте - с числами
    full = full_text(msg)
    assert "0.20% запросов за 15 минут закончились ошибкой 5xx (1200 из 600000)" in full
    assert "Больше всего: ingress-nginx/ingress-nginx-controller-569b - 1200" in full
    assert "Коды: 503 - 1200" in full
    assert "Чаще всего падает: /api/v{n}/stat - 900" in full
    assert "сверху" not in full
    # ссылка ведёт на раздел «Веб» карточки, где эти ошибки видны подробно
    assert "sec=web" in msg
    await engine.dispose()


async def test_5xx_bursts_within_an_hour_are_one_story(tmp_path, monkeypatch):
    """web-a: ошибки шли пачками, 15 минут есть, 15 нет, и за 45 минут пришли две
    пары «ошибки - снова в норме». Отбой теперь только после часа подряд без превышения."""
    engine, factory = await _panel(tmp_path, "burst.db")
    t0 = datetime.now(timezone.utc) - timedelta(hours=3)
    async with factory() as s:
        s.add(Server(name="web-a", token_hash="x", enabled=True, backup_not_required=True,
                     last_seen=t0, last_report={"cpu_percent": 5}, cpu_alert_percent=0,
                     mem_alert_percent=0, disk_alert_percent=0, web_5xx_alert_percent=0.05))
        await s.commit()

    sent: list[str] = []

    async def fake_send(cfg, text, parse_mode=None):
        sent.append(text)
        return []

    monkeypatch.setattr("app.alerts.send_alert", fake_send)
    settings = Settings(alert_webhook="http://hook")

    from app.models import WebErrorSample

    async def tick(minute: int, errors: int) -> list[str]:
        """Минута `minute` от t0; за последние 15 минут на ноде errors ошибок из 450."""
        sent.clear()
        now = t0 + timedelta(minutes=minute)
        async with factory() as s:
            srv = await s.scalar(select(Server))
            srv.last_seen = now
            await s.execute(__import__("sqlalchemy").delete(ServerMetric))
            await s.execute(__import__("sqlalchemy").delete(WebErrorSample))
            for m in range(15):
                ts = now - timedelta(minutes=m)
                s.add(ServerMetric(server_id=1, ts=ts, cpu_percent=5,
                                   web_rpm=30, web_5xx=errors / 15))
                if errors:  # ошибки размазаны по всем минутам окна, как у пачек web-a
                    s.add(WebErrorSample(server_id=1, ts=ts, src_ts=int(ts.timestamp()),
                                         e5=max(1, errors // 15), rpm=30,
                                         log="/var/log/nginx/access.log", label="form.shop.example"))
            await s.commit()
        await collector.evaluate_servers(factory, settings, now)
        return list(sent)

    assert len(await tick(0, 41)) == 1          # пачка - алерт
    assert await tick(15, 0) == []              # затихло, но отбоя нет
    assert await tick(30, 44) == []             # новая пачка - та же история, без повтора
    assert await tick(45, 0) == []
    assert await tick(90, 0) == []              # чисто 45 минут - ещё рано
    rec = await tick(110, 0)                    # чисто больше часа - отбой
    assert len(rec) == 1 and rec[0].startswith("✅") and "ошибок 5xx больше нет" in rec[0]
    await engine.dispose()


async def test_error_minutes_are_stored_once_and_shown_per_log(client, auth_headers):
    """Блок с ошибками агент шлёт с каждым отчётом, а хелпер обновляет его раз в минуту:
    в историю минута должна попасть один раз. Страница карточки собирает её по логам."""
    import time

    r = await client.post("/api/servers", json={"name": "web2"}, headers=auth_headers)
    token, sid = r.json()["token"], r.json()["server"]["id"]
    block = {"ts": int(time.time()), "rpm": 500, "e5": 44, "logs": [
        {"log": "/var/log/nginx/access.log", "rpm": 450, "e5": 44,
         "sites": ["form.shop.example", "mobile-app-prod.shop.example", "mobile.shop.example"],
         "c5": {"502": 30, "504": 14}, "p5": [{"p": "/api/v{n}/form", "n": 38}]},
        {"log": "/var/log/nginx/other.log", "rpm": 50, "e5": 0, "sites": ["ok.shop.example"]},
    ]}
    report = {"hostname": "h", "os": "U", "agent_version": "2.10", "cpu_percent": 5,
              "mem_used": 1, "mem_total": 2, "extras": {"web-rate": block}}
    for _ in range(3):  # один и тот же блок в трёх отчётах подряд
        r = await client.post("/api/agent/report", json=report,
                              headers={"Authorization": f"Bearer {token}"})
        assert r.status_code == 200
    r = await client.get(f"/api/servers/{sid}/web-errors?hours=1", headers=auth_headers)
    assert r.status_code == 200
    rows = r.json()
    assert len(rows) == 1  # лог без ошибок в историю не попадает
    row = rows[0]
    assert row["label"] == "form.shop.example, mobile-app-prod.shop.example +1"
    assert row["errors"] == 44 and row["minutes"] == 1  # не 132: повторы отсечены
    assert row["codes"] == {"502": 30, "504": 14}
    assert row["paths"] == [{"p": "/api/v{n}/form", "n": 38}]


def test_log_label_names_container_and_merges_old_records():
    """Домены одной строкой - это один nginx: все свои сайты он пишет в общий лог. Имя
    контейнера впереди это объясняет. Старые записи ("домены и еще N", ключ - путь
    json-лога) сводятся с новыми по доменам, а не показываются второй строкой."""
    new = collector.web_log_label({"log": "docker:kervax-frontend-1", "name": "kervax-frontend-1",
                                   "sites": ["kervax.example.org"]})
    assert new == "kervax-frontend-1 (kervax.example.org)"
    many = collector.web_log_label({"name": "edge", "sites": ["a.ru", "b.ru", "c.ru", "d.ru"]})
    assert many == "edge (a.ru, b.ru +2)"
    assert collector.web_log_label({"name": "prod/api-7d9f", "sites": ["x.ru"]}) == "prod/api-7d9f (x.ru)"
    assert collector.web_log_label({"log": "/var/log/nginx/access.log"}) == "access.log"
    assert collector.web_label_key(new) == collector.web_label_key("kervax.example.org")
    assert collector.web_label_key(many) == collector.web_label_key("a.ru, b.ru и ещё 2")
    assert collector.web_label_key("prod/api-7d9f") == "prod/api-7d9f"


def test_breakdown_keeps_busiest_logs_and_stretches_codes():
    """Для стека на графике: пятерка самых нагруженных логов и 5xx по кодам. На большом
    потоке helper домножает число ошибок, а коды нет - коды растягиваем до числа ошибок."""
    now = datetime.now(timezone.utc)
    logs = [{"log": f"/l{i}", "name": f"c{i}", "rpm": 10 * i, "e5": 0} for i in range(1, 7)]
    logs.append({"log": "docker:big", "name": "big", "sites": ["big.ru"], "rpm": 900, "e5": 40,
                 "c5": {"502": 3, "504": 1}})
    logs.append({"log": "/old", "name": "old", "rpm": 5, "e5": 2})  # хелпер до 0.12, без кодов
    logs.append({"log": "/idle", "name": "idle", "rpm": 0, "e5": 0})
    block = {"ts": int(now.timestamp()), "rpm": 1115, "e5": 42, "logs": logs}
    tops, codes = collector.web_breakdown({"web-rate": block}, now)
    assert [x["k"] for x in tops] == ["big (big.ru)", "c6", "c5", "c4", "c3"]
    assert tops[0] == {"k": "big (big.ru)", "r": 900, "e": 40}
    assert codes == [{"c": "502", "n": 30.0}, {"c": "504", "n": 10.0}, {"c": "5xx", "n": 2.0}]
    # протухший блок - разбивки нет, как нет и самих чисел
    stale = {**block, "ts": int(now.timestamp()) - 3600}
    assert collector.web_breakdown({"web-rate": stale}, now) == (None, None)


def test_breakdown_buckets_count_missing_log_as_zero():
    """В бакете длинного окна лог мог выпасть из пятерки в какую-то минуту. Считаем его там
    нулем: иначе полосы стека в сумме вылезали выше общего числа запросов."""
    from app.api.servers import _bin_metrics

    # начало бакета суточного окна (шаг 288 с), чтобы обе минуты легли в один бакет
    t0 = datetime.fromtimestamp(1790424000 // 288 * 288, timezone.utc)
    rows = [
        ServerMetric(server_id=1, ts=t0, web_rpm=14, web_5xx=3,
                     web_top=[{"k": "a", "r": 10, "e": 3}, {"k": "b", "r": 4, "e": 0}],
                     web_codes=[{"c": "502", "n": 3}]),
        ServerMetric(server_id=1, ts=t0 + timedelta(minutes=1), web_rpm=6, web_5xx=0,
                     web_top=[{"k": "a", "r": 6, "e": 0}], web_codes=[]),
    ]
    out = _bin_metrics(rows, 24)
    assert len(out) == 1
    m = out[0]
    assert m.web_rpm == 10
    assert m.web_top == [{"k": "a", "r": 8.0, "e": 1.5}, {"k": "b", "r": 2.0, "e": 0.0}]
    assert m.web_codes == [{"c": "502", "n": 1.5}]
    assert sum(x["r"] for x in m.web_top) == m.web_rpm


async def test_errors_page_merges_one_container_across_helper_versions(client, auth_headers):
    """Живой случай mon-b: 502 фронта панели за время деплоя показывались двумя
    строками - до хелпера 0.13 лог назывался путем json-файла, после - docker:имя."""
    from app.models import WebErrorSample

    r = await client.post("/api/servers", json={"name": "web3"}, headers=auth_headers)
    sid = r.json()["server"]["id"]
    now = datetime.now(timezone.utc)
    factory = client._transport.app.state.session_factory  # noqa: SLF001
    async with factory() as s:
        s.add(WebErrorSample(server_id=sid, ts=now - timedelta(hours=3), src_ts=1,
                             log="/var/lib/docker/containers/ab12/ab12-json.log",
                             label="kervax.example.org", e5=4, rpm=40, codes={"502": 4}))
        s.add(WebErrorSample(server_id=sid, ts=now - timedelta(minutes=5), src_ts=2,
                             log="docker:kervax-frontend-1",
                             label="kervax-frontend-1 (kervax.example.org)", e5=6, rpm=40,
                             codes={"502": 6}))
        await s.commit()
    r = await client.get(f"/api/servers/{sid}/web-errors?hours=24", headers=auth_headers)
    rows = r.json()
    assert len(rows) == 1
    assert rows[0]["label"] == "kervax-frontend-1 (kervax.example.org)"  # подпись - свежая
    assert rows[0]["errors"] == 10 and rows[0]["minutes"] == 2
    assert rows[0]["codes"] == {"502": 10}


async def test_restart_burst_of_502_is_not_an_alert(tmp_path, monkeypatch):
    """Живой случай 26.09.2026: деплой панели на минуту роняет бэкенд, фронт отвечает 502 на
    запросы агентов - 100-130 ошибок за одну минуту. Алерт уходил на каждый деплой, а через
    час отбой. Рестарт проходит сам, будить из-за него нельзя; если же ошибки идут минута
    за минутой - это поломка."""
    from app.models import WebErrorSample

    engine, factory = await _panel(tmp_path, "restart.db")
    now = datetime.now(timezone.utc)
    async with factory() as s:
        s.add(Server(name="mon-b", token_hash="x", enabled=True, backup_not_required=True,
                     last_seen=now, last_report={"cpu_percent": 5}, cpu_alert_percent=0,
                     mem_alert_percent=0, disk_alert_percent=0, web_5xx_alert_percent=0.05))
        await s.commit()
        for m in range(15):
            ts = now - timedelta(minutes=m)
            burst = m in (4, 5)  # рестарт на стыке двух минут
            s.add(ServerMetric(server_id=1, ts=ts, cpu_percent=5, web_rpm=800,
                               web_5xx=65 if burst else 0))
            if burst:
                # та же минута helper'а могла попасть в две точки истории - считаем её одной
                for dup in (0, 1):
                    s.add(WebErrorSample(server_id=1, ts=ts + timedelta(seconds=dup * 20),
                                         src_ts=int(ts.timestamp()), e5=65, rpm=800,
                                         log="docker:kervax-frontend-1", label="kervax-frontend-1",
                                         codes={"502": 65}))
        await s.commit()

    sent: list[str] = []

    async def fake_send(cfg, text, parse_mode=None):
        sent.append(text)
        return []

    monkeypatch.setattr("app.alerts.send_alert", fake_send)
    settings = Settings(alert_webhook="http://hook")
    await collector.evaluate_servers(factory, settings, now)
    assert sent == []  # 130 ошибок, 1.08% - но за две минуты
    # а три минуты подряд - уже не рестарт
    async with factory() as s:
        ts = now - timedelta(minutes=6)
        s.add(WebErrorSample(server_id=1, ts=ts, src_ts=int(ts.timestamp()), e5=10, rpm=800,
                             log="docker:kervax-frontend-1", label="kervax-frontend-1"))
        await s.commit()
    await collector.evaluate_servers(factory, settings, now + timedelta(seconds=30))
    assert len(sent) == 1 and "ошибкой 5xx" in sent[0]
    await engine.dispose()


async def test_muted_log_drops_out_of_the_5xx_alert(tmp_path, monkeypatch):
    """stand-a: боты получают 500 на robots.txt от одного из доменов ноды. Заглушили этот
    лог - он выпадает из расчета, а ошибки второго лога той же ноды алертят как раньше, и
    в "где" заглушенного нет."""
    from app.models import WebErrorSample

    engine, factory = await _panel(tmp_path, "wmute.db")
    now = datetime.now(timezone.utc)
    noisy = "bookhub-nginx (books.example, hub.books.example +3)"
    async with factory() as s:
        s.add(Server(name="stand-a", token_hash="x", enabled=True, backup_not_required=True,
                     last_seen=now, last_report={"cpu_percent": 5}, cpu_alert_percent=0,
                     mem_alert_percent=0, disk_alert_percent=0, web_5xx_alert_percent=0.05,
                     alert_mutes=["web_5xx:books.example, hub.books.example +3"]))
        await s.commit()
        for m in range(15):
            ts = now - timedelta(minutes=m)
            s.add(ServerMetric(server_id=1, ts=ts, cpu_percent=5, web_rpm=2000, web_5xx=10))
            s.add(WebErrorSample(server_id=1, ts=ts, src_ts=int(ts.timestamp()), e5=10, rpm=80,
                                 log="docker:bookhub-nginx", label=noisy, codes={"500": 10},
                                 paths=[{"p": "/robots.txt", "n": 10}]))
        await s.commit()

    sent: list[str] = []

    async def fake_send(cfg, text, parse_mode=None):
        sent.append(text)
        return []

    monkeypatch.setattr("app.alerts.send_alert", fake_send)
    settings = Settings(alert_webhook="http://hook")
    await collector.evaluate_servers(factory, settings, now)
    assert sent == []  # 150 ошибок, 0.5% - но все от заглушенного лога

    async with factory() as s:
        for m in range(15):
            ts = now - timedelta(minutes=m)
            s.add(WebErrorSample(server_id=1, ts=ts, src_ts=int(ts.timestamp()), e5=5, rpm=500,
                                 log="docker:betsite-nginx", label="betsite-nginx (admin.partners.example)",
                                 codes={"502": 5}))
        for row in await s.scalars(select(ServerMetric)):
            row.web_5xx = 15
        await s.commit()
    await collector.evaluate_servers(factory, settings, now + timedelta(seconds=30))
    assert len(sent) == 1, sent
    from app.alerts import full_text

    assert "betsite-nginx (admin.partners.example): 502" in sent[0] and "books" not in full_text(sent[0])
    assert "(75 из 30000)" in full_text(sent[0])  # ошибки заглушенного лога вычтены
    await engine.dispose()


def test_scanner_probe_paths_are_recognized():
    """Пути, которые живой посетитель не запрашивает: служебные файлы с точкой, /@fs/ dev-сервера
    Vite, выход за корень. /.well-known/ и /robots.txt - настоящие пути."""
    po = collector.probe_only
    assert po([{"p": "/@fs/.env", "n": 4}, {"p": "/@fs/src/.env", "n": 2},
               {"p": "/@fs/var/task/.env", "n": 1}, {"p": "/@fs/app/.env.production", "n": 1}])
    assert po([{"p": "/.git/config", "n": 3}, {"p": "/.aws/credentials", "n": 1}])
    assert po([{"p": "/static/../../etc/passwd", "n": 1}])
    assert po([{"p": "/vendor/phpunit/phpunit/src/Util/PHP/eval-stdin.php", "n": 2}])
    assert not po([{"p": "/@fs/.env", "n": 4}, {"p": "/api/orders", "n": 1}])
    assert not po([{"p": "/robots.txt", "n": 4}])
    assert not po([{"p": "/.well-known/acme-challenge/x", "n": 1}])
    assert not po([])
    assert not po(None)


async def test_scanner_probes_do_not_raise_the_5xx_alert(tmp_path, monkeypatch):
    """07.10.2026 stand-a: сканер под видом Googlebot и GPTBot пробовал /@fs/.env и соседей,
    приложение отвечало 500, и при 30 тыс. запросов 22 таких ответа дали алерт. Минуты, где
    ошибки только на пробах, в алерт не входят, настоящие ошибки рядом алертят как раньше."""
    from app.models import WebErrorSample

    engine, factory = await _panel(tmp_path, "wprobe.db")
    now = datetime.now(timezone.utc)
    dreamsite = "dreamsite-nginx (dreamsite.one, www.dreamsite.one +8)"
    probes = [{"p": "/@fs/.env", "n": 4}, {"p": "/@fs/src/.env", "n": 2},
              {"p": "/@fs/var/task/.env", "n": 1}, {"p": "/@fs/root/.env", "n": 1}]
    async with factory() as s:
        s.add(Server(name="stand-a", token_hash="x", enabled=True, backup_not_required=True,
                     last_seen=now, last_report={"cpu_percent": 5}, cpu_alert_percent=0,
                     mem_alert_percent=0, disk_alert_percent=0, web_5xx_alert_percent=0.05))
        await s.commit()
        for m in range(15):
            ts = now - timedelta(minutes=m)
            burst = m % 3 == 0  # пачка от сканера раз в три минуты
            s.add(ServerMetric(server_id=1, ts=ts, cpu_percent=5, web_rpm=2000,
                               web_5xx=20 if burst else 0))
            if burst:
                s.add(WebErrorSample(server_id=1, ts=ts, src_ts=int(ts.timestamp()), e5=20, rpm=80,
                                     log="docker:dreamsite-nginx", label=dreamsite, codes={"500": 20},
                                     paths=probes))
        await s.commit()

    sent: list[str] = []

    async def fake_send(cfg, text, parse_mode=None):
        sent.append(text)
        return []

    monkeypatch.setattr("app.alerts.send_alert", fake_send)
    settings = Settings(alert_webhook="http://hook")
    await collector.evaluate_servers(factory, settings, now)
    assert sent == []  # 100 ошибок, 0.33%, пять минут - но все на пробах сканера

    async with factory() as s:
        for m in range(15):
            ts = now - timedelta(minutes=m)
            s.add(WebErrorSample(server_id=1, ts=ts, src_ts=int(ts.timestamp()), e5=5, rpm=500,
                                 log="docker:betsite-nginx", label="betsite-nginx (admin.partners.example)",
                                 codes={"502": 5}, paths=[{"p": "/api/bets", "n": 5}]))
        for row in await s.scalars(select(ServerMetric)):
            row.web_5xx = (row.web_5xx or 0) + 5
        await s.commit()
    await collector.evaluate_servers(factory, settings, now + timedelta(seconds=30))
    assert len(sent) == 1, sent
    from app.alerts import full_text

    assert "betsite-nginx (admin.partners.example): 502" in sent[0] and "Чаще всего: /api/bets" in sent[0]
    assert "dreamsite" not in full_text(sent[0])
    assert "(75 из 30000)" in full_text(sent[0])  # ответы сканеру вычтены
    await engine.dispose()


def test_pod_log_key_is_its_controller():
    """Имя пода меняется при каждом выкате: без этого строки одного деплоймента множились,
    а заглушенный лог снова алертил после первого рестарта."""
    k = collector.web_label_key
    assert k("default/ingress-nginx-controller-5c67cd68dd-djg5j") == "default/ingress-nginx-controller"
    assert k("default/ingress-nginx-controller-5c67cd68dd-xwm58") == "default/ingress-nginx-controller"
    assert k("kube-system/kube-proxy-x7k2p") == "kube-system/kube-proxy"  # DaemonSet
    assert k("default/postgres-0") == "default/postgres-0"                # StatefulSet
    assert k("ns/web-12345") == "ns/web-12345"                            # живое имя


async def test_one_log_can_be_snoozed_via_api(client, auth_headers):
    r = await client.post("/api/servers", json={"name": "w"}, headers=auth_headers)
    sid = r.json()["server"]["id"]
    kind = "web_5xx:books.example, hub.books.example +3"
    r = await client.post(f"/api/servers/{sid}/snooze-alert", json={"kind": kind, "hours": 24},
                          headers=auth_headers)
    assert r.status_code == 200, r.text
    assert kind in r.json()["alert_snoozes"]
    # прочий мусор в ключе по-прежнему не проходит
    r = await client.post(f"/api/servers/{sid}/snooze-alert", json={"kind": "Bad Kind", "hours": 1},
                          headers=auth_headers)
    assert r.status_code == 422


def test_chart_bands_merge_pods_of_one_deployment_and_same_apps():
    """Имя пода меняется при каждом выкате, контейнер Coolify - при каждом деплое: полоса
    графика по ним менялась бы вместе с именем. Одинаковые подписи складываются."""
    now = datetime.now(timezone.utc)
    logs = [
        {"log": "/var/log/pods/a/0.log", "name": "default/ingress-nginx-controller-5c67cd68dd-djg5j", "rpm": 300},
        {"log": "/var/log/pods/b/0.log", "name": "default/ingress-nginx-controller-5c67cd68dd-xwm58", "rpm": 200},
        {"log": "docker:x47reo0hm6t0s5gwq1fziepm-082822316403", "name": "form", "rpm": 7},
        {"log": "docker:x47reo0hm6t0s5gwq1fziepm-093000000000", "name": "form", "rpm": 3},
    ]
    block = {"ts": int(now.timestamp()), "rpm": 510, "e5": 0, "logs": logs}
    tops, _ = collector.web_breakdown({"web-rate": block}, now)
    assert tops == [{"k": "default/ingress-nginx-controller", "r": 500, "e": 0},
                    {"k": "form", "r": 10, "e": 0}]


def test_ingress_pod_label_has_its_hosts_and_a_stable_key():
    """corp-ai-dev: у логов ingress-nginx в панели было только имя пода, хотя
    хосты Ingress лежат в его nginx.conf. Helper 0.18 их читает; в подписи - контроллер и
    домены, ключ (для сведения строк и глушения) - только контроллер."""
    hosts = ["chat-dev.corp.example", "docs-dev.corp.example",
             "docs-dev-mon.corp.example", "docs-dev-portainer.corp.example"]
    label = collector.web_log_label(
        {"name": "default/ingress-nginx-controller-6c657c6487-5r2sn", "sites": hosts})
    assert label == "default/ingress-nginx-controller (chat-dev.corp.example, docs-dev.corp.example +2)"
    assert collector.web_label_key(label) == "default/ingress-nginx-controller"
    # старые записи (имя пода без доменов) сводятся в ту же строку
    assert collector.web_label_key("default/ingress-nginx-controller-6c657c6487-865hj") == \
        "default/ingress-nginx-controller"


async def test_error_lines_are_kept_and_downloadable(client, auth_headers):
    """Строки с 5xx (helper 0.19) видны в списке ошибок и отдаются целиком для .txt -
    чтобы посмотреть ошибку, не заходя на сервер."""
    import time

    r = await client.post("/api/servers", json={"name": "mob"}, headers=auth_headers)
    token, sid = r.json()["token"], r.json()["server"]["id"]
    line = ('203.0.113.54 - - [28/Sep/2026:16:37:21 +0300] "GET /route/approved?token=***&chat_id=1 '
            'HTTP/1.1" 500 63 "-" "python-httpx/0.28.1" "-"')
    for i in range(2):  # две минуты с ошибками
        block = {"ts": int(time.time()) - 60 + i, "rpm": 100, "e5": 3, "logs": [
            {"log": "/var/log/nginx/access.log", "rpm": 100, "e5": 3,
             "sites": ["form.shop.example"], "c5": {"500": 3},
             "l5": [line.replace("chat_id=1", f"chat_id={i}{j}") for j in range(3)]}]}
        report = {"hostname": "h", "os": "U", "agent_version": "2.10", "cpu_percent": 5,
                  "mem_used": 1, "mem_total": 2, "extras": {"web-rate": block}}
        r = await client.post("/api/agent/report", json=report,
                              headers={"Authorization": f"Bearer {token}"})
        assert r.status_code == 200
    rows = (await client.get(f"/api/servers/{sid}/web-errors?hours=1", headers=auth_headers)).json()
    assert rows[0]["lines_n"] == 6 and len(rows[0]["lines"]) == 5
    assert rows[0]["lines"][-1].endswith('"-"') and "token=***" in rows[0]["lines"][-1]
    r = await client.get(f"/api/servers/{sid}/web-errors/lines",
                         params={"key": rows[0]["key"], "hours": 1}, headers=auth_headers)
    assert r.status_code == 200 and len(r.json()) == 6
    assert "chat_id=00" in r.json()[0] and "chat_id=12" in r.json()[-1]  # старые сверху


def _du_report(clock: float, ts: float) -> dict:
    gb = 1024 ** 3
    return {"clock_unix": clock, "extras": {"disk-usage": {"v": 1, "ts": ts, "fs": [
        {"mount": "/", "size": 100 * gb, "used": 88 * gb, "avail": 12 * gb, "pct": 88,
         "top_state": "ok", "top_ts": ts, "inodes": 1000, "top": [
             {"path": "/var", "bytes": 60 * gb}, {"path": "/var/lib", "bytes": 58 * gb},
             {"path": "/var/lib/docker", "bytes": 50 * gb},
             {"path": "/home", "bytes": 20 * gb}, {"path": "/home/www", "bytes": 19 * gb},
             {"path": "/var/lib/mysql", "bytes": 7 * gb}]},
        {"mount": "/data", "size": 100 * gb, "used": 80 * gb, "avail": 20 * gb, "pct": 80,
         "top_state": "skipped", "top_ts": ts, "inodes": 9000000, "top": []}],
        "items": [
            {"id": "journal", "bytes": 4 * gb, "free": int(3.8 * gb), "mount": "/", "level": "safe"},
            {"id": "docker-build-cache", "bytes": 2 * gb, "free": 2 * gb, "mount": "/", "level": "safe"},
            {"id": "docker-images", "bytes": 9 * gb, "free": 9 * gb, "mount": "/", "level": "careful"},
            {"id": "journal", "bytes": 5 * gb, "free": 5 * gb, "mount": "/data", "level": "safe"}]}}}


def test_disk_cause_names_dirs_and_safe_space():
    """Дисковый алерт говорит, на что ушло место (без матрешки /var > /var/lib) и сколько
    освобождается без риска на самом заполненном разделе (осторожное не считаем)."""
    from app.collector import disk_cause, disk_top_dirs

    rep = _du_report(1_000_000, 1_000_000 - 600)
    assert disk_top_dirs(rep["extras"]["disk-usage"]["fs"][0]) == [
        ("/var/lib/docker", 50 * 1024 ** 3), ("/home/www", 19 * 1024 ** 3)]
    assert disk_cause(rep) == (" - больше всего места: /var/lib/docker 50.0 ГБ, /home/www 19.0 ГБ;"
                               " без риска освобождается ~5.8 ГБ")


def test_disk_cause_ignores_stale_or_missing_block():
    """Протухший блок (helper встал больше двух часов назад) и его отсутствие - алерт без хвоста."""
    from app.collector import disk_cause

    assert disk_cause(_du_report(1_000_000, 1_000_000 - 3 * 3600)) == ""
    assert disk_cause({"extras": {}}) == ""
    assert disk_cause({}) == ""


def test_disk_template_with_cause_and_legacy_default():
    """Новый дефолт диска подставляет {cause}; старый дефолт без него считается дефолтом,
    чтобы у сохранивших форму алертов текст обновился сам."""
    from app import settings_store

    assert settings_store.SERVER_ALERT_KINDS["disk"][1] == "диск {value}% ≥ {threshold}%{cause}"
    assert "диск {value}% ≥ {threshold}%" in settings_store.LEGACY_SERVER_DEFAULTS


async def test_disk_alert_says_where_the_space_went(tmp_path, monkeypatch):
    """Сквозной: дисковый алерт уходит с хвостом из разбора helper'а diskusage-setup."""
    from datetime import datetime, timezone

    from app import collector
    from app.config import Settings
    from app.db import Base, create_engine_and_factory
    from app.models import Server

    engine, factory = create_engine_and_factory(f"sqlite+aiosqlite:///{(tmp_path / 'du.db').as_posix()}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    now = datetime.now(timezone.utc)
    rep = _du_report(now.timestamp(), now.timestamp() - 300)
    rep.update({"uptime_seconds": 100, "disks": [{"mount": "/", "used": 88, "total": 100}]})
    async with factory() as s:
        s.add(Server(name="node", token_hash="x", enabled=True, backup_not_required=True,
                     last_seen=now, cpu_alert_percent=0, mem_alert_percent=0,
                     disk_warn_percent=85, disk_alert_percent=90, disk_crit_percent=95,
                     last_report=rep, alert_state={"disk_since": (now - timedelta(minutes=40)).isoformat()}))
        await s.commit()
    sent: list[str] = []

    async def fake_send(cfg, text, parse_mode=None):
        sent.append(text)
        return []

    monkeypatch.setattr("app.alerts.send_alert", fake_send)
    await collector.evaluate_servers(factory, Settings(alert_webhook="http://hook"), now)
    from app.alerts import full_text

    # в чате - сколько занято и главный каталог, разбор целиком - в полном тексте
    assert len(sent) == 1 and "заполнен на 88%" in sent[0]
    assert "Занимает: /var/lib/docker (50гб)" in sent[0] and "больше всего" not in sent[0]
    assert "больше всего места: /var/lib/docker 50.0 ГБ" in full_text(sent[0])
    assert "без риска освобождается ~5.8 ГБ" in full_text(sent[0])
    await engine.dispose()


async def test_busy_server_cpu_does_not_flap_around_the_threshold(tmp_path, monkeypatch):
    """Нода каждый день сидит на 80-100% CPU: переходила 90%, через 15 минут "снова в норме: 89%",
    через час опять алерт. Снимаем только ниже порога на 10 пунктов и спустя выдержку."""
    engine, factory = await _panel(tmp_path, "hyst.db")
    start = datetime.now(timezone.utc) - timedelta(hours=5)
    async with factory() as s:
        s.add(Server(name="busy", token_hash="x", enabled=True, backup_not_required=True,
                     last_seen=start, last_report={"cpu_percent": 95}, cpu_alert_percent=90,
                     mem_alert_percent=0, disk_alert_percent=0, alert_sustain_seconds=900))
        await s.commit()
    sent: list[str] = []

    async def fake_send(cfg, text, parse_mode=None):
        sent.append(text)
        return []

    monkeypatch.setattr("app.alerts.send_alert", fake_send)
    settings = Settings(alert_webhook="http://hook")

    async def tick(minutes: int, cpu: float) -> None:
        now = start + timedelta(minutes=minutes)
        async with factory() as s:
            srv = await s.scalar(select(Server))
            srv.last_seen, srv.last_report = now, {"cpu_percent": cpu}
            await s.commit()
        await collector.evaluate_servers(factory, settings, now)

    for m in range(0, 17, 2):
        await tick(m, 95)
    assert len(sent) == 1 and "CPU загружен на 95%" in sent[0]
    for m in range(18, 80, 2):              # 83-89%: ниже порога, но выше линии снятия
        await tick(m, 89 if m % 4 else 83)
    await tick(80, 97)                      # снова выше порога - тот же алерт, не новый
    for m in range(82, 92, 2):              # ниже линии снятия, но меньше выдержки
        await tick(m, 70)
    await tick(92, 85)                      # вернулось в полосу - отсчет снятия заново
    assert len(sent) == 1
    for m in range(94, 112, 2):
        await tick(m, 70)
    assert len(sent) == 2 and sent[1].startswith("✅") and "CPU снова в норме, 70%" in sent[1]
    await engine.dispose()
