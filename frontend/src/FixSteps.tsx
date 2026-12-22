import { useEffect, useRef, useState, type ReactNode } from 'react'
import { useI18n } from './i18n'
import { toastError } from './toast'

// Готовые шаги "как исправить": текст словами и команда с кнопкой "Копировать". Команды собирает
// бэкенд под ноду, тексты - у вызывающего по id шага (обновления ОС, версии ПО, SSH и доступы,
// старый образ прокси, pg_stat_statements). alt - другой путь вместо шагов выше (черта "или"),
// undo - откат, выполнять не по порядку, а только если что-то не так (черта "откат").
export type FixStep = { id: string; cmd?: string; alt?: boolean; undo?: boolean }

// Команды сами говорят, вышло или нет: последняя строка вроде echo "образ заменен" || echo "НЕ
// ЗАМЕНЕНО: ...", sed, не нашедший строку, иначе молчит (бэкенд: compose_cmd.verdict). Фразы
// пишет бэкенд по-русски, английская панель показывает и копирует их по-английски. Новую фразу
// бэкенда - сюда и в словарь, тест backend/tests/test_fix_verdicts.py сверяет список
const ECHO = [
  'образ заменен',
  'НЕ ЗАМЕНЕНО: строка image другая, поправьте ее руками',
  'контейнер на новом образе',
  'НЕ ОБНОВЛЕН: контейнер на прежнем образе, смотрите вывод выше',
  'контейнер на свежем образе',
  'ОБРАЗ ТОТ ЖЕ: автор образа его еще не пересобрал',
  'репозиторий переведен',
  'НЕ ЗАМЕНЕНО: репозитория NodeSource в sources.list.d нет, поправьте руками',
  'nodejs новой версии',
  'НЕ ОБНОВЛЕН: nodejs прежней версии',
  'файл изменен',
  'НЕ ИЗМЕНЕНО: нужной строки в блоке сервиса нет, поправьте руками',
  'privileged снят',
  'НЕ СНЯТ: контейнер все еще privileged',
  'docker-сокета у контейнера нет',
  'НЕ УБРАН: docker-сокет все еще у контейнера',
  'pg_stat_statements добавлен',
  'НЕ ДОБАВЛЕНО: строка shared_preload_libraries другая, поправьте руками',
  'СТОП: метки контейнера не совпали с тем, что показывает панель, ничего не изменено',
  'НЕ НАЙДЕНО: файлов ключей этой учетки нет',
  'СТОП: контейнера с таким именем нет, а по меткам compose подходит не ровно один, ничего не изменено',
  'СТОП: папки проекта, compose-файла или env-файла на месте нет, ничего не изменено',
  'СТОП: ничего не изменено, этот путь может менять не только root и владелец проекта (его права, владелец и группа ниже), поправьте файлы руками',
  'СТОП: у проекта несколько compose-файлов, ничего не изменено: обновите агента, с новым команды будут под них',
  'СТОП: проект запущен с несколькими env-файлами, ничего не изменено, поправьте руками',
  'СТОП: копии для отката или готового файла на месте нет, ничего не изменено',
  'СТОП: в проекте не один контейнер, ничего не изменено: уберите только свой сервис, docker compose rm -s',
  'НЕ ВОССТАНОВЛЕНО: архив распаковался не целиком, контейнер остановлен, ошибка выше',
  'НЕ ЗАПУЩЕН: контейнера нет или он не стартовал, смотрите вывод выше',
  'копия уже есть, оставлена прежняя: файл с тех пор менялся',
  'старая копия оставлена с датой в имени',
  'прежний образ уже сохранен, оставлен как есть',
  'НЕ СОХРАНЕНО: у контейнера нет папок и томов с данными',
  'архив данных готов',
  'НЕ СОХРАНЕНО: tar в контейнере не сработал, прежний архив на месте, данные скопируйте руками',
  'СТОП: после этой правки файл менялся еще раз (разница ниже), ничего не изменено: сначала откатите то, что сделано позже, или поправьте руками',
  'СТОП: архив данных не читается или его томов у контейнера уже нет, ничего не изменено, данные верните руками',
  'СТОП: архива данных, снятого на прежнем образе, нет, ничего не изменено',
  'этот путь принадлежит агенту kervax, так быть не должно: проверьте, откуда он',
  'если с этим путем все в порядке, закройте его и повторите шаг:',
  'В ФАЙЛЕ ПЕРЕВОДЫ СТРОК WINDOWS (CRLF): правка могла из-за них не найти строку, уберите их и повторите',
  'копия снята заново перед этой правкой, прежняя оставлена с датой в имени',
  'вернуть копию целиком, вместе с этими изменениями:',
  'эта правка файл не меняла, он оставлен как есть',
  'откат меняет в файле:',
  'НЕ СОХРАНЕНО: в образе нет tar или gzip, контейнер не останавливали, данные скопируйте руками',
  'прежний архив этого же образа оставлен с датой в имени',
  'другие архивы этого контейнера занимают место, удалите те, к которым уже не откатитесь:',
  'данные вернутся к этому архиву, все записанное после него пропадет:',
  'СТОП: файл ключей ниже не переименован и работает, каталог открыт не только root или не пускает учетку, уберите его руками',
  'СТОП: файл ключей ниже не возвращен, каталог открыт не только root или не пускает учетку, верните его руками',
  'СТОП: файл ключей ниже уже есть, он новее отключенного: сведите их руками, отключенный остался рядом с .disabled в имени',
  'СТОП: учетка не заблокирована, ошибка выше, ключи не тронуты',
  'НЕ ЗАКРЫТО: sshd все еще берет ключи этой учетки из файлов ниже, уберите ее ключи оттуда руками',
  'НЕ ПРОВЕРЕНО: sshd -T не ответил, посмотрите сами, откуда sshd берет ключи этой учетки',
  'СТОП: в key не открытый ключ, ничего не изменено: вставьте строку из своего файла .pub',
  'СТОП: ничего не изменено, sshd берет ключи этой учетки не из ее .ssh/authorized_keys, а из файлов ниже: добавьте ключ туда',
  'ключ добавлен и читается',
  'НЕ ДОБАВЛЕН: ключ в файле не читается, ошибка выше, пароли пока не выключайте',
  'сделано: учетка заблокирована',
  'сделано: учетка разблокирована',
  'НЕ СДЕЛАНО: учетка не разблокирована, ошибка выше',
  'готово: рабочих файлов ключей у учетки не осталось',
  'сделано: пароль заблокирован',
  'сделано: пароль разблокирован',
  'СТОП: ничего не изменено, этот шаг файл не правил, его меняли руками или другим шагом (разница ниже): верните прежние строки сами',
  'СТОП: в compose сейчас не тот образ, к которому откат, контейнер и данные не тронуты: верните строку image руками и повторите',
  'СТОП: прежнего образа на сервере уже нет, ничего не изменено: без него архив не прочитать, скачайте образ и повторите',
  'СТОП: прежнего образа (тег kervax-old) на сервере уже нет, вернуться не к чему, ничего не изменено',
  'эта ссылка ведет через другую ссылку, замените ее прямой и повторите шаг:',
  'владелец этого пути не root и не владелец проекта: разберитесь, чей он',
  'в compose уже прежний образ, файлы не тронуты',
  'этот файл ключей может быть общим для нескольких учеток, не тронут:',
  'СТОП: ничего не изменено, файл ключей ниже читают и другие учетки (их имена рядом), вход закрылся бы и им: уберите из него ключи этой учетки руками',
  'НЕ ПРОВЕРЕНО для входа с других адресов: в настройках sshd есть Match по адресу, хосту или порту, проверьте там AuthorizedKeysFile сами',
].sort((a, b) => b.length - a.length)

