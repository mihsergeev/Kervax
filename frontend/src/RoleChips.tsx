import type { KeyboardEvent, ReactNode } from 'react'
import type { Server, VpnSvc } from './api'
import { quietMode } from './serverUtils'
import type { TFn } from './mutes'
import { activateHomeRow } from './homeKeyboard'

// Роли сервера рядом с именем в списке и в шапке карточки: бэкап-сервер, ретранслятор (и нода за
// ним), Kubernetes, LLM, VPN. Вид как у плашки GPU: рамка и заливка своего спокойного цвета с иконкой.
// Цвета не статусные (зеленый, желтый, красный) и не синий групп, стили .role-* в App.css

const svg = (body: ReactNode) => (
  <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.2" strokeLinecap="round" strokeLinejoin="round" aria-hidden>
    {body}
  </svg>
)

const ICON = {
  legacy: svg(
    <>
      <rect x="3" y="5" width="18" height="14" rx="2" />
      <path d="m7 9 3 3-3 3m6 0h4" />
    </>,
  ),
  // база данных: хранилище бэкапов
  backup: svg(
    <>
      <ellipse cx="12" cy="5.5" rx="8" ry="3" />
      <path d="M4 5.5v13c0 1.66 3.58 3 8 3s8-1.34 8-3v-13" />
      <path d="M4 12c0 1.66 3.58 3 8 3s8-1.34 8-3" />
    </>,
  ),
  // мачта с волнами: прокси для агентов
  relay: svg(
    <>
      <path d="M12 12v9" />
      <circle cx="12" cy="10" r="1.6" />
      <path d="M8.5 13.5a5 5 0 0 1 0-7M15.5 6.5a5 5 0 0 1 0 7" />
      <path d="M5.6 16.4a9 9 0 0 1 0-12.8M18.4 3.6a9 9 0 0 1 0 12.8" />
    </>,
  ),
  // штурвал Kubernetes одним цветом
  kube: svg(
    <>
      <circle cx="12" cy="12" r="7.5" />
      <circle cx="12" cy="12" r="2" />
      <path d="M12 2.5v7.5M12 14v7.5M2.5 12H10M14 12h7.5M5.3 5.3l5.3 5.3M13.4 13.4l5.3 5.3M18.7 5.3l-5.3 5.3M10.6 13.4l-5.3 5.3" />
    </>,
  ),
  // щит с замком: раздает VPN или прокси
  vpn: svg(
    <>
      <path d="M12 2.5l7.5 3v5.5c0 4.7-3.2 8.6-7.5 10.5C7.7 19.6 4.5 15.7 4.5 11V5.5z" />
      <rect x="9" y="10.5" width="6" height="5" rx="1" />
      <path d="M10.3 10.5V9a1.7 1.7 0 0 1 3.4 0v1.5" />
    </>,
  ),
  // искра: языковая модель
  llm: svg(<path d="M12 3l1.9 5.6L19.5 10.5l-5.6 1.9L12 18l-1.9-5.6L4.5 10.5l5.6-1.9z" />),
}

function Chip({ role, icon, title, onClick, children }: {
  role: string; icon?: ReactNode; title: string; onClick?: () => void; children: ReactNode
}) {
  return (
    <span
      className={`role-chip role-${role}${onClick ? ' clickable' : ''}`}
      title={title}
      onClick={onClick && ((e) => { e.stopPropagation(); onClick() })}
      {...(onClick && { role: 'button', tabIndex: 0, onKeyDown: (e: KeyboardEvent<HTMLElement>) => activateHomeRow(e, onClick) })}
    >
      {icon}
      <span className="role-chip-t">{children}</span>
    </span>
  )
}

// Строка подсказки про один VPN-сервис: где стоит, порты, клиенты
function vpnLine(m: VpnSvc, t: TFn): string {
  const where = [m.src.join(', '), m.ports.map((p) => p.toUpperCase().split('/').reverse().join(' ')).join(', ')]
    .filter(Boolean).join(', ')
  const head = m.short !== m.label ? `${m.label} (${m.short})` : m.label
  const cl = m.n != null
    ? t('клиентов {n}, на связи {on}', { n: m.n, on: m.on })
    : m.helper ? t('на связи {on}', { on: m.on }) : ''
  const extra = m.exit ? t('выход в интернет для меша (exit node)') : m.routes?.length ? t('отдает в меш: {list}', { list: m.routes.join(', ') }) : ''
  return [`${head}: ${where}`, cl, extra].filter(Boolean).join(', ')
}

