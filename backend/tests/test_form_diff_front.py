"""Окна правки не возвращают старые значения. Окно настроек, сервера, монитора, локации, доступа
держит форму, снятую при открытии, и раньше отправляло ее целиком: пороги, группа, расписание и
глобальная пауза алертов, которые за это время поменял другой человек, откатывались молча. Уходит
только измененное, списки сливаются.

Логика - frontend/tests/formDiff.check.ts (rolldown из node_modules фронта), разводка по окнам -
чтение исходников."""

import json
import re
import shutil
import subprocess

import pytest

from tests.test_ui_forms_front import CLI, FRONT, SRC, components, src


@pytest.fixture(scope="module")
def result(tmp_path_factory):
    node = shutil.which("node")
    if not node or not CLI.exists():
        pytest.skip("нет node или node_modules фронта (npm ci в frontend)")
    out = tmp_path_factory.mktemp("form-diff") / "check.mjs"
    subprocess.run([node, str(CLI), "tests/formDiff.check.ts", "--format", "esm", "--platform", "node",
                    "--banner", "globalThis.localStorage={getItem(){return null},setItem(){},removeItem(){}};",
                    "-o", str(out)], cwd=FRONT, check=True, capture_output=True)
    run = subprocess.run([node, str(out)], cwd=FRONT, check=True, capture_output=True, text=True, encoding="utf-8")
    return json.loads(run.stdout)


def test_server_form_sends_only_what_changed(result):
    assert result["server"] == {
        "none": {}, "one": {"temp_alert_c": 70}, "sameText": {},
        "empty": [{"key": "cpu_alert_percent", "area": "load"}, {"key": "web_5xx_alert_percent", "area": "web"}],
        "filled": []}


def test_alerts_form_does_not_drop_chats_added_elsewhere(result):
    """Чаты групп и эскалация - словари: окно шлет и то, что видело при открытии, слияние - в settings_store"""
    a = result["alerts"]
    assert a["none"] == {} and a["other"] == {"tz": "Asia/Almaty"}
    assert a["routes"] == ["routes", "routes_was"] and a["was"] is True
    assert a["shown"] == ["-1", "-2", "-3"]
    assert (a["late"], a["lateBase"]) == (2, ["-1", "-2"])
    assert (a["gone"], a["notGone"]) == (["-1"], 0)
    assert a["stays"] == [True, True, False]


def test_removed_chat_gets_no_test_message(result):
    """И без правок в форме: проверка сначала смотрит на записанное сейчас"""
    assert result["chats"] == {"sent": ["-2"], "stays": [False, True]}
    text = src("AlertsModal.tsx")
    assert "checkChat(chat, dirtyF ? persist : reread, testAlertRoute)" in text and text.count("testAlertRoute") == 2


def test_queue_threshold_is_put_over_the_stored_ones(result):
    """Порог одной очереди писался словарем из последнего опроса и стирал порог, заданный в другой вкладке"""
    assert result["queues"] == {"Redis//mail": 7, "Redis//orders": 5, "Redis//push": 0}


def test_cleared_number_is_not_silently_kept():
    """Стертый порог не уходил, а окно закрывалось как после записи: прежнее значение оставалось молча"""
    edit = components("ServerEdit.tsx")["ServerEditModal"]
    assert "className={Number.isFinite(v) ? undefined : 'field-bad'}" in edit and "info={info}" in edit
    assert "|| empty.length > 0}" in edit and "t('Введите число: {sec}'" in edit


def test_monitor_form_sends_changes_with_linked_fields(result):
    m = result["monitor"]
    assert m["none"] == {} and m["one"] == {"degraded_ms": 900}
    # адрес - вместе с типом, портом и DNS: чужой тип со своим адресом дал бы другой монитор
    assert set(m["target"]) == {"type", "target", "port", "dns_type", "dns_server"}
    assert m["local"] == {"probe_local": True, "check_locations": False, "location_ids": None}
    assert m["auth"] == {"auth_method": "none", "auth_user": "ops", "auth_pass": ""}
    assert m["mutes"] == {"alert_mutes": ["ssl", "domain"]}


def test_lists_keep_what_others_added(result):
    assert result["lists"] == {
        "add": ["a", "b", "c"], "del": ["c"], "goneThere": ["b"], "both": ["a", "x"], "untouched": ["a", "c"]}