function cmdText(cmd: string, lang: string, t: (s: string) => string): string {
  return lang === 'en' ? ECHO.reduce((c, s) => c.split(`${s}"`).join(`${t(s)}"`), cmd) : cmd
}

// Скрипт root (бэкенд: compose_cmd.as_root) - десятки строк проверок владельца путей и меток контейнера и
// несколько строк дела после "# ---" (compose_cmd.MARK). short - только дело, hidden - сколько строк проверок.
// null - обычная команда, прятать нечего
const ROOT_SCRIPT = /^sudo sh -eu <<'KERVAX'\n\{\n([\s\S]*?)\n\}\nKERVAX$/gm
function scriptActions(text: string): { short: string; hidden: number } | null {
  let hidden = 0
  const short = text.replace(ROOT_SCRIPT, (all: string, body: string) => {
    const lines = body.split('\n')
    const at = lines.indexOf('# ---')
    if (at < 1) return all
    hidden += at
    return lines.slice(at + 1).join('\n')
  })
  return hidden ? { short, hidden } : null
}

// Команда шага с кнопкой "Копировать": английская панель показывает и копирует фразы проверки
// по-английски (cmdText). У скрипта root видны сами действия, проверки - по нажатию; копируется всегда весь
// скрипт, печатается тоже
export function FixCmd({ cmd, onCopy, className = '' }: { cmd: string; onCopy?: () => void; className?: string }) {
  const { t, lang } = useI18n()
  const [copied, setCopied] = useState(false)
  const [open, setOpen] = useState(false)
  const text = cmdText(cmd, lang, t)
  const act = scriptActions(text)
  const row = (
    <div className={`agent-advice-cmd ${className}`.trim()}>
      {act && !open && <pre className="fix-cmd-short">{act.short}</pre>}
      <pre className={act && !open ? 'fix-cmd-full' : undefined}>{text}</pre>
      <button type="button" className="ghost" onClick={async (e) => {
        e.stopPropagation()
        try {
          if (!navigator.clipboard) throw new Error()
          await navigator.clipboard.writeText(text)
        } catch {
          toastError(t('Не удалось скопировать'))
          return
        }
        onCopy?.()
        setCopied(true)
        window.setTimeout(() => setCopied(false), 1500)
      }}>
        {copied ? t('Скопировано') : t('Копировать')}
      </button>
    </div>
  )
  if (!act) return row
  return (
    <div className="fix-cmd">
      {row}
      <div className="fix-b-note fix-cmd-more">
        {open ? '' : t('Это сами действия. Кнопка копирует весь скрипт: перед ними проверка владельца и меток, строк: {n}.', { n: act.hidden }) + ' '}
        <button type="button" className="linklike" aria-expanded={open} onClick={(e) => { e.stopPropagation(); setOpen(!open) }}>
          {open ? t('свернуть проверку') : t('показать весь скрипт')}
        </button>
      </div>
    </div>
  )
}