// Режим алертов, если он не обычный (backend app/alert_mode.py): в списке и в шапке карточки
export function ModeChip({ s, t }: { s: Server; t: TFn }) {
  const mode = quietMode(s)
  if (!mode) return null
  return (
    <span className="type-chip dev-chip" title={mode === 'critical'
      ? t('Алерты только об авариях: не на связи, диск на критичном пороге, отказ диска или RAID, раздел только для чтения, кончилась память сервера')
      : t('Сервер разработки: поведение приложений не будит алертами, инфраструктура - как обычно')}>
      {mode === 'critical' ? t('только аварии') : t('разработка')}
    </span>
  )
}

export function RoleChips({ s, servers, t, onRelay, onVpn, mesh }: {
  s: Server
  servers: Server[] // все серверы: имена нод за ретранслятором
  t: TFn
  onRelay?: () => void // клик по "ретранслятор": к его настройкам и состоянию
  onVpn?: () => void // клик по VPN: к разделу "VPN" карточки с клиентами
  mesh?: boolean // и участие в меше (Tailscale на обычной ноде): только в карточке, в списке шумит
}) {
  const out: ReactNode[] = []
  if (s.agent_version?.endsWith('-legacy'))
    out.push(<Chip key="legacy" role="legacy" icon={ICON.legacy} title={t('Легаси-агент с ручным обновлением')}>Legacy</Chip>)
  if (s.last_report?.backup_server?.present)
    out.push(<Chip key="backup" role="backup" icon={ICON.backup} title={t('Сервер бэкапов (rest-server)')}>{t('бэкап-сервер')}</Chip>)
  // Ретранслятор Kervax (app/relay.py): у самого - чьи агенты через него ходят (выбрали его в
  // команде установки, relay_via_id), у ноды за ним - через какой
  if (s.relay_enabled) {
    const names = servers.filter((x) => x.relay_via_id === s.id && x.id !== s.id).map((x) => x.name).sort()
    const tip = names.length
      ? t('Ретранслятор Kervax: через него ходят агенты: {list}', { list: names.join(', ') })
      : t('Ретранслятор Kervax, сейчас никто не ходит')
    out.push(
      <Chip key="relay" role="relay" icon={ICON.relay} onClick={onRelay}
        title={onRelay ? `${tip}\n${t('Нажмите: настройки и состояние ретранслятора')}` : tip}>
        {t('ретранслятор')}
      </Chip>,
    )
  } else {
    const via = s.relay_via_id ? servers.find((x) => x.id === s.relay_via_id) : undefined
    if (via)
      out.push(
        <Chip key="via" role="via" icon={ICON.relay} title={t('Агент ходит в панель через ретранслятор {name}', { name: via.name })}>
          {t('через ретранслятор {name}', { name: via.name })}
        </Chip>,
      )
  }
  const kube = s.last_report?.kube
  if (kube?.present)
    out.push(
      <Chip key="kube" role="kube" icon={ICON.kube}
        title={[t('Нода Kubernetes'), kube.flavor, kube.version].filter(Boolean).join(' ')}>
        {kube.flavor || 'k8s'}
      </Chip>,
    )
  if (s.llm?.length)
    out.push(
      <Chip key="llm" role="llm" icon={ICON.llm}
        title={t('Сервисы LLM: {list}', { list: [...new Set(s.llm.map((x) => x.model || x.engine_name || x.name))].join(', ') })}>
        LLM
      </Chip>,
    )
  // VPN и прокси, которые сервер раздает (app/vpn.py) - одной плашкой: AmneziaWG, VLESS, OpenVPN
  const vs = s.vpn?.svc ?? []
  const serve = vs.filter((m) => m.role === 'server')
  if (serve.length) {
    const tip = [...serve.map((m) => vpnLine(m, t)), onVpn ? t('Нажмите: раздел VPN в карточке') : ''].filter(Boolean).join('\n')
    out.push(
      <Chip key="vpn" role="vpn" icon={ICON.vpn} title={tip} onClick={onVpn}>
        {[...new Set(serve.map((m) => m.short))].join(', ')}
      </Chip>,
    )
  }
  // сам в меше или туннеле: VPN не раздает, тише - пунктиром, как нода за ретранслятором
  if (mesh)
    for (const m of vs.filter((x) => x.role === 'mesh'))
      out.push(
        <Chip key={`mesh-${m.k}`} role="mesh" icon={ICON.vpn} onClick={onVpn}
          title={m.guess
            ? t('Туннель {name} ({list}): раздает ли он VPN, скажет helper vpn-setup', { name: m.label, list: m.src.join(', ') })
            : t('{name} ({list}): сервер сам в меше или туннеле, VPN клиентам не раздает', { name: m.label, list: m.src.join(', ') })}>
          {m.label}
        </Chip>,
      )
  return <>{out}</>
}
