// Отказы API в английской панели: словарь интерфейса, затем перевод по фразам, как в api.ts. Тексты -
// первым аргументом. И память перевода: повтор не растит ее, а разных строк она держит не больше предела.
// Гоняет backend/tests/test_problem_text_front.py
import { readFileSync } from 'node:fs'
import { errText } from '../src/api'
import { SEEN_MAX, seenSize, trBackend } from '../src/backendText'

const texts = JSON.parse(readFileSync(process.argv[2], 'utf8')) as string[]
const out = texts.map(errText)

const row = (n: number) => `ошибки ввода-вывода: ${n} за 10 минут`
let max = 0
let same = true
for (let n = 0; n < SEEN_MAX * 2 + 10; n++) {
  same &&= trBackend(row(n)) === `I/O errors: ${n} in 10 minutes`
  max = Math.max(max, seenSize())
}
const before = seenSize()
trBackend(row(1e9))
trBackend(row(1e9))
console.log(JSON.stringify({ texts: out, memo: { same, bounded: max <= SEEN_MAX, kept: seenSize() - before } }))
