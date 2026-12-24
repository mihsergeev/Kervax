// Окно правки против данных, которые за это время поменяли в другом месте: отправляется только то,
// что человек изменил, а не вся форма, снятая при открытии

export const same = (a: unknown, b: unknown) => JSON.stringify(a) === JSON.stringify(b)

// поля формы, которые отличаются от записанных
export function changedFields<T extends object>(form: T, base: T): Partial<T> {
  const out: Partial<T> = {}
  for (const k of Object.keys(form) as (keyof T)[]) if (!same(form[k], base[k])) out[k] = form[k]
  return out
}

// форма после записи: поле, которое с отправки не трогали, берется из ответа, набранное позже остается
export function rebase<T extends object>(form: T, sent: T, fresh: T): T {
  return { ...fresh, ...changedFields(form, sent) }
}

// список (адреса, пути, заглушенное), который правили и здесь, и в другом месте: добавленное и
// убранное там сохраняется. mine - что в окне, base - с чего начинали, fresh - что записано сейчас
export function mergeList<T>(mine: T[], base: T[], fresh: T[], key: (x: T) => string = String): T[] {
  const was = new Map(base.map((x) => [key(x), x]))
  const now = new Map(fresh.map((x) => [key(x), x]))
  const out = mine.flatMap((x) => {
    const b = was.get(key(x))
    if (b === undefined || !same(x, b)) return [x] // добавили или поменяли здесь
    const f = now.get(key(x))
    return f === undefined ? [] : [f]
  })
  const have = new Set(mine.map(key))
  return [...out, ...fresh.filter((x) => !was.has(key(x)) && !have.has(key(x)))]
}

// форма, которая пишется целиком, поверх записанного сейчас: измененное здесь - отсюда, остальное -
// оттуда. lists - поля-списки и чем в них различаются строки: они сливаются
export function mergeForm<T extends object>(mine: T, base: T, fresh: T, lists: { [K in keyof T]?: (x: never) => string }): T {
  const out = rebase(mine, base, fresh)
  for (const k of Object.keys(lists) as (keyof T)[]) {
    const [m, b, f] = [mine[k], base[k], fresh[k]] as unknown[][]
    out[k] = mergeList(m, b, f, lists[k] as (x: unknown) => string) as T[keyof T]
  }
  return out
}

// Записанное значение рядом с живыми данными (опрос списка, отчет ноды). После записи живые данные
// еще какое-то время старые, и сравнивать с ними нельзя: своя же правка выглядела бы чужой, и
// следующая запись вернула бы убранное или потеряла добавленное. Поэтому после записи верим
// записанному (now), пока не придут данные, которые точно новее нее (wait). Судить по значению
// нельзя: добавили, убрали, а потом то же самое добавил другой - выглядит как старый отчет.
// Mark - откуда значение: req - каким запросом прочитано (readMark.ts), rep - когда панель приняла
// отчет ноды, мс; у строки БД его нет, и ей хватает запроса, начатого после записи. Запрос неизвестен -
// данные могут быть и старыми, и новыми: берется только то, чего до записи не было
export type Mark = { req?: number; rep?: number }
export type Known<T> = { now: T; hist: T[]; wait: Wait | null }
// ok - нода запись подтвердила, base - последний отчет, который видели после записи, first - первый после него,
// lost - на запрос не было ответа, и записано ли хоть что-то, покажет только отчет
type Wait = { req: number; ok?: boolean; lost?: boolean; base?: number; first?: number }
// Отчет новее записи - принятый не раньше чем через HOLD после первого, который точно пришел после
// нее: helper обновляет backup-config.json уже после ответа на команду, а cron - раз в минуту. Обе
// метки ставит панель (last_seen): часы ноды и браузера не участвуют. Раздел был закрыт, и first никто
// не видел: у подтвержденной записи base отстает от нее на один отчет, и хватает двух HOLD от base.
// Чего правило не ловит: другой за это время поставил ровно то, что здесь только что убрали, - это не
// отличить от старого отчета. А у строк БД между чтением перед записью и самой записью остаются доли
// секунды: закрыть их может только backend, записью разницы вместо всего списка
export const HOLD = 90_000
const newer = (w: Wait, rep: number) =>
  (w.first !== undefined && rep - w.first >= HOLD) || (!!w.ok && w.base !== undefined && rep - w.base >= 2 * HOLD)
