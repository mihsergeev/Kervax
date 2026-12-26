// Окно правки против данных, которые за это время поменяли в другом месте: уходит только измененное,
// связанные поля монитора - вместе, чужое добавленное в списках не пропадает, поле рядом с живыми
// данными идет за ними, пока его не трогали. И счет запущенного: молчащая нода в него не входит, а
// копирование без буфера обмена не говорит "скопировано". Гоняет backend/tests/test_form_diff_front.py
import { accessPatch, type AccessDraft } from '../src/accessPatch'
import { saveQueueOver } from '../src/queueOver'
import { afterSave, alertPatch, chatStays, checkChat, goneRoutes, type AlertForm } from '../src/alertForm'
import { ApiError, checkToForm, checksOverview, noAnswer, type AllowEntry, type CheckForm, type Server } from '../src/api'
import { DEFAULT_EXCLUDES, PATHS, pathLines, pathsQuestion, type BackupPaths } from '../src/backupPaths'
import { checkPatch } from '../src/checkPatch'
import { copyText } from '../src/clipboard'
import {
  changedFields, edit, HOLD, knownOf, knownSaved, knownStep, liveAt, liveDirty, liveOf, liveOut, liveSaved, liveStep, mergeForm, mergeList,
  NAMES, rebase, type Live, type LiveSpec, type Mark,
} from '../src/formDiff'
import { inTurn } from '../src/inTurn'
import { KEEP, keepWrite, keptWrite, onWrite, seenWrite, sendWrite, stepWrite } from '../src/keptWrites'
import { markRead, nextReq, readReq } from '../src/readMark'
import { setToken } from '../src/sessionToken'
import type { ServerEditForm } from '../src/ServerEdit'
import { emptyNumbers, serverPatch } from '../src/serverEditBase'
import { dockerCount, fmtSpan, kubeCount } from '../src/serverUtils'

// закрытие вкладки: сколько обработчиков beforeunload сейчас висит
let guards = 0
Object.assign(globalThis, { window: {
  location: { pathname: '/', search: '' }, addEventListener: () => { guards++ }, removeEventListener: () => { guards-- },
} })

const srv = {
  name: 'web-1', group_name: 'Production', agent_ip: '', access_ip: '', agent_source_ips: '', cpu_alert_percent: 90,
  mem_alert_percent: 90, disk_alert_percent: 85, disk_warn_percent: 80, disk_crit_percent: 95, disk_autofix: false,
  temp_alert_c: 85, conntrack_alert_percent: 80, db_conn_alert_percent: 80, web_5xx_alert_percent: 5,
  kube_expiry_warn_days: '7, 1', disk_temp_alert_c: 60, alert_mutes: [], offline_after_seconds: 90, alert_sustain_min: 5,
  relay_enabled: false, relay_port: 0, gre_enabled: false, skip_kervax_updates: false, alert_mode: 'prod',
} as ServerEditForm
const sent = (x: Partial<ServerEditForm>) => changedFields(serverPatch({ ...srv, ...x }), serverPatch(srv))
const server = {
  none: sent({}),
  one: sent({ temp_alert_c: 70 }),
  sameText: sent({ kube_expiry_warn_days: '7,1', name: ' web-1 ' }),
  // стертое число: окно называет поле и раздел и не сохраняет; пустой порт ретранслятора - по умолчанию
  empty: emptyNumbers({ ...srv, cpu_alert_percent: NaN, web_5xx_alert_percent: NaN, relay_port: NaN }),
  filled: emptyNumbers({ ...srv, cpu_alert_percent: 0 }),
}

