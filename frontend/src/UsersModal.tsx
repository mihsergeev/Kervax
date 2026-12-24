import { useCallback, useEffect, useId, useRef, useState, type ReactNode } from 'react'
import {
  ApiError,
  createApiToken,
  createUser,
  deleteUser,
  getLoginGuard,
  getPanelRequests,
  getUsersOverview,
  listAccessGroups,
  listApiTokens,
  resetUserPassword,
  revokeApiToken,
  saveLoginGuard,
  startImpersonation,
  unbanLogin,
  updateUser,
  MIN_PASSWORD_LEN,
  type AccessGroups,
  type AllowEntry,
  type ApiToken,
  type ApiTokenScope,
  type AuditEntry,
  type LoginGuard,
  type PanelRequests,
  type Role,
  type UserCard,
  type UsersOverview,
} from './api'
import { knownSections, ROLE_LABEL, ROLE_SHORT, ROLE_WHAT, SECTION_LABEL, SECTIONS } from './access'
import { actLabel } from './auditActs'
import { useAuth } from './auth'
import { CardNav, type SecDef } from './cardLayout'
import { uiLocale, useI18n } from './i18n'
import { accessPatch, type AccessDraft as Draft } from './accessPatch'
import { edit, mergeForm, type Edited } from './formDiff'
import { useEscape } from './useEscape'
import { LoginGuardSec } from './LoginGuardSec'
import { PanelRequestsSec } from './PanelRequestsSec'
import { banWords, guardDraftOf, sameGuard, type GuardDraft } from './loginGuard'
import { NetTile } from './NetLinks'
import { sinceShort } from './serverUtils'

// Окно "Пользователи" как карточка сервера: сводка по учеткам, у каждой учетки свой раздел
// (вход, доступ, пароль, последние действия), новая учетка - только обязательное, и журнал
// действий панели, которого больше нигде не видно.

type Props = {
  onClose: () => void
  onUnauthorized: () => void
}
type T = (s: string, p?: Record<string, string | number>) => string


// действия журнала по-человечески; чего здесь нет - показываем как записано
const LOGIN_ACTS = new Set(['login_ok', 'login_fail', 'login_2fa_fail', 'login_blocked', 'login_lockout'])
const FAIL_ACTS = new Set(['login_fail', 'login_2fa_fail', 'login_blocked', 'login_lockout', 'impersonate_pw_fail'])

// can_read_logs - галка учетки только для просмотра "может читать логи" (у других ролей не хранится)
const draftOf = (u: UserCard): Draft => ({
  id: u.id,
  role: u.role,
  sections: knownSections(u.sections),
  server_groups: u.server_groups ?? [],
  site_groups: u.site_groups ?? [],
  can_read_logs: !!u.can_read_logs,
})
const sameSet = (a: string[], b: string[]) => a.length === b.length && a.every((x) => b.includes(x))
const sameDraft = (a: Draft, b: Draft) =>
  a.role === b.role &&
  a.can_read_logs === b.can_read_logs &&
  sameSet(a.sections, b.sections) &&
  sameSet(a.server_groups, b.server_groups) &&
  sameSet(a.site_groups, b.site_groups)

/** Выбор набора значений кнопками. Пусто = без ограничений, и это подписано:
 *  иначе "ничего не отмечено" читается как "ничего не доступно". */
export function PickList({
  title,
  hint,
  all,
  value,
  onChange,
  empty,
  t,
}: {
  title: string
  hint: string
  all: { key: string; label: string }[]
  value: string[]
  onChange: (v: string[]) => void
  empty?: ReactNode // что написать вместо "Групп пока нет": список еще грузится или не загрузился
  t: T
}) {
  // выбранное, которого нет в списке, тоже действует: группы не загрузились или группу убрали
  const [own] = useState(value)
  const rows = [...all]
  for (const k of [...own, ...value]) if (!rows.some((x) => x.key === k)) rows.push({ key: k, label: k })
  const toggle = (k: string) => onChange(value.includes(k) ? value.filter((x) => x !== k) : [...value, k])
  return (
    <div className="acl-pick">
      <div className="acl-pick-head">
        <span>{t(title)}</span>
        <span className="muted small">{value.length === 0 ? t(hint) : ''}</span>
      </div>
      <div className="acl-pick-items">
        {rows.map((x) => {
          const on = value.includes(x.key)
          return (
            <button
              key={x.key}
              type="button"
              className={`acl-chip${on ? ' acl-chip-on' : ''}`}
              aria-pressed={on}
              onClick={() => toggle(x.key)}
            >
              {t(x.label)}
            </button>
          )
        })}
        {empty ?? (rows.length === 0 && <span className="muted small">{t('Групп пока нет')}</span>)}
      </div>
    </div>
  )
}

// Под кем можно войти: не под собой и не под админом (у него те же права, смотреть нечего).
// Сервер проверяет то же самое, здесь - чтобы не показывать кнопку, которая даст отказ
const canImpersonate = (u: UserCard, me: string) => u.username !== me && u.role !== 'admin'

