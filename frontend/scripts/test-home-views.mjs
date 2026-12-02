// Home page in three views (command center, fleet map, triage inbox) and the interface settings window.
// Run against the built frontend on loopback (npx vite preview --host 127.0.0.1 --port 5334) with PW_CHROME
// set to a local Chrome executable. Every /api request is answered by synthetic fixtures.
// KERVAX_TEST_SCREENSHOTS saves screenshots, KERVAX_TEST_ONLY runs the scenarios whose name matches.
import assert from 'node:assert/strict'
import { mkdir, writeFile } from 'node:fs/promises'
import path from 'node:path'
import { chromium } from 'playwright-core'

const base = new URL(process.env.KERVAX_TEST_BASE_URL || 'http://127.0.0.1:5334').origin
assert(['127.0.0.1', 'localhost', '[::1]'].includes(new URL(base).hostname), 'Use a local frontend')
const out = process.env.KERVAX_TEST_SCREENSHOTS
if (out) await mkdir(out, { recursive: true })
const only = process.env.KERVAX_TEST_ONLY ? new RegExp(process.env.KERVAX_TEST_ONLY) : null
const VIEWS = ['command', 'map', 'inbox']

const ago = (minutes) => new Date(Date.now() - minutes * 60_000).toISOString()
const ahead = (minutes) => new Date(Date.now() + minutes * 60_000).toISOString()
const caps = { alert_recheck: true }
const check = (id, name, fields = {}) => ({
  id, name, type: 'http', target: `https://${name}`, enabled: true, group_name: '',
  last_status: 'up', check_ssl: false, check_domain: false, ...fields,
})
const server = (id, name, fields = {}) => ({
  id, name, hostname: name, online: true, enabled: true, group_name: '', last_seen: ago(1),
  last_report: {}, problems: [], backup_not_required: true, ...fields,
})
const prob = (kind, level, text, fields = {}) => ({ kind, level, text, sec: kind, mute: kind, since: ago(30), ...fields })

// ---------- fleet: about 25 active problems in every section ----------
const fleetChecks = [
  check(1, 'shop.example.com', { last_status: 'down', last_message: 'HTTP 503', last_change: ago(18) }),
  check(2, 'api.example.com', { last_status: 'down', last_message: 'timeout 10 s', last_change: ago(42) }),
  check(3, 'blog.example.net', { last_status: 'degraded', last_message: 'p95 2.8 s' }),
  check(4, 'auth.example.org', { check_ssl: true, ssl_days: 2, ssl_warn_days: [14] }),
  check(5, 'media.example.net', { check_ssl: true, ssl_days: 11, ssl_warn_days: [14] }),
  check(6, 'docs.example.org', { check_domain: true, domain_days: 21, domain_warn_days: [30] }),
  check(7, 'archive.example.com', { last_status: 'down', last_message: 'HTTP 504',
    known_issue: { text: 'Storage migration is planned', at: ago(300), by: 'demo-admin' } }),
  check(8, 'status.example.com'),
  check(9, 'cdn.example.net'),
  check(10, 'portal.example.org', { last_status: 'degraded', last_message: 'HTTP 429 from time to time' }),
]
const fleetSrv = (id, name, fields = {}) => server(id, name, {
  agent_version: '2.71', agent_can_update: true, target_agent_version: '', country: 'FI',
  last_report: { caps }, alert_mutes: [], alert_snoozes: {}, ...fields,
})
const sw = (i) => ({ sw_advice: [{ key: 'sw-eol', level: 2, name: 'PHP 7.4', what: 'PHP 7.4', text: 'PHP 7.4 is out of support' }],
  home_mutes: { 'sw-eol': `home:sw-eol@fixture-${i}` } })
const lastNight = (() => {
  // the backup finished at 10:30 on the last past day, later than its window that ends at 8:00
  const d = new Date()
  d.setHours(10, 30, 0, 0)
  if (d.getTime() > Date.now()) d.setDate(d.getDate() - 1)
  return d.getTime() / 1000
})()
const fleetServers = [
  fleetSrv(1, 'web-front-01', { alert_since: { disk: ago(30), mem: ago(30) },
    problems: [prob('disk', 2, 'Disk / is 97% full'), prob('mem', 1, 'Memory is 88% used')] }),
  fleetSrv(2, 'db-main-01', { online: false, last_seen: ago(12), offline_probe: { state: 'silent' } }),
  fleetSrv(3, 'app-worker-02', {
    docker_alerts: { 'invoice-worker': 'down' }, docker_since: { 'invoice-worker': ago(15) },
    last_report: { caps, docker: { present: true, access: true, containers: [
      { name: 'invoice-worker', state: 'exited' }, { name: 'frontend', state: 'running' }] } },
  }),
  fleetSrv(4, 'app-worker-03', {
    ...sw(0),
    docker_alerts: { 'mail-relay': 'loop' },
    last_report: { caps, docker: { present: true, access: true, containers: [
      { name: 'mail-relay', state: 'restarting' }, { name: 'api', state: 'running' }] } },
  }),
  fleetSrv(5, 'kube-node-01', { problems: [
    prob('flux', 1, 'Flux did not sync the configuration', { section: 'kuber', sec: 'flux' }),
    prob('kube_pods', 2, 'Pods in CrashLoopBackOff: payments-7d9 (3)', { section: 'kuber', sec: 'pods' }),
  ] }),
  fleetSrv(6, 'backup-srv-01', { backup_not_required: false, backup_state: { reason: 'repository is locked' },
    last_report: { caps, backup: { present: true, configured: true, metric_present: true, success: 0,
      last_backup_ts: Date.now() / 1000 - 3600 } } }),
  fleetSrv(7, 'backup-srv-02', { backup_not_required: false, backup_deadline_hour: 8,
    last_report: { caps, backup: { present: true, configured: true, metric_present: true, success: 1,
      started_ts: lastNight - 8.5 * 3600, last_backup_ts: lastNight } } }),
  fleetSrv(8, 'cache-01'),
  fleetSrv(9, 'log-collector-02', { problems: [prob('mem', 1, 'Memory is 91% used')],
    known_issues: { mem: { text: 'Collector buffers grow until the nightly restart', at: ago(600), by: 'demo-admin' } } }),
  fleetSrv(10, 'web-front-02', { ...sw(1), problems: [prob('cpu', 1, 'CPU load 93% for 15 min')] }),
  fleetSrv(11, 'web-front-03', { ...sw(2), problems: [prob('cert', 2, 'Certificate /etc/ssl/site.pem expired')] }),
  fleetSrv(12, 'queue-01', { problems: [prob('queue', 1, 'Queue orders.created: 12 400 messages waiting')],
    alert_snoozes: { cpu: ahead(180) } }),
  fleetSrv(13, 'mail-01', { problems: [prob('ntp', 1, 'Clock is off by 4.2 s')] }),
  fleetSrv(14, 'proxy-01', { problems: [prob('conntrack', 2, 'conntrack table is 96% full')],
    alert_snoozes: { disk: ahead(60) }, mute_over: { disk: { at: ago(5) } } }),
  fleetSrv(15, 'worker-05', { agent_version: '2.10',
    problems: [prob('disk', 1, 'Disk /var is 86% full'), prob('temp', 1, 'CPU temperature 84 C')] }),
  fleetSrv(16, 'search-01', { problems: [prob('svc', 2, 'Unit opensearch.service failed', { section: 'services', sec: 'units' })] }),
]
const fleet = {
  checks: fleetChecks, servers: fleetServers, incidents: 2, agentRelease: { version: '2.71' },
  discovered: {
    domains: ['new-shop.example.com', 'promo.example.net', 'help.example.org'].map((domain) => ({ domain, servers: ['web-front-02'] })),
    hosts: {}, ignored: [], groups: [],
  },
  probe: [{
    check_id: 10, name: 'portal.example.org', host: 'portal.example.org', message: 'HTTP 403', kind: 'local', code: 403,
    server_id: 10, server_name: 'web-front-02', reason: 'inside_up', outside: 'code', since: ago(240),
  }],
  coverage: [{ kind: 'server', id: 8, name: 'cache-01', group: 'staging', reason_code: 'group_out', fixable: true }],
}

// ---------- queue: a compact set with every kind of row ----------
const queueChecks = [
  check(1, 'checkout.example.test', { last_status: 'down', last_message: 'HTTP 503' }),
  check(2, 'auth.example.test', { check_ssl: true, ssl_days: 2, ssl_warn_days: [14] }),
  check(3, 'portal.example.test', { last_status: 'degraded', last_message: 'p95 2,8 с' }),
  check(4, 'media.example.test', { check_ssl: true, ssl_days: 12, ssl_warn_days: [14] }),
  check(5, 'archive.example.test', { last_status: 'down', last_message: 'HTTP 504',
    known_issue: { text: 'Запланирована миграция хранилища', at: ago(180) } }),
  check(6, 'status.example.test'),
]
const queueServers = [
  server(11, 'edge-01', { online: false, last_seen: ago(7), offline_probe: { state: 'silent' } }),
  server(12, 'apps-02', {
    docker_alerts: { 'invoice-worker': 'down' }, docker_since: { 'invoice-worker': ago(15) },
    last_report: { docker: { present: true, access: true, containers: [
      { name: 'invoice-worker', state: 'exited' }, { name: 'frontend', state: 'running' },
    ] } },
    problems: [{ kind: 'mem', level: 1, text: 'Память занята на 88%', since: ago(24), sec: 'mem' }],
  }),
  server(13, 'cluster-01', {
    last_report: { kube: { present: true, access: true, pods: [{ phase: 'Running' }] } },
    problems: [{ kind: 'flux', level: 1, text: 'Flux не синхронизировал конфигурацию',
      since: ago(41), section: 'kuber', sec: 'flux' }],
  }),
  server(14, 'backup-01', {
    backup_growth: { ts: Date.parse(ago(125)) / 1000, text: 'Размер бэкапа вырос в 3 раза' },
  }),
  server(15, 'apps-03'),
]
const queue = { checks: queueChecks, servers: queueServers }
const demo = check(10, 'Demo monitor', { target: 'https://monitor.example.test', last_status: 'down', last_message: 'HTTP 503' })

// ---------- stand: one browser context with fixtures ----------
const browser = await chromium.launch({ headless: true, executablePath: process.env.PW_CHROME })
const scenarios = []
const results = []
const scenario = (name, run, opts) => { if (!only || only.test(name)) scenarios.push({ name, run, opts }) }

async function respond(route, url, method, body, state, opts) {
  const { pathname } = url
  if (state.fail.has(pathname)) return route.fulfill({ status: 500, json: { detail: 'Synthetic failure' } })
  const srv = (id) => state.servers.find((s) => s.id === Number(id))
  const write = () => state.writes.push({ pathname, method, body })
  let m
  if (pathname === '/api/alert-rechecks') {
    if (method === 'POST') {
      const job = { ...body, id: String(state.jobs.length + 1), status: 'remains', message: '', created_at: ago(0) }
      state.jobs.push(job)
      return route.fulfill({ json: job })
    }
    const ids = url.searchParams.getAll('id')
    return route.fulfill({ json: ids.length ? state.jobs.filter((job) => ids.includes(job.id)) : state.jobs })
  }
  if ((m = /^\/api\/servers\/(\d+)\/known\/(\w+)$/.exec(pathname)) && method !== 'GET') {
    const target = srv(m[1])
    write()
    const known = { ...target.known_issues }
    if (method === 'DELETE') delete known[m[2]]
    else known[m[2]] = { text: body.text, at: ago(0) }
    target.known_issues = known
    return route.fulfill({ json: target })
  }
  if ((m = /^\/api\/checks\/(\d+)\/known$/.exec(pathname)) && method === 'DELETE') {
    const target = state.checks.find((c) => c.id === Number(m[1]))
    write()
    target.known_issue = null
    return route.fulfill({ json: target })
  }
  if ((m = /^\/api\/servers\/(\d+)\/alert-mutes$/.exec(pathname)) && method === 'POST') {
    const target = srv(m[1])
    write()
    target.alert_mutes = [...(target.alert_mutes ?? []).filter((key) => !body.remove.includes(key)), ...body.add]
    return route.fulfill({ json: target })
  }
  if ((m = /^\/api\/servers\/(\d+)\/snooze-alert$/.exec(pathname)) && method === 'POST') {
    const target = srv(m[1])
    write()
    target.alert_snoozes = { ...target.alert_snoozes, [body.kind]: ahead(body.hours * 60) }
    return route.fulfill({ json: target })
  }
  if ((m = /^\/api\/checks\/(\d+)\/expiry-snooze$/.exec(pathname)) && method === 'POST') {
    const target = state.checks.find((c) => c.id === Number(m[1]))
    write()
    target.expiry_snooze = body.mode === null ? null : { [body.kind]: { mode: body.mode, days: 14 } }
    return route.fulfill({ json: target })
  }
  if ((m = /^\/api\/servers\/(\d+)$/.exec(pathname)) && method === 'PATCH') {
    const target = srv(m[1])
    write()
    Object.assign(target, body, { helper_rollout: !body.skip_kervax_updates })
    return route.fulfill({ json: target })
  }
  if (pathname === '/api/checks/discovered/ignore') {
    write()
    const found = state.discovered
    found.ignored = body.ignore ? [...found.ignored, ...body.domains] : found.ignored.filter((d) => !body.domains.includes(d))
    return route.fulfill({ json: { updated: body.domains.length } })
  }
  if (pathname === '/api/checks/adopt') {
    write()
    const [domain] = body.domains
    state.discovered.hosts[domain] = 2
    return route.fulfill({ json: { created: 1, skipped: [], local: 0, group_name: '', hosts: state.discovered.hosts,
      items: [{ domain, check_id: 2, local: false, server: '', path: '', expected_status: '', reason: '', problem: '' }] } })
  }
  if (pathname === '/api/checks/overview' && opts.waitForSites) await opts.waitForSites
  const checks = state.checks
  const json = {
    '/api/auth/me': state.me,
    '/api/checks/overview': {
      total: checks.length, checks, open_incidents: opts.incidents ?? 0,
      up: checks.filter((c) => c.last_status === 'up').length,
      down: checks.filter((c) => c.last_status === 'down').length,
      partial: checks.filter((c) => c.last_status === 'degraded').length,
    },
    '/api/checks': checks,
    '/api/servers': state.servers,
    '/api/servers/agent-release': opts.agentRelease ?? {},
    '/api/servers/fleet-rollout': opts.rollout ? opts.rollout(state) : {},
    '/api/checks/discovered': state.discovered,
    '/api/checks/discovered/probe': { items: [] },
    '/api/checks/discovered/probes': { items: [] },
    '/api/checks/local-probe-suggestions': { items: opts.probe ?? [] },
    '/api/alerts/coverage': { items: opts.coverage ?? [] },
    '/api/maintenance': opts.maintenance ?? [],
  }[pathname]
  if (json !== undefined) return route.fulfill({ json })
  if ((m = /^\/api\/checks\/(\d+)$/.exec(pathname))) return route.fulfill({ json: checks.find((c) => c.id === Number(m[1])) ?? {} })
  if ((m = /^\/api\/servers\/(\d+)$/.exec(pathname))) return route.fulfill({ json: srv(m[1]) ?? {} })
  if (/^\/api\/servers\/\d+\/metrics$/.test(pathname)) return route.fulfill({ json: [] })
  if (/^\/api\/servers\/\d+\/timeline$/.test(pathname)) {
    return route.fulfill({ json: { since: ago(24 * 60), until: ago(0), events: [], cats: {} } })
  }
  return route.fulfill({ json: {} })
}

