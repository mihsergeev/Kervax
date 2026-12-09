import type { AnsibleAccess } from './api'

type T = (s: string, p?: Record<string, string | number>) => string
type Acc = Pick<AnsibleAccess, 'enroll' | 'enroll_groups' | 'enroll_broken'>

// Строка "Права" в окне Ansible: что открывает токен и в какие группы он заводит серверы
export function ansibleRights(acc: Acc, t: T): string {
  if (!acc.enroll) return t('только список нод')
  if (acc.enroll_broken) return t('список нод; заводить серверы не может: запись токена повреждена, перевыпустите токен')
  const groups = acc.enroll_groups ?? []
  return groups.length
    ? t('список нод и заведение серверов только в группы: {g}', { g: groups.join(', ') })
    : t('список нод и заведение серверов в любую группу')
}

// Галку "может заводить серверы" включили при перевыпуске: группы текущего токена отмечаются
// заранее, иначе новый токен молча заводил бы серверы в любую группу
export function groupsOnEnroll(acc: Acc | null, picked: string[]): string[] {
  return acc?.enroll && picked.length === 0 ? (acc.enroll_groups ?? []) : picked
}

// Вопрос перед выпуском: что новый токен теряет по сравнению с текущим
export function reissueQuestion(acc: Acc | null, enroll: boolean, groups: string[], t: T): string {
  if (acc?.enroll && !enroll)
    return t('Выпустить новый токен? Старый сразу перестанет работать. Галка "может заводить серверы" не стоит: у нового токена этого права не будет.')
  if (acc?.enroll && (acc.enroll_groups?.length ?? 0) > 0 && enroll && groups.length === 0)
    return t('Выпустить новый токен? Старый сразу перестанет работать. Группы не отмечены: новый токен будет заводить серверы в любую группу, ограничение текущего токена снимется.')
  return t('Выпустить новый токен? Старый сразу перестанет работать.')
}
