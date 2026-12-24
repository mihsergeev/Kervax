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

// дефолтный exclude-список (синхронен с бэкендом) — бэкапим «/» кроме мусора.
// НЕ исключаем данные: /etc /home /root /srv /opt /var/www /var/lib/<БД> /lib65 и
// /var/lib/docker/volumes (тома) бэкапятся. Исключаем только псевдо-ФС, temp/кэш,
// переустанавливаемое из пакетов и слои образов контейнеров (тянутся из реестра).
export const DEFAULT_EXCLUDES = [
  // псевдо-ФС (не файлы)
  '/proc', '/sys', '/dev', '/run', '/var/lib/lxcfs',
  // temp / кэш / мусор
  '/tmp', '/var/tmp', '/var/cache', '/var/lib/apt/lists', '/var/lib/systemd/coredump', '/lost+found',
  // swap
  '/swapfile', '/swap.img',
  // переустанавливаемое из пакетов
  '/usr', '/boot', '/snap', '/lib/modules', '/lib/firmware',
  // слои образов docker/containerd (регенерируются; тома /var/lib/docker/volumes НЕ трогаем)
  '/var/lib/docker/overlay2', '/var/lib/docker/containers', '/var/lib/docker/tmp',
  '/var/lib/docker/buildkit', '/var/lib/containerd',
  // точки монтирования внешних/сменных носителей и логи
  '/mnt', '/media', '/var/log',
]

// Вопрос перед записью путей: что именно добавится в список и что из него уйдет. Одно число не
// показывало, что вместе со своей правкой уходит и чужой путь. Свои пути названы все, а в длинном
// списке стандартные исключения - числом: их больше, чем строк в окне браузера, и своих за ними не видно
const LINES = 12
// lost - записано ли прошлое, неизвестно: разницу считать не с чем, и список назван целиком
export function pathsQuestion(next: BackupPaths, now: BackupPaths, t: T, lost = false): string {
  const list = pathLines(next[next.mode])
  const was = pathLines(now[next.mode])
  const std = new Set(next.mode === 'exclude' ? DEFAULT_EXCLUDES : [])
  const block = (label: string, xs: string[]) => {
    if (!xs.length) return ''
    const own = xs.length > LINES ? xs.filter((x) => !std.has(x)) : xs
    return [
      label, own.join(own.length > LINES ? ', ' : '\n'),
      own.length < xs.length && t('стандартные исключения: {n}', { n: xs.length - own.length }),
    ].filter(Boolean).join('\n')
  }
  if (lost) {
    const own = list.filter((x) => !std.has(x))
    const rest = list.filter((x) => std.has(x))
    return [
      t('Применить новый список путей ({mode}, {n} шт.)?', { mode: next.mode, n: list.length }),
      t('Записано ли прошлое изменение, пока неизвестно. На ноде останется только этот список:'),
      own.join(own.length > LINES ? ', ' : '\n'), rest.join(', '),
    ].filter(Boolean).join('\n\n')
  }
  const switched = next.mode !== now.mode
  return [
    t('Применить новый список путей ({mode}, {n} шт.)?', { mode: next.mode, n: list.length }),
    switched && t('Режим меняется: {a} -> {b}.', { a: now.mode, b: next.mode }),
    !switched && block(t('Добавятся:'), list.filter((x) => !was.includes(x))),
    block(t('Уйдут:'), was.filter((x) => !list.includes(x))),
    // и список целиком: по нему видно путь, которого панель не знает
    block(t('В списке:'), list),
  ].filter(Boolean).join('\n\n')
}
