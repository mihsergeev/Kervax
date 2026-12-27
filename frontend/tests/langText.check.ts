// Английская панель: отказ бэкенда в поле (422 value_error) приходит русским текстом своей проверки
// и показывается переводом, а не как пришел. Гоняет backend/tests/test_ui_forms_front.py (сборка
// rolldown + node, язык в хранилище - en), печатает JSON
import { invalidDetail } from '../src/api'
import { trBackend } from '../src/backendText'
import { tr } from '../src/i18n'

const field = (loc: string, msg: string) => invalidDetail([{ type: 'value_error', loc: ['body', loc], msg: `Value error, ${msg}` }])?.text

console.log(JSON.stringify({
  empty: field('retries', 'не может быть пустым'),
  path: field('extra_paths', 'недопустимый путь: /srv/a b'),
  agent: field('agent_source_ips', 'Каждый источник агента - отдельный IPv4 или IPv6'),
  // своей фразы нет: строка остается как пришла, а не полуанглийской
  unknown: field('name', 'синтетическая проверка без перевода'),
  // отказы бэкапа строкой detail (api.ts errText: сначала словарь, потом фразы)
  foreignKey: trBackend('Файл зашифрован ключом другой панели (отпечаток ab12cd34). Впишите в .env этой панели KERVAX_BACKUP_KEY со значением KERVAX_BACKUP_KEY или KERVAX_JWT_SECRET той панели, где файл сделан, и перезапустите ее'),
  notFound: tr('Файл не найден'),
  moreEvents: ['новый образ', 'перезапущен или пересоздан', 'новый контейнер', 'удален контейнер', 'остановлен', 'запущен',
    'открыт порт', 'закрыт порт', 'другое'].map((l) => trBackend(`${l}: и еще 1200, по отдельности не записаны`)),
}))
