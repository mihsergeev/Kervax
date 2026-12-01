import { useCallback, useId, useLayoutEffect, useRef, useState, type ReactNode } from 'react'
import { CountryFlag } from './CountryFlag'
import { useI18n } from './i18n'
import type { TallyTile } from './serverUtils'

const QUEUE_LIMIT = 5

export type QueueSeverity = 'all' | 'critical' | 'warnings'

export type QueueIssue = {
  icon: string
  title: string
  name?: string
  country?: string
  age?: string
  context?: ReactNode
  details?: string
  note?: string
  actions?: () => ReactNode
  onOpen?: () => void
}

export type QueueRow = QueueIssue & {
  key: string
  area: TallyTile
  critical: boolean
  sectionLabel: string
  members?: () => ReactNode
  // ключи строк, из которых собрана строка группы: по ним выбор находит ту же проблему после перегруппировки
  ids?: string[]
}

function QueueRows({ rows, selectedKey, inspectorId, onSelect, onCollapse }: {
  rows: QueueRow[]
  selectedKey?: string
  inspectorId: string
  onSelect: (key: string) => void
  onCollapse: (key: string) => void
}) {
  const { t } = useI18n()
  const [expanded, setExpanded] = useState(false)
  const id = useId()
  if (!rows.length) return null
  // A refresh may move the selected issue past the preview. Keep it reachable until the user folds the list.
  const selectedPastPreview = rows.findIndex((row) => row.key === selectedKey) >= QUEUE_LIMIT
  const showAll = expanded || selectedPastPreview
  return (
    <>
      <div id={id} className="home-queue-rows">
        {(showAll ? rows : rows.slice(0, QUEUE_LIMIT)).map((row) => (
          <button key={row.key} type="button" className="home-queue-row"
            data-severity={row.critical ? 'critical' : 'warnings'} aria-controls={inspectorId}
            aria-current={row.key === selectedKey ? true : undefined} onClick={() => onSelect(row.key)}>
            <span className="home-queue-row-icon" aria-hidden="true">{row.icon}</span>
            <span className="home-queue-row-content">
              <strong className="home-queue-row-title" title={row.title}>{row.title}</strong>
              {(row.name || row.context) && <span className="home-queue-row-meta muted">
                {row.country && <><CountryFlag code={row.country} />{' '}</>}
                {row.name}{row.context}
              </span>}
            </span>
            <span className="home-queue-row-end">
              {row.age && <span className="home-queue-row-age muted">{row.age}</span>}
              <span aria-hidden="true">›</span>
            </span>
          </button>
        ))}
      </div>
      {rows.length > QUEUE_LIMIT && (
        <button type="button" className="ghost small home-queue-more" aria-expanded={showAll} aria-controls={id}
          onClick={() => {
            if (showAll && selectedPastPreview) onCollapse(rows[0].key)
            setExpanded(!showAll)
          }}>
          {showAll ? t('свернуть') : t('Показать еще {n}', { n: rows.length - QUEUE_LIMIT })}
        </button>
      )}
    </>
  )
}

// moved - выбранную строку перестроили (одиночная стала группой или наоборот), gone - проблемы больше нет в очереди
type Selection = { key: string; opened: boolean; moved?: boolean; gone?: boolean }
// Последние данные выбранной строки: карточка показывает их, когда проблема пропала при обновлении
type Snapshot = Pick<QueueRow, 'key' | 'icon' | 'title' | 'name' | 'country' | 'age' | 'details' | 'note' | 'sectionLabel'
  | 'critical'> & { ids: string[]; group: boolean }

const issueIds = (row: QueueRow) => row.ids ?? [row.key]
const snapshotOf = (row: QueueRow): Snapshot => ({
  key: row.key, icon: row.icon, title: row.title, name: row.name, country: row.country, age: row.age, details: row.details,
  note: row.note, sectionLabel: row.sectionLabel, critical: row.critical, ids: issueIds(row), group: !!row.members,
})
const sameSnapshot = (a: Snapshot | null, b: Snapshot) => !!a &&
  (Object.keys(b) as (keyof Snapshot)[]).every((k) => k === 'ids' ? a.ids.join('\n') === b.ids.join('\n') : a[k] === b[k])

