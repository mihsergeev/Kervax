// Главная в трех видах (командный центр, карта парка, инбокс разбора): общая модель строк и чистая
// логика видов - выбор вида, раскраска карты, фильтры, массовые действия, клавиши инбокса. Без React
// и словаря: файл гоняет tests/homeViews.check.ts (backend/tests/test_home_views_front.py)
import type { ReactNode } from 'react'
import type { RecheckRef } from './AlertRecheck'
import type { TallyTile } from './serverUtils'

export type HomeView = 'command' | 'map' | 'inbox'
export const HOME_VIEWS: readonly HomeView[] = ['command', 'map', 'inbox']
// вид главной хранится на владельца, как ширина панели: под чужой учеткой - вид админа
export const homeViewKey = (owner: string) => `kervax_home_view:${owner}`
export const parseHomeView = (value: string | null | undefined): HomeView =>
  value === 'map' || value === 'inbox' ? value : 'command'

type Store = Pick<Storage, 'getItem' | 'setItem'>

export function readHomeView(owner: string, store?: Store): HomeView {
  try {
    return parseHomeView((store ?? localStorage).getItem(homeViewKey(owner)))
  } catch {
    return 'command'
  }
}

// false - браузер не дал сохранить (приватный режим, запрет хранилища): вид остается на эту вкладку
export function saveHomeView(owner: string, view: HomeView, store?: Store): boolean {
  try {
    const target = store ?? localStorage
    target.setItem(homeViewKey(owner), view)
    return true
  } catch {
    return false
  }
}

// Заглушка из массовых действий. alert - ключ алерта сервера (snooze - понимает ли его снуз на время,
// иначе только насовсем); new - пункт "Требует действий", глушится до нового
export type MuteTarget = { server: number; key: string; mode: 'alert' | 'new'; snooze: boolean }

export type QueueIssue = {
  icon: string
  title: string
  name?: string
  country?: string
  age?: string
  context?: ReactNode
  details?: string
  note?: string
  actions?: () => ReactNode
  onOpen?: () => void
}

export type QueueRow = QueueIssue & {
  key: string
  area: TallyTile
  critical: boolean
  sectionLabel: string
  members?: () => ReactNode
  // ключи строк, из которых собрана строка группы: по ним выбор находит ту же проблему после перегруппировки
  ids?: string[]
  // объекты карты (srv:<id>, site:<id>), которых касается строка: проблемы Docker, Kubernetes и бэкапов - их сервер
  objects: string[]
  // что умеют массовые действия: проверки, которые реально можно запросить, и ключи заглушки
  recheck: RecheckRef[]
  mutes: MuteTarget[]
  // 🔕 у строки и клавиша m: открыть выбор срока (mutePicker - его надо показать в подробностях) или,
  // у пунктов "Требует действий", заглушить до нового сразу, как кнопка 🔕 в строке. Сразу - промис:
  // true, когда сервер подтвердил; muteBusy - такая заглушка уже идет
  muteKey?: () => void | Promise<boolean>
  mutePicker?: boolean
  muteBusy?: boolean
  // 📌 и клавиша e: отметить известной (окно с текстом и сроком)
  markKnown?: () => void
  // ✅ у строки: "Починили" или "это мы" (изменения доступа) одним кликом, без захода в карточку
  fix?: { label: string; tip: string; busy: boolean; run: () => void }
}

export type BulkMute = 'hour' | 'day' | 'week' | 'forever' | 'new'

export type HomeArea = {
  area: TallyTile
  label: string
  icon: ReactNode
  summary: string
  title?: string
  total: number // объектов в разделе: полоска плитки - доля тех, где беда
  incomplete: boolean // данные раздела грузятся или недоступны: ноль проблем был бы неправдой
  open: () => void
}

// второстепенный блок главной (известные, обновления, заглушки, белый список, домены...): раскрыт целиком
export type HomeBlock = { key: string; icon: string; title: string; count: number; tone: 'warn' | 'info' | 'soft'; body: ReactNode }
export type HomeFailure = { key: string; text: string; retry: () => void }

