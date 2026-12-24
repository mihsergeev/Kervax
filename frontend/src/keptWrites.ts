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
const kept = new Map<string, { known: Known<unknown>; at: number }>()
let owner: string | null = null
const own = () => {
  if (owner !== getToken()) {
    kept.clear()
    owner = getToken()
  }
  return kept
}

export function keptWrite<T>(key: string): Known<T> | null {
  const x = own().get(key)
  if (x && Date.now() - x.at < KEEP) return x.known as Known<T>
  kept.delete(key)
  return null
}
export function keepWrite<T>(key: string, known: Known<T>): void {
  const was = own().get(key)
  // срок идет от записи, а не от последнего показа
  if (known.wait) kept.set(key, { known, at: was && was.known.wait?.req === known.wait.req ? was.at : Date.now() })
  else kept.delete(key)
}

// Память меняют и мимо открытого поля (итог команды, отправленной до ухода из раздела; мастер
// настройки, который закрыли): оно узнает об этом тут. by - чья запись, себе не говорим
type Hear<T> = (known: Known<T>) => void
const ears = new Map<Hear<never>, string>()
export function onWrite<T>(key: string, hear: Hear<T>): () => void {
  ears.set(hear, key)
  return () => void ears.delete(hear)
}
export function tellWrite<T>(key: string, known: Known<T>, by?: Hear<T>): void {
  keepWrite(key, known)
  for (const [hear, k] of ears) if (k === key && hear !== by) (hear as Hear<T>)(known)
}

// Команда в очереди ноды, итога еще нет, а ждать его некому: считаем записанной. done - нода
// подтвердила, undo - отказала: возвращается то, что было до этой команды, вместе с памятью о прошлой
// записи. Записали поверх уже следующее - итог этой ничего не меняет
export type Sent = { done: () => void; undo: () => void }
export function sendWrite<T>(key: string, now: Known<T>, written: T): Sent {
  const token = getToken()
  const was = keptWrite<T>(key) ?? now
  const req = nextReq()
  const sent = knownSaved(was, written, req, false)
  tellWrite(key, sent)
  return {
    done: () => {
      const cur = keptWrite<T>(key)
      if (token !== getToken() || (cur && cur.wait?.req !== req)) return
      tellWrite(key, { ...(cur ?? sent), wait: { req: nextReq(), ok: true } })
    },
    undo: () => {
      if (token === getToken() && keptWrite<T>(key)?.wait?.req === req) tellWrite(key, was)
    },
  }
}
// last_seen ноды, прочитанный сразу после подтвержденной записи: отсчет до нового отчета идет от него и
// при закрытом разделе
export function seenWrite(key: string, rep: number): void {
  const x = keptWrite<never>(key)
  if (x?.wait?.ok && x.wait.base === undefined) tellWrite(key, { ...x, wait: { ...x.wait, base: rep } })
}
