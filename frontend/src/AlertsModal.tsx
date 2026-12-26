import { useCallback, useEffect, useId, useRef, useState } from 'react'
import {
  ApiError,
  getAlerts,
  getServerAlertRules,
  getSiteAlertRules,
  putAlerts,
  putServerAlertRules,
  putSiteAlertRules,
  setDupPause,
  testAlertRoute,
  testAlerts,
  type AlertConfig,
  type AlertRoute,
  type AlertRoutes,
  type DupPause,
  type Escalation,
  type ServerAlertRules as Rules,
} from './api'
import { CardNav, type SecDef, type SecInfo } from './cardLayout'
import { afterSave, alertPatch, checkChat, goneRoutes, type AlertForm } from './alertForm'
import { AlertRulesList, ScopedNote, scopedKinds, unscopeRules } from './ServerAlertRules'
import { uiLocale, useI18n } from './i18n'
import { backendFor } from './backendText'
import { useEscape } from './useEscape'
import { untilText } from './dupPause'
import { changedFields, rebase, same } from './formDiff'
import { AlertDeliveryStatus } from './AlertDeliveryStatus'

type Props = {
  onClose: () => void
  onUnauthorized: () => void
  initialSection?: 'delivery'
  deliveryCount?: number
  onDeliveryCount?: (count: number) => void
}

// Настройки алертов как карточка сервера: меню разделов слева, на экране один раздел, а
// "Сохранить" всегда внизу окна и сохраняет все сразу - и каналы, и правила серверов и сайтов

const formOf = (c: AlertConfig): AlertForm => ({
  telegram_token: c.telegram_token,
  telegram_chat: c.telegram_chat,
  telegram_api: c.telegram_api,
  webhook: c.webhook,
  flood_threshold: c.flood_threshold,
  muted: c.muted,
  tg_buttons: c.tg_buttons,
  tz: c.tz,
  escalation: c.escalation,
  routes: c.routes,
})

const SECS: SecDef[] = [
  { id: 'where', label: 'Чаты и группы', group: 'Куда слать' },
  { id: 'bot', label: 'Бот и адрес API', group: 'Куда слать' },
  { id: 'hook', label: 'Webhook', group: 'Куда слать' },
  { id: 'buttons', label: 'Кнопки и эскалация', group: 'Как слать' },
  { id: 'flood', label: 'Антифлуд и пауза', group: 'Как слать' },
  { id: 'delivery', label: 'Доставка', group: 'Как слать' },
  { id: 'srv', label: 'Алерты серверов', group: 'Что слать' },
  { id: 'site', label: 'Алерты сайтов', group: 'Что слать' },
]

const LEAD: Record<string, string> = {
  delivery: 'Подтверждения и проблемы доставки уведомлений.',
  where: 'Куда уходят алерты каждой группы. Основной чат получает все или только то, что не забрали чаты групп.',
  bot: 'Токен выдает @BotFather. Один бот шлет во все чаты: основной, чаты групп и эскалацию.',
  hook: 'Для своих систем: каждый алерт уходит POST-запросом, текст в поле text JSON. Webhook получает все алерты, без деления по группам.',
  buttons: 'Что можно сделать с алертом прямо в Telegram.',
  flood: 'Когда что-то упало массово, и когда алерты нужно на время выключить.',
  srv: 'Какие алерты о серверах слать и каким текстом. Пороги и исключения - в карточке сервера.',
  site: 'Какие алерты о сайтах слать и каким текстом. Пороги и исключения - в карточке монитора.',
}

const key = (x: unknown) => JSON.stringify(x)

type Saved = { srv: Rules['rules'] | null; site: Rules['rules'] | null }

