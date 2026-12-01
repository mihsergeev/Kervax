// Run against the local frontend. API responses are intercepted and use synthetic fixtures.
import assert from 'node:assert/strict'
import { chromium } from 'playwright-core'

const base = new URL(process.env.KERVAX_TEST_BASE_URL || 'http://127.0.0.1:5334').origin
assert(['127.0.0.1', 'localhost', '[::1]'].includes(new URL(base).hostname), 'Use a local frontend')
const browser = await chromium.launch({ headless: true, executablePath: process.env.PW_CHROME })
const check = {
  id: 10, name: 'Demo monitor', type: 'http', target: 'https://monitor.example.test',
  enabled: true, group_name: '', last_status: 'down', last_message: 'HTTP 503',
  check_ssl: false, check_domain: false,
}
const overview = { total: 1, up: 0, down: 1, open_incidents: 0, checks: [check] }
const defaults = {
  '/api/auth/me': { id: 1, username: 'fixture', role: 'admin' },
  '/api/checks/overview': overview,
  '/api/alert-rechecks': [],
  '/api/maintenance': [],
  '/api/servers': [],
  '/api/checks/discovered': { domains: [], hosts: {}, groups: [], ignored: [] },
  '/api/checks/local-probe-suggestions': { items: [] },
  '/api/alerts/coverage': { items: [] },
}

const selectWarnings = (page) => page.getByRole('group', { name: 'Фильтр по важности' })
  .getByRole('button', { name: /^Предупреждения/ }).click()
const rows = (queue) => queue.locator('button.home-queue-row')
const issue = (queue, text) => rows(queue).filter({ hasText: text })
const inspector = (queue) => queue.locator('.home-queue-inspector')
const recheck = (queue) => inspector(queue).getByRole('button', { name: 'Исправил: перепроверить', exact: true })

async function fixture(handler, verify, viewport = { width: 1400, height: 950 }) {
  const page = await browser.newPage({ viewport })
  const errors = []
  page.on('pageerror', (error) => errors.push(error.message))
  try {
    await page.clock.install()
    await page.addInitScript(() => {
      localStorage.setItem('kervax_token', 'synthetic-ui-fixture')
      localStorage.setItem('kervax_lang', 'ru')
    })
    await page.route('**/*', (route) => {
      const url = new URL(route.request().url())
      if (url.origin !== base) return route.abort()
      if (!url.pathname.startsWith('/api/')) return route.continue()
      return handler(route, url.pathname, () => route.fulfill({ json: defaults[url.pathname] ?? {} }))
    })
    await page.goto(base)
    await verify(page, page.locator('#home-issue-queue'))
    assert.deepEqual(errors, [], 'Browser runtime errors')
  } finally { await page.close() }
}

