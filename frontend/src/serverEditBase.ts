import type { Server } from './api'
import type { ServerEditForm } from './ServerEdit'

// форма окна правки из сервера списка или ответа на запись
export const serverForm = (s: Server): ServerEditForm => ({
  name: s.name,
  group_name: s.group_name,
  agent_ip: s.agent_ip ?? '',
  access_ip: s.access_ip ?? '',
  agent_source_ips: (s.agent_source_ips ?? []).join('\n'),
  cpu_alert_percent: s.cpu_alert_percent,
  mem_alert_percent: s.mem_alert_percent,
  disk_alert_percent: s.disk_alert_percent,
  disk_warn_percent: s.disk_warn_percent,
  disk_crit_percent: s.disk_crit_percent,
  disk_autofix: !!s.disk_autofix,
  temp_alert_c: s.temp_alert_c,
  conntrack_alert_percent: s.conntrack_alert_percent,
  db_conn_alert_percent: s.db_conn_alert_percent,
  web_5xx_alert_percent: s.web_5xx_alert_percent ?? 0.05,
  kube_expiry_warn_days: (s.kube_expiry_warn_days ?? []).join(', '),
  disk_temp_alert_c: s.disk_temp_alert_c,
  alert_mutes: s.alert_mutes ?? [],
  offline_after_seconds: s.offline_after_seconds,
  alert_sustain_min: Math.round((s.alert_sustain_seconds ?? 900) / 60),
  relay_enabled: !!s.relay_enabled,
  relay_port: s.relay_port ?? 0,
  gre_enabled: !!s.gre_enabled,
  alert_mode: s.alert_mode ?? 'prod',
  skip_kervax_updates: !!s.skip_kervax_updates,
})

// Эталоны окна правки сервера: с ними сравнивается форма, и мьюты, "пропуск обновлений", адрес
// подключения, ретранслятор и GRE уходят, только если их в окне поменяли. Иначе правка, сделанная
// за это время в другом месте, затиралась бы старым значением формы.
// На открытии эталон - сервер из списка. Настройки записаны, а окно осталось открытым (заметка,
// отказ ретранслятора или GRE): эталон сдвигается на записанное. Список перечитывается с задержкой,
// и без сдвига повторное "Сохранить" сравнивало бы с открытием и молча не отправило бы откат правки
export type ServerEditBase = {
  mutes: string[] // мьюты, которые человек видел в окне: на открытии и в каждой записанной форме
  skip: boolean
  accessIp: string
  relay: boolean
  relayPort: number
  gre: boolean
}

type Listed = {
  alert_mutes?: string[] | null
  skip_kervax_updates?: boolean
  access_ip?: string | null
  relay_enabled?: boolean
  relay_port?: number
  gre_enabled?: boolean
}

export const serverEditBase = (s: Listed): ServerEditBase => ({
  mutes: s.alert_mutes ?? [],
  skip: !!s.skip_kervax_updates,
  accessIp: (s.access_ip ?? '').trim(),
  relay: !!s.relay_enabled,
  relayPort: s.relay_port ?? 0,
  gre: !!s.gre_enabled,
})

// остальные настройки, как они уходят в PATCH. Отправляется разница этого у формы и у записанной
// формы (changedFields): пороги, группа и адреса, которые поменяли в другом месте, пока окно было
// открыто, остаются. Пустое число окно не отправляет (emptyNumbers); дробь в целом пороге округляется
const int = (x: number) => (Number.isFinite(x) ? Math.round(x) : undefined)
export const serverPatch = (form: ServerEditForm) => ({
  name: form.name.trim(),
  group_name: form.group_name.trim(),
  agent_ip: form.agent_ip.trim(),
  agent_source_ips: form.agent_source_ips.split(/\r?\n/).map((ip) => ip.trim()).filter(Boolean),
  cpu_alert_percent: int(form.cpu_alert_percent),
  mem_alert_percent: int(form.mem_alert_percent),
  disk_alert_percent: int(form.disk_alert_percent),
  disk_warn_percent: int(form.disk_warn_percent),
  disk_crit_percent: int(form.disk_crit_percent),
  disk_autofix: form.disk_autofix,
  temp_alert_c: int(form.temp_alert_c),
  conntrack_alert_percent: int(form.conntrack_alert_percent),
  db_conn_alert_percent: int(form.db_conn_alert_percent),
  web_5xx_alert_percent: Number.isFinite(form.web_5xx_alert_percent) ? form.web_5xx_alert_percent : undefined,
  kube_expiry_warn_days: form.kube_expiry_warn_days.split(/[^0-9]+/).filter(Boolean).map(Number),
  disk_temp_alert_c: int(form.disk_temp_alert_c),
  offline_after_seconds: int(form.offline_after_seconds),
  alert_sustain_seconds: Number.isFinite(form.alert_sustain_min) ? Math.max(0, Math.round(form.alert_sustain_min * 60)) : undefined,
  alert_mode: form.alert_mode,
})

