// Проверка полей форм: массовая правка мониторов и лимит трафика не отправляют мусор, уменьшение
// срока хранения называет каждую группу, Enter на вложенном чипе не открывает строку. Гоняет
// backend/tests/test_ui_forms_front.py (сборка rolldown + node), печатает JSON
import type { KeyboardEvent } from 'react'
import { badNum } from '../src/checkUtils'
import { activateHomeRow } from '../src/homeKeyboard'
import { ApiError } from '../src/api'
import { NO_NOTE_DRAFT, NoteChanged, dropKept, noteChanged, noteConflict, noteDraftStore, noteOnSave, noteUnsaved, openNoteDraft, overwriteNoteDraft, saveNoteWithSettings, shownNote, type NoteDraft, type SavedNote } from '../src/noteDraft'
import { retentionCuts } from '../src/retentionCut'
import type { ServerEditForm } from '../src/ServerEdit'
import { savedBase, savedForm, serverEditBase, serverEditSend, type ServerEditBase } from '../src/serverEditBase'
import { trafficLimitOk } from '../src/units'

const bulk = Object.fromEntries(['60', ' 120 ', '0', '', '60s', '1 мин', '1.5', '-5', '1e3'].map((v) => [v, badNum(v)]))
const traffic = Object.fromEntries(['', '  ', '20', '1,5', '1.5', ' 7 ', 'abc', '1 000', '1,', ',5', '-1', '2tb'].map((v) => [v, trafficLimitOk(v)]))

const days = (srv?: number, chk?: number) => (id: 'srv' | 'chk') => (id === 'srv' ? srv : chk)
const retention = {
  both: retentionCuts({ srv: 7, chk: 14 }, days(30, 90)),
  one: retentionCuts({ srv: 60, chk: 14 }, days(30, 90)),
  none: retentionCuts({ srv: 30, chk: 90 }, days(30, 90)),
  missing: retentionCuts({ srv: 30, chk: 30 }, days(30, undefined)),
}

// строка и чип внутри нее: keydown всплывает от чипа к строке
const row = {}
const chip = {}
const press = (key: string, target: object) => {
  let opened = 0
  let prevented = false
  const ev = { key, target, currentTarget: row, preventDefault: () => { prevented = true } }
  activateHomeRow(ev as unknown as KeyboardEvent<HTMLElement>, () => opened++)
  return { opened, prevented }
}
const keys = { rowEnter: press('Enter', row), rowSpace: press(' ', row), chipEnter: press('Enter', chip), chipSpace: press(' ', chip), rowTab: press('Tab', row) }

// черновик заметки: окно правки спрашивает при закрытии, только если есть что терять. Сравнение -
// с текстом на момент открытия правки, а не с заметкой, которую с тех пор поменяли в другом месте
const typed = (base: string, text: string): NoteDraft => ({ ...openNoteDraft(base), text })
const note = {
  closed: noteUnsaved(NO_NOTE_DRAFT),
  same: noteUnsaved(typed('old', ' old ')),
  changed: noteUnsaved(typed('old', 'new')),
  emptyNew: noteUnsaved(openNoteDraft(undefined)),
  typedNew: noteUnsaved(typed('', 'new')),
  cleared: noteUnsaved(typed('old', '')),
  opened: noteUnsaved(openNoteDraft(' old ')),
  // текст уже ушел на сервер: закрытие окна не спрашивает
  saving: noteUnsaved({ ...typed('old', 'new'), saving: true }),
}
// "Сохранить" окна: заметка из ответа на сохранение настроек против черновика
const onSave = {
  closed: noteOnSave(NO_NOTE_DRAFT, 'old'),
  // нетронутый черновик, заметку поменял коллега: ничего не шлем, старый текст его не затирает
  untouchedChanged: noteOnSave(openNoteDraft('old'), 'colleague'),
  typed: noteOnSave(typed('old', 'new'), 'old'),
  typedChanged: noteOnSave(typed('old', 'new'), 'colleague'),
  typedSame: noteOnSave(typed('old', 'new'), ' new '),
  clearedChanged: noteOnSave(typed('old', ''), 'colleague'),
  typedFirst: noteOnSave(typed('', 'new'), undefined),
}

