"""Аудит интерфейса: формы, опрос и доступность.

- массовая правка мониторов не шлет нечисловое значение (NaN уходил в JSON как null, и панель
  пыталась записать пустое значение во все мониторы), лимит трафика не снимается мусором в поле;
- поля и окна не теряют ввод молча: описание проблемы, недописанная заметка (и Esc, и кнопка
  "Закрыть" или "Отмена" окна правки), свои пути бэкапа, уменьшение срока хранения спрашивают;
- английская панель переводит отказ своей проверки поля (422 value_error), а не показывает его
  по-русски;
- не админ не получает 403 за свой каталог дампов после нажатия, "проверять изнутри" не молчит,
  когда панель пропустила мониторы;
- опрос списка мониторов, карточки монитора, окна установки агента, проб доменов и окон
  обслуживания идет через poll.ts: без наложения, со сроком, старый ответ не ложится поверх нового;
- кнопки-символы подписаны для скринридера, окна размечены как диалоги и названы своим
  заголовком, раскрывашки и чипы доступны с клавиатуры.

Логику полей проверяет frontend/tests/formGuards.check.ts (rolldown из node_modules фронта),
разводку по окнам - чтение исходников."""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from app import collector

FRONT = Path(__file__).resolve().parents[2] / "frontend"
SRC = FRONT / "src"
CLI = FRONT / "node_modules" / "rolldown" / "bin" / "cli.mjs"


@pytest.fixture(scope="module")
def result(tmp_path_factory):
    node = shutil.which("node")
    if not node or not CLI.exists():
        pytest.skip("нет node или node_modules фронта (npm ci в frontend)")
    out = tmp_path_factory.mktemp("ui-forms") / "check.mjs"
    subprocess.run(
        [node, str(CLI), "tests/formGuards.check.ts", "--format", "esm", "--platform", "node",
         "--banner", "globalThis.localStorage={getItem(){return null},setItem(){},removeItem(){}};",
         "-o", str(out)],
        cwd=FRONT, check=True, capture_output=True,
    )
    run = subprocess.run([node, str(out)], cwd=FRONT, check=True, capture_output=True, text=True)
    return json.loads(run.stdout)


@pytest.fixture(scope="module")
def en_result(tmp_path_factory):
    node = shutil.which("node")
    if not node or not CLI.exists():
        pytest.skip("нет node или node_modules фронта (npm ci в frontend)")
    out = tmp_path_factory.mktemp("ui-lang") / "check.mjs"
    subprocess.run(
        [node, str(CLI), "tests/langText.check.ts", "--format", "esm", "--platform", "node",
         "--banner", "globalThis.localStorage={getItem(k){return k==='kervax_lang'?'en':null},setItem(){},removeItem(){}};",
         "-o", str(out)],
        cwd=FRONT, check=True, capture_output=True,
    )
    run = subprocess.run([node, str(out)], cwd=FRONT, check=True, capture_output=True, text=True)
    return json.loads(run.stdout)


def src(name: str) -> str:
    return (SRC / name).read_text(encoding="utf-8")


def components(name: str) -> dict[str, str]:
    """Тела функций и классов верхнего уровня файла по именам."""
    text = src(name)
    heads = list(re.finditer(r"^(?:export )?(?:async )?(?:function|class) (\w+)", text, re.M))
    return {m.group(1): text[m.start(): heads[i + 1].start() if i + 1 < len(heads) else len(text)] for i, m in enumerate(heads)}


# --- поля


def test_bulk_edit_sends_only_whole_numbers(result):
    bad = result["bulk"]
    # объект JS: ключи-числа идут первыми, порядок не важен
    assert sorted(v for v, b in bad.items() if not b) == sorted(["60", " 120 ", "0"])
    body = components("BulkModal.tsx")["BulkModal"]
    assert "disabled={!anyOn || busy || bad.length > 0}" in body
    assert "Number(val[f.key].trim())" in body


def test_traffic_limit_rejects_garbage(result):
    ok = result["traffic"]
    assert sorted(v for v, b in ok.items() if b) == sorted(["", "  ", "20", "1,5", "1.5", " 7 "])
    body = components("NetLinks.tsx")["TrafficCard"]
    assert "if (!trafficLimitOk(raw))" in body
    assert "parseFloat(limit.replace(',', '.')) || 0" not in body
    # двойной клик не шлет два запроса
    assert "if (saving) return" in body and 'disabled={saving} onClick={save}' in body


# --- ввод не пропадает молча


def test_problem_report_asks_before_close():
    body = components("ProblemModal.tsx")["ProblemModal"]
    assert "useEscape(close)" in body
    assert "window.confirm(t('Закрыть без сохранения? Изменения пропадут.'))" in body
    assert "onClick={onClose}" not in body


def test_note_draft_holds_escape():
    body = components("NoteBar.tsx")["NoteBar"]
    assert "useEscapeHold(noteUnsaved(draft)" in body
    # пока заметка сохраняется (кнопкой или вместе с настройками окна), текст не правится
    assert "const locked = busy || draft.saving" in body and "readOnly={locked}" in body
    assert "onDraft({ ...draft, text: e.target.value })" in body
    assert "onDraft(openNoteDraft(text, at))" in body and "onDraft(openNoteDraft('', at))" in body


