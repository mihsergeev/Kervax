// Строка "Права" в окне Ansible: гоняет backend/tests/test_ansible_front.py (сборка rolldown + node,
// язык в хранилище - en). Печатает JSON: строки по-русски (как в словаре) и переводом
import { ansibleRights } from '../src/ansibleRights'
import { tr } from '../src/i18n'

const ru = (s: string, p?: Record<string, string | number>) => s.replace(/\{(\w+)\}/g, (_, k: string) => String(p?.[k] ?? ''))
const cases = {
  read: { enroll: false, enroll_groups: [] },
  // запись токена до ограничения: поля нет
  any: { enroll: true },
  anyEmpty: { enroll: true, enroll_groups: [] },
  groups: { enroll: true, enroll_groups: ['lab', 'prod'] },
}
console.log(JSON.stringify({
  ru: Object.fromEntries(Object.entries(cases).map(([k, v]) => [k, ansibleRights(v, ru)])),
  en: Object.fromEntries(Object.entries(cases).map(([k, v]) => [k, ansibleRights(v, tr)])),
}))
