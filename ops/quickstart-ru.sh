#!/bin/sh
# Kervax: развернуть панель на чистом сервере одной командой.
#
#   curl -fsSL https://github.com/mihsergeev/Kervax/releases/latest/download/quickstart-ru.sh | sudo sh
#
# Что делает: ставит Docker (если его нет), поднимает caddy-docker-proxy для TLS,
# клонирует репозиторий, придумывает секреты, поднимает панель и печатает адрес
# с паролем администратора.
#
# Скрипт прикладывается к каждому GitHub Release в том виде, как он лежит в теге, поэтому
# команда выше запускает скрипт самого нового выпуска, а не main. Репозиторий ставится на
# этот тег, образы закрепляются на нем же (KERVAX_VERSION в .env): коммит в main попадает
# в установку только через выпуск. Повторный запуск обновляет до самого нового выпуска.
#
# Домен по умолчанию — <публичный-IP>.sslip.io. sslip.io — публичный DNS, который
# отвечает адресом, записанным в самом имени: 203.0.113.10.sslip.io → 203.0.113.10.
# Свой домен ничего не требует, поэтому Let's Encrypt выдаёт на него сертификат,
# и панель сразу открывается по https. Для постоянной установки лучше свой домен:
#   ... | sudo sh -s -- --domain kervax.example.com
#
# Сервер в локальной сети (ВМ для стенда, домашняя сеть) Let's Encrypt не видит, а
# домашний роутер часто вообще не резолвит <приватный-IP>.sslip.io (защита от DNS
# rebinding). Для этого случая:
#   ... | sudo sh -s -- --local-ca
# Панель открывается по https://<IP-в-локалке>, сертификат от внутреннего CA caddy,
# а команда установки агента в панели везет с собой корень этого CA.
#
# Ключевые опции:
#   --domain <имя>       домен вместо <IP>.sslip.io
#   --local-ca           локальная сеть: внутренний CA caddy вместо Let's Encrypt,
#                        адрес в локалке вместо sslip.io (docs/install.ru.md)
#   --allow-ips "A B"    пускать к панели только с этих адресов (у стоящей - новый список,
#                        "" открывает ее всем)
#   --build              собирать образы из исходников вместо готовых из GHCR
#                        (повторный запуск собирает снова)
#   --no-build           повторный запуск после --build: снова образы из GHCR
#   --dir <путь>         каталог установки (по умолчанию /opt/kervax)
#   --version <vX.Y.Z>   этот выпуск вместо последнего
#   --allow-downgrade    пустить повторный запуск на более старый выпуск (см. шаг 5)
#   --no-dump            без дампа базы перед обновлением (см. шаг 6)
#
# Это русская версия скрипта: она отличается только языком сообщений.
# Английская — ops/quickstart.sh.
set -eu

DOMAIN=""
DOMAIN_FROM_ENV=0
ALLOW_IPS=""
ALLOW_SET=0
BUILD=0
NO_BUILD=0
LOCAL_CA=0
DIR=/opt/kervax
VERSION=""
ALLOW_DOWNGRADE=0
NO_DUMP=0
REPO=https://github.com/mihsergeev/Kervax.git
CADDY_DIR="${KERVAX_CADDY_DIR:-/srv/caddy}"

# compose ставит переменную оболочки выше такой же строки .env, а скрипт смотрит только в .env: забытая KERVAX_VERSION
# запустила бы не те образы, что записаны в .env. Две другие сверяются с .env ниже
ENV_LIST=${COMPOSE_FILE:-}; ENV_PROJECT=${COMPOSE_PROJECT_NAME:-}
unset KERVAX_VERSION COMPOSE_FILE COMPOSE_PROJECT_NAME

while [ $# -gt 0 ]; do
    case "$1" in
        --domain) DOMAIN="$2"; shift 2 ;;
        --allow-ips) ALLOW_IPS="$2"; ALLOW_SET=1; shift 2 ;;
        --build) BUILD=1; NO_BUILD=0; shift ;;
        --no-build) NO_BUILD=1; BUILD=0; shift ;;
        --local-ca) LOCAL_CA=1; shift ;;
        --dir) DIR="$2"; shift 2 ;;
        --version) VERSION="$2"; shift 2 ;;
        --allow-downgrade) ALLOW_DOWNGRADE=1; shift ;;
        --no-dump) NO_DUMP=1; shift ;;
        -h|--help) sed -n '2,43p' "$0"; exit 0 ;;
        *) echo "неизвестный аргумент: $1" >&2; exit 2 ;;
    esac
done

[ "$(id -u)" = "0" ] || { echo "Запускайте от root (sudo)." >&2; exit 1; }

say() { printf '\n\033[1m→ %s\033[0m\n' "$*"; }
die() { printf '\n\033[31m✗ %s\033[0m\n' "$*" >&2; exit 1; }

# Домен и разрешенные адреса попадают в .env, метки caddy и команды ниже: проходят только имя
# хоста или адрес. Значение с | ; или переводом строки (или подмененный ответ api.ipify.org)
# выполняло команды от root через sed, которым писался .env.
# Проверяется значение целиком, а не построчно: перевод строки протащил бы что угодно мимо grep.
valid_host() {
    case "$1" in ''|*[!A-Za-z0-9.-]*) return 1 ;; esac
    printf '%s\n' "$1" | grep -Eqx '[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?(\.[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*'
}
valid_ipv4() {
    case "$1" in ''|*[!0-9.]*) return 1 ;; esac
    printf '%s\n' "$1" | grep -Eqx '([0-9]{1,3}\.){3}[0-9]{1,3}'
}
# Что в списке $1 не адрес и не сеть. caddy загружает один конфиг на все сайты и из-за одного неверного
# адреса отвергает его целиком: панель перестает открываться, а после перезапуска caddy и все
# остальные сайты за ним. Правила те же, что у caddy: без ведущих нулей, маски 0-32 и 0-128.
bad_ips() {
    L="$1" awk 'function v4(s,  p, i) {
            if (split(s, p, ".") != 4) return 0
            for (i = 1; i <= 4; i++) if (p[i] !~ /^(0|[1-9][0-9]?[0-9]?)$/ || p[i] + 0 > 255) return 0
            return 1
        }
        function v6(s,  p, i, n, c, g, t) {
            if (s !~ /:/ || s ~ /:::|^:[^:]|[^:]:$/) return 0
            n = split(s, p, ":")
            if (p[n] ~ /[.]/) { if (!v4(p[n])) return 0; p[n] = 0; g = 1 }
            for (i = 1; i <= n; i++) if (p[i] != "") { if (p[i] !~ /^[0-9A-Fa-f][0-9A-Fa-f]?[0-9A-Fa-f]?[0-9A-Fa-f]?$/) return 0; g++ }
            t = s; c = gsub(/::/, "", t)
            return c ? c == 1 && g < 8 : g == 8
        }
        BEGIN {
            n = split(ENVIRON["L"], l, " ")
            for (i = 1; i <= n; i++) {
                k = split(l[i], c, "/"); four = v4(c[1])
                if (c[1] ~ /:.*%./) sub(/%.*/, "", c[1])
                if (!(four || v6(c[1])) || k > 2 || (k == 2 && (c[2] !~ /^(0|[1-9][0-9]?[0-9]?)$/ || c[2] + 0 > (four ? 32 : 128)))) print l[i]
            }
        }'
}
IPS_HELP="Адрес выглядит как 203.0.113.10 или 2001:db8::10, у сети после него маска: 198.51.100.0/24 (0-32)
  или 2001:db8::/32 (0-128). Разделяются пробелами, без запятых и ведущих нулей"
wrong=$(bad_ips "$ALLOW_IPS" | tr '\n' ' ')
# a newline is a separator for awk and a new line of .env for the rest
case "$ALLOW_IPS" in *[!0-9A-Fa-f.:/\ ]*) wrong=${wrong:-$ALLOW_IPS} ;; esac
[ -z "$wrong" ] || die "в --allow-ips не адрес и не сеть: $wrong
  $IPS_HELP. Ничего не изменено"
ALLOW_IPS=$(printf '%s\n' "$ALLOW_IPS" | sed 's/  */ /g; s/^ //; s/ $//')

# Одно значение .env, как его читает compose: последняя строка, без кавычек, комментария и CR из Windows
env_get() {
    sed -n "s/^[[:space:]]*\(export[[:space:]]\{1,\}\)\{0,1\}$1[[:space:]]*=//p" "$DIR/.env" 2>/dev/null | tail -n 1 |
        tr -d '\r' | sed "s/[[:space:]]#.*//; s/^[[:space:]]*//; s/[[:space:]]*\$//; s/^[\"']//; s/[\"']\$//"
}

