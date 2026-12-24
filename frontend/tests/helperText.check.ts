// Ответы helper'ов с ноды на языке панели. Фразы - первым аргументом (JSON), язык словаря - вторым.
// Гоняет backend/tests/test_helper_text_front.py
import { readFileSync } from 'node:fs'
import { dumpFailText, helperText } from '../src/helperText'
import { tr } from '../src/i18n'

const same = (s: string, p?: Record<string, string | number>) =>
  s.replace(/\{(\w+)\}/g, (_, k: string) => String(p?.[k] ?? `{${k}}`))
const t = process.argv[3] === 'en' ? tr : same
const texts = JSON.parse(readFileSync(process.argv[2], 'utf8')) as string[]
console.log(JSON.stringify(texts.map((s) => [helperText(s, t), dumpFailText(s, t)])))
