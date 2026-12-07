import type { DupPause } from './api'
import type { Lang } from './i18n'

type TFn = (s: string, v?: Record<string, string | number>) => string

// Пауза копий алертов в основной чат: "до 21:30", "до 09:00 30.10" по поясу панели или "пока не
// включите". Сегодняшний день считается в том же поясе, что и день конца паузы: иначе ночью у
// человека в другом поясе "сегодня" и "завтра" путались. Формат - по языку интерфейса.
export function untilText(p: DupPause, tz: string, lang: Lang, t: TFn, now: Date = new Date()): string {
  if (!p.until) return t('пока не включите')
  const locale = lang === 'en' ? 'en-GB' : 'ru-RU'
  const fmt = (d: Date, o: Intl.DateTimeFormatOptions) => {
    try {
      return d.toLocaleString(locale, { ...o, timeZone: tz || undefined })
    } catch {
      // пояс панели браузеру не известен: оба дня - в поясе браузера
      return d.toLocaleString(locale, o)
    }
  }
  const end = new Date(p.until)
  const hm = fmt(end, { hour: '2-digit', minute: '2-digit' })
  const day = fmt(end, { day: '2-digit', month: '2-digit' })
  const today = fmt(now, { day: '2-digit', month: '2-digit' })
  return t('до {time}', { time: day === today ? hm : `${hm} ${day}` })
}
