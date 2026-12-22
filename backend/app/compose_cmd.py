"""Откуда запущен контейнер и как назвать его в командах compose: папка, файлы, сервис.

Метки compose (com.docker.compose.project.working_dir, config_files, project, service) агент 2.41
присылает в поле compose каждого контейнера; по ним шаги "как исправить" пишутся готовыми путями,
без поиска на самой ноде. Пустой объект - контейнер запущен не из compose (docker run), поля нет
вовсе - агент старый.

Значения пишет агент (без root), а команды по ним админ выполняет от root: каждое сверяется с белым
списком здесь (where, CONTAINER, IMAGE_REF), а на ноде - с метками контейнера и владельцем путей
(Cmd.root). Не прошло - шаг без команды.
"""
from __future__ import annotations

import posixpath
import re
import shlex

from app.disk_fix import bad_chars, bad_line, safe_path

# имя контейнера docker
CONTAINER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,254}")
# имя проекта и сервиса compose и сети docker: фронт вставляет их в compose-снипет для ручной правки
# (DockerPage, SockWarning), перевод строки в них дописал бы в снипет свои ключи (privileged, volumes)
COMPOSE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
# образ: в compose - как его записали, имя без подстановок ${...}
IMAGE_REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/:@-]{0,254}")
# юнит systemd: имя, а не путь (enable /tmp/x.service подключил бы чужой файл), не ключ и не шаблон;
# то же правило во фронте - shell.ts, systemdUnitArg
UNIT = re.compile(r"(?=.{1,255}\Z)[A-Za-z0-9@._:\\][-A-Za-z0-9@._:\\]*\.(?:service|socket|timer|mount|automount|swap|path|target"
                  r"|device|slice|scope|busname|snapshot)")
# имя объекта Kubernetes (namespace, под, контейнер), как KUBE_NAME_RE во фронте
KUBE_NAME = re.compile(r"[a-z0-9](?:[-a-z0-9.]{0,251}[a-z0-9])?")
LABEL = "{{index .Config.Labels \"com.docker.compose.%s\"}}"


def containers(rep: dict) -> list[dict]:
    """Контейнеры из отчета. Списки строк в них - точно списки строк: одно кривое поле (ro: true, binds:
    [[null]]) не должно ронять карточку и прятать остальные риски ноды. odd - имена таких полей: что-то
    выброшено, и контейнер нельзя считать чистым. vols не трогаем: важно лишь, пусто там или нет."""
    dk = (rep or {}).get("docker")
    cs = dk.get("containers") if isinstance(dk, dict) else None
    out = []
    for c in (cs if isinstance(cs, list) else []):
        if isinstance(c, dict):
            fixed = {k: [x for x in c[k] if isinstance(x, str)] if isinstance(c[k], list) else []
                     for k in ("binds", "ro", "caps") if k in c}
            out.append(c | fixed | {"odd": [k for k, v in fixed.items() if v != (c[k] or [])]})
    return out


def shown(name: object) -> str:
    """Имя контейнера в тексте шага. Негодное - "?": иначе отчет дописал бы в инструкцию свою фразу."""
    return name if isinstance(name, str) and CONTAINER.fullmatch(name) else "?"


# относительный файл в метке config_files (compose v1): имя или путь внутри каталога проекта
_REL_FILE = re.compile(r"[A-Za-z0-9_./-]+")


def label_files(files: object, d: object) -> tuple[list[str], list[str]] | None:
    """Файлы из метки config_files: (элементы, как в метке, - для сверки с меткой; пути, как их
    открывает compose: относительные - от каталога проекта, как делает helper, join(dir, f)). Каждый
    элемент проверен: абсолютный - safe_path, относительный - простой путь без .. и без мусора.
    None - метка не список или хоть один элемент плохой: тогда пункт без команд. В скрипт идут только
    эти значения, а не сырая строка: перевод строки в элементе закрыл бы heredoc root_script."""
    if not isinstance(files, list) or not files or safe_path(d) is None:
        return None
    raw, full = [], []
    for f in files:
        if not isinstance(f, str) or not f or bad_chars(f) or "," in f:
            return None
        if f.startswith("/"):
            if safe_path(f) is None:
                return None
            full.append(f)
        else:
            if not _REL_FILE.fullmatch(f) or posixpath.normpath(f) != f or f.startswith(".."):
                return None
            full.append(posixpath.join(str(d), f))
        raw.append(f)
    return raw, full


