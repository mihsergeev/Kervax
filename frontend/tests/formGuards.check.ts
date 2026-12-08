// Проверка полей форм: массовая правка мониторов и лимит трафика не отправляют мусор, уменьшение
// срока хранения называет каждую группу, Enter на вложенном чипе не открывает строку. Гоняет
// backend/tests/test_ui_forms_front.py (сборка rolldown + node), печатает JSON
import type { KeyboardEvent } from 'react'
import { badNum } from '../src/checkUtils'
import { activateHomeRow } from '../src/homeKeyboard'
import { NO_NOTE_DRAFT, noteDraftStore, noteOnSave, noteUnsaved, openNoteDraft, shownNote, type NoteDraft, type SavedNote } from '../src/noteDraft'
import { retentionCuts } from '../src/retentionCut'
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

console.log(JSON.stringify({
  bulk, traffic, retention, keys, note, onSave, store: await store(), shown, ownSave: await ownSave(), reopened: await reopened(),
  ownUntilRefresh: await ownUntilRefresh(), lostClosed: await lostSave(false), lostReopened: await lostSave(true),
}))
