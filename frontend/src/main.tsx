import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import './index.css'
import './App.css'
import App from './App.tsx'
import { I18nProvider } from './i18n'
import { installErrorHandlers } from './errorLog'
import { ErrorBoundary } from './ErrorBoundary'

// ошибки интерфейса уходят в журнал ошибок панели (errorLog.ts)
installErrorHandlers()

// применяем тему до рендера, чтобы не мигало (по умолчанию тёмная). Хранилище может быть
// недоступно (запрет сайта, приватный режим): тогда просто тёмная
try {
  if (localStorage.getItem('kervax_theme') === 'light') document.documentElement.setAttribute('data-theme', 'light')
} catch {
  // тема по умолчанию
}

createRoot(document.getElementById('root')!).render(
  <StrictMode>
    <I18nProvider>
      {/* последний рубеж: шапка и все, что вне границ App, без белой страницы */}
      <ErrorBoundary resetKey="" root>
        <App />
      </ErrorBoundary>
    </I18nProvider>
  </StrictMode>,
)
