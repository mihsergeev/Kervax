"""Аудит интерфейса: окна и опрос.

- Esc закрывает только верхнее окно: вложенный диалог не отдает клавишу карточке под ним, у каждого
  окна с подложкой свой Esc (useEscape), окна с вводом спрашивают про несохраненное;
- Ctrl+K не подменяет открытое окно, окна и вся страница - внутри границы ошибок;
- опрос /api/servers и графика метрик не накладывается, спит в фоне, старый ответ не ложится поверх
  нового; окна от недели - раз в минуту;
- ожидание логов Docker и Kubernetes прекращается с закрытием окна;
- время паузы копий алертов - в поясе панели и на языке интерфейса.

Логику проверяет frontend/tests/uiAudit.check.ts (rolldown из node_modules фронта, node в UTC),
разводку по окнам и страницам - чтение исходников."""

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

FRONT = Path(__file__).resolve().parents[2] / "frontend"
SRC = FRONT / "src"
CLI = FRONT / "node_modules" / "rolldown" / "bin" / "cli.mjs"


@pytest.fixture(scope="module")
def result(tmp_path_factory):
    node = shutil.which("node")
    if not node or not CLI.exists():
        pytest.skip("нет node или node_modules фронта (npm ci в frontend)")
    out = tmp_path_factory.mktemp("ui-audit") / "check.mjs"
    subprocess.run(
        [node, str(CLI), "tests/uiAudit.check.ts", "--format", "esm", "--platform", "node", "-o", str(out)],
        cwd=FRONT, check=True, capture_output=True,
    )
    env = {**os.environ, "TZ": "UTC"}
    run = subprocess.run([node, str(out)], cwd=FRONT, check=True, capture_output=True, text=True, env=env)
    return json.loads(run.stdout)


def src(name: str) -> str:
    return (SRC / name).read_text(encoding="utf-8")


def components(name: str) -> dict[str, str]:
    """Тела функций и классов верхнего уровня файла по именам."""
    text = src(name)
    heads = list(re.finditer(r"^(?:export )?(?:async )?(?:function|class) (\w+)", text, re.M))
    return {m.group(1): text[m.start(): heads[i + 1].start() if i + 1 < len(heads) else len(text)] for i, m in enumerate(heads)}


# --- Esc


def test_escape_closes_only_top_window(result):
    e = result["escape"]
    assert e["nested"] == ["dialog"]
    # карточка снова слушает Esc, а окно поверх нее все еще открыто
    assert e["reenabled"] == ["dialog"]
    assert e["afterClose"] == ["card"]
    assert e["inactive"] == ["card"]
    assert e["taken"] == [] and e["other"] == []
    # одна отрисовка: эффект вложенного окна раньше родительского, а верхнее - все равно оно
    assert e["sameRender"] == ["kid"]
    assert e["empty"] == []
    # часть карточки держит Esc (выбор заглушки, недописанный порог, действие в пути)
    assert e["held"] == ["part"] and e["released"] == ["host"]
    assert e["overHold"] == ["logs"]


NESTED = [
    ("UnitJournal.tsx", "JournalModal"),
    ("FixedDialog.tsx", "FixedDialog"),
    ("KnownDialog.tsx", "KnownDialog"),
    ("ServerDeleteDialog.tsx", "ServerDeleteDialog"),
    ("CheckDetail.tsx", "RetireApplicationDialog"),
    ("CheckDetail.tsx", "CheckChartModal"),
    ("DockerPage.tsx", "LogsModal"),
    ("DockerPage.tsx", "DockerHostModal"),
    ("KuberPage.tsx", "CronRunModal"),
    ("KuberPage.tsx", "PodLogsModal"),
    ("KuberPage.tsx", "KubeHostModal"),
    ("ServicesPage.tsx", "ServerServicesModal"),
    ("BulkModal.tsx", "BulkModal"),
    ("ImportModal.tsx", "ImportModal"),
    ("AdoptSitesModal.tsx", "AdoptSitesModal"),
    ("BsrvMirror.tsx", "MirrorModal"),
    ("AutobanSection.tsx", "AutobanSettingsModal"),
]


@pytest.mark.parametrize(("name", "comp"), NESTED)
def test_window_listens_escape(name, comp):
    assert "useEscape(" in components(name)[comp], f"{name}: {comp} без useEscape - Esc закроет окно под ним"


# Окна с подложкой без Esc. Только страничные окна "Бэкапов": под ними нет карточки со своим Esc.
# Новое окно в списке - повод добавить ему useEscape, а не расширять список
NO_ESCAPE = {
    ("BackupsPage.tsx", "BackupModal"),
    ("BackupsPage.tsx", "BackupServerModal"),
    ("BackupsPage.tsx", "NodeCoverageModal"),
    ("BackupsPage.tsx", "BackupSetupModal"),
    ("ErrorBoundary.tsx", "ErrorBoundary"),  # подложку рисует класс, Esc слушает Crashed внутри
}


