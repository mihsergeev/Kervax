// Ответы helper'ов с ноды — на язык интерфейса.
//
// Скрипты helper'ов общие для всех установок, и отвечают они по-английски. Панель выводила
// их как есть: после «включить дампы» по-русски вдруг шло «OK pg dumps enabled -> …». Здесь
// известные фразы переводятся, всё незнакомое (например, сырой вывод pg_dump в тексте
// ошибки) остаётся как пришло. Фразы сверены с agent/backup-setup.sh.

import { shq } from './shell'

type T = (s: string, p?: Record<string, string | number>) => string

const ENGINES: Record<string, string> = {
  pg: 'PostgreSQL', mysql: 'MySQL/MariaDB', ch: 'ClickHouse', redis: 'Redis',
  rabbitmq: 'RabbitMQ', k8s: 'Kubernetes (etcd)', grafana: 'Grafana', neo4j: 'Neo4j',
}

// «pg» → PostgreSQL, «pg@traccar-postgres» → PostgreSQL (traccar-postgres),
// «ch@k8s.default.sts.clickhouse» → ClickHouse (default/clickhouse)
function engineName(slot: string): string {
  const [code, cont] = slot.split('@')
  const name = ENGINES[code] ?? code
  if (cont && cont.startsWith('k8s.')) {
    const [, ns, , ...wl] = cont.split('.')
    return `${name} (${ns}/${wl.join('.')})`
  }
  return cont ? `${name} (${cont})` : name
}

// Почему не поднялся rest-server и чем кончился возврат прежнего образа. Хвост лога и вывод docker - как пришли
function restFail(err: string, t: T): string {
  const s = err.trim()
  let m = s.match(/^(.*?)\. The previous image (is back and answers|is back and runs|is started again, but: |did not start again, the rest-server may be DOWN: ?)(.*)$/)
  if (m) {
    const why = restFail(m[1], t)
    if (m[2] === 'is back and answers') return t('{why}. Прежний образ вернулся и отвечает', { why })
    if (m[2] === 'is back and runs') return t('{why}. Прежний образ вернулся и работает', { why })
    const err = restFail(m[3], t) || '-'
    if (m[2].startsWith('is started')) return t('{why}. Прежний образ запущен снова, но: {err}', { why, err })
    return t('{why}. Прежний образ не запустился, rest-server может НЕ РАБОТАТЬ: {err}', { why, err })
  }
  m = s.match(/^(\S+) (is not running|does not stay up, docker starts it again and again|did not return HTTP (\d+) at (\S+) in (\d+) s \(last response: (\d+)\))(?:; its log: (.*))?$/)
  if (!m) return s
  const name = m[1]
  const what = m[3]
    ? m[6] === '000'
      ? t('{name} не ответил на {url} за {sec} с', { name, url: m[4], sec: m[5] })
      : t('{name} не вернул HTTP {code} на {url} за {sec} с, последний ответ {last}', { name, code: m[3], url: m[4], sec: m[5], last: m[6] })
    : m[2] === 'is not running' ? t('{name} не запущен', { name }) : t('{name} не держится, docker перезапускает его раз за разом', { name })
  return m[7] ? t('{what}, в логе: {log}', { what, log: m[7] }) : what
}

const KIND: Record<string, string> = { statefulset: 'StatefulSet', deployment: 'Deployment', daemonset: 'DaemonSet' }

// Готовые команды к ответам про дампы. Адрес панели знает только она сама, helper на ноде его
// не знает, поэтому команды дописываются здесь.
const panelOrigin = () => (typeof window !== 'undefined' ? window.location.origin : '')
const updateHelperCmd = () => `curl -fsSL ${panelOrigin()}/api/agent/setup/backup-setup.sh | sudo bash`
// та же проверка руками: причина будет в выводе (при успехе дамп включится с настройками по умолчанию)
const manualDumpCmd = (slot: string) => {
  const [eng, cont] = slot.split('@')
  return `sudo /lib65/kervax/kervax-backup-helper dump-setup ${shq(eng)}${cont ? ' ' + shq(cont) : ''}`
}
// set -C: готовый /root/.my.cnf команда не перезапишет, а скажет, что файл уже есть
const myCnfCmd = "sudo sh -c 'umask 077; set -C; printf \"[client]\\nuser=root\\npassword=<password>\\n\" > /root/.my.cnf'"

