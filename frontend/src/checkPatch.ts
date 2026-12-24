import type { CheckForm } from './api'
import { changedFields, mergeList, same } from './formDiff'

// Что уходит при правке монитора: только измененное против формы на открытии (или последней
// записанной), чтобы не вернуть старые интервал, группу и пороги, которые поменяли в другом месте.
// Связанные поля уходят вместе: по отдельности они складывались бы в монитор, которого никто не
// задавал (чужой тип со своим адресом, проверка изнутри и из локаций сразу, чужой логин со своим
// паролем), а backend смотрит на них разом (_dns_defaults, _one_probe_source, _parent_check)
const LINKED: (keyof CheckForm)[][] = [
  ['type', 'target', 'port', 'dns_type', 'dns_server'], // что спрашиваем
  ['probe_local', 'check_locations', 'location_ids'], // откуда
  ['method', 'keyword_up', 'keyword_down'], // слово ищут в ответе на этот метод
  ['auth_method', 'auth_user', 'auth_pass'],
  ['dns_expect', 'dns_match'],
  ['push_period', 'push_grace'],
  ['parent_mode', 'parent_server_id'],
]

// now - настройки, какими они записаны сейчас (useKnown): заглушенное за это время в другом месте не пропадает
export function checkPatch(form: CheckForm, was: CheckForm, now: Pick<CheckForm, 'alert_mutes'>): Partial<CheckForm> {
  const out = changedFields(form, was)
  for (const group of LINKED)
    if (group.some((k) => k in out)) for (const k of group) if (k in form) Object.assign(out, { [k]: form[k] })
  if (!same(form.alert_mutes, was.alert_mutes))
    out.alert_mutes = mergeList(form.alert_mutes ?? [], was.alert_mutes ?? [], now.alert_mutes ?? [])
  return out
}