def test_every_backdrop_window_listens_escape():
    missing = []
    for path in sorted(SRC.glob("*.tsx")):
        for comp, body in components(path.name).items():
            if ('className="modal-backdrop' in body or "<dialog" in body) and "useEscape(" not in body:
                missing.append((path.name, comp))
    assert set(missing) == NO_ESCAPE


@pytest.mark.parametrize(("name", "comp"), [
    ("FixedDialog.tsx", "FixedDialog"),
    ("KnownDialog.tsx", "KnownDialog"),
    ("BulkModal.tsx", "BulkModal"),
    ("ImportModal.tsx", "ImportModal"),
    ("AutobanSection.tsx", "AutobanSettingsModal"),
    ("AdoptSitesModal.tsx", "AdoptSitesModal"),
])
def test_dialog_with_input_asks_before_close(name, comp):
    body = components(name)[comp]
    assert "useEscape(close)" in body
    assert "window.confirm(t('Закрыть без сохранения? Изменения пропадут.'))" in body
    assert "onClick={onClose}" not in body


# Карточки не теряют ввод и итог действия: пока открыт выбор заглушки, недописан порог или идет
# действие, Esc достается этой части карточки, а не самой карточке
HOLDS = [
    ("ServicesPage.tsx", "QueueList", "useEscapeHold(picking !== null || mBusy"),
    ("ServicesPage.tsx", "QueueList", "useEscapeHold(Object.keys(drafts).length > 0, blurField)"),
    ("ServicesPage.tsx", "WorkerList", "useEscapeHold(picking !== null || mBusy"),
    ("ServicesPage.tsx", "CronList", "useEscapeHold(picking !== null || mBusy"),
    ("ServicesPage.tsx", "LogErrList", "useEscapeHold(picking !== null || mBusy"),
    ("ServicesPage.tsx", "FpmList", "useEscapeHold(picking !== null || mBusy"),
    ("ServicesPage.tsx", "ServerServicesModal", "return blurField()"),
    ("DockerPage.tsx", "ContainerRow", "useEscapeHold(!!busy)"),
    ("DockerPage.tsx", "ProxyOldWarning", "useEscapeHold(!!busy)"),
    ("DockerPage.tsx", "DindNote", "useEscapeHold(!!busy)"),
    ("DockerPage.tsx", "RiskWarning", "useEscapeHold(!!busy)"),
    ("DockerPage.tsx", "NoBootWarning", "useEscapeHold(!!busy)"),
    ("KuberPage.tsx", "KubeMuteBar", "useEscapeHold(busy)"),
    ("KuberPage.tsx", "WorkloadRow", "useEscapeHold(busy)"),
    ("KuberPage.tsx", "PodRow", "useEscapeHold(busy)"),
    ("KuberPage.tsx", "KubeHostModal", "if (muteOpen) return setMuteOpen(false)"),
    ("KuberPage.tsx", "KubeHostModal", "if (jobBusy || nodeBusy || expBusy) return"),
]


@pytest.mark.parametrize(("name", "comp", "code"), HOLDS)
def test_card_part_holds_escape(name, comp, code):
    assert code in components(name)[comp]


def test_adopt_sites_waits_for_result():
    body = components("AdoptSitesModal.tsx")["AdoptSitesModal"]
    assert "if (busy) return" in body


# --- App: Ctrl+K и границы ошибок


def test_hotkey_does_not_replace_open_window():
    app = src("App.tsx")
    start = app.index("const onKey = (e: KeyboardEvent) =>")
    handler = app[start: app.index("window.addEventListener('keydown', onKey)", start)]
    # и Ctrl+K, и "/" открывают поиск, только если другого окна нет
    assert "setModal('search')" not in handler
    assert handler.count("setModal((m) => m ?? 'search')") == 2


def test_windows_and_page_are_inside_error_boundaries():
    app = src("App.tsx")
    start = app.index("<ErrorBoundary resetKey={modal ?? ''}")
    end = app.index("</ErrorBoundary>", start)
    windows = re.findall(r"\{modal === '(\w+)' &&", app)
    inside = re.findall(r"\{modal === '(\w+)' &&", app[start:end])
    assert windows and inside == windows
    main = src("main.tsx")
    assert re.search(r'<ErrorBoundary resetKey="" root>\s*<App />\s*</ErrorBoundary>', main)
    # упало само окно "Сообщить о проблеме": кнопки, ведущей в него же, нет
    assert "onReport={modal === 'problem' ? undefined : () => setModal('problem')}" in app
    # у корневой границы свой текст: другого раздела, куда перейти, нет
    boundary = src("ErrorBoundary.tsx")
    assert "root ? t('Панель не смогла отрисоваться')" in boundary


# --- опрос