export function AlertsModal({ onClose, onUnauthorized, initialSection, deliveryCount, onDeliveryCount }: Props) {
  const titleId = useId()
  const { t, lang } = useI18n()
  // ошибки отправки ("Webhook: ...", "Telegram: ...") бэкенд пишет по-русски, английская панель переводит по фразам
  const sendErrors = (errors: string[]) => errors.map((e) => backendFor(lang, e)).join('; ')
  // последний конфиг с сервера: то, что не правится (опрос бота, группы, сбои чатов)
  const [cfg, setCfg] = useState<AlertConfig | null>(null)
  const [srv, setSrv] = useState<Rules | null>(null)
  const [site, setSite] = useState<Rules | null>(null)
  // как было на открытии или после последней записи: уходит только то, что от этого отличается.
  // Иначе вместе со своей правкой вернулись бы старые значения того, что поменяли в другом месте
  const [{ f, base }, setForm] = useState<{ f: AlertForm | null; base: AlertForm | null }>({ f: null, base: null })
  const [saved, setSaved] = useState<Saved>({ srv: null, site: null })
  const [sec, setSec] = useState(initialSection || 'where')
  const initialSectionRef = useRef(initialSection)
  const [deliveryBad, setDeliveryBad] = useState(0)
  const deliveryLoaded = useCallback((count: number) => {
    setDeliveryBad(count)
    onDeliveryCount?.(count)
  }, [onDeliveryCount])
  const mainRef = useRef<HTMLDivElement>(null)
  const [busy, setBusy] = useState(false)
  const [msg, setMsg] = useState<string | null>(null)
  const [err, setErr] = useState<string | null>(null)

  const fail = useCallback(
    (e: unknown) => {
      if (e instanceof ApiError && e.status === 401) return onUnauthorized()
      setErr(e instanceof Error ? e.message : t('Ошибка'))
    },
    [onUnauthorized, t],
  )

  // sent - форма, которая ушла: набранное, пока шел запрос, остается в полях и остается несохраненным
  const loaded = useCallback((c: AlertConfig, sent?: AlertForm) => {
    const now = formOf(c)
    setCfg(c)
    setForm((x) => (x.f && sent ? afterSave(x.f, sent, now) : { f: now, base: now }))
  }, [])

  useEffect(() => {
    getAlerts()
      .then((c) => {
        loaded(c)
        // ничего не настроено - начинаем с бота
        if (!initialSectionRef.current && !c.telegram_token && !c.webhook) setSec('bot')
      })
      // 502 на деплое или сеть - не выход из панели: выходом лечится только 401 (fail)
      .catch(fail)
    getServerAlertRules()
      .then((r) => {
        setSrv(r)
        setSaved((s) => ({ ...s, srv: r.rules }))
      })
      .catch(fail)
    getSiteAlertRules()
      .then((r) => {
        setSite(r)
        setSaved((s) => ({ ...s, site: r.rules }))
      })
      .catch(fail)
  }, [onUnauthorized, fail, loaded])

  // новый раздел открывается с начала, а не с места, куда долистали предыдущий
  const go = (id: string) => {
    setSec(id)
    mainRef.current?.scrollTo(0, 0)
  }
  const set = (p: Partial<AlertForm>) => {
    setForm((x) => (x.f ? { ...x, f: { ...x.f, ...p } } : x))
    setMsg(null)
  }
  const editSrv = (r: Rules) => {
    setSrv(r)
    setMsg(null)
  }
  const editSite = (r: Rules) => {
    setSite(r)
    setMsg(null)
  }

  const dirtyF = f !== null && !same(f, base)
  const dirtySrv = srv !== null && !same(srv.rules, saved.srv)
  const dirtySite = site !== null && !same(site.rules, saved.site)
  const dirty = dirtyF || dirtySrv || dirtySite

  // Сохраняет каналы и возвращает актуальный конфиг. Правка чата, который за это время убрали в другом
  // месте, не записана: об этом говорят все три кнопки, "Сохранить" и обе "Проверить"
  async function persist(): Promise<{ c: AlertConfig; gone: string }> {
    if (!f || !base) throw new Error(t('загрузка…'))
    const c = await putAlerts(alertPatch(f, base))
    loaded(c, f)
    const lost = goneRoutes(f.routes, base.routes, c.routes)
    return {
      c,
      gone: lost.length
        ? t('Сохранено, кроме чата группы «{name}»: его за это время убрали в другом месте.', { name: lost.map((x) => x.name || x.chat).join(', ') })
        : '',
    }
  }

  // все сразу: каналы и правила, что из этого менялось
  async function saveAll(): Promise<{ c: AlertConfig; gone: string }> {
    const res = dirtyF || !cfg ? await persist() : { c: cfg, gone: '' }
    if (srv && saved.srv && dirtySrv) {
      const r = await putServerAlertRules(changedFields(srv.rules, saved.srv))
      setSrv((x) => (x ? { ...r, rules: rebase(x.rules, srv.rules, r.rules) } : r))
      setSaved((s) => ({ ...s, srv: r.rules }))
    }
    if (site && saved.site && dirtySite) {
      const r = await putSiteAlertRules(changedFields(site.rules, saved.site))
      setSite((x) => (x ? { ...r, rules: rebase(x.rules, site.rules, r.rules) } : r))
      setSaved((s) => ({ ...s, site: r.rules }))
    }
    return res
  }

  // пауза копий в основной чат - сразу, без "Сохранить": несохраненное в форме не трогаем
  async function dupPause(op: '2h' | 'morning' | 'forever' | 'off') {
    setErr(null)
    try {
      const c = await setDupPause(op)
      setCfg(c)
    } catch (e) {
      fail(e)
    }
  }

  // правок нет - перечитываем: открытое окно не знает, что чат уже убрали в другом месте
  async function reread(): Promise<{ c: AlertConfig; gone: string }> {
    const c = await getAlerts()
    loaded(c, f ?? undefined)
    return { c, gone: '' }
  }

  // проверка чата по группам: сначала сохраняем каналы, чтобы чат и его группы уже были
  // null - проверять нечего: чат за это время убрали в другом месте, и из формы он уже ушел
  async function testRoute(chat: string): Promise<string | null> {
    setErr(null)
    setMsg(null)
    try {
      const got = await checkChat(chat, dirtyF ? persist : reread, testAlertRoute)
      if (got.gone || !got.stays) setErr(got.gone || t('Чат {chat} убрали в другом месте, проверять нечего.', { chat }))
      if (!got.stays) return null
      const r = got.res
      return r.sent ? '' : sendErrors(r.errors) || t('Не отправлено — проверьте настройки.')
    } catch (e) {
      if (e instanceof ApiError && e.status === 401) onUnauthorized()
      return e instanceof Error ? e.message : t('Ошибка')
    }
  }

  async function save() {
    setBusy(true)
    setErr(null)
    setMsg(null)
    try {
      const { gone } = await saveAll()
      if (gone) setErr(gone)
      else setMsg(t('Сохранено.'))
    } catch (e) {
      fail(e)
    } finally {
      setBusy(false)
    }
  }

  // Тест проверяет то, что на экране: сперва сохраняем, затем шлём тест.
  async function test() {
    setBusy(true)
    setErr(null)
    setMsg(null)
    try {
      const { c, gone } = await saveAll()
      if (!c.enabled) {
        setErr([gone, t('Заполните Telegram (токен и Chat ID) или Webhook.')].filter(Boolean).join(' '))
        return
      }
      const r = await testAlerts()
      if (r.sent && !gone) setMsg(t('Тестовое уведомление отправлено.'))
      else setErr([gone, r.sent ? t('Тестовое уведомление отправлено.')
        : sendErrors(r.errors) || t('Не отправлено — проверьте настройки.')].filter(Boolean).join(' '))
    } catch (e) {
      fail(e)
    } finally {
      setBusy(false)
    }
  }

  const close = () => {
    if (dirty && !window.confirm(t('Закрыть без сохранения? Изменения пропадут.'))) return
    onClose()
  }
  useEscape(close)

  // числа в меню: сломанные чаты, бот без токена, бот не читается, старые ограничения правил
  const info: Record<string, SecInfo> = {}
  const mark = (n: number, level: 1 | 2): SecInfo => ({ level: n ? level : 0, n, line: '' })
  const scopedSrv = srv ? scopedKinds(srv).length : 0
  const scopedSite = site ? scopedKinds(site).length : 0
  if (f && cfg) {
    const broken = f.routes.chats.filter((c) => cfg.routes_state[c.chat]).length
    info.where = mark(broken + (f.telegram_token.trim() && !f.telegram_chat.trim() ? 1 : 0), 2)
    info.bot = mark(!f.telegram_token.trim() && !f.webhook.trim() ? 1 : 0, 2)
    info.buttons = mark(f.tg_buttons && ['conflict', 'error'].includes(cfg.tg_poll.status) ? 1 : 0, 2)
  }
  info.srv = mark(scopedSrv, 1)
  info.site = mark(scopedSite, 1)
  info.delivery = mark(deliveryCount ?? deliveryBad, 2)

  const cur = SECS.find((s) => s.id === sec) ?? SECS[0]
  const state = !cfg
    ? null
    : f?.muted
      ? { dot: 'warn', text: t('⏸ Алерты на паузе') }
      : cfg.enabled
        ? { dot: 'ok', text: t('Каналы настроены') }
        : { dot: 'bad', text: t('Каналы не настроены') }
  const paused = !!cfg && pauseOn(cfg.dup_pause)

  return (
    <div className="modal-backdrop">
      <div role="dialog" aria-labelledby={titleId} aria-modal="true" className="card modal alerts-modal" onClick={(e) => e.stopPropagation()}>
        <div className="al-head">
          <h3 id={titleId}>{t('Алерты')}</h3>
          {state && (
            <span className="al-state muted small">
              <span className={`lk-dot lk-dot-${state.dot}`} />
              {state.text}
            </span>
          )}
          {paused && cfg && (
            <span className="al-state al-state-pause small" title={t('Копии алертов групп в основной чат не идут')}>
              {t('⏸ Копии на паузе {when}', { when: untilText(cfg.dup_pause, cfg.tz, lang, t) })}
            </span>
          )}
          <button className="ghost" onClick={close}>
            {t('Закрыть')}
          </button>
        </div>

        <div className="al-body">
          <CardNav secs={SECS} active={cur.id} info={info} onGo={go} />
          <div className="al-main" ref={mainRef}>
            <div className="srv-main-head">
              <h4>{t(cur.label)}</h4>
            </div>
            <p className="muted small al-lead">{t(LEAD[cur.id])}</p>
            {!f || !cfg ? (
              err ? <p className="form-error small">{err}</p> : <p className="muted small">{t('загрузка…')}</p>
            ) : (
              <div className="srv-sec">
                {cur.id === 'delivery' && <AlertDeliveryStatus onUnauthorized={onUnauthorized} onCount={deliveryLoaded} />}
                {cur.id === 'where' && (
                  <>
                    {!f.telegram_token.trim() && (
                      <div className="al-note al-note-warn">
                        <span>{t('Сначала укажите токен бота: без него в Telegram ничего не уйдет.')}</span>
                        <button className="ghost small" onClick={() => go('bot')}>
                          {t('Бот и адрес API')} ›
                        </button>
                      </div>
                    )}
                    <DupPauseBar cfg={cfg} onSet={dupPause} />
                    <RouteMap
                      f={f}
                      groups={cfg.route_groups}
                      paused={paused}
                      onToggle={(keys, on) => {
                        const by = { ...(f.routes.main_by ?? {}) }
                        // совпадающее с общим выбором не храним: его меняет переключатель ниже
                        for (const k of keys) {
                          if (on === (f.routes.main === 'all')) delete by[k]
                          else by[k] = on
                        }
                        set({ routes: { ...f.routes, main_by: by } })
                      }}
                    />
                    {scopedSrv + scopedSite > 0 && (
                      <ScopedNote
                        n={scopedSrv + scopedSite}
                        onUnscope={() => {
                          if (srv) editSrv(unscopeRules(srv))
                          if (site) editSite(unscopeRules(site))
                        }}
                      />
                    )}
                    <MainChat f={f} set={set} />
                    <RoutesForm
                      routes={f.routes}
                      groups={cfg.route_groups}
                      state={cfg.routes_state}
                      onChange={(routes) => set({ routes })}
                      onTest={testRoute}
                    />
                  </>
                )}

                {cur.id === 'bot' && (
                  <>
                    <label className="field">
                      <span>{t('Токен бота')}</span>
                      <input
                        value={f.telegram_token}
                        onChange={(e) => set({ telegram_token: e.target.value })}
                        placeholder="123456:ABC…"
                      />
                    </label>
                    <label className="field">
                      <span>{t('Адрес API (для обхода блокировок)')}</span>
                      <input
                        value={f.telegram_api}
                        onChange={(e) => set({ telegram_api: e.target.value })}
                        placeholder="https://api.telegram.org"
                      />
                    </label>
                    <p className="muted small">
                      {t('Свой прокси/зеркало Bot API, если api.telegram.org недоступен. Пусто = по умолчанию.')}
                    </p>
                  </>
                )}

                {cur.id === 'hook' && (
                  <label className="field">
                    <span>URL</span>
                    <input value={f.webhook} onChange={(e) => set({ webhook: e.target.value })} placeholder="https://…" />
                  </label>
                )}

                {cur.id === 'buttons' && (
                  <>
                    <label className="check-toggle">
                      <input type="checkbox" checked={f.tg_buttons} onChange={(e) => set({ tg_buttons: e.target.checked })} />
                      <span>
                        <b>{t('Кнопки под алертами и команды боту')}</b>
                        <span className="muted small">
                          {t('Под алертом: заглушить на час, до утра или насовсем, «взял». Команды в чате: /status, /mutes, /id. Панель сама читает сообщения бота: если этого бота уже читает другая программа или вторая панель, заведите для панели отдельного бота.')}
                        </span>
                      </span>
                    </label>
                    {f.tg_buttons ? (
                      <>
                        <label className="field al-narrow">
                          <span>{t('Часовой пояс («до утра» = до 9:00)')}</span>
                          <input value={f.tz} onChange={(e) => set({ tz: e.target.value })} placeholder="Europe/Moscow" />
                        </label>
                        <TgPollState poll={cfg.tg_poll} />
                        <EscalationForm
                          esc={f.escalation}
                          users={cfg.esc_candidates}
                          onChange={(escalation) => set({ escalation })}
                        />
                      </>
                    ) : (
                      <p className="muted small">
                        {t('Эскалация работает вместе с кнопками: алерт повторяется, пока никто не нажал «взял».')}
                      </p>
                    )}
                  </>
                )}

                {cur.id === 'flood' && (
                  <>
                    <label className="field al-narrow">
                      <span>{t('Группировать при ≥ N алертов за цикл (0 = выкл)')}</span>
                      <input
                        type="number"
                        min={0}
                        max={1000}
                        value={f.flood_threshold}
                        onChange={(e) => set({ flood_threshold: Math.min(1000, Math.max(0, Number(e.target.value) || 0)) })}
                      />
                    </label>
                    <p className="muted small">
                      {t('При массовых событиях (упал стек/аплинк) шлём один дайджест вместо потока сообщений.')}
                    </p>
                    <label className="check-toggle">
                      <input type="checkbox" checked={f.muted} onChange={(e) => set({ muted: e.target.checked })} />
                      <span>
                        <b>{t('Не слать алерты (пауза)')}</b>
                        <span className="muted small">
                          {t('Временно тушит все уведомления. Инциденты продолжают фиксироваться.')}
                        </span>
                      </span>
                    </label>
                  </>
                )}

                {cur.id === 'srv' && <AlertRulesList data={srv} saved={saved.srv} onChange={editSrv} />}
                {cur.id === 'site' && (
                  <AlertRulesList
                    data={site}
                    saved={saved.site}
                    onChange={editSite}
                    hint={t('По умолчанию алерт выглядит так: «адрес 🔴 — имя-ссылкой на монитор — текст ошибки». Свой текст в поле выше отключает адрес и ссылку.')}
                  />
                )}
              </div>
            )}
          </div>
        </div>

        <div className="al-foot">
          {err ? (
            <span className="form-error small">{err}</span>
          ) : msg ? (
            <span className="form-ok small">{msg}</span>
          ) : dirty ? (
            <span className="al-dirty small">
              <span className="lk-dot lk-dot-warn" />
              {t('Есть несохраненные изменения')}
            </span>
          ) : null}
          <span className="al-foot-btns">
            <button className="ghost" onClick={test} disabled={busy || !f}>
              {t('Тест')}
            </button>
            <button onClick={save} disabled={busy || !dirty}>
              {busy ? t('…') : t('Сохранить')}
            </button>
          </span>
        </div>
      </div>
    </div>
  )
}

