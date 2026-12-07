// Аудит интерфейса: Esc закрывает только верхнее окно, опрос не накладывается и спит в фоне,
// ожидание логов отменяется с закрытием окна, время паузы копий - в поясе панели и на языке
// интерфейса. Гоняет backend/tests/test_ui_audit_front.py (сборка rolldown + node, TZ=UTC),
// печатает JSON
import { untilText } from '../src/dupPause'
import { latest, metricsEvery, startTicker, waitCommand, type PollEnv } from '../src/poll'
import { escapeId, escapeKey, escapeOn } from '../src/useEscape'

// --- Esc: слушатели окна в порядке подписки, как у window.addEventListener
type Win = { id: number; name: string }
function press(wins: Win[], key = 'Escape', taken = false): string[] {
  const closed: string[] = []
  const e = { key, defaultPrevented: taken, preventDefault: () => {} }
  e.preventDefault = () => { e.defaultPrevented = true }
  for (const w of wins) escapeKey(w.id, e, () => closed.push(w.name))
  return closed
}
const win = (name: string): Win => ({ id: escapeId(), name })

function escape() {
  // вложенное окно открыли позже карточки
  const card = win('card')
  const offCard = escapeOn(card.id)
  const dialog = win('dialog')
  let offDialog = escapeOn(dialog.id)
  const nested = press([card, dialog])
  // у карточки Esc выключался (правка) и включился снова, пока окно поверх открыто
  offCard()
  const offCard2 = escapeOn(card.id)
  const reenabled = press([card, dialog])
  // окно закрыли - Esc снова у карточки
  offDialog()
  const afterClose = press([card, dialog])
  // окно есть, но Esc у него выключен (on=false): клавиша достается карточке
  const inactive = press([card, dialog])
  offDialog = escapeOn(dialog.id)
  const taken = press([card, dialog], 'Escape', true)
  const other = press([card, dialog], 'Enter')
  offDialog()
  offCard2()

  // родитель и вложенное окно появились одной отрисовкой: эффект вложенного срабатывает первым
  const parent = win('parent')
  const kid = win('kid')
  const offKid = escapeOn(kid.id)
  const offParent = escapeOn(parent.id)
  const sameRender = press([kid, parent])
  offKid()
  offParent()
  const empty = press([parent, kid])

  // часть карточки (выбор заглушки, недописанное поле, действие в пути) отрисована позже карточки:
  // пока она держит Esc, карточка не закрывается
  const host = win('host')
  const part = win('part')
  const offHost = escapeOn(host.id)
  let offPart = escapeOn(part.id)
  const held = press([host, part])
  offPart()
  const released = press([host, part])
  // окно логов, открытое из карточки позже, - выше части карточки
  offPart = escapeOn(part.id)
  const logs = win('logs')
  const offLogs = escapeOn(logs.id)
  const overHold = press([host, part, logs])
  offLogs()
  offPart()
  offHost()
  return { nested, reenabled, afterClose, inactive, taken, other, sameRender, empty, held, released, overHold }
}

// --- опрос
type Deferred<T> = { promise: Promise<T>; resolve: (v: T) => void; reject: (e: unknown) => void }
function deferred<T>(): Deferred<T> {
  let resolve!: (v: T) => void
  let reject!: (e: unknown) => void
  const promise = new Promise<T>((a, b) => {
    resolve = a
    reject = b
  })
  return { promise, resolve, reject }
}
const flush = () => new Promise((r) => setTimeout(r, 0))
const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms))

function fakeEnv() {
  let hidden = false
  let armed = 0
  const timers: (() => void)[] = []
  const visible: (() => void)[] = []
  const env: PollEnv = {
    hidden: () => hidden,
    onVisible: (fn) => {
      visible.push(fn)
      return () => { visible.splice(visible.indexOf(fn), 1) }
    },
    every: (fn) => {
      armed++
      timers.push(fn)
      return () => { timers.splice(timers.indexOf(fn), 1) }
    },
  }
  return {
    env,
    tick: () => [...timers].forEach((f) => f()),
    hide: (h: boolean) => {
      hidden = h
      if (!h) [...visible].forEach((f) => f())
    },
    subs: () => [timers.length, visible.length],
    armed: () => armed,
  }
}

