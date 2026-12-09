// Строка "Права" в окне Ansible: гоняет backend/tests/test_ansible_front.py (сборка rolldown + node,
// язык в хранилище - en). Печатает JSON: строки по-русски (как в словаре) и переводом
import { ansibleRights, groupsOnEnroll, reissueQuestion } from '../src/ansibleRights'
import { tr } from '../src/i18n'

const ru = (s: string, p?: Record<string, string | number>) => s.replace(/\{(\w+)\}/g, (_, k: string) => String(p?.[k] ?? ''))
const cases = {
  read: { enroll: false, enroll_groups: [] },
  // запись токена до ограничения: поля нет
  any: { enroll: true },
  anyEmpty: { enroll: true, enroll_groups: [] },
  groups: { enroll: true, enroll_groups: ['lab', 'prod'] },
  // список групп в записи испорчен: бэкенд отдает пустой список и признак
  broken: { enroll: true, enroll_groups: [], enroll_broken: true },
}
const lab = { enroll: true, enroll_groups: ['lab'] }
const any = { enroll: true, enroll_groups: [] }
const read = { enroll: false, enroll_groups: [] }
console.log(JSON.stringify({
  ru: Object.fromEntries(Object.entries(cases).map(([k, v]) => [k, ansibleRights(v, ru)])),
  en: Object.fromEntries(Object.entries(cases).map(([k, v]) => [k, ansibleRights(v, tr)])),
  // галку включили: что отмечено в выборе групп
  prefill: {
    lab: groupsOnEnroll(lab, []),
    labPicked: groupsOnEnroll(lab, ['prod']),
    any: groupsOnEnroll(any, []),
    read: groupsOnEnroll(read, []),
    none: groupsOnEnroll(null, []),
  },
  // вопрос перед выпуском: (текущий токен, галка, отмеченные группы)
  ask: {
    labToAny: reissueQuestion(lab, true, [], ru),
    labToLab: reissueQuestion(lab, true, ['lab'], ru),
    labToProd: reissueQuestion(lab, true, ['prod'], ru),
    labToRead: reissueQuestion(lab, false, [], ru),
    anyToAny: reissueQuestion(any, true, [], ru),
    readToAny: reissueQuestion(read, true, [], ru),
    first: reissueQuestion(null, true, [], ru),
    labToAnyEn: reissueQuestion(lab, true, [], tr),
  },
}))
