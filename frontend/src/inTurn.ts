// Запросы к одному серверу строго по очереди: следующий уходит после ответа на предыдущий, иначе
// задержавшийся первый ставит команды ноде в обратном порядке. Упавший очередь не держит
const last = new Map<number, Promise<unknown>>()
export function inTurn<T>(id: number, send: () => Promise<T>): Promise<T> {
  const now = (last.get(id) ?? Promise.resolve()).then(send)
  const done = now.then(() => undefined, () => undefined)
  last.set(id, done)
  return now
}
