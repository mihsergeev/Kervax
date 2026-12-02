import { useEffect, useState } from 'react'
import { AdoptSitesModal } from './AdoptSitesModal'
import { discoveredDomains, ignoreDomains, type Discovered } from './api'
import { newDiscoveredDomains, useDomainSuggestionsEnabled } from './domainDiscovery'
import { useI18n } from './i18n'

const REFRESH_MS = 120_000

// Домены, найденные на серверах. Загрузка - на главной (HomePage): счетчик нужен навигации инбокса
// и блоку "За мной", а сам список рисуется только там, где блок виден
// eslint-disable-next-line react-refresh/only-export-components
export function useDomainSuggestions(username: string, on: boolean) {
  // настройка "не показывать" своя у каждой учетки, источник один с окном настроек и разделом "Сайты"
  const [enabled, setEnabled] = useDomainSuggestionsEnabled(username)
  const [found, setFound] = useState<Discovered | null>(null)
  const [revision, setRevision] = useState(0)

  useEffect(() => {
    if (!enabled || !on) return
    let stopped = false
    let pending = false
    const refresh = async () => {
      if (pending || document.hidden) return
      pending = true
      try {
        const result = await discoveredDomains()
        if (!stopped) setFound(result)
      } catch {
        // Discovery is optional. Keep the last successful result.
      } finally {
        pending = false
      }
    }
    void refresh()
    const timer = window.setInterval(refresh, REFRESH_MS)
    document.addEventListener('visibilitychange', refresh)
    return () => {
      stopped = true
      window.clearInterval(timer)
      document.removeEventListener('visibilitychange', refresh)
    }
  }, [enabled, on, revision])

  const updateIgnored = (domains: string[], ignore: boolean) => {
    setFound((prev) => {
      if (!prev) return prev
      const ignored = new Set(prev.ignored)
      for (const domain of domains) {
        if (ignore) ignored.add(domain)
        else ignored.delete(domain)
      }
      return { ...prev, ignored: [...ignored] }
    })
    setRevision((n) => n + 1)
  }
  const disable = () => setEnabled(false)
  const candidates = enabled && on ? newDiscoveredDomains(found) : []
  return { found, candidates, updateIgnored, disable, setFound, reload: () => setRevision((n) => n + 1) }
}

export type DomainSuggestions = ReturnType<typeof useDomainSuggestions>

// Список целиком, без сворачивания: блок на главной сам по себе и есть раскрытый список
export function HomeDomainSuggestions({ state, onAdded, onOpenCheck }: {
  state: DomainSuggestions
  onAdded: () => void
  onOpenCheck: (id: number) => void
}) {
  const { t } = useI18n()
  const [wizard, setWizard] = useState<string | null>(null) // empty string opens the full list
  const [hiding, setHiding] = useState('')
  const [failed, setFailed] = useState(false)
  const { found, candidates, updateIgnored } = state
  if (!found) return null

  const hide = async (domain: string) => {
    setHiding(domain)
    setFailed(false)
    try {
      await ignoreDomains([domain])
      updateIgnored([domain], true)
    } catch {
      setFailed(true)
    } finally {
      setHiding('')
    }
  }

  return (
    <div className="home-domain-suggestions">
      <ul>
        {candidates.map(({ domain }) => (
          <li key={domain}>
            <span className="mono">{domain}</span>
            <div className="home-domain-actions">
              <button type="button" className="ghost small" onClick={() => setWizard(domain)}>{t('Добавить')}</button>
              <button type="button" className="ghost small home-domain-icon-btn" disabled={!!hiding}
                aria-label={t('Не мониторить')}
                title={t('Убрать домен из предложений для всех пользователей панели')}
                onClick={() => void hide(domain)}>
                {hiding === domain ? '…' : (
                  <svg className="sec-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" aria-hidden>
                    <path d="m3 3 18 18M10.6 10.6a2 2 0 0 0 2.8 2.8M9 5.5a11 11 0 0 1 3-.5c5.5 0 9 5 10 7a15 15 0 0 1-3 3.7M6.3 6.3A16 16 0 0 0 2 12c1 2 4.5 7 10 7a10.2 10.2 0 0 0 4.8-1.2" strokeLinecap="round" strokeLinejoin="round" />
                  </svg>
                )}
              </button>
            </div>
          </li>
        ))}
      </ul>
      {failed && <p className="form-error" role="status">{t('Не удалось скрыть домен. Повторите попытку.')}</p>}
      <div className="home-domain-footer">
        <button type="button" className="ghost small"
          title={t('Вернуть подсказки можно в разделе «Сайты»')} onClick={state.disable}>
          {t('Не показывать на главной')}
        </button>
        <button type="button" className="ghost small" onClick={() => setWizard('')}>
          {t('Все домены ({n})', { n: candidates.length })} <span aria-hidden>→</span>
        </button>
      </div>
      {wizard !== null && (
        <AdoptSitesModal
          title={t('Домены, найденные на серверах')}
          items={wizard ? found.domains.filter(({ domain }) => domain === wizard) : found.domains}
          hosts={found.hosts}
          groups={found.groups}
          ignored={found.ignored}
          preselected={wizard}
          onClose={() => setWizard(null)}
          onDone={(hosts, created) => {
            state.setFound((prev) => prev && { ...prev, hosts })
            state.reload()
            if (created > 0) onAdded()
          }}
          onIgnored={updateIgnored}
          onOpenCheck={(id) => {
            setWizard(null)
            onOpenCheck(id)
          }}
        />
      )}
    </div>
  )
}
