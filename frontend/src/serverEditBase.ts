import type { ServerEditForm } from './ServerEdit'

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
