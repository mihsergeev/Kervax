import type { Role } from './api'
import { changedFields } from './formDiff'

export type AccessDraft = { id: number; role: Role; sections: string[]; server_groups: string[]; site_groups: string[]; can_read_logs: boolean }

// Что уходит при правке доступа учетки. Роль - только если меняли саму роль: вместе с галкой логов
// или разделами ушла бы роль, снятая при открытии, и вернула бы ту, что за это время сменили в
// другом месте. Галка логов есть только у просмотра, у другой роли backend снимает ее сам
export function accessPatch(d: AccessDraft, was: AccessDraft): Partial<Omit<AccessDraft, 'id'>> {
  const out = changedFields(d, was)
  delete out.id
  if (d.role !== 'viewer') delete out.can_read_logs
  return out
}