def where(c: dict) -> dict | None:
    """{"dir", "files", "service", "project", "label", "paths"}: files - имена относительно папки (для
    показа), paths - полные пути, label - метка config_files как есть. {} - не из compose, None - агент
    меток не присылает, {"bad": True, ...} - значения не прошли проверку: команд не будет."""
    cp = c.get("compose")
    if not isinstance(cp, dict):
        return None
    d, svc, proj, label = (str(cp.get(k) or "").strip() for k in ("dir", "service", "project", "files"))
    if not (d.startswith("/") and svc and label):
        return {}
    lf = label_files(label.split(","), d)
    names = [f[len(d) + 1:] if f.startswith(d + "/") else f for f in lf[1]] if lf else []
    # имя с "-" в начале cp и sed приняли бы за ключ
    if not lf or not COMPOSE_NAME.fullmatch(svc) or not COMPOSE_NAME.fullmatch(proj) or any(n[0] == "-" for n in names):
        return {"bad": True, "dir": "", "files": [], "service": "", "project": "", "label": "", "paths": []}
    return {"dir": d, "files": names, "service": svc, "project": proj, "label": label, "paths": lf[1]}


# --- скрипт root ---------------------------------------------------------------------------------
# Команды, которые меняют файлы проекта и поднимают его, выполняет root, а пути в отчет пишет агент (без
# root): подставь он свой каталог - cp пошел бы по симлинку в /etc, а up поднял бы его compose. Поэтому
# скрипт сначала сверяет проект, каталог и файлы с метками самого контейнера (их ставит compose от root,
# агент их не подделает), разворачивает пути в настоящие ($rd - каталог, $f1, $f2... - файлы, $x1... -
# прочие) и проверяет, кто может их менять. Дальше работает только с этими путями: симлинк, который
# подменят после проверки, уже не читается. Не совпало - стоп, ничего не меняя. compose всегда с явными -p
# и -f: COMPOSE_FILE из .env не подсунет другой файл, а файл-симлинк правится там, где он лежит.
#
# Что скрипт не проверяет: файлы, на которые ссылается сам compose (include, extends, env_file, build).
STOP_LABELS = "СТОП: метки контейнера не совпали с тем, что показывает панель, ничего не изменено"
STOP_NONE = "СТОП: контейнера с таким именем нет, а по меткам compose подходит не ровно один, ничего не изменено"
STOP_FILES = "СТОП: папки проекта, compose-файла или env-файла на месте нет, ничего не изменено"
STOP_OWNER = ("СТОП: ничего не изменено, этот путь может менять не только root и владелец проекта"
              " (его права, владелец и группа ниже), поправьте файлы руками")
STOP_MANY = "СТОП: у проекта несколько compose-файлов, ничего не изменено: обновите агента, с новым команды будут под них"
STOP_ENV = "СТОП: проект запущен с несколькими env-файлами, ничего не изменено, поправьте руками"
STOP_COPY = "СТОП: копии для отката или готового файла на месте нет, ничего не изменено"
STOP_DOWN = "СТОП: в проекте не один контейнер, ничего не изменено: уберите только свой сервис, docker compose rm -s"
STOP_ARC = "СТОП: архив данных не читается или в образе нет tar, ничего не изменено, данные верните руками"
GONE = "НЕ ЗАПУЩЕН: контейнера нет или он не стартовал, смотрите вывод выше"

