import { Component, useId, type ErrorInfo, type ReactNode } from 'react'
import { errorFields, reloadToFresh, reportFront, staleBuild } from './errorLog'
import { useI18n } from './i18n'
import { useEscape } from './useEscape'

// Экран, который упал при отрисовке, раньше превращался в белую страницу без единого слова.
// Теперь ошибка уходит в журнал ошибок панели, а человек видит, что случилось, и может
// сообщить о проблеме или перезагрузить страницу. resetKey - смена раздела снимает поломку.
// Вкладку от прошлой версии панели (после выкладки) перезагружает сама, один раз на сборку.
// onClose - граница вокруг окон: поломка показывается окном поверх страницы, его можно закрыть.
// Без onReport (корневая граница в main.tsx, окна "Сообщить о проблеме" там нет) - только перезагрузка.
// root - корневая граница: другого раздела, куда перейти, у нее нет, текст свой.
type Props = { children: ReactNode; resetKey: string; onReport?: () => void; onClose?: () => void; root?: boolean }
type State = { error: Error | null; key: string }

export class ErrorBoundary extends Component<Props, State> {
  state: State = { error: null, key: '' }

  static getDerivedStateFromError(error: Error): Partial<State> {
    return { error }
  }

  static getDerivedStateFromProps(props: Props, state: State): Partial<State> | null {
    if (state.error && props.resetKey !== state.key) return { error: null, key: props.resetKey }
    if (!state.error && props.resetKey !== state.key) return { key: props.resetKey }
    return null
  }

  componentDidCatch(error: Error, info: ErrorInfo): void {
    const { message, stack } = errorFields(error)
    reportFront('render', message, stack, info.componentStack || '')
    // вкладка осталась от прошлой версии, а данные уже от новой: экран перезагружаем на новую
    // сборку (в журнал reportFront такое сам не пишет)
    void staleBuild().then((fresh) => {
      if (fresh) reloadToFresh(fresh)
    })
  }

  render(): ReactNode {
    const { error } = this.state
    if (!error) return this.props.children
    const { onReport, onClose, root } = this.props
    if (!onClose) return <Crashed error={error} onReport={onReport} root={root} />
    return (
      <div className="modal-backdrop">
        <Crashed error={error} onReport={onReport} onClose={onClose} />
      </div>
    )
  }
}

function Crashed({ error, onReport, onClose, root }: { error: Error; onReport?: () => void; onClose?: () => void; root?: boolean }) {
  const { t } = useI18n()
  const titleId = useId()
  useEscape(() => onClose?.(), !!onClose)
  return (
    <div className="card pe-crash" role={onClose ? 'dialog' : undefined} aria-modal={onClose ? true : undefined}
      aria-labelledby={onClose ? titleId : undefined}>
      <h3 id={titleId}>{root ? t('Панель не смогла отрисоваться') : t('Этот экран сломался')}</h3>
      <p className="muted small">
        {root
          ? t('Ошибка уже записана в журнал ошибок панели. Перезагрузите страницу. Если ошибка повторится, сообщите администратору панели.')
          : t('Ошибка уже записана в журнал ошибок панели. Можно перейти в другой раздел, перезагрузить страницу или добавить пару слов о том, что делали.')}
      </p>
      <pre className="pe-pre">{`${error.name}: ${error.message}`}</pre>
      <div className="pe-acts">
        {onReport && <button onClick={onReport}>{t('Сообщить о проблеме')}</button>}
        <button className="ghost" onClick={() => window.location.reload()}>
          {t('Перезагрузить страницу')}
        </button>
        {onClose && (
          <button className="ghost" onClick={onClose}>
            {t('Закрыть')}
          </button>
        )}
      </div>
    </div>
  )
}