# Скрипт часто запускают сразу после сноса панели — из каталога, которого уже
# нет. Тогда git и docker падают невнятным «Unable to read current working
# directory», а скрипт объявляет, что не смог склонировать репозиторий: причина
# названа неверно, и искать её будут не там. Уходим в корень, предварительно
# развернув относительный --dir, пока текущий каталог ещё можно прочитать.
case "$DIR" in
    /*) ;;
    *) DIR="$(pwd 2>/dev/null || echo /root)/$DIR" ;;
esac
cd / || die "не удалось перейти в /"
[ "$DIR" = / ] || DIR=${DIR%/}

# Готовые образы есть только для amd64: говорим до того, как скачан Docker или что-либо еще.
case "$(uname -m)" in
    x86_64|amd64) ;;
    *) [ "$BUILD" = 1 ] || [ -f "$DIR/.env" ] || die "готовые образы есть только для amd64 (x86_64), а этот сервер - $(uname -m).
  Возьмите сервер amd64. Сборка из исходников (--build) на других процессорах не проверялась" ;;
esac

# У панели без caddy (за своим прокси или прямо на порту) в COMPOSE_FILE нет compose.caddy.yml. Этот скрипт
# добавил бы его: caddy занимает 80/443, а порт панели закрывается.
OLD_LIST=$(env_get COMPOSE_FILE)
if [ -f "$DIR/.env" ] && [ -n "$ENV_LIST" ] && [ "$ENV_LIST" != "$OLD_LIST" ]; then
    die "в окружении задано COMPOSE_FILE=$ENV_LIST, а в $DIR/.env - ${OLD_LIST:-такой строки нет}. Скрипт смотрит в .env:
  файлы, названные только в окружении (например, другое место базы), в запуск не попали бы. Ничего не изменено.
  Если панель работает с ними: впишите COMPOSE_FILE=$ENV_LIST в $DIR/.env. Если нет: unset COMPOSE_FILE. И запустите снова"
fi
case "$OLD_LIST" in
    *[!A-Za-z0-9._/:@+=,-]*) die "в COMPOSE_FILE в $DIR/.env есть символы, которые скрипт не может передать дальше: $OLD_LIST
  Оставьте простые имена файлов через двоеточие. Ничего не изменено" ;;
    *compose.caddy.yml*) ;;
    *) case "$OLD_LIST$(env_get KERVAX_BIND)" in
        ''|127.*|localhost:*|'[::1]:'*) ;;
        *) die "панель в $DIR опубликована без caddy: в ее .env COMPOSE_FILE=$OLD_LIST, KERVAX_BIND=$(env_get KERVAX_BIND).
  Этот скрипт поднял бы caddy на портах 80/443 и закрыл порт, на котором панель открывается сейчас. Ничего не изменено.
  Обновить ее как есть: команды из раздела об обновлении в docs/install.ru.md
  Перевести за caddy: добавьте compose.caddy.yml в COMPOSE_FILE (compose.yml:compose.ghcr.yml:compose.caddy.yml) и запустите снова" ;;
    esac ;;
esac

# "имя образ каталог" запущенного caddy-docker-proxy. Образ - тот, из которого создан контейнер:
# docker ps показывает вместо имени голый id, когда пересборка перенесла имя на другой образ,
# и caddy считался незапущенным. У образа своей сборки имя любое: его выдает команда
# (caddy docker-proxy) или то, что это caddy и он держит 80/443 из $CADDY_DIR. Одних слов в команде
# мало: другие контейнеры ждут хост с именем docker-proxy.
caddy_running() {
    docker inspect -f '{{slice .Name 1}} {{.Config.Image}}|{{index .Config.Labels "com.docker.compose.project.working_dir"}}|{{range .NetworkSettings.Ports}}{{range .}}{{.HostPort}} {{end}}{{end}}|"{{.Path}}" {{json .Args}}' \
        $(docker ps -q) 2>/dev/null | D="$CADDY_DIR" awk -F'|' '
            $1 ~ / .*caddy-docker-proxy/ { if (img == "") img = $1 " " $2; next }
            /\|.*caddy(" \["|","| )docker-proxy[" \\]/ { if (cmd == "") cmd = $1 " " $2; next }
            $2 == ENVIRON["D"] && $3 ~ /(^| )(80|443) / && ($1 ~ / .*caddy/ || $4 ~ /^"[^"]*caddy"/) { own = $1 " " $2 }
            END { r = img != "" ? img : (cmd != "" ? cmd : own); if (r != "") print r }'
}

# ── 1. Порты ─────────────────────────────────────────────────────────────────
# Порты 80/443 нужны Caddy для выпуска сертификата. Занятый порт — самая частая
# причина «сертификат не выпустился». Проверяем ДО установки Docker: иначе на машине,
# где ставить нечего, всё равно оставался бы установленный Docker.
for port in 80 443; do
    if ss -lnt 2>/dev/null | awk '{print $4}' | grep -qE "[:.]$port\$"; then
        # свой же caddy на этом порту помехой не является, но docker может быть
        # ещё не установлен — тогда порт занят точно не нами
        holder=$(command -v docker >/dev/null 2>&1 && docker ps --format '{{.Names}} {{.Ports}}' 2>/dev/null | grep ":$port->" | head -n 1 || true)
        [ -n "$holder" ] ||
            die "порт $port занят другим процессом — освободите его и повторите"
        [ -n "$(caddy_running)" ] ||
            die "порт $port опубликован контейнером ${holder%% *}, а он нужен caddy. Освободите его и повторите"
    fi
done

# caddy, который ставит этот скрипт, ищет сайты в сети caddy: новая панель в другой сети отвечала бы 503.
if [ "${KERVAX_CADDY_NETWORK:-caddy}" != caddy ] && [ ! -f "$DIR/.env" ] && [ ! -s "$CADDY_DIR/compose.yml" ] &&
        { ! command -v docker >/dev/null 2>&1 || [ -z "$(caddy_running)" ]; }; then
    die "задана KERVAX_CADDY_NETWORK=$KERVAX_CADDY_NETWORK, а caddy-docker-proxy не запущен. Эта переменная - для уже работающего
  своего caddy: она называет сеть docker, в которой он ищет сайты. Ничего не изменено.
  Без нее скрипт поставит caddy и сеть сам: запустите его снова без KERVAX_CADDY_NETWORK.
  Если у вас свой caddy, сначала запустите его"
fi

# ── 2. Docker ────────────────────────────────────────────────────────────────
if command -v docker >/dev/null 2>&1; then
    say "Docker уже есть: $(docker --version)"
else
    say "Ставлю Docker"
    # статус конвейера - это статус sh: пустой скрипт (get.docker.com недоступен) - успех
    curl -fsSL https://get.docker.com | sh >/dev/null && command -v docker >/dev/null 2>&1 ||
        die "не удалось поставить Docker: доступен ли get.docker.com? Поставьте Docker сами и запустите скрипт снова"
    echo "  $(docker --version)"
fi
docker compose version >/dev/null 2>&1 || die "нужен Docker Compose v2 (плагин compose)"
# compose.yml передает секреты панели в контейнеры файлами из значений .env (secrets: environment),
# а это compose умеет с 2.23.1. Старый остановился бы на старте панели, когда ее файлы уже заменены.
# Версию, которую он не печатает просто, пропускаем.
compose_ver=$(docker compose version --short 2>/dev/null | sed 's/^v//; s/[^0-9.].*//')
case "$compose_ver" in
    [0-9]*.[0-9]*.[0-9]*)
        [ "$(printf '%s\n2.23.1\n' "$compose_ver" | sort -t . -k 1,1n -k 2,2n -k 3,3n | head -n 1)" = 2.23.1 ] ||
            die "нужен Docker Compose 2.23.1 или новее, здесь $compose_ver: обновите пакет docker-compose-plugin" ;;
esac

# compose называет проект по имени каталога: и /opt/kervax, и /srv/kervax - "kervax". Панель,
# запущенная из второго, забирала контейнеры первой и поднималась пустой, а данные оставались в
# первом каталоге. Проверяется до любых изменений.
name=$(env_get COMPOSE_PROJECT_NAME)
[ -n "$name" ] || name=$(basename "$DIR" | tr '[:upper:]' '[:lower:]' | tr -cd 'a-z0-9_-' | sed 's/^[_-]*//')
if [ -f "$DIR/.env" ] && [ -n "$ENV_PROJECT" ] && [ "$ENV_PROJECT" != "$name" ]; then
    die "в окружении задано COMPOSE_PROJECT_NAME=$ENV_PROJECT, а по $DIR/.env проект называется '$name'. Скрипт смотрит в
  .env и запустил бы панель под этим именем рядом с контейнерами другого. Ничего не изменено.
  Если панель работает как '$ENV_PROJECT': добавьте в $DIR/.env строку COMPOSE_PROJECT_NAME=$ENV_PROJECT.
  Если нет: unset COMPOSE_PROJECT_NAME. И запустите снова"
fi
other=$(docker ps -a --filter "label=com.docker.compose.project=$name" \
    --format '{{.Label "com.docker.compose.project.working_dir"}}' </dev/null | grep . | sort -u || true)
here=$(readlink -f "$DIR" || echo "$DIR")
for d in $other; do
    [ "$(readlink -f "$d" || echo "$d")" != "$here" ] || other=""
done
if [ -f "$DIR/.env" ]; then
    # каталог перенесли сюда вместе с .env: контейнеры - этой же панели
    for d in $other; do [ -f "$d/.env" ] || other=""; done
elif [ -z "$other" ] && [ "$name" = kervax ] && [ "$here" != /opt/kervax ] && [ -f /opt/kervax/.env ]; then
    other=/opt/kervax    # остановлена через docker compose down
fi
if [ -n "$other" ]; then
    other=$(printf '%s\n' "$other" | head -n 1)
    die "панель уже стоит в $other, и docker compose перепутал бы их
  (проект он называет по имени каталога: $name). Ничего не изменено.
  Обновить ту панель:  этот скрипт с --dir $other
  Перенести ее в $DIR:  cd $other && docker compose down && cd / && mv $other $DIR
    и запустить снова с --dir $DIR
  Второй панели рядом нужны свой каталог и свой домен: --dir ${DIR}2 --domain <другое имя>
  (--local-ca на сервере может быть только у одной панели)"
fi

# Два PostgreSQL на одном каталоге портят данные, и в логе об этом ни слова. Под другим именем проекта compose не
# видит контейнеры, поднятые из этого каталога под прежним именем (mv без docker compose down) или по
# другому пути (symlink), и запускает вторую базу на тех же файлах. Каталог сравнивается по устройству и
# inode: работающий контейнер видит свой и после mv, остановленный ищется по пути, его может поднять
# перезагрузка.
pg_id=$(stat -Lc %d:%i "$DIR/data/postgres" 2>/dev/null || true)
if [ -n "$pg_id" ]; then
    # shellcheck disable=SC2046  # a list of ids
    used=$(docker inspect -f '{{$c := .}}{{range .Mounts}}{{$c.Name}}|{{$c.State.Pid}}|{{index $c.Config.Labels "com.docker.compose.project"}}|{{index $c.Config.Labels "com.docker.compose.project.working_dir"}}|{{.Source}}|{{.Destination}}|{{json $c.Config.Env}}{{println}}{{end}}' \
        $(docker ps -aq </dev/null) </dev/null 2>/dev/null | grep '"PGDATA=' | while IFS='|' read -r ct pid proj wd src dst _; do
            [ "$proj" != "$name" ] || continue
            id=""
            [ "$pid" = 0 ] || id=$(stat -Lc %d:%i "/proc/$pid/root$dst" 2>/dev/null || true)
            [ -n "$id" ] || id=$(stat -Lc %d:%i "$src" 2>/dev/null || true)
            [ "$id" != "$pg_id" ] || { printf '%s|%s|%s\n' "${ct#/}" "$proj" "$wd"; break; }
        done)
    if [ -n "$used" ]; then
        ct=${used%%|*}; wd=${used##*|}; proj=${used#*|}; proj=${proj%|*}
        [ "$wd" != "$DIR" ] || die "контейнеры из $DIR работают в проекте docker compose '$proj' ($ct), а этот скрипт поднял бы
  второй PostgreSQL на тех же данных в проекте '$name'. Ничего не изменено.
  Добавьте в $DIR/.env строку COMPOSE_PROJECT_NAME=$proj и запустите снова"
        if [ -n "$wd" ] && [ "$(readlink -f "$wd")" = "$here" ]; then
            die "база из $DIR уже принадлежит контейнеру $ct: $wd - тот же каталог, а два PostgreSQL
  на нем испортили бы данные. Ничего не изменено. Запустите скрипт с --dir $wd"
        fi
        [ -z "$proj" ] && down="docker rm -f $ct" || down="docker compose -p $proj down"
        die "база из $DIR уже принадлежит контейнеру $ct (запущен из ${wd:-неизвестного каталога}), а два PostgreSQL
  на одном каталоге испортили бы данные. Ничего не изменено.
  Если каталог переименовали: уберите контейнеры прежнего имени, данные останутся в $DIR, и запустите снова:
    $down"
    fi
fi

# ── 3. Домен ─────────────────────────────────────────────────────────────────
# Повторный запуск (обновление: quickstart без аргументов) оставляет то, что выбрал первый.
# Иначе панель, поставленная с --local-ca, переключалась обратно на Let's Encrypt и на
# <публичный-IP>.sslip.io, и адрес, по которому ее все открывают, переставал отвечать.
# То же с --build: такая панель уходила на образы GHCR, в которых нет ее KERVAX_AGENT_PUBKEY,
# и самообновление агентов молча выключалось.
if [ -f "$DIR/.env" ]; then
    # та же проверка списка, который уже лежит в .env: его правили руками или записала прежняя версия скрипта.
    # Ссылку на другую переменную ($) проверит сам caddy перед запуском
    if [ "$ALLOW_SET" = 0 ]; then
        wrong=$(bad_ips "$(env_get KERVAX_ALLOW_IPS)" | grep -vxF -e private_ranges | grep -vF '$' | tr '\n' ' ')
        [ -z "$wrong" ] || die "в KERVAX_ALLOW_IPS в $DIR/.env не адрес и не сеть: $wrong
  caddy из-за этого отвергает весь конфиг, и не открываются ни панель, ни остальные его сайты.
  $IPS_HELP. Ничего не изменено.
  Исправьте эту строку или запустите снова с --allow-ips \"верный список\" (--allow-ips \"\" открывает панель всем)"
    fi
    case "$OLD_LIST" in *compose.localca.yml*) LOCAL_CA=1 ;; esac
    if [ "$BUILD" = 0 ] && [ "$NO_BUILD" = 0 ]; then
        if [ -n "$OLD_LIST" ]; then
            case "$OLD_LIST" in *compose.ghcr.yml*) ;; *) BUILD=1 ;; esac
        elif grep -q '^KERVAX_AGENT_PUBKEY=..*' "$DIR/.env"; then
            BUILD=1    # установка старше COMPOSE_FILE: ее ключ работает только в образе, собранном здесь
        fi
        if [ "$BUILD" = 1 ]; then
            say "Панель собрана из исходников: собираю ее снова"
            echo "  (--no-build переводит ее на готовые образы из GHCR)"
        fi
    fi
    # Домен, который записал первый запуск. Правленое руками значение очищается от кавычек и CR
    # редактора из Windows, остальное странное в нем дает только предупреждение ниже: здесь оно не
    # попадает ни в sed, ни в awk, ни в текст команд, а caddy берет его из .env, как и раньше
    env_domain=$(env_get KERVAX_DOMAIN)
    if [ -z "$DOMAIN" ]; then
        DOMAIN=$env_domain
        [ -z "$DOMAIN" ] || DOMAIN_FROM_ENV=1
    elif [ -n "$env_domain" ] && [ "$DOMAIN" != "$env_domain" ]; then
        # домен пишет первый запуск. Смена здесь оставила бы всех агентов на прежнем адресе
        die "эта панель установлена как $env_domain, --domain это не меняет. Запустите без --domain,
  а как дать панели другое имя - в docs/install.ru.md (Свой домен)"
    fi
    # compose передает секреты панели файлами из .env (secrets: environment) и не запускает панель,
    # если строки любого из них нет: говорим сразу, пока ни один файл не заменен
    for k in KERVAX_JWT_SECRET KERVAX_ADMIN_PASSWORD KERVAX_DB_PASSWORD; do
        grep -Eq "^[[:space:]]*(export[[:space:]]+)?$k[[:space:]]*=" "$DIR/.env" ||
            die "в $DIR/.env нет строки $k, без нее панель не запустится. Верните ее (docs/install.ru.md, Секреты) и запустите снова"
        grep -Eq "^[[:space:]]*(export[[:space:]]+)?${k}[[:space:]]*=[[:space:]\"']*[^[:space:]\"']" "$DIR/.env" ||
            die "в $DIR/.env пустой $k: так остается после оборванного первого запуска. Если панель отсюда ни разу
  не работала, удалите $DIR/.env и запустите снова, иначе верните значение на место"
    done
