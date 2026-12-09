// Текст бэкенда так, как его показывают настройки алертов (backendFor: ошибки "Теста" и сбой чата
// по группам) на английской и русской панели. Тексты - вывод бэкенда, файл - первым аргументом.
// Гоняет backend/tests/test_alert_text_front.py
import { readFileSync } from 'node:fs'
import { backendFor } from '../src/backendText'

const texts = JSON.parse(readFileSync(process.argv[2], 'utf8')) as string[]
console.log(JSON.stringify(texts.map((s) => ({ en: backendFor('en', s), ru: backendFor('ru', s) }))))
