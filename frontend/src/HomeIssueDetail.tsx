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
      <aside ref={panel} className="home-drawer" role="dialog" aria-modal="true" aria-label={label} tabIndex={-1} data-issue-area
        onKeyDown={(e) => trapTab(e, panel.current)}>
        {children}
      </aside>
    </div>
  )
}

// Фокус не теряется на body, когда обновление убрало элемент, на котором он был.
// - Строка проблемы ушла от своего действия (заглушка, "Исправил", известная): фокус на строку, вставшую
//   на то же место, или на предыдущую, если ушла последняя. Так делала старая очередь.
// - Строка проблемы пропала сама (lost): фокус туда, куда скажет вид, - соседнюю строку молча не выбираем.
// - Действие в блоке ("✕" у известной, "вернуть"): фокус остается в том же блоке - на строке, вставшей на
//   место, или на заголовке блока, если он опустел; блок пропал целиком - на заголовок соседнего блока.
// Пока открыта панель подробностей, фокус остается в ней. Фокус, который человек увел сам (клик мимо, Tab
// наружу), не возвращаем
const rowsOf = (list: Element) => [...list.children].filter((r) => r.matches('[data-row-key]'))
const blockRows = (block: Element) => [...block.querySelectorAll('.home-attention-row')]
const focusables = (box: Element) => [...box.querySelectorAll<HTMLElement>(FOCUSABLE)].filter((el) => el.getClientRects().length > 0)
const focusInto = (el: Element | undefined) => {
  if (!el) return false
  const target = el.matches(FOCUSABLE) ? el as HTMLElement : el.querySelector<HTMLElement>(FOCUSABLE)
  target?.focus()
  return !!target
}
const headOf = (block: Element) => block.querySelector<HTMLElement>('.home-xblock-head')
// где фокус был последний раз: строка проблемы (ее список и место) или блок (его ключ, место среди блоков,
// строка в блоке, элемент в блоке)
type Place =
  | { kind: 'issue'; list: Element; index: number }
  | { kind: 'block'; key: string; at: number; row: number; item: number }
// eslint-disable-next-line react-refresh/only-export-components
export function useFocusRescue(root: RefObject<HTMLElement | null>, { rowSelector = '.home-line-main, .home-ccard-title', prefer, lost }: {
  rowSelector?: string
  // строка, куда ушел выбор (проблема перешла в группу): фокус на нее, а не на то же место
  prefer?: string | null
  // выбранная проблема пропала не от действия человека: куда перевести фокус вместо соседней строки
  lost?: string | null
} = {}) {
  const last = useRef<HTMLElement | null>(null)
  const lastDialog = useRef<HTMLElement | null>(null)
  const lastPlace = useRef<Place | null>(null)
  const held = useRef<HTMLElement | null>(null)
  useLayoutEffect(() => {
    const el = last.current
    if (!el || (document.activeElement && document.activeElement !== document.body)) return
    if (el.isConnected) {
      // кнопку заблокировали на время запроса и фокус ушел на body: вернем, когда она снова доступна
      if (held.current === el && !el.matches(':disabled')) {
        held.current = null
        last.current = null
        el.focus()
      }
      return
    }
    last.current = null
    const dialog = lastDialog.current
    if (dialog?.isConnected) {
      (dialog.querySelector<HTMLElement>('[data-autofocus]') ?? dialog).focus()
      return
    }
    const box = root.current
    const place = lastPlace.current
    if (!box || !place) return
    if (place.kind === 'block') {
      const blocks = [...box.querySelectorAll<HTMLElement>('[data-block-key]')]
      const block = blocks.find((b) => b.dataset.blockKey === place.key)
      if (block) {
        const rows = blockRows(block)
        const items = focusables(block)
        const done = place.row >= 0
          ? focusInto(rows[Math.min(place.row, rows.length - 1)])
          : focusInto(items[Math.min(place.item, items.length - 1)])
        if (!done) headOf(block)?.focus()
        return
      }
      const next = blocks[Math.min(place.at, blocks.length - 1)]
      ;(next ? headOf(next) : box.querySelector<HTMLElement>('[data-blocks-home]'))?.focus()
      return
    }
    const target = lost ? box.querySelector<HTMLElement>(lost) : null
    if (target) {
      target.focus()
      return
    }
    const list = place.list.isConnected ? place.list : box.querySelector('.home-lines')
    const rows = list ? rowsOf(list) : []
    const row = (prefer && rows.find((r) => (r as HTMLElement).dataset.rowKey === prefer)) || rows[Math.min(place.index, rows.length - 1)]
    row?.querySelector<HTMLElement>(rowSelector)?.focus()
  })
  return {
    onFocus: (e: FocusEvent) => {
      const target = e.target as HTMLElement
      last.current = target
      lastDialog.current = target.closest<HTMLElement>('[role="dialog"]')
      const row = target.closest('[data-row-key]')
      const block = target.closest<HTMLElement>('[data-block-key]')
      if (row?.parentElement) lastPlace.current = { kind: 'issue', list: row.parentElement, index: rowsOf(row.parentElement).indexOf(row) }
      else if (block && root.current) {
        const blocks = [...root.current.querySelectorAll('[data-block-key]')]
        lastPlace.current = {
          kind: 'block', key: block.dataset.blockKey ?? '', at: blocks.indexOf(block),
          row: blockRows(block).findIndex((r) => r.contains(target)), item: focusables(block).indexOf(target),
        }
      // панель подробностей, массовые действия и заголовок списка - при строке проблем; остальное место забывает
      } else if (!target.closest('[data-issue-area]')) lastPlace.current = null
    },
    onBlur: (e: FocusEvent) => {
      const target = e.target as HTMLElement
      // элемент убран из DOM или заблокирован на время запроса - его обработает эффект выше; увели фокус сами - забываем
      held.current = target.matches(':disabled') ? target : null
      window.setTimeout(() => {
        if (last.current === target && target.isConnected && held.current !== target) last.current = null
      })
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