// окно алертов: чаты групп и эскалация - словари, с правкой уходит и то, что окно видело при открытии
const chatOf = (chat: string, groups: string[], name = chat) => ({ name, chat, server_groups: groups, site_groups: [] as string[] })
const alertBase = {
  telegram_chat: '1', muted: false, tz: 'UTC', escalation: { after_min: 15 },
  routes: { main: 'all', main_by: {}, chats: [chatOf('-1', ['a']), chatOf('-2', ['b'])] },
} as unknown as AlertForm
const withChats = (...chats: ReturnType<typeof chatOf>[]) => ({ ...alertBase, routes: { ...alertBase.routes, chats } }) as AlertForm
const edited = withChats(chatOf('-1', ['a', 'x']), chatOf('-2', ['b']))
const written = withChats(chatOf('-1', ['a', 'x']), chatOf('-2', ['b']), chatOf('-3', ['c']))
const whileSaving = withChats(chatOf('-1', ['a', 'x', 'y']), chatOf('-2', ['b']))
const alerts = {
  none: alertPatch({ ...alertBase }, alertBase),
  other: alertPatch({ ...alertBase, tz: 'Asia/Almaty' }, alertBase),
  routes: Object.keys(alertPatch(edited, alertBase)),
  was: alertPatch(edited, alertBase).routes_was === alertBase.routes,
  // после записи форма берет записанное, чужой чат виден
  shown: afterSave(edited, edited, written).f.routes.chats.map((c) => c.chat),
  // правка во время записи: форма своя, база прежняя, иначе чужой -3 выглядел бы убранным здесь
  late: afterSave(whileSaving, edited, written).f.routes.chats.length,
  lateBase: afterSave(whileSaving, edited, written).base.routes.chats.map((c) => c.chat),
  gone: goneRoutes(edited.routes, alertBase.routes, withChats(chatOf('-2', ['b'])).routes).map((c) => c.chat),
  notGone: goneRoutes(edited.routes, alertBase.routes, withChats(chatOf('-1', ['a', 'x'])).routes).length,
  // чат, который проверяют: остался или убран в другом месте; пробелы в поле - тот же чат
  stays: ['-1', '-2 ', '-3'].map((c) => chatStays(c, withChats(chatOf('-1', ['a']), chatOf('-2', ['b'])).routes)),
}

const mon = {
  name: 'shop', type: 'http', target: 'https://shop.example.test', port: 0, dns_type: 'A', dns_server: '', interval_seconds: 60,
  group_name: 'Production', method: 'GET', keyword_up: '', keyword_down: '', probe_local: false, check_locations: true,
  location_ids: null, auth_method: 'none', auth_user: '', auth_pass: '', alert_mutes: ['down'], enabled: true,
} as CheckForm
const patch = (x: Partial<CheckForm>, mutes: string[] = ['down']) => checkPatch({ ...mon, ...x }, mon, { alert_mutes: mutes })
const monitor = {
  none: patch({}),
  one: patch({ degraded_ms: 900 }),
  target: patch({ target: 'https://new.example.test' }),
  local: patch({ probe_local: true, check_locations: false }),
  auth: patch({ auth_user: 'ops' }),
  // заглушенное за это время в другом месте остается, снятое здесь снимается
  mutes: patch({ alert_mutes: ['ssl'] }, ['down', 'domain']),
}

const lists = {
  add: mergeList(['a', 'b'], ['a'], ['a', 'c']),
  del: mergeList([], ['a'], ['a', 'c']),
  goneThere: mergeList(['a', 'b'], ['a', 'b'], ['b']),
  both: mergeList(['a', 'x'], ['a'], ['a', 'x']),
  untouched: mergeList(['a'], ['a'], ['c', 'a']),
}

// поле рядом с живыми данными. Запись - запрос 10: at0 прочитано до нее, строка БД row - после
const str: LiveSpec<string> = { norm: String }
const W = 10
const at0: Mark = { req: 1 }
const row: Mark = { req: W + 1 }
// отчет ноды: прочитан после записи, принят панелью на rep-й секунде
const rep = (sec: number, req = W + 1): Mark => ({ req, rep: 1_000_000 + sec * 1000 })
const LATE = 15 + HOLD / 1000 // первый отчет после записи - на 15-й секунде
let follow = liveOf('03:20')
follow = liveStep(follow, '05:45', at0, str)
follow = liveStep(follow, '05:45', at0, str)
let mine = { ...liveOf('03:20'), v: '04:00' }
mine = liveStep(mine, '05:45', at0, str)
const wrote = liveSaved({ ...liveOf('03:20'), v: '04:00' }, '04:00', '04:00', W, str)
const live = {
  follow: follow.v,
  mine: [mine.v, mine.known.now],
  saved: liveDirty(wrote, str), // записано: до следующего отчета не "несохраненное"
  old: liveStep(wrote, '03:20', rep(0), str).v, // отчет еще старый: записанное не откатывается
  reported: liveStep(wrote, '04:00', rep(15), str).v,
  typedOn: liveSaved({ ...liveOf('03:20'), v: '04:30' }, '04:00', '04:00', W, str).v,
}

