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

async function open({ role = 'admin', online = false, accept = true, status = 200 }, verify) {
  const server = { id: 1, name: 'fixture-node', hostname: 'fixture-node', group_name: '', online, enabled: true,
    first_report_at: seen, last_seen: seen, last_report: { platform: 'linux', caps: {}, disks: [], db_engines: [], services: [], web_services: [], net_ifaces: [], disk_devs: [] }, problems: [],
    alert_mutes: [], alert_snoozes: {}, backup_not_required: true }
  const page = await browser.newPage({ viewport: { width: 1200, height: 900 } })
  page.setDefaultTimeout(7000)
  const errors = [], asked = []
  let rotated = 0
  page.on('pageerror', (e) => errors.push(e.message))
  page.on('dialog', (d) => { asked.push(d.message()); return accept ? d.accept() : d.dismiss() })
  try {
    await page.addInitScript(() => {
      localStorage.setItem('kervax_token', 'synthetic-ui-fixture')
      localStorage.setItem('kervax_lang', 'ru')
    })
    await page.route('**/api/**', (route) => {
      const { pathname } = new URL(route.request().url())
      if (pathname === '/api/servers/1/rotate') {
        rotated++
        return status === 200
          ? route.fulfill({ json: { server, token: 'synthetic-agent-fixture',
            install_cmd: 'KERVAX_TOKEN=synthetic-agent-fixture curl https://panel.example.test/api/agent/install.sh | sh' } })
          : route.fulfill({ status, json: { detail: 'refused by fixture' } })
      }
      if (pathname === '/api/auth/me') return route.fulfill({ json: { id: 1, username: 'fixture', role, sections: null, server_groups: null, site_groups: null } })
      if (pathname.endsWith('/timeline')) return route.fulfill({ json: { events: [], total: 0 } })
      if (pathname === '/api/servers') return route.fulfill({ json: [server] })
      if (/^\/api\/(checks|locations|maintenance|servers\/1\/.*)$/.test(pathname)) return route.fulfill({ json: [] })
      return route.fulfill({ json: {} })
    })
    await page.goto(`${base}/?server=1`)
    await page.locator('[role=dialog]').getByText('fixture-node').first().waitFor()
    await verify(page, page.getByRole('button', { name: LABEL }), { asked, rotated: () => rotated })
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
  for (const hidden of [{ online: true }, { role: 'editor' }, { role: 'viewer' }]) {
    await open(hidden, async (_page, button) => assert.equal(await button.count(), 0, JSON.stringify(hidden)))
  }
  console.log('PASS agent reissue: confirm, cancel, refusal, rights')
} finally { await browser.close() }