fi
if [ -z "$DOMAIN" ] && [ "$LOCAL_CA" = "1" ]; then
    # Адрес панели - сам IP в локалке: нет имени, значит нечего прописывать в /etc/hosts
    # на каждой машине и нечего блокировать роутеру. Внутренний CA caddy выдает
    # сертификат и на IP-адрес.
    IP=$(ip -4 route get 1.1.1.1 2>/dev/null | sed -n 's/.* src \([0-9.]*\).*/\1/p' | head -1)
    [ -n "$IP" ] || IP=$(hostname -I 2>/dev/null | awk '{print $1}')
    [ -n "$IP" ] || die "не смог определить адрес в локальной сети, задайте --domain"
    DOMAIN="$IP"
    say "Локальная сеть, адрес панели - IP: $DOMAIN"
    echo "  (сертификат от внутреннего CA caddy, подробности в конце вывода)"
elif [ -z "$DOMAIN" ]; then
    IP=$(curl -fsS --max-time 10 https://api.ipify.org 2>/dev/null || true)
    valid_ipv4 "$IP" || IP=$(ip -4 route get 1.1.1.1 2>/dev/null | awk '{print $7; exit}')
    valid_ipv4 "$IP" || die "не смог определить внешний IP — задайте --domain"
    DOMAIN="$IP.sslip.io"
    say "Домен не задан, беру $DOMAIN"
    echo "  (sslip.io резолвится в $IP — Let's Encrypt выдаст на это имя сертификат)"
else
    say "Домен: $DOMAIN"
    if [ "$LOCAL_CA" = "1" ]; then
        echo "  (внутренний CA caddy. Имя должно резолвиться в панель на каждой машине"
        echo "  с агентом и на вашем компьютере: локальный DNS или /etc/hosts, см. docs/install.ru.md)"
    fi
fi
if ! valid_host "$DOMAIN"; then
    [ "$DOMAIN_FROM_ENV" = 1 ] || die "домен - имя хоста или IPv4-адрес (буквы, цифры, - и .)"
    say "ВНИМАНИЕ: KERVAX_DOMAIN в $DIR/.env - не просто имя хоста или IPv4-адрес: $DOMAIN"
    echo "  Обновление идет с ним, caddy берет его из .env, как и раньше. Если панель не откроется, исправьте его там."
fi

all_labels() {      # имя|запущен|проект|каталог|метка|значение для каждого контейнера
    # shellcheck disable=SC2046  # a list of ids
    docker inspect -f '{{$c := .}}{{range $k, $v := .Config.Labels}}{{$c.Name}}|{{$c.State.Running}}|{{index $c.Config.Labels "com.docker.compose.project"}}|{{index $c.Config.Labels "com.docker.compose.project.working_dir"}}|{{$k}}|{{$v}}{{println}}{{end}}' \
        $(docker ps -aq </dev/null) </dev/null 2>/dev/null
}
# default_sni, без которого панель с --local-ca не открыть по голому IP, один на весь caddy: вторая панель
# забрала бы его, и первая отдавала бы по IP сертификат второй: ее агенты такой не принимают. Панели, у которой
# он уже есть, это только сообщается.
if [ "$LOCAL_CA" = 1 ]; then
    used=$(all_labels | N="$name" awk -F'|' '
        $3 != ENVIRON["N"] && $5 ~ /^caddy(_[0-9]+)?\.([0-9]+_)?default_sni$/ { print substr($1, 2) "|" $3 "|" $4; exit }')
    if [ -n "$used" ]; then
        ct=${used%%|*}; wd=${used##*|}; proj=${used#*|}; proj=${proj%|*}
        [ -z "$proj" ] && down="docker rm -f $ct" || down="docker compose -p $proj down"
        case "$OLD_LIST" in
            *compose.localca.yml*)
                say "ВНИМАНИЕ: контейнер $ct (запущен из ${wd:-неизвестного каталога}) тоже задает caddy default_sni"
                echo "  default_sni один на весь caddy, поэтому из двух панелей с --local-ca верный сертификат по голому IP отдает только одна."
                echo "  Если та больше не нужна, уберите ее контейнеры: $down" ;;
            *)  die "--local-ca уже занят контейнером $ct (запущен из ${wd:-неизвестного каталога}). Он задает default_sni,
  один на весь caddy: со вторым та панель отдавала бы по своему IP сертификат новой, и ее агенты
  не подключились бы. Ничего не изменено.
  Поставьте новую панель с публичным доменом и без --local-ca или на другой сервер.
  Если та больше не нужна (например, ее каталог перенесли), уберите ее контейнеры: $down" ;;
        esac
    fi
fi

# Домен, который есть у двух контейнеров, caddy отдает обоим по очереди: две панели под одним именем отвечают
# 401 на каждый второй вход. Новая панель не берет имя, которое уже кто-то обслуживает; стоящая
# ищет только другой Kervax, в том числе остановленный: свои контейнеры могут добавлять пути к ее сайту.
[ -f "$DIR/.env" ] && new=0 || new=1
used=$(all_labels | N="$name" H="$DOMAIN" NEW="$new" awk -F'|' '
        $3 == ENVIRON["N"] { next }
        $5 == "caddy.handle_1.@denied.not.remote_ip" { panel[$1] = 1 }
        $5 ~ /^caddy(_[0-9]+)?$/ {
            n = split(tolower($6), site, /[ ,]+/)
            for (i = 1; i <= n; i++) {
                sub(/^https:\/\//, "", site[i]); sub(/(:443)?(\/.*)?$/, "", site[i])
                if (site[i] == tolower(ENVIRON["H"])) hit[$1] = substr($1, 2) "|" $3 "|" $4
            }
            up[$1] = $2
        }
        END { for (c in hit) if (panel[c] || (ENVIRON["NEW"] == 1 && up[c] == "true")) { print hit[c]; exit } }')
if [ -n "$used" ]; then
    ct=${used%%|*}; wd=${used##*|}; proj=${used#*|}; proj=${proj%|*}
    [ -z "$proj" ] && down="docker rm -f $ct" || down="docker compose -p $proj down"
    die "домен $DOMAIN уже принадлежит контейнеру $ct (запущен из ${wd:-неизвестного каталога}): caddy отдавал бы
  запросы обоим по очереди, и вход не удавался бы через раз. Ничего не изменено.
  Новой панели нужно свое имя: --domain <другое имя>
  Если та больше не нужна (например, ее каталог перенесли), уберите ее контейнеры: $down"
fi

# Номер недели: слои пакетов ОС (caddy, --build) пересобираются, когда он меняется.
KERVAX_DEPS_EPOCH=$(date -u +%G-%V)
export KERVAX_DEPS_EPOCH

# ── 4. Caddy ─────────────────────────────────────────────────────────────────
# --ipv6 здесь не для красоты. В сети без IPv6 docker проносит IPv6-соединения
# через свой userland-прокси, и caddy видит не клиента, а адрес шлюза моста: белый
# список по IP перестаёт различать кого-либо и пускает всех, кто пришёл по IPv6.
# С IPv6 в сети порт пробрасывается через ip6tables и адрес доходит настоящим.
# Старый docker, который так не умеет, откатывается на IPv4 - тогда порты ниже
# публикуются только на IPv4, и по IPv6 до caddy никто не доходит.
if ! docker network inspect caddy >/dev/null 2>&1; then
    docker network create --ipv6 caddy >/dev/null 2>&1 || docker network create caddy >/dev/null
fi
NET_IPV6=$(docker network inspect caddy -f '{{.EnableIPv6}}' 2>/dev/null || true)
if [ "$NET_IPV6" = "true" ]; then
    CADDY_PORTS='["80:80", "443:443"]'
else
    CADDY_PORTS='["0.0.0.0:80:80", "0.0.0.0:443:443"]'
fi
# compose-файл caddy в том виде, как его пишет этот скрипт; __PORTS__ и __DGID__ подставляются
# ниже. Файл одинаковый с английской версией скрипта, поэтому и комментарий в нем английский.
# caddy смотрит в интернет, поэтому docker-сокет ему не даем (дыра в caddy была бы root на
# хосте): список контейнеров, сети и события он читает через прокси только на чтение, и
# подключаться к нему может только caddy.
caddy_template() {
    cat <<'YML'
# Written by the Kervax quickstart: a repeated run rewrites this file to update caddy.
# A file with any line of your own is left alone (the run warns about it instead).
services:
  caddy:
    image: local/kervax-caddy-docker-proxy:2.11.9
    pull_policy: build
    build:
      context: .
      args:
        DEPS_EPOCH: ${KERVAX_DEPS_EPOCH:-}
      labels:
        kervax.deps-epoch: ${KERVAX_DEPS_EPOCH:-}
      dockerfile_inline: |
        FROM caddy:2.11.9-builder-alpine@sha256:9b3b78b3c3217d80a9c3b1ed0bef225f88a08b13b6ab49d2acb9c25236ce2d8b AS xcaddy
        FROM golang:1.27.5-alpine@sha256:8a75a689dd0c842764e6df05ff6d8a06fd2c2824f3668352f747bef28e6b39fa AS build
        COPY --from=xcaddy /usr/bin/xcaddy /usr/bin/xcaddy
        RUN GOTOOLCHAIN=local xcaddy build v2.11.9 --output /out/caddy \
              --with github.com/lucaslorentz/caddy-docker-proxy/v2@v2.13.1 \
              --replace golang.org/x/net=golang.org/x/net@v0.65.0 \
              --replace github.com/klauspost/compress=github.com/klauspost/compress@v1.21.0 && \
              go clean -cache -modcache
        FROM caddy:2.11.9-alpine@sha256:003a97808e781aa9f7e75cc2f43d34d461099031faf5e20faefb9f61126836f0
        ARG DEPS_EPOCH
        RUN apk upgrade --no-cache
        COPY --from=build /out/caddy /usr/bin/caddy
        CMD ["caddy", "docker-proxy"]
    restart: unless-stopped
    logging: {driver: json-file, options: {max-size: 10m, max-file: "3"}}
    ports: __PORTS__
    environment:
      CADDY_INGRESS_NETWORKS: caddy
      DOCKER_HOST: tcp://docker-api:2375
    volumes:
      - ./data:/data
    networks: [caddy, docker-api]
    depends_on: [docker-api]
  docker-api:
    image: wollomatic/socket-proxy:1.14.0@sha256:fead157c4de4092461267092be49c993c2e6dd296a54c89ed04b8c870016b045
    restart: unless-stopped
    logging: {driver: json-file, options: {max-size: 10m, max-file: "3"}}
    user: "65534:__DGID__"
    read_only: true
    mem_limit: 64M
    cap_drop: [ALL]
    security_opt: ["no-new-privileges:true"]
    volumes:
      - /var/run/docker.sock:/var/run/docker.sock:ro
    networks: [docker-api]
    command:
      - -loglevel=warn
      - -listenip=0.0.0.0
      - -allowfrom=caddy
      - -shutdowngracetime=5
      - -watchdoginterval=600
      - -stoponwatchdog
      - -allowHEAD=/_ping
      - -allowGET=/(v[0-9]+\.[0-9]+/)?(_ping|version|info|events|containers/json|networks(/[a-zA-Z0-9][a-zA-Z0-9_.-]*)?)
networks:
  caddy:
    external: true
  docker-api:
    internal: true
YML
}
caddy_write() {     # заполненный файл в $1
    caddy_template | sed "s|__PORTS__|$CADDY_PORTS|; s|__DGID__|$(stat -c %g /var/run/docker.sock)|" > "$1"
}
# Наш - файл, каждую строку которого написала какая-то версия этого скрипта: нынешний шаблон
# или прежний (их строки ниже), без учета портов и группы docker. Хоть одна чужая строка -
# сайт, том, комментарий - и файл остается как есть.
caddy_ours() {
    [ -s "$CADDY_DIR/compose.yml" ] || return 1
    known=$(caddy_template; cat <<'OLD'
    image: lucaslorentz/caddy-docker-proxy:2.10-alpine
    image: lucaslorentz/caddy-docker-proxy:2.13.1-alpine
    image: wollomatic/socket-proxy:1
    image: wollomatic/socket-proxy:1.13.1
    image: wollomatic/socket-proxy:1.13.2@sha256:ff95d6ff6c27853005ef85eb8f4ab5923dc3d2f1e055f98fb6aeeaceec3fe848
        FROM caddy:2.11.9-builder-alpine@sha256:646fee578e680989ca5c7fd1ce6f1de574d19fd71ef2221810cc0510a9f40c86 AS xcaddy
        FROM golang:1.27.4-alpine@sha256:70bd7ddea8b6cbe5d6943cde279d6b67feb10cc924fb9100d1d8757c1575b280 AS build
        FROM golang:1.27.5-alpine@sha256:5f45016684b61f62471a0fb44e9f5db16a4583df2cd2897c8e601123415c124d AS build
              --replace golang.org/x/net=golang.org/x/net@v0.62.0
              --replace golang.org/x/net=golang.org/x/net@v0.64.0 \
              --replace github.com/klauspost/compress=github.com/klauspost/compress@v1.20.2
              --replace github.com/klauspost/compress=github.com/klauspost/compress@v1.21.0
    networks: [caddy]
      - -allowHEAD=^/_ping$$
      - -allowGET=^/(v[0-9.]+/)?(_ping|version|info|events|containers/json|networks(/[a-zA-Z0-9_.-]+)?)$$
OLD
)
    sed -e 's/^    ports: .*/    ports: __PORTS__/' -e 's/^    user: "65534:[0-9]*"$/    user: "65534:__DGID__"/' \
        "$CADDY_DIR/compose.yml" | (
        while IFS= read -r line; do
            printf '%s\n' "$known" | grep -qxF -e "$line" || exit 1
        done
    )
}

# Сеть docker, в которую панель входит ради caddy (KERVAX_CADDY_NETWORK). Caddy этого скрипта ищет
# сайты в сети caddy, чужой может искать в другой, и панель из сети caddy работала бы, но была
# недоступна. Свое имя в .env или в окружении скрипта остается, с предупреждением, если работающий
# caddy там не ищет: где ищет наш, может менять compose.override.yml.
CADDY_NET=${KERVAX_CADDY_NETWORK:-}
[ -n "$CADDY_NET" ] || CADDY_NET=$(env_get KERVAX_CADDY_NETWORK)
CADDY_NET=${CADDY_NET:-caddy}
docker network inspect "$CADDY_NET" >/dev/null 2>&1 || die "сети docker $CADDY_NET нет, а панель должна в нее войти (KERVAX_CADDY_NETWORK в $DIR/.env).
  Впишите туда сеть, в которой ваш caddy ищет сайты (docker network ls). Панель не тронута"
caddy_network() {   # сеть, в которой ищет caddy $1; с $2 (у панели сеть уже задана) только сверяется
    nets=$(docker inspect -f '{{range .Config.Env}}{{println .}}{{end}}' "$1" 2>/dev/null \
        | sed -n 's/^CADDY_INGRESS_NETWORKS=//p' | tr ',' ' ')
    if [ -z "$nets" ]; then
        nets=$(docker inspect -f '{{range $n, $v := .NetworkSettings.Networks}}{{$n}} {{end}}' "$1" 2>/dev/null \
            | tr ' ' '\n' | grep -vx -e bridge -e host -e none -e '' | tr '\n' ' ')
        case "${nets% }" in *' '*) many=1 ;; *) many=0 ;; esac
    else
        many=0
    fi
    case " $nets " in *" $CADDY_NET "*) return 0 ;; esac
    if [ "$CADDY_NET" != caddy ] || [ -n "${2:-}" ]; then
        [ -n "$nets" ] || return 0
        say "ВНИМАНИЕ: caddy ($1) не ищет сайты в сети docker $CADDY_NET"
        echo "  Панель входит в нее из-за KERVAX_CADDY_NETWORK=$CADDY_NET в $DIR/.env, а caddy ищет в: ${nets% }."
        echo "  Если панель не открывается (503), впишите туда в KERVAX_CADDY_NETWORK сеть caddy и запустите скрипт снова."
        return 0
    fi
    if [ -z "$nets" ] || [ "$many" = 1 ]; then
        say "ВНИМАНИЕ: не удалось понять, в какой сети docker этот caddy ищет сайты"
        echo "  Его сети: ${nets:-своих нет}. Панель входит в caddy. Если она не откроется, впишите нужную"
        echo "  в KERVAX_CADDY_NETWORK в $DIR/.env и запустите этот скрипт еще раз."
        return 0
    fi
    CADDY_NET=$(echo "$nets" | awk '{ print $1 }')
    echo "  Он ищет сайты в сети $CADDY_NET: панель войдет в нее."
}

# Повторный запуск обновляет и caddy, если он наш: compose-файл в $CADDY_DIR написал этот
# скрипт, и запущенный caddy поднят из него. Иначе caddy первой установки так и оставался
# прежним. Чужой caddy не трогаем, только называем.
GW_SHARED=0
caddy_line=$(caddy_running)
caddy_wd=$(printf '%s\n' "$caddy_line" | cut -d' ' -f3-)
if [ -n "$caddy_line" ] && { [ "$caddy_wd" != "$CADDY_DIR" ] || ! caddy_ours; }; then
    say "ВНИМАНИЕ: caddy-docker-proxy запущен, но не из $CADDY_DIR/compose.yml этого скрипта"
    echo "  (${caddy_wd:-запущен не через docker compose}). Здесь он не обновляется: обновляйте"
    echo "  его сами, панели от него нужна только сеть docker, в которой он ищет сайты."
    caddy_network "${caddy_line%% *}" "$(env_get KERVAX_CADDY_NETWORK)"
    # порты открыты и по IPv6, а в сети его нет: такого клиента docker передает с адреса шлюза
    NET_IPV6=$(docker network inspect "$CADDY_NET" -f '{{.EnableIPv6}}' 2>/dev/null || true)
    if [ "$NET_IPV6" != "true" ] && docker inspect -f '{{range .NetworkSettings.Ports}}{{range .}}{{.HostIp}} {{end}}{{end}}' \
            "${caddy_line%% *}" 2>/dev/null | grep -q ::; then
        GW_SHARED=1
        say "ВНИМАНИЕ: сеть docker $CADDY_NET без IPv6, а порты caddy открыты и по IPv6"
        echo "  Любой клиент по IPv6 приходит к caddy с адреса шлюза моста. Белый список их не различает,"
        echo "  поэтому этот адрес в него не входит: по IPv6 панель не откроется ни у кого."
        echo "  Либо публикуйте порты caddy только на 0.0.0.0, либо пересоздайте сеть с IPv6 (остановить"
        echo "  все стеки в ней, затем docker network rm $CADDY_NET && docker network create --ipv6 $CADDY_NET)"
        echo "  и запустите этот скрипт еще раз."
    fi
elif [ -s "$CADDY_DIR/compose.yml" ] && ! caddy_ours; then
    [ "$(docker network inspect "$CADDY_NET" -f '{{.EnableIPv6}}' 2>/dev/null)" = true ] || GW_SHARED=1
    say "ВНИМАНИЕ: caddy-docker-proxy не запущен, а $CADDY_DIR/compose.yml не от этого скрипта"
    echo "  Файл оставлен как есть. Поднимите свой caddy-docker-proxy сами: без него в сети"
    echo "  caddy панель не откроется по https."
else
    mkdir -p "$CADDY_DIR"
    caddy_write "$CADDY_DIR/compose.yml.new"
    # пересобирается, если изменился файл или последняя сборка была на другой неделе: пакеты Alpine
    # в образе обновляются раз в неделю, остальное берется из кэша сборки
    caddy_week=$(docker image inspect -f '{{index .Config.Labels "kervax.deps-epoch"}}' \
        "$(sed -n 's/^    image: \(local\/.*\)/\1/p' "$CADDY_DIR/compose.yml.new")" 2>/dev/null || true)
    if [ "$caddy_week" = "$KERVAX_DEPS_EPOCH" ] && cmp -s "$CADDY_DIR/compose.yml.new" "$CADDY_DIR/compose.yml"; then
        rm -f "$CADDY_DIR/compose.yml.new"
        caddy_build=""
    else
        caddy_build="--build"
    fi
    # проект compose того caddy, что уже есть, запущенного или остановленного: поднятый когда-то с COMPOSE_PROJECT_NAME
    # в окружении, он не 'caddy', и простой up создал бы рядом вторую пару контейнеров на тех же портах
    caddy_project=$(for all in '' -a; do
        docker ps $all --filter "label=com.docker.compose.project.working_dir=$CADDY_DIR" \
            --filter label=com.docker.compose.service=caddy --format '{{.Label "com.docker.compose.project"}}'
    done 2>/dev/null | head -n 1)
    caddy_compose() { (cd "$CADDY_DIR" && docker compose ${caddy_project:+-p "$caddy_project"} "$@" </dev/null >/dev/null); }
    caddy_up() { caddy_compose up -d --no-build && rm -f "$CADDY_DIR/compose.yml.prev"; }
    # сборка из нового файла до того, как он встанет на место прежнего: оборванный здесь запуск соберет снова
    caddy_make() { [ -z "$caddy_build" ] || caddy_compose -f compose.yml.new build; }
    if [ -n "$caddy_line" ] && [ -z "$caddy_build" ]; then
        say "caddy-docker-proxy в $CADDY_DIR уже свежий"
        # оборванный после сборки запуск оставил контейнер на прежнем образе; иначе ничего не меняется
        caddy_up || echo "  docker compose up в $CADDY_DIR не удался, caddy работает как есть"
    elif [ -n "$caddy_line" ]; then
        say "Обновляю caddy-docker-proxy в $CADDY_DIR"
        cp -p "$CADDY_DIR/compose.yml" "$CADDY_DIR/compose.yml.prev"
        if ! { caddy_make && mv -f "$CADDY_DIR/compose.yml.new" "$CADDY_DIR/compose.yml" && caddy_up; }; then
            rm -f "$CADDY_DIR/compose.yml.new"
            mv -f "$CADDY_DIR/compose.yml.prev" "$CADDY_DIR/compose.yml"
            caddy_compose up -d 2>/dev/null || true
            say "ВНИМАНИЕ: caddy обновить не удалось, остается прежний"
            echo "  Его файл возвращен в $CADDY_DIR/compose.yml. Панель ставится все равно;"
            echo "  чтобы обновить caddy, запустите этот скрипт еще раз позже."
        fi
    else
        say "Поднимаю caddy-docker-proxy (TLS и сертификаты)"
        caddy_make || die "caddy не собрался"
        [ -z "$caddy_build" ] || mv -f "$CADDY_DIR/compose.yml.new" "$CADDY_DIR/compose.yml"
        caddy_up || die "caddy не поднялся"
    fi
    ct=$(caddy_running)
    [ -z "$ct" ] || caddy_network "${ct%% *}" compare
fi

# ── 5. Репозиторий ───────────────────────────────────────────────────────────
# Выпуск, а не main: скрипты ниже работают от root, и образы должны им соответствовать.
# Последний выпуск - старший стабильный тег vX.Y.Z, у которого образы уже в реестре: в этом
# порядке ops/release-latest.sh двигает образы latest. "Последний релиз" GitHub не используется:
# бэкпорт, опубликованный после более новой версии, становится им и увел бы панель назад. Тег
# появляется за минуты до своих образов (Release workflow), а упавший workflow оставляет тег без
# них насовсем: такой тег пропускается, пока в $DIR и .env ничего не изменено.
# --build собирает образы сам и берет старший тег.
command -v git >/dev/null 2>&1 || (apt-get update -qq && apt-get install -y -qq git) >/dev/null 2>&1 ||
    die "нужен git, и поставить его не удалось: поставьте его и запустите скрипт снова"
IMAGES=ghcr.io/mihsergeev      # владелец в нижнем регистре, как публикует release.yml
stable_tags() {                # стабильные теги репозитория, старший первым
    git ls-remote --tags --refs "$REPO" 'refs/tags/v*' 2>/dev/null | cut -f2 | sed -n 's#^refs/tags/##p' \
        | grep -E '^v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$' \
        | sort -t . -k 1.2,1nr -k 2,2nr -k 3,3nr
}
# 0 - оба образа выпуска $1 есть в реестре, 1 - реестр ответил, что образа нет,
# 2 - не ответил с трех попыток, 3 - отказал в доступе: эти два о самом выпуске ничего не говорят
published() {
    for image in kervax-backend kervax-frontend; do
        try=1
        until REG_ERR=$(docker manifest inspect "$IMAGES/$image:${1#v}" 2>&1 >/dev/null); do
            case "$REG_ERR" in
                *"manifest unknown"*|*"no such manifest"*) return 1 ;;
                *denied*|*nauthorized*|*"authentication required"*) return 3 ;;
            esac
            [ "$try" -lt 3 ] || return 2
            try=$((try + 1))
            sleep 5
        done
    done
}
registry_failed() {            # $1 - код published
    [ "$1" != 3 ] || die "${IMAGES%%/*} отказал в доступе к $IMAGES: $REG_ERR
  Образы панели там открытые, так что скорее всего мешает старый вход: docker logout ${IMAGES%%/*} (от root).
  Для своего закрытого реестра: docker login ${IMAGES%%/*} (от root). И запустите снова. Панель не тронута"
    die "${IMAGES%%/*} не ответил с трех попыток: $REG_ERR
  Запустите скрипт позже или соберите из исходников: --build. Панель не тронута"
}
# ver_lt A B: версия A (без v) ниже B, по числам; суффиксы пре-релизов не учитываются
ver_lt() {
    [ "${1%%-*}" != "${2%%-*}" ] &&
        [ "$(printf '%s\n%s\n' "${1%%-*}" "${2%%-*}" | sort -t . -k 1,1n -k 2,2n -k 3,3n | head -n 1)" = "${1%%-*}" ]
}
SKIPPED=""
if [ -n "$VERSION" ]; then
    TAG="v${VERSION#v}"
    # значение целиком, а не построчно: перевод строки протащил бы мимо grep что угодно
    case "$TAG" in *[!0-9A-Za-z.-]*) TAG="" ;; esac
    printf '%s\n' "$TAG" | grep -Eqx 'v[0-9]+\.[0-9]+\.[0-9]+(-[0-9A-Za-z.-]+)?' \
        || die "--version должен выглядеть как vX.Y.Z"
    rc=0
    [ "$BUILD" = 1 ] || published "$TAG" || rc=$?
    [ "$rc" -lt 2 ] || registry_failed "$rc"
    [ "$rc" = 0 ] || die "образов $TAG нет в $IMAGES (еще не опубликованы?).
  Выберите другой выпуск, подождите несколько минут после свежего тега или соберите из исходников: --build"
else
    TAG=""
    n=0
    for t in $(stable_tags); do
        rc=0
        [ "$BUILD" = 1 ] || published "$t" || rc=$?
        [ "$rc" -lt 2 ] || registry_failed "$rc"
        if [ "$rc" = 0 ]; then TAG=$t; break; fi
        echo "  $t: образов в $IMAGES (еще) нет, смотрю предыдущий выпуск"
        SKIPPED=${SKIPPED:-$t}
        n=$((n + 1))
        [ "$n" -lt 5 ] || break
    done
    [ -n "$TAG" ] || [ "$n" = 0 ] || die "ни у одного из последних $n выпусков нет образов в $IMAGES
  Соберите из исходников: --build"
    [ -n "$TAG" ] || die "не удалось получить выпуски с github.com: доступен ли он? Или укажите --version vX.Y.Z"
fi
if [ -d "$DIR/.git" ]; then
    say "Обновляю $DIR до $TAG"
    # только этот тег: изменившийся на сервере тег отвергается, а не перенимается
    git -C "$DIR" fetch -q origin "refs/tags/$TAG:refs/tags/$TAG" >/dev/null || die "не удалось получить $TAG в $DIR"
    # Назад сам не идет: базу уже мигрировал более новый код, и старый бэкенд падает на старте
    # на незнакомой ревизии (alembic) и перезапускается по кругу.
    CUR=$(env_get KERVAX_VERSION)
    printf '%s\n' "$CUR" | grep -Eqx '[0-9]+\.[0-9]+\.[0-9]+(-[0-9A-Za-z.-]+)?' || CUR=""
    BACK=""
    if [ -n "$CUR" ]; then
        # установленный выпуск известен: важен только его номер (обновление с бэкпорт-выпуска -
        # не потомок более нового тега, и это нормально)
        ver_lt "${TAG#v}" "$CUR" && BACK="$TAG - более ранняя, чем установленная $CUR.
  В базе может быть уже более новая схема, и старая панель на ней не запустится.
  --allow-downgrade - только вместе с бэкапом базы $TAG для восстановления"
    elif printf '%s\n' "$OLD_LIST" | grep -q 'compose\.ghcr\.yml'; then
        # Поставлена из main до закрепления на выпусках, на образах latest: база идет за образами
        # (старший выпуск), а не за файлами в $DIR. Последний выпуск с образами - он и есть;
        # явно указанный старый может оказаться ниже.
        TOP=$(stable_tags | head -n 1)
        if [ -n "$VERSION" ] && [ -n "$TOP" ] && ver_lt "${TAG#v}" "${TOP#v}"; then
            BACK="$TAG - более ранняя, чем $TOP, последние образы, на которых могла работать панель.
  --allow-downgrade - только вместе с бэкапом базы $TAG для восстановления"
        else
            echo "  Панель работала на образах latest: с этого запуска она закреплена на $TAG."
        fi
    elif ! git -C "$DIR" merge-base --is-ancestor HEAD "refs/tags/$TAG" 2>/dev/null; then
        # собрана из исходников коммита, которого нет в $TAG: его миграции могут быть в базе
        BACK="$DIR собран из коммита $(git -C "$DIR" rev-parse --short HEAD 2>/dev/null), которого нет в $TAG,
  и в базе могут быть миграции новее $TAG. Дождитесь выпуска, который содержит этот коммит, и
  запустите еще раз. Если его не будет (коммит ушел из main), восстановите бэкап, сделанный на
  $TAG, и укажите --allow-downgrade"
    fi
    if [ -n "$BACK" ]; then
        [ "$ALLOW_DOWNGRADE" = 1 ] || die "назад не иду: $BACK."
        say "ВНИМАНИЕ: откат по --allow-downgrade: $BACK"
        echo "  Схема базы новее $TAG останавливает бэкенд на старте: восстановите подходящий бэкап."
    fi
    git -C "$DIR" checkout -q --detach "refs/tags/$TAG" >/dev/null || die "не удалось переключить $DIR на $TAG"
elif [ -d "$DIR" ] && [ -n "$(ls -A "$DIR" 2>/dev/null)" ]; then
    die "каталог $DIR не пуст и не является репозиторием Kervax.
  Уберите его (rm -rf $DIR) или поставьте панель в другой: --dir /путь"
else
    say "Клонирую $TAG в $DIR"
    # Клонируем рядом и переносим готовое: прерванный на середине клон иначе
    # оставляет непустой каталог без .git, после которого повторный запуск
    # невозможен — ни склонировать (занято), ни обновить (не репозиторий).
    rm -rf "$DIR.tmp"
    git clone -q --branch "$TAG" "$REPO" "$DIR.tmp" || { rm -rf "$DIR.tmp"; die "не удалось клонировать $TAG из $REPO"; }
    rm -rf "$DIR"
    mv "$DIR.tmp" "$DIR"
fi
cd "$DIR"

# ── 6. Настройки ─────────────────────────────────────────────────────────────
# Набор оверлеев решаем ЗДЕСЬ, потому что его нужно записать в .env (см. ниже). Стоящая панель
# сохраняет свой набор и порядок - режим масштабирования, ваши файлы, - а переключаются только
# оверлеи, за которые отвечает этот скрипт: готовые образы или сборка, caddy, внутренний CA.
COMPOSE_LIST=compose.yml
[ "$BUILD" = "1" ] || COMPOSE_LIST="$COMPOSE_LIST:compose.ghcr.yml"
[ "$LOCAL_CA" = "1" ] && localca=compose.localca.yml || localca=""
for f in $(echo "$OLD_LIST" | tr ':' ' ') compose.caddy.yml $localca; do
    case "$f" in
        compose.ghcr.yml|compose.ghcr-scale.yml) continue ;;
        compose.scale.yml) [ "$BUILD" = "1" ] || f="$f:compose.ghcr-scale.yml" ;;
    esac
    case ":$COMPOSE_LIST:" in *":$f:"*) ;; *) COMPOSE_LIST="$COMPOSE_LIST:$f" ;; esac
done
FILES=$(printf -- '-f %s ' $(echo "$COMPOSE_LIST" | tr ':' ' '))

# Одна строка КЛЮЧ=значение в .env: заменяется на месте, а если ее нет - дописывается в конец. Значение
# попадает в awk через окружение, а не в текст программы (sed "s|..|$2|" выполнял подобранное
# значение как команду). Новый текст пишется рядом с .env целиком, с его владельцем и правами, и
# переименовывается поверх.
ENV_FILE=.env
set_env() {
    if cp -p "$ENV_FILE" "$ENV_FILE.new" && K="$1" V="$2" awk '
            index($0, ENVIRON["K"] "=") == 1 { print ENVIRON["K"] "=" ENVIRON["V"]; done = 1; next } { print }
            END { if (!done) print ENVIRON["K"] "=" ENVIRON["V"] }' "$ENV_FILE" > "$ENV_FILE.new" &&
            [ "$(wc -l < "$ENV_FILE.new")" -ge "$(wc -l < "$ENV_FILE")" ]; then
        mv -f "$ENV_FILE.new" "$ENV_FILE"
    else
        rm -f "$ENV_FILE.new"
        die "не удалось записать $1 в $DIR/.env, он остался прежним: есть ли место на диске?"
    fi
}
UPGRADE=0
OLD_VER=""
IPS_CHANGED=0
if [ -f .env ]; then
    say ".env уже есть — секреты в нем остаются прежними"
    # выпуск, на котором панель работает до старта ниже (ниже сначала снимается дамп ее базы)
    UPGRADE=1
    ENV_FILE=$(readlink -f .env)    # ссылка остается ссылкой, пишется файл, на который она указывает
    OLD_VER=$(env_get KERVAX_VERSION)
    # оборванный запуск уже записал в .env новый выпуск, а контейнер еще от прежнего
    run_ver=$(docker inspect -f '{{.Config.Image}}' "$(docker compose $FILES ps -aq backend </dev/null 2>/dev/null | head -n 1)" </dev/null 2>/dev/null |
        sed -n 's#.*/kervax-backend:\([0-9][0-9A-Za-z.-]*\)$#\1#p' || true)
    OLD_VER=${run_ver:-$OLD_VER}
    printf '%s\n' "$OLD_VER" | grep -Eqx '[0-9]+\.[0-9]+\.[0-9]+(-[0-9A-Za-z.-]+)?' || OLD_VER=""
    case "$(stat -Lc %a .env)" in
        *0) ;;
        *) chmod o-rwx .env
           echo "  его мог прочитать любой пользователь сервера, теперь только владелец и группа" ;;
    esac
    # compose нужна строка KERVAX_BACKUP_KEY (secrets: environment), хватит и пустой, а у установок
    # старше 1.8.27 ее нет
    if ! grep -Eq '^[[:space:]]*(export[[:space:]]+)?KERVAX_BACKUP_KEY[[:space:]]*=' .env; then
        set_env KERVAX_BACKUP_KEY ""
        echo "  в него дописан пустой KERVAX_BACKUP_KEY= (compose нужна эта строка)"
    fi
    # --allow-ips заменяет список (запись ниже, после дампа), без него действует список из .env, и
    # проверки и сообщения в конце идут по нему
    OLD_IPS=$(env_get KERVAX_ALLOW_IPS)
    if [ "$ALLOW_SET" = 1 ] && [ "$ALLOW_IPS" != "$OLD_IPS" ]; then
        IPS_CHANGED=1
    else
        ALLOW_IPS=$OLD_IPS
    fi
