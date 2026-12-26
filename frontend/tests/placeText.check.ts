// Подписи мест («контейнер X», «Redis, на хосте, db 1») в английской панели, как их показывают "Сервисы"
// и список заглушек. Подписи - первым аргументом. Гоняет backend/tests/test_place_text_front.py
import { readFileSync } from 'node:fs'
import { enText } from '../src/i18n'
import { placeText, trBackend } from '../src/backendText'
import { muteKindLabel } from '../src/mutes'

const { places, why, mutes = [] } = JSON.parse(readFileSync(process.argv[2], 'utf8')) as Record<string, string[]>
console.log(JSON.stringify({ places: places.map(placeText), why: why.map((s) => (enText(s) !== s ? enText(s) : trBackend(s))),
  mutes: mutes.map((k) => muteKindLabel(k, enText)) }))