// Общий источник для трех видов: строки проблем, плитки разделов, второстепенные блоки и объекты карты
export type HomeModel = {
  rows: QueueRow[]
  areas: HomeArea[]
  blocks: HomeBlock[]
  failures: HomeFailure[]
  loading: boolean
  incomplete: boolean
  servers: MapObject[]
  sites: MapObject[]
  showServers: boolean
  showSites: boolean
  canAct: boolean
  recheck: (refs: RecheckRef[]) => Promise<void>
  recheckBusy: (refs: RecheckRef[]) => boolean
  // done и failed - строки, а не ключи; stopped - вход протух (401), серия остановлена
  // failedKeys - строки, где заглушилось не все: они остаются выбранными
  bulkMute: (rows: QueueRow[], how: BulkMute) => Promise<{ done: number; failed: number; stopped: boolean; failedKeys: string[] }>
  expectedGone: (ids: string[]) => boolean
  openObject: (key: string) => void
}

// Снимок выбранной проблемы: если строка пропадет, карточка покажет последнее, что о ней знала. Пока
// строка жива, снимок обновляется (текст, длительность, состав группы)
export type Snapshot = Pick<QueueRow, 'key' | 'icon' | 'title' | 'name' | 'country' | 'age' | 'details' | 'note' | 'sectionLabel'
  | 'critical'> & { ids: string[]; group: boolean }

export const snapshotOf = (row: QueueRow): Snapshot => ({
  key: row.key, icon: row.icon, title: row.title, name: row.name, country: row.country, age: row.age, details: row.details,
  note: row.note, sectionLabel: row.sectionLabel, critical: row.critical, ids: row.ids ?? [row.key], group: !!row.members,
})

export const sameSnapshot = (a: Snapshot | null | undefined, b: Snapshot): boolean => !!a &&
  (Object.keys(b) as (keyof Snapshot)[]).every((k) => k === 'ids' ? a.ids.join('\n') === b.ids.join('\n') : a[k] === b[k])

// Сайт-монитор на молчащем сервере не отдельной строкой, а внутри красной строки этого сервера: раз
// сервер не на связи, сайты на нем тоже. Сворачиваем, только если красная строка в очереди есть у КАЖДОГО
// молчащего родителя; иначе (строку заглушили, раздел серверов не виден, родитель не молчит) сайт
// остается своей строкой. byServer - сайты в строку каждого такого сервера, folded - id свернутых
type FoldCheck = { id: number; parents?: { id: number; silent?: boolean }[] }
export function foldedSites<C extends FoldCheck>(
  checks: C[], serverRows: ReadonlySet<number>,
): { byServer: Map<number, C[]>; folded: Set<number> } {
  const byServer = new Map<number, C[]>()
  const folded = new Set<number>()
  for (const c of checks) {
    const silent = [...new Set((c.parents ?? []).filter((p) => p.silent).map((p) => p.id))]
    if (!silent.length || !silent.every((id) => serverRows.has(id))) continue
    folded.add(c.id)
    for (const id of silent) byServer.set(id, [...(byServer.get(id) ?? []), c])
  }
  return { byServer, folded }
}

// счетчик: пока данные не пришли или источник недоступен, ноль не показываем
export const shownCount = (n: number, incomplete: boolean): number | string => n || (incomplete ? '—' : 0)

export const toggleFilter = <T>(current: T | null, next: T): T | null => (current === next ? null : next)

export const rowsInArea = <R extends Pick<QueueRow, 'area'>>(rows: R[], area: TallyTile | null): R[] =>
  area ? rows.filter((row) => row.area === area) : rows

export function countBySeverity(rows: Pick<QueueRow, 'critical'>[]): { crit: number; warn: number } {
  let crit = 0
  for (const row of rows) if (row.critical) crit++
  return { crit, warn: rows.length - crit }
}

// Полоска плитки раздела: доли критичных и предупреждений от всех объектов раздела. Ненулевая доля
// видна всегда (не меньше min %), сумма не больше 100
export function barParts(crit: number, warn: number, total: number, min = 4): { crit: number; warn: number } {
  const all = Math.max(total, crit + warn, 1)
  const part = (n: number) => (n > 0 ? Math.max((n / all) * 100, min) : 0)
  let c = part(crit)
  let w = part(warn)
  if (c + w > 100) {
    const k = 100 / (c + w)
    c *= k
    w *= k
  }
  return { crit: Math.round(c * 10) / 10, warn: Math.round(w * 10) / 10 }
}

// ---- карта парка
export type MapTone = 'crit' | 'warn' | 'known' | 'ok'
export type MapObject = { key: string; name: string; known?: boolean }
export type MapTile = MapObject & { tone: MapTone; rows: string[]; crit: number; warn: number }
const TONE_RANK: Record<MapTone, number> = { crit: 0, warn: 1, known: 2, ok: 3 }

