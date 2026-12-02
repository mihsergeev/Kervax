import type { ReactNode } from 'react'
import { CountryFlag } from './CountryFlag'
import { useI18n } from './i18n'
import type { HomeBlock, HomeFailure, HomeModel, QueueRow } from './homeView'

// Строка проблемы в списках видов: клик - подробности, справа быстрые действия
export function IssueLine({ row, current, onSelect, select, quick, inboxRow }: {
  row: QueueRow
  current?: boolean
  onSelect: () => void
  select?: ReactNode
  quick?: ReactNode
  inboxRow?: boolean
}) {
  return (
    <div className="home-line" data-severity={row.critical ? 'critical' : 'warnings'} data-row-key={row.key}
      aria-current={current || undefined}>
      {select}
      <button type="button" className="home-line-main" onClick={onSelect} data-inbox-row={inboxRow || undefined}
        title={row.details ? `${row.title}\n${row.details}` : row.title}>
        <span className="home-line-icon" aria-hidden="true">{row.icon}</span>
        <span className="home-line-text">
          <strong className="home-line-title">{row.title}</strong>
          <span className="home-line-meta">
            {row.country && <><CountryFlag code={row.country} />{' '}</>}
            {row.name}{row.name && ' · '}{row.sectionLabel}{row.context}
          </span>
        </span>
        {row.age && <span className="home-line-age">{row.age}</span>}
      </button>
      {quick}
    </div>
  )
}

// Быстрые действия строки в один клик: свежая проверка, заглушка, известная. Учетке только для
// просмотра и строке, где действие неприменимо, кнопки не рисуем
export function RowQuick({ row, model, onMute }: { row: QueueRow; model: HomeModel; onMute: (row: QueueRow) => void }) {
  const { t } = useI18n()
  if (!model.canAct) return null
  const busy = model.recheckBusy(row.recheck)
  const recheck = row.recheck.length > 0
  if (!recheck && !row.muteKey && !row.markKnown) return null
  return (
    <span className="home-line-quick">
      {recheck && (
        <button type="button" className="home-quick" disabled={busy} onClick={() => void model.recheck(row.recheck)}
          title={t('Исправил: запросить свежую проверку. Алерт исчезнет только после подтверждения.')}
          aria-label={t('Исправил: перепроверить')}>
          <span aria-hidden="true">{busy ? '◌' : '☑'}</span>
        </button>
      )}
      {row.muteKey && (
        <button type="button" className="home-quick" onClick={() => onMute(row)}
          title={row.mutePicker ? t('Не алертить: выбрать срок') : t('Не алертить до нового')}
          aria-label={row.mutePicker ? t('Не алертить: выбрать срок') : t('Не алертить до нового')}>
          <span aria-hidden="true">🔕</span>
        </button>
      )}
      {row.markKnown && (
        <button type="button" className="home-quick" onClick={row.markKnown}
          title={t('Известная проблема: алерт молчит, пока не станет хуже')} aria-label={t('Отметить как известную')}>
          <span aria-hidden="true">📌</span>
        </button>
      )}
    </span>
  )
}

export function BlockCard({ block, headingLevel = 3 }: { block: HomeBlock; headingLevel?: 2 | 3 }) {
  const H = headingLevel === 2 ? 'h2' : 'h3'
  return (
    <section className={`home-xblock home-xblock--${block.tone}`} aria-label={block.title}>
      <H className="home-xblock-head">
        <span aria-hidden="true">{block.icon}</span> {block.title}
        <span className={`net-n${block.tone === 'warn' ? ' net-n-warn' : block.tone === 'info' ? ' net-n-info' : ''}`}>{block.count}</span>
      </H>
      <div className="home-xblock-body">{block.body}</div>
    </section>
  )
}

export function Failures({ failures }: { failures: HomeFailure[] }) {
  const { t } = useI18n()
  if (!failures.length) return null
  return (
    <div className="home-failures">
      {failures.map((f) => (
        <div key={f.key} className="home-queue-error small">
          <span role="status">{f.text}</span>
          <button type="button" className="ghost small" onClick={f.retry}>{t('Повторить запрос')}</button>
        </div>
      ))}
    </div>
  )
}

// счетчики критичных и предупреждений: красный и желтый кружки, ✓ - пусто
export function SevCounts({ crit, warn, incomplete }: { crit: number; warn: number; incomplete: boolean }) {
  const { t } = useI18n()
  if (!crit && !warn) {
    return incomplete
      ? <span className="home-n home-n-none" title={t('Данные недоступны')}>—</span>
      : <span className="home-n home-n-ok" aria-label={t('Нет активных проблем')}>✓</span>
  }
  return (
    <span className="home-ns">
      {crit > 0 && <span className="home-n home-n-crit" title={t('Критичные')} aria-label={t('Критичные: {n}', { n: crit })}>{crit}</span>}
      {warn > 0 && <span className="home-n home-n-warn" title={t('Предупреждения')} aria-label={t('Предупреждения: {n}', { n: warn })}>{warn}</span>}
    </span>
  )
}

// пусто: пока грузится - "загрузка", источник недоступен - не "проблем нет", а "данные недоступны"
export function EmptyNote({ model, text }: { model: Pick<HomeModel, 'loading' | 'incomplete'>; text: string }) {
  const { t } = useI18n()
  return (
    <p className="muted small home-empty" role="status">
      {model.loading ? t('загрузка…') : model.incomplete ? t('Данные недоступны') : text}
    </p>
  )
}