else
    say "Готовлю .env со случайными секретами"
    # Заполняется под другим именем и переименовывается готовым: обрыв или полный диск оставляли .env
    # с пустыми значениями, и следующий запуск принимал его за готовый. 0600 сразу: с обычным umask
    # копия была читаема всем
    (umask 077 && cp .env.example .env.first) || die "не удалось записать $DIR/.env.first: есть ли место на диске?"
    ENV_FILE=.env.first
    ADMIN_PW=$(openssl rand -base64 18) || die "не удалось создать пароль: установлен ли openssl?"
    set_env KERVAX_ADMIN_PASSWORD "$ADMIN_PW"
    set_env KERVAX_JWT_SECRET "$(openssl rand -hex 32)"
    set_env KERVAX_DB_PASSWORD "$(openssl rand -hex 24)"
    set_env KERVAX_DOMAIN "$DOMAIN"
    set_env KERVAX_PANEL_URL "https://$DOMAIN"
    set_env KERVAX_ALLOW_IPS "$ALLOW_IPS"
    mv -f .env.first .env
    ENV_FILE=.env
fi

# Запущенный caddy спрашиваем, примет ли он метки, которые сейчас получит панель, - такие, какими их
# подставит compose из .env: домен, белый список, ссылки на другие переменные. Отказ останавливает запуск,
# пока панель и соседние сайты еще открыты. Если caddy спросить нельзя (нет команды, не запущен), идем дальше.
caddy_refuses() {   # $1 - site, $2 - list
    # последняя строка отказа - "Error: ..." или, у более новых версий, строка журнала в json
    printf '%s {\n@denied not remote_ip 127.0.0.1/32 %s\nabort @denied\n}\n' "$1" "$2" |
        docker exec -i "$ct" caddy validate --adapter caddyfile --config - 2>&1 |
        tail -n 1 | sed -n -e 's/^{"level":"error","ts":[^,]*,"msg":"\(.*\)"}$/Error: \1/' -e 's/\\"/"/g' \
        -e 's/^Error: \(.*remote_ip: \)\{0,1\}//p'
}
ct=$(caddy_running | cut -d' ' -f1)
if [ -n "$ct" ] && [ -z "$(caddy_refuses kervax.example.com "")" ]; then
    labels=$([ "$IPS_CHANGED" = 0 ] || export KERVAX_ALLOW_IPS="$ALLOW_IPS"
        KERVAX_PROXY_GATEWAY="" docker compose $FILES config --format json </dev/null 2>/dev/null) || labels=""
    label() { printf '%s\n' "$labels" | sed -n "s/^ *\"$1\": \"\(.*\)\",\{0,1\}\$/\1/p" | head -n 1; }
    site=$(label caddy)
    [ -z "$site" ] || why=$(caddy_refuses "$site" "$(label 'caddy\.handle_1\.@denied\.not\.remote_ip')")
    [ -z "${why:-}" ] || die "caddy не принимает настройки панели и может перестать из-за них отдавать все сайты:
  $why
  Проверьте KERVAX_DOMAIN и KERVAX_ALLOW_IPS в $DIR/.env и запустите снова. Контейнеры не тронуты"
