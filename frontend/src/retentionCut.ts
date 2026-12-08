// Какие сроки хранения правка уменьшает. now(id) - текущий срок из overview; undefined - панель его
// не сообщила: новый срок может оказаться меньше, поэтому о такой группе тоже спрашиваем.
export type RetentionId = 'srv' | 'chk'
export type RetentionCut = { id: RetentionId; from: number | null; to: number }

export function retentionCuts(want: Record<RetentionId, number>, now: (id: RetentionId) => number | undefined): RetentionCut[] {
  return (['srv', 'chk'] as const).flatMap((id) => {
    const d = now(id)
    return d == null || want[id] < d ? [{ id, from: d ?? null, to: want[id] }] : []
  })
}
