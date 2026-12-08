// Разделы учетки в окне "Пользователи": гоняет backend/tests/test_user_sections_front.py
// (сборка rolldown + node). Печатает JSON: что попадет в черновик учетки.
import { knownSections } from '../src/access'

console.log(JSON.stringify({
  none: knownSections(null),
  empty: knownSections([]),
  known: knownSections(['servers', 'kuber']),
  mixed: knownSections(['sites', 'site', 'logs', 'toString']),
  unknown_only: knownSections(['site']),
}))