_L = """l() { docker inspect --type container -f "{{with index .Config.Labels \\"com.docker.compose.$1\\"}}{{.}}{{end}}" "$c"; }"""
# at ИМЯ СЕРВИС: контейнер в $c. После compose v1 (stack_web_1) up через v2 пересоздает его как
# stack-web-1: имени из отчета уже нет, контейнер находим по меткам, если он ровно один. Сервис
# неизвестен (старый агент) - по меткам, из которых складывалось прежнее имя
_AT = """at() {
  c=$1
  docker inspect --type container "$c" >/dev/null 2>&1 && return 0
  if [ -n "$2" ]; then c=$(docker ps -aq --filter "label=com.docker.compose.project=$proj" --filter "label=com.docker.compose.service=$2" --filter label=com.docker.compose.oneoff=False)
  else c=$(docker ps -a --format '{{.ID}} {{.Label "com.docker.compose.project"}}_{{.Label "com.docker.compose.service"}}_{{.Label "com.docker.compose.container-number"}}' | awk -v n="$1" '$2 == n { print $1 }'); fi
  case $c in ''|*[!0-9a-f]*) return 1 ;; esac
}"""
# own ПУТЬ (настоящий, после readlink -f): он и все каталоги над ним принадлежат root или $po, никогда
# пользователю kervax ($ku); o+w нельзя нигде (и sticky-каталогам вроде /tmp); g+w - только у личной группы
# владельца (имя группы = имя владельца, без имен - gid = uid), kervax не в ней ($kg) и расширенного ACL нет:
# setfacl u:kervax:rwx виден в правах только как g+w. $po - первый не root на пути вверх от каталога
# проекта: проект root внутри /home/bob bob и так может подменить целиком, поставив рядом свой, так что
# отказ ничего бы не защитил. Владельца сверяем по uid: без имени stat пишет одно и то же UNKNOWN. Не
# прошло - путь в $bad
_OWN = """ku=$(id -u kervax 2>/dev/null || true)
kg=$(id -G kervax 2>/dev/null || true)
po=0 p=$rd
while [ "$p" != / ]; do
  po=$(stat -c %u -- "$p" || echo 0)
  [ "$po" = 0 ] || break
  p=$(dirname -- "$p")
done
noacl() {
  if command -v getfacl >/dev/null; then [ -z "$(getfacl -sp -- "$1" 2>&1)" ]
  else case "$(ls --version 2>/dev/null | head -n 1) $(ls -ld -- "$1")" in *coreutils*" "??????????+*) return 1 ;; *coreutils*) ;; *) return 1 ;; esac; fi
}
own() {
  p=$1
  while :; do
    bad=$p
    s=$(stat -c '%u %g %A %U %G' -- "$p") || return 1
    set -- $s
    [ "$1" != "$ku" ] && { [ "$1" = 0 ] || [ "$1" = "$po" ]; } || return 1
    case $3 in
      ????????w*) return 1 ;;
      ?????w*)
        case " $kg " in *" $2 "*) return 1 ;; esac
        case "$4 $5" in "UNKNOWN UNKNOWN") [ "$1" = "$2" ] ;; *) [ "$4" = "$5" ] ;; esac || return 1
        noacl "$p" || return 1 ;;
    esac
    [ "$p" = / ] && return 0
    p=$(dirname -- "$p")
  done
}
envok() {
  [ -e "$1" ] || [ -L "$1" ] || return 0
  t=$(readlink -f -- "$1")
  if [ -L "$1" ]; then
    n=$(readlink -- "$1")
    case $n in /*) ;; *) n=$(dirname -- "$1")/$n ;; esac
    [ "$n" = "$t" ] || { bad=$1; return 1; }
  fi
  own "$t"
}"""
# Функции для тела: в скрипт попадают только те, что он зовет.
# copy ФАЙЛ КОПИЯ - копия для отката одна на правку: повтор шага после правки не затрет ее уже
# измененным файлом. Правка через месяц не должна откатываться к древней копии, а понять по файлу, та же
# это правка или новая, нельзя, поэтому граница - сутки: старая копия остается с датой в имени
# restore ФАЙЛ КОПИЯ - вернуть, текущий файл остается рядом
# sedin СЕРВИС ВЫРАЖЕНИЕ ФАЙЛ... - sed только в строках своего сервиса внутри services:
# keep ОБРАЗ ТЕГ - прежний образ под своим тегом, по тому же правилу суток
# save АРХИВ - тома контейнера $c в архив, untar КЛЮЧ АРХИВ - прочитать его или вернуть в тома
_FUNCS = {
    "copy": """copy() {
  if [ -f "$2" ] && [ ! -L "$2" ]; then
    if cmp -s "$1" "$2"; then touch "$2"; return 0; fi
    if [ -n "$(find "$2" -prune -mmin -1440)" ]; then echo "копия уже есть, оставлена прежняя: файл с тех пор менялся"; return 0; fi
  fi
  if [ -e "$2" ] || [ -L "$2" ]; then mv -T "$2" "$2.$(date +%F-%H%M%S)"; echo "старая копия оставлена с датой в имени"; fi
  cp -p "$1" "$2.new" && touch "$2.new" && mv -T "$2.new" "$2"
}""",
    "restore": """restore() {
  ! cmp -s "$1" "$2" || return 0
  cp -p "$1" "$1.before-undo-$(date +%F-%H%M%S)" && cp "$2" "$1"
}""",
    "sedin": """sedin() {
  s=$1 e=$2
  shift 2
  for f; do
    r=$(awk -v s="$s" '
      /^[ \\t]*(#|$)/ { next }
      { i = match($0, /[^ ]/) - 1 }
      b && i <= k { exit }
      !i { t = /^services:/; k = 0; next }
      t { if (!k) k = i; if (i == k) { x = $0; sub(/:.*/, "", x); gsub(/[ "\\047]/, "", x); if (x == s) b = NR } }
      b { e = NR }
      END { if (b) print b "," e }' "$f")
    [ -z "$r" ] || sed -i "$r$e" "$f"
  done
}""",
    "keep": """keep() {
  n=$(docker image inspect -f '{{.Id}}' "$1")
  if o=$(docker image inspect -f '{{.Id}}' "$2" 2>/dev/null) && [ "$o" != "$n" ]; then
    t=$(docker image inspect -f '{{.Metadata.LastTagTime.Unix}}' "$2")
    if [ "$t" -gt "$(($(date +%s) - 86400))" ]; then echo "прежний образ уже сохранен, оставлен как есть"; return 0; fi
  fi
  docker tag "$1" "$2"
}""",
    # Тома контейнера читает и пишет tar внутри контейнера из того же образа (--volumes-from), а не root по
    # путям хоста: каталог тома принадлежит приложению, и симлинк, который оно подставит во время
    # распаковки, внутри контейнера ведет в сам контейнер, а не в /etc хоста
    "save": """save() {
  if [ -n "$(find "$1" -prune -type f -mmin -1440 2>/dev/null)" ]; then echo "архив уже есть, оставлен прежний: ему меньше суток"; return 0; fi
  i=$(docker inspect --type container -f '{{.Image}}' "$c")
  m=$(docker inspect --type container -f '{{range .Mounts}}{{if .RW}}{{println .Source "->" .Destination}}{{end}}{{end}}' "$c" | grep '^/' | grep -vE '^/((proc|sys|dev|run|var/run)(/.*)?)? -> ' || true)
  a=$1
  shift
  set -f
  IFS='
'
  for x in $m; do [ ! -d "${x%% -> *}" ] || set -- "$@" "./${x#* -> /}"; done
  unset IFS
  set +f
  if [ $# = 0 ]; then echo "НЕ СОХРАНЕНО: у контейнера нет папок и томов с данными"; return 0; fi
  docker stop -t 120 "$c"
  if docker run --rm --network none --user 0 --volumes-from "$c:ro" --entrypoint tar "$i" -czf - -C / "$@" > "$a.new" && gzip -t "$a.new"
  then mv -T "$a.new" "$a"; echo "архив данных готов"
  else rm -f "$a.new"; echo "НЕ СОХРАНЕНО: tar в контейнере не сработал, прежний архив на месте, данные скопируйте руками"
  fi
  docker start "$c"
}""",
    "untar": """untar() {
  k=$1 a=$2
  shift 2
  docker run --rm -i --network none --user 0 "$@" --entrypoint tar "$(docker inspect --type container -f '{{.Image}}' "$c")" "$k" - -C / < "$a"
}""",
}
_CALL = {n: re.compile(rf"(?:^|[ (;!]){n} ") for n in _FUNCS}
_HEREDOC = "KERVAX"