// Карта "группа -> куда уходят ее алерты": видно сразу, не теряется ли что-то. У группы со своим
// чатом "Основной чат" - кнопка: идет ли копия ее алертов в основной чат
function RouteMap({
  f,
  groups,
  paused,
  onToggle,
}: {
  f: AlertForm
  groups: AlertConfig['route_groups']
  paused: boolean
  onToggle: (keys: string[], on: boolean) => void
}) {
  const { t } = useI18n()
  const hasMain = !!f.telegram_chat.trim()
  const chats = f.routes.chats.filter((c) => c.chat.trim())
  const by = f.routes.main_by ?? {}
  type Row = { g: string; kind: string; hit: string[]; copy: boolean; keys: string[] }
  const to = (g: string, field: 'server_groups' | 'site_groups') => {
    const k = `${field === 'server_groups' ? 'srv' : 'site'}:${g}`
    const hit = chats.filter((c) => c[field].includes(g)).map((c) => c.name.trim() || c.chat)
    return { hit, copy: by[k] ?? f.routes.main === 'all', key: k }
  }
  const rows: Row[] = []
  for (const g of [...new Set([...groups.servers, ...groups.sites])]) {
    const s = groups.servers.includes(g) ? to(g, 'server_groups') : null
    const w = groups.sites.includes(g) ? to(g, 'site_groups') : null
    const same = s && w && key(s.hit) === key(w.hit) && (!s.hit.length || s.copy === w.copy)
    if (s && w && same) rows.push({ g, kind: t('серверы и сайты'), hit: s.hit, copy: s.copy, keys: [s.key, w.key] })
    else {
      if (s) rows.push({ g, kind: t('серверы'), hit: s.hit, copy: s.copy, keys: [s.key] })
      if (w) rows.push({ g, kind: t('сайты'), hit: w.hit, copy: w.copy, keys: [w.key] })
    }
  }
  rows.push({ g: t('Без группы'), kind: t('серверы и сайты'), hit: [], copy: true, keys: [] })
  rows.push({ g: t('Общие алерты'), kind: t('про саму панель'), hit: [], copy: true, keys: [] })
  const canToggle = hasMain && rows.some((r) => r.hit.length)
  return (
    <div className="al-flow">
      {rows.map((r) => {
        const lost = !r.hit.length && !hasMain
        return (
          <div key={`${r.g}/${r.kind}`} className={`al-flow-row${lost ? ' al-flow-lost' : ''}`}>
            <span className="al-flow-g">
              <b>{r.g}</b>
              <span className="muted small">{r.kind}</span>
            </span>
            <span className="al-flow-ar">→</span>
            <span className="al-flow-to">
              {lost ? (
                <span className="t-down small">{t('никуда')}</span>
              ) : (
                <>
                  {hasMain && !r.hit.length && <span className="al-dest al-dest-main">{t('Основной чат')}</span>}
                  {hasMain && r.hit.length > 0 && (
                    <button
                      type="button"
                      className={`al-dest al-dest-main al-dest-btn${r.copy ? '' : ' al-dest-off'}${r.copy && paused ? ' al-dest-paused' : ''}`}
                      aria-pressed={r.copy}
                      title={
                        r.copy
                          ? paused
                            ? t('Копия идет в основной чат, сейчас на паузе. Нажмите, чтобы выключить совсем')
                            : t('Копия идет в основной чат. Нажмите, чтобы выключить')
                          : t('Копии в основном чате нет. Нажмите, чтобы включить')
                      }
                      onClick={() => onToggle(r.keys, !r.copy)}
                    >
                      {t('Основной чат')}
                      {r.copy && paused ? ' ⏸' : ''}
                    </button>
                  )}
                  {r.hit.map((d) => (
                    <span key={d} className="al-dest">
                      {d}
                    </span>
                  ))}
                </>
              )}
            </span>
          </div>
        )
      })}
      {canToggle && (
        <p className="muted small">
          {t('Нажмите "Основной чат" в строке группы, чтобы выключить или вернуть копию ее алертов в основной чат.')}
        </p>
      )}
      {f.webhook.trim() && <p className="muted small">{t('Webhook получает все алерты, без деления по группам.')}</p>}
    </div>
  )
}