async function stand({ name, run, opts = {} }) {
  const {
    role = 'admin', sections = [], username = 'demo', view = 'inbox', width, theme = 'dark',
    viewport = { width: 1440, height: 900 }, checks = [], servers = [], discovered, handler, clock = false, fail = [],
  } = opts
  const context = await browser.newContext({ viewport, deviceScaleFactor: 1, colorScheme: theme })
  const page = await context.newPage()
  page.setDefaultTimeout(8000)
  const state = {
    checks: structuredClone(checks), servers: structuredClone(servers),
    discovered: structuredClone(discovered ?? { domains: [], hosts: {}, groups: [], ignored: [] }),
    me: { id: 1, username, role, sections }, fail: new Set(fail),
    calls: [], jobs: [], writes: [], errors: [], recording: true,
    // leaving the home page for a section the fixtures do not describe: its errors are not ours
    leave() { this.recording = false },
  }
  page.on('pageerror', (error) => { if (state.recording) state.errors.push(error.message) })
  const started = Date.now()
  try {
    if (clock) await page.clock.install()
    await page.addInitScript(({ username, view, width, theme }) => {
      window.__tokenDrops = 0
      const remove = Storage.prototype.removeItem
      Storage.prototype.removeItem = function (key) {
        if (key === 'kervax_token') window.__tokenDrops++
        return remove.call(this, key)
      }
      // only on the first load: a reload must see what the page saved itself
      if (localStorage.getItem('kervax_token')) return
      localStorage.setItem('kervax_token', 'synthetic-home-views-fixture')
      localStorage.setItem('kervax_lang', 'ru')
      localStorage.setItem('kervax_theme', theme)
      if (view) localStorage.setItem(`kervax_home_view:${username}`, view)
      if (width) localStorage.setItem(`kervax_panel_width:${username}`, width)
    }, { username, view, width, theme })
    await context.route('**/*', async (route) => {
      const request = route.request()
      const url = new URL(request.url())
      if (url.origin !== base) return route.abort()
      if (!url.pathname.startsWith('/api/')) return route.continue()
      const method = request.method()
      let body = null
      try { body = request.postDataJSON() } catch { body = request.postData() }
      state.calls.push({ pathname: url.pathname, method, body, at: Date.now() })
      if (url.pathname === '/api/panel-errors/front') {
        if (state.recording) state.errors.push('panel error: ' + body?.message)
        return route.fulfill({ json: {} })
      }
      const fallback = () => respond(route, url, method, body, state, opts)
      return handler ? handler(route, url.pathname, fallback, { method, body, url, state }) : fallback()
    })
    await page.goto(base)
    await run(page, state)
    assert.deepEqual(state.errors, [], 'Browser runtime errors')
    results.push({ name, ok: true, ms: Date.now() - started })
    console.log('PASS', name)
  } catch (error) {
    results.push({ name, ok: false, error: String(error?.stack || error) })
    console.log('FAIL', name, '\n', error?.stack || error)
    if (out) await page.screenshot({ path: path.join(out, `FAIL-${name}.png`), fullPage: true }).catch(() => {})
  } finally {
    await context.close()
  }
}

// ---------- helpers ----------
const shot = async (page, file, fullPage = true) => {
  if (!out) return
  await page.mouse.move(0, 0)
  await page.screenshot({ path: path.join(out, file + '.png'), fullPage, animations: 'disabled' })
}
const fleetReady = async (page, view) => {
  await page.locator(`.home-page[data-home-view="${view}"]`).waitFor()
  if (view === 'map') await page.locator('.home-map-tile[data-key="srv:1"]').waitFor()
  else await page.getByText('shop.example.com').first().waitFor()
}
const lines = (page) => page.locator('.home-inbox-list .home-line')
const inboxLine = (page, text) => lines(page).filter({ hasText: text })
// keys may hold quotes and brackets: a JSON string is a valid CSS string
const byKey = (key) => `[data-row-key=${JSON.stringify(key)}]`
const keyLine = (page, key) => page.locator(`.home-inbox-list .home-line${byKey(key)}`)
const mainOf = (line) => line.locator('.home-line-main')
// the row that opens the details in each view: a card title of a critical problem or a list line
const opener = (page, view, text) => (view === 'command'
  ? page.locator('.home-cmd-cols .home-ccard, .home-cmd-cols .home-line').filter({ hasText: text }).locator('.home-ccard-title, .home-line-main')
  : view === 'map' ? page.locator('.home-map-list .home-line').filter({ hasText: text }).locator('.home-line-main')
    : mainOf(inboxLine(page, text)))
const firstOpener = (page, view) => (view === 'command'
  ? page.locator('.home-cmd-cols .home-ccard-title, .home-cmd-cols .home-line-main').first()
  : view === 'map' ? page.locator('.home-map-list .home-line-main').first() : page.locator('.home-inbox-list .home-line-main').first())
const pane = (page) => page.locator('.home-inbox-pane')
const drawer = (page) => page.locator('.home-drawer[role="dialog"]')
const recheck = (scope) => scope.getByRole('button', { name: 'Исправил: перепроверить', exact: true })
const notice = (scope) => scope.locator('.home-queue-inspector-notice')
const memberActions = (scope, name) => scope.getByRole('button', { name: `Действия — ${name}`, exact: true })
const cursorKey = (page) => page.locator('.home-inbox-list .home-line[aria-current="true"]').getAttribute('data-row-key')
const navItem = (page, text) => page.locator('.home-inbox-nav-item').filter({ hasText: text })
const toolbar = (page) => page.getByRole('toolbar', { name: 'Действия с выбранными' })
const isFocused = (locator) => locator.evaluate((el) => el === document.activeElement)
const focusInfo = (page) => page.evaluate(() => {
  const el = document.activeElement
  return { tag: el?.tagName, row: el?.closest('[data-row-key]')?.getAttribute('data-row-key') ?? null,
    label: el?.getAttribute('aria-label') ?? '', text: (el?.textContent ?? '').trim().slice(0, 60) }
})
const noHScroll = (page) => page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)
const hOverflow = (page) => page.evaluate(() => [...document.querySelectorAll('body *')].filter((el) => {
  const r = el.getBoundingClientRect()
  return r.width > 0 && r.right > innerWidth + 1 && getComputedStyle(el).position !== 'fixed'
}).slice(0, 5).map((el) => `${el.tagName}.${[...el.classList].join('.')}`))
const fits = (locator) => locator.evaluate((el) => el.scrollWidth <= el.clientWidth + 1)
const openSettings = async (page) => {
  await page.getByRole('button', { name: 'Меню', exact: true }).click()
  await page.locator('.menu-pop').getByRole('button', { name: 'Настройки интерфейса', exact: true }).click()
  const modal = page.getByRole('dialog', { name: 'Настройки интерфейса' })
  await modal.waitFor()
  return modal
}
const waitFor = async (predicate, message, ms = 3000) => {
  const until = Date.now() + ms
  while (!(await predicate())) {
    if (Date.now() > until) assert.fail(message)
    await new Promise((resolve) => setTimeout(resolve, 50))
  }
}
const MUTATING = /Перепровер|Исправил|Не алертить|Заглушить|Отметить как известную|Обновить всех|Добавить|Вернуть алерты|Продлить|Включить|Дописать/

// Resolve CSS colors and composite transparent backgrounds before measuring contrast.
const memberColors = (target) => target.evaluate(async (element) => {
  const style = getComputedStyle(element)
  void style.color
  await Promise.all(element.getAnimations().filter((animation) => animation instanceof CSSTransition)
    .map((animation) => animation.finished.catch(() => {})))
  const context = document.createElement('canvas').getContext('2d', { willReadFrequently: true })
  const paint = (color) => {
    context.fillStyle = color
    context.fillRect(0, 0, 1, 1)
  }
  const pixel = () => Array.from(context.getImageData(0, 0, 1, 1).data).slice(0, 3)
  const backgrounds = []
  for (let node = element; node; node = node.parentElement) backgrounds.unshift(getComputedStyle(node).backgroundColor)
  backgrounds.forEach(paint)
  const background = pixel()
  paint(style.color)
  const text = pixel()
  paint(style.outlineColor)
  const outline = pixel()
  paint(getComputedStyle(document.documentElement).getPropertyValue('--accent').trim())
  return { text, background, outline, accent: pixel(), decoration: style.textDecorationLine,
    focusRing: style.outlineStyle !== 'none' && parseFloat(style.outlineWidth) > 0 }
})
const contrast = (foreground, background) => {
  const luminance = (rgb) => rgb.map((channel) => channel / 255)
    .map((srgb) => (srgb <= 0.04045 ? srgb / 12.92 : ((srgb + 0.055) / 1.055) ** 2.4))
    .reduce((value, channel, i) => value + channel * [0.2126, 0.7152, 0.0722][i], 0)
  const values = [luminance(foreground), luminance(background)]
  return (Math.max(...values) + 0.05) / (Math.min(...values) + 0.05)
}

// ---------- 1. every view: desktop, phone and 320 px, dark and light ----------
for (const view of VIEWS) {
  for (const [width, height, themes] of [[1600, 1000, ['dark', 'light']], [375, 812, ['dark', 'light']], [320, 800, ['dark']]]) {
    for (const theme of themes) {
      scenario(`view-${view}-${width}-${theme}`, async (page) => {
        await fleetReady(page, view)
        assert.equal(await page.locator('html').getAttribute('data-theme'), theme === 'light' ? 'light' : null)
        assert.equal(await page.locator('.home-page details:not([open])').count(), 0, 'Nothing is collapsed')
        if (width <= 375) assert(await noHScroll(page), `Horizontal scroll at ${width}px: ${await hOverflow(page)}`)
        if (width !== 320) await shot(page, `${view}-${width}-${theme}`)
        if (width > 375 || theme !== 'dark') return
        // on a phone the details slide in; Esc and "Закрыть" return focus to the row
        const row = firstOpener(page, view)
        await row.click()
        const panel = drawer(page)
        await panel.waitFor()
        assert(await noHScroll(page), 'The drawer adds no horizontal scroll')
        if (width === 375) await shot(page, `${view}-375-dark-drawer`, false)
        for (let i = 0; i < 12; i++) {
          await page.keyboard.press(i % 3 === 2 ? 'Shift+Tab' : 'Tab')
          assert(await panel.evaluate((el) => el.contains(document.activeElement)), 'Tab stays inside the drawer')
        }
        await page.keyboard.press('Escape')
        await panel.waitFor({ state: 'hidden' })
        assert(await isFocused(row), 'Escape returns focus to the row')
        await row.click()
        await panel.getByRole('button', { name: 'Закрыть подробности', exact: true }).click()
        await panel.waitFor({ state: 'hidden' })
        assert(await isFocused(row), 'Close returns focus to the row')
      }, { ...fleet, view, theme, viewport: { width, height } })
    }
  }
}

scenario('inbox-all-issues-visible', async (page) => {
  await fleetReady(page, 'inbox')
  const n = await lines(page).count()
  assert(n >= 20, `Expected at least 20 rows, got ${n}`)
  assert.equal(Number((await navItem(page, 'Все активные').innerText()).match(/(\d+)\s*$/)?.[1]), n, 'The counter equals listed rows')
  await navItem(page, 'Критичные').click()
  assert.equal(await page.locator('.home-inbox-list .home-line[data-severity="warnings"]').count(), 0)
}, { ...fleet, view: 'inbox', viewport: { width: 1600, height: 1000 } })

// ---------- 2. interface settings window ----------
scenario('settings-apply-persist-and-focus', async (page) => {
  await fleetReady(page, 'command')
  const gear = page.getByRole('button', { name: 'Меню', exact: true })
  await gear.click()
  const pop = page.locator('.menu-pop')
  assert.equal((await pop.locator('.menu-item').first().innerText()).trim(), 'Настройки интерфейса')
  assert.equal(await pop.locator('select').count(), 0, 'No width or view selectors in the gear menu')
  await shot(page, 'ui-menu-1600-dark', false)
  await pop.locator('.menu-item').first().click()
  const modal = page.getByRole('dialog', { name: 'Настройки интерфейса' })
  await modal.waitFor()
  assert(await page.evaluate(() => document.activeElement?.matches('input[name="ui-home-view"]:checked')),
    'Focus moves into the window, on the current view')
  for (let i = 0; i < 20; i++) {
    await page.keyboard.press(i % 4 === 3 ? 'Shift+Tab' : 'Tab')
    assert(await modal.evaluate((el) => el.contains(document.activeElement)), 'Tab stays inside the window')
  }
  await shot(page, 'ui-settings-1600-dark', false)
  await modal.getByRole('radio', { name: /Карта парка/ }).check()
  await page.locator('.home-page[data-home-view="map"]').waitFor()
  await modal.getByRole('radio', { name: 'Широкая' }).check()
  assert.equal(await page.locator('.app').getAttribute('data-panel-width'), 'wide')
  await modal.getByRole('radio', { name: 'Светлая' }).check()
  assert.equal(await page.locator('html').getAttribute('data-theme'), 'light')
  const hints = page.locator('.home-xblock').filter({ hasText: 'new-shop.example.com' })
  assert(await hints.count() > 0, 'Domain hints are shown')
  await modal.getByRole('checkbox', { name: /Показывать домены/ }).uncheck()
  await hints.waitFor({ state: 'detached' })
  await shot(page, 'ui-settings-1600-light', false)
  await modal.getByRole('radio', { name: 'EN' }).check()
  const english = page.getByRole('dialog', { name: 'Interface settings' })
  await english.waitFor()
  await shot(page, 'ui-settings-1600-light-en', false)
  await english.getByRole('radio', { name: 'RU' }).check()
  await modal.getByRole('button', { name: 'Закрыть' }).click()
  await modal.waitFor({ state: 'detached' })
  assert(await isFocused(gear), 'Closing returns focus to the gear')
  await page.reload()
  await page.locator('.home-page[data-home-view="map"]').waitFor()
  assert.equal(await page.locator('.app').getAttribute('data-panel-width'), 'wide', 'Width persists')
  assert.equal(await page.locator('html').getAttribute('data-theme'), 'light', 'Theme persists')
  assert.equal(await hints.count(), 0, 'Domain hints stay off')
  await openSettings(page)
  assert(await modal.getByRole('radio', { name: /Карта парка/ }).isChecked())
  assert(await modal.getByRole('radio', { name: 'Широкая' }).isChecked())
  assert(await modal.getByRole('radio', { name: 'Светлая' }).isChecked())
  assert.equal(await modal.getByRole('checkbox', { name: /Показывать домены/ }).isChecked(), false)
  await page.keyboard.press('Escape')
  await modal.waitFor({ state: 'detached' })
  assert(await isFocused(gear), 'Escape returns focus to the gear')
}, { ...fleet, view: 'command', viewport: { width: 1600, height: 1000 } })

scenario('settings-375', async (page) => {
  await fleetReady(page, 'command')
  const modal = await openSettings(page)
  assert(await noHScroll(page), 'The window fits 375 px: ' + await hOverflow(page))
  const box = await modal.boundingBox()
  assert(box.x >= 0 && box.x + box.width <= 375, 'The window is inside the viewport')
  assert(await fits(modal), 'The window content has no horizontal scroll')
  await shot(page, 'ui-settings-375-dark')
  await modal.getByRole('radio', { name: 'Светлая' }).check()
  await shot(page, 'ui-settings-375-light')
}, { ...fleet, view: 'command', viewport: { width: 375, height: 812 } })

scenario('settings-viewer', async (page) => {
  await fleetReady(page, 'command')
  const modal = await openSettings(page)
  assert.equal(await modal.getByRole('checkbox').count(), 0, 'A viewer gets no domain hints switch')
  await modal.getByRole('radio', { name: /Инбокс разбора/ }).check()
  await page.locator('.home-page[data-home-view="inbox"]').waitFor()
  await shot(page, 'ui-settings-viewer-1600-dark', false)
  await page.keyboard.press('Escape')
  await page.reload()
  await fleetReady(page, 'inbox')
}, { ...fleet, role: 'viewer', view: 'command', viewport: { width: 1600, height: 1000 } })