// отчеты один за другим: [секунда приема, значение]
const reports = <T,>(st: Live<T>, spec: LiveSpec<T>, ...xs: [number, T][]) =>
  xs.reduce((s, [sec, v]) => liveStep(s, v, rep(sec), spec), st)
// записи подряд, между ними живые данные прежние: каждая несет и предыдущие
const writes = <T,>(start: T, spec: LiveSpec<T>, edits: ((x: T) => T)[]) => {
  let st: Live<T> = liveOf(start)
  const out: T[] = []
  for (const e of edits) {
    st = { ...st, v: e(st.v) }
    out.push(liveOut(st, spec))
    st = liveSaved(st, st.v, liveOut(st, spec), W, spec)
    st = liveStep(st, start, rep(0), spec)
  }
  return { st, out }
}
const start: BackupPaths = { mode: 'include', include: '/etc', exclude: '' }
const inc = (...xs: string[]): BackupPaths => ({ ...start, include: xs.join('\n') })
const put = (line: string) => (p: BackupPaths): BackupPaths => ({ ...p, [p.mode]: `${p[p.mode]}\n${line}` })
const drop = (line: string) => (p: BackupPaths): BackupPaths =>
  ({ ...p, [p.mode]: pathLines(p[p.mode]).filter((x) => x !== line).join('\n') })
const add = writes(start, PATHS, [put('/srv/data'), put('/opt/app')])
const del = writes<BackupPaths>({ mode: 'exclude', include: '', exclude: '/a\n/b\n/c' }, PATHS, [drop('/a'), drop('/b')])
// отчет, снятый между записями, несет только первую: вторую он не отменяет
const between = reports(add.st, PATHS, [15, inc('/etc', '/srv/data')])
const late = { ...between, v: put('/late')(between.v) }
const foreign = reports(add.st, PATHS, [15, inc('/etc', '/srv/data', '/opt/app', '/alien')])

// А: добавил, убрал, а потом то же самое добавил другой
const ex = (...xs: string[]): BackupPaths => ({ mode: 'exclude', include: '', exclude: xs.join('\n') })
const undo = writes(ex('/a'), PATHS, [put('/secret'), drop('/secret')]).st
const early = reports(undo, PATHS, [15, ex('/a', '/secret')]) // вот это еще может быть свой старый отчет
const theirs = reports(early, PATHS, [30, ex('/a')], [LATE - 1, ex('/a', '/secret')])
const known = reports(theirs, PATHS, [LATE, ex('/a', '/secret')])
const excl = (s: Live<BackupPaths>) => pathLines(liveOut({ ...s, v: put('/c')(s.v) }, PATHS).exclude)
// Б: между двумя своими записями пути поменял и другой: отчет без второй записи ее не отменяет
const two = writes(start, PATHS, [put('/a'), put('/b')]).st
const mixed = reports(two, PATHS, [15, inc('/etc', '/a', '/their')])
const cut = reports(two, PATHS, [15, inc('/a')]) // и убрал общее
const settled = reports(mixed, PATHS, [LATE, inc('/etc', '/a', '/b')]) // отчет точно новее - он и верен
const order = {
  early: excl(early), hold: excl(theirs), known: [excl(known), known.v.exclude], // показано и не затерто
  mixed: [pathLines(mixed.v.include), pathLines(liveOut({ ...mixed, v: put('/c')(mixed.v) }, PATHS).include)],
  cut: pathLines(cut.v.include), settled: pathLines(settled.v.include),
  // нода молчала и заговорила: срок идет от первого отчета после записи, а не от старого
  silent: reports({ ...undo, known: { ...undo.known, wait: { req: W } } }, PATHS, [-3600, ex('/a')], [15, ex('/a', '/secret')]).v.exclude,
}
// строке БД хватает запроса, начатого после записи; начатый раньше ничего не меняет
const flip = knownSaved(knownSaved(knownOf('A'), 'B', 5), 'A', W)
const db = [knownStep(flip, 'B', { req: W - 1 }, str).now, knownStep(flip, 'B', row, str).now]
const r1 = nextReq()
const r2 = nextReq()
const marks = [markRead([{ id: 1 }], r2).map((x) => readReq({ ...x }) === r2)[0], readReq({}), r2 > r1, markRead(null, r1)]