const pauseOn = (p: DupPause | undefined) => !!p?.on && (!p.until || new Date(p.until).getTime() > Date.now())

// Пауза копий: человек сидит в чате группы и не хочет видеть те же алерты второй раз в основном
// чате. На время, сразу, без "Сохранить"; время вышло - копии вернулись сами
function DupPauseBar({ cfg, onSet }: { cfg: AlertConfig; onSet: (op: '2h' | 'morning' | 'forever' | 'off') => void }) {
  const { t, lang } = useI18n()
  const routed = cfg.routes.chats.some((c) => c.server_groups.length || c.site_groups.length)
  if (!cfg.telegram_token || !cfg.telegram_chat || !routed) return null
  const crit = cfg.tg_buttons
    ? t('Критичное (сервер недоступен, критичный диск) придет и туда, если в чате группы за 10 минут никто не нажмет "взял".')
    : t('Критичное (сервер недоступен, критичный диск) все равно придет и туда.')
  if (pauseOn(cfg.dup_pause))
    return (
      <div className="al-note al-note-warn al-dup">
        <span>
          <b>{t('⏸ Копии в основной чат на паузе {when}', { when: untilText(cfg.dup_pause, cfg.tz, lang, t) })}</b>
          <br />
          {t('Алерты групп со своим чатом приходят только туда.')} {crit}
        </span>
        <button className="small" onClick={() => onSet('off')}>
          {t('Вернуть копии')}
        </button>
      </div>
    )
  return (
    <div className="al-box al-dup">
      <div className="al-box-head">
        <b>{t('Не дублировать в основной чат')}</b>
        <span className="al-box-acts">
          <button className="ghost small" onClick={() => onSet('2h')}>
            {t('на 2 ч')}
          </button>
          <button className="ghost small" onClick={() => onSet('morning')}>
            {t('до утра')}
          </button>
          <button className="ghost small" onClick={() => onSet('forever')}>
            {t('пока не включу')}
          </button>
        </span>
      </div>
      <span className="muted small">
        {t('Когда сидите в чате группы: ее алерты не придут в основной чат второй раз. Время выйдет - копии вернутся сами.')}{' '}
        {crit}
        {cfg.tg_buttons && ' ' + t('В Telegram то же делает команда /copies в основном чате.')}
      </span>
    </div>
  )
}

