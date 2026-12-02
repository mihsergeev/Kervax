import { useLayoutEffect, useRef } from 'react'
import { useAuth } from './auth'
import { trapTab } from './HomeIssueDetail'
import { useDomainSuggestionsEnabled } from './domainDiscovery'
import type { HomeView } from './homeView'
import { useI18n, type Lang } from './i18n'
import { useEscape } from './useEscape'

export type PanelWidth = 'narrow' | 'medium' | 'wide'
export type Theme = 'dark' | 'light'

type Props = {
  onClose: () => void
  homeView: HomeView
  onHomeView: (view: HomeView) => void
  panelWidth: PanelWidth
  onWidth: (width: PanelWidth) => void
  theme: Theme
  onTheme: (theme: Theme) => void
}

const VIEWS: { value: HomeView; label: string; hint: string }[] = [
  { value: 'command', label: 'Командный центр', hint: 'Разделы плитками сверху, ниже критичные, предупреждения и то, что ждет разбора' },
  { value: 'map', label: 'Карта парка', hint: 'Все серверы и сайты на одной карте, цвет - худшая проблема объекта' },
  { value: 'inbox', label: 'Инбокс разбора', hint: 'Полный список с выбором строк, массовыми действиями и клавишами' },
]

// Личные настройки интерфейса: вид главной, ширина, тема, язык, подсказки доменов. Все применяется
// сразу и хранится в браузере (localStorage), как раньше в меню. Окно видно всем ролям
export function UiSettingsModal({ onClose, homeView, onHomeView, panelWidth, onWidth, theme, onTheme }: Props) {
  const { t, lang, setLang } = useI18n()
  const { isViewer, sections, username } = useAuth()
  const [domains, setDomains] = useDomainSuggestionsEnabled(username)
  // подсказки доменов показываются на главной только тем, кто может добавить сайт
  const showDomains = !isViewer && (sections.length === 0 || sections.includes('sites'))
  useEscape(onClose)
  // фокус сразу внутрь окна - на выбранный вид главной; Tab не уходит наружу. Вернуть фокус на ⚙ -
  // забота onClose (кнопка, открывшая окно, - пункт меню, его уже нет)
  const box = useRef<HTMLDivElement>(null)
  useLayoutEffect(() => {
    box.current?.querySelector<HTMLElement>('input[name="ui-home-view"]:checked')?.focus()
  }, [])

  const seg = <T extends string>(name: string, value: T, options: { value: T; label: string }[], on: (v: T) => void) => (
    <div className="ui-set-seg">
      {options.map((option) => (
        <label key={option.value} className="ui-set-chip" data-on={value === option.value || undefined}>
          <input type="radio" name={name} value={option.value} checked={value === option.value}
            onChange={() => on(option.value)} />
          {option.label}
        </label>
      ))}
    </div>
  )

  return (
    <div className="modal-backdrop" onClick={onClose}>
      <div ref={box} className="card modal ui-set-modal" role="dialog" aria-modal="true" aria-labelledby="ui-set-title"
        onClick={(e) => e.stopPropagation()} onKeyDown={(e) => trapTab(e, box.current)}>
        <div className="al-head">
          <h3 id="ui-set-title">{t('Настройки интерфейса')}</h3>
          <button type="button" className="ghost icon-btn ui-set-close" onClick={onClose}
            title={t('Закрыть')} aria-label={t('Закрыть')}>✕</button>
        </div>
        <p className="muted small ui-set-lead">{t('Применяется сразу и запоминается в этом браузере')}</p>

        <fieldset className="ui-set-group">
          <legend>{t('Вид главной')}</legend>
          <div className="ui-set-views">
            {VIEWS.map((view) => (
              <label key={view.value} className="ui-set-view" data-on={homeView === view.value || undefined}>
                <input type="radio" name="ui-home-view" value={view.value} checked={homeView === view.value}
                  onChange={() => onHomeView(view.value)} />
                <span>
                  <b>{t(view.label)}</b>
                  <span className="muted small">{t(view.hint)}</span>
                </span>
              </label>
            ))}
          </div>
        </fieldset>

        <fieldset className="ui-set-group">
          <legend>{t('Ширина панели')}</legend>
          {seg<PanelWidth>('ui-width', panelWidth, [
            { value: 'narrow', label: t('Узкая') },
            { value: 'medium', label: t('Средняя') },
            { value: 'wide', label: t('Широкая') },
          ], onWidth)}
        </fieldset>

        <fieldset className="ui-set-group">
          <legend>{t('Тема')}</legend>
          {seg<Theme>('ui-theme', theme, [
            { value: 'dark', label: t('Темная') },
            { value: 'light', label: t('Светлая') },
          ], onTheme)}
        </fieldset>

        <fieldset className="ui-set-group">
          <legend>{t('Язык')}</legend>
          {seg<Lang>('ui-lang', lang, [
            { value: 'ru', label: 'RU' },
            { value: 'en', label: 'EN' },
          ], setLang)}
        </fieldset>

        {showDomains && (
          <fieldset className="ui-set-group">
            <legend>{t('Подсказки новых доменов на главной')}</legend>
            <label className="ui-set-check">
              <input type="checkbox" checked={domains} onChange={(e) => setDomains(e.target.checked)} />
              <span>
                {t('Показывать домены, которые агенты нашли на серверах, но которых нет в мониторинге')}
              </span>
            </label>
          </fieldset>
        )}
      </div>
    </div>
  )
}