// Длинный текст шага: первая фраза - что сделать (ярко), остальное - пояснение мелко под ней.
// Режем по точке перед заглавной: так и в русском, и в английском тексте
const SPLIT = /\.\s+(?=[A-ZА-ЯЁ])/
function splitStep(s: string): [string, string] {
  const m = SPLIT.exec(s)
  return m ? [s.slice(0, m.index + 1), s.slice(m.index + m[0].length)] : [s, '']
}

// Вид один на всю панель: номер шага кружком, текст яркий и короткий, команда на своем фоне - шаги
// не сливаются с текстом. Номер у каждого шага по порядку, у отката и "или" нет. note - пояснение к
// шагу мелко под текстом: все, что не нужно, чтобы просто выполнить шаг. foot - мелкая строка внизу
// (когда пункт уйдет сам, почему не страшно). tip - полный текст шага в подсказке при наведении
export function FixSteps<S extends FixStep>({ steps, text, note, tip, foot, onCopy }: {
  steps: S[]
  text: (st: S) => string
  note?: (st: S) => string | undefined
  tip?: (st: S) => string | undefined
  foot?: string
  // скопировали команду шага: вызывающий может ждать, что ее сейчас выполнят
  onCopy?: (st: S) => void
}) {
  const { t } = useI18n()
  let n = 0
  return (
    <div className="fix-b">
      {steps.map((st, i) => {
        const num = st.alt || st.undo ? 0 : ++n
        const [head, rest] = splitStep(text(st))
        const nt = [rest, note?.(st)].filter(Boolean).join(' ')
        return (
          <div key={st.id + i} className={`fix-b-step${num ? '' : ' fix-b-side'}`}>
            {num > 0 && <span className="fix-b-num">{num}</span>}
            <div className="fix-b-body">
              <div className="fix-b-text" title={tip?.(st)}>
                {!num && <span className="fix-b-tag">{t(st.alt ? 'или' : 'откат')}</span>}
                {head}
              </div>
              {nt && <div className="fix-b-note">{nt}</div>}
              {st.cmd && <FixCmd cmd={st.cmd} onCopy={() => onCopy?.(st)} />}
            </div>
          </div>
        )
      })}
      {foot && <div className="fix-b-foot">{foot}</div>}
    </div>
  )
}