def test_note_draft_is_asked_on_any_close(result):
    n = result["note"]
    assert n == {"closed": False, "same": False, "changed": True, "emptyNew": False, "typedNew": True,
                 "cleared": True, "opened": False, "saving": False}
    # черновик живет в карточке: раздел "Заметка" окна правки при переходе в другой раздел пропадает
    bar = components("NoteBar.tsx")["NoteBar"]
    assert "const [draft" not in bar and "const [editing" not in bar
    # кнопки "Закрыть" и "Отмена" окна правки и Esc окна спрашивают и про заметку
    assert "if ((dirty || noteUnsaved) && !window.confirm(" in components("CheckEdit.tsx")["CheckEditWindow"]
    assert "if ((dirty || noteUnsaved) && !window.confirm(" in components("ServerEdit.tsx")["ServerEditModal"]
    assert "noteUnsaved={noteUnsaved}" in components("CheckEdit.tsx")["CertEdit"]
    assert "noteUnsaved={noteUnsaved}" in components("AddMonitor.tsx")["AddMonitor"]
    check = components("CheckDetail.tsx")["CheckDetail"]
    assert check.count("noteUnsaved={noteUnsaved(note.draft)}") == 2
    assert "onClose={closeEdit}" in check and "onCancel={closeEdit}" in check
    server = components("ServersPage.tsx")["ServerDetail"]
    assert "noteUnsaved={noteUnsaved(note.draft)}" in server and "onCancel={closeEdit}" in server
    for body in (check, server):
        assert "draft={note.draft}" in body and "onDraft={note.set}" in body
        assert "note.set(NO_NOTE_DRAFT)" in body
        assert "() => setEditing(false)" not in body
    assert "await setCheckNote(check.id, text, expectedAt)" in check and "await setServerNote(s.id, text, expectedAt)" in server


def test_note_saved_with_settings_once_and_fresh(result):
    # "Сохранить" окна закрывает его: недописанная заметка уходит вместе с настройками, но
    # - сравнивается с текстом на момент открытия правки, а не с заметкой из опроса;
    # - заметку, измененную за это время в другом месте, молча не затирает;
    # - сохранение кнопкой заметки, которое уже идет, не повторяет вторым PUT;
    # - берет черновик после запроса настроек, а не на момент клика
    assert result["onSave"] == {"closed": "none", "untouchedChanged": "none", "typed": "send",
                                "typedChanged": "stale", "typedSame": "none", "clearedChanged": "stale",
                                "typedFirst": "send"}
    st = result["store"]
    assert st["puts"] == ["new"] and st["lockedWhileSaving"] is True
    assert st["afterSave"] == "none" and st["draftAfterSave"] is True
    assert st["atClick"] == "a" and st["latestText"] == "ab"
    assert st["failed"] == "err" and st["afterFail"] == {"editing": True, "text": "ab", "saving": False}
    check = components("CheckDetail.tsx")["CheckDetail"]
    server = components("ServersPage.tsx")["ServerDetail"]
    assert "const fresh = await updateCheck(check.id, checkPatch(body, was, now))" in check
    assert "const fresh = await updateServer(s.id, {" in server
    for body in (check, server):
        assert "onSave={(text) => note.save(text, putNote)}" in body
        # сама последовательность - в noteDraft.ts saveNoteWithSettings, ее поведение - result["withSettings"]
        save = body[body.index("const fresh = await update"):]
        assert ("noteDone = await saveNoteWithSettings(note, fresh, putNote, (text) => window.confirm("
                "t('Заметку за это время изменили в другом месте") in save
        assert "noteDraft.text" not in body
    flow = components("noteDraft.ts")["saveNoteWithSettings"]
    assert flow.index("await s.settle()") < flow.index("const d = s.latest()") < flow.index("noteOnSave(d, fresh.note)")
    assert "await s.save(d.text.trim(), put)" in flow


def test_window_left_open_for_the_note_counts_settings_as_saved():
    # окно монитора: настройки записаны (PATCH шлет измененное), а окно осталось открытым из-за заметки
    # (не стали заменять чужую, 409, ошибка записи заметки): снимок "сохранено" - отправленная форма,
    # иначе "Есть несохраненные изменения" и активная "Сохранить" про уже записанное
    check = components("CheckDetail.tsx")["CheckDetail"]
    upd = "const fresh = await updateCheck(check.id, checkPatch(body, was, now))"
    assert check.index(upd) < check.index("setSavedSnap(sent)") < check.index("noteDone = await saveNoteWithSettings(")
    assert check.count("setSavedSnap(") == 1
    assert "const sent = { json: JSON.stringify(body) }" in check and "savedSnap={savedSnap}" in check
    monitor = components("AddMonitor.tsx")["AddMonitor"]
    assert "const submit = () => onSubmit(build(), editing ? JSON.parse(snap) : base)" in monitor
    assert "const now = editing ? JSON.stringify(build()) : ''" in monitor
    assert "if (savedSnap) setSnap(savedSnap.json)" in monitor and "const dirty = editing && now !== snap" in monitor
    # окно сервера шлет разницу с эталонами (мьюты, пропуск обновлений, адрес, ретранслятор, GRE):
    # они сдвигаются на записанное вместе со снимком, иначе откат правки молча не уходил бы
    # (поведение - test_server_edit_resave_sends_diff_from_saved)
    server = components("ServersPage.tsx")["ServerDetail"]
    assert "editBase.current = serverEditBase(opened)" in server and "editSaved.current = opened" in server
    submit = server[server.index("async function submitEdit"):server.index("const M = metrics")]
    assert "const send = serverEditSend(form, editBase.current, mutes, windows)" in submit
    wrote = submit[submit.index("const wrote = "):submit.index("const fresh = await updateServer(s.id, {")]
    assert "editBase.current = savedBase(editBase.current, form, send, step)" in wrote
    assert "editSaved.current = savedForm(editSaved.current ?? form, form, send, step)" in wrote
    assert "setSavedSnap({ json: JSON.stringify(editSaved.current) })" in wrote
    assert server.count("setSavedSnap(") == 1 and "savedSnap={savedSnap}" in server
    # шаг сдвигается, только когда его запрос прошел, и до заметки
    order = ["const fresh = await updateServer(s.id, {", "wrote('patch', fresh)", "wrote('relay', await setRelay(s.id, send.relay))",
             "wrote('gre', await setGre(s.id, send.gre))", "noteDone = await saveNoteWithSettings("]
    assert all(submit.count(x) == 1 for x in order)
    assert [submit.index(x) for x in order] == sorted(submit.index(x) for x in order)
    # сравнений со списком, который перечитывается с задержкой, и эталонов только на открытие - нет
    assert "mutes0" not in server and "skipUpdatesAtOpen" not in server
    for old in ("s.relay_enabled", "s.relay_port", "s.gre_enabled", "s.access_ip"):
        assert old not in submit
    edit = components("ServerEdit.tsx")["ServerEditModal"]
    assert "if (savedSnap) setForm0(savedSnap.json)" in edit and "const dirty = JSON.stringify(form) !== form0" in edit


