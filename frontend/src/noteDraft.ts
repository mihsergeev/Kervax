import { useState } from 'react'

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
// есть что терять: правка открыта и текст отличается от исходного
export const noteUnsaved = (d: NoteDraft): boolean => d.editing && d.text.trim() !== d.base.trim()

// "Сохранить" окна правки записал настройки, что делать с черновиком заметки:
// none - нечего сохранять, send - отправить, stale - заметку за это время изменили в другом месте
// (saved - заметка из ответа на сохранение настроек), молча затирать ее нельзя
export function noteOnSave(d: NoteDraft, saved?: string): 'none' | 'send' | 'stale' {
  if (!noteUnsaved(d)) return 'none'
  const now = (saved || '').trim()
  if (now === d.text.trim()) return 'none'
  return now === d.base.trim() ? 'send' : 'stale'
}

export type NoteDraftStore = {
  set: (d: NoteDraft) => void
  // черновик сейчас, а не на момент отрисовки: сохранение настроек читает его после своего запроса
  latest: () => NoteDraft
  // одно сохранение заметки за раз, и кнопкой NoteBar, и вместе с настройками: пока идет, поле
  // только для чтения (saving), после успеха правка закрыта, после ошибки черновик остается
  save: (text: string, put: (text: string) => Promise<unknown>) => Promise<void>
  // дождаться сохранения, которое уже идет (ошибку покажет тот, кто его начал)
  settle: () => Promise<void>
}

export function noteDraftStore(apply: (d: NoteDraft) => void): NoteDraftStore {
  let cur = NO_NOTE_DRAFT
  let flight: Promise<void> | null = null
  const set = (d: NoteDraft) => {
    cur = d
    apply(d)
  }
  const save = (text: string, put: (text: string) => Promise<unknown>) => {
    const run = async () => {
      set({ ...cur, saving: true })
      try {
        await put(text)
      } catch (e) {
        set({ ...cur, saving: false })
        throw e
      }
      set(NO_NOTE_DRAFT)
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

export function useNoteDraft(): NoteDraftStore & { draft: NoteDraft } {
  const [draft, setDraft] = useState<NoteDraft>(NO_NOTE_DRAFT)
  const [store] = useState(() => noteDraftStore(setDraft))
  return { draft, ...store }
}
