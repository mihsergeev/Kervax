import { Fragment, useCallback, useEffect, useId, useRef, useState, type ReactNode } from 'react'
import { createPortal } from 'react-dom'
import {
  ApiError,
  acknowledgeBackupGrowth,
  backupCommand,
  backupCommandStatus, getServer,
  backupCredentials,
  backupRepoArchive,
  backupRepoMute,
  backupRepoPlan,
  backupSetup,
  backupSetupStatus,
  CURRENT_BACKUP_HELPER,
  deployBackupServer,
  enableBackupTls,
  listServers,
  moveBackupServerStorage,
  setCustomBackupIgnored,
  type BackupArchiveEntry,
  type BackupCommand,
  type BackupCreds,
  type BackupGroup,
  type BackupInfo,
  type BackupUnitPaths,
  type BackupRun,
  type BackupServerExtra,
  type BackupServerInfo,
  type BackupRepoPlan,
  type BackupSetupJob,
  type CustomBackup,
  type RepoStat,
  type Server,
  muteServerKeys,
  cmdState,
  noAnswer, cmdWaitText,
  type BackupAudit,
} from './api'
import { BACKUP_HTTP_MUTE, backupServerToHttps, backupToHttps, updateServer } from './api'
import { trBackend } from './backendText'
import { backupAlive, backupDest, backupDestWhere, backupWindowNote, dbAuditNames, hasOwnFileBackup, quietMode, shortList, srvIpHit, srvIssues, srvMuted, srvMutesNow, type BackupDest } from './serverUtils'
import { fmtRel } from './ServersPage'
import { CardNav, FreshChip, hushItems, markMuted, OvAreas, OvRows, secInfoOf, type OvRow, type SecDef, type SecInfo, type SecItem } from './cardLayout'
import { OsIcon } from './osIcon'
import { IconServers } from './icons'
import { MirrorModal, MirrorPanel, MirrorRowStatus, RepoMirrorBlock, RepoMirrorSelection } from './BsrvMirror'
import { canMakeMirror, isMirror } from './bsrvMirrorState'
import { backupDiskTone } from './bsrvStorage'
import { CoverageAudit } from './CoverageAudit'
import { helperText } from './helperText'
import { bulkCleanupScript, safeRepoName } from './bulkCleanupScript'
import { shq } from './shell'
import { BACKUP_SERVER_ROOT as BSRV_ROOT, DEFAULT_BACKUP_DATA as DEFAULT_BSRV_STORAGE, backupStorageGuard, safeBackupDataDir } from './backupStorageCommand'
import { useAuth } from './auth'
import { useEscape } from './useEscape'
import { DEFAULT_EXCLUDES, PATHS, pathLines, pathsQuestion, type BackupPaths } from './backupPaths'
import { holdTab, inTurn } from './inTurn'
import { readReq } from './readMark'
import type { Sent } from './keptWrites'
import { useLive } from './useLive'
import { isAbort, usePoll, useUnmountSignal, waitCommand } from './poll'
import { useUrlCard, useUrlParam } from './deeplink'
import { uiLocale, useI18n, currentLang, tr } from './i18n'
import { copyText } from './clipboard'
import { getToken } from './sessionToken'
import { toastError } from './toast'
import { MuteChip, collectMutes, muteRows, mutesTileSub } from './mutes'
import { MutesPanel } from './MutesPanel'
import { DeadBlocks, LegacyPlaque, OffRows, RowFix, bsrvFixText, offLines, rotationAction, rotationLines } from './BsrvCleanup'
import { FixCmd, FixSteps } from './FixSteps'
import { CountryFlag } from './CountryFlag'
import { byteUnits, fmtDur } from './units'
import { NetTile, TileFilterChip, useTileFilter, type Tone } from './NetLinks'
import { HomeTile, tileIssues } from './HomeTiles'
import { backupProblems, byTone, probRows, srvIssueRows } from './sectionIssues'
import {
  bsrvExtra, bsrvRepoProblems, lockAge, repoBad, repoCtx, repoRot, repoRunning, repoState, repoTone,
  type RepoCtx, type RepoProblem, type RepoTone,
} from './bsrvRepos'

// Сводка покрытия, когда замечаний нет: базы на ноде могут быть и без дампа панели - их бэкапит
// владелец (галка "бэкаплю сам"). Раньше тут было "баз не найдено" рядом с плиткой "Баз на ноде 1"
function coverageLine(audit: BackupAudit[], selfDb: boolean, t: (k: string, p?: Record<string, string | number>) => string): string {
  const okDb = audit.filter((x) => x.kind === 'db_ok').length
  const ownDb = selfDb ? audit.filter((x) => x.kind === 'db').length : 0
  const pausedDb = audit.filter((x) => x.kind === 'db_paused').length
  if (!okDb && !ownDb && pausedDb && !audit.some((x) => x.kind === 'db')) return t('остановлено баз: {n}', { n: pausedDb })
  if (!okDb && !ownDb) return audit.some((x) => x.kind === 'db') ? t('баз без дампа: {n}', { n: audit.filter((x) => x.kind === 'db').length }) : t('баз не найдено')
  return [okDb && t('бэкапится баз: {n}', { n: okDb }), ownDb && t('бэкапите сами: {n}', { n: ownDb })].filter(Boolean).join(', ')
}

// Команда бэкапа ноде: в очередь после предыдущих, и только пока вход тот же. Зависший запрос
// обрывается и очередь дальше не держит
function sendCommand(serverId: number, body: Parameters<typeof backupCommand>[1]): Promise<BackupCommand> {
  const token = getToken()
  return inTurn(serverId, () => {
    if (getToken() !== token) throw new DOMException('Session changed', 'AbortError')
    return backupCommand(serverId, body, AbortSignal.timeout(30_000))
  })
}

// signal - блок с кнопкой ушел с экрана: закрыли карточку или перешли в другой ее раздел. Команда
// уже у агента и доработает сама, а ждать ее итог (до 24 с) некому: опрос статуса прекращается.
// onChanged при этом зовется сразу: это load страницы через usePoll (ушла и страница - запроса нет),
// уже сохраненное видно без ожидания, итог самой команды придет обычным опросом
async function runAndWait(
  serverId: number,
  body: Parameters<typeof backupCommand>[1],
  signal?: AbortSignal,
): Promise<BackupCommand> {
  const c = await sendCommand(serverId, body)
  signal?.throwIfAborted()
  return waitCommand(c, () => backupCommandStatus(serverId, c.id), 60, signal, 400)
}

// Сколько раз, по одному в 5 с, досматриваем итог, на который нода сразу не ответила: панель закрывает
// команду через 10 минут (backend collector.py _CMD_STUCK_SECONDS), и отказ надо застать
const LATE_TRIES = 180

// Вкладка «Бэкапы» (Фаза 1 — статус, read-only): компактный список нод с restic-бэкапом;
// клик по ноде → модалка с деталями (свежесть, успех, таймер, длительность, заметки).
// Агент снимает статус БЕЗ секретов (метрики node_exporter + systemctl show) — панель
// не видит пароли/URL/сервер назначения, обфускация клиента сохраняется.

const STALE_SECONDS = 2 * 86400

type BStatus = 'ok' | 'failed' | 'stale' | 'skipped' | 'unknown'

function backupStatus(b: BackupInfo): BStatus {
  // ноды со старым runner'ом метрик не пишут: агент (1.49+) берёт время из systemd,
  // а успех — из Result юнита. Такой бэкап полноценно оцениваем, а не прячем в «unknown»
  if (!b.metric_present && b.ts_source !== 'systemd') return 'unknown'
  if (b.ts_source === 'systemd') {
    const res = (b.service_result || '').trim()
    if (res && res !== 'success') return 'failed'
  } else if (b.success === 0) {
    return 'failed'
  }
  const ts = b.last_backup_ts || 0
  if (ts && Date.now() / 1000 - ts > STALE_SECONDS) return 'stale'
  if (b.skipped) return 'skipped'
  return 'ok'
}
function statusTone(st: BStatus): string {
  if (st === 'ok') return 't-up'
  if (st === 'failed' || st === 'stale') return 't-down'
  if (st === 'skipped') return 't-degraded'
  return 't-degraded'
}
// тон плитки по статусу бэкапа
const TILE: Record<BStatus, Tone | undefined> = { ok: 'ok', failed: 'bad', stale: 'bad', skipped: 'warn', unknown: undefined }
// подпись плитки из частей (пустые выкидываем)
const subOf = (...parts: (string | false | 0 | undefined)[]) => parts.filter(Boolean).join(' · ')
// заполнение тома с репозиториями, % (null: helper старше 0.18, данных нет)
function diskPct(info: BackupServerInfo): number | null {
  const total = info.disk_total || 0
  return total ? Math.min(100, Math.round(((info.disk_used || 0) / total) * 100)) : null
}

function diskFree(info: BackupServerInfo): number {
  return info.disk_free ?? Math.max((info.disk_total || 0) - (info.disk_used || 0), 0)
}

// В списке и для назначений без карточки сохраняем адрес и предупреждение о незашифрованном HTTP.
function DestLabel({ dest }: { dest: BackupDest }) {
  const tg = dest.target
  const where = backupDestWhere(tg)
  const proto = tg && tg.kind !== 'local' ? (
    <span className={tg.insecure && !tg.muted ? 't-degraded' : undefined}>{tg.proto}</span>
  ) : null
  const addr = where || proto ? <>{where}{where && proto ? ', ' : ''}{proto}</> : null
  // сервер бэкапов в панели не нашелся: имя - это и есть хост, повторять его не нужно
  if (!dest.srv) return addr ?? <>{dest.name}</>
  return <>{dest.name}{addr && <> ({addr})</>}</>
}

