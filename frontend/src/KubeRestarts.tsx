import { useState } from 'react'
import { muteServerKeys, type KubeLast, type KubeRestartPod, type KubeRestarts, type Server } from './api'
import { uiLocale, useI18n } from './i18n'
import { copyText } from './clipboard'
import { LockedLogs } from './LogsLocked'
import { shortList } from './serverUtils'
import { KUBE_NAME_RE } from './shell'

// Раздел "Перезапуски" окна кластера: сюда ведет алерт kube_restarts. У каждого пода, который
// перезапускался за сутки, - когда, как кончился прошлый запуск (OOMKilled при лимите, убит по
// пробе, exit 1 и строка лога), лог прошлого запуска и готовые команды kubectl. Пачки (поды
// разных ворклоадов разом) - отдельным блоком: это беда ноды или kube-api, а не подов.

// с этой версии агент присылает прошлое завершение пода и умеет лог прошлого запуска (logs_prev)
export const PREV_LOGS_AGENT = '2.43'
const BURSTS_MUTE = 'restarts:bursts'

function verAtLeast(a: string | undefined | null, b: string): boolean {
  if (!a) return false
  const pa = a.split('.').map((x) => parseInt(x, 10) || 0)
  const pb = b.split('.').map((x) => parseInt(x, 10) || 0)
  for (let i = 0; i < Math.max(pa.length, pb.length); i++) {
    if ((pa[i] ?? 0) !== (pb[i] ?? 0)) return (pa[i] ?? 0) > (pb[i] ?? 0)
  }
  return true
}

const hhmm = (d: Date) => d.toLocaleTimeString(uiLocale(), { hour: '2-digit', minute: '2-digit' })

// kubectl так, как он есть на ноде: у k0s и microk8s - своей подкомандой
export function kubectlOf(flavor?: string): string {
  return flavor === 'k0s' ? 'sudo k0s kubectl' : flavor === 'microk8s' ? 'microk8s kubectl' : 'kubectl'
}

function CopyCmd({ text }: { text: string }) {
  const { t } = useI18n()
  const [copied, setCopied] = useState(false)
  return (
    <div className="agent-advice-cmd">
      <pre>{text}</pre>
      <button
        className="ghost small"
        onClick={async () => {
          if (!(await copyText(text))) return
          setCopied(true)
          window.setTimeout(() => setCopied(false), 1500)
        }}
      >
        {copied ? t('Скопировано') : t('Копировать')}
      </button>
    </div>
  )
}

// подробности прошлого завершения, которых нет в одной строке причины
function lastDetails(l: KubeLast, t: (k: string, p?: Record<string, string | number>) => string): string[] {
  const out = [t('контейнер {c}', { c: l.c })]
  if (l.r) out.push(`${l.r}, exit ${l.x}`)
  if (l.t) out.push(t('завершился в {t}', { t: hhmm(new Date(l.t * 1000)) }))
  if (l.lim && l.r !== 'OOMKilled') out.push(t('лимит памяти {v}', { v: l.lim }))
  return out
}

function RestartRow({
  server: s,
  p,
  flavor,
  canAct,
  busy,
  onPrevLogs,
  onMute,
}: {
  server: Server
  p: KubeRestartPod
  flavor?: string
  canAct: boolean
  busy: boolean
  onPrevLogs?: () => void
  onMute: (on: boolean) => void
}) {
  const { t } = useI18n()
  const hot = p.alert && !p.muted
  const tone = hot ? 't-degraded' : 't-up'
  const times = p.times.slice().reverse()
  const kc = kubectlOf(flavor)
  const c = p.last?.c ? ` -c ${p.last.c}` : ''
  // имена с ноды: команду даем, только если они похожи на имена Kubernetes
  const named = [p.ns, p.name, ...(p.last?.c ? [p.last.c] : [])].every((x) => KUBE_NAME_RE.test(x))
  const cmds = `${kc} -n ${p.ns} logs ${p.name}${c} --previous --tail 100\n${kc} -n ${p.ns} describe pod ${p.name}`
  const prevOk = verAtLeast(s.agent_version, PREV_LOGS_AGENT)
  return (
    <div className={`loc-res docker-row job-row ${tone}`}>
      <div className="job-main">
        <span className={`lk-dot ${hot ? 'lk-dot-warn' : 'lk-dot-ok'}`} />
        <div className="docker-c-main">
          <div className="docker-c-name mono">
            {p.name}
            <span className="muted small"> · {p.ns}</span>
            <span className={`type-chip${hot ? ' t-degraded' : ''}`}>⟳ {t('{d} за сутки', { d: p.n })}</span>
            {p.solo < p.n && (
              <span className="type-chip" title={t('Перезапуски вместе с подами других ворклоадов: беда ноды или kube-api, в счет пода не идут')}>
                {t('в пачках: {n}', { n: p.n - p.solo })}
              </span>
            )}
            {p.muted && <span className="type-chip">🔕 {t('не алертит')}</span>}
          </div>
          <div className="docker-c-img mono muted small">
            {t('когда: {list}', { list: shortList(times.map((x) => hhmm(new Date(x))), t, 12) })}
          </div>
        </div>
        <div className={`docker-c-status mono small ${tone}`}>
          {hot
            ? t('повод для алерта')
            : p.alert
              ? t('заглушен')
              : p.kind === 'exit0'
                ? t('плановый')
                : p.wait
                  ? t(p.rollout ? 'выкатка, ждем до {t}' : 'новый под, ждем до {t}', { t: hhmm(new Date(p.wait)) })
                  : t('реже порога')}
        </div>
      </div>
      <div className="job-log">
        {p.why ? (
          <div className="small">{p.why}</div>
        ) : (
          <div className="muted small">
            {prevOk
              ? t('Причину прошлого завершения агент еще не прислал.')
              : t('Причину прошлого завершения присылает агент {v} и новее, у этой ноды {cur}. Пока смотрите командами ниже.', {
                  v: PREV_LOGS_AGENT,
                  cur: s.agent_version || '?',
                })}
          </div>
        )}
        {p.last && <div className="muted small mono">{lastDetails(p.last, t).join(' · ')}</div>}
        {p.last?.log && (!p.why.includes(p.last.log.slice(0, 40)) || p.last.log.length > 140) && (
          <pre className="web-err-lines mono">{p.last.log}</pre>
        )}
        {p.last?.probe && p.last.pmsg && p.last.pmsg.length > 100 && <pre className="web-err-lines mono">{p.last.pmsg}</pre>}
        <div className="job-log-head small">
          {prevOk && s.online && onPrevLogs ? (
            <button className="ghost small" onClick={onPrevLogs}>
              📄 {t('Лог прошлого запуска')}
            </button>
          ) : prevOk && s.online ? (
            <LockedLogs className="ghost small">📄 {t('Лог прошлого запуска')}</LockedLogs>
          ) : (
            <span className="muted">{t('Лог прошлого запуска и описание пода:')}</span>
          )}
          {canAct && (p.alert || p.muted) && (
            <button className="ghost small" disabled={busy} onClick={() => onMute(!p.muted)}>
              {p.muted ? t('Снова алертить') : `🔕 ${t('Не алертить о перезапусках')}`}
            </button>
          )}
        </div>
        {named ? <CopyCmd text={cmds} /> : <div className="muted small">{t('Имя пода, контейнера или namespace не похоже на имя Kubernetes, команды не показаны.')}</div>}
      </div>
    </div>
  )
}