def test_server_edit_resave_sends_diff_from_saved(result):
    """Окно сервера осталось открытым после записи (заметка, отказ ретранслятора или GRE):
    повторное "Сохранить" шлет ровно разницу с записанным (serverEditBase.ts)."""
    r = result["serverEdit"]
    assert r["first"] == {"alert_mutes": ["x", "b"], "skip_kervax_updates": True, "access_ip": "203.0.113.5",
                          "relay": {"enabled": True, "port": 0}, "gre": True}
    # откат всего: пропуск обновлений, мьют b снят, a вернулся, адрес очищен, ретранслятор и GRE выключены.
    # Чужой мьют x остается
    rollback = {"skip_kervax_updates": False, "access_ip": None, "relay": {"enabled": False, "port": 0}, "gre": False}
    assert r["second"] == {"alert_mutes": ["x", "a"], **rollback}
    # снял здесь, а потом то же заглушил другой: новая правка в том же окне его не снимает
    assert r["theirs"] == ["a", "x", "b", "c"]
    # так было без сдвига: откат сравнивался с открытием и не уходил
    assert r["unshifted"] == {"alert_mutes": ["a", "x"], "relay": None, "gre": None}
    # повтор без правок: ничего сверх PATCH той же формы
    assert r["same"] == {"alert_mutes": ["b", "x"], "relay": None, "gre": None}
    # ретранслятор отказал: PATCH записан, ретранслятор и GRE (до него не дошло) уходят повтором,
    # а откат записанного PATCH уходит как правка
    assert r["failedBase"] == {"mutes": ["b"], "skip": True, "accessIp": "203.0.113.5",
                               "relay": False, "relayPort": 0, "gre": False}
    assert r["retry"] == {"alert_mutes": ["b", "x"], "relay": {"enabled": True, "port": 0}, "gre": True}
    assert r["failedRollback"] == {"alert_mutes": ["x", "a"], "skip_kervax_updates": False, "access_ip": None,
                                   "relay": None, "gre": None}
    assert r["greRetry"] == {"alert_mutes": ["b", "x"], "relay": None, "gre": True}
    assert r["portOnly"] == {"alert_mutes": ["b", "x"], "relay": {"enabled": True, "port": 9000}, "gre": None}
    # стертый порт уходит нулем один раз
    assert r["portCleared"] == {"enabled": True, "port": 0} and r["portClearedAgain"] is None
    # "Есть несохраненные изменения" и активная "Сохранить": записанное - нет, незаписанное и откат записанного - да
    assert r["dirty"] == {"saved": False, "rollback": True, "relayFailed": True, "relayFailedRollback": True,
                          "relayFailedOff": False, "greFailed": True, "greFailedOff": False, "portCleared": False}


def test_own_saved_note_is_not_someone_elses(result):
    # заметку сохранили кнопкой, а список еще не перечитан (обзор большого парка - десятки секунд):
    # карточка показывает и открывает на правку свою сохраненную заметку, и "Сохранить" окна не
    # спрашивает "изменили в другом месте" про свою же заметку
    assert result["shown"] == {"none": "old", "stale": "mine", "same": "mine", "newer": "colleague",
                               "noTime": "mine", "noTimeSame": "x"}
    assert result["ownSave"] == {"shown": "Mine 1", "onSave": "send"}
    check = components("CheckDetail.tsx")["CheckDetail"]
    server = components("ServersPage.tsx")["ServerDetail"]
    assert "const saved = await setCheckNote(check.id, text, expectedAt)" in check
    assert "const saved = await setServerNote(s.id, text, expectedAt)" in server
    # своя заметка - до первого перечитывания списка после записи (onSaved/onChanged - его load)
    assert "refreshed: Promise.resolve(onSaved?.()) }" in check
    assert "refreshed: Promise.resolve(onChanged()) }" in server
    assert result["ownUntilRefresh"] == {"before": [""], "after": ["", None]}
    assert "const noteShown = note.shown(check)" in check and "note={noteShown.note}" in check
    assert "const noteShown = note.shown(s)" in server and "note={noteShown.note}" in server
    assert "note={check.note}" not in check and "note={s.note}" not in server


