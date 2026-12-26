import type { AlertConfig, AlertRoute, AlertRoutes, Escalation } from './api'
import { changedFields, rebase, same } from './formDiff'

// то, что правится в окне алертов и уходит в PUT /alerts
export type AlertForm = Pick<AlertConfig, 'telegram_token' | 'telegram_chat' | 'telegram_api' | 'webhook'
  | 'flood_threshold' | 'muted' | 'tg_buttons' | 'tz' | 'escalation' | 'routes'>
export type AlertPatch = Partial<AlertForm> & { escalation_was?: Escalation; routes_was?: AlertRoutes }

// Уходит только измененное. Маршруты и эскалация - словари, и вместе с ними идет то, что окно видело
// при открытии: backend кладет правку поверх записанного сейчас, и чужой чат группы не пропадает
export function alertPatch(f: AlertForm, base: AlertForm): AlertPatch {
  const out: AlertPatch = changedFields(f, base)
  if (out.escalation) out.escalation_was = base.escalation
  if (out.routes) out.routes_was = base.routes
  return out
}

// Форма и ее база после записи. sent - что ушло, fresh - что записано. Маршруты, которые правили, пока
// шел запрос, остаются на прежней базе: с новой чужой чат, которого в форме нет, выглядел бы убранным здесь
export function afterSave(f: AlertForm, sent: AlertForm, fresh: AlertForm): { f: AlertForm; base: AlertForm } {
  const base = { ...fresh }
  if (!same(f.escalation, sent.escalation)) base.escalation = sent.escalation
  if (!same(f.routes, sent.routes)) base.routes = sent.routes
  return { f: rebase(f, sent, fresh), base }
}

// чат, который проверяют, за это время убрали в другом месте: слать в него уже нечего
export const chatStays = (chat: string, fresh: AlertRoutes): boolean =>
  fresh.chats.some((c) => c.chat.trim() === chat.trim())

// Проверка чата группы по записанному сейчас: fresh - сохранение правок или, без правок, свежие настройки.
// Убранному в другом месте ничего не шлем: stays=false
export async function checkChat<R>(chat: string, fresh: () => Promise<{ c: { routes: AlertRoutes }; gone: string }>,
  send: (chat: string) => Promise<R>): Promise<{ gone: string; stays: false } | { gone: string; stays: true; res: R }> {
  const { c, gone } = await fresh()
  return chatStays(chat, c.routes) ? { gone, stays: true, res: await send(chat) } : { gone, stays: false }
}

// чаты, которые правили здесь, а в другом месте за это время убрали: правка не записана
export function goneRoutes(sent: AlertRoutes, base: AlertRoutes, fresh: AlertRoutes): AlertRoute[] {
  return sent.chats.filter((c) => {
    const was = base.chats.find((b) => b.chat === c.chat)
    return !!was && !same(was, c) && !chatStays(c.chat, fresh)
  })
}