// Цвет плитки - худшая проблема объекта. Известная проблема без живых - своим цветом, чтобы ее
// не путали с порядком. Строка без своего объекта на карте (группа, где объекта нет) просто не красит
export function mapTiles(objects: MapObject[], rows: Pick<QueueRow, 'key' | 'critical' | 'objects'>[]): MapTile[] {
  const tiles = new Map<string, MapTile>()
  for (const o of objects) tiles.set(o.key, { ...o, tone: o.known ? 'known' : 'ok', rows: [], crit: 0, warn: 0 })
  for (const row of rows) {
    for (const key of new Set(row.objects)) {
      const tile = tiles.get(key)
      if (!tile) continue
      tile.rows.push(row.key)
      if (row.critical) tile.crit++
      else tile.warn++
      tile.tone = tile.crit ? 'crit' : 'warn'
    }
  }
  return [...tiles.values()].sort((a, b) => TONE_RANK[a.tone] - TONE_RANK[b.tone] || a.name.localeCompare(b.name))
}

export const rowsOfObject = <R extends Pick<QueueRow, 'objects'>>(rows: R[], object: string | null): R[] =>
  object ? rows.filter((row) => row.objects.includes(object)) : rows

// Серверы на карте у учетки без раздела "Серверы": только те, что она и так видит в строках доступных
// ей разделов (и в известных проблемах), - не весь парк по именам
export function visibleObjects(objects: MapObject[], rows: Pick<QueueRow, 'objects'>[], all: boolean): MapObject[] {
  if (all) return objects
  const seen = new Set(rows.flatMap((row) => row.objects))
  return objects.filter((o) => seen.has(o.key) || o.known)
}

// Раздел, где у объекта реально есть данные: раздел первой его строки (Docker, Kubernetes, бэкапы...)
export function objectArea(rows: Pick<QueueRow, 'objects' | 'area'>[], object: string): TallyTile | null {
  return rows.find((row) => row.objects.includes(object))?.area ?? null
}

// ---- инбокс
export type InboxView = 'all' | 'critical' | 'warnings' | `area:${TallyTile}` | `block:${string}`

export function inboxRows<R extends Pick<QueueRow, 'critical' | 'area'>>(rows: R[], view: InboxView): R[] {
  if (view === 'critical') return rows.filter((row) => row.critical)
  if (view === 'warnings') return rows.filter((row) => !row.critical)
  if (view.startsWith('area:')) return rows.filter((row) => `area:${row.area}` === view)
  if (view.startsWith('block:')) return []
  return rows
}

// критичные сверху, порядок внутри - как дала сборка данных
export const orderRows = <R extends Pick<QueueRow, 'critical'>>(rows: R[]): R[] =>
  rows.filter((row) => row.critical).concat(rows.filter((row) => !row.critical))

// Выбранная строка после обновления: та же по ключу; иначе та, в которую переехала проблема (одиночная
// стала группой и наоборот); иначе соседняя на том же месте. gone - проблемы больше нет, и ее убрал
// не сам пользователь: карточка держит снимок, а не подменяет его молча соседней
export function followFocus(
  rows: Pick<QueueRow, 'key' | 'ids'>[],
  prev: { key: string; index: number; ids: string[] } | null,
  expectedGone: (ids: string[]) => boolean = () => false,
): { index: number; moved: boolean; gone: boolean } {
  if (!rows.length) return { index: 0, moved: false, gone: !!prev && !expectedGone(prev.ids) }
  if (!prev) return { index: 0, moved: false, gone: false }
  const same = rows.findIndex((row) => row.key === prev.key)
  if (same >= 0) return { index: same, moved: false, gone: false }
  const moved = rows.findIndex((row) => (row.ids ?? [row.key]).some((id) => prev.ids.includes(id)))
  if (moved >= 0) return { index: moved, moved: true, gone: false }
  return { index: Math.min(prev.index, rows.length - 1), moved: false, gone: !expectedGone(prev.ids) }
}

export const moveIndex = (index: number, delta: number, length: number): number =>
  length ? Math.min(Math.max(index + delta, 0), length - 1) : 0

export function pruneSelection(selected: ReadonlySet<string>, rows: Pick<QueueRow, 'key'>[]): Set<string> {
  const live = new Set(rows.map((row) => row.key))
  return new Set([...selected].filter((key) => live.has(key)))
}