export function helperText(raw: string | null | undefined, t: T): string {
  const s = (raw ?? '').trim()
  if (!s) return ''
  let m: RegExpMatchArray | null

  m = s.match(/^OK (\S+) dumps enabled -> (\S+) \((.+?), keeping (\d+), space threshold (\d+)%\)(.*)$/)
  if (m) {
    const [, eng, dir, when, keep, minfree, rest] = m
    const whenTxt = when === 'before every backup'
      ? t('перед каждым бэкапом')
      : when.startsWith('daily, on its own timer')
        ? t('ежедневно по своему таймеру — файлового бэкапа на ноде нет, копия только локальная')
        : when
    const parts = [
      t('Дампы {engine} включены → {dir}: {when}, храним {keep} последних, порог свободного места {minfree}%.', {
        engine: engineName(eng), dir, when: whenTxt, keep, minfree,
      }),
    ]
    const added = rest.match(/\((\S+) was added to the backup list\)/)
    if (added) parts.push(t('Каталог {dir} добавлен в список бэкапа.', { dir: added[1] }))
    const excluded = rest.match(/WARNING: (\S+) is on the exclusion list/)
    if (excluded) parts.push(t('ВНИМАНИЕ: {dir} в исключениях — дампы не попадут в бэкап!', { dir: excluded[1] }))
    const extra = rest.match(/WARNING: (\S+) holds (\d+) dumps, the next run leaves (\d+)/)
    if (extra) parts.push(t('ВНИМАНИЕ: в {dir} лежит дампов: {n}, следующий запуск оставит {keep}, остальные удалит.', { dir: extra[1], n: extra[2], keep: extra[3] }))
    if (rest.includes('with the next scheduled backup'))
      parts.push(t('Первый дамп снимется с ближайшим бэкапом по расписанию.'))
    else if (rest.includes('on the next timer run'))
      parts.push(t('Первый дамп снимется при ближайшем запуске таймера.'))
    return parts.join(' ')
  }
  m = s.match(/^the dump probe failed, dumps were NOT enabled: ?(.*)$/)
  if (m) return t('Пробный дамп не прошел - дампы НЕ включены: {err}', {
    // пустую причину от старого helper'а дописывает бэкенд (dump_reason.py), это запасной текст
    err: helperText(m[1], t) || t('helper на сервере не сообщил причину. Обновите helper backup-setup и нажмите еще раз: {cmd}', { cmd: updateHelperCmd() }),
  })
  // причина, которую дописала панель: helper на ноде ее не прислал (dump_reason.py)
  m = s.match(/^no reason came from backup-setup (\S+) for ([^\s:]+)(: helpers before (\S+) lose the error of the check, update it)?( \(MySQL on the host)?/)
  if (m) {
    const ver = m[1] === 'unknown' ? '' : ` ${m[1]}`
    if (!m[3]) return t('helper backup-setup{ver} не сообщил причину. Запустите ту же проверку на сервере, причина будет в выводе: {cmd}', { ver, cmd: manualDumpCmd(m[2]) })
    // команда - последней: текст после нее читался бы как ее продолжение
    const parts = [t('helper backup-setup{ver} на сервере не передает ошибку проверки, так было до {since}.', { ver, since: m[4] })]
    if (m[5]) parts.push(t('Частая причина у MySQL 8 на хосте: root без пароля не пускают, а новый helper входит через /etc/mysql/debian.cnf или /root/.my.cnf.'))
    parts.push(t('Обновите helper и нажмите еще раз: {cmd}', { cmd: updateHelperCmd() }))
    return parts.join(' ')
  }
  // вход в MySQL на хосте (backup-setup 0.38): что пробовали и чем отказали
  m = s.match(/^MySQL did not let the helper in: (.*)$/)
  if (m) return t('MySQL не пустил helper ({err}). Дампу нужен вход: положите в /root/.my.cnf пароль root или пользователя с правами SELECT, SHOW VIEW, TRIGGER, LOCK TABLES, EVENT, PROCESS и нажмите еще раз: {cmd}', {
    err: m[1].trim().replace(/root over the socket/g, t('root через сокет')), cmd: myCnfCmd,
  })
  if (/^no mysqldump or mariadb-dump on the host/.test(s))
    return t('На сервере нет mysqldump и mariadb-dump: не установлен клиент MySQL. Поставьте его (для MariaDB - mariadb-client) и нажмите еще раз: {cmd}', { cmd: 'sudo apt install mysql-client' })
  m = s.match(/^the check of (\S+) exited with code (\d+) and printed nothing$/)
  if (m) return t('Проверка {engine} завершилась с кодом {rc} и ничего не написала. Запустите ее на сервере, причина будет в выводе: {cmd}', { engine: engineName(m[1]), rc: m[2], cmd: manualDumpCmd(m[1]) })
  m = s.match(/^docker does not know the container (\S+)$/)
  if (m) return t('Docker на сервере не знает контейнер {name}: его удалили или переименовали.', { name: m[1] })
  if (/^no neo4j-admin on the host$/.test(s)) return t('На сервере нет neo4j-admin.')
  if (/^grafana\.db not found on the host or in volumes$/.test(s)) return t('grafana.db не найден ни на хосте, ни в томах.')
  // Grafana с backup-setup 0.61: база своя у каждого контейнера и контроллера
  m = s.match(/^several grafana\.db on this node \((.*)\): enable the dump/)
  if (m) return t('На сервере несколько grafana.db ({paths}): включите дамп для каждого контейнера или контроллера Grafana отдельно.', { paths: m[1] })
  m = s.match(/^no grafana\.db in the volumes of the container (\S+)/)
  if (m) return t('В томах контейнера {name} нет grafana.db: похоже, Grafana хранит данные во внешней базе.', { name: m[1] })
  m = s.match(/^no grafana\.db in the persistent volumes of (\S+) on this node/)
  if (m) return t('В постоянных томах {engine} на этой ноде нет grafana.db: внешняя база или том emptyDir.', { engine: engineName(`grafana@${m[1]}`) })
  m = s.match(/^pod not found for (\S+) on this node: its pods run on (.+), enable the dump there$/)
  if (m) return t('Под {engine} на этой ноде не найден: он работает на {nodes}. Включите дамп на той ноде.', { engine: engineName(`grafana@${m[1]}`), nodes: m[2] })
  m = s.match(/^pod not found for (\S+): no running pod of (statefulset|deployment|daemonset) /)
  if (m) return t('Под {engine} не найден: у {kind} нет запущенного пода.', { engine: engineName(`grafana@${m[1]}`), kind: KIND[m[2]] })
  m = s.match(/^no Grafana container in the pod of (\S+) /)
  if (m) return t('В поде {engine} нет контейнера с образом Grafana (grafana/grafana, grafana-oss, grafana-enterprise, bitnami/grafana): дамп снимается только с него.', { engine: engineName(`grafana@${m[1]}`) })
  m = s.match(/^the subPath of the Grafana volume leads out of it \((.+)\): the database is not dumped$/)
  if (m) return t('subPath тома Grafana ведет за пределы тома ({path}): такую базу helper не дампит.', { path: m[1] })
  m = s.match(/^a symlink next to grafana\.db \((.+)\): the database is not dumped$/)
  if (m) return t('Рядом с grafana.db лежит символьная ссылка ({path}): такую базу helper не дампит.', { path: m[1] })
  if (/^neither sqlite3 nor python3 with sqlite3 on the host$/.test(s))
    return t('На сервере нет ни sqlite3, ни python3 с модулем sqlite3. Поставьте sqlite3 и нажмите еще раз: {cmd}', { cmd: 'sudo apt install sqlite3' })
  // базы в подах kubernetes
  if (/^no access to the Kubernetes cluster from this node/.test(s))
    return t('У helper на этой ноде нет доступа к кластеру Kubernetes: дамп из пода включается на управляющей ноде.')
  m = s.match(/^no (statefulset|deployment|daemonset) (\S+) in namespace (\S+)$/)
  if (m) return t('В пространстве {ns} нет {kind} {name}.', { ns: m[3], kind: KIND[m[1]], name: m[2] })
  m = s.match(/^no running pod of (statefulset|deployment|daemonset) (\S+) in namespace (\S+)$/)
  if (m) return t('У {kind} {name} в пространстве {ns} нет запущенного пода.', { ns: m[3], kind: KIND[m[1]], name: m[2] })
  // helper до 0.28 входил в ClickHouse пользователем default; с 0.28 схема читается из файлов
  if (/^clickhouse did not let the default user in/.test(s))
    return t('ClickHouse не пустил пользователя default: база требует пароль. Helper backup-setup 0.28 снимает схему из файлов, без входа в базу — обновите его на ноде.')
  m = s.match(/^no ClickHouse metadata directory at (\S+)$/)
  if (m) return t('Не найден каталог со схемой ClickHouse: {dir}.', { dir: m[1] })
  if (/^no databases found in the ClickHouse metadata$/.test(s))
    return t('В каталоге со схемой ClickHouse не нашлось ни одной базы.')
  if (/^redis did not answer PONG/.test(s))
    return t('Redis не ответил на ping: похоже, нужен пароль, которого нет в окружении базы.')
  m = s.match(/^dumps from pods are not supported for (\S+)$/)
  if (m) return t('Дамп из пода для {engine} не поддерживается.', { engine: engineName(m[1]) })
  // backup-setup 0.62: каталог с дампами, для которых не сказано, сколько хранить
  m = s.match(/^(\S+) holds (\d+) dumps, and it is not known how many of them are to be kept: with (\d+) the next run .*?: (?:keep more than \d+ \(30 at most\), or )?move the older ones away\. To agree to the removal, run on the node: (.+)$/)
  if (m) {
    const p = { dir: m[1], n: m[2], keep: m[3], cmd: m[4] }
    return Number(m[2]) >= 30
      ? t('В {dir} уже лежит дампов: {n}, и неизвестно, сколько из них хранить. При {keep} следующий запуск оставит {keep}, остальные удалит, поэтому ничего не изменено. Перенесите старые в другое место. Если их можно удалить, запустите на сервере: {cmd}', p)
      : t('В {dir} уже лежит дампов: {n}, и неизвестно, сколько из них хранить. При {keep} следующий запуск оставит {keep}, остальные удалит, поэтому ничего не изменено. Укажите хранить больше {n} (не больше 30) или перенесите старые в другое место. Если их можно удалить, запустите на сервере: {cmd}', p)
  }
  if (/^another run of the helper is changing the same files/.test(s))
    return t('Helper на сервере больше минуты занят другой командой с теми же файлами. Ничего не изменено, попробуйте еще раз.')
  m = s.match(/^(\S+) is a system directory - dumps go to/)
  if (m) return t('{dir} - системный каталог, дампы туда складывать нельзя. Подойдет /backup или отдельный каталог, например /data/dumps.', { dir: m[1] })
  m = s.match(/^(\S+) cannot hold dumps: a part of the path/)
  if (m) return t('{dir} не подходит для дампов: часть пути принадлежит другому пользователю или открыта на запись не только root.', { dir: m[1] })
  m = s.match(/^the dump script of (\S+) could not be written to (\S+)$/)
  if (m) return t('Не удалось записать скрипт дампа {engine} в {dir}: проверьте место и права.', { engine: engineName(m[1]), dir: m[2] })
  if (/^PostgreSQL has no databases to dump$/.test(s)) return t('В PostgreSQL нет баз, которые можно снять.')
  if (/^the path of the ClickHouse data has unusual characters$/.test(s))
    return t('В пути к данным ClickHouse необычные символы, такой каталог helper не читает.')
  m = s.match(/^(k0s backup|k3s etcd-snapshot) failed: ?(.*)$/)
  if (m) return t('{cmd} завершился ошибкой: {err}', { cmd: m[1], err: m[2] || '-' })
  if (/^the cluster snapshot is empty$/.test(s)) return t('Снимок кластера вышел пустым.')
  if (/^no k0s\/k3s found/.test(s)) return t('На сервере не найден k0s или k3s: снимок etcd нужно снимать самому через etcdctl.')
  if (/^no server token in /.test(s)) return t('Не найден токен сервера k3s: без него снимок не восстановить.')
  if (/^the state of k3s is not on this node/.test(s))
    return t('Состояние k3s хранится не на этой ноде: это агент или кластер с внешней базой, ей нужен свой дамп.')
  m = s.match(/^the SQLite copy of (\S+) failed: ?(.*)$/)
  if (m) return t('Не удалось скопировать базу SQLite {path}: {err}', { path: m[1], err: m[2] || '-' })
  m = s.match(/ in (\S+) was changed by hand, the helper does not know what it would overwrite - nothing changed$/)
  if (m) return t('Список путей в {path} изменен руками, helper не знает, что перезапишет. Ничего не изменено.', { path: m[1] })
  if (/^could not write the env$/.test(s)) return t('Не удалось записать настройки бэкапа на сервере: проверьте место на диске.')
  m = s.match(/^OK (\S+) dumps disabled; the files in (\S+) were left in place/)
  if (m) return t('Дампы {engine} выключены, файлы в {dir} оставлены: каталог создан не этим helper.', { engine: engineName(m[1]), dir: m[2] })
  m = s.match(/^OK (\S+) dumps disabled, local files removed/)
  if (m) return t('Дампы {engine} выключены, локальные файлы удалены (история осталась в restic).', { engine: engineName(m[1]) })
  m = s.match(/^(\S+) dumps were not enabled anyway$/)
  if (m) return t('Дампы {engine} и так не были включены.', { engine: engineName(m[1]) })
  m = s.match(/^unknown engine: (\S+)/)
  if (m) return t('Неизвестный движок дампа: {engine}', { engine: m[1] })
  m = s.match(/^the dump directory must be an absolute path: (.*)$/)
  if (m) return t('Каталог дампов должен быть абсолютным путём: {dir}', { dir: m[1] })
  m = s.match(/^invalid dump directory: (.*)$/)
  if (m) return t('Недопустимый каталог дампов: {dir}', { dir: m[1] })
  if (/^the root \/ cannot be used for dumps$/.test(s)) return t('Корень / для дампов использовать нельзя.')

  if (/^OK \(started\)$/.test(s)) return t('Бэкап запущен.')
  if (s === 'OK') return t('Готово.')
  m = s.match(/^restic is already (\S+) - no update needed$/)
  if (m) return t('restic уже {v} — обновлять не нужно.', { v: m[1] })
  m = s.match(/^restic updated to (\S+) \(was ([^)]*)\)/)
  if (m) return t('restic обновлён до {v} (было {old}).', { v: m[1], old: m[2] })
  m = s.match(/^could not download restic ?(\S*)$/)
  if (m) return t('Не удалось скачать restic {v}', { v: m[1] })
  if (/^the (sha256|checksum) did not match/.test(s)) return t('Контрольная сумма restic не совпала — обновление отменено.')
  if (/^the downloaded restic does not run$/.test(s)) return t('Скачанный restic не запускается — обновление отменено.')
  if (/^no restic found on the node/.test(s)) return t('На ноде не найден restic.')
  if (/^timer( file)? not found$/.test(s)) return t('Таймер бэкапа не найден.')
  if (/^script not found$/.test(s)) return t('Скрипт бэкапа не найден.')
  if (/^bad time$/.test(s)) return t('Неверное время.')
  if (/^bad mode$/.test(s)) return t('Неверный режим.')
  m = s.match(/^bad path: (.*)$/)
  if (m) return t('Недопустимый путь: {path}', { path: m[1] })
  if (/^no paths$/.test(s)) return t('Не указаны пути.')
  m = s.match(/^OK provisioned \(([^,]+), ([^)]+)\)$/)
  if (m) return t('Бэкап настроен ({mode}, {time}).', { mode: m[1], time: m[2] })
  m = s.match(/^OK adopted -> the panel layout \(([^,]+), ([^)]+)\)$/)
  if (m) return t('Бэкап переведён под управление панели ({mode}, {time}).', { mode: m[1], time: m[2] })
  if (/^already managed by the panel/.test(s)) return t('Бэкап уже под управлением панели — переносить нечего.')
  if (/^env not found \(the backup was not configured by this panel\)$/.test(s))
    return t('Бэкап настроен не панелью — доступов для восстановления у панели нет.')
  if (/^unknown action$/.test(s)) return t('Helper на ноде не знает эту команду — переустановите его.')

  // бэкап-сервер (backupserver-setup)
  m = s.match(/^OK rest-server updated -> (\S+) \(was ([^,]+), now [^)]*\), answering (\d+)$/)
  if (m) return t('rest-server обновлён до {v} (было {old}), отвечает {code}.', { v: m[1], old: m[2], code: m[3] })
  m = s.match(/^OK rest-server updated -> (\S+) \(was ([^,]+), now [^)]*\), running, without an answer on (\S+) as before the update$/)
  if (m) return t('rest-server обновлён до {v} (было {old}) и работает. На {addr} не отвечает, как и до обновления.', { v: m[1], old: m[2], addr: m[3] })
  m = s.match(/^OK rest-server deployed: port (\d+), append-only plus private-repos, HTTP (\d+), ufw (\S+)$/)
  if (m) return t('rest-server развёрнут: порт {port}, append-only и private-repos, HTTP {code}, ufw {ufw}.', { port: m[1], code: m[2], ufw: m[3] })
  m = s.match(/^OK rest-server was already deployed and is running \(port (\d+), HTTP (\d+), ufw (\S+)\)$/)
  if (m) return t('rest-server уже развёрнут и работает (порт {port}, HTTP {code}, ufw {ufw}).', { port: m[1], code: m[2], ufw: m[3] })
  m = s.match(/^the image update failed, nothing was changed: ?(.*)$/)
  if (m) return t('Обновление образа не удалось, ничего не изменено: {err}', { err: m[1].trim() || '-' })
  m = s.match(/^the image update failed: TLS rest-server: (.*) \(the HTTP one is updated, run the update again\)$/)
  if (m) return t('Образ HTTPS rest-server не обновился: {err}. HTTP уже обновлен, запустите обновление еще раз.', { err: restFail(m[1], t) })
  if (/^the image update failed: the HTTP rest-server is updated, it took too long to start to go on with the TLS one, run the update again$/.test(s))
    return t('HTTP rest-server обновлен, но запускался долго, и до HTTPS очередь не дошла. Запустите обновление еще раз.')
  m = s.match(/^the image update failed: ?(.*)$/)
  if (m) return t('Обновление образа не удалось: {err}', { err: restFail(m[1], t) || '—' })
  m = s.match(/^OK native TLS rest-server on :(\d+)$/)
  if (m) return t('HTTPS rest-server запущен на порту {port}.', { port: m[1] })
  m = s.match(/^OK provisioned (\S+)$/)
  if (m) return t('Репозиторий {name} создан.', { name: m[1] })
  if (/^the prune scripts are being changed by another run/.test(s))
    return t('Скрипты ротации уже 5 минут меняет другой запуск. Ничего не изменено, попробуйте еще раз.')
  if (/^repository provisioning is already running/.test(s)) return t('Репозиторий уже создает другой запуск, попробуйте позже.')
  m = s.match(/^prune scripts regenerated: (\d+)(?:, cleanup left off:(.*))?(?:\n([\s\S]*))?$/)
  if (m) {
    const parts = [t('Скрипты ротации пересобраны: {n}.', { n: m[1] })]
    if (m[2]) parts.push(t('Чистка осталась выключенной: {names}.', { names: m[2].trim() }))
    for (const line of (m[3] ?? '').split('\n').filter(Boolean)) parts.push(helperText(line, t))
    return parts.join(' ')
  }
  m = s.match(/^NOT regenerated, the new script could not be written:(.*) \(the previous one stays\)$/)
  if (m) return t('Не удалось записать новый скрипт, остался прежний: {names}.', { names: m[1].trim() })
  m = s.match(/^(\S+): the prune script had been cut short by a full disk, written anew with the retention of (\S+): /)
  if (m) return t('{name}: скрипт чистки был испорчен полным диском и собран заново с политикой из копии {copy}.', { name: m[1], copy: m[2] })
  m = s.match(/^NOT cleaned until you confirm it, a full disk had cut the prune script or its cron file:(.*) \(look at/)
  if (m) return t('Чистка ждет вашего решения: {names}. Место на диске кончалось, и политика хранения или включена ли чистка точно не известны (вкладка "Чистка").', { names: m[1].trim() })
  m = s.match(/^NOT regenerated, cut short by a full disk with no whole copy left, nothing is cleaned:(.*) \(put the line/)
  if (m) return t('Скрипт испорчен, целой копии нет, чистка не идет: {names}.', { names: m[1].trim() })
  m = s.match(/^NOT regenerated, the retention in them was changed by hand and would be lost:(.*) \(restic-prune-/)
  if (m) return t('Не пересобраны, срок хранения в них изменен руками: {names}.', { names: m[1].trim() })
  return s
}

// Отказ команды дампа: кроме ответов helper'а это и тексты агента или панели, когда до helper'а
// дело не дошло (таймаут, нет спула). У каждого исхода свое "что сделать", пустым не бывает.
export function dumpFailText(raw: string | null | undefined, t: T): string {
  const s = (raw ?? '').trim()
  if (!s) return t('Сервер ответил отказом без текста. Обновите helper backup-setup и нажмите еще раз: {cmd}', { cmd: updateHelperCmd() })
  // панель: агент взял команду и не прислал ответ, или не взял вовсе
  if (/^агент не ответил/.test(s))
    return t('Агент на сервере не ответил вовремя: команда не дошла до сервера или helper бэкапа завис. Проверьте на сервере: {cmd}', { cmd: 'sudo systemctl status kervax-agent kervax-backup-req.path' })
  // агент: запрос лежит в спуле, а helper его не забрал
  if (/^процессор не ответил/.test(s))
    return t('Helper бэкапа на сервере не взял команду. Проверьте на сервере: {cmd}. Если helper не стоит, поставьте: {setup}', {
      cmd: 'sudo systemctl status kervax-backup-req.path', setup: updateHelperCmd(),
    })
  if (/^спул недоступен/.test(s))
    return t('На сервере нет helper backup-setup, через него панель включает дампы. Поставьте: {cmd}', { cmd: updateHelperCmd() })
  return helperText(s, t) || s
}
