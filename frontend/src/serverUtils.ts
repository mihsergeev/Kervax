import { podFinished } from './api'
import type { KubePod, AlertMode, BackupAudit, BackupInfo, BackupTarget, KnownIssue, DiskHealth, DiskUsage, DockerRisk, MemLimitItem, MemLimitSnap, Server, ServerReport, ServicesMuted, UnitsBlock, WebRate } from './api'
import { uiLocale, tr } from './i18n'
import { fmtBytes } from './units'

// Запросы в минуту по access-логам ноды: блок кладёт root-хелпер webserver-setup, агент
// отдаёт его как есть. Протухший блок (хелпер встал, логи не крутятся) не показываем:
// вчерашний поток выглядел бы как сегодняшний.
export function webRate(r?: ServerReport | null): WebRate | null {
  const w = r?.extras?.['web-rate']
  if (!w || !w.ts || typeof w.rpm !== 'number') return null
  // возраст меряем часами самой ноды (clock_unix): её часы бывают сдвинуты, и живые
  // данные из-за этого пропадали бы
  const nowTs = r?.clock_unix || Date.now() / 1000
  return nowTs - w.ts > 900 ? null : w
}

// Разбор места от helper'а diskusage-setup. Блок обновляется раз в 10 минут, пока раздел
// заполняется; старше двух часов - helper встал, старый разбор за свежий не выдаем.
// Возраст - по часам самой ноды, как у блока веба.
export function diskUsage(r?: ServerReport | null): DiskUsage | null {
  const d = r?.extras?.['disk-usage']
  if (!d || !d.ts || !Array.isArray(d.fs) || !d.fs.length) return null
  const nowTs = r?.clock_unix || Date.now() / 1000
  return nowTs - d.ts > 7200 ? null : d
}

// Здоровье дисков от helper'а diskhealth-setup: блок обновляется раз в 2 минуты, старше
// получаса - helper встал, и показывать вчерашний "все в порядке" нельзя.
export function diskHealth(r?: ServerReport | null): DiskHealth | null {
  const d = r?.extras?.['disk-health']
  if (!d || d.v !== 1 || !d.ts) return null
  const nowTs = r?.clock_unix || Date.now() / 1000
  return nowTs - d.ts > 1800 ? null : d
}

// Упавшие юниты от helper'а units-setup: блок обновляется раз в минуту, старше 10 минут -
// helper встал, старый список за свежий не выдаем.
export function unitsBlock(r?: ServerReport | null): UnitsBlock | null {
  const u = r?.extras?.units
  if (!u || u.v !== 1 || !u.ts || !Array.isArray(u.units)) return null
  const nowTs = r?.clock_unix || Date.now() / 1000
  return nowTs - u.ts > 600 ? null : u
}

// Подпись лога - как у панели (web_log_label): под kubernetes, "контейнер (домены +N)",
// домены, имя или файл. Несколько доменов в одной строке - это один nginx: все свои
// сайты он пишет в общий access-лог, и разделить их можно, только если в формате лога
// есть $host. По этой подписи строки под графиком находят цвет своей полосы. Пути лога нет у
// учетки только для просмотра без галки "может читать логи" (бэкенд его вырезает).
export function webLogLabel(l: { log?: string; name?: string; sites?: string[] }): string {
  let name = l.name ?? ''
  const sites = (l.sites ?? []).filter(Boolean)
  if (name.includes('/')) {
    // под kubernetes - по контроллеру, с доменами его nginx (у ingress-nginx - хосты Ingress)
    name = name.match(POD_RE)?.[1] ?? name
    if (!sites.length) return name
  }
  if (sites.length) {
    const doms = sites.slice(0, 2).join(', ') + (sites.length > 2 ? ` +${sites.length - 2}` : '')
    return (name ? `${name} (${doms})` : doms).slice(0, 120)
  }
  return (name || (l.log ?? '').split('/').pop() || l.log || '?').slice(0, 120)
}