// хранилище черновика: сохранение заметки кнопкой и вместе с настройками не идут дважды, допечатанное
// за время запроса настроек видно, ошибка оставляет черновик
const store = async () => {
  const seen: NoteDraft[] = []
  const s = noteDraftStore((d) => seen.push(d))
  const puts: string[] = []
  let release = () => {}
  const slow = (text: string) => new Promise<void>((ok) => { puts.push(text); release = ok })
  s.set(openNoteDraft('old'))
  s.set({ ...s.latest(), text: 'new' })
  const first = s.save('new', slow)
  const lockedWhileSaving = s.latest().saving
  // "Сохранить" окна во время сохранения кнопкой: дождаться, черновик уже закрыт - второго PUT нет
  const settled = s.settle().then(() => noteOnSave(s.latest(), 'new'))
  release()
  await first
  const afterSave = await settled
  // допечатали после чтения на момент клика: latest() видит нынешний текст
  s.set(openNoteDraft('a'))
  const atClick = s.latest()
  s.set({ ...s.latest(), text: 'ab' })
  const latestText = s.latest().text
  // ошибка сохранения: черновик и текст остаются, поле снова доступно
  const failed = await s.save('ab', () => Promise.reject(new Error('x'))).then(() => 'ok', () => 'err')
  const afterFail = s.latest()
  return {
    puts,
    lockedWhileSaving,
    afterSave,
    draftAfterSave: seen.some((d) => d === NO_NOTE_DRAFT),
    atClick: atClick.text,
    latestText,
    failed,
    afterFail: { editing: afterFail.editing, text: afterFail.text, saving: afterFail.saving },
  }
}

// своя сохраненная заметка показывается, пока список не принес ее же или более новую
const at = (s: number) => new Date(Date.UTC(2026, 0, 1, 0, 0, s)).toISOString()
const listedOld: SavedNote = { note: 'old', note_by: 'a', note_at: at(1) }
const mine: SavedNote = { note: 'mine', note_by: 'me', note_at: at(5) }
const shown = {
  none: shownNote(listedOld, null).note,
  stale: shownNote(listedOld, mine).note,
  same: shownNote({ ...mine, note_by: 'me' }, mine).note,
  newer: shownNote({ note: 'colleague', note_at: at(9) }, mine).note,
  noTime: shownNote({ note: 'old' }, { note: 'mine' }).note,
  noTimeSame: shownNote({ note: 'mine', note_by: 'x' }, { note: 'mine' }).note_by,
}

// своя заметка: сохранил кнопкой, список еще не перечитан, открыл правку снова и сохранил окно.
// Ответ PATCH несет его же заметку: это не "изменили в другом месте"
const ownSave = async () => {
  let saved: SavedNote | null = null
  const s = noteDraftStore(() => {}, (n) => { saved = n })
  s.set({ ...openNoteDraft('Old note'), text: 'Mine 1' })
  await s.save('Mine 1', async (text) => ({ note: text, note_by: 'me', note_at: at(5) }))
  const view = shownNote({ note: 'Old note', note_at: at(1) }, saved)
  s.set({ ...openNoteDraft(view.note), text: 'Mine 2' })
  return { shown: view.note, onSave: noteOnSave(s.latest(), 'Mine 1') }
}

// окно закрыли, пока шло сохранение, и открыли правку снова: конец старого запроса не стирает
// новый черновик, а исходным для него становится сохраненная заметка
const reopened = async () => {
  const s = noteDraftStore(() => {})
  let release = () => {}
  s.set({ ...openNoteDraft('Old note'), text: 'Old flight' })
  const p = s.save('Old flight', (text) => new Promise<SavedNote>((ok) => { release = () => ok({ note: text }) }))
  s.set(NO_NOTE_DRAFT)
  s.set({ ...openNoteDraft('Old note'), text: 'New draft' })
  release()
  await p
  const d = s.latest()
  // открыли с другого текста (заметку успел поменять коллега): исходный не трогаем
  const t = noteDraftStore(() => {})
  let release2 = () => {}
  t.set({ ...openNoteDraft('Old note'), text: 'Old flight' })
  const p2 = t.save('Old flight', (text) => new Promise<SavedNote>((ok) => { release2 = () => ok({ note: text }) }))
  t.set(NO_NOTE_DRAFT)
  t.set({ ...openNoteDraft('Colleague'), text: 'New draft' })
  release2()
  await p2
  return { editing: d.editing, text: d.text, base: d.base, otherBase: t.latest().base }
}

