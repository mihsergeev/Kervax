import type { UserOut } from './api'

// Загрузка своей учетки (/me) и что делать с отказом. Вход заканчивает только 401. 403, 502 на обновлении
// панели, обрыв сети - не выход: открытая страница остается, а если ее еще нет, показываем причину и
// спрашиваем снова. Ответ на прежний токен (вышли или вошли заново, пока он шел) не значит ничего
export type AccountHooks = {
  me: () => Promise<UserOut>
  stale: () => boolean
  impersonating: () => boolean
  onUser: (u: UserOut) => void
  onDown: (text: string) => void
  onSelf: () => void // вход под чужой учеткой истек или закрыт в другой вкладке: обратно к себе
  onOut: () => void
}

export async function loadAccount(h: AccountHooks): Promise<void> {
  let u: UserOut
  try {
    u = await h.me()
  } catch (e) {
    if (h.stale()) return
    if ((e as { status?: unknown } | null)?.status !== 401) return h.onDown(e instanceof Error ? e.message : String(e))
    return h.impersonating() ? h.onSelf() : h.onOut()
  }
  if (!h.stale()) h.onUser(u)
}

// Выход: сначала панель отзывает вход, потом его забывает это устройство. Панель не ответила (502, обрыв) -
// здесь выходим все равно, но на сервере вход остался: revoked=false. 401 - он и так уже не действует
export async function signOut(h: { revoke: () => Promise<unknown>; stale: () => boolean; onOut: (revoked: boolean) => void }): Promise<void> {
  let revoked = true
  try {
    await h.revoke()
  } catch (e) {
    revoked = (e as { status?: unknown } | null)?.status === 401
  }
  if (!h.stale()) h.onOut(revoked)
}

// authed: null - еще не знаем, true - открыта страница, false - форма входа
export type AccountView = 'page' | 'login' | 'down' | 'loading'
export function accountView(authed: boolean | null, down: { text: string } | null): AccountView {
  if (authed !== null) return authed ? 'page' : 'login'
  return down === null ? 'loading' : 'down'
}
