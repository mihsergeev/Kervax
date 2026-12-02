import { useLayoutEffect, useMemo, useRef, useState, useSyncExternalStore, type ReactNode } from 'react'
import { CountryFlag } from './CountryFlag'
import { useI18n } from './i18n'
import { useEscape } from './useEscape'
import { followFocus, type QueueRow } from './homeView'

// Подробности проблемы: одни и те же в правой панели инбокса и в выдвижной панели командного
// центра и карты. Действия - те же, что были в карточке старой очереди
type Snapshot = Pick<QueueRow, 'key' | 'icon' | 'title' | 'name' | 'country' | 'age' | 'details' | 'note' | 'sectionLabel'
  | 'critical'> & { ids: string[]; group: boolean }

const snapshotOf = (row: QueueRow): Snapshot => ({
  key: row.key, icon: row.icon, title: row.title, name: row.name, country: row.country, age: row.age, details: row.details,
  note: row.note, sectionLabel: row.sectionLabel, critical: row.critical, ids: row.ids ?? [row.key], group: !!row.members,
})

// Выбранная проблема по ключу с последним снимком: обновление может перестроить строку (одиночная
// стала группой) или убрать ее совсем. Убрал сам пользователь действием - выбор просто снимается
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
  }
  return {
    key: pick?.key ?? null,
    row: pick && !pick.gone ? row : undefined,
    gone: pick?.gone ? pick.snap : null,
    moved: !!pick?.moved,
    open: (r: QueueRow) => setPick({ key: r.key, snap: snapshotOf(r) }),
    close: () => setPick(null),
  }
}

export function HomeIssueDetail({ row, gone, moved, onClose }: {
  row?: QueueRow
  gone?: Snapshot | null
  moved?: boolean
  onClose?: () => void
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

// Выдвижная панель: справа на широком экране, снизу на телефоне. Esc и клик мимо закрывают,
// фокус возвращается туда, откуда открыли
export function HomeDrawer({ open, onClose, label, children }: {
  open: boolean; onClose: () => void; label: string; children: ReactNode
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
  if (!open) return null
  return (
    <div className="home-drawer-layer">
      <div className="home-drawer-backdrop" onClick={onClose} aria-hidden="true" />
      <aside ref={panel} className="home-drawer" role="dialog" aria-modal="true" aria-label={label} tabIndex={-1}>
        {children}
      </aside>
    </div>
  )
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

// Модалка поверх страницы: клавиши инбокса в это время молчат
// eslint-disable-next-line react-refresh/only-export-components
export const modalOpen = () => !!document.querySelector('.modal-backdrop, [aria-modal="true"]')