// своя заметка держится только до перечитывания списка после записи: у пустой заметки времени нет,
// и по сравнению с ответом списка она залипала, когда заметку потом поменяли в другом месте
const ownUntilRefresh = async () => {
  const seen: (SavedNote | null)[] = []
  const s = noteDraftStore(() => {}, (n) => seen.push(n))
  let refreshed = () => {}
  const list = new Promise<void>((ok) => { refreshed = ok })
  s.set({ ...openNoteDraft('Old note'), text: '' })
  await s.save('', async () => ({ note: '', note_by: '', note_at: null, refreshed: list }))
  const before = seen.map((n) => n && n.note)
  refreshed()
  await new Promise((ok) => setTimeout(ok, 0))
  return { before, after: seen.map((n) => n && n.note) }
}

// окно закрыли, пока шло сохранение, а запрос упал: текст не пропадает молча. Черновик возвращается
// (правку открыли заново с новым черновиком - его не трогаем), ошибка всплывает сообщением
const lostSave = async (reopen: boolean) => {
  const lost: string[] = []
  const s = noteDraftStore(() => {}, () => {}, (e) => lost.push((e as Error).message))
  let fail = () => {}
  s.set({ ...openNoteDraft('Old note'), text: 'Will fail' })
  const p = s.save('Will fail', () => new Promise<SavedNote>((_, no) => { fail = () => no(new Error('synthetic note failure')) }))
  s.set(NO_NOTE_DRAFT)
  if (reopen) s.set({ ...openNoteDraft('Old note'), text: 'New draft' })
  fail()
  const res = await p.then(() => 'ok', () => 'err')
  const d = s.latest()
  return { res, lost, draft: { editing: d.editing, text: d.text, saving: d.saving, unsaved: noteUnsaved(d) } }
}

