import { getServer, updateServer, type Server } from './api'
import { inTurn } from './inTurn'

// Порог одной очереди. Записывается словарь всех порогов, поэтому он берется с сервера прямо перед
// записью: в последнем опросе может не быть порога, который только что задали в другом месте.
// Две быстрые правки идут по очереди, иначе вторая прочла бы словарь без первой
export const saveQueueOver = (id: number, key: string, depth: number, api: {
  get: (id: number) => Promise<Pick<Server, 'queue_alert_over'>>
  put: (id: number, body: { queue_alert_over: Record<string, number> }) => Promise<unknown>
} = { get: getServer, put: updateServer }): Promise<unknown> =>
  inTurn(id, async () => {
    const now = (await api.get(id)).queue_alert_over ?? {}
    return api.put(id, { queue_alert_over: { ...now, [key]: depth } })
  })