def as_root(lines: list[str]) -> str:
    """Строки одним скриптом sudo sh -eu, перед ними - функции из _FUNCS, которые они зовут. ValueError -
    перевод строки или невидимый символ в строке: он закрыл бы heredoc, и остальное выполнил бы shell
    админа."""
    if any(bad_line(x) or x.strip() == _HEREDOC for x in lines):
        raise ValueError("unsafe line for a root script")
    funcs = [f for n, f in _FUNCS.items() if any(_CALL[n].search(x) for x in lines)]
    return f"sudo sh -eu <<'{_HEREDOC}'\n{{\n" + "\n".join(funcs + lines) + f"\n}}\n{_HEREDOC}"


def _q(x: object) -> str:
    """Значение в скрипт root: без кавычки, перевода строки и невидимых символов."""
    if not isinstance(x, str) or not x or bad_chars(x):
        raise ValueError("unsafe value for a root script")
    return shlex.quote(x)


class Cmd:
    """Скрипты root для одного compose-проекта w (where). containers - [(имя, сервис)]: root() сверяет на
    ноде каждый. В теле: dc - docker compose этого проекта, svc - сервис первого контейнера, files -
    настоящие пути файлов в кавычках."""

    def __init__(self, w: dict, containers: list[tuple[str, str]], cli: str = "docker compose"):
        self.w, self.containers, self.cli = w, containers, cli
        self.svc = shlex.quote(containers[0][1])
        self.files = [f'"$f{i + 1}"' for i in range(len(w["paths"]))]

    dc = "dc"

    def _find(self) -> list[str]:
        w = self.w
        real = ",".join(f"$f{i + 1}" for i in range(len(w["paths"])))
        out = [f"proj={_q(w['project'])}", _L, *_AT.split("\n"), f"rd=$(readlink -f -- {_q(w['dir'])} || true)"]
        out += [f"f{i + 1}=$(readlink -f -- {_q(f)} || true)" for i, f in enumerate(w["paths"])]
        for name, svc in self.containers:
            sq = _q(svc) if svc else "''"  # сервис helper мог не назвать: тогда только по имени
            out += [guard(f"at {_q(name)} {sq}", STOP_NONE), guard(
                '[ "$(l project)" = "$proj" ]' + (f' && [ "$(l service)" = {sq} ]' if svc else "") +
                f' && case "$(l project.working_dir)" in {_q(w["dir"])}|"$rd") ;; *) false ;; esac'
                f' && case "$(l project.config_files)" in {_q(w["label"])}|"{real}") ;; *) false ;; esac', STOP_LABELS)]
        return out

    def root(self, body: list[str], bak: str = "", extra: tuple[str, ...] = (), only: str = "") -> str:
        """body под root в папке проекта. bak - суффикс копий, из которых body восстанавливает файлы (все или
        один, only), extra - еще файлы, которые читает body: в нем они "$x1", "$x2"..."""
        xs = [f'"$x{i + 1}"' for i in range(len(extra))]
        copies = [f + bak for f in ([only] if only else self.files) if bak]
        files = " ".join(f"-f {f}" for f in self.files)
        return as_root(self._find() + [f"x{i + 1}=$(readlink -f -- {_q(x)} || true)" for i, x in enumerate(extra)] + [
            "ef=$(l project.environment_file)",
            guard('case $ef in *,*) false ;; esac', STOP_ENV),
            '[ -z "$ef" ] || ef=$(readlink -f -- "$ef" || echo /nonexistent)',
            guard(" && ".join(['[ -d "$rd" ]'] + [f"[ -f {f} ]" for f in self.files] + ['{ [ -z "$ef" ] || [ -f "$ef" ]; }']), STOP_FILES),
        ] + ([guard(" && ".join(f"[ -f {x} ]" for x in copies + xs), STOP_COPY)] if copies or xs else []) + _OWN.split("\n") + [
            guard(" && ".join(['own "$rd"'] + [f"own {x}" for x in self.files + copies + xs]
                              + ['envok "$rd/.env"', '{ [ -z "$ef" ] || own "$ef"; }']), STOP_OWNER, 'ls -ld -- "$bad"'),
            'cd -- "$rd"',
            f'dc() {{ {self.cli} -p "$proj" --project-directory "$rd" {files} ${{ef:+--env-file "$ef"}} "$@"; }}',
        ] + body)

    def backup(self, suffix: str) -> list[str]:
        return [f"copy {f} {f}{suffix}" for f in self.files]

    def restore(self, suffix: str) -> list[str]:
        return [f"restore {f} {f}{suffix}" for f in self.files]

    def diff(self, suffix: str) -> list[str]:
        return [f"diff {f}{suffix} {f} || true" for f in self.files]

    def changed(self, edit: list[str], bad: str) -> list[str]:
        """Правка файлов с проверкой: изменилось ли хоть что-то. sed, не нашедший строку, молчит, и
        дальше перезапускали прежний файл: здесь последняя строка громко скажет, что правки нет."""
        cat = f"cat {' '.join(self.files)} | md5sum"
        return [f"H=$({cat})"] + edit + [verdict(f'[ "$({cat})" != "$H" ]', "файл изменен", bad)]

    def sed_in(self, svc: str, expr: str) -> str:
        """sed только в строках сервиса svc: такая же строка у соседнего не меняется, даже если у своего ее нет."""
        return f"sedin {_q(svc)} {shlex.quote(expr)} {' '.join(self.files)}"

    def check(self, name: str, svc: str, test: str, ok: str, bad: str) -> str:
        """Последняя строка шага: контейнер (в $c) работает и test прошел. Нет его - пустой docker inspect
        не сойдет за успех. name и svc - значения или переменные скрипта в кавычках."""
        return f'if at {name} {svc} && docker inspect -f "{{{{.State.Running}}}}" "$c" | grep -qx true; then {verdict(test, ok, bad)}; else echo "{GONE}"; fi'

    def alone(self) -> str:
        """Перед down всего проекта: сколько в нем контейнеров, говорит docker на ноде, а не отчет."""
        return guard('[ "$(docker ps -aq --filter "label=com.docker.compose.project=$proj" | wc -l)" -le 1 ]', STOP_DOWN)