// Под какой полосой графика идет лог: поды одного деплоймента - одна полоса (как
// web_breakdown на бэкенде). Хвосты пода kubernetes - из алфавита без гласных.
const K8S_RAND = '[bcdfghjklmnpqrstvwxz2456789]'
const POD_RE = new RegExp(`^([a-z0-9.-]+/.+?)(?:-${K8S_RAND}{6,10})?-${K8S_RAND}{5}$`)
export function webSeriesName(label: string): string {
  if (!label.includes('/') || label.includes('(')) return label
  return label.match(POD_RE)?.[1] ?? label
}

// Строк в минуту, где код ответа не распознан. Без этого «5xx: 0» значило бы и «ошибок
// нет», и «формат лога незнакомый» - а это противоположные вещи.
export function webUnparsed(r?: ServerReport | null): number {
  return (webRate(r)?.logs ?? []).reduce((a, l) => a + (l.un ?? 0), 0)
}

// --- метрики сервера из последнего снимка (для сортировки/группировки/сводки) ---

// Агент работает пробой новой версии (2.74+): штатный бинарь еще прежний, и если проба сорвется,
// systemd вернет прежнюю версию. Обновление до этого не закончено - панель держит цель
export function agentTrialTip(s: Server, t: (k: string, p?: Record<string, string | number>) => string): string {
  return s.agent_trial_from
    ? t('Агент {v} работает пробой: штатный бинарь пока {from}. Штатной новая версия станет после трех принятых панелью отчетов и пяти минут работы. Если проба сорвется, systemd вернет {from}, и агент повторит обновление.', { v: s.agent_version, from: s.agent_trial_from })
    : t('Агент {v} работает пробой: штатный бинарь пока прежний. Штатной новая версия станет после трех принятых панелью отчетов и пяти минут работы. Если проба сорвется, systemd вернет прежнюю версию, и агент повторит обновление.', { v: s.agent_version })
}

export function srvCpuPct(s: Server): number | null {
  const c = s.last_report?.cpu_percent
  return c != null ? Math.round(c) : null
}
export function srvRamPct(s: Server): number | null {
  const r = s.last_report
  return r?.mem_total ? Math.round(((r.mem_used ?? 0) / r.mem_total) * 100) : null
}

// sec — раздел детали сервера (msec-<sec>), куда ведёт клик по 🔥. Те же имена,
// что в диплинках алертов (_SRV_SECTION в коллекторе), чтобы поведение совпадало.
// mute — ключ для быстрого приглушения ИМЕННО этого сигнала (disk@1 = только предупр.
// диска, крит останется). Панель шлёт его в alert_mutes.
// since - с какого момента проблема видна (ISO): для "Что сломано" - "2 дн"
// section и srv - куда вести с главной, если проблема не про карточку сервера (см. ServerProblem)
// level - уровень с бэкенда (тот же, что у алерта): по нему мьют вида с уровнем (units@1)
// dev - режим сервера об этом молчит (backend app/alert_mode.py): как заглушенное, серым
// svc - заглушено только тем, что молчат сервисные алерты сервера (backend app/alert_category.py)
export type QuietMode = Exclude<AlertMode, 'prod'>
export type SrvIssue = {
  tone: 't-down' | 't-degraded'; text: string; sec?: string; mute?: string; kind?: string; since?: string | null
  section?: 'kuber' | 'services' | 'backups' | 'docker'; srv?: boolean; level?: number; dev?: QuietMode
  listenPort?: number; svc?: boolean
  fresh?: boolean // сломалось после отметки "известная проблема" того же вида
}

// Режим сервера, который о чем-то молчит (backend app/alert_mode.py), у прода его нет
export function quietMode(s: Server): QuietMode | undefined {
  return s.alert_mode === 'dev' || s.alert_mode === 'critical' ? s.alert_mode : undefined
}
export function quietText(mode: QuietMode, text: string, t: (k: string, p?: Record<string, string | number>) => string): string {
  return mode === 'critical' ? t('только аварии: {text}', { text }) : t('разработка: {text}', { text })
}

// Сколько длится проблема, коротко: "40 мин", "5 ч", "3 дн". Меньше минуты - пусто: только что
// появившееся длительностью не подписываем.
export function sinceShort(iso: string | null | undefined, t: (k: string, p?: Record<string, string | number>) => string): string {
  if (!iso) return ''
  const sec = (Date.now() - Date.parse(iso)) / 1000
  if (!Number.isFinite(sec) || sec < 60) return ''
  if (sec < 3600) return t('{n} мин', { n: Math.floor(sec / 60) })
  if (sec < 48 * 3600) return t('{n} ч', { n: Math.floor(sec / 3600) })
  return t('{n} дн', { n: Math.floor(sec / 86400) })
}