function MainChat({ f, set }: { f: AlertForm; set: (p: Partial<AlertForm>) => void }) {
  const { t } = useI18n()
  const routes = f.routes
  return (
    <div className="al-box">
      <div className="al-box-head">
        <b>{t('Основной чат')}</b>
      </div>
      <label className="field al-narrow">
        <span>Chat ID</span>
        <input value={f.telegram_chat} onChange={(e) => set({ telegram_chat: e.target.value })} placeholder="-1001234567890" />
      </label>
      {routes.chats.length > 0 && (
        <div className="field route-main">
          <span>{t('Основной чат получает')}</span>
          <div className="win-switch">
            <button
              type="button"
              className={`win-btn${routes.main === 'all' ? ' win-btn-active' : ''}`}
              onClick={() => set({ routes: { ...routes, main: 'all', main_by: {} } })}
            >
              {t('все алерты')}
            </button>
            <button
              type="button"
              className={`win-btn${routes.main === 'rest' ? ' win-btn-active' : ''}`}
              onClick={() => set({ routes: { ...routes, main: 'rest', main_by: {} } })}
            >
              {t('только остальное')}
            </button>
          </div>
          <span className="muted small">
            {routes.main === 'rest'
              ? t('Алерты групп, у которых есть свой чат, в основной чат не попадают. Туда идут остальные группы, серверы без группы и общие алерты панели.')
              : t('Основной чат получает все алерты, а чаты по группам - копии про свои группы.')}
            {Object.keys(routes.main_by ?? {}).length > 0 &&
              ' ' +
                t('Кроме групп, выбранных в строке группы выше: {list}.', {
                  list: [...new Set(Object.keys(routes.main_by ?? {}).map((k) => k.slice(k.indexOf(':') + 1)))].join(', '),
                })}
          </span>
        </div>
      )}
    </div>
  )
}

