import { useState } from 'react'
import { liveOf, liveSaved, liveStep } from './formDiff'

// Поле формы рядом с живыми данными (formDiff.ts Live). norm - чем значения сравниваются
export function useLive<T>(live: T, norm: (x: T) => string = String) {
  const [st, setSt] = useState(() => liveOf(live, norm))
  const cur = liveStep(st, live, norm)
  if (cur !== st) setSt(cur)
  return {
    v: cur.v,
    from: cur.from,
    dirty: norm(cur.v) !== cur.base,
    set: (v: T) => setSt((s) => ({ ...s, v })),
    // записано это значение; набранное, пока шла запись, остается несохраненным
    saved: (v: T) => setSt((s) => ({ ...liveSaved({ ...s, v }, norm), v: s.v })),
  }
}
