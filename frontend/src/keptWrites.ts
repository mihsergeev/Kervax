import { knownSaved, type Known } from './formDiff'
import { nextReq } from './readMark'
import { getToken } from './sessionToken'

// Записанное, которого в отчете ноды еще нет (formDiff.ts Known с wait), - вне раздела и окна: ушли в
// другой раздел или закрыли окно и вернулись до отчета, и без этой памяти следующая запись снова шла
// от старого отчета и теряла предыдущую. Ключ - сервер и что записали. Снимается, когда отчету уже
// можно верить (wait снят). Нода молчит - отчета нет, и память держится, но не дольше KEEP.
// Другая учетка чужих записей не видит: сменился токен - память пуста. Перезагрузка страницы ее тоже
// стирает: вопрос перед записью показывает весь список, который уйдет
export const KEEP = 24 * 3600_000
// chain - записи по порядку, нынешнее состояние последнее. Нода подтвердила или отказала - запись меняется
// или вынимается на своем месте: под ней может лежать другая, у которой итога еще нет
type Entry = { chain: Known<unknown>[]; at: number }
const kept = new Map<string, Entry>()
const newest = new Map<string, number>() // последняя запись ключа, даже если ее уже забыли
let owner: string | null = null
const entryOf = (key: string): Entry | undefined => {
  if (owner !== getToken()) {
    kept.clear()
    newest.clear()
    owner = getToken()
  }
  const x = kept.get(key)
  if (!x || Date.now() - x.at < KEEP) return x
  kept.delete(key)
}
const top = (x: Entry) => x.chain[x.chain.length - 1]
const place = (x: Entry | undefined, req?: number) => (x && req !== undefined ? x.chain.findIndex((k) => k.wait?.req === req) : -1)

export function keptWrite<T>(key: string): Known<T> | null {
  const x = entryOf(key)
  return x ? (top(x) as Known<T>) : null
}
// Открытое поле приняло отчет: known - что стало, was - какую запись оно ждало до этого. Ждать нечего -
// память больше не нужна. Срок идет от записи, а не от показа
export function stepWrite<T>(key: string, known: Known<T>, was?: number): void {
  const x = entryOf(key)
  if (!x) return
  const i = place(x, known.wait ? known.wait.req : was)
  if (known.wait) {
    if (i >= 0) x.chain[i] = known
  } else if (i >= 0 && i === x.chain.length - 1) kept.delete(key)
}

// Память меняют и мимо открытого поля (итог команды, отправленной до ухода из раздела; мастер
// настройки, который закрыли): оно узнает об этом тут. by - чья запись, себе не говорим
type Hear<T> = (known: Known<T>) => void
const ears = new Map<Hear<never>, string>()
export function onWrite<T>(key: string, hear: Hear<T>): () => void {
  ears.set(hear, key)
  return () => void ears.delete(hear)
}
function tell<T>(key: string, known: Known<T>, by?: Hear<T>): void {
  for (const [hear, k] of ears) if (k === key && hear !== by) (hear as Hear<T>)(known)
}
function put<T>(key: string, chain: Known<T>[], by?: Hear<T>): void {
  entryOf(key) // память другой учетки - прочь
  const known = chain[chain.length - 1]
  if (known.wait) newest.set(key, known.wait.req)
  kept.set(key, { chain, at: Date.now() })
  tell(key, known, by)
}

// запись, которую нода подтвердила: все, что было до нее, уже не важно
export function keepWrite<T>(key: string, now: Known<T>, written: T, req: number, by?: Hear<T>): void {
  put(key, [knownSaved(keptWrite<T>(key) ?? now, written, req)], by)
}

// Команда в очереди ноды, итога еще нет, а ждать его некому: считаем записанной. done - нода
// подтвердила, undo - отказала: остается то, что было бы без этой записи, lost - панель не ответила, и
// ушла ли команда, неизвестно
export type Sent = { done: () => void; undo: () => void; lost: () => void }
export function sendWrite<T>(key: string, now: Known<T>, written: T): Sent {
  const token = getToken()
  const chain = (entryOf(key)?.chain ?? [now]) as Known<T>[]
  const req = nextReq()
  const sent = knownSaved(chain[chain.length - 1], written, req, false)
  put(key, [...chain, sent])
  return {
    done: () => {
      if (token !== getToken()) return
      const x = entryOf(key)
      const i = place(x, req)
      // забыли раньше времени (отчет выглядел новым), а нода записала только сейчас
      if (!x) {
        if (newest.get(key) === req) put(key, [{ ...sent, wait: { req: nextReq(), ok: true } }])
        return
      }
      if (i < 0) return
      const ok = { ...x.chain[i], wait: { req: nextReq(), ok: true } } as Known<T>
      if (i === x.chain.length - 1) put(key, [ok])
      else x.chain.splice(0, i + 1, ok)
    },
    undo: () => {
      const x = token === getToken() ? entryOf(key) : undefined
      const i = place(x, req)
      if (!x || i < 0) return
      const last = i === x.chain.length - 1
      x.chain.splice(i, 1)
      if (!last) return
      const known = top(x)
      // осталось только то, с чего начинали, и ждать нечего
      if (x.chain.length === 1 && !known.wait) kept.delete(key)
      tell(key, known)
    },
    lost: () => {
      const x = token === getToken() ? entryOf(key) : undefined
      const i = place(x, req)
      if (!x || i < 0) return
      x.chain[i] = { ...x.chain[i], wait: { ...x.chain[i].wait, req, lost: true } }
      if (i === x.chain.length - 1) tell(key, top(x))
    },
  }
}
// last_seen ноды, прочитанный сразу после подтвержденной записи: отсчет до нового отчета идет от него и
// при закрытом разделе
export function seenWrite(key: string, rep: number): void {
  const x = entryOf(key)
  if (!x) return
  const known = top(x)
  if (!known.wait?.ok || known.wait.base !== undefined) return
  x.chain[x.chain.length - 1] = { ...known, wait: { ...known.wait, base: rep } }
  tell(key, top(x))
}
