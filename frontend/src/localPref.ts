// Выбор интерфейса в localStorage (группировка списков и т.п.). Браузер может запретить хранилище
// (политика сайта, режим без cookies): тогда бросает уже само обращение к localStorage, и страница
// падала в ErrorBoundary. Здесь чтение без хранилища - null, запись - тихий отказ: выбор живет
// до перезагрузки вкладки

export function readPref(key: string): string | null {
  try {
    return localStorage.getItem(key)
  } catch {
    return null
  }
}

export function savePref(key: string, value: string): void {
  try {
    localStorage.setItem(key, value)
  } catch {
    // хранилища нет: только в памяти
  }
}