def test_typed_during_save_stays(result):
    assert result["rebase"] == {"chat": "-2", "flood": 20}


def test_field_follows_live_value_until_touched(result):
    live = result["live"]
    assert live == {"follow": "05:45", "mine": ["04:00", "05:45"], "saved": False, "old": "04:00",
                    "reported": "04:00", "typedOn": "04:30"}


def test_second_save_before_new_report_keeps_the_first(result):
    """После записи отчет ноды и список еще старые. Сравнение с ними принимало свою же правку за чужую:
    вторая запись путей бэкапа уходила без первой, а снятое исключение возвращалось"""
    b = result["backup"]
    assert b["add"] == [["/etc", "/srv/data"], ["/etc", "/srv/data", "/opt/app"]]
    assert b["del"] == [["/b", "/c"], ["/c"]]
    assert b["clean"] is False and b["order"] is False
    assert b["between"] == ["/etc", "/srv/data", "/opt/app", "/late"]
    assert b["foreign"] == [False, "/alien"] and b["merged"] == ["/etc", "/mine", "/alien"]
    assert result["services"] == {
        "add": [["Spooler", "W32Time"], ["Spooler", "W32Time", "Dnscache"]],
        "del": [["W32Time"], ["W32Time", "Dnscache"]]}
    # чужая правка списка служб не пересоздает карточку: отмеченное здесь терялось
    assert "<WindowsServicesCard key={s.id} " in src("ServersPage.tsx")
    assert result["resaved"] == {"first": [], "second": ["ssl"]}


def test_same_value_set_by_someone_else_is_not_an_old_report(result):
    """Добавил, убрал, а потом то же самое добавил другой: по значению это выглядело своим старым отчетом,
    панель чужое не показывала и затирала следующей записью"""
    o = result["order"]
    # пока отчет может быть старым, свое убранное не возвращается; отчет точно новее - верим ему
    assert o["early"] == o["hold"] == ["/a", "/c"]
    assert o["known"] == [["/a", "/secret", "/c"], "/a\n/secret"]
    assert o["silent"] == "/a"
    # строка БД (сервер, монитор, службы): верим запросу, начатому после записи
    assert result["db"] == ["A", "B"] and result["marks"] == [True, None, True, None]
    api = src("api.ts")
    assert api.index("const req = nextReq()") < api.index("res = await fetch(path, { ...options, headers })")
    assert "return markRead((currentLang() === 'en' ? trBody(body) : body) as T, req)" in api
    written = components("BackupsPage.tsx")["useBackupWritten"]
    assert "const report = { req: readReq(s), rep: Date.parse(s.last_seen ?? '') || 0 }" in written
    assert "normHM(b?.schedule || ''), report," in written and "}, report, PATHS," in written


def test_nested_rows_are_not_old_forever(result):
    """Мониторы приходят внутри {checks: [...]}, а метку получал только сам ответ: после записи открытая
    карточка не видела чужих правок, и смена пароля возвращала прежний логин"""
    assert result["ov"] == {"mutes": ["domain"], "now": [300, "new"], "user": "new", "blind": ["b", "c"]}


def test_written_paths_survive_leaving_the_section(result):
    """Записал путь, ушел в другой раздел или закрыл окно, до отчета ноды вернулся и добавил еще: список
    снова брался из старого отчета, и первый путь пропадал"""
    k = result["kept"]
    assert k["next"] == ["/etc", "/1", "/2"] and k["inTime"] == "/etc\n/1"
    # другой сервер, отчет уже новый, нода молчит дольше суток, другая учетка - памяти нет
    assert [k[x] for x in ("other", "trusted", "silent", "stranger", "again")] == [None] * 5
    assert k["held"] == "/etc\n/1"
    # отчет, которому еще не верим, своего не убирает, а новее записи - берется как есть
    assert k["pending"] == "/z\n/else" and k["closed"] == ["/z\n/else", "/else"]
    parts = components("BackupsPage.tsx")
    both = parts["useBackupWritten"]
    assert "`${s.id}:schedule`" in both and "`${s.id}:paths`" in both
    manage, setup = parts["ManageSection"], parts["BackupSetupModal"]
    assert "useBackupWritten(s)" in manage and "signal.addEventListener('abort', leave)" in manage
    # "Переустановить бэкап" пишет пути и время целиком: начинает с записанного и само его запоминает
    assert "useBackupWritten(s)" in setup and "what.now[what.now.mode]" in setup and "sched.now" in setup
    assert "x.step === 'provision-client' && x.ok" in setup and "sched.saved(schedule)" in setup
    assert "if (!alive.current && getToken() !== token) return" in setup


