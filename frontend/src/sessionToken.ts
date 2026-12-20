export const TOKEN_KEY = 'kervax_token'

// Хранилище браузер может запретить (политика сайта, режим без cookies): тогда само обращение к
// localStorage бросает SecurityError, и модуль падал при загрузке - белый экран. В этом случае
// токен живет только в памяти вкладки (как язык и тема), undefined - хранилища нет
function storedToken(): string | null | undefined {
  try {
    return localStorage.getItem(TOKEN_KEY)
  } catch {
    return undefined
  }
}

// Запросы уже открытого экрана не должны незаметно получить права другой учетки
// между изменением localStorage в соседней вкладке и обработкой события storage.
let activeToken = storedToken() ?? null

export function getToken(): string | null {
  return activeToken
}

export function setToken(token: string | null): void {
  try {
    if (token) localStorage.setItem(TOKEN_KEY, token)
    else localStorage.removeItem(TOKEN_KEY)
  } catch {
    // хранилища нет: вход только до закрытия вкладки
  }
  activeToken = token
}

export function isCurrentSession(token: string | null): boolean {
  const stored = storedToken()
  return token === activeToken && (stored === undefined || token === stored)
}
