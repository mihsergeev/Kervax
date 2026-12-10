import { useState } from 'react'
import { ApiError } from './api'
import { tr } from './i18n'
import { toastError } from './toast'

// Черновик заметки живет в карточке, а не в NoteBar: NoteBar стоит в разделе "Заметка" окна
// правки и пропадает с переходом в другой раздел, а окно при закрытии (кнопкой, Отменой, Esc)
// должно знать про недописанное и спросить.
// base - текст заметки на момент открытия правки: с ним, а не с заметкой из опроса сравнивается
// черновик. Иначе заметка, измененная за это время в другом месте, делала бы нетронутый черновик
// "несохраненным", и "Сохранить" окна молча вернул бы старый текст.
// baseAt - note_at этой заметки (null - ее не было): уходит с записью, и панель не затирает заметку,
// которую за это время изменили в другом месте, а отвечает 409 с нынешней. Она ложится в conflict,
// черновик остается, NoteBar дает выбрать: взять ту заметку или перезаписать своей.
// undefined - время неизвестно, запись без условия.
// afterSettings - 409 пришел при "Сохранить" окна правки: окно пишет, что настройки сохранены, а
// заметку надо выбрать, пока выбор не сделан (любой новый черновик эту пометку не несет)
// kept - "Сохранить" окна записал настройки, а заменять заметку, измененную в другом месте, не стали:
// окно пишет, что текст не сохранен, пока черновик не закрыт или не ушел кнопкой заметки
export type NoteDraft = {
  editing: boolean
  text: string
  base: string
  baseAt?: string | null
  saving: boolean
  conflict?: SavedNote
  afterSettings?: boolean
  kept?: boolean
}
export const NO_NOTE_DRAFT: NoteDraft = { editing: false, text: '', base: '', saving: false }
export const openNoteDraft = (note?: string, at?: string | null): NoteDraft => {
  const text = (note || '').trim()
  return { editing: true, text, base: text, baseAt: at, saving: false }
}
// есть что терять: правка открыта и текст отличается от исходного. Пока текст сохраняется, терять
// нечего: он уже ушел на сервер, закрытие окна не спрашивает
export const noteUnsaved = (d: NoteDraft): boolean => d.editing && !d.saving && d.text.trim() !== d.base.trim()

// "Сохранить" окна правки записал настройки, что делать с черновиком заметки:
// none - нечего сохранять, send - отправить, stale - заметку за это время изменили в другом месте
// (saved - заметка из ответа на сохранение настроек), молча затирать ее нельзя
export function noteOnSave(d: NoteDraft, saved?: string): 'none' | 'send' | 'stale' {
  if (!noteUnsaved(d)) return 'none'
  const now = (saved || '').trim()
  if (now === d.text.trim()) return 'none'
  return now === d.base.trim() ? 'send' : 'stale'
}

// заметка, как ее отдает панель: в объекте сервера или монитора и в ответе на ее сохранение
export type SavedNote = { note?: string; note_by?: string; note_at?: string | null }

// Что показать в карточке: свою только что сохраненную заметку, пока опрос списка не принес ее же
// или более новую (обзор большого парка перечитывается десятки секунд). Иначе карточка показывала бы
// старый текст, правка открывалась бы с ним, и "Сохранить" окна принимал свою же заметку за чужую.
// Свою заметку хранилище держит только до первого перечитывания списка после записи (save, refreshed):
// время у пустой заметки null, и по одному сравнению она залипала бы, когда заметку потом поменяли
export function shownNote(listed: SavedNote, saved: SavedNote | null): SavedNote {
  if (!saved) return listed
  const a = Date.parse(listed.note_at || '')
  const b = Date.parse(saved.note_at || '')
  const fresh = Number.isFinite(a) && Number.isFinite(b) ? a >= b : (listed.note || '').trim() === (saved.note || '').trim()
  return fresh ? listed : saved
}

export type NotePut = SavedNote & { refreshed?: Promise<unknown> }

// Отказ записи: заметку изменили с открытия правки (409, в ответе нынешняя). refreshed - перечитывание
// списка, начатое после отказа: до него карточка показывает ту заметку, а не старую из опроса
export class NoteChanged extends ApiError {
  current: SavedNote
  refreshed?: Promise<unknown>

