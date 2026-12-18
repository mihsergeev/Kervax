// Сервисные алерты сервера молчат (backend app/alert_category.py): строки сервисных видов уходят с
// главной (srvIssues) в заглушенные (srvMuted, svc), devops остаются. Заглушка - вывод бэкенда
// (alert_category.view), файл - первым аргументом: список видов фронт не держит.
// Гоняет backend/tests/test_services_mute_front.py
import { readFileSync } from 'node:fs'
import type { Server, ServerProblem, ServicesMuted } from '../src/api'
import { srvIssues, srvMuted, srvMutesNow, srvServicesMuted } from '../src/serverUtils'

const muted = JSON.parse(readFileSync(process.argv[2], 'utf8')) as ServicesMuted
const t = (k: string) => k
const p = (kind: string, level: number, text: string, mute = kind): ServerProblem => ({ kind, level, text, sec: '', mute })
const srv = (m: ServicesMuted | null, extra: Partial<Server> = {}) =>
  ({
    id: 1, name: 'srv-a', online: true, last_seen: '2026-12-18T12:00:00Z', alert_mutes: [], alert_snoozes: {},
    problems: [
      p('kube_restarts', 2, 'под перезапускается qa/rabbitmq'),
      p('web_5xx', 2, '0.7% запросов с ошибкой 5xx'),
      p('db_health', 2, 'транзакция висит 31 мин'),
      p('disk', 3, 'диск 97%'),
      p('mem', 2, 'RAM 95%'),
      // юниты: демон Docker - инфраструктура (keep), юнит приложения - сервисный
      p('units', 2, 'docker.service: exit-code', 'unit:docker.service'),
      p('units', 2, 'app-worker.service: exit-code', 'unit:app-worker.service'),
    ],
    services_muted: m,
    ...extra,
  }) as unknown as Server

const kinds = (xs: { kind?: string; mute?: string }[]) => xs.map((x) => x.kind === 'units' ? x.mute : x.kind).sort()
const on = srv(muted)
const expired = srv({ ...muted, until: '2000-01-01T00:00:00Z' })
// заглушка и снуз вида вместе: строка заглушена снузом, а не только сервисной заглушкой
const both = srv(muted, { alert_snoozes: { db_health: '2999-01-01T00:00:00Z' } })

console.log(JSON.stringify({
  off_issues: kinds(srvIssues(srv(null), t)),
  on_issues: kinds(srvIssues(on, t)),
  on_muted: srvMuted(on, t).map((i) => [i.kind === 'units' ? i.mute : i.kind, !!i.svc]).sort(),
  expired_issues: kinds(srvIssues(expired, t)),
  expired_active: srvServicesMuted(expired),
  own_mutes: [...srvMutesNow(on, false)],
  all_has_kube: srvMutesNow(on).has('kube_restarts'),
  all_has_disk: srvMutesNow(on).has('disk'),
  both_muted: srvMuted(both, t).map((i) => [i.kind === 'units' ? i.mute : i.kind, !!i.svc]).sort(),
}))
