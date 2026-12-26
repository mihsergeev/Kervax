// Отказ /me: что видно на экране и что со входом. Гоняет backend/tests/test_account_load_front.py
import { accountView, loadAccount, signOut } from '../src/accountLoad'
import { ApiError, type UserOut } from '../src/api'

const user = { username: 'admin' } as UserOut
type Answer = UserOut | Error | (() => Promise<UserOut>)

// состояние - как в App.tsx: токен, authed, down
const run = async (answers: Answer[], { open = false, imp = false } = {}) => {
  const s = { token: 'a' as string | null, authed: open ? true : (null as boolean | null), down: null as { text: string } | null, self: 0 }
  const seen: string[] = []
  for (const a of answers) {
    const token = s.token
    await loadAccount({
      me: () => (typeof a === 'function' ? a() : a instanceof Error ? Promise.reject(a) : Promise.resolve(a)),
      stale: () => s.token !== token,
      impersonating: () => imp,
      onUser: () => { s.down = null; s.authed = true },
      onDown: (text) => { s.down = { text }; s.authed = s.authed || null },
      onSelf: () => { s.self++ },
      onOut: () => { s.token = null; s.authed = false },
    })
    seen.push(accountView(s.authed, s.down))
  }
  return { seen, token: s.token, text: s.down?.text ?? '', self: s.self }
}
const err = (status: number) => new ApiError(`HTTP ${status}`, status)

// ответ пришел, когда из панели уже вышли
const late = async (fail: boolean) => {
  let token: string | null = 'a'
  const calls: string[] = []
  await loadAccount({
    me: async () => { token = null; if (fail) throw err(502); return user },
    stale: () => token !== 'a', impersonating: () => false,
    onUser: () => calls.push('user'), onDown: () => calls.push('down'), onSelf: () => calls.push('self'), onOut: () => calls.push('out'),
  })
  return calls
}

// выход: чем ответил /logout и сказано ли, что вход на сервере остался
const out = async (answer: Error | null, stale = false) => {
  const calls: boolean[] = []
  await signOut({ revoke: async () => { if (answer) throw answer }, stale: () => stale, onOut: (revoked) => calls.push(revoked) })
  return calls
}

console.log(JSON.stringify({
  out: { ok: await out(null), e401: await out(err(401)), e502: await out(err(502)), net: await out(new ApiError('Нет связи с панелью', 0)),
    timeout: await out(new DOMException('timed out', 'TimeoutError')), stale: await out(err(502), true) },
  e401: await run([err(401)]), e403: await run([err(403)]), e502: await run([err(502)]),
  net: await run([new ApiError('Нет связи с панелью', 0)]), timeout: await run([new DOMException('timed out', 'TimeoutError')]),
  back: await run([err(502), err(502), user]), then401: await run([err(502), err(401)]),
  open: await run([user, err(502), err(403), user]), openOut: await run([err(401)], { open: true }),
  self: await run([err(401)], { imp: true }), selfDown: await run([err(502)], { imp: true }),
  late: [await late(false), await late(true)], start: accountView(null, null),
}))
