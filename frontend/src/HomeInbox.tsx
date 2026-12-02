import { useEffect, useRef, useState, type ReactNode } from 'react'
import { useI18n } from './i18n'
import {
  bulkPlan, followFocus, inboxAction, inboxRows, moveIndex, orderRows, rowsInArea, shownCount,
  type BulkMute, type HomeModel, type InboxAction, type InboxView, type QueueRow,
} from './homeView'
import { HomeDrawer, HomeIssueDetail, modalOpen, useMedia } from './HomeIssueDetail'
import { BlockCard, EmptyNote, Failures, IssueLine } from './HomeParts'

type Cursor = { key: string; index: number; ids: string[] }
const cursorOf = (row: QueueRow, index: number): Cursor => ({ key: row.key, index, ids: row.ids ?? [row.key] })
const snapOf = (row: QueueRow) => ({
  key: row.key, icon: row.icon, title: row.title, name: row.name, country: row.country, age: row.age, details: row.details,
  note: row.note, sectionLabel: row.sectionLabel, critical: row.critical, ids: row.ids ?? [row.key], group: !!row.members,
})

// Инбокс разбора: слева виды и разделы со счетчиками, второстепенные блоки - отдельными видами,
// в центре полный список с галками и массовыми действиями, справа всегда подробности выбранной.
// Клавиши j/k (стрелки), x, Enter, r, m, e - когда фокус не в поле ввода и нет модалки
export function HomeInbox({ model }: { model: HomeModel }) {
  const { t } = useI18n()
  const narrow = useMedia('(max-width: 1100px)')
  const [view, setView] = useState<InboxView>('all')
  const [cursor, setCursor] = useState<Cursor | null>(null)
  const [moved, setMoved] = useState<string | null>(null)
  const [snap, setSnap] = useState<ReturnType<typeof snapOf> | null>(null)
  const [selected, setSelected] = useState<ReadonlySet<string>>(() => new Set())
  const [drawer, setDrawer] = useState(false)
  const [status, setStatus] = useState('')
  const [busy, setBusy] = useState(false)
  const [focusPicker, setFocusPicker] = useState(0)
  const pane = useRef<HTMLElement>(null)

  const block = view.startsWith('block:') ? model.blocks.find((b) => `block:${b.key}` === view) : undefined
  // блок опустел (все разобрали) - обратно ко всем проблемам
  if (view.startsWith('block:') && !block) setView('all')
  const list = block ? [] : orderRows(inboxRows(model.rows, view))
  const pos = followFocus(list, cursor, model.expectedGone)
  const current = pos.gone ? undefined : list[pos.index]
  if (current && (cursor?.key !== current.key || cursor.index !== pos.index)) {
    if (pos.moved) setMoved(current.key)
    setCursor(cursorOf(current, pos.index))
  }
  if (current && snap?.key !== current.key) setSnap(snapOf(current))
  const gone = pos.gone && snap && cursor?.key === snap.key ? snap : null
  const chosen = list.filter((row) => selected.has(row.key))
  const plan = bulkPlan(chosen)

  const pickView = (next: InboxView) => {
    setView(next)
    setCursor(null)
    setSelected(new Set())
    setStatus('')
    setDrawer(false)
  }
  const focusRow = (row: QueueRow, index: number) => {
    setCursor(cursorOf(row, index))
    setMoved(null)
  }
  const toggle = (key: string) => setSelected((prev) => {
    const next = new Set(prev)
    if (next.has(key)) next.delete(key)
    else next.add(key)
    return next
  })

  const runRecheck = (rows: QueueRow[]) => {
    const refs = bulkPlan(rows).recheck
    if (!refs.length) return
    void model.recheck(refs)
    setStatus(t('Запрошена свежая проверка: {n}', { n: refs.length }))
  }
  const runMute = async (how: BulkMute) => {
    setBusy(true)
    const { done, failed } = await model.bulkMute(chosen, how)
    setBusy(false)
    setSelected(new Set())
    setStatus(failed ? t('Заглушено: {n}, с ошибкой: {f}', { n: done, f: failed }) : t('Заглушено: {n}', { n: done }))
  }

  // клавиши читают свежее состояние через ref: подписка на документ одна на весь вид
  const handle = (action: InboxAction): boolean => {
    if (block) return false
    const row = current
    switch (action) {
      case 'down':
      case 'up': {
        if (!list.length) return false
        // проблема пропала: ее место заняла следующая, вниз - на нее
        const base = gone && action === 'down' ? pos.index - 1 : pos.index
        const index = moveIndex(base, action === 'down' ? 1 : -1, list.length)
        focusRow(list[index], index)
        return true
      }
      case 'toggle':
        if (!row || !model.canAct) return false
        toggle(row.key)
        return true
      case 'open':
        if (!row) return false
        if (narrow) setDrawer(true)
        else row.onOpen?.()
        return true
      case 'recheck':
        if (!row) return false
        if (row.recheck.length) runRecheck([row])
        else setStatus(t('Для этой строки свежая проверка недоступна'))
        return true
      case 'mute':
        if (!row) return false
        if (!row.muteKey) {
          setStatus(t('Эту строку отсюда не заглушить'))
          return true
        }
        row.muteKey()
        if (row.mutePicker) {
          if (narrow) setDrawer(true)
          setFocusPicker((n) => n + 1)
        } else setStatus(t('Заглушено до нового: {name}', { name: row.name || row.title }))
        return true
      case 'known':
        if (!row) return false
        if (row.markKnown) row.markKnown()
        else setStatus(t('Эту строку нельзя отметить известной'))
        return true
    }
  }
  const handler = useRef(handle)
  useEffect(() => {
    handler.current = handle
  })
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      const target = e.target instanceof HTMLElement ? e.target : null
      const action = inboxAction(e, { target, modal: modalOpen(), onRow: !!target?.closest('[data-inbox-row]') })
      if (action && handler.current(action)) e.preventDefault()
    }
    document.addEventListener('keydown', onKey)
    return () => document.removeEventListener('keydown', onKey)
  }, [])
  // строка под курсором видна, даже если ее увели клавишами за край экрана
  const currentKey = current?.key
  useEffect(() => {
    if (!currentKey) return
    document.querySelector(`.home-inbox-list [data-row-key="${CSS.escape(currentKey)}"]`)?.scrollIntoView?.({ block: 'nearest' })
  }, [currentKey])
  // m открыл выбор срока: фокус на первый вариант, чтобы выбрать с клавиатуры
  useEffect(() => {
    if (!focusPicker) return
    const id = window.requestAnimationFrame(() => {
      document.querySelector<HTMLElement>('.home-inbox-pane .home-mute-pick .home-mute-opt, .home-drawer .home-mute-pick .home-mute-opt')?.focus()
    })
    return () => window.cancelAnimationFrame(id)
  }, [focusPicker])

  const crit = model.rows.filter((row) => row.critical).length
  const navItem = (v: InboxView, label: ReactNode, n: number | string, extra?: ReactNode) => (
    <button key={v} type="button" className="home-inbox-nav-item" aria-current={view === v || undefined}
      onClick={() => pickView(v)}>
      {extra}<span className="home-inbox-nav-label">{label}</span><span className="home-inbox-nav-n">{n}</span>
    </button>
  )
  const detail = (onClose?: () => void) => (
    <HomeIssueDetail row={current} gone={gone} moved={!!current && moved === current.key} onClose={onClose} />
  )
  const allOn = model.canAct && list.length > 0 && chosen.length === list.length
  const of = (n: number) => (n < chosen.length ? ` · ${t('{n} из {total}', { n, total: chosen.length })}` : '')

  return (
    <div className="home-inbox" data-pane={!block && !narrow ? true : undefined}>
      <Failures failures={model.failures} />
      <div className="home-inbox-grid">
        <nav className="chart-card home-inbox-nav" aria-label={t('Виды инбокса')}>
          {navItem('all', t('Все активные'), shownCount(model.rows.length, model.incomplete))}
          {navItem('critical', t('Критичные'), shownCount(crit, model.incomplete),
            <span className="home-sev-mark" data-severity="critical" aria-hidden="true" />)}
          {navItem('warnings', t('Предупреждения'), shownCount(model.rows.length - crit, model.incomplete),
            <span className="home-sev-mark" data-severity="warnings" aria-hidden="true" />)}
          {model.areas.length > 0 && <hr />}
          {model.areas.map((a) => navItem(`area:${a.area}`, a.label,
            shownCount(rowsInArea(model.rows, a.area).length, a.incomplete),
            <span className="home-inbox-nav-icon" aria-hidden="true">{a.icon}</span>))}
          {model.blocks.length > 0 && <hr />}
          {model.blocks.map((b) => navItem(`block:${b.key}`, b.title, b.count,
            <span className="home-inbox-nav-icon" aria-hidden="true">{b.icon}</span>))}
        </nav>
        {block ? (
          <section className="chart-card home-inbox-list home-inbox-block">
            <BlockCard block={block} headingLevel={2} />
          </section>
        ) : (
          <section className="chart-card home-inbox-list" aria-labelledby="home-inbox-head">
            <div className="home-inbox-head">
              {model.canAct && list.length > 0 && (
                <label className="home-inbox-check" title={t('Выбрать все')}>
                  <input type="checkbox" className="home-sel-box" checked={allOn} aria-label={t('Выбрать все')}
                    onChange={() => setSelected(allOn ? new Set() : new Set(list.map((row) => row.key)))} />
                </label>
              )}
              <h2 id="home-inbox-head">
                {view === 'all' ? t('Все активные') : view === 'critical' ? t('Критичные')
                  : view === 'warnings' ? t('Предупреждения')
                    : model.areas.find((a) => `area:${a.area}` === view)?.label}
                {' '}<span className="net-n">{shownCount(list.length, model.incomplete)}</span>
              </h2>
            </div>
            {chosen.length > 0 && (
              <div className="home-bulk" role="toolbar" aria-label={t('Действия с выбранными')}>
                <b>{t('Выбрано: {n}', { n: chosen.length })}</b>
                {plan.rows.recheck > 0 && (
                  <button type="button" className="ghost small" disabled={busy} onClick={() => {
                    runRecheck(chosen)
                    setSelected(new Set())
                  }}>
                    <span aria-hidden="true">☑ </span>{t('Перепроверить')}{of(plan.rows.recheck)}
                  </button>
                )}
                {plan.rows.snooze > 0 && (
                  <span className="home-bulk-group" role="group" aria-label={t('Не алертить на время')}>
                    <span className="muted"><span aria-hidden="true">🔕 </span>{t('не алертить:')}</span>
                    <button type="button" className="ghost small" disabled={busy} onClick={() => void runMute('hour')}>{t('1 час')}</button>
                    <button type="button" className="ghost small" disabled={busy} onClick={() => void runMute('day')}>{t('1 день')}</button>
                    <button type="button" className="ghost small" disabled={busy} onClick={() => void runMute('week')}>{t('1 неделя')}</button>
                    <span className="muted small">{of(plan.rows.snooze)}</span>
                  </span>
                )}
                {plan.rows.forever > 0 && (
                  <button type="button" className="ghost small" disabled={busy} onClick={() => void runMute('forever')}>
                    <span aria-hidden="true">🔕 </span>{t('постоянно')}{of(plan.rows.forever)}
                  </button>
                )}
                {plan.rows.untilNew > 0 && (
                  <button type="button" className="ghost small" disabled={busy} onClick={() => void runMute('new')}>
                    <span aria-hidden="true">🔕 </span>{t('до нового')}{of(plan.rows.untilNew)}
                  </button>
                )}
                {!plan.rows.recheck && !plan.rows.snooze && !plan.rows.forever && !plan.rows.untilNew && (
                  <span className="muted small">{t('Для выбранных строк массовых действий нет')}</span>
                )}
                <button type="button" className="ghost small home-bulk-clear" onClick={() => setSelected(new Set())}>
                  {t('Снять выбор')}
                </button>
              </div>
            )}
            {list.length ? (
              <div className="home-lines">
                {list.map((row, index) => (
                  <IssueLine key={row.key} row={row} current={row.key === current?.key} inboxRow
                    onSelect={() => {
                      focusRow(row, index)
                      if (narrow) setDrawer(true)
                    }}
                    select={model.canAct && (
                      <label className="home-inbox-check">
                        <input type="checkbox" className="home-sel-box" checked={selected.has(row.key)}
                          aria-label={t('Выбрать: {name}', { name: row.title })} onChange={() => toggle(row.key)} />
                      </label>
                    )} />
                ))}
              </div>
            ) : <EmptyNote model={model} text={t('Нет активных проблем')} />}
            <div className="home-inbox-keys small">
              <span><kbd>j</kbd>/<kbd>k</kbd> {t('вниз/вверх')}</span>
              {model.canAct && <span><kbd>x</kbd> {t('выбрать')}</span>}
              <span><kbd>Enter</kbd> {t('открыть')}</span>
              {model.canAct && <>
                <span><kbd>r</kbd> {t('перепроверить')}</span>
                <span><kbd>m</kbd> {t('не алертить')}</span>
                <span><kbd>e</kbd> {t('известная')}</span>
              </>}
              <span className="home-inbox-status" role="status" aria-live="polite">{status}</span>
            </div>
          </section>
        )}
        {!block && !narrow && (
          <aside ref={pane} className="chart-card home-inbox-pane" aria-label={t('Карточка проблемы')}>
            {detail()}
          </aside>
        )}
      </div>
      {!block && narrow && (
        <HomeDrawer open={drawer && (!!current || !!gone)} onClose={() => setDrawer(false)} label={t('Карточка проблемы')}>
          {detail(() => setDrawer(false))}
        </HomeDrawer>
      )}
    </div>
  )
}
