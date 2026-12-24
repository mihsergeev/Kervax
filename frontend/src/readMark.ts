// Каким по счету запросом прочитаны данные. Запрос, начатый после ответа на запись, эту запись точно
// видит, начатый раньше - может и не видеть. Порядок запросов одного окна не зависит ни от чьих часов
const REQ = Symbol('req')
let last = 0
export const nextReq = () => ++last

type Marked = { [REQ]?: number }
const put = (x: unknown, req: number) => {
  for (const row of Array.isArray(x) ? x : [x]) if (row && typeof row === 'object') (row as Marked)[REQ] = req
}
// api.ts помечает каждый ответ: у списка - каждую строку, у объекта - его самого и то, что лежит в его
// полях, строки списков тоже (мониторы приходят как {checks: [...]}). Копия строки ({ ...s }) метку
// сохраняет
export function markRead<T>(body: T, req: number): T {
  put(body, req)
  if (body && typeof body === 'object' && !Array.isArray(body)) for (const x of Object.values(body)) put(x, req)
  return body
}
// undefined - метки нет: когда прочитано, неизвестно
export const readReq = (x: object): number | undefined => (x as Marked)[REQ]
