// Каким по счету запросом прочитаны данные. Запрос, начатый после ответа на запись, эту запись точно
// видит, начатый раньше - может и не видеть. Порядок запросов одного окна не зависит ни от чьих часов
const REQ = Symbol('req')
let last = 0
export const nextReq = () => ++last

// api.ts помечает каждый ответ; у списка - каждую строку. Копия строки ({ ...s }) метку сохраняет
export function markRead<T>(body: T, req: number): T {
  for (const x of Array.isArray(body) ? body : [body])
    if (x && typeof x === 'object') (x as { [REQ]?: number })[REQ] = req
  return body
}
export const readReq = (x: object): number => (x as { [REQ]?: number })[REQ] ?? 0
