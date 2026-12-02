import { useLayoutEffect, useMemo, useRef, useState, useSyncExternalStore, type FocusEvent, type KeyboardEvent, type ReactNode, type RefObject } from 'react'
import { CountryFlag } from './CountryFlag'
import { useI18n } from './i18n'
import { useEscape } from './useEscape'
import { followFocus, sameSnapshot, snapshotOf, type QueueRow, type Snapshot } from './homeView'

// Подробности проблемы: одни и те же в правой панели инбокса и в выдвижной панели командного
// центра и карты. Действия - те же, что были в карточке старой очереди

// Выбранная проблема по ключу с последним снимком: обновление может перестроить строку (одиночная
// стала группой) или убрать ее совсем. Убрал сам пользователь действием - выбор просто снимается.
// Пока строка жива, снимок свежий: пропавшая показывает последнее, а не то, что было при открытии
// eslint-disable-next-line react-refresh/only-export-components
export function useIssuePick(rows: QueueRow[], expectedGone: (ids: string[]) => boolean) {
  const [pick, setPick] = useState<{ key: string; snap: Snapshot; moved?: boolean; gone?: boolean } | null>(null)
  let row = pick && !pick.gone ? rows.find((r) => r.key === pick.key) : undefined
  if (pick && !pick.gone && !row) {
    const next = followFocus(rows, { key: pick.key, index: 0, ids: pick.snap.ids }, expectedGone)
    const moved = next.moved ? rows[next.index] : undefined
    if (moved) {
      row = moved
      setPick({ key: moved.key, snap: snapshotOf(moved), moved: true })
    } else if (expectedGone(pick.snap.ids)) setPick(null)
    else setPick({ ...pick, gone: true })
  } else if (pick?.gone) {
    // та же проблема вернулась - снова живая карточка
    const back = rows.find((r) => r.key === pick.key)
    if (back) {
      row = back
      setPick({ key: back.key, snap: snapshotOf(back) })
    }
  } else if (pick && row && !sameSnapshot(pick.snap, snapshotOf(row))) setPick({ ...pick, snap: snapshotOf(row) })
  return {
    key: pick?.key ?? null,
    row: pick && !pick.gone ? row : undefined,
    gone: pick?.gone ? pick.snap : null,
    moved: !!pick?.moved,
    open: (r: QueueRow) => setPick({ key: r.key, snap: snapshotOf(r) }),
    close: () => setPick(null),
  }
}

export function HomeIssueDetail({ row, gone, moved, onClose, onBack }: {
  row?: QueueRow
  gone?: Snapshot | null
  moved?: boolean
  onClose?: () => void
  // снимок пропавшей проблемы: вернуться к списку (там выбор переходит к строке на том же месте)
  onBack?: () => void
}) {
  const { t } = useI18n()
  const head = (critical: boolean) => (
    <div className="home-queue-inspector-head">
      <span className="home-queue-inspector-severity" data-severity={critical ? 'critical' : 'warnings'}>
        {t(critical ? 'Критичная' : 'Предупреждение')}
      </span>
      {onClose && <button type="button" className="ghost small home-detail-close" data-autofocus
        aria-label={t('Закрыть подробности')} onClick={onClose}>×</button>}
    </div>
  )
  if (row) {
    const actions = row.actions?.()
    return (
      <div className="home-detail home-queue-inspector">
        {head(row.critical)}
        {moved && <p className="home-queue-inspector-notice" role="status">{t('Проблема теперь в другой строке очереди')}</p>}
        <div key={row.key}>
          <h3 className="home-queue-inspector-title"><span aria-hidden="true">{row.icon} </span>{row.title}</h3>
          {row.details && <div className="home-queue-inspector-body">{row.details}</div>}
          {row.members && <p className="home-queue-group-summary">
            {row.name && row.sectionLabel === t('Серверы')
              ? row.name : [row.sectionLabel, row.name].filter(Boolean).join(' · ')}
          </p>}
          {(!row.members || row.age || row.note) && <dl className="home-queue-inspector-meta">
            {!row.members && <>
              <div><dt>{t('Раздел')}</dt><dd>{row.sectionLabel}</dd></div>
              {row.name && <div>
                <dt>{t('Объект')}</dt>
                <dd>{row.country && <><CountryFlag code={row.country} />{' '}</>}{row.name}{row.context}</dd>
              </div>}
            </>}
            {row.age && <div><dt>{t('Длительность')}</dt><dd>{row.age}</dd></div>}
            {row.note && <div><dt>{t('Заметка')}</dt><dd>{row.note}</dd></div>}
          </dl>}
          {(row.onOpen || actions) && <div className="home-queue-inspector-actions">
            {row.onOpen && <button type="button" className="ghost small" onClick={row.onOpen}>
              {t('Открыть объект')} <span aria-hidden="true">→</span>
            </button>}
            {actions}
          </div>}
          {row.members?.()}
        </div>
      </div>
    )
  }
  if (gone) {
    return (
      <div className="home-detail home-queue-inspector">
        {head(gone.critical)}
        <div className="home-queue-inspector-notice" role="status">
          <strong>{t('Проблема решена или изменилась')}</strong>
          <span>{t('Ее больше нет в списке, действия недоступны.')}</span>
          {(onBack ?? onClose) && <button type="button" className="ghost small home-detail-back" data-autofocus={!onClose || undefined}
            onClick={onBack ?? onClose}>{t('К списку')}</button>}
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
      </div>
    )
  }
  return <p className="home-queue-inspector-empty muted">{t('Выберите проблему в списке')}</p>
}