def test_old_note_save_keeps_new_draft(result):
    # окно закрыли, пока шло сохранение заметки (вопроса нет: текст уже ушел), и открыли правку
    # снова: конец старого запроса не стирает новый черновик
    assert result["reopened"] == {"editing": True, "text": "New draft", "base": "Old flight", "otherBase": "Colleague"}
    save = components("noteDraft.ts")["noteDraftStore"]
    assert "if (cur === mine) set(NO_NOTE_DRAFT)" in save
    assert "if (cur === mine) set(back)" in save
    # сбрасывает черновик только хранилище, NoteBar после своего сохранения его не трогает
    bar = components("NoteBar.tsx")["NoteBar"]
    assert "await onSave(value.trim())\n    } catch" in bar


def test_failed_note_save_after_close_is_not_lost(result):
    # закрытие окна во время сохранения заметки не спрашивает (текст уже ушел), но если запрос упал,
    # текст не пропадает молча: черновик возвращается к следующему открытию правки, ошибка - сообщением
    assert result["lostClosed"] == {"res": "err", "lost": ["synthetic note failure"],
                                    "draft": {"editing": True, "text": "Will fail", "saving": False, "unsaved": True}}
    # правку уже открыли заново: новый черновик остается, об ошибке старого сообщение все равно есть
    assert result["lostReopened"] == {"res": "err", "lost": ["synthetic note failure"],
                                      "draft": {"editing": True, "text": "New draft", "saving": False, "unsaved": True}}
    hook = components("noteDraft.ts")["useNoteDraft"]
    assert "toastError(tr('Заметка не сохранена: {error}'" in hook
    assert "if (e instanceof ApiError && e.status === 401) return" in hook


def test_note_conflict_keeps_draft_and_offers_choice(result):
    """Две вкладки или два админа правят одну заметку: запись идет с note_at заметки на момент открытия
    правки (backend app/notes.py), 409 не теряет черновик, а показывает ту заметку и дает выбрать."""
    c = result["conflicts"]
    assert c["parsed"] == {
        "note": {"note": "Colleague note", "note_by": "colleague", "note_at": "2026-01-01T00:00:07.000Z"},
        "cleared": {"note": "", "note_by": "", "note_at": None},
        "session": None, "other": None, "plain": None,
    }
    assert c["wrap"] == {"changed": True, "refreshes": 1, "other": True}
    assert c["res"] == "changed"
    assert c["after"] == {"editing": True, "text": "Mine", "saving": False, "unsaved": True,
                          "conflict": "Colleague note", "baseAt": "2026-01-01T00:00:01.000Z"}
    # та заметка видна в карточке до перечитывания списка, потом - список
    assert c["shownBefore"] == ["Colleague note"] and c["shownAfter"] == ["Colleague note", None]
    assert c["overwrite"] == {"base": "Colleague note", "baseAt": "2026-01-01T00:00:07.000Z", "conflict": None}
    assert c["res2"] == "ok" and c["closedAfter"] is True
    # с чем ушла каждая запись: время при открытии, время той заметки, без условия, "заметки не было"
    assert c["sent"] == ["2026-01-01T00:00:01.000Z", "2026-01-01T00:00:07.000Z", "none", None,
                         "2026-01-01T00:00:01.000Z"]
    assert c["lost"] == ["changed"]
    assert c["lostDraft"] == {"editing": True, "text": "Closed", "conflict": "Colleague note"}
    # разводка: put шлет время, 409 превращается в NoteChanged с перечитыванием списка
    check = components("CheckDetail.tsx")["CheckDetail"]
    server = components("ServersPage.tsx")["ServerDetail"]
    assert "throw noteChanged(e, () => onSaved?.())" in check
    assert "throw noteChanged(e, () => onChanged())" in server
    for body in (check, server):
        # 409 при "Сохранить" окна: сообщение не в saveErr до следующего сохранения, а пока в заметке
        # не выбрали (пометка afterSettings у черновика)
        assert "if (!(e instanceof NoteChanged)) setSaveErr(" in body
        assert ("const noteErr = note.draft.conflict && note.draft.afterSettings\n"
                "    ? t('Настройки сохранены.") in body
        assert "NoteChanged ? t('Настройки сохранены" not in body
        # заменять не стали (kept): сообщение тоже от черновика и гаснет с ним, а не живет в saveErr
        # до закрытия окна; новое "Сохранить" окна снимает пометку (dropKept)
        assert ": note.draft.kept ? t('Настройки сохранены. Заметку за это время изменили в другом месте, ваш текст не сохранен.') : null" in body
        assert "setSaveErr(t('Настройки сохранены" not in body
        assert "    setSaveErr(null)\n    dropKept(note)\n" in body
    # ошибка этого сохранения (настройки, ретранслятор, удаление) видна поверх сообщения о заметке
    assert check.count("saveErr ?? noteErr") == 2 and server.count("saveErr ?? noteErr") == 1
    assert "noteErr ?? saveErr" not in check and "noteErr ?? saveErr" not in server
    api = src("api.ts")
    assert "JSON.stringify({ text, expected_note_at: expectedAt })" in api
    # тело ответа сохраняется только у 409: у 422 в нем присланные значения
    assert "res.status === 409 ? body : null" in api
    # 409 заметки - ожидаемый отказ: ни в журнал "Ошибки панели" (panel_errors.EXPECTED, тест в
    # test_notes_pg.py), ни в последние неудачные запросы для "Сообщить о проблеме"
    assert "if (!(res.status === 409 && body?.detail === NOTE_CHANGED))\n      noteApiFailure(" in api
    assert "export const NOTE_CHANGED = 'Заметку за это время изменили в другом месте'" in api
    bar = components("NoteBar.tsx")["NoteBar"]
    assert "if (!(e instanceof NoteChanged)) setErr(" in bar
    assert "onClick={stop}" in bar and "onClick={overwrite}" in bar and "overwriteNoteDraft(draft)" in bar
    i18n = src("i18n.tsx")
    for text in ("Заметку за это время изменили в другом месте", "Оставить эту заметку", "Оставить без заметки",
                 "Перезаписать своим текстом", "заметку убрали"):
        assert f"'{text}':" in i18n and f"t('{text}')" in src("NoteBar.tsx")
    notes = (Path(__file__).resolve().parents[1] / "app" / "notes.py").read_text(encoding="utf-8")
    assert 'NOTE_CHANGED = "Заметку за это время изменили в другом месте"' in notes


