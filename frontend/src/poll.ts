import { useCallback, useEffect, useRef } from 'react'

// Опрос по таймеру без наложения и без работы в фоне:
// - пока прошлый запрос в пути, следующий тик пропускается (медленный ответ не копит очередь);
// - запросы нумеруются, ответ старше уже примененного отбрасывается (ручное обновление после
//   действия и тик таймера разошлись по времени - на экране остается свежий);
// - вкладка в фоне не опрашивает, вернулась - сразу обновляется;
// - зависший запрос обрывается по сроку и опрос не останавливает.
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

// Срок запроса опроса: 2.5 интервала, не меньше 30 с. Зависший запрос (уснул ноутбук, сменилась сеть,
// мертвое соединение) обрывается и не держит опрос: следующий тик идет как обычно
export const pollTimeout = (interval: number): number => Math.max(30_000, 2.5 * interval)

type Attempt = { done: Promise<void>; abort: () => void }

// Один запуск с отменой. done завершается, когда run ответил, вышел срок или запуск отменили, даже если
// сам run так и не ответит. Срок обрывает запрос с TimeoutError (api.ts покажет "нет связи с панелью"),
// отмена при уходе со страницы - с AbortError, молча. timeout null - без срока
function attempt(run: (signal: AbortSignal) => Promise<unknown>, timeout: number | null): Attempt {
  const ac = new AbortController()
  const timer = timeout == null ? undefined : setTimeout(() => ac.abort(new DOMException('Request timed out', 'TimeoutError')), timeout)
  const done = new Promise<void>((resolve) => {
    const end = () => {
      clearTimeout(timer)
      ac.signal.removeEventListener('abort', end)
      resolve()
    }
    ac.signal.addEventListener('abort', end)
    let started: Promise<unknown>
    try {
      started = run(ac.signal)
    } catch (e) {
      started = Promise.reject(e)
    }
    started.then(end, end)
  })
  return { done, abort: () => ac.abort(new DOMException('Stopped', 'AbortError')) }
}

export type Latest = { run: () => Promise<void>; busy: () => boolean; stop: () => void }

// Последний ответ: применяется только ответ запроса новее уже примененного, после stop - никакой.
// Запрос старше timeout обрывается и больше не считается "в пути"
export function latest<T>(
  read: (signal: AbortSignal) => Promise<T>,
  apply: (value: T) => void,
  fail: (error: unknown) => void,
  timeout: number | null = 30_000,
): Latest {
  let seq = 0
  let applied = 0
  let stopped = false
  const live = new Set<Attempt>()
  const fresh = (id: number) => {
    if (stopped || id <= applied) return false
    applied = id
    return true
  }
  return {
    run: () => {
      if (stopped) return Promise.resolve()
      const id = ++seq
      const a = attempt(
        (signal) =>
          read(signal).then(
            (value) => {
              if (fresh(id)) apply(value)
            },
            (error: unknown) => {
              if (fresh(id)) fail(error)
            },
          ),
        timeout,
      )
      live.add(a)
      return a.done.finally(() => {
        live.delete(a)
      })
    },
    busy: () => live.size > 0,
    stop: () => {
      stopped = true
      for (const a of live) a.abort()
      live.clear()
    },
  }
}

// Таймер: первый запуск сразу (данные нужны и в фоновой вкладке), дальше раз в interval.
// interval null - только первый запуск, без срока. skip - внешняя пауза (тащат строку, идет
// сохранение), busy - запрос в пути, запущенный не таймером (ручное обновление). run получает
// сигнал: срок (по умолчанию pollTimeout) или остановка обрывают запрос, и опрос идет дальше.
// Вернулись во вкладку - запрос сразу, и интервал отсчитывается от него, без второго следом
export function startTicker(
  run: (signal: AbortSignal) => Promise<unknown>,
  interval: number | null,
  env: PollEnv,
  opts: { skip?: () => boolean; busy?: () => boolean; timeout?: number | null } = {},
): () => void {
  const timeout = opts.timeout !== undefined ? opts.timeout : interval == null ? null : pollTimeout(interval)
  let stopped = false
  let current: Attempt | null = null
  const go = () => {
    const a = attempt(run, timeout)
    current = a
    void a.done.then(() => {
      if (current === a) current = null
    })
  }
  const ready = () => !stopped && !current && !env.hidden() && !opts.skip?.() && !opts.busy?.()
  go()
  if (interval == null) return () => {
    stopped = true
    current?.abort()
  }
  const tick = () => {
    if (ready()) go()
  }
  let offTimer = env.every(tick, interval)
  const offVisible = env.onVisible(() => {
    if (!ready()) return
    go()
    offTimer()
    offTimer = env.every(tick, interval)
  })
  return () => {
    stopped = true
    current?.abort()
    offTimer()
    offVisible()
  }
}

// График метрик сервера: окно от 7 дней за 12-15 секунд почти не меняется, а запрос тяжелый
export const metricsEvery = (hours: number, base: number): number => (hours >= 168 ? 60_000 : base)

// Опрос с ответом в состояние страницы. Возвращает ручное обновление (после действия): оно идет
// сразу, даже если запрос таймера в пути, а старый ответ потом не ляжет поверх нового.
// read меняется - опрос начинается заново; apply, fail и skip берутся последние.
// timeout - срок запроса, если тяжелому чтению мало pollTimeout(interval).
export function usePoll<T>(
  read: (signal: AbortSignal) => Promise<T>,
  apply: (value: T) => void,
  fail: (error: unknown) => void,
  interval: number | null,
  skip?: () => boolean,
  timeout?: number,
): () => Promise<void> {
  const cb = useRef({ apply, fail, skip })
  useEffect(() => {
    cb.current = { apply, fail, skip }
  })
  const current = useRef<Latest | null>(null)
  useEffect(() => {
    const l = latest(read, (v) => cb.current.apply(v), (e) => cb.current.fail(e), interval == null ? null : (timeout ?? pollTimeout(interval)))
    current.current = l
    // срок держит сам latest: и у запросов таймера, и у ручных
    const stop = startTicker(() => l.run(), interval, browserEnv(), {
      busy: l.busy, skip: () => !!cb.current.skip?.(), timeout: null,
    })
    return () => {
      stop()
      l.stop()
      if (current.current === l) current.current = null
    }
  }, [read, interval, timeout])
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

// Сигнал ухода компонента с экрана (закрыли карточку или перешли в другой ее раздел): ожидание
// команды агенту на нем перестает опрашивать панель и не пишет итог в ушедший блок. Пока компонент
// на экране, сигнал не оборван.
// Эффект, а не ref на весь срок: в dev StrictMode компонент монтируется дважды, и каждый раз нужен
// живой сигнал
export function useUnmountSignal(): () => AbortSignal {
  const ac = useRef<AbortController | null>(null)
  useEffect(() => {
    const c = new AbortController()
    ac.current = c
    return () => c.abort(new DOMException('Closed', 'AbortError'))
  }, [])
  return useCallback(() => ac.current?.signal ?? new AbortController().signal, [])
}

export const isAbort = (e: unknown, signal?: AbortSignal): boolean =>
  !!signal?.aborted || (e instanceof DOMException && e.name === 'AbortError')