def test_refused_write_keeps_the_previous_one(result):
    """Вторую запись нода отклонила, когда из раздела уже ушли: вместе с ней забывалась и первая, удачная,
    и следующая запись убирала ее путь из бэкапа"""
    k = result["kept"]
    assert k["undone"] == ["/etc\n/1\n/bad", "/etc\n/1", "/etc\n/1\n/bad", "/etc\n/1"]
    assert k["above"] == "/etc\n/1\n/s\n/2"
    # отказаны две и три записи подряд: убранный первой /srv возвращается, а не пропадает из бэкапа
    r = k["refused"]
    assert r["ab"] == ["/etc /b", "/etc /srv", None] and r["ba"] == ["/etc", "/etc /srv", None]
    assert r["middle"] == ["/etc", "/etc"]
    assert r["three"] == ["/etc /b /c", "/etc", "/etc"] and r["threeAll"][-2:] == ["/etc /srv", None]
    assert r["kept"] == ["/etc /b /c"] * 2 and r["first"] == ["/etc /b", "/etc", "/etc"]
    save = components("BackupsPage.tsx")["ManageSection"]
    assert "w.mark?.undo()" in save and "toastError(text)" in save


def test_no_answer_from_the_panel_is_not_a_refusal(result):
    """Запрос оборвался, а панель его приняла: окно говорило "не записаны" и не давало сохранить прежний
    список, хотя на ноде уже был новый"""
    assert result["silentErr"] == [True] * 4 + [False] * 5
    # неизвестно, пока отчет точно не новее записи; следующая запись это перекрывает, ее отказ - возвращает
    assert result["kept"]["lost"] == {
        "lostAt": [True, False, True], "early": [True, "/etc"], "sure": [False, "/etc\n/srv"]}
    q = result["backup"]["lost"]
    assert "Добавятся" not in q and "/own\n\n/proc, /sys" in q and q.endswith("/var/log")
    save = components("BackupsPage.tsx")["ManageSection"]
    assert "pathsQuestion(what.out, what.now, t, what.lost)" in save and "w.mark?.lost()" in save
    assert "disabled={busy != null || (!dirty && !lost)}" in save


def test_commands_go_to_one_node_in_turn(result):
    """Первый запрос задержался, второй его обогнал: нода получала пути в обратном порядке"""
    assert result["turns"] == {"tab": [0, 1, 0], "out": ["a", "b", "! c", "d", "x"], "one": "a a. b b. c c. d d.", "other": True}
    page = src("BackupsPage.tsx")
    assert "return inTurn(serverId, () => {" in page and "(w.cmd ??= sendCommand(s.id, w.body))" in page
    assert "const c = await sendCommand(serverId, body)" in page
    # вкладку закрывают, пока команда не ушла: спрашиваем и в очереди, и пока пути ждут расписание
    save = components("BackupsPage.tsx")["ManageSection"]
    assert "const free = holdTab()" in save and "if (writes.every((x) => x.cmd)) free()" in save


def test_report_between_two_writes_keeps_the_second(result):
    """Отчет снят между двумя своими записями и несет чужую правку: вторая запись пропадала из поля и из
    следующей записи"""
    o = result["order"]
    assert o["mixed"] == [["/etc", "/a", "/b", "/their"], ["/etc", "/a", "/b", "/their", "/c"]]
    assert o["cut"] == ["/a", "/b"] and o["settled"] == ["/etc", "/a", "/b"]


def test_mutes_are_merged_with_what_is_stored_right_now(result):
    """Заглушенное другим сразу после моей записи терялось, если сохранить заглушки до опроса списка"""
    assert result["over"] == ["Spooler", "W32Time", "Dnscache", "Alien"]
    server, check = src("ServersPage.tsx"), src("CheckDetail.tsx")
    assert "stored.now.alert_mutes : (await getServer(s.id)).alert_mutes ?? []" in server
    assert "serverEditSend(form, editBase.current, mutes, windows)" in server
    assert "same(body.alert_mutes, was.alert_mutes) ? stored.now : checkToForm(await getCheck(check.id))" in check
    assert "names.over((await getServer(server.id)).windows_service_names ?? [])" in src("WindowsServicesCard.tsx")


