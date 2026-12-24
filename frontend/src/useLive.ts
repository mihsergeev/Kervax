import { useState } from 'react'
import { knownOf, knownSaved, knownStep, liveDirty, liveOf, liveOut, liveSaved, liveStep, type LiveSpec } from './formDiff'

// Поле формы рядом с живыми данными (formDiff.ts Live)
export function useLive<T>(live: T, spec: LiveSpec<T> = { norm: String }) {
  const [st, setSt] = useState(() => liveOf(live, spec))
  const cur = liveStep(st, live, spec)
  if (cur !== st) setSt(cur)
  return {
    v: cur.v,
    now: cur.known.now,
    out: liveOut(cur, spec),
    dirty: liveDirty(cur, spec),
    set: (v: T) => setSt((s) => ({ ...s, v })),
    // начать правку заново, от записанного сейчас
    restart: (v: T) => setSt((s) => ({ ...s, v, from: s.known.now })),
    saved: (sent: T, written: T = sent) => setSt((s) => liveSaved(s, sent, written, spec)),
  }
}

// Записанные настройки для окна с отдельной формой (formDiff.ts Known): окно открывается с них и
// сверяется с ними, а не со списком, который после записи еще старый
export function useKnown<T>(live: T) {
  const [k, setK] = useState(() => knownOf<T>(live, JSON.stringify))
  const cur = knownStep<T>(k, live, JSON.stringify)
  if (cur !== k) setK(cur)
  return { now: cur.now, saved: (written: (now: T) => T) => setK((x) => knownSaved<T>(x, written(x.now), JSON.stringify)) }
}
