import { useState } from 'react'

// Черновик заметки живет в карточке, а не в NoteBar: NoteBar стоит в разделе "Заметка" окна
// правки и пропадает с переходом в другой раздел, а окно при закрытии (кнопкой, Отменой, Esc)
// должно знать про недописанное и спросить
export type NoteDraft = { editing: boolean; text: string }
export const NO_NOTE_DRAFT: NoteDraft = { editing: false, text: '' }
export const useNoteDraft = () => useState<NoteDraft>(NO_NOTE_DRAFT)
// есть что терять: правка открыта и текст отличается от сохраненного
export const noteUnsaved = (d: NoteDraft, note?: string): boolean => d.editing && d.text.trim() !== (note || '').trim()
