"""Откуда запущен контейнер и как назвать его в командах compose: папка, файлы, сервис.

Метки compose (com.docker.compose.project.working_dir, config_files, project, service) агент 2.41
присылает в поле compose каждого контейнера; по ним шаги "как исправить" пишутся готовыми путями,
без поиска на самой ноде. Пустой объект - контейнер запущен не из compose (docker run), поля нет
вовсе - агент старый.

Значения пишет агент (без root), а команды по ним админ выполняет от root: каждое сверяется с белым
списком здесь (where, CONTAINER, IMAGE_REF), а на ноде - с метками контейнера и владельцем путей
(root_script). Не прошло - шаг без команды.
"""
from __future__ import annotations

import os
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
# файлы, которые compose находит в папке сам: с ними -f в командах не нужен
DEFAULT_FILES = ("compose.yaml", "compose.yml", "docker-compose.yaml", "docker-compose.yml")
LABEL = "{{index .Config.Labels \"com.docker.compose.%s\"}}"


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
    """{"dir", "files", "service", "project", "flags", "label", "paths"}: files - имена относительно
    папки, paths - полные пути, label - метка config_files как есть, flags - -p (папка-симлинк дала бы
    другое имя проекта) и -f, если без него compose файлы не найдет; первый файл не в самой папке -
    еще --project-directory, иначе compose взял бы за папку проекта каталог файла. {} - не из compose,
    None - агент меток не присылает, {"bad": True, ...} - значения не прошли проверку: команд не будет."""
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
        return {"bad": True, "dir": "", "files": [], "service": "", "project": "", "flags": "", "label": "", "paths": []}
    first = names[0]
    plain = first in DEFAULT_FILES and (len(names) == 1 or (
        len(names) == 2 and names[1] == first.rsplit(".", 1)[0] + ".override." + first.rsplit(".", 1)[1]))
    flags = [f"-p {shlex.quote(proj)}"] + (["--project-directory ."] if "/" in first else []) + (
        [] if plain else [f"-f {shlex.quote(n)}" for n in names])
    return {"dir": d, "files": names, "service": svc, "project": proj, "flags": " ".join(flags),
            "label": label, "paths": lf[1]}


class Cmd:
    """Строки скрипта root для одного compose-проекта: docker compose с нужными -p/-f, копия файлов.
    containers - [(имя, сервис)]: root() сверяет на ноде каждый. svc - сервис первого."""

    def __init__(self, w: dict, containers: list[tuple[str, str]]):
        self.w, self.containers = w, containers
        self.dc = f"docker compose {w['flags']}"
        self.svc = shlex.quote(containers[0][1])
        self.files = [shlex.quote(n) for n in w["files"]]

    def root(self, body: list[str], bak: str = "", extra: tuple[str, ...] = ()) -> str:
        """body под root в папке проекта; bak - суффикс копий, из которых body восстанавливает файлы."""
        w = self.w
        return root_script(self.containers, w["project"], w["dir"], w["label"], w["paths"],
                           [p + bak for p in w["paths"] if bak] + list(extra), body)

    def backup(self, suffix: str) -> list[str]:
        """Симлинк на месте копии заменяется, а не ведет запись в свою мишень."""
        return [f"cp -p --remove-destination {f} {f}{suffix}" for f in self.files]

    def restore(self, suffix: str) -> list[str]:
        return [f"cp {f}{suffix} {f}" for f in self.files]

    def diff(self, suffix: str) -> list[str]:
        return [f"diff {f}{suffix} {f} || true" for f in self.files]

    def changed(self, edit: list[str], bad: str) -> list[str]:
        """Правка файлов с проверкой: изменилось ли хоть что-то. sed, не нашедший строку, молчит, и
        дальше перезапускали прежний файл: здесь последняя строка громко скажет, что правки нет."""
        cat = f"cat {' '.join(self.files)} | md5sum"
        return [f"H=$({cat})"] + edit + [verdict(f'[ "$({cat})" != "$H" ]', "файл изменен", bad)]

    def sed_in(self, svc: str, until: str, expr: str) -> str:
        """sed только в блоке сервиса: от строки "  svc:" до первой строки с until после нее.
        Так правка не заденет такую же строку у соседнего сервиса. svc - буквально: / закрыл бы адрес,
        и остаток имени стал бы командой sed (e - выполнить)."""
        start = "^ *" + re.sub(r"([.*^$\\\[\]/])", r"\\\1", svc) + ":"
        return f"sed -i {shlex.quote(f'/{start}/,/{until}/ {expr}')} {' '.join(self.files)}"


