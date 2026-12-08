import { useState } from 'react'
import { useI18n } from './i18n'
import { useEscapeHold } from './useEscape'
import { NO_NOTE_DRAFT, noteUnsaved, openNoteDraft, type NoteDraft } from './noteDraft'

// Заметка в карточке сервера или монитора: что известно и кто в курсе ("диск под замену,
// тикет у хостера"). Ее же видно в списке, в "Что сломано" и строкой в алертах.
export function NoteBar({
  note,
  by,
  at,
  canEdit,
  draft,
  onDraft,
  onSave,
}: {
  note?: string
  by?: string
  at?: string | null
  canEdit: boolean
  draft: NoteDraft
  onDraft: (d: NoteDraft) => void
  onSave: (text: string) => Promise<void>
}) {
  const { t } = useI18n()
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState('')
  const text = (note || '').trim()
  const stop = () => onDraft(NO_NOTE_DRAFT)
  // недописанная заметка (до 2000 символов) не пропадает по Esc вместе с окном: Esc сначала
  // спрашивает про нее, окно закрывает следующий
  useEscapeHold(noteUnsaved(draft), () => {
    if (!busy && !draft.saving && window.confirm(t('Закрыть без сохранения? Изменения пропадут.'))) stop()
  })
  // пока заметка сохраняется (здесь или вместе с настройками окна), текст не меняется: допечатанное
  // ушло бы мимо запроса и пропало с закрытием правки
  const locked = busy || draft.saving

  // после успеха правку закрывает сам черновик карточки (noteDraft.ts), и только если за время
  // запроса его не сменили: окно могли закрыть и открыть правку заново
  const save = async (value: string) => {
    setBusy(true)
    setErr('')
    try {
      await onSave(value.trim())
    } catch (e) {
      setErr(String((e as Error).message || e))
    } finally {
      setBusy(false)
    }
  }

  if (draft.editing)
    return (
      <div className="note-bar note-bar-edit">
        <textarea
          rows={3}
          maxLength={2000}
          value={draft.text}
          readOnly={locked}
          autoFocus
          placeholder={t('Что важно знать дежурному: что сломано, кто в курсе, когда починят')}
          onChange={(e) => onDraft({ ...draft, text: e.target.value })}
        />
        <div className="note-bar-actions">
          <button disabled={locked} onClick={() => save(draft.text)}>
            {t('Сохранить')}
          </button>
          <button className="ghost" disabled={locked} onClick={stop}>
            {t('Отмена')}
          </button>
          {text && (
            <button className="ghost" disabled={locked} onClick={() => save('')}>
              {t('Убрать заметку')}
            </button>
          )}
          <span className="muted small">{t('Заметка приходит строкой в алертах')}</span>
        </div>
        {err && <div className="muted small">{err}</div>}
      </div>
    )

  if (!text) {
    if (!canEdit) return null
    return (
      <button
        className="ghost small note-add"
        onClick={() => onDraft(openNoteDraft(''))}
      >
        📝 {t('добавить заметку')}
      </button>
    )
  }

  return (
    <div className="note-bar">
      <span className="note-bar-ic">📝</span>
      <div className="note-bar-body">
        <div className="note-bar-text">{text}</div>
        {(by || at) && (
          <div className="muted small">
            {[by, at ? new Date(at).toLocaleString() : ''].filter(Boolean).join(', ')}
          </div>
        )}
      </div>
      {canEdit && (
        <button
          className="ghost icon-btn"
          title={t('Изменить заметку')} aria-label={t('Изменить заметку')}
          onClick={() => onDraft(openNoteDraft(text))}
        >
          ✎
        </button>
      )}
    </div>
  )
}