fi

# Перед обновлением снимаем дамп базы: backend мигрирует ее при старте (alembic upgrade head),
# а более старый выпуск на новой схеме не стартует. Дамп делается, когда меняется выпуск или
# база не на последней миграции файлов, взятых выше, в pre-upgrade/pre-upgrade-<выпуск>.dump;
# хранятся два последних. Остановленную базу для этого поднимаем одну. Неудачный дамп
# останавливает запуск до правки .env и перезапуска: работающая панель остается как есть,
# а повторный запуск снимет тот же дамп снова (--no-dump пропускает дамп).
# ops/deploy.sh сюда не приходит: у выкладок им свои бэкапы.
alembic_head() {    # последняя миграция взятых файлов, если она ровно одна
    v="$DIR/backend/alembic/versions"
    [ -d "$v" ] || return 0
    revs=$(sed -n "s/^revision = [\"']\([A-Za-z0-9_]*\)[\"'].*/\1/p" "$v"/*.py 2>/dev/null)
    downs=$(sed -n "s/^down_revision = [\"']\([A-Za-z0-9_]*\)[\"'].*/\1/p" "$v"/*.py 2>/dev/null)
    heads=$(for r in $revs; do printf '%s\n' "$downs" | grep -qxF -e "$r" || printf '%s\n' "$r"; done)
    [ "$(printf '%s\n' "$heads" | grep -c .)" = 1 ] && printf '%s\n' "$heads"
    return 0
}
DUMP_FILE=""
DUMP_WARN=""
dump_warn() {       # обновление идет без дампа: громко здесь и в итоге
    DUMP_WARN="$1"
    say "ВНИМАНИЕ: $1"
    echo "  Обновление идет без дампа: новый выпуск мигрирует базу, и прежний на ней может"
    echo "  уже не подняться."
}
db_container() {    # контейнер db панели; сбой docker compose - ошибка, а не "базы нет"
    out=$(docker compose $FILES ps -q db </dev/null) || return 1
    printf '%s\n' "$out" | head -n 1
}
db_clients() {      # сервисы, которые пишут в базу: в режиме масштабирования планировщик - отдельный
    svcs=$(docker compose $FILES config --services </dev/null 2>/dev/null | grep -x -e backend -e scheduler | tr '\n' ' ')
    printf '%s\n' "${svcs% }"
}
pre_upgrade_dump() {
    db_user=$(env_get KERVAX_DB_USER); db_user=${db_user:-kervax}
    db_name=$(env_get KERVAX_DB_NAME); db_name=${db_name:-kervax}
    stay="Файлы в $DIR уже на $TAG, а работающие контейнеры - еще прежнего выпуска:
  ничего не перезапущено."
    db_ct=$(db_container) || die "docker compose ps в $DIR не отработал: запущена ли база? $stay
  Почините docker compose и запустите скрипт еще раз или обновитесь без дампа: --no-dump"
    if [ -z "$db_ct" ]; then
        # остановленную панель тоже сохраняем: для дампа поднимаем одну ее базу
        say "База не запущена: поднимаю ее одну для дампа"
        if ! docker compose $FILES up -d --no-deps db </dev/null >/dev/null || ! db_ct=$(db_container) \
                || [ -z "$db_ct" ]; then
            dump_warn "база не поднялась, дампа перед обновлением нет"
            return 0
        fi
        n=0
        until docker exec "$db_ct" pg_isready -q -U "$db_user" -d "$db_name" </dev/null >/dev/null 2>&1; do
            n=$((n + 1))
            if [ "$n" -ge 60 ]; then
                dump_warn "база не стала готова за 2 минуты, дампа перед обновлением нет"
                return 0
            fi
            sleep 2
        done
    fi
    # пароль через окружение, а не argv: argv в ps видит любой пользователь хоста
    PGPASSWORD=$(env_get KERVAX_DB_PASSWORD)
    export PGPASSWORD
    rev=$(docker exec -e PGPASSWORD "$db_ct" psql -U "$db_user" -d "$db_name" -tAc \
        'select version_num from alembic_version' </dev/null 2>/dev/null || true)
    case "$rev" in *[!A-Za-z0-9_]*) rev="" ;; esac
    head=$(alembic_head)
    if [ "$OLD_VER" = "${TAG#v}" ]; then
        # тот же выпуск: дамп нужен, только если миграция еще впереди (прошлый старт не удался)
        if [ -z "$rev" ] || [ -z "$head" ] || [ "$rev" = "$head" ]; then
            unset PGPASSWORD
            return 0
        fi
        # данные от более раннего выпуска, какого - здесь не известно
        OLD_VER=""
        name="pre-upgrade-schema-$rev.dump"
    else
        name="pre-upgrade-${OLD_VER:-unknown}.dump"
    fi
    # дампы не в data/: туда пишет контейнер панели. Этот каталог только для root
    dd="$DIR/pre-upgrade"
    if [ -L "$dd" ] || { [ -e "$dd" ] && [ ! -d "$dd" ]; }; then
        die "$dd - не каталог (ссылка или файл): уберите его и запустите скрипт еще раз. $stay"
    fi
    (umask 077 && mkdir -p "$dd")
    # test -O не POSIX: владелец каталога против владельца процесса этого скрипта
    if [ "$(stat -c %u -- "$dd")" != "$(stat -c %u /proc/$$)" ]; then
        die "$dd принадлежит другому пользователю: отдайте его $(id -un) или уберите. $stay"
    fi
    chmod 700 "$dd"
    # недописанное оборванным запуском: оно занимает место, нужное новому дампу
    for f in "$dd"/.pre-upgrade.??????????; do
        [ ! -f "$f" ] || [ -L "$f" ] || rm -f -- "$f"
    done
    # дамп примерно с базу (-Fc сжимает, но индексы и раздувание бывают разные)
    size=$(docker exec -e PGPASSWORD "$db_ct" psql -U "$db_user" -d "$db_name" -tAc \
        'select pg_database_size(current_database())' </dev/null 2>/dev/null || true)
    free=$(df -Pk "$dd" 2>/dev/null | awk 'NR == 2 { print $4 }')
    case "$size" in ''|*[!0-9]*) size="" ;; esac
    case "$free" in ''|*[!0-9]*) free="" ;; esac
    if [ -n "$size" ] && [ -n "$free" ] && [ $((size / 1024 + 1)) -gt "$free" ]; then
        unset PGPASSWORD
        die "нет места для дампа базы в $dd: база занимает $((size / 1048576 + 1)) МБ, свободно $((free / 1024)) МБ.
  $stay
  Освободите место и запустите скрипт еще раз или обновитесь без дампа: --no-dump"
    fi
    say "Снимаю дамп базы перед обновлением: $dd/$name"
    # случайное имя, создание с O_EXCL (noclobber), 0600
    tmp=$(mktemp -u "$dd/.pre-upgrade.XXXXXXXXXX")
    if ! (umask 077 && set -C && docker exec -e PGPASSWORD "$db_ct" pg_dump -U "$db_user" -d "$db_name" -Fc \
            </dev/null > "$tmp") || [ ! -s "$tmp" ]; then
        rm -f "$tmp"
        unset PGPASSWORD
        die "не удалось снять дамп базы перед обновлением (хватает ли места в $dd?).
  $stay
  Освободите место и запустите скрипт еще раз или обновитесь без дампа: --no-dump"
    fi
    unset PGPASSWORD
    mv -fT "$tmp" "$dd/$name"
    DUMP_FILE="$dd/$name"
    # остаются два самых новых. Удаляются только обычные файлы с именем, какое дает этот скрипт:
    # ссылку или имя со странными символами не трогаем
    keep1=""; keep2=""
    for f in "$dd"/pre-upgrade-*.dump; do
        [ -f "$f" ] && [ ! -L "$f" ] || continue
        case "${f##*/}" in *[!0-9A-Za-z._-]*) continue ;; esac
        if [ -z "$keep1" ] || [ "$f" -nt "$keep1" ]; then keep2=$keep1; keep1=$f
        elif [ -z "$keep2" ] || [ "$f" -nt "$keep2" ]; then keep2=$f
        fi
    done
    for f in "$dd"/pre-upgrade-*.dump; do
        [ -f "$f" ] && [ ! -L "$f" ] || continue
        case "${f##*/}" in *[!0-9A-Za-z._-]*) continue ;; esac
        [ "$f" = "$keep1" ] || [ "$f" = "$keep2" ] || rm -f -- "$f"
    done
    echo "  Вернуться на ${OLD_VER:-прежний выпуск} с этими данными:"
    svcs=$(db_clients)
    echo "    cd $DIR && docker compose stop ${svcs:-backend}"
    echo "    docker compose exec -T db dropdb -U $db_user --force $db_name"
    echo "    docker compose exec -T db createdb -U $db_user $db_name"
    echo "    docker compose exec -T db pg_restore -U $db_user -d $db_name --no-owner < pre-upgrade/$name"
    echo "    затем этот скрипт с --version v${OLD_VER:-X.Y.Z} --allow-downgrade"
}
if [ "$UPGRADE" = 1 ] && [ "$NO_DUMP" = 0 ]; then
    pre_upgrade_dump
