// "Reinstall the agent" on the card of a server that reported before and is silent now.
// Run against the built frontend on loopback (npx vite preview --host 127.0.0.1 --port 5334) with PW_CHROME
// set to a local Chrome executable. Every /api request is answered by synthetic fixtures.
import assert from 'node:assert/strict'
import { chromium } from 'playwright-core'

const base = new URL(process.env.KERVAX_TEST_BASE_URL || 'http://127.0.0.1:5334').origin
assert(['127.0.0.1', 'localhost', '[::1]'].includes(new URL(base).hostname), 'Use a local frontend')
const browser = await chromium.launch({ headless: true, executablePath: process.env.PW_CHROME })
const seen = '2026-01-01T10:00:00Z'
const LABEL = 'Поставить агент заново'

async function open({ role = 'admin', online = false, accept = true, status = 200, fields = {}, width = 1200, delay = 0 }, verify) {
  const server = { id: 1, name: 'fixture-node', hostname: 'fixture-node', group_name: '', online, enabled: true,
    first_report_at: seen, last_seen: seen, last_report: { platform: 'linux', caps: {}, disks: [], db_engines: [], services: [], web_services: [], net_ifaces: [], disk_devs: [] }, problems: [],
    alert_mutes: [], alert_snoozes: {}, backup_not_required: true, ...fields }
  const relay = { ...server, id: 2, name: 'fixture-relay', hostname: 'fixture-relay', online: true, relay_enabled: true, relay_via_id: null, relay: { state: 'ok' } }
  const page = await browser.newPage({ viewport: { width, height: 900 } })
  page.setDefaultTimeout(7000)
  const errors = [], asked = [], via = []
  let rotated = 0
  page.on('pageerror', (e) => errors.push(e.message))
  page.on('dialog', (d) => { asked.push(d.message()); return accept ? d.accept() : d.dismiss() })
  try {
    await page.addInitScript(() => {
      localStorage.setItem('kervax_token', 'synthetic-ui-fixture')
      localStorage.setItem('kervax_lang', 'ru')
    })
    await page.route('**/api/**', async (route) => {
      const { pathname } = new URL(route.request().url())
      if (pathname === '/api/servers/1/rotate') {
        rotated++
        if (delay) await new Promise((done) => setTimeout(done, delay))
        return status === 200
          ? route.fulfill({ json: { server, token: 'synthetic-agent-fixture',
            install_cmd: "KERVAX_TOKEN=synthetic-agent-fixture sh -c 'echo install' - https://panel.example.test" } })
          : route.fulfill({ status, json: { detail: 'refused by fixture' } })
      }
      if (pathname === '/api/servers/1/install-via') {
        const body = route.request().postDataJSON()
        via.push(body.mode)
        return route.fulfill({ json: { proxy: body.mode === 'relay' ? 'http://192.0.2.20:3128' : '', ip: '192.0.2.10', gre: null } })
      }
      if (pathname === '/api/auth/me') return route.fulfill({ json: { id: 1, username: 'fixture', role, sections: null, server_groups: null, site_groups: null } })
      if (pathname.endsWith('/timeline')) return route.fulfill({ json: { events: [], total: 0 } })
      if (pathname === '/api/servers') return route.fulfill({ json: [server, relay] })
      if (/^\/api\/(checks|locations|maintenance|servers\/1\/.*)$/.test(pathname)) return route.fulfill({ json: [] })
      return route.fulfill({ json: {} })
    })
    await page.goto(`${base}/?server=1`)
    await page.locator('[role=dialog]').getByText('fixture-node').first().waitFor()
    await verify(page, page.getByRole('button', { name: LABEL }), { asked, via, rotated: () => rotated })
    assert.deepEqual(errors, [], 'Browser runtime errors')
  } finally { await page.close() }
}

try {
  await open({}, async (page, button, seenBy) => {
    await button.click()
    await page.locator('.ic-modal').getByText('synthetic-agent-fixture').first().waitFor()
    assert.equal(seenBy.rotated(), 1)
    assert.match(seenBy.asked[0], /fixture-node.*прежним токеном/)
  })
  await open({ accept: false }, async (page, button, seenBy) => {
    await button.click()
    await page.waitForTimeout(300)
    assert.equal(seenBy.rotated(), 0, 'Cancel must not issue a token')
    assert.equal(await page.locator('.ic-modal').count(), 0)
  })
  await open({ status: 403 }, async (page, button) => {
    await button.click()
    await page.getByText('refused by fixture').first().waitFor()
    assert.equal(await page.locator('.ic-modal').count(), 0)
  })
  // a second click while the first request is on its way must not kill the token just issued
  await open({ delay: 600 }, async (page, button, seenBy) => {
    await button.click()
    assert(await button.isDisabled(), 'The button waits for the answer')
    await page.locator('.ic-modal').getByText('synthetic-agent-fixture').first().waitFor()
    assert.equal(seenBy.rotated(), 1)
  })
  // a server behind a relay keeps its relay: the window must not start with the direct path
  await open({ fields: { relay_via_id: 2, agent_ip: '192.0.2.10' } }, async (page, button, seenBy) => {
    await button.click()
    await page.locator('.ic-modal').getByText('192.0.2.20:3128').first().waitFor()
    assert.deepEqual([...new Set(seenBy.via)], ['relay'])
  })
  // restored from a settings export: the server reported before, but there is no report
  await open({ fields: { last_report: null, last_seen: null } }, async (page, button, seenBy) => {
    await button.click()
    await page.locator('.ic-modal').getByText('synthetic-agent-fixture').first().waitFor()
    assert.equal(seenBy.asked.length, 1)
  })
  await open({ width: 375 }, async (page, button) => {
    const text = await page.locator('.srv-offline-note > span:not(.srv-offline-ic)').boundingBox()
    const box = await button.boundingBox()
    if (process.env.KERVAX_TEST_SCREENSHOTS) await page.screenshot({ path: `${process.env.KERVAX_TEST_SCREENSHOTS}/reissue-375.png` })
    assert(text.width > 200 && box.y >= text.y + text.height - 1, `The button goes under the text: ${JSON.stringify({ text, box })}`)
    assert(box.x + box.width <= 375)
  })
  for (const hidden of [{ online: true }, { role: 'editor' }, { role: 'viewer' }, { fields: { enabled: false } }]) {
    await open(hidden, async (page, button) => {
      if (!hidden.online) await page.locator('.srv-offline-note').waitFor()
      assert.equal(await button.count(), 0, JSON.stringify(hidden))
    })
  }
  console.log('PASS agent reissue: confirm, cancel, refusal, double click, relay, restored panel, phone, rights')
} finally { await browser.close() }
