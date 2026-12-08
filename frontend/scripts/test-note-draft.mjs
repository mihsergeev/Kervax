// Unsaved note in the edit window of a monitor and a server: every way to close the window asks,
// a section switch keeps the draft, Save takes the draft along. Run against the local Vite dev server
// with PW_CHROME set to a Chrome executable. All API responses are synthetic.
import assert from 'node:assert/strict'
import { chromium } from 'playwright-core'

const base = new URL(process.env.KERVAX_TEST_BASE_URL || 'http://127.0.0.1:5334')
assert(['127.0.0.1', 'localhost', '[::1]'].includes(base.hostname), 'Use a local frontend')
const browser = await chromium.launch({ executablePath: process.env.PW_CHROME, headless: true })
const failures = []
const step = async (name, fn) => {
  try {
    await fn()
    console.log(`PASS ${name}`)
  } catch (e) {
    failures.push(name)
    console.log(`FAIL ${name}: ${String(e?.message || e).split('\n').slice(0, 3).join(' | ')}`)
  }
}

const now = new Date().toISOString()
const monitor = () => ({
  id: 1, name: 'Alpha', type: 'http', target: 'https://alpha.example.test', enabled: true,
  port: 0, group_name: '', sort_order: 1, interval_seconds: 60, timeout_ms: 10000, degraded_ms: 2000,
  retries: 3, alert_after_failures: 3, degraded_after_failures: 10, method: 'GET', expected_status: '200-399',
  keyword_up: '', keyword_down: '', check_ssl: false, check_domain: false, ssl_warn_days: [7, 1],
  domain_warn_days: [7, 1], extra_paths: [], location_ids: null, check_locations: false, last_status: 'up',
  last_checked_at: now, last_message: '', last_latency_ms: 25, beats: [], alert_mutes: [], check_all_ips: false,
  note: 'Old note', note_by: 'fixture', note_at: now,
})
const host = () => ({
  id: 42, name: 'Demo server', hostname: 'demo-node', online: true, enabled: true, group_name: '',
  last_seen: now, last_report: {}, problems: [], backup_not_required: true, skip_kervax_updates: false,
  note: 'Old note', note_by: 'fixture', note_at: now,
})

async function open(kind) {
  const st = { accept: false, asked: [], notes: [], saves: [], errors: [] }
  const check = monitor()
  const server = host()
  const page = await browser.newPage({ viewport: { width: 1400, height: 900 } })
  page.setDefaultTimeout(8000)
  page.on('dialog', (d) => { st.asked.push(d.message()); void (st.accept ? d.accept() : d.dismiss()) })
  page.on('pageerror', (e) => st.errors.push(e.message))
  await page.addInitScript(() => {
    localStorage.setItem('kervax_token', 'synthetic-ui-fixture')
    localStorage.setItem('kervax_lang', 'ru')
  })
  await page.route('**/*', async (route) => {
    const req = route.request()
    const { pathname, origin } = new URL(req.url())
    if (origin !== base.origin) return route.abort()
    if (!pathname.startsWith('/api/')) return route.continue()
    const method = req.method()
    if (method === 'PUT' && (pathname === '/api/checks/1/note' || pathname === '/api/servers/42/note')) {
      const { text } = req.postDataJSON()
      st.notes.push(text)
      const obj = pathname.startsWith('/api/checks') ? check : server
      Object.assign(obj, { note: text, note_by: 'fixture', note_at: new Date().toISOString() })
      return route.fulfill({ json: obj })
    }
    if (method === 'PATCH' && pathname === '/api/servers/42') {
      const body = req.postDataJSON()
      st.saves.push(body)
      Object.assign(server, { skip_kervax_updates: !!body.skip_kervax_updates })
      return route.fulfill({ json: server })
    }
    if (method !== 'GET') return route.fulfill({ status: 405, json: { detail: `unexpected ${method} ${pathname}` } })
    const d = {
      '/api/auth/me': { id: 1, username: 'fixture', role: 'admin' },
      '/api/checks/overview': { total: 1, up: 1, down: 0, open_incidents: 0, checks: [check] },
      '/api/servers': [server], '/api/maintenance': [], '/api/alert-rechecks': [], '/api/checks/incidents': [],
      '/api/checks/discovered': { domains: [], hosts: {}, ignored: [], groups: [] },
      '/api/checks/known-hosts': { hosts: {}, groups: [], ignored: [] },
      '/api/checks/1/uptime': { day: 100, week: 100, month: 100 },
      '/api/checks/1/history': { check_id: 1, interval_seconds: 60, points: [] },
      '/api/checks/1/log': [], '/api/checks/1/locations': [], '/api/locations': [], '/api/groups': [],
      '/api/alerts/site-rules': { rules: {}, kinds: [] },
      '/api/servers/42/metrics': [],
      '/api/servers/42/timeline': { since: now, until: now, events: [], cats: {} },
    }
    return route.fulfill({ json: d[pathname] ?? (pathname.endsWith('s') ? [] : {}) })
  })
  const card = page.locator(kind === 'check' ? '.hs-modal' : '.detail-server')
  await page.goto(new URL(kind === 'check' ? '/?check=1' : '/?server=42', base).href)
  await card.getByTitle('Изменить', { exact: true }).first().click()
  const edit = page.locator('.alerts-modal')
  const nav = (label) => edit.locator('.srv-nav-item').filter({ hasText: new RegExp(`^${label}`) }).click()
  const noteSec = kind === 'check' ? 'Заметка' : 'Сервер'
  await nav(noteSec)
  await edit.getByTitle('Изменить заметку', { exact: true }).click()
  const draft = edit.locator('.note-bar-edit textarea')
  await draft.waitFor()
  return { page, st, card, edit, draft, nav, noteSec, otherSec: kind === 'check' ? 'Алерты' : 'Диск' }
}