fi

# COMPOSE_FILE прописываем ВСЕГДА, в том числе в уже существующий .env. Без него
# «docker compose up -d» в этом каталоге видит только базовый compose.yml: тянет
# не готовые образы, а сборку из исходников, и пересоздаёт контейнеры без сети
# caddy и без его лейблов — панель молча пропадает со своего домена. Ровно это и
# делает документированная команда обновления, у которой нет флагов -f.
set_env COMPOSE_FILE "$COMPOSE_LIST"
echo "  COMPOSE_FILE=$COMPOSE_LIST"

# KERVAX_VERSION прописываем тоже ВСЕГДА: он закрепляет образы (compose.ghcr.yml) на
# выпуске, на который поставлен репозиторий выше. Без него образы идут за latest, и
# файлы панели расходятся с ее образами.
set_env KERVAX_VERSION "${TAG#v}"

# KERVAX_PROXY_GATEWAY прописываем тоже ВСЕГДА. Этот один адрес пускается в
# caddy-оверлее, чтобы работала локальная проверка: агент проверяет сайт за белым
# списком изнутри своего же сервера, docker публикует порт через свой прокси, и
# caddy видит шлюз своей сети, а не loopback. Один адрес, а не подсеть
# 172.16.0.0/12: подсеть пустила бы и соседние контейнеры, а в сети без IPv6 - всех,
# кто пришёл по IPv6.
PROXY_GW=$(docker network inspect "$CADDY_NET" \
    -f '{{range .IPAM.Config}}{{if .Gateway}}{{.Gateway}} {{end}}{{end}}' 2>/dev/null \
    | sed 's/ *$//')