async function poll() {
  const f = fakeEnv()
  const reads: Deferred<string>[] = []
  const applied: string[] = []
  const failed: string[] = []
  const l = latest(
    () => {
      const d = deferred<string>()
      reads.push(d)
      return d.promise
    },
    (v) => applied.push(v),
    (e) => failed.push(String(e)),
  )
  let paused = false
  const stop = startTicker(l.run, 12000, f.env, { busy: l.busy, skip: () => paused })
  const initial = reads.length
  // медленный ответ: тики не копят запросы
  f.tick()
  f.tick()
  f.tick()
  const whileInFlight = reads.length
  reads[0].resolve('a')
  await flush()
  f.tick()
  const afterReply = reads.length
  reads[1].resolve('b')
  await flush()
  // вкладка в фоне - тишина; вернулась - сразу запрос
  f.hide(true)
  f.tick()
  f.tick()
  const hidden = reads.length
  f.hide(false)
  const shown = reads.length
  // запрос по возвращению во вкладку перезапустил интервал: следующий тик через полный интервал
  const armedShown = f.armed()
  // вернулись, пока запрос в пути: ни запроса, ни перезапуска
  f.hide(true)
  f.hide(false)
  const armedBusy = f.armed()
  const readsBusy = reads.length
  // ручное обновление после действия, пока запрос таймера в пути: старый ответ не перетирает новый
  const manual = l.run()
  const parallel = reads.length
  reads[3].resolve('new')
  await manual
  reads[2].resolve('old')
  await flush()
  const order = [...applied]
  // старая ошибка после свежего ответа тоже не показывается
  const m2 = l.run()
  const m3 = l.run()
  reads[5].resolve('newer')
  await m3
  reads[4].reject('boom')
  await m2
  await flush()
  // внешняя пауза (тащат строку)
  paused = true
  f.tick()
  const skipped = reads.length
  paused = false
  // остановили: таймер и слушатель видимости сняты, поздний ответ не применяется
  f.tick()
  const beforeStop = reads.length
  stop()
  l.stop()
  reads[6].resolve('late')
  await flush()
  f.tick()
  f.hide(true)
  f.hide(false)

  // без интервала (зум графика): один запрос, ни таймера, ни видимости
  const g = fakeEnv()
  let once = 0
  const stopOnce = startTicker(async () => { once++ }, null, g.env)
  g.tick()
  g.hide(false)
  stopOnce()

  return {
    initial, whileInFlight, afterReply, hidden, shown, armedShown, armedBusy, readsBusy, parallel, order,
    applied, failed, skipped, beforeStop, afterStop: reads.length, subs: f.subs(),
    once, onceSubs: g.subs(),
    metrics: [1, 6, 24, 167, 168, 720, 2160].map((h) => metricsEvery(h, 12000)),
  }
}

// --- зависший запрос: промис, который не ответит никогда (уснул ноутбук, мертвое соединение)
async function hang() {
  const reasons = (s: AbortSignal[]) => s.map((x) => (x.aborted ? (x.reason as DOMException).name : 'live'))
  // опрос страницы (usePoll): срок у latest
  const f = fakeEnv()
  const signals: AbortSignal[] = []
  const failed: string[] = []
  const l = latest(
    (signal) => {
      signals.push(signal)
      return new Promise<string>(() => {})
    },
    () => {},
    (e) => failed.push(String(e)),
    30,
  )
  const stop = startTicker(() => l.run(), 12000, f.env, { busy: l.busy, timeout: null })
  f.tick()
  f.tick()
  f.hide(true)
  f.hide(false)
  const stuck = signals.length
  await sleep(60)
  f.tick()
  const resumed = signals.length
  // вернулись во вкладку после зависания: тоже сразу запрос
  await sleep(60)
  f.hide(true)
  f.hide(false)
  const resumedVisible = signals.length
  const page = reasons(signals)
  stop()
  l.stop()
  const pageStopped = reasons(signals)

  // таймер главной и графиков (startTicker): срок у самого круга
  const g = fakeEnv()
  const gs: AbortSignal[] = []
  const stopG = startTicker((signal) => {
    gs.push(signal)
    return new Promise(() => {})
  }, 15000, g.env, { timeout: 30 })
  g.tick()
  const gStuck = gs.length
  await sleep(60)
  g.tick()
  const gResumed = gs.length
  stopG()
  return { stuck, resumed, resumedVisible, page, pageStopped, failed, gStuck, gResumed, home: reasons(gs) }
}