// Две вкладки правят одну заметку: запись идет с временем заметки на момент открытия правки, панель
// отвечает 409 с нынешней. Черновик остается, рядом та заметка; "Перезаписать своим текстом" -
// повтор с ее временем, "Оставить эту" - правка закрывается, карточка показывает ту заметку
const theirs: SavedNote = { note: 'Colleague note', note_by: 'colleague', note_at: at(7) }
const conflict409 = (n: SavedNote) => new ApiError('Заметку за это время изменили в другом месте', 409, [], 'PUT', { detail: 'x', ...n })
const conflicts = async () => {
  const parsed = {
    note: noteConflict(conflict409(theirs)),
    cleared: noteConflict(conflict409({ note: '', note_by: '', note_at: null })),
    // 409 "Сеанс изменился" и прочие отказы - не про заметку
    session: noteConflict(new ApiError('Сеанс изменился. Повторите действие.', 409, [], 'PUT')),
    other: noteConflict(new ApiError('Ошибка HTTP 500', 500, [], 'PUT', null)),
    plain: noteConflict(new Error('x')),
  }
  let refreshes = 0
  const wrapped = noteChanged(conflict409(theirs), () => { refreshes++ })
  const passed = new ApiError('Ошибка HTTP 500', 500)
  const wrap = {
    changed: wrapped instanceof NoteChanged && wrapped instanceof ApiError && wrapped.status === 409,
    refreshes,
    other: noteChanged(passed, () => { refreshes++ }) === passed && refreshes === 1,
  }

  const seen: (SavedNote | null)[] = []
  const s = noteDraftStore(() => {}, (n) => seen.push(n))
  const sent: (string | null | undefined)[] = []
  let refreshed = () => {}
  const list = new Promise<void>((ok) => { refreshed = ok })
  let fail = true
  const put = async (text: string, expectedAt?: string | null) => {
    sent.push(expectedAt)
    if (fail) throw new NoteChanged(conflict409(theirs), theirs, list)
    return { note: text, note_by: 'me', note_at: at(9) }
  }
  s.set({ ...openNoteDraft('Old note', at(1)), text: 'Mine' })
  const res = await s.save('Mine', put).then(() => 'ok', (e) => (e instanceof NoteChanged ? 'changed' : 'err'))
  const d = s.latest()
  const after = { editing: d.editing, text: d.text, saving: d.saving, unsaved: noteUnsaved(d), conflict: d.conflict?.note ?? null, baseAt: d.baseAt }
  // до перечитывания списка карточка показывает ту заметку, после - список
  const shownBefore = seen.map((n) => n && n.note)
  refreshed()
  await new Promise((ok) => setTimeout(ok, 0))
  const shownAfter = seen.map((n) => n && n.note)
  // перезаписать своим текстом: исходная - та заметка, повтор с ее временем
  const next = overwriteNoteDraft(s.latest())
  s.set(next)
  fail = false
  const res2 = await s.save(next.text, put).then(() => 'ok', () => 'err')
  // правка, открытая без известного времени (старые данные), пишет без условия
  const t = noteDraftStore(() => {})
  t.set({ ...openNoteDraft('x'), text: 'y' })
  await t.save('y', put)
  // открыли, когда заметки не было: условие "заметки нет" (null), а не "без условия"
  t.set({ ...openNoteDraft('', null), text: 'z' })
  await t.save('z', put)
  // правку закрыли, пока шел запрос, а заметку изменили: черновик с выбором ждет следующего открытия
  const lost: string[] = []
  const u = noteDraftStore(() => {}, () => {}, (e) => lost.push(e instanceof NoteChanged ? 'changed' : 'err'))
  fail = true
  u.set({ ...openNoteDraft('Old note', at(1)), text: 'Closed' })
  const p = u.save('Closed', put)
  u.set(NO_NOTE_DRAFT)
  await p.catch(() => {})
  const ud = u.latest()
  return {
    parsed, wrap, res, after, shownBefore, shownAfter,
    overwrite: { base: next.base, baseAt: next.baseAt ?? null, conflict: next.conflict ?? null },
    res2, closedAfter: s.latest() === NO_NOTE_DRAFT, sent: sent.map((x) => (x === undefined ? 'none' : x)),
    lost, lostDraft: { editing: ud.editing, text: ud.text, conflict: ud.conflict?.note ?? null },
  }
}