  constructor(e: ApiError, current: SavedNote, refreshed?: Promise<unknown>) {
    super(e.message, e.status, e.fields, e.method, e.body)
    this.current = current
    this.refreshed = refreshed
  }
}

// нынешняя заметка из 409 записи заметки; другой отказ (в том числе 409 "Сеанс изменился") - null
export function noteConflict(e: unknown): SavedNote | null {
  if (e instanceof NoteChanged) return e.current
  if (!(e instanceof ApiError) || e.status !== 409) return null
  const b = e.body
  if (!b || typeof b !== 'object' || !('note_at' in b)) return null
  const r = b as { note?: unknown; note_by?: unknown; note_at?: unknown }
  return {
    note: typeof r.note === 'string' ? r.note : '',
    note_by: typeof r.note_by === 'string' ? r.note_by : '',
    note_at: typeof r.note_at === 'string' ? r.note_at : null,
  }
}

// для put карточки: 409 о заметке - NoteChanged с перечитыванием списка, остальное как есть
export function noteChanged(e: unknown, refresh: () => unknown): unknown {
  if (!(e instanceof ApiError) || e instanceof NoteChanged) return e
  const current = noteConflict(e)
  return current ? new NoteChanged(e, current, Promise.resolve(refresh())) : e
}

export type NotePutFn = (text: string, expectedAt?: string | null) => Promise<NotePut | void>

export type NoteDraftStore = {
  set: (d: NoteDraft) => void
  // черновик сейчас, а не на момент отрисовки: сохранение настроек читает его после своего запроса
  latest: () => NoteDraft
  // одно сохранение заметки за раз, и кнопкой NoteBar, и вместе с настройками: пока идет, поле
  // только для чтения (saving), после успеха правка закрыта, после ошибки черновик остается.
  // put возвращает сохраненную заметку (ответ панели) и перечитывание списка, начатое после записи.
  // expectedAt - baseAt черновика: put шлет его панели, заметку изменили - бросает 409 (NoteChanged)
  save: (text: string, put: NotePutFn) => Promise<void>
  // дождаться сохранения, которое уже идет (ошибку покажет тот, кто его начал)
  settle: () => Promise<void>
}

export function noteDraftStore(
  apply: (d: NoteDraft) => void,
  onSaved: (n: SavedNote | null) => void = () => {},
  onLost: (e: unknown) => void = () => {},
): NoteDraftStore {
  let cur = NO_NOTE_DRAFT
  let flight: Promise<void> | null = null
  let own: SavedNote | null = null
  const set = (d: NoteDraft) => {
    cur = d
    apply(d)
  }
  // заметку, которую панель только что отдала (свою сохраненную или ту, что пришла с 409), карточка
  // показывает до перечитывания списка
  const show = (n: SavedNote, refreshed?: Promise<unknown>) => {
    own = n
    onSaved(n)
    if (refreshed)
      void refreshed.catch(() => {}).then(() => {
        if (own !== n) return
        own = null
        onSaved(null)
      })
  }
  const save = (text: string, put: NotePutFn) => {
    const run = async () => {
      const mine: NoteDraft = { ...cur, saving: true, conflict: undefined, afterSettings: undefined, kept: undefined }
      set(mine)
      let res: NotePut | void
      try {
        res = await put(text, mine.baseAt)
      } catch (e) {
        // заметку изменили с открытия правки: черновик остается, рядом с ним нынешняя заметка
        const theirs = noteConflict(e)
        const back: NoteDraft = theirs ? { ...mine, saving: false, conflict: theirs } : { ...mine, saving: false }
        if (theirs && e instanceof NoteChanged && e.refreshed) show(theirs, e.refreshed)
        if (cur === mine) set(back)
        else {
          // правку закрыли, пока шел запрос (закрытие не спрашивало: текст уже ушел). NoteBar, который
          // показал бы ошибку, ушел с экрана: черновик возвращается и найдется при следующем открытии
          // правки, если на его месте нет нового, а ошибка всплывает сообщением
          if (!cur.editing) set(back)
          onLost(e)
        }
        throw e
      }
      const known = !!res && typeof res === 'object'
      const saved: SavedNote = res && typeof res === 'object' ? { note: res.note ?? text, note_by: res.note_by, note_at: res.note_at } : { note: text }
      show(saved, res ? res.refreshed : undefined)
      // черновик сбрасываем, только если он все тот же: окно могли закрыть, пока шел запрос, и
      // открыть правку заново - новый текст не пропадает. Открыли ее с того же текста, что и
      // сохраняемый черновик: исходным для нее теперь стала сохраненная заметка, а не чужая правка
      if (cur === mine) set(NO_NOTE_DRAFT)
      else if (cur.editing && !cur.saving && cur.base.trim() === mine.base.trim())
        set({ ...cur, base: (saved.note || '').trim(), baseAt: known ? saved.note_at : undefined })
    }
    const p = run()
    flight = p
    void p.catch(() => {}).finally(() => {
      if (flight === p) flight = null
    })
    return p
  }
  const settle = async () => {
    await flight?.catch(() => {})
  }
  return { set, latest: () => cur, save, settle }
}

