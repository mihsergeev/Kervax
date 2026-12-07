import { useCallback, useEffect, useRef } from 'react'

// Опрос по таймеру без наложения и без работы в фоне:
// - пока прошлый запрос в пути, следующий тик пропускается (медленный ответ не копит очередь);
// - запросы нумеруются, ответ старше уже примененного отбрасывается (ручное обновление после
//   действия и тик таймера разошлись по времени - на экране остается свежий);
// - вкладка в фоне не опрашивает, вернулась - сразу обновляется.
// Чистая логика без React и DOM: среду (таймер, видимость) подставляет вызывающий, тест - свою.

export type PollEnv = {
  hidden: () => boolean
  onVisible: (fn: () => void) => () => void
  every: (fn: () => void, ms: number) => () => void
}

export function browserEnv(): PollEnv {
  return {
    hidden: () => document.hidden,
    onVisible: (fn) => {
      const on = () => {
        if (!document.hidden) fn()
      }
      document.addEventListener('visibilitychange', on)
      return () => document.removeEventListener('visibilitychange', on)
    },
    every: (fn, ms) => {
      const id = window.setInterval(fn, ms)
      return () => window.clearInterval(id)
    },
  }
}

export type Latest = { run: () => Promise<void>; busy: () => boolean; stop: () => void }

// Последний ответ: применяется только ответ запроса новее уже примененного, после stop - никакой
export function latest<T>(read: () => Promise<T>, apply: (value: T) => void, fail: (error: unknown) => void): Latest {
  let seq = 0
  let applied = 0
  let inflight = 0
  let stopped = false
  const fresh = (id: number) => {
    if (stopped || id <= applied) return false
    applied = id
    return true
  }
  return {
    run: () => {
      if (stopped) return Promise.resolve()
      const id = ++seq
      inflight++
      return read()
        .then(
          (value) => {
            if (fresh(id)) apply(value)
          },
          (error: unknown) => {
            if (fresh(id)) fail(error)
          },
        )
        .finally(() => {
          inflight--
        })
    },
    busy: () => inflight > 0,
    stop: () => {
      stopped = true
    },
  }
}

// Таймер: первый запуск сразу (данные нужны и в фоновой вкладке), дальше раз в interval.
// interval null - только первый запуск. skip - внешняя пауза (тащат строку, идет сохранение),
// busy - запрос в пути, запущенный не таймером (ручное обновление).
export function startTicker(
  run: () => Promise<unknown>,
  interval: number | null,
  env: PollEnv,
  opts: { skip?: () => boolean; busy?: () => boolean } = {},
): () => void {
  let stopped = false
  let pending = false
  const go = () => {
    pending = true
    run()
      .catch(() => undefined)
      .finally(() => {
        pending = false
      })
  }
  const tick = () => {
    if (stopped || pending || env.hidden() || opts.skip?.() || opts.busy?.()) return
    go()
  }
  go()
  if (interval == null) return () => {
    stopped = true
  }
  const offTimer = env.every(tick, interval)
  const offVisible = env.onVisible(tick)
  return () => {
    stopped = true
    offTimer()
    offVisible()
  }
}

// График метрик сервера: окно от 7 дней за 12-15 секунд почти не меняется, а запрос тяжелый
export const metricsEvery = (hours: number, base: number): number => (hours >= 168 ? 60_000 : base)

// Опрос с ответом в состояние страницы. Возвращает ручное обновление (после действия): оно идет
// сразу, даже если запрос таймера в пути, а старый ответ потом не ляжет поверх нового.
// read меняется - опрос начинается заново; apply, fail и skip берутся последние.
export function usePoll<T>(
  read: () => Promise<T>,
  apply: (value: T) => void,
  fail: (error: unknown) => void,
  interval: number | null,
  skip?: () => boolean,
): () => Promise<void> {
  const cb = useRef({ apply, fail, skip })
  useEffect(() => {
    cb.current = { apply, fail, skip }
  })
  const current = useRef<Latest | null>(null)
  useEffect(() => {
    const l = latest(read, (v) => cb.current.apply(v), (e) => cb.current.fail(e))
    current.current = l
    const stop = startTicker(l.run, interval, browserEnv(), { busy: l.busy, skip: () => !!cb.current.skip?.() })
    return () => {
      stop()
      l.stop()
      if (current.current === l) current.current = null
    }
  }, [read, interval])
  return useCallback(() => current.current?.run() ?? Promise.resolve(), [])
}

// Ожидание команды агенту (логи, перезапуск): опрос статуса, пока она не завершится, не кончатся
// попытки или окно не закроют (signal). После отмены новых запросов нет, обещание отклоняется
// причиной отмены.
export async function waitCommand<C extends { status: string }>(
  first: C,
  next: () => Promise<C>,
  tries: number,
  signal?: AbortSignal,
  delay = 300,
): Promise<C> {
  let last = first
  for (let i = 0; i < tries && last.status !== 'done' && last.status !== 'error'; i++) {
    await pause(delay, signal)
    last = await next()
    signal?.throwIfAborted()
  }
  return last
}

function pause(ms: number, signal?: AbortSignal): Promise<void> {
  return new Promise((resolve, reject) => {
    if (signal?.aborted) return reject(signal.reason)
    const done = () => {
      clearTimeout(id)
      reject(signal!.reason)
    }
    const id = setTimeout(() => {
      signal?.removeEventListener('abort', done)
      resolve()
    }, ms)
    signal?.addEventListener('abort', done, { once: true })
  })
}

export const isAbort = (e: unknown, signal?: AbortSignal): boolean =>
  !!signal?.aborted || (e instanceof DOMException && e.name === 'AbortError')