// API-токены (backend/app/api_token.py): срок по умолчанию и предел, как на бэкенде
const TOKEN_DAYS = 90
const TOKEN_DAYS_MAX = 365
const SCOPE_LABEL: Record<ApiTokenScope, string> = { read: 'чтение', write: 'чтение и запись' }
const TOKEN_STATUS: Record<ApiToken['status'], string> = { active: 'действует', expired: 'истек', revoked: 'отозван' }

// Доступ учетки двумя короткими строками: какие разделы и какие группы ("все" - без ограничений).
// Одной строкой через точки длинный доступ читался как каша
function accessLines(u: UserCard, t: T): string[] {
  if (u.role === 'admin') return [t('все разделы и группы')]
  const list = (xs?: string[] | null) => ((xs?.length ?? 0) === 0 ? t('все') : (xs ?? []).join(', '))
  const secs = (u.sections?.length ?? 0) === 0 ? t('все') : (u.sections ?? []).map((x) => t(SECTION_LABEL[x] ?? x)).join(', ')
  const groups =
    (u.server_groups?.length ?? 0) === 0 && (u.site_groups?.length ?? 0) === 0
      ? t('группы: все')
      : t('серверы: {s} · сайты: {c}', { s: list(u.server_groups), c: list(u.site_groups) })
  return [t('разделы: {s}', { s: secs }), groups, ...(u.role === 'viewer' && u.can_read_logs ? [t('читает логи')] : [])]
}

