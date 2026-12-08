// Какие локации окно установки агента не дает выбрать не-админу. Адреса - как их отдает панель
// не-админу (mask_target), файл - первым аргументом. Гоняет backend/tests/test_install_location_front.py
import { readFileSync } from 'node:fs'
import { locationNeedsAdmin } from '../src/installProxy'

const urls = JSON.parse(readFileSync(process.argv[2], 'utf8')) as string[]
console.log(JSON.stringify(urls.map((u) => locationNeedsAdmin(u))))
