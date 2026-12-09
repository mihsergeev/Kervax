import type { AnsibleAccess } from './api'

type T = (s: string, p?: Record<string, string | number>) => string

// Строка "Права" в окне Ansible: что открывает токен и в какие группы он заводит серверы
export function ansibleRights(acc: Pick<AnsibleAccess, 'enroll' | 'enroll_groups'>, t: T): string {
  if (!acc.enroll) return t('только список нод')
  const groups = acc.enroll_groups ?? []
  return groups.length
    ? t('список нод и заведение серверов только в группы: {g}', { g: groups.join(', ') })
    : t('список нод и заведение серверов в любую группу')
}