for (const kind of ['check', 'server']) {
  await step(`${kind}: unchanged note, Close does not ask`, async () => {
    const { page, st, card, edit } = await open(kind)
    // the card and the edit window over it are named by their titles
    const named = page.getByRole('dialog', { name: kind === 'check' ? 'Alpha' : 'Demo server', exact: true })
    assert.equal(await named.count(), 2)
    await edit.locator('.al-head').getByRole('button', { name: 'Закрыть', exact: true }).click()
    await edit.waitFor({ state: 'detached' })
    assert.equal(await card.count(), 1)
    assert.deepEqual(st.asked, [])
    assert.deepEqual(st.errors, [])
    await page.close()
  })

  await step(`${kind}: unsaved note, Close asks; dismiss keeps the draft, accept discards it`, async () => {
    const { page, st, edit, draft, nav, noteSec } = await open(kind)
    await draft.fill('Unsaved synthetic draft')
    const close = edit.locator('.al-head').getByRole('button', { name: 'Закрыть', exact: true })
    await close.click()
    await page.waitForTimeout(200)
    assert.equal(st.asked.length, 1, `questions: ${st.asked.length}`)
    assert.equal(await draft.inputValue(), 'Unsaved synthetic draft')
    st.accept = true
    await close.click()
    await edit.waitFor({ state: 'detached' })
    assert.equal(st.asked.length, 2)
    assert.deepEqual(st.notes, [])
    // the next edit starts from the saved note, not from the discarded draft
    await page.locator(kind === 'check' ? '.hs-modal' : '.detail-server').getByTitle('Изменить', { exact: true }).first().click()
    await nav(noteSec)
    await edit.locator('.note-bar-text').getByText('Old note', { exact: true }).waitFor()
    assert.deepEqual(st.errors, [])
    await page.close()
  })

  await step(`${kind}: unsaved note, footer Cancel asks`, async () => {
    const { page, st, edit, draft } = await open(kind)
    await draft.fill('Unsaved synthetic draft')
    await edit.locator('.al-foot').getByRole('button', { name: 'Отмена', exact: true }).click()
    await page.waitForTimeout(200)
    assert.equal(st.asked.length, 1, `questions: ${st.asked.length}`)
    assert.equal(await edit.count(), 1)
    await page.close()
  })

  await step(`${kind}: a section switch keeps the draft, and Close still asks`, async () => {
    const { page, st, edit, draft, nav, noteSec, otherSec } = await open(kind)
    await draft.fill('Unsaved synthetic draft')
    await nav(otherSec)
    await edit.locator('.note-bar-edit').waitFor({ state: 'detached' })
    await edit.locator('.al-head').getByRole('button', { name: 'Закрыть', exact: true }).click()
    await page.waitForTimeout(200)
    assert.equal(st.asked.length, 1, `questions away from the note: ${st.asked.length}`)
    await nav(noteSec)
    assert.equal(await draft.inputValue(), 'Unsaved synthetic draft')
    await page.close()
  })
}

await step('server: Save takes the unsaved note along', async () => {
  const { page, st, edit, draft } = await open('server')
  await draft.fill('Saved with the settings')
  await edit.getByRole('checkbox', { name: 'Пропускать обновления Kervax', exact: true }).check()
  await edit.locator('.al-foot').getByRole('button', { name: 'Сохранить', exact: true }).click()
  await edit.waitFor({ state: 'detached' })
  assert.equal(st.saves.length, 1)
  assert.deepEqual(st.notes, ['Saved with the settings'])
  assert.deepEqual(st.asked, [])
  await page.close()
})

await browser.close()
if (failures.length) {
  console.log(`FAILED ${failures.length}`)
  process.exit(1)
}
console.log('ALL PASS')