# Если с него приходят IPv6-клиенты чужого caddy (выше), в список он не попадает, о нем знает только бэкенд:
# общий для многих адрес не принимается за адрес клиента.
shared=""
[ "$GW_SHARED" = 0 ] || { shared=$PROXY_GW; PROXY_GW=""; }
set_env KERVAX_PROXY_GATEWAY "$PROXY_GW"
[ -z "$shared$(env_get KERVAX_SHARED_GATEWAY)" ] || set_env KERVAX_SHARED_GATEWAY "$shared"
net=$(env_get KERVAX_CADDY_NETWORK)
[ "${net:-caddy}" = "$CADDY_NET" ] || set_env KERVAX_CADDY_NETWORK "$CADDY_NET"
if [ "$IPS_CHANGED" = 1 ]; then
    set_env KERVAX_ALLOW_IPS "$ALLOW_IPS"
    say "KERVAX_ALLOW_IPS в .env изменен по --allow-ips"
    echo "  было:  ${OLD_IPS:-(пусто, открыто всем)}"
    echo "  стало: ${ALLOW_IPS:-(пусто, открыто всем)}"
fi

# ── 7. Запуск ────────────────────────────────────────────────────────────────
sh "$DIR/ops/agent-proxy-peers-setup.sh" "$DIR" $FILES || die "не удалось подготовить адреса прокси"
# `up` пересоздает и db, если изменилось ее определение (образ, command, stop_grace_period,
# значения из .env, которые она читает): compose пересоздает разошедшуюся зависимость, и Postgres
# перезапускался под работающими backend и планировщиком - алерт, отправленный перед этим, не
# мог записать результат и уходил повторно, стадии падали. Как в ops/deploy-remote.sh: при
# измененной db сначала все образы на месте (скачаны или собраны), потом останавливаются backend
# и планировщик, потом стартуют db и выпуск. Образ, который не скачать, останавливает запуск,
# а панель продолжает работать. Без `config --hash` (старый compose) ничего не меняется.
# shellcheck disable=SC2086  # $FILES и $svcs - списки слов
db_changed() {
    ct=$(db_container) && [ -n "$ct" ] || return 1
    want=$(docker compose $FILES config --hash db </dev/null 2>/dev/null | awk '$1 == "db" { print $2 }')
    have=$(docker inspect -f '{{index .Config.Labels "com.docker.compose.config-hash"}}' "$ct" </dev/null 2>/dev/null)
    [ -n "$want" ] && [ -n "$have" ] && [ "$want" != "$have" ]
}
# shellcheck disable=SC2086  # $FILES и $svcs - списки слов
stop_db_clients() {
    svcs=$(db_clients)
    if [ -z "$svcs" ]; then
        say "Определение базы изменилось: ее контейнер пересоздается (compose не выдал список сервисов, ничего не остановлено)"
        return 0
    fi
    say "Определение базы изменилось: ее контейнер пересоздается, сначала останавливаю $svcs"
    docker compose $FILES stop $svcs </dev/null || echo "  остановка не удалась, compose все равно их пересоздаст"
    STOPPED=$svcs
}
# Если после остановки запуск не удался, backend лежит: так и сказано, вместе с выходом. Руками здесь
# ничего не запускается - db может быть пересоздана наполовину, а повторный запуск идет тем же путем
up_failed() {
    [ -n "$STOPPED" ] || die "запуск не удался"
    die "запуск не удался, а $STOPPED, остановленные для пересоздания базы, остаются остановленными.
  Причина: docker compose $FILES logs db --tail=50
  Исправьте ее и запустите этот скрипт снова: он их поднимет"
}
STOPPED=""
DB_CHANGED=0
db_changed && DB_CHANGED=1
# shellcheck disable=SC2086  # $FILES - список слов
if [ "$BUILD" = "1" ]; then
    say "Собираю образы из исходников (несколько минут, нужно ~2 ГБ памяти)"
    # номер недели, как его передает ops/deploy.sh: слой пакетов ОС (apt в backend, apk во
    # frontend) пересобирается раз в неделю, остальное берется из кэша сборки
    if [ "$DB_CHANGED" = 1 ]; then
        # сборка и образ базы до остановки: панель пока работает
        docker compose $FILES build </dev/null || die "сборка не удалась"
        img=$(docker compose $FILES config --images db </dev/null 2>/dev/null | head -n 1)
        if [ -z "$img" ] || [ -z "$(docker image inspect -f '{{.Id}}' "$img" </dev/null 2>/dev/null)" ]; then
            docker compose $FILES pull db </dev/null \
                || die "не удалось скачать образ базы - работающая панель не остановлена"
        fi
        stop_db_clients
        docker compose $FILES up -d || up_failed
    else
        docker compose $FILES up -d --build || die "сборка не удалась"
    fi
else
    say "Тяну готовые образы из GHCR"
    # --pull always обязателен: без него повторный запуск поднимает образ,
    # который уже лежит локально, и «обновление» обновляет только файлы
    # репозитория. Панель при этом остаётся прежней версии — молча.
    if [ "$DB_CHANGED" = 1 ]; then
        docker compose $FILES pull </dev/null \
            || die "не удалось скачать образы - работающая панель не остановлена (образы выпуска появляются через несколько минут после его тега)"
        stop_db_clients
        docker compose $FILES up -d --pull missing || up_failed
    else
        docker compose $FILES up -d --pull always || die "запуск не удался (образы выпуска появляются через несколько минут после его тега)"
    fi
fi

# Без режима масштабирования планировщик работает в самом backend. Контейнер scheduler, оставшийся от
# этого режима, тогда не описан ни в одном файле: `up` его не трогает, он остается на старом коде и
# держит блокировку, и новый выпуск не отправляет алерты. Убирается только он: --remove-orphans снес
# бы и чужие контейнеры, запущенные под тем же проектом.
# shellcheck disable=SC2086  # $FILES - список слов
drop_old_scheduler() {
    svcs=$(docker compose $FILES config --services </dev/null 2>/dev/null) || return 0
    if [ -z "$svcs" ] || printf '%s\n' "$svcs" | grep -qx scheduler; then return 0; fi
    ct=$(db_container) && [ -n "$ct" ] || return 0
    project=$(docker inspect -f '{{index .Config.Labels "com.docker.compose.project"}}' "$ct" </dev/null 2>/dev/null || true)
    [ -n "$project" ] || return 0
    for ct in $(docker ps -aq --filter "label=com.docker.compose.project=$project" \
            --filter label=com.docker.compose.service=scheduler </dev/null); do
        docker inspect -f '{{json .Config.Cmd}}' "$ct" </dev/null 2>/dev/null | grep -qF app.scheduler_run || continue
        say "Убираю контейнер планировщика, оставшийся от режима масштабирования ($ct)"
        echo "  Его нет в COMPOSE_FILE, поэтому он работал бы на прежнем выпуске. Теперь его работу делает backend."
        echo "  Чтобы вернуть этот режим: допишите compose.scale.yml в COMPOSE_FILE в $DIR/.env и запустите скрипт."
        docker stop -t 60 "$ct" </dev/null >/dev/null && docker rm "$ct" </dev/null >/dev/null || echo "  удалить не удалось: docker rm -f $ct"
    done
}
drop_old_scheduler

sh "$DIR/ops/agent-proxy-peers-setup.sh" "$DIR" $FILES || die "не удалось обновить адреса прокси"
say "Жду, пока панель ответит"
# Спрашиваем панель ИЗНУТРИ, а не по публичному адресу. Снаружи мы обращались бы
# с адреса самого сервера, а список разрешённых (--allow-ips) его не содержит —
# caddy обрывает такое соединение (abort), и проверка «не ответила» всегда, хотя
# панель работает. Внутренний health говорит ровно то, что нам тут нужно:
# приложение поднялось и база отвечает.
ready=0
i=0
while [ $i -lt 90 ]; do
    # </dev/null здесь ОБЯЗАТЕЛЕН. Скрипт запускают как «curl … | sh»: сам текст
    # скрипта приходит на stdin и дочитывается по мере выполнения. docker compose
    # exec стандартный ввод читает (и -T этого не отменяет), поэтому съедает
    # непрочитанный остаток — sh обрывается на середине строки с «Unterminated
    # quoted string». Из файла всё работает, ломается ровно главный сценарий.
    if docker compose $FILES exec -T backend \
        python -c "import urllib.request; urllib.request.urlopen('http://localhost:8000/api/health', timeout=3)" \
        </dev/null >/dev/null 2>&1; then
        ready=1
        break
    fi
    i=$((i + 1))
    sleep 2
done

# Публичный адрес, заодно проверка сертификата. С белым списком запрос с самого сервера обречен
# (см. выше), кроме путей агентов: туда caddy пускает всех.
CADDY_CT=$(caddy_running | cut -d' ' -f1)

# Локальная сеть: корень внутреннего CA caddy кладем в data/panel-ca.crt. Панель вставляет
# его в команду установки агента (install.sh --ca-file доверяет ему на ноде), а проверка https
# ниже проверяет панель этим корнем, а не пропускает проверку. caddy создает CA, когда грузит
# сайт с `tls internal`, через несколько секунд после появления контейнера панели. Читаем
# через docker: caddy может быть чужим, и его данные не в /srv/caddy.
CA_FILE="$DIR/data/panel-ca.crt"
CURL_CA=""
if [ "$LOCAL_CA" = "1" ]; then
    say "Беру корень внутреннего CA caddy"
    i=0
    root=""
    while [ $i -lt 30 ] && [ -n "$CADDY_CT" ]; do
        # </dev/null: см. заметку про docker compose exec выше
        root=$(docker exec "$CADDY_CT" cat /data/caddy/pki/authorities/local/root.crt </dev/null 2>/dev/null || true)
        case "$root" in *"BEGIN CERTIFICATE"*) break ;; esac
        root=""
        i=$((i + 1))
        sleep 2
    done
    if [ -n "$root" ]; then
        mkdir -p "$DIR/data"
        # в data/ пишет контейнер панели, он уже запущен: случайное имя создается с O_EXCL
        # (noclobber) и правами 0644 от umask, без фиксированного .tmp, который подменят ссылкой
        ca_tmp=$(mktemp -u "$CA_FILE.XXXXXXXXXX") && (umask 022 && set -C && printf '%s\n' "$root" > "$ca_tmp") \
            && mv -fT "$ca_tmp" "$CA_FILE"
        CURL_CA="--cacert $CA_FILE"
        # имя проверяем на этом же сервере: записи в DNS у него может и не быть
        case "$DOMAIN" in *[!0-9.]*) ! valid_host "$DOMAIN" || CURL_CA="$CURL_CA --resolve $DOMAIN:443:127.0.0.1" ;; esac
        echo "  $CA_FILE"
    else
        echo "  caddy его еще не создал: docker logs ${CADDY_CT:-<контейнер caddy>} --tail=50"
    fi