class FoundCmd(Cmd):
    """То же для старого агента без меток в отчете: папку, файл и сервис скрипт берет на ноде из меток
    контейнера в $dir, $file, $svc и $proj, дальше те же проверки владельца. Файл один: список -f так не разобрать."""

    def __init__(self, name: str):
        self.name, self.svc, self.files = name, '"$svc"', ['"$file"']
        self.dc = 'docker compose -p "$proj" --project-directory . -f "$file"'

    def root(self, body: list[str], bak: str = "", extra: tuple[str, ...] = ()) -> str:
        if not CONTAINER.fullmatch(self.name) or any(bad_chars(x) for x in extra):
            raise ValueError("unsafe value for a root script")
        own = ['own "$dir" d', 'own "$(dirname -- "$file")" d', 'own "$file" f'] + ([f'own "$file"{bak} f'] if bak else [])
        return as_root([
            f"c={shlex.quote(self.name)}",
            _LABEL_FN,
            "dir=$(l project.working_dir)", "file=$(l project.config_files)", "svc=$(l service)", "proj=$(l project)",
            guard('[ -n "$dir" ] && [ -n "$file" ] && [ -n "$svc" ] && [ -n "$proj" ]', STOP_LABELS),
            'case $file in /*) ;; *) file=$dir/$file ;; esac',
        ] + _enter('"$dir"', own + [f"own {shlex.quote(x)} f" for x in extra]) + body)


# Команды, которые меняют файлы проекта и поднимают его, выполняет root, а пути в отчет пишет агент
# (без root): подставь он свой каталог или файл - cp пошел бы по симлинку в /etc, а up поднял бы его
# compose. Поэтому скрипт сначала сверяет каталог, проект и файлы с метками самого контейнера (их
# ставит compose от root, агент их не подделает) и проверяет, что каталог и файлы принадлежат root и
# не открыты на запись другим. Не совпало - стоп, ничего не меняя. Пути из отчета - только для показа
# и этой сверки
STOP_LABELS = "СТОП: метки контейнера не совпали с тем, что показывает панель, ничего не изменено"
STOP_OWNER = ("СТОП: путь проекта доступен на запись не только владельцу проекта и root, ничего не изменено,"
              " поправьте руками")
_LABEL_FN = 'l() { docker inspect --type container -f "{{index .Config.Labels \\"com.docker.compose.$1\\"}}" "$c"; }'
# own ПУТЬ d|f: путь (после readlink -f) и все его предки до / принадлежат root или владельцу каталога
# проекта ($po), никогда пользователю kervax ($ku); o+w нельзя нигде (и /tmp-подобным sticky-каталогам);
# g+w - только у личной группы владельца (имя группы = имя владельца, без имен - gid = uid), и kervax
# не в ней ($kg). Владельца сверяем по uid: у пользователей без имени stat пишет одно и то же UNKNOWN.
# Не так - в $bad путь, на котором споткнулись (его покажет ls -ld)
_OWN_FN = """own() {
  bad=$1
  p=$(readlink -f -- "$1") || return 1
  bad=$p
  case $2 in d) [ -d "$p" ] ;; *) [ -f "$p" ] ;; esac || return 1
  while :; do
    bad=$p
    s=$(stat -c '%u %g %A %U %G' -- "$p") || return 1
    set -- $s
    [ "$1" != "$ku" ] && { [ "$1" = 0 ] || [ "$1" = "$po" ]; } || return 1
    case $3 in
      ????????w*) return 1 ;;
      ?????w*)
        case " $kg " in *" $2 "*) return 1 ;; esac
        case "$4 $5" in "UNKNOWN UNKNOWN") [ "$1" = "$2" ] ;; *) [ "$4" = "$5" ] ;; esac || return 1 ;;
    esac
    [ "$p" = / ] && return 0
    p=$(dirname -- "$p")
  done
}"""
_HEREDOC = "KERVAX"