// Сколько прошло, без "назад": "молчит 5 мин". sinceShort меньше минуты не пишет вовсе
export function fmtSpan(iso: string): string {
  return sinceShort(iso, tr) || tr('меньше минуты')
}

// Проблемы сервера: оффлайн / CPU / RAM / диск (warn=degraded, ≥alert/crit=down).
// Заглушён ли сигнал (повторяет бэкендовый _muted): базовый ключ `disk` глушит все
// уровни; `disk@N` — уровни ≤ N. Нужно, чтобы приглушённое колокольчиком РЕАЛЬНО уходило
// с главной (иначе «жму — ничего не происходит»).
// Кроме ключа строки (unit:nginx.service) смотрим и вид целиком (units, units@1): широкий мьют
// с прежних кнопок Telegram глушит все вещи этого вида, и строка не должна оставаться красной
function levelMuted(base: string, level: number, mutes: Set<string>): boolean {
  if (mutes.has(base)) return true
  for (const m of mutes) {
    if (!m.startsWith(base + '@')) continue
    const n = parseInt(m.slice(base.length + 1), 10)
    if (!Number.isNaN(n) && level <= n) return true
  }
  return false
}

function srvIssueMuted(i: SrvIssue, mutes: Set<string>): boolean {
  if (i.mute && mutes.has(i.mute)) return true
  // уровень только у вида без хвоста (disk@1): в unit:openvpn@srv.service "@" - часть имени
  const lv = i.mute ? /^([a-z_]+)@(\d)$/.exec(i.mute) : null
  const base = lv ? lv[1] : i.mute
  if (base && levelMuted(base, lv ? parseInt(lv[2], 10) : 3, mutes)) return true
  // вид целиком: уровень строки - с бэкенда, без него считаем худшим (глушит только мьют без уровня
  // или с уровнем 3)
  if (i.kind && i.kind !== base && levelMuted(i.kind, lv ? parseInt(lv[2], 10) : i.level ?? 3, mutes)) return true
  return false
}

export function srvIssuesRaw(
  s: Server,
  t: (k: string, p?: Record<string, string | number>) => string,
): SrvIssue[] {
  // агента еще не ставили: задача, а не поломка (алерта "недоступен" по такому серверу и нет)
  if (!s.online && !s.last_seen)
    return [{ tone: 't-degraded', text: t('агент ещё не выходил на связь'), mute: 'offline', kind: 'offline' }]
  if (!s.online) {
    // агент предупредил о штатной перезагрузке: пока ждем, это не поломка (backend app/going_down.py)
    const gd = s.going_down
    if (gd && gd.kind !== 'stop') {
      const what = gd.kind === 'poweroff' ? t('выключен штатно') : gd.kind === 'reboot' ? t('ушел на перезагрузку')
        : t('система остановлена штатно')
      return [{ tone: gd.wait ? 't-degraded' : 't-down', text: `${what}, ${gd.wait ? t('ждем возврата') : t('не вернулся')}`,
        mute: 'offline', kind: 'offline', since: s.last_seen }]
    }
    // что ответил сервер панели в момент алерта: молчит агент или сама машина (backend app/liveness.py)
    const p = s.offline_probe
    const why = p?.state === 'alive' ? t('сервер отвечает ({where}), молчит агент', { where: p.where ?? '' })
      : p?.state === 'refused' ? t('адрес отвечает отказом ({where}), похоже на перезагрузку', { where: p.where ?? '' })
        : p?.state === 'silent' && p.was ? t('с панели сервер тоже не отвечает, хотя на связи отвечал ({where})', { where: p.was })
          : p?.state === 'silent' ? t('с панели сервер тоже не отвечает')
            // эталон: и на связи панель до сервера не достукивалась, молчание ничего не значит
            : p?.state === 'blind' ? t('с панели не проверить: порты закрыты для нее') : ''
    const head = gd?.kind === 'stop' ? t('агента остановили штатно') : t('оффлайн')
    const text = (why ? `${head} - ${why}` : head) + (s.offline_before ? `; ${s.offline_before}` : '')
    return [{ tone: 't-down', text, mute: 'offline', kind: 'offline', since: s.last_seen }]
  }
  const out: SrvIssue[] = []
  // все, о чем шлют алерты (место и inode, CPU, RAM, температуры, conntrack и троттлинг - по уровню
  // алерта, с его выдержкой, а не по последнему отчету; поломки дисков, прогноз, юниты, часы, DNS, коннекты СУБД,
  // 5xx, очереди, сроки и Flux, дампы и проверки бэкапов), приходит с бэкенда готовым: уровни те
  // же, что у алертов, считать их здесь второй раз незачем
  for (const p of s.problems ?? [])
    out.push({ tone: p.level >= 2 ? 't-down' : 't-degraded', text: p.text, sec: p.sec, mute: p.mute, kind: p.kind,
      since: p.since, section: p.section, srv: p.srv, level: p.level, dev: p.dev ? quietMode(s) : undefined, listenPort: p.listen_port, fresh: p.fresh })
  // с какого момента: панель запоминает начало проблемы каждого вида (alert_since)
  for (const i of out) if (i.since === undefined && i.kind) i.since = s.alert_since?.[i.kind] ?? null
  return out
}

