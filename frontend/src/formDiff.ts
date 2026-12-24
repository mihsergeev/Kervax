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

// Поле, которое правят рядом с живыми данными: пока его не трогали, видно нынешнее значение, а
// тронутое сравнивается с нынешним, а не с тем, что было на открытии. from - с чего начали правку
export type Live<T> = { v: T; from: T; base: string; seen: string }
export const liveOf = <T,>(live: T, norm: (x: T) => string): Live<T> => ({ v: live, from: live, base: norm(live), seen: norm(live) })
export function liveStep<T>(s: Live<T>, live: T, norm: (x: T) => string): Live<T> {
  const k = norm(live)
  if (k === s.seen) return s
  return norm(s.v) === s.base ? liveOf(live, norm) : { ...s, base: k, seen: k }
}
// записано: до следующего отчета ноды прежнее значение - уже не "несохраненное"
export const liveSaved = <T,>(s: Live<T>, norm: (x: T) => string): Live<T> => ({ ...s, from: s.v, base: norm(s.v) })