// "Перезаписать своей" после 409: исходной для черновика становится заметка из ответа, и запись
// повторяется с ее временем. Ее успели изменить еще раз - снова 409 с новой
export function overwriteNoteDraft(d: NoteDraft): NoteDraft {
  if (!d.conflict) return d
  return { ...d, base: (d.conflict.note || '').trim(), baseAt: d.conflict.note_at ?? null, conflict: undefined, afterSettings: undefined }
}

// "Сохранить" окна правки начинается заново: прежнее "ваш текст не сохранен" (kept) больше не про
// этот запрос. Ошибку настроек окно покажет свою, отказ заменить заметку снова поставит пометку
export function dropKept(s: NoteDraftStore): void {
  const d = s.latest()
  if (d.kept) s.set({ ...d, kept: undefined })
}

// "Сохранить" окна правки записал настройки (fresh - их ответ, в нем заметка), что с черновиком:
// none - сохранять нечего, kept - заметку за это время изменили в другом месте, а заменять ее не
// стали (replace спрашивает), saved - черновик записан. Ошибку записи бросает дальше: при 409
// черновик остается с выбором в заметке и пометкой afterSettings
export async function saveNoteWithSettings(
  s: NoteDraftStore,
  fresh: SavedNote,
  put: NotePutFn,
  replace: (note: string) => boolean,
): Promise<'none' | 'kept' | 'saved'> {
  // черновик нынешний (могли допечатать, пока шел запрос настроек), сохранение кнопкой заметки -
  // дожидаемся, а не шлем второй раз
  await s.settle()
  const d = s.latest()
  const act = noteOnSave(d, fresh.note)
  if (act === 'none') return 'none'
  if (act === 'stale' && !replace(fresh.note || '')) {
    s.set({ ...d, kept: true })
    return 'kept'
  }
  // условие записи - заметка из ответа настроек: изменили ее после него (окно PATCH -> PUT) - 409
  if (fresh.note_at !== undefined) s.set({ ...d, base: (fresh.note || '').trim(), baseAt: fresh.note_at })
  try {
    await s.save(d.text.trim(), put)
  } catch (e) {
    const cur = s.latest()
    if (e instanceof NoteChanged && cur.conflict) s.set({ ...cur, afterSettings: true })
    throw e
  }
  return 'saved'
}

export function useNoteDraft(): NoteDraftStore & { draft: NoteDraft; shown: (listed: SavedNote) => SavedNote } {
  const [draft, setDraft] = useState<NoteDraft>(NO_NOTE_DRAFT)
  const [saved, setSaved] = useState<SavedNote | null>(null)
  const [store] = useState(() =>
    noteDraftStore(setDraft, setSaved, (e) => {
      if (e instanceof ApiError && e.status === 401) return
      toastError(tr('Заметка не сохранена: {error}', { error: e instanceof Error ? e.message : String(e) }))
    }),
  )
  return { draft, ...store, shown: (listed) => shownNote(listed, saved) }
}
