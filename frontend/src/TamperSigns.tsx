import { useState } from 'react'
import { acceptTamper, type Check, type TamperSign } from './api'
import { uiLocale, useI18n } from './i18n'
import { fmtBytes } from './units'
import { fileNote, phpTitle } from './WebFiles'

// Раздел карточки сайта "Признаки взлома" (backend app/tamper.py): что именно не так, с какого
// времени. На каждом признаке "это ок" (все, что в нем сейчас, в базу) и "отложить 7 дн";
// появится новое - признак загорится снова, но только с новым. Несколько доменов или версий -
// заголовок группы и строки с кнопкой на одну. Сильные признаки красным, слабые желтым;
// "Разобрались" - все текущее как норма. Признаки, у которых причина ушла, пропадают сами.

// сколько внешних доменов видно сразу, остальные - кнопкой "еще N"
const DOMS_SHOWN = 6

const ICON: Record<string, string> = { empty: '📄', bot: '🤖', php: '🐘', title: '📝', dom: '🌐', edit: '✏️', old: '🧩' }

type T = (k: string, p?: Record<string, string | number>) => string

const fmtDateTime = (ts: string) =>
  new Date(ts).toLocaleString(uiLocale(), { day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit' })

const size = (n?: number | null) => (n == null ? '?' : fmtBytes(n))

// главная правда стала меньше в разы (как shrank в app/tamper.py), а не только потеряла title
const shrank = (s: TamperSign) => Number(s.was) >= 2048 && (s.size ?? 0) * 5 <= Number(s.was)

function signText(s: TamperSign, t: T): [string, string] {
  if (s.key === 'empty') {
    const sizes = t('{size} вместо {was}', { size: size(s.size), was: size(Number(s.was)) })
    const was = s.title ? t('title был "{title}"', { title: s.title }) : ''
    return shrank(s) ? [t('Главная опустела'), subOf(sizes, was)] : [t('С главной пропал title'), subOf(was, sizes)]
  }
  if (s.key === 'title') return [t('Сменился title'), t('было "{was}", стало "{title}"', { was: String(s.was ?? ''), title: s.title ?? '' })]
  if (s.key === 'bot')
    return [t('Googlebot видит другую страницу'), t('у бота "{title}", {size}; у людей {human}', {
      title: s.title ?? '', size: size(s.size), human: size(s.human),
    })]
  if (s.key === 'dom') return [t('Новый внешний домен {d}', { d: s.domain ?? '' }), whereOf(s.src ?? '', t)]
  if (s.key === 'php' || s.key === 'edit') {
    const files = s.files ?? []
    const more = (s.n ?? files.length) - files.length
    // по файлу почему улика, владелец, когда; у старых признаков только пути
    const items = s.items ?? []
    const list = items.length
      ? items.slice(0, 5).map((f) => { const n = fileNote(f, t); return n ? `${f.p} (${n})` : f.p }).join('; ')
      : files.join(', ')
    return [s.key === 'php' ? phpTitle(items.length ? items : files.map((p) => ({ p, since: '' })), t) : t('Файлы кода изменились не через git/деплой'), subOf(
      list + (more > 0 ? ' ' + t('и еще {n}', { n: more }) : ''),
      s.where ? t('на {where}', { where: s.where }) : '',
    )]
  }
  if (s.eol) return [t('{what} без поддержки', { what: s.what ?? '' }), t('ветка больше не получает исправлений')]
  return [t('{what} с дырой', { what: s.what ?? '' }), s.fix ? t('исправлено в {v}', { v: s.fix }) : '']
}

function subOf(...parts: string[]): string {
  return parts.filter(Boolean).join(', ')
}

function whereOf(src: string, t: T): string {
  if (src === 'script' || src === 'iframe') return t('{tag} на странице', { tag: src })
  if (src === 'inline') return t('в скрипте на странице')
  return src ? t('в {file}', { file: src }) : ''
}

// группа из нескольких строк (домены, версии): заголовок с кнопками на всю группу
function groupText(rows: TamperSign[], t: T): [string, string] {
  if (rows[0].key === 'dom') {
    const srcs = [...new Set(rows.map((s) => s.src ?? ''))]
    return [t('Новые внешние домены'), srcs.length === 1 ? whereOf(srcs[0], t) : '']
  }
  return [t('Версии с дырами'), '']
}

// строки view идут по признакам подряд: один признак - одна группа
function groupsOf(signs: TamperSign[]): TamperSign[][] {
  const out: TamperSign[][] = []
  for (const s of signs) {
    const last = out[out.length - 1]
    if (last && last[0].key === s.key) last.push(s)
    else out.push([s])
  }
  return out
}

export function TamperSigns({ check, canEdit, onChanged }: { check: Check; canEdit: boolean; onChanged: () => void }) {
  const { t } = useI18n()
  const [busy, setBusy] = useState('')
  const [err, setErr] = useState('')
  const [allDoms, setAllDoms] = useState(false)
  const v = check.tamper
  const act = async (key: string, arg = '', mode: '' | 'later' = '') => {
    setBusy(key + arg + mode)
    setErr('')
    try {
      await acceptTamper(check.id, key, arg, mode)
      onChanged()
    } catch (e) {
      setErr(String((e as Error).message || e))
    } finally {
      setBusy('')
    }
  }
  if (!v) return <div className="muted small">{t('Еще не разбирали: главную открываем раз в час, когда сайт отвечает.')}</div>
  const n = v.signs.length
  const wpReview = v.wp_review ?? []
  const wpLocal = v.wp_local
  // что видно снаружи; версия, по которой есть признак "с дырой", подсвечена как сам признак
  const engs = [v.engine.wp ? `WordPress ${v.engine.wp}` : v.engine.gen ?? '', v.engine.php ? `PHP ${v.engine.php}` : ''].filter(Boolean)
  const holes = new Set(v.signs.filter((s) => s.key === 'old').map((s) => s.what))
  const doms = allDoms ? v.domains : v.domains.slice(0, DOMS_SHOWN)
  const moreDoms = v.domains.length - doms.length
  return (
    <div className="tamper">
      {v.level === 'hack' && (
        <div className="tamper-banner tamper-banner-bad">
          <span className="tamper-ico">🕵️</span>
          <span className="tamper-txt">
            <b>{t('Похоже на взлом')}</b>
            <span className="muted small">{t('Сильные признаки пропадут сами, когда сайт вылечат. "Разобрались" принимает текущее как норму.')}</span>
          </span>
          {canEdit && (
            <button disabled={!!busy} onClick={() => act('all')}>{t('Разобрались')}</button>
          )}
        </div>
      )}
      {v.level === 'one' && (
        <div className="tamper-banner tamper-banner-warn">
          <span className="tamper-ico">🕵️</span>
          <span className="tamper-txt">
            <b>{t('Один признак')}</b>
            <span className="muted small">{t('Сам по себе не взлом, но надо глянуть.')}</span>
          </span>
        </div>
      )}
      {wpReview.length > 0 && (
        <div className="tamper-banner tamper-banner-warn">
          <span className="tamper-ico">🧩</span>
          <span className="tamper-txt">
            <b>{t('Нужна локальная перепроверка версии WordPress')}</b>
            {wpReview.map(({ what, observed_at }) => (
              <span key={what} className="muted small">
                {t('Исторический сигнал о версии {what} по внешнему осмотру', { what })}
                {observed_at && ` · ${fmtDateTime(observed_at)}`}
              </span>
            ))}
            <span className="muted small">{t('Нужен свежий отчет файлов сайта от назначенного агента для точного домена.')}</span>
          </span>
        </div>
      )}
      {groupsOf(v.signs).map((rows) => {
        const s = rows[0]
        const many = rows.length > 1
        const [what, sub] = many ? groupText(rows, t) : signText(s, t)
        const since = rows.map((r) => r.since ?? '').filter(Boolean).sort()[0]
        return (
          <div key={s.key} className="tamper-group">
            <div className="tamper-row">
              <span className={`lk-dot ${s.strong ? 'lk-dot-bad' : 'lk-dot-warn'}`} />
              <span className="tamper-ico">{ICON[s.key] ?? '⚠️'}</span>
              <span className="tamper-txt">
                {what}
                {sub && <span className="muted small mono-ish">{sub}</span>}
              </span>
              {since && <span className="muted small tamper-when">{t('с {t}', { t: fmtDateTime(since) })}</span>}
              {canEdit && (
                // на весь признак: в базу все, что в нем сейчас; новое потом загорится само
                <span className="tamper-acts">
                  <button className="ghost small" disabled={!!busy} onClick={() => act(s.key)}>{t('это ок')}</button>
                  <button className="ghost small" disabled={!!busy} onClick={() => act(s.key, '', 'later')}>{t('отложить 7 дн')}</button>
                </span>
              )}
            </div>
            {many && rows.map((r) => {
              const [rw, rs] = r.key === 'dom' ? [r.domain ?? '', whereOf(r.src ?? '', t)] : signText(r, t)
              return (
                <div key={r.arg} className="tamper-row tamper-sub">
                  <span className="tamper-txt">
                    {rw}
                    {rs && rs !== sub && <span className="muted small mono-ish">{rs}</span>}
                  </span>
                  {r.since && r.since !== since && (
                    <span className="muted small tamper-when">{t('с {t}', { t: fmtDateTime(r.since) })}</span>
                  )}
                  {canEdit && (
                    <button className="ghost small" disabled={!!busy} onClick={() => act(r.key, r.arg)}>
                      {r.key === 'dom' ? t('это наше') : t('это ок')}
                    </button>
                  )}
                </div>
              )
            })}
          </div>
        )
      })}
      {v.wall && (
        // страница проверки не база и не разбор: признаков по главной нет, пока анти-бот не пустит
        <div className="tamper-banner tamper-banner-info">
          <span className="tamper-ico">🛡️</span>
          <span className="tamper-txt">
            <b>{t('Главная за JS-проверкой анти-бота')}</b>
            <span className="muted small">
              {subOf(t('содержимое не проверить, пока проверка не пропустит панель'), v.wall.who,
                v.wall.cookie ? t('кука {c}', { c: v.wall.cookie }) : '',
                v.wall.since ? t('с {t}', { t: fmtDateTime(v.wall.since) }) : '')}
            </span>
          </span>
        </div>
      )}
      {n === 0 && !v.wall && wpReview.length === 0 && <div className="small">{t('Признаков нет.')}</div>}
      <div className="tamper-facts">
        {(v.base.title || v.base.size != null) && (
          // эталон целиком из базы: title и размер одной страницы
          <>
            <span className="tamper-k">{t('Эталон главной')}</span>
            <span className="tamper-v">
              {v.base.title || <span className="muted">{t('без title')}</span>} <span className="muted">· {size(v.base.size)}</span>
            </span>
          </>
        )}
        <span className="tamper-k">{t('Внешние домены')}</span>
        <span className="tamper-v tamper-chips">
          {doms.map((d) => <span key={d} className="type-chip">{d}</span>)}
          {moreDoms > 0 && (
            <button className="type-chip tamper-more" onClick={() => setAllDoms(true)}>{t('еще {n}', { n: moreDoms })}</button>
          )}
          {v.domains.length === 0 && <span className="muted">{t('нет')}</span>}
        </span>
        {engs.length > 0 && (
          <>
            <span className="tamper-k">{t(check.probe_local ? 'Последний внешний осмотр' : 'Видно снаружи')}</span>
            <span className="tamper-v tamper-chips">
              {engs.map((e) => <span key={e} className={`type-chip${holes.has(e) ? ' tamper-chip-warn' : ''}`}>{e}</span>)}
            </span>
          </>
        )}
        {wpLocal && (
          <>
            <span className="tamper-k">{t('Версия ядра на сервере')}</span>
            <span className="tamper-v muted small">
              {wpLocal.vulnerable ? t('{what} с дырой', { what: `WordPress ${wpLocal.version}` }) : `WordPress ${wpLocal.version}`}
              {` · ${fmtDateTime(wpLocal.at)}`}
              {!wpLocal.fresh && ` · ${t('нужна повторная проверка')}`}
            </span>
          </>
        )}
        {v.last_at && (
          <>
            <span className="tamper-k">{t('Разобрано')}</span>
            <span className="tamper-v muted small">{fmtDateTime(v.last_at)}</span>
          </>
        )}
      </div>
      {v.err && <div className="muted small">{t('Последний разбор не удался: {err}', { err: v.err })}</div>}
      {err && <div className="form-error">{err}</div>}
    </div>
  )
}