async function staleRecheck() {
  const ref = { object_type: 'check', object_id: check.id, kind: 'status' }
  const old = { ...ref, id: '1'.repeat(32), status: 'remains', message: '', created_at: '2026-01-01T10:00:00Z' }
  const fresh = { ...old, id: '2'.repeat(32), status: 'checking', created_at: '2026-01-01T10:01:00Z' }
  const staleStarted = Promise.withResolvers(), finishStale = Promise.withResolvers()
  const nextStarted = Promise.withResolvers(), finishNext = Promise.withResolvers()
  let checking = false, polls = 0, overviewReads = 0, fixed = false
  await fixture(async (route, pathname, fallback) => {
    if (pathname === '/api/checks/overview') {
      overviewReads++
      if (fixed) return route.fulfill({ json: { ...overview, up: 1, down: 0, checks: [{ ...check, last_status: 'up' }] } })
    }
    if (pathname !== '/api/alert-rechecks') return fallback()
    if (route.request().method() === 'POST') {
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
    fixed = true
    return route.fulfill({ json: [{ ...fresh, status: 'fixed' }] })
  }, async (page, queue) => {
    await issue(queue, check.name).click()
    const button = recheck(queue)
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
    assert.equal(overviewReads, readsBefore, 'The previous job must not refresh the queue')
    finishNext.resolve()
    await summary.getByText('подтверждено исправление: 1', { exact: false }).waitFor()
    await queue.getByText('Нет активных проблем').waitFor()
    await button.waitFor({ state: 'hidden' })
  })
  console.log('PASS stale recheck result discarded and current job confirmed')
}

async function missingRecheck() {
  const job = {
    object_type: 'check', object_id: check.id, kind: 'status', id: '3'.repeat(32),
    status: 'checking', message: '', created_at: '2026-01-01T10:00:00Z',
  }
  let exactPolls = 0
  await fixture((route, pathname, fallback) => {
    if (pathname !== '/api/alert-rechecks') return fallback()
    if (route.request().method() === 'POST') return route.fulfill({ json: job })
    const ids = new URL(route.request().url()).searchParams.getAll('id')
    if (ids.length) {
      assert.deepEqual(ids, [job.id])
      exactPolls++
    }
    return route.fulfill({ json: [] })
  }, async (page, queue) => {
    const row = issue(queue, check.name)
    await row.click()
    const button = recheck(queue)
    await button.click()
    await page.locator('.home-recheck-summary').getByText('Проверяю свежие данные…', { exact: false }).waitFor()
    await page.clock.runFor(2100)
    await button.getByText('Не удалось проверить').waitFor()
    assert(await button.isEnabled(), 'An inaccessible job must not block retries')
    assert(await row.isVisible(), 'No result cannot clear the alert')
    assert.equal(await row.getAttribute('aria-current'), 'true', 'No result must keep the inspected issue selected')
    await page.clock.runFor(4500)
    assert.equal(exactPolls, 1, 'The terminal unavailable job must stop polling')
  })
  console.log('PASS inaccessible recheck stops polling and leaves the alert visible')
}

async function overviewErrors() {
  let failing = '/api/checks/overview'
  await fixture((route, pathname, fallback) => pathname === failing
    ? route.fulfill({ status: 503, json: { detail: 'Synthetic upstream failure' } })
    : fallback(), async (page, queue) => {
    const sites = page.getByRole('button', { name: /Сайты.*Данные недоступны/ })
    const siteError = queue.getByRole('status').filter({ hasText: 'Не удалось обновить данные о сайтах' })
    const row = issue(queue, check.name)
    await siteError.waitFor()
    await sites.waitFor()
    assert.equal(await queue.getByText('Нет активных проблем').count(), 0)
    const serverFilter = page.getByRole('group', { name: 'Фильтр по разделам' }).getByRole('button', { name: /^Серверы/ })
    await serverFilter.click()
    await siteError.waitFor({ state: 'detached' })
    await queue.getByText('Нет активных проблем').waitFor()
    await serverFilter.click()
    await siteError.waitFor()
    failing = ''
    await queue.getByRole('button', { name: 'Повторить запрос' }).click()
    await row.click()
    await siteError.waitFor({ state: 'detached' })

    failing = '/api/checks/overview'
    await page.clock.fastForward(15_000)
    await siteError.waitFor()
    assert.match(await siteError.innerText(), /Данные на /)
    assert(await row.isVisible(), 'The last good result must stay visible')
    assert.equal(await row.getAttribute('aria-current'), 'true', 'A failed refresh must preserve the selected issue')
    await page.getByRole('button', { name: /Сайты.*данные устарели/ }).waitFor()

    failing = '/api/servers'
    await page.clock.fastForward(15_000)
    await siteError.waitFor({ state: 'detached' })
    const serverError = queue.getByRole('status').filter({ hasText: 'Не удалось обновить данные о серверах' })
    await serverError.waitFor()
    assert(await row.isVisible(), 'Server failure must preserve the site queue')
    failing = ''
    await queue.getByRole('button', { name: 'Повторить запрос' }).click()
    await serverError.waitFor({ state: 'detached' })
  })
  console.log('PASS initial failure, stale data with a timestamp, independent sources and retry')
}

async function retireRace() {
  const id = 42, port = 1443, since = '2026-01-01T10:00:00Z'
  const problem = { kind: 'listen_gone', level: 1, text: 'Primary demo listener missing', sec: 'exposure', since, listen_port: port }
  const other = { ...problem, text: 'Second demo listener missing', listen_port: 2443 }
  const old = {
    id, name: 'Demo TCP host', online: true, group_name: '', agent_version: '9.9.0',
    last_seen: new Date().toISOString(), last_report: {}, problems: [problem, other],
  }
  const recurred = { ...old, problems: [{ ...problem, since: '2026-01-01T11:00:00Z', text: 'Demo listener stopped again' }] }
  const staleStarted = Promise.withResolvers(), finishStale = Promise.withResolvers()
  const retireStarted = Promise.withResolvers(), finishRetire = Promise.withResolvers()
  let phase = 'initial'
  await fixture(async (route, pathname, fallback) => {
    if (pathname === `/api/servers/${id}/listen/${port}/retire`) {
      assert.equal(route.request().method(), 'POST')
      assert.deepEqual(route.request().postDataJSON(), { missed_since: since })
      retireStarted.resolve()
      await finishRetire.promise
      return route.fulfill({ json: { ...old, problems: [other] } })
    }
    if (pathname === `/api/servers/${id}/listen/${other.listen_port}/retire`)
      return route.fulfill({ json: { ...old, problems: [] } })
    if (pathname !== '/api/servers') return fallback()
    if (phase === 'recurred') return route.fulfill({ json: [recurred] })
    if (phase === 'stale') {
      staleStarted.resolve()
      await finishStale.promise
    }
    return route.fulfill({ json: [old] })
  }, async (page, queue) => {
    await selectWarnings(page)
    const first = issue(queue, problem.text)
    const second = issue(queue, other.text)
    const button = inspector(queue).getByRole('button', { name: 'Порт больше не нужен', exact: true })
    await first.click()
    phase = 'stale'
    await page.clock.fastForward(15_000)
    await staleStarted.promise
    await button.click()
    await retireStarted.promise
    await second.click()
    await button.click()
    await second.waitFor({ state: 'detached' })
    finishRetire.resolve()
    await first.waitFor({ state: 'detached' })
    const staleResponse = page.waitForResponse((r) => r.url().endsWith('/api/servers'))
    finishStale.resolve()
    await (await staleResponse).finished()
    await page.clock.runFor(500)
    assert.equal(await first.count() + await second.count(), 0, 'Neither a stale refresh nor an out-of-order retirement may restore a retired alert')
    phase = 'recurred'
    await page.clock.fastForward(15_000)
    await issue(queue, 'Demo listener stopped again').waitFor()
  })
  console.log('PASS retirement with a stale refresh, out-of-order responses and a later incident')
}

async function parallelMutes() {
  const id = 42
  const problems = [
    { kind: 'docker_restarts', level: 1, text: 'Demo container restarts', mute: 'restarts:docker:demo' },
    { kind: 'mem_leak', level: 1, text: 'Demo memory leak', mute: 'leak:proc:demo' },
    { kind: 'disk_health', level: 1, text: 'Demo disk read errors', mute: 'disk_health' },
    { kind: 'disk_health', level: 1, text: 'Demo disk write errors', mute: 'disk_health' },
  ]
  const host = { id, name: 'Demo host', online: true, last_report: {}, problems }
  const firstStarted = Promise.withResolvers(), finishFirst = Promise.withResolvers()
  const writes = []
  let mutes = ['offline']
  await fixture(async (route, pathname, fallback) => {
    if (pathname === '/api/servers') return route.fulfill({ json: [{ ...host, alert_mutes: mutes }] })
    if (pathname !== `/api/servers/${id}/alert-mutes` && pathname !== `/api/servers/${id}`) return fallback()
    const body = route.request().postDataJSON()
    writes.push(body)
    if (writes.length === 1) {
      firstStarted.resolve()
      await finishFirst.promise
    }
    mutes = body.alert_mutes ?? [...mutes.filter((key) => !body.remove.includes(key)), ...body.add]
    return route.fulfill({ json: { ...host, alert_mutes: mutes } })
  }, async (page, queue) => {
    await selectWarnings(page)
    const problem = (i) => issue(queue, problems[i].text)
    const mute = inspector(queue).getByRole('button', { name: 'Не алертить', exact: true })
    const permanent = inspector(queue).getByRole('button', { name: 'постоянно', exact: true })
    await problem(0).click()
    await mute.click()
    await firstStarted.promise
    await problem(1).click()
    await mute.click()
    await problem(1).waitFor({ state: 'detached' })
    await problem(2).click()
    await mute.click()
    await permanent.waitFor()
    await problem(3).click()
    await mute.waitFor()
    assert.equal(await permanent.count(), 0, 'One mute key may be shared by separate rows')
    await problem(2).click()
    await permanent.waitFor()
    finishFirst.resolve()
    await problem(0).waitFor({ state: 'detached' })
    assert.equal(await problem(1).count(), 0, 'A completed mute must survive the other response')
    assert(await permanent.isVisible(), 'A refresh must keep the selected issue and its mute picker')
    assert.deepEqual(mutes, ['offline', problems[1].mute, problems[0].mute])
    assert.deepEqual(writes, problems.slice(0, 2).map(({ mute }) => ({ add: [mute], remove: [], replace_same_group: false })))
  })
  console.log('PASS parallel mute actions preserve both keys and the open picker')
}

async function servicesScope() {
  const problem = { kind: 'queue_stuck', level: 2, text: 'Demo queue stalled', section: 'services', sec: 'queues' }
  const hidden = { kind: 'mem', level: 2, text: 'Server-only alert' }
  let siteReads = 0
  await fixture((route, pathname, fallback) => {
    if (pathname === '/api/auth/me') return route.fulfill({ json: { ...defaults[pathname], role: 'viewer', sections: ['services'] } })
    if (pathname === '/api/servers') {
      return route.fulfill({ json: [{ id: 42, name: 'Demo host', online: true, last_report: {}, problems: [problem, hidden] }] })
    }
    if (pathname === '/api/checks/overview' || pathname === '/api/checks/local-probe-suggestions') siteReads++
    return fallback()
  }, async (page, queue) => {
    await issue(queue, problem.text).waitFor()
    assert.equal(await issue(queue, hidden.text).count(), 0)
    const filter = page.locator('.home-queue-filter').getByText('Сервисы', { exact: true })
    await filter.click()
    await queue.getByRole('button', { name: /Открыть раздел/ }).click()
    await queue.waitFor({ state: 'detached' })
    assert.equal(siteReads, 0, 'Home must not fetch forbidden site data')
  })
  console.log('PASS services-only account sees its queue and opens the Services section')
}

async function rolloutWaitsForServers() {
  let failed = true, rolloutReads = 0
  await fixture((route, pathname, fallback) => {
    if (pathname === '/api/servers') return failed
      ? route.fulfill({ status: 503, json: { detail: 'Fixture servers unavailable' } })
      : route.fulfill({ json: [] })
    if (pathname === '/api/servers/fleet-rollout') {
      rolloutReads++
      return route.fulfill({ json: { agent: null, helpers: null } })
    }
    return fallback()
  }, async (page, queue) => {
    await queue.getByText('Не удалось обновить данные о серверах', { exact: false }).waitFor()
    await page.clock.runFor(100)
    assert.equal(rolloutReads, 0, 'Home must wait for the initial server list')
    await page.locator('.topnav').getByRole('button', { name: 'Серверы', exact: true }).click()
    await page.getByText('Fixture servers unavailable', { exact: true }).waitFor()
    await page.clock.runFor(100)
    assert.equal(rolloutReads, 0, 'Servers must wait for the initial server list')
    failed = false
    const rollout = page.waitForResponse((r) => r.url().endsWith('/api/servers/fleet-rollout'))
    await page.clock.fastForward(12_000)
    await (await rollout).finished()
    await page.getByText('Пока нет серверов.', { exact: false }).waitFor()
    await page.clock.runFor(100)
    assert.equal(rolloutReads, 1, 'A successful empty list must trigger one request')
  })
  console.log('PASS fleet status waits for the first server list and resumes after an outage')
}

const viewports = [{ width: 1440, height: 900 }, { width: 375, height: 812 }]
const notice = (queue) => inspector(queue).locator('.home-queue-inspector-notice')
const current = (queue) => queue.locator('button.home-queue-row[aria-current="true"]')
const focused = (page) => page.evaluate(() => {
  const element = document.activeElement
  return { tag: element?.tagName, id: element?.id, label: element?.getAttribute('aria-label') }
})

async function warningsOnly() {
  const host = { id: 42, name: 'Demo host', online: true, last_report: {}, problems: [
    { kind: 'mem_leak', level: 1, text: 'Demo memory leak', mute: 'leak:proc:demo' },
    { kind: 'docker_restarts', level: 1, text: 'Demo container restarts', mute: 'restarts:docker:demo' },
  ] }
  for (const viewport of viewports) {
    let critical = false
    await fixture((route, pathname, fallback) => {
      if (pathname === '/api/servers') return route.fulfill({ json: [host] })
      if (pathname === '/api/checks/overview' && !critical) {
        return route.fulfill({ json: { ...overview, total: 0, down: 0, checks: [] } })
      }
      return fallback()
    }, async (page, queue) => {
      const details = queue.locator('details.home-queue-warnings')
      const first = rows(queue).first()
      await issue(queue, 'Demo memory leak').waitFor()
      await issue(queue, 'Demo container restarts').waitFor()
      assert.equal(await details.evaluate((element) => element.open), true, 'Without critical issues warnings are expanded')
      assert.equal(await first.getAttribute('aria-current'), 'true', 'The first warning is selected')
      assert.equal(await current(queue).count(), 1)
      assert.equal(await queue.getByText('Выберите проблему в очереди').count(), 0)
      if (viewport.width < 768) {
        await inspector(queue).waitFor({ state: 'hidden' })
        await first.click()
      }
      const title = await first.locator('.home-queue-row-title').innerText()
      assert.equal(await inspector(queue).locator('.home-queue-inspector-title').innerText(), title)
      if (viewport.width < 768) return

      // A list the user collapsed stays collapsed, also after a critical issue appears.
      await details.locator('summary').click()
      await page.clock.fastForward(15_000)
      await page.clock.runFor(100)
      assert.equal(await details.evaluate((element) => element.open), false, 'A refresh must not reopen collapsed warnings')
      critical = true
      await page.clock.fastForward(15_000)
      await issue(queue, check.name).waitFor()
      assert.equal(await details.evaluate((element) => element.open), false, 'The user choice survives new critical issues')
      assert.equal(await issue(queue, check.name).getAttribute('aria-current'), 'true')
    }, viewport)
  }
  console.log('PASS warnings-only queue shows and selects the first warning at 1440 and 375px')
}

async function selectedIssueResolved() {
  const second = { ...check, id: 11, name: 'Second demo monitor', target: 'https://second.example.test', last_message: 'HTTP 502' }
  for (const viewport of viewports) {
    const mobile = viewport.width < 768
    let fixed = false
    await fixture((route, pathname, fallback) => {
      if (pathname !== '/api/checks/overview') return fallback()
      const checks = [check, fixed ? { ...second, last_status: 'up' } : second]
      return route.fulfill({ json: { ...overview, total: 2, up: Number(fixed), down: 2 - Number(fixed), checks } })
    }, async (page, queue) => {
      const card = inspector(queue)
      const target = issue(queue, second.name)
      await target.click()
      await card.getByText(second.name, { exact: true }).waitFor()
      // The user aims at a card action while the poll removes the issue.
      await recheck(queue).focus()
      fixed = true
      await page.clock.fastForward(15_000)
      await target.waitFor({ state: 'detached' })
      await notice(queue).getByText('Проблема решена или изменилась').waitFor()
      assert(await card.getByText(second.name, { exact: true }).isVisible(), 'The card keeps the last snapshot')
      assert.equal(await recheck(queue).count(), 0, 'A resolved issue keeps no actions')
      assert.equal(await card.getByRole('button', { name: 'Открыть объект', exact: true }).count(), 0)
      assert.equal(await current(queue).count(), 0, 'Another issue must not be selected silently')
      const focus = await focused(page)
      assert.notEqual(focus.tag, 'BODY', `Focus must stay in the queue at ${viewport.width}px`)
      if (mobile) assert.equal(focus.label, 'Закрыть подробности')
      else assert.equal(focus.id, 'home-issue-queue-title')

      await card.getByRole('button', { name: 'К очереди', exact: true }).click()
      await notice(queue).waitFor({ state: 'detached' })
      const first = issue(queue, check.name)
      assert.equal(await first.getAttribute('aria-current'), 'true')
      assert.equal(await first.evaluate((element) => element === document.activeElement), true, 'Closing returns to the queue')
      if (mobile) await card.waitFor({ state: 'hidden' })
    }, viewport)
  }
  console.log('PASS resolved selected issue keeps a snapshot without actions and keeps focus at 1440 and 375px')
}

async function ownMuteMovesOn() {
  const problems = [
    { kind: 'mem_leak', level: 1, text: 'Demo memory leak', mute: 'leak:proc:demo' },
    { kind: 'docker_restarts', level: 1, text: 'Demo container restarts', mute: 'restarts:docker:demo' },
  ]
  for (const viewport of viewports) {
    let mutes = []
    await fixture((route, pathname, fallback) => {
      const host = { id: 42, name: 'Demo host', online: true, last_report: {}, problems, alert_mutes: mutes }
      if (pathname === '/api/servers') return route.fulfill({ json: [host] })
      if (pathname !== '/api/servers/42/alert-mutes') return fallback()
      mutes = [...mutes, ...route.request().postDataJSON().add]
      return route.fulfill({ json: { ...host, alert_mutes: mutes } })
    }, async (page, queue) => {
      const card = inspector(queue)
      const target = issue(queue, problems[0].text)
      const rest = issue(queue, problems[1].text)
      await selectWarnings(page)
      await target.click()
      await card.getByRole('button', { name: 'Не алертить', exact: true }).click()
      await target.waitFor({ state: 'detached' })
      await page.clock.runFor(100)
      assert.equal(await notice(queue).count(), 0, 'The own action needs no resolved notice')
      assert.equal(await rest.getAttribute('aria-current'), 'true', 'The queue moves on to the next issue')
      assert.equal(await rest.evaluate((element) => element === document.activeElement), true, 'Focus moves to the next row')
      if (viewport.width < 768) await card.waitFor({ state: 'hidden' })
      else await card.getByText(problems[1].text, { exact: false }).first().waitFor()
    }, viewport)
  }
  console.log('PASS own mute moves on to the next issue without a notice at 1440 and 375px')
}

async function issueRegrouped() {
  const memory = (id, name, mib) => ({
    id, name, online: true, last_report: {},
    problems: [{ kind: 'mem', level: 1, sec: 'mem', text: `Demo memory low - ${mib} MiB` }],
  })
  const other = { ...memory(44, 'Demo other host', 0), problems: [{ kind: 'mem_leak', level: 1, text: 'Demo memory leak' }] }
  const one = [memory(42, 'Demo host one', 120), other]
  let hosts = one
  await fixture((route, pathname, fallback) => pathname === '/api/servers' ? route.fulfill({ json: hosts }) : fallback(),
    async (page, queue) => {
      const card = inspector(queue)
      const memoryRow = issue(queue, 'Demo memory low')
      await selectWarnings(page)
      await memoryRow.click()
      await card.getByText('Demo host one', { exact: true }).waitFor()
      hosts = [one[0], memory(43, 'Demo host two', 96), other]
      await page.clock.fastForward(15_000)
      const group = memoryRow.filter({ hasText: 'серверов: 2' })
      await group.waitFor()
      assert.equal(await group.getAttribute('aria-current'), 'true', 'The group with the selected issue is selected')
      await notice(queue).getByText('Проблема теперь в другой строке очереди').waitFor()
      await card.getByText('Demo host two', { exact: true }).waitFor()
      assert.equal(await card.getByText('Проблема решена или изменилась').count(), 0)
      assert.equal(await group.evaluate((element) => element === document.activeElement), true, 'Focus follows the new row')

      hosts = one
      await page.clock.fastForward(15_000)
      await group.waitFor({ state: 'detached' })
      assert.equal(await memoryRow.getAttribute('aria-current'), 'true', 'The remaining issue is selected again')
      await notice(queue).getByText('Проблема теперь в другой строке очереди').waitFor()
      await issue(queue, 'Demo memory leak').click()
      await notice(queue).waitFor({ state: 'detached' })
    })
  console.log('PASS a selected issue follows its row when it joins or leaves a group')
}

async function groupMuteSurvivesReselect() {
  const workers = [31, 32].map((id) => ({
    id, name: `worker-0${id - 30}`, online: true, home_mutes: { 'd-acc': 'home:d-acc' },
    last_report: { docker: { present: true, access: false } },
  }))
  const started = Promise.withResolvers(), finish = Promise.withResolvers()
  const writes = []
  await fixture(async (route, pathname, fallback) => {
    if (pathname === '/api/servers') return route.fulfill({ json: workers })
    if (!/^\/api\/servers\/\d+\/alert-mutes$/.test(pathname)) return fallback()
    writes.push(pathname)
    started.resolve()
    await finish.promise
    return route.fulfill({ json: workers[0] })
  }, async (page, queue) => {
    const card = inspector(queue)
    const docker = issue(queue, 'Docker без доступа')
    const box = (name) => card.getByRole('checkbox', { name, exact: true })
    const bulk = card.getByRole('button', { name: /^заглушить выбранные/ })
    await selectWarnings(page)
    await docker.click()
    await box('worker-01').check()
    await bulk.click()
    await started.promise
    // The card is recreated when another issue is selected and the group is selected again.
    await page.getByRole('group', { name: 'Фильтр по важности' }).getByRole('button', { name: /^Все/ }).click()
    await issue(queue, check.name).click()
    await selectWarnings(page)
    await docker.click()
    await box('worker-02').check()
    assert(await bulk.isDisabled(), 'A pending group mute must survive a selection change')
    finish.resolve()
    await bulk.waitFor()
    assert.deepEqual(writes, ['/api/servers/31/alert-mutes'])
  })
  console.log('PASS a pending group mute stays busy after reselecting the group')
}

try {
  const results = await Promise.allSettled([
    staleRecheck(), missingRecheck(), overviewErrors(), retireRace(), parallelMutes(), servicesScope(), rolloutWaitsForServers(),
    warningsOnly(), selectedIssueResolved(), ownMuteMovesOn(), issueRegrouped(), groupMuteSurvivesReselect(),
  ])
  const failures = results.flatMap((result) => result.status === 'rejected' ? [result.reason] : [])
  if (failures.length) throw new AggregateError(failures, 'Home refresh regressions')
} finally { await browser.close() }