const tr = (k: string, p: Record<string, string | number> = {}) => k.replace(/\{(\w+)\}/g, (_, x) => String(p[x]))
const backup = {
  add: add.out.map((p) => pathLines(p.include)),
  del: del.out.map((p) => pathLines(p.exclude)),
  clean: liveDirty(add.st, PATHS),
  between: pathLines(liveOut(late, PATHS).include),
  foreign: [liveDirty(foreign, PATHS), foreign.v.include.split('\n').pop()],
  // чужое, пришедшее посреди правки, не теряется
  merged: pathLines(liveOut(liveStep({ ...liveOf(start), v: put('/mine')(start) }, inc('/etc', '/alien'), at0, PATHS), PATHS).include),
  order: liveDirty({ ...liveOf(del.st.v), v: { ...del.st.v, exclude: '\n/c \n' } }, PATHS),
  question: pathsQuestion({ ...start, include: '/etc\n/opt/app' }, { ...start, include: '/etc\n/srv/data' }, tr),
  mode: pathsQuestion({ ...start, mode: 'exclude', exclude: '/tmp' }, start, tr),
  // своих много - все, через запятую; среди стандартных исключений свой путь не теряется
  long: pathsQuestion({ ...start, include: Array.from({ length: 15 }, (_, n) => `/p${n}`).join('\n') }, start, tr),
  lost: pathsQuestion({ ...start, mode: 'exclude', exclude: [...DEFAULT_EXCLUDES, '/own'].join('\n') },
    { ...start, mode: 'exclude', exclude: '/own' }, tr, true),
  std: pathsQuestion({ ...start, mode: 'exclude', exclude: [...DEFAULT_EXCLUDES, '/own', '/new'].join('\n') },
    { ...start, mode: 'exclude', exclude: [...DEFAULT_EXCLUDES, '/own'].join('\n') }, tr),
}
const services = {
  add: writes(['Spooler'], NAMES, [(x) => [...x, 'W32Time'], (x) => [...x, 'Dnscache']]).out,
  del: writes(['Spooler', 'W32Time'], NAMES, [(x) => x.filter((n) => n !== 'Spooler'), (x) => [...x, 'Dnscache']]).out,
}

// окно монитора осталось открытым после записи, список еще старый: снятая заглушка не возвращается
const opened = { ...mon, alert_mutes: ['down'] }
const form: LiveSpec<CheckForm> = { norm: (x) => JSON.stringify(x) }
let stored = knownOf<CheckForm>(opened)
const first = checkPatch({ ...opened, alert_mutes: [] }, opened, stored.now)
stored = knownSaved(stored, { ...opened, alert_mutes: [] }, W)
stored = knownStep(stored, opened, at0, form)
const resaved = {
  first: first.alert_mutes,
  second: checkPatch({ ...opened, alert_mutes: ['ssl'] }, { ...opened, alert_mutes: [] }, stored.now).alert_mutes,
}
// настоящий ответ /api/checks/overview: мониторы лежат внутри него. Окно открыто, здесь записали заглушку,
// а за это время в другом месте поменяли интервал и логин, потом здесь - только пароль
const overview = async () => {
  let row = { ...mon, id: 5, interval_seconds: 60, auth_method: 'basic', auth_user: 'old', alert_mutes: [] as string[] }
  setToken(null)
  globalThis.fetch = async () => Response.json({ total: 1, checks: [row] })
  const read = async () => (await checksOverview()).checks[0]
  const seen = await read()
  let known = knownOf(checkToForm(seen))
  row = { ...row, alert_mutes: ['domain'] }
  known = knownSaved(known, checkToForm({ ...seen, alert_mutes: ['domain'] }), nextReq())
  known = knownStep(known, checkToForm(seen), { req: readReq(seen) }, form) // список еще старый
  const mutes = known.now.alert_mutes
  row = { ...row, interval_seconds: 300, auth_user: 'new' }
  const after = await read()
  known = knownStep(known, checkToForm(after), { req: readReq(after) }, form)
  const out = checkPatch({ ...known.now, auth_pass: 'x' }, known.now, known.now)
  // метки нет: чужое видно, свое снятое старым списком не отменяется
  const lost = (live: string) => knownStep(knownSaved(knownOf('a'), 'b', nextReq()), live, {}, str).now
  return { mutes, now: [known.now.interval_seconds, known.now.auth_user], user: out.auth_user, blind: [lost('a'), lost('c')] }
}

