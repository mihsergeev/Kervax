import { useCallback, useEffect, useId, useRef, useState, type ReactNode } from 'react'
import { cleanText } from './shell'
import {
  ApiError,
  checksOverview,
  getAgentRelease,
  alertCoverage,
  fixAlertCoverage,
  applyLocalProbe,
  listServers,
  localProbeSuggestions,
  muteServerKeys,
  muteServerServices,
  retireListeningPort,
  snoozeServer,
  snoozeServerAlert,
  type Check,
  type LocalProbeSuggestion,
  type MuteWarning,
  type Server,
  dropCheckKnown,
  dropServerKnown,
  setServerKnown,
  ackChanges,
  setServerFixed,
  type KnownIssue,
} from './api'
import type { Section } from './App'
import { dockerCount, kubeCount, backupAlive, backupDest, backupDestWhere, backupWindowNote, dbAuditNames, knownText, dockRiskText, knownActive, proxyBuilt, shortList, sinceShort, srvIssues, srvKnown, srvServicesMuted, knownMeta, tallyTile, type TallyTile } from './serverUtils'
import { RecheckButton, RecheckSummary, recheckKey, recheckUnavailable, useAlertRechecks, type RecheckRef } from './AlertRecheck'
import { KnownDialog } from './KnownDialog'
import { FIX_KINDS } from './FixedDialog'
import { LEAK_MUTE, LISTEN_MUTE, RESTARTS_MUTE, OOM_MUTE, collectMutes, isDecision, kindLabel, liftMute, muteDate, muteLiveText, muteQuiet, oomCulpritLabel, withLive, type MuteItem } from './mutes'
import { uiLocale, useI18n } from './i18n'
import { agentText } from './backendText'
import { toastError } from './toast'
import { registrableDomain } from './checkUtils'
import { ExpirySnoozePick, ExpirySnoozeState, expEntry, expHidden, expiredDomainMuted, expSnoozeTip } from './ExpirySnooze'
import { useAuth } from './auth'
import { IconBackups, IconDocker, IconKube, IconServers, IconSites } from './icons'
import { CountryFlag } from './CountryFlag'
import { ActGroup } from './ActGroup'
import { HomeIssueMember } from './HomeIssueMember'
import { grpLabel, grpMuteTip } from './homeGroups'
import { HomeDomainSuggestions, useDomainSuggestions } from './HomeDomainSuggestions'
import type { BulkMute, HomeArea, HomeBlock, HomeFailure, HomeModel, HomeView, MapObject, MuteTarget, QueueIssue, QueueRow } from './homeView'
import { bulkPlan, byServer, foldedSites, objectArea, visibleObjects } from './homeView'
import { HomeCommand } from './HomeCommand'
import { HomeMap } from './HomeMap'
import { HomeInbox } from './HomeInbox'
import { backupProblems, dockerProblems, type ProbItem } from './sectionIssues'
import { AgentUpdRow, HelperUpdRow, UpdateAllButton, agentBehind, rolloutHosts as fleetHosts, useFleetRollout } from './FleetUpdate'
import { browserEnv, startTicker } from './poll'

const QUEUE_PREVIEW_LIMIT = 110
const SIGNAL_PREVIEW_LIMIT = 82

function queuePreview(text: string, limit = QUEUE_PREVIEW_LIMIT): string {
  const chars = Array.from(text.replace(/\s+/g, ' ').trim())
  if (chars.length <= limit) return chars.join('')
  const preview = chars.slice(0, limit - 1).join('')
  const space = preview.lastIndexOf(' ')
  return `${space >= limit / 2 ? preview.slice(0, space) : preview}…`
}

function queueSignalPreview(text: string, kind: string, t: T): string {
  // В отчётах воркеров и cron вывод процесса и команда идут отдельной строкой после сигнала.
  const signal = text.trim().split(/\r?\n/, 1)[0]
  if (kind === 'workers') {
    const worker = /^воркер (.+?) \([^)]*\) (.+)$/.exec(signal)
    if (worker) {
      const name = queuePreview(worker[1], 32)
      const reason = worker[2].split(', ', 1)[0]
      return queuePreview(t('Воркер {name} · {reason}', { name, reason: t(reason) }), SIGNAL_PREVIEW_LIMIT)
    }
  }
  return queuePreview(signal, SIGNAL_PREVIEW_LIMIT)
}

function HomeQueueSignal({ signal, name, fullSignal, age, country, context }: {
  signal: string; name: string; fullSignal?: string; age?: string; country?: string; context?: ReactNode
}) {
  return (
    <>
      <b className="home-queue-entry-title" title={fullSignal}>{signal}</b>
      <span className="home-queue-entry-meta muted">
        <CountryFlag code={country} />{country && ' '}
        {name && <span className="home-queue-entry-object">{name}</span>}
        {age && <span className="home-queue-entry-age">{name && ' · '}{age}</span>}
        {context}
      </span>
    </>
  )
}

function HomeQueueEntry({ name, children, onOpen, dot, icon, actions, details, className = '' }: {
  name: string; children: ReactNode; onOpen: () => void; dot?: string; icon?: string; actions?: ReactNode
  details?: string; className?: string
}) {
  const { t } = useI18n()
  const [expanded, setExpanded] = useState(false)
  const id = useId()
  return (
    <div className="home-queue-entry">
      <div className={`home-attention-row home-queue-row${className ? ` ${className}` : ''}`}>
        <button type="button" className="home-queue-target" onClick={onOpen} title={name || undefined}>
          {dot !== undefined && <span className={`lk-dot ${dot}`} aria-hidden="true" />}
          {icon && <span className="home-attention-ico" aria-hidden="true">{icon}</span>}
          <span className="home-attention-txt">{children}</span>
          <span className="home-open" aria-hidden="true">→</span>
        </button>
        {actions}
        {details && (
          <button type="button" className="ghost small home-queue-detail-toggle" aria-expanded={expanded}
            aria-controls={id} onClick={() => setExpanded((open) => !open)}>
            {expanded ? t('Свернуть подробности') : t('Подробности')}
          </button>
        )}
      </div>
      {details && <div id={id} className="home-queue-detail" hidden={!expanded}>{details}</div>}
    </div>
  )
}

function useOverviewSource<T>(request: (signal?: AbortSignal) => Promise<T>, onUnauthorized: () => void) {
  const [state, setState] = useState<{ data: T | null; updatedAt: number | null; failed: boolean }>({
    data: null, updatedAt: null, failed: false,
  })
  const sequence = useRef(0)
  const applied = useRef(0)
  // poll - опрос с обрывом по сроку (startTicker), refresh - обновление после действия. refresh без
  // аргументов: его передают как колбэк, и чужой аргумент не должен попасть в fetch как сигнал
  const poll = useCallback((signal?: AbortSignal): Promise<void> => {
    const id = ++sequence.current
    return request(signal).then((data) => {
      if (id <= applied.current) return
      applied.current = id
      setState({ data, updatedAt: Date.now(), failed: false })
    }).catch((error: unknown) => {
      if (id <= applied.current) return
      applied.current = id
      if (error instanceof ApiError && error.status === 401) onUnauthorized()
      else setState((prev) => ({ ...prev, failed: true }))
    })
  }, [request, onUnauthorized])
  const refresh = useCallback(() => poll(), [poll])
  const replace = useCallback((update: (prev: T) => T) => {
    applied.current = ++sequence.current
    setState((prev) => prev.data === null ? prev : { ...prev, data: update(prev.data) })
  }, [])
  return { ...state, refresh, poll, replace }
}

// иконка проблемы по ее виду - чтобы список читался, не вчитываясь
const ISSUE_ICON: Record<string, string> = {
  offline: '🔥', cpu: '🧮', mem: '🧠', disk: '🗄', temp: '🌡', throttle: '🥵', cpu_cap: '🔌', conntrack: '🔗',
  disktemp: '🌡', disk_health: '💽', fs_readonly: '💽', disk_forecast: '📈', inode: '🗂', windows_service: '⚙️', units: '⚙️', oom: '🧠', cpu_spin: '🌀',
  docker: '🐳', kuber: '☸️', backups: '💾', backup_transfer: '💾', docker_sock: '🔓',
  clock: '🕐', dns: '🌐', db_conn: '🔌', web_5xx: '🌐', queue: '🐇', kube_expiry: '⏳', flux_down: '☸️',
  flux_stale: '☸️', backup_dump: '🛢', backup_dump_space: '🛢', backup_cron: '🛢', backup_check: '🩺',
  unit_loop: '🔁', kube_cron: '⏰', exposed: '🔓', port_new: '🚪', cf_realip: '🎭', pressure: '🫁', net_health: '📶', link: '🔗', gre_down: '🚇', agent_blind: '🙈', helper_old: '🧰', traffic: '📊', kube_node: '☸️', kube_job: '💥', access_change: '🔑', backup_restore: '🛟', docker_restarts: '🔄', kube_restarts: '🔄', mem_leak: '📈', mem_limit: '🧠', ssh_risk: '🔐', db_health: '🛢', web_config: '🧾', web_cert: '🔏', listen_gone: '🔌', disk_slow: '🐢', gpu: '🎛', gpu_heat: '🌡', llm: '💬', qdrant: '🛢', queue_stuck: '⏳', queue_failed: '🧨', workers: '👷', cron_stuck: '⏲', log_errors: '📜', fpm: '🐘', gitlab: '🦊', autoban: '🚫', access_risk: '🗝',
  tamper: '🕵️', webfiles: '🕵️',
}

type T = (k: string, p?: Record<string, string | number>) => string
// cc — ISO-код страны ноды (бэкенд определяет по IP): в этих списках сервер
// представлен строкой, объекта под рукой нет, поэтому код кладём в сам пункт
type ActItem = {
  key: string; icon: string; section: Section; id?: number; text: string; srv?: boolean; sec?: string; cc?: string; name?: string
  // обновление по парку, которое кнопкой не чинится (кривой релиз, отказ самообновления):
  // блок "Обновления" рядом со строками агента и helper'ов (FleetUpdate.tsx)
  fleet?: boolean
  // вид проблемы: одинаковые на двух и больше серверах сворачиваются в одну строку со списком
  // серверов (раскрывается кликом); detail - что именно на этом сервере, без его имени
  grp?: string
  detail?: string
  // заглушка до нового (osupd:<вид>@ у ОС, home:<группа>@ у остальных, ключ дает бэкенд): галки в
  // раскрытой группе и 🔕 у строки; muted - уже заглушен, виден внизу группы "заглушено N, показать"
  mute?: string
  muted?: boolean
  tip?: string // всплывающая подсказка строки: полный список пакетов
}

// Снуз на время понимают не все ключи: рост памяти, перезапуски и пропавший порт бэкенд берет только
// из alert_mutes, решения "так и должно быть" - не мьют вовсе
const snoozable = (k: string) => !isDecision(k) && ![LEAK_MUTE, RESTARTS_MUTE, LISTEN_MUTE].some((p) => k.startsWith(p))

// ВЕРХНИЙ блок: только то, что требует РУЧНОГО действия на ноде — обновить агент или
// выполнить setup-скрипт (docker proxy / kube-setup / backupserver-setup). Клик ведёт
// СРАЗУ в нужный хост (там показана команда). Проблемы здоровья — в карточках ниже.
// Команда для массовой переустановки helper'ов. Панель сознательно НЕ умеет
// выкатывать их сама: helper ставится от root, и «кнопка в панели» означала бы, что
// взлом панели = root на всём парке. Поэтому здесь только список хостов, а выкатывает
// человек своим ansible — панель к нодам с root-правами не ходит.
// Сайт снаружи закрыт белым списком (бэкенд app/allowlist_hint.py): режут соединение или
// отвечают 403 со всех точек часами, а изнутри его ноды он открывается или снаружи не
// открывался ни разу. Строка говорит, почему так решили, кнопка - что сделать. Включать
// молча нельзя: проверка изнутри отвечает на другой вопрос, чем внешняя.
function hintWhy(x: LocalProbeSuggestion, t: T): string {
  const out =
    x.outside === 'code'
      ? t('снаружи отвечает {code}', { code: x.code })
      : x.outside === 'reset'
        ? t('снаружи сбрасывает соединение')
        : t('снаружи не подключается')
  if (x.reason === 'inside_up') {
    const d = sinceShort(x.since, t)
    return t('{out}{d}, изнутри {srv} открывается', { out, d: d ? ' ' + t('уже {d}', { d }) : '', srv: x.server_name })
  }
  if (x.reason === 'never_up' && x.server_name)
    return t('{out} и ни разу не открылся, домен на {srv}', { out, srv: x.server_name })
  return t('{out} и ни разу не открылся', { out })
}

