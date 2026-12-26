// Ответы ручек в английской панели: что стало с текстами после trBody. Ответы - настоящие, файл - первым
// аргументом. Гоняет backend/tests/test_typed_text_front.py
import { readFileSync } from 'node:fs'
import { trBody } from '../src/backendText'

console.log(JSON.stringify(trBody(JSON.parse(readFileSync(process.argv[2], 'utf8')))))