function DestLink({ dest, onOpen }: { dest: BackupDest; onOpen?: (s: Server) => void }) {
  const { t } = useI18n()
  const { srv, target } = dest
  if (!srv || !onOpen) return <><span className="srv-meta-k">{t('куда')}</span> <DestLabel dest={dest} /></>
  const bsrv = srv.last_report?.backup_server?.present
  const proto = target?.proto.toUpperCase()
  return (
    <>
      <span className="srv-meta-k">{t('Бэкап-сервер')}</span>
      <a className="backup-dest-link" href={bsrv ? `?backupsrv=${srv.id}` : `?server=${srv.id}`}
        title={t('открыть сервер бэкапов')} onClick={(e) => {
          if (e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return
          e.preventDefault()
          onOpen(srv)
        }}>
        <IconServers />
        <span>{dest.name}</span>
        <span aria-hidden="true">›</span>
      </a>
      {proto && <span className={target?.insecure && !target.muted ? 't-degraded' : proto === 'HTTPS' ? 't-up' : 'srv-meta-k'}>{proto}</span>}
    </>
  )
}

// Статистику репозитория (физический размер на бэкап-сервере, число снапшотов) панель
// уже знает СО СТОРОНЫ бэкап-сервера (его helper делает du + считает снапшоты). Клиент
// пароль репо не отдаёт, поэтому размер берём отсюда — сопоставляя repo_dest клиента с
// репозиторием на бэкап-сервере по хосту+имени (или по имени, если repo_dest старый).
function backupRepoStat(
  repoDest: string | undefined,
  servers: Server[],
  client?: Server,
): RepoStat | undefined {
  const host = repoDest?.match(/rest:[a-z]+:\/\/([^:/]+)/)?.[1] || ''
  const nameFromDest = repoDest?.match(/rest:[a-z]+:\/\/[^/]+\/([A-Za-z0-9._-]+)/)?.[1]
  const wanted = [nameFromDest, client?.hostname, client?.name].filter(Boolean) as string[]
  for (const s of servers) {
    const repos = s.last_report?.backup_server?.repos
    if (!repos) continue
    if (host && !(s.external_ip === host || s.agent_ip === host || s.hostname === host)) continue
    const r = repos.find((x) => wanted.includes(x.name))
    if (r) return r
  }
  return undefined
}

// Прогоны бэкапа клиента (helper backup-setup 0.32) и обычный прирост за прогон после сжатия -
// медиана последних 14, как у алерта о скачке
function backupRuns(s: Server): BackupRun[] {
  const b = s.last_report?.extras?.['backup-runs']
  return b && b.v === 1 && Array.isArray(b.runs) ? b.runs.slice().sort((x, y) => x.ts - y.ts) : []
}
function usualGrowth(runs: BackupRun[]): number {
  const v = runs.slice(-14).map((r) => r.st).sort((a, b) => a - b)
  if (!v.length) return 0
  const m = Math.floor(v.length / 2)
  return v.length % 2 ? v[m] : (v[m - 1] + v[m]) / 2
}

// Сколько каждый прогон добавил в репозиторий (после сжатия) - столбиками, свежий справа;
// подробности прогона - в подсказке столбика
function GrowthBars({ runs }: { runs: BackupRun[] }) {
  const { t } = useI18n()
  const max = Math.max(...runs.map((r) => r.st), 1)
  const w = 6
  const gap = 2
  const h = 44
  return (
    <svg className="growth-bars" width={runs.length * (w + gap)} height={h} role="img"
      aria-label={t('Прирост бэкапа по прогонам')}>
      {runs.map((r, i) => {
        const bh = Math.max(1, Math.round((r.st / max) * (h - 2)))
        return (
          <rect key={r.ts} x={i * (w + gap)} y={h - bh} width={w} height={bh} rx={1}>
            <title>
              {`${new Date(r.ts * 1000).toLocaleString(uiLocale())}\n` +
                t('добавлено {a} (после сжатия {s}), прочитано {p} за {d}', {
                  a: fmtBytes(r.add), s: fmtBytes(r.st), p: fmtBytes(r.proc), d: fmtDur(r.dur),
                })}
            </title>
          </rect>
        )
      })}
    </svg>
  )
}

function fmtAgo(ts?: number): string {
  if (!ts) return '—'
  const sec = Math.max(0, Date.now() / 1000 - ts)
  const en = currentLang() === 'en'
  const ago = (n: number, ru: string, e: string) => (en ? `${n} ${e} ago` : `${n} ${ru} назад`)
  if (sec < 3600) return ago(Math.round(sec / 60), 'мин', 'min')
  if (sec < 86400) return ago(Math.round(sec / 3600), 'ч', 'h')
  return ago(Math.round(sec / 86400), 'д', 'd')
}
// «restic 0.18.1 compiled with go1.25.1 on linux/amd64» → «restic 0.18.1»
function shortRestic(v?: string): string {
  if (!v) return ''
  const m = v.match(/restic\s+(\S+)/i)
  return m ? `restic ${m[1]}` : v.split(/\s+/).slice(0, 2).join(' ')
}
// Редактор списка путей с подсветкой прямо в поле: прозрачный <textarea> поверх
// раскрашенного <pre>. Строки из junkSet (стандартный мусор) — серым, остальные (своё) —
// белым. Метрики textarea и pre идентичны (общий класс .backup-paths), поэтому текст,
// строки и каретка совпадают; скролл синхронизируем вручную.
function PathsEditor({ value, onChange, junkSet }: {
  value: string; onChange: (v: string) => void; junkSet: Set<string>
}) {
  const taRef = useRef<HTMLTextAreaElement>(null)
  const preRef = useRef<HTMLPreElement>(null)
  const syncScroll = () => {
    const ta = taRef.current, pre = preRef.current
    if (ta && pre) { pre.scrollTop = ta.scrollTop; pre.scrollLeft = ta.scrollLeft }
  }
  const lines = value.split('\n')
  return (
    <div className="backup-paths-wrap">
      <pre className="backup-paths backup-paths-hl" ref={preRef} aria-hidden="true">
        {lines.map((ln, i) => {
          const p = ln.trim()
          const junk = p !== '' && junkSet.has(p)
          return (
            <span key={i} className={junk ? 'excl-junk' : 'excl-keep'}>
              {ln}{i < lines.length - 1 ? '\n' : ''}
            </span>
          )
        })}
      </pre>
      <textarea
        ref={taRef}
        className="backup-paths backup-paths-edit"
        value={value}
        wrap="off"
        spellCheck={false}
        onChange={(e) => onChange(e.target.value)}
        onScroll={syncScroll}
        placeholder={'/etc\n/var/www\n/home'}
      />
    </div>
  )
}

// Старый runner: restic прямо в ExecStart юнита (или в своем скрипте). Пути показываем как есть, из
// самого юнита, править их отсюда нельзя - применится только после перевода на runner панели (adopt)
function UnitPaths({ backup: b, unit: u }: { backup: BackupInfo; unit: BackupUnitPaths }) {
  const { t } = useI18n()
  const list = (b.mode === 'include' ? b.includes : b.excludes) ?? []
  const where = u.source === 'script' && u.script
    ? t('в скрипте {script} (его запускает {unit})', { script: u.script, unit: u.service })
    : t('в ExecStart юнита {unit}', { unit: u.service })
  return (
    <div className="backup-unit-paths">
      <div className="backup-manage-row">
        <label className="backup-manage-label">{t('Что бэкапить')}</label>
        <span>{!u.parsed ? t('неизвестно') : b.mode === 'include' ? t('Только (include)') : t('Всё, кроме (exclude)')}</span>
      </div>
      <div className="muted small">{t('Задано {where}, панель эти пути не меняет.', { where })}</div>
      {u.parsed ? (
        list.length > 0
          ? <pre className="backup-unit-list">{list.join('\n')}</pre>
          : <div className="muted small">{t('исключений нет, бэкапится весь /')}</div>
      ) : (
        <div className="net-note">
          {t('Разобрать пути из юнита не удалось (путь через переменную или нет файла списка): что бэкапится, панель не знает и дыры в покрытии не ищет.')}
        </div>
      )}
      {(u.files_from.length > 0 || u.exclude_files.length > 0 || u.flags.length > 0) && (
        <div className="muted small">
          {u.files_from.length > 0 && <div>--files-from {u.files_from.join(', ')}</div>}
          {u.exclude_files.length > 0 && <div>--exclude-file {u.exclude_files.join(', ')}</div>}
          {u.flags.length > 0 && <div>{u.flags.map((f) => `--${f}`).join(' ')}</div>}
        </div>
      )}
      {u.adopt ? (
        <>
          <div className="small">
            {t('Чтобы менять пути из панели, переведите бэкап на runner панели (adopt): репозиторий, пути и время останутся те же. Сначала проверка без изменений, потом перевод:')}
          </div>
          <FixCmd cmd={BACKUP_ADOPT_DRY} />
          <FixCmd cmd={BACKUP_ADOPT} />
        </>
      ) : (
        <div className="muted small">
          {t('Чтобы менять пути из панели, бэкап надо перевести на runner панели, но adopt тут не сработает: в юните нет EnvironmentFile с RESTIC_REPOSITORY и RESTIC_PASSWORD. Настройте бэкап заново кнопкой «Переустановить бэкап».')}
        </div>
      )}
    </div>
  )
}
const BACKUP_ADOPT = 'sudo /lib65/kervax/kervax-backup-helper adopt'
const BACKUP_ADOPT_DRY = 'sudo KV_ADOPT_DRYRUN=1 /lib65/kervax/kervax-backup-helper adopt'

const normHM = (v: string) => { const [h, m] = (v || '').split(':'); return h && m ? `${h.padStart(2, '0')}:${m}` : '' }
// Расписание и пути бэкапа: что записано на ноде. Из отчета, а пока он старый - то, что записали
// отсюда, и после ухода из раздела или закрытия окна тоже
function useBackupWritten(s: Server) {
  const b = s.last_report?.backup
  const report = { req: readReq(s), rep: Date.parse(s.last_seen ?? '') || 0 }
  const sched = useLive(normHM(b?.schedule || ''), report, undefined, `${s.id}:schedule`)
  const what = useLive<BackupPaths>({
    mode: b?.mode === 'include' ? 'include' : 'exclude',
    include: (b?.includes || []).join('\n'),
    exclude: (b?.excludes || []).join('\n'),
  }, report, PATHS, `${s.id}:paths`)
  // нода подтвердила запись: какой отчет был последним, помним сразу, раздел могут закрыть
  const confirmed = () => void getServer(s.id).then((x) => {
    const rep = Date.parse(x.last_seen ?? '')
    if (rep) {
      sched.seen(rep)
      what.seen(rep)
    }
  }).catch(() => undefined)
  return { sched, what, confirmed }
}

function ManageSection({ server: s, backup: b, onChanged, onUnsaved }: {
  server: Server; backup: BackupInfo; onChanged: () => void
  onUnsaved: (unsaved: boolean) => void // есть ли недописанное: окно спросит перед уходом
}) {
  const { t } = useI18n()
  const [busy, setBusy] = useState<string | null>(null)
  const [msg, setMsg] = useState<{ ok: boolean; text: string } | null>(null)
  const closed = useUnmountSignal()
  // нетронутое поле следует за нодой и панелью: расписание и пути могли поменять в другом месте,
  // пока окно открыто, и "Сохранить" не должно их вернуть
  // расписание и пути - из отчета ноды, окно - настройка панели
  const row = { req: readReq(s) }
  const { sched, what, confirmed } = useBackupWritten(s)
  const until = useLive(s.backup_deadline_hour ?? 8, row)
  const always = useLive(!!s.backup_anytime, row)
  const schedule = sched.v
  const deadline = until.v
  const anytime = always.v
  const { mode } = what.v
  const paths = what.v[mode]

  const run = async (label: string, body: Parameters<typeof backupCommand>[1]) => {
    const signal = closed()
    setBusy(label)
    setMsg(null)
    try {
      const res = await runAndWait(s.id, body, signal)
      const st = cmdState(res)
      setMsg({ ok: st === 'ok', text: st === 'wait' ? cmdWaitText() : helperText(res.result, t) || (st === 'ok' ? t('готово') : t('ошибка')) })
      onChanged()
    } catch (e) {
      if (isAbort(e, signal)) return onChanged()
      setMsg({ ok: false, text: e instanceof Error ? e.message : t('ошибка') })
    } finally {
      if (!signal.aborted) setBusy(null)
    }
  }

  // список путей правили и здесь, и в другом месте: чужое добавленное и убранное сохраняется
  const curList = pathLines(what.out[mode])
  // «стандартный мусор» (DEFAULT_EXCLUDES) в поле красим серым, всё остальное (своё) —
  // белым, чтобы нестандартные пути были видны прямо в списке. Только в exclude-режиме;
  // в include каждый путь осмысленный → все белые.
  const junkSet = mode === 'exclude' ? new Set(DEFAULT_EXCLUDES) : new Set<string>()
  const schedDirty = sched.dirty
  const winDirty = until.dirty || always.dirty
  // старый runner: пути в юните, панель их не шлет (helper 0.45 и бэкенд тоже откажут)
  const unitRunner = b.runner === 'unit'
  const pathsDirty = !unitRunner && what.dirty
  const dirty = schedDirty || winDirty || pathsDirty
  const pathsLost = !unitRunner && what.lost
  const lost = sched.lost || pathsLost
  const unsaved = dirty && busy !== 'save'
  useEffect(() => {
    onUnsaved(unsaved)
    return () => onUnsaved(false)
  }, [unsaved, onUnsaved])

  // одна кнопка на всё: расписание и пути — команды ноде (узкий helper), окно — настройка
  // панели (updateServer). Шлём последовательно только то, что изменилось.
  const saveAll = async () => {
    if (!dirty && !lost) { setMsg({ ok: true, text: t('нет изменений') }); return }
    // менять нечего, но записано ли прошлое, неизвестно: отправляем его еще раз
    const schedSend = schedDirty || (!dirty && sched.lost)
    const pathsSend = pathsDirty || (!dirty && pathsLost)
    if (schedSend && !/^([01][0-9]|2[0-3]):[0-5][0-9]$/.test(schedule)) {
      setMsg({ ok: false, text: t('время в формате ЧЧ:ММ') }); return
    }
    if (pathsSend && curList.length === 0) {
      setMsg({ ok: false, text: t('список путей пуст') }); return
    }
    // смена путей может урезать бэкап — подтверждаем только если пути реально менялись
    if (pathsSend && !window.confirm(pathsQuestion(what.out, what.now, t, what.lost))) return
    const signal = closed()
    setBusy('save'); setMsg(null)
    // Ушли из раздела, не дождавшись ноды, или она не ответила за отведенное время: команда в очереди и
    // дойдет, вернувшись - видим ее записанной, а отказ ноды снимает ее и виден уведомлением
    const token = getToken()
    const written = { ...what.now, mode, [mode]: curList.join('\n') }
    const writes = [
      schedSend && {
        body: { action: 'set_schedule' as const, schedule },
        saved: () => sched.saved(schedule), sent: () => sched.sent(schedule),
        fail: (e: string) => t('{name}: расписание бэкапа не записано: {e}', { name: s.name, e }),
        lost: () => t('{name}: панель не ответила. Записано ли расписание бэкапа, покажет следующий отчет ноды', { name: s.name }),
      },
      pathsSend && {
        body: { action: 'set_paths' as const, mode, paths: curList },
        saved: () => what.saved(what.v, written), sent: () => what.sent(written),
        fail: (e: string) => t('{name}: пути бэкапа не записаны: {e}', { name: s.name, e }),
        lost: () => t('{name}: панель не ответила. Записаны ли пути бэкапа, покажет следующий отчет ноды', { name: s.name }),
      },
    ].filter((x) => !!x).map((x) => ({ ...x, cmd: undefined as Promise<BackupCommand> | undefined, mark: undefined as Sent | undefined, over: false, noReply: false }))
    type Write = (typeof writes)[number]
    const post = (w: Write) => (w.cmd ??= sendCommand(s.id, w.body))
    let left = false
    const leave = () => {
      if (getToken() !== token) return // вышли из учетки
      left = true
      onChanged() // уже сохраненное видно без ожидания ноды
      // неотправленное - сразу: вернувшись, могут записать следующее, и порядок команд должен быть тот же
      for (const w of writes) if (!w.over && !w.mark) { w.mark = w.sent(); post(w).catch(() => undefined) }
    }
    signal.addEventListener('abort', leave)
    // пути ждут ответа по расписанию: и это время вкладку без вопроса не закрыть
    const free = holdTab()
    const finish = (w: Write, r: BackupCommand) => {
      if (cmdState(r) === 'wait') return
      w.over = true
      if (cmdState(r) === 'fail') throw new Error(helperText(r.result, t) || t('ошибка'))
      if (w.mark) w.mark.done()
      else w.saved()
      confirmed()
    }
    const refused = (w: Write, e: unknown) => {
      if (isAbort(e)) return
      w.mark?.undo()
      const text = w.fail(e instanceof Error ? e.message : t('ошибка'))
      setMsg({ ok: false, text })
      toastError(text)
    }
    const settle = async (w: Write) => {
      let c: BackupCommand
      const reply = post(w)
      if (writes.every((x) => x.cmd)) free() // дальше держит сама очередь
      try {
        c = await reply
      } catch (e) {
        if (!noAnswer(e)) throw e
        // панель могла команду принять: отказом это не назвать, записанной тоже
        w.over = w.noReply = true
        w.mark ??= w.sent()
        w.mark?.lost()
        if (left) toastError(w.lost())
        return
      }
      const poll = () => {
        if (getToken() !== token) throw new DOMException('Session changed', 'AbortError')
        return backupCommandStatus(s.id, c.id).catch((e) => {
          if (!w.mark && !noAnswer(e)) throw e
          return c // команда в очереди, итог ждем дальше: панель могла перезапуститься
        })
      }
      const r = await waitCommand(c, poll, 60, undefined, 400)
      if (cmdState(r) === 'wait') {
        w.mark ??= w.sent()
        waitCommand(r, poll, LATE_TRIES, undefined, 5000).then((x) => {
          finish(w, x)
          if (w.over) setMsg({ ok: true, text: t('Сохранено') })
        }).catch((e) => refused(w, e))
      }
      finish(w, r)
    }
    try {
      if (winDirty) {
        try {
          await updateServer(s.id, {
            backup_deadline_hour: until.dirty ? deadline : undefined,
            backup_anytime: always.dirty ? anytime : undefined,
          })
          if (until.dirty) until.saved(deadline)
          if (always.dirty) always.saved(anytime)
        } catch (e) {
          if (!left) throw e
          toastError(e)
        }
      }
      for (const w of writes) {
        try {
          await settle(w)
        } catch (e) {
          if (!left) throw e
          refused(w, e)
        }
      }
      // о записи без ответа раздел пишет сам, пока отчет ее не прояснит (lost)
      if (!signal.aborted) setMsg(writes.some((w) => w.noReply) ? null : writes.every((w) => w.over) ? { ok: true, text: t('Сохранено') } : { ok: false, text: cmdWaitText() })
      onChanged()
    } catch (e) {
      if (isAbort(e, signal)) return onChanged()
      setMsg({ ok: false, text: e instanceof Error ? e.message : t('ошибка') })
    } finally {
      signal.removeEventListener('abort', leave)
      free()
      if (!signal.aborted) setBusy(null)
    }
  }
  const runNow = () => {
    if (!window.confirm(t('Запустить бэкап сейчас? Обычно не нужно — он идёт ночью по расписанию.'))) return
    run('now', { action: 'run_now' })
  }

  return (
    <div className="backup-manage" id="backup-manage-schedule">
      <div className="backup-manage-row">
        <label className="backup-manage-label">{t('Расписание (ежедневно)')}</label>
        {/* type="time" — браузер сам не даёт набрать «02333:00323»: раньше это было
            обычное текстовое поле, мусор ловился только валидацией при отправке */}
        <input
          className="field-inp backup-time-inp"
          type="time"
          step={60}
          value={schedule}
          onChange={(e) => sched.set(e.target.value)}
        />
      </div>

      {/* «Окно» бэкапа: до какого часа должен закончиться. Позже — мягкое уведомление
          в панели (не Telegram). anytime — для нод, где дневной бэкап это норма. */}
      <div className="backup-manage-row">
        <label className="backup-manage-label">{t('Должен закончиться до, ч')}</label>
        <input
          className="field-inp backup-time-inp" type="number" min={0} max={23}
          value={deadline} disabled={anytime}
          onChange={(e) => until.set(Math.min(23, Math.max(0, Number(e.target.value) || 0)))}
        />
      </div>
      <label className="check-toggle backup-anytime-row">
        <input type="checkbox" checked={anytime} disabled={busy != null}
          onChange={(e) => always.set(e.target.checked)} />
        <span className="muted small">{t('Бэкап в любое время — не уведомлять о выходе за окно (дневные сервисы)')}</span>
      </label>

      {unitRunner && b.unit_paths ? <UnitPaths backup={b} unit={b.unit_paths} /> : (
        <>
          <div className="backup-manage-row">
            <label className="backup-manage-label">{t('Что бэкапить')}</label>
            <div className="win-switch">
              <button className={`win-btn${mode === 'exclude' ? ' win-btn-active' : ''}`} onClick={() => { if (mode !== 'exclude') what.restart({ ...what.now, mode: 'exclude' }) }}>
                {t('Всё, кроме (exclude)')}
              </button>
              <button className={`win-btn${mode === 'include' ? ' win-btn-active' : ''}`} onClick={() => { if (mode !== 'include') what.restart({ ...what.now, mode: 'include' }) }}>
                {t('Только (include)')}
              </button>
            </div>
          </div>
          {/* мусор (стандартные excludes) — серым, своё — белым; всё в одном редактируемом поле */}
          <PathsEditor value={paths} onChange={(text) => what.set({ ...what.v, [mode]: text })} junkSet={junkSet} />
          {mode === 'exclude' && (
            <div className="muted small backup-paths-hint">
              {t('Серым — стандартный мусор, белым — добавленное вами.')}
            </div>
          )}
        </>
      )}
      {/* одна кнопка «Сохранить» на всё (расписание + окно + пути); шлёт только изменённое.
          «Запустить сейчас» намеренно приглушён — бэкап и так идёт ночью по расписанию. */}
      <div className="backup-manage-actions">
        <button disabled={busy != null || (!dirty && !lost)} onClick={saveAll}>
          {busy === 'save' ? '…' : t('Сохранить')}
        </button>
        <button className="backup-runnow-link" disabled={busy != null} onClick={runNow}>
          {busy === 'now' ? t('идёт…') : t('запустить сейчас')}
        </button>
      </div>
      {lost && busy !== 'save' && <div className="small form-error">{t('Панель не ответила. Записано ли изменение, покажет следующий отчет ноды')}</div>}
      {msg && <div className={`small ${msg.ok ? 't-up' : 'form-error'}`}>{msg.text}</div>}
      <div className="muted small">
        {t('Изменения пишутся прямо в конфиг бэкапа на ноде через узкий helper. Внимание: повторный прогон Ansible может их перезаписать.')}
      </div>
    </div>
  )
}

// целевая версия restic для всего парка (совпадает с RESTIC_TARGET_VER в helper)
const RESTIC_TARGET = '0.20.0'
const RESTIC_UPDATE_HELPER = '0.54'
// целевая версия образа rest-server (совпадает с REST_IMAGE в backupserver-setup.sh).
// Тег «latest» когда-то застрял на 0.11.0 (docker не перекачивал) — держим фиксированный.
const RESTSRV_TARGET = '0.15.0'
// с какой версии helper ставит RESTSRV_TARGET: старый поставил бы свою, прежнюю
const RESTSRV_UPDATE_HELPER = '0.47'
// покомпонентное сравнение «мажор.минор.патч» → v < target
function verLt(v: string, target: string): boolean {
  const a = v.split('.').map((x) => parseInt(x, 10))
  const b = target.split('.').map((x) => parseInt(x, 10))
  for (let i = 0; i < Math.max(a.length, b.length); i++) {
    const x = a[i] || 0, y = b[i] || 0
    if (x !== y) return x < y
  }
  return false
}
// ---------- свои бэкапы ноды: настроены без панели, находит helper ----------
const OWN_PROBLEM = ['failed', 'stale', 'disabled']
function ownBackupProblems(s: Server): CustomBackup[] {
  return (s.custom_backups ?? []).filter((j) => OWN_PROBLEM.includes(j.status))
}

// «0 4 * * *» и «*-*-* 04:00:00» — это «ежедневно 04:00»; остальное показываем как есть
function fmtSchedule(sched: string, t: (k: string, p?: Record<string, string | number>) => string): string {
  const v = (sched || '').trim()
  const two = (n: string) => n.padStart(2, '0')
  let m = v.match(/^(\d{1,2})\s+(\d{1,2})\s+\*\s+\*\s+\*$/)
  if (m) return t('ежедневно {time}', { time: `${two(m[2])}:${two(m[1])}` })
  m = v.match(/^(?:\*-\*-\*\s+)?(\d{1,2}):(\d{2})(?::00)?$/)
  if (m) return t('ежедневно {time}', { time: `${two(m[1])}:${m[2]}` })
  if (v === '@daily' || v === 'daily') return t('ежедневно')
  if (v === '@hourly' || v === 'hourly') return t('ежечасно')
  if (v === '@weekly' || v === 'weekly') return t('еженедельно')
  return v || '—'
}

function OwnBackupsChip({ server: s }: { server: Server }) {
  const { t } = useI18n()
  const jobs = (s.custom_backups ?? []).filter((j) => !j.ignored)
  if (jobs.length === 0) return null
  const bad = ownBackupProblems(s).length
  return (
    <span className={`type-chip${bad ? ' t-down' : ''}`} title={jobs.map((j) => j.name).join(', ')}>
      {bad
        ? t('свои бэкапы: {n}, с проблемой: {b}', { n: jobs.length, b: bad })
        : t('свои бэкапы: {n}', { n: jobs.length })}
    </span>
  )
}

function OwnBackupRow({ job: j, canManage, busy, onToggle }: {
  job: CustomBackup; canManage: boolean; busy: boolean; onToggle: () => void
}) {
  const { t } = useI18n()
  const label: Record<CustomBackup['status'], string> = {
    ok: t('работает'), failed: t('ошибка'), stale: t('не свежий'), disabled: t('таймер выключен'), off: t('выключен'),
    running: t('идёт сейчас'), ran: t('запускается'), unknown: t('не видно'), ignored: t('не отслеживается'),
  }
  const tone: Record<CustomBackup['status'], string> = {
    ok: 't-up', running: 't-up', failed: 't-down', stale: 't-degraded', disabled: 't-degraded', off: 'muted',
    ran: '', unknown: 'muted', ignored: 'muted',
  }
  const dot: Record<CustomBackup['status'], string> = {
    ok: 'sdot-up', running: 'sdot-up', failed: 'sdot-down', stale: 'sdot-degraded',
    disabled: 'sdot-degraded', off: 'sdot-unknown', ran: 'sdot-unknown', unknown: 'sdot-unknown', ignored: 'sdot-unknown',
  }
  const where = j.kind === 'cron'
    ? `cron · ${fmtSchedule(j.schedule, t)}`
    : j.kind === 'systemd' ? `${t('таймер')} · ${fmtSchedule(j.schedule, t)}` : t('метрики')
  // «последнее» зависит от того, чем подтверждён итог: у задания без собственного статуса
  // это самый свежий файл бэкапа, у restic — снимок, который он сохранил
  const lastLbl =
    j.metrics || j.kind !== 'cron' || j.evidence === 'state' ? t('последний успех')
      : j.evidence === 'restic' ? t('последний снимок restic')
        : t('свежий файл бэкапа')
  const bits: string[] = []
  if (j.ok_ts) bits.push(`${lastLbl}: ${fmtAgo(j.ok_ts)}`)
  // запуск — отдельно, если он не тот же, что успех: иначе видно, что задание запускалось
  // уже после последнего успеха
  if (j.run_ts && (!j.ok_ts || Math.abs(j.run_ts - j.ok_ts) > 600))
    bits.push(`${t('последний запуск')}: ${fmtAgo(j.run_ts)}`)
  if (j.size_bytes) bits.push(fmtBytes(j.size_bytes))
  if (j.duration_sec) bits.push(`⏱ ${fmtDur(j.duration_sec)}`)
  const src = [
    j.dir ? `📁 ${j.dir}` : '',
    j.state ? `${t('отметка')}: ${j.state}` : '',
    j.evidence === 'restic' ? t('по кэшу restic') : '',
    j.log ? `${t('лог')}: ${j.log}` : '',
    j.metrics ? `${t('метрики')}: ${j.metrics.split('/').pop()}` : '',
    j.unit,
  ].filter(Boolean)
  return (
    <div className={`own-backup${j.ignored ? ' own-backup-ignored' : ''}`}>
      <span className={`sdot ${dot[j.status]}`} />
      <div className="own-backup-main">
        <div className="own-backup-name">
          <span className="mono">{j.name}</span>
          {j.engines.map((e) => <span key={e} className="type-chip">{e}</span>)}
          {j.containers.map((c) => <span key={c} className="type-chip mono">🐳 {c}</span>)}
          <span className="type-chip mono">{where}</span>
        </div>
        {j.desc && <div className="muted small">{j.desc}</div>}
        {bits.length > 0 && <div className="small">{bits.join(' · ')}</div>}
        {j.dbs.length > 0 && (
          <div className="muted small">
            {t('базы')}: {j.dbs.map((d) => `${d.name}${d.ok === 1 ? ' ✓' : d.ok === 0 ? ' ✗' : ''}`).join(', ')}
          </div>
        )}
        {j.problem && <div className="t-down small">{j.problem}</div>}
        {j.status === 'unknown' && (
          <div className="muted small">
            {j.scan_stale
              ? t('Сведения с ноды давно не обновлялись: helper бэкапа там не запускается. Переустановите его.')
              : t('Не видно, когда задание отработало: метрик у него нет, а файлов бэкапа панель не нашла.')}
          </div>
        )}
        {j.status === 'off' && (
          <div className="muted small">
            {j.ok_ts || j.run_ts
              ? t('Таймер выключен. Алерт придет, если свежего бэкапа не будет дольше обычного.')
              : t('Таймер выключен, задание еще ни разу не запускалось.')}
          </div>
        )}
        {j.status === 'ran' && (
          <div className="muted small">
            {t('Запуски видны по журналу cron, а итог — нет: скрипт не пишет ни метрик, ни отметки о результате, а файлов бэкапа панель не нашла.')}
          </div>
        )}
        {src.length > 0 && <div className="muted small mono own-backup-src">{src.join(' · ')}</div>}
      </div>
      <div className="own-backup-side">
        <span className={`small ${tone[j.status]}`}>{label[j.status]}</span>
        {canManage && (
          <button className="ghost small" disabled={busy} onClick={onToggle}>
            {j.ignored ? t('отслеживать') : t('не отслеживать')}
          </button>
        )}
      </div>
    </div>
  )
}

function OwnBackups({ server: s, canManage, onChanged, bare = false }: {
  server: Server; canManage: boolean; onChanged: () => void
  bare?: boolean // без своего заголовка: он уже в шапке раздела окна
}) {
  const { t } = useI18n()
  const [busy, setBusy] = useState<string | null>(null)
  const [err, setErr] = useState('')
  const [showIgnored, setShowIgnored] = useState(false)
  const jobs = s.custom_backups ?? []
  if (jobs.length === 0) return null
  const active = jobs.filter((j) => !j.ignored)
  const ignored = jobs.filter((j) => j.ignored)
  const toggle = async (j: CustomBackup) => {
    setBusy(j.id)
    setErr('')
    try {
      await setCustomBackupIgnored(s.id, j.id, !j.ignored)
      onChanged()
    } catch (e) {
      setErr(e instanceof Error ? e.message : t('Ошибка'))
    } finally {
      setBusy(null)
    }
  }
  const row = (j: CustomBackup) => (
    <OwnBackupRow key={j.id} job={j} canManage={canManage} busy={busy === j.id} onToggle={() => toggle(j)} />
  )
  return (
    <div className="chart-card net-card net-card-wide own-backups">
      {!bare && (
        <div className="net-head">
          <div className="chart-cap net-cap">
            {t('Свои бэкапы на ноде')}
            <span className={`net-n${ownBackupProblems(s).length ? ' net-n-bad' : ''}`}>{active.length}</span>
          </div>
        </div>
      )}
      <div className="net-sub">
        {t('Настроены без панели. Панель нашла их сама и следит за их работой, ничего на ноде не меняя.')}
      </div>
      {active.length > 0 && <div className="own-backups-list">{active.map(row)}</div>}
      {err && <p className="form-error small">{err}</p>}
      {ignored.length > 0 && (
        <button className="ghost small stale-more" onClick={() => setShowIgnored(!showIgnored)}>
          {showIgnored ? t('скрыть неотслеживаемые') : t('не отслеживаются ({n})', { n: ignored.length })}
        </button>
      )}
      {showIgnored && <div className="own-backups-list">{ignored.map(row)}</div>}
    </div>
  )
}

// Окно бэкапа ноды: меню разделов слева, на экране один раздел, как у карточки сервера
// (cardLayout). Раньше сверху шли плитки, под ними тот же набор строкой "ключ - значение", потом
// покрытие, свои бэкапы и управление одной лентой. Куда бэкапится - в строке под именем
const BK_SECTIONS: SecDef[] = [
  { id: 'overview', label: 'Сводка', group: '' },
  { id: 'runs', label: 'Прогоны', group: 'Бэкап' },
  { id: 'coverage', label: 'Покрытие', group: 'Бэкап' },
  { id: 'own', label: 'Свои бэкапы', group: 'Бэкап' },
  { id: 'restore', label: 'Восстановление', group: 'Бэкап' },
  { id: 'manage', label: 'Расписание и пути', group: 'Настройка' },
]
const BK_SEC_IDS = new Set(BK_SECTIONS.map((x) => x.id))
// раздел по виду проблемы, если бэкенд его не назвал
const BK_SEC_OF_KIND: Record<string, string> = {
  backup_dump: 'coverage', backup_dump_space: 'coverage', backup_cron: 'coverage', backup_restore: 'restore',
}

// Перевод на https - задача на бэкенде (api/servers.py _orchestrate_to_https): шаги и итог
function useHttpsSteps(): Record<string, string> {
  const { t } = useI18n()
  return {
    'tls-front': t('TLS-фронт на бэкап-сервере'),
    'get-cert': t('сертификат'),
    'allow-tls': t('TLS-порт клиенту на сервере бэкапов'),
    'to-https': t('проверка по https и переключение'),
  }
}

// ждать задачу до конца, отдавая каждое новое состояние
async function waitJob(serverId: number, j: BackupSetupJob, alive: { current: boolean },
  onStep: (j: BackupSetupJob) => void): Promise<BackupSetupJob> {
  let cur = j
  while (cur.status === 'running' && alive.current) {
    await new Promise((r) => setTimeout(r, 2500))
    if (!alive.current) break
    cur = await backupSetupStatus(serverId, cur.id)
    onStep(cur)
  }
  return cur
}

function HttpsSteps({ job }: { job: BackupSetupJob }) {
  const { t, lang } = useI18n()
  const lbl = useHttpsSteps()
  return (
    <div className="backup-setup-progress">
      {job.steps.map((st, i) => (
        <div key={i} className={`setup-step ${st.ok ? 't-up' : 't-down'}`}>
          <span className="mono">{st.ok ? '✓' : '✗'}</span> {lbl[st.step] || st.step}
          {!st.ok && st.detail && <span className="muted small"> - {st.detail}</span>}
        </div>
      ))}
      {job.status === 'running' && (
        <div className="setup-step muted"><span className="sdot sdot-unknown" /> {t('выполняется…')}</div>
      )}
      {job.status !== 'running' && (
        <div className={`setup-final ${job.status === 'done' ? 't-up' : 'form-error'}`}>
          {job.status === 'done' ? `✅ ${t('бэкап идет по https')}` : `❌ ${lang === 'en' ? trBackend(job.message) : job.message}`}
        </div>
      )}
    </div>
  )
}

const HTTPS_HOW = 'Перевод на TLS rest-server того же сервера бэкапов (порт 64101, сертификат самоподписанный): сервер бэкапов открывает клиенту порт, клиент читает репозиторий по https и переключается, только если это получилось. Не получилось - бэкап остается на http. Логин, пароль и репозиторий те же, снапшоты остаются.'

// Бэкап идет по http через интернет (app/backup_target.py): логин и пароль rest-server летят открытым
// текстом. Не авария, а дело: пункт "Требует действий", здесь - кнопка "перевести на https" и решение
// "оставить http" (alert_mutes bkhttp:repo), принятое видно приглушенным с "вернуть"
function BackupHttp({ server: s, canManage, onChanged }: {
  server: Server
  canManage: boolean
  onChanged: () => void
}) {
  const { t } = useI18n()
  const [busy, setBusy] = useState(false)
  const [job, setJob] = useState<BackupSetupJob | null>(null)
  const [err, setErr] = useState<string | null>(null)
  const alive = useRef(true)
  useEffect(() => {
    alive.current = true
    return () => { alive.current = false }
  }, [])
  const tg = s.backup_target
  if (!tg) return null
  // перешел на https: панель ставит новый адрес сразу по ответу helper'а, плашка уходит вместе с
  // пунктом в меню, а итог шагов остается на экране
  if (!tg.insecure) return job ? <HttpsSteps job={job} /> : null
  const blockers = s.backup_https?.blockers ?? []
  const running = job?.status === 'running'
  const toggle = () => {
    setBusy(true)
    muteServerKeys(s.id, tg.muted ? [] : [BACKUP_HTTP_MUTE], tg.muted ? [BACKUP_HTTP_MUTE] : [])
      .then(onChanged)
      .catch(toastError)
      .finally(() => setBusy(false))
  }
  const move = async () => {
    if (!window.confirm(t('Перевести бэкап {name} на https? Если проверка по https не пройдет, бэкап останется на http.', { name: s.name }))) return
    setErr(null)
    try {
      const j = await backupToHttps(s.id)
      setJob(j)
      const fin = await waitJob(s.id, j, alive, setJob)
      if (fin.status === 'done' && alive.current) onChanged()
    } catch (e) {
      setErr(e instanceof Error ? e.message : t('ошибка'))
    }
  }
  return (
    <div>
      <div className={`osupd-adv ${tg.muted ? 'osupd-adv-off' : 'net-note'}`}>
        <span className="osupd-adv-text">
          {t('бэкап идет на {where} по http без шифрования: логин и пароль репозитория видны по дороге', { where: backupDestWhere(tg) })}
        </span>
        {tg.muted && <span className="osupd-adv-why">{t('http оставлен')}</span>}
        {canManage && !tg.muted && job?.status !== 'done' && (
          <button className="ghost small row-act" disabled={running || blockers.length > 0} onClick={move}
            title={blockers.length ? blockers.join('; ') : t(HTTPS_HOW)}>
            🔒 {t('перевести на https')}
          </button>
        )}
        {canManage && (
          <button className="ghost small row-act" disabled={busy || running} onClick={toggle}
            title={tg.muted ? undefined : t('Так задумано: убрать из "Требует действий"')}>
            {tg.muted ? t('вернуть') : t('оставить http')}
          </button>
        )}
      </div>
      {!tg.muted && !job && (
        <div className="muted small">
          {blockers.length > 0 ? `${t('Перевести пока нельзя')}: ${blockers.join('; ')}` : t(HTTPS_HOW)}
        </div>
      )}
      {err && <div className="form-error small">{err}</div>}
      {job && <HttpsSteps job={job} />}
    </div>
  )
}

// Клиенты этого сервера бэкапов, которые ходят по http: перевод на https галками, по очереди
// (бэкенд ведет очередь сам, следующий начинается после предыдущего). Итог - по каждому серверу
function BsrvHttps({ server: bs, clients, canAct, onChanged }: {
  server: Server; clients: Server[]; canAct: boolean; onChanged: () => void
}) {
  const { t, lang } = useI18n()
  const lbl = useHttpsSteps()
  const [sel, setSel] = useState<Set<number>>(new Set())
  const [jobs, setJobs] = useState<Record<number, BackupSetupJob>>({})
  const [active, setActive] = useState<number | null>(null) // чей перевод идет сейчас
  // кого отправили переводить: перешедший на https уходит из списка клиентов по http, а его итог
  // должен остаться на экране вместе с остальными
  const [sent, setSent] = useState<Server[]>([])
  const rows = [...clients, ...sent.filter((x) => !clients.some((c) => c.id === x.id))]
  const [err, setErr] = useState<string | null>(null)
  const alive = useRef(true)
  useEffect(() => {
    alive.current = true
    return () => { alive.current = false }
  }, [])
  const running = Object.values(jobs).some((j) => j.status === 'running')
  const ready = clients.filter((c) => !(c.backup_https?.blockers ?? []).length)
  const flip = (id: number) => setSel((prev) => {
    const n = new Set(prev)
    if (n.has(id)) n.delete(id)
    else n.add(id)
    return n
  })
  const run = async () => {
    const ids = clients.filter((c) => sel.has(c.id)).map((c) => c.id)
    if (!ids.length) return
    if (!window.confirm(t('Перевести на https по очереди: {n}? У кого проверка по https не пройдет, бэкап останется на http.', { n: ids.length }))) return
    setErr(null)
    try {
      const list = await backupServerToHttps(bs.id, ids)
      setSent(clients.filter((c) => sel.has(c.id)))
      setJobs(Object.fromEntries(list.map((j) => [j.server_id, j])))
      setSel(new Set())
      // очередь идет на бэкенде; опрашиваем по порядку - пока ждем первого, остальные в очереди
      for (const j of list) {
        if (!alive.current) return
        setActive(j.server_id)
        await waitJob(j.server_id, j, alive, (cur) => setJobs((prev) => ({ ...prev, [j.server_id]: cur })))
      }
      setActive(null)
      if (alive.current) onChanged()
    } catch (e) {
      setErr(e instanceof Error ? e.message : t('ошибка'))
    }
  }
  const state = (c: Server): ReactNode => {
    const j = jobs[c.id]
    if (!j) return null
    if (j.status === 'done') return <span className="t-up">✓ {t('по https')}</span>
    if (j.status === 'error') return <span className="t-down">✗ {lang === 'en' ? trBackend(j.message) : j.message}</span>
    if (c.id !== active) return <span className="muted">{t('в очереди')}</span>
    const last = j.steps[j.steps.length - 1]
    return <span className="muted">{last ? `${t('идет')}: ${lbl[last.step] || last.step}` : t('идет')}</span>
  }
  return (
    <div className="srv-sec">
      <div className="muted small">{t(HTTPS_HOW)}</div>
      <div className="chart-card net-card net-card-wide">
        <div className="net-head">
          <div className="chart-cap net-cap">
            {t('Клиенты по http')}
            <span className="net-n">{clients.length}</span>
          </div>
          {canAct && (
            <div className="backup-manage-actions">
              <button className="ghost small" disabled={running || !ready.length}
                onClick={() => setSel(new Set(ready.filter((c) => !c.backup_target?.muted).map((c) => c.id)))}>
                {t('выбрать всех, кого можно')}
              </button>
              <button className="small" disabled={running || sel.size === 0} onClick={run}>
                🔒 {t('перевести на https: {n}', { n: sel.size })}
              </button>
            </div>
          )}
        </div>
        {err && <div className="form-error small">{err}</div>}
        <div className="loc-results">
          {rows.map((c) => {
            const why = c.backup_https?.blockers ?? []
            return (
              <label key={c.id} className="loc-res bsrv-https-row">
                <input type="checkbox" checked={sel.has(c.id)} disabled={!canAct || running || why.length > 0 || jobs[c.id]?.status === 'done'}
                  onChange={() => flip(c.id)} />
                <span className="hs-host-main">
                  <span className="hs-host-name">
                    <CountryFlag code={c.country} />
                    {c.name}
                    {c.backup_target?.muted && <span className="type-chip off">{t('http оставлен')}</span>}
                  </span>
                  <span className="backup-row-meta mono muted small">{backupDestWhere(c.backup_target)}</span>
                  {why.length > 0 && <span className="muted small">{t('Перевести пока нельзя')}: {why.join('; ')}</span>}
                </span>
                <span className="small">{state(c)}</span>
              </label>
            )
          })}
        </div>
      </div>
    </div>
  )
}

function BackupModal({
  server: s,
  backup: b,
  repo,
  dest,
  canManage,
  initialSec,
  onChanged,
  onClose,
  onReinstall,
  onOpenDest,
}: {
  server: Server
  backup: BackupInfo
  repo?: RepoStat
  dest: BackupDest | null // сервер бэкапов, куда идет этот бэкап, и адрес
  canManage: boolean
  initialSec?: string | null // из ссылки алерта или с главной: ?backup=id&sec=coverage
  onChanged: () => void
  onClose: () => void
  onReinstall?: () => void // "Настроить бэкап" поверх существующего (форма спросит согласие)
  onOpenDest?: (s: Server) => void // открыть сервер бэкапов из строки "куда"
}) {
  const titleId = useId()
  const { isAdmin } = useAuth()
  const { t } = useI18n()
  const [rbusy, setRbusy] = useState(false)
  const [rmsg, setRmsg] = useState<string | null>(null)
  const closed = useUnmountSignal()
  const [growthAck, setGrowthAck] = useState<number | null>(null)
  const [growthBusy, setGrowthBusy] = useState(false)
  const [growthError, setGrowthError] = useState('')
  // оптимистично прячем кнопку сразу после успеха: версия в отчёте обновится лишь со
  // следующим тиком агента (~15с), а «кнопка не пропала» читается как «не сработало»
  const [rdone, setRdone] = useState(false)
  const [active, setActive] = useState<string>(() => (BK_SEC_IDS.has(initialSec ?? '') ? initialSec! : 'overview'))
  const layoutRef = useRef<HTMLDivElement>(null)
  // недописанные расписание и пути пропадут и при закрытии, и при переходе в другой раздел
  const unsaved = useRef(false)
  const onUnsaved = useCallback((on: boolean) => { unsaved.current = on }, [])
  const leave = () => !unsaved.current || window.confirm(t('Уйти без сохранения? Изменения пропадут.'))
  const go = (id: string) => {
    if (id !== active && !leave()) return
    setActive(id)
    const el = layoutRef.current
    if (el && el.getBoundingClientRect().top < 0) el.scrollIntoView({ block: 'start' })
  }
  const close = () => {
    if (leave()) onClose()
  }
  const st = backupStatus(b)
  const stLabel: Record<BStatus, string> = {
    ok: t('свежий'), failed: t('ошибка'), stale: t('не свежий'),
    skipped: t('пропущен'), unknown: t('нет метрики'),
  }
  const resticVer = (b.restic_version || '').match(/restic\s+(\d+\.\d+\.\d+)/i)?.[1] ?? ''
  const resticOld = !!resticVer && verLt(resticVer, RESTIC_TARGET)
  const resticUpdateReady = !verLt(String(s.last_report?.setup_versions?.['backup-setup'] ?? ''), RESTIC_UPDATE_HELPER)
  const resticUpdateBlocked = canManage && b.manageable && resticOld && !resticUpdateReady
  const updateRestic = async () => {
    if (!window.confirm(t('Обновить restic до {v}? Скачает с github, сверит sha256, заменит бинарь. Конфиг бэкапа не трогается.', { v: RESTIC_TARGET }))) return
    const signal = closed()
    setRbusy(true); setRmsg(null)
    try {
      const res = await runAndWait(s.id, { action: 'restic_update' }, signal)
      const ok = cmdState(res) === 'ok'
      setRmsg(cmdState(res) === 'wait' ? cmdWaitText() : ok ? (helperText(res.result, t) || t('готово')) : (helperText(res.result, t) || t('не удалось')))
      if (ok) setRdone(true)   // прячем кнопку до подтверждения отчётом
      onChanged()
    } catch (e) {
      if (isAbort(e, signal)) return onChanged()
      setRmsg(e instanceof Error ? e.message : t('ошибка'))
    } finally {
      if (!signal.aborted) setRbusy(false)
    }
  }
  const row = (k: string, v: ReactNode) => (
    <div className="kv-row">
      <span className="kv-k muted small">{k}</span>
      <span className="kv-v mono small">{v}</span>
    </div>
  )
  // сколько restic добавляет за прогон: это и раздувает бэкап-сервер
  const runs = backupRuns(s)
  const last = runs.length ? runs[runs.length - 1] : null
  const acknowledged = last != null && (last.ts === growthAck || last.ts === s.backup_growth_ack_ts)
  const growth = acknowledged ? null : s.backup_growth
  const acknowledgeGrowth = async () => {
    if (!growth || growthBusy) return
    setGrowthBusy(true)
    setGrowthError('')
    try {
      const updated = await acknowledgeBackupGrowth(s.id, growth.ts)
      setGrowthAck(updated.backup_growth_ack_ts ?? null)
      onChanged()
    } catch (e) {
      if (e instanceof ApiError && e.status === 409) {
        setGrowthError(t('Прогон изменился. Проверьте свежие данные.'))
        onChanged()
      } else {
        setGrowthError(t('Не удалось отметить прирост'))
      }
    } finally {
      setGrowthBusy(false)
    }
  }
  const usual = runs.length > 1 ? usualGrowth(runs.slice(0, -1)) : 0
  const dumpBytes = (b.dumps ?? []).reduce((a, d) => a + (d.size_bytes || 0), 0)
  const dumpFiles = (b.dumps ?? []).reduce((a, d) => a + (d.files || 0), 0)
  const hm = (ts: number) => new Date(ts * 1000).toLocaleTimeString(uiLocale(), { hour: '2-digit', minute: '2-digit' })
  // full > restic заметно → показываем обе: дамп занимает время ДО restic,
  // и по одной restic-длительности не понять, когда бэкап реально закончился
  const withDumps = (b.full_duration_sec || 0) > (b.duration_sec || 0) + 2
  const win = backupWindowNote(s)
  // последний прогон упал: по метрике, а без нее - по Result юнита (backup_state.backup_failed)
  const runFailed = b.metric_present ? b.success === 0
    : b.ts_source === 'systemd' && !!b.service_result && b.service_result !== 'success'
  const v = s.backup_verify
  const helperOld = resticUpdateBlocked || (canManage && b.manageable && (b.helper_version || 0) < CURRENT_BACKUP_HELPER)
  const audit = (s.backup_audit ?? []).filter((x) => !x.muted)
  const own = s.custom_backups ?? []
  const ownBad = ownBackupProblems(s)
  const mutes = new Set(s.alert_mutes ?? [])
  // бэкап по http через интернет и не решено "оставить": пункт "Требует действий"
  const httpOpen = !!s.backup_target?.insecure && !s.backup_target.muted

  const shown: Record<string, boolean> = {
    overview: true,
    runs: true,
    coverage: (s.backup_audit?.length ?? 0) > 0,
    own: own.length > 0,
    restore: true,
    manage: true,
  }
  const secs = BK_SECTIONS.filter((x) => shown[x.id])
  const cur = secs.find((x) => x.id === active) ?? secs[0]
  useUrlParam('sec', cur.id === 'overview' ? null : cur.id)

  // Замечания по разделам - те же, что в "Что сломано" на главной: прогон с ошибкой, бэкап не
  // свежий, скачок прироста, свои бэкапы, дампы и проверка восстановления с бэкенда. Отдельный
  // дамп для базы - совет из "Требует действий"
  const items: Record<string, SecItem[]> = {}
  const add = (sec: string, x: SecItem) => (items[sec] ??= []).push(x)
  if (s.online) {
    if (b.metric_present && b.success === 0)
      add('runs', {
        level: 2, since: s.alert_since?.backup_failed,
        text: s.backup_state?.reason ? t('бэкап завершился с ошибкой: {why}', { why: s.backup_state.reason }) : t('бэкап завершился с ошибкой'),
      })
    else if (b.metric_present && b.last_backup_ts && Date.now() / 1000 - b.last_backup_ts > STALE_SECONDS)
      add('runs', { level: 1, text: t('бэкап не свежий: последний {ago}', { ago: fmtAgo(b.last_backup_ts) }), since: s.alert_since?.backup_stale })
    if (growth && !mutes.has('backup_growth'))
      add('runs', { level: 1, text: growth.text, since: new Date(growth.ts * 1000).toISOString() })
    if (ownBad.length)
      add('own', {
        level: ownBad.some((j) => j.status === 'failed') ? 2 : 1,
        count: ownBad.length,
        since: s.alert_since?.backup_custom,
        text: t('свой бэкап не отрабатывает: {jobs}', { jobs: ownBad.map((j) => `${j.name} (${j.problem})`).join(', ') }),
      })
    for (const i of srvIssues(s, t).filter((x) => x.section === 'backups' && !x.srv)) {
      const sec = BK_SEC_IDS.has(i.sec ?? '') ? i.sec! : (BK_SEC_OF_KIND[i.kind ?? ''] ?? 'runs')
      add(sec, { level: i.tone === 't-down' ? 2 : 1, text: i.text, since: i.since })
    }
    if (b.missing?.length)
      add('manage', {
        level: 1,
        text: t('этих путей из списка не было на месте при последнем бэкапе: {paths}', { paths: shortList(b.missing, t, 3) }),
      })
    if (httpOpen)
      add('manage', { level: 1, text: t('бэкап идет по http без шифрования: логин и пароль репозитория видны по дороге') })
    const dbs = audit.filter((x) => x.kind === 'db')
    if (dbs.length && !s.db_dumps_ok)
      add('coverage', {
        level: 1,
        count: dbs.length,
        text: t('{db} - нужен отдельный дамп', { db: shortList(dbAuditNames(dbs), t, 3) }),
      })
  }
  const ok: Record<string, string> = {
    runs: b.last_backup_ts
      ? last
        ? t('последний {ago}, добавил {s}', { ago: fmtAgo(b.last_backup_ts), s: fmtBytes(last.st) })
        : t('последний {ago}', { ago: fmtAgo(b.last_backup_ts) })
      : t('бэкапа еще не было'),
    coverage: coverageLine(audit, !!s.db_dumps_ok, t),
    own: t('заданий: {n}, все отрабатывают', { n: own.filter((j) => !j.ignored).length }),
    restore: v
      ? t('проверено {d}: файлов совпало {n}{dumps}', {
          d: v.ts ? new Date(v.ts).toLocaleDateString(uiLocale()) : '?',
          n: v.files_ok,
          dumps: (v.dumps_ok.length ? t(', дампы читаются: {e}', { e: v.dumps_ok.join(', ') }) : '')
            + (v.dumps_unchecked?.length ? t(', не успели проверить целиком: {e}', { e: v.dumps_unchecked.join(', ') }) : ''),
        })
      : t('проверки еще не было'),
    manage: b.manageable
      ? subOf(
          b.schedule && t('каждый день {time}', { time: b.schedule }),
          b.runner === 'unit' && !b.unit_paths?.parsed
            ? t('пути в юните бэкапа, разобрать не удалось')
            : b.mode === 'include'
              ? t('бэкапятся только пути: {n}', { n: (b.includes ?? []).length })
              : t('исключено путей: {n}', { n: (b.excludes ?? []).length }),
        )
      : t('управление недоступно без helper'),
  }
  const mode = quietMode(s)
  const hushed = hushItems(items, mode)
  const info: Record<string, SecInfo> = {}
  for (const { id } of BK_SECTIONS) info[id] = secInfoOf(items[id] ?? [], ok[id] ?? '', t)
  // Не проблема, но и не "все в порядке": прогон не уложился в окно или пропущен, дыры в
  // покрытии, старый restic или helper. Желтым на карте, без числа в меню
  const soft = (id: string, line: string) => {
    if (mode === 'critical') hushed.push({ sec: id, text: line, dev: mode })
    else if (!info[id].level) info[id] = { ...info[id], level: 1, line }
  }
  if (win) soft('runs', win)
  else if (st !== 'ok' && st !== 'unknown' && !items.runs) soft('runs', stLabel[st])
  const gaps = audit.filter((x) => x.gap)
  if (gaps.length) soft('coverage', t('не бэкапится: {list}', { list: shortList(gaps.map((x) => x.subject), t, 3) }))
  if (!b.restic_found) soft('manage', t('restic не найден'))
  else if (resticOld) soft('manage', t('restic {v}, есть {t}', { v: resticVer, t: RESTIC_TARGET }))
  else if (helperOld) soft('manage', t('helper на ноде устарел'))
  if (!v && !info.restore.level) info.restore.idle = true
  markMuted(info, [...hushed, ...srvMuted(s, t).filter((i) => i.section === 'backups' && !i.srv).map((i) => ({
    sec: BK_SEC_IDS.has(i.sec ?? '') ? i.sec! : (BK_SEC_OF_KIND[i.kind ?? ''] ?? 'runs'), text: i.text, dev: i.dev,
  }))], t)

  const rows: OvRow[] = BK_SECTIONS.flatMap(({ id, label }) =>
    (items[id] ?? []).map((x) => ({
      tone: x.level >= 2 ? ('t-down' as const) : ('t-degraded' as const),
      text: x.text,
      since: x.since,
      act: shown[id] ? { label: t(label), onClick: () => go(id) } : undefined,
    })),
  ).sort((a, b) => Number(b.tone === 't-down') - Number(a.tone === 't-down'))
  const tileLabel = (sec: string, label: string) =>
    info[sec].fresh ? <>{label} <FreshChip since={info[sec].fresh!} /></> : label

  return createPortal(
    <div className="modal-backdrop">
      <div role="dialog" aria-labelledby={titleId} aria-modal="true" className="card detail detail-server hs-modal" onClick={(e) => e.stopPropagation()}>
        <div className="detail-head">
          <div className="detail-title">
            <span className={`sdot ${s.online ? 'sdot-up' : 'sdot-down'}`} />
            <OsIcon os={s.os} size={18} />
            <CountryFlag code={s.country} />
            <h3 id={titleId}>{s.name}</h3>
            {s.group_name && <span className="type-chip group-chip">{s.group_name}</span>}
          </div>
          <div className="detail-head-actions">
            <button className="ghost icon-btn" onClick={close} title={t('Закрыть')} aria-label={t('Закрыть')}>
              ✕
            </button>
          </div>
        </div>
        <div className="srv-meta srv-meta-line">
          {dest && (
            <span className="srv-meta-item backup-dest-meta">
              <DestLink dest={dest} onOpen={onOpenDest && ((d) => { if (leave()) onOpenDest(d) })} />
            </span>
          )}
          <span className="srv-meta-item">
            <span className="srv-meta-k">restic</span>{' '}
            <span className={!b.restic_found ? 't-down' : resticOld ? 't-degraded' : undefined}>
              {resticVer || (b.restic_found ? t('найден') : t('не найден'))}
            </span>
          </span>
          {b.schedule && (
            <span className="srv-meta-item">
              <span className="srv-meta-k">{t('расписание')}</span> {b.schedule}
              {s.backup_anytime ? '' : `, ${t('до {h}:00', { h: s.backup_deadline_hour ?? 8 })}`}
            </span>
          )}
          {!!b.helper_version && (
            <span className="srv-meta-item"><span className="srv-meta-k">helper</span> {b.helper_version}</span>
          )}
          <span className="srv-meta-item">
            <span className="srv-meta-k">{t('обновлено')}</span> {fmtRel(s.last_seen)}
          </span>
        </div>
        <div className="srv-layout" ref={layoutRef}>
          <CardNav secs={secs} active={cur.id} info={info} onGo={go} />
          <div className="srv-main">
            <div className="srv-main-head">
              <h4>{t(cur.label)}</h4>
            </div>

            {cur.id === 'overview' && (
              <div className="srv-sec">
                <OvRows rows={rows} />
                <div className="net-tiles srv-tiles">
                  <button className="srv-tile-btn" onClick={() => go('runs')} title={t('к разделу')}>
                    <NetTile label={tileLabel('runs', t('Последний бэкап'))} value={fmtAgo(b.last_backup_ts)} sub={stLabel[st]} tone={TILE[st]} />
                  </button>
                  <button className="srv-tile-btn" onClick={() => go('runs')} title={t('к разделу')}>
                    <NetTile
                      label={t('Длительность')}
                      value={fmtDur(withDumps ? b.full_duration_sec : b.duration_sec)}
                      sub={subOf(
                        withDumps && t('с дампами'),
                        (b.started_ts || 0) > 0 && !!b.last_backup_ts && `${hm(b.started_ts!)}-${hm(b.last_backup_ts)}`,
                      ) || undefined}
                      tone={win ? 'warn' : undefined}
                    />
                  </button>
                  {repo && (repo.size_bytes || 0) > 0 && (
                    <button className="srv-tile-btn" onClick={() => go('runs')} title={t('к разделу')}>
                      <NetTile label={t('В репозитории')} value={fmtBytes(repo.size_bytes)} sub={t('снапшотов: {n}', { n: repo.snapshots })} />
                    </button>
                  )}
                  {v && (
                    <button className="srv-tile-btn" onClick={() => go('restore')} title={t('к разделу')}>
                      <NetTile
                        label={tileLabel('restore', t('Восстановление'))}
                        value={v.level >= 2 ? t('не прошло') : v.problems.length ? t('замечания') : t('проверено')}
                        sub={v.ts ? new Date(v.ts).toLocaleDateString(uiLocale()) : undefined}
                        tone={v.level >= 2 ? 'bad' : v.problems.length ? 'warn' : 'ok'}
                      />
                    </button>
                  )}
                </div>
                <OvAreas
                  cap={t('Бэкап по областям')}
                  items={BK_SECTIONS.filter((x) => x.id !== 'overview' && shown[x.id]).map((x) => ({ id: x.id, label: x.label, info: info[x.id] }))}
                  onGo={go}
                />
              </div>
            )}

            {cur.id === 'runs' && (
              <div className="srv-sec">
                {(b.notes ?? []).map((n, i) => (
                  <div key={i} className="net-prob">{n}</div>
                ))}
                {win && <div className="net-note">{t('Не уложился в окно')}: {win}</div>}
                {/* почему упал прогон: коротко, под ним строка restic свернутой (helper backup-setup 0.39+) */}
                {runFailed && s.backup_state?.reason && (
                  <div className="net-prob">
                    {t('Почему ошибка')}: {s.backup_state.reason}
                    {s.backup_state.reason_raw && s.backup_state.reason_raw !== s.backup_state.reason && (
                      <details className="fix-more">
                        <summary>{t('текст ошибки restic')}</summary>
                        <pre className="web-err-lines mono">{s.backup_state.reason_raw}</pre>
                      </details>
                    )}
                  </div>
                )}
                <div className="chart-card net-card net-card-wide">
                  <div className="kv-list">
                    {row(t('Последний бэкап'), b.last_backup_ts
                      ? `${fmtAgo(b.last_backup_ts)} · ${new Date(b.last_backup_ts * 1000).toLocaleString(uiLocale())}`
                      : '—')}
                    {row(t('Результат'), b.metric_present
                      ? (b.success === 1 ? t('успех') : t('ошибка'))
                      : b.ts_source === 'systemd'
                        ? `${b.service_result === 'success' ? t('успех') : b.service_result || t('нет данных')} ${t('(по systemd)')}`
                        : t('нет метрики'))}
                    {row(t('Длительность'), withDumps
                      ? `${fmtDur(b.full_duration_sec)} ${t('(дампы + restic)')} · restic ${fmtDur(b.duration_sec)}`
                      : fmtDur(b.duration_sec))}
                    {(b.started_ts || 0) > 0 && b.last_backup_ts && row(t('Окно бэкапа'),
                      `${hm(b.started_ts!)} → ${hm(b.last_backup_ts)}`)}
                    {row(t('Пропущен (лок занят)'), b.skipped ? t('да') : '—')}
                    {row(t('Таймер'), `${b.timer_enabled == null ? t('неизвестно') : b.timer_enabled ? t('включён') : t('выключен')} · ${b.timer_active == null ? t('неизвестно') : b.timer_active ? t('активен') : t('неактивен')}`)}
                    {b.service_result && row(t('Сервис'), b.service_result)}
                    {/* объёмы: дампы БД (что кладём на диск перед restic) + физический размер репо
                        на бэкап-сервере (вся история, дедуп+сжатие). Логический размер снапшота требует
                        пароля репо (агенту недоступен) — не показываем, репо-размер понятнее. */}
                    {dumpBytes > 0 && row(t('Дампы БД'), `${fmtBytes(dumpBytes)} · ${t('файлов: {n}', { n: dumpFiles })}`)}
                    {repo && (repo.size_bytes || 0) > 0 && row(t('В репозитории'),
                      `${fmtBytes(repo.size_bytes)} · ${t('снапшотов: {n}', { n: repo.snapshots })}`)}
                    {last && row(t('Последний прогон'), t('добавил {s} (до сжатия {a}) · прочитано {p} за {d}', {
                      s: fmtBytes(last.st), a: fmtBytes(last.add), p: fmtBytes(last.proc), d: fmtDur(last.dur),
                    }))}
                    {runs.length > 1 && row(t('Обычно за прогон'), fmtBytes(usual))}
                  </div>
                </div>
                {last && (
                  <div className="chart-card net-card net-card-wide">
                    <div className="net-head">
                      <div className="chart-cap">{t('Прирост по прогонам')}</div>
                    </div>
                    <div className="growth-wrap">
                      <GrowthBars runs={runs.slice(-40)} />
                      <div className="muted small">
                        {t('сколько каждый прогон добавил в репозиторий, последние {n}, свежий справа', { n: Math.min(runs.length, 40) })}
                      </div>
                      {growth && (
                        <div className="growth-warning">
                          <span className="small t-degraded">⚠ {growth.text}</span>
                          {canManage && <button className="ghost" disabled={growthBusy} onClick={acknowledgeGrowth}>
                            {t('Ожидаемый прирост')}
                          </button>}
                        </div>
                      )}
                      {acknowledged && <div className="muted small" role="status">{t('Прирост отмечен как ожидаемый')}</div>}
                      {growthError && <div className="small t-down" role="alert">{growthError}</div>}
                    </div>
                  </div>
                )}
              </div>
            )}

            {cur.id === 'coverage' && (
              <CoverageAudit server={s} canManage={canManage} onChanged={onChanged} bare
                onSchedule={b.manageable && canManage ? () => go('manage') : undefined} />
            )}

            {cur.id === 'own' && <OwnBackups server={s} canManage={canManage} onChanged={onChanged} bare />}

            {cur.id === 'restore' && (
              <div className="srv-sec">
                {v ? (
                  v.problems.length ? (
                    v.problems.map((p) => (
                      <div key={p} className={v.level >= 2 ? 'net-prob' : 'net-note'}>{p}</div>
                    ))
                  ) : (
                    <div className="small t-up">{ok.restore}</div>
                  )
                ) : (
                  <div className="srv-empty">{t('Проверки восстановления еще не было: ее делает helper бэкапа на ноде (backup-setup 0.34 и новее).')}</div>
                )}
                {/* пароль репозитория = ключ дешифровки бэкапа: только админу (см. бэкенд) */}
                {isAdmin && b.manageable && (
                  <div className="chart-card net-card net-card-wide">
                    <RestoreInfo server={s} />
                  </div>
                )}
              </div>
            )}

            {cur.id === 'manage' && (
              <div className="srv-sec">
                <div className="kv-list">
                  {row('restic', (
                    <span className="restic-row">
                      {b.restic_found ? (shortRestic(b.restic_version) || t('найден')) : t('не найден')}
                      {canManage && resticOld && resticUpdateReady && !rdone && (
                        <button className="restic-update-btn" disabled={rbusy} onClick={updateRestic}>
                          {rbusy ? '…' : `⬆ ${t('обновить до {v}', { v: RESTIC_TARGET })}`}
                        </button>
                      )}
                      {rdone && <span className="t-up small">✓ {t('обновлено до {v} — версия в шапке обновится через минуту', { v: RESTIC_TARGET })}</span>}
                      {rmsg && !rdone && <span className="muted small"> · {rmsg}</span>}
                    </span>
                  ))}
                </div>
                {s.backup_target && <BackupHttp server={s} canManage={canManage} onChanged={onChanged} />}
                {helperOld && (
                  <div className="net-note">{resticUpdateBlocked
                    ? t('Для обновления Restic нужен backup-setup {v} или новее.', { v: RESTIC_UPDATE_HELPER })
                    : t('helper на ноде устарел — переустановите, чтобы подхватить новые фичи/фиксы:')}</div>
                )}
                {helperOld && <EnableManage />}
                {canManage && b.manageable ? (
                  <ManageSection server={s} backup={b} onChanged={onChanged} onUnsaved={onUnsaved} />
                ) : (
                  <div className="net-foot">
                    {t('Статус читается без секретов. Управление доступно после установки helper на ноде (кнопка ниже).')}
                  </div>
                )}
                {!b.manageable && <EnableManage />}
                {canManage && onReinstall && (
                  <div className="backup-manage-actions">
                    <button className="ghost" onClick={() => { if (leave()) onReinstall() }}>{t('Переустановить бэкап')}</button>
                    <span className="muted small">{t('настройка заново поверх этой: бэкап-сервер, пути, расписание')}</span>
                  </div>
                )}
              </div>
            )}
          </div>
        </div>
      </div>
    </div>,
    document.body,
  )
}


// подсказка для включения управления (backup-setup.sh на клиентской ноде)
function EnableManage() {
  const { t } = useI18n()
  const [copied, setCopied] = useState(false)
  const cmd = `curl -fsSL ${window.location.origin}/api/agent/backup-setup.sh | sudo bash`
  return (
    <div className="backup-enable">
      <div className="muted small">
        {t('Чтобы управлять бэкапом из панели, поставьте узкий helper (root + sudoers только на бэкап-операции, не cluster-admin):')}
      </div>
      <div className="agent-advice-cmd">
        <pre>{cmd}</pre>
        <button
          className="ghost"
          onClick={async () => {
            if (!(await copyText(cmd))) return
            setCopied(true)
            window.setTimeout(() => setCopied(false), 1500)
          }}
        >
          {copied ? t('Скопировано') : t('Копировать')}
        </button>
      </div>
    </div>
  )
}

// «Данные для восстановления» — по кнопке достаёт с ноды repo URL + пароль (ключ дешифровки).
// В БД не хранится; показываем осознанно, с предупреждением сохранить в vault.
function RestoreInfo({ server: s }: { server: Server }) {
  const { t } = useI18n()
  const [creds, setCreds] = useState<BackupCreds | null>(null)
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  const [copied, setCopied] = useState('')
  const reveal = async () => {
    setBusy(true); setErr(null)
    try {
      setCreds(await backupCredentials(s.id))
    } catch (e) {
      setErr(e instanceof Error ? e.message : t('ошибка'))
    } finally {
      setBusy(false)
    }
  }
  const copy = async (v: string, key: string) => {
    if (!(await copyText(v))) return
    setCopied(key)
    window.setTimeout(() => setCopied((current) => current === key ? '' : current), 1500)
  }
  // локальный путь репо на бэкап-сервере: из fallback (repo_local) или из URL клиента
  const localRepo = creds
    ? (creds.repo_local || DEFAULT_BSRV_STORAGE + '/' + (creds.repo_url.split('/').pop() || ''))
    : ''
  const restoreCmd = creds
    ? `RESTIC_REPOSITORY=${shq(localRepo)} RESTIC_PASSWORD=${shq(creds.repopass)} restic snapshots`
    : ''
  return (
    <div className="restore-info">
      {!creds ? (
        <div className="backup-manage-actions">
          <button className="ghost" disabled={busy} onClick={reveal}>
            {busy ? '…' : `🔑 ${t('Данные для восстановления')}`}
          </button>
          {err && <span className="form-error small">{err}</span>}
        </div>
      ) : (
        <div className="restore-creds">
          <div className="form-error small">⚠️ {t('Это ключ дешифровки бэкапа. Сохраните в vault и никому не передавайте.')}</div>
          {creds.source === 'backup-server' && (
            <div className="muted small">{t('Клиент недоступен — пароль взят с бэкап-сервера')}{creds.server_name ? ` (${creds.server_name})` : ''}.</div>
          )}
          <div className="creds-row">
            <span className="muted small">{t('Пароль репозитория')}</span>
            <code className="mono">{creds.repopass}</code>
            <button className="ghost" onClick={() => copy(creds.repopass, 'p')}>{copied === 'p' ? '✓' : t('Копировать')}</button>
          </div>
          {creds.repo_url && (
            <div className="creds-row">
              <span className="muted small">Repo URL</span>
              <code className="mono creds-url">{creds.repo_url}</code>
              <button className="ghost" onClick={() => copy(creds.repo_url, 'u')}>{copied === 'u' ? '✓' : t('Копировать')}</button>
            </div>
          )}
          <div className="muted small">{t('Восстановление проще всего на самом бэкап-сервере (локально):')}</div>
          <div className="agent-advice-cmd">
            <pre>{restoreCmd}</pre>
            <button className="ghost" onClick={() => copy(restoreCmd, 'c')}>{copied === 'c' ? '✓' : t('Копировать')}</button>
          </div>
        </div>
      )}
    </div>
  )
}

// systemd-таймер бэкапа → иконка + подпись + тон (для строки клиента)
function timerBits(b: BackupInfo, t: (k: string) => string): { icon: string; text: string; tone: string } {
  if (b.timer_enabled === false) return { icon: '⚪', text: t('таймер выкл'), tone: 'muted' }
  if (b.timer_enabled == null || b.timer_active == null) return { icon: '⚪', text: t('неизвестно'), tone: 'muted' }
  if (!b.timer_active) return { icon: '🟡', text: t('неактивен'), tone: 't-degraded' }
  return { icon: '🟢', text: t('активен'), tone: 't-up' }
}

function HostRow({
  server: s,
  backup: b,
  showGroup,
  dest,
  hint,
  onOpen,
}: {
  server: Server
  backup: BackupInfo
  showGroup?: boolean
  dest?: BackupDest | null
  hint?: string | null // что из нажатой плитки нашлось у клиента
  onOpen: () => void
}) {
  const { t } = useI18n()
  const st = backupStatus(b)
  const stLabel: Record<BStatus, string> = {
    ok: t('свежий'), failed: t('ошибка'), stale: t('не свежий'),
    skipped: t('пропущен'), unknown: t('нет метрики'),
  }
  const tm = timerBits(b, t)
  // «покрытие» — базы/тома, которые решили не бэкапить: аудит по ним молчит навсегда
  const auditMutes = collectMutes(s, t, ['audit'])
  return (
    <button className="loc-res loc-res-btn hs-host" onClick={onOpen}>
      <span className={`lk-dot ${s.online ? 'lk-dot-ok' : 'lk-dot-bad'}`} title={s.online ? t('на связи') : t('не на связи')} />
      <div className="hs-host-main">
        <div className="hs-host-name">
          <OsIcon os={s.os} />
          <CountryFlag code={s.country} />
          {s.name}
          {showGroup && s.group_name && <span className="type-chip group-chip">{s.group_name}</span>}
          {b.restic_version && <span className="type-chip mono">{shortRestic(b.restic_version)}</span>}
          {!b.configured && <span className="type-chip off">{t('не настроен')}</span>}
          <OwnBackupsChip server={s} />
          {auditMutes.length > 0 && <MuteChip items={auditMutes} t={t} />}
        </div>
        <div className="backup-row-meta mono muted small">
          {serverAddr(s) && <span title={t('адрес ноды')}>{serverAddr(s)}</span>}
          {b.schedule && (
            <span title={t('ежедневно в')+' '+b.schedule}>🕒 {b.schedule}</span>
          )}
          <span title={t('последний бэкап')}>↻ {fmtAgo(b.last_backup_ts)}</span>
          {b.duration_sec ? <span title={t('длительность')}>⏱ {fmtDur(b.duration_sec)}</span> : null}
          <span className={tm.tone} title={t('systemd-таймер бэкапа')}>{tm.icon} {tm.text}</span>
        </div>
        {hint && <div className="hs-host-hit">{hint}</div>}
      </div>
      {/* куда бэкапится — справа, отдельной колонкой: это «адрес назначения», а не
          свойство самой ноды, и глазами удобнее сверять по одной вертикали */}
      {dest && (
        <div className="backup-dest mono muted small" title={t('куда бэкапится')}>
          🗄 <DestLabel dest={dest} />
        </div>
      )}
      <div className="hs-host-count mono">
        <span className={statusTone(st)}>{stLabel[st]}</span>
      </div>
    </button>
  )
}
// интервал бэкапов словами: раз в сутки, раз в 6 ч, раз в неделю
function everyLabel(sec: number, t: (s: string, v?: Record<string, string | number>) => string): string {
  const h = sec / 3600
  if (Math.abs(h - 24) <= 2) return t('раз в сутки')
  if (Math.abs(h - 168) <= 12) return t('раз в неделю')
  if (Math.abs(h - 1) <= 0.25) return t('раз в час')
  if (h < 48) return t('раз в {n} ч', { n: Math.round(h) })
  return t('раз в {n} дн.', { n: Math.round(h / 24) })
}
function fmtDay(ts: number): string {
  return ts ? new Date(ts * 1000).toLocaleDateString(uiLocale()) : '-'
}
// "30 16 * * *" -> "16:30"; остальное расписание показываем как есть
function cronTime(sched: string): string {
  const m = sched.match(/^(\d{1,2}) (\d{1,2}) \* \* \*$/)
  return m ? `${m[2].padStart(2, '0')}:${m[1].padStart(2, '0')}` : sched
}
function fmtBytes(n?: number): string {
  if (!n) return '—'
  const u = byteUnits()
  let v = n
  let i = 0
  while (v >= 1024 && i < u.length - 1) {
    v /= 1024
    i++
  }
  return `${v < 10 && i > 0 ? v.toFixed(1) : Math.round(v)} ${u[i]}`
}

// подсказка для включения статистики репо (backupserver-setup.sh на бэкап-сервере)
function EnableServerStats() {
  const { t } = useI18n()
  const [copied, setCopied] = useState(false)
  const cmd = `curl -fsSL ${window.location.origin}/api/agent/backupserver-setup.sh | sudo bash`
  return (
    <div className="backup-enable">
      <div className="muted small">
        {t('Статистики репозиториев пока нет. Включите её на бэкап-сервере (read-only helper, root-таймер пишет статистику в файл, без паролей):')}
      </div>
      <div className="agent-advice-cmd">
        <pre>{cmd}</pre>
        <button
          className="ghost"
          onClick={async () => {
            if (!(await copyText(cmd))) return
            setCopied(true)
            window.setTimeout(() => setCopied(false), 1500)
          }}
        >
          {copied ? t('Скопировано') : t('Копировать')}
        </button>
      </div>
    </div>
  )
}

// restic самого сервера бэкапов старше целевой версии. Его обновляет установка helper'а, так
// что обычно это значит, что скачать с github не вышло. Root-команды панель не запускает,
// поэтому показываем команду для сервера.
function ServerResticOld({ ver, target }: { ver: string; target: string }) {
  const { t } = useI18n()
  const cmd = 'sudo /lib65/kervax/kervax-backupserver-helper restic-update'
  return (
    <div className="net-note">
      {t('На сервере restic {v}, нужен {target}, как у клиентов', { v: ver, target })}
      <FixSteps steps={[{ id: 'upd', cmd }]} text={() => t('Обновить restic на сервере')}
        foot={t('Обычно его обновляет установка helper\'а: значит, скачать с GitHub не вышло.')} />
    </div>
  )
}

// Битую репу панель удалить НЕ может и не должна (иначе взлом панели = стирание бэкапов).
// Поэтому даём готовую команду для root'а на самом бэкап-сервере: скопировал → вставил.
// Показываем ТОЛЬКО когда терять нечего: репо не инициализирован И снапшотов ноль.
// Удаление репозитория — всегда РУЧНАЯ операция от root на бэкап-сервере: у панели
// намеренно нет примитива удаления бэкапов (взлом панели не должен стирать копии).
// Два случая: пустой мусор (терять нечего) и живой, но заброшенный репозиторий —
// там мы обязаны показать, что именно исчезнет, иначе команда копируется не глядя.
// дата и время коротко: 27.10, 03:16
function fmtWhen(ts: number): string {
  return new Date(ts * 1000).toLocaleString(uiLocale(), { day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit' })
}

/** Плитки выбранного репозитория: последний бэкап, размер, снапшоты, хранение, проверка и
 * чистка, у каждого числа подпись, что оно значит. Возраст старейшего снапшота - главный
 * признак встающей чистки: он переживает свою политику ровно тогда, когда чистка встала,
 * какой бы ни была причина. */
function RepoTiles({ server: s, r, ctx, growth }: { server: Server; r: RepoStat; ctx: RepoCtx; growth?: number }) {
  const { t } = useI18n()
  const st = repoState(r, ctx)
  const now = Date.now() / 1000
  const ext = bsrvExtra(s)
  const x = ext?.repos?.[r.name] // кто чистит и когда удаляли (helper 0.23), нет - helper старый
  const legacy = ext?.legacy
  const prune = ctx.prune[r.name] // почему не работает чистка (бэкенд), пусто - работает
  // Обычный интервал бэкапов (бэкенд считает его по последним снапшотам, helper 0.28): с ним
  // видно, когда ждать следующий бэкап. Без него как раньше: дольше 2 дней - желтым.
  const cad = s.bsrv_cadence?.[r.name] ?? 0
  const ageSec = r.last_activity ? now - r.last_activity : 0
  const fresh: Tone | undefined = !r.last_activity ? undefined : st === 'stale' ? 'bad'
    : (cad ? ageSec > cad + 1800 : ageSec > 2 * 86400) ? 'warn' : undefined
  const nextAt = cad > 0 && cad < 2 * 86400 && r.last_activity && st !== 'stale'
    ? new Date((r.last_activity + cad) * 1000).toLocaleTimeString(uiLocale(), { hour: '2-digit', minute: '2-digit' })
    : ''
  const oldest = r.oldest_snapshot ?? 0
  const ts = r.rotation_ts ?? 0
  const limit = rotationLimitDays(r)
  const ageDays = oldest ? Math.floor((now - oldest) / 86400) : 0
  const removed = r.rotation_removed ?? -1
  // Снапшотов не больше, чем политика может оставить: их она и оставила. keep-daily считает
  // дни с бэкапами, а не календарные, и у редко бэкапящегося клиента старый снапшот законен.
  // Так же считает rotation_stale_repos на бэкенде.
  const policyMax = (r.keep_last ?? 0) + (r.keep_daily ?? 0) + (r.keep_weekly ?? 0) + (r.keep_monthly ?? 0)
  // чистку выключили руками (helper 0.34): старье - следствие решения, не поломка
  const off = (x?.prune_off ?? 0) === 1
  const stale = !off && !!(oldest && limit && ageDays > limit && r.snapshots > policyMax)
  // чистка что-то удаляет: тогда переживший политику снапшот почти наверняка другой группы
  const alive = removed > 0 || !!(x?.removed_ts && now - x.removed_ts < 3 * 86400)
  // без метрик чистки helper сам видит, когда из репозитория пропадали снапшоты
  const idleDays = x && !x.removed_ts && x.seen_since ? Math.floor((now - x.seen_since) / 86400) : 0
  const keepParts = [
    r.keep_daily ? `${r.keep_daily} ${t('дн.')}` : '',
    r.keep_weekly ? `${r.keep_weekly} ${t('нед.')}` : '',
    r.keep_monthly ? `${r.keep_monthly} ${t('мес.')}` : '',
  ].filter(Boolean)
  const keepLast = r.keep_last ?? 0
  // Кто чистит и когда. Метрик нет вовсе - значит на сервере нет и prune-скрипта для этого
  // репозитория: политику панель показывает из старого общего конфига, который никто не
  // исполняет, и чистит репозиторий разве что сам клиент. С helper'ом 0.23 это уже не догадка:
  // он сам говорит, кто чистит репозиторий.
  let clean: { value: string; sub?: string; tone?: Tone; title?: string } | null = null
  if (off) {
    clean = {
      value: t('выключена'),
      sub: (x?.prune_broken ?? 0) > 1 ? t('ждет решения') : t('выключили вручную'),
      tone: (x?.prune_broken ?? 0) > 1 ? 'bad' : undefined,
      title: [x?.prune_off_why, t('Включить: вкладка "Чистка", или на сервере бэкапов kervax-backupserver-helper prune-on {name}', { name: r.name })].filter(Boolean).join('\n'),
    }
  } else if (ts > 0) {
    clean = {
      value: fmtAgo(ts),
      sub: removed >= 0 ? t('удалено снапшотов: {n}', { n: removed }) : undefined,
      tone: prune ? 'bad' : r.rotation_ok === 0 ? 'warn' : undefined,
      title: !prune && r.rotation_ok === 0 ? t('последний прогон завершился ошибкой') : undefined,
    }
  } else if (x?.cleaner === 'legacy' && legacy) {
    const lastRun = legacy.log_ts ? t('последний прогон {ago}', { ago: fmtAgo(legacy.log_ts) }) : ''
    clean = legacy.where
      ? { value: cronTime(legacy.schedule), sub: t('чистит старый скрипт'), title: [`${legacy.script}: ${legacy.where}, ${legacy.schedule}`, lastRun].filter(Boolean).join('\n') }
      : {
        value: t('не запускается'), sub: t('старый скрипт чистки'), tone: 'bad',
        title: t('Репозиторий описан в {script}, но этот скрипт не запланирован ни в cron, ни в systemd: старые снапшоты никто не удаляет.', { script: legacy.script }),
      }
  } else if (x?.cleaner === 'script') {
    clean = { value: t('свой скрипт'), sub: t('без метрик'), title: t('Свой prune-скрипт есть, но метрик он не пишет: когда он отработал, панель не знает.') }
  } else if (x ? !x.cleaner : !oldest && !ts) {
    clean = {
      value: t('не чистит'),
      sub: t('старое убирает только клиент'),
      title: x
        ? t('Ни своего prune-скрипта, ни блока в старом общем скрипте у репозитория нет: сервер его не чистит. Старое убирает только сам клиент, если у него это настроено.')
        : t('У репозитория нет своего prune-скрипта: политика показана из старого общего конфига, но сервер по ней ничего не удаляет. Старое убирает только сам клиент, если у него это настроено.'),
    }
  }
  if (clean && ts <= 0 && !off) {
    clean.sub = subOf(
      clean.sub,
      !!x?.removed_ts && t('удаляли {ago}', { ago: fmtAgo(x.removed_ts) }),
      idleDays >= 1 && t('удалений нет {n} дн.', { n: idleDays }),
    )
  }
  const chk = x && x.check_ts && (x.check_ok ?? -1) >= 0 ? x : null
  const parts = chk?.check_parts ?? 0
  return (
    <div className="net-tiles repo-tiles">
      <NetTile
        label={t('Последний бэкап')}
        value={r.last_activity ? fmtAgo(r.last_activity) : t('не было')}
        tone={fresh}
        sub={subOf(
          !!r.last_activity && fmtWhen(r.last_activity),
          cad > 0 && everyLabel(cad, t),
          !!nextAt && t('следующий к {time}', { time: nextAt }),
        ) || undefined}
        title={cad > 0 ? t('ритм по времени последних снапшотов') : undefined}
      />
      <NetTile
        label={t('Размер')}
        value={fmtBytes(r.size_bytes)}
        sub={(growth ?? 0) > 0 ? t('за прогон добавляется ~{s}', { s: fmtBytes(growth) }) : undefined}
        title={(growth ?? 0) > 0 ? t('обычный прирост за прогон после сжатия') : undefined}
      />
      <NetTile
        label={t('Снапшоты')}
        value={String(r.snapshots)}
        tone={stale ? 'bad' : undefined}
        sub={oldest > 0
          ? limit
            ? t('старейшему {n} дн., политика держит до {l}', { n: ageDays, l: limit })
            : t('старейшему {n} дн.', { n: ageDays })
          : undefined}
        title={oldest > 0
          ? !limit
            ? t('политика хранения не задана, судить не о чем')
            : stale && alive
              ? t('Чистка идет, а старые снапшоты остаются: похоже, это другая группа, менялись хост или пути бэкапа. Последние снапшоты каждой группы restic хранит, пока их не удалить вручную.')
              : t('политика допускает снапшоты возрастом до {n} дн.', { n: limit })
          : undefined}
      />
      {(keepParts.length > 0 || keepLast > 0) && (
        <div className="repo-tile-text">
          <NetTile
            label={t('Хранит по снапшоту на')}
            value={keepParts.join(', ') || t('{n} последних', { n: keepLast })}
            sub={keepParts.length && keepLast ? t('и {n} последних', { n: keepLast }) : undefined}
            title={t('политика хранения: последних / дневных / недельных / месячных')}
          />
        </div>
      )}
      {chk && (
        <NetTile
          label={t('Проверка целостности')}
          value={fmtAgo(chk.check_ts)}
          tone={chk.check_ok === 0 ? 'bad' : undefined}
          sub={chk.check_ok === 0
            ? t('нашла ошибки')
            : parts > 0
              ? t('без ошибок, данные по частям: {p} из {n}', { p: chk.check_part ?? 0, n: parts })
              : t('без ошибок')}
          title={chk.check_ok === 0
            ? t('restic check нашел ошибки, вывод в логе prune-скрипта на бэкап-сервере')
            : parts > 0
              ? t('Недельная проверка целостности: структура и индекс, плюс каждую неделю следующая часть данных. За {n} недель прочитывается весь репозиторий.', { n: parts })
              : t('недельная проверка целостности (restic check)')}
        />
      )}
      {clean && <NetTile label={t('Чистка')} value={clean.value} sub={clean.sub || undefined} tone={clean.tone} title={clean.title} />}
    </div>
  )
}

/** Сколько дней снапшоты вправе жить по политике репозитория. Повторяет
 * rotation_max_age_days на бэкенде — держать в одном месте нельзя, считают обе
 * стороны: панель рисует, сборщик алертит. */
function rotationLimitDays(r: RepoStat): number {
  const span = (r.keep_daily ?? 0) + (r.keep_weekly ?? 0) * 7 + (r.keep_monthly ?? 0) * 31
  return span > 0 ? span + 10 : 0
}

// раскрывает кнопка "Как удалить" в RepoDetail
function RepoCleanup({ r, dataDir }: { r: RepoStat; dataDir: string }) {
  const { t } = useI18n()
  if (!safeRepoName(r.name)) {
    return (
      <div className="repo-cleanup form-error small">
        {t('Имя репозитория выглядит небезопасно — команда не показана, разберитесь на сервере вручную.')}
      </div>
    )
  }
  if (!safeBackupDataDir(dataDir)) return <UnknownBackupDataDir />
  const hasData = r.snapshots > 0
  const body = [
    'set -e',
    ...backupStorageGuard(dataDir),
    `R=${r.name}`,
    'rm -rf -- "$DATA/$R"',
    'htpasswd -D "$DATA/.htpasswd" "$R" 2>/dev/null || true',
    `rm -f "${BSRV_ROOT}/system/scripts/restic-prune-$R.sh" "${BSRV_ROOT}/system/envs/$R.env"`,
    'rm -f "/etc/cron.d/kervax-prune-$R"',
    '/lib65/kervax/kervax-backupserver-helper refresh',
  ].join('\n')
  const cmd = `sudo bash -c ${shq(body)}`
  return (
    <div className="repo-cleanup">
      {hasData ? (
        <div className="form-error small">
          ⚠️ {t('Будет стерто безвозвратно: {n} снапшотов, {sz}, последний {ago}. Других копий у панели нет.', {
            n: r.snapshots, sz: fmtBytes(r.size_bytes), ago: fmtAgo(r.last_activity),
          })}
          <div className="muted small">
            {t('Если бэкап еще может понадобиться, приглушите его кнопкой "Приглушить": данные останутся.')}
          </div>
        </div>
      ) : (
        <div className="muted small">
          {t('Репозиторий пустой и не инициализирован, удалять нечего, кроме мусора.')}
        </div>
      )}
      <FixSteps steps={[{ id: 'rm', cmd }]} text={() => t('Удалить на бэкап-сервере от root')}
        foot={t('Панель бэкапы не удаляет, это защита от взлома. Если репозиторий заводил Ansible, проверьте еще строку в sudo crontab -l.')} />
    </div>
  )
}

// Лок в репозитории. Снимать его панель НЕ будет: команда пишет в репо, а панель по
// договорённости не имеет ни одной операции записи/удаления над бэкапами. Показываем
// готовую команду для root'а на бэкап-сервере.
// раскрывает кнопка "Как снять лок" в RepoDetail
function RepoUnlock({ r, dataDir, onChanged }: { r: RepoStat; dataDir: string; onChanged: () => void }) {
  const { t } = useI18n()
  const [checking, setChecking] = useState(false)
  // пароль берём из prune-env ВНУТРИ sudo bash -c: так он не светится в списке процессов
  const cmd = [
    // Тело в ОДИНАРНЫХ кавычках: имя репо подставляет панель, а внешний шелл ничего
    // не разворачивает. Логика через if, а не `A && B || C`: раньше при неверном пароле
    // срабатывала ветка «restic не установлен» и человек получал второе, ложное сообщение.
    'set -e',
    ...backupStorageGuard(dataDir),
    `R=${r.name}`,
    `REPO="$DATA/$R"; ENV="${BSRV_ROOT}/system/envs/$R.env"`,
    'secure_dir "$REPO" && [ ! -L "$REPO/locks" ] && [ ! -L "$ENV" ] || wrong_storage',
    `RESTIC=$(command -v restic || echo /lib65/kervax/restic)`,
    'if [ -x "$RESTIC" ] && [ -f "$ENV" ] && secure_dir "${ENV%/*}" && (set -a; . "$ENV"; set +a; "$RESTIC" -r "$REPO" cat config >/dev/null 2>&1); then',
    `  (set -a; . "$ENV"; set +a; "$RESTIC" -r "$REPO" unlock) && echo "${tr('лок снят штатно')}"`,
    `else`,
    // Репозитории из старых деплоев созданы с другим паролем, и env к ним не подходит —
    // штатный unlock невозможен в принципе. Лок restic — это обычный файл в репо: удалить
    // его руками равносильно unlock и пароля не требует. Данные при этом не трогаются.
    // Удаляем только локи старше 30 минут, как и restic unlock: живой лок освежается раз
    // в 5 минут, и идущий бэкап или чистка не пострадают. Раньше удалялись все лок-файлы,
    // и перед командой приходилось проверять, что по репозиторию ничего не идет.
    // У репозиториев старого общего скрипта env нет вовсе, поэтому ветка частая.
    `  echo "${tr('подходящего пароля в env нет - снимаю висячие локи файлами')}"`,
    `  find "$REPO"/locks -maxdepth 1 -type f -mmin +30 -print -delete`,
    `  echo "${tr('готово, живые локи (моложе 30 минут) не тронуты')}"`,
    `fi`,
  ].join('\n')
  // имя репо уходит в rm/пути: то же правило, что в массовой зачистке. Панель получает
  // имя от агента, но команду с подозрительным именем показывать нельзя — её скопируют.
  if (!safeRepoName(r.name)) {
    return (
      <div className="repo-cleanup form-error small">
        {t('Имя репозитория выглядит небезопасно — команда не показана, разберитесь на сервере вручную.')}
      </div>
    )
  }
  if (!safeBackupDataDir(dataDir)) return <UnknownBackupDataDir />
  return (
    <div className="repo-cleanup">
      <FixSteps steps={[{ id: 'unlock', cmd: `sudo bash -c ${shq(cmd)}` }]} text={() => t('Снять висячие локи на бэкап-сервере от root')}
        foot={t('Живой лок идущего бэкапа или чистки (моложе 30 минут) команда не тронет. Пароль читается из env внутри команды и в списке процессов не виден.')} />
      {/* Статус снимается не мгновенно: helper пересчитывает статистику раз в минуту,
          потом отчёт агента и опрос UI. Без этой подсказки снятый лок выглядел как
          «панель не заметила», и человек шёл проверять второй раз. */}
      <div className="repo-unlock-after">
        <button className="ghost" disabled={checking} onClick={() => {
          setChecking(true)
          onChanged()
          window.setTimeout(() => setChecking(false), 2000)
        }}>{checking ? t('Проверяю…') : t('Снял, проверить')}</button>
        <span className="muted small">
          {t('Статус обновится сам в течение минуты.')}
        </span>
      </div>
    </div>
  )
}

function UnknownBackupDataDir() {
  const { t } = useI18n()
  return (
    <div className="repo-cleanup form-error small">
      {t('Каталог бэкапов не распознан. Проверьте путь на сервере.')}
    </div>
  )
}

const TONE_DOT: Record<RepoTone, string> = { bad: ' lk-dot-bad', warn: ' lk-dot-warn', ok: ' lk-dot-ok', mute: '' }

// Коротко справа в строке списка: что не так, у здоровых - когда был последний бэкап
function repoShort(s: Server, r: RepoStat, c: RepoCtx, t: (s: string, v?: Record<string, string | number>) => string): string {
  const st = repoState(r, c)
  const cad = s.bsrv_cadence?.[r.name] ?? 0
  if (st === 'invalid') return t('битый')
  if (st === 'locked') {
    const d = Math.floor(lockAge(r) / 86400)
    return d > 0 ? t('залочен {n} дн.', { n: d }) : t('залочен')
  }
  if (st === 'stale') return repoRunning(r) ? t('опоздал, идет бэкап') : cad ? t('опоздал') : t('устарел')
  if (st !== 'muted' && c.prune[r.name]) return t('не чистится')
  if (st !== 'muted' && c.checks.has(r.name)) return t('ошибки проверки')
  if (st === 'stuck') return t('лок {n} ч', { n: Math.max(1, Math.floor(lockAge(r) / 3600)) })
  if (st !== 'muted' && repoRot(s, r.name)) return t('не вычищается')
  if (st === 'running') return t('идет бэкап')
  return fmtAgo(r.last_activity)
}

// что с репозиторием: шапка, почему и что делать; go - ответ в разделе "Чистка"
type RepoIssue = { tone: RepoTone; head: string; why: string; steps: string[]; go?: boolean }

// Выбранный репозиторий целиком: состояние крупно, что случилось и что делать с кнопками,
// плитки с подписями, клиент и каталог, старые группы снапшотов
function RepoDetail({ server: s, r, ctx, canAct, onChanged, growth, unmonitored, dataDir, onGo, servers }: {
  server: Server; r: RepoStat; ctx: RepoCtx; canAct: boolean; onChanged: () => void
  servers: Server[] // все серверы: резервные для копии репозитория
  growth?: number // обычный прирост клиента за прогон (после сжатия)
  unmonitored?: boolean // клиента нет в панели
  dataDir: string
  onGo: (sec: string) => void
}) {
  const { t } = useI18n()
  const { isAdmin } = useAuth()
  const [busy, setBusy] = useState(false)
  // что раскрыто под кнопками: форма архива, команда удаления или снятия лока
  const [open, setOpen] = useState<'' | 'archive' | 'rm' | 'unlock'>('')
  const previews = s.bsrv_cleanup?.previews
  const preview = canAct && previews && Object.hasOwn(previews, r.name) ? previews[r.name] : undefined
  const st = repoState(r, ctx)
  const isMuted = st === 'muted'
  const tone = repoTone(s, r, ctx)
  const now = Date.now() / 1000
  const cad = s.bsrv_cadence?.[r.name] ?? 0
  const ageSec = r.last_activity ? now - r.last_activity : 0
  // «нечего терять»: репо не инициализирован и снапшотов нет → предлагаем зачистку.
  // Если снапшоты ЕСТЬ, а config побит — команду НЕ даём: данные могут быть восстановимы,
  // такое разбирают руками, а не копипастой rm -rf.
  const junk = st === 'invalid' && r.snapshots === 0
  const lockDays = Math.floor(lockAge(r) / 86400)
  const lockHours = Math.max(1, Math.floor(lockAge(r) / 3600))
  const prune = isMuted ? '' : ctx.prune[r.name]
  // беды репозитория (bsrvRepoProblems): красная - если ее алерт не заглушен
  const probs = ctx.probs.get(r.name) ?? []
  const alertTone = (k: RepoProblem['kind']): RepoTone => (probs.some((p) => p.kind === k && p.off) ? 'mute' : 'bad')
  const rot = isMuted ? undefined : repoRot(s, r.name)
  const toggleMute = async () => {
    setBusy(true)
    try {
      await backupRepoMute(s.id, r.name, !isMuted)
      onChanged()
    } finally {
      setBusy(false)
    }
  }
  const issues: RepoIssue[] = []
  if (st === 'invalid')
    issues.push(junk
      ? { tone: 'bad', head: t('Битый и пустой'), why: t('Нет файла config, снапшотов нет: похоже на брошенную настройку, терять нечего.'), steps: [t('удалить на бэкап-сервере командой')] }
      : { tone: 'bad', head: t('Нет config, а снапшоты есть'), why: t('Нет config, но снапшоты есть ({n} шт., {sz}) — данные могут быть восстановимы. Вслепую не удаляйте, разберитесь на сервере.', { n: r.snapshots, sz: fmtBytes(r.size_bytes) }), steps: [] })
  if (st === 'locked')
    issues.push({
      tone: alertTone('lock'),
      head: lockDays > 0 ? t('Залочен {n} дн.', { n: lockDays }) : t('Залочен'),
      why: t('Висячий лок держится больше суток: чистка и restic check по репозиторию не идут, пока его не снять.'),
      steps: [t('снять лок командой от root на бэкап-сервере')],
    })
  if (st === 'stale') {
    const due = cad && r.last_activity ? fmtWhen(r.last_activity + cad) : ''
    // Лок живой: прямо сейчас идет новый прогон. Опоздание он не снимает, пока не запишет
    // снапшот, но что делать - другое: сначала дождаться его, а не идти разбирать таймер
    const run = repoRunning(r)
    issues.push({
      tone: alertTone('repo'),
      head: run ? t('Бэкап опоздал, сейчас идет новый') : cad ? t('Бэкап опоздал') : t('Нет новых бэкапов {n} дн.', { n: Math.floor(ageSec / 86400) }),
      why: [
        cad
          ? t('Обычно {every}, последний {ago}, следующий ждали к {when}.', { every: everyLabel(cad, t), ago: fmtAgo(r.last_activity), when: due })
          : t('Последний бэкап {ago}.', { ago: fmtAgo(r.last_activity) }),
        run
          ? t('Сейчас в репозиторий идет бэкап (лок обновлен {ago}), но снапшота он еще не записал. Прошлый прогон, похоже, не дошел до конца.', { ago: fmtAgo(r.lock_ts) })
          : unmonitored
            ? t('Клиента нет в панели, поэтому почему бэкап не пришел, панель не видит.')
            : t('Клиент в панели: почему бэкап не идет, видно в его карточке.'),
      ].join(' '),
      steps: [
        ...(run ? [t('дождаться конца текущего прогона: запишет снапшот - опоздание уйдет само')] : []),
        run && unmonitored ? t('если не запишет - на клиенте {name} посмотреть лог бэкапа, почему прошлый прогон оборвался', { name: r.name })
          : run ? t('если не запишет - открыть клиента {name} в панели и посмотреть, почему прошлый прогон оборвался', { name: r.name })
            : unmonitored ? t('на клиенте {name} посмотреть таймер и лог бэкапа', { name: r.name })
              : t('открыть клиента {name} в панели и посмотреть его бэкап', { name: r.name }),
        ...(run ? [] : [t('если сервера больше нет - убрать репозиторий в архив'), t('если бэкап разовый или больше не нужен - приглушить')]),
      ],
    })
  }
  if (st === 'stuck')
    issues.push({
      tone: 'warn',
      head: t('Висячий лок {n} ч', { n: lockHours }),
      why: t('Лок не обновлялся больше 30 минут: процесс, который его взял, умер. Чистка и клиенты обычно снимают такие локи сами, если лок продержится сутки, придет алерт.'),
      steps: [t('делать ничего не нужно, снять раньше можно командой')],
    })
  if (prune) issues.push({ tone: alertTone('prune'), head: t('Чистка не работает'), why: prune, steps: [], go: true })
  if (!isMuted && ctx.checks.has(r.name))
    issues.push({ tone: alertTone('check'), head: t('Проверка нашла ошибки'), why: t('restic check нашел ошибки, вывод в логе prune-скрипта на бэкап-сервере'), steps: [] })
  if (rot)
    issues.push({
      tone: 'warn',
      head: t('Старые снапшоты не вычищаются'),
      why: rot.reasons.join(', '),
      steps: [rotationAction(rot.cause, t)],
      go: true,
    })
  if (isMuted)
    issues.push({ tone: 'mute', head: t('Приглушен'), why: t('Алертов по репозиторию нет, последний бэкап {ago}.', { ago: fmtAgo(r.last_activity) }), steps: [] })
  // беда есть, а ее алерт на сервере заглушен: иначе серый репозиторий без объяснения
  const offAlerts = [...new Set(probs.filter((p) => p.off).map((p) => p.alert))]
  if (offAlerts.length)
    issues.push({ tone: 'mute', head: t('Алерт заглушен'), why: t('Алерт по этой беде на сервере заглушен ({list}), в счетчиках ее нет.', { list: offAlerts.join(', ') }), steps: [] })
  const boxTone = issues.some((i) => i.tone === 'bad') ? 'bad' : issues.some((i) => i.tone === 'warn') ? 'warn' : 'mute'
  const head = issues[0]?.head ?? (st === 'running' ? t('Идет бэкап') : t('В порядке'))
  const flip = (k: typeof open) => setOpen(open === k ? '' : k)
  const acts: ReactNode[] = []
  // В архив - то, что хранится как есть: сервера больше нет, бэкапить больше не нужно,
  // разовый бэкап, проект заморожен. Предлагаем там, где бэкапы и так не приходят: не при
  // идущем прямо сейчас прогоне
  const dead = st === 'stale' && !repoRunning(r)
  const canDelete = canAct && (junk || dead)
  const canUnlock = canAct && (st === 'locked' || st === 'stuck')
  if (canAct && (dead || isMuted))
    acts.push(
      <button key="arch" className={`ghost row-act${open === 'archive' ? ' on' : ''}`} onClick={() => flip('archive')}
        title={t('В архив: хранить как есть, без алертов (сервера больше нет, разовый бэкап, проект заморожен)')}>
        {t('В архив')}
      </button>,
    )
  // Приглушать нечего, пока репозиторий здоров: кнопка на каждом зеленом - бесполезный элемент
  if (canAct && st !== 'ok' && st !== 'running' && st !== 'stuck')
    acts.push(
      <button key="mute" className="ghost row-act" disabled={busy} onClick={toggleMute}
        title={isMuted ? t('Снять приглушение') : t('Приглушить (разовый/неактуальный)')}>
        {busy ? '…' : isMuted ? t('Вернуть алерты') : t('Приглушить')}
      </button>,
    )
  // «как удалить» даём только у проблемных: пустой мусор и заброшенные репо — это те,
  // что реально выводят из эксплуатации. У живого репозитория с ежедневным бэкапом
  // такая кнопка была бы приглашением к беде.
  if (canDelete)
    acts.push(
      <button key="rm" className={`ghost row-act${open === 'rm' ? ' on' : ''}`} onClick={() => flip('rm')}>
        {open === 'rm' ? t('Скрыть команду') : t('Как удалить')}
      </button>,
    )
  if (canUnlock)
    acts.push(
      <button key="unlock" className={`ghost row-act${open === 'unlock' ? ' on' : ''}`} onClick={() => flip('unlock')}>
        {open === 'unlock' ? t('Скрыть команду') : t('Как снять лок')}
      </button>,
    )
  if (issues.some((i) => i.go))
    acts.push(<button key="go" className="ghost row-act" onClick={() => onGo('cleanup')}>{t('К разделу "Чистка"')}</button>)
  return (
    <>
      <div className="repo-head">
        <h5 className="mono">{r.name}</h5>
        <span className={`repo-st repo-st-${tone}`}>
          <span className={`lk-dot${TONE_DOT[tone]}`} />
          {head}
        </span>
        {unmonitored && (
          <span className="type-chip" title={t('Клиента этого репозитория нет в панели. Панель следит за ним по ритму бэкапов: опоздавший бэкап видно через интервал и еще четверть его, ежедневный через 30 часов. Агент на самой ноде сказал бы сразу, как бэкап упал.')}>
            {t('нет в панели')}
          </span>
        )}
      </div>
      {(issues.length > 0 || acts.length > 0) && (
        <div className={`repo-fix repo-fix-${boxTone}`}>
          {issues.map((i, k) => (
            <div key={k} className="repo-fix-item">
              {(k > 0 || issues.length > 1) && <div className={`repo-fix-h repo-fix-h-${i.tone}`}>{i.head}</div>}
              <div>{i.why}</div>
              {i.steps.length === 1 && <div><b>{t('Что делать')}:</b> {i.steps[0]}</div>}
              {i.steps.length > 1 && (
                <div className="repo-fix-steps">
                  <b>{t('Что делать')}</b>
                  <ol>{i.steps.map((x) => <li key={x}>{x}</li>)}</ol>
                </div>
              )}
            </div>
          ))}
          {acts.length > 0 && <div className="repo-acts">{acts}</div>}
          {open === 'archive' && (
            <ArchiveForm server={s} repo={r.name} host="" onCancel={() => setOpen('')}
              onDone={() => { setOpen(''); onChanged() }} />
          )}
          {open === 'rm' && canDelete && <RepoCleanup r={r} dataDir={dataDir} />}
          {open === 'unlock' && canUnlock && <RepoUnlock r={r} dataDir={dataDir} onChanged={onChanged} />}
        </div>
      )}
      <RepoTiles server={s} r={r} ctx={ctx} growth={growth} />
      <dl className="repo-kv">
        <dt>{t('Клиент')}</dt>
        <dd>{unmonitored ? t('нет в панели, панель видит только ритм бэкапов') : t('в панели, со своим агентом')}</dd>
        <dt>{t('Каталог')}</dt>
        <dd className="mono">{`${dataDir}/${r.name}`}</dd>
      </dl>
      {preview && <RowFix steps={[preview]} label={t('Предпросмотр чистки')} />}
      <RepoMirrorBlock server={s} repo={r.name} servers={servers} canAct={isAdmin} onChanged={onChanged} />
      <RepoGroups server={s} repo={r.name} ext={bsrvExtra(s)} canAct={canAct} onChanged={onChanged} />
    </>
  )
}

// Почему убираем в архив: одним нажатием, свое можно дописать.
const ARCHIVE_NOTES = ['сервера больше нет', 'больше не бэкапится', 'разовый бэкап', 'проект заморожен']

// Убрать в архив репозиторий (host пустой) или одну старую группу его снапшотов. На сервере
// ничего не меняется: чистка по политике у репозитория без новых снапшотов и так ничего не
// удаляет, а группу удаляют только руками. Архив просто перестает быть проблемой.
function ArchiveForm({ server: s, repo, host, onCancel, onDone }: {
  server: Server; repo: string; host: string; onCancel: () => void; onDone: () => void
}) {
  const { t } = useI18n()
  const [note, setNote] = useState('')
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState('')
  const save = async () => {
    setBusy(true)
    setErr('')
    try {
      await backupRepoArchive(s.id, repo, host, note.trim(), true)
      onDone()
    } catch (e) {
      setErr(e instanceof ApiError ? e.message : String(e))
      setBusy(false)
    }
  }
  return (
    <div className="repo-cleanup repo-archive-form">
      <div className="muted small">
        {host
          ? t('Все группы хоста {host} останутся в репозитории. Панель исключит их из проверки ротации.', { host })
          : t('Репозиторий останется как есть: чистка по политике у него ничего не удаляет, раз новых снапшотов нет. Он уйдет в раздел "Архив" и перестанет быть проблемой, а проверка целостности продолжится.')}
      </div>
      <div className="repo-archive-notes">
        {ARCHIVE_NOTES.map((n) => (
          <button key={n} type="button" className={`type-chip ${note === t(n) ? 'on' : ''}`} onClick={() => setNote(t(n))}>
            {t(n)}
          </button>
        ))}
      </div>
      <div className="repo-archive-row">
        <input className="field-inp" maxLength={200} placeholder={t('Зачем в архив (необязательно)')}
          value={note} onChange={(e) => setNote(e.target.value)} />
        <button disabled={busy} onClick={save}>{busy ? '...' : t('В архив')}</button>
        <button className="ghost" disabled={busy} onClick={onCancel}>{t('Отмена')}</button>
      </div>
      {err && <div className="form-error small">{err}</div>}
    </div>
  )
}

function verAtLeast(a: string | undefined | null, b: string): boolean {
  if (!a) return false
  const pa = a.split('.').map((x) => parseInt(x, 10) || 0)
  const pb = b.split('.').map((x) => parseInt(x, 10) || 0)
  for (let i = 0; i < Math.max(pa.length, pb.length); i++) {
    if ((pa[i] ?? 0) !== (pb[i] ?? 0)) return (pa[i] ?? 0) > (pb[i] ?? 0)
  }
  return true
}

// Под каким именем сервер бэкапится теперь, если старая группа - его прежнее имя (как renamed_to
// на бэкенде): самая свежая группа началась не позже недели после конца старой, пути и теги те же
function renamedTo(groups: BackupGroup[], g: BackupGroup): string {
  const cur = groups.reduce((a, b) => (b.last > a.last ? b : a))
  if (!cur.host || cur.host === g.host) return ''
  const same = (a: string[], b: string[]) => JSON.stringify([...a].sort()) === JSON.stringify([...b].sort())
  return same(cur.paths, g.paths) && same(cur.tags, g.tags) && Math.abs(cur.first - g.last) <= 7 * 86400 ? cur.host : ''
}

// Группы снапшотов репозитория (хост и теги, как их видит forget) от helper'а 0.28. Старая
// группа - хост, который больше не бэкапится сюда: переименовали, сервера нет, разовый бэкап.
// Политика держит её последние снапшоты вечно. Переименованный сервер можно склеить с прежним
// именем (дальше историю чистит общая политика), старую группу - убрать в архив (хранить как
// есть) или удалить. Склейка и удаление - командой на сервере, руками и только старой группы.
function RepoGroups({ server: s, repo, ext, canAct, onChanged }: {
  server: Server; repo: string; ext: BackupServerExtra | null; canAct: boolean; onChanged: () => void
}) {
  const { t } = useI18n()
  const [archiving, setArchiving] = useState('')
  // Одна строка определяется хостом и тегами, архив хранится по хосту.
  const [showCmd, setShowCmd] = useState('')
  const [busy, setBusy] = useState(false)
  const now = Date.now() / 1000
  const g = ext?.repos?.[repo]?.groups
  const groups: BackupGroup[] = g && now - g.ts < 3 * 86400 ? g.groups ?? [] : []
  if (groups.length < 2) return null
  const arch = s.backup_repo_archive ?? {}
  const newest = Math.max(...groups.map((x) => x.last))
  const old = groups.filter((x) => x.last < newest && now - x.last > 7 * 86400)
  if (old.length === 0) return null
  const unarchive = async (host: string) => {
    setBusy(true)
    try {
      await backupRepoArchive(s.id, repo, host, '', false)
      onChanged()
    } finally {
      setBusy(false)
    }
  }
  const toggleCmd = (key: string) => setShowCmd(showCmd === key ? '' : key)
  const live = old.filter((x) => !arch[`${repo}|${x.host}`])
  return (
    <div className="repo-groups small">
      {live.length > 0 && (
        <div className="muted">
          {t('Чистка restic идет по группам (хост и теги) и последние снапшоты каждой группы держит всегда: группа, в которую больше не бэкапятся, сама не уйдет.')}
        </div>
      )}
      {old.map((x) => {
        const entry: BackupArchiveEntry | undefined = arch[`${repo}|${x.host}`]
        const to = groups.filter((row) => row.host === x.host).length === 1 ? renamedTo(groups, x) : ''
        const key = JSON.stringify([x.host, x.tags])
        const fx = s.bsrv_cleanup?.groups?.[repo]?.[key]
        return (
          <div key={key} className="repo-group">
            <div className="repo-group-line">
              <span className={entry ? 'muted' : 't-degraded'}>
                {entry ? t('группа {host} в архиве', { host: x.host })
                  : to ? t('прежнее имя сервера {host}', { host: x.host }) : t('старая группа {host}', { host: x.host })}
                {`: ${t('снапшотов: {n}', { n: x.n })}, ${fmtDay(x.first)} - ${fmtDay(x.last)}`}
                {g?.exact_tags === true && <>{' · '}{x.tags.length ? <span className="mono">{JSON.stringify(x.tags)}</span> : t('без тегов')}</>}
                {entry?.note ? ` (${entry.note})` : ''}
              </span>
              {canAct && !entry && (
                <>
                  {to && fx?.merge && (
                    <button className="ghost small-btn" onClick={() => toggleCmd(`merge:${key}`)}
                      title={t('Отдать эти снапшоты новому имени: дальше их чистит общая политика')}>
                      {t('склеить с {host}', { host: to })}
                    </button>
                  )}
                  <button className="ghost small-btn" onClick={() => setArchiving(archiving === key ? '' : key)}
                    title={t('Хранить все группы этого хоста в архиве')}>
                    🗄 {t('в архив')}
                  </button>
                  {fx?.forget && (
                    <button className="ghost small-btn" onClick={() => toggleCmd(`forget:${key}`)}>
                      {t('как удалить')}
                    </button>
                  )}
                </>
              )}
              {canAct && entry && (
                <button className="ghost small-btn" disabled={busy} onClick={() => unarchive(x.host)}>{t('вернуть')}</button>
              )}
            </div>
            {!entry && x.paths.length > 0 && <div className="muted">{t('пути')}: <span className="mono">{x.paths.join(' ')}</span></div>}
            {archiving === key && (
              <ArchiveForm server={s} repo={repo} host={x.host} onCancel={() => setArchiving('')}
                onDone={() => { setArchiving(''); onChanged() }} />
            )}
            {showCmd === `merge:${key}` && fx?.merge && (
              <FixSteps steps={fx.merge} text={(st) => bsrvFixText(st, t)} />
            )}
            {showCmd === `forget:${key}` && fx?.forget && (
              <FixSteps steps={fx.forget} text={(st) => bsrvFixText(st, t)} />
            )}
          </div>
        )
      })}
    </div>
  )
}

// Строка репозитория в архиве: спокойная, без красного. Видно, зачем он там, с какого дня,
// когда был последний бэкап и цел ли он (проверка целостности идет и для архива).
function ArchivedRow({ server: s, r, entry, canAct, onChanged }: {
  server: Server; r: RepoStat; entry: BackupArchiveEntry; canAct: boolean; onChanged: () => void
}) {
  const { t } = useI18n()
  const [busy, setBusy] = useState(false)
  const ext = bsrvExtra(s)
  const x = ext?.repos?.[r.name]
  const restore = async () => {
    setBusy(true)
    try {
      await backupRepoArchive(s.id, r.name, '', '', false)
      onChanged()
    } finally {
      setBusy(false)
    }
  }
  const since = entry.ts ? new Date(entry.ts).toLocaleDateString(uiLocale()) : ''
  return (
    <div className="loc-res docker-row repo-row repo-row-col repo-archived">
      <div className="repo-row-main">
        <span className="lk-dot" />
        <div className="docker-c-main">
          <div className="docker-c-name mono">
            {r.name}
            <span className="type-chip">🗄 {t('архив')}</span>
            {entry.note && <span className="muted small">{entry.note}</span>}
          </div>
          <div className="docker-c-img mono muted small repo-meta">
            <span>{t('снапшотов: {n}', { n: r.snapshots })}</span>
            <span>{fmtBytes(r.size_bytes)}</span>
            <span>{t('последний бэкап')}: {fmtDay(r.last_activity ?? 0)}</span>
            {since && <span title={entry.by ? t('убрал {who}', { who: entry.by }) : ''}>{t('в архиве с {d}', { d: since })}</span>}
            {x && x.check_ts && (x.check_ok ?? -1) >= 0 ? (
              <span className={x.check_ok === 0 ? 't-down' : ''}>
                {x.check_ok === 0 ? t('проверка не прошла') : t('проверка')}: {fmtAgo(x.check_ts)}
              </span>
            ) : null}
            {r.rotation_ok === 0 && (r.rotation_removed ?? -1) < 0 && (
              <span className="t-degraded" title={x?.prune_err || ''}>
                {t('чистка и проверка не открывают репозиторий')}
              </span>
            )}
          </div>
        </div>
        {canAct && (
          <button className="ghost small-btn" disabled={busy} onClick={restore} title={t('Вернуть из архива: снова следить за свежестью')}>
            {busy ? '...' : t('вернуть')}
          </button>
        )}
      </div>
    </div>
  )
}

// Обновление образа rest-server до RESTSRV_TARGET. Данные (репозитории) лежат в bind-mount
// /data, не в образе — обновление их не трогает. Кнопку показываем только если версия ниже
// целевой (стухший «latest» на старых серверах). Образ зашит в helper — панель его не выбирает.
function RestServerUpdate({ server: s, info, onChanged }: {
  server: Server; info: BackupServerInfo; onChanged: () => void
}) {
  const { t } = useI18n()
  const [busy, setBusy] = useState(false)
  const [msg, setMsg] = useState<string | null>(null)
  const [done, setDone] = useState(false)
  const closed = useUnmountSignal()
  const ver = info.version || ''
  const old = !!ver && verLt(ver, RESTSRV_TARGET)
  if (!old || done) {
    return done ? (
      <span className="t-up small">✓ {t('обновлено до {v} — версия в шапке обновится через минуту', { v: RESTSRV_TARGET })}</span>
    ) : null
  }
  const update = async () => {
    if (!window.confirm(t('Обновить образ rest-server до {v}? Перекачает образ и перезапустит контейнер (~30с недоступности). Репозитории лежат вне образа — не пострадают.', { v: RESTSRV_TARGET }))) return
    const signal = closed()
    setBusy(true); setMsg(null)
    try {
      const res = await runAndWait(s.id, { action: 'update_image' }, signal)
      const ok = cmdState(res) === 'ok'
      setMsg(cmdState(res) === 'wait' ? cmdWaitText() : ok ? (helperText(res.result, t) || t('готово')) : (helperText(res.result, t) || t('не удалось')))
      if (ok) setDone(true)
      onChanged()
    } catch (e) {
      if (isAbort(e, signal)) return onChanged()
      setMsg(e instanceof Error ? e.message : t('ошибка'))
    } finally {
      if (!signal.aborted) setBusy(false)
    }
  }
  return (
    <>
      <button className="restic-update-btn" disabled={busy} onClick={update}>
        {busy ? '…' : `⬆ ${t('обновить до {v}', { v: RESTSRV_TARGET })}`}
      </button>
      {msg && <span className="muted small"> · {msg}</span>}
    </>
  )
}

// Миграция существующего HTTP rest-server на HTTPS: поднимает self-signed TLS-фронт (:64101)
// рядом, HTTP :64100 не трогает (старые клиенты живут). Кнопка в шапке модалки, если tls нет.
function EnableTls({ server: s, onChanged }: { server: Server; onChanged: () => void }) {
  const { t } = useI18n()
  const [busy, setBusy] = useState(false)
  const [msg, setMsg] = useState<string | null>(null)
  const [done, setDone] = useState(false)
  const alive = useRef(true)
  useEffect(() => {
    alive.current = true
    return () => { alive.current = false }
  }, [])
  if (done) {
    return <span className="t-up small">✓ {t('HTTPS включён — бейдж обновится через минуту')}</span>
  }
  const enable = async () => {
    if (!window.confirm(t('Поднять self-signed HTTPS-фронт на :64101? HTTP :64100 продолжит работать — старые клиенты не сломаются. Новых/мигрируемых клиентов подключайте с TLS (галка при энролле).'))) return
    setBusy(true); setMsg(null)
    try {
      const j = await enableBackupTls(s.id)
      let cur = j
      while (cur.status === 'running' && alive.current) {
        await new Promise((r) => setTimeout(r, 2500))
        if (!alive.current) return
        cur = await backupSetupStatus(s.id, j.id)
      }
      const ok = cur.status === 'done'
      setMsg(ok ? (cur.message || t('готово')) : (cur.message || t('не удалось')))
      if (ok) { setDone(true); onChanged() }
    } catch (e) {
      setMsg(e instanceof Error ? e.message : t('ошибка'))
    } finally {
      if (alive.current) setBusy(false)
    }
  }
  return (
    <>
      <button className="restic-update-btn" disabled={busy} onClick={enable}>
        {busy ? '…' : `🔒 ${t('включить HTTPS')}`}
      </button>
      {msg && <span className="muted small"> · {msg}</span>}
    </>
  )
}

// Окно сервера бэкапов: меню разделов слева, на экране один раздел, как у карточек (cardLayout).
// Раньше шли плитки (в двух еще и кнопки обновления rest-server и включения HTTPS), потом длинная
// карточка репозиториев с архивом и массовой чисткой внутри, потом покрытие
const BSRV_SECTIONS: SecDef[] = [
  { id: 'overview', label: 'Сводка', group: '' },
  { id: 'repos', label: 'Репозитории', group: 'Репозитории' },
  { id: 'copies', label: 'Вторая копия', group: 'Репозитории' },
  { id: 'mirror', label: 'Копии с других серверов', group: 'Репозитории' },
  { id: 'archive', label: 'Архив', group: 'Репозитории' },
  { id: 'cleanup', label: 'Чистка', group: 'Репозитории' },
  { id: 'server', label: 'Сервер', group: 'Нода' },
  { id: 'https', label: 'Переход на https', group: 'Нода' },
  { id: 'coverage', label: 'Покрытие', group: 'Нода' },
]
const BSRV_SEC_IDS = new Set(BSRV_SECTIONS.map((x) => x.id))

function BackupServerModal({ server: s, info, servers, canAct, initialSec, onChanged, onMoveStorage, onClose, underlay }: {
  server: Server; info: BackupServerInfo; servers: Server[]; canAct: boolean
  initialSec?: string | null // из ссылки алерта или с главной: ?backupsrv=id&sec=cleanup
  onChanged: () => Promise<void>; onMoveStorage: () => void; onClose: () => void; underlay: boolean
}) {
  const titleId = useId()
  const { t } = useI18n()
  const { isAdmin } = useAuth()
  const [q, setQ] = useState('')
  const [sort, setSort] = useState<'problems' | 'name' | 'size' | 'age' | 'snapshots' | 'growth'>('problems')
  const [active, setActive] = useState<string>(() => (BSRV_SEC_IDS.has(initialSec ?? '') ? initialSec! : 'overview'))
  const layoutRef = useRef<HTMLDivElement>(null)
  const go = (id: string) => {
    setActive(id)
    setQ('')
    const el = layoutRef.current
    if (el && el.getBoundingClientRect().top < 0) el.scrollIntoView({ block: 'start' })
  }
  // клиенты без агента в панели: сломанный бэкап панель видит только по ритму бэкапов
  const unmon = new Set(s.bsrv_unmonitored ?? [])
  const [onlyUnmon, setOnlyUnmon] = useState(false)
  // выбранный в разделе "Репозитории", пусто - первый в списке
  const [sel, setSel] = useState('')
  // Кто раздувает сервер: обычный прирост за прогон у клиента, чей репозиторий здесь. Репозиторий
  // назван по клиенту (так его заводит helper), поэтому сопоставляем по имени.
  const growthOf = new Map<string, number>()
  for (const c of servers) {
    const runs = backupRuns(c)
    if (!runs.length) continue
    const g = usualGrowth(runs)
    for (const n of [c.hostname, c.name]) if (n) growthOf.set(n, g)
  }
  const ctx = repoCtx(s)
  const dataDir = info.data_dir || DEFAULT_BSRV_STORAGE
  const muted = ctx.muted
  const every = info.repos ?? []
  // архив отдельным разделом: в общем списке он выглядел бы заброшкой среди живых
  const all = every.filter((r) => !ctx.archived.has(r.name))
  const archivedRepos = every.filter((r) => ctx.archived.has(r.name)).sort((a, b) => a.name.localeCompare(b.name))
  const archivedBytes = archivedRepos.reduce((a, r) => a + (r.size_bytes || 0), 0)
  const bad = all.filter((r) => repoBad(r, ctx)).length
  const ql = q.trim().toLowerCase()
  const rank = (r: RepoStat) => (repoBad(r, ctx) ? 0 : muted.has(r.name) ? 2 : 1)
  const rcmp: Record<string, (a: RepoStat, b: RepoStat) => number> = {
    problems: (a, b) => rank(a) - rank(b) || a.name.localeCompare(b.name),
    name: (a, b) => a.name.localeCompare(b.name),
    size: (a, b) => (b.size_bytes ?? 0) - (a.size_bytes ?? 0) || a.name.localeCompare(b.name),
    age: (a, b) => (a.last_activity || Infinity) - (b.last_activity || Infinity) || a.name.localeCompare(b.name),
    snapshots: (a, b) => b.snapshots - a.snapshots || a.name.localeCompare(b.name),
    growth: (a, b) => (growthOf.get(b.name) ?? -1) - (growthOf.get(a.name) ?? -1) || a.name.localeCompare(b.name),
  }
  const growers = all
    .map((r) => ({ name: r.name, g: growthOf.get(r.name) ?? 0 }))
    .filter((x) => x.g > 0)
    .sort((a, b) => b.g - a.g)
  const growTotal = growers.reduce((a, x) => a + x.g, 0)
  const ext = bsrvExtra(s)
  const statsReady = !!info.helper_version || !!ext || info.repos !== undefined
  const canMoveStorage = canAct && statsReady && !every.length && info.data_dir === DEFAULT_BSRV_STORAGE
  const chooseStorage = canMoveStorage && (
    <div className="backup-manage-actions">
      <button className="ghost" onClick={onMoveStorage}>{t('Выбрать другой раздел')}</button>
    </div>
  )
  // вкладка "Чистка": пункты с причинами и шагами считает бэкенд (app/bsrv_cleanup.py)
  const cl = s.bsrv_cleanup ?? null
  // репозитории, где старье не уходит, кроме тех, что уже в плашке старого скрипта: там та же беда
  // (скрипт не запущен) с теми же шагами, второй строкой они только путали
  const rotRows = (cl?.rotation ?? []).filter((x) =>
    !(x.cause === 'legacy_off' && cl?.legacy?.repos.some((r) => r.name === x.repo)))
  const repos = all
    .filter((r) => !ql || r.name.toLowerCase().includes(ql))
    .filter((r) => !onlyUnmon || unmon.has(r.name))
    .slice()
    .sort(rcmp[sort])
  const repoGroups = ([
    ['bad', t('Требуют внимания')], ['warn', t('Обратить внимание')], ['ok', t('В порядке')], ['mute', t('Приглушены')],
  ] as [RepoTone, string][])
    .map(([tone, cap]) => ({ tone, cap, list: repos.filter((r) => repoTone(s, r, ctx) === tone) }))
    .filter((g) => g.list.length > 0)
  // выбранный пропал из списка (фильтр, ушел в архив) - первый, то есть самый проблемный
  const selRepo = repoGroups.flatMap((g) => g.list).find((r) => r.name === sel) ?? repoGroups[0]?.list[0]
  const pct = diskPct(info)
  const free = diskFree(info)
  const srvOld = !!info.version && verLt(info.version, RESTSRV_TARGET)
  const tlsPort = info.tls_port || 64101
  const backupPort = info.tls_front ? tlsPort : info.port
  const backupIp = s.display_external_ip || s.external_ip || s.local_ip || s.agent_ip
  const now = Date.now() / 1000
  // недельная проверка целостности за две недели: сколько прошло из тех, что вообще проверялись.
  // check_ok -1 - проверки еще не было: helper заранее ставит дату первой, и такой репозиторий
  // выглядел бы проваленным ("1 из 4")
  const checked = Object.entries(ext?.repos ?? {}).filter(([n, x]) =>
    !ctx.archived.has(n) && (x.check_ok ?? -1) >= 0 && !!x.check_ts && now - x.check_ts < 14 * 86400)
  const checkedOk = checked.filter(([, x]) => x.check_ok === 1).length
  // заглушено насовсем или снузом - как у плитки раздела (backupProblems)
  const smuted = srvMutesNow(s)
  const audit = (s.backup_audit ?? []).filter((x) => !x.muted)
  const repoProbs = bsrvRepoProblems(s)
  const pruneNames = repoProbs.filter((p) => p.kind === 'prune' && !p.off).map((p) => p.repo).sort()
  const pruneOff = repoProbs.filter((p) => p.kind === 'prune' && p.off).map((p) => p.repo).sort()
  const rot = s.bsrv_rotation ?? []
  // клиенты, чей бэкап идет сюда по http (бэкенд: backup_https.bs_id - этот сервер)
  const httpClients = servers.filter((c) => c.backup_https?.bs_id === s.id).sort((a, b) => a.name.localeCompare(b.name))
  const httpOpen = httpClients.filter((c) => !c.backup_target?.muted)

  const shown: Record<string, boolean> = {
    overview: true,
    repos: true,
    copies: isAdmin || Object.keys(s.backup_mirror ?? {}).length > 0,
    mirror: isMirror(s) || (isAdmin && canMakeMirror(s)),
    archive: archivedRepos.length > 0,
    cleanup: all.length > 0,
    server: true,
    // открытый раздел не прячем, когда последний клиент перешел на https: на нем итоги перевода
    https: httpClients.length > 0 || active === 'https',
    coverage: (s.backup_audit?.length ?? 0) > 0,
  }
  const secs = BSRV_SECTIONS.filter((x) => shown[x.id])
  const cur = secs.find((x) => x.id === active) ?? secs[0]
  useUrlParam('sec', cur.id === 'overview' ? null : cur.id)

  // Замечания по разделам - те же, что в "Что сломано" на главной: rest-server остановлен,
  // висячие локи, опоздавшие и битые репозитории, неработающая чистка, невычищаемые снапшоты,
  // проверка целостности с бэкенда. Старый restic, пустая статистика и отдельный дамп для базы -
  // советы из "Требует действий"
  const items: Record<string, SecItem[]> = {}
  const add = (sec: string, x: SecItem) => (items[sec] ??= []).push(x)
  if (s.online) {
    if (!info.running) add('server', { level: 2, text: t('rest-server остановлен') })
    // беды репозиториев - те же, по которым список ставит их в "Требуют внимания"
    const locked = repoProbs.filter((p) => p.kind === 'lock' && !p.off)
    if (locked.length)
      add('repos', {
        level: 2,
        count: locked.length,
        since: new Date(Math.min(...locked.map((p) => p.since ?? now)) * 1000).toISOString(),
        text: t('залочен больше суток, чистка не идет: {list}', {
          list: locked.map((p) => `${p.repo} (${Math.floor((now - (p.since ?? now)) / 86400)} ${t('дн.')})`).join(', '),
        }),
      })
    const badNames = repoProbs.filter((p) => p.kind === 'repo' && !p.off).map((p) => p.repo).sort()
    if (badNames.length)
      add('repos', {
        level: 2,
        count: badNames.length,
        since: s.alert_since?.backup_repo,
        text: t('репозиториев с проблемой: {n} ({list})', { n: badNames.length, list: shortList(badNames, t, 3) }),
      })
    for (const i of srvIssues(s, t).filter((x) => x.section === 'backups' && x.srv))
      add(BSRV_SEC_IDS.has(i.sec ?? '') ? i.sec! : 'repos', { level: i.tone === 't-down' ? 2 : 1, text: i.text, since: i.since })
    if (pruneNames.length)
      add('cleanup', { level: 2, count: pruneNames.length, text: t('чистка не работает: {list}', { list: shortList(pruneNames, t, 3) }) })
    // по строке на то, что делать: перевести на чистку панели, удалить старые группы и т.п.
    if (rot.length && !smuted.has('backup_rotation'))
      for (const x of rotationLines(s, t)) add('cleanup', { level: 1, count: x.n, text: x.text })
    // чистку выключили, а бэкапы идут; чистка идет, хотя ее выключали в crontab (helper 0.34)
    for (const x of offLines(s, t)) add('cleanup', { level: 1, count: x.n, text: x.text })
    if (s.bsrv_restic_old)
      add('server', { level: 1, text: t('на сервере бэкапов старый restic {v} - обновите', { v: s.bsrv_restic_old }) })
    if (!statsReady)
      add('repos', { level: 1, text: t('Панель пока не получила статистику репозиториев.') })
    const dbs = audit.filter((x) => x.kind === 'db')
    if (dbs.length && !s.db_dumps_ok)
      add('coverage', {
        level: 1,
        count: dbs.length,
        text: t('{db} - нужен отдельный дамп', { db: shortList(dbAuditNames(dbs), t, 3) }),
      })
  }
  const ok: Record<string, string> = {
    repos: all.length ? t('репозиториев: {n}, все в порядке', { n: all.length })
      : statsReady && !every.length ? t('Репозиториев пока нет.') : '',
    copies: t('Настроено репозиториев: {n}', { n: Object.keys(s.backup_mirror ?? {}).length }),
    archive: t('репозиториев: {n}, {sz}', { n: archivedRepos.length, sz: fmtBytes(archivedBytes) }),
    cleanup: ext ? t('чистка и проверка идут у всех') : t('нет данных'),
    server: subOf(
      info.version && `rest-server ${info.version}`,
      info.tls_front ? 'HTTPS' : 'HTTP',
      info.running ? t('запущен') : t('остановлен'),
    ),
    coverage: coverageLine(audit, !!s.db_dumps_ok, t),
    https: t('все клиенты по https'),
  }
  const mode = quietMode(s)
  const hushed = hushItems(items, mode)
  const infoSec: Record<string, SecInfo> = {}
  for (const { id } of BSRV_SECTIONS) infoSec[id] = secInfoOf(items[id] ?? [], ok[id] ?? '', t)
  infoSec.copies.idle = true
  if (!infoSec.mirror.level) infoSec.mirror.idle = true
  // не проблема, но и не "все в порядке": старый rest-server, трафик без HTTPS
  const soft = (id: string, line: string) => {
    if (mode === 'critical') hushed.push({ sec: id, text: line, dev: mode })
    else if (!infoSec[id].level) infoSec[id] = { ...infoSec[id], level: 1, line }
  }
  if (httpOpen.length) soft('https', t('по http: {list}', { list: shortList(httpOpen.map((c) => c.name), t, 3) }))
  if (srvOld) soft('server', t('rest-server {v}, есть {t}', { v: info.version ?? '', t: RESTSRV_TARGET }))
  else if (!info.tls_front) soft('server', t('клиенты ходят по HTTP, без TLS'))
  const gaps = audit.filter((x) => x.gap)
  if (gaps.length) soft('coverage', t('не бэкапится: {list}', { list: shortList(gaps.map((x) => x.subject), t, 3) }))
  if (!ext && !infoSec.cleanup.level) infoSec.cleanup.idle = true
  if (s.online) {
    const lockedAll = repoProbs.filter((p) => p.kind === 'lock' && p.off)
    const repoOff = repoProbs.filter((p) => p.kind === 'repo' && p.off).map((p) => p.repo).sort()
    markMuted(infoSec, [
      ...hushed,
      ...srvMuted(s, t).filter((i) => i.section === 'backups' && i.srv)
        .map((i) => ({ sec: BSRV_SEC_IDS.has(i.sec ?? '') ? i.sec! : 'repos', text: i.text, dev: i.dev })),
      ...(lockedAll.length
        ? [{ sec: 'repos', text: t('залочен больше суток: {list}', { list: shortList(lockedAll.map((p) => p.repo), t, 3) }) }] : []),
      ...(repoOff.length
        ? [{ sec: 'repos', text: t('репозиториев с проблемой: {n} ({list})', { n: repoOff.length, list: shortList(repoOff, t, 3) }) }] : []),
      ...(pruneOff.length
        ? [{ sec: 'cleanup', text: t('чистка не работает: {list}', { list: shortList(pruneOff, t, 3) }) }] : []),
      ...(rot.length && smuted.has('backup_rotation')
        ? rotationLines(s, t).map((x) => ({ sec: 'cleanup', text: x.text })) : []),
    ], t)
  }

  const rows: OvRow[] = BSRV_SECTIONS.flatMap(({ id, label }) =>
    (items[id] ?? []).map((x) => ({
      tone: x.level >= 2 ? ('t-down' as const) : ('t-degraded' as const),
      text: x.text,
      since: x.since,
      act: shown[id] ? { label: t(label), onClick: () => go(id) } : undefined,
    })),
  ).sort((a, b) => Number(b.tone === 't-down') - Number(a.tone === 't-down'))
  const tileLabel = (sec: string, label: string) =>
    infoSec[sec].fresh ? <>{label} <FreshChip since={infoSec[sec].fresh!} /></> : label
  const row = (k: string, v: ReactNode) => (
    <div className="kv-row">
      <span className="kv-k muted small">{k}</span>
      <span className="kv-v mono small">{v}</span>
    </div>
  )

  return createPortal(
    <div className="modal-backdrop" inert={underlay}>
      <div role="dialog" aria-labelledby={titleId} aria-modal="true" className="card detail detail-server hs-modal" onClick={(e) => e.stopPropagation()}>
        <div className="detail-head">
          <div className="detail-title">
            <span className={`sdot ${s.online ? 'sdot-up' : 'sdot-down'}`} />
            <OsIcon os={s.os} size={18} />
            <CountryFlag code={s.country} />
            <h3 id={titleId}>{s.name}</h3>
            {s.group_name && <span className="type-chip group-chip">{s.group_name}</span>}
          </div>
          <div className="detail-head-actions">
            <button className="ghost icon-btn" onClick={onClose} title={t('Закрыть')} aria-label={t('Закрыть')}>
              ✕
            </button>
          </div>
        </div>
        <div className="srv-meta srv-meta-line">
          <span className="srv-meta-item">
            <span className="srv-meta-k">rest-server</span>{' '}
            <span className={!info.running ? 't-down' : srvOld ? 't-degraded' : undefined}>{info.version || '—'}</span>
          </span>
          <span className="srv-meta-item">
            <span className={info.tls_front ? 't-up' : undefined}>{info.tls_front ? 'HTTPS' : 'HTTP'}</span>
            {(backupIp || !!backupPort) && (
              <span className="mono">
                {backupIp && backupPort && backupIp.includes(':') ? `[${backupIp}]` : backupIp}
                {backupPort ? `:${backupPort}` : ''}
              </span>
            )}
          </span>
          {ext?.restic && (
            <span className="srv-meta-item">
              <span className="srv-meta-k">restic</span>{' '}
              <span className={s.bsrv_restic_old ? 't-degraded' : undefined}>{ext.restic}</span>
            </span>
          )}
          {info.data_dir && (
            <span className="srv-meta-item"><span className="srv-meta-k">{t('данные')}</span> <span className="mono">{info.data_dir}</span></span>
          )}
          <span className="srv-meta-item">
            <span className="srv-meta-k">{t('обновлено')}</span> {fmtRel(s.last_seen)}
          </span>
        </div>
        <div className="srv-layout" ref={layoutRef}>
          <CardNav secs={secs} active={cur.id} info={infoSec} onGo={go} />
          <div className="srv-main">
            <div className="srv-main-head">
              <h4>{t(cur.label)}</h4>
              {cur.id === 'repos' && all.length > 0 && (
                <div className="modal-toolbar srv-head-tools">
                  {all.length > 5 && (
                    <input className="checks-search modal-search" placeholder={t('Фильтр: имя репозитория…')}
                      value={q} onChange={(e) => setQ(e.target.value)} />
                  )}
                  <select className="modal-sort" value={sort} onChange={(e) => setSort(e.target.value as typeof sort)}>
                    <option value="problems">{t('сорт: проблемные')}</option>
                    <option value="name">{t('сорт: имя')}</option>
                    <option value="size">{t('сорт: размер')}</option>
                    <option value="age">{t('сорт: старые')}</option>
                    <option value="snapshots">{t('сорт: снапшоты')}</option>
                    {growers.length > 0 && <option value="growth">{t('сорт: прирост')}</option>}
                  </select>
                  {unmon.size > 0 && (
                    <button className={`type-chip ${onlyUnmon ? 'on' : ''}`} onClick={() => setOnlyUnmon(!onlyUnmon)}
                      title={t('Клиенты этих репозиториев не подключены к панели. Сломанный бэкап панель видит только по ритму: опоздавший бэкап через интервал и еще четверть его, ежедневный через 30 часов. Агент на ноде сказал бы сразу, как бэкап упал.')}>
                      {t('без агента в панели: {n}', { n: unmon.size })}
                    </button>
                  )}
                </div>
              )}
            </div>

            {cur.id === 'overview' && (
              <div className="srv-sec">
                <OvRows rows={rows} />
                <div className="net-tiles srv-tiles">
                  {/* Место на томе с репозиториями - первой плиткой: кончившееся место останавливает
                      бэкапы всего парка разом. Меряем df ПО КАТАЛОГУ ДАННЫХ (root-helper), а не общий
                      диск ноды: репозитории обычно на отдельном томе. На helper старше 0.18 данных нет. */}
                  {pct != null && (
                    <button className="srv-tile-btn" onClick={() => go('server')} title={t('к разделу')}>
                      <NetTile
                        label={t('Место на диске')}
                        value={`${pct}%`}
                        sub={t('свободно {f} из {tt}', { f: fmtBytes(free), tt: fmtBytes(info.disk_total) })}
                        tone={backupDiskTone(info.disk_total ?? 0, free)}
                        title={info.data_dir || undefined}
                      />
                    </button>
                  )}
                  <button className="srv-tile-btn" onClick={() => go('repos')} title={t('к разделу')}>
                    <NetTile
                      label={tileLabel('repos', t('Репозитории'))}
                      value={String(all.length)}
                      sub={subOf(
                        bad > 0 && t('проблемных: {b}', { b: bad }),
                        archivedRepos.length > 0 && t('в архиве: {n}', { n: archivedRepos.length }),
                      ) || (all.length ? t('все ок') : undefined)}
                      tone={bad ? 'bad' : all.length ? 'ok' : undefined}
                    />
                  </button>
                  {checked.length > 0 && (
                    <button className="srv-tile-btn" onClick={() => go('repos')} title={t('к разделу')}>
                      <NetTile
                        label={t('Проверка целостности')}
                        value={String(checkedOk)}
                        unit={t('из {n}', { n: checked.length })}
                        sub={t('за 14 дней')}
                        tone={ctx.checks.size ? 'bad' : 'ok'}
                      />
                    </button>
                  )}
                  {growers.length > 0 && (
                    <button className="srv-tile-btn" onClick={() => { go('repos'); setSort('growth') }} title={t('к разделу')}>
                      <NetTile
                        label={t('Прирост за прогон')}
                        value={`+${fmtBytes(growTotal)}`}
                        sub={t('больше всех {name}: {s}', { name: growers[0].name, s: fmtBytes(growers[0].g) })}
                      />
                    </button>
                  )}
                </div>
                <OvAreas
                  cap={t('Сервер по областям')}
                  items={BSRV_SECTIONS.filter((x) => x.id !== 'overview' && shown[x.id]).map((x) => ({ id: x.id, label: x.label, info: infoSec[x.id] }))}
                  onGo={go}
                />
              </div>
            )}

            <RepoMirrorSelection active={cur.id === 'copies'} server={s} repos={every}
              servers={servers} canAct={isAdmin} onChanged={onChanged} />

            {cur.id === 'mirror' && (
              <MirrorPanel server={s} servers={servers} canAct={isAdmin} onChanged={onChanged} />
            )}

            {cur.id === 'repos' && (
              <div className="srv-sec">
                {growers.length > 0 && (
                  <div className="muted small">
                    {t('За прогон клиенты добавляют около {s}: {top}', {
                      s: fmtBytes(growTotal),
                      top: growers.slice(0, 4).map((x) => `${x.name} ${fmtBytes(x.g)}`).join(', '),
                    })}
                  </div>
                )}
                {!every.length ? (
                  statsReady ? <>
                    <div className="srv-empty">{t('Репозиториев пока нет.')}</div>
                    {chooseStorage}
                  </> : s.last_report?.setup_versions?.['backupserver-setup'] ? (
                    <div className="srv-empty">
                      {t('Helper установлен. Панель пока не получила статистику репозиториев.')}
                      <div className="backup-manage-actions">
                        <button className="ghost" onClick={onChanged}>{t('Проверить снова')}</button>
                      </div>
                    </div>
                  ) : <EnableServerStats />
                ) : repos.length === 0 ? (
                  <div className="srv-empty">{t('Ничего не найдено.')}</div>
                ) : (
                  // список слева по группам, как меню сервера, справа выбранный целиком; на
                  // телефоне вместо списка выпадашка
                  <div className="bsrv-md">
                    <div className="bsrv-md-list">
                      {repoGroups.map((g) => (
                        <Fragment key={g.tone}>
                          <div className={`bsrv-md-cap bsrv-md-cap-${g.tone}`}>{g.cap} <span>{g.list.length}</span></div>
                          {g.list.map((r) => (
                            <button key={r.name} className={`bsrv-md-it${r.name === selRepo?.name ? ' on' : ''}`} onClick={() => setSel(r.name)}>
                              <span className={`lk-dot${TONE_DOT[g.tone]}`} />
                              <span className="bsrv-md-nm mono">{r.name}</span>
                              <span className={`bsrv-md-r${g.tone === 'bad' ? ' t-down' : g.tone === 'warn' ? ' t-degraded' : ''}`}>
                                {repoShort(s, r, ctx, t)}
                              </span>
                            </button>
                          ))}
                        </Fragment>
                      ))}
                    </div>
                    <div className="bsrv-md-body">
                      <select className="modal-sort bsrv-md-sel" value={selRepo?.name ?? ''} onChange={(e) => setSel(e.target.value)}>
                        {repoGroups.map((g) => (
                          <optgroup key={g.tone} label={g.cap}>
                            {g.list.map((r) => <option key={r.name} value={r.name}>{r.name}</option>)}
                          </optgroup>
                        ))}
                      </select>
                      {selRepo && (
                        <RepoDetail key={selRepo.name} server={s} r={selRepo} ctx={ctx} canAct={canAct} onChanged={onChanged} servers={servers}
                          growth={growthOf.get(selRepo.name)} unmonitored={unmon.has(selRepo.name)}
                          dataDir={dataDir} onGo={go} />
                      )}
                    </div>
                  </div>
                )}
                <div className="net-foot">
                  {t('Читается на сервере без паролей: config, снапшоты, размер, свежесть, лок, политика хранения. Опоздавшие и битые алертят. То, что хранится как есть (сервера больше нет, разовый бэкап, проект заморожен), уберите в архив, временное приглушите.')}
                </div>
              </div>
            )}

            {cur.id === 'archive' && (
              <div className="srv-sec">
                <div className="muted small">
                  {t('Архив: {n} ({sz})', { n: archivedRepos.length, sz: fmtBytes(archivedBytes) })}
                  {' · '}{t('хранятся как есть, без алертов; проверка целостности идет')}
                </div>
                <div className="loc-results docker-clist">
                  {archivedRepos.map((r) => (
                    <ArchivedRow key={r.name} server={s} r={r} entry={(s.backup_repo_archive ?? {})[r.name]}
                      canAct={canAct} onChanged={onChanged} />
                  ))}
                </div>
              </div>
            )}

            {cur.id === 'cleanup' && (
              <div className="srv-sec">
                {/* У каждого пункта короткая шапка, что не так, список и "как исправить" с командами
                    под этот сервер (FixSteps). Старый скрипт - только с живыми репозиториями: архив
                    чистить не нужно, он идет числом */}
                {cl?.legacy && (
                  <LegacyPlaque leg={cl.legacy} when={cronTime(cl.legacy.schedule)}
                    last={cl.legacy.log_ts ? fmtAgo(cl.legacy.log_ts) : ''} />
                )}
                {cl?.dead && <DeadBlocks dead={cl.dead} />}
                {/* где не работает чистка - один список с причинами; в списке репозиториев
                    причина строкой под самим репозиторием */}
                {pruneNames.length > 0 && (
                  <div className="loc-results docker-clist">
                    {pruneNames.map((n) => (
                      <div key={n} className="loc-res docker-row repo-row repo-row-col t-down">
                        <div className="repo-row-main">
                          <span className="lk-dot lk-dot-bad" />
                          <div className="docker-c-main">
                            <div className="docker-c-name mono">{n}</div>
                            <div className="docker-c-img small t-down">{ctx.prune[n]}</div>
                          </div>
                        </div>
                        <RowFix steps={cl?.prune.find((x) => x.repo === n)?.fix ?? []} />
                      </div>
                    ))}
                  </div>
                )}
                {/* один репозиторий - одна строка со всеми причинами, под ней что сделать и шаги;
                    у старой группы - склеить с прежним именем, в архив, удалить */}
                {rotRows.length > 0 && (
                  <div className="loc-results docker-clist">
                    {rotRows.map((x) => (
                      <div key={x.repo} className="loc-res docker-row repo-row repo-row-col t-degraded">
                        <div className="repo-row-main">
                          <span className="lk-dot lk-dot-warn" />
                          <div className="docker-c-main">
                            <div className="docker-c-name mono">{x.repo}</div>
                            <div className="docker-c-img small repo-rot-why">
                              {x.reasons.length ? `${t('старые снапшоты не вычищаются')}: ${x.reasons.join(', ')}` : t('старые снапшоты не вычищаются')}
                            </div>
                            <div className="muted small">{rotationAction(x.cause, t)}</div>
                          </div>
                        </div>
                        <RowFix steps={x.fix} />
                        <RepoGroups server={s} repo={x.repo} ext={ext} canAct={canAct} onChanged={onChanged} />
                      </div>
                    ))}
                  </div>
                )}
                {/* чистка выключена вручную: спокойно, если чистить нечего (архив, бэкапов нет),
                    пунктом с шагами включить, если бэкапы идут */}
                <OffRows off={cl?.off ?? []} hand={cl?.hand ?? []} fmtAgo={fmtAgo} />
                {!pruneNames.length && !rotRows.length && !cl?.legacy && !cl?.dead && !cl?.off?.length && !cl?.hand?.length && (
                  <div className="srv-empty">{ok.cleanup}</div>
                )}
                {canAct && <BulkCleanup server={s} all={all} muted={muted} dataDir={dataDir} />}
              </div>
            )}

            {cur.id === 'server' && (
              <div className="srv-sec">
                {!info.running && <div className="net-prob">{t('rest-server остановлен')}</div>}
                <div className="kv-list">
                  {row('rest-server', (
                    <span className="restic-row">
                      {info.version || '—'} · {info.running ? t('запущен') : t('остановлен')}
                      {srvOld && <span className="t-degraded"> · {t('есть {v}', { v: RESTSRV_TARGET })}</span>}
                    </span>
                  ))}
                  {row(t('Протокол'), <>
                    {info.tls_front && `HTTPS · ${t('порт {p}', { p: tlsPort })}`}
                    {(!info.tls_front || !!info.port) && (
                      <>{info.tls_front && <br />}HTTP · {info.port ? t('порт {p}', { p: info.port }) : t('без TLS')}</>
                    )}
                  </>)}
                  {ext?.restic && row('restic', `${ext.restic} · ${t('для чистки и проверки')}`)}
                  {info.data_dir && row(t('данные'), info.data_dir)}
                  {pct != null && row(t('Место на диске'), `${pct}% · ${t('свободно {f} из {tt}', { f: fmtBytes(free), tt: fmtBytes(info.disk_total) })}`)}
                </div>
                {chooseStorage}
                {canAct && srvOld && (verLt(String(s.last_report?.setup_versions?.['backupserver-setup'] ?? ''), RESTSRV_UPDATE_HELPER)
                  ? <div className="net-note">{t('Для обновления rest-server нужен backupserver-setup {v} или новее.', { v: RESTSRV_UPDATE_HELPER })}</div>
                  : <RestServerUpdate server={s} info={info} onChanged={onChanged} />)}
                {!info.tls_front && (
                  <div className="net-note">
                    {t('трафик по HTTP без TLS. Данные шифрует restic на клиенте, но логин/пароль и метаданные идут открыто. Можно включить HTTPS (self-signed) кнопкой ниже.')}
                  </div>
                )}
                {canAct && !info.tls_front && <EnableTls server={s} onChanged={onChanged} />}
                {s.bsrv_restic_old && <ServerResticOld ver={s.bsrv_restic_old} target={ext?.restic_target || ''} />}
              </div>
            )}

            {cur.id === 'https' && <BsrvHttps server={s} clients={httpClients} canAct={canAct} onChanged={onChanged} />}
            {cur.id === 'coverage' && <CoverageAudit server={s} canManage={canAct} onChanged={onChanged} bare />}
          </div>
        </div>
      </div>
    </div>,
    document.body,
  )
}

// Массовая зачистка: на серверах, живущих годами, «устарел» копится десятками — разбирать
// их по одной кнопке никто не станет. Отбор ТОЛЬКО по явному признаку (приглушён вручную
// или давно не обновлялся), здоровые репозитории под него не попадают ни при каких настройках.
function BulkCleanup({ server, all, muted, dataDir }: {
  server: Server; all: RepoStat[]; muted: Set<string>; dataDir: string
}) {
  const { t } = useI18n()
  const [open, setOpen] = useState(false)
  const [mode, setMode] = useState<'stale' | 'muted'>('stale')
  const [days, setDays] = useState(365)
  const now = Date.now() / 1000
  const picked = all.filter((r) => {
    if (mode === 'muted') return muted.has(r.name)
    // «давно не обновлялся» — только по факту последнего бэкапа, а не по «выглядит плохо»
    const age = r.last_activity ? (now - r.last_activity) / 86400 : Infinity
    return age >= days
  })
  const safe = picked.filter((r) => safeRepoName(r.name))
  const skipped = picked.length - safe.length
  const script = bulkCleanupScript(safe, dataDir, server.name)
  const totalBytes = safe.reduce((a, r) => a + (r.size_bytes || 0), 0)
  if (all.length < 5) return null  // на паре репозиториев массовость смысла не имеет
  return (
    <div className="repo-cleanup bulk-cleanup">
      <button className="ghost repo-cleanup-toggle" onClick={() => setOpen(!open)}>
        {open ? t('скрыть') : t('🧹 массовая зачистка')}
      </button>
      {open && (
        <>
          <div className="bulk-row">
            <select className="modal-sort" value={mode} onChange={(e) => setMode(e.target.value as typeof mode)}>
              <option value="stale">{t('не обновлялись дольше')}</option>
              <option value="muted">{t('приглушённые вручную')}</option>
            </select>
            {mode === 'stale' && (
              <>
                <input className="field-inp bulk-days" type="number" min={30} value={days}
                  onChange={(e) => setDays(Math.max(30, Number(e.target.value) || 365))} />
                <span className="muted small">{t('дней')}</span>
              </>
            )}
          </div>
          {picked.length === 0 ? (
            <div className="muted small">{t('Под условие никто не попал.')}</div>
          ) : (
            <>
              {script && <div className="form-error small">
                ⚠️ {t('Попадает под удаление: {n} шт., {sz}. Восстановить будет нечем.', {
                  n: safe.length, sz: fmtBytes(totalBytes),
                })}
              </div>}
              {skipped > 0 && (
                <div className="form-error small">
                  {t('Пропущено с подозрительными именами: {n} — удалите вручную, разобравшись.', { n: skipped })}
                </div>
              )}
              {!safeBackupDataDir(dataDir) && <UnknownBackupDataDir />}
              {script && <>
                <FixCmd cmd={script} />
                <div className="muted small">
                  {t('Скрипт спросит подтверждение числом. Панель ничего не удаляет — это защита на случай её взлома.')}
                </div>
              </>}
            </>
          )}
        </>
      )}
    </div>
  )
}

function BackupServerRow({ server: s, info, onOpen }: { server: Server; info?: BackupServerInfo; onOpen: () => void }) {
  const { t } = useI18n()
  const ctx = repoCtx(s)
  const repos = (info?.repos ?? []).filter((r) => !ctx.archived.has(r.name))
  const archivedN = (info?.repos ?? []).length - repos.length
  const bad = repos.filter((r) => repoBad(r, ctx)).length
  const pct = info ? diskPct(info) : null
  const diskTone = info ? backupDiskTone(info.disk_total ?? 0, diskFree(info)) : null
  const mirror = isMirror(s)
  // и покрытие тоже: бэкап-сервер в списке клиентов не рендерится, так что его
  // заглушённые пункты покрытия иначе оказались бы только в сводке
  const repoMutes = collectMutes(s, t, ['repo', 'audit'])
  return (
    <button className="loc-res loc-res-btn hs-host" onClick={onOpen}>
      <span className={`lk-dot ${s.online ? 'lk-dot-ok' : 'lk-dot-bad'}`} title={s.online ? t('на связи') : t('не на связи')} />
      <div className="hs-host-main">
        <div className="hs-host-name">
          <OsIcon os={s.os} />
          <CountryFlag code={s.country} />
          {s.name}
          {s.group_name && <span className="type-chip group-chip">{s.group_name}</span>}
          {info && <span className="type-chip">rest-server {info.version || '—'}</span>}
          {mirror && <span className="type-chip">{t('резервный')}</span>}
          {repoMutes.length > 0 && <MuteChip items={repoMutes} t={t} />}
          {info && !info.running && <span className="type-chip off">{t('остановлен')}</span>}
          {!!info?.version && verLt(info.version, RESTSRV_TARGET) && (
            <span className="type-chip upd" title={t('доступно обновление до {v}', { v: RESTSRV_TARGET })}>
              ⬆ {RESTSRV_TARGET}
            </span>
          )}
        </div>
        {info && (
          <div className="mono muted small">
            {t('репозиториев: {n}', { n: repos.length })}
            {bad > 0 ? ` · ${t('проблемных: {b}', { b: bad })}` : ''}
            {archivedN > 0 ? ` · ${t('в архиве: {n}', { n: archivedN })}` : ''}
            {pct != null && (
              <>
                {' · '}
                <span className={diskTone === 'bad' ? 't-down' : diskTone === 'warn' ? 't-degraded' : ''}>{t('диск занят на {p}%', { p: pct })}</span>
              </>
            )}
          </div>
        )}
        {mirror && <MirrorRowStatus server={s} />}
      </div>
      {info && (
        <div className="hs-host-count mono">
          <span className={bad > 0 ? 't-down' : 't-up'}>
            {bad > 0 ? `${bad} ⚠` : `${repos.length}`}
          </span>
        </div>
      )}
    </button>
  )
}

// строка сервера без настроенного бэкапа: кнопка «Настроить бэкап» + чекбокс «не требуется»
// Нода без бэкапа (или с галкой «не требуется») окна бэкапа не имеет, но находки аудита и свои
// бэкапы у неё есть - показываем их в окне того же вида, что окно бэкапа ноды: широкое, меню
// разделов слева. Раздел один - меню не нужно, одна широкая колонка
const NODE_COV_SECTIONS: SecDef[] = [
  { id: 'coverage', label: 'Покрытие', group: '' },
  { id: 'own', label: 'Свои бэкапы', group: '' },
]

function NodeCoverageModal({ server: s, canManage, initialSec, onChanged, onClose }: {
  server: Server; canManage: boolean; initialSec?: string | null; onChanged: () => void; onClose: () => void
}) {
  const titleId = useId()
  const { t } = useI18n()
  const [active, setActive] = useState<string>(initialSec ?? '')
  const layoutRef = useRef<HTMLDivElement>(null)
  const go = (id: string) => {
    setActive(id)
    const el = layoutRef.current
    if (el && el.getBoundingClientRect().top < 0) el.scrollIntoView({ block: 'start' })
  }
  const audit = (s.backup_audit ?? []).filter((x) => !x.muted)
  const own = s.custom_backups ?? []
  const ownBad = ownBackupProblems(s)
  const shown: Record<string, boolean> = { coverage: (s.backup_audit?.length ?? 0) > 0, own: own.length > 0 }
  const secs = NODE_COV_SECTIONS.filter((x) => shown[x.id])
  const cur = secs.find((x) => x.id === active) ?? secs[0]

  // числа в меню - как в окне бэкапа ноды: что не бэкапится и какой свой бэкап не отрабатывает
  const items: Record<string, SecItem[]> = {}
  const gaps = audit.filter((x) => x.gap)
  if (gaps.length)
    items.coverage = [{ level: 1, count: gaps.length, text: t('не бэкапится: {list}', { list: shortList(gaps.map((x) => x.subject), t, 3) }) }]
  if (ownBad.length)
    items.own = [{
      level: ownBad.some((j) => j.status === 'failed') ? 2 : 1,
      count: ownBad.length,
      text: t('свой бэкап не отрабатывает: {jobs}', { jobs: ownBad.map((j) => `${j.name} (${j.problem})`).join(', ') }),
    }]
  const info: Record<string, SecInfo> = {}
  for (const { id } of NODE_COV_SECTIONS) info[id] = secInfoOf(items[id] ?? [], '', t)
  const side: Record<string, string> = { own: String(own.filter((j) => !j.ignored).length) }

  const body = cur && (
    <>
      <div className="srv-main-head">
        <h4>{t(cur.label)}</h4>
      </div>
      {cur.id === 'coverage' && <CoverageAudit server={s} canManage={canManage} onChanged={onChanged} bare />}
      {cur.id === 'own' && <OwnBackups server={s} canManage={canManage} onChanged={onChanged} bare />}
    </>
  )
  return createPortal(
    <div className="modal-backdrop">
      <div role="dialog" aria-labelledby={titleId} aria-modal="true" className="card detail detail-server hs-modal" onClick={(e) => e.stopPropagation()}>
        <div className="detail-head">
          <div className="detail-title">
            <span className={`sdot ${s.online ? 'sdot-up' : 'sdot-down'}`} />
            <OsIcon os={s.os} size={18} />
            <CountryFlag code={s.country} />
            <h3 id={titleId}>{s.name}</h3>
            {s.group_name && <span className="type-chip group-chip">{s.group_name}</span>}
            {s.backup_not_required && <span className="type-chip">{t('бэкап не требуется')}</span>}
          </div>
          <div className="detail-head-actions">
            <button className="ghost icon-btn" onClick={onClose} title={t('Закрыть')} aria-label={t('Закрыть')}>
              ✕
            </button>
          </div>
        </div>
        <div className="srv-meta srv-meta-line">
          <span className="srv-meta-item muted">
            {s.backup_not_required
              ? t('Бэкап на этой ноде помечен как не требующийся, но данные на ней есть')
              : hasOwnFileBackup(s)
                ? t('Панельного бэкапа на ноде нет, но есть свой - за ним панель следит')
                : t('Файловый бэкап на ноде не настроен. Что на ней обнаружено')}
          </span>
          {s.agent_ip && <span className="srv-meta-item mono">{s.agent_ip}</span>}
          <span className="srv-meta-item">
            <span className="srv-meta-k">{t('обновлено')}</span> {fmtRel(s.last_seen)}
          </span>
        </div>
        {secs.length > 1 ? (
          <div className="srv-layout" ref={layoutRef}>
            <CardNav secs={secs} active={cur.id} info={info} side={side} onGo={go} />
            <div className="srv-main">{body}</div>
          </div>
        ) : (
          <div className="srv-main srv-main-solo">
            {body ?? <div className="srv-empty">{t('На ноде ничего не найдено')}</div>}
          </div>
        )}
      </div>
    </div>,
    document.body,
  )
}

function NoBackupRow({ server: s, canAct, onSetup, onDeploy, onCoverage, onChanged, focus }: {
  server: Server; canAct: boolean; onSetup: () => void; onDeploy: () => void
  onCoverage?: () => void; onChanged: () => void; focus?: boolean
}) {
  const { t } = useI18n()
  const [busy, setBusy] = useState(false)
  const optedOut = s.backup_not_required
  const rowRef = useFocusRow(focus)
  const toggle = async () => {
    setBusy(true)
    try {
      await updateServer(s.id, { backup_not_required: !optedOut })
      onChanged()
    } finally {
      setBusy(false)
    }
  }
  return (
    <div className={`loc-res hs-host hs-nb${focus ? ' hs-focus' : ''}`} ref={rowRef}>
      <span className={`lk-dot${optedOut ? '' : ' lk-dot-bad'}`} />
      <div className="hs-host-main">
        <div className="hs-host-name">
          <CountryFlag code={s.country} />
          {s.name}
          {s.group_name && <span className="type-chip group-chip">{s.group_name}</span>}
          {optedOut && <span className="type-chip">{t('не требуется')}</span>}
          <OwnBackupsChip server={s} />
        </div>
        <div className="mono muted small">{serverAddr(s)}</div>
        {s.backup_state?.traces && <div className="muted small">{s.backup_state.traces}</div>}
      </div>
      <div className="nobackup-actions">
        {canAct && !optedOut && (
          <button onClick={onSetup}>{t('Настроить бэкап')}</button>
        )}
        {canAct && !optedOut && (
          <button className="ghost" onClick={onDeploy}>{t('Сделать бэкап-сервером')}</button>
        )}
        {onCoverage && (
          <button className="ghost" onClick={onCoverage}>{t('Что на ноде')}</button>
        )}
        {canAct && (
          <label className="nobackup-check">
            <input type="checkbox" checked={!!optedOut} disabled={busy} onChange={toggle} />
            {t('бэкапить не требуется')}
          </label>
        )}
      </div>
    </div>
  )
}

// адрес ноды под именем: IP, иначе hostname - но не тот же, что имя (было "ci-runner-1 ... ci-runner-1")
function serverAddr(s: Server): string {
  return s.agent_ip || (s.hostname && s.hostname !== s.name ? s.hostname : '')
}

// строка, на которую ведет ссылка с главной (?backup=id у ноды без бэкапа): прокрутить к ней
function useFocusRow(focus?: boolean) {
  const ref = useRef<HTMLDivElement>(null)
  useEffect(() => {
    if (focus) ref.current?.scrollIntoView({ block: 'center', behavior: 'smooth' })
  }, [focus])
  return ref
}

// "Удалить настройку" умеют агент 2.45 и helper backup-setup 0.39
const DEPROV_AGENT = '2.45'
const DEPROV_HELPER = '0.39'

// Настройка бэкапа из панели упала на полпути: бэкапа нет, а на клиенте могли остаться restic,
// env с паролем и юниты. Причина - что ответила настройка; переделать поверх или снять то, что
// она успела поставить (репозиторий на бэкап-сервере не трогается)
function SetupProblemRow({ server: s, canAct, onRedo, onChanged, focus }: {
  server: Server; canAct: boolean; onRedo: () => void; onChanged: () => void; focus?: boolean
}) {
  const { t } = useI18n()
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  const rowRef = useFocusRow(focus)
  // окно закрыли - ожидание снятия настройки прекращается
  const closed = useUnmountSignal()
  const st = s.backup_state
  const helper = s.last_report?.setup_versions?.['backup-setup']
  const can = verAtLeast(s.agent_version, DEPROV_AGENT) && verAtLeast(helper != null ? String(helper) : '', DEPROV_HELPER)
  const remove = async () => {
    if (!window.confirm(t('Снять с {name} то, что успела поставить настройка бэкапа (юниты, env с паролем, скрипт, restic панели)? Репозиторий на бэкап-сервере останется.', { name: s.name }))) return
    setBusy(true)
    setErr(null)
    const signal = closed()
    try {
      const c = await backupCommand(s.id, { action: 'deprovision' })
      // агент за ретранслятором или DPI забирает команду не сразу - ждем до полутора минут
      const last = await waitCommand(c, () => backupCommandStatus(s.id, c.id), 60, signal, 1500)
      if (cmdState(last) !== 'ok') setErr(cmdState(last) === 'wait' ? cmdWaitText() : last.result || t('не удалось'))
      onChanged()
    } catch (e) {
      if (isAbort(e, signal)) return
      setErr(e instanceof Error ? e.message : t('ошибка'))
    } finally {
      if (!signal.aborted) setBusy(false)
    }
  }
  return (
    <div className={`loc-res hs-host hs-nb${focus ? ' hs-focus' : ''}`} ref={rowRef}>
      <span className="lk-dot lk-dot-bad" />
      <div className="hs-host-main">
        <div className="hs-host-name">
          <CountryFlag code={s.country} />
          {s.name}
          {s.group_name && <span className="type-chip group-chip">{s.group_name}</span>}
          {st?.since && <span className="muted small">{fmtRel(st.since)}</span>}
        </div>
        <div className="mono muted small">{serverAddr(s)}</div>
        <div className="small t-down">{t('настройка бэкапа не прошла: {why}', { why: st?.reason || t('без причины') })}</div>
        {err && <div className="form-error small">{err}</div>}
      </div>
      {canAct && (
        <div className="nobackup-actions">
          <button disabled={busy} onClick={onRedo}>{t('Переделать настройку')}</button>
          <button className="ghost" disabled={busy || !can} onClick={remove}
            title={can ? undefined : t('нужны агент {a} и helper backup-setup {h} - обновите их на сервере', { a: DEPROV_AGENT, h: DEPROV_HELPER })}>
            {busy ? '…' : t('Удалить настройку')}
          </button>
        </div>
      )}
    </div>
  )
}

// Состояние helper'а и список разделов приходят в очередном отчёте агента.
function DeployServerModal({ server: s, move, onClose, onRefresh }: {
  server: Server; move: boolean; onClose: () => void; onRefresh: () => Promise<void>
}) {
  const { t, lang } = useI18n()
  const titleId = useId()
  const [port, setPort] = useState('64100')
  const [tls, setTls] = useState(true)
  const [mount, setMount] = useState('')
  const [job, setJob] = useState<BackupSetupJob | null>(null)
  const [busy, setBusy] = useState(false)
  const [refreshing, setRefreshing] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  const [pollFailed, setPollFailed] = useState(false)
  const [tlsRetry, setTlsRetry] = useState(false)
  const helper = s.last_report?.setup_versions?.['backupserver-setup']
  const disks = (s.last_report?.disks ?? []).filter(({ mount }) => mount.length <= 512
    && /^(?:\/[A-Za-z0-9._-]+)+$/.test(mount)
    && !mount.split('/').some((part) => part === '.' || part === '..'))
  const selected = (!move && mount === '/') || disks.some((disk) => disk.mount === mount)
  const customMount = selected && mount !== '/'
  const path = selected ? (customMount ? mount + '/kervax-rest-server/data' : DEFAULT_BSRV_STORAGE) : ''
  const needsHelper = !helper || (customMount && !verAtLeast(String(helper), move ? '0.40' : '0.39'))
  const needsAgent = customMount && !verAtLeast(s.agent_version || s.last_report?.agent_version, '2.63')
  const cmd = `curl -fsSL ${window.location.origin}/api/agent/backupserver-setup.sh | sudo bash`
  const portNumber = Number(port)
  const portValid = Number.isInteger(portNumber) && portNumber >= 1024 && portNumber <= 65535
    && !(tls && portNumber === 64101)
  const running = job?.status === 'running'
  const jobId = job?.id
  const tlsIncomplete = !move && (tlsRetry || (tls && job?.steps.some((step) => step.step === 'deploy-server' && step.ok)))
  const serverPresent = s.last_report?.backup_server?.present
  const report = s.last_report?.backup_server
  const reported = !!(report?.running && report.data_dir === path && (move || !tls || report.tls_front))
  const confirmed = job?.status === 'done' && reported
  const canClose = !busy && (!running || pollFailed)
  const localize = (message: string) => lang === 'en' ? trBackend(message) : message
  const close = () => {
    if (!canClose) return
    if (job?.status === 'done') void onRefresh()
    onClose()
  }
  useEscape(close)

  useEffect(() => {
    if (job?.status === 'done') void onRefresh()
  }, [job?.status, onRefresh])

  useEffect(() => {
    if (!running || jobId == null || pollFailed) return
    let active = true
    let timer: number
    const poll = async () => {
      try {
        const next = await backupSetupStatus(s.id, jobId)
        if (!active) return
        setJob(next)
        if (next.status === 'running') timer = window.setTimeout(poll, 2500)
      } catch {
        if (active) setPollFailed(true)
      }
    }
    timer = window.setTimeout(poll, 2500)
    return () => {
      active = false
      window.clearTimeout(timer)
    }
  }, [s.id, jobId, running, pollFailed])

  const refresh = async () => {
    setRefreshing(true)
    try {
      await onRefresh()
    } finally {
      setRefreshing(false)
    }
  }

  const run = async () => {
    if (busy || !selected || !portValid || !s.online || needsHelper || needsAgent) return
    setErr(null)
    setBusy(true)
    try {
      setJob(await (move
        ? moveBackupServerStorage(s.id, mount)
        : deployBackupServer(s.id, { port: portNumber, tls, storage_mount: mount })))
    } catch (e) {
      setErr(e instanceof Error ? localize(e.message) : t('Ошибка'))
    } finally {
      setBusy(false)
    }
  }

  const retryTls = async () => {
    setErr(null)
    setBusy(true)
    try {
      setJob(await enableBackupTls(s.id))
      setTlsRetry(true)
    } catch (e) {
      setErr(e instanceof Error ? localize(e.message) : t('Ошибка'))
    } finally {
      setBusy(false)
    }
  }

  const stages = move ? [{ id: 'move-storage', label: t('Подключение выбранного раздела') }]
    : [
      ...(!tlsRetry ? [{ id: 'deploy-server', label: t('Запуск rest-server') }] : []),
      ...(tls ? [{ id: 'tls-front', label: t('Проверка HTTPS') }] : []),
    ]
  const completed = job?.steps.filter((step) => step.ok && stages.some(({ id }) => id === step.step)).length ?? 0
  const progressLabel = t('Этапы развёртывания')

  return createPortal(
    <div className="modal-backdrop backup-deploy-backdrop" onClick={close}>
      <div className="card modal backup-deploy-modal" role="dialog" aria-modal="true" aria-labelledby={titleId}
        onClick={(e) => e.stopPropagation()}>
        <div className="clients-head">
          <h3 id={titleId}>{move ? t('Раздел для хранения бэкапов') : t('Сделать бэкап-сервером')}: {s.name}</h3>
          <button className="ghost" onClick={close} disabled={!canClose}>{t('Закрыть')}</button>
        </div>
        {job || busy ? (
          <div className="backup-setup-progress" aria-live="polite">
            {path && <div className="muted small">{t('Каталог репозиториев')} <code>{path}</code></div>}
            <progress className="backup-deploy-progress" aria-label={progressLabel}
              max={stages.length + 2} value={job ? 1 + completed + Number(confirmed) : 0} />
            {!job && <div className="muted small">{t('Отправляем команду…')}</div>}
            {stages.map(({ id, label }, index) => {
              const step = job?.steps.find((item) => item.step === id)
              const active = running && !pollFailed && !step && index === completed
              return <div key={id} className={`setup-step ${step ? step.ok ? 't-up' : 't-down' : 'muted'}`}>
                <span aria-hidden="true" className="mono">{step ? step.ok ? '✓' : '✗' : '○'}</span>
                <span>{label}{active && ` · ${t('выполняется…')}`}</span>
                {step && !step.ok && step.detail && <span className="muted small">{localize(step.detail)}</span>}
              </div>
            })}
            {pollFailed && <>
              <div className="form-error small">{t('Не удалось получить статус развёртывания.')}</div>
              <div className="backup-manage-actions">
                <button onClick={() => setPollFailed(false)}>{t('Проверить статус')}</button>
              </div>
            </>}
            {job?.status === 'done' && <>
              <div className="setup-final t-up">✓ {move ? t('Раздел подключён') : t('бэкап-сервер развёрнут')}</div>
              <div className={`setup-step ${confirmed ? 't-up' : 'muted'}`}>
                <span aria-hidden="true">{confirmed ? '✓' : '○'}</span>
                <span>{confirmed ? t('Агент подтвердил состояние') : t('Ждём отчёт агента с новым состоянием')}</span>
              </div>
              {!confirmed && <div className="backup-manage-actions">
                <button className="ghost" onClick={() => void refresh()} disabled={refreshing}>
                  {refreshing ? '…' : t('Проверить снова')}
                </button>
              </div>}
            </>}
            {job?.status === 'error' && <>
              <div className="setup-final form-error">{job.message ? localize(job.message) : t('Ошибка')}</div>
              {err && <div className="form-error small" role="alert">{err}</div>}
              {tlsIncomplete && !serverPresent && (
                <div className="muted small">{t('Панель увидит изменения после следующего отчёта агента.')}</div>
              )}
              <div className="backup-manage-actions">
                {tlsIncomplete
                  ? <button onClick={() => void retryTls()} disabled={busy || !serverPresent || !s.online}>
                    {busy ? '…' : t('Повторить настройку HTTPS')}
                  </button>
                  : <button className="ghost" onClick={() => { setJob(null); void refresh() }}>
                    {t('Вернуться к настройкам')}
                  </button>}
              </div>
            </>}
          </div>
        ) : (
          <form className="backup-setup-form" onSubmit={(e) => { e.preventDefault(); void run() }}>
            <>
              <label>
                <span className="backup-manage-label">{t('Раздел для хранения бэкапов')}</span>
                <select className="field-inp" value={mount} onChange={(e) => setMount(e.target.value)} disabled={busy}>
                  <option value="" disabled>{t('Выберите раздел')}</option>
                  {!move && <option value="/">{t('Системный раздел · {path}', { path: DEFAULT_BSRV_STORAGE })}</option>}
                  {mount && !selected && <option value={mount} disabled>{mount}</option>}
                  {disks.map((disk) => {
                    const free = disk.avail ?? disk.total - disk.used
                    return <option key={disk.mount} value={disk.mount}>
                      {t('{mount} · свободно {free}', { mount: disk.mount, free: free > 0 ? fmtBytes(free) : '0' })}
                    </option>
                  })}
                </select>
              </label>
              {path && <div className="muted small">{t('Каталог репозиториев')} <code>{path}</code></div>}
              {mount && !selected && <div className="form-error small">{t('Выбранного раздела больше нет в отчёте агента.')}</div>}
            </>
            {move ? <div className="muted small">{t('Смена раздела доступна для пустого хранилища. rest-server ненадолго перезапустится.')}</div> : <>
              <label>
                <span className="backup-manage-label">{t('Порт rest-server')}</span>
                <input className="field-inp backup-time-inp" type="number" min={1024} max={65535}
                  value={port} onChange={(e) => setPort(e.target.value)} disabled={busy} />
              </label>
              <label className="nobackup-check">
                <input type="checkbox" checked={tls} onChange={(e) => setTls(e.target.checked)} disabled={busy} />
                {t('HTTPS/TLS (self-signed на порту 64101)')}
              </label>
              {tls && portNumber === 64101 && <div className="form-error small">{t('Порт 64101 зарезервирован для HTTPS.')}</div>}
            </>}
            {needsAgent && <div className="form-error small">{t('Для отдельного раздела обновите агент до 2.63 или новее.')}</div>}
            {needsHelper && <>
              <div className="muted small">{helper
                ? t('Для отдельного раздела обновите helper на сервере.')
                : t('Установите helper на выбранном сервере. Он подготовит Docker, restic и htpasswd.')}</div>
              <FixCmd cmd={cmd} />
            </>}
            {(needsHelper || needsAgent) && (
              <div className="muted small">{t('Панель увидит изменения после следующего отчёта агента.')}</div>
            )}
            {!s.online && <div className="form-error small">{t('Агент сейчас не на связи.')}</div>}
            {err && <div className="form-error small" role="alert">{err}</div>}
            <div className="backup-manage-actions">
              <button type="button" className="ghost" onClick={() => void refresh()} disabled={busy || refreshing}>
                {refreshing ? '…' : t('Проверить снова')}
              </button>
              <button type="submit" disabled={busy || !selected || !portValid || !s.online || needsHelper || needsAgent}>
                {move ? t('Подключить раздел') : t('Развернуть')}
              </button>
            </div>
          </form>
        )}
      </div>
    </div>,
    document.body,
  )
}

// «Настроить бэкап»: выбор бэкап-сервера/режима/путей/времени/retention → оркестрация с прогрессом
function BackupSetupModal({ server: s, backupServers, onClose, onDone }: {
  server: Server; backupServers: Server[]; onClose: () => void; onDone: () => void
}) {
  const titleId = useId()
  const { t } = useI18n()
  // на ноде уже есть бэкап (то же правило, что у раздела): настройка только поверх, с согласия.
  // found: список устарел, а бэкап на сервере уже есть (ответ 409) - тоже только поверх
  const [found, setFound] = useState(false)
  const hasBackup = backupAlive(s.last_report?.backup) || found
  // Переустановка поверх (в том числе перевод на https) начинает с текущих настроек: сервер бэкапов,
  // пути, время и хранение. С умолчаниями она молча сбрасывала свои пути на стандартные
  const cur = hasBackup && s.last_report?.backup?.manageable ? s.last_report.backup : null
  const curSrv = cur ? backupDest(s, backupServers)?.srv : undefined
  const curRepo = cur ? backupRepoStat(cur.repo_dest, backupServers, s) : undefined
  // старый runner с неразобранным юнитом: своих путей нет, начинаем со стандартных
  const curPaths = cur && !(cur.runner === 'unit' && !cur.unit_paths?.parsed) ? cur : null
  // только что записанное в "Расписание и пути" отчет может еще не нести
  const { sched, what, confirmed } = useBackupWritten(s)
  const [bsId, setBsId] = useState<number>(
    curSrv && backupServers.some((x) => x.id === curSrv.id) ? curSrv.id : backupServers[0]?.id ?? 0)
  const [mode, setMode] = useState<'exclude' | 'include'>(cur ? what.now.mode : 'exclude')
  const [paths, setPaths] = useState(curPaths ? what.now[what.now.mode] : DEFAULT_EXCLUDES.join('\n'))
  const [schedule, setSchedule] = useState((cur && sched.now) || '23:00')
  const [tls, setTls] = useState(true)
  const [ret, setRet] = useState({
    last: curRepo?.keep_last ?? 3, daily: curRepo?.keep_daily ?? 7,
    weekly: curRepo?.keep_weekly ?? 4, monthly: curRepo?.keep_monthly ?? 6,
  })
  const [reinstall, setReinstall] = useState(false)
  const [job, setJob] = useState<BackupSetupJob | null>(null)
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  // куда пойдет бэкап на выбранном сервере бэкапов; adopt - админ подключает существующий репозиторий
  // ответ и выбор помнят, к какому серверу бэкапов относятся: смена сервера их сбрасывает сама
  const [planFor, setPlanFor] = useState<{ bs: number; plan: BackupRepoPlan } | null>(null)
  const [adoptBs, setAdoptBs] = useState(0)
  const plan = planFor?.bs === bsId ? planFor.plan : null
  const adopt = adoptBs === bsId && !!plan?.existing
  const setAdopt = (on: boolean) => setAdoptBs(on ? bsId : 0)
  const alive = useRef(true)
  useEffect(() => {
    alive.current = true
    return () => { alive.current = false }
  }, [])
  useEffect(() => {
    let live = true
    if (bsId) backupRepoPlan(s.id, bsId).then((p) => { if (live) setPlanFor({ bs: bsId, plan: p }) }).catch(() => {})
    return () => { live = false }
  }, [s.id, bsId])

  // повторное нажатие на выбранный режим ничего не трогает, смена режима берет пути ноды для него
  // (если они есть): раньше любое нажатие молча заменяло свои пути стандартными
  const switchMode = (m: 'exclude' | 'include') => {
    if (m === mode) return
    setMode(m)
    setPaths(curPaths ? what.now[m] : (m === 'exclude' ? DEFAULT_EXCLUDES : []).join('\n'))
  }

  const run = async () => {
    setErr(null)
    if (!bsId) { setErr(t('выберите бэкап-сервер')); return }
    if (!/^([01][0-9]|2[0-3]):[0-5][0-9]$/.test(schedule)) { setErr(t('время в формате ЧЧ:ММ')); return }
    const list = paths.split('\n').map((x) => x.trim()).filter(Boolean)
    if (mode === 'include' && list.length === 0) { setErr(t('для режима «только» укажите пути')); return }
    if (hasBackup && !reinstall) { setErr(t('на сервере уже есть бэкап - отметьте "переустановить поверх"')); return }
    setBusy(true)
    try {
      const j = await backupSetup(s.id, {
        backup_server_id: bsId, mode, paths: list, schedule, tls,
        keep_last: ret.last, keep_daily: ret.daily, keep_weekly: ret.weekly, keep_monthly: ret.monthly,
        reinstall: hasBackup && reinstall,
        ...(adopt && plan?.existing ? { adopt_repo: plan.existing } : {}),
      })
      setJob(j)
      let cur = j
      // клиент настроен - на ноде уже новые пути и время. Окно закрыли раньше - настройка идет дальше,
      // и до этого шага ее дожидаемся, если не вошли под другой учеткой
      const token = getToken()
      let wrote = false
      while (cur.status === 'running' && (alive.current || !wrote)) {
        await new Promise((r) => setTimeout(r, 2500))
        if (!alive.current && getToken() !== token) return
        cur = await backupSetupStatus(s.id, j.id)
        setJob(cur)
        if (!wrote && cur.steps.some((x) => x.step === 'provision-client' && x.ok)) {
          wrote = true
          sched.saved(schedule)
          what.saved(what.v, { ...what.now, mode, [mode]: list.join('\n') })
          confirmed()
        }
      }
      if (cur.status === 'done' && alive.current) window.setTimeout(() => alive.current && onDone(), 1400)
    } catch (e) {
      // 409 с другой причиной (старые версии на сервере бэкапов) показываем как есть
      if (e instanceof ApiError && e.status === 409 && /переустановить поверх/.test(String((e.body as { detail?: unknown } | null)?.detail ?? ''))) {
        // пока окно было открыто, бэкап настроили (или агент о нем только что сообщил)
        setFound(true)
        setErr(t('На сервере уже есть бэкап: отметьте "переустановить поверх", если его надо переписать'))
        return
      }
      setErr(e instanceof Error ? e.message : t('ошибка'))
    } finally {
      if (alive.current) setBusy(false)
    }
  }

  const STEP_LABEL: Record<string, string> = {
    'tls-front': t('TLS-фронт на бэкап-сервере'),
    'get-cert': t('сертификат'),
    'provision-repo': t('репозиторий на бэкап-сервере'),
    'existing-repo': t('репозиторий уже был — подключились к нему, история сохранена'),
    'provision-client': t('бэкап на клиенте'),
    'old-login': t('прежний пароль возвращен на бэкап-сервер'),
    'first-backup': t('первый бэкап'),
  }

  return createPortal(
    <div className="modal-backdrop">
      <div role="dialog" aria-labelledby={titleId} aria-modal="true" className="card modal" onClick={(e) => e.stopPropagation()}>
        <div className="clients-head">
          <h3 id={titleId}>{t('Настроить бэкап')}: {s.name}</h3>
          <button className="ghost" onClick={onClose}>{t('Закрыть')}</button>
        </div>
        {backupServers.length === 0 ? (
          <div className="backup-setup-form">
            <div className="card muted">
              {t('На этой панели нет бэкап-серверов. Чтобы настраивать бэкапы отсюда, добавьте под мониторинг ноду с rest-server — она появится как бэкап-сервер, и её можно будет выбрать целью.')}
            </div>
            <div className="backup-manage-actions">
              <button onClick={onClose}>{t('Закрыть')}</button>
            </div>
          </div>
        ) : !job ? (
          <div className="backup-setup-form">
            {s.backup_state?.state === 'partial' && (
              <div className="card muted small">
                {t('Прошлая настройка не прошла: {why}. Настройка поверх перепишет то, что она успела поставить.', { why: s.backup_state.reason || t('без причины') })}
              </div>
            )}
            {!hasBackup && s.backup_state?.traces && (
              <div className="card muted small">{t('{traces} - настройка поставит бэкап заново.', { traces: s.backup_state.traces })}</div>
            )}
            {hasBackup && (
              <div className="card small">
                <div>{t('На сервере уже есть бэкап. Настройка поверх перепишет его на клиенте: расписание, пути, пароль и адрес репозитория. Репозиторий и история на бэкап-сервере останутся, если выбран тот же сервер.')}</div>
                <label className="nobackup-check">
                  <input type="checkbox" checked={reinstall} onChange={(e) => setReinstall(e.target.checked)} />
                  {t('переустановить поверх')}
                </label>
              </div>
            )}
            <label className="backup-manage-label">{t('Бэкап-сервер')}</label>
            <select className="field-inp" value={bsId} onChange={(e) => setBsId(Number(e.target.value))}>
              {backupServers.map((b) => <option key={b.id} value={b.id}>{b.name}</option>)}
            </select>
            {plan && !plan.existing && (
              <div className="muted small">
                {plan.kind === 'pinned'
                  ? plan.missing
                    ? t('Репозиторий: {repo} - закреплен за этим сервером, но на сервере бэкапов его нет: будет создан заново, без прежней истории', { repo: plan.repo })
                    : t('Репозиторий: {repo} - закреплен за этим сервером, история сохранится', { repo: plan.repo })
                  : plan.taken
                    ? t('Репозиторий: {repo} - будет создан (имя по hostname закреплено за другим сервером панели)', { repo: plan.repo })
                    : t('Репозиторий: {repo} - будет создан', { repo: plan.repo })}
              </div>
            )}
            {plan?.existing && (
              <div className="card small">
                <div>
                  {t('На сервере бэкапов уже есть репозиторий {repo}.', { repo: plan.existing })}
                  {plan.existing_current && <> {t('По отчету агента бэкап этого сервера идет в него.')}</>}
                </div>
                <label className="nobackup-check">
                  <input type="radio" checked={!adopt} onChange={() => setAdopt(false)} />
                  {t('создать отдельный репозиторий {repo}', { repo: plan.repo })}
                </label>
                <label className="nobackup-check">
                  <input type="radio" checked={adopt} disabled={!plan.can_adopt} onChange={() => setAdopt(true)} />
                  {t('подключить существующий {repo}', { repo: plan.existing })}
                </label>
                {plan.can_adopt ? (
                  <div className={adopt ? 'form-error' : 'muted'}>
                    {t('Нода получит пароль и всю историю этого репозитория. Если в него бэкапится другой сервер, его бэкап перестанет работать: пароль доступа к rest-server сменится. Подключайте, только если это репозиторий этого же сервера.')}
                  </div>
                ) : (
                  <div className="muted">{t('Подключить существующий репозиторий может только администратор без ограничений по группам')}</div>
                )}
              </div>
            )}

            <div className="backup-manage-row">
              <label className="backup-manage-label">{t('Что бэкапить')}</label>
              <div className="win-switch">
                <button className={`win-btn${mode === 'exclude' ? ' win-btn-active' : ''}`} onClick={() => switchMode('exclude')}>{t('Всё, кроме (exclude)')}</button>
                <button className={`win-btn${mode === 'include' ? ' win-btn-active' : ''}`} onClick={() => switchMode('include')}>{t('Только (include)')}</button>
              </div>
            </div>
            <textarea className="backup-paths" value={paths} onChange={(e) => setPaths(e.target.value)}
              placeholder={mode === 'include' ? '/etc\n/var/www\n/home' : '/proc\n/sys'} />

            <div>
              <label className="backup-manage-label">{t('Время (ежедневно)')}</label>
              <input className="field-inp backup-time-inp" type="time" step={60}
                value={schedule} onChange={(e) => setSchedule(e.target.value)} />
            </div>
            <div>
              <label className="backup-manage-label">{t('Сколько копий хранить')}</label>
              <div className="retention-row">
                {([['last', t('последних')], ['daily', t('дневных')], ['weekly', t('недельных')], ['monthly', t('месячных')]] as const).map(([k, lbl]) => (
                  // все поля >=1: нельзя сконфигурить 0 и потерять последний срез бэкапа
                  <label key={k} className="retention-field">
                    <span className="muted small">{lbl}</span>
                    <input type="number" min={1} max={3650} value={ret[k]}
                      onChange={(e) => setRet({ ...ret, [k]: Math.max(1, +e.target.value || 1) })} />
                  </label>
                ))}
              </div>
            </div>
            <label className="nobackup-check">
              <input type="checkbox" checked={tls} onChange={(e) => setTls(e.target.checked)} />
              {t('HTTPS/TLS (self-signed на порту 64101)')}
            </label>
            {err && <div className="form-error small">{err}</div>}
            <div className="backup-manage-actions">
              <button disabled={busy || (hasBackup && !reinstall)} onClick={run}>{busy ? '…' : hasBackup ? t('▶ Переустановить и запустить') : t('▶ Настроить и запустить')}</button>
            </div>
            <div className="muted small">
              {t('Панель создаст репозиторий на бэкап-сервере (htpasswd/init/prune) и настроит restic-бэкап на клиенте. Данные шифруются на клиенте. До ~2 мин.')}
            </div>
          </div>
        ) : (
          <div className="backup-setup-progress">
            {job.steps.map((st, i) => (
              <div key={i} className={`setup-step ${st.ok ? 't-up' : 't-down'}`}>
                <span className="mono">{st.ok ? '✓' : '✗'}</span> {STEP_LABEL[st.step] || st.step}
                {!st.ok && st.detail && <span className="muted small"> — {st.detail}</span>}
              </div>
            ))}
            {job.status === 'running' && (
              <div className="setup-step muted"><span className="sdot sdot-unknown" /> {t('выполняется…')}</div>
            )}
            <div className={`setup-final ${job.status === 'done' ? 't-up' : job.status === 'error' ? 'form-error' : 'muted'}`}>
              {job.status === 'done' ? `✅ ${t('бэкап настроен')}` : job.status === 'error' ? `❌ ${job.message}` : ''}
            </div>
            {job.status !== 'running' && (
              <div className="backup-manage-actions">
                <button onClick={job.status === 'done' ? onDone : onClose}>{t('Закрыть')}</button>
              </div>
            )}
          </div>
        )}
      </div>
    </div>,
    document.body,
  )
}

type BHost = { s: Server; d: BackupInfo }
type BFilter = 'clients' | 'nobackup' | 'servers' | 'verify' | 'problems'

// Плитка "Восстановление проверено X из N": под нее попадают клиенты без пройденной проверки,
// N - X строк. Строка под именем - что с проверкой (тексты бэкенда и так начинаются с того, что
// не так); null - проверка пройдена
function verifyHit(s: Server, t: (k: string, p?: Record<string, string | number>) => string): string | null {
  const v = s.backup_verify
  if (!v) return t('восстановление не проверялось')
  if (v.level < 1)
    return v.dumps_unchecked?.length ? t('дампы не успели проверить целиком: {e}', { e: v.dumps_unchecked.join(', ') }) : null
  if (v.problems.length) return v.problems.join('; ')
  return v.level >= 2 ? t('восстановление не прошло') : t('восстановление с замечаниями')
}

export function BackupsPage({
  onUnauthorized,
  openHostId = null,
  openSec = null,
  openSrvHostId = null,
  openSrvSec = null,
  onConsumed,
  onSrvConsumed,
}: {
  onUnauthorized: () => void
  openHostId?: number | null
  openSec?: string | null // раздел окна бэкапа ноды из ссылки: ?backup=id&sec=coverage
  openSrvHostId?: number | null
  openSrvSec?: string | null // раздел окна сервера бэкапов: ?backupsrv=id&sec=cleanup
  onConsumed?: () => void
  onSrvConsumed?: () => void
}) {
  const { t } = useI18n()
  const { isViewer, isAdmin } = useAuth()
  const [servers, setServers] = useState<Server[] | null>(null)
  const [err, setErr] = useState<string | null>(null)
  const [openId, setOpenId] = useState<number | null>(openHostId)
  // раздел из ссылки - до первого открытия окна этой ноды
  const [linkSec, setLinkSec] = useState<{ id: number | null; sec: string | null }>({ id: openHostId, sec: openSec })
  const [openSrvId, setOpenSrvId] = useState<number | null>(openSrvHostId)
  const [linkSrvSec, setLinkSrvSec] = useState<{ id: number | null; sec: string | null }>({ id: openSrvHostId, sec: openSrvSec })
  const [setupSrv, setSetupSrv] = useState<Server | null>(null)
  const [deploySrvId, setDeploySrvId] = useState<number | null>(null)
  const [moveSrvId, setMoveSrvId] = useState<number | null>(null)
  // Только id, а не сам объект: модалка обязана видеть свежий сервер после каждой
  // перезагрузки списка. С копией, снятой в момент открытия, галочка внутри не
  // перерисовывалась — клик срабатывал, но выглядел как проигнорированный, и
  // изменение обнаруживалось только при закрытии окна.
  const [covId, setCovId] = useState<number | null>(null)
  // подвал «не требуется» свёрнут по умолчанию; выбор помним между заходами
  // без хранилища (запрет сайта) выбор живет до перезагрузки, а страница не падает
  const [showOptOut, setShowOptOut] = useState(() => {
    try {
      return localStorage.getItem('kervax.backups.showOptOut') === '1'
    } catch {
      return false
    }
  })
  useEffect(() => {
    try {
      localStorage.setItem('kervax.backups.showOptOut', showOptOut ? '1' : '0')
    } catch {
      // только в памяти
    }
  }, [showOptOut])
  useEffect(() => {
    if (openHostId != null) {
      setOpenId(openHostId)
      setLinkSec({ id: openHostId, sec: openSec })
      onConsumed?.()
    }
  }, [openHostId, openSec, onConsumed])
  useEffect(() => {
    if (openSrvHostId != null) {
      setOpenSrvId(openSrvHostId)
      setLinkSrvSec({ id: openSrvHostId, sec: openSrvSec })
      onSrvConsumed?.()
    }
  }, [openSrvHostId, openSrvSec, onSrvConsumed])
  useUrlCard('backup', openId)
  useUrlCard('backupsrv', openSrvId)
  const [query, setQuery] = useState('')
  const { tile, setTile, tileProps } = useTileFilter<BFilter>()
  const [searchRo, setSearchRo] = useState(true) // см. поле поиска ниже
  const [groupBy, setGroupBy] = useState<'none' | 'group'>(() => {
    try {
      return (localStorage.getItem('kervax_backup_groupby') as 'none' | 'group') || 'group'
    } catch {
      return 'group'
    }
  })
  const setGrouping = (g: 'none' | 'group') => {
    setGroupBy(g)
    try {
      localStorage.setItem('kervax_backup_groupby', g)
    } catch {
      // только в памяти
    }
  }

  const load = usePoll(
    listServers,
    (s) => {
      setServers(s)
      setErr(null)
    },
    (e) => {
      if (e instanceof ApiError && e.status === 401) return onUnauthorized()
      setErr(e instanceof Error ? e.message : t('Ошибка'))
    },
    12000,
  )

  const backupServers = (servers ?? [])
    .filter((s) => s.last_report?.backup_server?.present || isMirror(s))
    .sort((a, b) => a.name.localeCompare(b.name))
  // Только rest-server принимает клиентские бэкапы, но оба типа видны в общем списке.
  const srvHosts = backupServers
    .map((s) => ({ s, d: s.last_report?.backup_server }))
    .filter((x): x is { s: Server; d: BackupServerInfo } => !!x.d?.present)
  const openSrv = srvHosts.find(({ s }) => s.id === openSrvId)
  const openMirror = !openSrv && backupServers.find((s) => s.id === openSrvId && isMirror(s))
  const covSrv = (servers ?? []).find((x) => x.id === covId) ?? null
  const deploySrv = (servers ?? []).find((x) => x.id === (moveSrvId ?? deploySrvId))

  const allHosts = (servers ?? [])
    .map((s) => ({ s, d: s.last_report?.backup }))
    // клиент = ЖИВОЙ бэкап (см. backupAlive). Мёртвый бэкап (снесли restic+таймер,
    // остался лишь осиротевший метрик) — НЕ клиент, уходит в «Без бэкапа». Сервер бэкапов со
    // своим живым бэкапом на другой сервер - тоже клиент: иначе его бэкап нигде не виден, а
    // ссылка ?backup=id из алерта уводила в окно сервера
    .filter((x): x is BHost => backupAlive(x.d))
  // заглушенное по бэкапам: репозитории (у бэкап-серверов) и пункты покрытия (у клиентов) -
  // плиткой "Заглушено" в ряду плиток, список в панели справа (общая с "Серверами")
  const mutes = muteRows(servers ?? [], t, ['repo', 'audit'])
  const mutesSub = mutesTileSub(mutes, t)
  const nRepo = mutes.filter((r) => r.group === 'repo').length
  const [mutesOpen, setMutesOpen] = useState(false)
  // сервера БЕЗ живого бэкапа (по умолчанию бэкап нужен → алерт). Бэкап-серверы и
  // живые клиенты сюда не попадают; мёртвый/осиротевший бэкап — попадает (можно настроить заново).
  const noPanelBackup = (servers ?? []).filter(
    (s) =>
      s.online &&
      !s.last_report?.backup_server?.present &&
      !backupAlive(s.last_report?.backup),
  )
  // свой файловый бэкап (restic/borg/rsync без панели): нода не «без бэкапа», за ним следим
  // упавшая на полпути настройка из панели (backup_state partial): своим блоком "Проблемы" с
  // причиной и кнопками, а не в "Без бэкапа" - там казалось, что никто и не пробовал
  const setupBad = noPanelBackup.filter((s) => s.backup_state?.state === 'partial').sort((a, b) => a.name.localeCompare(b.name))
  const ownOnly = noPanelBackup.filter((s) => s.backup_state?.state !== 'partial' && hasOwnFileBackup(s)).sort((a, b) => a.name.localeCompare(b.name))
  const noBackupAll = noPanelBackup.filter((s) => s.backup_state?.state !== 'partial' && !hasOwnFileBackup(s))
  // требуют бэкапа (галка не стоит) — наверх, красным; «не требуется» — в отдельный подвал внизу
  const noBackupReq = noBackupAll.filter((s) => !s.backup_not_required).sort((a, b) => a.name.localeCompare(b.name))
  const noBackupOpt = noBackupAll.filter((s) => s.backup_not_required).sort((a, b) => a.name.localeCompare(b.name))
  // сводка плитками: проблемы (как на главной), ноды без бэкапа, бэкап-серверы, проверка восстановления
  const srvStat = srvHosts.map(({ s, d }) => {
    const ctx = repoCtx(s)
    const repos = (d.repos ?? []).filter((r) => !ctx.archived.has(r.name))
    return { name: s.name, repos: repos.length, pct: diskPct(d) ?? -1, tone: backupDiskTone(d.disk_total ?? 0, diskFree(d)) }
  })
  const repoN = srvStat.reduce((a, x) => a + x.repos, 0)
  const pctMax = Math.max(-1, ...srvStat.map((x) => x.pct))
  // "диск до 88%" ничего не говорит: какой сервер и насколько занят
  const fullest = srvStat.find((x) => x.pct === pctMax)
  const verified = allHosts.filter(({ s }) => s.backup_verify)
  const verBadN = verified.filter(({ s }) => (s.backup_verify?.level ?? 0) >= 2).length
  const verWarnN = verified.filter(({ s }) => (s.backup_verify?.level ?? 0) === 1).length
  // бед нет, но дамп не дочитан: это не "прошло"
  const verPartN = verified.filter(({ s }) => (s.backup_verify?.level ?? 0) < 1 && s.backup_verify?.dumps_unchecked?.length).length
  // Проблемы - те же строки, что у плитки "Бэкапы" на главной (backupProblems и srvIssues раздела):
  // клиенты, бэкап-серверы и ноды без бэкапа. Первая плитка показывает их крупно, под ее фильтром
  // в каждом блоке страницы остаются ноды с ними, клиент подписан своими строками
  const probs = byTone([
    ...probRows(backupProblems(servers ?? [], t), 'backups'),
    ...srvIssueRows(servers ?? [], t, (sec) => sec === 'backups'),
  ])
  const probIds = new Set(probs.map((x) => x.id))
  const probHint = (id: number) => probs.filter((x) => x.id === id).map((x) => x.text).join(' · ') || null
  const probIss = tileIssues(probs, (_sec, id, srv, sec) => {
    if (id == null) return
    if (srv) {
      setLinkSrvSec({ id, sec: sec ?? null })
      setOpenSrvId(id)
    } else {
      setLinkSec({ id, sec: sec ?? null })
      setOpenId(id)
    }
  })
  const names = (xs: Server[]) => shortList(xs.map((s) => s.name), t, 2)
  const verNote = subOf(
    verBadN > 0 && t('не прошло: {n}', { n: verBadN }),
    verWarnN > 0 && t('с замечаниями: {n}', { n: verWarnN }),
    verPartN > 0 && t('проверено не целиком: {n}', { n: verPartN }),
  )
  const q = query.trim().toLowerCase()
  // Поиск обязан действовать на ВСЮ страницу. Раньше он сужал только клиентов, а
  // бэкап-серверы и «не требуется» оставались как есть — при активном фильтре это
  // читалось как «ничего не бэкапится», хотя ноды просто не подходили под запрос.
  const match = (s: Server) =>
    (tile !== 'problems' || probIds.has(s.id)) && (!q || [s.name, s.group_name].join(' ').toLowerCase().includes(q) || srvIpHit(s, q))
  // Нажатая плитка оставляет свой блок страницы, тот, что она считает: клиентов, бэкап-серверы,
  // ноды без бэкапа (вместе со своим бэкапом и "не требуется" - их числа в той же плитке) или
  // клиентов без пройденной проверки восстановления. Поиск действует поверх
  const showSec = (sec: BFilter) => !tile || tile === sec || tile === 'problems' || (sec === 'clients' && tile === 'verify')
  const hosts = (showSec('clients') ? allHosts : [])
    .filter(({ s }) => match(s))
    .map((h) => ({ ...h, hint: tile === 'verify' ? verifyHit(h.s, t) : tile === 'problems' ? probHint(h.s.id) : null }))
    .filter((h) => tile !== 'verify' || h.hint)
    .sort((a, b) => a.s.name.localeCompare(b.s.name))
  const srvHostsView = showSec('servers') ? backupServers.filter(match) : []
  const ownOnlyView = showSec('nobackup') ? ownOnly.filter(match) : []
  const setupBadView = showSec('nobackup') ? setupBad.filter(match) : []
  const noBackupReqView = showSec('nobackup') ? noBackupReq.filter(match) : []
  const noBackupOptView = showSec('nobackup') ? noBackupOpt.filter(match) : []
  const nothing = hosts.length + srvHostsView.length + ownOnlyView.length + noBackupReqView.length + noBackupOptView.length + setupBadView.length === 0
  // нажатая плитка: подпись чипа над списком и что сказать, если под нее ничего не попало
  const filterLabel: Record<BFilter, string> = {
    clients: t('клиенты'), nobackup: t('без бэкапа'), servers: t('бэкап-серверы'),
    verify: t('без пройденной проверки восстановления'), problems: t('проблемы'),
  }
  const filterEmpty: Record<BFilter, string> = {
    clients: t('Клиентов с бэкапом нет.'), nobackup: t('Бэкап есть у всех нод.'), servers: t('Бэкап-серверов нет.'),
    verify: t('Восстановление проверено у всех клиентов.'), problems: t('Проблем нет.'),
  }

  const groups: { key: string; label: string; items: typeof hosts }[] =
    groupBy === 'none'
      ? [{ key: 'all', label: '', items: hosts }]
      : (() => {
          const map = new Map<string, typeof hosts>()
          for (const h of hosts) {
            const k = h.s.group_name?.trim() || ''
            if (!map.has(k)) map.set(k, [])
            map.get(k)!.push(h)
          }
          return [...map.keys()]
            .sort((a, b) => (a === '' ? 1 : b === '' ? -1 : a.localeCompare(b)))
            .map((k) => ({ key: k, label: k || t('Без группы'), items: map.get(k)! }))
        })()

  const open = allHosts.find(({ s }) => s.id === openId)
  // нода не клиент бэкапа (без бэкапа / «не требуется») — открываем ей модалку покрытия,
  // иначе клик из «Требует действий» упирался бы в пустоту
  const [focusId, setFocusId] = useState<number | null>(null)
  useEffect(() => {
    if (openId == null || open) return
    const srv = (servers ?? []).find((x) => x.id === openId)
    if (!srv) return
    const row = setupBad.some((x) => x.id === srv.id) || noBackupAll.some((x) => x.id === srv.id)
    if (srv.last_report?.backup_server?.present) setOpenSrvId(openId)
    else if (row && linkSec.sec !== 'coverage') setFocusId(srv.id)
    else if ((srv.backup_audit?.length ?? 0) > 0 || (srv.custom_backups?.length ?? 0) > 0) setCovId(srv.id)
    setOpenId(null)
  }, [openId, open, servers, setupBad, noBackupAll, linkSec.sec])

  return (
    <div>
      <div className="checks-head">
        <h2 className="docker-title">💾 {t('Бэкапы')}</h2>
        <div className="checks-head-actions">
          {allHosts.length > 1 && (
            <div className="win-switch">
              <button
                className={`win-btn${groupBy === 'group' ? ' win-btn-active' : ''}`}
                onClick={() => setGrouping('group')}
              >
                {t('По группе')}
              </button>
              <button
                className={`win-btn${groupBy === 'none' ? ' win-btn-active' : ''}`}
                onClick={() => setGrouping('none')}
              >
                {t('Без групп')}
              </button>
            </div>
          )}
        </div>
      </div>
      {servers && allHosts.length + backupServers.length + noBackupAll.length + ownOnly.length + setupBad.length > 0 && (
        <div className="home-tiles sec-tiles">
          <HomeTile
            label={t('Бэкапы')}
            value={String(allHosts.length)}
            unit={t('под бэкапом')}
            ok={allHosts.length ? t('все свежие') : t('клиентов нет')}
            okTone={allHosts.length ? 'ok' : 'muted'}
            total={t('под бэкапом: {n}', { n: allHosts.length })}
            issues={probIss}
            wide
            active={probIss.length ? tile === 'problems' : tile === 'clients'}
            title={probIss.length ? t('показать ноды с проблемами') : t('показать в списке')}
            onOpen={() => setTile(probIss.length ? (tile !== 'problems' ? 'problems' : null) : tile !== 'clients' ? 'clients' : null)}
          />
          {noBackupAll.length + ownOnly.length + setupBad.length > 0 && (
            <HomeTile
              label={t('Без бэкапа')}
              value={String(noBackupReq.length + setupBad.length)}
              ok={noBackupReq.length + setupBad.length
                ? t('нужен бэкап: {list}', { list: names([...setupBad, ...noBackupReq]) }) : t('у всех нод есть')}
              okTone={noBackupReq.length + setupBad.length ? 'warn' : 'ok'}
              foot={subOf(
                ownOnly.length > 0 && t('свой бэкап: {n}', { n: ownOnly.length }),
                noBackupOpt.length > 0 && t('не требуется: {n}', { n: noBackupOpt.length }),
              )}
              {...tileProps('nobackup')}
              onOpen={tileProps('nobackup').onClick}
            />
          )}
          {backupServers.length > 0 && (
            <HomeTile
              label={t('Бэкап-серверы')}
              value={String(backupServers.length)}
              ok={pctMax >= 0 && fullest ? (srvStat.length > 1
                ? t('диск больше всех занят у {name}: {p}%', { name: fullest.name, p: pctMax })
                : t('диск занят на {p}%', { p: pctMax })) : undefined}
              okTone={fullest && fullest.tone !== 'ok' ? 'warn' : 'muted'}
              foot={srvHosts.length ? t('репозиториев: {n}', { n: repoN }) : undefined}
              {...tileProps('servers')}
              onOpen={tileProps('servers').onClick}
            />
          )}
          {verified.length > 0 && (
            <HomeTile
              label={t('Восстановление проверено')}
              value={String(verified.length - verBadN - verWarnN - verPartN)}
              unit={t('из {n}', { n: allHosts.length })}
              ok={verNote || (verified.length === allHosts.length ? t('у всех прошло') : t('не проверялось: {n}', { n: allHosts.length - verified.length }))}
              okTone={verNote ? 'warn' : verified.length === allHosts.length ? 'ok' : 'muted'}
              {...tileProps('verify')}
              onOpen={tileProps('verify').onClick}
            />
          )}
          {/* как "Бэкап-серверы": нет заглушенного - нет и плитки, здесь это редкость */}
          {mutes.length > 0 && (
            <HomeTile
              label={t('Заглушено')}
              value={String(mutes.length)}
              ok={subOf(
                mutesSub.where,
                nRepo > 0 && t('репозиториев: {n}', { n: nRepo }),
                mutes.length > nRepo && t('пунктов покрытия: {n}', { n: mutes.length - nRepo }),
              )}
              okTone="muted"
              title={mutes.map((r) => `${r.server}: ${r.label}`).join('\n')}
              active={mutesOpen}
              onOpen={() => setMutesOpen(true)}
            />
          )}
        </div>
      )}
      {allHosts.length + backupServers.length > 1 && (
        <div className="checks-search-row">
          {/* Chrome видел на странице поля пароля (сейф), считал её формой входа и
              подставлял сюда сохранённый логин: поиск молча превращался в фильтр
              «admin», и казалось, что бэкапов нет. autocomplete=off он на таких
              страницах игнорирует, поэтому ещё и readOnly до фокуса — в readOnly
              браузер не пишет вовсе. */}
          <input
            className="checks-search"
            type="search"
            name="backup-search"
            autoComplete="off"
            readOnly={searchRo}
            onFocus={() => setSearchRo(false)}
            placeholder={t('Поиск: нода, IP, группа…')}
            value={query}
            onChange={(e) => setQuery(e.target.value)}
          />
          {query && (
            <button className="ghost search-clear" onClick={() => setQuery('')}>
              {t('Сбросить')}
            </button>
          )}
        </div>
      )}
      {tile && <TileFilterChip label={filterLabel[tile]} onClear={() => setTile(null)} />}
      {err && <p className="form-error">{err}</p>}
      {servers && allHosts.length === 0 && backupServers.length === 0 && noBackupAll.length === 0 && ownOnly.length === 0 && (
        <div className="card muted">
          {t('Ноды с restic-бэкапом не найдены. Агент определяет бэкап сам (метрики + systemd); если бэкап есть, но раздел пуст — обновите агент.')}
        </div>
      )}
      <div className="net-cards hs-groups">
        {srvHostsView.length > 0 && (
          <div className="chart-card net-card net-card-wide">
            <div className="net-head">
              <div className="chart-cap net-cap">
                {t('Бэкап-серверы')}
                <span className="net-n">{srvHostsView.length}</span>
              </div>
            </div>
            <div className="loc-results">
              {srvHostsView.map((s) => (
                <BackupServerRow key={s.id} server={s}
                  info={s.last_report?.backup_server?.present ? s.last_report.backup_server : undefined}
                  onOpen={() => {
                    setLinkSrvSec({ id: s.id, sec: null })
                    setOpenSrvId(s.id)
                  }} />
              ))}
            </div>
          </div>
        )}
        {setupBadView.length > 0 && (
          <div className="chart-card net-card net-card-wide">
            <div className="net-head">
              <div className="chart-cap net-cap">
                {t('Проблемы')}
                <span className="net-n net-n-bad">{setupBadView.length}</span>
              </div>
            </div>
            <div className="loc-results">
              {setupBadView.map((s) => (
                <SetupProblemRow key={s.id} server={s} canAct={!isViewer} focus={focusId === s.id}
                  onRedo={() => setSetupSrv(s)} onChanged={load} />
              ))}
            </div>
          </div>
        )}
        {noBackupReqView.length > 0 && (
          <div className="chart-card net-card net-card-wide">
            <div className="net-head">
              <div className="chart-cap net-cap">
                {t('Без бэкапа')}
                <span className="net-n net-n-bad">{noBackupReqView.length}</span>
              </div>
            </div>
            <div className="loc-results">
              {noBackupReqView.map((s) => (
                <NoBackupRow key={s.id} server={s} canAct={!isViewer} focus={focusId === s.id}
                  onSetup={() => setSetupSrv(s)} onDeploy={() => setDeploySrvId(s.id)} onChanged={load} />
              ))}
            </div>
          </div>
        )}
        {ownOnlyView.length > 0 && (
          <div className="chart-card net-card net-card-wide">
            <div className="net-head">
              <div className="chart-cap net-cap">
                {t('Свой бэкап (настроен без панели)')}
                <span className="net-n">{ownOnlyView.length}</span>
              </div>
            </div>
            <div className="loc-results">
              {ownOnlyView.map((s) => {
                const bad = ownBackupProblems(s).length > 0
                return (
                  <button key={s.id} className="loc-res loc-res-btn hs-host" onClick={() => {
                    // из этого списка открываем сразу раздел своих бэкапов
                    setLinkSec({ id: s.id, sec: 'own' })
                    setCovId(s.id)
                  }}>
                    <span className={`lk-dot ${bad ? 'lk-dot-bad' : 'lk-dot-ok'}`}
                      title={bad ? t('свой бэкап с проблемой') : t('свой бэкап работает')} />
                    <div className="hs-host-main">
                      <div className="hs-host-name">
                        <CountryFlag code={s.country} />
                        {s.name}
                        {s.group_name && <span className="type-chip group-chip">{s.group_name}</span>}
                        <OwnBackupsChip server={s} />
                      </div>
                      <div className="mono muted small">{serverAddr(s)}</div>
                    </div>
                  </button>
                )
              })}
            </div>
          </div>
        )}
        {groupBy !== 'none' && hosts.length > 0 &&
          srvHostsView.length + noBackupReqView.length + noBackupOptView.length + ownOnlyView.length > 0 && (
          <div className="chart-cap hs-sect">{t('Клиенты (что бэкапится)')}</div>
        )}
        {servers && (tile ? nothing : q && nothing) && (
          <div className="chart-card net-card net-card-wide muted">
            <div>
              {q
                ? t('По запросу «{q}» ничего нет — это фильтр, а не отсутствие бэкапов.', { q: query.trim() })
                : tile ? filterEmpty[tile] : t('Ничего не найдено.')}
              {q && (
                <button className="ghost search-clear" onClick={() => setQuery('')}>
                  {t('Сбросить')}
                </button>
              )}
            </div>
          </div>
        )}
        {groups.filter((g) => g.items.length > 0).map((g) => (
          <div key={g.key} className="chart-card net-card net-card-wide">
            <div className="net-head">
              <div className="chart-cap net-cap">
                {groupBy === 'none' ? t('Клиенты') : g.label}
                <span className="net-n">{g.items.length}</span>
              </div>
            </div>
            <div className="loc-results">
              {g.items.map(({ s, d, hint }) => (
                <HostRow
                  key={s.id}
                  server={s}
                  backup={d}
                  showGroup={groupBy !== 'group'}
                  dest={backupDest(s, servers ?? [])}
                  hint={hint}
                  onOpen={() => setOpenId(s.id)}
                />
              ))}
            </div>
          </div>
        ))}
        {/* «не требуется» — подвал: это не проблема, а осознанно снятые ноды. Свёрнуто
            по умолчанию, состояние помним между заходами. */}
        {noBackupOptView.length > 0 && (
          <div className="chart-card net-card net-card-wide hs-optout">
            <div className="net-head">
              <div className="chart-cap net-cap">
                {t('Бэкап не требуется')}
                <span className="net-n">{noBackupOptView.length}</span>
              </div>
              {/* нажата плитка "Без бэкапа": ее "не требуется" видно сразу */}
              {tile !== 'nobackup' && (
                <button className="ghost small" onClick={() => setShowOptOut(!showOptOut)}>
                  {showOptOut ? t('скрыть') : t('показать')}
                </button>
              )}
            </div>
            {(showOptOut || tile === 'nobackup') && (
              <div className="loc-results">
                {noBackupOptView.map((s) => (
                  <NoBackupRow key={s.id} server={s} canAct={!isViewer}
                    onSetup={() => setSetupSrv(s)} onDeploy={() => setDeploySrvId(s.id)}
                    onCoverage={(s.backup_audit?.length ?? 0) > 0 ? () => setCovId(s.id) : undefined}
                    onChanged={load} />
                ))}
              </div>
            )}
          </div>
        )}
      </div>
      {mutesOpen && (
        <MutesPanel
          rows={mutes}
          servers={servers ?? []}
          canEdit={!isViewer}
          onOpen={(id) => {
            // у бэкап-сервера (репозитории) свое окно, у клиента (покрытие) - свое
            setMutesOpen(false)
            const s = (servers ?? []).find((x) => x.id === id)
            if (s?.last_report?.backup_server?.present) setOpenSrvId(id)
            else setOpenId(id)
          }}
          onChanged={(u) => setServers((prev) => (prev ?? []).map((x) => (x.id === u.id ? u : x)))}
          onUnauthorized={onUnauthorized}
          onClose={() => setMutesOpen(false)}
        />
      )}
      {open && (
        <BackupModal
          key={open.s.id}
          server={open.s}
          backup={open.d}
          repo={backupRepoStat(open.d.repo_dest, servers ?? [], open.s)}
          dest={backupDest(open.s, servers ?? [])}
          canManage={!isViewer}
          initialSec={linkSec.id === open.s.id ? linkSec.sec : null}
          onChanged={load}
          onClose={() => {
            setOpenId(null)
            setLinkSec({ id: null, sec: null })
          }}
          onReinstall={() => {
            setOpenId(null)
            setLinkSec({ id: null, sec: null })
            setSetupSrv(open.s)
          }}
          onOpenDest={(d) => {
            setOpenId(null)
            setLinkSec({ id: null, sec: null })
            if (d.last_report?.backup_server?.present) setOpenSrvId(d.id)
            else window.location.assign(`?server=${d.id}`)
          }}
        />
      )}
      {openMirror && (
        <MirrorModal
          key={openMirror.id}
          server={openMirror}
          servers={servers ?? []}
          canAct={isAdmin}
          onChanged={load}
          onClose={() => {
            setOpenSrvId(null)
            setLinkSrvSec({ id: null, sec: null })
          }}
        />
      )}
      {openSrv && (
        <BackupServerModal
          key={`${openSrv.s.id}:${linkSrvSec.id === openSrv.s.id ? linkSrvSec.sec ?? '' : ''}`}
          server={openSrv.s}
          info={openSrv.d}
          servers={servers ?? []}
          canAct={!isViewer}
          initialSec={linkSrvSec.id === openSrv.s.id ? linkSrvSec.sec : null}
          onChanged={load}
          onMoveStorage={() => setMoveSrvId(openSrv.s.id)}
          underlay={moveSrvId !== null}
          onClose={() => {
            setOpenSrvId(null)
            setLinkSrvSec({ id: null, sec: null })
          }}
        />
      )}
      {setupSrv && (
        <BackupSetupModal
          server={setupSrv}
          backupServers={srvHosts.map((h) => h.s)}
          onClose={() => setSetupSrv(null)}
          onDone={() => { setSetupSrv(null); load() }}
        />
      )}
      {covSrv && (
        <NodeCoverageModal server={covSrv} canManage={!isViewer}
          initialSec={linkSec.id === covSrv.id ? linkSec.sec : null}
          onChanged={load}
          onClose={() => {
            setCovId(null)
            setLinkSec({ id: null, sec: null })
          }} />
      )}
      {deploySrv && (
        <DeployServerModal
          key={`backup-deploy-${deploySrv.id}`}
          server={deploySrv}
          move={moveSrvId !== null}
          onClose={() => { setDeploySrvId(null); setMoveSrvId(null) }}
          onRefresh={load}
        />
      )}
    </div>
  )
}