def test_backup_question_names_the_paths(result):
    q = result["backup"]["question"]
    assert q.endswith("Добавятся:\n/opt/app\n\nУйдут:\n/srv/data\n\nВ списке:\n/etc\n/opt/app") and "(include, 2 шт.)" in q
    assert "Режим меняется: include -> exclude." in result["backup"]["mode"]
    assert result["backup"]["mode"].endswith("В списке:\n/tmp")
    # своих путей названо столько, сколько есть, стандартные исключения - числом
    assert ", ".join(f"/p{n}" for n in range(15)) in result["backup"]["long"]
    assert result["backup"]["std"].endswith(
        "Добавятся:\n/new\n\nВ списке:\n/own\n/new\nстандартные исключения: 26")
    assert "window.confirm(pathsQuestion(what.out, what.now, t, what.lost))" in components("BackupsPage.tsx")["ManageSection"]


def test_unban_in_the_middle_keeps_foreign_address(result):
    assert result["guard"] == {"max_failures": 8, "ban_minutes": 60, "allow": [
        {"net": x, "note": ""} for x in ("192.0.2.1", "203.0.113.9", "198.51.100.7")]}
    assert result["maint"] == {"title": "db move", "server_ids": [1, 3, 4]}
    # база - на первой правке, ответ "Разблокировать" ее не двигает
    users = components("UsersModal.tsx")["UsersModal"]
    assert "setGDraft((g) => edit(g, x, guardDraftOf(guard)))" in users
    assert "mergeForm(gDraft.v, gDraft.was, now," in users


def test_role_goes_only_when_role_changed(result):
    assert result["access"] == {
        "logs": {"can_read_logs": True}, "groups": {"server_groups": ["Lab", "Dev"]},
        "role": {"role": "editor"}, "editorLogs": {"role": "editor"}}
    assert "accessPatch(uDraft.v, uDraft.was)" in src("UsersModal.tsx")


def test_group_list_failure_is_seen_in_the_card():
    """Ошибку групп стирал переход в карточку: там стояло "Групп пока нет", а ограничения учетки не было видно"""
    parts = components("UsersModal.tsx")
    users = parts["UsersModal"]
    go = users[users.index("const go = (id: string)"):users.index("const newDirty")]
    assert "setErr(null)" in go and "setGroupsErr" not in go and users.count("empty={groupsNote}") == 2
    assert "for (const k of [...own, ...value]) if (!rows.some((x) => x.key === k)) rows.push(" in parts["PickList"]


def test_windows_apply_the_answer_of_their_own_write():
    """Не перечиталось после записи - окно сравнивает следующую правку с записанным, а не со старым"""
    for name, part in (
        ("WindowsServicesCard.tsx", "names.saved(selected, fresh.windows_service_names ?? next)"),
        ("CheckDetail.tsx", "stored.saved(checkToForm(fresh))"), ("CheckDetail.tsx", "setForm(stored.now)"),
        ("ServersPage.tsx", "stored.saved(serverForm(fresh))"), ("ServersPage.tsx", "const opened = stored.now"),
        ("UsersModal.tsx", "x.id === saved.id ? { ...x, ...saved } : x"), ("MaintModal.tsx", "put(await updateMaint("),
        ("BackupModal.tsx", "setOv((o) => o && { ...o, ...wrote })"), ("RetentionModal.tsx", "days: next[g.id as Gid]"),
        ("LocationsModal.tsx", "x.id === saved.id ? saved : x"), ("NetLinks.tsx", "limit_gb: gb, count, cycle_day: cd"),
    ):
        assert part in src(name), (name, part)


def test_bulk_asks_about_edits_after_apply():
    bulk = components("BulkModal.tsx")["BulkModal"]
    assert "const pending = FIELDS.some((f) => on[f.key] && applied[f.key] !== val[f.key])" in bulk
    assert "if (pending && !window.confirm(" in bulk and "msg === null" not in bulk


def test_monitor_kind_switch_and_back_keeps_the_form():
    """Новый монитор: заглянули в DNS и вернулись к сайту - адрес терял схему и путь, а интервал становился 60"""
    mon = components("AddMonitor.tsx")["AddMonitor"]
    switch = mon[mon.index("const switchKind"):mon.index("const kindLabel")]
    assert "if (k === kind) return" in switch and "set({ interval_seconds: was.every })" in switch
    assert "if (was && addr === dnsName(was.addr)) setAddr(was.addr)" in switch


