// Английская панель: отказ бэкенда в поле (422 value_error) приходит русским текстом своей проверки
// и показывается переводом, а не как пришел. Гоняет backend/tests/test_ui_forms_front.py (сборка
// rolldown + node, язык в хранилище - en), печатает JSON
import { invalidDetail } from '../src/api'

const field = (loc: string, msg: string) => invalidDetail([{ type: 'value_error', loc: ['body', loc], msg: `Value error, ${msg}` }])?.text

console.log(JSON.stringify({
  empty: field('retries', 'не может быть пустым'),
  path: field('extra_paths', 'недопустимый путь: /srv/a b'),
  agent: field('agent_source_ips', 'Каждый источник агента - отдельный IPv4 или IPv6'),
  // своей фразы нет: строка остается как пришла, а не полуанглийской
  unknown: field('name', 'синтетическая проверка без перевода'),
}))