// Отметка "известная проблема" еще в силе: срок не вышел (сборщик снимет ее и сам, но до
// его тика главная не должна прятать то, о чем снова пойдут алерты)
export function knownActive(k?: KnownIssue | null): k is KnownIssue {
  return !!k && (!k.until || Date.parse(k.until) > Date.now())
}

// Известная проблема этого вида, если не стало хуже отмеченного
export function srvKnownOf(s: Server, i: SrvIssue): KnownIssue | null {
  const k = i.kind && !i.fresh ? s.known_issues?.[i.kind] : undefined
  return knownActive(k) && !k.worse ? k : null
}

// Проблемы сервера без приглушенных и без известных: известные показываются отдельно (srvKnown)
// Заглушенное у сервера сейчас: насовсем и на время (снуз 🔕 с главной на час, день, неделю) и виды,
// которые молчат, пока молчат сервисные алерты сервера (services - учитывать ли их)
export function srvMutesNow(s: Server, services = true): Set<string> {
  const out = new Set(s.alert_mutes ?? [])
  const now = Date.now()
  for (const [k, u] of Object.entries(s.alert_snoozes ?? {})) if (Date.parse(u) > now) out.add(k)
  if (services) for (const k of srvServicesMuted(s)?.kinds ?? []) out.add(k)
  return out
}

// Сервисные алерты сервера молчат (backend app/alert_category.py): действующая заглушка или null.
// Срок мог выйти после загрузки списка: тогда ее уже нет
export function srvServicesMuted(s: Server, now = Date.now()): ServicesMuted | null {
  const m = s.services_muted
  if (!m) return null
  return m.until && Date.parse(m.until) <= now ? null : m
}

// Строка молчит: своими заглушками (own - srvMutesNow без сервисных) или потому, что молчат сервисные
// алерты сервера и ее вид сервисный. Кроме строк из keep (инфраструктурные юниты: docker, kubelet, sshd)
function issueMuted(s: Server, i: SrvIssue, own: Set<string>): boolean {
  if (srvIssueMuted(i, own)) return true
  const m = srvServicesMuted(s)
  if (!m || !i.kind || !m.kinds.includes(i.kind)) return false
  return !(i.mute && (m.keep ?? []).includes(i.mute))
}

export function srvIssues(
  s: Server,
  t: (k: string, p?: Record<string, string | number>) => string,
): SrvIssue[] {
  const own = srvMutesNow(s, false)
  return srvIssuesRaw(s, t).filter((i) => !i.dev && !issueMuted(s, i, own) && !srvKnownOf(s, i))
}

// Приглушенные проблемы сервера: на главной их нет, а в карточке раздел с такой проблемой серый с
// пометкой, а не зеленый "все в порядке" рядом с "истёк" или "с проблемой 1". Сюда же то, о чем
// молчит режим сервера (dev): серым с пометкой "разработка" или "только аварии"
export function srvMuted(
  s: Server,
  t: (k: string, p?: Record<string, string | number>) => string,
): SrvIssue[] {
  const own = srvMutesNow(s, false)
  return srvIssuesRaw(s, t).flatMap((i) => (issueMuted(s, i, own)
    ? [{ ...i, dev: undefined, svc: !srvIssueMuted(i, own) }] : i.dev ? [i] : []))
}