class FoundCmd(Cmd):
    """То же для старого агента без меток в отчете: папку, файл и сервис скрипт берет на ноде из меток
    контейнера, дальше те же проверки. Файл один: про несколько агент должен сказать сам."""

    def __init__(self, name: str):
        self.name, self.svc, self.files, self.cli = name, '"$svc"', ['"$f1"'], "docker compose"

    def _find(self) -> list[str]:
        if not CONTAINER.fullmatch(self.name):
            raise ValueError("unsafe value for a root script")
        return [
            "proj=", _L, *_AT.split("\n"), guard(f"at {self.name} ''", STOP_NONE),
            "rd=$(l project.working_dir)", "f1=$(l project.config_files)", "svc=$(l service)", "proj=$(l project)",
            guard('[ -n "$rd" ] && [ -n "$f1" ] && [ -n "$svc" ] && [ -n "$proj" ]', STOP_LABELS),
            guard("case $f1 in *,*) false ;; esac", STOP_MANY),
            'case $f1 in /*) ;; *) f1=$rd/$f1 ;; esac',
            'f1=$(readlink -f -- "$f1" || true)', 'rd=$(readlink -f -- "$rd" || true)']


def save_data(name: str, w: dict | None, tgz: str) -> str:
    """Данные контейнера на запись - в архив tgz. Какие папки и тома, говорит docker inspect на ноде, а не
    отчет; w (where) - чтобы найти контейнер, который compose v2 переименовал."""
    known = bool(w and not w.get("bad"))
    return as_root([f"proj={_q(w['project']) if known else ''}", *_AT.split("\n"),
                    guard(f"at {_q(name)} {_q(w['service']) if known else chr(39) * 2}", STOP_NONE),
                    f"mkdir -p -m 700 {_q(posixpath.dirname(tgz))}", f"save {_q(tgz)}",
                    f"ls -lh {_q(posixpath.dirname(tgz))}"])