// стертое число (NaN): окно не сохраняет, пока его не введут, - иначе поле молча оставалось прежним.
// Значение - раздел окна, где это поле. Пустой порт ретранслятора - это порт по умолчанию
const NUM_AREA = {
  offline_after_seconds: 'srv',
  alert_sustain_min: 'load', cpu_alert_percent: 'load', mem_alert_percent: 'load', temp_alert_c: 'load',
  disk_warn_percent: 'disk', disk_alert_percent: 'disk', disk_crit_percent: 'disk', disk_temp_alert_c: 'disk',
  conntrack_alert_percent: 'net', web_5xx_alert_percent: 'web', db_conn_alert_percent: 'db',
} as const
export const emptyNumbers = (form: ServerEditForm): { key: string; area: string }[] =>
  Object.entries(NUM_AREA).filter(([k]) => !Number.isFinite(form[k as keyof typeof NUM_AREA])).map(([key, area]) => ({ key, area }))

// что отправить: relay и gre - отдельными запросами, null - их не трогали
export type ServerEditSend = {
  alert_mutes: string[]
  skip_kervax_updates?: boolean
  access_ip?: string | null
  relay: { enabled: boolean; port: number } | null
  gre: boolean | null
}

// listedMutes - мьюты сервера из списка: поверх них, а не эталона, чтобы заглушенное за это время в
// другом месте не пропало. Мьют, который человек видел в окне и снял, снимается
export function serverEditSend(form: ServerEditForm, base: ServerEditBase, listedMutes: string[], windows: boolean): ServerEditSend {
  const was = new Set(base.mutes)
  const keep = new Set(form.alert_mutes)
  const ip = form.access_ip.trim()
  // пустое поле порта (NaN) уходит как 0, с ним и сравнивается: иначе каждое "Сохранить" слало бы ретранслятор снова
  const relay = form.relay_enabled !== base.relay || (form.relay_enabled && (form.relay_port || 0) !== base.relayPort)
  return {
    alert_mutes: [...new Set([...listedMutes.filter((k) => keep.has(k) || !was.has(k)), ...form.alert_mutes])],
    skip_kervax_updates: form.skip_kervax_updates === base.skip ? undefined : form.skip_kervax_updates,
    access_ip: windows && ip !== base.accessIp ? ip || null : undefined,
    relay: relay ? { enabled: form.relay_enabled, port: form.relay_port || 0 } : null,
    gre: form.gre_enabled !== base.gre ? form.gre_enabled : null,
  }
}

// записанное становится эталоном. step - какой запрос прошел: patch - настройки (мьюты, пропуск
// обновлений, адрес), relay и gre - свои запросы. Мьюты эталона копятся: мьют, снятый первой записью,
// в еще не перечитанном списке есть, и без него в эталоне вторая запись вернула бы его
export function savedBase(base: ServerEditBase, form: ServerEditForm, send: ServerEditSend, step: 'patch' | 'relay' | 'gre'): ServerEditBase {
  if (step === 'patch')
    return {
      ...base,
      mutes: [...new Set([...base.mutes, ...form.alert_mutes])],
      skip: send.skip_kervax_updates ?? base.skip,
      accessIp: send.access_ip === undefined ? base.accessIp : send.access_ip ?? '',
    }
  if (step === 'relay') return send.relay ? { ...base, relay: send.relay.enabled, relayPort: send.relay.port } : base
  return send.gre === null ? base : { ...base, gre: send.gre }
}

// записанная форма - снимок "сохранено" окна (ServerEditModal savedSnap). prev - записанная до этого
// (на открытии - форма открытия). После PATCH ретранслятор и GRE, если их меняли, еще прежние: отказал
// ретранслятор - его правка и все, что после, остаются несохраненными, а откат записанного PATCH
// (снятый обратно "пропуск обновлений") виден как правка и уходит
export function savedForm(prev: ServerEditForm, form: ServerEditForm, send: ServerEditSend, step: 'patch' | 'relay' | 'gre'): ServerEditForm {
  if (step === 'patch')
    return {
      ...form,
      ...(send.relay ? { relay_enabled: prev.relay_enabled, relay_port: prev.relay_port } : {}),
      ...(send.gre !== null ? { gre_enabled: prev.gre_enabled } : {}),
    }
  if (step === 'relay') return { ...prev, relay_enabled: form.relay_enabled, relay_port: form.relay_port }
  return { ...prev, gre_enabled: form.gre_enabled }
}