// Контейнеры, которые лежали или крутились в цикле уже при подключении: Docker на главной считается по
// контейнерам (sectionIssues.dockerProblems), поэтому и отметка - по именам из нее
export function knownContainers(s: Server, kind: 'docker_down' | 'docker_loop'): string[] {
  const k = s.known_issues?.[kind]
  return knownActive(k) && !k.worse ? k.sig ?? [] : []
}
function dockerKnown(
  s: Server,
  t: (k: string, p?: Record<string, string | number>) => string,
): (SrvIssue & { known: KnownIssue })[] {
  return (['docker_down', 'docker_loop'] as const).flatMap((kind) => {
    const names = knownContainers(s, kind)
    if (!names.length) return []
    const list = names.join(', ')
    const text = kind === 'docker_loop' ? t('перезапускается в цикле {list}', { list })
      : t(names.length === 1 ? 'не работает контейнер {list}' : 'не работают контейнеры {list}', { list })
    return [{ tone: 't-down' as const, text, sec: 'containers', kind, section: 'docker' as const, srv: false,
      known: s.known_issues![kind] }]
  })
}

// Известные проблемы сервера: что сломано и что про это написали
export function srvKnown(
  s: Server,
  t: (k: string, p?: Record<string, string | number>) => string,
): (SrvIssue & { known: KnownIssue })[] {
  const own = srvMutesNow(s, false)
  return srvIssuesRaw(s, t).flatMap((i) => {
    const k = srvKnownOf(s, i)
    return k && !i.dev && !issueMuted(s, i, own) ? [{ ...i, known: k }] : []
  }).concat(dockerKnown(s, t).filter((i) => !issueMuted(s, i, own)))
}

// Плитки главной и счетчик "Серверов": проблемы ("Что сломано") по разделу, куда ведет строка.
// Строки без раздела и с "services" (очереди, воркеры, кроны) - плитка "Серверы", остальные - свои.
// Проблема - красная строка (t-down), предупреждение - желтая: те же цвета, что в списке
export type Tally = { down: number; warn: number }
export type TallyTile = 'servers' | 'docker' | 'kuber' | 'backups' | 'sites'
export function tallyTile(section?: string | null): TallyTile {
  if (!section || section === 'services') return 'servers'
  return section as TallyTile
}
export function tallyIssues(items: { tone: 't-down' | 't-degraded'; section?: string | null }[]): Record<TallyTile, Tally> {
  const out: Record<TallyTile, Tally> = {
    servers: { down: 0, warn: 0 }, docker: { down: 0, warn: 0 }, kuber: { down: 0, warn: 0 },
    backups: { down: 0, warn: 0 }, sites: { down: 0, warn: 0 },
  }
  for (const i of items) {
    const x = out[tallyTile(i.section)]
    if (!x) continue
    if (i.tone === 't-down') x.down++
    else x.warn++
  }
  return out
}
// Серверы с бедой по тем же строкам: с проблемой (есть красная) и только с предупреждениями
export function tallyServers(servers: Server[], t: (k: string, p?: Record<string, string | number>) => string): Tally {
  const out: Tally = { down: 0, warn: 0 }
  for (const s of servers) {
    const all = Object.values(tallyIssues(srvIssues(s, t)))
    if (all.some((x) => x.down > 0)) out.down++
    else if (all.some((x) => x.warn > 0)) out.warn++
  }
  return out
}

// Версия setup-скрипта — строка «мажор.минор» (0.12). Показываем как есть; про
// сравнение знает только бэкенд (_ver_key), фронту сравнивать нечего.
export function fmtSetupVersion(v?: string | null): string {
  return v ? `v${v}` : '?'
}