function LocalProbeHint({
  items,
  onDone,
}: {
  items: LocalProbeSuggestion[]
  onDone: () => void
}) {
  const { t } = useI18n()
  const [busy, setBusy] = useState(false)
  const [note, setNote] = useState<string | null>(null)
  // панель молча пропускает мониторы, которые этой учетке изнутри не настроить: без ответа
  // кнопка выглядела бы сломанной, а ошибка запроса уходила бы в никуда
  const apply = async (ids: number[]) => {
    setBusy(true)
    setNote(null)
    try {
      const r = await applyLocalProbe(ids)
      if (r.updated < ids.length)
        setNote(t('Не применено к {n} из {all}: нет доступа к группе монитора, сервер домена не найден, проверка не http, метод не GET/HEAD или нужны права администратора', { n: ids.length - r.updated, all: ids.length }))
      onDone()
    } catch (e) {
      setNote(e instanceof Error ? e.message : t('Ошибка'))
    } finally {
      setBusy(false)
    }
  }
  return (
    <div className="local-probe-hint">
      <ul className="local-probe-list">
        {items.map((x) => (
          <li key={x.check_id} title={x.message}>
            <span className="local-probe-txt">
              <span className="mono">{x.host}</span> <span className="muted small">{hintWhy(x, t)}</span>
            </span>
            <button className="ghost small" disabled={busy} onClick={() => apply([x.check_id])}>
              {x.kind === 'code' ? t('считать {code} нормой', { code: x.code }) : t('проверять изнутри')}
            </button>
          </li>
        ))}
      </ul>
      {items.length > 1 && (
        <button className="ghost" disabled={busy} onClick={() => apply(items.map((x) => x.check_id))}>
          {t('применить ко всем {n}', { n: items.length })}
        </button>
      )}
      {note && <p className="form-error small" role="alert">{note}</p>}
    </div>
  )
}

// Почему объект молчит — словами. Бэкенд отдаёт код, а не готовую фразу: текст живёт
// в словаре интерфейса и переводится вместе со всем остальным.
function muteReason(m: MuteWarning, t: T): string {
  if (m.reason_code === 'no_rules') return t('не включён ни один тип алертов')
  if (m.reason_code === 'no_group')
    return t('объект без группы, а области алертов заданы по группам')
  return t('группа «{g}» не входит ни в одну область алертов', { g: m.group })
}

// Немые объекты. Раньше строка просто вела в карточку объекта — а лечится это в
// другом месте (настройки → тип алерта → область действия) и в каждом типе отдельно.
// Поэтому чинить предлагаем прямо здесь: кнопка дописывает объект в область всех
// включённых правил.
function MuteHint({
  items,
  onOpen,
  onDone,
}: {
  items: MuteWarning[]
  onOpen: (s: Section, id?: number) => void
  onDone: () => void
}) {
  const { t } = useI18n()
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState('')
  const fixable = items.filter((x) => x.fixable)
  const fix = async (list: MuteWarning[]) => {
    setBusy(true)
    setErr('')
    try {
      await fixAlertCoverage(list.map((x) => ({ kind: x.kind, id: x.id })))
      onDone()
    } catch (e) {
      setErr(String((e as Error).message || e))
    } finally {
      setBusy(false)
    }
  }
  return (
    <>
      <div className="muted small home-attention-note">
        {t('По этим объектам не сработает ни один алерт: они не попадают ни в одну область действия правил. Метрики собираются и графики рисуются — но когда что-то сломается, не придёт ничего.')}
        {fixable.length > 0 &&
          ' ' +
            t('Кнопка дописывает объект в область всех включённых правил: уведомления по нему пойдут туда же, куда по остальным.')}
      </div>
      <div className="home-attention-list">
        {items.map((m) => (
          <div key={`${m.kind}-${m.id}`} className="home-attention-row">
            <span className="lk-dot lk-dot-warn" />
            <span className="home-attention-ico">{m.kind === 'server' ? '🖥' : '🌐'}</span>
            <span className="home-attention-txt">
              {m.name} — {muteReason(m, t)}
            </span>
            {m.fixable ? (
              <button className="ghost small" disabled={busy} onClick={() => fix([m])}>
                {t('включить алерты')}
              </button>
            ) : (
              <span className="muted small home-attention-todo">
                {m.reason_code === 'no_rules'
                  ? t('включите типы алертов: ⚙ → Алерты')
                  : t('задайте группу, которая уже в области')}
              </span>
            )}
            <button
              className="ghost small"
              title={t('Открыть')} aria-label={t('Открыть')}
              disabled={busy}
              onClick={() => onOpen(m.kind === 'server' ? 'servers' : 'sites', m.id)}
            >
              →
            </button>
          </div>
        ))}
      </div>
      {fixable.length > 1 && (
        <button className="ghost" disabled={busy} onClick={() => fix(fixable)}>
          {t('включить алерты для всех {n}', { n: fixable.length })}
        </button>
      )}
      {err && <div className="muted small">{err}</div>}
    </>
  )
}

// "Что сломано": текст проблемы - шапка и подробности ("ошибки 5xx: 18% запросов",
// "старые снапшоты не вычищаются - repo-a (256 дн.)"). Одинаковая шапка у предупреждений с
// разных серверов - одна строка с раскрытием; красное не сворачивается никогда.
function splitHead(text: string): [string, string] {
  const m = /^(.+?)(?: - |: )([\s\S]+)$/.exec(text)
  return m ? [m[1], m[2]] : [text, '']
}

// Строка блока "Требует действий": пункт как есть или группа одинаковых с разных серверов.
// Заглушенные до нового - внизу своей группы; одна живая строка с заглушенными рядом - тоже группа,
// иначе заглушенные было бы не вернуть с главной. Все заглушены - группы нет: пустая главная - норма
type ActRow = { one: ActItem } | { grp: string; items: ActItem[]; muted: ActItem[] }

function groupActs(items: ActItem[]): ActRow[] {
  const by = new Map<string, ActItem[]>()
  for (const it of items) if (it.grp) by.set(it.grp, [...(by.get(it.grp) ?? []), it])
  const rows: ActRow[] = []
  const done = new Set<string>()
  // место группы - по первому пункту, заглушенному тоже: после заглушки группа не прыгает по списку
  for (const it of items) {
    const list = it.grp ? by.get(it.grp)! : null
    const live = list ? list.filter((x) => !x.muted) : []
    if (!list || list.length < 2) {
      if (!it.muted) rows.push({ one: it })
    } else if (!done.has(it.grp!) && live.length) {
      done.add(it.grp!)
      rows.push({ grp: it.grp!, items: live, muted: list.filter((x) => x.muted) })
    }
  }
  const bad = (r: ActRow) => ('one' in r ? r.one.icon === '⛔' : r.items.some((x) => x.icon === '⛔'))
  return rows.sort((a, b) => Number(bad(b)) - Number(bad(a)))
}