export function KubeRestartsSec({
  server: s,
  data,
  flavor,
  canAct,
  onPrevLogs,
  onChanged,
}: {
  server: Server
  data: KubeRestarts
  flavor?: string
  canAct: boolean
  onPrevLogs?: (p: KubeRestartPod) => void // нет - логи закрыты учетке, кнопка приглушена
  onChanged: () => void
}) {
  const { t } = useI18n()
  const [busy, setBusy] = useState<string | null>(null)
  const [err, setErr] = useState<string | null>(null)
  const mutes = s.alert_mutes ?? []
  const setMute = async (key: string, on: boolean) => {
    setBusy(key)
    setErr(null)
    try {
      await muteServerKeys(s.id, on ? [key] : [], on ? [] : [key])
      onChanged()
    } catch (e) {
      setErr(e instanceof Error ? e.message : t('Ошибка'))
    } finally {
      setBusy(null)
    }
  }
  const bursts = data.bursts.slice().reverse()
  const burstsHot = bursts.length >= data.burst_min
  const burstsMuted = mutes.includes(BURSTS_MUTE)
  return (
    <div className="srv-sec">
      <p className="muted small kube-hint">
        {t('Поды, которые перезапускались за сутки. В Telegram: OOMKilled от 3 раз, падения и убийства по пробе от 5, пачки от {n}. Выход с кодом 0 - плановый, только здесь.', { n: data.burst_min })}{' '}
        {t('Новый под первые полчаса не алертит, а пока рядом работает прошлая ревизия - час: так идет выкатка. Падает и после - алерт.')}
      </p>
      {bursts.length > 0 && (
        <div className={burstsHot && !burstsMuted ? 'net-prob' : 'net-note'}>
          <div>{t('Пачек за сутки: {n}: поды разных ворклоадов перезапускались разом, подвисала нода', { n: bursts.length })}</div>
          <div className="fix-do">{t('Чинить ноду, а не поды: нагрузка, память, диск под etcd')}</div>
          <div className="mono small kube-bursts">
            {bursts.slice(0, 8).map((b) => (
              <div key={b.t}>
                {hhmm(new Date(b.t))} - {shortList(b.pods.map((x) => x.split('/')[1] ?? x), t, 4)}
                {b.psi && ` (${t('ждали: CPU {c}%, память {m}%, диск {d}%', {
                  c: Math.round(b.psi.c),
                  m: Math.round(Math.max(b.psi.ms, b.psi.mf)),
                  d: Math.round(Math.max(b.psi.is, b.psi.if)),
                })})`}
              </div>
            ))}
          </div>
          <details className="fix-more">
            <summary>{t('подробнее')}</summary>
            <div>{t('В эти минуты на ноде было давление или поды упали по таймауту пробы и kube-api (leader election lost). Плановый выход с кодом 0 и заглушенные поды в пачки не идут.')}</div>
          </details>
          {canAct && burstsHot && (
            <button className="ghost small" disabled={busy === BURSTS_MUTE} onClick={() => setMute(BURSTS_MUTE, !burstsMuted)}>
              {burstsMuted ? t('Снова алертить о пачках') : `🔕 ${t('Не алертить о пачках')}`}
            </button>
          )}
        </div>
      )}
      {err && <p className="form-error">{err}</p>}
      <div className="loc-results docker-clist">
        {data.pods.map((p) => (
          <RestartRow
            key={`${p.ns}/${p.name}`}
            server={s}
            p={p}
            flavor={flavor}
            canAct={canAct}
            busy={busy === p.mute}
            onPrevLogs={onPrevLogs && (() => onPrevLogs(p))}
            onMute={(on) => setMute(p.mute, on)}
          />
        ))}
      </div>
    </div>
  )
}