export const knownOf = <T,>(live: T): Known<T> => ({ now: live, hist: [], wait: null })
export function knownStep<T>(k: Known<T>, live: T, mark: Mark, spec: LiveSpec<T>): Known<T> {
  const w = k.wait
  if (!w) return spec.norm(live) === spec.norm(k.now) ? k : knownOf(live)
  const { req, rep } = mark
  if (req !== undefined && req < w.req) return k
  if (rep === undefined ? req !== undefined : newer(w, rep)) return knownOf(live)
  const wait = rep === undefined ? w
    : w.base === undefined ? { ...w, base: rep } : w.first === undefined && rep !== w.base ? { ...w, first: rep } : w
  const now = (spec.heard ?? heardValue(spec.norm))(k.now, k.hist, live)
  const same = spec.norm(now) === spec.norm(k.now)
  return same && wait === w ? k : { ...k, wait, now: same ? k.now : now }
}
// req - номер, выданный после ответа на запись (nextReq)
export const knownSaved = <T,>(k: Known<T>, written: T, req: number, ok = true): Known<T> =>
  ({ now: written, hist: [...k.hist, k.now], wait: { req, ok } })

// Отчет, про который неизвестно, до записи он снят или после. hist - что было до последней записи:
// свое старое в нем ничего не значит, а чего там не было никогда - чужая правка, она ложится поверх
// записанного и своего не отменяет
const heardValue = <T,>(norm: (x: T) => string) => (now: T, hist: T[], fresh: T): T =>
  hist.some((x) => norm(x) === norm(fresh)) ? now : fresh
export function heardList(now: string[], hist: string[][], fresh: string[]): string[] {
  const all = [...hist, now]
  return [
    ...now.filter((x) => fresh.includes(x) || !all.every((h) => h.includes(x))),
    ...fresh.filter((x) => !all.some((h) => h.includes(x))),
  ]
}

// Поле, которое правят рядом с живыми данными: пока его не трогали, видно нынешнее значение, а
// тронутое сравнивается с нынешним, а не с тем, что было на открытии. from - с чего начали правку.
// norm - чем живые значения отличаются, shown - что из значения сейчас правят (по умолчанию все),
// merge - как у списка сложить свою правку с чужой, heard - как принять отчет, снятый неизвестно
// когда (по умолчанию - целиком, если такого значения до записи не было)
export type Live<T> = { v: T; from: T; known: Known<T> }
export type LiveSpec<T> = {
  norm: (x: T) => string
  shown?: (x: T) => string
  merge?: (mine: T, base: T, fresh: T) => T
  heard?: (now: T, hist: T[], fresh: T) => T
}
export const liveOf = <T,>(live: T): Live<T> => ({ v: live, from: live, known: knownOf(live) })
// что уйдет на запись. fresh - что записано сейчас
export const liveOut = <T,>(s: Live<T>, spec: LiveSpec<T>, fresh: T = s.known.now): T =>
  spec.merge ? spec.merge(s.v, s.from, fresh) : s.v
export function liveDirty<T>(s: Live<T>, spec: LiveSpec<T>): boolean {
  const shown = spec.shown ?? spec.norm
  return shown(liveOut(s, spec)) !== shown(s.known.now)
}
export function liveStep<T>(s: Live<T>, live: T, mark: Mark, spec: LiveSpec<T>): Live<T> {
  const known = knownStep(s.known, live, mark, spec)
  return known === s.known ? s : liveAt(s, known, spec)
}
export function liveAt<T>(s: Live<T>, known: Known<T>, spec: LiveSpec<T>): Live<T> {
  const next = { ...s, known }
  // правки нет (или она уже записана) - значение берется нынешнее
  return liveDirty(s, spec) && liveDirty(next, spec) ? next : { v: known.now, from: known.now, known }
}
// записано written, а в поле при отправке было sent: набранное, пока шла запись, остается
export function liveSaved<T>(s: Live<T>, sent: T, written: T, req: number, spec: LiveSpec<T>): Live<T> {
  const shown = spec.shown ?? spec.norm
  const v = shown(s.v) === shown(sent) ? written : spec.merge ? spec.merge(s.v, sent, written) : s.v
  return { v, from: written, known: knownSaved(s.known, written, req) }
}

// Правка поверх данных, которые окно само перечитывает: was - какими они были при первой правке.
// Перечитали посреди правки (разблокировали адрес, сделали бэкап) - база прежняя, иначе чужое
// изменение выглядело бы своим
export type Edited<T> = { v: T; was: T }
export const edit = <T,>(d: Edited<T> | null, v: T, now: T): Edited<T> => ({ v, was: d ? d.was : now })

// имена без учета регистра и порядка (службы Windows)
export const NAMES: LiveSpec<string[]> = {
  norm: (x) => x.map((n) => n.toLowerCase()).sort().join('\n'),
  merge: (m, b, f) => mergeList(m, b, f, (n) => n.toLowerCase()),
}