const FOCUSABLE = 'button:not(:disabled), input:not(:disabled), select:not(:disabled), textarea:not(:disabled), a[href], [tabindex]:not([tabindex="-1"])'

// Tab не уходит из окна: с последнего элемента - на первый и обратно (как в MutesPanel)
// eslint-disable-next-line react-refresh/only-export-components
export function trapTab(e: KeyboardEvent, box: HTMLElement | null): void {
  if (e.key !== 'Tab' || !box) return
  const els = [...box.querySelectorAll<HTMLElement>(FOCUSABLE)].filter((el) => el.getClientRects().length > 0)
  if (!els.length) return
  const first = els[0]
  const last = els[els.length - 1]
  const active = document.activeElement
  if (e.shiftKey && (active === first || active === box)) {
    e.preventDefault()
    last.focus()
  } else if (!e.shiftKey && active === last) {
    e.preventDefault()
    first.focus()
  }
}

// Выдвижная панель: справа на широком экране, снизу на телефоне. Esc и клик мимо закрывают, Tab не
// уходит наружу, фокус возвращается туда, откуда открыли. contentKey - сменилась проблема: прокрутка сначала
export function HomeDrawer({ open, onClose, label, contentKey, children }: {
  open: boolean; onClose: () => void; label: string; contentKey?: string | null; children: ReactNode
}) {
  const panel = useRef<HTMLElement>(null)
  useEscape(onClose, open)
  useLayoutEffect(() => {
    if (!open) return
    const opener = document.activeElement instanceof HTMLElement ? document.activeElement : null
    const target = panel.current?.querySelector<HTMLElement>('[data-autofocus]') ?? panel.current
    target?.focus()
    return () => {
      if (opener?.isConnected) opener.focus()
    }
  }, [open])
  useLayoutEffect(() => {
    if (panel.current) panel.current.scrollTop = 0
  }, [contentKey])
  if (!open) return null
  return (
    <div className="home-drawer-layer">
      <div className="home-drawer-backdrop" onClick={onClose} aria-hidden="true" />
      <aside ref={panel} className="home-drawer" role="dialog" aria-modal="true" aria-label={label} tabIndex={-1}
        onKeyDown={(e) => trapTab(e, panel.current)}>
        {children}
      </aside>
    </div>
  )
}

// Фокус не теряется на body, когда обновление убрало строку, на которой он был (своя заглушка,
// "Исправил", известная): он переходит на строку, вставшую на то же место, или на предыдущую, если
// ушла последняя. Так делала старая очередь. Пока открыта панель подробностей, фокус остается в ней.
// Фокус, который человек увел сам (клик мимо, Tab наружу), не возвращаем
const rowsOf = (list: Element) => [...list.children].filter((r) => r.matches('[data-row-key]'))
// prefer - строка, куда ушел выбор (проблема перешла в группу): фокус на нее, а не на то же место
// eslint-disable-next-line react-refresh/only-export-components
export function useFocusRescue(root: RefObject<HTMLElement | null>, rowSelector = '.home-line-main, .home-ccard-title',
  prefer?: string | null) {
  const last = useRef<Element | null>(null)
  const lastDialog = useRef<HTMLElement | null>(null)
  // строка, где фокус был последний раз: ее список и место среди строк
  const lastRow = useRef<{ list: Element | null; index: number } | null>(null)
  useLayoutEffect(() => {
    const el = last.current
    if (!el || el.isConnected || (document.activeElement && document.activeElement !== document.body)) return
    last.current = null
    const dialog = lastDialog.current
    if (dialog?.isConnected) {
      (dialog.querySelector<HTMLElement>('[data-autofocus]') ?? dialog).focus()
      return
    }
    const box = root.current
    const place = lastRow.current
    if (!box || !place) return
    const list = place.list?.isConnected ? place.list : box.querySelector('.home-lines')
    const rows = list ? rowsOf(list) : []
    const row = (prefer && rows.find((r) => (r as HTMLElement).dataset.rowKey === prefer)) || rows[Math.min(place.index, rows.length - 1)]
    row?.querySelector<HTMLElement>(rowSelector)?.focus()
  })
  return {
    onFocus: (e: FocusEvent) => {
      last.current = e.target
      lastDialog.current = e.target.closest<HTMLElement>('[role="dialog"]')
      const row = e.target.closest('[data-row-key]')
      if (row?.parentElement) lastRow.current = { list: row.parentElement, index: rowsOf(row.parentElement).indexOf(row) }
    },
    onBlur: (e: FocusEvent) => {
      const target = e.target
      // элемент убран из DOM - его обработает эффект выше; увели фокус сами - забываем
      window.setTimeout(() => { if (last.current === target && target.isConnected) last.current = null })
    },
  }
}

const subscribe = (query: string) => (cb: () => void) => {
  const m = window.matchMedia(query)
  m.addEventListener('change', cb)
  return () => m.removeEventListener('change', cb)
}

// узкий экран: подробности не помещаются рядом со списком и открываются выдвижной панелью
// eslint-disable-next-line react-refresh/only-export-components
export function useMedia(query: string): boolean {
  const sub = useMemo(() => subscribe(query), [query])
  return useSyncExternalStore(sub, () => window.matchMedia(query).matches, () => false)
}

// Модалка или открытое меню ⚙ поверх страницы: клавиши инбокса в это время молчат
// eslint-disable-next-line react-refresh/only-export-components
export const modalOpen = () => !!document.querySelector('.modal-backdrop, [aria-modal="true"], .menu-pop')