// --- ожидание команды агенту
async function wait() {
  const st = (status: string) => ({ status })
  // обычный путь: статус до done
  const seq = ['pending', 'running', 'done']
  let calls = 0
  const done = await waitCommand(st('pending'), async () => st(seq[calls++]), 100, undefined, 1)
  const normal = { status: done.status, calls }
  // попытки кончились
  let n = 0
  const tired = await waitCommand(st('pending'), async () => { n++; return st('pending') }, 3, undefined, 1)
  // окно закрыли во время паузы между опросами: отказ сразу, новых запросов нет
  let c1 = 0
  const ac = new AbortController()
  const t0 = Date.now()
  const p1 = waitCommand(st('pending'), async () => { c1++; return st('pending') }, 100, ac.signal, 50)
  setTimeout(() => ac.abort(new DOMException('closed', 'AbortError')), 5)
  const r1 = await p1.then(() => 'resolved', (e: unknown) => (e instanceof DOMException ? e.name : String(e)))
  const fast = Date.now() - t0 < 45
  await new Promise((r) => setTimeout(r, 120))
  // закрыли, пока запрос статуса в пути: ответ не продолжает цикл
  let c2 = 0
  const ac2 = new AbortController()
  const slow = deferred<{ status: string }>()
  const p2 = waitCommand(st('pending'), () => { c2++; return slow.promise }, 100, ac2.signal, 1)
  await new Promise((r) => setTimeout(r, 10))
  ac2.abort(new DOMException('closed', 'AbortError'))
  slow.resolve(st('pending'))
  const r2 = await p2.then(() => 'resolved', (e: unknown) => (e instanceof DOMException ? e.name : String(e)))
  await new Promise((r) => setTimeout(r, 20))
  // уже закрытое окно: ни одного запроса статуса
  let c3 = 0
  const ac3 = new AbortController()
  ac3.abort(new DOMException('closed', 'AbortError'))
  const r3 = await waitCommand(st('pending'), async () => { c3++; return st('done') }, 100, ac3.signal, 1)
    .then(() => 'resolved', (e: unknown) => (e instanceof DOMException ? e.name : String(e)))
  return { normal, tired: { status: tired.status, calls: n }, abortPause: { r: r1, calls: c1, fast }, abortRequest: { r: r2, calls: c2 }, aborted: { r: r3, calls: c3 } }
}

// --- пауза копий: процесс в UTC, панель в Токио (UTC+9)
function pause() {
  const t = (s: string, v?: Record<string, string | number>) => s.replace(/\{(\w+)\}/g, (_, k) => String(v?.[k]))
  const p = { on: true, until: '2026-03-10T16:30:00Z', by: '', at: '' }
  const tokyoSameDay = new Date('2026-03-10T15:30:00Z') // в Токио 00:30 11.03, в UTC еще 10.03
  const tokyoDayBefore = new Date('2026-03-10T14:00:00Z') // в Токио 23:00 10.03
  return {
    same: untilText(p, 'Asia/Tokyo', 'ru', t, tokyoSameDay),
    before: untilText(p, 'Asia/Tokyo', 'ru', t, tokyoDayBefore),
    en: untilText(p, 'Asia/Tokyo', 'en', t, tokyoDayBefore),
    enSame: untilText(p, 'Asia/Tokyo', 'en', t, tokyoSameDay),
    forever: untilText({ ...p, until: '' }, 'Asia/Tokyo', 'ru', t, tokyoSameDay),
    // пояс панели браузеру не известен: оба дня в поясе браузера (UTC)
    badTz: untilText(p, 'Mars/Olympus', 'ru', t, tokyoSameDay),
    noTz: untilText(p, '', 'ru', t, tokyoSameDay),
  }
}

console.log(JSON.stringify({ escape: escape(), poll: await poll(), hang: await hang(), wait: await wait(), pause: pause() }))
