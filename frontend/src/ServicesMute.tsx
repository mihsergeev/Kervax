import { useState } from 'react'
import { muteServerServices, type Server } from './api'
import { uiLocale, useI18n } from './i18n'
import { srvServicesMuted } from './serverUtils'
import { toastError } from './toast'

// Сервисные алерты сервера молчат (backend app/alert_category.py): поды, контейнеры, юниты, очереди,
// базы, 5xx и логи не шлются, devops-алерты (недоступность, CPU, память, диски, бэкапы) - как обычно.
// Стоит - до какого времени, кто включил и "Вернуть"; не стоит - выбор срока (только на "Алертах",
// compact - на сводке, где видно только стоящую)
export function ServicesMuteBar({ server, canEdit, onChanged, compact = false }: {
  server: Server
  canEdit: boolean
  onChanged: () => void
  compact?: boolean
}) {
  const { t } = useI18n()
  const [busy, setBusy] = useState(false)
  const m = srvServicesMuted(server)
  if (!m && (compact || !canEdit)) return null
  const set = async (hours: number, forever = false) => {
    setBusy(true)
    try {
      await muteServerServices(server.id, hours, forever)
      onChanged()
    } catch (e) {
      toastError(e)
    } finally {
      setBusy(false)
    }
  }
  const fmt = (u: string) =>
    new Date(u).toLocaleString(uiLocale(), { day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit' })
  const note = t('Молчат поды, контейнеры, юниты, очереди, базы, 5xx и ошибки в логах. Недоступность, CPU, память, диски и бэкапы алертят как обычно')
  if (m) {
    return (
      <div className="snooze-bar">
        <div className="snooze-row">
          <span className="snooze-on" title={m.at ? new Date(m.at).toLocaleString(uiLocale()) : undefined}>
            🔕 {t('Сервисные алерты молчат')} {m.until ? t('до {t}', { t: fmt(m.until) }) : t('бессрочно')}
            {m.by ? ` · ${t('включил {who}', { who: m.by })}` : ''}
          </span>
          {canEdit && (
            <button className="ghost" disabled={busy} onClick={() => set(0)}>
              {t('Вернуть сервисные алерты')}
            </button>
          )}
        </div>
        <div className="muted small">{note}</div>
      </div>
    )
  }
  return (
    <div className="snooze-bar">
      <div className="snooze-row">
        <span className="muted small">🔕 {t('Сервисные алерты молчат:')}</span>
        {[{ h: 1, l: t('1 час') }, { h: 24, l: t('1 день') }, { h: 24 * 7, l: t('1 неделя') }].map(({ h, l }) => (
          <button key={h} className="ghost" disabled={busy} onClick={() => set(h)}>
            {l}
          </button>
        ))}
        <button className="ghost" disabled={busy} onClick={() => set(0, true)}>
          {t('бессрочно')}
        </button>
      </div>
      <div className="muted small">{note}</div>
    </div>
  )
}