// Замечание исправили, пока оно было на экране: со свежими данными агента оно пропадает, а вместе с
// ним шаги, бэкап и откат, и раздел пустеет без объяснений. Вместо этого на его месте зеленый бар
// "что изменилось" с кнопкой "закрыть"; пустое состояние раздела - только после нее. Помним только
// то, что видели здесь: состояние в компоненте раздела и уходит вместе с ним (другой раздел,
// закрыли окно). items - замечания раздела вместе с решенными "оставить как есть" (live = false):
// решение - не исправление, бар не нужен. null - данных нет (агент не прислал), это не исправление.
// text - что изменилось, по свежим данным вызывающего; on = false - раздел не на экране, забыть все
export type FixDone = { key: string; text: string }

export function useFixDone<T>(
  items: T[] | null | undefined,
  key: (x: T) => string,
  text: (gone: T) => string,
  { live, on = true }: { live?: (x: T) => boolean; on?: boolean } = {},
): { done: FixDone[]; bars: ReactNode } {
  const seen = useRef(new Map<string, T>())
  const [done, setDone] = useState<FixDone[]>([])
  useEffect(() => {
    if (!on) {
      seen.current.clear()
      if (done.length) setDone([])
      return
    }
    if (!items) return
    const all = new Set(items.map(key))
    const gone: FixDone[] = []
    for (const [k, x] of seen.current)
      if (!all.has(k)) {
        gone.push({ key: k, text: text(x) })
        seen.current.delete(k)
      }
    const back = new Set<string>()
    for (const x of items) {
      const k = key(x)
      if (live && !live(x)) seen.current.delete(k)
      else {
        seen.current.set(k, x)
        back.add(k)
      }
    }
    // вернулось - бар про него уже неправда
    if (gone.length || done.some((d) => back.has(d.key)))
      setDone([...done.filter((d) => !back.has(d.key)), ...gone])
  })
  const bars = done.length > 0 && (
    <FixDoneBars done={done} onClose={(k) => setDone(done.filter((d) => d.key !== k))} />
  )
  return { done, bars }
}

export function FixDoneBars({ done, onClose }: { done: FixDone[]; onClose: (key: string) => void }) {
  const { t } = useI18n()
  return (
    <div className="fix-done-list">
      {done.map((d) => (
        <div key={d.key} className="fix-done" role="status">
          <span className="lk-dot lk-dot-ok" />
          <span className="fix-done-text">{d.text}</span>
          <button className="ghost small" onClick={() => onClose(d.key)}>{t('закрыть')}</button>
        </div>
      ))}
    </div>
  )
}
