import { useState } from 'react'
import { knownOf, knownSaved, knownStep, liveDirty, liveOf, liveOut, liveSaved, liveStep, type LiveSpec, type Mark } from './formDiff'
import { nextReq } from './readMark'

// Поле формы рядом с живыми данными (formDiff.ts Live). mark - откуда они
export function useLive<T>(live: T, mark: Mark, spec: LiveSpec<T> = { norm: String }) {
  const [st, setSt] = useState(() => liveOf(live))
  const cur = liveStep(st, live, mark, spec)
  if (cur !== st) setSt(cur)
  return {
    v: cur.v,
    now: cur.known.now,
    out: liveOut(cur, spec),
    // своя правка поверх только что прочитанного
    over: (fresh: T) => liveOut(cur, spec, fresh),
    dirty: liveDirty(cur, spec),
    set: (v: T) => setSt((s) => ({ ...s, v })),
    // начать правку заново, от записанного сейчас
    restart: (v: T) => setSt((s) => ({ ...s, v, from: s.known.now })),
    saved: (sent: T, written: T = sent) => {
      const req = nextReq()
      setSt((s) => liveSaved(s, sent, written, req, spec))
    },
  }
}

// Записанные настройки для окна с отдельной формой (formDiff.ts Known): окно открывается с них и
// сверяется с ними, а не со списком, который после записи еще старый
const FORM = { norm: (x: unknown) => JSON.stringify(x) }
export function useKnown<T>(live: T, mark: Mark) {
  const [k, setK] = useState(() => knownOf(live))
  const cur = knownStep(k, live, mark, FORM)
  if (cur !== k) setK(cur)
  return {
    now: cur.now,
    saved: (written: T) => {
      const req = nextReq()
      setK((x) => knownSaved(x, written, req))
    },
  }
}
