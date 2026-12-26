import { useState, type FormEvent } from 'react'
import { api, ApiError, getToken, setToken, type Branding } from './api'
import { isCurrentSession } from './sessionToken'
import { BrandLogo } from './BrandLogo'
import { useI18n } from './i18n'

type Props = {
  onLogin: () => void
  branding: Branding | null | undefined
  notRevoked: boolean // вышли, пока панель не отвечала
}

export function LoginPage({ onLogin, branding, notRevoked }: Props) {
  const { t } = useI18n()
  const [username, setUsername] = useState('')
  const [password, setPassword] = useState('')
  const [otp, setOtp] = useState('')
  const [needOtp, setNeedOtp] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)

  async function submit(e: FormEvent) {
    e.preventDefault()
    if (busy) return
    const token = getToken()
    setBusy(true)
    setError(null)
    try {
      const { access_token } = await api<{ access_token: string }>(
        '/api/auth/login',
        {
          method: 'POST',
          body: JSON.stringify({
            username,
            password,
            otp: otp.trim() || null,
          }),
        },
      )
      if (!isCurrentSession(token)) return
      setToken(access_token)
      onLogin()
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) {
        if (err.message === '2fa_required') {
          setNeedOtp(true)
          setError(null)
        } else if (err.message === '2fa_invalid') {
          setNeedOtp(true)
          setError(t('Неверный код 2FA'))
        } else {
          setError(t('Неверный логин или пароль'))
        }
      } else if (err instanceof ApiError && err.status === 429 && err.message.startsWith('locked:')) {
        // адрес заблокирован после неудачных входов: маркер с минутами до конца блокировки
        setError(t('Слишком много неудачных входов с этого адреса, попробуйте через {n} мин.', { n: err.message.slice(7) }))
      } else {
        setError(err instanceof Error ? err.message : t('Не удалось войти'))
      }
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="login-wrap">
      <form className="card login-card" onSubmit={submit}>
        <div className="login-brand">
          <BrandLogo where="login" branding={branding} />
        </div>
        <h2>{t('Вход в панель')}</h2>
        {notRevoked && (
          <p className="al-note al-note-warn" role="status">
            {t('На этом устройстве выход выполнен, но панель не ответила, и вход на сервере не отозван. Чтобы отозвать его, войдите и выйдите еще раз.')}
          </p>
        )}
        <label>
          {t('Логин')}
          <input
            value={username}
            onChange={(e) => setUsername(e.target.value)}
            autoComplete="username"
            disabled={needOtp}
            required
          />
        </label>
        <label>
          {t('Пароль')}
          <input
            type="password"
            value={password}
            onChange={(e) => setPassword(e.target.value)}
            autoComplete="current-password"
            disabled={needOtp}
            required
          />
        </label>
        {needOtp && (
          <label>
            {t('Код из приложения (2FA)')}
            <input
              value={otp}
              onChange={(e) => setOtp(e.target.value)}
              autoComplete="one-time-code"
              inputMode="numeric"
              placeholder="123456"
              autoFocus
              required
            />
          </label>
        )}
        {error && <p className="form-error">{error}</p>}
        <button type="submit" disabled={busy}>
          {busy ? t('Проверка…') : t('Войти')}
        </button>
        {needOtp && (
          // логин и пароль на шаге кода заблокированы: вернуться к ним, если ошиблись учеткой
          <button type="button" className="ghost" disabled={busy} onClick={() => {
            setNeedOtp(false)
            setOtp('')
            setError(null)
          }}>
            {t('Другой логин')}
          </button>
        )}
      </form>
    </div>
  )
}