// память о записанном вне раздела (useLive.ts keep): ушли до отчета и вернулись - следующая запись несет
// и предыдущую. Свой ключ у каждого сервера, другая учетка чужого не видит
const paths = (key: string) => {
  const x = keptWrite<BackupPaths>(key)
  return x && x.now.include
}
const clock = Date.now
const inc1 = (...xs: string[]): BackupPaths => ({ ...start, include: xs.join('\n') })
// запись, которую нода подтвердила; возвращает состояние после нее
const save = (...xs: string[]) => {
  keepWrite('1:paths', knownOf(start), inc1(...xs), nextReq())
  return keptWrite<BackupPaths>('1:paths')!
}
// обрыв, срок и ответ прокси - ответа панели нет; отказ самой панели - ответ
const silentErr = [0, 200, 502, 504, 400, 403, 409, 500, 503].map((n) => noAnswer(new ApiError('x', n)))
const kept = (() => {
  setToken('user-a')
  const known = save('/etc', '/1')
  const back = liveStep({ v: known.now, from: known.now, known }, start, rep(1, nextReq()), PATHS)
  const next = pathLines(liveOut({ ...back, v: put('/2')(back.v) }, PATHS).include)
  const other = paths('2:paths')
  // показ с тем же ожиданием срок не продлевает: молчащая нода не держит память вечно
  const t0 = clock()
  Date.now = () => t0 + KEEP - 1000
  stepWrite('1:paths', back.known, known.wait!.req)
  const inTime = paths('1:paths')
  Date.now = () => t0 + KEEP + 60_000
  const silent = paths('1:paths')
  Date.now = clock
  // отчету уже можно верить - памяти нет, а сказанное о прежней записи новую не трогает
  const old = save('/etc', '/0')
  const one = save('/etc', '/1')
  stepWrite('1:paths', knownOf(start), old.wait!.req)
  const held = paths('1:paths')
  stepWrite('1:paths', knownOf(start), one.wait!.req)
  const trusted = paths('1:paths')
  save('/etc', '/1')
  setToken('user-b')
  const stranger = paths('1:paths')
  setToken('user-a')
  const again = paths('1:paths')
  // отказаны несколько команд подряд: каждая вынимается на своем месте, в каком бы порядке ни пришли итоги
  const chain = (order: number[], done: number[] = []) => {
    setToken('user-a')
    const base = knownOf(inc1('/etc', '/srv'))
    const cmds = [['/etc'], ['/etc', '/b'], ['/etc', '/b', '/c']].slice(0, Math.max(...order, ...done) + 1)
      .map((xs) => sendWrite('3:paths', base, inc1(...xs)))
    let told = ''
    const off = onWrite<BackupPaths>('3:paths', (k) => { told = k.now.include })
    const seen = order.map((n) => { cmds[n].undo(); return (paths('3:paths') ?? told).split('\n').join(' ') })
    done.forEach((n) => cmds[n].done())
    off()
    const left = paths('3:paths')?.split('\n').join(' ') ?? null
    setToken('user-b')
    paths('3:paths')
    return [...seen, left]
  }
  const refused = {
    ab: chain([0, 1]), ba: chain([1, 0]),
    middle: chain([1]), // только средняя из двух: первая ждет дальше
    three: chain([1, 2]), threeAll: chain([1, 2, 0]), kept: chain([1], [2]), first: chain([2, 1], [0]),
  }
  setToken('user-a')
  // вторая команда ушла, а итога нет. Отказ снимает только ее, прошлая удачная запись остается;
  // поле, которое успели открыть, узнает об этом
  save('/etc', '/1')
  const heard: string[] = []
  const off = onWrite<BackupPaths>('1:paths', (k) => heard.push(k.now.include))
  const bad = sendWrite('1:paths', knownOf(start), { ...start, include: '/etc\n/1\n/bad' })
  const shown = paths('1:paths')
  bad.undo()
  off()
  // панель не ответила: записано или нет, неизвестно, пока отчет не покажет, а отказ следующей записи
  // к этому состоянию и возвращает
  const none = sendWrite('4:paths', knownOf(inc1('/etc', '/srv')), inc1('/etc'))
  none.lost()
  const isLost = () => !!keptWrite<BackupPaths>('4:paths')?.wait?.lost
  const lostAt = [isLost()]
  const more = sendWrite('4:paths', knownOf(start), inc1('/etc', '/b'))
  lostAt.push(isLost())
  more.undo()
  lostAt.push(isLost())
  let view = liveAt(liveOf(start), keptWrite<BackupPaths>('4:paths')!, PATHS)
  for (const sec of [0, 15, LATE - 1]) view = liveStep(view, inc('/etc', '/srv'), rep(sec, nextReq()), PATHS)
  const early = [!!view.known.wait?.lost, view.v.include]
  view = liveStep(view, inc('/etc', '/srv'), rep(LATE, nextReq()), PATHS)
  const lost = { lostAt, early, sure: [!!view.known.wait?.lost, view.v.include] }
  const undone = [shown, paths('1:paths'), ...heard]
  // поверх записали следующее: итог прежней его не трогает
  const slow = sendWrite('1:paths', knownOf(start), { ...start, include: '/etc\n/1\n/s' })
  sendWrite('1:paths', knownOf(start), { ...start, include: '/etc\n/1\n/s\n/2' })
  slow.undo()
  slow.done()
  const above = paths('1:paths')
  // раздел закрыт: last_seen запомнен в момент записи, и отчету через два HOLD от него верим сразу, а
  // неподтвержденной записи этого мало - нода могла ее еще не взять
  const reopen = (sec: number) => knownStep(keptWrite<BackupPaths>('1:paths')!, inc('/else'), rep(sec, nextReq()), PATHS).now.include
  const wait = sendWrite('1:paths', knownOf(start), { ...start, include: '/etc\n/z' })
  seenWrite('1:paths', rep(0).rep!)
  const pending = reopen(9999)
  wait.done()
  seenWrite('1:paths', rep(0).rep!)
  const closed = [reopen(60), reopen(2 * HOLD / 1000)]
  return { next, other, inTime, silent, trusted, held, refused, lost, stranger, again, undone, above, pending, closed }
})()