def load_data() -> tuple[list[str], list[str]]:
    """(проверить архив "$x1", пока ничего не изменено; остановить контейнер и вернуть из него данные)."""
    return ([guard('untar -tzf "$x1" >/dev/null', STOP_ARC)],
            ['docker stop "$c"', guard('untar -xzpf "$x1" --volumes-from "$c"',
                                       "НЕ ВОССТАНОВЛЕНО: архив распаковался не целиком, контейнер остановлен, ошибка выше")])


_SED_META = re.compile(r"[.*^$|\\\[\]]")


def sed_find(s: str) -> str:
    """Шаблон в s|...|...| буквально."""
    return _SED_META.sub(r"\\\g<0>", s)


def sed_repl(s: str) -> str:
    """Замена в s|...|...| буквально: \\, | и & экранированы; перевод строки начал бы новую команду
    sed (e - выполнить), его быть не может."""
    if "\n" in s or "\r" in s:
        raise ValueError("newline in sed replacement")
    return re.sub(r"([\\|&])", r"\\\1", s)


def ere(s: str) -> str:
    """Строка буквально в регулярке grep -E / sed -E."""
    return re.sub(r"([.\[\]()*+?{}|^$\\])", r"\\\1", s)


def verdict(test: str, ok: str, bad: str) -> str:
    """Последняя строка команды: проверить результат и сказать словами, вышло или нет. test - команда,
    которой важен только код выхода. Фразы без переменных: английская панель переводит их прямо в
    тексте команды (frontend/src/FixSteps.tsx, ECHO), новую фразу дописать и туда."""
    return f'{test} && echo "{ok}" || echo "{bad}"'


def guard(test: str, bad: str, then: str = "") -> str:
    """Строка скрипта под set -e: не прошла проверка - сказать словами (и выполнить then, например
    показать, что не так) и остановиться, ничего не меняя. Фраза, как у verdict, без переменных: ее
    переводит английская панель."""
    more = f"{then}; " if then else ""
    return f'{test} || {{ echo "{bad}"; {more}exit 1; }}'


def image_is(image: str) -> str:
    """Контейнер $c сейчас на образе image (как он записан в compose), для скрипта root."""
    return f"docker inspect -f '{{{{.Config.Image}}}}' \"$c\" | grep -qxF -- {shlex.quote(image)}"


def find_cmd(names: list[str]) -> str:
    """Где compose контейнеров: одна строка на контейнер - имя, папка, файлы, сервис."""
    fmt = " ".join(["{{.Name}}"] + [LABEL % k for k in ("project.working_dir", "project.config_files", "service")])
    return f"sudo docker inspect -f {shlex.quote(fmt)} " + " ".join(shlex.quote(n) for n in names)