export function HomeIssueQueue({ rows, criticalRows, warningRows, severity, loading, empty, focusEmpty, expectedGone }: {
  rows: QueueRow[]; criticalRows: QueueRow[]; warningRows: QueueRow[]; severity: QueueSeverity
  loading: boolean; empty: ReactNode; focusEmpty: () => void
  // строку убрал сам пользователь действием из карточки: снимок не нужен, очередь переходит к следующей
  expectedGone: (ids: string[]) => boolean
}) {
  const { t } = useI18n()
  const id = useId()
  // null - пользователь не раскрывал и не сворачивал предупреждения сам
  const [warningsOpen, setWarningsOpen] = useState<boolean | null>(null)
  const [selection, setSelection] = useState<Selection | null>(null)
  const [snap, setSnap] = useState<Snapshot | null>(null)
  const listRef = useRef<HTMLDivElement>(null)
  const inspectorRef = useRef<HTMLElement>(null)
  const closeRef = useRef<HTMLButtonElement>(null)
  const mobileWasOpen = useRef(false)
  const restoreFocus = useRef(false)
  // последний элемент очереди или карточки с фокусом: если обновление его убрало, фокус надо вернуть
  const lastFocus = useRef<Element | null>(null)
  const ordered = severity === 'all' ? criticalRows.concat(warningRows) : rows
  if (!warningRows.length && warningsOpen !== null) setWarningsOpen(null)
  // Без критичных свернутые предупреждения выглядят пустой очередью: раскрываем, пока пользователь не свернул их сам
  if (warningsOpen === null && !loading && !criticalRows.length && warningRows.length) setWarningsOpen(true)
  const visible = severity === 'all' ? criticalRows.concat(warningsOpen ? warningRows : []) : rows
  const found = selection ? ordered.find((row) => row.key === selection.key) : undefined
  const selected = selection?.gone ? undefined : found ?? (selection ? undefined : visible[0])
  const gone = selection?.gone && snap?.key === selection.key ? snap : null
  const mobileOpen = selection?.opened ?? false
  if (selection?.gone) {
    // та же проблема вернулась - снова живая карточка; очередь опустела - снимок больше не нужен
    if (found) setSelection({ key: found.key, opened: selection.opened })
    else if (!ordered.length) setSelection(null)
  } else if (selection && !found) {
    // Выбранная строка пропала при обновлении. Не подменяем ее молча соседней: та же проблема в другой строке
    // (одиночная стала группой или наоборот) выбирается с пометкой, иначе карточка держит последний снимок.
    // Если проблему только что убрал сам пользователь, снимок не нужен - выбор по умолчанию, как раньше.
    const ids = snap?.key === selection.key ? snap.ids : []
    const next = ordered.find((row) => issueIds(row).some((id) => ids.includes(id)))
    if (next) setSelection({ key: next.key, opened: selection.opened, moved: true })
    else if (ids.length && ordered.length && !expectedGone(ids)) setSelection({ ...selection, gone: true })
    else setSelection(visible[0] ? { key: visible[0].key, opened: false } : null)
  } else if (!selection && !loading && visible[0]) {
    // Apply the default once the initial sources settle. An explicit click while loading still takes precedence.
    setSelection({ key: visible[0].key, opened: false })
  }
  // выбранное предупреждение не прячем в свернутом списке (критичное стало предупреждением, группа переехала)
  if (found && !selection?.gone && !visible.includes(found)) setWarningsOpen(true)
  if (selection && selected && !sameSnapshot(snap, snapshotOf(selected))) setSnap(snapshotOf(selected))

  const focusRow = useCallback(() => {
    const list = listRef.current
    const row = list?.querySelector<HTMLButtonElement>('.home-queue-row[aria-current="true"]')
    const target = row ?? list?.querySelector('summary')
    if (target) target.focus()
    else focusEmpty()
  }, [focusEmpty])
  const close = () => {
    if (!selection) return
    restoreFocus.current = true
    // закрыть снимок пропавшей проблемы - вернуться к очереди, там выбор по умолчанию
    setSelection(selection.gone ? null : { ...selection, opened: false })
  }
  useLayoutEffect(() => {
    if (inspectorRef.current) inspectorRef.current.scrollTop = 0
  }, [selected?.key])
  useLayoutEffect(() => {
    const button = closeRef.current
    const open = !!selection?.opened && !!button?.getClientRects().length
    // фокус ушел на body: закрылась карточка на телефоне или обновление убрало элемент с фокусом
    const lost = document.activeElement === document.body &&
      (mobileWasOpen.current || !!lastFocus.current && !lastFocus.current.isConnected)
    if (open) button?.focus()
    else if (selection?.gone && lost) focusEmpty()
    else if (restoreFocus.current || lost) focusRow()
    mobileWasOpen.current = open
    restoreFocus.current = false
  }, [focusRow, focusEmpty, selection])

  if (!rows.length) return empty

  const rowProps = {
    selectedKey: selected?.key,
    inspectorId: id,
    onSelect: (key: string) => setSelection({ key, opened: true }),
    onCollapse: (key: string) => setSelection({ key, opened: false }),
  }
  const actions = selected?.actions?.()
  return (
    <div className="home-queue-split" data-with-groups={visible.some((row) => row.members) || undefined}
      onFocus={(event) => { lastFocus.current = event.target }} onBlur={(event) => {
        // Фокус увели сами (клик мимо, Tab наружу) - возвращать его не надо. Убранный обновлением элемент
        // к этому моменту уже отключен, и его успел обработать layout-эффект ниже.
        const target = event.target
        window.setTimeout(() => { if (lastFocus.current === target && target.isConnected) lastFocus.current = null })
      }}>
      <div className="home-queue-list" ref={listRef}>
        <QueueRows rows={severity === 'all' ? criticalRows : rows} {...rowProps} />
        {severity === 'all' && warningRows.length > 0 && (
          <details className="home-queue-warnings" open={!!warningsOpen} onToggle={(event) => {
            const open = event.currentTarget.open
            setWarningsOpen(open)
            // свернули список с выбранной проблемой - выбор переходит к видимым строкам
            if (!open && selection && !selection.gone && warningRows.some((row) => row.key === selection.key)) {
              setSelection(criticalRows[0] ? { key: criticalRows[0].key, opened: false } : null)
            }
          }}>
            <summary><span>{t('Предупреждения')}</span><span className="net-n">{warningRows.length}</span></summary>
            <QueueRows rows={warningRows} {...rowProps} />
          </details>
        )}
      </div>
      <aside ref={inspectorRef} id={id} className="home-queue-inspector" aria-label={t('Карточка проблемы')}
        data-mobile-open={mobileOpen} onKeyDownCapture={(event) => {
          if (event.key === 'Escape' && closeRef.current?.getClientRects().length &&
              !(event.target as Element).closest('.home-queue-inspector-member[data-expanded]')) {
            event.preventDefault()
            event.stopPropagation()
            close()
          }
        }}>
        {selected ? (
          <>
            <div className="home-queue-inspector-head">
              <span className="home-queue-inspector-severity" data-severity={selected.critical ? 'critical' : 'warnings'}>
                {t(selected.critical ? 'Критичная' : 'Предупреждение')}
              </span>
              <button ref={closeRef} type="button" className="ghost small home-queue-inspector-close"
                aria-label={t('Закрыть подробности')} onClick={close}>×</button>
            </div>
            {selection?.moved && <p className="home-queue-inspector-notice" role="status">
              {t('Проблема теперь в другой строке очереди')}
            </p>}
            <div key={selected.key}>
              <h3 className="home-queue-inspector-title">{selected.title}</h3>
              {selected.details && <div className="home-queue-inspector-body">{selected.details}</div>}
              {selected.members && <p className="home-queue-group-summary">
                {selected.name && selected.sectionLabel === t('Серверы')
                  ? selected.name : [selected.sectionLabel, selected.name].filter(Boolean).join(' · ')}
              </p>}
              {(!selected.members || selected.age || selected.note) && <dl className="home-queue-inspector-meta">
                {!selected.members && <>
                  <div><dt>{t('Раздел')}</dt><dd>{selected.sectionLabel}</dd></div>
                  {selected.name && <div>
                    <dt>{t('Объект')}</dt>
                    <dd>{selected.country && <><CountryFlag code={selected.country} />{' '}</>}{selected.name}</dd>
                  </div>}
                </>}
                {selected.age && <div><dt>{t('Длительность')}</dt><dd>{selected.age}</dd></div>}
                {selected.note && <div><dt>{t('Заметка')}</dt><dd>{selected.note}</dd></div>}
              </dl>}
              {(selected.onOpen || actions) && <div className="home-queue-inspector-actions">
                {selected.onOpen && <button type="button" className="ghost small" onClick={selected.onOpen}>
                  {t('Открыть объект')} <span aria-hidden="true">→</span>
                </button>}
                {actions}
              </div>}
              {selected.members?.()}
            </div>
          </>
        ) : gone ? (
          <>
            <div className="home-queue-inspector-head">
              <span className="home-queue-inspector-severity" data-severity={gone.critical ? 'critical' : 'warnings'}>
                {t(gone.critical ? 'Критичная' : 'Предупреждение')}
              </span>
              <button ref={closeRef} type="button" className="ghost small home-queue-inspector-close"
                aria-label={t('Закрыть подробности')} onClick={close}>×</button>
            </div>
            <div className="home-queue-inspector-notice" role="status">
              <strong>{t('Проблема решена или изменилась')}</strong>
              <span>{t('Ее больше нет в очереди, действия недоступны. Выберите следующую проблему.')}</span>
              <button type="button" className="ghost small" onClick={close}>{t('К очереди')}</button>
            </div>
            {/* последний снимок без действий: кнопки ушли бы уже не той проблеме */}
            <h3 className="home-queue-inspector-title">{gone.title}</h3>
            {gone.details && <div className="home-queue-inspector-body">{gone.details}</div>}
            <dl className="home-queue-inspector-meta">
              <div><dt>{t('Раздел')}</dt><dd>{gone.sectionLabel}</dd></div>
              {gone.name && <div>
                <dt>{t('Объект')}</dt>
                <dd>{!gone.group && gone.country && <><CountryFlag code={gone.country} />{' '}</>}{gone.name}</dd>
              </div>}
              {gone.age && <div><dt>{t('Длительность')}</dt><dd>{gone.age}</dd></div>}
              {gone.note && <div><dt>{t('Заметка')}</dt><dd>{gone.note}</dd></div>}
            </dl>
          </>
        ) : <p className="home-queue-inspector-empty muted">{t('Выберите проблему в очереди')}</p>}
      </aside>
    </div>
  )
}
