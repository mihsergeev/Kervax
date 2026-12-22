// Режим алертов сервера (backend app/alert_mode.py): о чем режим молчит, того нет на главной, в карточке
// оно серым с пометкой. Пометки dev ставит бэкенд (alert_mode.mark), файл с ними - первым аргументом;
// Docker, docker-сокет и бэкапы фронт считает сам. Гоняет backend/tests/test_alert_mode_front.py
import { readFileSync } from 'node:fs'
import type { AlertMode, Server, ServerProblem } from '../src/api'
import { hushItems, markMuted, type SecInfo, type SecItem } from '../src/cardLayout'
import { backupProblems, dockerProblems } from '../src/sectionIssues'
import { srvIssues, srvMuted } from '../src/serverUtils'

const probs = JSON.parse(readFileSync(process.argv[2], 'utf8')) as Record<AlertMode, ServerProblem[]>
const t = (k: string, p?: Record<string, string | number>) =>
  Object.entries(p ?? {}).reduce((s, [n, v]) => s.replace(`{${n}}`, String(v)), k)
const srv = (mode: AlertMode) =>
  ({
    id: 1, name: 'srv-a', online: true, last_seen: '2026-12-18T12:00:00Z', alert_mutes: [], alert_snoozes: {},
    alert_mode: mode, problems: probs[mode], docker_alerts: { app: 'down' }, docker_exposed: [{ name: 'proxy' }],
    last_report: {
      docker: { present: true, access: true, containers: [{ name: 'app', state: 'exited' }] },
      backup: { present: true, configured: true, metric_present: true, success: 0, last_backup_ts: Date.now() / 1000 },
    },
  }) as unknown as Server

const one = (mode: AlertMode) => {
  const s = srv(mode)
  const items: Record<string, SecItem[]> = { runs: [{ level: 2, text: 'бэкап упал' }] }
  const info: Record<string, SecInfo> = { runs: { level: 0, n: 0, line: 'ok' } }
  markMuted(info, hushItems(items, mode === 'prod' ? undefined : mode), t)
  return {
    home: srvIssues(s, t).map((i) => `${i.kind}${i.level}`),
    grey: srvMuted(s, t).map((i) => [`${i.kind}${i.level}`, i.dev]),
    docker: dockerProblems([s], t).map((p) => p.key),
    backup: backupProblems([s], t).map((p) => p.key),
    card: info.runs.line,
    left: Object.keys(items).length,
  }
}
console.log(JSON.stringify({ prod: one('prod'), dev: one('dev'), critical: one('critical') }))