def test_note_saved_with_settings_behaviour(result):
    """"Сохранить" окна правки вместе с черновиком заметки, поведенчески (noteDraft.ts saveNoteWithSettings):
    условие записи - время заметки из ответа настроек, 409 оставляет выбор и пометку, выбор ее снимает."""
    w = result["withSettings"]
    open_ = {"editing": True, "text": "new", "conflict": None, "afterSettings": False, "kept": False}
    closed = {"editing": False, "text": "", "conflict": None, "afterSettings": False, "kept": False}
    assert w["send"] == {"res": "saved", "asked": [], "sent": ["2026-01-01T00:00:03.000Z"], "draft": closed}
    assert w["sendNoTime"] == {"res": "saved", "asked": [], "sent": ["2026-01-01T00:00:01.000Z"], "draft": closed}
    assert w["untouched"]["res"] == "none" and w["untouched"]["sent"] == []
    assert w["kept"] == {"res": "kept", "asked": ["colleague"], "sent": [], "draft": {**open_, "kept": True}}
    assert w["replaced"] == {"res": "saved", "asked": ["colleague"], "sent": ["2026-01-01T00:00:04.000Z"], "draft": closed}
    assert w["changed"] == {"res": "changed", "asked": [], "sent": ["2026-01-01T00:00:03.000Z"],
                            "draft": {**open_, "conflict": "Colleague note", "afterSettings": True}}
    assert w["afterOverwrite"] == {"afterSettings": False, "whileOverwriting": False, "closed": True}
    assert w["keptThenSave"] == {"keptWhileSaving": False, "closed": True}
    assert w["dropKept"] == {"before": True, "after": False, "text": "new", "editing": True, "untouched": True}


def test_backup_mode_switch_keeps_own_paths():
    setup = components("BackupsPage.tsx")["BackupSetupModal"]
    assert "if (m === mode) return" in setup
    assert "setPaths(curPaths ? what.now[m] :" in setup
    # карточка: нажатие на уже выбранный режим не перезаписывает правку
    assert "if (mode !== 'exclude') what.restart({ ...what.now, mode: 'exclude'" in src("BackupsPage.tsx")
    assert "if (mode !== 'include') what.restart({ ...what.now, mode: 'include'" in src("BackupsPage.tsx")


def test_alive_ref_survives_strict_mode():
    text = src("BackupsPage.tsx")
    assert "useEffect(() => () => { alive.current = false }, [])" not in text
    assert text.count("alive.current = true\n    return () => { alive.current = false }") == 4


def test_retention_shrink_asks(result):
    cuts = result["retention"]
    # уменьшены оба срока - названы оба, а не только меньший
    assert cuts["both"] == [{"id": "srv", "from": 30, "to": 7}, {"id": "chk", "from": 90, "to": 14}]
    assert cuts["one"] == [{"id": "chk", "from": 90, "to": 14}]
    assert cuts["none"] == []
    # группы нет в overview: текущий срок неизвестен, не считаем его нулем и спрашиваем
    assert cuts["missing"] == [{"id": "chk", "from": None, "to": 30}]
    body = components("RetentionModal.tsx")["RetentionModal"]
    # спрашивает против записанного сейчас, а не против сроков на открытии окна
    assert "retentionCuts(next, (id) => (id === 'srv' ? now.server_days : now.sample_days))" in body
    assert "текущий срок панель не сообщила" in body and "было {from} дн., станет {d} дн." in body
    assert "Math.min(...cut)" not in body


# --- язык


