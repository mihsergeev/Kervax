// Запросы к одному серверу строго по очереди: следующий уходит после ответа на предыдущий, иначе
// задержавшийся первый ставит команды ноде в обратном порядке. Упавший очередь не держит
// Пока есть неотправленное, вкладка перед закрытием спрашивает: иначе следующая команда не уйдет
let waiting = 0
const ask = (e: Event) => e.preventDefault()
export function holdTab(): () => void {
  if (waiting++ === 0) window.addEventListener('beforeunload', ask)
  let held = true
  return () => {
    if (held && --waiting === 0) window.removeEventListener('beforeunload', ask)
    held = false
  }
}

const last = new Map<number, Promise<unknown>>()
export function inTurn<T>(id: number, send: () => Promise<T>): Promise<T> {
  const now = (last.get(id) ?? Promise.resolve()).then(send)
  const done = now.then(() => undefined, () => undefined).then(holdTab())
  last.set(id, done)
  return now
}