export function UsersModal({ onClose, onUnauthorized }: Props) {
  const titleId = useId()
  const { t } = useI18n()
  const { username: meName } = useAuth()
  const [ov, setOv] = useState<UsersOverview | null>(null)
  const [guard, setGuard] = useState<LoginGuard | null>(null)
  const [gDraft, setGDraft] = useState<Edited<GuardDraft> | null>(null)
  const [preq, setPreq] = useState<PanelRequests | null>(null)
  const [groups, setGroups] = useState<AccessGroups | null>(null)
  const [groupsErr, setGroupsErr] = useState<string | null>(null) // своя ошибка: общую стирает переход в карточку
  const [sec, setSec] = useState('over')
  const [draft, setDraft] = useState<Edited<Draft> | null>(null)
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  const [msg, setMsg] = useState<string | null>(null)
  // новая учетка
  const [nName, setNName] = useState('')
  const [nPass, setNPass] = useState('')
  const [nRole, setNRole] = useState<Role>('viewer')
  // сброс пароля в карточке учетки
  const [pw, setPw] = useState('')
  // журнал: чей и какие записи
  const [logWho, setLogWho] = useState('')
  const [logKind, setLogKind] = useState<'all' | 'changes' | 'logins'>('all')
  // API-токены: список, форма нового и только что выпущенный (его значение показываем один раз)
  const [tokens, setTokens] = useState<ApiToken[] | null>(null)
  const [tkUser, setTkUser] = useState('')
  const [tkName, setTkName] = useState('')
  const [tkScope, setTkScope] = useState<ApiTokenScope>('read')
  const [tkDays, setTkDays] = useState(String(TOKEN_DAYS))
  const [tkPass, setTkPass] = useState('')
  const [tkOtp, setTkOtp] = useState('')
  const [issued, setIssued] = useState<(ApiToken & { token: string }) | null>(null)
  const [copied, setCopied] = useState<'' | 'ok' | 'fail'>('')
  const mainRef = useRef<HTMLDivElement>(null)

  const fail = useCallback(
    (e: unknown) => {
      if (e instanceof ApiError && e.status === 401) return onUnauthorized()
      setErr(e instanceof Error ? e.message : t('Ошибка'))
    },
    [onUnauthorized, t],
  )
  const load = useCallback(() => getUsersOverview().then(setOv).catch(fail), [fail])
  const loadGuard = useCallback(() => getLoginGuard().then(setGuard).catch(fail), [fail])
  const loadTokens = useCallback(() => listApiTokens().then(setTokens).catch(fail), [fail])
  const loadGroups = useCallback(
    () =>
      listAccessGroups()
        .then((g) => {
          setGroups(g)
          setGroupsErr(null)
        })
        .catch((e) => {
          if (e instanceof ApiError && e.status === 401) return onUnauthorized()
          setGroupsErr(e instanceof Error ? e.message : t('Ошибка'))
        }),
    [onUnauthorized, t],
  )
  useEffect(() => {
    load()
    loadGuard()
    loadTokens()
    getPanelRequests()
      .then(setPreq)
      .catch(() => setPreq(null))
    loadGroups()
  }, [load, loadGuard, loadTokens, loadGroups])

  const users = ov?.users ?? []
  const curUser = sec.startsWith('u') ? users.find((u) => `u${u.id}` === sec) : undefined
  // черновик помнит, какими настройки были при первой правке (formDiff.ts Edited): "Разблокировать"
  // посреди правки приносит нынешний белый список, и чужой адрес в нем - не удаленный здесь
  const uDraft = curUser && draft?.v.id === curUser.id ? draft : null
  const d = uDraft?.v ?? (curUser ? draftOf(curUser) : null)
  const gd = guard ? (gDraft?.v ?? guardDraftOf(guard)) : null
  const gDirty = sec === 'guard' && !!gDraft && !sameGuard(gDraft.v, gDraft.was)
  const dirty = (!!uDraft && !sameDraft(uDraft.v, uDraft.was)) || gDirty

  // без списка групп выбор доступа пуст: это сбой, а не "групп пока нет"
  const groupsNote = groupsErr
    ? <span className="form-error small">{t('Не удалось загрузить: {e}', { e: groupsErr })}</span>
    : groups ? undefined : <span className="muted small">{t('загрузка…')}</span>

  const go = (id: string) => {
    if (dirty && !window.confirm(t('Уйти без сохранения? Изменения пропадут.'))) return
    setDraft(null)
    setGDraft(null)
    setPw('')
    setIssued(null)
    setCopied('')
    setErr(null)
    setMsg(null)
    if (groupsErr) loadGroups()
    setSec(id)
    mainRef.current?.scrollTo({ top: 0 })
  }
  // недозаведенная учетка тоже пропадет при закрытии
  const newDirty = !!(nName.trim() || nPass)
  const close = () => {
    if ((dirty || newDirty) && !window.confirm(t('Закрыть без сохранения? Изменения пропадут.'))) return
    onClose()
  }
  useEscape(close)
  const patch = (p: Partial<Draft>) => {
    if (!curUser) return
    setMsg(null)
    const now = draftOf(curUser)
    setDraft((x) => {
      const cur = x?.v.id === curUser.id ? x : null
      return edit(cur, { ...(cur?.v ?? now), ...p }, now)
    })
  }

  async function act(fn: () => Promise<string | void>) {
    setBusy(true)
    setErr(null)
    setMsg(null)
    try {
      const m = await fn()
      if (m) setMsg(m)
    } catch (e) {
      fail(e)
    } finally {
      setBusy(false)
    }
  }
  const saveAccess = () =>
    act(async () => {
      if (!uDraft) return
      const saved = await updateUser(uDraft.v.id, accessPatch(uDraft.v, uDraft.was))
      // ответ - сразу в список: не перечитается, а карточка покажет записанное
      setOv((o) => o && { ...o, users: o.users.map((x) => (x.id === saved.id ? { ...x, ...saved } : x)) })
      setDraft(null)
      await load()
      return t('Доступ сохранен.')
    })
  const saveGuard = () =>
    act(async () => {
      if (!gDraft) return
      // пишется целиком: поверх нынешних настроек, чтобы не вернуть измененное в другом месте
      const now = guardDraftOf(await getLoginGuard())
      setGuard(await saveLoginGuard(mergeForm(gDraft.v, gDraft.was, now, { allow: (x: AllowEntry) => x.net })))
      setGDraft(null)
      return t('Защита входа сохранена.')
    })
  const unban = (key: string) =>
    act(async () => {
      setGuard(await unbanLogin(key))
      return t('Адрес {k} разблокирован.', { k: key })
    })
  const create = () =>
    act(async () => {
      const u = await createUser({ username: nName.trim(), password: nPass, role: nRole })
      setNName('')
      setNPass('')
      setNRole('viewer')
      await load()
      setSec(`u${u.id}`)
      return u.role === 'admin'
        ? t('Учетка создана.')
        : t('Учетка создана. Какие разделы и группы ей видны - в доступе ниже.')
    })
  const resetPw = (u: UserCard) =>
    act(async () => {
      await resetUserPassword(u.id, pw)
      setPw('')
      await loadTokens()
      return t('Пароль обновлен, прежние входы и API-токены этой учетки (и выпущенные ею) отозваны.')
    })
  // войти под учеткой сразу, без пароля и подтверждения: только просмотр на час, вернуться можно
  // кнопкой на плашке. Страница заново - все загруженное с правами админа должно уйти из памяти
  const impersonate = (u: UserCard) =>
    act(async () => {
      await startImpersonation(u.id)
      window.location.assign(window.location.pathname)
    })
  const impBtn = (u: UserCard, cls: string) => (
    <button
      className={`ghost small ${cls}`}
      disabled={busy}
      onClick={() => impersonate(u)}
      title={t('Посмотреть панель глазами этой учетки: только просмотр, на час')}
    >
      {t('войти как')}
    </button>
  )
  const tkDaysN = Number(tkDays)
  const tkDaysOk = Number.isInteger(tkDaysN) && tkDaysN >= 1 && tkDaysN <= TOKEN_DAYS_MAX
  const me2fa = !!users.find((u) => u.username === meName)?.totp_enabled
  // действующие токены по учеткам: в карточке учетки и в выборе учетки для нового токена
  const activeTokens = (uid: number) => (tokens ?? []).filter((x) => x.user_id === uid && x.status === 'active').length
  const issueToken = () =>
    act(async () => {
      const r = await createApiToken({
        user_id: Number(tkUser),
        name: tkName.trim(),
        scope: tkScope,
        expires_days: tkDaysN,
        password: tkPass,
        ...(me2fa ? { otp: tkOtp.trim() } : {}),
      })
      setIssued(r)
      setCopied('')
      setTkName('')
      setTkPass('')
      setTkOtp('')
      await loadTokens()
    })
  // navigator.clipboard есть только в защищенном контексте: на http по IP его нет, и запись
  // может отказать. Тогда говорим об этом, а токен остается на экране - выделить вручную
  const copyToken = async (v: string) => {
    try {
      if (!navigator.clipboard) throw new Error('no clipboard')
      await navigator.clipboard.writeText(v)
      setCopied('ok')
    } catch {
      setCopied('fail')
    }
  }
  const revokeToken = (x: ApiToken) => {
    if (!window.confirm(t('Отозвать токен «{name}» учетки {user}? Все, кто ходит с ним в API, сразу получат отказ.', { name: x.name, user: x.username })))
      return
    act(async () => {
      await revokeApiToken(x.id)
      if (issued?.id === x.id) setIssued(null)
      await loadTokens()
      return t('Токен «{name}» отозван.', { name: x.name })
    })
  }
  const remove = (u: UserCard) => {
    if (!window.confirm(t('Удалить учётку «{name}»?', { name: u.username }))) return
    act(async () => {
      await deleteUser(u.id)
      await load()
      setDraft(null)
      setSec('over')
    })
  }

  const when = (iso: string) =>
    new Date(iso).toLocaleString(uiLocale(), { day: '2-digit', month: '2-digit', year: 'numeric', hour: '2-digit', minute: '2-digit' })
  // в журнале без года: записи свежие, а узкая колонка даты влезает на телефоне
  const whenShort = (iso: string) =>
    new Date(iso).toLocaleString(uiLocale(), { day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit' })
  const ago = (iso: string) => {
    const a = sinceShort(iso, t)
    return a ? t('{a} назад', { a }) : t('только что')
  }
  const actText = (a: AuditEntry) => actLabel(a.action, t, a.target)
  const admins = users.filter((u) => u.role === 'admin')
  const with2fa = users.filter((u) => u.totp_enabled).length
  const nameBtn = (u: UserCard) => (
    <button className="us-row-name" onClick={() => go(`u${u.id}`)} title={t('открыть учетку')}>
      {u.username}
    </button>
  )
  const roleChip = (r: string) => <span className={`role-chip role-${r}`}>{t(ROLE_LABEL[r] ?? r)}</span>

  const logTable = (rows: AuditEntry[], who: boolean) => (
    <table className="sec-tbl">
      <thead>
        <tr>
          <th>{t('Когда')}</th>
          {who && <th>{t('Кто')}</th>}
          <th>{t('Что')}</th>
          <th className="hide-m">{t('Объект')}</th>
        </tr>
      </thead>
      <tbody>
        {rows.map((a) => (
          <tr key={a.id}>
            <td className="nowrap">{whenShort(a.ts)}</td>
            {who && (
              <td className="nowrap">
                {a.username || '-'}
                {a.as_user && <span className="muted small"> {t('от имени {user}', { user: a.as_user })}</span>}
                {a.via_api && <span className="muted small"> {t('по API-токену «{name}»', { name: a.via_api })}</span>}
              </td>
            )}
            <td className={FAIL_ACTS.has(a.action) ? 't-degraded' : ''}>
              {!who && a.as_user && <span className="muted small">{t('от имени {user}', { user: a.as_user })}: </span>}
              {!who && a.via_api && <span className="muted small">{t('по API-токену «{name}»', { name: a.via_api })}: </span>}
              {actText(a)}
              {a.detail && <span className="muted small"> · {a.detail}</span>}
            </td>
            <td className="hide-m mono muted small">{a.target}</td>
          </tr>
        ))}
      </tbody>
    </table>
  )

  const SECS: SecDef[] = [
    { id: 'over', label: 'Сводка', group: '' },
    ...users.map((u) => ({ id: `u${u.id}`, label: u.username, group: 'Учетки' })),
    { id: 'new', label: 'Новая учетка', group: 'Добавить' },
    { id: 'guard', label: 'Защита входа', group: 'Защита' },
    { id: 'reqs', label: 'Запросы к панели', group: 'Защита' },
    { id: 'tokens', label: 'API-токены', group: 'Защита' },
    { id: 'log', label: 'Журнал действий', group: 'Журнал' },
  ]
  const side: Record<string, string> = {}
  for (const u of users) side[`u${u.id}`] = t(ROLE_SHORT[u.role] ?? u.role)
  if (guard?.bans.length) side.guard = t('блок {n}', { n: guard.bans.length })
  if (preq?.active.length) side.reqs = t('сейчас {n}', { n: preq.active.length })
  const liveTokens = (tokens ?? []).filter((x) => x.status === 'active').length
  if (liveTokens) side.tokens = String(liveTokens)
  const cur = SECS.find((s) => s.id === sec) ?? SECS[0]

  const audit = ov?.audit ?? []
  const logRows = audit.filter(
    (a) =>
      (!logWho || a.username === logWho) &&
      (logKind === 'all' || (logKind === 'logins') === LOGIN_ACTS.has(a.action)),
  )
  const logNames = [...new Set(audit.map((a) => a.username).filter(Boolean))].sort()

  return (
    <div className="modal-backdrop">
      <div role="dialog" aria-labelledby={titleId} aria-modal="true" className="card modal alerts-modal" onClick={(e) => e.stopPropagation()}>
        <div className="al-head">
          <h3 id={titleId}>{t('Пользователи')}</h3>
          {ov && <span className="muted small">{t('учеток: {n}', { n: users.length })}</span>}
          <button className="ghost" onClick={close}>
            {t('Закрыть')}
          </button>
        </div>

        <div className="al-body">
          <CardNav secs={SECS} active={cur.id} info={{}} side={side} onGo={go} />
          <div className="al-main" ref={mainRef}>
            <div className="srv-main-head">
              <h4>
                {curUser ? curUser.username : t(cur.label)} {curUser && roleChip(curUser.role)}
                {curUser?.totp_enabled && <span className="type-chip">2FA</span>}
              </h4>
              {curUser && canImpersonate(curUser, meName) && impBtn(curUser, 'srv-head-btn')}
            </div>
            {!ov ? (
              err ? <p className="form-error">{err}</p> : <p className="muted small">{t('загрузка…')}</p>
            ) : (
              <div className="srv-sec">
                {cur.id === 'over' && (
                  <>
                    <p className="muted small al-lead">
                      {t('Роль - что можно менять, разделы - какие вкладки видны, группы - какие серверы и сайты доступны. "Все" - без ограничений.')}
                    </p>
                    <div className="net-tiles srv-tiles">
                      <NetTile
                        label={t('Учеток')}
                        value={String(users.length)}
                        sub={t('правка {e} · просмотр {v}', {
                          e: users.filter((u) => u.role === 'editor').length,
                          v: users.filter((u) => u.role === 'viewer').length,
                        })}
                      />
                      <NetTile label={t('С 2FA')} value={t('{n} из {m}', { n: with2fa, m: users.length })} sub={t('включает сам пользователь')} />
                      <button className="srv-tile-btn" onClick={() => go('guard')} title={t('к защите входа')}>
                        <NetTile
                          label={t('Неудачных входов за сутки')}
                          value={String(ov.fails_24h)}
                          sub={ov.fails_24h ? t('с адресов: {n}', { n: ov.fail_ips_24h }) : t('не было')}
                          tone={ov.fails_24h ? 'warn' : undefined}
                        />
                      </button>
                      {guard && (
                        <button className="srv-tile-btn" onClick={() => go('guard')} title={t('к защите входа')}>
                          <NetTile
                            label={t('Заблокированы сейчас')}
                            value={guard.bans.length ? guard.bans.map((b) => b.key).slice(0, 2).join(', ') : t('никто')}
                            sub={
                              guard.bans.length > 2
                                ? t('и еще {n}', { n: guard.bans.length - 2 })
                                : t('после {n} неудач за {w} мин, {ban}', {
                                    n: guard.max_failures,
                                    w: guard.window_minutes,
                                    ban: banWords(guard.ban_minutes, t),
                                  })
                            }
                            tone={guard.bans.length ? 'warn' : undefined}
                          />
                        </button>
                      )}
                      {!!preq?.active.length && (
                        <button className="srv-tile-btn" onClick={() => go('reqs')} title={t('к запросам к панели')}>
                          <NetTile
                            label={t('Левые запросы в панель')}
                            value={preq.active.map((a) => (a.servers.length === 1 ? a.servers[0].name : a.key)).slice(0, 2).join(', ')}
                            sub={preq.active.length > 2 ? t('и еще {n}', { n: preq.active.length - 2 }) : preq.active[0].what}
                            tone="bad"
                          />
                        </button>
                      )}
                    </div>
                    <div className="us-list">
                      {users.map((u) => (
                        <div key={u.id} className="us-row">
                          <div className="us-row-who">
                            {nameBtn(u)}
                            {roleChip(u.role)}
                            {u.totp_enabled && <span className="type-chip">2FA</span>}
                            {u.username === meName && <span className="us-row-me">{t('вы')}</span>}
                          </div>
                          <div className="us-row-acc">
                            {accessLines(u, t).map((x) => (
                              <div key={x}>{x}</div>
                            ))}
                          </div>
                          <div className="us-row-last">
                            {u.last_login ? ago(u.last_login) : t('не входил')}
                          </div>
                          <div className="us-row-act">{canImpersonate(u, meName) && impBtn(u, 'us-imp')}</div>
                        </div>
                      ))}
                    </div>
                  </>
                )}

                {curUser && d && (
                  <>
                    <p className="muted small al-lead">{t(ROLE_WHAT[curUser.role] ?? '')}</p>
                    <div className="ans-kv small">
                      <span className="muted">{t('Последний вход')}</span>
                      <span>
                        {curUser.last_login ? (
                          <>
                            {when(curUser.last_login)} <span className="muted">({ago(curUser.last_login)})</span>
                            {curUser.last_ip && <span className="mono muted"> · {curUser.last_ip}</span>}
                          </>
                        ) : (
                          <span className="muted">{t('еще не входил')}</span>
                        )}
                      </span>
                      <span className="muted">{t('Неудачных входов за сутки')}</span>
                      <span className={curUser.fails_24h ? 't-degraded' : ''}>{curUser.fails_24h}</span>
                      <span className="muted">2FA</span>
                      <span>
                        {curUser.totp_enabled ? t('включена') : <span className="muted">{t('не включена, включает сам пользователь в своем меню')}</span>}
                      </span>
                      <span className="muted">{t('Алерты в Telegram')}</span>
                      <span>{curUser.tg_linked ? t('привязаны') : <span className="muted">{t('не привязаны')}</span>}</span>
                      <span className="muted">{t('Действий за 30 дней')}</span>
                      <span>{curUser.actions_30d}</span>
                      <span className="muted">{t('Активных API-токенов')}</span>
                      <span>
                        {tokens === null ? '…' : activeTokens(curUser.id)}
                      </span>
                      <span className="muted">{t('Создана')}</span>
                      <span>{when(curUser.created_at)}</span>
                    </div>

                    <div className="srv-nav-grp rt-cap">{t('Доступ')}</div>
                    <label className="field us-role">
                      <span>{t('Роль')}</span>
                      <select value={d.role} onChange={(e) => patch({ role: e.target.value as Role })}>
                        <option value="viewer">{t('Только просмотр')}</option>
                        <option value="editor">{t('Правка')}</option>
                        <option value="admin">{t('Админ')}</option>
                      </select>
                    </label>
                    {d.role === 'viewer' && (
                      <label className="check-toggle us-logs">
                        <input type="checkbox" checked={d.can_read_logs} onChange={(e) => patch({ can_read_logs: e.target.checked })} />
                        <span>
                          <span>{t('Может читать логи контейнеров и подов')}</span>
                          <span className="muted small">{t('В логах бывают пароли и токены. Откроется и журнал systemd, менять учетка ничего не сможет.')}</span>
                        </span>
                      </label>
                    )}
                    {d.role !== 'admin' ? (
                      <>
                        <PickList
                          title="Разделы"
                          hint="не отмечено — доступны все"
                          all={SECTIONS}
                          value={d.sections}
                          onChange={(v) => patch({ sections: v })}
                          t={t}
                        />
                        <PickList
                          key={`s${curUser.id}`}
                          title="Группы серверов"
                          hint="не отмечено — видны все"
                          all={(groups?.servers ?? []).map((g) => ({ key: g, label: g }))}
                          empty={groupsNote}
                          value={d.server_groups}
                          onChange={(v) => patch({ server_groups: v })}
                          t={t}
                        />
                        <PickList
                          key={`c${curUser.id}`}
                          title="Группы сайтов"
                          hint="не отмечено — видны все"
                          all={(groups?.sites ?? []).map((g) => ({ key: g, label: g }))}
                          empty={groupsNote}
                          value={d.site_groups}
                          onChange={(v) => patch({ site_groups: v })}
                          t={t}
                        />
                      </>
                    ) : (
                      <p className="muted small">{t('Админу область не режется: он управляет учетками и может снять ее себе сам.')}</p>
                    )}

                    <div className="srv-nav-grp rt-cap">{t('Пароль')}</div>
                    <div className="rt-row">
                      <label className="field us-pw">
                        <span>{t('Новый пароль (мин. {n})', { n: MIN_PASSWORD_LEN })}</span>
                        <input type="password" value={pw} onChange={(e) => setPw(e.target.value)} autoComplete="new-password" />
                      </label>
                      <button className="ghost" onClick={() => resetPw(curUser)} disabled={busy || pw.length < MIN_PASSWORD_LEN}>
                        {t('Сбросить пароль')}
                      </button>
                    </div>

                    <div className="srv-nav-grp rt-cap">{t('Последние действия')}</div>
                    {(() => {
                      const mine = audit.filter((a) => a.username === curUser.username)
                      return mine.length ? (
                        <>
                          {logTable(mine.slice(0, 10), false)}
                          {mine.length > 10 && (
                            <button
                              className="ghost small"
                              onClick={() => {
                                go('log')
                                setLogWho(curUser.username)
                                setLogKind('all')
                              }}
                            >
                              {t('весь журнал учетки')} ›
                            </button>
                          )}
                        </>
                      ) : (
                        <p className="muted small">{t('В журнале записей нет.')}</p>
                      )
                    })()}

                    <div className="srv-nav-grp rt-cap">{t('Удаление')}</div>
                    {(() => {
                      const why =
                        curUser.username === meName
                          ? t('Свою учётку удалить нельзя')
                          : curUser.role === 'admin' && admins.length <= 1
                            ? t('Это последний администратор — панель останется без управления')
                            : ''
                      return (
                        <div className="ans-acts">
                          <button className="ghost danger-btn" disabled={!!why || busy} title={why} onClick={() => remove(curUser)}>
                            {t('Удалить учетку')}
                          </button>
                          {why && <span className="muted small">{why}</span>}
                        </div>
                      )
                    })()}
                  </>
                )}

                {cur.id === 'new' && (
                  <>
                    <p className="muted small al-lead">
                      {t('Только логин, пароль и роль. Какие разделы и группы видны - в карточке учетки после создания.')}
                    </p>
                    <div className="form-row us-form">
                      <label className="field">
                        <span>{t('Логин')}</span>
                        <input value={nName} onChange={(e) => setNName(e.target.value)} autoComplete="off" />
                      </label>
                      <label className="field">
                        <span>{t('Пароль (мин. {n})', { n: MIN_PASSWORD_LEN })}</span>
                        <input type="password" value={nPass} onChange={(e) => setNPass(e.target.value)} autoComplete="new-password" />
                      </label>
                    </div>
                    <label className="field us-role">
                      <span>{t('Роль')}</span>
                      <select value={nRole} onChange={(e) => setNRole(e.target.value as Role)}>
                        <option value="viewer">{t('Только просмотр')}</option>
                        <option value="editor">{t('Правка')}</option>
                        <option value="admin">{t('Админ')}</option>
                      </select>
                    </label>
                    <p className="muted small">{t(ROLE_WHAT[nRole])}</p>
                    <div className="ans-acts">
                      <button onClick={create} disabled={busy || !nName.trim() || nPass.length < MIN_PASSWORD_LEN}>
                        {busy ? t('…') : t('Создать')}
                      </button>
                    </div>
                  </>
                )}

                {cur.id === 'guard' &&
                  (guard && gd ? (
                    <LoginGuardSec guard={guard} draft={gd} onDraft={(x) => (setMsg(null), setGDraft((g) => edit(g, x, guardDraftOf(guard))))} onUnban={unban} busy={busy} t={t} />
                  ) : (
                    <p className="muted small">{t('загрузка…')}</p>
                  ))}

                {cur.id === 'reqs' &&
                  (preq ? <PanelRequestsSec data={preq} t={t} /> : <p className="muted small">{t('загрузка…')}</p>)}

                {cur.id === 'tokens' && (
                  <>
                    <p className="muted small al-lead">
                      {t('Токен дает скрипту или ИИ-агенту доступ к API панели с правами выбранной учетки: ее роль, разделы и группы. Права "чтение" запрещают любые изменения. Учетки, токены, сейф, вход и пароли бэкапов по токену закрыты всегда, пароли мониторов и токены ботов в ответах скрыты. Срок - до года. Подробнее - docs/api.md.')}
                    </p>
                    {issued && (
                      <div className="api-token-new">
                        <p className="t-degraded small">
                          {t('Токен «{name}» для {user}. Скопируйте его сейчас: больше панель его не покажет, хранится только хеш.', {
                            name: issued.name,
                            user: issued.username,
                          })}
                        </p>
                        <div className="agent-advice-cmd">
                          <pre>{issued.token}</pre>
                          <button className="ghost" onClick={() => copyToken(issued.token)}>
                            {copied === 'ok' ? t('Скопировано') : t('Копировать')}
                          </button>
                        </div>
                        {copied === 'fail' && (
                          <p className="form-error small">{t('Не удалось скопировать, выделите токен вручную')}</p>
                        )}
                        <p className="muted small">{t('Заголовок запроса: Authorization: Bearer <токен>')}</p>
                      </div>
                    )}
                    {tokens === null ? (
                      <p className="muted small">{t('загрузка…')}</p>
                    ) : tokens.length ? (
                      <table className="sec-tbl">
                        <thead>
                          <tr>
                            <th>{t('Имя')}</th>
                            <th>{t('Учетка')}</th>
                            <th>{t('Права')}</th>
                            <th className="hide-m">{t('Создан')}</th>
                            <th className="hide-m">{t('Истекает')}</th>
                            <th>{t('Последнее использование')}</th>
                            <th>{t('Статус')}</th>
                            <th />
                          </tr>
                        </thead>
                        <tbody>
                          {tokens.map((x) => (
                            <tr key={x.id} className={x.status === 'active' ? '' : 'muted'}>
                              <td>
                                {x.name}
                                <div className="mono muted small">{x.prefix}…</div>
                              </td>
                              <td className="nowrap">{x.username}</td>
                              <td>{t(SCOPE_LABEL[x.scope] ?? x.scope)}</td>
                              <td className="hide-m nowrap">
                                {whenShort(x.created_at)}
                                {x.created_by && <div className="muted small">{x.created_by}</div>}
                              </td>
                              <td className="hide-m nowrap">{x.expires_at ? whenShort(x.expires_at) : '-'}</td>
                              <td className="nowrap">
                                {x.last_used_at ? ago(x.last_used_at) : <span className="muted">{t('не использовался')}</span>}
                                {x.last_used_ip && <div className="mono muted small">{x.last_used_ip}</div>}
                              </td>
                              <td className={x.status === 'active' ? '' : 't-degraded'}>{t(TOKEN_STATUS[x.status] ?? x.status)}</td>
                              <td>
                                {x.status !== 'revoked' && (
                                  <button className="ghost small danger-btn" disabled={busy} onClick={() => revokeToken(x)}>
                                    {t('Отозвать')}
                                  </button>
                                )}
                              </td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    ) : (
                      <p className="muted small">{t('Токенов еще нет.')}</p>
                    )}

                    <div className="srv-nav-grp rt-cap">{t('Новый токен')}</div>
                    <div className="form-row us-form">
                      <label className="field">
                        <span>{t('Учетка')}</span>
                        <select value={tkUser} onChange={(e) => setTkUser(e.target.value)}>
                          <option value="">{t('выберите учетку')}</option>
                          {users.map((u) => (
                            <option key={u.id} value={String(u.id)} disabled={u.role === 'admin' && u.username !== meName}>
                              {u.username} ({t(ROLE_SHORT[u.role] ?? u.role)})
                              {activeTokens(u.id) ? ' - ' + t('активных токенов: {n}', { n: activeTokens(u.id) }) : ''}
                            </option>
                          ))}
                        </select>
                      </label>
                      <label className="field">
                        <span>{t('Имя токена')}</span>
                        <input value={tkName} maxLength={64} onChange={(e) => setTkName(e.target.value)} placeholder="ai-bot" autoComplete="off" />
                      </label>
                    </div>
                    <div className="form-row us-form">
                      <label className="field">
                        <span>{t('Права')}</span>
                        <select value={tkScope} onChange={(e) => setTkScope(e.target.value as ApiTokenScope)}>
                          <option value="read">{t('чтение')}</option>
                          <option value="write">{t('чтение и запись')}</option>
                        </select>
                      </label>
                      <label className="field">
                        <span>{t('Срок, дней (до {n})', { n: TOKEN_DAYS_MAX })}</span>
                        <input
                          type="number"
                          min={1}
                          max={TOKEN_DAYS_MAX}
                          value={tkDays}
                          onChange={(e) => setTkDays(e.target.value)}
                        />
                      </label>
                    </div>
                    <div className="form-row us-form">
                      <label className="field">
                        <span>{t('Текущий пароль')}</span>
                        <input type="password" value={tkPass} onChange={(e) => setTkPass(e.target.value)} autoComplete="current-password" />
                      </label>
                      {me2fa && (
                        <label className="field">
                          <span>{t('Код 2FA')}</span>
                          <input value={tkOtp} inputMode="numeric" maxLength={8} onChange={(e) => setTkOtp(e.target.value)} autoComplete="one-time-code" />
                        </label>
                      )}
                    </div>
                    <p className="muted small">
                      {t('Токен на учетку другого администратора выпускает только он сам. Токены учетки и выпущенные ею отзываются, когда админ сбрасывает ей пароль.')}
                    </p>
                    <p className="muted small">
                      {tkScope === 'write'
                        ? t('Запись - в пределах роли учетки: у учетки только для просмотра токен все равно только читает.')
                        : t('Только чтение: любые изменения по этому токену получат отказ.')}
                    </p>
                    <div className="ans-acts">
                      <button onClick={issueToken} disabled={busy || !tkUser || !tkName.trim() || !tkDaysOk || !tkPass || (me2fa && !tkOtp.trim())}>
                        {busy ? t('…') : t('Выпустить токен')}
                      </button>
                      {!tkDaysOk && <span className="form-error small">{t('Срок - целое число дней от 1 до {n}', { n: TOKEN_DAYS_MAX })}</span>}
                    </div>
                  </>
                )}

                {cur.id === 'log' && (
                  <>
                    <p className="muted small al-lead">
                      {t('Кто и что менял в панели, входы и неудачные попытки. Показаны последние {n} записей.', { n: audit.length })}
                    </p>
                    <div className="rt-row">
                      <div className="win-switch">
                        {(
                          [
                            ['all', 'Все'],
                            ['changes', 'Изменения'],
                            ['logins', 'Входы'],
                          ] as const
                        ).map(([k, l]) => (
                          <button key={k} className={`win-btn${logKind === k ? ' win-btn-active' : ''}`} onClick={() => setLogKind(k)}>
                            {t(l)}
                          </button>
                        ))}
                      </div>
                      <label className="field rt-days us-who">
                        <span>{t('Кто')}</span>
                        <select value={logWho} onChange={(e) => setLogWho(e.target.value)}>
                          <option value="">{t('все')}</option>
                          {logNames.map((n) => (
                            <option key={n} value={n}>
                              {n}
                            </option>
                          ))}
                        </select>
                      </label>
                    </div>
                    {logRows.length ? (
                      logTable(logRows.slice(0, 200), !logWho)
                    ) : (
                      <p className="muted small">{t('Записей нет.')}</p>
                    )}
                    {logRows.length > 200 && <p className="muted small">{t('Показаны первые 200 из {n}.', { n: logRows.length })}</p>}
                  </>
                )}
              </div>
            )}
          </div>
        </div>

        <div className="al-foot">
          {err && ov ? (
            <span className="form-error small">{err}</span>
          ) : msg ? (
            <span className="form-ok small">{msg}</span>
          ) : dirty ? (
            <span className="al-dirty small">
              <span className="lk-dot lk-dot-warn" />
              {t('Есть несохраненные изменения')} · {curUser ? curUser.username : t('Защита входа')}
            </span>
          ) : ov ? (
            <span className="muted small">
              {t('Админов: {n}', { n: admins.length })}
              {meName ? ` · ${t('вы: {u}', { u: meName })}` : ''}
            </span>
          ) : null}
          <span className="al-foot-btns">
            {dirty && (
              <button className="ghost" onClick={() => (setDraft(null), setGDraft(null))} disabled={busy}>
                {t('Отмена')}
              </button>
            )}
            {curUser && (
              <button onClick={saveAccess} disabled={!dirty || busy}>
                {busy ? t('…') : t('Сохранить')}
              </button>
            )}
            {cur.id === 'guard' && guard && (
              <button onClick={saveGuard} disabled={!gDirty || busy}>
                {busy ? t('…') : t('Сохранить')}
              </button>
            )}
          </span>
        </div>
      </div>
    </div>
  )
}