def test_poll_does_not_overlap_and_sleeps_in_background(result):
    p = result["poll"]
    assert p["initial"] == 1
    assert p["whileInFlight"] == 1  # медленный ответ: тики пропущены
    assert p["afterReply"] == 2
    assert p["hidden"] == 2  # вкладка в фоне
    assert p["shown"] == 3  # вернулась - сразу обновилась
    assert p["armedShown"] == 2  # и интервал отсчитывается от этого запроса
    assert p["armedBusy"] == 2 and p["readsBusy"] == 3  # запрос в пути: ни нового, ни перезапуска
    assert p["parallel"] == 4  # ручное обновление не ждет таймер
    assert p["order"] == ["a", "b", "new"]  # старый ответ таймера после ручного отброшен
    assert p["applied"] == ["a", "b", "new", "newer"]
    assert p["failed"] == []  # старая ошибка после свежего ответа не показывается
    assert p["skipped"] == 6  # внешняя пауза (тащат строку)
    assert p["beforeStop"] == 7 and p["afterStop"] == 7
    assert p["subs"] == [0, 0]
    assert p["once"] == 1 and p["onceSubs"] == [0, 0]


def test_hung_request_does_not_stop_polling(result):
    h = result["hang"]
    assert h["stuck"] == 1  # пока срок не вышел, тики и возврат во вкладку ждут
    assert h["resumed"] == 2 and h["resumedVisible"] == 3
    assert h["page"] == ["TimeoutError", "TimeoutError", "live"]
    assert h["pageStopped"] == ["TimeoutError", "TimeoutError", "AbortError"]
    assert h["failed"] == []
    assert h["gStuck"] == 1 and h["gResumed"] == 2
    assert h["home"] == ["TimeoutError", "AbortError"]


def test_polled_requests_get_the_signal():
    api = src("api.ts")
    for call in ("'/api/servers', { signal }", "'/api/checks/overview', { signal }", "'/api/alerts/coverage', { signal }",
                 "'/api/checks/local-probe-suggestions', { signal }", "metrics?${q}`, { signal }"):
        assert call in api, call
    home = src("HomePage.tsx")
    assert "startTicker(fetchAll, 15000, browserEnv())" in home
    assert "pollSites(signal)" in home and "pollServers(signal)" in home
    assert src("ServersPage.tsx").count("signal)\n        .then((v) => { if (alive) { setMetrics(v); setMetErr(null) } })") == 2


def test_metrics_week_windows_refresh_once_a_minute(result):
    assert result["poll"]["metrics"] == [12000, 12000, 12000, 12000, 60000, 60000, 60000]


SERVER_PAGES = ["ServersPage.tsx", "BackupsPage.tsx", "DockerPage.tsx", "KuberPage.tsx", "ServicesPage.tsx"]


@pytest.mark.parametrize("name", SERVER_PAGES)
def test_server_list_polls_through_shared_hook(name):
    text = src(name)
    assert re.search(r"usePoll\(\s*listServers,", text), name
    assert not re.search(r"listServers\(\)\s*\.then", text), name


def test_home_and_metrics_poll_through_ticker():
    home = src("HomePage.tsx")
    assert "setInterval(load" not in home
    servers = src("ServersPage.tsx")
    assert servers.count("startTicker(run,") == 2
    assert "metricsEvery(hours, 15000)" in servers and "metricsEvery(hours, 12000)" in servers


# --- логи Docker и Kubernetes


def test_command_wait_stops_when_window_closes(result):
    w = result["wait"]
    assert w["normal"] == {"status": "done", "calls": 3}
    assert w["tired"] == {"status": "pending", "calls": 3}
    assert w["abortPause"] == {"r": "AbortError", "calls": 0, "fast": True}
    assert w["abortRequest"] == {"r": "AbortError", "calls": 1}
    assert w["aborted"] == {"r": "AbortError", "calls": 0}


@pytest.mark.parametrize(("name", "comp"), [("DockerPage.tsx", "LogsModal"), ("KuberPage.tsx", "PodLogsModal")])
def test_logs_window_aborts_wait_on_close(name, comp):
    body = components(name)[comp]
    assert "ac.signal)" in body
    assert "return () => wait.current?.abort()" in body


# --- пауза копий


def test_dup_pause_today_in_panel_zone_and_ui_language(result):
    p = result["pause"]
    # в Токио уже 11.03, в поясе браузера (UTC) еще 10.03: конец паузы - сегодня
    assert p["same"] == "до 01:30"
    assert p["before"] == "до 01:30 11.03"
    assert p["en"] == "до 01:30 11/03"
    assert p["enSame"] == "до 01:30"
    assert p["forever"] == "пока не включите"
    assert p["badTz"] == "до 16:30" and p["noTz"] == "до 16:30"
    assert "'ru-RU'" not in src("AlertsModal.tsx")