def as_root(lines: list[str]) -> str:
    """Строки одним скриптом sudo sh -eu. ValueError - перевод строки или невидимый символ в строке:
    он закрыл бы heredoc, и остальное выполнил бы shell админа."""
    if any(bad_line(x) or x.strip() == _HEREDOC for x in lines):
        raise ValueError("unsafe line for a root script")
    return f"sudo sh -eu <<'{_HEREDOC}'\n{{\n" + "\n".join(lines) + f"\n}}\n{_HEREDOC}"


def _enter(d: str, own: list[str]) -> list[str]:
    """Проверить владельца путей (own) и войти в каталог проекта d, в настоящий путь ($rd)."""
    return [
        f"rd=$(readlink -f -- {d} || true)",
        'po=$(stat -c %u -- "$rd" 2>/dev/null || true)',
        "ku=$(id -u kervax 2>/dev/null || true)",
        "kg=$(id -G kervax 2>/dev/null || true)",
        *_OWN_FN.split("\n"),
        guard(" && ".join(own), STOP_OWNER, 'ls -ld -- "$bad"'),
        'cd -- "$rd"',
    ]


def root_script(containers: str | list[tuple[str, str]], project: str, d: str, files_label: str, files: list[str],
                extra: list[str], body: list[str]) -> str:
    """sudo sh -eu со сверкой меток и владельца, потом cd в каталог проекта (настоящий путь, после
    readlink -f) и body. containers - имя контейнера или [(имя, сервис)], сверяется каждый. files -
    абсолютные пути файлов compose (проверенные), files_label - метка config_files, как ее ставит
    compose, extra - еще файлы, которые читает или пишет body (готовый файл, копия для отката).
    Каталог-симлинк: наш же up пишет в метки настоящий путь ($rd), поэтому годится и он - иначе откат
    после него не прошел бы сверку. ValueError - значение с переводом строки, кавычкой или невидимым
    символом: команды не будет (перевод строки закрыл бы heredoc, и остальное выполнил бы shell админа)."""
    q = shlex.quote
    who = [(containers, "")] if isinstance(containers, str) else containers
    args = [n for n, _s in who] + [project, d, files_label, *files, *extra]
    if not who or not all(isinstance(x, str) and x and not bad_chars(x) for x in args) or any(bad_chars(s) for _n, s in who):
        raise ValueError("unsafe value for a root script")
    dirs = list(dict.fromkeys([d] + [os.path.dirname(f) for f in files]))
    own = [f"own {q(x)} d" for x in dirs] + [f"own {q(x)} f" for x in dict.fromkeys(files + extra)]
    real = ",".join('"$rd"/' + q(f[len(d) + 1:]) if f.startswith(d + "/") else q(f) for f in files)
    head = [f"rd=$(readlink -f -- {q(d)} || true)", _LABEL_FN]
    for name, svc in who:
        head += [f"c={q(name)}", guard(
            f'[ "$(l project)" = {q(project)} ]' + (f' && [ "$(l service)" = {q(svc)} ]' if svc else "")
            + f' && case "$(l project.working_dir)" in {q(d)}|"$rd") ;; *) false ;; esac'
            + f' && case "$(l project.config_files)" in {q(files_label)}|{real}) ;; *) false ;; esac', STOP_LABELS)]
    return as_root(head + _enter(q(d), own)[1:] + body)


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


def image_is(name: str, image: str) -> str:
    """Контейнер name сейчас на образе image (как он записан в compose), для скрипта root."""
    return f"docker inspect -f '{{{{.Config.Image}}}}' {shlex.quote(name)} | grep -qxF -- {shlex.quote(image)}"


def tar_guard() -> str:
    """Перед распаковкой: GNU tar (проверены 1.26-1.35) меняет симлинк на месте каталога на каталог из
    архива, а busybox пишет по нему, куда бы его ни вело. Данные тома пишет приложение, а распаковывает root."""
    return guard("tar --version 2>/dev/null | grep -q 'GNU tar'",
                 "СТОП: этот tar пишет по симлинкам, ничего не изменено, распакуйте архив руками")


def find_cmd(names: list[str]) -> str:
    """Где compose контейнеров: одна строка на контейнер - имя, папка, файлы, сервис."""
    fmt = " ".join(["{{.Name}}"] + [LABEL % k for k in ("project.working_dir", "project.config_files", "service")])
    return f"sudo docker inspect -f {shlex.quote(fmt)} " + " ".join(shlex.quote(n) for n in names)