// Версия и месяц сборки образа внешнего прокси: "v2.5.5, 12.2021". Версия есть не у всех
// образов (у caddy-docker-proxy метки нет), месяц сборки - всегда.
export function proxyBuilt(p: { version?: string; built: number }): string {
  const d = new Date(p.built * 1000)
  const when = `${String(d.getMonth() + 1).padStart(2, '0')}.${d.getFullYear()}`
  return p.version ? `${p.version}, ${when}` : when
}

// Список для одной строки: первые n и "и еще N"
export function shortList(xs: string[], t: (k: string, p?: Record<string, string | number>) => string, n = 5): string {
  return xs.length <= n ? xs.join(', ') : `${xs.slice(0, n).join(', ')} ${t('и еще {n}', { n: xs.length - n })}`
}

// Базы без дампа по именам. Одинаковые СУБД различаются местом: "PostgreSQL (default/postgres)",
// иначе выходило "PostgreSQL, PostgreSQL - нужен отдельный дамп", и непонятно, о каких базах речь
export function dbAuditNames(xs: BackupAudit[]): string[] {
  const where = (x: BackupAudit) => {
    const inst = x.instance || x.container || ''
    const m = /^k8s\.([^.]+)\.[a-z]+\.(.+)$/.exec(inst)
    return m ? `${m[1]}/${m[2]}` : inst
  }
  return xs.map((x) =>
    xs.filter((y) => y.subject === x.subject).length > 1 && where(x) ? `${x.subject} (${where(x)})` : x.subject)
}

// Ключи от хоста у контейнера словами: "privileged, docker-сокет", "cap SYS_ADMIN"
export function dockRiskText(x: DockerRisk, t: (k: string, p?: Record<string, string | number>) => string): string {
  const word: Record<string, string> = { priv: 'privileged', sock: t('docker-сокет'), host: t('корень хоста на запись') }
  return x.flags.map((f) => (f === 'caps' ? `cap ${x.caps.join(', ')}` : word[f] ?? f)).join(', ')
}

// «живой» бэкап: есть systemd-таймер ИЛИ restic на месте и хоть раз бэкапил. Только
// осиротевший метрик (restic снесён, таймера нет) — мёртвый бэкап → нода в «Без бэкапа».
// Один helper backup-setup без настроенного restic - тоже не бэкап: по нему главная
// показывала "под бэкапом 8, все свежие" там, где в "Бэкапах" клиентов 0.
export function backupAlive(b?: BackupInfo | null): boolean {
  if (!b || !b.present) return false
  if (b.configured) return true
  if (b.restic_found && b.metric_present) return true
  return false
}

// свой файловый бэкап ноды (restic/borg/rsync без панели) — нода не «без бэкапа»
export function hasOwnFileBackup(s: Server): boolean {
  return (s.custom_backups ?? []).some((j) => j.files && !j.ignored)
}

// Вышел ли бэкап за «ночное окно». Мягкое уведомление (не алерт): бэкап либо ещё идёт
// после дедлайна, либо завершился позже него. backup_anytime отключает проверку — для
// нод, где дневной бэкап это норма. Возвращает текст уведомления или null.
export function backupWindowNote(s: Server, now: number = Date.now()): string | null {
  if (s.backup_anytime) return null
  const b = s.last_report?.backup
  // метрика без restic и таймера - следы старого бэкапа, ее время к окну отношения не имеет
  if (!b || !backupAlive(b)) return null
  const deadline = s.backup_deadline_hour ?? 8
  const started = b.started_ts ?? 0
  const last = b.last_backup_ts ?? 0
  const duration = b.full_duration_sec ?? 0
  // systemd даёт полную длительность после завершения запуска. Если метрика старее старта,
  // оцениваем конец этого запуска по systemd, чтобы не взять время предыдущего прогона.
  const ended = started > last && duration > 0 ? started + duration : last
  if (!started && !ended) return null
  const hourOf = (ts: number) => new Date(ts * 1000).getHours()
  const hhmm = (ts: number) =>
    new Date(ts * 1000).toLocaleTimeString(uiLocale(), { hour: '2-digit', minute: '2-digit' })
  // Окно - ночь до дедлайна. Начатый днем или вечером (расписание на 18:00, запуск руками) в
  // окно и не собирался: "позже окна" про него вводило в заблуждение
  if (started && hourOf(started) >= deadline && hourOf(started) < 22) return null
  // Дедлайн - ближайшие {deadline}:00 после старта: начатый в 23:30 бэкап укладывается до 8:00
  // завтра. Раньше сверяли только час "сейчас", и в 23:31 любой ночной прогон "не уложился"
  const running = started > ended
  if (running) {
    const end = new Date(started * 1000)
    end.setHours(deadline, 0, 0, 0)
    if (end.getTime() <= started * 1000) end.setDate(end.getDate() + 1)
    if (now >= end.getTime()) {
      return tr('бэкап идёт с {from} и не уложился в окно (до {to}:00)',
                { from: hhmm(started), to: deadline })
    }
    return null
  }
  // завершённый бэкап закончился позже дедлайна (и в тот же «день», а не глубокой ночью)
  if (ended && hourOf(ended) >= deadline && hourOf(ended) < 22) {
    return tr('бэкап закончился в {at} — позже окна (до {to}:00)',
              { at: hhmm(ended), to: deadline })
  }
  return null
}

