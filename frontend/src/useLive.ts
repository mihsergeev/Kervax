import { useEffect, useRef, useState } from 'react'
import { knownOf, knownSaved, knownStep, liveAt, liveDirty, liveOf, liveOut, liveSaved, liveStep, type Known, type LiveSpec, type Mark } from './formDiff'
import { keepWrite, keptWrite, onWrite, seenWrite, sendWrite, stepWrite } from './keptWrites'
import { nextReq } from './readMark'

const TEXT = { norm: String }
// Поле формы рядом с живыми данными (formDiff.ts Live). mark - откуда они, keep - ключ, под
// которым записанное помнится и после ухода из раздела (keptWrites.ts): нужен полям из отчета ноды
export function useLive<T>(live: T, mark: Mark, spec: LiveSpec<T> = TEXT, keep?: string) {
  const [st, setSt] = useState(() => {
    const known = keep ? keptWrite<T>(keep) : null
    return known ? { v: known.now, from: known.now, known } : liveOf(live)
  })
  const cur = liveStep(st, live, mark, spec)
  if (cur !== st) setSt(cur)
  const { known } = cur
  const awaited = useRef<number | undefined>(undefined)
  useEffect(() => {
    if (keep) stepWrite(keep, known, awaited.current)
    awaited.current = known.wait?.req
  }, [keep, known])
  const [hear] = useState(() => (k: Known<T>) => setSt((s) => liveAt(s, k, spec)))
  useEffect(() => (keep ? onWrite(keep, hear) : undefined), [keep, hear])
  return {
    v: cur.v,
    now: cur.known.now,
    out: liveOut(cur, spec),
    // своя правка поверх только что прочитанного
    over: (fresh: T) => liveOut(cur, spec, fresh),
    dirty: liveDirty(cur, spec),
    // записано ли последнее, неизвестно: сохранить можно и то, что уже в поле
    lost: !!known.wait?.lost,
    set: (v: T) => setSt((s) => ({ ...s, v })),
    // начать правку заново, от записанного сейчас
    restart: (v: T) => setSt((s) => ({ ...s, v, from: s.known.now })),
    saved: (sent: T, written: T = sent) => {
      const req = nextReq()
      // сразу, а не эффектом: из раздела могли уже уйти
      if (keep) keepWrite(keep, known, written, req, hear)
      setSt((s) => liveSaved(s, sent, written, req, spec))
    },
    // команда ушла, а итога еще нет (keptWrites.ts)
    sent: (written: T) => (keep ? sendWrite(keep, known, written) : undefined),
    seen: (rep: number) => {
      if (keep) seenWrite(keep, rep)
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
