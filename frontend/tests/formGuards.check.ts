// Проверка полей форм: массовая правка мониторов и лимит трафика не отправляют мусор. Гоняет
// backend/tests/test_ui_forms_front.py (сборка rolldown + node), печатает JSON
import { badNum } from '../src/checkUtils'
import { trafficLimitOk } from '../src/units'

const bulk = Object.fromEntries(['60', ' 120 ', '0', '', '60s', '1 мин', '1.5', '-5', '1e3'].map((v) => [v, badNum(v)]))
const traffic = Object.fromEntries(['', '  ', '20', '1,5', '1.5', ' 7 ', 'abc', '1 000', '1,', ',5', '-1', '2tb'].map((v) => [v, trafficLimitOk(v)]))

console.log(JSON.stringify({ bulk, traffic }))