// Текст отметки: что написал человек, а у поставленной при закрытии подключения - что это
// значит (в записи на бэкенде там короткое "было при подключении")
export function knownText(k: KnownIssue, t: (k: string, p?: Record<string, string | number>) => string): string {
  return k.onboard ? t('было при подключении сервера, отмечено автоматически') : k.text
}

// С каких пор, кто отметил и до какого числа: "с 18.10.2026, admin, до 20.10.2026"
export function knownMeta(k: KnownIssue, t: (k: string, p?: Record<string, string | number>) => string): string {
  const parts = [k.since ? t('с {d}', { d: new Date(k.since).toLocaleDateString(uiLocale()) }) : '', k.by || '']
  if (k.until) parts.push(t('до {d}', { d: new Date(k.until).toLocaleDateString(uiLocale()) }))
  return parts.filter(Boolean).join(', ')
}

// GPU: строка раздела на карте сервера, когда замечаний нет
export function gpuSecLine(s: Server, t: (k: string, p?: Record<string, string | number>) => string): string {
  const sum = s.gpu_sum
  if (!sum) return ''
  if (!sum.helper) return t('карт на шине: {n}, нет helper gpu-setup', { n: sum.n })
  return [
    `${sum.n} x ${sum.models.join(', ')}`,
    sum.util != null ? t('загрузка {p}%', { p: sum.util }) : '',
    sum.mem != null ? t('память {a} из {b} ГБ', { a: sum.mem, b: sum.memt ?? 0 }) : '',
  ].filter(Boolean).join(', ')
}

// Куда идет бэкап ноды: сервер бэкапов из панели (srv), если хост из адреса репозитория - один из
// его адресов или имя, и сам адрес (бэкенд backup_target: хост, порт, канал, без логина и пароля).
// Сначала ищем среди серверов бэкапов (rest-server найден), потом среди всех: сервер бэкапов мог
// еще не отдать статистику. Старый helper адреса не отдает - тогда по имени репозитория со стороны
// сервера бэкапов (репозиторий называется по имени клиента).
export type BackupDest = { name: string; srv?: Server; target?: BackupTarget | null }

function srvAddrs(s: Server): string[] {
  return [...srvIps(s), s.hostname, s.name].filter((x): x is string => !!x).map((x) => x.toLowerCase())
}

// Все известные адреса ноды: внешний, с которого ходит агент (часто меш), локальный и публичные
// на интерфейсах. Тот же набор, что у общего поиска панели (backend/app/search.py)
export function srvIps(s: Server): string[] {
  return [s.access_ip, s.external_ip, s.agent_ip, s.local_ip, ...(s.last_report?.ips ?? [])].filter((x): x is string => !!x)
}

// Поиск по адресу (q уже в нижнем регистре): с начала адреса, а с точкой или двоеточием в запросе -
// и с середины ("244.89"). Голые цифры с середины не ищем: "1" иначе нашел бы почти все ноды
export function ipHit(ips: (string | null | undefined)[], q: string): boolean {
  if (!q) return false
  const mid = /[.:]/.test(q)
  return ips.some((ip) => {
    const a = (ip ?? '').toLowerCase()
    return !!a && (a.startsWith(q) || (mid && a.includes(q)))
  })
}