scenario('settings-panel-width', async (page) => {
  const content = () => page.locator('.app > .header').evaluate((el) => el.getBoundingClientRect().width)
  const assertWidth = async (target) => {
    const width = await content()
    assert(Math.abs(width - target) < 2, `Content width ${width} instead of ${target}`)
  }
  const radio = (modal, name) => modal.getByRole('radio', { name, exact: true })
  let modal = await openSettings(page)
  assert(await radio(modal, 'Средняя').isChecked())
  assert.deepEqual(await modal.locator('input[name="ui-width"]').evaluateAll((els) => els.map((el) => el.parentElement.textContent.trim())),
    ['Узкая', 'Средняя', 'Широкая'])
  await assertWidth(1583)
  await radio(modal, 'Узкая').check()
  await assertWidth(1192)
  await page.keyboard.press('Escape')
  await modal.waitFor({ state: 'detached' })
  await page.getByRole('button', { name: 'Сайты', exact: true }).click()
  await page.getByRole('heading', { name: 'Мониторы', exact: true }).waitFor()
  await assertWidth(1192)
  await page.reload()
  modal = await openSettings(page)
  assert(await radio(modal, 'Узкая').isChecked())

  const secondTab = await page.context().newPage()
  try {
    await secondTab.goto(base)
    await secondTab.locator('.app[data-panel-width="narrow"]').waitFor()
    await radio(modal, 'Широкая').check()
    await assertWidth(1973)
    await secondTab.locator('.app[data-panel-width="wide"]').waitFor()
  } finally {
    await secondTab.close()
  }
  await page.keyboard.press('Escape')

  // A second account on this browser starts with its own default.
  const mePath = '**/api/auth/me'
  await page.route(mePath, (route) => route.fulfill({ json: { id: 2, username: 'reader-two', role: 'viewer', sections: [] } }))
  await page.reload()
  modal = await openSettings(page)
  assert(await radio(modal, 'Средняя').isChecked())
  await radio(modal, 'Узкая').check()
  await page.unroute(mePath)
  await page.reload()
  modal = await openSettings(page)
  assert(await radio(modal, 'Широкая').isChecked())
  await radio(modal, 'Средняя').check()
  await assertWidth(1583)
  await page.setViewportSize({ width: 320, height: 800 })
  for (const mode of ['Широкая', 'Узкая', 'Средняя']) {
    await radio(modal, mode).check()
    const box = await modal.boundingBox()
    assert(box && box.x >= 0 && box.x + box.width <= 321, 'The settings window fits on a phone')
    assert(await noHScroll(page))
  }
}, { ...queue, role: 'viewer', viewport: { width: 2150, height: 800 } })

// ---------- 3. command center and map: tiles filter without requests ----------
scenario('command-tile-filter', async (page, { calls }) => {
  await fleetReady(page, 'command')
  // count only after the servers arrived: the checks may come first
  await page.locator('.home-cmd-cols').getByText('app-worker-03').first().waitFor()
  await page.waitForLoadState('networkidle')
  const all = page.locator('.home-cmd-cols .home-ccard, .home-cmd-cols .home-line')
  const before = await all.count()
  const docker = page.locator('button.home-ktile', { hasText: 'Docker' })
  const requests = calls.length
  await docker.click()
  assert.equal(await docker.getAttribute('aria-pressed'), 'true')
  await page.locator('.home-filter-note', { hasText: 'Фильтр: Docker' }).waitFor()
  const rows = await all.allInnerTexts()
  assert(rows.length >= 2 && rows.length < before)
  assert(rows.every((row) => /app-worker-0[23]/.test(row)), 'Only Docker rows: ' + rows.join(' / '))
  await shot(page, 'command-1600-dark-filter-docker', false)
  await docker.click()
  assert.equal(await all.count(), before)
  assert.deepEqual(calls.slice(requests).map((c) => c.pathname), [], 'The filter makes no requests')
}, { ...fleet, view: 'command', viewport: { width: 1600, height: 1000 } })

scenario('map-tile-filter', async (page, { calls }) => {
  await fleetReady(page, 'map')
  const list = page.locator('.home-map-list .home-line')
  const all = await list.count()
  const tile = page.locator('.home-map-tile[data-key="srv:4"]')
  assert.equal(await tile.getAttribute('data-tone'), 'crit')
  assert.equal(await page.locator('.home-map-tile[data-key="srv:8"]').getAttribute('data-tone'), 'ok')
  assert.equal(await page.locator('.home-map-tile[data-key="srv:9"]').getAttribute('data-tone'), 'known')
  assert.equal(await page.locator('.home-map-tile[data-key="site:1"]').getAttribute('data-tone'), 'crit')
  assert.equal(await page.locator('.home-map-tile[data-key="srv:6"]').getAttribute('data-tone'), 'crit', 'A backup problem paints its server')
  await page.waitForLoadState('networkidle')
  const requests = calls.length
  await tile.click()
  assert.equal(await tile.getAttribute('aria-pressed'), 'true')
  const rows = await list.count()
  assert(rows >= 1 && rows < all)
  await shot(page, 'map-1600-dark-filter-server', false)
  await tile.click()
  assert.equal(await list.count(), all)
  assert.deepEqual(calls.slice(requests).map((c) => c.pathname), [], 'The filter makes no requests')
}, { ...fleet, view: 'map', viewport: { width: 1600, height: 1000 } })

scenario('map-layout-and-sections', async (page) => {
  await fleetReady(page, 'map')
  const boxes = () => Promise.all(['.home-map-card', '.home-map-list', '.home-map-blocks'].map((s) => page.locator(s).boundingBox()))
  let [map, list, blocks] = await boxes()
  assert(list.x >= map.x + map.width - 1, 'The problem list is to the right of the map')
  assert(blocks.y >= map.y + map.height - 1 && Math.abs(blocks.x - map.x) <= 2, 'Secondary blocks are under the map')
  const chips = page.locator('.home-area-strip button.home-area-chip')
  assert.equal(await chips.count(), 5)
  const text = (await chips.allInnerTexts()).join(' | ')
  for (const word of ['работают', 'онлайн', 'запущено', 'подов', 'под бэкапом']) assert(text.includes(word), `${word} in ${text}`)
  const sites = chips.filter({ hasText: 'Сайты' })
  const hint = await sites.getAttribute('title')
  assert.match(hint, /частично: 2/)
  assert.match(hint, /известных: 1/)
  assert.match(hint, /открытых инцидентов: 2/)
  assert.match(await sites.getAttribute('aria-label'), /Открыть раздел/)
  await shot(page, 'map-1600-dark-sections', false)
  await page.setViewportSize({ width: 375, height: 812 })
  ;[map, list, blocks] = await boxes()
  assert(map.y < list.y && list.y < blocks.y, 'On a phone: map, list, blocks')
  assert(await noHScroll(page), 'Map at 375 px: ' + await hOverflow(page))
  await page.setViewportSize({ width: 1600, height: 1000 })
  await sites.click()
  await page.locator('.navlink-active', { hasText: 'Сайты' }).waitFor()
}, { ...fleet, view: 'map', viewport: { width: 1600, height: 1000 } })

// an account without "Серверы" sees only servers with rows in its sections; a tile leads where the data is
for (const [section, keys, nav, param] of [['backups', ['srv:6'], 'Бэкапы', 'backup'], ['docker', ['srv:3', 'srv:4'], 'Докер', 'docker']]) {
  scenario(`map-rights-${section}-only`, async (page, state) => {
    await page.locator(`.home-map-tile[data-key="${keys[0]}"]`).waitFor()
    const tiles = await page.locator('.home-map-tile').evaluateAll((els) => els.map((el) => el.dataset.key))
    assert.deepEqual(tiles.sort(), keys, 'Only servers this account sees in its sections')
    assert.equal(await page.locator('.home-area-strip button.home-area-chip').count(), 1)
    assert.equal(state.calls.some((c) => c.pathname === '/api/checks/overview'), false)
    await page.locator(`.home-map-tile[data-key="${keys[0]}"]`).click()
    await page.locator('.home-map-list .home-line').first().waitFor()
    await shot(page, `map-${section}-only-1600-dark`, false)
    state.leave()
    await page.locator('.home-map-list').getByRole('button', { name: /Открыть объект/ }).click()
    await page.locator('.navlink-active', { hasText: nav }).waitFor()
    await page.waitForURL((url) => url.searchParams.get(param) === keys[0].slice(4))
  }, { ...fleet, role: 'editor', sections: [section], view: 'map', viewport: { width: 1600, height: 1000 } })
}

{
  let failing = false
  scenario('map-unavailable-data', async (page) => {
    await fleetReady(page, 'map')
    failing = true
    await page.clock.fastForward(15_000)
    await page.locator('.home-failures').getByText('Не удалось обновить данные о серверах').waitFor()
    const tile = page.locator('.home-map-tile[data-key="srv:8"]')
    assert.match(await tile.getAttribute('aria-label'), /Данные недоступны/, 'A server without data is not "в порядке"')
    await tile.click()
    const listCard = page.locator('.home-map-list')
    await page.locator('#home-map-list-head').getByText('Данные недоступны').waitFor()
    assert.equal(await listCard.getByText(/в порядке|проблем нет/).count(), 0)
  }, { ...fleet, view: 'map', clock: true, viewport: { width: 1600, height: 1000 },
    handler: (route, pathname, fallback) => (failing && pathname === '/api/servers'
      ? route.fulfill({ status: 503, json: { detail: 'Synthetic outage' } }) : fallback()) })
}

