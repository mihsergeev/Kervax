// Главная в трех видах: выбор и хранение вида, раскраска карты парка, фильтры, массовые действия и
// клавиши инбокса. Гоняет backend/tests/test_home_views_front.py (сборка rolldown + node), печатает JSON
import {
  barParts, bulkPlan, byServer, countBySeverity, foldedSites, followFocus, inboxAction, inboxRows, isTextEntry, mapTiles, moveIndex,
  objectArea, orderRows, parseHomeView, pruneSelection, readHomeView, rowsInArea, rowsOfObject, sameSnapshot, saveHomeView,
  shownCount, snapshotOf, toggleFilter, visibleObjects, type MuteTarget, type QueueRow,
} from '../src/homeView'

const store = () => {
  const m = new Map<string, string>()
  return { getItem: (k: string) => m.get(k) ?? null, setItem: (k: string, v: string) => { m.set(k, v) }, m }
}
const broken = {
  getItem: () => { throw new Error('denied') },
  setItem: () => { throw new Error('denied') },
}
const s = store()
const saved = saveHomeView('admin', 'inbox', s)
const savedOther = saveHomeView('viewer', 'map', s)

type Row = Pick<QueueRow, 'key' | 'critical' | 'area' | 'objects' | 'recheck' | 'mutes' | 'ids'>
const alert = (server: number, key: string, snooze = true): MuteTarget => ({ server, key, mode: 'alert', snooze })
const fresh = (server: number, key: string): MuteTarget => ({ server, key, mode: 'new', snooze: false })
const row = (key: string, critical: boolean, area: Row['area'], objects: string[], extra: Partial<Row> = {}): Row =>
  ({ key, critical, area, objects, recheck: [], mutes: [], ...extra })
const rows: Row[] = [
  row('off-1', true, 'servers', ['srv:1'], { recheck: [{ object_type: 'server', object_id: 1, kind: 'mem' }], mutes: [alert(1, 'mem')] }),
  row('dock-2', false, 'docker', ['srv:2'], { mutes: [alert(2, 'docker_restarts', false)] }),
  row('site-5', true, 'sites', ['site:5'], { recheck: [{ object_type: 'check', object_id: 5, kind: 'status' }] }),
  row('grp', false, 'servers', ['srv:1', 'srv:3'], {
    ids: ['a-1', 'a-3'], mutes: [fresh(1, 'home:os@'), fresh(3, 'home:os@')],
    recheck: [{ object_type: 'server', object_id: 1, kind: 'home:sw-eol' }, { object_type: 'server', object_id: 3, kind: 'home:sw-eol' }],
  }),
  row('bk-3', false, 'backups', ['srv:3'], { recheck: [{ object_type: 'server', object_id: 1, kind: 'mem' }], mutes: [alert(3, 'disk@1'), alert(3, 'mem')] }),
]
const tiles = mapTiles([
  { key: 'srv:1', name: 'web-front-01' }, { key: 'srv:2', name: 'app-worker-2' }, { key: 'srv:3', name: 'backup-srv-1' },
  { key: 'srv:4', name: 'log-collector-2', known: true }, { key: 'srv:5', name: 'cache-01' },
  { key: 'site:5', name: 'shop.example.com' }, { key: 'site:6', name: 'blog.example.net' },
], rows)
const plan = bulkPlan([rows[0], rows[1], rows[3], rows[4]])

// сайты молчащих серверов: красные строки в очереди есть у srv 1 и 2, у srv 3 нет (заглушили)
const site = (id: number, name: string, parents: { id: number; silent?: boolean }[] = []) => ({ id, name, parents })
const fold = foldedSites([
  site(11, 'shop.example.com', [{ id: 1, silent: true }]),
  site(12, 'blog.example.com', [{ id: 1, silent: true }]),
  site(13, 'api.example.net', [{ id: 1, silent: true }, { id: 2, silent: true }]),
  site(14, 'docs.example.org', [{ id: 1, silent: true }, { id: 3, silent: true }]),
  site(15, 'cdn.example.org', [{ id: 1, silent: false }]),
  site(16, 'mail.example.org', [{ id: 3, silent: true }]),
  site(17, 'own.example.org'),
], new Set([1, 2]))