// Как идет чтение бота: после сохранения галки опрос стартует в течение 20 секунд.
function TgPollState({ poll }: { poll: AlertConfig['tg_poll'] }) {
  const { t } = useI18n()
  if (poll.status === 'ok')
    return (
      <p className="muted small">
        <span className="sdot sdot-up" /> {t('Бот {bot} читается, кнопки работают', { bot: poll.bot })}
      </p>
    )
  if (poll.status === 'conflict')
    return (
      <p className="form-error">
        {t('Этого бота уже читает другая программа или панель. Заведите для панели отдельного бота у @BotFather и укажите его токен.')}
      </p>
    )
  if (poll.status === 'error')
    return <p className="form-error">{t('Бот не отвечает: {err}', { err: poll.error })}</p>
  return <p className="muted small">{t('Опрос бота запустится в течение 20 секунд после сохранения.')}</p>
}

// виды алертов, которые имеет смысл повторять: то, что ломает работу прямо сейчас
const ESC_KINDS: [string, string][] = [
  ['down', 'Сайт недоступен'],
  ['offline', 'Сервер недоступен'],
  ['disk', 'Диск'],
  ['disk_health', 'Диск: поломка'],
  ['fs_readonly', 'Диск: раздел только для чтения'],
  ['units', 'Systemd: упал юнит'],
  ['ssl', 'Сертификат'],
  ['kube_node', 'Kubernetes: нода не готова или под давлением'],
  ['backup_failed', 'Бэкап: ошибка'],
]