// ---------- 4. inbox: bulk actions and keys ----------
scenario('inbox-bulk-recheck-and-snooze', async (page, { jobs, calls }) => {
  await fleetReady(page, 'inbox')
  for (const text of ['Memory is 88% used', 'CPU load 93%', 'shop.example.com']) await inboxLine(page, text).locator('.home-sel-box').check()
  const bar = toolbar(page)
  await bar.getByText('Выбрано: 3').waitFor()
  await shot(page, 'inbox-1600-dark-bulk', false)
  const button = bar.getByRole('button', { name: /Перепроверить/ })
  assert.match(await button.innerText(), /2 из 3/, 'CPU has no forced recheck')
  await button.click()
  await waitFor(() => jobs.length === 2, 'Two recheck jobs')
  assert.deepEqual(jobs.map((j) => `${j.object_type}:${j.object_id}:${j.kind}`).sort(), ['check:1:status', 'server:1:mem'])
  await inboxLine(page, 'Clock is off').locator('.home-sel-box').check()
  await inboxLine(page, 'Queue orders.created').locator('.home-sel-box').check()
  await bar.getByRole('button', { name: '1 день' }).click()
  await page.locator('.home-inbox-status').getByText('Заглушено: 2').waitFor()
  const mutes = calls.filter((c) => c.method === 'POST' && /\/api\/servers\/\d+\//.test(c.pathname))
  assert.deepEqual(mutes.map((c) => c.pathname).sort(), ['/api/servers/12/snooze-alert', '/api/servers/13/snooze-alert'])
}, { ...fleet, view: 'inbox', viewport: { width: 1600, height: 1000 } })

scenario('inbox-keys', async (page, { jobs }) => {
  await fleetReady(page, 'inbox')
  const start = await cursorKey(page)
  // arrows belong to the page until focus is in the list
  await page.locator('.tagline').click()
  await page.keyboard.press('ArrowDown')
  assert.equal(await cursorKey(page), start, 'Arrows outside the list are not intercepted')
  await page.keyboard.press('j')
  const second = await cursorKey(page)
  assert.notEqual(second, start, 'j moves down')
  assert.equal((await focusInfo(page)).row, second, 'j moves focus with the cursor')
  await page.keyboard.press('ArrowDown')
  await page.keyboard.press('k')
  assert.equal(await cursorKey(page), second, 'k moves up')
  await page.keyboard.press('ArrowUp')
  assert.equal(await cursorKey(page), start)
  for (const chord of ['Control+j', 'Alt+j', 'Meta+j', 'Control+x']) {
    await page.keyboard.press(chord)
    assert.equal(await cursorKey(page), start, `${chord} is silent`)
  }
  assert.equal(await toolbar(page).count(), 0)
  // an open gear menu counts as a modal
  await page.getByRole('button', { name: 'Меню', exact: true }).click()
  await page.locator('.menu-pop').waitFor()
  await page.keyboard.press('j')
  assert.equal(await cursorKey(page), start, 'Keys are silent while the menu is open')
  await page.locator('.menu-catcher').click({ position: { x: 1, y: 1 } })
  await mainOf(keyLine(page, start)).focus()
  await page.keyboard.press('x')
  await toolbar(page).getByText('Выбрано: 1').waitFor()
  await page.keyboard.press('x')
  await toolbar(page).waitFor({ state: 'detached' })
  const goTo = async (text) => {
    const key = await inboxLine(page, text).getAttribute('data-row-key')
    const keys = await lines(page).evaluateAll((els) => els.map((el) => el.dataset.rowKey))
    for (let i = 0; i < 40 && (await cursorKey(page)) !== key; i++) {
      await page.keyboard.press(keys.indexOf(key) > keys.indexOf(await cursorKey(page)) ? 'j' : 'k')
    }
    assert.equal(await cursorKey(page), key)
  }
  const status = page.locator('.home-inbox-status')
  await goTo('shop.example.com')
  await page.keyboard.press('r')
  await waitFor(() => jobs.length === 1, 'r requests a fresh check')
  assert.deepEqual(jobs.map((j) => [j.object_type, j.object_id, j.kind]), [['check', 1, 'status']])
  await goTo('db-main-01')
  await page.keyboard.press('r')
  await status.getByText(/недоступна/).waitFor()
  assert.equal(jobs.length, 1, 'Nobody can check an offline server')
  await goTo('Memory is 88% used')
  await page.keyboard.press('m')
  await page.waitForFunction(() => document.activeElement?.classList.contains('home-mute-opt'))
  await shot(page, 'inbox-1600-dark-keys-mute', false)
  await page.keyboard.press('Escape')
  await mainOf(keyLine(page, await cursorKey(page))).focus()
  await page.keyboard.press('e')
  const dialog = page.locator('.modal-backdrop')
  await dialog.waitFor()
  await shot(page, 'inbox-1600-dark-keys-known', false)
  const before = await cursorKey(page)
  await page.keyboard.press('j')
  assert.equal(await cursorKey(page), before, 'Keys are silent under a modal')
  const field = dialog.locator('textarea, input[type="text"]').first()
  await field.fill('')
  await page.keyboard.type('jkxrme')
  assert.equal(await field.inputValue(), 'jkxrme', 'Letters in a field are text')
  assert.equal(await cursorKey(page), before)
  await dialog.getByRole('button', { name: 'Отмена' }).click()
  await dialog.waitFor({ state: 'detached' })
  await page.keyboard.press('j')
  assert.notEqual(await cursorKey(page), before, 'Keys work again after the modal closes')
}, { ...fleet, view: 'inbox', viewport: { width: 1600, height: 1000 } })

scenario('inbox-tab-enter-and-checkbox', async (page) => {
  await fleetReady(page, 'inbox')
  const keys = await lines(page).evaluateAll((els) => els.map((el) => el.dataset.rowKey))
  const target = 'check-2'
  const previous = keys[keys.indexOf(target) - 1]
  assert(previous, 'check-2 has a row above it')
  await mainOf(keyLine(page, previous)).click()
  assert.equal(await cursorKey(page), previous)
  await page.keyboard.press('Tab')
  const box = keyLine(page, target).locator('.home-sel-box')
  assert(await isFocused(box), 'Tab moves to the checkbox of the next row')
  assert.equal(await cursorKey(page), target, 'The cursor follows focus')
  const url = page.url()
  await page.keyboard.press('Enter')
  await page.waitForTimeout(200)
  assert.equal(page.url(), url, 'Enter on a checkbox does not open the object')
  assert.equal(await box.isChecked(), false)
  await page.keyboard.press('x')
  await toolbar(page).getByText('Выбрано: 1').waitFor()
  assert(await box.isChecked(), 'x toggles the row whose checkbox has focus')
  await page.keyboard.press('x')
  assert.equal(await box.isChecked(), false)
  await page.keyboard.press('Tab')
  assert(await isFocused(mainOf(keyLine(page, target))))
  await page.keyboard.press('Enter')
  await page.waitForURL((u) => u.searchParams.get('check') === '2')
}, { ...fleet, view: 'inbox', viewport: { width: 1600, height: 1000 } })

scenario('inbox-keys-375-enter', async (page) => {
  await fleetReady(page, 'inbox')
  await page.keyboard.press('j')
  const row = mainOf(keyLine(page, await cursorKey(page)))
  await page.keyboard.press('Enter')
  const panel = drawer(page)
  await panel.waitFor()
  const before = await cursorKey(page)
  await page.keyboard.press('j')
  assert.equal(await cursorKey(page), before, 'Keys are silent while the drawer is open')
  await page.keyboard.press('Escape')
  await panel.waitFor({ state: 'hidden' })
  assert(await isFocused(row), 'Escape returns focus to the row')
}, { ...fleet, view: 'inbox', viewport: { width: 375, height: 812 } })

// m on a "Требует действий" row reports success only after the server answered
{
  for (const outcome of ['ok', 'error']) {
    const gate = Promise.withResolvers()
    scenario(`inbox-m-waits-for-server-${outcome}`, async (page, state) => {
      const row = inboxLine(page, 'Docker без доступа')
      await mainOf(row).click()
      const status = page.locator('.home-inbox-status')
      await page.keyboard.press('m')
      await status.getByText('идет заглушка…').waitFor()
      await page.keyboard.press('m')
      assert.equal(await status.innerText(), 'идет заглушка…')
      assert.equal(state.calls.filter((c) => c.pathname.endsWith('/alert-mutes')).length, 1, 'A second m waits for the answer')
      gate.resolve()
      if (outcome === 'ok') {
        await status.getByText('Заглушено до нового: worker-01').waitFor()
        await row.waitFor({ state: 'detached' })
      } else {
        await waitFor(async () => (await status.innerText()) === '', 'A failed mute clears the status')
        assert(await row.isVisible(), 'The row stays after a failure')
      }
    }, { view: 'inbox', servers: [server(31, 'worker-01', {
      home_mutes: { 'd-acc': 'home:d-acc' }, last_report: { docker: { present: true, access: false }, caps } })],
    handler: async (route, pathname, fallback) => {
      if (!pathname.endsWith('/alert-mutes')) return fallback()
      await gate.promise
      return outcome === 'ok' ? fallback() : route.fulfill({ status: 500, json: { detail: 'Synthetic failure' } })
    } })
  }
}

// the first 401 stops a bulk mute: one logout, no further requests, no error toast
scenario('inbox-bulk-mute-stops-on-401', async (page, state) => {
  const texts = ['Queue orders.created', 'Clock is off by 9 s', 'CPU load 93%']
  await inboxLine(page, texts[2]).waitFor()
  for (const text of texts) await inboxLine(page, text).locator('.home-sel-box').check()
  await toolbar(page).getByText('Выбрано: 3').waitFor()
  await toolbar(page).getByRole('button', { name: '1 день', exact: true }).click()
  await page.locator('.login-card').waitFor()
  await page.waitForTimeout(500)
  const mutes = state.calls.filter((c) => /\/(snooze-alert|alert-mutes)$/.test(c.pathname))
  assert.equal(mutes.filter((c) => c.pathname === '/api/servers/12/snooze-alert').length, 1, 'The series on a server stops at the first 401')
  assert(mutes.length <= 2, `At most one request per server: ${mutes.length}`)
  const first = mutes[0].at
  assert.equal(state.calls.filter((c) => c.pathname === '/api/servers' && c.at > first).length, 0, 'No reload after a 401')
  assert.equal(await page.evaluate(() => window.__tokenDrops), 1, 'One logout')
  assert.equal(await page.getByText(/Не удалось заглушить/).count(), 0, 'No error toast for an expired session')
}, { view: 'inbox', servers: [
  server(12, 'queue-01', { problems: [prob('queue', 1, 'Queue orders.created: 12 400 messages waiting'), prob('ntp', 1, 'Clock is off by 9 s')] }),
  server(13, 'mail-01', { problems: [prob('cpu', 1, 'CPU load 93% for 15 min')] }),
], handler: (route, pathname, fallback) => (/\/snooze-alert$/.test(pathname)
  ? route.fulfill({ status: 401, json: { detail: 'Session expired' } }) : fallback()) })

scenario('inbox-section-summary-and-counters', async (page) => {
  await fleetReady(page, 'inbox')
  await navItem(page, 'Сайты').click()
  const summary = page.locator('.home-inbox-area')
  await summary.waitFor()
  const text = await summary.innerText()
  for (const part of ['работают', 'частично: 2', 'известных: 1', 'открытых инцидентов: 2']) assert(text.includes(part), `${part} in ${text}`)
  await navItem(page, 'Бэкапы').click()
  assert.match(await summary.innerText(), /под бэкапом/)
  await navItem(page, 'Kubernetes').click()
  assert.match(await summary.innerText(), /подов/)
  await navItem(page, 'Docker').click()
  assert.match(await summary.innerText(), /запущено/)
  await navItem(page, 'Серверы').click()
  assert.match(await summary.innerText(), /онлайн/)
  await shot(page, 'inbox-1600-dark-section', false)
  await summary.getByRole('button', { name: /Открыть раздел/ }).click()
  await page.locator('.navlink-active', { hasText: 'Серверы' }).waitFor()
}, { ...fleet, view: 'inbox', viewport: { width: 1600, height: 1000 } })

scenario('inbox-block-stays-when-empty', async (page, state) => {
  await fleetReady(page, 'inbox')
  const nav = navItem(page, 'Известные проблемы')
  await nav.click()
  const block = page.locator('.home-inbox-block')
  await block.getByText('Collector buffers grow', { exact: false }).waitFor()
  const rows = block.locator('.home-attention-row')
  assert.equal(await rows.count(), 2)
  await rows.first().locator('.quick-mute').click()
  await waitFor(async () => (await rows.count()) === 1, 'One known problem left')
  await waitFor(() => isFocused(rows.first()), 'Focus moves to the next row of the block')
  await rows.first().locator('.quick-mute').click()
  await block.getByText('Здесь пусто: все разобрано').waitFor()
  await waitFor(() => isFocused(block.locator('.home-xblock-head')), 'Focus moves to the heading of the emptied block')
  assert.equal(await nav.getAttribute('aria-current'), 'true', 'The block view stays')
  assert.match(await nav.innerText(), /0\s*$/)
  assert.deepEqual(state.writes.filter((w) => w.method === 'DELETE').map((w) => w.pathname).sort(),
    ['/api/checks/7/known', '/api/servers/9/known/mem'])
  await shot(page, 'inbox-1600-dark-block-empty', false)
}, { ...fleet, view: 'inbox', viewport: { width: 1600, height: 1000 } })

// an action in a block keeps focus in that block: never a jump back to the problem rows
const blockServers = [
  server(61, 'quiet-a', { alert_snoozes: { cpu: ahead(180) }, problems: [prob('disk', 1, 'Disk /data is 85% full')] }),
  server(62, 'quiet-b', { alert_snoozes: { mem: ahead(240) }, problems: [prob('ntp', 1, 'Clock is off by 3 s')] }),
  server(63, 'known-a', { problems: [prob('mem', 1, 'Memory is 90% used')],
    known_issues: { mem: { text: 'Planned upgrade', at: ago(60), by: 'demo-admin' } } }),
  server(64, 'known-b', { problems: [prob('mem', 1, 'Memory is 92% used')],
    known_issues: { mem: { text: 'Planned upgrade', at: ago(60), by: 'demo-admin' } } }),
]
const activeInfo = (page) => page.evaluate(() => {
  const el = document.activeElement
  return { tag: el?.tagName, head: !!el?.classList.contains('home-xblock-head'), home: el?.hasAttribute('data-blocks-home') ?? false,
    block: el?.closest('[data-block-key]')?.getAttribute('data-block-key') ?? null, row: el?.closest('[data-row-key]') ? 1 : 0 }
})
for (const view of ['command', 'map']) {
  scenario(`block-action-keeps-focus-${view}`, async (page) => {
    const issue = page.locator(view === 'map' ? '.home-map-list .home-line-main' : '.home-col--warn .home-line-main').first()
    await issue.waitFor()
    // the last problem row with focus: the old code sent focus back here
    await issue.focus()
    const known = page.locator('[data-block-key="known"]')
    const rows = known.locator('.home-attention-row')
    await waitFor(async () => (await rows.count()) === 2, 'Two known problems')
    await rows.first().locator('.quick-mute').click()
    await waitFor(async () => (await rows.count()) === 1, 'One known problem left')
    await waitFor(() => isFocused(rows.first()), 'Focus moves to the next row of the block')
    await rows.first().locator('.quick-mute').click()
    await known.waitFor({ state: 'detached' })
    await waitFor(async () => (await activeInfo(page)).head, 'Focus on a block heading')
    let info = await activeInfo(page)
    assert.equal(info.row, 0, 'Focus does not jump to a problem row')
    assert.equal(info.block, 'wide', 'The emptied block is gone: the heading of the block in its place')

    const wide = page.locator('[data-block-key="wide"]')
    const wideRows = wide.locator('.home-attention-row')
    assert.equal(await wideRows.count(), 2)
    await wideRows.first().getByRole('button', { name: 'вернуть', exact: true }).click()
    await waitFor(async () => (await wideRows.count()) === 1, 'One snooze left')
    await waitFor(() => isFocused(wideRows.first()), '"вернуть" keeps focus in the block: the next row')
    await wideRows.first().getByRole('button', { name: 'вернуть', exact: true }).click()
    await wide.waitFor({ state: 'detached' })
    await waitFor(async () => (await activeInfo(page)).home, 'No blocks left: focus on the place of the blocks')
    info = await activeInfo(page)
    assert.notEqual(info.tag, 'BODY')
    assert.equal(info.row, 0, 'Focus does not jump to a problem row')
  }, { view, viewport: { width: 1440, height: 900 }, servers: blockServers })
}

// a viewer: r, m, e and x change nothing and send nothing
scenario('viewer-keys-inbox', async (page, state) => {
  await fleetReady(page, 'inbox')
  await mainOf(lines(page).first()).focus()
  for (let i = 0; i < 6; i++) {
    for (const key of ['r', 'm', 'e', 'x']) await page.keyboard.press(key)
    await page.keyboard.press('j')
  }
  await page.waitForTimeout(300)
  const writes = state.calls.filter((c) => ['POST', 'PATCH', 'PUT', 'DELETE'].includes(c.method) && c.pathname !== '/api/panel-errors/front')
  assert.deepEqual(writes.map((c) => `${c.method} ${c.pathname}`), [], 'A viewer sends no writes from the keyboard')
  assert.equal(await page.locator('.modal-backdrop, .home-mute-pick').count(), 0, 'No dialogs or mute options')
  assert.equal(await toolbar(page).count(), 0)
}, { ...fleet, role: 'viewer', view: 'inbox', viewport: { width: 1600, height: 1000 } })

// a bulk mute with one failure and no 401: one toast, rows counted, the muted row goes, the failed one stays selected
scenario('inbox-bulk-mute-partial-failure', async (page, state) => {
  const ok = inboxLine(page, 'CPU load 93%')
  const bad = inboxLine(page, 'Queue orders.created')
  await ok.waitFor()
  for (const row of [ok, bad]) await row.locator('.home-sel-box').check()
  await toolbar(page).getByText('Выбрано: 2').waitFor()
  await toolbar(page).getByRole('button', { name: '1 день', exact: true }).click()
  await page.locator('.home-inbox-status').getByText('Заглушено: 1, с ошибкой: 1').waitFor()
  const toasts = page.locator('.toast')
  await toasts.first().waitFor()
  assert.equal(await toasts.count(), 1, 'One toast for all errors')
  assert.match(await toasts.first().innerText(), /Не удалось заглушить: 1/)
  await ok.waitFor({ state: 'detached' })
  assert(await bad.isVisible(), 'The failed row stays')
  assert(await bad.locator('.home-sel-box').isChecked(), 'The failed row stays selected')
  await toolbar(page).getByText('Выбрано: 1').waitFor()
  assert.equal(await page.evaluate(() => window.__tokenDrops), 0)
  assert.deepEqual(state.writes.map((w) => w.pathname), ['/api/servers/13/snooze-alert'])
}, { view: 'inbox', viewport: { width: 1440, height: 900 }, servers: [
  server(12, 'queue-01', { problems: [prob('queue', 1, 'Queue orders.created: 12 400 messages waiting')] }),
  server(13, 'mail-01', { problems: [prob('cpu', 1, 'CPU load 93% for 15 min')] }),
], handler: (route, pathname, fallback) => (pathname === '/api/servers/12/snooze-alert'
  ? route.fulfill({ status: 500, json: { detail: 'Synthetic failure' } }) : fallback()) })

// a row that disappears from a poll leaves the selection and comes back unselected
scenario('inbox-selection-pruned', async (page, state) => {
  const row = keyLine(page, 'check-11')
  await row.locator('.home-sel-box').check()
  await toolbar(page).getByText('Выбрано: 1').waitFor()
  state.checks[1].last_status = 'up'
  await page.clock.fastForward(15_000)
  await row.waitFor({ state: 'detached' })
  await toolbar(page).waitFor({ state: 'detached' })
  state.checks[1].last_status = 'down'
  await page.clock.fastForward(15_000)
  await row.waitFor()
  assert.equal(await row.locator('.home-sel-box').isChecked(), false, 'The returned row is not selected')
  assert.equal(await toolbar(page).count(), 0, 'Nothing is selected')
}, { view: 'inbox', clock: true, viewport: { width: 1440, height: 900 },
  checks: [demo, check(11, 'Second demo monitor', { last_status: 'down', last_message: 'HTTP 502' })] })

// the map list sticks beside the map and scrolls by itself; on a phone it is part of the page
scenario('map-list-sticky-1600', async (page) => {
  await fleetReady(page, 'map')
  const list = page.locator('.home-map-list')
  const count = await list.locator('.home-line').count()
  assert(count >= 24, `24 problems on the map: ${count}`)
  // the page scrolls only past the header to the top of the list; the blocks on the left stay where they are
  const top = Math.round((await list.boundingBox()).y)
  await page.evaluate((y) => scrollTo(0, y), top)
  await page.waitForTimeout(100)
  const box = await list.boundingBox()
  assert(box.y >= 0 && box.y + box.height <= 1000 + 1, `The list fits the viewport: ${JSON.stringify(box)}`)
  assert(await list.evaluate((el) => el.scrollHeight > el.clientHeight), '24 rows scroll inside the list')
  await list.evaluate((el) => { el.scrollTop = el.scrollHeight })
  const last = await list.locator('.home-line').last().boundingBox()
  assert(last.y >= box.y - 1 && last.y + last.height <= box.y + box.height + 1, 'The last row is reachable inside the list')
  assert(await page.evaluate((y) => scrollY <= y + 1, top), 'The page did not scroll further')
  const blocks = await page.locator('.home-map-blocks').boundingBox()
  assert(blocks.y + blocks.height > 1000, 'The blocks on the left go below the viewport, the list does not need them scrolled')
  await list.evaluate((el) => { el.scrollTop = 0 })
  // down to the end of the blocks on the left: the list is still beside them
  await page.evaluate(() => {
    const blocks = document.querySelector('.home-map-blocks').getBoundingClientRect()
    scrollTo(0, scrollY + blocks.bottom - innerHeight)
  })
  await page.waitForTimeout(100)
  const stuck = await list.boundingBox()
  assert(stuck.y >= 0 && stuck.y + stuck.height <= 1000 + 1, `The list stays in view below the blocks: ${JSON.stringify(stuck)}`)
  await shot(page, 'map-1600-dark-sticky', false)
}, { ...fleet, view: 'map', viewport: { width: 1600, height: 1000 } })

scenario('map-list-375', async (page) => {
  await fleetReady(page, 'map')
  const list = page.locator('.home-map-list')
  assert.equal(await list.evaluate((el) => getComputedStyle(el).position), 'static', 'No sticky list on a phone')
  assert(await list.evaluate((el) => el.scrollHeight <= el.clientHeight + 1), 'No inner scroll on a phone')
  assert(await noHScroll(page))
}, { ...fleet, view: 'map', viewport: { width: 375, height: 812 } })

// ---------- 5. focus and the selected problem when rows disappear ----------
const ownMuteProblems = [
  { kind: 'mem_leak', level: 1, text: 'Demo memory leak', mute: 'leak:proc:demo' },
  { kind: 'docker_restarts', level: 1, text: 'Demo container restarts', mute: 'restarts:docker:demo' },
]
for (const [view, width] of [['inbox', 1440], ['inbox', 375], ['command', 1440], ['map', 1440]]) {
  scenario(`own-mute-moves-on-${view}-${width}`, async (page) => {
    const scope = view === 'inbox' ? '.home-inbox-list' : view === 'map' ? '.home-map-list' : '.home-col--warn'
    const rows = page.locator(`${scope} .home-line`)
    await rows.nth(1).waitFor()
    const [first, second] = await rows.evaluateAll((els) => els.map((el) => el.dataset.rowKey))
    const target = page.locator(`${scope} .home-line${byKey(first)}`)
    await target.locator('.home-line-main').click()
    const card = view === 'inbox' && width > 1100 ? pane(page) : drawer(page)
    await card.getByRole('button', { name: 'Не алертить', exact: true }).click()
    await target.waitFor({ state: 'detached' })
    await page.waitForTimeout(100)
    assert.equal(await notice(page.locator('body')).count(), 0, 'The own action needs no resolved notice')
    const focus = await focusInfo(page)
    assert.notEqual(focus.tag, 'BODY', 'Focus does not fall to the page')
    assert.equal(focus.row, second, 'Focus moves to the next row')
    if (view === 'inbox') assert.equal(await page.locator(`${scope} .home-line${byKey(second)}`).getAttribute('aria-current'), 'true')
    if (view !== 'inbox' || width <= 1100) await drawer(page).waitFor({ state: 'hidden' })
  }, { view, viewport: { width, height: 900 }, servers: [server(42, 'Demo host', { problems: ownMuteProblems })] })
}

for (const [view, width] of [['inbox', 1440], ['inbox', 375], ['command', 1440]]) {
  scenario(`selected-issue-resolved-${view}-${width}`, async (page, state) => {
    const second = 'Second demo monitor'
    const rowOpener = (key) => (view === 'command'
      ? page.locator(`.home-ccard${byKey(key)} .home-ccard-title`) : mainOf(keyLine(page, key)))
    await rowOpener('check-11').click()
    const inPane = view === 'inbox' && width > 1100
    const card = inPane ? pane(page) : drawer(page)
    await card.getByText(second, { exact: true }).waitFor()
    // the user aims at a card action while the poll removes the problem
    await recheck(card).focus()
    state.checks[1].last_status = 'up'
    await page.clock.fastForward(15_000)
    await rowOpener('check-11').waitFor({ state: 'detached' })
    const focus = await focusInfo(page)
    assert.notEqual(focus.tag, 'BODY', `Focus stays on the page at ${width}px`)
    if (inPane) {
      // the poll took the problem, not the user: the pane shows the snapshot and focus waits on "К списку"
      await notice(card).getByText('Проблема решена или изменилась').waitFor()
      const back = card.getByRole('button', { name: 'К списку', exact: true })
      assert(await isFocused(back), 'Focus moves to "К списку" in the pane')
      assert.equal(await page.locator('.home-inbox-list .home-line[aria-current="true"]').count(), 0,
        'Another issue must not be selected silently')
      assert(await card.getByText(second, { exact: true }).isVisible(), 'The pane keeps the last snapshot')
      assert.equal(await recheck(card).count(), 0, 'A resolved problem keeps no actions')
      const before = state.calls.length
      for (const key of ['r', 'm', 'e']) await page.keyboard.press(key)
      await page.waitForTimeout(200)
      assert.deepEqual(state.calls.slice(before).filter((c) => c.method !== 'GET').map((c) => c.pathname), [],
        'r/m/e after the loss send nothing to the neighbour')
      assert.equal(state.jobs.length, 0, 'No recheck for the neighbour')
      assert.equal(await page.locator('.modal-backdrop').count(), 0)
      await back.click()
      assert(await isFocused(rowOpener('check-10')), 'Back to the list focuses the row in its place')
      assert.equal(await keyLine(page, 'check-10').getAttribute('aria-current'), 'true', 'Now the cursor is on it')
      return
    }
    await notice(card).getByText('Проблема решена или изменилась').waitFor()
    assert(await card.getByText(second, { exact: true }).isVisible(), 'The card keeps the last snapshot')
    assert.equal(await recheck(card).count(), 0, 'A resolved problem keeps no actions')
    assert.equal(await card.getByRole('button', { name: 'Открыть объект', exact: true }).count(), 0)
    assert(await card.evaluate((el) => el.contains(document.activeElement)), 'Focus stays in the open card')
    await card.getByRole('button', { name: 'К списку', exact: true }).click()
    await card.waitFor({ state: 'hidden' })
    assert(await isFocused(rowOpener('check-10')), 'Back to the list focuses the row in its place')
  }, { view, clock: true, viewport: { width, height: 900 },
    checks: [demo, check(11, 'Second demo monitor', { target: 'https://second.example.test', last_status: 'down', last_message: 'HTTP 502' })] })
}

// focus on the row itself in the list: the poll takes it, focus goes to "К списку", not to the next row
scenario('selected-issue-resolved-inbox-1440-row-focus', async (page, state) => {
  await mainOf(keyLine(page, 'check-11')).click()
  const card = pane(page)
  await card.getByText('Second demo monitor', { exact: true }).waitFor()
  assert(await isFocused(mainOf(keyLine(page, 'check-11'))))
  state.checks[1].last_status = 'up'
  await page.clock.fastForward(15_000)
  await keyLine(page, 'check-11').waitFor({ state: 'detached' })
  await notice(card).getByText('Проблема решена или изменилась').waitFor()
  assert(await isFocused(card.getByRole('button', { name: 'К списку', exact: true })), 'Focus moves to "К списку"')
  assert.equal(await page.locator('.home-inbox-list .home-line[aria-current="true"]').count(), 0,
    'Another issue must not be selected silently')
  const before = state.calls.length
  await page.keyboard.press('r')
  await page.waitForTimeout(200)
  assert.deepEqual(state.calls.slice(before).filter((c) => c.method !== 'GET').map((c) => c.pathname), [])
  // j goes on from the place of the lost row
  await page.keyboard.press('j')
  assert.equal(await cursorKey(page), 'check-10')
}, { view: 'inbox', clock: true, viewport: { width: 1440, height: 900 },
  checks: [demo, check(11, 'Second demo monitor', { target: 'https://second.example.test', last_status: 'down', last_message: 'HTTP 502' })] })

scenario('detail-snapshot-follows-live-row', async (page, state) => {
  const target = keyLine(page, 'check-11')
  await mainOf(target).click()
  const card = pane(page)
  await card.locator('.home-queue-inspector-title').getByText('HTTP 502').waitFor()
  // focus leaves the list: nothing to move when the row goes
  await page.locator('.tagline').click()
  state.checks[1].last_message = 'HTTP 504'
  await page.clock.fastForward(15_000)
  await card.locator('.home-queue-inspector-title').getByText('HTTP 504').waitFor()
  state.checks[1].last_status = 'up'
  await page.clock.fastForward(15_000)
  await target.waitFor({ state: 'detached' })
  await notice(card).getByText('Проблема решена или изменилась').waitFor()
  assert.match(await card.locator('.home-queue-inspector-title').innerText(), /HTTP 504/, 'The snapshot is the last state of the row')
  await card.getByRole('button', { name: 'К списку', exact: true }).click()
  await notice(card).waitFor({ state: 'detached' })
  assert.equal(await keyLine(page, 'check-10').getAttribute('aria-current'), 'true')
  assert(await isFocused(mainOf(keyLine(page, 'check-10'))), 'Back to the list focuses the row in its place')
}, { view: 'inbox', clock: true, checks: [demo, check(11, 'Second demo monitor', { last_status: 'down', last_message: 'HTTP 502' })] })

const lowMemory = (id, name, mib) => server(id, name, {
  problems: [{ kind: 'mem', level: 1, sec: 'mem', text: `Demo memory low - ${mib} MiB` }],
})
const regrouped = [lowMemory(42, 'Demo host one', 120),
  server(44, 'Demo other host', { problems: [{ kind: 'mem_leak', level: 1, text: 'Demo memory leak' }] })]
scenario('issue-regrouped', async (page, state) => {
  const one = regrouped
  const card = pane(page)
  const memoryRow = inboxLine(page, 'Demo memory low')
  await mainOf(memoryRow).click()
  await card.getByText('Demo host one', { exact: true }).waitFor()
  state.servers.splice(0, state.servers.length, ...structuredClone([one[0], lowMemory(43, 'Demo host two', 96), one[1]]))
  await page.clock.fastForward(15_000)
  const group = memoryRow.filter({ hasText: 'серверов: 2' })
  await group.waitFor()
  assert.equal(await group.getAttribute('aria-current'), 'true', 'The group with the selected problem is selected')
  await notice(card).getByText('Проблема теперь в другой строке очереди').waitFor()
  await card.getByText('Demo host two', { exact: true }).waitFor()
  assert.equal(await card.getByText('Проблема решена или изменилась').count(), 0)
  assert(await isFocused(mainOf(group)), 'Focus follows the new row')

  state.servers.splice(0, state.servers.length, ...structuredClone(one))
  await page.clock.fastForward(15_000)
  await group.waitFor({ state: 'detached' })
  assert.equal(await memoryRow.getAttribute('aria-current'), 'true', 'The remaining problem is selected again')
  await notice(card).getByText('Проблема теперь в другой строке очереди').waitFor()
  await mainOf(inboxLine(page, 'Demo memory leak')).click()
  await notice(card).waitFor({ state: 'detached' })
}, { view: 'inbox', clock: true, checks: [demo], servers: regrouped })

// ---------- 6. refresh races ----------
{
  const ref = { object_type: 'check', object_id: demo.id, kind: 'status' }
  const old = { ...ref, id: '1'.repeat(32), status: 'remains', message: '', created_at: '2026-01-01T10:00:00Z' }
  const fresh = { ...old, id: '2'.repeat(32), status: 'checking', created_at: '2026-01-01T10:01:00Z' }
  const staleStarted = Promise.withResolvers(), finishStale = Promise.withResolvers()
  const nextStarted = Promise.withResolvers(), finishNext = Promise.withResolvers()
  let checking = false, polls = 0, overviewReads = 0
  scenario('refresh-stale-recheck', async (page, state) => {
    const row = keyLine(page, 'check-10')
    await mainOf(row).click()
    const button = recheck(pane(page))
    const summary = page.locator('.home-recheck-summary')
    await button.getByText('Проблема осталась').waitFor()
    const readsBefore = overviewReads
    checking = true
    await Promise.all([
      page.waitForResponse((r) => r.url().endsWith('/api/alert-rechecks') && r.request().method() === 'POST'),
      button.click(), staleStarted.promise,
    ])
    const staleResponse = page.waitForResponse((r) => r.url().endsWith('/api/alert-rechecks') && r.request().method() === 'GET')
    finishStale.resolve()
    await (await staleResponse).finished()
    await page.clock.runFor(2100)
    await Promise.race([nextStarted.promise, page.waitForTimeout(3000).then(() => assert.fail('The current job stopped polling'))])
    assert(await button.isDisabled(), 'The previous job must not complete the current check')
    assert.equal(overviewReads, readsBefore, 'The previous job must not refresh the list')
    state.checks[0].last_status = 'up'
    finishNext.resolve()
    await summary.getByText('подтверждено исправление: 1', { exact: false }).waitFor()
    await page.locator('.home-inbox-list').getByText('Нет активных проблем').waitFor()
    await button.waitFor({ state: 'hidden' })
  }, { view: 'inbox', clock: true, checks: [demo], handler: async (route, pathname, fallback, { method }) => {
    if (pathname === '/api/checks/overview') overviewReads++
    if (pathname !== '/api/alert-rechecks') return fallback()
    if (method === 'POST') {
      assert.deepEqual(route.request().postDataJSON(), ref)
      return route.fulfill({ json: fresh })
    }
    if (!checking) return route.fulfill({ json: [old] })
    if (++polls === 1) {
      staleStarted.resolve()
      await finishStale.promise
      return route.fulfill({ json: [old] })
    }
    nextStarted.resolve()
    await finishNext.promise
    return route.fulfill({ json: [{ ...fresh, status: 'fixed' }] })
  } })
}

{
  const job = { object_type: 'check', object_id: demo.id, kind: 'status', id: '3'.repeat(32),
    status: 'checking', message: '', created_at: '2026-01-01T10:00:00Z' }
  let exactPolls = 0
  scenario('refresh-missing-recheck', async (page) => {
    const row = keyLine(page, 'check-10')
    await mainOf(row).click()
    const button = recheck(pane(page))
    await button.click()
    await page.locator('.home-recheck-summary').getByText('Проверяю свежие данные…', { exact: false }).waitFor()
    await page.clock.runFor(2100)
    await button.getByText('Не удалось проверить').waitFor()
    assert(await button.isEnabled(), 'An inaccessible job must not block retries')
    assert(await row.isVisible(), 'No result cannot clear the alert')
    assert.equal(await row.getAttribute('aria-current'), 'true', 'No result keeps the problem selected')
    await page.clock.runFor(4500)
    assert.equal(exactPolls, 1, 'The terminal unavailable job stops polling')
  }, { view: 'inbox', clock: true, checks: [demo], handler: (route, pathname, fallback, { method, url }) => {
    if (pathname !== '/api/alert-rechecks') return fallback()
    if (method === 'POST') return route.fulfill({ json: job })
    const ids = url.searchParams.getAll('id')
    if (ids.length) {
      assert.deepEqual(ids, [job.id])
      exactPolls++
    }
    return route.fulfill({ json: [] })
  } })
}

for (const view of VIEWS) {
  let failing = '/api/checks/overview'
  scenario(`refresh-overview-errors-${view}`, async (page) => {
    const failures = page.locator('.home-failures')
    const siteError = failures.getByRole('status').filter({ hasText: 'Не удалось обновить данные о сайтах' })
    const serverError = failures.getByRole('status').filter({ hasText: 'Не удалось обновить данные о серверах' })
    const row = view === 'command' ? page.locator('.home-ccard[data-row-key="check-10"]')
      : view === 'map' ? page.locator('.home-map-list .home-line[data-row-key="check-10"]') : keyLine(page, 'check-10')
    const sitesMarker = (pattern) => (view === 'inbox'
      ? navItem(page, 'Сайты').locator('.home-inbox-nav-n').getByText('—', { exact: true })
      : page.getByRole('button', { name: new RegExp(`Сайты.*${pattern}`) }))
    await siteError.waitFor()
    await sitesMarker('Данные недоступны').waitFor()
    assert.equal(await page.getByText(/Нет активных проблем|Нет критичных проблем|Нет предупреждений/).count(), 0,
      'An unavailable source is not "no problems"')
    failing = ''
    await failures.getByRole('button', { name: 'Повторить запрос' }).click()
    await row.waitFor()
    await siteError.waitFor({ state: 'detached' })
    if (view === 'inbox') await mainOf(row).click()

    failing = '/api/checks/overview'
    await page.clock.fastForward(15_000)
    await siteError.waitFor()
    assert.match(await siteError.innerText(), /Данные на /)
    assert(await row.isVisible(), 'The last good result stays visible')
    if (view === 'inbox') {
      assert.equal(await row.getAttribute('aria-current'), 'true', 'A failed refresh keeps the selected problem')
      await navItem(page, 'Сайты').click()
      await page.locator('.home-inbox-area').getByText(/данные устарели/).waitFor()
    } else await sitesMarker('данные устарели').waitFor()

    failing = '/api/servers'
    await page.clock.fastForward(15_000)
    await siteError.waitFor({ state: 'detached' })
    await serverError.waitFor()
    assert(await row.isVisible(), 'A server failure keeps the site problems')
    failing = ''
    await failures.getByRole('button', { name: 'Повторить запрос' }).click()
    await serverError.waitFor({ state: 'detached' })
  }, { view, clock: true, checks: [demo], viewport: { width: 1600, height: 1000 },
    handler: (route, pathname, fallback) => (pathname === failing
      ? route.fulfill({ status: 503, json: { detail: 'Synthetic upstream failure' } }) : fallback()) })
}

{
  const id = 42, port = 1443, since = '2026-01-01T10:00:00Z'
  const problem = { kind: 'listen_gone', level: 1, text: 'Primary demo listener missing', sec: 'exposure', since, listen_port: port }
  const other = { ...problem, text: 'Second demo listener missing', listen_port: 2443 }
  const old = server(id, 'Demo TCP host', { agent_version: '9.9.0', problems: [problem, other] })
  const recurred = { ...old, problems: [{ ...problem, since: '2026-01-01T11:00:00Z', text: 'Demo listener stopped again' }] }
  const staleStarted = Promise.withResolvers(), finishStale = Promise.withResolvers()
  const retireStarted = Promise.withResolvers(), finishRetire = Promise.withResolvers()
  let phase = 'initial'
  scenario('refresh-retire-race', async (page) => {
    const first = inboxLine(page, problem.text)
    const second = inboxLine(page, other.text)
    const button = pane(page).getByRole('button', { name: 'Порт больше не нужен', exact: true })
    await mainOf(first).click()
    phase = 'stale'
    await page.clock.fastForward(15_000)
    await staleStarted.promise
    await button.click()
    await retireStarted.promise
    await mainOf(second).click()
    await button.click()
    await second.waitFor({ state: 'detached' })
    finishRetire.resolve()
    await first.waitFor({ state: 'detached' })
    const staleResponse = page.waitForResponse((r) => r.url().endsWith('/api/servers'))
    finishStale.resolve()
    await (await staleResponse).finished()
    await page.clock.runFor(500)
    assert.equal(await first.count() + await second.count(), 0, 'Neither a stale refresh nor a late answer restores a retired alert')
    phase = 'recurred'
    await page.clock.fastForward(15_000)
    await inboxLine(page, 'Demo listener stopped again').waitFor()
  }, { view: 'inbox', clock: true, handler: async (route, pathname, fallback) => {
    if (pathname === `/api/servers/${id}/listen/${port}/retire`) {
      assert.deepEqual(route.request().postDataJSON(), { missed_since: since })
      retireStarted.resolve()
      await finishRetire.promise
      return route.fulfill({ json: { ...old, problems: [other] } })
    }
    if (pathname === `/api/servers/${id}/listen/${other.listen_port}/retire`) return route.fulfill({ json: { ...old, problems: [] } })
    if (pathname !== '/api/servers') return fallback()
    if (phase === 'recurred') return route.fulfill({ json: [recurred] })
    if (phase === 'stale') {
      staleStarted.resolve()
      await finishStale.promise
    }
    return route.fulfill({ json: [old] })
  } })
}

{
  const id = 42
  const problems = [
    { kind: 'docker_restarts', level: 1, text: 'Demo container restarts', mute: 'restarts:docker:demo' },
    { kind: 'mem_leak', level: 1, text: 'Demo memory leak', mute: 'leak:proc:demo' },
    { kind: 'disk_health', level: 1, text: 'Demo disk read errors', mute: 'disk_health' },
    { kind: 'disk_health', level: 1, text: 'Demo disk write errors', mute: 'disk_health' },
  ]
  const host = server(id, 'Demo host', { problems })
  const firstStarted = Promise.withResolvers(), finishFirst = Promise.withResolvers()
  const writes = []
  let mutes = ['offline']
  scenario('refresh-parallel-mutes', async (page) => {
    const problem = (i) => inboxLine(page, problems[i].text)
    const mute = pane(page).getByRole('button', { name: 'Не алертить', exact: true })
    const permanent = pane(page).getByRole('button', { name: 'постоянно', exact: true })
    await mainOf(problem(0)).click()
    await mute.click()
    await firstStarted.promise
    await mainOf(problem(1)).click()
    await mute.click()
    await problem(1).waitFor({ state: 'detached' })
    await mainOf(problem(2)).click()
    await mute.click()
    await permanent.waitFor()
    await mainOf(problem(3)).click()
    await mute.waitFor()
    assert.equal(await permanent.count(), 0, 'One mute key may be shared by separate rows')
    await mainOf(problem(2)).click()
    await permanent.waitFor()
    finishFirst.resolve()
    await problem(0).waitFor({ state: 'detached' })
    assert.equal(await problem(1).count(), 0, 'A completed mute survives the other response')
    assert(await permanent.isVisible(), 'A refresh keeps the selected problem and its mute picker')
    assert.deepEqual(mutes, ['offline', problems[1].mute, problems[0].mute])
    assert.deepEqual(writes, problems.slice(0, 2).map(({ mute }) => ({ add: [mute], remove: [], replace_same_group: false })))
  }, { view: 'inbox', clock: true, handler: async (route, pathname, fallback) => {
    if (pathname === '/api/servers') return route.fulfill({ json: [{ ...host, alert_mutes: mutes }] })
    if (pathname !== `/api/servers/${id}/alert-mutes`) return fallback()
    const body = route.request().postDataJSON()
    writes.push(body)
    if (writes.length === 1) {
      firstStarted.resolve()
      await finishFirst.promise
    }
    mutes = [...mutes.filter((key) => !body.remove.includes(key)), ...body.add]
    return route.fulfill({ json: { ...host, alert_mutes: mutes } })
  } })
}

{
  let siteReads = 0
  scenario('refresh-services-scope', async (page) => {
    const problem = inboxLine(page, 'Demo queue stalled')
    await problem.waitFor()
    assert.equal(await inboxLine(page, 'Server-only alert').count(), 0)
    await navItem(page, 'Сервисы').click()
    await page.locator('.home-inbox-area').getByRole('button', { name: /Открыть раздел/ }).click()
    await page.locator('.home-page').waitFor({ state: 'detached' })
    assert.equal(siteReads, 0, 'Home must not fetch forbidden site data')
  }, { view: 'inbox', clock: true, role: 'viewer', sections: ['services'], servers: [server(42, 'Demo host', { problems: [
    { kind: 'queue_stuck', level: 2, text: 'Demo queue stalled', section: 'services', sec: 'queues' },
    { kind: 'mem', level: 2, text: 'Server-only alert' },
  ] })], handler: (route, pathname, fallback) => {
    if (pathname === '/api/checks/overview' || pathname === '/api/checks/local-probe-suggestions') siteReads++
    return fallback()
  } })
}

{
  let failed = true, rolloutReads = 0
  scenario('refresh-rollout-waits-for-servers', async (page) => {
    await page.locator('.home-failures').getByText('Не удалось обновить данные о серверах', { exact: false }).waitFor()
    await page.clock.runFor(100)
    assert.equal(rolloutReads, 0, 'Home waits for the initial server list')
    await page.locator('.topnav').getByRole('button', { name: 'Серверы', exact: true }).click()
    await page.getByText('Fixture servers unavailable', { exact: true }).waitFor()
    await page.clock.runFor(100)
    assert.equal(rolloutReads, 0, 'Servers wait for the initial server list')
    failed = false
    const rollout = page.waitForResponse((r) => r.url().endsWith('/api/servers/fleet-rollout'))
    await page.clock.fastForward(12_000)
    await (await rollout).finished()
    await page.getByText('Пока нет серверов.', { exact: false }).waitFor()
    await page.clock.runFor(100)
    assert.equal(rolloutReads, 1, 'A successful empty list triggers one request')
  }, { view: 'inbox', clock: true, checks: [demo], handler: (route, pathname, fallback) => {
    if (pathname === '/api/servers') return failed
      ? route.fulfill({ status: 503, json: { detail: 'Fixture servers unavailable' } })
      : route.fulfill({ json: [] })
    if (pathname === '/api/servers/fleet-rollout') {
      rolloutReads++
      return route.fulfill({ json: { agent: null, helpers: null } })
    }
    return fallback()
  } })
}

{
  const workers = [31, 32].map((id) => server(id, `worker-0${id - 30}`, {
    home_mutes: { 'd-acc': 'home:d-acc' }, last_report: { docker: { present: true, access: false } },
  }))
  const started = Promise.withResolvers(), finish = Promise.withResolvers()
  const writes = []
  scenario('refresh-group-mute-survives-reselect', async (page) => {
    const card = pane(page)
    const docker = inboxLine(page, 'Docker без доступа')
    const box = (name) => card.getByRole('checkbox', { name, exact: true })
    const bulk = card.getByRole('button', { name: /^заглушить выбранные/ })
    await mainOf(docker).click()
    await box('worker-01').check()
    await bulk.click()
    await started.promise
    // the card is recreated when another problem is selected and the group is selected again
    await mainOf(keyLine(page, 'check-10')).click()
    await mainOf(docker).click()
    await box('worker-02').check()
    assert(await bulk.isDisabled(), 'A pending group mute survives a selection change')
    finish.resolve()
    await bulk.waitFor()
    assert.deepEqual(writes, ['/api/servers/31/alert-mutes'])
  }, { view: 'inbox', clock: true, checks: [demo], servers: workers, handler: async (route, pathname, fallback) => {
    if (!/^\/api\/servers\/\d+\/alert-mutes$/.test(pathname)) return fallback()
    writes.push(pathname)
    started.resolve()
    await finish.promise
    return route.fulfill({ json: workers[0] })
  } })
}

// ---------- 7. the old queue checks on the new views ----------
scenario('queue-order-recheck-and-navigation', async (page, { jobs }) => {
  const critical = inboxLine(page, 'checkout.example.test')
  const urgentExpiry = inboxLine(page, 'auth.example.test')
  const edge = inboxLine(page, 'edge-01')
  const warning = inboxLine(page, 'portal.example.test')
  const card = pane(page)
  await critical.waitFor()
  await warning.waitFor()
  assert.equal(await lines(page).count(), 9)
  assert.equal(await page.locator('.home-inbox-list .home-line[data-severity="critical"]').count(), 4)
  assert((await critical.boundingBox()).y < (await warning.boundingBox()).y, 'Critical problems come before warnings')
  assert.equal(await urgentExpiry.getAttribute('data-severity'), 'critical', 'A certificate expiring in 3 days or less is critical')
  assert((await urgentExpiry.boundingBox()).y < (await warning.boundingBox()).y)
  assert.match(await edge.locator('.home-line-title').innerText(), /^оффлайн/i)
  assert.match(await edge.innerText(), /edge-01.*7 мин/s)
  assert.equal(await inboxLine(page, 'archive.example.test').count(), 0, 'A known problem is not in the list')
  assert.match(await navItem(page, 'Известные проблемы').innerText(), /1\s*$/)
  const meta = await memberColors(edge.locator('.home-line-meta'))
  assert(contrast(meta.text, meta.background) >= 4.5, 'Row metadata contrast in the dark theme')
  await shot(page, 'queue-implemented')

  await mainOf(critical).click()
  await recheck(card).click()
  await card.getByText('Проблема осталась').waitFor()
  await mainOf(urgentExpiry).click()
  await card.getByText('auth.example.test', { exact: true }).waitFor()
  assert.equal(await card.getByText('Проблема осталась').count(), 0, 'The job result belongs to its row')
  await mainOf(critical).click()
  await card.getByText('Проблема осталась').waitFor()
  assert.deepEqual(jobs.map(({ object_type, object_id, kind }) => ({ object_type, object_id, kind })),
    [{ object_type: 'check', object_id: 1, kind: 'status' }])
  assert.equal(new URL(page.url()).searchParams.get('check'), null, 'Selecting a row does not navigate')
  await card.getByRole('button', { name: 'Открыть объект', exact: true }).click()
  await page.waitForURL((url) => url.searchParams.get('check') === '1')
}, { ...queue, view: 'inbox' })

scenario('queue-desktop-layout', async (page) => {
  const expiry = inboxLine(page, 'auth.example.test')
  await mainOf(expiry).click()
  const card = pane(page)
  const listBox = await page.locator('.home-inbox-list').boundingBox()
  const cardBox = await card.boundingBox()
  assert(cardBox.x >= listBox.x + listBox.width - 1, 'The details are beside the list on a wide viewport')
  assert(await noHScroll(page))
  assert(await fits(page.locator('.home-inbox-list')), 'The list fits its container')
  for (const row of await lines(page).all()) assert(await fits(row), 'Every row fits')
  await recheck(card).waitFor()
  await card.getByRole('button', { name: /Напомнить позже.*сертификатом/ }).waitFor()
  await card.getByRole('button', { name: 'Открыть объект', exact: true }).waitFor()
  await page.getByRole('button', { name: 'Тема', exact: true }).click()
  assert.equal(await page.locator('html').getAttribute('data-theme'), 'light')
  await shot(page, 'queue-light')
}, { ...queue, view: 'inbox' })

scenario('queue-fluid-panel-width', async (page) => {
  const metrics = []
  const alignment = (locator) => locator.evaluate((element) => {
    const header = document.querySelector('.app > .header').getBoundingClientRect()
    const box = element.getBoundingClientRect()
    return { viewport: [innerWidth, innerHeight], documentWidth: document.documentElement.scrollWidth,
      width: box.width, left: box.left - header.left, right: box.right - header.right }
  })
  await lines(page).first().waitFor()
  for (const [width, height] of [[2150, 800], [3440, 1440], [1440, 900], [320, 800]]) {
    await page.setViewportSize({ width, height })
    metrics.push({ section: 'home', ...await alignment(page.locator('.home-page')) })
    if (width === 2150 || width === 320) await shot(page, `fluid-home-${width}`, width === 320)
  }
  await page.setViewportSize({ width: 2150, height: 800 })
  for (const [nav, heading] of [['Сайты', 'Мониторы'], ['Серверы', 'Серверы']]) {
    await page.locator('.topnav').getByRole('button', { name: nav, exact: true }).click()
    await page.getByRole('heading', { name: heading, exact: true }).waitFor()
    metrics.push({ section: heading, ...await alignment(page.locator('.checks-head')) })
  }
  if (out) await writeFile(path.join(out, 'fluid-layout.json'), JSON.stringify(metrics, null, 2) + '\n')
  for (const m of metrics) {
    const [width] = m.viewport
    const label = `${m.section} at ${width}px`
    assert(m.documentWidth <= width + 1, `${label}: no horizontal page overflow`)
    assert(Math.abs(m.left) <= 2 && Math.abs(m.right) <= 2, `${label}: header and content align`)
    const expected = { 1440: 1249, 2150: 1583, 3440: 2189 }[width]
    if (expected) assert(Math.abs(m.width - expected) < 24, `${label}: content width close to ${expected}px, got ${m.width}`)
  }
}, { ...queue, view: 'inbox', viewport: { width: 2150, height: 800 } })

scenario('queue-mobile-keyboard-and-focus', async (page) => {
  const checkout = mainOf(inboxLine(page, 'checkout.example.test'))
  const expiry = mainOf(inboxLine(page, 'auth.example.test'))
  const card = drawer(page)
  await checkout.waitFor()
  for (const width of [390, 320]) {
    await page.setViewportSize({ width, height: 960 })
    await checkout.focus()
    await page.keyboard.press('Enter')
    await card.getByText('checkout.example.test', { exact: true }).waitFor()
    assert.equal(await inboxLine(page, 'checkout.example.test').getAttribute('aria-current'), 'true')
    assert(await noHScroll(page), 'The page fits the phone')
    assert(await fits(card), 'The details fit the phone')
    assert(await fits(inboxLine(page, 'checkout.example.test')), 'The row fits the phone')
    await recheck(card).press('Escape')
    await card.waitFor({ state: 'hidden' })
    assert(await isFocused(checkout), 'Escape returns focus to the row')
    await expiry.click()
    await card.getByText('auth.example.test', { exact: true }).waitFor()
    if (width === 390) await shot(page, 'queue-mobile')
    await card.getByRole('button', { name: 'Закрыть подробности', exact: true }).click()
    await card.waitFor({ state: 'hidden' })
    assert(await isFocused(expiry), 'Close returns focus to the row')
  }
}, { ...queue, view: 'inbox', viewport: { width: 390, height: 960 } })

for (const view of VIEWS) {
  scenario(`queue-scoped-viewer-${view}`, async (page, { calls }) => {
    const card = view === 'inbox' ? pane(page) : drawer(page)
    await opener(page, view, 'checkout.example.test').click()
    await card.getByText('checkout.example.test', { exact: true }).waitFor()
    assert.equal(await page.getByText('edge-01').count(), 0)
    assert.equal(await recheck(card).count(), 0)
    assert.equal(await card.getByRole('button', { name: 'Открыть объект', exact: true }).count(), 1)
    if (view !== 'inbox') {
      await page.keyboard.press('Escape')
      await card.waitFor({ state: 'hidden' })
    }
    await opener(page, view, 'media.example.test').click()
    await card.getByText('media.example.test', { exact: true }).waitFor()
    assert.equal(await card.getByRole('button', { name: /Напомнить позже/ }).count(), 0)
    assert.equal(await page.locator('.home-quick, .home-sel-box').count(), 0, 'No quick actions or checkboxes')
    const areas = view === 'command' ? page.locator('.home-ktile') : view === 'map' ? page.locator('.home-area-chip')
      : page.locator('.home-inbox-nav-item').filter({ hasText: /^(Сайты|Серверы|Сервисы|Docker|Kubernetes|Бэкапы)/ })
    assert.equal(await areas.count(), 1)
    if (view === 'map') assert.equal(await page.locator('.home-map-tile[data-key^="srv:"]').count(), 0)
    assert.equal(calls.some(({ pathname }) => pathname === '/api/servers'), false)
    assert.equal(calls.some(({ method }) => ['POST', 'PATCH', 'PUT', 'DELETE'].includes(method)), false)
  }, { ...queue, role: 'viewer', sections: ['sites'], view })
}

{
  const { promise, resolve } = Promise.withResolvers()
  scenario('queue-loading-and-empty', async (page) => {
    try {
      await page.getByText(/загрузка/i).first().waitFor()
      assert.equal(await page.getByText('Нет активных проблем').count(), 0)
    } finally {
      resolve()
    }
    const list = page.locator('.home-inbox-list')
    await list.getByText('Нет активных проблем').waitFor()
    await navItem(page, 'Сайты').click()
    await list.getByText('Нет активных проблем').waitFor()
    assert.equal(await page.locator('.home-line[aria-current="true"]').count(), 0)
  }, { view: 'inbox', waitForSites: promise })
}

scenario('queue-grouped-actions', async (page, { jobs, writes }) => {
  const card = pane(page)
  const memory = inboxLine(page, 'Память заполнена')
  const docker = inboxLine(page, 'Docker без доступа')
  await mainOf(memory).click()
  assert.equal(await memory.getAttribute('aria-current'), 'true')
  await card.getByText('доступно 120 МиБ', { exact: false }).waitFor()
  await card.getByText('доступно 168 МиБ', { exact: false }).waitFor()
  assert.equal(await lines(page).count(), 2)

  await mainOf(docker).click()
  const checkbox = (name) => card.getByRole('checkbox', { name, exact: true })
  await checkbox('worker-01').waitFor()
  await checkbox('worker-02').waitFor()
  await checkbox('worker-01').check()
  assert.equal(await checkbox('worker-02').isChecked(), false)
  await card.getByRole('button', { name: 'заглушить выбранные (1)', exact: true }).click()
  await card.getByRole('button', { name: 'заглушено 1, показать', exact: true }).click()
  await memberActions(card, 'worker-01').click()
  await card.getByRole('button', { name: 'вернуть', exact: true }).click()
  await checkbox('worker-01').waitFor()
  assert.deepEqual(writes.map(({ pathname, body }) => ({ pathname, body })), [
    { pathname: '/api/servers/31/alert-mutes', body: { add: ['home:d-acc'], remove: [], replace_same_group: true } },
    { pathname: '/api/servers/31/alert-mutes', body: { add: [], remove: ['home:d-acc'], replace_same_group: false } },
  ])
  await recheck(page.locator('.home-inbox-pane .home-detail > div > .home-queue-inspector-actions')).click()
  await card.getByText(/Проблема осталась/).first().waitFor()
  assert.deepEqual(jobs.map(({ object_type, object_id, kind }) => ({ object_type, object_id, kind }))
    .sort((a, b) => a.object_id - b.object_id), [31, 32].map((object_id) => ({ object_type: 'server', object_id, kind: 'home:d-acc' })))
}, { view: 'inbox', role: 'editor', sections: ['servers', 'docker'], servers: ['worker-01', 'worker-02'].map((name, index) =>
  server(31 + index, name, {
    home_mutes: { 'd-acc': 'home:d-acc' },
    last_report: { docker: { present: true, access: false }, caps },
    alert_since: { mem: ago(24) },
    problems: [{ kind: 'mem', level: 1, sec: 'mem', text: 'Память заполнена - доступно ' + (120 + index * 48) + ' МиБ' }],
  })) })

const longServer = 'app-worker-' + 'archival'.repeat(6) + '-02'
const longPackages = ['PostgreSQL 12', 'PHP 7.4', 'Node.js 16', 'Python 3.8', 'Redis 5',
  'Debian Security Tools 2.0', 'MariaDB 10.3', 'OpenJDK 8', 'Fixture' + 'dbconnector'.repeat(8)]
const softwareServers = [['app-01', ['PostgreSQL 12']], [longServer, longPackages], ['app-03', ['PHP 7.3']]]
  .map(([name, packages], i) => {
    const mute = `home:sw-eol@fixture-${i}`
    return server(51 + i, name, {
      sw_advice: packages.map((what) => ({ what, level: 2 })),
      home_mutes: { 'sw-eol': mute }, alert_mutes: i === 2 ? [mute] : [],
      last_report: { caps },
    })
  })
const backupServers = [server(54, 'backup-node-01', {
  backup_growth: { ts: Date.parse(ago(120)) / 1000, text: 'Бэкап вырос - 12 ГиБ' },
}), server(55, 'backup-node-02', {
  backup_growth: { ts: Date.parse(ago(180)) / 1000, text: 'Бэкап вырос - 18 ГиБ' },
})]
const manyServers = Array.from({ length: 18 }, (_, i) => server(60 + i, `memory-node-${100 + i}`, {
  problems: [{ kind: 'mem', level: 1, sec: 'mem', text: `Заканчивается память - ${100 + i} МиБ` }],
  last_report: { caps },
}))
const warningChecks = Array.from({ length: 6 }, (_, i) => check(80 + i, `slow-${i + 1}.example.test`, { last_status: 'degraded' }))

scenario('queue-dense-warning-groups', async (page, { jobs, writes }) => {
  const card = pane(page)
  const software = inboxLine(page, 'ПО без поддержки')
  const backup = inboxLine(page, 'Бэкап вырос')
  const memory = inboxLine(page, 'Заканчивается память')
  await software.waitFor()
  assert.equal(await lines(page).count(), 9, 'Every warning is listed')
  assert.equal(await page.getByRole('button', { name: /Показать еще/ }).count(), 0)

  await mainOf(backup).click()
  await card.getByText('18 ГиБ', { exact: true }).waitFor()
  await mainOf(memory).click()
  const last = card.getByRole('button', { name: 'memory-node-117', exact: true })
  await last.scrollIntoViewIfNeeded()
  assert(await card.evaluate((element) => element.scrollTop > 0), 'Long groups scroll within the details pane')
  assert(await last.evaluate((element) => {
    const box = element.closest('aside').getBoundingClientRect()
    const target = element.getBoundingClientRect()
    return target.top >= box.top && target.bottom <= box.bottom
  }), 'The last member is reachable inside the pane')

  await mainOf(software).click()
  const disclosure = memberActions(card, longServer)
  await disclosure.waitFor()
  assert.equal(await card.evaluate((element) => element.scrollTop), 0, 'Another problem shows the start of the details')
  const packages = card.getByText(longPackages.join(', '), { exact: true })
  await packages.waitFor()
  assert((await packages.boundingBox()).height <= 60, 'The collapsed package preview stays compact')
  assert.equal(await recheck(card).count(), 1, 'The bulk action is available while member actions are collapsed')
  assert.equal(await card.getByRole('button', { name: 'Не алертить', exact: true }).count(), 0)
  assert.equal(await disclosure.getAttribute('aria-expanded'), 'false')
  await disclosure.press('Enter')
  assert.equal(await disclosure.getAttribute('aria-expanded'), 'true')
  assert(await isFocused(disclosure))
  assert(await packages.evaluate((el) => el.scrollHeight <= el.clientHeight + 1), 'The expanded list shows every package')
  const member = card.locator('.home-queue-inspector-member').filter({ has: memberActions(page, longServer) })
  assert.equal(await recheck(card).count(), 2)
  assert.equal(await card.getByRole('button', { name: 'Не алертить', exact: true }).count(), 1)
  if (out) await card.screenshot({ path: path.join(out, 'queue-dense-inspector.png'), animations: 'disabled' })
  await recheck(member).click()
  await member.getByText('Проблема осталась').waitFor()
  assert.deepEqual(jobs.map(({ object_type, object_id, kind }) => ({ object_type, object_id, kind })),
    [{ object_type: 'server', object_id: 52, kind: 'home:sw-eol' }])

  await mainOf(backup).click()
  await card.getByRole('button', { name: 'backup-node-02', exact: true }).waitFor()
  assert.equal(await disclosure.count(), 0)
  await mainOf(software).click()
  assert.equal(await disclosure.getAttribute('aria-expanded'), 'false')
  assert.equal(await recheck(card).count(), 1)
  await card.getByRole('button', { name: 'заглушено 1, показать', exact: true }).click()
  const restoreDisclosure = memberActions(card, 'app-03')
  assert.equal(await card.getByRole('button', { name: 'вернуть', exact: true }).count(), 0)
  await restoreDisclosure.press('Enter')
  await card.getByRole('button', { name: 'вернуть', exact: true }).click()
  await card.getByRole('checkbox', { name: 'app-03', exact: true }).waitFor()
  assert.deepEqual(writes.map(({ pathname, body }) => ({ pathname, body })), [{
    pathname: '/api/servers/53/alert-mutes', body: { add: [], remove: ['home:sw-eol@fixture-2'], replace_same_group: false },
  }])
  await shot(page, 'queue-dense-warnings')
}, { view: 'inbox', checks: warningChecks, servers: [...softwareServers, ...backupServers, ...manyServers],
  // lower than the 18-member group: the pane has to scroll
  viewport: { width: 1440, height: 700 } })

scenario('queue-mobile-group-actions', async (page) => {
  const software = mainOf(inboxLine(page, 'ПО без поддержки'))
  const card = drawer(page)
  const close = card.getByRole('button', { name: 'Закрыть подробности', exact: true })
  await software.focus()
  await page.keyboard.press('Enter')
  await close.waitFor()
  assert(await isFocused(close), 'Focus moves into the drawer')
  const packages = card.getByText(longPackages.join(', '), { exact: true })
  await packages.waitFor()
  assert((await packages.boundingBox()).height <= 60, 'The collapsed package preview stays compact at 320px')
  assert(await fits(card), 'Long member content and actions fit the drawer')
  const disclosure = memberActions(card, longServer)
  await disclosure.press('Enter')
  assert.equal(await disclosure.getAttribute('aria-expanded'), 'true')
  for (const text of [packages, card.getByText(longServer, { exact: true })]) {
    assert(await text.evaluate((el) => el.scrollWidth <= el.clientWidth + 1 && el.scrollHeight <= el.clientHeight + 1),
      'The host name and the package list wrap without clipping at 320px')
  }
  assert(await noHScroll(page))
  const recheckMember = recheck(card.locator('.home-queue-inspector-member').filter({ has: memberActions(page, longServer) }))
  await recheckMember.press('Escape')
  assert.equal(await disclosure.getAttribute('aria-expanded'), 'false')
  assert(await isFocused(disclosure))
  assert(await card.isVisible(), 'Escape closes the member actions first')
  await page.keyboard.press('Escape')
  await card.waitFor({ state: 'hidden' })
  assert(await isFocused(software), 'Focus returns to the row')
}, { view: 'inbox', servers: softwareServers, viewport: { width: 320, height: 960 } })

scenario('queue-group-member-themes', async (page) => {
  const card = pane(page)
  const verify = async (title, name, theme) => {
    await mainOf(inboxLine(page, title)).click()
    const link = card.getByRole('button', { name, exact: true })
    await link.waitFor()
    await page.mouse.move(0, 0)
    const normal = await memberColors(link)
    assert.notDeepEqual(normal.text, normal.accent, `${theme}: a group member uses a dedicated text color`)
    assert(contrast(normal.text, normal.background) >= 4.5, `${theme}: ${name} text contrast`)
    await link.hover()
    const hover = await memberColors(link)
    assert(contrast(hover.text, hover.background) >= 4.5, `${theme}: ${name} hover text contrast`)
    assert(hover.decoration.includes('underline'), `${theme}: hover marks the navigation control`)
    await page.mouse.move(0, 0)
    await link.press('Tab')
    await page.keyboard.press('Shift+Tab')
    assert(await link.evaluate((element) => element.matches(':focus-visible')))
    const focus = await memberColors(link)
    assert(contrast(focus.text, focus.background) >= 4.5, `${theme}: ${name} keyboard focus text contrast`)
    assert(focus.focusRing && contrast(focus.outline, focus.background) >= 3, `${theme}: ${name} focus ring contrast`)
  }
  for (const theme of ['dark', 'light']) {
    if (theme === 'light') await page.getByRole('button', { name: 'Тема', exact: true }).click()
    assert.equal(await page.locator('html').evaluate((element) => getComputedStyle(element).colorScheme), theme)
    await verify('Бэкап вырос', 'backup-node-01', theme)
    await verify('ПО без поддержки', 'app-01', theme)
  }
}, { view: 'inbox', servers: [...backupServers, ...softwareServers] })

scenario('queue-mark-known', async (page, { writes }) => {
  const signal = 'Память занята на 88%'
  const note = 'Увеличим лимит во время окна обслуживания'
  const target = inboxLine(page, signal)
  await mainOf(target).click()
  await pane(page).getByRole('button', { name: 'Отметить как известную', exact: true }).click()
  const dialog = page.locator('.known-dialog')
  await dialog.getByPlaceholder('Что известно: кто чинит, когда, где тикет').fill(note)
  await dialog.getByRole('button', { name: 'Отметить', exact: true }).click()
  await target.waitFor({ state: 'detached' })
  await navItem(page, 'Известные проблемы').click()
  await page.locator('.home-inbox-block').getByText(note, { exact: false }).waitFor()
  assert.deepEqual(writes.map(({ pathname, body }) => ({ pathname, body })),
    [{ pathname: '/api/servers/41/known/mem', body: { text: note, days: 0 } }])
}, { view: 'inbox', servers: [server(41, 'worker-04', {
  alert_since: { mem: ago(24) }, problems: [{ kind: 'mem', level: 1, text: 'Память занята на 88%', sec: 'mem' }],
})] })

// ---------- 8. site alerts, maintenance windows and update policy ----------
const siteDomain = 'example-monitoring-service.test'
const statusName = 'Unavailable demo monitor'
const sslName = 'Certificate demo monitor'
const siteChecks = [
  ...Array.from({ length: 9 }, (_, i) => check(i + 1, `web${i + 1}.${siteDomain}`, {
    check_domain: true, domain_days: 9 + i, domain_warn_days: [30], probe_local: i > 0,
  })),
  check(10, statusName, { target: 'https://status.example.test', last_status: 'down', last_message: 'HTTP 503' }),
  check(11, sslName, { target: 'https://ssl.example.test', check_ssl: true, probe_local: true, ssl_days: 14, ssl_warn_days: [14] }),
]
const hour = 3600_000
const at = (offset) => new Date(Date.now() + offset * hour).toISOString()
const maintenance = [
  { id: 1, title: 'Demo maintenance', active: true, starts_at: at(-1), ends_at: at(1), cur_end: at(1), next_start: null },
  { id: 2, title: 'Demo upcoming window', active: false, starts_at: at(2), ends_at: at(3), cur_end: null, next_start: at(2) },
].map((window) => ({
  server_ids: [42], check_ids: [1], finished: false, repeat: '', weekdays: [], verify: true, note: '', created_by: 'fixture', ...window,
}))
const legacy = server(42, 'Demo server', {
  hostname: 'legacy-node', agent_version: '2.10', agent_can_update: true, helper_rollout: true, skip_kervax_updates: false,
})
const site = {
  checks: siteChecks, servers: [legacy], maintenance, agentRelease: { version: '2.71' },
  rollout: (state) => (state.servers[0].skip_kervax_updates ? {} : { helpers: { hosts: ['legacy-node'], at: at(-1) } }),
}

scenario('site-alerts-layout-and-actions', async (page, state) => {
  const grouped = inboxLine(page, siteDomain)
  const status = inboxLine(page, statusName)
  const ssl = inboxLine(page, sslName)
  const posts = () => state.calls.filter((c) => c.method === 'POST' && c.pathname !== '/api/panel-errors/front')
    .map(({ pathname, body }) => ({ pathname, body }))
  await grouped.waitFor()
  await ssl.waitFor()
  for (const width of [850, 1440, 390, 320]) {
    await page.setViewportSize({ width, height: 900 })
    const card = width > 1100 ? pane(page) : drawer(page)
    await mainOf(grouped).click()
    await card.getByText('доступно 1 из 9').waitFor()
    await card.getByText(siteDomain).first().waitFor()
    await shot(page, `sites-${width}`)
    const metaLines = await grouped.locator('.home-line-meta').evaluate((element) => {
      const range = document.createRange()
      range.selectNodeContents(element)
      return new Set([...range.getClientRects()].map((rect) => rect.y)).size
    })
    assert.equal(metaLines, 1, `The domain metadata stays on one line at ${width}px`)
    assert(await noHScroll(page), `Page overflow at ${width}px`)
    assert(await fits(page.locator('.home-inbox-list')), `List overflow at ${width}px`)
    assert(await fits(card), `Details overflow at ${width}px`)
    for (const item of [grouped, status, ssl]) assert(await fits(item), `Site alert overflow at ${width}px`)
    if (width <= 1100) {
      await page.keyboard.press('Escape')
      await card.waitFor({ state: 'hidden' })
    }
  }
  await page.evaluate(() => { document.documentElement.dataset.theme = 'light' })
  await shot(page, 'sites-320-light')
  await page.evaluate(() => { document.documentElement.dataset.theme = 'dark' })

  const card = drawer(page)
  const snooze = card.getByRole('button', { name: 'Напомнить позже или не следить за сертификатом', exact: true })
  await mainOf(grouped).click()
  await recheck(card).click()
  await card.getByText('Проблема осталась').waitFor()
  assert.deepEqual(posts()[0], { pathname: '/api/alert-rechecks', body: { object_type: 'check', object_id: 1, kind: 'domain' } })
  await page.keyboard.press('Escape')
  await mainOf(status).click()
  await recheck(card).click()
  await card.getByText('Проблема осталась').waitFor()
  assert.deepEqual(posts()[1], { pathname: '/api/alert-rechecks', body: { object_type: 'check', object_id: 10, kind: 'status' } })
  await page.keyboard.press('Escape')

  await mainOf(ssl).click()
  await snooze.waitFor()
  assert.equal(await recheck(card).count(), 0, 'An unavailable recheck has no button')
  await snooze.press('Enter')
  await shot(page, 'sites-320-snooze')
  assert(await fits(card), 'Open snooze options fit')
  await card.getByRole('button', { name: 'напомнить за 7 дней', exact: true }).click()
  await ssl.waitFor({ state: 'detached' })
  await card.waitFor({ state: 'hidden' })
  assert.equal(await notice(page.locator('body')).count(), 0, 'The own snooze needs no resolved notice')
  await navItem(page, 'Заглушенные сроки сайтов').click()
  await page.locator('.home-inbox-block .home-attention-row').filter({ hasText: sslName })
    .getByRole('button', { name: 'вернуть', exact: true }).click()
  await navItem(page, 'Все активные').click()
  await mainOf(ssl).click()
  await snooze.waitFor()
  assert.deepEqual(posts().slice(2), [7, null].map((mode) => ({ pathname: '/api/checks/11/expiry-snooze', body: { kind: 'ssl', mode } })))
  await page.keyboard.press('Escape')

  await mainOf(grouped).click()
  await card.getByRole('button', { name: 'Открыть объект', exact: true }).click()
  await page.waitForURL((url) => url.searchParams.get('check') === '1')
}, { ...site, view: 'inbox', viewport: { width: 850, height: 900 } })

scenario('site-maintenance-off-home', async (page) => {
  await page.locator('.home-page').waitFor()
  await page.getByRole('button', { name: 'Меню', exact: true }).click()
  await page.getByRole('button', { name: 'Окна обслуживания', exact: true }).click()
  await page.getByRole('heading', { name: 'Окна обслуживания', exact: true }).waitFor()
  for (const { title } of maintenance) await page.getByRole('row').filter({ hasText: title }).waitFor()
  await page.getByRole('button', { name: 'Закрыть', exact: true }).click()
  const activeChip = page.locator('.note-chip[title*="Demo maintenance"]').filter({ hasText: '🚧' })
  for (const section of ['Сайты', 'Серверы']) {
    await page.locator('.topnav').getByRole('button', { name: section, exact: true }).click()
    await activeChip.waitFor()
    assert.equal(await page.locator('.note-chip[title*="Demo upcoming window"]').count(), 0)
  }
  await page.getByTitle('На главную', { exact: true }).click()
  await page.locator('.home-page').waitFor()
  for (const { title } of maintenance) {
    assert.equal(await page.getByText(title, { exact: false }).count(), 0, 'Maintenance windows stay off the home page')
  }
  assert.equal(await activeChip.count(), 0)
}, { ...site, view: 'command', viewport: { width: 1440, height: 900 } })

scenario('site-update-policy', async (page, state) => {
  const updates = page.locator('.home-xblock[aria-label="Обновления"]')
  const host = updates.getByRole('button', { name: 'legacy-node', exact: true })
  const option = page.getByRole('checkbox', { name: 'Пропускать обновления Kervax', exact: true })
  const save = page.getByRole('button', { name: 'Сохранить', exact: true })
  const editSettings = async () => {
    await page.getByTitle('Изменить', { exact: true }).click()
    await option.waitFor()
  }
  await host.click()
  await page.getByTitle('Обновить агент этой ноды (проверит подпись и хеш)').waitFor()
  await editSettings()
  assert.equal(await option.isChecked(), false)
  await option.check()
  await save.click()
  await option.waitFor({ state: 'hidden' })
  await page.getByText('Обновления пропускаются', { exact: true }).waitFor()
  assert.equal(await page.getByTitle('Обновить агент этой ноды (проверит подпись и хеш)').count(), 0)
  await editSettings()
  assert.equal(await option.isChecked(), true, 'The opt-out is saved on the server')
  await page.locator('.alerts-modal').getByRole('button', { name: 'Закрыть', exact: true }).click()
  await page.locator('.detail-server').getByTitle('Закрыть', { exact: true }).click()
  await page.getByTitle('На главную', { exact: true }).click()
  await page.locator('.home-page').waitFor()
  assert.equal(await updates.count(), 0, 'An excluded server keeps no pending update')
  await page.goto(new URL('/?server=42', base).href)
  await editSettings()
  await option.uncheck()
  await save.click()
  await option.waitFor({ state: 'hidden' })
  await page.locator('.detail-server').getByTitle('Закрыть', { exact: true }).click()
  await page.getByTitle('На главную', { exact: true }).click()
  await host.waitFor()
  assert.deepEqual(state.writes.filter((w) => w.method === 'PATCH').map((w) => w.body.skip_kervax_updates), [true, false])
}, { ...site, view: 'command', viewport: { width: 1440, height: 900 } })

// ---------- 9. new domains found on servers ----------
const discoveryPath = '/api/checks/discovered'
const discovered = {
  domains: ['alpha.example.test', 'beta.example.test', 'gamma.example.test', '*.example.test',
    'existing.example.test', 'ignored.example.test'].map((domain) => ({ domain, servers: ['example-node'] })),
  hosts: { 'existing.example.test': 1 }, ignored: ['ignored.example.test'], groups: [],
}

scenario('domain-suggestions', async (page, state) => {
  const block = page.locator('.home-xblock[aria-label="Новые домены"]')
  const count = (n) => block.locator('.home-xblock-head .net-n').filter({ hasText: new RegExp(`^${n}$`) }).waitFor()
  const row = (domain) => block.locator('li').filter({ hasText: domain })
  const modal = page.locator('.adopt-modal')
  const reads = () => state.calls.filter((c) => c.pathname === discoveryPath).length
  await count(3)
  state.discovered.domains.push({ domain: 'delta.example.test', servers: ['example-node'] })
  await page.clock.fastForward(120_000)
  await count(4)
  assert.equal(state.calls.filter((c) => c.pathname === discoveryPath + '/probe').length, 0, 'Polling does not probe sites')
  assert(await fits(block), 'Mobile overflow')
  await block.getByRole('button', { name: 'Все домены (4)' }).click()
  await modal.getByText('delta.example.test', { exact: true }).waitFor()
  await modal.getByRole('button', { name: 'Закрыть', exact: true }).click()

  await row('beta.example.test').getByRole('button', { name: 'Не мониторить' }).click()
  await count(3)
  assert.deepEqual(state.writes.find((w) => w.pathname === discoveryPath + '/ignore').body, { domains: ['beta.example.test'], ignore: true })
  await row('alpha.example.test').getByRole('button', { name: 'Добавить', exact: true }).click()
  assert.equal(await modal.getByText('delta.example.test', { exact: true }).count(), 0)
  await modal.getByRole('button', { name: 'Поставить на мониторинг' }).click()
  await modal.getByRole('button', { name: 'Готово' }).click()
  await count(2)
  assert.deepEqual(state.writes.find((w) => w.pathname === '/api/checks/adopt').body.domains, ['alpha.example.test'])

  await block.getByRole('button', { name: 'Не показывать на главной' }).click()
  await block.waitFor({ state: 'detached' })
  const before = reads()
  await page.reload()
  await page.getByRole('button', { name: 'Сайты', exact: true }).waitFor()
  await page.clock.fastForward(120_000)
  assert.equal(reads(), before, 'A hidden block does not poll, also after a reload')

  // one source: the settings window and the Sites button
  let settings = await openSettings(page)
  const box = settings.getByRole('checkbox', { name: /Показывать домены/ })
  assert.equal(await box.isChecked(), false)
  await box.check()
  await count(2)
  await box.uncheck()
  await block.waitFor({ state: 'detached' })
  await page.keyboard.press('Escape')
  await page.getByRole('button', { name: 'Сайты', exact: true }).click()
  await page.getByRole('button', { name: 'Показывать новые домены на главной' }).click()
  await page.getByRole('button', { name: 'Показывать новые домены на главной' }).waitFor({ state: 'detached' })
  settings = await openSettings(page)
  assert(await settings.getByRole('checkbox', { name: /Показывать домены/ }).isChecked(), 'The Sites button turns the setting on')
  await page.keyboard.press('Escape')

  await page.getByRole('button', { name: 'Посмотреть и добавить' }).click()
  await modal.getByRole('button', { name: 'ненужных: 2' }).click()
  await modal.locator('.adopt-row').filter({ hasText: 'beta.example.test' }).getByTitle('Вернуть в предложения').click()
  await modal.getByRole('button', { name: 'скрыть ненужные (1)' }).waitFor()
  await modal.getByRole('button', { name: 'Закрыть', exact: true }).click()
  await page.locator('.brand-link').click()
  await count(3)
}, { view: 'command', role: 'editor', sections: ['sites'], clock: true, discovered, viewport: { width: 360, height: 800 } })

for (const [role, sections] of [['viewer', ['sites']], ['editor', ['servers']]]) {
  scenario(`domain-suggestions-hidden-${role}-${sections[0]}`, async (page, state) => {
    await page.locator('.brand-link').waitFor()
    await page.locator('.home-page').waitFor()
    await page.waitForLoadState('networkidle')
    assert.equal(await page.locator('.home-domain-suggestions').count(), 0)
    assert.equal(state.calls.some((c) => c.pathname === discoveryPath), false)
    const settings = await openSettings(page)
    assert.equal(await settings.getByRole('checkbox').count(), 0, 'No domain hints switch without the right to add sites')
  }, { view: 'command', role, sections, discovered, viewport: { width: 360, height: 800 } })
}

// ---------- 10. viewer and unavailable sources in every view ----------
for (const view of VIEWS) {
  scenario(`viewer-${view}`, async (page) => {
    await fleetReady(page, view)
    await page.waitForTimeout(300)
    assert.equal(await page.locator('.home-quick, .home-sel-box').count(), 0, 'No quick actions or checkboxes')
    const bad = await page.locator('.home-page button:visible').evaluateAll((els, source) => {
      const re = new RegExp(source)
      return els.filter((b) => re.test(`${b.textContent} ${b.getAttribute('aria-label') ?? ''} ${b.title ?? ''}`))
        .map((b) => (b.getAttribute('aria-label') || b.textContent).trim().slice(0, 60))
    }, MUTATING.source)
    assert.deepEqual(bad, [], 'Mutating buttons for a viewer')
    if (view === 'inbox') await page.keyboard.press('j')
    else await firstOpener(page, view).click()
    await page.waitForTimeout(200)
    assert.deepEqual(await page.locator('.home-detail button:visible').evaluateAll((els) => els
      .map((b) => (b.getAttribute('aria-label') || b.textContent).trim())
      .filter((s) => /Перепровер|Исправил|Не алертить|Заглушить|известн/.test(s))), [])
    await shot(page, `viewer-${view}-1600-dark`)
  }, { ...fleet, role: 'viewer', view, viewport: { width: 1600, height: 1000 } })

  scenario(`servers-500-${view}`, async (page) => {
    await page.locator(`.home-page[data-home-view="${view}"]`).waitFor()
    await page.locator('.home-failures').getByText('Не удалось обновить данные о серверах').waitFor()
    if (view === 'map') {
      await page.locator('.home-map-tile[data-key="site:1"]').waitFor()
      assert.match(await page.locator('.home-map-head').first().innerText(), /—/, 'An unknown count is "—", not 0')
    } else await page.getByText('shop.example.com').first().waitFor()
    if (view === 'command') {
      assert.match(await page.locator('button.home-ktile', { hasText: 'Серверы' }).innerText(), /—/)
    }
    if (view === 'inbox') {
      assert.equal(await navItem(page, 'Серверы').locator('.home-inbox-nav-n').innerText(), '—')
      await navItem(page, 'Серверы').click()
      assert.equal(await page.locator('#home-inbox-head .net-n').innerText(), '—')
      await page.locator('.home-inbox-list').getByText('Данные недоступны').first().waitFor()
      assert.equal(await page.locator('.home-inbox-list').getByText('Нет активных проблем').count(), 0)
    }
    await shot(page, `servers-500-${view}-1600-dark`)
  }, { ...fleet, view, fail: ['/api/servers'], viewport: { width: 1600, height: 1000 } })
}

scenario('checks-500-command', async (page) => {
  await page.locator('.home-page[data-home-view="command"]').waitFor()
  await page.locator('.home-failures').getByText('Не удалось обновить данные о сайтах').waitFor()
  assert.match(await page.locator('button.home-ktile', { hasText: 'Сайты' }).innerText(), /—/)
  await shot(page, 'checks-500-command-1600-dark')
}, { ...fleet, view: 'command', fail: ['/api/checks/overview'], viewport: { width: 1600, height: 1000 } })

// ---------- run ----------
const workers = Number(process.env.KERVAX_TEST_WORKERS || 4)
const queueOf = [...scenarios]
await Promise.all(Array.from({ length: workers }, async () => {
  while (queueOf.length) await stand(queueOf.shift())
}))
await browser.close()
if (out) await writeFile(path.join(out, 'results.json'), JSON.stringify(results, null, 2) + '\n')
const failed = results.filter((result) => !result.ok)
console.log(`\n${results.length - failed.length} passed, ${failed.length} failed`)
if (failed.length) process.exit(1)
