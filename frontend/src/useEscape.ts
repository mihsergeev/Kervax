import { useEffect, useRef, useState } from 'react'

// Esc закрывает окно. Окна вкладываются (график поверх карточки сервера, шаги поверх окна бэкапа),
// поэтому закрывается только верхнее - открытое последним. close - та же функция, что у кнопки
// "Закрыть": если она спрашивает про несохраненное, спросит и здесь.
// Порядок - по номеру, который окно получает при первой отрисовке, а не по моменту подписки:
// эффекты вложенного окна срабатывают раньше эффектов родителя, а карточка, у которой Esc
// снова включился (кончилась правка), не должна перепрыгнуть открытое поверх нее окно.
// on=false - окна для Esc нет (скрыто или занято правкой), клавиша достается окну под ним.
const stack: number[] = []
let seq = 0

export const escapeId = (): number => ++seq

// окно слушает Esc; возвращает отписку
export function escapeOn(id: number): () => void {
  let i = stack.length
  while (i > 0 && stack[i - 1] > id) i--
  stack.splice(i, 0, id)
  return () => {
    const at = stack.indexOf(id)
    if (at >= 0) stack.splice(at, 1)
  }
}

type EscEvent = { key: string; defaultPrevented: boolean; preventDefault: () => void }

// нажатие у окна id: закрывает, только если окно верхнее и клавишу еще никто не забрал
export function escapeKey(id: number, e: EscEvent, close: () => void): void {
  if (e.key !== 'Escape' || e.defaultPrevented || stack[stack.length - 1] !== id) return
  e.preventDefault()
  close()
}

export function useEscape(close: () => void, on = true): void {
  const [id] = useState(escapeId)
  const ref = useRef(close)
  useEffect(() => {
    ref.current = close
  })
  useEffect(() => {
    if (!on) return
    const off = escapeOn(id)
    const onKey = (e: KeyboardEvent) => escapeKey(id, e, () => ref.current())
    window.addEventListener('keydown', onKey)
    return () => {
      window.removeEventListener('keydown', onKey)
      off()
    }
  }, [id, on])
}

// Часть окна, которой Esc нужен раньше самого окна: открытый выбор заглушки, недописанное поле,
// действие в пути. Она отрисована позже окна и в стеке выше его: пока on, клавиша достается ей
// (по умолчанию просто глотается), и карточка под ней не закрывается
export function useEscapeHold(on: boolean, onEsc: () => void = () => {}): void {
  useEscape(onEsc, on)
}

// Esc в поле, которое сохраняется по уходу фокуса: завершить ввод, как Enter
export function blurField(): void {
  const el = document.activeElement
  if (el instanceof HTMLElement) el.blur()
}