const press = (key: string, target: Record<string, unknown> | null = null, modal = false, mods = {}, onRow = false, inList = false) =>
  inboxAction({ key, ...mods }, { target, modal, onRow, inList })
const full = (key: string, title: string, age: string, ids?: string[]) =>
  ({ key, title, age, icon: '!', sectionLabel: 'S', critical: false, ids, area: 'servers', objects: [], recheck: [], mutes: [] }) as unknown as QueueRow

console.log(JSON.stringify({
  view: {
    parse: [parseHomeView('map'), parseHomeView('inbox'), parseHomeView('command'), parseHomeView('bogus'), parseHomeView(null)],
    saved, savedOther, keys: [...s.m.keys()].sort(),
    read: [readHomeView('admin', s), readHomeView('viewer', s), readHomeView('nobody', s)],
    // хранилище недоступно: вид по умолчанию, сохранение не роняет страницу
    denied: [readHomeView('admin', broken), saveHomeView('admin', 'map', broken)],
  },
  filter: {
    toggle: [toggleFilter(null, 'docker'), toggleFilter('docker', 'docker'), toggleFilter('docker', 'sites')],
    area: rowsInArea(rows, 'servers').map((r) => r.key),
    none: rowsInArea(rows, null).length,
    counts: countBySeverity(rows),
    shown: [shownCount(0, true), shownCount(0, false), shownCount(3, true)],
    bar: [barParts(0, 0, 10), barParts(1, 2, 100), barParts(30, 80, 100), barParts(2, 1, 0), barParts(5, 5, 10)],
  },
  map: {
    tiles: tiles.map((t) => [t.key, t.tone, t.rows.join(','), t.crit, t.warn]),
    object: rowsOfObject(rows, 'srv:3').map((r) => r.key),
    all: rowsOfObject(rows, null).length,
  },
  inbox: {
    views: {
      all: inboxRows(rows, 'all').length,
      critical: inboxRows(rows, 'critical').map((r) => r.key),
      warnings: inboxRows(rows, 'warnings').map((r) => r.key),
      area: inboxRows(rows, 'area:docker').map((r) => r.key),
      block: inboxRows(rows, 'block:known').length,
    },
    order: orderRows(rows).map((r) => r.key),
    move: [moveIndex(0, -1, 5), moveIndex(4, 1, 5), moveIndex(2, 1, 5), moveIndex(0, 1, 0)],
    prune: [...pruneSelection(new Set(['off-1', 'gone', 'grp']), rows)].sort(),
    follow: {
      same: followFocus(rows, { key: 'site-5', index: 0, ids: ['site-5'] }),
      moved: followFocus(rows, { key: 'old-single', index: 0, ids: ['a-3'] }),
      gone: followFocus(rows, { key: 'x', index: 9, ids: ['x'] }),
      expected: followFocus(rows, { key: 'x', index: 2, ids: ['x'] }, (ids) => ids.includes('x')),
      empty: followFocus([], { key: 'x', index: 2, ids: ['x'] }),
      emptyExpected: followFocus([], { key: 'x', index: 2, ids: ['x'] }, () => true),
      start: followFocus(rows, null),
    },
    plan: {
      recheck: plan.recheck.map((r) => `${r.object_type}:${r.object_id}:${r.kind}`).sort(),
      snooze: plan.snooze.map((m) => `${m.server}|${m.key}`).sort(),
      forever: plan.forever.map((m) => `${m.server}|${m.key}`).sort(),
      untilNew: plan.untilNew.map((m) => `${m.server}|${m.key}`).sort(),
      rows: plan.rows,
      // строка без действий: ничего не предлагаем
      siteOnlyMute: bulkPlan([rows[2]]).rows,
    },
    byServer: byServer([alert(3, 'disk@1'), alert(1, 'mem'), alert(3, 'mem')]).map((l) => l.map((m) => `${m.server}|${m.key}`)),
    keys: {
      plain: ['j', 'k', 'ArrowDown', 'ArrowUp', 'x', 'Enter', 'r', 'm', 'e', 'q', ' '].map((k) => press(k)),
      textInput: press('j', { tagName: 'INPUT', type: 'text' }),
      search: press('x', { tagName: 'input', type: 'search' }),
      textarea: press('k', { tagName: 'TEXTAREA' }),
      select: press('ArrowDown', { tagName: 'SELECT' }),
      editable: press('e', { tagName: 'DIV', isContentEditable: true }),
      checkbox: press('x', { tagName: 'INPUT', type: 'checkbox' }),
      modal: press('j', null, true),
      ctrl: press('r', null, false, { ctrlKey: true }),
      meta: press('e', null, false, { metaKey: true }),
      enterButton: press('Enter', { tagName: 'BUTTON' }),
      enterRow: press('Enter', { tagName: 'BUTTON' }, false, {}, true),
      jOnButton: press('j', { tagName: 'BUTTON' }),
    },
    textEntry: [isTextEntry(null), isTextEntry({ tagName: 'INPUT' }), isTextEntry({ tagName: 'INPUT', type: 'radio' })],
    // стрелки - только в списке инбокса; на кнопках шапки они прокручивают страницу
    arrows: {
      inList: [press('ArrowDown', { tagName: 'BUTTON' }, false, {}, true, true), press('ArrowUp', null, false, {}, false, true)],
      header: [press('ArrowDown', { tagName: 'BUTTON' }), press('ArrowUp', null)],
    },
    // Enter на галке строки - не "открыть", x на ней - выбрать; Ctrl+j и Alt+j молчат
    enterCheckbox: press('Enter', { tagName: 'INPUT', type: 'checkbox' }, false, {}, false, true),
    xCheckbox: press('x', { tagName: 'INPUT', type: 'checkbox' }, false, {}, false, true),
    altJ: press('j', null, false, { altKey: true }),
    ctrlJ: press('j', null, false, { ctrlKey: true }),
  },
  snapshot: {
    same: sameSnapshot(snapshotOf(full('a', 'Disk 90%', '5 min')), snapshotOf(full('a', 'Disk 90%', '5 min'))),
    // текст и длительность живой строки меняются - снимок обновляется
    title: sameSnapshot(snapshotOf(full('a', 'Disk 90%', '5 min')), snapshotOf(full('a', 'Disk 95%', '5 min'))),
    age: sameSnapshot(snapshotOf(full('a', 'Disk 90%', '5 min')), snapshotOf(full('a', 'Disk 90%', '6 min'))),
    ids: sameSnapshot(snapshotOf(full('g', 'Group', '1 h', ['x', 'y'])), snapshotOf(full('g', 'Group', '1 h', ['x']))),
    none: sameSnapshot(null, snapshotOf(full('a', 'A', '1'))),
  },
  fold: {
    folded: [...fold.folded].sort(),
    byServer: [...fold.byServer.entries()].sort(([a], [b]) => a - b).map(([id, list]) => [id, list.map((c) => c.name)]),
    none: foldedSites([site(11, 'shop.example.com', [{ id: 1, silent: true }])], new Set()).folded.size,
  },
  rights: {
    // без раздела "Серверы": только серверы из строк доступных разделов и известных
    limited: visibleObjects([{ key: 'srv:1', name: 'a' }, { key: 'srv:2', name: 'b' }, { key: 'srv:3', name: 'c' },
      { key: 'srv:4', name: 'd', known: true }, { key: 'srv:5', name: 'e' }], rows, false).map((o) => o.key),
    all: visibleObjects([{ key: 'srv:1', name: 'a' }, { key: 'srv:9', name: 'z' }], rows, true).length,
    area: [objectArea(rows, 'srv:2'), objectArea(rows, 'srv:3'), objectArea(rows, 'srv:9')],
  },
}))
