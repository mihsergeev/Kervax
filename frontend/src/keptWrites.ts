import type { Known } from './formDiff'
import { getToken } from './sessionToken'

// Записанное, которого в отчете ноды еще нет (formDiff.ts Known с wait), - вне раздела и окна: ушли в
// другой раздел или закрыли окно и вернулись до отчета, и без этой памяти следующая запись снова шла
// от старого отчета и теряла предыдущую. Ключ - сервер и что записали. Снимается, когда отчету уже
// можно верить (wait снят), а у замолчавшей ноды - через KEEP. Время тут одного браузера.
// Другая учетка чужих записей не видит: сменился токен - память пуста. Перезагрузка страницы ее тоже
// стирает: вопрос перед записью показывает весь список, который уйдет
export const KEEP = 10 * 60_000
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
  if (!known.wait) return forgetWrite(key)
  const was = own().get(key)
  // срок идет от записи, а не от последнего показа
  kept.set(key, { known, at: was && was.known.wait?.req === known.wait.req ? was.at : Date.now() })
}
export const forgetWrite = (key: string): void => void own().delete(key)