function actionItems(servers: Server[], relProblem: string, t: T): ActItem[] {
  const items: ActItem[] = []
  // ключ заглушки пункта группы и заглушен ли он (backend app/home_mute.py)
  const hm = (s: Server, grp: string) => {
    const mute = s.home_mutes?.[grp]
    return { grp, mute, muted: !!mute && (s.alert_mutes ?? []).includes(mute) }
  }
  // Релиз агента собран криво (раздаётся не тот бинарь, что подписан) — обновлять
  // нечем, и без этой строки поломка молчит: агенты просто вечно отвергают обновление.
  if (relProblem) {
    items.push({ key: 'agent-release', icon: '⛔', section: 'servers', text: relProblem, fleet: true })
  }
  // отстающий агент, helper'ы и настройка юнита агента (watchdog и т.п., раскатывается тем же
  // плейбуком) - своими строками с кнопками (AgentUpdRow, HelperUpdRow). Здесь остается только
  // то, что кнопкой не чинится: отказ самообновления агента. Агрегируем ПО ТЕКСТУ, а не по
  // нодам - иначе одна и та же беда размножилась бы на весь парк.
  const advHosts = new Map<string, string[]>()
  for (const s of servers) {
    if (!s.online) continue
    for (const title of s.agent_advice || []) advHosts.set(title, [...(advHosts.get(title) ?? []), s.hostname || s.name])
  }
  for (const [title, hosts] of advHosts) {
    if (!servers.some((s) => s.agent_update_error && title.endsWith(s.agent_update_error))) continue
    items.push({ key: `adv-${title}`, icon: '🩺', section: 'servers', fleet: true,
      text: t('{what}: нод без настройки — {n}', { what: agentText(title), n: hosts.length }) })
  }
  for (const s of servers) {
    if (!s.online) continue
    const rep = s.last_report
    // Только что поставленная нода: установщик еще поднимает прокси Docker и ставит helper'ы
    // (их бэкенд в эти минуты и не требует). Без паузы плашки мигали и пропадали сами.
    if (rep?.docker?.present && !rep.docker.access && !s.fresh) {
      items.push({ key: `d-acc-${s.id}`, icon: '🐳', section: 'docker', id: s.id, name: s.name, cc: s.country, ...hm(s, 'd-acc'),
        text: t('{name}: Docker без доступа — включите read-only proxy', { name: s.name }) })
    }
    if (rep?.kube?.present && !rep.kube.access && !s.fresh) {
      items.push({ key: `k-acc-${s.id}`, icon: '☸', section: 'kuber', id: s.id, name: s.name, cc: s.country, ...hm(s, 'k-acc'),
        text: t('{name}: Kubernetes без доступа — запустите kube-setup', { name: s.name }) })
    }
    // Внешний прокси на старом образе: смотрит в интернет, а за год в caddy и traefik закрывают
    // не одну дыру. Ведем в Docker ноды: там написано, на что и как обновить.
    // старый образ, который решили оставить как есть ("оставить как есть" в карточке Docker), - не дело
    const old = (s.proxy_outdated ?? []).filter((p) => !p.muted)
    if (old.length > 0) {
      const list = old.map((p) => `${p.name} (${proxyBuilt(p)})`).join(', ')
      items.push({ key: `d-old-${s.id}`, icon: '🧓', section: 'docker', id: s.id, name: s.name, cc: s.country, sec: 'proxy',
        ...hm(s, 'd-old'), detail: list,
        text: t('{name}: устарел образ внешнего прокси {list} - обновите', { name: s.name, list }) })
    }
    // Ноды кластера без агента: на них не видно ни дисков, ни SMART, ни упавших юнитов, ни
    // процессов (на k8s-a-prc так неделями жгли 45 ядер зависшие chrome). Ведем во
    // вкладку нод: там кнопка добавить ноду в панель или отметить, что агент не нужен.
    const unmon = rep?.kube?.access ? (s.kube_unmonitored ?? []) : []
    if (unmon.length > 0) {
      const names = unmon.slice(0, 4).map((n) => n.name).join(', ') + (unmon.length > 4 ? ', ...' : '')
      items.push({ key: `k-noagent-${s.id}`, icon: '☸', section: 'kuber', id: s.id, name: s.name, cc: s.country, sec: 'nodes',
        ...hm(s, 'k-noagent'), detail: `${unmon.length} (${names})`,
        text: t('{name}: нод кластера без агента - {n} ({nodes})', { name: s.name, n: unmon.length, nodes: names }) })
    }
    // restic самого сервера бэкапов (prune, forget, check) старше той версии, до которой его
    // обновляет helper: обычно обновление не скачалось. Ведем в модалку сервера, там команда.
    if (s.bsrv_restic_old) {
      items.push({ key: `bs-restic-${s.id}`, icon: '🧓', section: 'backups', id: s.id, name: s.name, cc: s.country, srv: true, sec: 'server',
        ...hm(s, 'bs-restic'), detail: `restic ${s.bsrv_restic_old}`,
        text: t('{name}: на сервере бэкапов старый restic {v} - обновите', { name: s.name, v: s.bsrv_restic_old }) })
    }
    // Соединение до панели режут по объему (замеры агента 2.56, backend app/gre.need): отчеты
    // проходят, а обновления агента и большие ответы - нет. Ведем в карточку: там кнопка включить GRE
    if (s.gre_need && !s.gre_enabled) {
      items.push({ key: `gre-need-${s.id}`, icon: '🚇', section: 'servers', id: s.id, name: s.name, cc: s.country,
        ...hm(s, 'gre-need'),
        text: t('{name}: соединение до панели режут после ~16кб - включите GRE до панели', { name: s.name }) })
    }
    // бэкап-сервер найден (по docker), но статистики репо нет → нужен backupserver-setup
    const bs = rep?.backup_server
    if (bs?.present && (!bs.repos || bs.repos.length === 0)) {
      items.push({ key: `bs-setup-${s.id}`, icon: '🗄', section: 'backups', id: s.id, name: s.name, cc: s.country, srv: true, sec: 'repos',
        ...hm(s, 'bs-setup'),
        text: t('{name}: бэкап-сервер — включите статистику (backupserver-setup)', { name: s.name }) })
    }
    // setup-скрипты (helper'ы) устарели → переустановить. Версии сверяет бэкенд (helper_advice);
    // ведём на ДЕТАЛЬ сервера — там показана команда переустановки. В Кубер/Бэкапы вести нельзя:
    // там команды нет (фича уже работает), открывался бы обычный экран без действия.
    // СУБД, которую надо бэкапить отдельным дампом. Пункт снимается галкой «дампы
    // настроены» в «Покрытии» — иначе он висел бы вечно и превратился бы в обои.
    // приглушённые точечно («этот RabbitMQ бэкапить не нужно») на главную не выносим
    const dbs = (s.backup_audit || []).filter((x) => x.kind === 'db' && !x.muted)
    if (dbs.length > 0 && !s.db_dumps_ok) {
      // всё про бэкап живёт в разделе «Бэкапы»; там модалка открывается для ЛЮБОЙ ноды —
      // клиента, бэкап-сервера или вообще без бэкапа (иначе пункт вёл бы в пустоту)
      const db = dbAuditNames(dbs).join(', ')
      items.push({ key: `dbdump-${s.id}`, icon: '🛢', section: 'backups', id: s.id, name: s.name, cc: s.country, sec: 'coverage',
        ...hm(s, 'dbdump'), detail: db, text: t('{name}: {db} — нужен отдельный дамп', { name: s.name, db }) })
    }
    // Бэкап по http через интернет (app/backup_target.py): логин и пароль репозитория летят открытым
    // текстом. Таких серверов много, поэтому без алерта, одним пунктом на всех; как перевести на https и
    // решение "оставить http" - в окне бэкапа, раздел "Расписание и пути"
    const bk = s.backup_target
    if (bk?.insecure && !bk.muted) {
      const d = backupDest(s, servers)
      const where = backupDestWhere(bk)
      const dest = d?.srv ? `${d.srv.name} (${where})` : where
      items.push({ key: `bk-http-${s.id}`, icon: '🔓', section: 'backups', id: s.id, name: s.name, cc: s.country, sec: 'manage',
        ...hm(s, 'bk-http'), detail: dest,
        text: t('{name}: бэкап идет по http без шифрования на {dest} - переведите на https', { name: s.name, dest }) })
    }
    // ОС: конец поддержки, перезагрузка, обновления безопасности - по пункту на вид совета:
    // десяток нод с отложенной перезагрузкой сворачивается в одну строку "нужна перезагрузка".
    // Принятое в карточке ("обновить ОС нельзя") сюда не идет: это решение, а не дело. Перезагрузка,
    // заглушенная до нового, идет приглушенной в низ своей группы; только dbus - своей группой "при случае"
    for (const x of (s.os_advice ?? []).filter((x) => !x.muted || x.muted_new)) {
      const grp = `os-${x.kind}${x.soft ? '-soft' : ''}`
      items.push({ key: `os-${x.kind}-${s.id}`, icon: x.level >= 2 ? '⛔' : '🧰', section: 'servers', id: s.id,
        name: s.name, cc: s.country, sec: 'osupd', grp, detail: x.text,
        text: `${s.name}: ${x.text}`, mute: x.new_key, muted: !!x.muted_new,
        tip: x.pkgs?.length ? `${t('обновлены пакеты')}: ${x.pkgs.join(', ')}` : undefined })
    }
    // версии без поддержки - список дел, а не авария: на сервер одна строка ("без поддержки
    // PostgreSQL 12, PHP 7.3 и 7.4"), такие серверы сворачиваются в один пункт, где и что - в карточке
    for (const lvl of [2, 1]) {
      const sw = (s.sw_advice ?? []).filter((x) => (x.level >= 2 ? 2 : 1) === lvl)
      if (!sw.length) continue
      const list = sw.map((x) => x.what).join(', ')
      items.push({ key: `sw-${lvl}-${s.id}`, icon: lvl >= 2 ? '⛔' : '🧰', section: 'servers', id: s.id,
        name: s.name, cc: s.country, sec: 'software', ...hm(s, lvl >= 2 ? 'sw-eol' : 'sw-soon'), detail: list,
        text: lvl >= 2 ? t('{name}: без поддержки {list}', { name: s.name, list })
          : t('{name}: скоро кончится поддержка {list}', { name: s.name, list }) })
    }
    // Чужой сервер по внешнему адресу сюда не идет: это шлюз исходящего NAT, а внешний адрес панель
    // берет из запроса агента, поправить нечего. Совет "поправьте внешний адрес" был невыполним
    // у контейнеров ключи от хоста сверх положенного: ведем в Docker, там что поправить и
    // кнопка "по назначению"
    const risk = (s.docker_risk ?? []).filter((x) => !x.muted)
    if (risk.length > 0 && !(s.alert_mutes ?? []).includes('docker_risk')) {
      const list = risk.map((x) => `${cleanText(x.name)} (${dockRiskText(x, t)})`).join(', ')
      items.push({ key: `dockrisk-${s.id}`, icon: '🔑', section: 'docker', id: s.id, name: s.name, cc: s.country, sec: 'host',
        ...hm(s, 'dockrisk'), detail: list,
        text: t('{name}: у контейнеров ключи от хоста: {list} - взлом приложения в них даст root на сервере',
          { name: s.name, list }) })
    }
    // не переживет перезагрузку: контейнеры - в Docker (там команда), юниты - в карточку
    const nb = s.noboot_advice
    if (nb && nb.docker.length > 0)
      items.push({ key: `noboot-d-${s.id}`, icon: '🔁', section: 'docker', id: s.id, name: s.name, cc: s.country, sec: 'boot',
        ...hm(s, 'noboot-d'), detail: shortList(nb.docker.map(cleanText), t),
        text: t('{name}: после перезагрузки не поднимутся контейнеры без restart policy: {list}',
          { name: s.name, list: shortList(nb.docker.map(cleanText), t) }) })
    if (nb && nb.units.length > 0)
      items.push({ key: `noboot-u-${s.id}`, icon: '🔁', section: 'servers', id: s.id, name: s.name, cc: s.country,
        sec: 'noboot', ...hm(s, 'noboot-u'), detail: shortList(nb.units, t), text: t('{name}: после перезагрузки не запустятся {list}: работают, но не включены',
          { name: s.name, list: shortList(nb.units, t) }) })
    // учетки с доступом, в которые давно не входят, и слабые ключи
    const ac = s.access_advice
    if (ac && ac.stale.length > 0)
      items.push({ key: `access-s-${s.id}`, icon: '🗝', section: 'servers', id: s.id, name: s.name, cc: s.country,
        sec: 'access', ...hm(s, 'access-s'), detail: shortList(ac.stale, t), text: t('{name}: учетки с доступом, в которые давно не входят: {list} - проверьте, нужны ли они',
          { name: s.name, list: shortList(ac.stale, t) }) })
    if (ac && ac.weak.length > 0)
      items.push({ key: `access-w-${s.id}`, icon: '🗝', section: 'servers', id: s.id, name: s.name, cc: s.country,
        sec: 'access', ...hm(s, 'access-w'), detail: shortList(ac.weak, t), text: t('{name}: слабые SSH-ключи у {list} - замените на ed25519',
          { name: s.name, list: shortList(ac.weak, t) }) })
    // SSH пускает по паролю, а порт открыт в интернет; "вход по паролю нужен" - решение, сюда не идет.
    // Есть проблема ssh_risk - она уже красной строкой в "Что сломано", совет не повторяем (как в карточке)
    const sshRisk = srvIssues(s, t).some((i) => i.kind === 'ssh_risk')
    for (const a of (s.ssh_advice ?? []).filter((a) => !a.muted && !sshRisk)) {
      items.push({ key: `ssh-${s.id}`, icon: a.level >= 2 ? '⛔' : '🔐', section: 'servers', id: s.id,
        name: s.name, cc: s.country, sec: 'ssh', ...hm(s, `ssh-${a.kind}`), detail: a.text, text: `${s.name}: ${a.text}` })
    }
  }
  return items
}

// Заглушено на время целиком: ключи, которые глушат вид у сервера разом, - голый вид (units, kube_pod,
// disk@1) снузом, и снуз всего сервера. По ним молчат алерты о любой вещи этого вида, в том числе о новых.
// Поштучные (unit:nginx.service, kube_pod:ns/web), решения "так и должно быть" и заглушки "Требует
// действий" (home:) сюда не идут: они про одну вещь. Насовсем - тоже: это решение, а не забытое, оно
// живет в карточке сервера и в "Заглушено" раздела Серверы. Кончившиеся при живой проблеме - своим
// блоком выше (overRows). Где тихо сутки, панель снимает сама (app/mute_watch.py)
type WideMute = MuteItem
function wideMutes(s: Server, t: T, now = Date.now()): WideMute[] {
  const wide = (k: string) => !!k && !k.includes(':') && !isDecision(k)
  // вид с уровнем (disk@1): подпись вида, если своей у ключа нет, и до какого уровня
  const label = (k: string) => {
    const own = kindLabel(k, t)
    const m = /^(.+)@(\d)$/.exec(k)
    if (own !== k || !m) return own
    return `${kindLabel(m[1], t)} - ${m[2] === '1' ? t('только предупреждения') : t('предупр. и проблемы')}`
  }
  const out: WideMute[] = []
  if (s.snooze_until && Date.parse(s.snooze_until) > now)
    out.push(withLive(s, { label: t('весь сервер'), until: s.snooze_until, group: 'alert', key: '' }))
  for (const [k, u] of Object.entries(s.alert_snoozes ?? {}))
    if (wide(k) && Date.parse(u) > now && !(s.alert_mutes ?? []).includes(k))
      out.push(withLive(s, { label: label(k), until: u, group: 'alert', key: k }))
  return out.filter((i) => !i.over)
}

type Props = {
  view: HomeView
  onNavigate: (s: Section) => void
  onOpen: (s: Section, id?: number, srv?: boolean, sec?: string) => void
  onUnauthorized: () => void
}

// more — сколько ЕЩЁ мониторов висит на том же истекающем имени; check - монитор, в который
// ведет строка (у домена - с наименьшим сроком), через него откладывают
type Warn = {
  id: number
  name: string
  kind: 'ssl' | 'domain'
  days: number
  more?: number
  check: Check
  members: number[]
}

const maxWarn = (w: number[]) => (w.length ? Math.max(...w) : 0)

// hidden: отложенные и "не следим" (ExpirySnooze.tsx) - не на главной, строкой внизу блока
function expiryWarnings(checks: Check[], hidden = false): Warn[] {
  const out: Warn[] = []
  // Домен продлевают ЦЕЛИКОМ, поэтому истекает он один, а мониторов на его
  // поддоменах может быть сколько угодно: пять строк «gitlab/y/bot/msg/env
  // .example.com · домен · 4 дн.» — это один и тот же example.com, и список из-за
  // них выглядит как пять разных проблем. Схлопываем в строку про сам домен.
  // Сертификаты так не сворачиваем: у каждого хоста он обычно свой, и wildcard
  // от отдельных по данным монитора не отличить.
  const byDomain = new Map<string, Warn>()
  // отложенные - вместе со сроком, когда отложили, даже если он уже за порогами монитора
  const inWarn = (c: Check, kind: 'ssl' | 'domain', days: number, warn: number[]) =>
    expHidden(c, kind) === hidden && (days <= maxWarn(warn) || (hidden && !!expEntry(c, kind)))
  for (const c of checks) {
    if (c.check_ssl && c.ssl_days != null && inWarn(c, 'ssl', c.ssl_days, c.ssl_warn_days))
      out.push({ id: c.id, name: c.name, kind: 'ssl', days: c.ssl_days, check: c, members: [c.id] })
    if (c.check_domain && c.domain_days != null && inWarn(c, 'domain', c.domain_days, c.domain_warn_days)) {
      const zone = registrableDomain(c.target || c.name)
      const seen = byDomain.get(zone)
      if (seen) {
        seen.members.push(c.id)
        seen.more = (seen.more ?? 0) + 1
        // ведём в монитор с наименьшим сроком — он и есть самый срочный
        if (c.domain_days < seen.days) {
          seen.days = c.domain_days
          seen.id = c.id
          seen.check = c
        }
        continue
      }
      const w: Warn = { id: c.id, name: zone, kind: 'domain', days: c.domain_days, check: c, members: [c.id] }
      byDomain.set(zone, w)
      out.push(w)
    }
  }
  return out.sort((a, b) => a.days - b.days)
}