function EscalationForm({
  esc,
  users,
  onChange,
}: {
  esc: Escalation
  users: AlertConfig['esc_candidates']
  onChange: (e: Escalation) => void
}) {
  const { t } = useI18n()
  const set = (p: Partial<Escalation>) => onChange({ ...esc, ...p })
  const toggle = (list: string[], v: string, on: boolean) =>
    on ? [...list.filter((x) => x !== v), v] : list.filter((x) => x !== v)
  return (
    <div className="al-box">
      <label className="check-toggle">
        <input type="checkbox" checked={esc.enabled} onChange={(e) => set({ enabled: e.target.checked })} />
        <span>
          <b>{t('Эскалация')}</b>
          <span className="muted small">
            {t('Если на алерт никто не нажал «взял» и беда не ушла, повторить его в другой чат или выбранным людям в личку.')}
          </span>
        </span>
      </label>
      {esc.enabled && (
        <>
          <div className="form-grid">
            <label className="field">
              <span>{t('Через, минут')}</span>
              <input
                type="number"
                min={5}
                max={720}
                value={esc.after_min}
                onChange={(e) => set({ after_min: Math.min(720, Math.max(5, Number(e.target.value) || 15)) })}
              />
            </label>
            <label className="field">
              <span>{t('Сколько раз повторить')}</span>
              <input
                type="number"
                min={1}
                max={5}
                value={esc.repeat}
                onChange={(e) => set({ repeat: Math.min(5, Math.max(1, Number(e.target.value) || 1)) })}
              />
            </label>
            <label className="field">
              <span>{t('Чат эскалации (ID, можно пусто)')}</span>
              <input value={esc.chat} onChange={(e) => set({ chat: e.target.value })} placeholder="-1001234567890" />
            </label>
          </div>
          <div className="form-grid">
            <div className="field">
              <span>{t('Кому в личку')}</span>
              {users.map((u) => (
                <label key={u.username} className="tg-row">
                  <input
                    type="checkbox"
                    disabled={!u.linked}
                    checked={esc.users.includes(u.username)}
                    onChange={(e) => set({ users: toggle(esc.users, u.username, e.target.checked) })}
                  />
                  {u.username}
                  {!u.linked && <span className="muted small"> {t('(Telegram не привязан)')}</span>}
                </label>
              ))}
            </div>
            <div className="field">
              <span>{t('Какие алерты повторять')}</span>
              {ESC_KINDS.map(([k, label]) => (
                <label key={k} className="tg-row">
                  <input
                    type="checkbox"
                    checked={esc.kinds.includes(k)}
                    onChange={(e) => set({ kinds: toggle(esc.kinds, k, e.target.checked) })}
                  />
                  {t(label)}
                </label>
              ))}
            </div>
          </div>
        </>
      )}
    </div>
  )
}

const NEW_ROUTE: AlertRoute = { name: '', chat: '', server_groups: [], site_groups: [] }

