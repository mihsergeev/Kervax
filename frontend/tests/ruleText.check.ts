// Правила алертов в английской форме: что показано и что уйдет обратно. Первым аргументом - файл с
// правилами из ручки {rules, kinds} и правками {вид: набранное или null, если текст не трогали, а только
// переключили}. Гоняет backend/tests/test_rule_text_front.py
import { readFileSync } from 'node:fs'
import type { ServerAlertRules } from '../src/api'
import { trBody } from '../src/backendText'
import { changedFields } from '../src/formDiff'
import { ruleTyped, ruleView } from '../src/ruleText'

const { data, edits } = JSON.parse(readFileSync(process.argv[2], 'utf8')) as {
  data: ServerAlertRules; edits: Record<string, string | null>
}
const run = (lang: string) => {
  const d = lang === 'en' ? trBody(structuredClone(data)) : data
  const dflt = Object.fromEntries(d.kinds.map((k) => [k.key, k.default_text]))
  const view = Object.fromEntries(d.kinds.map((k) => [k.key, ruleView(d.rules[k.key].text, k.default_text, lang)]))
  // набрали лишнее и вернули показанное: запись остается прежней
  const back = Object.keys(view).filter((k) =>
    ruleTyped(view[k].replaceAll('\n', ''), d.rules[k].text, dflt[k], lang) !== d.rules[k].text)
  const form = Object.fromEntries(Object.entries(d.rules).map(([k, r]) => [k, !(k in edits) ? r
    : edits[k] === null ? { ...r, enabled: !r.enabled } : { ...r, text: ruleTyped(edits[k], r.text, dflt[k], lang) }]))
  return { view, back, put: changedFields(form, d.rules) }
}
console.log(JSON.stringify({ en: run('en'), ru: run('ru') }))
