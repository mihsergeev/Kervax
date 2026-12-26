import { enText } from './i18n'

// Текст правила алерта в английской форме. В базе и в сообщениях он остается каким был: стандартный
// (backend/app/settings_store.py) показываем по-английски, а если его не правили, обратно уходит исходный.
// Свой текст, даже похожий на стандартный, показываем как есть. Перевод - в словаре i18n, стандартный
// текст без него роняет backend/tests/test_rule_text_front.py
export const ruleView = (text: string, dflt: string, lang: string): string =>
  lang === 'en' && text === dflt ? enText(dflt) : text

// Набранное в поле. Вернули показанное при открытии - это записанный текст, а не новый. Поле
// однострочное и переносы строк не показывает, поэтому сравниваем без них
const flat = (s: string) => s.replace(/[\r\n]/g, '')
export const ruleTyped = (typed: string, saved: string, dflt: string, lang: string): string =>
  flat(typed) === flat(ruleView(saved, dflt, lang)) ? saved : typed
