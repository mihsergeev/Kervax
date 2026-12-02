import { useEffect, useLayoutEffect, useRef, useState, type ReactNode } from 'react'
import { useI18n } from './i18n'
import {
  bulkPlan, followFocus, inboxAction, inboxRows, moveIndex, orderRows, pruneSelection, rowsInArea, sameSnapshot, shownCount,
  snapshotOf, type BulkMute, type HomeModel, type InboxAction, type InboxView, type QueueRow, type Snapshot,
} from './homeView'
import { HomeDrawer, HomeIssueDetail, modalOpen, useFocusRescue, useMedia } from './HomeIssueDetail'
import { AreaSummary, BlockCard, EmptyNote, Failures, IssueLine } from './HomeParts'

type Cursor = { key: string; index: number; ids: string[] }
const cursorOf = (row: QueueRow, index: number): Cursor => ({ key: row.key, index, ids: row.ids ?? [row.key] })
const rowButton = (key: string) =>
  document.querySelector<HTMLElement>(`.home-inbox-list [data-row-key="${CSS.escape(key)}"] .home-line-main`)

// Инбокс разбора: слева виды и разделы со счетчиками, второстепенные блоки - отдельными видами,
// в центре полный список с галками и массовыми действиями, справа всегда подробности выбранной.
// Клавиши j/k (стрелки - только в списке), x, Enter, r, m, e - когда фокус не в поле ввода и нет
// модалки или меню. Действие идет к строке с фокусом; фокус и курсор - одно и то же
export function HomeInbox({ model }: { model: HomeModel }) {
  const { t } = useI18n()
  const narrow = useMedia('(max-width: 1100px)')
  const [view, setView] = useState<InboxView>('all')
  // заголовок выбранного блока: блок может на время опустеть и пропасть из модели, вид остается
  const [blockMeta, setBlockMeta] = useState<{ key: string; icon: string; title: string } | null>(null)
  const [cursor, setCursor] = useState<Cursor | null>(null)
  const [moved, setMoved] = useState<string | null>(null)
  const [snap, setSnap] = useState<Snapshot | null>(null)
  const [selected, setSelected] = useState<ReadonlySet<string>>(() => new Set())
  const [drawer, setDrawer] = useState(false)
  const [status, setStatus] = useState('')
  const [busy, setBusy] = useState(false)
  const [focusPicker, setFocusPicker] = useState(0)
  // j/k и "К списку" переносят фокус на строку курсора после рендера
  const [focusReq, setFocusReq] = useState<{ key: string; n: number } | null>(null)
  const root = useRef<HTMLDivElement>(null)
  const pane = useRef<HTMLElement>(null)

  const isBlock = view.startsWith('block:')
  const block = isBlock ? model.blocks.find((b) => `block:${b.key}` === view) : undefined
  const area = view.startsWith('area:') ? model.areas.find((a) => `area:${a.area}` === view) : undefined
  // в виде раздела "—" и "данные недоступны" - по источнику этого раздела, а не всей главной
  const incomplete = area ? area.incomplete : model.incomplete
  const list = isBlock ? [] : orderRows(inboxRows(model.rows, view))
  const pos = followFocus(list, cursor, model.expectedGone)
  const current = pos.gone ? undefined : list[pos.index]
  if (current && (cursor?.key !== current.key || cursor.index !== pos.index)) {
    if (pos.moved) setMoved(current.key)
    // строку убрало свое действие (заглушка, известная): панель на узком экране закрывается, фокус -
    // на строку, вставшую на ее место
    else if (cursor && cursor.key !== current.key && drawer) setDrawer(false)
    setCursor(cursorOf(current, pos.index))
  }
  // снимок свежий, пока строка жива: пропавшая покажет последнее состояние
  if (current && !sameSnapshot(snap, snapshotOf(current))) setSnap(snapshotOf(current))
  const gone = pos.gone && snap && cursor?.key === snap.key ? snap : null
  // выбранная пропала при опросе: фокус на "К списку" в панели, соседнюю строку молча не выбираем
  // (следующее r/m/e ушло бы к ней). После своего действия - на строку, вставшую на место
  const rescue = useFocusRescue(root, {
    rowSelector: '.home-line-main', prefer: current?.key, lost: gone && !narrow ? '.home-inbox-pane .home-detail-back' : null,
  })
  // пропавшие строки уходят и из выбора: массовое действие не уйдет к тому, чего уже нет
  const pruned = pruneSelection(selected, list)
  if (pruned.size !== selected.size) setSelected(pruned)
  const chosen = list.filter((row) => selected.has(row.key))
  const plan = bulkPlan(chosen)

  const pickView = (next: InboxView) => {
    setView(next)
    const b = next.startsWith('block:') ? model.blocks.find((x) => `block:${x.key}` === next) : undefined
    setBlockMeta(b ? { key: b.key, icon: b.icon, title: b.title } : null)
    setCursor(null)
    setSelected(new Set())
    setStatus('')
    setDrawer(false)
  }
  const focusRow = (row: QueueRow, index: number) => {
    setCursor(cursorOf(row, index))
    setMoved(null)
  }
  const moveFocusTo = (row: QueueRow, index: number) => {
    focusRow(row, index)
    setFocusReq((prev) => ({ key: row.key, n: (prev?.n ?? 0) + 1 }))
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
    const { done, failed, stopped, failedKeys } = await model.bulkMute(chosen, how)
    setBusy(false)
    if (stopped) return
    // не заглушенные строки остаются выбранными: можно повторить или разобрать по одной
    setSelected(new Set(failedKeys))
    setStatus(failed ? t('Заглушено: {n}, с ошибкой: {f}', { n: done, f: failed }) : t('Заглушено: {n}', { n: done }))
  }
  const muteOne = (row: QueueRow) => {
    if (row.muteBusy) {
      setStatus(t('идет заглушка…'))
      return
    }
    if (!row.muteKey) {
      setStatus(t('Эту строку отсюда не заглушить'))
      return
    }
    const result = row.muteKey()
    if (row.mutePicker) {
      if (narrow) setDrawer(true)
      setFocusPicker((n) => n + 1)
      return
    }
    // до нового: успех - только когда сервер ответил
    const name = row.name || row.title
    setStatus(t('идет заглушка…'))
    void Promise.resolve(result).then((ok) => setStatus(ok === false ? '' : t('Заглушено до нового: {name}', { name })))
  }

  // клавиши читают свежее состояние через ref: подписка на документ одна на весь вид.
  // rowKey - строка, где стоит фокус (сама строка или ее галка): действие к ней, а не к курсору
  const handle = (action: InboxAction, rowKey: string | null): boolean => {
    if (isBlock) return false
    // наблюдатель: r/m/e ничего не меняют и запросов не шлют
    if (!model.canAct && (action === 'recheck' || action === 'mute' || action === 'known')) return false
    const at = rowKey ? list.findIndex((r) => r.key === rowKey) : -1
    const row = at >= 0 ? list[at] : current
    if (at >= 0 && row && cursor?.key !== row.key) focusRow(row, at)
    switch (action) {
      case 'down':
      case 'up': {
        if (!list.length) return false
        // проблема пропала: ее место заняла следующая, вниз - на нее
        const from = at >= 0 ? at : pos.index
        const base = at < 0 && gone && action === 'down' ? from - 1 : from
        const index = moveIndex(base, action === 'down' ? 1 : -1, list.length)
        moveFocusTo(list[index], index)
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
        muteOne(row)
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
      const inList = !!target?.closest('.home-inbox-list')
      const rowKey = inList ? target?.closest<HTMLElement>('[data-row-key]')?.dataset.rowKey ?? null : null
      const action = inboxAction(e, { target, modal: modalOpen(), onRow: !!target?.closest('[data-inbox-row]'), inList })
      if (action && handler.current(action, rowKey)) e.preventDefault()
    }
    document.addEventListener('keydown', onKey)
    return () => document.removeEventListener('keydown', onKey)
  }, [])
  // j/k: фокус на строку курсора (она же видна на экране)
  useEffect(() => {
    if (focusReq) rowButton(focusReq.key)?.focus()
  }, [focusReq])
  // строка под курсором видна, даже если ее увели за край экрана
  const currentKey = current?.key
  useEffect(() => {
    if (!currentKey) return
    document.querySelector(`.home-inbox-list [data-row-key="${CSS.escape(currentKey)}"]`)?.scrollIntoView?.({ block: 'nearest' })
  }, [currentKey])
  // другая проблема в панели - читать с начала
  useLayoutEffect(() => {
    if (pane.current) pane.current.scrollTop = 0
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
  // "К списку": на узком экране панель закрывается, фокус - на строку, вставшую на место пропавшей
  const back = () => {
    const row = list[pos.index]
    setDrawer(false)
    if (row) moveFocusTo(row, pos.index)
    else setCursor(null)
  }
  const detail = (onClose?: () => void) => (
    <HomeIssueDetail row={current} gone={gone} moved={!!current && moved === current.key} onClose={onClose} onBack={back} />
  )
  const allOn = model.canAct && list.length > 0 && chosen.length === list.length
  const of = (n: number) => (n < chosen.length ? ` · ${t('{n} из {total}', { n, total: chosen.length })}` : '')
  // блок опустел и пропал из модели: в навигации он остается, пока на нем стоят
  const lostBlock = isBlock && !block && blockMeta && `block:${blockMeta.key}` === view ? blockMeta : null

  return (
    <div className="home-inbox" ref={root} data-pane={!isBlock && !narrow ? true : undefined}
      onFocus={rescue.onFocus} onBlur={rescue.onBlur}>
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
          {(model.blocks.length > 0 || lostBlock) && <hr />}
          {model.blocks.map((b) => navItem(`block:${b.key}`, b.title, b.count,
            <span className="home-inbox-nav-icon" aria-hidden="true">{b.icon}</span>))}
          {lostBlock && navItem(`block:${lostBlock.key}`, lostBlock.title, 0,
            <span className="home-inbox-nav-icon" aria-hidden="true">{lostBlock.icon}</span>)}
        </nav>
        {isBlock ? (
          <section className="chart-card home-inbox-list home-inbox-block">
            {block ? <BlockCard block={block} headingLevel={2} /> : (
              <section className="home-xblock home-xblock--soft" aria-label={lostBlock?.title} data-block-key={lostBlock?.key}>
                <h2 className="home-xblock-head" tabIndex={-1}>
                  <span aria-hidden="true">{lostBlock?.icon}</span> {lostBlock?.title} <span className="net-n">0</span>
                </h2>
                <p className="muted small home-empty" role="status">{t('Здесь пусто: все разобрано')}</p>
              </section>
            )}
          </section>
        ) : (
          <section className="chart-card home-inbox-list" aria-labelledby="home-inbox-head" data-issue-area
            onFocus={(e) => {
              // Tab или клик по строке: курсор туда же, где фокус
              const key = e.target.closest<HTMLElement>('[data-row-key]')?.dataset.rowKey
              const index = key ? list.findIndex((r) => r.key === key) : -1
              if (index >= 0 && cursor?.key !== key) focusRow(list[index], index)
            }}>
            <div className="home-inbox-head">
              {model.canAct && list.length > 0 && (
                <label className="home-inbox-check" title={t('Выбрать все')}>
                  <input type="checkbox" className="home-sel-box" checked={allOn} aria-label={t('Выбрать все')}
                    onChange={() => setSelected(allOn ? new Set() : new Set(list.map((row) => row.key)))} />
                </label>
              )}
              <h2 id="home-inbox-head">
                {view === 'all' ? t('Все активные') : view === 'critical' ? t('Критичные')
                  : view === 'warnings' ? t('Предупреждения') : area?.label}
                {' '}<span className="net-n">{shownCount(list.length, incomplete)}</span>
              </h2>
            </div>
            {area && <AreaSummary area={area} className="home-inbox-area" />}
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
            ) : <EmptyNote model={{ loading: model.loading, incomplete }} text={t('Нет активных проблем')} />}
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
        {!isBlock && !narrow && (
          <aside ref={pane} className="chart-card home-inbox-pane" aria-label={t('Карточка проблемы')} data-issue-area>
            {detail()}
          </aside>
        )}
      </div>
      {!isBlock && narrow && (
        <HomeDrawer open={drawer && (!!current || !!gone)} onClose={() => setDrawer(false)} label={t('Карточка проблемы')}
          contentKey={current?.key ?? gone?.key}>
          {detail(() => setDrawer(false))}
        </HomeDrawer>
      )}
    </div>
  )
}