export const srvIpHit = (s: Server, q: string) => ipHit(srvIps(s), q)

export function backupDest(client: Server, servers: Server[]): BackupDest | null {
  const tg = client.backup_target
  const host = (tg?.host ?? '').toLowerCase()
  if (host) {
    const hits = servers.filter((s) => s.id !== client.id && srvAddrs(s).includes(host))
    const srv = hits.find((s) => s.last_report?.backup_server?.present) ?? hits[0]
    return { name: srv?.name ?? tg!.host, srv, target: tg }
  }
  if (tg) return { name: '', target: tg }
  for (const s of servers) {
    const repos = s.last_report?.backup_server?.repos
    if (repos?.some((r) => r.name === client.hostname || r.name === client.name)) return { name: s.name, srv: s }
  }
  return null
}

// Адрес назначения: "203.0.113.5:64100" (у локального репозитория - путь)
export function backupDestWhere(tg?: BackupTarget | null): string {
  if (!tg) return ''
  if (tg.kind === 'local') return tg.repo
  const host = tg.host.includes(':') ? `[${tg.host}]` : tg.host
  return tg.port ? `${host}:${tg.port}` : host
}

// Лимит так, как его пишут в манифесте: 384Mi, 1Gi (как lim_text на бэкенде)
export function limText(b: number): string {
  if (b > 0 && b % 2 ** 30 === 0) return `${b / 2 ** 30}Gi`
  if (b > 0 && b % 2 ** 20 === 0) return `${b / 2 ** 20}Mi`
  return fmtBytes(b)
}

// "используется 99%, PSI full 4.8, major faults 87/с" - то же, что в алерте
export function memLimFacts(v: MemLimitSnap, t: (k: string, p?: Record<string, string | number>) => string = tr): string {
  const parts = [t('используется {p}%', { p: Math.min(Math.floor((v.cur / v.lim) * 100), 100) })]
  if ((v.full ?? 0) >= 0.1) parts.push(`PSI full ${(v.full ?? 0) < 10 ? (v.full ?? 0).toFixed(1).replace(/\.0$/, '') : Math.round(v.full ?? 0)}`)
  if ((v.mf ?? 0) >= 1) parts.push(t('major faults {n}/с', { n: Math.round(v.mf ?? 0) }))
  else if ((v.rf ?? 0) >= 1) parts.push(t('refault {n}/с', { n: Math.round(v.rf ?? 0) }))
  return parts.join(', ')
}

// Метка у строки контейнера или пода (разделы Docker и Кубер): тормозит у лимита и еще не отмечен
// "так задумано". title - то же, что в алерте
export function memLimChip(x: MemLimitItem | undefined, t: (k: string, p?: Record<string, string | number>) => string = tr) {
  if (!x || x.decided) return null
  return {
    label: t('у лимита памяти {l}', { l: limText(x.v.lim) }),
    title: `${memLimFacts(x.v, t)} - ${t('тормозит, но не падает. Подробности - в карточке сервера, раздел Память')}`,
  }
}

// Сколько запущено в Docker и Kubernetes - одним счетом для главной и списков. Только ноды на связи:
// у молчащих данные старые, и "запущено 20" по ним было бы неправдой. hosts - все ноды раздела
export function dockerCount(servers: Server[]) {
  const hosts = servers.filter((s) => s.last_report?.docker?.present)
  const live = hosts.filter((s) => s.online)
  const all = live.flatMap((s) => s.last_report?.docker?.containers ?? [])
  return { hosts, live, all, running: all.filter((c) => c.state === 'running').length }
}

// Отработавшие поды Job и CronJob - история, в счет не идут. active - должны работать, running - из
// них работают и готовы
export function podCounts(pods: KubePod[]): { running: number; active: number } {
  const active = pods.filter((p) => !podFinished(p))
  return { running: active.filter((p) => p.phase === 'Running' && p.ready).length, active: active.length }
}
export function kubeCount(servers: Server[]) {
  const hosts = servers.filter((s) => s.last_report?.kube?.present)
  const live = hosts.filter((s) => s.online)
  const pods = live.flatMap((s) => (s.last_report?.kube?.access ? s.last_report.kube.pods ?? [] : []))
  return { hosts, live, pods, ...podCounts(pods) }
}
