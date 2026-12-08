// Проверка полей форм: массовая правка мониторов и лимит трафика не отправляют мусор, уменьшение
// срока хранения называет каждую группу, Enter на вложенном чипе не открывает строку. Гоняет
// backend/tests/test_ui_forms_front.py (сборка rolldown + node), печатает JSON
import type { KeyboardEvent } from 'react'
import { badNum } from '../src/checkUtils'
import { activateHomeRow } from '../src/homeKeyboard'
import { NO_NOTE_DRAFT, noteUnsaved } from '../src/noteDraft'
import { retentionCuts } from '../src/retentionCut'
import { trafficLimitOk } from '../src/units'

const bulk = Object.fromEntries(['60', ' 120 ', '0', '', '60s', '1 мин', '1.5', '-5', '1e3'].map((v) => [v, badNum(v)]))
const traffic = Object.fromEntries(['', '  ', '20', '1,5', '1.5', ' 7 ', 'abc', '1 000', '1,', ',5', '-1', '2tb'].map((v) => [v, trafficLimitOk(v)]))

const days = (srv?: number, chk?: number) => (id: 'srv' | 'chk') => (id === 'srv' ? srv : chk)
const retention = {
  both: retentionCuts({ srv: 7, chk: 14 }, days(30, 90)),
  one: retentionCuts({ srv: 60, chk: 14 }, days(30, 90)),
  none: retentionCuts({ srv: 30, chk: 90 }, days(30, 90)),
  missing: retentionCuts({ srv: 30, chk: 30 }, days(30, undefined)),
}

// строка и чип внутри нее: keydown всплывает от чипа к строке
const row = {}
const chip = {}
const press = (key: string, target: object) => {
  let opened = 0
  let prevented = false
  const ev = { key, target, currentTarget: row, preventDefault: () => { prevented = true } }
  activateHomeRow(ev as unknown as KeyboardEvent<HTMLElement>, () => opened++)
  return { opened, prevented }
}
const keys = { rowEnter: press('Enter', row), rowSpace: press(' ', row), chipEnter: press('Enter', chip), chipSpace: press(' ', chip), rowTab: press('Tab', row) }

// черновик заметки: окно правки спрашивает при закрытии, только если есть что терять
const note = {
  closed: noteUnsaved(NO_NOTE_DRAFT, 'old'),
  same: noteUnsaved({ editing: true, text: ' old ' }, 'old'),
  changed: noteUnsaved({ editing: true, text: 'new' }, 'old'),
  emptyNew: noteUnsaved({ editing: true, text: '  ' }, undefined),
  typedNew: noteUnsaved({ editing: true, text: 'new' }, ''),
  cleared: noteUnsaved({ editing: true, text: '' }, 'old'),
}

console.log(JSON.stringify({ bulk, traffic, retention, keys, note }))
