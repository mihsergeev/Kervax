// Перевод текстов аудита покрытия бэкапа и причин сломанного дампа для английской панели. Тексты -
// настоящий вывод бэкенда, файл - первым аргументом. Гоняет backend/tests/test_backup_text_front.py
import { readFileSync } from 'node:fs'
import { trBackend } from '../src/backendText'

const texts = JSON.parse(readFileSync(process.argv[2], 'utf8')) as string[]
console.log(JSON.stringify(texts.map((s) => trBackend(s))))
