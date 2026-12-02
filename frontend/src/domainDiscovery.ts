import { useSyncExternalStore } from 'react'
import type { Discovered } from './api'

// Keep the suggestion filter aligned with _adopt_problem in the checks API.
export function adoptable(domain: string): boolean {
  return domain.includes('.') && !domain.includes('*') && !domain.startsWith('~') && !/[ \t,;\\]/.test(domain)
}

export function newDiscoveredDomains(found: Discovered | null) {
  if (!found) return []
  const ignored = new Set(found.ignored)
  return found.domains.filter(({ domain }) =>
    adoptable(domain) && !Object.hasOwn(found.hosts, domain) && !ignored.has(domain),
  )
}

const preferenceKey = (username: string) => `kervax_home_domain_suggestions:${username}`

export function domainSuggestionsEnabled(username: string) {
  try {
    return localStorage.getItem(preferenceKey(username)) !== 'off'
  } catch {
    return true
  }
}

export function setDomainSuggestionsEnabled(username: string, enabled: boolean) {
  try {
    if (enabled) localStorage.removeItem(preferenceKey(username))
    else localStorage.setItem(preferenceKey(username), 'off')
  } catch {
    // Without storage the choice lasts until the page is reloaded.
    fallback.set(username, enabled)
  }
  for (const listener of listeners) listener()
}

// One source for the home block, the Checks page and the interface settings window: every reader
// subscribes here, so a change in one place shows up in the others at once (other tabs via storage)
const listeners = new Set<() => void>()
const fallback = new Map<string, boolean>()

function subscribe(listener: () => void) {
  listeners.add(listener)
  window.addEventListener('storage', listener)
  return () => {
    listeners.delete(listener)
    window.removeEventListener('storage', listener)
  }
}

export function useDomainSuggestionsEnabled(username: string): [boolean, (enabled: boolean) => void] {
  const enabled = useSyncExternalStore(subscribe, () => fallback.get(username) ?? domainSuggestionsEnabled(username))
  return [enabled, (value: boolean) => setDomainSuggestionsEnabled(username, value)]
}