function RetirePortButton({ id, port, since, onDone, onUnauthorized }: {
  id: number; port: number; since: string; onDone: (port: number, since: string) => void; onUnauthorized: () => void
}) {
  const { t } = useI18n()
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const retire = async () => {
    setBusy(true)
    setError('')
    try {
      await retireListeningPort(id, port, since)
      onDone(port, since)
    } catch (e) {
      if (e instanceof ApiError && e.status === 401) onUnauthorized()
      else setError(t(e instanceof ApiError && e.status === 409
        ? 'Состояние порта изменилось. Обновите страницу.'
        : 'Не удалось снять алерт порта'))
    } finally {
      setBusy(false)
    }
  }
  return <span className="home-recheck-wrap" onClick={(e) => e.stopPropagation()}
    // Esc и Tab нужны панели подробностей (закрыть, удержать фокус), остальное строке вокруг не отдаем
    onKeyDown={(e) => { if (e.key !== 'Escape' && e.key !== 'Tab') e.stopPropagation() }}>
    <button type="button" className="home-recheck" disabled={busy} onClick={retire}
      title={t('Если порт снова появится, панель начнет отслеживать его заново')}>
      {busy ? t('Снимаем алерт…') : t('Порт больше не нужен')}
    </button>
    {error && <span role="status" className="muted">{error}</span>}
  </span>
}