// "Сохранить" окна правки: настройки записаны, черновик заметки уходит следом. Условие записи -
// заметка из ответа настроек (fresh.note_at), так закрыто окно между PATCH и PUT; заметку изменили
// и после него - 409, черновик остается с выбором и пометкой afterSettings (окно пишет об этом,
// пока выбор не сделан)
const withSettings = async () => {
  const run = async (draft: NoteDraft, fresh: SavedNote, opts: { replace?: boolean; conflict?: boolean } = {}) => {
    const s = noteDraftStore(() => {})
    const sent: (string | null | undefined)[] = []
    const asked: string[] = []
    s.set(draft)
    const put = async (text: string, expectedAt?: string | null) => {
      sent.push(expectedAt)
      if (opts.conflict) throw new NoteChanged(conflict409(theirs), theirs)
      return { note: text, note_by: 'me', note_at: at(9) }
    }
    const res = await saveNoteWithSettings(s, fresh, put, (n) => { asked.push(n); return !!opts.replace })
      .catch((e) => (e instanceof NoteChanged ? 'changed' : 'err'))
    const d = s.latest()
    return {
      res, asked, sent: sent.map((x) => (x === undefined ? 'none' : x)),
      draft: { editing: d.editing, text: d.text, conflict: d.conflict?.note ?? null, afterSettings: !!d.afterSettings, kept: !!d.kept },
      store: s,
    }
  }
  const typedAt = (base: string, text: string, baseAt: string | null) => ({ ...openNoteDraft(base, baseAt), text })
  const plain = (r: Awaited<ReturnType<typeof run>>) => ({ res: r.res, asked: r.asked, sent: r.sent, draft: r.draft })
  // ответ настроек несет ту же заметку, что при открытии, но время уже из ответа
  const send = await run(typedAt('old', 'new', at(1)), { note: 'old', note_at: at(3) })
  // без времени в ответе - время при открытии
  const sendNoTime = await run(typedAt('old', 'new', at(1)), { note: 'old' })
  const untouched = await run(openNoteDraft('old', at(1)), { note: 'colleague', note_at: at(4) })
  const kept = await run(typedAt('old', 'new', at(1)), { note: 'colleague', note_at: at(4) })
  const replaced = await run(typedAt('old', 'new', at(1)), { note: 'colleague', note_at: at(4) }, { replace: true })
  const changed = await run(typedAt('old', 'new', at(1)), { note: 'old', note_at: at(3) }, { conflict: true })
  // выбор сделан любым способом - пометки "настройки сохранены, выберите" больше нет
  const over = overwriteNoteDraft(changed.store.latest())
  changed.store.set(over)
  const overSaving = changed.store.save(over.text, async (text) => ({ note: text, note_at: at(9) }))
  const whileOverwriting = !!changed.store.latest().afterSettings
  await overSaving
  // заменять не стали (kept): пометка живет с черновиком и снимается, когда он ушел кнопкой заметки
  const keptStore = kept.store
  const keptSaving = keptStore.save('new', async (text) => ({ note: text, note_at: at(9) }))
  const keptWhileSaving = !!keptStore.latest().kept
  await keptSaving
  // новое "Сохранить" окна: пометка снята, текст черновика тот же; черновик без пометки не трогается
  const again = await run(typedAt('old', 'new', at(1)), { note: 'colleague', note_at: at(4) })
  const beforeDrop = again.store.latest()
  dropKept(again.store)
  const dropped = again.store.latest()
  const plainDraft = openNoteDraft('x', at(1))
  const plainStore = noteDraftStore(() => {})
  plainStore.set(plainDraft)
  dropKept(plainStore)
  return {
    send: plain(send), sendNoTime: plain(sendNoTime), untouched: plain(untouched), kept: plain(kept),
    replaced: plain(replaced), changed: plain(changed),
    afterOverwrite: { afterSettings: !!over.afterSettings, whileOverwriting, closed: changed.store.latest() === NO_NOTE_DRAFT },
    keptThenSave: { keptWhileSaving, closed: keptStore.latest() === NO_NOTE_DRAFT },
    dropKept: { before: !!beforeDrop.kept, after: !!dropped.kept, text: dropped.text, editing: dropped.editing,
                untouched: plainStore.latest() === plainDraft },
  }
}