def test_field_check_refusal_is_translated(en_result):
    # 422 value_error: текст своей проверки бэкенда, по-русски; английская панель показывала как есть
    assert en_result["empty"] == 'Field "Retries on failure": cannot be empty'
    assert en_result["path"] == 'Field "Additional paths": invalid path: /srv/a b'
    assert en_result["agent"] == 'Field "Additional agent source IPs": Each agent source is a separate IPv4 or IPv6 address'
    # перевода нет: строка как пришла, без полуанглийской смеси
    assert en_result["unknown"] == 'Field "Name": синтетическая проверка без перевода'
    # отказы бэкапа (backend/app/backup.py, app/api/backup.py) тоже по-английски
    assert en_result["foreignKey"] == (
        "The file is encrypted with the key of another panel (fingerprint ab12cd34). Put KERVAX_BACKUP_KEY "
        "into the .env of this panel with the value of KERVAX_BACKUP_KEY or KERVAX_JWT_SECRET of the panel "
        "where the file was made, and restart it")
    assert en_result["notFound"] == "File not found"


def test_events_not_recorded_one_by_one_are_named_in_english(en_result):
    from app import timeline

    assert en_result["moreEvents"] == [f"{label}: 1200 more, not recorded one by one" for label in (
        "new image", "restarted or recreated", "new container", "container removed", "stopped", "started",
        "port opened", "port closed", "other")]
    text = (Path(__file__).resolve().parents[2] / "frontend/tests/langText.check.ts").read_text(encoding="utf-8")
    assert all(f"'{label}'" in text for label in timeline._BEFORE_LABEL.values())


def test_backend_field_names_have_labels():
    # поле из 422 называется своей подписью, а не именем из API: и в окне сервера с IP источников
    text = src("api.ts")
    labels = text[text.index("const FIELD_LABEL"):]
    labels = labels[:labels.index("\n}")]
    for key in ("agent_ip", "agent_source_ips", "relay_port"):
        assert f"\n  {key}: '" in labels


def test_field_check_texts_have_english():
    # свои проверки полей пишут отказ по-русски: у каждого постоянного текста есть перевод
    schemas = (FRONT.parent / "backend" / "app" / "schemas.py").read_text(encoding="utf-8")
    texts = re.findall(r'raise ValueError\("([^"]*[а-яё][^"]*)"\)', schemas, re.I)
    assert len(texts) >= 10
    i18n = src("i18n.tsx")
    assert [x for x in texts if f"\n  '{x}':" not in i18n] == []


# --- права


def test_dump_dir_outside_backup_only_for_admin():
    text = src("CoverageAudit.tsx")
    assert text.count("admin={isAdmin}") == 2
    body = components("CoverageAudit.tsx")["DumpConfig"]
    # проверяем то, что уйдет: хвост на весь путь дает корень "/", а не пустую строку (каталог по умолчанию)
    assert "const sent = full.slice(0, -suffix.length) || '/'" in body
    assert "!admin && !dumpDirDefault(sent)" in body
    assert "onApply({ dump_dir: sent," in body
    assert "disabled={busy || !dirOk || dirDenied}" in body
    # то же правило, что dump_dir_default в backend/app/schemas.py
    assert "p === '/backup' || p.startsWith('/backup/')" in components("CoverageAudit.tsx")["dumpDirDefault"]


def test_local_probe_apply_reports_skipped():
    body = components("HomePage.tsx")["LocalProbeHint"]
    assert "if (r.updated < ids.length)" in body
    assert "} catch (e) {" in body
    # причин пропуска несколько (local_probe_apply в backend/app/api/checks.py), не только права
    assert ("нет доступа к группе монитора, сервер домена не найден, проверка не http, метод не GET/HEAD "
            "или нужны права администратора") in body


def test_action_errors_are_shown():
    assert "liftMute(s, i).then(load).catch(toastError)" in src("HomePage.tsx")
    assert "await liftMute(s, i).catch(toastError)" in src("HomePage.tsx")
    assert "toastError(e)" in components("NetLinks.tsx")["LinksCard"]
    assert re.search(r"rotatePushToken\(check\.id\)[\s\S]{0,200}catch \(e\) \{[\s\S]{0,120}toastError\(e\)", src("CheckDetail.tsx"))


# --- опрос


def test_checks_list_polls_through_shared_hook():
    text = src("ChecksPage.tsx")
    assert re.search(r"usePoll\(\s*checksOverview,", text)
    # overview на большом парке бывает дольше 30 с: срок задан явно
    assert re.search(r"usePoll\(\s*checksOverview,[\s\S]{0,400}12000,\s*\(\) => draggingRef\.current,\s*//[^\n]*\n\s*60_000,\s*\)", text)
    assert "interval == null ? null : (timeout ?? pollTimeout(interval))" in components("poll.ts")["usePoll"]
    assert "loadingRef" not in text and "setInterval" not in text


def test_check_card_polls_one_request_at_a_time():
    body = components("CheckDetail.tsx")["CheckDetail"]
    assert "window.setInterval(run, 12000)" not in body
    for call in ("checkUptime(check.id, signal)", "listIncidents(50, check.id, signal)", "checkLocations(check.id, signal)"):
        assert f"pollCurrent((signal) => {call}" in body or f"(signal) => {call}" in body, call


def test_install_and_probe_waits_use_ticker():
    assert "startTicker(poll, 4000, browserEnv())" in components("ServersPage.tsx")["InstallModal"]
    assert "window.setInterval(poll, 4000)" not in src("ServersPage.tsx")
    adopt = components("AdoptSitesModal.tsx")["AdoptSitesModal"]
    assert ".catch(() => {}), 2000, browserEnv())" in adopt
    assert "window.setInterval(() => {\n      domainProbes()" not in adopt


