// Известные проблемы по именам: лежавшее при подключении сервера - в сером блоке главной с началом и
// пометкой, сломавшееся потом - среди поломок. Гоняет backend/tests/test_known_front.py
import type { Server } from '../src/api'
import { knownItems } from '../src/KnownDialog'
import { uiLocale } from '../src/i18n'
import { dockerProblems } from '../src/sectionIssues'
import { knownMeta, knownText, srvIssues, srvKnown } from '../src/serverUtils'

const t = (k: string, p?: Record<string, string | number>) =>
  Object.entries(p ?? {}).reduce((s, [n, v]) => s.replace(`{${n}}`, String(v)), k)
const mark = { text: 'было при подключении', by: 'admin', at: '2026-12-18T12:00:00Z', until: null, onboard: true, level: 2 }
const s = {
  id: 1, name: 'srv-a', online: true, last_seen: '2026-12-18T12:00:00Z', alert_mutes: [], alert_snoozes: {},
  docker_alerts: { app: 'down', db: 'down' },
  problems: [
    { kind: 'queue', level: 2, text: 'переполнены очереди: mail (700)', sec: 'queues', mute: 'queue', fresh: true },
    { kind: 'queue', level: 2, text: 'переполнены очереди: jobs (500)', sec: 'queues', mute: 'queue' },
  ],
  known_issues: {
    docker_down: { ...mark, sig: ['app'], since: '2026-12-10T12:00:00Z' },
    queue: { ...mark, sig: ['mq|//jobs'], since: '2026-12-11T12:00:00Z' },
  },
  last_report: { docker: { present: true, access: true, containers: [{ name: 'app', state: 'exited' }, { name: 'db', state: 'exited' }] } },
} as unknown as Server

console.log(JSON.stringify({
  docker: dockerProblems([s], t).map((p) => p.text),
  broken: srvIssues(s, t).map((i) => i.text),
  known: srvKnown(s, t).map((i) => [i.text, i.section ?? '', knownText(i.known, t)]),
  since: knownMeta(s.known_issues!.docker_down, t) === `с ${new Date('2026-12-10T12:00:00Z').toLocaleDateString(uiLocale())}, admin`,
  card: knownItems(s, t).map((x) => x.label),
}))
