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
export type NoteDraft = { editing: boolean; text: string; base: string; saving: boolean }
export const NO_NOTE_DRAFT: NoteDraft = { editing: false, text: '', base: '', saving: false }
export const openNoteDraft = (note?: string): NoteDraft => {
  const text = (note || '').trim()
  return { editing: true, text, base: text, saving: false }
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

export type NoteDraftStore = {
  set: (d: NoteDraft) => void
  // черновик сейчас, а не на момент отрисовки: сохранение настроек читает его после своего запроса
  latest: () => NoteDraft
  // одно сохранение заметки за раз, и кнопкой NoteBar, и вместе с настройками: пока идет, поле
  // только для чтения (saving), после успеха правка закрыта, после ошибки черновик остается.
  // put возвращает сохраненную заметку (ответ панели) и перечитывание списка, начатое после записи
  save: (text: string, put: (text: string) => Promise<NotePut | void>) => Promise<void>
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
  const save = (text: string, put: (text: string) => Promise<NotePut | void>) => {
    const run = async () => {
      const mine = { ...cur, saving: true }
      set(mine)
      let res: NotePut | void
      try {
        res = await put(text)
      } catch (e) {
        if (cur === mine) set({ ...mine, saving: false })
        else {
          // правку закрыли, пока шел запрос (закрытие не спрашивало: текст уже ушел). NoteBar, который
          // показал бы ошибку, ушел с экрана: черновик возвращается и найдется при следующем открытии
          // правки, если на его месте нет нового, а ошибка всплывает сообщением
          if (!cur.editing) set({ ...mine, saving: false })
          onLost(e)
        }
        throw e
      }
      const saved: SavedNote = res && typeof res === 'object' ? { note: res.note ?? text, note_by: res.note_by, note_at: res.note_at } : { note: text }
      own = saved
      onSaved(saved)
      if (res && res.refreshed)
        void res.refreshed.catch(() => {}).then(() => {
          if (own !== saved) return
          own = null
          onSaved(null)
        })
      // черновик сбрасываем, только если он все тот же: окно могли закрыть, пока шел запрос, и
      // открыть правку заново - новый текст не пропадает. Открыли ее с того же текста, что и
      // сохраняемый черновик: исходным для нее теперь стала сохраненная заметка, а не чужая правка
      if (cur === mine) set(NO_NOTE_DRAFT)
      else if (cur.editing && !cur.saving && cur.base.trim() === mine.base.trim()) set({ ...cur, base: (saved.note || '').trim() })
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
