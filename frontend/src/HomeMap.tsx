import { useRef, useState } from 'react'
import { useI18n } from './i18n'
import { mapTiles, orderRows, rowsOfObject, shownCount, toggleFilter, type HomeModel, type MapTile, type QueueRow } from './homeView'
import { HomeDrawer, HomeIssueDetail, useFocusRescue, useIssuePick } from './HomeIssueDetail'
import { AreaStrip, BlockCard, EmptyNote, Failures, IssueLine, RowQuick } from './HomeParts'

// Карта парка: все серверы плитками с именем, все сайты квадратами. Цвет - худшая проблема объекта,
// проблемы Docker, Kubernetes и бэкапов красят свой сервер. Клик по плитке - фильтр списка справа.
// Слева карта и под ней второстепенные блоки, справа список; на узком экране карта, список, блоки
export function HomeMap({ model }: { model: HomeModel }) {
  const { t } = useI18n()
  const [object, setObject] = useState<string | null>(null)
  const root = useRef<HTMLDivElement>(null)
  const rescue = useFocusRescue(root)
  const servers = mapTiles(model.servers, model.rows)
  const sites = mapTiles(model.sites, model.rows)
  // источник недоступен или еще грузится: вместо нуля "—", а "в порядке" не обещаем
  const srvIncomplete = model.areas.some((a) => a.area !== 'sites' && a.incomplete)
  const siteIncomplete = model.areas.some((a) => a.area === 'sites' && a.incomplete)
  const incompleteOf = (key: string) => key.startsWith('site:') ? siteIncomplete : srvIncomplete
  const picked = object ? [...servers, ...sites].find((tile) => tile.key === object) ?? null : null
  const rows = orderRows(rowsOfObject(model.rows, picked?.key ?? null))
  const pick = useIssuePick(model.rows, model.expectedGone)
  const onMute = (row: QueueRow) => {
    void row.muteKey?.()
    if (row.mutePicker) pick.open(row)
  }
  const bad = (tiles: MapTile[], incomplete: boolean) =>
    shownCount(tiles.filter((tile) => tile.tone === 'crit' || tile.tone === 'warn').length, incomplete)
  const toneText = (tile: MapTile) =>
    tile.tone === 'crit' || tile.tone === 'warn' ? t('проблем: {n}', { n: tile.rows.length })
      : tile.tone === 'known' ? t('известная проблема')
        : incompleteOf(tile.key) ? t('Данные недоступны') : t('в порядке')
  const tileButton = (tile: MapTile, site: boolean) => (
    <button key={tile.key} type="button" className="home-map-tile" data-tone={tile.tone} data-key={tile.key}
      aria-pressed={object === tile.key} title={`${tile.name} - ${toneText(tile)}`}
      aria-label={`${tile.name} - ${toneText(tile)}`} onClick={() => setObject(toggleFilter(object, tile.key))}>
      {!site && tile.name}
    </button>
  )
  const pickedEmpty = picked && incompleteOf(picked.key) ? t('Данные недоступны') : t('в порядке')

  return (
    <div className="home-map" ref={root} onFocus={rescue.onFocus} onBlur={rescue.onBlur}>
      <Failures failures={model.failures} />
      <AreaStrip areas={model.areas} rows={model.rows} />
      <div className="home-map-grid">
        <section className="chart-card home-map-card" aria-label={t('Карта парка')}>
          {model.showServers && <>
            <h2 className="home-map-head">
              <span aria-hidden="true">🖥</span> {t('Серверы')}
              <span className="muted small">
                {t('{n} · с проблемами {bad}', { n: shownCount(servers.length, srvIncomplete), bad: bad(servers, srvIncomplete) })}
                {' '}{t('(включая Docker, Kubernetes, бэкапы)')}
              </span>
            </h2>
            {servers.length
              ? <div className="home-map-tiles home-map-tiles--srv" role="group" aria-label={t('Серверы')}>
                  {servers.map((tile) => tileButton(tile, false))}
                </div>
              : <EmptyNote model={{ loading: model.loading, incomplete: srvIncomplete }} text={t('Серверов нет')} />}
          </>}
          {model.showSites && <>
            <h2 className="home-map-head">
              <span aria-hidden="true">🌐</span> {t('Сайты')}
              <span className="muted small">
                {t('{n} · с проблемами {bad}', { n: shownCount(sites.length, siteIncomplete), bad: bad(sites, siteIncomplete) })}
              </span>
            </h2>
            {sites.length
              ? <div className="home-map-tiles home-map-tiles--site" role="group" aria-label={t('Сайты')}>
                  {sites.map((tile) => tileButton(tile, true))}
                </div>
              : <EmptyNote model={{ loading: model.loading, incomplete: siteIncomplete }} text={t('Мониторов нет')} />}
          </>}
          <div className="home-map-legend" aria-hidden="true">
            <span><i data-tone="crit" />{t('критично')}</span>
            <span><i data-tone="warn" />{t('предупреждение')}</span>
            <span><i data-tone="known" />{t('известная')}</span>
            <span><i data-tone="ok" />{t('в порядке')}</span>
          </div>
        </section>
        <section className="chart-card home-map-list" aria-labelledby="home-map-list-head" data-issue-area>
          {/* блоков не осталось: фокус после действия в последнем блоке - сюда */}
          <h2 id="home-map-list-head" className="home-col-head" tabIndex={-1} data-blocks-home>
            {picked ? <>
              <span className="home-map-picked">{picked.name}</span>
              <span className="muted small">{rows.length ? t('проблем: {n}', { n: rows.length }) : pickedEmpty}</span>
            </> : <>
              {t('Все проблемы')} <span className="net-n">{shownCount(rows.length, model.incomplete)}</span>
            </>}
          </h2>
          {picked && (
            <div className="home-filter-note">
              <button type="button" className="ghost small" onClick={() => setObject(null)}>{t('Все проблемы')}</button>
              <button type="button" className="ghost small" onClick={() => model.openObject(picked.key)}>
                {t('Открыть объект')} <span aria-hidden="true">→</span>
              </button>
            </div>
          )}
          {rows.length ? (
            <div className="home-lines">
              {rows.map((row) => (
                <IssueLine key={row.key} row={row} current={pick.key === row.key} onSelect={() => pick.open(row)}
                  quick={<RowQuick row={row} model={model} onMute={onMute} />} />
              ))}
            </div>
          ) : picked
            ? <p className="muted small home-empty" role="status">
                {incompleteOf(picked.key) ? t('Данные недоступны') : t('На этом объекте проблем нет')}
              </p>
            : <EmptyNote model={model} text={t('Нет активных проблем')} />}
        </section>
        {model.blocks.length > 0 && (
          <div className="home-map-blocks">
            {model.blocks.map((block) => <BlockCard key={block.key} block={block} headingLevel={2} />)}
          </div>
        )}
      </div>
      <HomeDrawer open={!!pick.key} onClose={pick.close} label={t('Карточка проблемы')} contentKey={pick.key}>
        <HomeIssueDetail row={pick.row} gone={pick.gone} moved={pick.moved} onClose={pick.close} />
      </HomeDrawer>
    </div>
  )
}