// Окно правки сервера осталось открытым после записи настроек (заметка, отказ ретранслятора или GRE):
// эталоны и снимок "сохранено" сдвигаются на записанное, и повторное "Сохранить" шлет ровно разницу
// с ним. Мьюты сервера окно читает заново перед каждой записью, где их меняли
const serverEdit = () => {
  const listed0 = { alert_mutes: ['a'], skip_kervax_updates: false, access_ip: null, relay_enabled: false, relay_port: 0, gre_enabled: false }
  const form0: ServerEditForm = {
    name: 'srv', group_name: '', agent_ip: '', access_ip: '', agent_source_ips: '', cpu_alert_percent: 90,
    mem_alert_percent: 90, disk_alert_percent: 90, disk_warn_percent: 80, disk_crit_percent: 95, disk_autofix: false,
    temp_alert_c: 0, conntrack_alert_percent: 0, db_conn_alert_percent: 0, web_5xx_alert_percent: 0.05,
    kube_expiry_warn_days: '', disk_temp_alert_c: 0, alert_mutes: ['a'], offline_after_seconds: 120, alert_sustain_min: 15,
    relay_enabled: false, relay_port: 0, gre_enabled: false, skip_kervax_updates: false, alert_mode: 'prod',
  }
  type Saved = { base: ServerEditBase; form: ServerEditForm }
  // запись, как ее делает ServerDetail.submitEdit: PATCH, затем ретранслятор и GRE, каждый прошедший
  // запрос сдвигает эталон и записанную форму; отказ - дальше не идет
  const save = (w: Saved, form: ServerEditForm, listedMutes: string[], fail?: 'relay' | 'gre') => {
    const send = serverEditSend(form, w.base, listedMutes, true)
    const step = (cur: Saved, k: 'patch' | 'relay' | 'gre'): Saved =>
      ({ base: savedBase(cur.base, form, send, k), form: savedForm(cur.form, form, send, k) })
    let cur = step(w, 'patch')
    if (send.relay) {
      if (fail === 'relay') return { send, saved: cur }
      cur = step(cur, 'relay')
    }
    if (send.gre !== null) {
      if (fail === 'gre') return { send, saved: cur }
      cur = step(cur, 'gre')
    }
    return { send, saved: cur }
  }
  // "Есть несохраненные изменения": форма против записанной (снимок окна)
  const dirty = (w: Saved, form: ServerEditForm) => JSON.stringify(form) !== JSON.stringify(w.form)
  const open: Saved = { base: serverEditBase(listed0), form: form0 }
  // 1: включили "пропуск обновлений", ретранслятор, GRE, адрес, мьют b и сняли a - записано
  const f1: ServerEditForm = { ...form0, skip_kervax_updates: true, relay_enabled: true, gre_enabled: true,
    access_ip: ' 203.0.113.5 ', alert_mutes: ['b'] }
  const first = save(open, f1, ['a', 'x'])
  // 2: откатили все обратно
  const undone = save(first.saved, form0, ['b', 'x'])
  const second = undone.send
  // снятый здесь b заглушил другой, окно все еще открыто: своя новая правка его не снимает
  const theirs = save(undone.saved, { ...form0, alert_mutes: ['a', 'c'] }, ['a', 'x', 'b']).send.alert_mutes
  // без сдвига эталона (как было): откат сравнивался с открытием и не уходил
  const unshifted = serverEditSend(form0, open.base, ['a', 'x'], true)
  // 3: повторное "Сохранить" без правок шлет только PATCH той же формы
  const same = save(first.saved, f1, ['b', 'x']).send
  // 4: ретранслятор отказал: PATCH записан, ретранслятор и GRE (до него не дошло) - нет
  const failed = save(open, f1, ['a', 'x'], 'relay')
  const retry = save(failed.saved, f1, ['b', 'x']).send
  // и от всего отказались: откат записанного PATCH - правка, кнопка активна, уходит
  const failedRollback = save(failed.saved, form0, ['b', 'x']).send
  // 5: GRE отказал после ретранслятора: повтор шлет только GRE
  const greFailed = save(open, f1, ['a', 'x'], 'gre')
  const greRetry = save(greFailed.saved, f1, ['b', 'x']).send
  const portOnly = save(first.saved, { ...f1, relay_port: 9000 }, ['b', 'x']).send
  // 6: стерли порт (NaN): уходит 0 один раз, следующее "Сохранить" ретранслятор не шлет
  const on9000 = save(open, { ...f1, relay_port: 9000 }, ['a', 'x']).saved
  const portCleared = save(on9000, { ...f1, relay_port: NaN }, ['b', 'x'])
  const portClearedAgain = save(portCleared.saved, { ...f1, relay_port: NaN, cpu_alert_percent: 80 }, ['b', 'x']).send
  return {
    first: first.send, second, theirs, unshifted, same, retry, failedRollback, greRetry, portOnly,
    failedBase: failed.saved.base,
    portCleared: portCleared.send.relay, portClearedAgain: portClearedAgain.relay,
    dirty: {
      saved: dirty(first.saved, f1), rollback: dirty(first.saved, form0),
      relayFailed: dirty(failed.saved, f1), relayFailedRollback: dirty(failed.saved, form0),
      relayFailedOff: dirty(failed.saved, { ...f1, relay_enabled: false, gre_enabled: false }),
      greFailed: dirty(greFailed.saved, f1), greFailedOff: dirty(greFailed.saved, { ...f1, gre_enabled: false }),
      portCleared: dirty(portCleared.saved, { ...f1, relay_port: NaN }),
    },
  }
}

console.log(JSON.stringify({
  bulk, traffic, retention, keys, note, onSave, store: await store(), shown, ownSave: await ownSave(), reopened: await reopened(),
  ownUntilRefresh: await ownUntilRefresh(), lostClosed: await lostSave(false), lostReopened: await lostSave(true),
  conflicts: await conflicts(), withSettings: await withSettings(), serverEdit: serverEdit(),
}))