export type BulkPlan = {
  recheck: RecheckRef[]
  snooze: MuteTarget[] // на час, день, неделю: только ключи, которые понимают снуз
  forever: MuteTarget[] // насовсем: все ключи алертов сервера
  untilNew: MuteTarget[] // до нового: пункты "Требует действий"
  // сколько выбранных строк затронет каждое действие: кнопка показывает "N из M", а не делает вид
  rows: { recheck: number; snooze: number; forever: number; untilNew: number }
}

export function bulkPlan(rows: Pick<QueueRow, 'recheck' | 'mutes'>[]): BulkPlan {
  const refs = new Map<string, RecheckRef>()
  const snooze = new Map<string, MuteTarget>()
  const forever = new Map<string, MuteTarget>()
  const untilNew = new Map<string, MuteTarget>()
  const count = { recheck: 0, snooze: 0, forever: 0, untilNew: 0 }
  for (const row of rows) {
    for (const r of row.recheck) refs.set(`${r.object_type}:${r.object_id}:${r.kind}`, r)
    if (row.recheck.length) count.recheck++
    const alerts = row.mutes.filter((m) => m.mode === 'alert')
    const snoozable = alerts.filter((m) => m.snooze)
    const fresh = row.mutes.filter((m) => m.mode === 'new')
    for (const m of snoozable) snooze.set(`${m.server}|${m.key}`, m)
    for (const m of alerts) forever.set(`${m.server}|${m.key}`, m)
    for (const m of fresh) untilNew.set(`${m.server}|${m.key}`, m)
    if (snoozable.length) count.snooze++
    if (alerts.length) count.forever++
    if (fresh.length) count.untilNew++
  }
  return { recheck: [...refs.values()], snooze: [...snooze.values()], forever: [...forever.values()], untilNew: [...untilNew.values()], rows: count }
}

// Заглушки одного сервера - по очереди: бэкенд сохраняет alert_snoozes и alert_mutes сервера целиком,
// параллельные запросы затерли бы друг друга. Разные серверы - параллельно
export function byServer(targets: MuteTarget[]): MuteTarget[][] {
  const out = new Map<number, MuteTarget[]>()
  for (const m of targets) out.set(m.server, [...(out.get(m.server) ?? []), m])
  return [...out.values()]
}

export type InboxAction = 'down' | 'up' | 'toggle' | 'open' | 'recheck' | 'mute' | 'known'
type KeyTarget = { tagName?: string; type?: string; isContentEditable?: boolean } | null

// Поле, куда печатают: там j/k/x - буквы, а стрелки двигают курсор или выбор списка
export function isTextEntry(el: KeyTarget): boolean {
  if (!el?.tagName) return false
  if (el.isContentEditable) return true
  const tag = el.tagName.toUpperCase()
  if (tag === 'TEXTAREA' || tag === 'SELECT') return true
  if (tag !== 'INPUT') return false
  return !['checkbox', 'radio', 'button', 'submit', 'reset', 'range', 'color', 'file', 'image'].includes((el.type ?? 'text').toLowerCase())
}

export function inboxAction(
  e: { key: string; ctrlKey?: boolean; metaKey?: boolean; altKey?: boolean },
  // onRow - фокус на самой строке списка: Enter там открывает строку, как и без фокуса.
  // inList - фокус внутри списка инбокса: только там стрелки двигают курсор, а не прокручивают страницу.
  // modal - модалка или открытое меню ⚙: клавиши молчат
  ctx: { target: KeyTarget; modal: boolean; onRow?: boolean; inList?: boolean },
): InboxAction | null {
  if (ctx.modal || e.ctrlKey || e.metaKey || e.altKey || isTextEntry(ctx.target)) return null
  const tag = ctx.target?.tagName?.toUpperCase()
  // Enter на кнопке, ссылке или галке - сама кнопка, а не "открыть строку"
  if (e.key === 'Enter' && !ctx.onRow && (tag === 'BUTTON' || tag === 'A' || tag === 'SUMMARY' || tag === 'INPUT')) return null
  if ((e.key === 'ArrowDown' || e.key === 'ArrowUp') && !ctx.inList) return null
  switch (e.key) {
    case 'j': case 'ArrowDown': return 'down'
    case 'k': case 'ArrowUp': return 'up'
    case 'x': return 'toggle'
    case 'Enter': return 'open'
    case 'r': return 'recheck'
    case 'm': return 'mute'
    case 'e': return 'known'
    default: return null
  }
}