fi

health=/api/health
[ -z "$ALLOW_IPS" ] || health=/api/agent/install.sh
code=""
i=0
while [ $i -lt 30 ]; do
    code=$(curl -s -o /dev/null -w '%{http_code}' $CURL_CA "https://$DOMAIN$health" --max-time 5 || true)
    [ "$code" = "200" ] && break
    i=$((i + 1))
    sleep 2
done

# caddy отвергает конфиг целиком и работает на прежнем: тогда дело не в ожидании сертификата. Считается
# последнее, что он сказал о конфиге: отвергнутый раньше мог быть уже исправлен. Причиной может быть
# и другой сайт за тем же caddy
REFUSED=""
if [ -n "$CADDY_CT" ]; then
    REFUSED=$(docker logs --tail 5000 "$CADDY_CT" 2>&1 | grep -F -e 'Successfully configured' \
        -e 'Failed to send configuration to' -e 'Error response from server' | tail -n 1 |
        grep -vF 'Successfully configured' | sed 's/\\"/"/g; s/.*remote_ip: //; s/.*"error":"//; s/"}$//' || true)
    # a site it cannot even read is thrown out alone, the rest is accepted
    [ -n "$REFUSED" ] || [ "$code" = 200 ] || REFUSED=$(docker logs --tail 5000 "$CADDY_CT" 2>&1 |
        grep -F 'Removing invalid block: ' | grep -F "\\n$DOMAIN {" | tail -n 1 |
        sed 's/.*Removing invalid block: //; s/\\n.*//' || true)
fi

# Let's Encrypt считает выпуски по НАБОРУ имён: пять штук на одно и то же имя за
# 168 часов. Переустановка панели с удалением каталога caddy выбрасывает уже
# выданный сертификат и просит новый — на шестой раз выпуск запрещён, и панель
# молчит без единого объяснения. Сказать об этом прямо дешевле, чем гадать.
RATE_LIMITED=0
if [ "$LOCAL_CA" != "1" ] && [ -n "$CADDY_CT" ] && docker logs "$CADDY_CT" --since 10m 2>&1 | grep -q rateLimited; then
    RATE_LIMITED=1
fi

printf '\n\033[32m════════════════════════════════════════════════════════\033[0m\n'
if [ -n "$REFUSED" ] && [ "$code" != 200 ]; then
    printf '  \033[31mcaddy отверг конфиг, поэтому панель не открывается:\033[0m\n  %s\n' "$REFUSED"
    printf '  Причина в KERVAX_DOMAIN или KERVAX_ALLOW_IPS в %s/.env или в метках другого\n' "$DIR"
    printf '  сайта за этим caddy: docker logs %s --tail=50\n' "$CADDY_CT"
    printf '  Исправьте скорее: после перезапуска caddy могут не открыться и другие его сайты. Затем запустите скрипт снова.\n'
elif [ "$RATE_LIMITED" = "1" ]; then
    printf '  Панель работает, но сертификат на %s\n' "$DOMAIN"
    printf '  \033[33mне выпущен: Let'"'"'s Encrypt отказал по лимиту\033[0m (5 сертификатов на одно\n'
    printf '  имя за 168 часов — обычно так выходит после переустановок).\n'
    printf '  Что делать: взять другое имя, например other.%s: вписать его в KERVAX_DOMAIN и\n' "$DOMAIN"
    printf '  KERVAX_PANEL_URL в %s/.env и запустить этот скрипт снова (уже стоящие агенты ходят на прежнее),\n' "$DIR"
    printf '  или подождать снятия лимита. Точное время — в логах:\n'
    printf '    docker logs %s | grep rateLimited\n' "$CADDY_CT"
    printf '  На будущее: не удаляйте /srv/caddy/data — там лежат сертификаты.\n'
elif [ "$ready" = "1" ] && [ "$code" = "200" ]; then
    printf '  Панель готова:  \033[1mhttps://%s\033[0m\n' "$DOMAIN"
    if [ -n "$ALLOW_IPS" ]; then
        printf '  Открывать с разрешённых адресов: %s\n' "$ALLOW_IPS"
        printf '  С самого сервера она намеренно не отвечает — его в списке нет.\n'
    fi
elif [ "$ready" = "1" ]; then
    printf '  Панель работает, но по https пока не открывается (curl: %s; первый сертификат\n' "${code:-000}"
    printf '  выпускается до минуты). Адрес: https://%s\n' "$DOMAIN"
    printf '  Если через пару минут не открылась: docker logs %s --tail=50\n' "${CADDY_CT:-<контейнер caddy>}"
    printf '  caddy должен искать сайты в сети docker %s (KERVAX_CADDY_NETWORK в .env)\n' "$CADDY_NET"
else
    printf '  Контейнеры подняты, но панель пока не отвечает изнутри.\n'
    printf '  Адрес: https://%s\n' "$DOMAIN"
    printf '  Смотрите: docker compose %s logs --tail=50\n' "$FILES"
fi
if [ -n "$REFUSED" ] && [ "$code" = 200 ]; then
    printf '\n  \033[31mВНИМАНИЕ: caddy отверг последний конфиг и работает на прежнем:\033[0m\n  %s\n' "$REFUSED"
    printf '  После его перезапуска не откроется ни один сайт. Причина: docker logs %s --tail=50\n' "$CADDY_CT"
fi
if [ "$UPGRADE" = 1 ]; then
    # при обновлении пароль не печатается: он остается в истории терминала и логах CI, а в .env
    # лежит только первый, у панели он мог давно смениться
    printf '  Логин:   admin, пароль прежний (первый - KERVAX_ADMIN_PASSWORD в %s/.env)\n' "$DIR"
else
    printf '  Логин:   \033[1madmin\033[0m\n'
    printf '  Пароль:  \033[1m%s\033[0m\n' "$ADMIN_PW"
    printf '  Он же лежит в %s/.env\n' "$DIR"
fi
[ -z "$SKIPPED" ] || printf '  \033[33mЭто выпуск %s. Образы %s, самого нового, еще не опубликованы:\033[0m\n  запустите скрипт снова через полчаса\n' "$TAG" "$SKIPPED"
[ -z "$DUMP_FILE" ] || printf '  База до обновления: %s (как вернуться - выше)\n' "$DUMP_FILE"
[ -z "$DUMP_WARN" ] || printf '  \033[31mВНИМАНИЕ: %s\033[0m\n' "$DUMP_WARN"
if [ "$LOCAL_CA" = "1" ]; then
    printf '\n  Сертификат выдал внутренний CA caddy, ему пока никто не доверяет.\n'
    if [ -f "$CA_FILE" ]; then
        FP=$(openssl x509 -in "$CA_FILE" -noout -fingerprint -sha256 2>/dev/null | cut -d= -f2)
        printf '  Его корень: %s\n' "$CA_FILE"
        [ -n "$FP" ] && printf '  SHA-256:    %s\n' "$FP"
        printf '  Агенты: руками ничего не нужно. Команда установки в панели везет этот\n'
        printf '  корень, и install.sh добавляет его в системное хранилище ноды.\n'
        printf '  Браузер: импортируйте корень как доверенный центр, панель отдает его по\n'
        printf '    https://%s/api/agent/ca.crt (или скопируйте файл выше).\n' "$DOMAIN"
        printf '  Любая другая машина с Debian/Ubuntu (curl, скрипты):\n'
        printf '    cp panel-ca.crt /usr/local/share/ca-certificates/kervax-panel.crt && update-ca-certificates\n'
    fi
    case "$DOMAIN" in
        *[!0-9.]*)
            printf '  Имя %s должно резолвиться на каждой машине с агентом и на вашем\n' "$DOMAIN"
            printf '  компьютере: локальный DNS или строка в /etc/hosts (см. docs/install.ru.md).\n' ;;
    esac
fi
# Список без адреса того, кто запустил скрипт, - чаще всего ошибка. sudo убирает SSH_CONNECTION, но у
# родительских процессов она остается.
ssh_from() {
    p=$$
    while [ "${p:-0}" -gt 1 ]; do
        from=$(tr '\0' '\n' 2>/dev/null < "/proc/$p/environ" | sed -n 's/^SSH_CONNECTION=\(::ffff:\)\{0,1\}\([^ ]*\) .*/\2/p' | head -n 1)
        [ -z "$from" ] || { printf '%s\n' "$from"; return 0; }
        p=$(sed -n 's/^PPid:[[:space:]]*//p' "/proc/$p/status" 2>/dev/null || true)
    done
}
ip_listed() {       # адрес $1 в списке $2 (для сетей IPv6 и private_ranges - всегда да, они тут не считаются)
    A="$1" L="$2" awk '
        function num(s, p) { split(s, p, "."); return ((p[1] * 256 + p[2]) * 256 + p[3]) * 256 + p[4] }
        BEGIN {
            a = ENVIRON["A"]; n = split(ENVIRON["L"], l, " ")
            for (i = 1; i <= n; i++) {
                split(l[i], c, "/")
                if (c[1] == a || l[i] == "private_ranges" || (a ~ /:/ && l[i] ~ /:.*\//)) exit 0
                if (a ~ /:/ || l[i] ~ /:/ || c[2] == "") continue
                size = 2 ^ (32 - c[2])
                if (int(num(c[1]) / size) == int(num(a) / size)) exit 0
            }
            exit 1
        }'
}
if [ -n "$ALLOW_IPS" ]; then
    me=$(ssh_from || true)
    if [ -n "$me" ] && ! ip_listed "$me" "$ALLOW_IPS"; then
        printf '\n\033[33m  ВНИМАНИЕ: вы подключены с %s, а список этот адрес не пускает:\n' "$me"
        printf '  оттуда панель не откроется. Чтобы добавить его, запустите скрипт снова:\n'
        printf '    ... | sudo sh -s -- --allow-ips "%s %s"\033[0m\n' "$ALLOW_IPS" "$me"
    fi
fi
if [ "$GW_SHARED" = 1 ]; then
    printf '\n\033[33m  ВНИМАНИЕ: в сети docker %s вашего caddy нет IPv6. Все клиенты по IPv6 приходят к нему\n' "$CADDY_NET"
    printf '  с одного адреса, поэтому с белым списком панель по IPv6 не откроется ни у кого, а проверка\n'
    printf '  панели с этого же сервера не пройдет. Что делать - выше, на шаге caddy.\033[0m\n'
fi
if [ -z "$ALLOW_IPS" ] && [ "$LOCAL_CA" = "1" ]; then
    printf '\n\033[33m  ВНИМАНИЕ: к панели пускают всю локальную сеть, ее защищает только\n'
    printf '  пароль. Ограничьте доступ:\n'
    printf '    ... | sudo sh -s -- --allow-ips "ваш.ip"\033[0m\n'
elif [ -z "$ALLOW_IPS" ]; then
    printf '\n\033[33m  ВНИМАНИЕ: панель открыта всему интернету (список разрешённых\n'
    printf '  адресов пуст) — её защищает только пароль. Ограничьте доступ:\n'
    printf '    ... | sudo sh -s -- --allow-ips "ваш.ip"\033[0m\n'
fi
printf '\033[32m════════════════════════════════════════════════════════\033[0m\n\n'
printf 'Дальше: смените пароль, включите 2FA в меню ⚙, добавьте первый сервер\n'
printf 'кнопкой «Добавить сервер» — панель покажет команду установки агента.\n'
[ -z "$REFUSED" ] || [ "$code" = 200 ] || exit 1
