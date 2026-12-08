// Unsaved note in the edit window of a monitor and a server: every way to close the window asks,
// a section switch keeps the draft, Save takes the draft along. The draft is compared with the text
// at edit start, so a note changed elsewhere is neither a false "unsaved" question nor silently
// overwritten; a note save already in flight is not sent twice; text typed while the settings are
// being saved is the text sent. A note just saved from the card is shown and edited as saved before
// the list catches up, and is not taken for someone else's change; a finished old note save does not
// wipe a draft opened after the window was closed. Run against the local Vite dev server with PW_CHROME set to a Chrome
// executable. All API responses are synthetic.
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

const wait = (ms) => new Promise((ok) => setTimeout(ok, ms))

async function open(kind, opt = {}) {
  const st = { accept: false, asked: [], notes: [], saves: [], errors: [], noteDelay: opt.noteDelay || 0, saveDelay: opt.saveDelay || 0, listDelay: 0, noteFail: opt.noteFail || 0 }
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
      // the list (overview of a big fleet) catches up with the saved note slowly
      if (opt.listSlowAfterPut) st.listDelay = opt.listSlowAfterPut
      if (st.noteDelay) await wait(st.noteDelay)
      if (st.noteFail > 0) {
        st.noteFail--
        return route.fulfill({ status: 500, json: { detail: 'synthetic note failure' } })
      }
      const obj = pathname.startsWith('/api/checks') ? check : server
      // the panel keeps no author and time for an empty note
      Object.assign(obj, { note: text, note_by: text ? 'fixture' : '', note_at: text ? new Date().toISOString() : null })
      return route.fulfill({ json: obj })
    }
    if (method === 'PATCH' && pathname === '/api/servers/42') {
      const body = req.postDataJSON()
      st.saves.push(body)
      if (st.saveDelay) await wait(st.saveDelay)
      Object.assign(server, { skip_kervax_updates: !!body.skip_kervax_updates })
      return route.fulfill({ json: server })
    }
    if (method === 'PATCH' && pathname === '/api/checks/1') {
      const body = req.postDataJSON()
      st.saves.push(body)
      if (st.saveDelay) await wait(st.saveDelay)
      Object.assign(check, { name: body.name ?? check.name })
      return route.fulfill({ json: check })
    }
    if (method === 'GET' && st.listDelay && (pathname === '/api/servers' || pathname === '/api/checks/overview')) await wait(st.listDelay)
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
  return { page, st, obj: kind === 'check' ? check : server, card, edit, draft, nav, noteSec, otherSec: kind === 'check' ? 'Алерты' : 'Диск' }
}