def test_maint_store_reload_is_not_dropped():
    text = src("maintStore.ts")
    assert "inflight" not in text
    assert "latest(\n  listMaint," in text
    assert "if (!force && (reader.busy() ||" in text


def test_relay_address_is_tracked_before_reply():
    text = src("InstallPath.tsx")
    sent = text.index("if (body.mode === 'relay') viaRelay.current = true")
    assert sent < text.index("const res = await installVia(server.id, body)")
    # отказ панели: адрес в список не попал, viaRelay возвращается к прежнему значению
    assert "const was = viaRelay.current" in text
    assert re.search(r"\} catch \(e\) \{\n\s*//[^\n]*\n\s*if \(body\.mode === 'relay'\) viaRelay\.current = was", text)


# --- доступность

SYM = re.compile(r"^[^\w\s<>{}()]{1,3}$")


def _buttons(text: str):
    for m in re.finditer(r"<button\b", text):
        depth, i = 0, m.end()
        while i < len(text):
            c = text[i]
            if c == "{":
                depth += 1
            elif c == "}":
                depth -= 1
            elif c == ">" and depth == 0:
                break
            i += 1
        tag = text[m.start(): i + 1]
        if tag.endswith("/>"):
            continue
        body = text[i + 1: text.find("</button>", i)].strip()
        yield text.count("\n", 0, m.start()) + 1, tag, body


def test_symbol_buttons_have_accessible_name():
    missing = []
    for path in sorted(SRC.glob("*.tsx")):
        for line, tag, body in _buttons(path.read_text(encoding="utf-8")):
            alt = re.fullmatch(r"\{[^{}]*\?\s*'([^']*)'\s*:\s*'([^']*)'\s*\}", body)
            syms = [alt.group(1), alt.group(2)] if alt else [body]
            if all(SYM.match(x) for x in syms) and "aria-label" not in tag:
                missing.append(f"{path.name}:{line} {body}")
    assert missing == []


def _tag(text: str, start: int) -> str:
    """Открывающий тег с атрибутами: '>' внутри {...} (стрелки обработчиков) тег не заканчивает."""
    depth, i = 0, start
    while i < len(text):
        c = text[i]
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
        elif c == ">" and depth == 0:
            break
        i += 1
    return text[start: i + 1]


def test_dialogs_are_named_by_their_title():
    # скринридер называет окно его заголовком, а не "диалог"
    unnamed, dangling, found = [], [], 0
    for path in sorted(SRC.glob("*.tsx")):
        for comp, body in components(path.name).items():
            for m in re.finditer(r"""(?<=\s)role=(?:"dialog"|\{[^{}]*'dialog'[^{}]*\})""", body):
                found += 1
                start = body.rindex("<", 0, m.start())
                tag = _tag(body, start)
                where = f"{path.name}:{comp}"
                if "aria-label=" in tag:
                    continue
                ref = re.search(r"""aria-labelledby=(?:"([^"]+)"|\{(?:\w+ \? )?(\w+)(?: : undefined)?\}|\{`\$\{(\w+)\} \$\{\3\}-m`\})""", tag)
                if not ref:
                    unnamed.append(where)
                    continue
                if ref.group(1):
                    ok = f'id="{ref.group(1)}"' in body
                elif ref.group(2):
                    ok = f"id={{{ref.group(2)}}}" in body
                else:
                    ok = f"id={{{ref.group(3)}}}" in body and f"id={{`${{{ref.group(3)}}}-m`}}" in body
                if not ok:
                    dangling.append(where)
    assert found >= 40
    assert unnamed == []
    assert dangling == []


def test_backdrop_windows_are_dialogs():
    missing = []
    for path in sorted(SRC.glob("*.tsx")):
        text = path.read_text(encoding="utf-8")
        for m in re.finditer(r'<div className=(?:"modal-backdrop[^"]*"|\{`modal-backdrop[^`]*`\})[^>]*>\s*\n\s*(<div\b[^>]*?)/?>', text):
            if "className=" in m.group(1) and 'role="dialog"' not in m.group(1):
                missing.append(f"{path.name}:{text.count(chr(10), 0, m.start()) + 1}")
    assert missing == []


@pytest.mark.parametrize(("name", "code"), [
    ("RoleChips.tsx", "activateHomeRow(e, onClick)"),
    ("Gre.tsx", "activateHomeRow(e, onClick)"),
    ("Inventory.tsx", "activateHomeRow(e, () => toggleClosed(g))"),
    ("ChecksPage.tsx", "activateHomeRow(ev, () => setPick(true))"),
])
def test_clickable_chips_work_from_keyboard(name, code):
    assert code in src(name)


@pytest.mark.parametrize(("name", "code"), [
    ("ChecksPage.tsx", "onKeyDown={(e) => activateHomeRow(e, onOpen)}"),
    ("NetLinks.tsx", "onKeyDown={(e) => activateHomeRow(e, () => setOpen(open === l.id ? null : l.id))}"),
    ("ServerAlertRules.tsx", "onKeyDown={(e) => activateHomeRow(e, () => setOpen(expanded ? null : k.key))}"),
])
def test_row_ignores_keys_of_nested_controls(result, name, code):
    # Enter/пробел на чипе SSL, кнопке "Убрать" или флажке всплывал в строку и открывал ее вдобавок
    keys = result["keys"]
    assert keys["rowEnter"] == keys["rowSpace"] == {"opened": 1, "prevented": True}
    assert keys["chipEnter"] == keys["chipSpace"] == keys["rowTab"] == {"opened": 0, "prevented": False}
    text = src(name)
    assert code in text
    assert "(e.key === 'Enter' || e.key === ' ') && " not in text