export function HomePage({ view, onNavigate, onOpen, onUnauthorized }: Props) {
  const { lang, t } = useI18n()
  // Главная — витрина всех разделов, поэтому она обязана уважать нарезку доступа:
  // иначе учётка без «Бэкапов» видит на ней и карточку бэкапов, и пункты, ведущие
  // в закрытый раздел (клик по ним всё равно упрётся в 403).
  const { sections, isViewer, isAdmin, username } = useAuth()
  const canSee = useCallback(
    (sec: Section) => sections.length === 0 || sections.includes(sec),
    [sections],
  )
  const showSites = canSee('sites')
  const showSrv = canSee('servers')
  const showServicesTile = !showSrv && canSee('services')
  const showServerData = showSrv || showServicesTile || canSee('docker') || canSee('kuber') || canSee('backups')
  const sitesSource = useOverviewSource(checksOverview, onUnauthorized)
  const serversSource = useOverviewSource(listServers, onUnauthorized)
  const { data: ov, poll: pollSites } = sitesSource
  const { data: servers, refresh: refreshServers, poll: pollServers, replace: replaceServers } = serversSource
  // отметить проблему сервера известной (📌 в "Что сломано")
  const [knownFor, setKnownFor] = useState<{ id: number; kind: string; title: string; row: string } | null>(null)
  const [avail, setAvail] = useState('')
  const [relProblem, setRelProblem] = useState('')
  const [probeHints, setProbeHints] = useState<LocalProbeSuggestion[]>([])
  const [mutes, setMutes] = useState<MuteWarning[]>([])
  // идет заглушка одиночной строки
  const [actBusy, setActBusy] = useState(false)
  // группы "Требует действий", где идет заглушка: здесь, а не в ActGroup - карточку пересоздает смена выбора
  const [grpBusy, setGrpBusy] = useState<ReadonlySet<string>>(() => new Set())
  // Строки, которые пользователь сам убрал действием (заглушил, отметил известной, отложил). Их исчезновение
  // на ближайших опросах ожидаемо: подробности просто закрываются, без плашки "решена".
  const doneRows = useRef(new Map<string, number>())
  const markDone = useCallback((ids: string[]) => {
    for (const id of ids) doneRows.current.set(id, Date.now())
  }, [])
  const expectedGone = useCallback((ids: string[]) =>
    ids.some((id) => Date.now() - (doneRows.current.get(id) ?? -Infinity) < 60_000), [])
  // новые домены с серверов: предложение добавить мониторы, учетке только для просмотра не нужно
  const domains = useDomainSuggestions(username, !isViewer && showSites)

  useEffect(() => {
    getAgentRelease()
      .then((r) => { setAvail(r.version); setRelProblem(r.problem || '') })
      .catch(() => { setAvail(''); setRelProblem('') })
  }, [])

  // обещание - когда ответили все: таймер (startTicker) не шлет новый круг, пока этот в пути, а
  // зависший круг обрывает по сроку через signal. load - то же без аргументов, для колбэков
  const fetchAll = useCallback((signal?: AbortSignal) => {
    const wait: Promise<unknown>[] = []
    if (showSites) wait.push(pollSites(signal))
    if (showServerData) wait.push(pollServers(signal))
    // предложения «проверять локально»: тихо, без ошибок в интерфейсе — это подсказка,
    // а не состояние системы, и её недоступность не должна ничего ломать
    if (showSites) wait.push(localProbeSuggestions(signal)
      .then((r) => setProbeHints(r.items))
      .catch(() => setProbeHints([])))
    // объекты, по которым не сработает ни один алерт. Доступно только админу
    // (область действия — часть настроек алертов), остальным просто молчим
    if (isAdmin)
      wait.push(alertCoverage(signal)
        .then((r) => setMutes(r.items))
        // сбой опроса - не "все покрыто": прежний список остается до следующего ответа
        .catch(() => {}))
    else setMutes([])
    return Promise.all(wait)
  }, [pollSites, pollServers, showSites, showServerData, isAdmin])
  const load = useCallback(() => fetchAll(), [fetchAll])
  const rechecks = useAlertRechecks(load)
  // почему свежую проверку сейчас не запросить (агент старый, сервер молчит, вид без проверки)
  const recheckBlocked = (refs: RecheckRef[]): Record<string, string> => Object.fromEntries(refs.flatMap((r) => {
    const reason = recheckUnavailable(r, (servers ?? []).find((s) => s.id === r.object_id),
      !!ov?.checks.find((c) => c.id === r.object_id)?.probe_local)
    return reason ? [[recheckKey(r), reason]] : []
  }))
  // проверки, которые реально можно запросить: по ним массовая перепроверка и клавиша r
  const eligible = (refs: RecheckRef[]): RecheckRef[] => {
    if (isViewer || !refs.length) return []
    const blocked = recheckBlocked(refs)
    return refs.filter((r) => !blocked[recheckKey(r)])
  }
  const recheckAction = (refs: RecheckRef[]) => {
    if (isViewer || !refs.length) return null
    const blocked = recheckBlocked(refs)
    if (refs.every((ref) => blocked[recheckKey(ref)])) return null
    return <RecheckButton refs={refs} jobs={rechecks.jobs} run={rechecks.run} blocked={blocked} />
  }
  const actRef = (it: ActItem): RecheckRef[] => it.id && it.grp
    ? [{ object_type: 'server', object_id: it.id, kind: `home:${it.grp}` }] : []

  // быстрый мут прямо с главной: приглушить типы алертов сервера навсегда (alert_mutes).
  // Для диска warn ключ 'disk@1' — крит и проблема продолжат алертить (см. _muted).
  const quickMute = useCallback((id: number, keys: string[], row?: string) => {
    muteServerKeys(id, keys).then(() => {
      if (row) markDone([row])
      load()
    }).catch(toastError)
  }, [load, markDone])
  // Заглушить до нового (on) или вернуть пункты "Требует действий": ключ пункта в alert_mutes сервера.
  // Прежние заглушки того же вида (до "@") уходят: они про то, чего на сервере уже нет
  // сколько пунктов сервер подтвердил: клавиша m пишет успех только после ответа
  const muteActs = async (list: ActItem[], on: boolean): Promise<number> => {
    const todo = list.filter((it) => it.id != null && it.mute)
    const results = await Promise.allSettled(todo.map((it) =>
      on ? muteServerKeys(it.id!, [it.mute!], [], true) : muteServerKeys(it.id!, [], [it.mute!])))
    for (const result of results) if (result.status === 'rejected') toastError(result.reason)
    if (on) markDone(todo.filter((_, i) => results[i].status === 'fulfilled').map((it) => `action-${it.key}`))
    load()
    return results.filter((r) => r.status === 'fulfilled').length
  }
  // 🔕 с выбором срока: на час, день, неделю (снуз) или постоянно. Ключи без снуза (рост памяти,
  // перезапуски, пропавший порт - их бэкенд читает только из alert_mutes) глушатся сразу постоянно
  const [mutePick, setMutePick] = useState<string | null>(null)
  // "Починили" / "это мы" прямо с главной: строка, по которой ждем ответа
  const [fixBusy, setFixBusy] = useState<string | null>(null)
  // сроки сайтов: у какой строки открыт выбор "напомнить за"
  const [warnPick, setWarnPick] = useState<string | null>(null)
  // какой ключ блока "заглушено на время" сейчас снимается ('*' - все, где тихо); то же у блока "заглушка кончилась"
  const [wideBusy, setWideBusy] = useState('')
  const oomMuteText = (k: string) =>
    k.startsWith(OOM_MUTE) ? t('не алертить об OOM из-за {n}', { n: oomCulpritLabel(k.slice(OOM_MUTE.length), t, true) }) : null
  const muteFor = (id: number, key: string, hours: number, row: string) => {
    setMutePick(null)
    if (hours < 0) return quickMute(id, [key], row)
    snoozeServerAlert(id, key, hours).then(() => {
      markDone([row])
      load()
    }).catch(toastError)
  }

  useEffect(() => startTicker(fetchAll, 15000, browserEnv()), [fetchAll])

  const warns = ov ? expiryWarnings(ov.checks) : []
  // Отложенные сроки и сроки, за которыми не следим, можно вернуть из отдельного блока.
  const warnsOff = ov ? expiryWarnings(ov.checks, true) : []
  // Заголовок — про СЕЙЧАС: сколько мониторов лежит или деградирует. Открытые
  // инциденты сюда не подмешиваем: иначе при нуле проблем выходило красное
  // «Проблемы: 0». Счётчик инцидентов виден строкой ниже.
  const downChecks = (ov?.checks ?? [])
    // только включённые: выключенный «down» — не проблема (и счётчики его не считают).
    // Отвечающий через раз тоже здесь: по последней проверке он обычно "работает".
    .filter(
      (c) =>
        c.enabled &&
        (c.last_status === 'down' || c.last_status === 'degraded' || !!c.flaky_since) &&
        // известная проблема - не в "проблемах", она в своем блоке
        !knownActive(c.known_issue) && !expiredDomainMuted(c),
    )
    .sort((a, b) => (a.last_status === 'down' ? 0 : 1) - (b.last_status === 'down' ? 0 : 1))
  // лежащие, но отмеченные известной проблемой: "все в норме" про них было бы неправдой
  const knownDown = (ov?.checks ?? []).filter(
    (c) =>
      c.enabled && knownActive(c.known_issue) &&
      (c.last_status === 'down' || c.last_status === 'degraded' || !!c.flaky_since),
  ).length
  const mutedDomainDown = (ov?.checks ?? []).filter((c) =>
    c.enabled && expiredDomainMuted(c) && !knownActive(c.known_issue) &&
    (c.last_status === 'down' || c.last_status === 'degraded' || !!c.flaky_since),
  ).length
  const mutedDomainText = mutedDomainDown && t('сбои заглушенных доменов: {n}', { n: mutedDomainDown })
  const srvTotal = servers?.length ?? 0
  const srvOnline = servers?.filter((s) => s.online).length ?? 0
  const srvList = servers ?? []
  // Fleet actions may finish with a list based on an older render. Read a fresh
  // snapshot through the same path as dashboard polling.
  const fleetRun = useFleetRollout(servers, avail, refreshServers, onUnauthorized, !isViewer)
  const allActions = actionItems(srvList, relProblem, t).filter((x) => canSee(x.section))
  // отказ самообновления, пока идет раскатка, виден в строке агента по ноде - без повтора
  const fleet = allActions.filter((x) => x.fleet && !(fleetRun.agent && x.key.startsWith('adv-')))
  const actionRows = groupActs(allActions.filter((x) => !x.fleet))
  const docker = dockerCount(srvList)
  const dockerProbs = dockerProblems(srvList, t)
  const kube = kubeCount(srvList)
  // ноды есть, а на связи ни одной: "запущено: 0" читалось бы как "все упало"
  const countText = (c: { hosts: Server[]; live: Server[] }, text: string) =>
    c.hosts.length && !c.live.length ? t('свежих данных нет') : text
  const backupClients = srvList.filter((s) => backupAlive(s.last_report?.backup))
  const backupServers = srvList.filter((s) => s.last_report?.backup_server?.present)
  const backupProbs = backupProblems(srvList, t)

  // Строки ведут в раздел, где можно разобраться с проблемой. obj - плитка карты парка, которую красит
  // строка: проблемы Docker, Kubernetes и бэкапов - их сервер
  type Broken = {
    key: string; id: number; name: string; cc?: string; tone: 't-down' | 't-degraded'; text: string
    kind: string; section: Section; srv?: boolean; sec?: string; mute?: string; since?: string | null
    note?: string
    listenPort?: number
    markable?: boolean // можно отметить известной: вид, который панель сейчас видит у сервера
    obj?: string
  }
  const fromProbs = (items: ProbItem[], section: Section): Broken[] =>
    canSee(section)
      ? items.map((p) => ({
          key: p.key, id: p.id ?? 0, name: p.name ?? '', cc: p.cc, tone: p.down ? 't-down' : 't-degraded',
          text: p.name && p.text.startsWith(p.name + ': ') ? p.text.slice(p.name.length + 2) : p.text,
          kind: section, section, srv: p.srv, sec: p.sec, since: p.since, obj: p.id != null ? `srv:${p.id}` : undefined,
        }))
      : []
  // сервер молчит вместе со шлюзом, за которым стоит: причина в строке, свой алерт он ждет
  const srvById = new Map(srvList.map((s) => [s.id, s]))
  const behindSilent = (s: Server) => {
    const p = s.parent_id ? srvById.get(s.parent_id) : undefined
    return p && !p.online ? p.name : ''
  }
  const broken: Broken[] = [
    // проблемы сервера ведут в его карточку, а то, что чинится в другом разделе (сроки и Flux,
    // очереди, дампы), - туда, и видно тем, кому этот раздел открыт
    ...srvList.flatMap((s) => {
      const seen = new Map<string, number>()
      return srvIssues(s, t).map((i): Broken => {
        // Polling can insert or remove earlier problems. Identify signals by scope, not by their array index.
        const muteScope = i.mute?.replace(/^([a-z_]+)@\d$/, '$1')
        const subject = i.kind === 'disk_health' || i.kind === 'gpu' ? splitHead(i.text)[0] : undefined
        const scope = JSON.stringify([s.id, i.kind, muteScope, i.listenPort, i.listenPort ? i.since : null, subject])
        const duplicate = seen.get(scope) ?? 0
        seen.set(scope, duplicate + 1)
        const parent = i.kind === 'offline' && behindSilent(s)
        return {
          key: `${scope}-${duplicate}`, id: s.id, name: s.name, cc: s.country, tone: i.tone,
          text: parent ? `${i.text} · ⛓ ${t('за {srv}, он тоже молчит', { srv: parent })}` : i.text,
          kind: i.kind ?? 'server', section: i.section ?? 'servers', srv: i.srv ?? true,
          sec: i.sec, mute: i.mute, since: i.since, note: s.note, listenPort: i.listenPort,
          markable: !!i.kind && i.kind !== 'offline' && !!s.alert_since?.[i.kind], obj: `srv:${s.id}`,
        }
      }).filter((i) => canSee(i.section))
    }),
    ...fromProbs(dockerProbs, 'docker'),
    // кубер (поды, NotReady-ноды, сроки, Flux) приходит с бэкенда строками problems (section kuber)
    // по тем же правилам, что алерт: здесь его второй раз не считаем
    ...fromProbs(backupProbs, 'backups'),
    // признаки взлома сайта (backend app/tamper.py): похоже на взлом - красным, один слабый
    // признак - желтым; клик ведет в раздел "Признаки взлома" карточки монитора
    ...(canSee('sites')
      ? (ov?.checks ?? [])
          .filter((c) => c.enabled && !!c.tamper && c.tamper.level !== 'none')
          .map((c): Broken => ({
            key: `tm-${c.id}`, id: c.id, name: c.name, tone: c.tamper!.level === 'hack' ? 't-down' : 't-degraded',
            text: c.tamper!.summary, kind: 'tamper', section: 'sites', srv: false, sec: 'tamper',
            since: c.tamper!.since, obj: `site:${c.id}`,
          }))
      : []),
  ].sort((a, b) => (a.tone === b.tone ? a.name.localeCompare(b.name) : a.tone === 't-down' ? -1 : 1))
  // предупреждения с одинаковой шапкой с двух и больше серверов - одна строка; красное - как есть
  type BrokenRow = { one: Broken } | { grp: string; head: string; items: Broken[] }
  const brokenKey = (b: Broken) => (b.tone === 't-down' ? '' : `${tallyTile(b.section)}|${b.kind}|${splitHead(b.text)[0]}`)
  const brokenBy = new Map<string, Broken[]>()
  for (const b of broken) {
    const k = brokenKey(b)
    if (k) brokenBy.set(k, [...(brokenBy.get(k) ?? []), b])
  }
  const brokenRows: BrokenRow[] = []
  for (const b of broken) {
    const k = brokenKey(b)
    const list = k ? brokenBy.get(k)! : null
    if (!list || new Set(list.map((x) => x.id)).size < 2) brokenRows.push({ one: b })
    else if (list[0] === b) brokenRows.push({ grp: k, head: splitHead(b.text)[0], items: list })
  }

  // Известные проблемы: про них знают (backend app/known.py), алерт молчит, пока не стало хуже.
  // Отдельный серый блок вместо "Что сломано": видно, что висит и что про это написали.
  type KnownRow = {
    key: string; id: number; name: string; cc?: string; text: string; kind: string; section: Section
    srv?: boolean; sec?: string; known: KnownIssue; check?: boolean
  }
  const knownRows: KnownRow[] = [
    ...srvList.flatMap((s) =>
      srvKnown(s, t)
        .map((i, n) => ({
          key: `k-${s.id}-${n}`, id: s.id, name: s.name, cc: s.country, text: i.text,
          kind: i.kind ?? 'server', section: (i.section ?? 'servers') as Section, srv: i.srv ?? true,
          sec: i.sec, known: i.known,
        }))
        .filter((i) => canSee(i.section)),
    ),
    ...(canSee('sites')
      ? (ov?.checks ?? [])
          .filter(
            (c) =>
              c.enabled && knownActive(c.known_issue) &&
              (c.last_status === 'down' || c.last_status === 'degraded' || !!c.flaky_since),
          )
          .map((c) => ({
            key: `kc-${c.id}`, id: c.id, name: c.name, text: c.last_message || c.last_status,
            kind: 'site', section: 'sites' as Section, known: c.known_issue as KnownIssue, check: true,
          }))
      : []),
  ]
  const dropKnown = (it: KnownRow) =>
    (it.check ? dropCheckKnown(it.id) : dropServerKnown(it.id, it.kind)).then(load).catch(toastError)

  // Хосты для ansible: те, что плейбук реально чинит - устаревший helper (переустановка)
  // ИЛИ не включен watchdog (helper agent-watchdog, ALWAYS)
  const rolloutHosts = fleetHosts(srvList)
  // Блок "Обновления": строки агента и helper'ов со своими кнопками (подтверждение вторым
  // кликом в ту же точку, прогресс в строке, по успеху строка уходит сама) - FleetUpdate.tsx,
  // строка агента та же, что в баннере "Серверов". Ниже - то, что кнопкой не чинится
  const canUpd = !isViewer && showSrv
  const agentRowOn = showSrv && (agentBehind(srvList, avail).some((s) => s.online) || !!fleetRun.agent)
  const helperRowOn = showSrv && (rolloutHosts.length > 0 || !!fleetRun.helpers)
  const updN = fleet.length + (agentRowOn ? 1 : 0) + (helperRowOn ? 1 : 0)
  // У нескольких строк одного сервера может быть общий ключ заглушки, например disk_health.
  const brokenRef = (it: Broken): RecheckRef =>
    ({ object_type: it.section === 'sites' ? 'check' : 'server', object_id: it.id, kind: it.kind })
  const pickerKey = (it: Broken) => JSON.stringify([it.key, it.mute])
  // Закрыть одним кликом, не заходя в карточку: изменения доступа - "это мы" (лента остается, новое
  // изменение снова придет алертом), остальное с кнопкой "Починили" (app/fixed.py) - алерт закрывается
  // сейчас, счет по окну заново; беда еще видна - бэкенд отказывает 409, текст отказа в тосте.
  // "Что сделали" можно написать в карточке сервера, здесь - без текста
  const fixOf = (it: Broken) => {
    if (isViewer || it.section === 'sites' || (it.kind !== 'access_change' && !FIX_KINDS.has(it.kind))) return null
    const row = `broken-${it.key}`
    const ack = it.kind === 'access_change'
    return {
      row, ack, busy: fixBusy === row,
      label: ack ? t('Это мы') : t('Починили'),
      tip: ack
        ? t('Это мы, все в порядке: строка уйдет, новое изменение доступа снова придет алертом')
        : t('Починили: алерт закроется сейчас, счет начнется заново. Повторится - алерт придет как обычно.'),
      run: () => {
        setFixBusy(row)
        ;(ack ? ackChanges(it.id) : setServerFixed(it.id, it.kind, ''))
          .then(() => { markDone([row]); load() })
          .catch(toastError)
          .finally(() => setFixBusy((cur) => (cur === row ? null : cur)))
      },
    }
  }
  // extra - проверки свернутых в строку сервера сайтов (foldedSites)
  const brokenActions = (it: Broken, extra: RecheckRef[] = []) => {
    if (isViewer) return null
    const recheck = recheckAction([brokenRef(it), ...extra])
    const fix = fixOf(it)
    if (!recheck && !fix && !it.markable && !it.mute && !(it.listenPort && it.since)) return null
    const pinLabel = t('Известная проблема: алерт молчит, пока не станет хуже')
    const muteLabel = it.mute ? oomMuteText(it.mute) ?? t('Не алертить') : ''
    const picker = pickerKey(it)
    return <>
      {!!it.listenPort && it.since && (
        <RetirePortButton id={it.id} port={it.listenPort} since={it.since} onUnauthorized={onUnauthorized}
          onDone={(port, since) => {
            markDone([`broken-${it.key}`])
            replaceServers((prev) => prev.map((s) => s.id === it.id ? {
              ...s, problems: s.problems?.filter((p) => !(p.kind === 'listen_gone' && p.listen_port === port && p.since === since)),
            } : s))
          }} />
      )}
      {fix && (
        <button type="button" className="ghost small" title={fix.tip} disabled={fix.busy} onClick={fix.run}>
          <span aria-hidden="true">{fix.busy ? '◌ ' : '✅ '}</span>{fix.label}
        </button>
      )}
      {recheck}
      {it.markable && (
        <button type="button" className="ghost small" title={pinLabel}
          onClick={() => setKnownFor({ id: it.id, kind: it.kind, title: `${it.name} - ${it.text}`, row: `broken-${it.key}` })}>
          <span aria-hidden="true">📌 </span>{t('Отметить как известную')}
        </button>
      )}
      {it.mute && mutePick === picker && (
        <span className="home-mute-pick" role="group" aria-label={t('не алертить:')}>
          <span className="muted">{oomMuteText(it.mute) ? `${oomMuteText(it.mute)}:` : t('не алертить:')}</span>
          {[
            { h: 1, l: t('1 час') },
            { h: 24, l: t('1 день') },
            { h: 24 * 7, l: t('1 неделя') },
            { h: -1, l: t('постоянно') },
            // ключ без снуза на время понимает только "постоянно" (выбор открыли клавишей m в инбоксе)
          ].filter(({ h }) => h < 0 || snoozable(it.mute!)).map(({ h, l }) => (
            <button type="button" key={h} className="home-mute-opt" onClick={() => muteFor(it.id, it.mute!, h, `broken-${it.key}`)}>
              {l}
            </button>
          ))}
          <button type="button" className="home-mute-opt muted" aria-label={t('Закрыть')} onClick={() => setMutePick(null)}>✕</button>
        </span>
      )}
      {it.mute && mutePick !== picker && (
        <button type="button" className="ghost small"
          onClick={() => {
            if (snoozable(it.mute!)) setMutePick(picker)
            else quickMute(it.id, [it.mute!], `broken-${it.key}`)
          }}>
          <span aria-hidden="true">🔕 </span>{muteLabel}
        </button>
      )}
    </>
  }
  const siteRefs = (sites: Check[]): RecheckRef[] =>
    sites.map((c) => ({ object_type: 'check', object_id: c.id, kind: 'status' }))
  // sites - сайты молчащего сервера, свернутые в его красную строку (foldedSites): чип и строка в подробностях
  const brokenIssue = (it: Broken, sites: Check[] = []): QueueIssue => {
    const title = queueSignalPreview(it.text, it.kind, t)
    const names = sites.map((c) => c.name)
    const details = [
      title !== it.text && it.text,
      names.length > 0 && t('сайты на нем ждут его: {list}', { list: shortList(names, t) }),
    ].filter(Boolean).join('\n')
    return {
      icon: ISSUE_ICON[it.kind] ?? '⚠️', title, name: it.name, country: it.cc, age: sinceShort(it.since, t),
      details: details || undefined, note: it.note, actions: () => brokenActions(it, siteRefs(sites)),
      context: names.length > 0 ? (
        <span className="type-chip parent-chip" title={t('сайты на нем ждут его: {list}', { list: names.join(', ') })}>
          🌐 {t('сайтов: {n}', { n: names.length })}
        </span>
      ) : undefined,
      onOpen: () => onOpen(it.section, it.id, it.srv, it.sec),
    }
  }
  const brokenMembers = (items: Broken[]) => (
    <ul className="home-queue-inspector-members" role="list" aria-label={t('Серверы группы')}>
      {items.map((it) => {
        const [, detail] = splitHead(it.text)
        return <HomeIssueMember key={it.key} name={it.name} country={it.cc} detail={detail}
          age={sinceShort(it.since, t)} extra={it.note} actions={brokenActions(it)}
          onOpen={() => onOpen(it.section, it.id, it.srv, it.sec)} />
      })}
    </ul>
  )
  const actContent = (it: ActItem) => {
    const name = it.name ?? ''
    const namePrefix = name + ': '
    const text = name && it.text.startsWith(namePrefix) ? it.text.slice(namePrefix.length) : it.text
    return { name, text, preview: queuePreview(text) }
  }
  const muteAct = (it: ActItem): Promise<boolean> => {
    setActBusy(true)
    return muteActs([it], true).then((n) => n > 0).finally(() => setActBusy(false))
  }
  const actActions = (it: ActItem, useLabel = false) => {
    if (isViewer) return null
    const tip = it.grp ? grpMuteTip(it.grp, t) : ''
    return <>
      {recheckAction(actRef(it))}
      {it.mute && it.grp && (
        <button type="button" className={useLabel ? 'ghost small' : 'quick-mute'} title={tip} aria-label={tip} disabled={actBusy}
          onClick={() => void muteAct(it)}>
          <span aria-hidden="true">🔕</span>{useLabel && ` ${t('Не алертить')}`}
        </button>
      )}
    </>
  }
  const actRow = (it: ActItem) => {
    const { name, text, preview } = actContent(it)
    return (
      <HomeQueueEntry key={it.key} name={name} onOpen={() => onOpen(it.section, it.id, it.srv, it.sec)}
        dot={it.fleet ? 'lk-dot-info' : 'lk-dot-warn'} icon={it.icon} actions={actActions(it)}
        details={preview !== text || it.tip ? [text, it.tip].filter(Boolean).join('\n') : undefined}>
        <CountryFlag code={it.cc} /> {text !== it.text && <b>{name}</b>}
        {text !== it.text ? <span className="muted"> - {preview}</span> : preview}
      </HomeQueueEntry>
    )
  }
  // заглушено на время целиком (wideMutes): строка на сервер, ведет в его карточку
  const wideRows = canSee('servers')
    ? srvList.map((s) => ({ s, items: wideMutes(s, t) })).filter((x) => x.items.length > 0)
        .sort((a, b) => a.s.name.localeCompare(b.s.name))
    : []
  // сервисные алерты сервера молчат (backend app/alert_category.py): их проблемы на главную не идут, а
  // сам сервер - строкой "к сведению" с возвратом
  const svcRows = canSee('servers')
    ? srvList.flatMap((s) => {
        const m = srvServicesMuted(s)
        return m ? [{ s, m }] : []
      }).sort((a, b) => a.s.name.localeCompare(b.s.name))
    : []
  const liftSvc = (s: Server) => {
    setWideBusy(`svc|${s.id}`)
    muteServerServices(s.id, 0).then(load).catch(toastError).finally(() => setWideBusy(''))
  }
  // вернуть: снять ключ теми же ручками, что в "Заглушено" (mutes.tsx liftMute) - снуз на 0 часов
  const liftWide = (s: Server, i: WideMute) => {
    const id = `${s.id}|${i.key}|${i.until ?? ''}`
    setWideBusy(id)
    liftMute(s, i).then(load).catch(toastError).finally(() => setWideBusy(''))
  }
  // вернуть все, где тихо: по одной, у сервера по очереди (alert_snoozes сохраняется целиком)
  const wideQuiet = wideRows.flatMap(({ s, items }) => items.filter((i) => muteQuiet(i)).map((i) => ({ s, i })))
  const liftQuiet = async () => {
    setWideBusy('*')
    for (const { s, i } of wideQuiet) await liftMute(s, i).catch(toastError)
    setWideBusy('')
    load()
  }
  // временная заглушка кончилась, а проблема есть (app/mute_watch.py): панель держит ее и спрашивает,
  // что дальше - продлить, насовсем или вернуть алерты. Любые: и вид целиком, и одна вещь
  const overRows = canSee('servers')
    ? srvList.flatMap((s) => collectMutes(s, t, ['alert']).filter((i) => i.over).map((i) => ({ s, i })))
        .sort((a, b) => a.s.name.localeCompare(b.s.name) || a.i.label.localeCompare(b.i.label))
    : []
  // hours > 0 - продлить, -1 - насовсем (мьют, снуз снимается), 0 - вернуть алерты
  const overAct = async (s: Server, i: MuteItem, hours: number) => {
    setWideBusy(`over|${s.id}|${i.key}`)
    try {
      if (hours < 0) await muteServerKeys(s.id, [i.key])
      const h = Math.max(hours, 0)
      await (i.key === '' ? snoozeServer(s.id, h) : snoozeServerAlert(s.id, i.key, h))
    } catch {
      // сеть или права: строка останется, повторят
    }
    setWideBusy('')
    load()
  }
  const whenText = (u: string) =>
    new Date(u).toLocaleString(uiLocale(), { day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit' })
  // бэкап вышел за ночное окно: мягкое уведомление (НЕ алерт, не в Telegram)
  const late = canSee('backups')
    ? srvList.map((s) => ({ s, note: backupWindowNote(s) })).filter((x) => x.note)
    : []
  const expiryIssue = (w: Warn, off = false): QueueIssue => {
    const key = `${w.kind}-${w.id}`
    const e = expEntry(w.check, w.kind)
    const what = t(w.kind === 'ssl' ? 'TLS-сертификат' : 'Срок регистрации домена')
    const signal = w.days < 0 ? t('{what} истёк', { what })
      : w.days === 0 ? t('{what} истекает сегодня', { what }) : t('{what} истекает через {n} дн.', { what, n: w.days })
    const expiryMessage = w.kind === 'ssl' ? w.check.ssl_message : w.check.domain_message
    const extra = [expiryMessage, off && e ? expSnoozeTip(e, t) : ''].filter(Boolean).join('\n')
    const muteLabel = t(w.kind === 'domain'
      ? 'Напомнить позже или не следить за доменом'
      : 'Напомнить позже или не следить за сертификатом')
    const actions = () => (!isViewer || off) && (
      <span className="home-site-alert-actions">
        {!off && recheckAction(w.members.map((id) => ({ object_type: 'check', object_id: id, kind: w.kind })))}
        {off ? (
          <ExpirySnoozeState check={w.check} kind={w.kind} canEdit={!isViewer} onDone={load} />
        ) : !isViewer && warnPick === key ? (
          <ExpirySnoozePick check={w.check} kind={w.kind} onDone={() => {
            markDone([key])
            load()
          }}
            onClose={() => setWarnPick((current) => current === key ? null : current)} />
        ) : !isViewer && (
          <button type="button" className="ghost small" onClick={() => setWarnPick(key)}>
            <span aria-hidden="true">🔕 </span>{muteLabel}
          </button>
        )}
      </span>
    )
    return {
      icon: w.kind === 'ssl' ? '🔐' : '🌐', title: signal, name: w.name, details: extra, actions,
      context: w.more ? ` · ${t('мониторов: {n}', { n: w.more + 1 })}` : undefined,
      onOpen: () => onOpen('sites', w.id, false, 'exp'),
    }
  }
  const mutedExpiryRow = (w: Warn) => {
    const issue = expiryIssue(w, true)
    return <HomeQueueEntry key={`${w.kind}-${w.id}`} name={w.name} onOpen={() => onOpen('sites', w.id, false, 'exp')}
      className="home-site-alert home-attention-subrow home-attention-muted"
      dot="" icon={issue.icon} actions={issue.actions?.()} details={issue.details}>
      <HomeQueueSignal signal={issue.title} name={w.name} fullSignal={issue.details} context={issue.context} />
    </HomeQueueEntry>
  }
  const siteStatusIssue = (c: Check): QueueIssue => {
    const status = t(c.last_status === 'down' ? 'Недоступно' : c.last_status === 'degraded' ? 'Деградация' : 'Отвечает через раз')
    const message = c.last_status !== 'up' ? c.last_message ?? '' : ''
    const signal = [status, message].filter(Boolean).join(' · ')
    const preview = queueSignalPreview(signal, 'status', t)
    const age = c.last_status === 'up' ? sinceShort(c.flaky_since, t) : ''
    const parents = (c.parents ?? []).filter((p) => p.silent)
    const parentWarning = t('сервер не на связи, алерты монитора ждут его')
    const details = [preview !== signal && signal, ...parents.map((p) => `${p.name} - ${parentWarning}`)]
      .filter(Boolean).join('\n')
    const context = parents.length > 0 && (
      <span className="type-chip parent-chip" title={parentWarning}>
        ⛓ {shortList(parents.map((p) => p.name), t, 1)}
      </span>
    )
    return {
      icon: '🌐', title: preview, name: c.name, age, context, details,
      actions: () => recheckAction([{ object_type: 'check', object_id: c.id, kind: 'status' }]),
      onOpen: () => onOpen('sites', c.id),
    }
  }

  const sectionLabels: Partial<Record<Section, string>> = {
    sites: t('Сайты'), servers: t('Серверы'), services: t('Сервисы'),
    docker: 'Docker', kuber: 'Kubernetes', backups: t('Бэкапы'),
  }
  type RowExtra = Pick<QueueRow, 'objects' | 'recheck' | 'mutes'>
    & Partial<Pick<QueueRow, 'members' | 'ids' | 'muteKey' | 'mutePicker' | 'muteBusy' | 'markKnown' | 'fix'>>
  const queueRow = (key: string, section: Section, critical: boolean, issue: QueueIssue, extra: RowExtra): QueueRow =>
    ({ ...issue, key, area: tallyTile(section), critical, sectionLabel: sectionLabels[section] ?? section, ...extra })
  // ключи заглушки строк для массовых действий; учетка только для просмотра не глушит ничего
  const brokenMute = (it: Broken): MuteTarget[] =>
    !isViewer && it.mute ? [{ server: it.id, key: it.mute, mode: 'alert', snooze: snoozable(it.mute) }] : []
  const actMute = (it: ActItem): MuteTarget[] =>
    !isViewer && it.id != null && it.mute && it.grp ? [{ server: it.id, key: it.mute, mode: 'new', snooze: false }] : []
  const objs = (list: (string | undefined)[]) => [...new Set(list.filter((x): x is string => !!x))]
  // красная строка сервера в очереди: первая на сервер принимает сайты, которые ждут его (foldedSites)
  const srvDownRow = new Map<number, string>()
  for (const row of brokenRows) {
    const it = 'one' in row ? row.one : null
    if (it?.srv && it.section === 'servers' && it.tone === 't-down' && !srvDownRow.has(it.id)) srvDownRow.set(it.id, it.key)
  }
  const fold = canSee('sites')
    ? foldedSites(downChecks, new Set(srvDownRow.keys()))
    : { byServer: new Map<number, Check[]>(), folded: new Set<number>() }
  const queueRows: QueueRow[] = [
    ...brokenRows.map((row) => {
      if ('one' in row) {
        const it = row.one
        const sites = srvDownRow.get(it.id) === it.key ? fold.byServer.get(it.id) ?? [] : []
        return queueRow(`broken-${it.key}`, it.section, it.tone === 't-down', brokenIssue(it, sites), {
          objects: objs([it.obj, ...sites.map((c) => `site:${c.id}`)]),
          recheck: eligible([brokenRef(it), ...siteRefs(sites)]), mutes: brokenMute(it),
          muteKey: !isViewer && it.mute ? () => setMutePick(pickerKey(it)) : undefined, mutePicker: true,
          fix: fixOf(it) ?? undefined,
          markKnown: !isViewer && it.markable
            ? () => setKnownFor({ id: it.id, kind: it.kind, title: `${it.name} - ${it.text}`, row: `broken-${it.key}` })
            : undefined,
        })
      }
      const first = row.items[0]
      const sections = [...new Set(row.items.map((it) => sectionLabels[it.section] ?? it.section))]
      const title = queuePreview(row.head)
      return {
        ...queueRow(`broken-group-${row.grp}`, first.section, false, {
          icon: ISSUE_ICON[first.kind] ?? '⚠️', title,
          name: t('серверов: {n}', { n: new Set(row.items.map((it) => it.id)).size }),
          details: title !== row.head ? row.head : undefined,
          actions: () => recheckAction(row.items.map(brokenRef)),
        }, {
          objects: objs(row.items.map((it) => it.obj)), recheck: eligible(row.items.map(brokenRef)),
          mutes: row.items.flatMap(brokenMute), members: () => brokenMembers(row.items),
          ids: row.items.map((it) => `broken-${it.key}`),
        }),
        sectionLabel: sections.join(' · '),
      }
    }),
    ...(canSee('sites') ? [
      ...downChecks.filter((c) => !fold.folded.has(c.id)).map((c) => queueRow(`check-${c.id}`, 'sites', c.last_status === 'down', siteStatusIssue(c), {
        objects: [`site:${c.id}`], recheck: eligible([{ object_type: 'check', object_id: c.id, kind: 'status' }]), mutes: [],
      })),
      ...warns.map((w) => queueRow(`${w.kind}-${w.id}`, 'sites', w.days <= 3, expiryIssue(w), {
        objects: w.members.map((id) => `site:${id}`),
        recheck: eligible(w.members.map((id) => ({ object_type: 'check', object_id: id, kind: w.kind }))), mutes: [],
        muteKey: !isViewer ? () => setWarnPick(`${w.kind}-${w.id}`) : undefined, mutePicker: true,
      })),
    ] : []),
    ...actionRows.map((row) => {
      if ('one' in row) {
        const it = row.one
        const { name, text, preview } = actContent(it)
        const mutes = actMute(it)
        return queueRow(`action-${it.key}`, it.section, false, {
          icon: it.icon, title: preview, name, country: it.cc, actions: () => actActions(it, true),
          details: [preview !== text && text, it.tip && it.tip !== text && it.tip].filter(Boolean).join('\n'),
          onOpen: () => onOpen(it.section, it.id, it.srv, it.sec),
        }, {
          objects: objs([it.id != null ? `srv:${it.id}` : undefined]), recheck: eligible(actRef(it)), mutes,
          // до нового глушится сразу, как 🔕 у строки: вернуть можно в карточке сервера
          muteKey: mutes.length ? () => muteAct(it) : undefined, muteBusy: actBusy,
        })
      }
      const label = grpLabel(row.grp, t)
      const title = queuePreview(label)
      const grp = row.grp
      return queueRow(`action-group-${grp}`, row.items[0].section, false, {
        icon: row.items.some((it) => it.icon === '⛔') ? '⛔' : row.items[0].icon, title,
        name: t('серверов: {n}', { n: row.items.length }),
        context: row.muted.length ? ` · ${t('заглушено {n}', { n: row.muted.length })}` : undefined,
        details: title !== label ? label : undefined,
        actions: () => recheckAction(row.items.flatMap(actRef)),
      }, {
        objects: objs(row.items.map((it) => it.id != null ? `srv:${it.id}` : undefined)),
        recheck: eligible(row.items.flatMap(actRef)), mutes: row.items.flatMap(actMute),
        members: () => <ActGroup grp={grp} items={row.items} muted={row.muted} canMute={!isViewer} busy={grpBusy.has(grp)}
          onMute={(list, on) => {
            setGrpBusy((prev) => new Set(prev).add(grp))
            return muteActs(list, on).finally(() => setGrpBusy((prev) => {
              const next = new Set(prev)
              next.delete(grp)
              return next
            }))
          }} recheckItem={(it) => recheckAction(actRef(it))}
          onOpen={(it) => onOpen(it.section, it.id, it.srv, it.sec)} />,
        ids: row.items.map((it) => `action-${it.key}`),
      })
    }),
  ]

  // Массовая заглушка из инбокса: только ключи, которые понимает выбранный способ (bulkPlan). Сервер за
  // сервером параллельно, ключи одного сервера по очереди (byServer)
  const bulkMute = async (rows: QueueRow[], how: BulkMute) => {
    const plan = bulkPlan(rows)
    const targets = how === 'new' ? plan.untilNew : how === 'forever' ? plan.forever : plan.snooze
    const hours = how === 'hour' ? 1 : how === 'day' ? 24 : 24 * 7
    const done = new Set<string>()
    const errors: string[] = []
    // первый 401 останавливает серию: вход протух, остальные запросы ушли бы впустую
    let stopped = false
    await Promise.all(byServer(targets).map(async (list) => {
      for (const m of list) {
        if (stopped) return
        try {
          if (how === 'new') await muteServerKeys(m.server, [m.key], [], true)
          else if (how === 'forever') await muteServerKeys(m.server, [m.key])
          else await snoozeServerAlert(m.server, m.key, hours)
          done.add(`${m.server}|${m.key}`)
        } catch (e) {
          if (e instanceof ApiError && e.status === 401) {
            if (!stopped) {
              stopped = true
              onUnauthorized()
            }
            return
          }
          errors.push(e instanceof Error && e.message ? e.message : t('Ошибка'))
        }
      }
    }))
    // строка уходит ожидаемо, только если заглушены все ее ключи этого способа; счет - строками
    const applies = (m: MuteTarget) => how === 'new' ? m.mode === 'new' : m.mode === 'alert' && (how === 'forever' || m.snooze)
    const touched = rows.filter((r) => r.mutes.some(applies))
    const full = touched.filter((r) => r.mutes.filter(applies).every((m) => done.has(`${m.server}|${m.key}`)))
    markDone(full.flatMap((r) => r.ids ?? [r.key]))
    const failedKeys = touched.filter((r) => !full.includes(r)).map((r) => r.key)
    if (stopped) return { done: full.length, failed: failedKeys.length, stopped, failedKeys }
    // ошибки - одним сообщением, а не по тосту на ключ
    if (errors.length) {
      const reasons = [...new Set(errors)]
      toastError(t('Не удалось заглушить: {n}', { n: errors.length }) + ' - ' + reasons.slice(0, 3).join('; ')
        + (reasons.length > 3 ? '…' : ''))
    }
    load()
    return { done: full.length, failed: failedKeys.length, stopped, failedKeys }
  }

  const loadingText = t('загрузка…')
  const unavailableText = t('Данные недоступны')
  const siteSummary = ov
    ? t('работают {n} из {total}', { n: ov.up, total: ov.total })
    : loadingText
  const siteDetails = [
    siteSummary,
    ov && ov.partial > 0 && t('частично: {n}', { n: ov.partial }),
    knownDown && t('известных: {n}', { n: knownDown }),
    mutedDomainText,
    ov && ov.open_incidents > 0 && t('открытых инцидентов: {n}', { n: ov.open_incidents }),
  ].filter(Boolean).join(' · ')
  // total - сколько объектов у раздела: полоска плитки показывает долю тех, где беда
  const tiles: { area: TallyTile; label: string; icon: ReactNode; summary: string; title?: string; total: number }[] = [
    { area: 'sites', label: t('Сайты'), icon: <IconSites />, summary: siteSummary, title: siteDetails, total: ov?.total ?? 0 },
    { area: 'servers', label: t(showServicesTile ? 'Сервисы' : 'Серверы'), icon: <IconServers />, total: srvTotal,
      summary: servers ? showServicesTile ? '' : t('онлайн {n} из {total}', { n: srvOnline, total: srvTotal }) : loadingText },
    { area: 'docker', label: 'Docker', icon: <IconDocker />, total: docker.hosts.length,
      summary: servers ? countText(docker, t('запущено: {n}', { n: docker.running })) : loadingText },
    { area: 'kuber', label: 'Kubernetes', icon: <IconKube />, total: kube.hosts.length,
      summary: servers ? countText(kube, t('подов: {n}', { n: kube.running })) : loadingText },
    { area: 'backups', label: t('Бэкапы'), icon: <IconBackups />, total: backupClients.length + backupServers.length,
      summary: servers ? t('под бэкапом: {n}', { n: backupClients.length }) : loadingText,
      title: servers ? t('серверов бэкапа: {n}', { n: backupServers.length }) : undefined },
  ]
  const sourceFor = (area: TallyTile) => area === 'sites' ? sitesSource : serversSource
  const areas: HomeArea[] = tiles.filter(({ area }) => canSee(area) || (area === 'servers' && showServicesTile))
    .map(({ area, label, icon, summary, title, total }) => {
      const { data, failed } = sourceFor(area)
      return {
        area, label, icon, total, title: data !== null ? title : undefined,
        summary: failed ? data !== null ? `${summary} · ${t('данные устарели')}` : unavailableText : summary,
        incomplete: failed || data === null,
        open: () => onNavigate(area === 'servers' && showServicesTile ? 'services' : area),
      }
    })
  const sources = [...new Set(areas.map(({ area }) => sourceFor(area)))]
  const failures: HomeFailure[] = sources.filter((source) => source.failed).map((source) => {
    const sites = source === sitesSource
    const time = source.updatedAt !== null ? ` · ${t('Данные на {time}', {
      time: new Date(source.updatedAt).toLocaleString(lang, { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' }),
    })}` : ''
    return {
      key: sites ? 'sites' : 'servers', retry: source.refresh,
      text: t(sites ? 'Не удалось обновить данные о сайтах' : 'Не удалось обновить данные о серверах') + time,
    }
  })
  const loading = sources.some((source) => source.data === null && !source.failed)

  // Второстепенные блоки: во всех видах раскрыты целиком, без "показать еще"
  const blocks: HomeBlock[] = []
  if (knownRows.length > 0) blocks.push({
    key: 'known', icon: '📌', title: t('Известные проблемы'), count: knownRows.length, tone: 'soft',
    body: (
      <div className="home-attention-list">
        {knownRows.map((it) => (
          <button
            key={it.key}
            className="home-attention-row"
            onClick={() => onOpen(it.section, it.id, it.srv, it.sec)}
          >
            <span className="lk-dot" />
            <span className="home-attention-ico">{it.check ? '🌐' : (ISSUE_ICON[it.kind] ?? '⚠️')}</span>
            <span className="home-attention-txt">
              <CountryFlag code={it.cc} /> <b>{it.name}</b> - {it.text}
              <span className="muted">
                {' '}· {knownText(it.known, t)}
                {knownMeta(it.known, t) ? ` (${knownMeta(it.known, t)})` : ''}
              </span>
            </span>
            {!isViewer && (
              <span className="quick-mute" title={t('Снять отметку: если проблема осталась, придет алерт')}
                onClick={(e) => { e.stopPropagation(); dropKnown(it) }}>
                ✕
              </span>
            )}
            <span className="home-open">→</span>
          </button>
        ))}
      </div>
    ),
  })
  if (updN > 0) blocks.push({
    key: 'updates', icon: '⬆️', title: t('Обновления'), count: updN, tone: 'info',
    body: (
      <>
        {canUpd && <div className="home-queue-actions"><UpdateAllButton servers={srvList} avail={avail} fleet={fleetRun} /></div>}
        <div className="home-attention-list">
          {showSrv && (
            <AgentUpdRow servers={srvList} avail={avail} fleet={fleetRun} canUpd={canUpd}
              onOpen={() => onOpen('servers')} onOpenNode={(id) => onOpen('servers', id)} />
          )}
          {showSrv && (
            <HelperUpdRow servers={srvList} fleet={fleetRun} canUpd={canUpd}
              onOpen={() => onOpen('servers')} onOpenNode={(id) => onOpen('servers', id)} />
          )}
          {fleet.map(actRow)}
        </div>
        {fleetRun.err && <div className="upd-err">{fleetRun.err}</div>}
      </>
    ),
  })
  // Заглушка кончилась, а проблема есть: алерты придержаны, решение за человеком
  if (overRows.length > 0) blocks.push({
    key: 'over', icon: '🔕', title: t('Заглушка кончилась, а проблема есть'), count: overRows.length, tone: 'warn',
    body: (
      <>
        <div className="muted small home-attention-note">
          {t('Алерты по ним панель придержала: придут, если станет хуже. Проблема уйдет - строка пропадет сама')}
        </div>
        <div className="home-attention-list">
          {overRows.map(({ s, i }) => {
            const busy = wideBusy === `over|${s.id}|${i.key}`
            return (
              <div key={`${s.id}|${i.key}`} role="button" tabIndex={0} className="home-attention-row"
                onClick={() => onOpen('servers', s.id, undefined, 'alerts')}
                onKeyDown={(ev) => ev.key === 'Enter' && ev.target === ev.currentTarget && onOpen('servers', s.id, undefined, 'alerts')}>
                <span className="lk-dot lk-dot-warn" />
                <span className="home-attention-ico">🔕</span>
                <span className="home-attention-txt">
                  <CountryFlag code={s.country} /> <b>{s.name}</b> - {i.label}
                  <span className="muted"> ({t('кончилась {d}', { d: muteDate(i.over!) })})</span>
                  <span className="muted small home-over-what">{muteLiveText(i, t)}</span>
                  {!isViewer && (
                    <span className="home-over-acts" onClick={(e) => e.stopPropagation()}>
                      {busy ? (
                        <span className="muted small">...</span>
                      ) : (
                        <>
                          <button className="linklike small" disabled={!!wideBusy} onClick={() => overAct(s, i, 24)}>
                            {t('на день')}
                          </button>
                          <button className="linklike small" disabled={!!wideBusy} onClick={() => overAct(s, i, 24 * 7)}>
                            {t('на неделю')}
                          </button>
                          {i.key !== '' && !i.key.includes('@') && (
                            <button className="linklike small" disabled={!!wideBusy} onClick={() => overAct(s, i, -1)}>
                              {t('насовсем')}
                            </button>
                          )}
                          <button className="linklike small" disabled={!!wideBusy}
                            title={t('Снять заглушку: алерт придет на следующей проверке')}
                            onClick={() => overAct(s, i, 0)}>
                            {t('вернуть алерты')}
                          </button>
                        </>
                      )}
                    </span>
                  )}
                </span>
                <span className="home-open">→</span>
              </div>
            )
          })}
        </div>
      </>
    ),
  })
  if (mutes.length > 0 && isAdmin) blocks.push({
    key: 'coverage', icon: '🔇', title: t('Алерты не придут'), count: mutes.length, tone: 'warn',
    body: <MuteHint items={mutes} onOpen={onOpen} onDone={load} />,
  })
  // подсказка - предложение поменять мониторы, учетке только для просмотра не нужна
  if (probeHints.length > 0 && !isViewer) blocks.push({
    key: 'probe', icon: '🧱', title: t('Похоже на белый список'), count: probeHints.length, tone: 'warn',
    body: <LocalProbeHint items={probeHints} onDone={load} />,
  })
  // Мягкие уведомления (НЕ алерты, не в Telegram): бэкап вышел за ночное окно. Это «к сведению»
  if (late.length > 0) blocks.push({
    key: 'late', icon: '⌛', title: t('Бэкап вышел за окно'), count: late.length, tone: 'soft',
    body: (
      <div className="home-attention-list">
        {late.map(({ s, note }) => (
          <button key={s.id} className="home-attention-row" onClick={() => onOpen('backups', s.id)}>
            <span className="lk-dot" />
            <span className="home-attention-ico">💾</span>
            <span className="home-attention-txt">
              <CountryFlag code={s.country} /> <b>{s.name}</b> - {note}
            </span>
            <span className="home-open">→</span>
          </button>
        ))}
      </div>
    ),
  })
  if (canSee('sites') && warnsOff.length > 0) blocks.push({
    key: 'expmuted', icon: '⏳', title: t('Заглушенные сроки сайтов'), count: warnsOff.length, tone: 'soft',
    body: <div className="home-attention-list">{warnsOff.map(mutedExpiryRow)}</div>,
  })
  // Заглушено на время целиком: к сведению, не беда
  if (wideRows.length > 0) blocks.push({
    key: 'wide', icon: '🔕', title: t('Заглушено на время'), count: wideRows.length, tone: 'soft',
    body: (
      <>
        <div className="muted small home-attention-note">
          {t('Алерты этого вида не приходят ни по одной вещи на сервере, в том числе по новым. Где тихо сутки, заглушка снимется сама')}
        </div>
        <div className="home-attention-list">
          {wideRows.map(({ s, items }) => (
            <div key={s.id} role="button" tabIndex={0} className="home-attention-row home-attention-muted"
              onClick={() => onOpen('servers', s.id)}
              onKeyDown={(ev) => ev.key === 'Enter' && ev.target === ev.currentTarget && onOpen('servers', s.id)}>
              <span className="lk-dot" />
              <span className="home-attention-ico">🔕</span>
              <span className="home-attention-txt">
                <CountryFlag code={s.country} /> <b>{s.name}</b>
                {' - '}
                {items.map((i, n) => {
                  const id = `${s.id}|${i.key}|${i.until ?? ''}`
                  const live = muteLiveText(i, t)
                  return (
                    <span key={id}>
                      {n > 0 && ', '}
                      {i.label}
                      <span className="muted"> ({t('до {d}', { d: whenText(i.until!) })}{live ? `, ${live}` : ''})</span>
                      {!isViewer && (
                        <>
                          {' '}
                          <button className="linklike small" disabled={!!wideBusy}
                            title={t('Вернуть алерты этого вида на сервере')}
                            onClick={(e) => { e.stopPropagation(); liftWide(s, i) }}>
                            {wideBusy === id ? '...' : t('вернуть')}
                          </button>
                        </>
                      )}
                    </span>
                  )
                })}
              </span>
              <span className="home-open">→</span>
            </div>
          ))}
        </div>
        {!isViewer && wideQuiet.length > 0 && (
          <div className="home-sel-foot">
            <button className="linklike small" disabled={!!wideBusy} onClick={liftQuiet}
              title={wideQuiet.map(({ s, i }) => `${s.name} - ${i.label}`).join('\n')}>
              {wideBusy === '*' ? '...' : t('вернуть все, где тихо ({n})', { n: wideQuiet.length })}
            </button>
          </div>
        )}
      </>
    ),
  })
  if (svcRows.length > 0) blocks.push({
    key: 'svcmute', icon: '🔕', title: t('Сервисные алерты молчат'), count: svcRows.length, tone: 'soft',
    body: (
      <>
        <div className="muted small home-attention-note">
          {t('Молчат поды, контейнеры, юниты, очереди, базы, 5xx и ошибки в логах. Недоступность, CPU, память, диски и бэкапы алертят как обычно')}
        </div>
        <div className="home-attention-list">
          {svcRows.map(({ s, m }) => (
            <div key={s.id} role="button" tabIndex={0} className="home-attention-row home-attention-muted"
              onClick={() => onOpen('servers', s.id)}
              onKeyDown={(ev) => ev.key === 'Enter' && ev.target === ev.currentTarget && onOpen('servers', s.id)}>
              <span className="lk-dot" />
              <span className="home-attention-ico">🔕</span>
              <span className="home-attention-txt">
                <CountryFlag code={s.country} /> <b>{s.name}</b>
                <span className="muted">
                  {' '}({m.until ? t('до {d}', { d: whenText(m.until) }) : t('бессрочно')}
                  {m.by ? `, ${t('включил {who}', { who: m.by })}` : ''})
                </span>
                {!isViewer && (
                  <>
                    {' '}
                    <button className="linklike small" disabled={!!wideBusy}
                      title={t('Вернуть сервисные алерты')}
                      onClick={(e) => { e.stopPropagation(); liftSvc(s) }}>
                      {wideBusy === `svc|${s.id}` ? '...' : t('вернуть')}
                    </button>
                  </>
                )}
              </span>
              <span className="home-open">→</span>
            </div>
          ))}
        </div>
      </>
    ),
  })
  if (!isViewer && canSee('sites') && domains.candidates.length > 0) blocks.push({
    key: 'domains', icon: '🧭', title: t('Новые домены'), count: domains.candidates.length, tone: 'info',
    body: <HomeDomainSuggestions state={domains} onAdded={load} onOpenCheck={(id) => onOpen('sites', id)} />,
  })

  // Карта парка: все серверы и сайты, известная проблема без живых - своим цветом
  const knownObjects = new Set(knownRows.map((it) => `${it.check ? 'site' : 'srv'}:${it.id}`))
  // без раздела "Серверы" на карте только серверы, которые учетка и так видит в строках своих разделов
  const mapServers: MapObject[] = showServerData
    ? visibleObjects(srvList.map((s) => ({ key: `srv:${s.id}`, name: s.name, known: knownObjects.has(`srv:${s.id}`) })),
        queueRows, showSrv) : []
  const mapSites: MapObject[] = showSites
    ? (ov?.checks ?? []).filter((c) => c.enabled)
        .map((c) => ({ key: `site:${c.id}`, name: c.name, known: knownObjects.has(`site:${c.id}`) }))
    : []
  // сервер открываем в первом разделе, который учетке виден
  const srvSection: Section = showSrv ? 'servers' : showServicesTile ? 'services'
    : canSee('docker') ? 'docker' : canSee('kuber') ? 'kuber' : 'backups'
  // сервер - в раздел, где у него есть строка (Docker, Kubernetes, бэкапы), иначе в первый видимый
  const openObject = (key: string) => {
    const [kind, id] = key.split(':')
    if (kind === 'site') return onOpen('sites', Number(id))
    const area = objectArea(queueRows, key) ?? knownRows.find((k) => !k.check && `srv:${k.id}` === key)?.section
    const section: Section = area === 'servers' ? srvSection : (area as Section | undefined) ?? srvSection
    onOpen(canSee(section) ? section : srvSection, Number(id))
  }

  const model: HomeModel = {
    rows: queueRows, areas, blocks, failures, loading, incomplete: loading || failures.length > 0,
    servers: mapServers, sites: mapSites, showServers: showServerData, showSites, canAct: !isViewer,
    recheck: rechecks.run,
    recheckBusy: (refs) => refs.some((r) => rechecks.jobs[recheckKey(r)]?.status === 'checking'),
    bulkMute, expectedGone, openObject,
  }
  return (
    <div className="home-page" data-home-view={view}>
      <p className="tagline">{t('Мониторинг инфраструктуры')}</p>
      <RecheckSummary refs={rechecks.last} jobs={rechecks.jobs} err={rechecks.err} />
      {knownFor && (
        <KnownDialog
          title={knownFor.title}
          onClose={() => setKnownFor(null)}
          onSave={async (text, days) => {
            await setServerKnown(knownFor.id, knownFor.kind, text, days)
            markDone([knownFor.row])
            setKnownFor(null)
            load()
          }}
        />
      )}
      {view === 'map' ? <HomeMap model={model} />
        : view === 'inbox' ? <HomeInbox model={model} />
          : <HomeCommand model={model} />}
    </div>
  )
}