def test_network_section_shows_load_failure():
    """500 на графиках и карточках сети: вместо ошибки стояло вечное "загрузка…", а карточки пропадали"""
    page = components("ServersPage.tsx")
    for name in ("ServerDetail", "ServerChartModal"):
        assert "setMetErr(e instanceof Error" in page[name], name
        assert "metErr ? t('Не удалось загрузить: {e}', { e: metErr }) : t('загрузка…')" in page[name], name
    net = components("NetLinks.tsx")
    for name in ("LinksCard", "TrafficCard"):
        assert "if (!data && loadErr) return <LoadFailed" in net[name], name


def test_silent_nodes_are_not_reported_fine():
    body = src("ServicesPage.tsx")
    for off in ("dbOff", "webOff"):
        assert f"ok={{{off} ? t('свежих данных нет')" in body and f"okTone={{{off} ? 'muted'" in body


def test_running_counts_skip_silent_nodes(result):
    # две ноды, одна молчит: ее 5 контейнеров и 4 пода сейчас никто не видел
    assert result["counts"] == {"docker": [2, 1, 3], "kube": [2, 1, 2, 3]}
    # главная и списки считают одним и тем же
    for name, fn in (("HomePage.tsx", "dockerCount("), ("HomePage.tsx", "kubeCount("),
                     ("DockerPage.tsx", "dockerCount("), ("KuberPage.tsx", "kubeCount(")):
        assert fn in src(name), (name, fn)


def test_silence_is_a_span_without_ago(result):
    assert result["span"] == ["меньше минуты", "5 мин", "3 ч"]


def test_copy_does_not_claim_success(result):
    assert result["clipboard"] == {"none": False, "denied": False, "ok": True, "got": "cmd"}
    direct = [p.name for p in SRC.glob("*.ts*") if "clipboard.writeText" in p.read_text(encoding="utf-8")]
    # у токена и команды helper'ов отказ показывает само окно
    assert sorted(direct) == ["FleetUpdate.tsx", "UsersModal.tsx", "clipboard.ts"]


def test_windows_send_the_difference():
    for name, part in (
        ("AlertsModal.tsx", "changedFields("), ("LocationsModal.tsx", "changedFields("),
        ("UsersModal.tsx", "accessPatch("), ("ServersPage.tsx", "changedFields(serverPatch(form), serverPatch(was))"),
        ("CheckDetail.tsx", "checkPatch(body, was, now)"), ("RetentionModal.tsx", "rebase("),
        ("BackupModal.tsx", "rebase("), ("AutobanSection.tsx", "mergeList("), ("MaintModal.tsx", "mergeForm("),
    ):
        assert part in src(name), (name, part)


def test_dates_follow_panel_language():
    """toLocaleString([]) и без аргумента берут язык браузера: в английской панели стояло 23.12.2026"""
    bad = re.compile(r"\.toLocale(?:Date|Time)?String\((?:\[\]|undefined|\))")
    assert not [p.name for p in SRC.rglob("*.ts*") if bad.search(p.read_text(encoding="utf-8"))]


def test_failed_load_is_not_an_empty_answer():
    assert "setRows([])" not in components("ServersPage.tsx")["WebErrorList"]
    assert ".catch(() => setOpts([]))" not in src("ParentBar.tsx")
    assert "setGroups({ servers: [], sites: [] })" not in src("UsersModal.tsx")
    assert ".catch(() => setMutes([]))" not in src("HomePage.tsx")


def test_silent_node_stays_in_services():
    body = src("ServicesPage.tsx")
    assert "if (!s.online) continue\n    const items" not in body
    assert "const hot = s.online ? hotQueues(srv.items) : 0" in body
    assert "<OfflineNote lastSeen={s.last_seen} />" in body


def test_form_row_wraps_on_a_phone():
    """375 px, "Массово": поле "Группа" стояло за краем окна, половины его не было видно"""
    css = src("App.css")
    rule = css[css.index(".form-row .field {\n  flex: 1;"):]
    assert ".form-row { flex-wrap: wrap;" in rule[:500] and "@media (max-width: 600px)" in rule[:500]
    # "Применить ко всем": названия полей лежали под самими полями
    assert ".bulk-modal .bulk-check { flex: 1 1 100%; }" in css