def test_query_text_toggles_from_keyboard():
    assert src("ServicesPage.tsx").count("'aria-expanded': open === i, onKeyDown") == 3


# --- ожидание команд агенту прекращается с закрытием карточки


@pytest.mark.parametrize(("name", "comp"), [
    ("ServersPage.tsx", "DiskAnalyze"),
    ("ServersPage.tsx", "DiskSpaceCard"),
    ("ServersPage.tsx", "FailedUnits"),
    ("BackupsPage.tsx", "SetupProblemRow"),
    ("AutobanSection.tsx", "AutobanSection"),
    ("BackupsPage.tsx", "ManageSection"),
    ("BackupsPage.tsx", "BackupModal"),
    ("BackupsPage.tsx", "RestServerUpdate"),
    ("CoverageAudit.tsx", "CoverageAudit"),
])
def test_command_wait_stops_when_card_closes(name, comp):
    body = components(name)[comp]
    assert "const closed = useUnmountSignal()" in body
    # своих циклов опроса статуса больше нет: waitCommand с сигналом закрытия
    assert "await new Promise((res) => setTimeout(res" not in body
    assert "await new Promise((r) => setTimeout(r" not in body
    assert "isAbort(e, " in body


@pytest.mark.parametrize(("name", "comp", "n"), [
    ("BackupsPage.tsx", "ManageSection", 2),
    ("BackupsPage.tsx", "BackupModal", 1),
    ("BackupsPage.tsx", "RestServerUpdate", 1),
    ("CoverageAudit.tsx", "CoverageAudit", 1),
])
def test_backup_wait_abort_still_refreshes(name, comp, n):
    # блок ушел с экрана и при переходе в другой раздел карточки, а не только при ее закрытии: опрос
    # команды прекращается, но страница перечитывается сразу (onChanged - ее load, она на экране),
    # чтобы уже сохраненное не ждало следующего опроса
    body = components(name)[comp]
    got = body.count("if (isAbort(e, signal)) return onChanged()") + body.count("if (signal.aborted) return onChanged()")
    assert got == n
    assert "if (isAbort(e, signal)) return\n" not in body


def test_batch_commands_finish_after_close():
    # пакет очисток и перезапуск нескольких юнитов доводятся до конца и после закрытия карточки или
    # смены раздела: агент выполняет команды параллельно, следующая уходит после ответа по предыдущей
    disk = components("ServersPage.tsx")["DiskSpaceCard"]
    run_all = disk[disk.index("const runAll"): disk.index("const freedOn")]
    assert "await command(it, 'run', 16 * 60_000, null)" in run_all
    assert "isAbort" not in run_all and "return" not in run_all
    assert "signal: AbortSignal | null = closed()" in disk and "signal ?? undefined" in disk
    units = components("ServersPage.tsx")["FailedUnits"]
    assert "280, units.length > 1 ? undefined : signal, 1500)" in units


@pytest.mark.parametrize(("name", "tries"), [("BackupsPage.tsx", 60), ("CoverageAudit.tsx", 240)])
def test_backup_command_wait_takes_signal(name, tries):
    # до 24 с (бэкап) и 96 с (пробный дамп): после закрытия карточки опрос статуса прекращается
    run = components(name)["runAndWait"]
    assert "signal?: AbortSignal," in run and "signal?.throwIfAborted()" in run
    assert "setTimeout" not in run
    assert re.search(rf"return waitCommand\(c, [\s\S]*?, {tries}, signal, 400\)", run)
    calls = re.findall(r"await runAndWait\(([^\n]*)\)\n", src(name))
    assert calls and all(c.rstrip(")").endswith("signal") for c in calls), calls


def test_backup_save_finishes_after_close():
    # расписание и пути - одно сохранение: закрыли карточку - неотправленная команда уходит сразу, а итог
    # обеих досматривается, пока вход тот же
    save = components("BackupsPage.tsx")["ManageSection"]
    assert "left = true\n      onChanged()" in save
    assert "w.mark = w.sent(); post(w).catch(() => undefined)" in save
    assert "await waitCommand(c, poll, 60, undefined, 400)" in save
    assert "if (getToken() !== token) throw new DOMException(" in save


def test_backup_result_is_awaited_longer_than_the_panel_waits():
    # панель закрывает команду через 10 минут: окно перестало бы ждать почти в ту же секунду, и отказ
    # никто не увидел бы
    text = src("BackupsPage.tsx")
    tries = int(re.search(r"const LATE_TRIES = (\d+)", text)[1])
    assert "waitCommand(r, poll, LATE_TRIES, undefined, 5000)" in text
    assert 60 * 0.4 + tries * 5 >= collector._CMD_STUCK_SECONDS + 5 * 60


def test_autoban_command_wait_takes_signal():
    run = components("AutobanSection.tsx")["runCmd"]
    assert "waitCommand(c, () => backupCommandStatus(serverId, c.id), 60, signal, 1500)" in run


def test_unmount_signal_is_fresh_per_mount():
    hook = components("poll.ts")["useUnmountSignal"]
    assert "const c = new AbortController()" in hook and "return () => c.abort(" in hook
