// Окно правки против данных, которые за это время поменяли в другом месте: уходит только измененное,
// связанные поля монитора - вместе, чужое добавленное в списках не пропадает, поле рядом с живыми
// данными идет за ними, пока его не трогали. И счет запущенного: молчащая нода в него не входит, а
// копирование без буфера обмена не говорит "скопировано". Гоняет backend/tests/test_form_diff_front.py
import type { CheckForm, Server } from '../src/api'
import { checkPatch } from '../src/checkPatch'
import { copyText } from '../src/clipboard'
import { changedFields, liveOf, liveSaved, liveStep, mergeList, rebase } from '../src/formDiff'
import type { ServerEditForm } from '../src/ServerEdit'
import { serverPatch } from '../src/serverEditBase'
import { dockerCount, fmtSpan, kubeCount } from '../src/serverUtils'

const srv = {
  name: 'web-1', group_name: 'Production', agent_ip: '', access_ip: '', agent_source_ips: '', cpu_alert_percent: 90,
  mem_alert_percent: 90, disk_alert_percent: 85, disk_warn_percent: 80, disk_crit_percent: 95, disk_autofix: false,
  temp_alert_c: 85, conntrack_alert_percent: 80, db_conn_alert_percent: 80, web_5xx_alert_percent: 5,
  kube_expiry_warn_days: '7, 1', disk_temp_alert_c: 60, alert_mutes: [], offline_after_seconds: 90, alert_sustain_min: 5,
  relay_enabled: false, relay_port: 0, gre_enabled: false, skip_kervax_updates: false, alert_mode: 'prod',
} as ServerEditForm
const sent = (x: Partial<ServerEditForm>) => changedFields(serverPatch({ ...srv, ...x }), serverPatch(srv))
const server = {
  none: sent({}),
  one: sent({ temp_alert_c: 70 }),
  sameText: sent({ kube_expiry_warn_days: '7,1', name: ' web-1 ' }),
  // пустое число не уходит вовсе: прежнее значение остается
  empty: JSON.parse(JSON.stringify(sent({ cpu_alert_percent: NaN, mem_alert_percent: 80 }))),
}

const mon = {
  name: 'shop', type: 'http', target: 'https://shop.example.test', port: 0, dns_type: 'A', dns_server: '', interval_seconds: 60,
  group_name: 'Production', method: 'GET', keyword_up: '', keyword_down: '', probe_local: false, check_locations: true,
  location_ids: null, auth_method: 'none', auth_user: '', auth_pass: '', alert_mutes: ['down'], enabled: true,
} as CheckForm
const patch = (x: Partial<CheckForm>, mutes: string[] = ['down']) => checkPatch({ ...mon, ...x }, mon, { alert_mutes: mutes })
const monitor = {
  none: patch({}),
  one: patch({ degraded_ms: 900 }),
  target: patch({ target: 'https://new.example.test' }),
  local: patch({ probe_local: true, check_locations: false }),
  auth: patch({ auth_user: 'ops' }),
  // заглушенное за это время в другом месте остается, снятое здесь снимается
  mutes: patch({ alert_mutes: ['ssl'] }, ['down', 'domain']),
}

const lists = {
  add: mergeList(['a', 'b'], ['a'], ['a', 'c']),
  del: mergeList([], ['a'], ['a', 'c']),
  goneThere: mergeList(['a', 'b'], ['a', 'b'], ['b']),
  both: mergeList(['a', 'x'], ['a'], ['a', 'x']),
  untouched: mergeList(['a'], ['a'], ['c', 'a']),
}

// поле рядом с живыми данными
const id = (x: string) => x
let follow = liveOf('03:20', id)
follow = liveStep(follow, '05:45', id)
let mine = { ...liveOf('03:20', id), v: '04:00' }
mine = liveStep(mine, '05:45', id)
const done = liveSaved({ ...liveOf('03:20', id), v: '04:00' }, id)
const live = {
  follow: follow.v,
  mine: [mine.v, mine.base],
  saved: done.v !== done.base, // записано: до следующего отчета не "несохраненное"
  reported: liveStep(done, '04:00', id).v,
}

const node = (online: boolean, running: number, pods: number) => ({
  online,
  last_report: {
    docker: { present: true, access: true, containers: Array.from({ length: running }, () => ({ state: 'running' })) },
    kube: { present: true, access: true, pods: [
      ...Array.from({ length: pods }, () => ({ phase: 'Running', ready: true })),
      { phase: 'Running', ready: false }, { phase: 'Succeeded' }] },
  },
}) as unknown as Server
const fleet = [node(true, 3, 2), node(false, 5, 4)]
const d = dockerCount(fleet)
const k = kubeCount(fleet)
const counts = {
  docker: [d.hosts.length, d.live.length, d.running],
  kube: [k.hosts.length, k.live.length, k.running, k.active],
}

const ago = (s: number) => fmtSpan(new Date(Date.now() - s * 1000).toISOString())
const span = [ago(20), ago(5 * 60 + 5), ago(3 * 3600 + 5)]

const clip = async () => {
  const g = globalThis as { navigator?: unknown }
  const put = (x: unknown) => Object.defineProperty(g, 'navigator', { value: x, configurable: true })
  put({}) // панель по http: буфера обмена нет
  const none = await copyText('x')
  put({ clipboard: { writeText: () => Promise.reject(new Error('denied')) } })
  const denied = await copyText('x')
  let got = ''
  put({ clipboard: { writeText: async (s: string) => { got = s } } })
  return { none, denied, ok: await copyText('cmd'), got }
}

clip().then((clipboard) =>
  console.log(JSON.stringify({
    server, monitor, lists, live, counts, span, clipboard,
    // набранное, пока шла запись, остается, остальное - из ответа
    rebase: rebase({ chat: '-2', flood: 6 }, { chat: '-1', flood: 6 }, { chat: '-1', flood: 20 }),
  })),
)