// служба, отмеченная другим сразу после моей записи: своя правка ложится поверх прочитанного перед записью
const win = writes(['Spooler'], NAMES, [(x) => [...x, 'W32Time']]).st
const over = liveOut({ ...win, v: [...win.v, 'Dnscache'] }, NAMES, ['Spooler', 'W32Time', 'Alien'])

// "Разблокировать" посреди правки белого списка приносит адрес, добавленный в другом месте
const allow = (...nets: string[]): AllowEntry[] => nets.map((net) => ({ net, note: '' }))
type Guard = { max_failures: number; ban_minutes: number; allow: AllowEntry[] }
const g0: Guard = { max_failures: 5, ban_minutes: 15, allow: allow('192.0.2.1') }
const g1: Guard = { ...g0, ban_minutes: 60, allow: allow('192.0.2.1', '198.51.100.7') } // пришло с unban
let gd = edit(null, { ...g0, max_failures: 8 }, g0)
gd = edit(gd, { ...gd.v, allow: allow('192.0.2.1', '203.0.113.9') }, g1)
const guard = mergeForm(gd.v, gd.was, g1, { allow: (x: AllowEntry) => x.net })
const maint = mergeForm({ title: 'db', server_ids: [1, 3] }, { title: 'db', server_ids: [1, 2] }, { title: 'db move', server_ids: [1, 2, 4] },
  { server_ids: String })

const acc: AccessDraft = { id: 7, role: 'viewer', sections: [], server_groups: ['Lab'], site_groups: [], can_read_logs: false }
const access = {
  logs: accessPatch({ ...acc, can_read_logs: true }, acc),
  groups: accessPatch({ ...acc, server_groups: ['Lab', 'Dev'] }, acc),
  role: accessPatch({ ...acc, role: 'editor' }, acc),
  editorLogs: accessPatch({ ...acc, role: 'editor', can_read_logs: true }, acc),
}