// Чаты по группам: разработчикам проекта - алерты только его серверов и сайтов, а основной чат
// получает все или только то, что никуда больше не ушло.
function RoutesForm({
  routes,
  groups,
  state,
  onChange,
  onTest,
}: {
  routes: AlertRoutes
  groups: AlertConfig['route_groups']
  state: AlertConfig['routes_state']
  onChange: (r: AlertRoutes) => void
  onTest: (chat: string) => Promise<string | null>
}) {
  const { t, lang } = useI18n()
  // итог проверки - у самого чата, а не у его места в списке: чат убрали или добавили, и места сдвинулись
  const [tested, setTested] = useState<Record<string, string>>({})
  const [busy, setBusy] = useState<number | null>(null)
  const setChat = (i: number, p: Partial<AlertRoute>) =>
    onChange({ ...routes, chats: routes.chats.map((c, j) => (j === i ? { ...c, ...p } : c)) })
  const toggle = (list: string[], v: string) => (list.includes(v) ? list.filter((x) => x !== v) : [...list, v])
  // группа могла пропасть с серверов, а в чате остаться - показываем и ее, чтобы можно было снять
  const names = (all: string[], mine: string[]) => [...all, ...mine.filter((g) => !all.includes(g))]
  const test = async (i: number) => {
    setBusy(i)
    const chat = routes.chats[i].chat.trim()
    const err = await onTest(chat)
    if (err !== null) setTested((x) => ({ ...x, [chat]: err || 'ok' }))
    setBusy(null)
  }
  const pick = (i: number, field: 'server_groups' | 'site_groups', all: string[]) => {
    const mine = routes.chats[i][field]
    const list = names(all, mine)
    if (!list.length) return <span className="muted small">{t('групп нет')}</span>
    return list.map((g) => {
      const on = mine.includes(g)
      return (
        <button
          key={g}
          type="button"
          className={`al-chip${on ? ' al-chip-on' : ''}`}
          aria-pressed={on}
          onClick={() => setChat(i, { [field]: toggle(mine, g) })}
        >
          {on ? `✓ ${g}` : g}
        </button>
      )
    })
  }
  return (
    <>
      {routes.chats.map((c, i) => (
        <div key={i} className="al-box">
          <div className="al-box-head">
            <b>{c.name.trim() || t('Чат для групп')}</b>
            <span className="al-box-acts">
              <button className="ghost small" disabled={!c.chat.trim() || busy !== null} onClick={() => test(i)}>
                {busy === i ? t('…') : t('Проверить')}
              </button>
              <button
                className="ghost small"
                onClick={() => onChange({ ...routes, chats: routes.chats.filter((_, j) => j !== i) })}
              >
                {t('Убрать')}
              </button>
            </span>
          </div>
          <div className="form-grid">
            <label className="field">
              <span>{t('Название')}</span>
              <input value={c.name} placeholder={t('напр. Разработка')} onChange={(e) => setChat(i, { name: e.target.value })} />
            </label>
            <label className="field">
              <span>Chat ID</span>
              <input value={c.chat} placeholder="-1001234567890" onChange={(e) => setChat(i, { chat: e.target.value })} />
            </label>
          </div>
          <div className="al-pick">
            <span className="muted small">{t('Группы серверов')}</span>
            <div className="al-chips">{pick(i, 'server_groups', groups.servers)}</div>
          </div>
          <div className="al-pick">
            <span className="muted small">{t('Группы сайтов')}</span>
            <div className="al-chips">{pick(i, 'site_groups', groups.sites)}</div>
          </div>
          {state[c.chat] && !tested[c.chat.trim()] && (
            <p className="form-error small">
              {t('Последнее сообщение чат не принял ({at}): {err}. Такие алерты уходят в основной чат.', {
                at: new Date(state[c.chat].at).toLocaleString(uiLocale()),
                // как и ошибки "Теста": бэкенд пишет отказ чата по-русски (alerts.py _TG_HINTS)
                err: backendFor(lang, state[c.chat].err),
              })}
            </p>
          )}
          {tested[c.chat.trim()] && tested[c.chat.trim()] !== 'ok' && <p className="form-error small">{tested[c.chat.trim()]}</p>}
          {tested[c.chat.trim()] === 'ok' && <p className="form-ok small">{t('Проверочное сообщение отправлено.')}</p>}
        </div>
      ))}
      {/* больше 20 чатов бэкенд не принимает */}
      {routes.chats.length < 20 && (
        <button
          className="ghost al-add"
          onClick={() => onChange({ ...routes, chats: [...routes.chats, { ...NEW_ROUTE }] })}
        >
          {t('+ Чат для групп')}
        </button>
      )}
      <p className="muted small">
        {t('Алерты серверов и сайтов из выбранных групп уходят в отдельный чат: например, разработчикам - только про их проект. Бота нужно добавить в этот чат. Id группы видно в Telegram, а если включены команды боту, бот подскажет его в ответ на /id.')}
      </p>
    </>
  )
}
