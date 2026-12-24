import { heardList, mergeList, type LiveSpec } from './formDiff'

type T = (k: string, p?: Record<string, string | number>) => string

// Пути бэкапа ноды: режим и список каждого режима, по пути в строке. Правят список выбранного режима
export type BackupPaths = { mode: 'include' | 'exclude'; include: string; exclude: string }
export const pathLines = (text: string) => text.split('\n').map((x) => x.trim()).filter(Boolean)
const sorted = (text: string) => [...new Set(pathLines(text))].sort().join('\n')
const mergeText = (mine: string, base: string, fresh: string) =>
  mergeList(pathLines(mine), pathLines(base), pathLines(fresh)).join('\n')
const heardText = (now: string, hist: string[], fresh: string) =>
  heardList(pathLines(now), hist.map(pathLines), pathLines(fresh)).join('\n')

export const PATHS: LiveSpec<BackupPaths> = {
  norm: (p) => [p.mode, sorted(p.include), sorted(p.exclude)].join('\n\n'),
  shown: (p) => [p.mode, sorted(p[p.mode])].join('\n\n'),
  merge: (mine, base, fresh) => ({
    mode: mine.mode,
    include: mergeText(mine.include, base.include, fresh.include),
    exclude: mergeText(mine.exclude, base.exclude, fresh.exclude),
  }),
  heard: (now, hist, fresh) => ({
    mode: hist.some((h) => h.mode === fresh.mode) ? now.mode : fresh.mode,
    include: heardText(now.include, hist.map((h) => h.include), fresh.include),
    exclude: heardText(now.exclude, hist.map((h) => h.exclude), fresh.exclude),
  }),
}

// Вопрос перед записью путей: что именно добавится в список и что из него уйдет. Одно число не
// показывало, что вместе со своей правкой уходит и чужой путь
const SHOW = 12
export function pathsQuestion(next: BackupPaths, now: BackupPaths, t: T): string {
  const list = pathLines(next[next.mode])
  const was = pathLines(now[next.mode])
  const block = (label: string, xs: string[]) => 
    xs.length ? [label, ...xs.slice(0, SHOW), ...(xs.length > SHOW ? [t('и еще {n}', { n: xs.length - SHOW })] : [])].join('\n') : ''
  const switched = next.mode !== now.mode
  return [
    t('Применить новый список путей ({mode}, {n} шт.)?', { mode: next.mode, n: list.length }),
    switched && t('Режим меняется: {a} -> {b}.', { a: now.mode, b: next.mode }),
    // при смене режима действует весь новый список, а не разница с прежним того же режима
    block(switched ? t('В списке:') : t('Добавятся:'), switched ? list : list.filter((x) => !was.includes(x))),
    block(t('Уйдут:'), was.filter((x) => !list.includes(x))),
  ].filter(Boolean).join('\n\n')
}