const node = (online: boolean, running: number, pods: number) => ({
  online,
  last_report: {
    docker: { present: true, access: true, containers: Array.from({ length: running }, () => ({ state: 'running' })) },
    kube: { present: true, access: true, pods: [
      ...Array.from({ length: pods }, () => ({ phase: 'Running', ready: true })),
      { phase: 'Running', ready: false }, { phase: 'Succeeded' }] },
  },
}) as unknown as Server
const fleet = [node(true, 3, 2), node(false, 5, 4)]
const d = dockerCount(fleet)
const k = kubeCount(fleet)
const counts = {
  docker: [d.hosts.length, d.live.length, d.running],
  kube: [k.hosts.length, k.live.length, k.running, k.active],
}

const ago = (s: number) => fmtSpan(new Date(Date.now() - s * 1000).toISOString())
const span = [ago(20), ago(5 * 60 + 5), ago(3 * 3600 + 5)]

const clip = async () => {
  const g = globalThis as { navigator?: unknown }
  const setNav = (x: unknown) => Object.defineProperty(g, 'navigator', { value: x, configurable: true })
  setNav({}) // панель по http: буфера обмена нет
  const none = await copyText('x')
  setNav({ clipboard: { writeText: () => Promise.reject(new Error('denied')) } })
  const denied = await copyText('x')
  let got = ''
  setNav({ clipboard: { writeText: async (s: string) => { got = s } } })
  return { none, denied, ok: await copyText('cmd'), got }
}

// запросы одному серверу: второй ждет ответа на первый, упавший третий четвертый не держит, другой
// сервер идет сам по себе
const turn = async () => {
  const log: string[] = []
  const go = (id: number, name: string, ms: number, bad = false) => inTurn(id, async () => {
    log.push(name)
    await new Promise((r) => setTimeout(r, ms))
    log.push(`${name}.`)
    if (bad) throw new Error(name)
    return name
  }).catch((e: Error) => `! ${e.message}`)
  const before = guards
  const all = Promise.all([go(1, 'a', 40), go(1, 'b', 0), go(1, 'c', 0, true), go(1, 'd', 0), go(2, 'x', 0)])
  const during = guards
  const out = await all
  await new Promise((r) => setTimeout(r, 0))
  return { tab: [before, during, guards], out, one: log.filter((x) => !x.startsWith('x')).join(' '), other: log.indexOf('x.') < log.indexOf('a.') }
}

// порог очереди: на сервере уже есть порог из другой вкладки, а две быстрые правки не теряют друг друга
const queueOver = async () => {
  let stored: Record<string, number> = { 'Redis//mail': 7 }
  const wait = () => new Promise((r) => setTimeout(r, 5))
  const api = {
    get: async () => { const now = { ...stored }; await wait(); return { queue_alert_over: now } },
    put: async (_id: number, body: { queue_alert_over: Record<string, number> }) => { await wait(); stored = body.queue_alert_over },
  }
  await Promise.all([saveQueueOver(3, 'Redis//orders', 5, api), saveQueueOver(3, 'Redis//push', 0, api)])
  return stored
}

// "Проверить" у чата: оставшемуся сообщение ушло, убранному в другом месте - нет
const chatTest = async () => {
  const sent: string[] = []
  const fresh = async () => ({ c: withChats(chatOf('-2', ['b'])), gone: '' })
  const send = async (c: string) => { sent.push(c); return { sent: true } }
  const got = [await checkChat('-1', fresh, send), await checkChat('-2', fresh, send)]
  return { sent, stays: got.map((x) => x.stays) }
}

Promise.all([clip(), overview(), turn(), queueOver(), chatTest()]).then(([clipboard, ov, turns, queues, chats]) =>
  console.log(JSON.stringify({
    chats, queues, server, monitor, alerts, lists, live, counts, span, clipboard, backup, services, resaved, order, db, marks, over, ov, turns, silentErr, kept, guard, maint, access,
    // набранное, пока шла запись, остается, остальное - из ответа
    rebase: rebase({ chat: '-2', flood: 6 }, { chat: '-1', flood: 6 }, { chat: '-1', flood: 20 }),
  })),
)