// a settings change, so that the footer Save is enabled; ends on the note section
async function dirty(kind, o) {
  if (kind === 'server') {
    await o.nav('Сервер')
    await o.edit.getByRole('checkbox', { name: 'Пропускать обновления Kervax', exact: true }).check()
  } else {
    await o.nav('Алерты')
    await o.edit.locator('label.field').filter({ has: o.page.locator('span', { hasText: /^Название$/ }) }).locator('input').fill('Alpha renamed')
    await o.nav('Заметка')
  }
}
const footSave = (o) => o.edit.locator('.al-foot').getByRole('button', { name: 'Сохранить', exact: true })
const barSave = (o) => o.edit.locator('.note-bar-actions').getByRole('button', { name: 'Сохранить', exact: true })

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

  await step(`${kind}: untouched draft, note changed elsewhere: no question, Save does not revert it`, async () => {
    // two windows with the note editor open on the old text, nothing typed: one is closed, the
    // other saves a settings change
    const c = await open(kind)
    const s = await open(kind)
    await dirty(kind, s)
    c.obj.note = 'Colleague note'
    s.obj.note = 'Colleague note'
    // the list and the card poll every 12 s
    await c.page.waitForTimeout(14000)
    await c.edit.locator('.al-head').getByRole('button', { name: 'Закрыть', exact: true }).click()
    await c.edit.waitFor({ state: 'detached' })
    assert.deepEqual(c.st.asked, [], 'an untouched draft is not "unsaved"')
    await footSave(s).click()
    await s.edit.waitFor({ state: 'detached' })
    assert.deepEqual(s.st.asked, [])
    assert.deepEqual(s.st.notes, [], 'Save sent the old text over the note changed elsewhere')
    assert.equal(s.obj.note, 'Colleague note')
    assert.deepEqual([...c.st.errors, ...s.st.errors], [])
    await c.page.close()
    await s.page.close()
  })

  await step(`${kind}: typed draft, note changed elsewhere: Save asks; dismiss keeps the window, accept replaces`, async () => {
    const o = await open(kind)
    await dirty(kind, o)
    await o.draft.fill('My synthetic note')
    o.obj.note = 'Colleague note'
    await footSave(o).click()
    await o.edit.locator('.al-foot .form-error').waitFor()
    assert.equal(o.st.asked.length, 1)
    assert.match(o.st.asked[0], /Colleague note/)
    assert.deepEqual(o.st.notes, [])
    assert.equal(o.obj.note, 'Colleague note')
    assert.equal(await o.edit.count(), 1)
    assert.equal(await o.draft.inputValue(), 'My synthetic note')
    o.st.accept = true
    await footSave(o).click()
    await o.edit.waitFor({ state: 'detached' })
    assert.equal(o.st.asked.length, 2)
    assert.deepEqual(o.st.notes, ['My synthetic note'])
    assert.deepEqual(o.st.errors, [])
    await o.page.close()
  })

  await step(`${kind}: note Save in flight, then footer Save: one note PUT`, async () => {
    const o = await open(kind, { noteDelay: 1500 })
    await o.draft.fill('Typed note')
    await o.edit.locator('.note-bar-actions').getByRole('button', { name: 'Сохранить', exact: true }).click()
    // the text cannot change while it is being saved
    assert.equal(await o.draft.getAttribute('readonly'), '')
    await dirty(kind, o)
    await footSave(o).click()
    await o.edit.waitFor({ state: 'detached', timeout: 10000 })
    assert.deepEqual(o.st.notes, ['Typed note'])
    assert.deepEqual(o.st.asked, [])
    assert.deepEqual(o.st.errors, [])
    await o.page.close()
  })

  await step(`${kind}: own note saved, list slow: shown and edited as saved, Save does not call it changed elsewhere`, async () => {
    const o = await open(kind, { listSlowAfterPut: 4000 })
    await o.draft.fill('Mine 1')
    await barSave(o).click()
    await o.edit.locator('.note-bar-edit').waitFor({ state: 'detached' })
    assert.equal(await o.edit.locator('.note-bar-text').innerText(), 'Mine 1')
    await o.edit.getByTitle('Изменить заметку', { exact: true }).click()
    assert.equal(await o.draft.inputValue(), 'Mine 1')
    await o.draft.fill('Mine 2')
    await dirty(kind, o)
    await footSave(o).click()
    await o.edit.waitFor({ state: 'detached', timeout: 10000 })
    assert.deepEqual(o.st.asked, [], 'own note taken for a change made elsewhere')
    assert.deepEqual(o.st.notes, ['Mine 1', 'Mine 2'])
    assert.deepEqual(o.st.errors, [])
    await o.page.close()
  })

  await step(`${kind}: window closed during a note save, edit reopened: the old save does not wipe the new draft`, async () => {
    const o = await open(kind, { noteDelay: 2500 })
    await o.draft.fill('Old flight')
    await barSave(o).click()
    // the text is already on its way: closing does not ask
    await o.edit.locator('.al-head').getByRole('button', { name: 'Закрыть', exact: true }).click()
    await o.edit.waitFor({ state: 'detached' })
    assert.deepEqual(o.st.asked, [])
    await o.card.getByTitle('Изменить', { exact: true }).first().click()
    await o.nav(o.noteSec)
    await o.edit.getByTitle('Изменить заметку', { exact: true }).click()
    await o.draft.fill('New draft')
    await o.page.waitForTimeout(3500)
    assert.deepEqual(o.st.notes, ['Old flight'])
    assert.equal(await o.draft.count(), 1, 'the finished old save wiped the new draft')
    assert.equal(await o.draft.inputValue(), 'New draft')
    // the new draft is still unsaved: Close asks
    await o.edit.locator('.al-head').getByRole('button', { name: 'Закрыть', exact: true }).click()
    await o.page.waitForTimeout(200)
    assert.equal(o.st.asked.length, 1)
    assert.deepEqual(o.st.errors, [])
    await o.page.close()
  })

  const noteText = async (o) => (await o.edit.locator('.note-bar-text').count()) ? o.edit.locator('.note-bar-text').innerText() : '(none)'

  await step(`${kind}: own note removed, then a colleague adds one: the colleague note is shown`, async () => {
    const o = await open(kind)
    await o.edit.locator('.note-bar-actions').getByRole('button', { name: 'Убрать заметку', exact: true }).click()
    await o.edit.locator('.note-bar-edit').waitFor({ state: 'detached' })
    assert.equal(await noteText(o), '(none)')
    Object.assign(o.obj, { note: 'Colleague note', note_by: 'colleague', note_at: new Date().toISOString() })
    // the list and the card poll every 12 s
    await o.page.waitForTimeout(14000)
    assert.equal(await noteText(o), 'Colleague note')
    assert.deepEqual(o.st.errors, [])
    await o.page.close()
  })

  await step(`${kind}: own note saved, then a colleague removes it: no note is shown`, async () => {
    const o = await open(kind)
    await o.draft.fill('Mine')
    await barSave(o).click()
    await o.edit.locator('.note-bar-edit').waitFor({ state: 'detached' })
    assert.equal(await noteText(o), 'Mine')
    Object.assign(o.obj, { note: '', note_by: '', note_at: null })
    await o.page.waitForTimeout(14000)
    assert.equal(await noteText(o), '(none)')
    assert.deepEqual(o.st.errors, [])
    await o.page.close()
  })

  await step(`${kind}: window closed during a note save that fails: the error is shown and the text kept`, async () => {
    const o = await open(kind, { noteDelay: 2000, noteFail: 1 })
    await o.draft.fill('Will fail')
    await barSave(o).click()
    await o.edit.locator('.al-head').getByRole('button', { name: 'Закрыть', exact: true }).click()
    await o.edit.waitFor({ state: 'detached' })
    assert.deepEqual(o.st.asked, [])
    await o.page.locator('.toast', { hasText: 'synthetic note failure' }).waitFor({ timeout: 5000 })
    await o.card.getByTitle('Изменить', { exact: true }).first().click()
    await o.nav(o.noteSec)
    assert.equal(await o.draft.inputValue(), 'Will fail')
    // the text is unsaved again: Close asks
    await o.edit.locator('.al-head').getByRole('button', { name: 'Закрыть', exact: true }).click()
    await o.page.waitForTimeout(200)
    assert.equal(o.st.asked.length, 1)
    assert.deepEqual(o.st.errors, [])
    await o.page.close()
  })

  await step(`${kind}: text typed while the settings are being saved is the text sent`, async () => {
    const o = await open(kind, { saveDelay: 1500 })
    await dirty(kind, o)
    await o.draft.fill('Typed note')
    await footSave(o).click()
    await o.draft.press('End')
    await o.draft.pressSequentially(' and more')
    await o.edit.waitFor({ state: 'detached', timeout: 10000 })
    assert.equal(o.st.saves.length, 1)
    assert.deepEqual(o.st.notes, ['Typed note and more'])
    assert.deepEqual(o.st.errors, [])
    await o.page.close()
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
