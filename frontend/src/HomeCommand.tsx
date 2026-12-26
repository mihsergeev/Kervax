import { useRef, useState } from 'react'
import { CountryFlag } from './CountryFlag'
import { useI18n } from './i18n'
import type { TallyTile } from './serverUtils'
import { barParts, countBySeverity, rowsInArea, shownCount, toggleFilter, type HomeModel, type QueueRow } from './homeView'
import { HomeDrawer, HomeIssueDetail, useFocusRescue, useIssuePick } from './HomeIssueDetail'
import { BlockCard, EmptyNote, Failures, IssueLine, RowQuick, SevCounts } from './HomeParts'

// Командный центр (вид по умолчанию): плитки разделов - фильтр колонок, критичные карточками с
// действиями, предупреждения компактно, справа "За мной" - все второстепенные блоки раскрыты
export function HomeCommand({ model }: { model: HomeModel }) {
  const { t } = useI18n()
  const [area, setArea] = useState<TallyTile | null>(null)
  const selected = model.areas.find((a) => a.area === area) ?? null
  const rows = rowsInArea(model.rows, selected?.area ?? null)
  const crit = rows.filter((row) => row.critical)
  const warn = rows.filter((row) => !row.critical)
  const pick = useIssuePick(model.rows, model.expectedGone)
  const root = useRef<HTMLDivElement>(null)
  const rescue = useFocusRescue(root)
  const incomplete = selected ? selected.incomplete : model.incomplete
  const openDetail = (row: QueueRow) => pick.open(row)
  // 🔕 у строки: выбор срока виден в подробностях, до нового - сразу
  const onMute = (row: QueueRow) => {
    void row.muteKey?.()
    if (row.mutePicker) pick.open(row)
  }

  return (
    <div className="home-cmd" ref={root} onFocus={rescue.onFocus} onBlur={rescue.onBlur}>
      {model.areas.length > 0 && (
        <div className="home-ktiles" role="group" aria-label={t('Фильтр по разделам')}>
          {model.areas.map((a) => {
            const { crit: c, warn: w } = countBySeverity(rowsInArea(model.rows, a.area))
            const bar = barParts(c, w, a.total)
            return (
              <button key={a.area} type="button" className="home-ktile" aria-pressed={area === a.area}
                onClick={() => setArea(toggleFilter(area, a.area))} title={a.title}>
                <span className="home-ktile-head">
                  <span className="home-ktile-icon" aria-hidden="true">{a.icon}</span>
                  <strong>{a.label}</strong>
                  <SevCounts crit={c} warn={w} incomplete={a.incomplete} />
                </span>
                <span className="home-ktile-sum">{a.summary}</span>
                <span className="home-bar" aria-hidden="true" data-pending={a.incomplete && !c && !w ? true : undefined}>
                  {bar.crit > 0 && <i className="home-bar-crit" style={{ width: `${bar.crit}%` }} />}
                  {bar.warn > 0 && <i className="home-bar-warn" style={{ width: `${bar.warn}%` }} />}
                </span>
              </button>
            )
          })}
        </div>
      )}
      {selected && (
        <div className="home-filter-note" role="status">
          <span>{t('Фильтр: {name}', { name: selected.label })}</span>
          <button type="button" className="ghost small" onClick={() => setArea(null)}>{t('Все разделы')}</button>
          <button type="button" className="ghost small" onClick={selected.open}>{t('Открыть раздел')} →</button>
        </div>
      )}
      <Failures failures={model.failures} />
      <div className="home-cmd-cols">
        <section className="chart-card home-col home-col--crit" aria-labelledby="home-col-crit" data-issue-area>
          <h2 id="home-col-crit" className="home-col-head">
            <span className="home-sev-mark" data-severity="critical" aria-hidden="true" />
            {t('Критичные')} <span className="home-n home-n-crit">{shownCount(crit.length, incomplete)}</span>
          </h2>
          {crit.length ? crit.map((row) => (
            <article key={row.key} className="home-ccard" data-row-key={row.key}>
              <button type="button" className="home-ccard-title" onClick={() => openDetail(row)}
                title={row.details || row.title}>
                <span aria-hidden="true">{row.icon} </span>{row.title}
              </button>
              <div className="home-ccard-meta">
                {row.country && <><CountryFlag code={row.country} />{' '}</>}
                {[row.name, row.sectionLabel, row.age].filter(Boolean).join(' · ')}{row.context}
              </div>
              {row.details && <div className="home-ccard-details">{row.details}</div>}
              <div className="home-ccard-acts home-queue-inspector-actions">
                {row.onOpen && <button type="button" className="ghost small" onClick={row.onOpen}>
                  {t('Открыть объект')} <span aria-hidden="true">→</span>
                </button>}
                {row.actions?.()}
                {row.members && <button type="button" className="ghost small" onClick={() => openDetail(row)}>
                  {t('Подробности')}
                </button>}
              </div>
            </article>
          )) : <EmptyNote model={{ loading: model.loading, incomplete }} text={t('Нет критичных проблем')} />}
        </section>
        <section className="chart-card home-col home-col--warn" aria-labelledby="home-col-warn" data-issue-area>
          <h2 id="home-col-warn" className="home-col-head">
            <span className="home-sev-mark" data-severity="warnings" aria-hidden="true" />
            {t('Предупреждения')} <span className="home-n home-n-warn">{shownCount(warn.length, incomplete)}</span>
          </h2>
          {warn.length ? (
            <div className="home-lines">
              {warn.map((row) => (
                <IssueLine key={row.key} row={row} current={pick.key === row.key} onSelect={() => openDetail(row)}
                  quick={<RowQuick row={row} model={model} onMute={onMute} />} />
              ))}
            </div>
          ) : <EmptyNote model={{ loading: model.loading, incomplete }} text={t('Нет предупреждений')} />}
        </section>
        <section className="chart-card home-col home-col--mine" aria-labelledby="home-col-mine">
          <h2 id="home-col-mine" className="home-col-head" tabIndex={-1} data-blocks-home>
            <span aria-hidden="true">🧰</span> {t('За мной')}
            <span className="muted small home-col-sub">{t('не горит, но надо разобрать')}</span>
          </h2>
          {model.blocks.length
            ? model.blocks.map((block) => <BlockCard key={block.key} block={block} />)
            : <EmptyNote model={{ loading: model.loading, incomplete: model.incomplete }} text={t('Разбирать нечего')} />}
        </section>
      </div>
      <HomeDrawer open={!!pick.key} onClose={pick.close} label={t('Карточка проблемы')} contentKey={pick.key}>
        <HomeIssueDetail row={pick.row} gone={pick.gone} moved={pick.moved} onClose={pick.close} />
      </HomeDrawer>
    </div>
  )
}
